"""Pure-numpy / pedalboard DSP: normalize, inter-track align, EQ presets, the
per-track/bus effect chain, and mix helpers. Nothing here shells out — these are
the deterministic signal-processing stages (pipeline stages 1, 1b, 2, and the
slice/stereo helpers used by the mix + cut).
"""

import json
import os
import sys

import librosa
import numpy as np
import psola
import pyloudnorm as pyln
from pedalboard import (Pedalboard, Compressor, Chorus, Delay, Reverb, Gain,
                        Limiter, PeakFilter, HighShelfFilter, LowShelfFilter,
                        HighpassFilter, LowpassFilter)

from .paths import EQ_PRESET_DIR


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


def apply_exciter(audio, sr, amount, hp_hz=3000.0):
    """Parallel harmonic exciter: highpass a copy, tanh-saturate it (which GENERATES
    new higher harmonics), re-highpass so only the highs/harmonics survive, blend back.

    Unlike a shelf EQ — which can only boost energy the mic already captured — this
    manufactures top-end from the midrange content, so it adds air/presence on a source
    that recorded almost nothing above ~5kHz (e.g. off-axis / under-fabric lav mics).
    `amount` is a percent knob (0 => bypass, returns the input untouched). Runs in
    parallel (dry + wet blend), not as a serial pedalboard plugin, so the lows stay clean.
    """
    if amount <= 0:
        return audio
    p = amount / 100.0
    board = Pedalboard([HighpassFilter(cutoff_frequency_hz=hp_hz)])
    hi = board(audio.astype(np.float32), sr)
    drive = 3.0 + 9.0 * p                       # 3..12: harder push -> more harmonics
    ref = float(np.max(np.abs(hi))) or 1.0      # preserve the pre-saturation peak
    sat = np.tanh(hi * drive) / np.tanh(drive) * ref
    sat = board(sat.astype(np.float32), sr)     # keep only the generated highs
    return (audio + (0.6 * p) * sat).astype(np.float32)


def apply_saturate(audio, sr, amount):
    """Full-band bus saturation — gentle tanh drive across the WHOLE signal (every
    level, not just peaks like apply_softclip, not just highs like apply_exciter) to
    manufacture harmonic density / 'glue' / tape-console warmth. `amount` percent
    (0 => bypass) sets the drive into the curve (0..6 dB); the tanh is normalized by
    tanh(drive) so a full-scale sample still exits at unity (peaks can't grow) while
    low-level body is lifted and enriched with harmonics. Low % => near-linear/subtle.

    Runs at the HEAD of the bus (stage 6b, before the EQ/compress chain) so the whole
    mix is thickened before dynamics. Gated by --dry (it colours tone by generating
    harmonics, like the exciter — not a pure level tool like clip/limit)."""
    if amount <= 0:
        return audio
    p = amount / 100.0
    drive = 10.0 ** (6.0 * p / 20.0)            # 0..6 dB pre-gain into the curve
    x = audio.astype(np.float32)
    return (np.tanh(x * drive) / np.tanh(drive)).astype(np.float32)


def apply_parallel_compress(audio, sr, amount):
    """Parallel (New York) compression — crush a COPY of the bus hard and blend it
    UNDER the dry mix. The crushed copy fills the quiet gaps (density rises) while the
    dry transients survive on top at full level, so it thickens WITHOUT the pump /
    transient-flattening of pushing the serial compressor harder. `amount` percent
    (0 => bypass) is the wet BLEND level (up to 0.5 of the crushed copy under unity
    dry); the compressor itself is a fixed aggressive setting (low threshold, high
    ratio, makeup gain so the copy is audible).

    Runs in stage 6b AFTER the creative chain + exciter, BEFORE clip/limiter (build
    density, then shave/limit the sum). Gated by --dry (a dynamics colour, like the
    serial compressor)."""
    if amount <= 0:
        return audio
    p = amount / 100.0
    x = audio.astype(np.float32)
    board = Pedalboard([Compressor(threshold_db=-30.0, ratio=6.0,
                                   attack_ms=5.0, release_ms=150.0),
                        Gain(gain_db=6.0)])        # makeup so the crushed copy carries
    wet = board(x, sr)
    return (x + (0.5 * p) * wet).astype(np.float32)


def apply_softclip(audio, sr, amount, ceiling_db=-1.0):
    """Master soft-clipper — shaves fast transient peaks with a tanh curve so the
    limiter after it has far less to do (less gain-riding => less pump/distortion).

    `amount` percent (0 => bypass) drives the signal harder into the curve
    (0..12 dB pre-gain). The waveshaper is `ceiling * tanh(x·drive / ceiling)`:
    low-level signal passes ~linear, only peaks approaching the ceiling round off,
    and nothing exits above `ceiling_db`. Because it rounds peaks in the WAVEFORM
    (not just sample values) it also tames inter-sample/true-peak overshoot the
    sample-peak Limiter can't see. Runs on the bus just BEFORE apply_limiter.

    NOT gated by --dry (colours level, not tone), like the limiter/loudnorm."""
    if amount <= 0:
        return audio
    drive = 10.0 ** (12.0 * (amount / 100.0) / 20.0)     # 0..12 dB pre-gain, linear
    ceil = 10.0 ** (ceiling_db / 20.0)
    x = audio.astype(np.float32)
    return (ceil * np.tanh(x * drive / ceil)).astype(np.float32)


