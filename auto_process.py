#!/usr/bin/env python3
"""auto_process.py — turn a video + N audio tracks into a synced, effected clip.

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
    2. per-track effect chain                (optional EQ preset at the head, then
                                               compress / chorus / delay / reverb, each a percent knob)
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
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

import numpy as np
import soundfile as sf
import pyloudnorm as pyln
from pedalboard import (Pedalboard, Compressor, Chorus, Delay, Reverb, Gain,
                        PeakFilter, HighShelfFilter, LowShelfFilter,
                        HighpassFilter, LowpassFilter)

EQ_PRESET_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "eq-presets")
CONFIG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "configs")
CONFIG_AUTONAME = "autoproc.json"   # a config JSON by this name in song_dir is auto-loaded

VIDEO_EXTS = (".mov", ".mp4", ".m4v", ".mkv", ".avi")
OUTPUT_EXTS = (".mp4", ".wav")
OUTPUT_MARKER = "_master"   # every render carries this in its stem — tool output, never input


def is_own_output(name):
    """True for a previous run's output: a .mp4/.wav whose stem holds the _master marker.
    Matches the plain name and any config/sgpt suffix or -N collision tag (foo_master_x-2.mp4)."""
    stem, ext = os.path.splitext(name.lower())
    return ext in OUTPUT_EXTS and OUTPUT_MARKER in stem


# ------------------------------------------------------------------ discovery
def discover(song_dir):
    """Scan song_dir -> (videos, wavs) sorted lists. Counts are validated by the caller,
    which may also override the video with --video and bind wavs via a config's tracks[]."""
    entries = sorted(os.listdir(song_dir))
    wavs, videos = [], []
    for e in entries:
        p = os.path.join(song_dir, e)
        if not os.path.isfile(p):
            continue
        low = e.lower()
        if is_own_output(low):   # skip a previous run's output
            continue
        if low.endswith(".wav"):
            wavs.append(p)
        elif low.endswith(VIDEO_EXTS):
            videos.append(p)
    return videos, wavs


# ------------------------------------------------------------------ dsp helpers
def peak_normalize(audio, target_dbfs):
    """Scale so the loudest sample sits at target_dbfs (rescues 32-bit float clipping)."""
    peak = float(np.max(np.abs(audio)))
    if peak <= 0.0:
        return audio
    target_lin = 10.0 ** (target_dbfs / 20.0)
    return audio * (target_lin / peak)


def lufs(audio, sr):
    """Integrated loudness (BS.1770, LUFS). May be -inf for near-silent audio."""
    return float(pyln.Meter(sr).integrated_loudness(audio.astype(np.float64)))


def _mono(audio):
    """Sum to a 1-D float array for correlation."""
    if audio.ndim == 1:
        return audio.astype(np.float64)
    return audio.mean(axis=1).astype(np.float64)


def find_track_offset(a, b, sr, max_lag_s=5.0):
    """Sample lag between two takes of the same performance, for `align_tracks`.

    The mics are armed at slightly different times. Returns the shift needed to make
    them coincide:
        lag > 0  =>  b is late  (trim b's head by lag)
        lag < 0  =>  a is late  (trim a's head by -lag)
    FFT cross-correlation (fast for full-length tracks); |correlation| is used
    because two nearby mics can capture inverted polarity. The search is capped
    at +/-max_lag_s so distant musical self-similarity can't produce a bogus peak.
    """
    am, bm = _mono(a), _mono(b)
    n = min(len(am), len(bm))
    am, bm = am[:n] - am[:n].mean(), bm[:n] - bm[:n].mean()

    N = 1 << ((2 * n - 1).bit_length())
    corr = np.fft.irfft(np.fft.rfft(am, N) * np.conj(np.fft.rfft(bm, N)), N)
    # reorder to lags [-(n-1) .. (n-1)]; corr[k] peaks when am[t+k] ~ bm[t]
    corr = np.concatenate([corr[-(n - 1):], corr[:n]])
    lags = np.arange(-(n - 1), n)

    max_lag = int(max_lag_s * sr)
    mask = np.abs(lags) <= max_lag
    k = int(lags[mask][np.argmax(np.abs(corr[mask]))])
    # corr peak sits at k; aligning wants +lag => trim b, so the shift is -k
    return -k


