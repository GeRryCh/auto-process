#!/usr/bin/env python3
"""auto_process.py — turn one video + two audio tracks into a synced, effected clip.

Promised input layout (a "song directory"):

    <song-dir>/
        <name>.MOV | .mp4 | .mp4 ...   exactly one video (holds camera reference audio)
        <track A>.wav                  32-bit float, mono or stereo
        <track B>.wav                  32-bit float, mono or stereo

Pipeline:
    1. rescue-clip normalize each track      (32-bit float peaks > 0 dBFS are pulled back)
    1b. inter-track align                     (cross-correlation; the two mics are armed at
                                               slightly different times -> trim the late one)
    2. per-track effect chain                (compress / chorus / delay / reverb, each a percent knob)
    3. LUFS-match + balance, then mix        (--balance sets track2 loudness as %% of track1,
                                               psychoacoustic dB; both then LUFS-matched to a
                                               common working level before mixing)
    4. loudness-normalize the mix            (ffmpeg loudnorm, default -14 LUFS)
    5. waveform-sync the mix to the video    (BBC audio-offset-finder cross-correlation)
    6. mux                                    (ffmpeg -c:v copy, replaces the camera audio;
                                               --gain dB output gain applied here, post-loudnorm)

Every effect is a percent (0 = bypass, 100 = full). Global flags set both tracks;
--t1-* / --t2-* override a single track. Track 1 / Track 2 = the two .wav files sorted
by filename.

Refs (see auto-process/*.md):
  * effects & normalize  -> pedalboard (Spotify) + ffmpeg loudnorm
  * waveform sync        -> audio-offset-finder (BBC) cross-correlation, ffmpeg mux
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile

import numpy as np
import soundfile as sf
import pyloudnorm as pyln
from pedalboard import Pedalboard, Compressor, Chorus, Delay, Reverb, Gain

VIDEO_EXTS = (".mov", ".mp4", ".m4v", ".mkv", ".avi")
OUTPUT_SUFFIX = "_master.mp4"   # tool's own outputs — never treated as inputs


# ------------------------------------------------------------------ discovery
def discover(song_dir):
    """Find exactly one video + two .wav tracks in song_dir."""
    entries = sorted(os.listdir(song_dir))
    wavs, videos = [], []
    for e in entries:
        p = os.path.join(song_dir, e)
        if not os.path.isfile(p):
            continue
        low = e.lower()
        if low.endswith(OUTPUT_SUFFIX):   # skip a previous run's output
            continue
        if low.endswith(".wav"):
            wavs.append(p)
        elif low.endswith(VIDEO_EXTS):
            videos.append(p)
    if len(videos) != 1:
        sys.exit(f"error: expected exactly 1 video in {song_dir}, found {len(videos)}: "
                 f"{[os.path.basename(v) for v in videos]}")
    if len(wavs) != 2:
        sys.exit(f"error: expected exactly 2 .wav tracks in {song_dir}, found {len(wavs)}: "
                 f"{[os.path.basename(w) for w in wavs]}")
    return videos[0], wavs[0], wavs[1]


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


def build_chain(reverb, delay, chorus, compress):
    """Percent knobs (0..100) -> pedalboard chain. 0 => effect omitted."""
    plugins = []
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


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser(
        description="Sync + master a video with two audio tracks. Effects are percents (0=off,100=full).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("song_dir", help="directory holding 1 video + 2 .wav tracks")
    ap.add_argument("-o", "--out", help="output mp4 (default <dir>/<dir>_master.mp4)")

    # global effect knobs (apply to both tracks unless overridden)
    for name, default in (("reverb", 25), ("delay", 0), ("chorus", 0), ("compress", 30)):
        ap.add_argument(f"--{name}", type=float, default=default,
                        help=f"{name} amount %% for both tracks")
    # per-track overrides
    for t in (1, 2):
        for name in ("reverb", "delay", "chorus", "compress"):
            ap.add_argument(f"--t{t}-{name}", type=float, default=None,
                            help=f"override {name} %% for track {t}")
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
    ap.add_argument("--keep-temp", action="store_true", help="keep intermediate wavs")
    args = ap.parse_args()

    song_dir = os.path.abspath(args.song_dir)
    if not os.path.isdir(song_dir):
        sys.exit(f"error: not a directory: {song_dir}")
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            sys.exit(f"error: {tool} not found on PATH")

    video, wav1, wav2 = discover(song_dir)
    out = args.out or os.path.join(song_dir, os.path.basename(song_dir) + "_master.mp4")
    print(f"video : {os.path.basename(video)}")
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

        # ---- 2: per-track effect chain ----
        wet1, wet2 = None, None
        for idx, audio in ((1, t1), (2, t2)):
            chain = build_chain(knob(idx, "reverb", args.reverb),
                                knob(idx, "delay", args.delay),
                                knob(idx, "chorus", args.chorus),
                                knob(idx, "compress", args.compress))
            wet = chain(audio, sr_out) if len(chain) else audio
            wet = to_stereo(wet)
            if idx == 1:
                wet1 = wet
            else:
                wet2 = wet
            print(f"  track{idx}: reverb={knob(idx,'reverb',args.reverb):g} "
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

        # ---- 4b: loudness normalize ----
        if args.no_loudnorm:
            master_loud = master_wav
            print("loudness: skipped (--no-loudnorm)")
        else:
            master_loud = os.path.join(tmp, "master_loud.wav")
            run(["ffmpeg", "-y", "-i", master_wav,
                 "-af", f"loudnorm=I={args.lufs}:TP=-1.0:LRA=11",
                 "-ar", str(sr_out), "-c:a", "pcm_s24le", master_loud])
            print(f"loudness-normalized to {args.lufs} LUFS")

        # ---- 5: sync ----
        if args.no_sync:
            offset = 0.0
            print("sync: skipped (--no-sync)")
        elif args.offset is not None:
            offset = args.offset
            print(f"sync: manual offset {offset:+.3f}s")
        else:
            offset, score = find_sync_offset(video, master_loud, tmp)
            flag = "  [LOW CONFIDENCE]" if score < args.min_score else ""
            print(f"sync: auto offset {offset:+.3f}s (score {score:.1f}){flag}")

        # ---- 6: mux (video copy, replace audio); --gain rides on the master here ----
        pre_in = []
        if offset >= 0:
            pre_in = ["-itsoffset", f"{offset}"]        # delay master
        else:
            pre_in = ["-ss", f"{-offset}"]              # mic started early -> trim
        post = ["-af", f"volume={args.gain}dB"] if args.gain else []
        if args.gain:
            print(f"output gain: {args.gain:+.1f} dB")
        cmd = ["ffmpeg", "-y", "-i", video, *pre_in, "-i", master_loud,
               "-map", "0:v:0", "-map", "1:a:0", *post,
               "-c:v", "copy", "-c:a", "aac", "-b:a", "320k",
               "-shortest", out]
        run(cmd)
        print(f"\nDONE -> {out}")
    finally:
        if not args.keep_temp:
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            print(f"temp kept: {tmp}")


if __name__ == "__main__":
    main()
