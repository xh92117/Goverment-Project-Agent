#!/bin/sh
set -eu

if [ "$#" -lt 1 ] || [ "$#" -gt 3 ]; then
    echo "Usage: sh build.sh SDK_DIRECTORY [OUTPUT_DIRECTORY] [--result-data]" >&2
    exit 2
fi

source_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
sdk_dir=$(CDPATH= cd -- "$1" && pwd)
build_dir=${2:-"$source_dir/../../../.tools/iae-runner-build/linux"}
library="$sdk_dir/libIAE_Ana.so.1.0.0"
if [ ! -f "$library" ]; then
    library="$sdk_dir/libIAE_Ana.so.1"
fi
if [ ! -f "$sdk_dir/AnaData.h" ] || [ ! -f "$sdk_dir/IAEAnaExport.h" ] || [ ! -f "$library" ]; then
    echo "SDK_DIRECTORY must contain the IAE headers and shared library." >&2
    exit 2
fi

set -- "${3:-}"
case "$1" in
    --result-data) set -- -DIAE_RESULT_DATA ;;
    '') set -- ;;
    *) echo "Unsupported build option." >&2; exit 2 ;;
esac
mkdir -p -- "$build_dir"
"${CXX:-c++}" -std=c++17 -O2 -Wall -Wextra "$@" -I"$sdk_dir" "$source_dir/runner.cpp" \
    "$library" -Wl,-rpath,'$ORIGIN' -o "$build_dir/ndt-iae"