def align_tracks(tracks, primary, sr, args):
    """Trim each track's head so all takes start together, referenced to the primary.

    For every non-primary track, find_track_offset(primary, track) gives the sample lag
    (>0 => that track is late vs the primary). The primary sits at lag 0; each track is
    then head-trimmed by (its lag) minus (the earliest lag across the set) so the whole
    group shares a start. Reduces to the old two-track head-trim for N=2. `--track-offset`
    (2-track only, guarded by the caller) forces the single non-primary lag manually.
    Mutates each tr["audio"] in place; prints one line per non-primary track.
    """
    manual = args.track_offset is not None
    lags = {id(primary): 0}
    for tr in tracks:
        if tr is primary:
            continue
        if manual:
            lag = int(round(args.track_offset * sr))
            src = "manual"
        else:
            lag = find_track_offset(primary["audio"], tr["audio"], sr)
            src = "auto"
        off_s = lag / sr
        label = f"track{tr['idx']} ({os.path.basename(tr['path'])})"
        if abs(off_s) > args.max_track_offset:
            print(f"track-align: {label} {src} offset {off_s:+.3f}s exceeds "
                  f"--max-track-offset {args.max_track_offset}s -> NOT shifted")
            lag = 0
        else:
            print(f"track-align: {label} {src} offset {off_s:+.3f}s -> aligned")
        lags[id(tr)] = lag
    head = -min(lags.values())
    for tr in tracks:
        trim = lags[id(tr)] + head
        if trim > 0:
            tr["audio"] = tr["audio"][trim:]
    if head > 0:
        print(f"track-align: primary head trimmed {head / sr:.3f}s "
              "(a track started earlier)")


def load_eq_preset(path_or_name):
    """Resolve an EQ preset (file path or bare name from eq-presets/) -> list of pedalboard filters.

    Preset is JSON: {"bands": [{"type", "freq_hz", "gain_db"?, "q"?}, ...]}.
    type in highpass|lowpass|low_shelf|high_shelf|peak. highpass/lowpass are first-order
    and take ONLY the cutoff frequency; shelves/peaks take gain_db + q (q default 0.707).
    Shelf/peak bands at gain_db == 0 are skipped (a flat template is inert).
    """
    path = path_or_name
    if not os.path.isfile(path):
        name = os.path.basename(path_or_name)
        if not name.endswith(".eq.json"):
            name += ".eq.json"
        path = os.path.join(EQ_PRESET_DIR, name)
    if not os.path.isfile(path):
        sys.exit(f"error: EQ preset not found: {path_or_name} (looked in {EQ_PRESET_DIR})")

    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        sys.exit(f"error: cannot read EQ preset {path}: {e}")

    filters = []
    for i, band in enumerate(data.get("bands", [])):
        btype = band.get("type")
        freq = band.get("freq_hz")
        if freq is None:
            sys.exit(f"error: EQ preset {path} band {i}: missing freq_hz")
        gain = float(band.get("gain_db", 0.0))
        q = float(band.get("q", 0.707))
        if btype == "highpass":
            filters.append(HighpassFilter(cutoff_frequency_hz=freq))
        elif btype == "lowpass":
            filters.append(LowpassFilter(cutoff_frequency_hz=freq))
        elif btype in ("low_shelf", "high_shelf", "peak"):
            if gain == 0.0:
                continue                       # flat band -> no-op, skip
            cls = {"low_shelf": LowShelfFilter, "high_shelf": HighShelfFilter,
                   "peak": PeakFilter}[btype]
            filters.append(cls(cutoff_frequency_hz=freq, gain_db=gain, q=q))
        else:
            sys.exit(f"error: EQ preset {path} band {i}: unknown type {btype!r} "
                     "(use highpass|lowpass|low_shelf|high_shelf|peak)")
    return filters


