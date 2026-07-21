"""Output-name slugs + the never-overwrite path guarantee.

config_slug builds a deterministic kebab-case slug from only the non-default knobs;
sgpt_slug asks the `sgpt` CLI (falling back to config_slug); unique_path appends
-2, -3, ... so an auto-named render never clobbers a prior one.
"""

import os
import re
import shutil
import subprocess

from .media import run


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
    for name, default in (("reverb", 0.0), ("delay", 0.0), ("chorus", 0.0),
                          ("compress", 0.0), ("exciter", 0.0), ("saturate", 0.0),
                          ("pcompress", 0.0), ("clip", 0.0), ("limit", 0.0)):
        v = getattr(args, name)
        if v != default:
            parts.append(f"{name[:3]}{_fmt_num(v)}")
    for tr in tracks:
        i, spec = tr["idx"], tr["spec"]
        for name in ("reverb", "delay", "chorus", "compress", "exciter"):
            if name in spec:
                parts.append(f"t{i}{name[:3]}{_fmt_num(spec[name])}")
        if spec.get("eq"):
            parts.append(f"t{i}eq-{os.path.splitext(os.path.basename(spec['eq']))[0]}")
        if spec.get("autotune"):
            at = spec["autotune"]
            parts.append(f"t{i}at{at['key']}{at['scale'][:3]}{_fmt_num(at['strength'])}")
        if "balance" in spec and spec["balance"] != 100.0:
            parts.append(f"t{i}bal{_fmt_num(spec['balance'])}")
    if getattr(args, "eq", None):
        parts.append(f"buseq-{os.path.splitext(os.path.basename(args.eq))[0]}")
    if args.no_eq:
        parts.append("noeq")
    if getattr(args, "no_autotune", False):
        parts.append("noat")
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
