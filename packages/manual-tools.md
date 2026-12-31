# User-Space & Non-APT Packages (ARM64)

- **Clash Party (`mihomo-party` v2.0.6 `arm64`)**: Installed from `mihomo-party-org/clash-party` ARM64 `.deb`, paired with `system/etc/systemd/system/clash-party-helper.{socket,service}` and non-secret DNS/TUN baseline from `DeviceManagement/mihomo/`.
- **uv / uvx**: Installed to `~/.local/bin/` from `astral-sh/uv` (`aarch64-unknown-linux-gnu`).
- **Node.js**: Installed via `nvm` (`v26.3.0`, `linux-arm64`).
- **Rust**: Installed via `rustup` (`stable`, `aarch64-unknown-linux-gnu`).
- **Rnote**: Built natively on `aarch64` from `Stream29/rnote` (`feat/touch-two-finger-gestures`) and installed to `~/.local/bin/rnote`.
- **Kodex CLI & Daemon**: Installed to `~/.local/bin/kodex` (`linux-arm64`) and enrolled via `kodex daemon enroll` (credentials kept exclusively in local `~/.kodex/auth.yml`, never committed).
- **PersonalSkills**: Synced to `~/ACodeSpace/push/PersonalSkills` and symlinked into `~/.agents/` per `personal-agent-home`.
