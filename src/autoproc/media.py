"""ffmpeg / ffprobe glue + the video↔mix waveform sync.

Everything here shells out (subprocess) or drives the BBC audio-offset-finder:
proxies, duration probing, HDR-preserving encode settings, loudnorm, the fade/gain
filter builder, and find_sync_offset. Kept apart from the pure DSP so the numpy
stages stay import-light and process-free.
"""

import json
import os
import re
import subprocess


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


def video_encode_args(video, keep_hdr=False):
    """Re-encode settings tuned for the Instagram target.

    Probes the source. By DEFAULT a 10/12-bit HLG/PQ HDR iPhone HEVC clip is
    TONE-MAPPED down to Rec.709 SDR 8-bit H.264, so IG's server does one clean
    SDR pass instead of its own unreliable HDR->SDR conversion -- that IG-side
    tone-map is the usual cause of washed-out/dark clips on the web uploader (the
    local HDR file itself looks fine; the damage happens downstream on IG).
    Pass keep_hdr=True to instead PRESERVE the source HDR (libx265 + carried
    bt2020/HLG metadata) -- correct for direct HDR playback, wrong for IG web.

    8-bit SDR sources -> plain libx264, explicitly tagged bt709/tv so an untagged
    source can't drift (green/washed) on playback.

    Returns (encoder_args, prefilters): `prefilters` is a LIST of -vf filter
    strings that must run BEFORE any fade filter; the caller merges both into a
    SINGLE -vf chain (a second -vf silently wins and drops the first)."""
    r = run(["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=pix_fmt,color_primaries,color_transfer,color_space",
             "-of", "json", video])
    st = (json.loads(r.stdout).get("streams") or [{}])[0]
    pix = st.get("pix_fmt", "") or ""
    trc = st.get("color_transfer", "") or ""
    is_hdr = "10" in pix or "12" in pix

    bt709_tags = ["-color_primaries", "bt709", "-color_trc", "bt709",
                  "-colorspace", "bt709", "-color_range", "tv"]

    if is_hdr and keep_hdr:                       # preserve source HDR (opt-in)
        enc = ["-c:v", "libx265", "-preset", "medium", "-crf", "20", "-tag:v", "hvc1"]
        for key, flag in (("color_primaries", "-color_primaries"),
                          ("color_transfer", "-color_trc"),
                          ("color_space", "-colorspace")):
            val = st.get(key)
            if val and val not in ("unknown", "N/A"):
                enc += [flag, val]
        return enc, []

    if is_hdr:                                    # DEFAULT: tone-map HDR -> SDR 709 for IG
        tin = "smpte2084" if "2084" in trc else "arib-std-b67"   # PQ vs HLG
        pre = [
            f"zscale=tin={tin}:min=bt2020nc:pin=bt2020:rin=tv:t=linear:npl=100",
            "tonemap=tonemap=hable:desat=0",
            "zscale=t=bt709:m=bt709:p=bt709:r=tv",
            "format=yuv420p",
        ]
        enc = ["-c:v", "libx264", "-preset", "medium", "-crf", "18",
               "-pix_fmt", "yuv420p", *bt709_tags]
        return enc, pre

    enc = ["-c:v", "libx264", "-preset", "medium", "-crf", "18",   # 8-bit SDR
           "-pix_fmt", "yuv420p", *bt709_tags]
    return enc, []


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
    the afade.

    vf is returned as a LIST of filter STRINGS (no -vf flag) so the caller can
    merge them with any color/tonemap prefilters into one -vf chain."""
    vf, af_chain = [], []
    if fade > 0:
        fo = out_dur - fade
        vf = [f"fade=t=in:st=0:d={fade}", f"fade=t=out:st={fo}:d={fade}"]
        af_chain = [f"afade=t=in:st=0:d={fade}", f"afade=t=out:st={fo}:d={fade}"]
    if gain:
        af_chain.append(f"volume={gain}dB")
    af = ["-af", ",".join(af_chain)] if af_chain else []
    return vf, af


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