def build_chain(reverb, delay, chorus, compress, eq_filters=()):
    """Percent knobs (0..100) -> pedalboard chain. 0 => effect omitted.

    eq_filters (from load_eq_preset) are prepended at the head, before the compressor —
    corrective/tonal EQ before dynamics.
    """
    plugins = list(eq_filters)
    if compress > 0:
        p = compress / 100.0
        # more percent -> harder ratio + a touch of makeup gain to hold level
        plugins.append(Compressor(threshold_db=-18.0, ratio=1.0 + 3.0 * p,
                                   attack_ms=5.0, release_ms=120.0))
        plugins.append(Gain(gain_db=2.0 * p))
    if chorus > 0:
        p = chorus / 100.0
        plugins.append(Chorus(rate_hz=1.0, depth=0.4, centre_delay_ms=7.0,
                              feedback=0.0, mix=p))
    if delay > 0:
        p = delay / 100.0
        plugins.append(Delay(delay_seconds=0.28, feedback=0.35, mix=p))
    if reverb > 0:
        p = reverb / 100.0
        plugins.append(Reverb(room_size=0.6, damping=0.4, wet_level=p, dry_level=1.0 - p))
    return Pedalboard(plugins)


def to_stereo(audio):
    """Return an (n, 2) float array regardless of mono/stereo input."""
    if audio.ndim == 1:
        return np.stack([audio, audio], axis=1)
    if audio.shape[1] == 1:
        return np.repeat(audio, 2, axis=1)
    return audio[:, :2]


# ------------------------------------------------------------------ ffmpeg glue
def run(cmd, **kw):
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kw)


def make_proxy(src, dst):
    """Light 8 kHz mono proxy for cross-correlation."""
    run(["ffmpeg", "-y", "-i", src, "-vn", "-ac", "1", "-ar", "8000", dst])


def media_duration(path):
    """Container duration in seconds via ffprobe."""
    r = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", path])
    return float(r.stdout.strip())


def video_encode_args(video):
    """Re-encode settings that preserve the source look. A 10-bit HLG/HDR iPhone
    HEVC clip -> libx265 + hvc1 tag, carrying its color metadata over, so the
    output isn't washed out on playback; anything else -> plain 8-bit libx264 SDR."""
    r = run(["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=pix_fmt,color_primaries,color_transfer,color_space",
             "-of", "json", video])
    st = (json.loads(r.stdout).get("streams") or [{}])[0]
    pix = st.get("pix_fmt", "") or ""
    if "10" in pix or "12" in pix:               # 10/12-bit -> keep HDR path
        enc = ["-c:v", "libx265", "-preset", "medium", "-crf", "20", "-tag:v", "hvc1"]
        for key, flag in (("color_primaries", "-color_primaries"),
                          ("color_transfer", "-color_trc"),
                          ("color_space", "-colorspace")):
            val = st.get(key)
            if val and val not in ("unknown", "N/A"):
                enc += [flag, val]
        return enc
    return ["-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p"]


def slice_pad(mix, start_s, end_s, sr):
    """Return mix[start_s:end_s] (seconds), zero-padded when the window runs off
    either end. Used to carve the kept region out of the master on its OWN clock
    before loudnorm, so the loudness target lands on the CUT, not the whole song."""
    a = int(round(start_s * sr))
    b = int(round(end_s * sr))
    out = np.zeros((max(b - a, 0), mix.shape[1]), dtype=mix.dtype)
    src_a, src_b = max(a, 0), min(b, len(mix))
    if src_b > src_a:
        out[src_a - a: src_b - a] = mix[src_a:src_b]
    return out


