# User-Space, Flatpak & Non-APT Packages (ARM64)

- **Official ARM64 `.deb` packages**:
  - **Google Chrome** (`google-chrome-stable` `arm64`, from `https://dl.google.com/linux/direct/google-chrome-stable_current_arm64.deb`, auto-configures official `arm64` APT repo; paired with `bin/google-chrome` wrapper for `--remote-debugging-port=9222` and Chrome-installed Kodex PWA)
  - **Feishu** (`bytedance-feishu-stable` `arm64`)
  - **Clash Party** (`mihomo-party` v2.0.6 `arm64`, paired with `system/etc/systemd/system/clash-party-helper.{socket,service}`)
- **Flatpak (user `flathub` / USTC mirror, `aarch64`)**:
  - `org.telegram.desktop` (Telegram Desktop)
  - `com.qq.QQ` (Linux QQ)
  - `com.github.PintaProject.Pinta` (Pinta)
- **Official ARM64 tarballs / user binaries**:
  - **JetBrains Toolbox** (`linuxARM64`) → `~/.local/share/JetBrains/Toolbox/bin/`
  - **Zed** (`zed-linux-aarch64`) → `~/.local/zed.app/`
  - **Rnote** (`Stream29/rnote`, `feat/touch-two-finger-gestures`, native `aarch64` build) → `~/.local/bin/rnote`
  - **MySettings** (`Stream29/MySettings`, pure Python GTK4 + Libadwaita) → `~/.local/bin/mysettings` + `~/.config/mysettings/conf.d/10-hardware.toml`
  - **uv / uvx** (`aarch64-unknown-linux-gnu`), **Node.js** via `nvm` (`v26.3.0`), **Rust** via `rustup` (`stable`), **Kodex CLI & Daemon** (`linux-arm64`)
  - **PersonalSkills** → `~/ACodeSpace/push/PersonalSkills` symlinked into `~/.agents/`
