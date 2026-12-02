#!/bin/sh
# Install the recorder and its settings for the current Linux user.
set -eu
umask 077

case "$#:${1-}" in
    0:) start=true ;;
    1:--no-start) start=false ;;
    1:--help) echo "Usage: $0 [--no-start]"; exit 0 ;;
    *) echo "Usage: $0 [--no-start]" >&2; exit 2 ;;
esac
if [ "$(id -u)" -eq 0 ]; then
    echo "Run the installer as the user who will record." >&2
    exit 1
fi

source_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
name=loa-state-recorder
binary_dir=$HOME/.local/bin
case ${XDG_CONFIG_HOME-} in
    /*) config_home=$XDG_CONFIG_HOME ;;
    *) config_home=$HOME/.config ;;
esac
config_dir=$config_home/$name
unit_dir=$config_home/systemd/user
settings=$config_dir/config.json
case ${XDG_DATA_HOME-} in
    /*) data_home=$XDG_DATA_HOME ;;
    *) data_home=$HOME/.local/share ;;
esac
gui_dir=$data_home/$name
menu_dir=$data_home/applications
gui_name=$name-settings

binary=$source_dir/$name
if [ ! -f "$binary" ]; then
    target_dir=${CARGO_TARGET_DIR:-"$source_dir/target"}
    cargo build --release --locked --manifest-path "$source_dir/Cargo.toml" --target-dir "$target_dir"
    binary=$target_dir/release/$name
fi

# Replacing the directory entry leaves a running executable usable until restart.
install_file() (
    temp=$(mktemp -- "$2.tmp.XXXXXXXX")
    trap 'rm -f -- "$temp"' EXIT
    install -m "$3" -- "$1" "$temp"
    if [ "$#" -eq 4 ]; then
        "$temp" "$4" > /dev/null
    fi
    mv -fT -- "$temp" "$2"
)

mkdir -p -- "$binary_dir" "$config_dir" "$unit_dir" "$gui_dir" "$menu_dir"
install_file "$binary" "$binary_dir/$name" 755 --help
install_file "$source_dir/$name.service" "$unit_dir/$name.service" 644
install_file "$source_dir/settings_backend.py" "$gui_dir/settings_backend.py" 644
install_file "$source_dir/$gui_name" "$gui_dir/$gui_name" 755
ln -sfT -- "$gui_dir/$gui_name" "$binary_dir/$gui_name"
(
    temp=$(mktemp -- "$menu_dir/.$name.XXXXXXXX")
    trap 'rm -f -- "$temp"' EXIT
    # Quote the Exec argument, then escape the enclosing desktop-entry value.
    launcher=$(printf '%s' "$gui_dir/$gui_name" |
        sed -z -e 's/[\\"$`]/\\&/g' -e 's/\\/\\\\/g' -e 's/%/%%/g' \
            -e 's/\n/\\n/g' -e 's/\r/\\r/g' -e 's/\t/\\t/g')
    cat > "$temp" <<EOF
[Desktop Entry]
Type=Application
Name=LOA State Recorder
Comment=View recorded data and change capture settings
Exec=/usr/bin/python3 "$launcher"
Icon=utilities-system-monitor
Terminal=false
Categories=System;Monitor;
EOF
    chmod 644 "$temp"
    mv -fT -- "$temp" "$menu_dir/$name.desktop"
)
if [ ! -f "$settings" ]; then
    (
        temp=$(mktemp -- "$config_dir/.defaults.XXXXXXXX")
        trap 'rm -f -- "$temp"' EXIT
        "$binary_dir/$name" --print-default-config > "$temp"
        # Publish complete defaults once, including when installs overlap.
        ln -T -- "$temp" "$settings" || [ -f "$settings" ]
    )
fi

printf 'Executable: %s\nSettings: %s\nSettings window: %s\n' "$binary_dir/$name" "$settings" "$binary_dir/$gui_name"
if [ "$start" = true ]; then
    systemctl --user daemon-reload
    systemctl --user enable "$name.service"
    systemctl --user restart "$name.service"
fi