def loudnorm_wav(src, dst, target, sr, two_pass):
    """loudnorm `src` -> `dst` (24-bit wav) at `target` LUFS, TP -1 dBTP.

    two_pass=True runs the LINEAR two-pass path (measure, then a static gain) so
    the output lands within ~0.1 dB of target — used for CUT clips, where hitting
    the number is the whole point and single-pass dynamic loudnorm can drift a dB+
    on wide-dynamics material. two_pass=False is the original single dynamic pass
    (kept for the full-length master — no change to existing outputs)."""
    flt = f"loudnorm=I={target}:TP=-1.0:LRA=11"
    if two_pass:
        r = run(["ffmpeg", "-i", src, "-af", flt + ":print_format=json",
                 "-f", "null", "-"])
        m = re.search(r"\{[\s\S]*\}", r.stderr)
        if m:
            try:
                d = json.loads(m.group(0))
                flt = (f"{flt}:measured_I={d['input_i']}:measured_TP={d['input_tp']}"
                       f":measured_LRA={d['input_lra']}:measured_thresh={d['input_thresh']}"
                       f":offset={d['target_offset']}:linear=true")
            except (ValueError, KeyError):
                pass                              # fall back to single dynamic pass
    run(["ffmpeg", "-y", "-i", src, "-af", flt,
         "-ar", str(sr), "-c:a", "pcm_s24le", dst])


def fade_af_vf(out_dur, fade, gain):
    """Fade filters on the OUTPUT clock (output starts at 0): fade-in at st=0,
    fade-out at st=out_dur-fade. Returns (vf_args, af_args); `gain` (--gain dB) is
    the LAST link of the SAME -af chain — a second -af would silently win and drop
    the afade."""
    vf, af_chain = [], []
    if fade > 0:
        fo = out_dur - fade
        vf = ["-vf", f"fade=t=in:st=0:d={fade},fade=t=out:st={fo}:d={fade}"]
        af_chain = [f"afade=t=in:st=0:d={fade}", f"afade=t=out:st={fo}:d={fade}"]
    if gain:
        af_chain.append(f"volume={gain}dB")
    af = ["-af", ",".join(af_chain)] if af_chain else []
    return vf, af


def parse_timecode(s):
    """argparse type: accept plain seconds ('75', '75.5') or a clock form
    '[hh:]mm:ss' ('1:15', '01:15', '1:02:03'; last field may be fractional).
    Players show mm:ss while scrubbing, so cut times take either."""
    s = s.strip()
    if ":" not in s:
        try:
            return float(s)
        except ValueError:
            raise argparse.ArgumentTypeError(f"invalid time '{s}' (use seconds or [hh:]mm:ss)")
    parts = s.split(":")
    if len(parts) > 3:
        raise argparse.ArgumentTypeError(f"invalid time '{s}' (too many ':' fields; max hh:mm:ss)")
    try:
        vals = [float(p) for p in parts]
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid time '{s}' (use seconds or [hh:]mm:ss)")
    total = 0.0
    for v in vals:                       # fold [hh,]mm,ss into seconds (base 60)
        total = total * 60.0 + v
    return total


def _log_cut(cutting, start, end, fade):
    fade_note = f"{fade:g}s" if fade > 0 else "off"
    if cutting:
        print(f"cut: {start:.2f}s -> {end:.2f}s ({end - start:.2f}s), fades {fade_note}")
    else:
        print(f"cut: none (full length), fades {fade_note}")


# ------------------------------------------------------------------ output naming
def _fmt_num(v):
    """1500 -> '1500', 1.5 -> '1.5', -3.25 -> '3.25' (sign dropped; slug tokens carry it)."""
    v = abs(v)
    if float(v).is_integer():
        return str(int(v))
    return f"{v:.2f}".rstrip("0").rstrip(".")


