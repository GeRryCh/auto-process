"""Folder discovery + track binding.

discover() scans a song dir for .wav tracks + up to one video (skipping this tool's
own prior outputs). bind_tracks() resolves the config tracks[] array against those
discovered wavs into an ordered track list with exactly one primary.
"""

import os
import sys

VIDEO_EXTS = (".mov", ".mp4", ".m4v", ".mkv", ".avi")
OUTPUT_EXTS = (".mp4", ".wav")
OUTPUT_MARKER = "_master"   # every render carries this in its stem — tool output, never input


def is_own_output(name):
    """True for a previous run's output: a .mp4/.wav whose stem holds the _master marker.
    Matches the plain name and any config/sgpt suffix or -N collision tag (foo_master_x-2.mp4)."""
    stem, ext = os.path.splitext(name.lower())
    return ext in OUTPUT_EXTS and OUTPUT_MARKER in stem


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
