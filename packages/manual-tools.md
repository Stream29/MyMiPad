# User-Space, Flatpak & Non-APT Packages (ARM64)

- **Flatpak (user `flathub` / USTC mirror, `aarch64`)**:
  - `org.chromium.Chromium` (native ARM64 Blink browser replacing x86-only Google Chrome in the Dock + standalone Kodex PWA launcher)
  - `org.telegram.desktop` (Telegram Desktop)
  - `com.qq.QQ` (Linux QQ)
  - `com.github.PintaProject.Pinta` (Pinta)
- **Official ARM64 `.deb` packages**:
  - **Feishu** (`bytedance-feishu-stable` `arm64`)
  - **Clash Party** (`mihomo-party` v2.0.6 `arm64`, paired with `system/etc/systemd/system/clash-party-helper.{socket,service}`)
- **Official ARM64 tarballs / user binaries**:
  - **JetBrains Toolbox** (`linuxARM64`) → `~/.local/share/JetBrains/Toolbox/bin/`
  - **Zed** (`zed-linux-aarch64`) → `~/.local/zed.app/`
  - **Rnote** (`Stream29/rnote`, `feat/touch-two-finger-gestures`, native `aarch64` build) → `~/.local/bin/rnote`
  - **MySettings** (`Stream29/MySettings`, pure Python GTK4 + Libadwaita) → `~/.local/bin/mysettings` + `~/.config/mysettings/conf.d/10-hardware.toml`
  - **uv / uvx** (`aarch64-unknown-linux-gnu`), **Node.js** via `nvm` (`v26.3.0`), **Rust** via `rustup` (`stable`), **Kodex CLI & Daemon** (`linux-arm64`)
  - **PersonalSkills** → `~/ACodeSpace/push/PersonalSkills` symlinked into `~/.agents/`
