"""autoproc.cli — turn a video + N audio tracks into a synced, effected clip.

Audio inputs come from a "song directory" (auto-discovered .wav files) and/or a JSON
config's `tracks` array; every track knob lives in the config, there are no per-track
CLI flags. The video is OPTIONAL: with a video the output is a synced .mp4; with no
video (none in the dir, or --no-video) the output is the mastered .wav only.

    <song-dir>/
        <name>.MOV | .mp4 ...          up to one video (holds camera reference audio)
        <track A>.wav                  32-bit float, mono or stereo
        <track B>.wav                  32-bit float, mono or stereo
        ...                            two or more .wav tracks

    # a config's tracks[] may pin files by name and set per-track knobs:
    auto_process.py --config warm ./song-dir

Exactly one track is the PRIMARY (config `"primary": true`, else the first bound track):
it is the alignment reference and the loudness anchor that every other track's `balance`
is measured against.

Pipeline:
    1. rescue-clip normalize each track      (32-bit float peaks > 0 dBFS are pulled back)
    1b. inter-track align                     (cross-correlation; the mics are armed at
                                               slightly different times -> trim so all start
                                               together, every track referenced to the primary)
    2. per-track effect chain                (optional slight vocal autotune at the head, then an
                                               optional EQ preset, then compress / chorus / delay /
                                               reverb, each a percent knob)
    3. LUFS-match + balance, then mix        (per-track `balance` sets a track's loudness as %% of
                                               the primary, psychoacoustic dB; all then LUFS-matched
                                               to a common working level before mixing. Because this
                                               runs AFTER the effect chain, per-track EQ boosts/cuts
                                               are auto-compensated in level — EQ freely without
                                               disturbing balance)
    3b. global master-bus FX                  (the global compress/chorus/delay/reverb knobs applied
                                               ONCE to the mixed sum — a real bus stage, not a per-track
                                               default. Runs AFTER the cut and AFTER the video sync so
                                               time-based FX can't smear the offset; before loudnorm)
    4. loudness-normalize the mix            (ffmpeg loudnorm, default -14 LUFS)
    5. waveform-sync the mix to the video    (BBC audio-offset-finder cross-correlation)
    6. mux                                    (ffmpeg, replaces the camera audio; -c:v copy
                                               unless a cut/fade forces a re-encode;
                                               --gain dB output gain applied here, post-loudnorm)
    7. cut + fade transitions (optional)     (--cut-start/--cut-end trim the output; --fade adds
                                               a fade in/out at the head/tail. Times are on the
                                               RAW CAMERA timeline: output clock == camera clock,
                                               so a cut at time t is a plain output seek at t —
                                               never subtract the sync offset. No video: times are
                                               on the master-audio timeline, WAV trimmed + afaded)

Every effect is a percent (0 = bypass, 100 = full). The global compress/chorus/delay/
reverb flags are a master-bus stage on the mixed sum (stage 3b); a config's per-track
`tracks[]` entry adds that effect on that one track's channel (absent => 0, it does NOT
inherit the global). Track order = config-array order first, then any remaining .wav
files sorted by filename.

Refs (see auto-process/*.md):
  * effects & normalize  -> pedalboard (Spotify) + ffmpeg loudnorm
  * waveform sync        -> audio-offset-finder (BBC) cross-correlation, ffmpeg mux
"""

import argparse
import os
import shutil
import sys
import tempfile

import numpy as np
import soundfile as sf

from .paths import CONFIG_AUTONAME
from .dsp import (peak_normalize, align_tracks, load_eq_preset, build_chain,
                  apply_exciter, apply_saturate, apply_parallel_compress,
                  apply_softclip, apply_limiter, apply_autotune,
                  lufs, to_stereo, slice_pad)
from .media import (run, media_duration, video_encode_args, loudnorm_wav,
                    fade_af_vf, find_sync_offset)
