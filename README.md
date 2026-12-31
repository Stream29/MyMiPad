# MyMiPad

Declarative Linux desktop configuration, power policy, input method setup, and operational documentation for **Xiaomi Pad 8 Pro (`piano`, Snapdragon 8 Elite / SM8750, ARM64)** running mainline Ubuntu 26.04 LTS (`xiaomipad-8pro-mainline`, HyperOS 4.0.5.0 base).

This repository mirrors the declarative design of [`MyUbuntu`](https://github.com/Stream29/MyUbuntu) while keeping hardware-specific adaptations isolated for `piano`. **It is not a live configuration tree**: privileged files under `system/` must be copied as independent `root:root` files, and per-device private identity/calibration/signing material under `/etc/piano/` is never committed here.

## Layout

- `docs/`:
  - [`docs/os4-install-and-recovery.md`](docs/os4-install-and-recovery.md): HyperOS 4.0.5.0 boot-profile/DTB adaptation, BOE touchscreen `invert_y` note, Linux-only partition layout, slot switching, and recovery procedures.
  - [`docs/desktop-ime-osk-power.md`](docs/desktop-ime-osk-power.md): Tablet on-screen keyboard (`osk-tablet@tablet-linux` + `SW_TABLET_MODE`), Fcitx 5 + Rime (`rime_ice`) integration via `tablet-fcitx5.service`, `tuned-ppd` automatic power profile switching, and ARM64 Rnote build notes.
- `bin/`:
  - [`bin/auto-power-profile`](bin/auto-power-profile): Monitors UPower `OnBattery` and switches `org.freedesktop.UPower.PowerProfiles` (`tuned-ppd`) between `performance` (AC) and `power-saver` (battery) via D-Bus.
  - [`bin/apply-user-config`](bin/apply-user-config): Idempotently applies declarative user configs (`home/` and `gnome/`) to `$HOME` on the tablet.
- `gnome/`: Declarative GNOME Shell 50 settings ([`gnome/dconf-settings.ini`](gnome/dconf-settings.ini)), application folder hierarchy ([`gnome/app-folders.ini`](gnome/app-folders.ini)), and extension inventory ([`gnome/extensions.json`](gnome/extensions.json)).
- `home/`: Mirrors user-level `$HOME` config sources (`~/.config/fcitx5`, `~/.config/tmux`, `~/.config/systemd/user`, `~/.local/share/fcitx5/rime/*.custom.yaml`, `~/.local/share/applications/rnote.desktop`).
- `packages/`: Curated ARM64 APT package list ([`packages/apt-packages.txt`](packages/apt-packages.txt)) and user-space toolchain notes ([`packages/manual-tools.md`](packages/manual-tools.md)).
- `system/`: Reference sources for root-owned system configs (key-only SSH drop-in and Clash Party privileged helper units).

## Security Boundary

Never commit per-device private files or credentials into this repository:
- `/etc/piano/{boot-profile.json,boot-signing.pem,boot-partitions.json,thp-calibration.json,bluetooth-address,wlan-address}`
- Sensor calibration archives, stock UFS/GPT/ABL/boot backups
- Proxy subscriptions, Tailscale keys, Kodex auth configs, or private SSH/GPG keys
