#!/bin/sh
# Remove only icon files; never runs Codette and never installs a launcher.
set -eu
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
name="codette-light-grayscale"
set_default=0
case "${1-}" in
    "") ;;
    --default) set_default=1; shift ;;
    --help|-h) printf '%s\n' "Usage: sh $0 [--default]" "Remove user-local named icons; --default also manages the codette alias."; exit 0 ;;
    *) printf '%s\n' "Unknown argument: $1" >&2; exit 2 ;;
esac
[ "$#" -eq 0 ] || { printf '%s\n' 'Too many arguments' >&2; exit 2; }
data_home=${XDG_DATA_HOME:-"$HOME/.local/share"}
case "$data_home" in /*) ;; *) printf '%s\n' 'XDG_DATA_HOME must be absolute' >&2; exit 2 ;; esac

for size in 16 22 24 32 48 64 72 96 128 192 256 512 1024; do
    src="$script_dir/hicolor/${size}x${size}/apps/$name.png"
    dest="$data_home/icons/hicolor/${size}x${size}/apps"
    if [ -f "$dest/$name.png" ] && cmp -s "$src" "$dest/$name.png"; then
        rm -f "$dest/$name.png"
    elif [ -f "$dest/$name.png" ]; then
        printf '%s\n' "Preserving modified icon: $dest/$name.png" >&2
    fi
    if [ "$set_default" = 1 ] && [ -f "$dest/codette.png" ] && cmp -s "$src" "$dest/codette.png"; then
        rm -f "$dest/codette.png"
    fi
 done
if command -v gtk-update-icon-cache >/dev/null 2>&1 && [ -d "$data_home/icons/hicolor" ]; then
    gtk-update-icon-cache -q -f -t "$data_home/icons/hicolor" 2>/dev/null || :
fi
printf '%s\n' "Removed unchanged $name under $data_home/icons/hicolor"
