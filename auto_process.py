#!/usr/bin/env python3
"""auto_process.py — turn a video + two audio tracks into a synced, effected clip.

Inputs can come from a "song directory" (auto-discovered) OR be named explicitly with
--track1 / --track2 / --video. Explicit flags override discovery. The video is OPTIONAL:
with a video the output is a synced .mp4; with no video (none in the dir, or --no-video,
or explicit tracks without --video) the output is the mastered .wav only.

    <song-dir>/
        <name>.MOV | .mp4 ...          up to one video (holds camera reference audio)
        <track A>.wav                  32-bit float, mono or stereo
        <track B>.wav                  32-bit float, mono or stereo

    # or explicit, no directory needed:
    auto_process.py --track1 lead.wav --track2 harmony.wav [--video clip.mov]

Pipeline:
    1. rescue-clip normalize each track      (32-bit float peaks > 0 dBFS are pulled back)
    1b. inter-track align                     (cross-correlation; the two mics are armed at
                                               slightly different times -> trim the late one)
    2. per-track effect chain                (optional EQ preset at the head, then
                                               compress / chorus / delay / reverb, each a percent knob)
    3. LUFS-match + balance, then mix        (--balance sets track2 loudness as %% of track1,
                                               psychoacoustic dB; both then LUFS-matched to a
                                               common working level before mixing. Because this
                                               runs AFTER the effect chain, per-track EQ boosts/cuts
                                               are auto-compensated in level — EQ freely without
                                               disturbing --balance)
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

Every effect is a percent (0 = bypass, 100 = full). Global flags set both tracks;
--t1-* / --t2-* override a single track. Track 1 / Track 2 = the two .wav files sorted
by filename.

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
    which may also override any of these with explicit --video / --track1 / --track2."""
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


