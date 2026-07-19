"""autoproc — sync + master N audio tracks (+ optional video) into one clip.

The pipeline orchestrator lives in :mod:`autoproc.cli` (``main``); the stages it
runs are split across cohesive modules:

    paths      package-relative locations of eq-presets/ and configs/
    dsp        pure-numpy/pedalboard DSP (normalize, align, EQ, effects, mix helpers)
    media      ffmpeg/ffprobe glue + video↔mix waveform sync
    config     JSON processing-config parsing + timecode parsing
    tracks     folder discovery + track binding
    naming     output-name slugs + never-overwrite path resolution
    cli        argument parsing + the ordered pipeline (main)
"""
