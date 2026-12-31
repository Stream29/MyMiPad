# Xiaomi Pad 8 Pro (`piano`) HyperOS 4.0.5.0 Mainline Ubuntu Notes

## Baseline

- **Device**: Xiaomi Pad 8 Pro (`piano`, SM8750 / Snapdragon 8 Elite, 512 GB UFS, BOE 3200×2136 @ 120 Hz panel)
- **Stock Firmware Base**: HyperOS `OS4.0.5.0.XPYCNXM` (Android 15, security patch `2026-10-01`)
- **Mainline Baseline**: `xiaomipad-8pro-mainline` v1.6.7 (kernel `7.4.0-rc2-piano113`, Ubuntu 26.04 LTS ARM64)
- **Partition Layout**: Linux-only (`userdata` 16 GiB kept as emergency minimal Android, `linux_rootfs` 60 GiB, `linux_data` ~385 GiB for `/home`)

## Key HyperOS 4.0.5.0 Adaptations

1. **Per-Unit Boot Profile & DTB Rebinding**:
   - Upstream v1.6.7 prebuilt boot images target `OS3.0.303.0`. On `OS4.0.5.0`, extract `boot-profile.json` from the unit's own stock `boot_a`, `init_boot_a`, and `vendor_boot_a` (preserving OS4 fingerprint, rollback index, and security patch level).
   - Rebind the mainline `piano-boot.dtb` against the unit's stock OS4 `vendor_boot_a` base DTB and `dtbo_a` overlay, then place the rebound DTB at `/usr/lib/linux-image-<release>/piano-boot.dtb` so future `piano-boot-update` runs preserve OS4 compatibility.
2. **BOE Panel Touchscreen Y-Axis**:
   - Kernel reports `panel_vendor = boe` (`/sys/class/misc/nvt-thp-*/device/panel_vendor`).
   - On units whose BOE touch Y-axis is inverted under the default mapping, add top-level `"invert_y": true` to the private `/etc/piano/thp-calibration.json` (mode `0600`) and run `sudo systemctl restart piano-thp.service`.
3. **Wi-Fi / Bluetooth (WCN7860)**:
   - On this OS4.0.5.0 hardware revision, upstream v1.6.7 `ath12k` `.92` firmware and `gngbtfw20.mbn` / `gngbtnv20.b2e` operate cleanly with zero SMMU context faults; no PEACH workaround kernel patch is required.
4. **Power & Thermal**:
   - `piano` uses `tuned` + `tuned-ppd` (`piano-performance` / `piano-balanced` / `piano-powersave`), `s2idle` sleep (`/usr/lib/systemd/sleep.conf.d/50-piano-sleep.conf`), and `systemd-zram-generator` (`/usr/lib/systemd/zram-generator.conf.d/50-piano.conf`).
   - **Do not** install `power-profiles-daemon`, disk hibernation (`hibernate`), or x86/Intel tuning configs from `MyUbuntu`.

## Boot Slot Switching & Recovery

- Switch to minimal Android (slot A rollback store):
  ```bash
  sudo piano-boot-switch to-android --reboot
  ```
- Emergency hardware recovery to Android: with the keyboard cover open, hold **Volume Up + Volume Down for 10 seconds** (`piano-emergency-android.service`).
- Verify slot status and stored sets:
  ```bash
  sudo piano-boot-switch status
  sudo piano-boot-switch verify
  piano-check --markdown
  ```
- Fastboot fallback: flash the per-unit stock `android-set` triplet back to slot A with `tools/piano-switch.py`.
- Keep all per-unit backups (`abl_a/b`, LUN0–5 GPT headers, `boot/init_boot/vendor_boot/dtbo/vbmeta/persist`, `boot-signing.pem`, `android-set`) strictly outside Git in private encrypted/ignored storage.