def config_slug(args, tracks):
    """Deterministic kebab-case slug of only the non-default audio-config knobs, so a
    plain run stays a clean `_master` and a tweaked run's filename documents the tweak.
    Per-track tokens are keyed by 1-based track index (t2bal90, t1eq-guitar-lead).
    No network/API call -- always available, used as the --suffix sgpt fallback too."""
    parts = []
    for name, default in (("reverb", 0.0), ("delay", 0.0), ("chorus", 0.0), ("compress", 0.0)):
        v = getattr(args, name)
        if v != default:
            parts.append(f"{name[:3]}{_fmt_num(v)}")
    for tr in tracks:
        i, spec = tr["idx"], tr["spec"]
        for name in ("reverb", "delay", "chorus", "compress"):
            if name in spec:
                parts.append(f"t{i}{name[:3]}{_fmt_num(spec[name])}")
        if spec.get("eq"):
            parts.append(f"t{i}eq-{os.path.splitext(os.path.basename(spec['eq']))[0]}")
        if "balance" in spec and spec["balance"] != 100.0:
            parts.append(f"t{i}bal{_fmt_num(spec['balance'])}")
    if args.no_eq:
        parts.append("noeq")
    if args.dry:
        parts.append("dry")
    if args.no_loudnorm:
        parts.append("noln")
    elif args.lufs != -14.0:
        parts.append(f"lufs{_fmt_num(args.lufs)}")
    if args.gain:
        parts.append(f"gain{_fmt_num(args.gain)}")
    if args.headroom_db != -3.0:
        parts.append(f"hr{_fmt_num(args.headroom_db)}")
    if args.no_track_align:
        parts.append("notrkalign")
    if args.no_sync:
        parts.append("nosync")
    if args.cut_start is not None or args.cut_end is not None:
        parts.append("cut")
    if args.fade is not None and args.fade != 0.75:   # 0.75 is the implicit cutting default
        parts.append(f"fade{_fmt_num(args.fade)}")
    return "-".join(parts)[:40].rstrip("-")           # 40-char cap may sever mid-token


def sgpt_slug(args, tracks):
    """LLM-generated slug via the `sgpt` CLI, describing only the non-default knobs.
    Degrades silently (missing binary, nonzero exit, timeout, empty/unusable reply) --
    caller falls back to config_slug(args, tracks). Never raises."""
    tokens = config_slug(args, tracks)
    if not tokens:
        return ""
    if not shutil.which("sgpt"):
        return ""
    prompt = (
        "Audio master render with these non-default settings: "
        f"{tokens}. Reply with ONLY a 2-4 word kebab-case filename slug describing the "
        "vibe/effect (e.g. warm-wide-reverb). No prose, no punctuation besides hyphens."
    )
    try:
        r = run(["sgpt", "--no-md", "--temperature", "0", prompt], timeout=20)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
        return ""
    slug = re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]", "-", r.stdout.strip().lower())).strip("-")
    return slug[:40]


def unique_path(path):
    """Append -2, -3, ... before the extension until `path` is free. This -- not the
    slug -- is the actual never-overwrite guarantee: slugs can collide, this can't."""
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(f"{stem}-{n}{ext}"):
        n += 1
    return f"{stem}-{n}{ext}"


def find_sync_offset(video, master_wav, tmp):
    """Return seconds to shift master relative to the video (+ = delay master)."""
    from audio_offset_finder.audio_offset_finder import find_offset_between_files
    cam = os.path.join(tmp, "camera_proxy.wav")
    mas = os.path.join(tmp, "master_proxy.wav")
    make_proxy(video, cam)
    make_proxy(master_wav, mas)
    # file1 = camera, file2 = master -> time_offset positive means master starts later
    res = find_offset_between_files(cam, mas)
    return float(res["time_offset"]), float(res["standard_score"])


# ------------------------------------------------------------------ config file
# JSON processing-config -> argparse defaults. Mirrors the eq-preset pattern:
# resolve a bare name against configs/ or take a literal path, load JSON, validate,
# hand back a {dest: value} dict for ap.set_defaults(). Explicit CLI flags still win
# (they override the injected defaults); config booleans are one-way, like the flags.
CONFIG_NUM_KEYS = ("reverb", "delay", "chorus", "compress", "lufs", "gain",
                   "headroom_db", "track_offset", "max_track_offset", "offset",
                   "min_score", "fade")