from .config import resolve_config_path, load_config, parse_timecode
from .tracks import discover, bind_tracks, OUTPUT_MARKER
from .naming import config_slug, sgpt_slug, unique_path


def _log_cut(cutting, start, end, fade):
    fade_note = f"{fade:g}s" if fade > 0 else "off"
    if cutting:
        print(f"cut: {start:.2f}s -> {end:.2f}s ({end - start:.2f}s), fades {fade_note}")
    else:
        print(f"cut: none (full length), fades {fade_note}")


def main():
    ap = argparse.ArgumentParser(
        description="Sync + master a video with N audio tracks. Effects are percents (0=off,100=full).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("song_dir", nargs="?",
                    help="directory holding up to 1 video + two or more .wav tracks "
                         "(optional if a --config supplies all tracks by name)")
    ap.add_argument("-o", "--out",
                    help="output file (default <base>_master[_<suffix>].mp4 with video, "
                         "<base>_master[_<suffix>].wav without; exact path given here may "
                         "overwrite, unlike the auto-named default)")
    ap.add_argument("--name",
                    help="output basename (the <base> in <base>_master[_<suffix>]); "
                         "overrides the folder/track-derived name. A config's top-level "
                         "\"name\" sets this too. Ignored when -o/--out is given.")
    ap.add_argument("--suffix", choices=("config", "sgpt", "none"), default="config",
                    help="auto-name the output from its audio config so a re-run never "
                         "clobbers a prior one: config=deterministic slug from non-default "
                         "knobs (no API call), sgpt=LLM-generated name via the `sgpt` CLI "
                         "(falls back to config if sgpt is unavailable/fails), "
                         "none=plain _master. Ignored when -o/--out is given.")
    ap.add_argument("--config",
                    help="processing-config JSON: a file path or a name in configs/ "
                         "(.cfg.json). Sets defaults for any knob below; explicit CLI flags "
                         "still win. A <song_dir>/autoproc.json is auto-loaded when present; "
                         "--config overrides it. Does not set input/output paths or --keep-temp.")
    # explicit input selectors (override folder discovery)
    ap.add_argument("--video", help="video file to sync+mux against (overrides discovery)")
    ap.add_argument("--no-video", action="store_true",
                    help="force audio-only output (WAV) even if a video is present")

    # global effect knobs (apply to every track unless a config tracks[] entry overrides it)
    for name, default in (("reverb", 0), ("delay", 0), ("chorus", 0), ("compress", 0)):
        ap.add_argument(f"--{name}", type=float, default=default,
                        help=f"{name} amount %% for every track")
    ap.add_argument("--exciter", type=float, default=0.0,
                    help="harmonic exciter amount %% — parallel HF saturation on the "
                         "master bus that GENERATES top-end air/presence (adds highs a "
                         "shelf EQ can't on a dark source that recorded no HF). A config "
                         "tracks[] \"exciter\" knob adds it per channel too. --dry disables it.")
    ap.add_argument("--exciter-hz", type=float, default=3000.0,
                    help="exciter crossover (Hz): only content above this is saturated to "
                         "GENERATE harmonics. Low (~3000, default) => presence; high (~8000) "
                         "=> true air. Sets the default for the bus AND per-track exciters; a "
                         "tracks[] \"exciter_hz\" overrides it per channel.")
    ap.add_argument("--saturate", type=float, default=0.0,
                    help="master saturation drive %% — gentle full-band tanh on the bus "
                         "(stage 6b, at the HEAD before the compressor) that manufactures "
                         "harmonic density/'glue'/warmth across the WHOLE mix. Unlike "
                         "--exciter (HF only) and --clip (peaks only) it enriches every level. "
                         "The density lever for a thin mix; 0=off. --dry disables it.")
    ap.add_argument("--pcompress", type=float, default=0.0,
                    help="master parallel (NY) compression blend %% — crushes a COPY of the "
                         "bus hard and mixes it UNDER the dry mix (stage 6b, after the creative "
                         "chain + exciter, before --clip) for density that KEEPS transient "
                         "punch, unlike pushing serial --compress harder (which flattens/pumps). "
                         "0=off. --dry disables it.")
    ap.add_argument("--clip", type=float, default=0.0,
                    help="master soft-clip drive %% — tanh peak-shaver on the bus (stage 6b, "
                         "just BEFORE the limiter) that rounds fast transients so the limiter "
                         "rides gain far less (less pump/distortion) and inter-sample overshoot "
                         "is tamed. Pair with a LOWER --limit for clean density; 0=off. Not "
                         "disabled by --dry (colours level, not tone).")
    ap.add_argument("--limit", type=float, default=0.0,
                    help="master limiter drive %% — brickwall limiter on the bus (stage 6b, "
                         "after all FX + --clip, before loudnorm) that crushes crest factor so "
                         "loudnorm can hit a LOUDER target without clipping. The density/loudness "
                         "lever; 0=off. Not disabled by --dry (colours level, not tone).")
    ap.add_argument("--eq",
                    help="master-bus EQ preset (eq-presets/ name or path) applied ONCE to the "
                         "mixed sum at stage 6b — the tonal shaper for the whole mix (e.g. an air "
                         "high-shelf for height), independent of and stacking with per-track \"eq\". "
                         "Runs at the HEAD of the bus chain (before compress/exciter/limiter). "
                         "Bypassed by --no-eq.")
    ap.add_argument("--no-eq", action="store_true",
                    help="bypass EQ everywhere — every track's per-track preset AND the master-bus --eq")
    ap.add_argument("--no-autotune", action="store_true",
                    help="bypass vocal auto-pitch-correction on every track (the per-track "
                         "\"autotune\" knob); corrective like EQ, so NOT disabled by --dry")

    ap.add_argument("--dry", action="store_true",
                    help="disable ALL creative effects on every track (reverb/delay/chorus/compress); "
                         "level normalize + loudnorm still applied")
    ap.add_argument("--no-loudnorm", action="store_true",
                    help="skip the -14 LUFS loudness pass (keep the raw mix level)")

    ap.add_argument("--no-track-align", action="store_true",
                    help="skip inter-track alignment (mix every track at sample 0)")
    ap.add_argument("--track-offset", type=float, default=None,
                    help="manual inter-track offset in seconds (+ = the non-primary track "
                         "later); 2-track runs only; skips auto-detect")
    ap.add_argument("--max-track-offset", type=float, default=2.0,
                    help="if detected inter-track offset exceeds this (s), warn and do NOT shift")

    ap.add_argument("--lufs", type=float, default=-14.0, help="target loudness (LUFS)")
    ap.add_argument("--gain", type=float, default=0.0,
                    help="output gain in dB applied to the final master AFTER loudnorm "
                         "(0=unchanged; overrides the loudnorm target level)")
    ap.add_argument("--headroom-db", type=float, default=-3.0,
                    help="pre-effect peak-normalize target (dBFS)")
    ap.add_argument("--offset", type=float, default=None,
                    help="manual sync offset in seconds (+ delays audio); skips auto-detect")
    ap.add_argument("--no-sync", action="store_true", help="mux at zero offset, no detection")
    ap.add_argument("--min-score", type=float, default=8.0,
                    help="warn if auto-sync confidence (standard_score) is below this")

    # output cut + fade transitions (times on the raw camera-video timeline;
    # audio-only mode: on the master-audio timeline)
    ap.add_argument("--cut-start", type=parse_timecode, default=None,
                    help="trim output start, as seconds or [hh:]mm:ss (raw camera video "
                         "timeline; audio-only: master-audio timeline)")
    ap.add_argument("--cut-end", type=parse_timecode, default=None,
                    help="trim output end, as seconds or [hh:]mm:ss (same timeline as --cut-start)")
    ap.add_argument("--fade", type=float, default=None,
                    help="fade-in/out duration in seconds at the output head/tail (video "
                         "to/from black + audio); default 0.75 when cutting, otherwise off; 0=off")

    ap.add_argument("--keep-hdr", action="store_true",
                    help="preserve source HDR (libx265 + bt2020/HLG) instead of "
                         "tone-mapping to Rec.709 SDR; SDR is the IG-safe default")
    ap.add_argument("--keep-temp", action="store_true", help="keep intermediate wavs")
    args = ap.parse_args()               # pass 1: learn --config / song_dir

    # ---- config file: merge as defaults, then re-parse so explicit flags win ----
    cfg_path = None
    cfg_tracks = []
    if args.config:
        cfg_path = resolve_config_path(args.config)
    elif args.song_dir and os.path.isdir(args.song_dir):
        cand = os.path.join(args.song_dir, CONFIG_AUTONAME)
        if os.path.isfile(cand):
            cfg_path = cand
    if cfg_path:
        defaults, cfg_tracks = load_config(cfg_path)
        ap.set_defaults(**defaults)
        args = ap.parse_args()           # pass 2: config values are now the defaults
        print(f"config: {cfg_path}")

    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            sys.exit(f"error: {tool} not found on PATH")

    # ---- cut / fade resolution + relational validation ----
    cutting = args.cut_start is not None or args.cut_end is not None
    fade = args.fade if args.fade is not None else (0.75 if cutting else 0.0)
    if fade < 0:
        sys.exit("error: --fade must be >= 0")
    if args.cut_start is not None and args.cut_start < 0:
        sys.exit("error: --cut-start must be >= 0")
    if (args.cut_start is not None and args.cut_end is not None
            and args.cut_end <= args.cut_start):
        sys.exit("error: --cut-end must be > --cut-start")

    song_dir = os.path.abspath(args.song_dir) if args.song_dir else None
    if song_dir and not os.path.isdir(song_dir):
        sys.exit(f"error: not a directory: {song_dir}")

    videos_d, wavs_d = (discover(song_dir) if song_dir else ([], []))

    # ---- resolve the tracks (config tracks[] bind to discovered wavs; extras kept) ----
    if not song_dir and not any("name" in s for s in cfg_tracks):
        sys.exit("error: give a song_dir or a config with named tracks")
    tracks, primary = bind_tracks(cfg_tracks, wavs_d, song_dir, cfg_path)
    if args.track_offset is not None and len(tracks) != 2:
        sys.exit(f"error: --track-offset applies only to 2-track runs "
                 f"({len(tracks)} tracks bound)")

    # ---- resolve the video (optional; none => audio-only WAV output) ----
    if args.no_video:
        video = None
    elif args.video:
        video = os.path.abspath(args.video)
        if not os.path.isfile(video):
            sys.exit(f"error: video not found: {video}")
    elif song_dir:
        if len(videos_d) > 1:
            sys.exit(f"error: {len(videos_d)} videos in {song_dir}; pass --video to pick one: "
                     f"{[os.path.basename(v) for v in videos_d]}")
        video = videos_d[0] if videos_d else None
    else:
        video = None

    # ---- probe + validate the cut range against the video (camera timeline) ----
    video_dur = None
    if video is not None and (cutting or fade > 0):
        video_dur = media_duration(video)
        if args.cut_start is not None and args.cut_start >= video_dur:
            sys.exit(f"error: --cut-start {args.cut_start}s is at/after the video end "
                     f"({video_dur:.2f}s)")
        if args.cut_end is not None and args.cut_end > video_dur:
            print(f"warning: --cut-end {args.cut_end}s exceeds the video "
                  f"({video_dur:.2f}s) -> clamped")

    # ---- output path (mp4 with video, wav without) ----
    if song_dir:
        base_dir, base_name = song_dir, os.path.basename(song_dir)
    else:                                    # no song_dir: base on the primary track
        base_dir = os.path.dirname(primary["path"]) or "."
        base_name = os.path.splitext(os.path.basename(primary["path"]))[0]
    if args.name:                            # --name / config "name" overrides the derived base
        base_name = args.name
    ext = ".mp4" if video else ".wav"
    if args.out:
        out = args.out                     # explicit path: exact, may overwrite
    else:
        if args.suffix == "none":
            slug = ""
        elif args.suffix == "sgpt":
            slug = sgpt_slug(args, tracks) or config_slug(args, tracks)   # silent fallback
        else:                               # "config" (default)
            slug = config_slug(args, tracks)
        stem = base_name + OUTPUT_MARKER + (f"_{slug}" if slug else "")
        out = unique_path(os.path.join(base_dir, stem + ext))   # never clobber a prior render

    print(f"video : {os.path.basename(video) if video else '(none — audio-only WAV)'}")
    for tr in tracks:
        tag = " [primary]" if tr["primary"] else ""
        print(f"track{tr['idx']}: {os.path.basename(tr['path'])}{tag}")

    def knob(spec, name):
        # per-track creative knob: absent => 0 (does NOT inherit the global —
        # globals are a separate master-bus stage, applied to the mix in stage 6b).
        if args.dry and name in ("reverb", "delay", "chorus", "compress", "exciter"):
            return 0.0                       # --dry forces every creative effect off
        return spec.get(name, 0.0)

    if args.dry:
        print("effects: DRY (all creative effects disabled)")

    tmp = tempfile.mkdtemp(prefix="autoproc_", dir=song_dir if args.keep_temp else None)
    try:
        # ---- 1: rescue-clip normalize each track ----
        sr_out = None
        for tr in tracks:
            audio, sr = sf.read(tr["path"], dtype="float32")
            sr_out = sr_out or sr
            if sr != sr_out:
                sys.exit(f"error: sample-rate mismatch ({sr} vs {sr_out}); resample first")
            tr["audio"] = peak_normalize(audio, args.headroom_db)

        # ---- 1b: inter-track align (mics armed at different times) ----
        if args.no_track_align:
            print("track-align: skipped (--no-track-align)")
        else:
            align_tracks(tracks, primary, sr_out, args)

        # ---- 2: per-track effect chain (autotune first, then EQ presets, then creative FX) ----
        for tr in tracks:
            spec = tr["spec"]
            # vocal auto-pitch-correction FIRST — corrects pitch on the raw aligned track
            # before EQ/dynamics shape it. Gate on the knob's PRESENCE (identity
            # resynthesis is not transparent), not an amount; corrective => not --dry.
            at = spec.get("autotune")
            if at and not args.no_autotune:
                tr["audio"] = apply_autotune(tr["audio"], sr_out, at["key"], at["scale"],
                                             strength=at["strength"], speed=at["speed"])
                at_note = (f"{at['key']} {at['scale']} "
                           f"strength={at['strength']:g} speed={at['speed']:g}")
            else:
                at_note = "none (--no-autotune)" if (at and args.no_autotune) else "none"
            preset = spec.get("eq")
            if preset and not args.no_eq:
                eq_filters = load_eq_preset(preset)
                eq_note = f"{preset} ({len(eq_filters)} active band(s))"
            else:
                eq_filters = ()
                eq_note = "none (--no-eq)" if (preset and args.no_eq) else "none"
            chain = build_chain(knob(spec, "reverb"),
                                knob(spec, "delay"),
                                knob(spec, "chorus"),
                                knob(spec, "compress"),
                                eq_filters=eq_filters)
            wet = chain(tr["audio"], sr_out) if len(chain) else tr["audio"]
            tr["wet"] = to_stereo(wet)
            exc = knob(spec, "exciter")
            exc_hz = spec.get("exciter_hz", args.exciter_hz)
            if exc > 0:                        # parallel HF-saturation, per channel
                tr["wet"] = apply_exciter(tr["wet"], sr_out, exc, hp_hz=exc_hz)
            print(f"  track{tr['idx']}: autotune={at_note} eq={eq_note} "
                  f"reverb={knob(spec,'reverb'):g} "
                  f"delay={knob(spec,'delay'):g} "
                  f"chorus={knob(spec,'chorus'):g} "
                  f"compress={knob(spec,'compress'):g} "
                  f"exciter={exc:g}" + (f"@{exc_hz:g}Hz" if exc > 0 else ""))

        # ---- 3: LUFS-match every track to a common working level, then apply per-track balance ----
        WORK_LUFS = -18.0
        for tr in tracks:
            lv = lufs(tr["wet"], sr_out)
            g_db = 0.0 if not np.isfinite(lv) else (WORK_LUFS - lv)
            if tr["primary"]:
                tr["wet"] = tr["wet"] * (10.0 ** (g_db / 20.0))
                print(f"  track{tr['idx']} (primary): {lv:.1f} LUFS -> {g_db:+.1f} dB")
            else:
                bal = tr["spec"].get("balance", 100.0)
                bal_db = 10.0 * np.log2(max(bal, 1e-6) / 100.0)
                g_db += bal_db
                tr["wet"] = tr["wet"] * (10.0 ** (g_db / 20.0))
                print(f"  track{tr['idx']}: {lv:.1f} LUFS -> {g_db:+.1f} dB "
                      f"({bal_db:+.1f} dB balance, {bal:g}%)")

        # ---- 4: mix (align lengths, sum, prevent clip) ----
        rendered = [tr["wet"] for tr in tracks]
        n = max(len(w) for w in rendered)
        mix = np.zeros((n, 2), dtype=np.float32)
        for wet in rendered:
            buf = np.zeros((n, 2), dtype=np.float32)
            buf[:len(wet)] = wet
            mix += buf
        peak = float(np.max(np.abs(mix)))
        if peak > 0.99:
            mix *= 0.99 / peak
        master_wav = os.path.join(tmp, "master.wav")
        sf.write(master_wav, mix, sr_out, subtype="PCM_24")
        print(f"mixed master: {n/sr_out:.1f}s @ {sr_out} Hz")

        master_dur = n / sr_out

        # ---- 4b: sync FIRST (video only) so the cut can be taken on the camera
        # clock and the loudnorm measured on the KEPT region. Cross-correlation is
        # unaffected by loudnorm, so we sync the pre-loudnorm mix. ----
        offset = 0.0
        if video is not None:
            # sync source: whole mix by default, or a single track flagged
            # `"sync": true` in its config spec (e.g. the camera mic caught only
            # that track — correlating the full mix adds the other tracks as noise).
            sync_wav = master_wav
            sync_trs = [tr for tr in tracks if tr["spec"].get("sync")]
            if len(sync_trs) > 1:
                sys.exit("error: more than one track marked \"sync\": true "
                         f"(tracks {[t['idx'] for t in sync_trs]}); pick one")
            if sync_trs:
                st = sync_trs[0]
                sync_wav = os.path.join(tmp, "sync_src.wav")
                sf.write(sync_wav, st["wet"], sr_out, subtype="PCM_24")
                print(f"sync source: track{st['idx']} "
                      f"({os.path.basename(st['path'])}) only")
            if args.no_sync:
                print("sync: skipped (--no-sync)")
            elif args.offset is not None:
                offset = args.offset
                print(f"sync: manual offset {offset:+.3f}s")
            else:
                offset, score = find_sync_offset(video, sync_wav, tmp)
                flag = "  [LOW CONFIDENCE]" if score < args.min_score else ""
                print(f"sync: auto offset {offset:+.3f}s (score {score:.1f}){flag}")

        # ---- 5: resolve the effective output range ----
        # video mode: [cut_start, cut_end] on the CAMERA clock (== output clock);
        # audio-only : on the master-audio clock.
        eff_start = args.cut_start or 0.0
        if video is not None:
            eff_end = min(args.cut_end if args.cut_end is not None else float("inf"),
                          video_dur if video_dur is not None else float("inf"),
                          offset + master_dur)           # true tail if audio is shorter
        else:
            eff_end = min(args.cut_end if args.cut_end is not None else float("inf"),
                          master_dur)
            if eff_start >= master_dur:
                sys.exit(f"error: --cut-start {eff_start}s is at/after the master end "
                         f"({master_dur:.2f}s)")
        out_dur = eff_end - eff_start
        if fade > 0 and 2 * fade > out_dur:
            sys.exit(f"error: --fade {fade}s x2 exceeds the {out_dur:.2f}s output; "
                     "use a shorter fade")
        _log_cut(cutting, eff_start, eff_end, fade)

        # ---- 6: carve the kept region out of the master on its OWN clock, THEN
        # loudnorm the cut, so the target lands on what actually plays. Camera time
        # t maps to master (t - offset) for both offset signs. ----
        if cutting:
            m_off = offset if video is not None else 0.0
            region = slice_pad(mix, eff_start - m_off, eff_end - m_off, sr_out)
        else:
            region = mix

        # ---- 6b: global master-bus effects — applied ONCE to the mixed sum, AFTER
        # every per-track effect + the cut, but only now (post-sync) so time-based FX
        # (delay/reverb) can't smear the cross-correlation offset; before loudnorm so
        # the target lands on the fully-effected clip. --dry disables all four. ----
        # Bus EQ (tonal, like per-track EQ) is NOT gated by --dry — only --no-eq.
        # It rides the HEAD of the bus chain (build_chain prepends eq_filters before
        # compress), so the whole mix is tonally shaped before the creative FX + limiter.
        # full-band saturation rides the HEAD of the bus (before EQ/compress), adding
        # harmonic density across the whole mix. Tone colour (harmonics) -> --dry gates it.
        g_sat = 0.0 if args.dry else args.saturate
        if g_sat > 0:
            region = to_stereo(apply_saturate(region, sr_out, g_sat))
            speak = float(np.max(np.abs(region)))
            if speak > 0.99:
                region *= 0.99 / speak
            print(f"global saturation: {g_sat:g}% drive (full-band harmonic density)")

        bus_eq = load_eq_preset(args.eq) if (args.eq and not args.no_eq) else ()
        g = (0.0, 0.0, 0.0, 0.0) if args.dry \
            else (args.reverb, args.delay, args.chorus, args.compress)
        gchain = build_chain(*g, eq_filters=bus_eq)
        if len(gchain):
            region = to_stereo(gchain(region, sr_out))
            gpeak = float(np.max(np.abs(region)))
            if gpeak > 0.99:
                region *= 0.99 / gpeak
            eqtag = f" eq={os.path.basename(args.eq)}" if bus_eq else ""
            print(f"global bus FX: reverb={g[0]:g} delay={g[1]:g} "
                  f"chorus={g[2]:g} compress={g[3]:g}{eqtag}")
        g_exc = 0.0 if args.dry else args.exciter
        if g_exc > 0:                          # bus exciter: run AFTER the creative FX
            region = apply_exciter(region, sr_out, g_exc, hp_hz=args.exciter_hz)
            epeak = float(np.max(np.abs(region)))
            if epeak > 0.99:
                region *= 0.99 / epeak
            print(f"global exciter: {g_exc:g}% @ {args.exciter_hz:g}Hz")

        # parallel (NY) compression: a hard-crushed copy blended UNDER the dry sum for
        # density that keeps transient punch. After the creative chain + exciter, BEFORE
        # clip/limiter (build density, then shave/limit). Dynamics colour -> --dry gates it.
        g_pcomp = 0.0 if args.dry else args.pcompress
        if g_pcomp > 0:
            region = apply_parallel_compress(region, sr_out, g_pcomp)
            ppeak = float(np.max(np.abs(region)))
            if ppeak > 0.99:
                region *= 0.99 / ppeak
            print(f"global parallel-comp: {g_pcomp:g}% blend (density + kept punch)")

        # master soft-clip: rounds transient peaks BEFORE the limiter, so the limiter
        # rides gain far less (less pump) and inter-sample overshoot is tamed. Level
        # tool, not tone — NOT gated by --dry.
        if args.clip > 0:
            region = apply_softclip(region, sr_out, args.clip)
            print(f"master soft-clip: {args.clip:g}% drive (peaks shaved before limiter)")

        # master limiter: LAST bus link (after all creative FX + soft-clip), the
        # loudness/density lever. NOT gated by --dry — shapes level, not tone.
        if args.limit > 0:
            region = apply_limiter(region, sr_out, args.limit)
            print(f"master limiter: {args.limit:g}% drive (crest crushed, "
                  f"-> louder loudnorm target reachable)")

        if (cutting or g_sat > 0 or len(gchain) or g_exc > 0 or g_pcomp > 0
                or args.clip > 0 or args.limit > 0):
            master_src = os.path.join(tmp, "master_src.wav")
            sf.write(master_src, region, sr_out, subtype="PCM_24")
        else:
            master_src = master_wav

        if args.no_loudnorm:
            master_loud = master_src
            print("loudness: skipped (--no-loudnorm)")
        else:
            master_loud = os.path.join(tmp, "master_loud.wav")
            loudnorm_wav(master_src, master_loud, args.lufs, sr_out, two_pass=cutting)
            scope = "cut region, 2-pass linear" if cutting else "full master"
            print(f"loudness-normalized to {args.lufs} LUFS ({scope})")

        if args.gain:
            print(f"output gain: {args.gain:+.1f} dB")

        # ---- 7: final encode (fades on the output clock; output starts at 0) ----
        vfade, af = fade_af_vf(out_dur, fade, args.gain)
        if video is None:
            # audio-only: master_loud is already the cut region (or full master)
            run(["ffmpeg", "-y", "-i", master_loud, *af,
                 "-ar", str(sr_out), "-c:a", "pcm_s24le", out])
            print(f"\nDONE (audio only) -> {out}")
        else:
            venc, vpre = video_encode_args(video, keep_hdr=args.keep_hdr)
            # tone-mapping (vpre non-empty) requires a re-encode, so it forces the
            # encode path even with no cut/fade.
            needs_encode = cutting or fade > 0 or bool(vpre)
            if needs_encode:
                vlist = vpre + vfade
                vf = ["-vf", ",".join(vlist)] if vlist else []
                if vpre:
                    print("video: HDR source tone-mapped -> Rec.709 SDR (IG-safe)")
            else:
                venc, vf = ["-c:v", "copy"], []
            extra = ["-movflags", "+faststart"]   # always: IG streams best faststart
            if cutting:
                # audio is pre-cut (starts at 0); frame-accurate video via INPUT
                # seek from eff_start, both streams then aligned from output 0.
                cmd = ["ffmpeg", "-y", "-ss", f"{eff_start}", "-i", video,
                       "-i", master_loud, "-t", f"{out_dur}",
                       "-map", "0:v:0", "-map", "1:a:0", *vf, *af,
                       *venc, "-c:a", "aac", "-b:a", "320k", *extra, "-shortest", out]
            else:
                # no cut: position the full master onto the camera clock in the mux.
                pre_in = ["-itsoffset", f"{offset}"] if offset >= 0 else ["-ss", f"{-offset}"]
                cmd = ["ffmpeg", "-y", "-i", video, *pre_in, "-i", master_loud,
                       "-map", "0:v:0", "-map", "1:a:0", *vf, *af,
                       *venc, "-c:a", "aac", "-b:a", "320k", *extra, "-shortest", out]
            run(cmd)
            print(f"\nDONE -> {out}")
    finally:
        if not args.keep_temp:
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            print(f"temp kept: {tmp}")


if __name__ == "__main__":
    main()
