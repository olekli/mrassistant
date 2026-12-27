#!/bin/sh
# Use a native compiler and the target stdlib from the same pinned manifest.
# Foreign-architecture smoke checks still need a working system emulator.
set -eu
action=$1
case "$TARGETARCH" in
  amd64) arch=x86_64; triple=X86_64_UNKNOWN_LINUX_GNU ;;
  arm64) arch=aarch64; triple=AARCH64_UNKNOWN_LINUX_GNU ;;
  *) echo "Unsupported Rust target" >&2; exit 1 ;;
esac
target="$arch-unknown-linux-gnu"
prefix="$arch-linux-gnu"
package_suffix=$(printf "%s" "$prefix" | tr _ -)
if [ "$action" = prepare ]; then
  if [ "$BUILDARCH" != "$TARGETARCH" ]; then
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        "gcc-$package_suffix" "g++-$package_suffix"
    rm -rf /var/lib/apt/lists/*
    system=$(rustc --print sysroot)
    stdlib="/target-rust/1.88.0-$target/lib/rustlib/$target"
    test -d "$stdlib/lib"
    cp -a "$stdlib" "$system/lib/rustlib/"
  fi
  exit
fi
test "$action" = build
shift
package=$1
binary=$2
dest=$3
shift 3
if [ "$BUILDARCH" != "$TARGETARCH" ]; then
  export "CARGO_TARGET_${triple}_LINKER=$prefix-gcc"
  export TARGET_CC="$prefix-gcc" TARGET_CXX="$prefix-g++" TARGET_AR="$prefix-ar"
  export CARGO_BUILD_TARGET="$target"
  path="target/$target/release"
else
  path=target/release
fi
cargo clean --release -p "$package" --locked
CARGO_BUILD_JOBS=2 cargo build --locked --release --no-default-features --bin "$binary" "$@"
cp "$path/$binary" "$dest"