CONFIG_BOOL_KEYS = ("no_eq", "dry", "no_loudnorm", "no_track_align", "no_sync")
CONFIG_TIME_KEYS = ("cut_start", "cut_end")
CONFIG_TRACK_NUM_KEYS = ("reverb", "delay", "chorus", "compress")


def resolve_config_path(path_or_name):
    """--config value -> an existing file path. Literal path first; else a bare name
    (+ .cfg.json if missing) joined against CONFIG_DIR. sys.exit if not found."""
    path = path_or_name
    if not os.path.isfile(path):
        name = os.path.basename(path_or_name)
        if not name.endswith(".cfg.json"):
            name += ".cfg.json"
        path = os.path.join(CONFIG_DIR, name)
    if not os.path.isfile(path):
        sys.exit(f"error: config not found: {path_or_name} (looked in {CONFIG_DIR})")
    return path


def _cfg_num(path, key, v):
    """Config value -> float, rejecting bool (bool is an int subclass)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        sys.exit(f"error: config {path}: {key} must be a number, got {v!r}")
    return float(v)


def _cfg_track(path, idx, obj):
    """One config tracks[] entry -> validated spec dict (only keys present are kept).
    Effect knobs + balance -> float; eq/name -> str; primary -> bool; '_'-prefixed keys
    are ignored annotations. balance is a positive percent of the primary's loudness."""
    if not isinstance(obj, dict):
        sys.exit(f"error: config {path}: tracks[{idx}] must be an object")
    spec = {}
    for k, v in obj.items():
        if k.startswith("_"):
            continue
        if k in CONFIG_TRACK_NUM_KEYS:
            spec[k] = _cfg_num(path, f"tracks[{idx}].{k}", v)
        elif k == "balance":
            b = _cfg_num(path, f"tracks[{idx}].balance", v)
            if b <= 0:
                sys.exit(f"error: config {path}: tracks[{idx}].balance must be a "
                         f"positive percent, got {v!r}")
            spec["balance"] = b
        elif k == "eq":
            if not isinstance(v, str):
                sys.exit(f"error: config {path}: tracks[{idx}].eq must be an eq-preset "
                         f"name or path (string), got {v!r}")
            spec["eq"] = v
        elif k == "name":
            if not isinstance(v, str):
                sys.exit(f"error: config {path}: tracks[{idx}].name must be a file "
                         f"path or name (string), got {v!r}")
            spec["name"] = v
        elif k == "primary":
            if not isinstance(v, bool):
                sys.exit(f"error: config {path}: tracks[{idx}].primary must be true/false, got {v!r}")
            spec["primary"] = v
        else:
            sys.exit(f"error: config {path}: tracks[{idx}]: unknown key {k!r} "
                     "(use name|primary|balance|reverb|delay|chorus|compress|eq)")
    return spec


