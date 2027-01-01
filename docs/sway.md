# Sway User Configuration on Xiaomi Pad 8 Pro (`piano`)

Synced from ThinkPad (`MyUbuntu`) Sway keybindings and compatible user-space settings, scoped strictly to Sway user files (`~/.config/sway/` and `~/.local/bin/sway*`) without modifying `keyd`, PAM, GNOME, or Fcitx in other sessions.

## Files

- `home/.config/sway/config`: Inherits `/etc/sway/config` (retaining workspaces `Mod4+1..0`, window focus/move/layout/fullscreen/floating/scratchpad/resize/reload/media keys) and applies ThinkPad-parity overrides:
  - `Super+E` (`Mod4+e`): Exits Sway directly back to the launching TTY without closing the shell (`unbindsym Mod4+Shift+e`, `unbindsym Mod4+e`, `bindsym Mod4+e exit`).
  - `Ctrl+Alt+Shift+Escape` (`Control+Mod1+Shift+Escape`): Non-Super exit shortcut usable on compact/internal keyboards, confirmed via `swaynag`.
  - `Super+Q` (`Mod4+q`): Closes the focused window without `Shift`.
  - `Super+Enter` (`Mod4+Return`): Opens `foot` directly.
  - `Super+D` (`Mod4+d`): Runs `bin/sway-launcher` (`wofi --show drun` when installed, falling back to `wmenu-run`).
  - `Super+Space` (`Mod4+space`): Unbound so the input method keeps `<Super>space`.
- `home/.config/sway/common.conf`: Shared device-safe settings:
  - `Super+L` (`Mod4+l`) & `before-sleep`: Starts `bin/sway-session-lock watch` (per-compositor `swayidle` listener handling `lock` and `before-sleep`, no idle timer, automatic teardown on Sway `shutdown`) and binds `Mod4+l` to `bin/sway-session-lock lock` (`swaylock --ready-fd`). Never fakes lock if `swaylock` is missing.
  - `Alt+S` (`Mod1+s`): Runs `bin/sway-screenshot` (`grim` + `slurp` + `jq` + `swappy`/`wl-copy`; checks dependencies up front).
  - Graphical Polkit authentication inside Sway: Starts `bin/sway-polkit-agent`, which launches a single `/usr/lib/policykit-1-gnome/polkit-gnome-authentication-agent-1` per standalone Sway session via `flock`, terminates on Sway `shutdown`, and refuses to start inside a GDM/GNOME login session so GNOME Shell's built-in Polkit agent is never displaced.
  - Touchpad defaults via generic `input type:touchpad` (tap-to-click, LRM tap map, natural scroll, two-finger scroll, DWT, no middle emulation).
  - `bar bar-0` with `tray_output none` (so GNOME keeps `StatusNotifierWatcher`) and `status_command $HOME/.local/bin/swaybar-status` (supports dual-cell `bq27z561-0`/`bq27z561-1` battery readout alongside `BAT*` fallback).
  - Solid dark fallback background (`#151922`) plus `include local.d/*.conf` for host-local wallpaper overrides (e.g. `~/.config/sway/local.d/10-wallpaper.conf`).

## Intentionally Excluded from ThinkPad

- ThinkPad output names and scaling (`eDP-1`, `DP-1`).
- ThinkPad lid-switch panel power rules (`bindswitch lid:* output eDP-1`).
- Cross-session clipboard bridge (`sway-gnome-clipboard-sync`).
- Cross-session Fcitx/Kimpanel controller (`sway-fcitx`) so GNOME's Fcitx and extensions are never touched.
- PAM, global GNOME settings, and `keyd` changes.

## Package Dependencies

- Installed on tablet (`dpkg` `ii`): `sway`, `foot`, `wmenu` (`wmenu-run`), `wofi`, `swaylock`, `swayidle`, `grim`, `slurp`, `swappy`, `policykit-1-gnome`, `jq`, `wl-clipboard` (`wl-copy`/`wl-paste`).
- Remaining optional gap: `brightnessctl` (referenced by `/etc/sway/config`'s `XF86MonBrightnessDown` / `XF86MonBrightnessUp` bindings; not installed yet).
