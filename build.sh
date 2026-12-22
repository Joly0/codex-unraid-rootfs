#!/bin/bash
set -euo pipefail
umask 077
here=$(cd -- "$(dirname -- "$0")" && pwd -P)
if [[ $# != 2 ]]; then
    echo "Usage: bash ./build.sh TRUSTED_VENDOR_DIR CACHE_WORK_DIR" >&2
    echo "Use the official Codex 0.179.0 x86_64 Linux musl package root and an existing root-owned directory under /mnt/cache." >&2
    echo "Requires root on Unraid x86-64, Python 3.12+, Docker, network for the build and 60 GiB free on the cache pool." >&2
    echo "Builds in a new directory, then runs the isolated daemon test. The output remains there for inspection." >&2
    exit 2
fi
vendor=$(realpath -e -- "$1")
base=$(realpath -e -- "$2")
cd "$here"
[[ "$base" == /mnt/cache/* && "$base" != *,* && -d "$base" ]]
[[ $(stat -c %u "$base") == 0 && $(( 8#$(stat -c %a "$base") & 022 )) == 0 && ${#base} -le 44 ]] || {
    echo 'Use a root-owned directory with no group or public write access and a short path (44 bytes maximum).' >&2
    exit 1
}
export CODEX_TEST_BASE="$base"
bwrap="$vendor/codex-resources/bwrap"
hash=361fff9782a637b66f3c41b2810060d2a84a778dae61bf6e94d356a5e48d2798
digest=91a245ea678a7ae642f383a22576c3c476d0d6d3e2321a553f3ed8d4d487ed74
df -h / /mnt/cache
trap 'df -h / /mnt/cache' EXIT
[[ $(uname -m) == x86_64 && $EUID == 0 ]] || { echo "Requires Unraid x86_64 root"; exit 1; }
[[ $(findmnt -no TARGET -T "$base") == /mnt/cache && -O "$base" && ! -L "$base" ]] || { echo "Cache path unavailable"; exit 1; }
(( $(df -Pk "$base" | awk 'END {print $4}') >= 60*1024*1024 )) || { echo "Need 60 GiB free on the cache pool"; exit 1; }
printf '%s  %s\n' "$hash" ./initial-rootfs.patch "$digest" "$bwrap" | sha256sum --check
printf '%s  %s\n' \
    f7d8d2508f4c757b712ba736579b95d3249b602245136760cd95770cd21d9fec "$vendor/bin/codex-code-mode-host" \
    a60f4ad2206cb0234c077d9789231fd8a0f9895ff2e2dbbb3d2c944dc14b2613 "$vendor/codex-path/rg" | sha256sum --check
docker info --format '{{.ServerVersion}}'
work=$(mktemp -d "$base/cdx-build-XXXXXXXX")
echo "Isolated build folder: $work"
mkdir -p "$work/out/bin"
cp ./initial-rootfs.patch "$work/change.patch"
docker run --rm -i --cpus=4 --memory=16g --pids-limit=2048 \
    --mount "type=bind,src=$work,dst=/build" --workdir /build \
    --env "CODEX_BWRAP_SHA256=$digest" --env RUSTUP_TOOLCHAIN=1.99.1 \
    rust:1.99.1-bookworm /bin/bash -seu <<'BUILD'
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y --no-install-recommends git cmake pkg-config libssl-dev libdbus-1-dev libcap-dev libclang-dev clang lld protobuf-compiler libasound2-dev python3 unzip
commit=def35dcf1e9d26e96d542cbe87d9db15d088cb6b
export CARGO_HOME=/build/cargo CARGO_TARGET_DIR=/build/target TMPDIR=/build/temp HOME=/build/home
mkdir -p "$TMPDIR" "$HOME"
git init -q source
cd source
git remote add origin https://github.com/openai/codex.git
git fetch --depth 1 origin refs/tags/rust-v0.179.0
test "$(git rev-parse 'FETCH_HEAD^{commit}')" = "$commit"
git checkout -q --detach "$commit"
test "$(git rev-parse HEAD)" = "$commit"
git apply --check /build/change.patch
git apply /build/change.patch
cd codex-rs
rustc --version
export CARGO_BUILD_JOBS=4 CARGO_INCREMENTAL=0 CARGO_PROFILE_DEV_SMALL_DEBUG_ASSERTIONS=false
export RUSTFLAGS='-C link-arg=-fuse-ld=lld'
cp Cargo.lock /build/release.lock
cargo metadata --format-version 1 >/dev/null
python3 - <<'PY'
import tomllib
def external(path):
    with open(path,'rb') as f:
        pkgs=tomllib.load(f)['package']
    return {(p['name'],p['version'],p['source'],p.get('checksum')) for p in pkgs if 'source' in p}
if external('/build/release.lock') != external('Cargo.lock'):
    raise SystemExit('External dependency set changed. Stopping before build.')
PY
cargo test --locked --profile dev-small -p codex-linux-sandbox --lib detect_initial_rootfs_only > /build/unit.log || { cat /build/unit.log; exit 1; }
cat /build/unit.log
grep -Eq "test result: ok. [1-9][0-9]* passed" /build/unit.log
cargo build --locked --profile dev-small -p codex-cli --bin codex
install -m 755 /build/target/dev-small/codex /build/out/bin/codex
cd /build
python3 - <<'PY'
import shutil
for folder in ('target','cargo','source','temp','home'):
    shutil.rmtree(folder)
PY
BUILD
[[ -f "$work/out/bin/codex" && ! -L "$work/out/bin/codex" && ! -L "$work/out/bin" && ! -L "$work/out" ]]
mkdir "$work/out/codex-resources" "$work/out/codex-path"
install -m 755 "$bwrap" "$work/out/codex-resources/bwrap"
install -m 755 "$vendor/bin/codex-code-mode-host" "$work/out/bin/codex-code-mode-host"
install -m 755 "$vendor/codex-path/rg" "$work/out/codex-path/rg"
printf '%s\n' '{"version":"0.179.0","target":"x86_64-unknown-linux-gnu","entrypoint":"bin/codex"}' > "$work/out/codex-package.json"
printf '%s  %s\n' "$digest" "$work/out/codex-resources/bwrap" | sha256sum --check
/usr/bin/python3 -IB "$here/integration.py" "$work/out/bin/codex"