def load_config(path):
    """Config JSON -> (defaults {argparse dest: value}, tracks [spec dict]), fully
    validated. All errors exit via sys.exit('error: config <path>: ...'). Ignores
    top-level 'name' as the output basename and any '_'-prefixed key (annotations)."""
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        sys.exit(f"error: cannot read config {path}: {e}")
    if not isinstance(data, dict):
        sys.exit(f"error: config {path}: top level must be a JSON object")

    valid = (set(CONFIG_NUM_KEYS) | set(CONFIG_BOOL_KEYS) | set(CONFIG_TIME_KEYS)
             | {"name", "suffix", "tracks"})
    out = {}
    tracks = []
    for key, v in data.items():
        if key.startswith("_"):
            continue
        if key in ("track1", "track2"):      # migration hint for the old schema
            sys.exit(f"error: config {path}: 'track1'/'track2' sections were replaced by "
                     "a 'tracks' array of track objects — see configs/template.cfg.json")
        if key == "balance":
            sys.exit(f"error: config {path}: top-level 'balance' moved into a track entry: "
                     '"tracks": [{...}, {"balance": N}] (percent of the primary track\'s loudness)')
        if key == "tracks":
            if not isinstance(v, list):
                sys.exit(f"error: config {path}: tracks must be an array of track objects")
            tracks = [_cfg_track(path, i, obj) for i, obj in enumerate(v)]
        elif key == "name":                  # -> output basename (dest 'name')
            if not isinstance(v, str):
                sys.exit(f"error: config {path}: name must be a string, got {v!r}")
            out["name"] = v
        elif key in CONFIG_NUM_KEYS:
            out[key] = _cfg_num(path, key, v)
        elif key in CONFIG_BOOL_KEYS:
            if not isinstance(v, bool):
                sys.exit(f"error: config {path}: {key} must be true/false, got {v!r}")
            out[key] = v
        elif key in CONFIG_TIME_KEYS:
            if isinstance(v, bool) or not isinstance(v, (int, float, str)):
                sys.exit(f"error: config {path}: {key} must be seconds or [hh:]mm:ss, got {v!r}")
            if isinstance(v, str):
                try:
                    out[key] = parse_timecode(v)
                except argparse.ArgumentTypeError as e:
                    sys.exit(f"error: config {path}: {key}: {e}")
            else:
                out[key] = float(v)
        elif key == "suffix":
            if v not in ("config", "sgpt", "none"):
                sys.exit(f"error: config {path}: suffix must be config|sgpt|none, got {v!r}")
            out[key] = v
        else:
            sys.exit(f"error: config {path}: unknown key {key!r} "
                     f"(valid: {', '.join(sorted(valid))})")
    return out, tracks


# ------------------------------------------------------------------ track binding
def bind_tracks(cfg_tracks, wavs_d, song_dir, cfg_path):
    """Resolve config tracks[] + discovered .wav files -> (ordered tracks, primary).

    Each bound track is {"idx": 1-based, "path": abspath, "spec": {...}, "primary": bool}.
    Named entries claim a matching file; unnamed entries bind positionally to the remaining
    sorted wavs; any leftover wavs become default (empty-spec) tracks. Exactly one primary
    (config primary:true, else the first bound track); balance on the primary is an error.
    All failures exit via sys.exit('error: ...')."""
    cfg_dir = os.path.dirname(cfg_path) if cfg_path else None
    pool = list(wavs_d)                        # unclaimed discovered wavs, in sorted order
    claimed = {}                              # realpath -> config idx, for dup detection

    def _resolve_name(idx, name):
        tried = []
        if os.path.isabs(name):               # a. literal absolute path
            tried.append(name)
            if os.path.isfile(name):
                return os.path.abspath(name)
        want = name if name.lower().endswith(".wav") else name + ".wav"
        for w in pool:                        # b. basename match among discovered wavs
            if os.path.basename(w) == want:
                return w
        if song_dir:                          # c. relative to song_dir
            cand = os.path.join(song_dir, want)
            tried.append(cand)
            if os.path.isfile(cand):
                return os.path.abspath(cand)
        if cfg_dir:                           # d. relative to the config file's directory
            cand = os.path.join(cfg_dir, want)
            tried.append(cand)
            if os.path.isfile(cand):
                return os.path.abspath(cand)
        hint = ", ".join(tried) or "no basename match among discovered wavs"
        sys.exit(f"error: config {cfg_path}: tracks[{idx}]: track file not found: "
                 f"{name} (tried: {hint})")

    resolved = []                             # [spec, path] in config-array order
    unnamed = []                              # (config idx, resolved-list index)
    for i, spec in enumerate(cfg_tracks):
        if "name" in spec:
            path = _resolve_name(i, spec["name"])
            rp = os.path.realpath(path)
            if rp in claimed:
                sys.exit(f"error: config {cfg_path}: tracks[{i}] and tracks[{claimed[rp]}] "
                         f"resolve to the same file: {path}")
            claimed[rp] = i
            if path in pool:
                pool.remove(path)
            resolved.append([spec, path])
        else:
            resolved.append([spec, None])     # filled by the positional pass
            unnamed.append((i, len(resolved) - 1))

    if len(unnamed) > len(pool):
        where = song_dir or "(no song_dir given)"
        sys.exit(f"error: {len(unnamed)} config track entr"
                 f"{'y' if len(unnamed) == 1 else 'ies'} without 'name' but only "
                 f"{len(pool)} unclaimed .wav file(s) in {where}")
    for (i, ri), w in zip(unnamed, pool):
        resolved[ri][1] = w
    pool = pool[len(unnamed):]                # leftovers not consumed positionally
    for w in pool:                            # extras processed with default (global) knobs
        resolved.append([{}, w])

    tracks = [{"idx": n, "path": path, "spec": spec, "primary": bool(spec.get("primary"))}
              for n, (spec, path) in enumerate(resolved, 1)]
    if len(tracks) < 2:
        sys.exit(f"error: need at least 2 tracks, got {len(tracks)}")

    primaries = [t for t in tracks if t["primary"]]
    if len(primaries) > 1:
        sys.exit(f"error: config {cfg_path}: more than one track marked primary")
    if primaries:
        primary, why = primaries[0], "marked primary in config"
    else:
        primary, why = tracks[0], "default: first track"
        primary["primary"] = True

    for t in tracks:
        if t["primary"] and "balance" in t["spec"]:
            sys.exit(f"error: config {cfg_path}: 'balance' on the primary track "
                     f"(track{t['idx']}) is meaningless (balance is percent of the "
                     "primary's loudness); remove it or mark another track primary")

    print(f"track order: track{primary['idx']} is primary ({why})")
    return tracks, primary


