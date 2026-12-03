#!/bin/sh
# Build _jxr from the vendored jxrlib sources.
#
# Usage: native/jxrlib/build.sh <output-directory> [cross-prefix]
# The output directory receives _jxr<EXT_SUFFIX>. A cross prefix such as
# arm-linux-gnueabihf- selects that toolchain; Python headers come from the
# environment (PYTHON_INCLUDE, PYTHON_LIBDIR, PYTHON_EXT_SUFFIX).
set -eu

root=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
source=$root/third_party/jxrlib
out=${1:?output directory}
prefix=${2:-}
if [ -n "${CC:-}" ]; then
    cc=$CC
elif [ -n "$prefix" ]; then
    cc=${prefix}gcc
else
    cc=$(command -v cc || command -v clang || command -v gcc)
fi
python=${PYTHON:-python3}
if [ -z "${PYTHON_INCLUDE:-}" ]; then
    PYTHON_INCLUDE=$("$python" -c 'import sysconfig; print(sysconfig.get_config_var("INCLUDEPY"))')
fi
if [ -z "${PYTHON_EXT_SUFFIX:-}" ]; then
    PYTHON_EXT_SUFFIX=$("$python" -c 'import sysconfig; print(sysconfig.get_config_var("EXT_SUFFIX"))')
fi
include=$PYTHON_INCLUDE
libdir=${PYTHON_LIBDIR:-}
suffix=$PYTHON_EXT_SUFFIX
work=$(mktemp -d "${TMPDIR:-/tmp}/kindle-jxr.XXXXXX")
trap 'rm -rf "$work"' EXIT
mkdir -p "$out"

objects=""
for file in \
    "$source"/image/sys/*.c \
    "$source"/image/decode/*.c \
    "$source"/image/encode/*.c \
    "$source"/jxrgluelib/JXRGlue.c \
    "$source"/jxrgluelib/JXRMeta.c \
    "$source"/jxrgluelib/JXRGluePFC.c \
    "$source"/jxrgluelib/JXRGlueJxr.c \
    "$source"/jxrtestlib/JXRTest.c \
    "$source"/jxrtestlib/JXRTestTif.c \
    "$source"/jxrtestlib/JXRTestBmp.c \
    "$source"/jxrtestlib/JXRTestPnm.c \
    "$source"/jxrtestlib/JXRTestHdr.c \
    "$source"/jxrtestlib/JXRTestYUV.c
do
    object=$work/$(basename "$file" .c).o
    "$cc" -c -O2 -fPIC -DNDEBUG -D__ANSI__ -DDISABLE_PERF_MEASUREMENT -w \
        -I"$source/common/include" -I"$source/image/sys" \
        -I"$source/jxrgluelib" -I"$source/jxrtestlib" \
        -o "$object" "$file"
    objects="$objects $object"
done

link_python=""
if [ "$(uname -s)" = "Darwin" ] && [ -z "$prefix" ]; then
    link_python="-undefined dynamic_lookup"
elif [ -n "$libdir" ]; then
    link_python="-L$libdir -lpython${PYTHON_LIB_VERSION:?PYTHON_LIB_VERSION is required}"
fi
"$cc" -shared -fPIC -O2 \
    -I"$include" -I"$source/jxrgluelib" -I"$source/common/include" -I"$source/image/sys" \
    -o "$out/_jxr$suffix" "$root/decode.c" $objects \
    $link_python -lm
