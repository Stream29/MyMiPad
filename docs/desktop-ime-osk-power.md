# Desktop, Input Method, On-Screen Keyboard, Power & Rnote Notes

## 1. Input Method (Fcitx 5 + Rime `rime_ice` + Mozc)

- `piano-ubuntu-desktop` ships `/usr/lib/systemd/user/tablet-fcitx5.service` and `/usr/libexec/tablet-input-method`.
- Once `/usr/bin/fcitx5` is installed, GNOME automatically starts Fcitx 5 in place of IBus on login, serving the IBus protocol so Wayland/Xwayland apps, `kimpanel@kde.org`, and the tablet on-screen keyboard all cooperate cleanly.
- **Important**: Do **not** install `~/.config/environment.d/90-fcitx.conf` (`GTK_IM_MODULE=fcitx`) from `MyUbuntu`; let `tablet-fcitx5.service` manage the session path so touch candidate selection and OSK input keep working.
- Release GNOME's native `<Super>space` binding (`switch-input-source=['XF86Keyboard']`) so Fcitx 5's `<Super>space` trigger works without conflict.
- Declarative Fcitx 5 configs live in `home/.config/fcitx5/` and Rime patches in `home/.local/share/fcitx5/rime/`. Keep `installation.yaml`, `sync/`, and `*.userdb` local to each device.

## 2. Tablet On-Screen Keyboard Without Physical Keyboard

- Enable the bundled `osk-tablet@tablet-linux` GNOME Shell 50 extension (`gnome-extensions enable osk-tablet@tablet-linux`).
- Keep `org.gnome.desktop.a11y.applications screen-keyboard-enabled = false`.
- The Xiaomi magnetic keyboard exposes `Xiaomi Keyboard Tablet Mode` (`SW_TABLET_MODE`):
  - **Keyboard attached**: OSK stays hidden while typing on the hardware keyboard.
  - **Keyboard detached or folded back**: tapping any text field automatically opens the full-width tablet OSK (with arrow keys, editing row, Esc/Tab/clipboard history, and direct forwarding to Fcitx 5 so Rime candidates appear above the keyboard).
  - You can also swipe up from the bottom edge of the screen to summon the OSK manually at any time.

## 3. Automatic Power Profile Switching (`tuned-ppd`)

- `piano` provides the standard `org.freedesktop.UPower.PowerProfiles` D-Bus interface via `tuned-ppd` without installing `powerprofilesctl`.
- [`../bin/auto-power-profile`](../bin/auto-power-profile) (`auto-power-profile.service`) watches `upower --monitor` and sets `ActiveProfile` over D-Bus:
  - **AC power (`OnBattery = false`)** → `balanced` (`piano-balanced`, retains full 3.53/4.32 GHz boost while avoiding 2.9 GHz idle floor)
  - **Battery (`OnBattery = true`)** → `power-saver` (`piano-powersave`)
- GNOME power settings match `MyUbuntu` on AC (`sleep-inactive-ac-type='nothing'`, `idle-dim=true`, `idle-delay=0` (keeps AC screen awake while dimming on idle), `power-button-action='suspend'`, `lock-delay=30`, `ubuntu-lock-on-suspend=true`) while preserving `sleep-inactive-battery-type='suspend'` for tablet battery life.

## 4. Native ARM64 Rnote (`Stream29/rnote`)

- Built natively on `aarch64` from the `feat/touch-two-finger-gestures` branch (Capture-phase 2-finger zoom/pan during `touch-drawing` + velocity-pressure calligraphic stroke tapering):
  ```bash
  meson setup --prefix="$HOME/.local" -Dprofile=default -Dcli=false _mesonbuild
  ninja -C _mesonbuild install
  strip --strip-debug "$HOME/.local/bin/rnote"
  glib-compile-schemas "$HOME/.local/share/glib-2.0/schemas"
  ```
- Installed launcher: `home/.local/share/applications/rnote.desktop` (appears in both Dock and the `Draw` app folder).
