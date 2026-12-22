#!/usr/bin/env bash
# Build the Phase 0 local-provider Venture runtime from a pinned upstream base.
#
# Usage on the Frame:
#   ./build_venture_local_provider.sh [source-dir] [patch-file]
#
# Defaults:
#   source-dir: ~/venture-local-provider-src
#   patch-file: ./venture-local-provider.patch beside this script
#
# Expected toolchain on Steam Frame:
#   clang/clang++ 21.1.8, cmake 4.2.3, ninja 1.13.2, GNU binutils strip.
#   The ~/bin/llvm-* wrappers map clang's LLVM tool names to GNU binutils.
#
# The build removes .git before configuring because SDL3 and mimalloc embed
# git-describe strings when a parent checkout is present. SOURCE_DATE_EPOCH
# pins mimalloc's __DATE__/__TIME__ string to the original Phase 0 build.

set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=${1:-"$HOME/venture-local-provider-src"}
PATCH=${2:-"$SCRIPT_DIR/venture-local-provider.patch"}

BASE_COMMIT=2d7d8aac1833ff48feb306aeea62f18afa328bcd
BASE_TAG=v0.3.1.1
EXPECTED_SHA256=1f34ff07c888864bd7e3e717fa7f6f2f60bdf095a588da747b49b7ae60a08b6a

if [ ! -f "$PATCH" ]; then
  echo "patch not found: $PATCH" >&2
  exit 1
fi

mkdir -p "$HOME/bin"
for tool in ar nm ranlib strip objcopy readelf; do
  wrapper="$HOME/bin/llvm-$tool"
  if [ ! -x "$wrapper" ]; then
    printf '#!/bin/sh\nexec /usr/bin/%s "$@"\n' "$tool" > "$wrapper"
    chmod +x "$wrapper"
  fi
done
export PATH="$HOME/bin:$PATH"

if [ ! -d "$ROOT/.git" ]; then
  git clone https://github.com/Villagers654/Venture.git "$ROOT"
fi

if [ -n "$(git -C "$ROOT" status --porcelain)" ]; then
  echo "source tree is not clean: $ROOT" >&2
  exit 1
fi

git -C "$ROOT" fetch origin
git -C "$ROOT" checkout --detach "$BASE_COMMIT"
git -C "$ROOT" apply --check "$PATCH"
git -C "$ROOT" apply "$PATCH"
rm -rf "$ROOT/.git"

cd "$ROOT"
export SOURCE_DATE_EPOCH=1797966698
python3 tools/bootstrap.py --jdk --angle
cmake --preset linux-release -DVENTURE_BUILD_LAUNCHER=OFF
cmake --build --preset linux-release --target venture-runtime

BUILT="$ROOT/build/linux-release/bin/venture-runtime"
OUT="$ROOT/build/linux-release/bin/venture-runtime.local-provider"
cp "$BUILT" "$OUT"
strip --strip-all "$OUT"

ACTUAL_SHA256=$(sha256sum "$OUT" | awk '{print $1}')
echo "base: $BASE_TAG $BASE_COMMIT"
echo "artifact: $OUT"
echo "size: $(stat -c %s "$OUT")"
echo "sha256: $ACTUAL_SHA256"

if [ "$ACTUAL_SHA256" != "$EXPECTED_SHA256" ]; then
  echo "hash differs from pinned artifact: expected $EXPECTED_SHA256" >&2
  exit 1
fi

echo "pinned artifact reproduced"
