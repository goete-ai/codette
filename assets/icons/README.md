# Codette icons

The Codette icon (an infinity loop of open books under a cadet cap) in four appearances. Each has
the same set of files.

| Folder | Use on |
| --- | --- |
| `light-color/` | Light backgrounds; the default |
| `dark-color/` | Dark backgrounds |
| `light-grayscale/` | Light backgrounds, monochrome contexts |
| `dark-grayscale/` | Dark backgrounds, monochrome contexts |

![All four appearances](appearance-overview.png)

## Files in each variant

| Path | Platform | Contents |
| --- | --- | --- |
| `macos/Codette-<Variant>.icns` | macOS | 16-1024 px, 1x and 2x |
| `windows/codette-<variant>.ico` | Windows | 16-256 px, 32-bit with transparency |
| `linux/hicolor/<size>/apps/codette-<variant>.png` | Linux | 13 sizes, 16-1024 px, freedesktop icon theme layout |
| `linux/install-icons.sh`, `linux/uninstall-icons.sh` | Linux | Install to or remove from `$XDG_DATA_HOME/icons/hicolor` |
| `codette-<variant>-256.png` | Anywhere | A 256 px PNG, used by the top-level README |

All icons have transparent backgrounds. The light variants keep their opaque page panels inside the
loops; they are part of the artwork.

## Linux launcher

Codette is a terminal program, so it has no app bundle or executable to embed an icon in. To give
it a launcher on a Linux desktop:

```sh
sh assets/icons/light-color/linux/install-icons.sh --default   # also installs the generic "codette" icon name
cp assets/icons/codette.desktop.example ~/.local/share/applications/codette.desktop
# then edit the Exec line's paths
```

`uninstall-icons.sh --default` removes the icons again, leaving any you have modified in place.
Without `--default`, the scripts install or remove only that variant's own icon name, so several
variants can be installed side by side.

## Provenance

These files are a subset of the generated Codette icon bundle. The bundle also had a PNG series
from 16 to 1024 px, Xcode `.iconset`/`.appiconset` folders, MSIX tile assets, the unprocessed source
art, and its build and verification tools. If a native app build needs those, regenerate them from
the 1024 px Linux icon.