def classify_tracks(wavs):
    """Folder-mode ordering -> (primary, secondary, how).

    If exactly one .wav is named *primary* and one *secondary* (case-insensitive, substring
    of the stem), assign those roles explicitly. Otherwise fall back to filename sort
    (first = primary), preserving old behavior.
    """
    def stem(w):
        return os.path.splitext(os.path.basename(w))[0].lower()
    prim = [w for w in wavs if "primary" in stem(w)]
    sec = [w for w in wavs if "secondary" in stem(w)]
    if len(prim) == 1 and len(sec) == 1 and prim[0] != sec[0]:
        return prim[0], sec[0], "named primary/secondary"
    return wavs[0], wavs[1], "sorted by filename (no primary/secondary names)"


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
    """Sample lag between two takes of the same performance, for `align_pair`.

    The two mics are armed at slightly different times. Returns the shift so that
    align_pair(a, b, lag) makes them coincide:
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
    # corr peak sits at k; align_pair wants +lag => trim b, so the shift is -k
    return -k


def align_pair(a, b, lag):
    """Trim the head of whichever track is late so both start together."""
    if lag > 0:
        return a, b[lag:]          # b is late
    if lag < 0:
        return a[-lag:], b         # a is late
    return a, b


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


def config_slug(args):
    """Deterministic kebab-case slug of only the non-default audio-config knobs, so a
    plain run stays a clean `_master` and a tweaked run's filename documents the tweak.
    No network/API call -- always available, used as the --suffix sgpt fallback too."""
    parts = []
    for name, default in (("reverb", 25.0), ("delay", 0.0), ("chorus", 0.0), ("compress", 30.0)):
        v = getattr(args, name)
        if v != default:
            parts.append(f"{name[:3]}{_fmt_num(v)}")
    for t in (1, 2):
        for name in ("reverb", "delay", "chorus", "compress"):
            v = getattr(args, f"t{t}_{name}")
            if v is not None:
                parts.append(f"t{t}{name[:3]}{_fmt_num(v)}")
        eq = getattr(args, f"t{t}_eq")
        if eq:
            parts.append(f"t{t}eq-{os.path.splitext(os.path.basename(eq))[0]}")
    if args.no_eq:
        parts.append("noeq")
    if args.balance != 100.0:
        parts.append(f"bal{_fmt_num(args.balance)}")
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
    return "-".join(parts)[:40]


def sgpt_slug(args):
    """LLM-generated slug via the `sgpt` CLI, describing only the non-default knobs.
    Degrades silently (missing binary, nonzero exit, timeout, empty/unusable reply) --
    caller falls back to config_slug(args). Never raises."""
    tokens = config_slug(args)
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
CONFIG_NUM_KEYS = ("reverb", "delay", "chorus", "compress", "balance", "lufs", "gain",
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


def load_config(path):
    """Config JSON -> {argparse dest: value}, fully validated. All errors exit via
    sys.exit('error: config <path>: ...'). Ignores 'name' and any '_'-prefixed key
    (top level and inside track sections), matching the eq-preset template convention."""
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        sys.exit(f"error: cannot read config {path}: {e}")
    if not isinstance(data, dict):
        sys.exit(f"error: config {path}: top level must be a JSON object")

    valid = (set(CONFIG_NUM_KEYS) | set(CONFIG_BOOL_KEYS) | set(CONFIG_TIME_KEYS)
             | {"name", "suffix", "track1", "track2"})
    out = {}
    for key, v in data.items():
        if key.startswith("_"):
            continue
        if key == "name":                    # -> output basename (dest 'name')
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
        elif key in ("track1", "track2"):
            t = key[-1]
            if not isinstance(v, dict):
                sys.exit(f"error: config {path}: {key} must be an object")
            for tk, tv in v.items():
                if tk == "name" or tk.startswith("_"):
                    continue
                if tk in CONFIG_TRACK_NUM_KEYS:
                    out[f"t{t}_{tk}"] = _cfg_num(path, f"{key}.{tk}", tv)
                elif tk == "eq":
                    if not isinstance(tv, str):
                        sys.exit(f"error: config {path}: {key}.eq must be an eq-preset "
                                 f"name or path (string), got {tv!r}")
                    out[f"t{t}_eq"] = tv
                else:
                    sys.exit(f"error: config {path}: {key}: unknown key {tk!r} "
                             "(use reverb|delay|chorus|compress|eq)")
        else:
            sys.exit(f"error: config {path}: unknown key {key!r} "
                     f"(valid: {', '.join(sorted(valid))})")
    return out


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser(
        description="Sync + master a video with two audio tracks. Effects are percents (0=off,100=full).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("song_dir", nargs="?",
                    help="directory holding up to 1 video + 2 .wav tracks "
                         "(optional if --track1/--track2 given)")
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
    ap.add_argument("--track1", help="primary/reference track (overrides discovery)")
    ap.add_argument("--track2", help="secondary track, scaled by --balance (overrides discovery)")
    ap.add_argument("--video", help="video file to sync+mux against (overrides discovery)")
    ap.add_argument("--no-video", action="store_true",
                    help="force audio-only output (WAV) even if a video is present")

    # global effect knobs (apply to both tracks unless overridden)
    for name, default in (("reverb", 25), ("delay", 0), ("chorus", 0), ("compress", 30)):
        ap.add_argument(f"--{name}", type=float, default=default,
                        help=f"{name} amount %% for both tracks")
    # per-track overrides
    for t in (1, 2):
        for name in ("reverb", "delay", "chorus", "compress"):
            ap.add_argument(f"--t{t}-{name}", type=float, default=None,
                            help=f"override {name} %% for track {t}")
    # per-track EQ presets (path, or a bare name resolved against eq-presets/)
    for t in (1, 2):
        ap.add_argument(f"--t{t}-eq", default=None,
                        help=f"EQ preset for track {t} (file path or name in eq-presets/); "
                             "tonal, unaffected by --dry")
    ap.add_argument("--no-eq", action="store_true",
                    help="bypass EQ on both tracks even if --t1-eq/--t2-eq are given")
    ap.add_argument("--balance", type=float, default=100.0,
                    help="track2 loudness as %% of track1 (LUFS-based, psychoacoustic; "
                         "100=equal, 50=half as loud, >100=louder)")

    ap.add_argument("--dry", action="store_true",
                    help="disable ALL creative effects on both tracks (reverb/delay/chorus/compress); "
                         "level normalize + loudnorm still applied")
    ap.add_argument("--no-loudnorm", action="store_true",
                    help="skip the -14 LUFS loudness pass (keep the raw mix level)")

    ap.add_argument("--no-track-align", action="store_true",
                    help="skip inter-track alignment (mix the two tracks at sample 0)")
    ap.add_argument("--track-offset", type=float, default=None,
                    help="manual inter-track offset in seconds (+ = track2 later); skips auto-detect")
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
    if args.config:
        cfg_path = resolve_config_path(args.config)
    elif args.song_dir and os.path.isdir(args.song_dir):
        cand = os.path.join(args.song_dir, CONFIG_AUTONAME)
        if os.path.isfile(cand):
            cfg_path = cand
    if cfg_path:
        ap.set_defaults(**load_config(cfg_path))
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

    # ---- resolve the two tracks (explicit --track1/--track2 override discovery) ----
    if args.track1 or args.track2:
        if not (args.track1 and args.track2):
            sys.exit("error: --track1 and --track2 must both be given")
        wav1, wav2 = os.path.abspath(args.track1), os.path.abspath(args.track2)
    elif song_dir:
        if len(wavs_d) != 2:
            sys.exit(f"error: expected exactly 2 .wav tracks in {song_dir}, found "
                     f"{len(wavs_d)}: {[os.path.basename(w) for w in wavs_d]}")
        wav1, wav2, how = classify_tracks(wavs_d)
        print(f"track order: {how}")
    else:
        sys.exit("error: give a song_dir or --track1/--track2")
    for w in (wav1, wav2):
        if not os.path.isfile(w):
            sys.exit(f"error: track not found: {w}")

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
    else:
        base_dir = os.path.dirname(wav1) or "."
        base_name = os.path.splitext(os.path.basename(wav1))[0]
    if args.name:                            # --name / config "name" overrides the derived base
        base_name = args.name
    ext = ".mp4" if video else ".wav"
    if args.out:
        out = args.out                     # explicit path: exact, may overwrite
    else:
        if args.suffix == "none":
            slug = ""
        elif args.suffix == "sgpt":
            slug = sgpt_slug(args) or config_slug(args)   # silent fallback if sgpt unavailable
        else:                               # "config" (default)
            slug = config_slug(args)
        stem = base_name + OUTPUT_MARKER + (f"_{slug}" if slug else "")
        out = unique_path(os.path.join(base_dir, stem + ext))   # never clobber a prior render

    print(f"video : {os.path.basename(video) if video else '(none — audio-only WAV)'}")
    print(f"track1: {os.path.basename(wav1)}")
    print(f"track2: {os.path.basename(wav2)}")

    def knob(track_idx, name, glob):
        if args.dry and name in ("reverb", "delay", "chorus", "compress"):
            return 0.0                       # --dry forces every creative effect off
        v = getattr(args, f"t{track_idx}_{name}")
        return glob if v is None else v

    if args.dry:
        print("effects: DRY (all creative effects disabled)")

    tmp = tempfile.mkdtemp(prefix="autoproc_", dir=song_dir if args.keep_temp else None)
    try:
        # ---- 1: rescue-clip normalize each track ----
        tracks = []
        sr_out = None
        for idx, wav in ((1, wav1), (2, wav2)):
            audio, sr = sf.read(wav, dtype="float32")
            sr_out = sr_out or sr
            if sr != sr_out:
                sys.exit(f"error: sample-rate mismatch ({sr} vs {sr_out}); resample first")
            tracks.append(peak_normalize(audio, args.headroom_db))
        t1, t2 = tracks

        # ---- 1b: inter-track align (mics armed at different times) ----
        if args.no_track_align:
            print("track-align: skipped (--no-track-align)")
        else:
            if args.track_offset is not None:
                lag = int(round(args.track_offset * sr_out))
                src = "manual"
            else:
                lag = find_track_offset(t1, t2, sr_out)
                src = "auto"
            off_s = lag / sr_out
            if abs(off_s) > args.max_track_offset:
                print(f"track-align: {src} offset {off_s:+.3f}s exceeds "
                      f"--max-track-offset {args.max_track_offset}s -> NOT shifted")
            else:
                t1, t2 = align_pair(t1, t2, lag)
                late = "track2" if lag > 0 else ("track1" if lag < 0 else "none")
                print(f"track-align: {src} offset {off_s:+.3f}s -> trimmed {late} head")

        # ---- 2: per-track effect chain (EQ presets at the head, then creative effects) ----
        eq_presets = (args.t1_eq, args.t2_eq)
        wet1, wet2 = None, None
        for idx, audio in ((1, t1), (2, t2)):
            preset = eq_presets[idx - 1]
            if preset and not args.no_eq:
                eq_filters = load_eq_preset(preset)
                eq_note = f"{preset} ({len(eq_filters)} active band(s))"
            else:
                eq_filters = ()
                eq_note = "none (--no-eq)" if (preset and args.no_eq) else "none"
            chain = build_chain(knob(idx, "reverb", args.reverb),
                                knob(idx, "delay", args.delay),
                                knob(idx, "chorus", args.chorus),
                                knob(idx, "compress", args.compress),
                                eq_filters=eq_filters)
            wet = chain(audio, sr_out) if len(chain) else audio
            wet = to_stereo(wet)
            if idx == 1:
                wet1 = wet
            else:
                wet2 = wet
            print(f"  track{idx}: eq={eq_note} "
                  f"reverb={knob(idx,'reverb',args.reverb):g} "
                  f"delay={knob(idx,'delay',args.delay):g} "
                  f"chorus={knob(idx,'chorus',args.chorus):g} "
                  f"compress={knob(idx,'compress',args.compress):g}")

        # ---- 3: LUFS-match both tracks to a common working level, then apply --balance ----
        WORK_LUFS = -18.0
        l1, l2 = lufs(wet1, sr_out), lufs(wet2, sr_out)
        g1_db = 0.0 if not np.isfinite(l1) else (WORK_LUFS - l1)
        g2_db = 0.0 if not np.isfinite(l2) else (WORK_LUFS - l2)
        balance_db = 10.0 * np.log2(max(args.balance, 1e-6) / 100.0)
        g2_db += balance_db
        wet1 = wet1 * (10.0 ** (g1_db / 20.0))
        wet2 = wet2 * (10.0 ** (g2_db / 20.0))
        print(f"  track1: {l1:.1f} LUFS -> {g1_db:+.1f} dB")
        print(f"  track2: {l2:.1f} LUFS -> {g2_db:+.1f} dB "
              f"({balance_db:+.1f} dB balance, {args.balance:g}%)")

        # ---- 4: mix (align lengths, sum, prevent clip) ----
        rendered = (wet1, wet2)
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
            mix_cut = slice_pad(mix, eff_start - m_off, eff_end - m_off, sr_out)
            master_src = os.path.join(tmp, "master_cut.wav")
            sf.write(master_src, mix_cut, sr_out, subtype="PCM_24")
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
