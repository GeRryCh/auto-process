"""JSON processing-config parsing + timecode parsing.

load_config turns configs/*.cfg.json into (argparse defaults {dest: value}, tracks
[spec dict]); the globals go to ap.set_defaults(), the tracks flow to bind_tracks.
parse_timecode lives here (config uses it for cut_start/cut_end) and doubles as the
argparse `type=` for --cut-start/--cut-end in the CLI.
"""

import argparse
import json
import os
import sys

from .paths import CONFIG_DIR
from .dsp import note_to_pc, _SCALES

# JSON processing-config -> argparse defaults. Mirrors the eq-preset pattern:
# resolve a bare name against configs/ or take a literal path, load JSON, validate,
# hand back a {dest: value} dict for ap.set_defaults(). Explicit CLI flags still win
# (they override the injected defaults); config booleans are one-way, like the flags.
CONFIG_NUM_KEYS = ("reverb", "delay", "chorus", "compress", "exciter", "exciter_hz",
                   "saturate", "pcompress", "clip", "limit", "lufs", "gain",
                   "headroom_db", "track_offset", "max_track_offset", "offset",
                   "min_score", "fade")
CONFIG_BOOL_KEYS = ("no_eq", "dry", "no_loudnorm", "no_track_align", "no_sync",
                    "no_autotune")
CONFIG_TIME_KEYS = ("cut_start", "cut_end")
CONFIG_TRACK_NUM_KEYS = ("reverb", "delay", "chorus", "compress", "exciter", "exciter_hz")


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


def _cfg_autotune(path, idx, v):
    """One tracks[] `autotune` value -> validated dict. Unlike the float knobs this is
    an object: {key, scale, strength?, speed?}. `key` is a note name, `scale` a known
    scale, strength/speed floats in [0,1] (defaults 0.5 / 1.0). Presence of the key —
    not a nonzero amount — is what turns correction on (identity resynthesis is NOT
    transparent, so an absent knob must skip psola entirely)."""
    loc = f"tracks[{idx}].autotune"
    if not isinstance(v, dict):
        sys.exit(f"error: config {path}: {loc} must be an object "
                 '{"key","scale","strength"?,"speed"?}')
    spec = {}
    for k, val in v.items():
        if k.startswith("_"):
            continue
        if k == "key":
            if not isinstance(val, str) or note_to_pc(val) is None:
                sys.exit(f"error: config {path}: {loc}.key must be a note name "
                         "(C, C#, Db, ... B), got {!r}".format(val))
            spec["key"] = val
        elif k == "scale":
            if val not in _SCALES:
                sys.exit(f"error: config {path}: {loc}.scale must be one of "
                         f"{', '.join(sorted(_SCALES))}, got {val!r}")
            spec["scale"] = val
        elif k in ("strength", "speed"):
            f = _cfg_num(path, f"{loc}.{k}", val)
            if not 0.0 <= f <= 1.0:
                sys.exit(f"error: config {path}: {loc}.{k} must be in [0,1], got {val!r}")
            spec[k] = f
        else:
            sys.exit(f"error: config {path}: {loc}: unknown key {k!r} "
                     "(use key|scale|strength|speed)")
    for req in ("key", "scale"):
        if req not in spec:
            sys.exit(f"error: config {path}: {loc} missing required {req!r}")
    spec.setdefault("strength", 0.5)
    spec.setdefault("speed", 1.0)
    return spec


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
        elif k == "autotune":
            spec["autotune"] = _cfg_autotune(path, idx, v)
        elif k == "name":
            if not isinstance(v, str):
                sys.exit(f"error: config {path}: tracks[{idx}].name must be a file "
                         f"path or name (string), got {v!r}")
            spec["name"] = v
        elif k == "primary":
            if not isinstance(v, bool):
                sys.exit(f"error: config {path}: tracks[{idx}].primary must be true/false, got {v!r}")
            spec["primary"] = v
        elif k == "sync":
            if not isinstance(v, bool):
                sys.exit(f"error: config {path}: tracks[{idx}].sync must be true/false, got {v!r}")
            spec["sync"] = v
        else:
            sys.exit(f"error: config {path}: tracks[{idx}]: unknown key {k!r} "
                     "(use name|primary|sync|balance|reverb|delay|chorus|compress|"
                     "exciter|exciter_hz|eq|autotune)")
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
             | {"name", "suffix", "eq", "tracks"})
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
        elif key == "eq":                    # -> master-bus EQ preset (dest 'eq')
            if not isinstance(v, str):
                sys.exit(f"error: config {path}: eq must be an eq-preset name or "
                         f"path (string), got {v!r}")
            out["eq"] = v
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
