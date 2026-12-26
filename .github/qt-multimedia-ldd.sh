#!/usr/bin/env bash
# Fails, printing each unresolved library, when QtMultimedia or its FFmpeg plugin cannot resolve
# a library it loads. ldd resolves the whole closure, the bundled Qt libraries included. Run with
# the interpreter that has PySide6 installed first on PATH as `python`.
set -eu
qt=$(python -c "import os, PySide6; print(os.path.join(os.path.dirname(PySide6.__file__), 'Qt'))")
libs=("$qt/lib/libQt6Multimedia.so.6" "$qt/plugins/multimedia/libffmpegmediaplugin.so")
ls "${libs[@]}"
resolved=$(ldd "${libs[@]}")
if grep "not found" <<<"$resolved"; then exit 1; fi