def apply_limiter(audio, sr, amount, ceiling_db=-1.0, release_ms=100.0):
    """Master brickwall limiter with drive — the LOUDNESS/density knob. `amount` percent
    (0 => bypass) sets how hard the mix is pushed INTO the limiter (0..12 dB pre-gain);
    the Limiter then holds the true peak at `ceiling_db`. Driving harder crushes the crest
    factor (peak-to-loudness gap), so the following loudnorm can reach a louder integrated
    target without clipping — a compressor's makeup gain re-peaks and can't do this.

    NOT gated by --dry (it colours level, not tone, like loudnorm) and runs on the bus as
    the LAST link of stage 6b, after every creative FX + the exciter, before loudnorm."""
    if amount <= 0:
        return audio
    drive = 12.0 * (amount / 100.0)
    board = Pedalboard([Gain(gain_db=drive),
                        Limiter(threshold_db=ceiling_db, release_ms=release_ms)])
    return board(audio.astype(np.float32), sr)


# --- vocal auto-pitch-correction (stage 2 head, per-track; corrective, not creative) ---
# librosa.pyin tracks F0 -> snap each voiced frame to the nearest in-scale note ->
# blend toward it by `strength` (partial => SLIGHT correction) -> psola (Praat PSOLA
# via praat-parselmouth) resynthesizes the shifted pitch. No added latency, so a
# head-aligned track (stage 1b) stays aligned. Runs BEFORE the LUFS-match, so any
# level change from resynthesis is auto-absorbed and can't disturb `balance`.
_NOTE_PC = {"C": 0, "C#": 1, "DB": 1, "D": 2, "D#": 3, "EB": 3, "E": 4, "F": 5,
            "F#": 6, "GB": 6, "G": 7, "G#": 8, "AB": 8, "A": 9, "A#": 10, "BB": 10,
            "B": 11}
_SCALES = {
    "major":            (0, 2, 4, 5, 7, 9, 11),
    "minor":            (0, 2, 3, 5, 7, 8, 10),     # natural minor
    "harmonic_minor":   (0, 2, 3, 5, 7, 8, 11),
    "major_pentatonic": (0, 2, 4, 7, 9),
    "minor_pentatonic": (0, 3, 5, 7, 10),
    "chromatic":        tuple(range(12)),
}
_AT_FMIN, _AT_FMAX = 65.406, 1046.502            # C2..C6 vocal range


def note_to_pc(name):
    """Note name ('A', 'C#', 'Db', 'f#') -> pitch class 0..11, or None if unknown."""
    return _NOTE_PC.get(str(name).strip().upper())


def scale_pcs(key, scale):
    """(key note, scale name) -> the set of allowed pitch classes (0..11). Both must
    be valid (validated at config parse); raises KeyError/TypeError otherwise."""
    root = _NOTE_PC[str(key).strip().upper()]
    return frozenset((root + i) % 12 for i in _SCALES[scale])


def _autotune_mono(x, sr, allowed, strength, speed):
    """Correct one mono channel toward `allowed` pitch classes. Returns len(x) samples."""
    f0, _voiced, _prob = librosa.pyin(x.astype(np.float64), sr=sr,
                                      fmin=_AT_FMIN, fmax=_AT_FMAX)
    midi = 69.0 + 12.0 * np.log2(np.where(f0 > 0, f0, np.nan) / 440.0)

    lo, hi = int(np.floor(69 + 12 * np.log2(_AT_FMIN / 440.0))), \
             int(np.ceil(69 + 12 * np.log2(_AT_FMAX / 440.0)))
    grid = np.array([m for m in range(lo, hi + 1) if m % 12 in allowed], dtype=np.float64)

    target = np.full_like(midi, np.nan)
    voiced = np.isfinite(midi)
    if voiced.any():
        idx = np.clip(np.searchsorted(grid, midi[voiced]), 1, len(grid) - 1)
        left = grid[idx - 1]
        right = grid[idx]
        nearest = np.where(midi[voiced] - left <= right - midi[voiced], left, right)
        target[voiced] = nearest

    # retune glide: one-pole EMA over the note target (speed=1 => instant snap,
    # lower => the pitch slides into the corrected note). Reset across unvoiced gaps.
    if speed < 1.0:
        prev = np.nan
        for i in range(len(target)):
            if np.isnan(target[i]):
                prev = np.nan
                continue
            prev = target[i] if np.isnan(prev) else speed * target[i] + (1 - speed) * prev
            target[i] = prev

    corrected = midi + strength * (target - midi)          # partial => SLIGHT
    tgt_hz = np.where(np.isfinite(corrected), 440.0 * 2.0 ** ((corrected - 69.0) / 12.0),
                      np.nan)

    out = psola.vocode(x.astype(np.float64), sample_rate=int(sr), target_pitch=tgt_hz,
                       fmin=_AT_FMIN, fmax=_AT_FMAX)
    out = np.asarray(out, dtype=np.float32)
    if len(out) < len(x):                                  # pin to input length so the
        out = np.pad(out, (0, len(x) - len(out)))          # stage-1b head-alignment holds
    return out[:len(x)]


def apply_autotune(audio, sr, key, scale, strength=0.5, speed=1.0):
    """Slight vocal auto-pitch-correction. `strength` (0..1) is the primary lever —
    the fraction of the way each note is pulled to pitch (0.5 = halfway, subtle);
    `speed` (0..1) sets the retune glide (1 = instant, lower = slides in). Mono is
    processed directly; stereo is corrected per channel (preserves the L/R shape)."""
    allowed = scale_pcs(key, scale)
    if audio.ndim == 1:
        return _autotune_mono(audio, sr, allowed, strength, speed)
    chans = [_autotune_mono(audio[:, c], sr, allowed, strength, speed)
             for c in range(audio.shape[1])]
    return np.stack(chans, axis=1)


def to_stereo(audio):
    """Return an (n, 2) float array regardless of mono/stereo input."""
    if audio.ndim == 1:
        return np.stack([audio, audio], axis=1)
    if audio.shape[1] == 1:
        return np.repeat(audio, 2, axis=1)
    return audio[:, :2]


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
