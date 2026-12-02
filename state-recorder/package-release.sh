#!/bin/sh
# Package the native host build as a self-contained installer for GitHub Releases.
set -eu

if [ "$#" -gt 1 ]; then
    echo "Usage: $0 [OUTPUT_DIRECTORY]" >&2
    exit 2
fi
source_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
output_dir=${1:-"$source_dir/target/dist"}
target_dir=${CARGO_TARGET_DIR:-"$source_dir/target"}
arch=$(uname -m)
case "$(uname -s)/$arch" in
    Linux/x86_64|Linux/aarch64) target="$arch-unknown-linux-gnu" ;;
    *) echo "Build on x86_64 or aarch64 Linux." >&2; exit 1 ;;
esac
if [ "$(rustc -vV | sed -n 's/^host: //p')" != "$target" ]; then
    echo "Expected the native Rust GNU toolchain for $target." >&2
    exit 1
fi
CARGO_ENCODED_RUSTFLAGS='-Ctarget-feature=+crt-static' cargo build --locked --release \
    --manifest-path "$source_dir/Cargo.toml" --target "$target" --target-dir "$target_dir"

mkdir -p -- "$output_dir"
work=$(mktemp -d -- "$output_dir/.package.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
trap 'exit 1' HUP INT TERM
binary="$target_dir/$target/release/loa-state-recorder"
readelf -lWd -- "$binary" > "$work/elf.txt"
if grep -Eq 'INTERP|\(NEEDED\)' "$work/elf.txt"; then
    echo "Release binary requires a dynamic loader or shared libraries." >&2
    exit 1
fi
install -m 755 -- "$binary" "$source_dir/install.sh" "$source_dir/loa-state-recorder-settings" "$work/"
install -m 644 -- "$source_dir/loa-state-recorder.service" "$source_dir/settings_backend.py" "$work/"
tar --create --gzip --file="$work/payload.tar.gz" --directory="$work" \
    --mtime=@0 --owner=0 --group=0 --numeric-owner \
    loa-state-recorder install.sh loa-state-recorder.service loa-state-recorder-settings settings_backend.py
payload_hash=$(sha256sum < "$work/payload.tar.gz")

cat > "$work/header" <<'HEADER'
#!/bin/sh
# LOA state recorder installer. The compressed release files follow this script.
set -eu
case "$#:${1-}" in
    0:|1:--no-start) ;;
    1:--help) echo "Usage: sh $0 [--no-start]"; exit 0 ;;
    *) echo "Usage: sh $0 [--no-start]" >&2; exit 2 ;;
esac
if [ "$(uname -s)/$(uname -m)" != "Linux/@ARCH@" ]; then
    echo "This installer requires @ARCH@ Linux." >&2
    exit 1
fi
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
trap 'exit 1' HUP INT TERM
tail -n +@LINE@ -- "$0" > "$work/payload.tar.gz"
observed=$(sha256sum < "$work/payload.tar.gz")
if [ "${observed%% *}" != '@HASH@' ]; then
    echo "Installer checksum mismatch. Download the complete release file again." >&2
    exit 1
fi
tar -xzf "$work/payload.tar.gz" -C "$work"
sh "$work/install.sh" "$@"
exit 0
HEADER
name="loa-state-recorder-linux-$arch.run"
first_line=$(( $(wc -l < "$work/header") + 1 ))
sed -e "s/@LINE@/$first_line/g" -e "s/@ARCH@/$arch/g" \
    -e "s/@HASH@/${payload_hash%% *}/g" "$work/header" > "$work/$name"
cat "$work/payload.tar.gz" >> "$work/$name"
chmod 755 "$work/$name"
(cd -- "$work" && sha256sum "$name" > "$name.sha256")
mv -fT -- "$work/$name" "$output_dir/$name"
mv -fT -- "$work/$name.sha256" "$output_dir/$name.sha256"
printf '%s\n' "$output_dir/$name" "$output_dir/$name.sha256"