# ------------------------------------------------------------------ main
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
    ap.add_argument("--no-eq", action="store_true",
                    help="bypass EQ on every track even if a config sets per-track EQ presets")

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
        if args.dry and name in ("reverb", "delay", "chorus", "compress"):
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

        # ---- 2: per-track effect chain (EQ presets at the head, then creative effects) ----
        for tr in tracks:
            spec = tr["spec"]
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
            print(f"  track{tr['idx']}: eq={eq_note} "
                  f"reverb={knob(spec,'reverb'):g} "
                  f"delay={knob(spec,'delay'):g} "
                  f"chorus={knob(spec,'chorus'):g} "
                  f"compress={knob(spec,'compress'):g}")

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
            if args.no_sync:
                print("sync: skipped (--no-sync)")
            elif args.offset is not None:
                offset = args.offset
                print(f"sync: manual offset {offset:+.3f}s")
            else:
                offset, score = find_sync_offset(video, master_wav, tmp)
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
        g = (0.0, 0.0, 0.0, 0.0) if args.dry \
            else (args.reverb, args.delay, args.chorus, args.compress)
        gchain = build_chain(*g)
        if len(gchain):
            region = to_stereo(gchain(region, sr_out))
            gpeak = float(np.max(np.abs(region)))
            if gpeak > 0.99:
                region *= 0.99 / gpeak
            print(f"global bus FX: reverb={g[0]:g} delay={g[1]:g} "
                  f"chorus={g[2]:g} compress={g[3]:g}")

        if cutting or len(gchain):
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
        vf, af = fade_af_vf(out_dur, fade, args.gain)
        if video is None:
            # audio-only: master_loud is already the cut region (or full master)
            run(["ffmpeg", "-y", "-i", master_loud, *af,
                 "-ar", str(sr_out), "-c:a", "pcm_s24le", out])
            print(f"\nDONE (audio only) -> {out}")
        else:
            needs_encode = cutting or fade > 0
            venc = video_encode_args(video) if needs_encode else ["-c:v", "copy"]
            extra = ["-movflags", "+faststart"] if needs_encode else []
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
