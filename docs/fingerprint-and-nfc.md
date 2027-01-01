# Xiaomi Pad 8 Pro (`piano`) Power-Key Fingerprint & FM19511 NFC Guide

This document records the verified persistent bringup of the Goodix side power-key fingerprint sensor and the Fudan FM19511 dual-interface NFC Type 2 tag on Ubuntu 26.04 Resolute ARM64 (`7.4.0-rc2-piano113-fp1`, stock `OS4.0.5.0.XPYCNXM`).

## 1. Kernel & DTB Architecture

- **Kernel release**: `7.4.0-rc2-piano113-fp1` based on `yzddmr6/linux-sm8750@e87020348141086978e542fcd9661fbf4359e82a`.
- **Minimal kernel config delta** over stock `7.4.0-rc2-piano113`:
  - `CONFIG_LOCALVERSION="-piano113-fp1"`
  - `CONFIG_UIO=y`, `CONFIG_UIO_PIANO_FINGERPRINT=y`
  - `CONFIG_QCOMTEE=y` (with `0434 + 0438` low-4 GiB CMA SHM support built in)
  - Preserves `CONFIG_RUST=y`, `CONFIG_ANDROID_BINDER_IPC_RUST=y` (Waydroid), `CONFIG_DMA_CMA=y`, `CONFIG_CMA_SIZE_MBYTES=32` (confirmed allocated at `0x00000000f0c00000`, strictly below 4 GiB), `CONFIG_SCSI_UFS_BSG=y`, `CONFIG_BLK_DEV_BSG=y`, and `CONFIG_COUNTER=m`.
- **Out-of-tree modules** installed under `/usr/lib/modules/7.4.0-rc2-piano113-fp1/extra/` (built against `7.4.0-rc2-piano113-fp1` without modifying `vmlinux`):
  - `ndef.ko` + `fm19511.ko` (from `hardware/fingerprint-nfc/nfc-ext-module/`)
  - `v4l2loopback.ko` (matching `piano-camerad.service`)
- **Board DTB** (`/usr/lib/linux-image-7.4.0-rc2-piano113-fp1/piano-boot.dtb`):
  - Compiled from `sm8750-xiaomi-piano-desktop.dts` and wrapped via `prepare-boot-dtb.py` (190 OS4 fixups isolated, `/__symbols__/arch_timer = "/timer"`).
  - Fingerprint: `vreg_l9b_3p3` (`ldo9`, fixed `3296000..3296000` uV HPM, no unverified `bob1`/`vdd-l8-l9-supply`) + `/fingerprint` (`GPIO73` reset, `GPIO85` IRQ).
  - NFC: `&i2c10` (`400 kHz`), `eeprom@57` (`fmsh,fm19511`, `GPIO209` falling-edge IRQ), and `&qup_i2c10_data_clk` strong pull-up (`bias-pull-up = <2200>`).
  - Per-unit BT and WLAN MACs are injected locally at boot-image build time from `/etc/piano/{bluetooth,wlan}-address` and never committed.

## 2. Power-Key Fingerprint Stack & Desktop Integration

### Hardware & Firmware Boundary

- Sensor: Goodix side power-key sensor (`sensor_type=5`, `chip_type=49`, `132x24` array, `max_templates=5`).
- Stock firmware & algorithm models are extracted strictly locally on the device using `hardware/fingerprint-nfc/extract/` and placed in `/lib/firmware/updates/` (`root:root`, `0644`):
  - `gfpia.elf` (reconstructed from `modem_a`)
  - `piano-goodix-cap-s.bin` (`308,544` B), `piano-goodix-cap-t.bin` (`308,544` B), `piano-goodix-dubai-u4.bin` (`298,120` B) (extracted from `odm_a:/lib64/libgf_hal.so`)
- Linux biometric templates and Gatekeeper credentials live in `/var/lib/piano-goodix/<uid>/` (`0700`/`0600`, `root:root`) under high-bit Linux UID `0x40000000 | uid`.
- **Shared RPMB notice**: Fingerprint enrollment invokes the stock signed `keymaster64` / Gatekeeper TA over `/dev/bsg/ufs-bsg0` and `/dev/bsg/0:0:0:49476`, which shares physical UFS RPMB hardware with Android. Deleting Linux files or rolling back boot images does not revert committed RPMB writes. Regular fingerprint verification (`verify`) does not open the RPMB backend.

### Non-Intrusive `libfprint`, `fprintd`, and `piano-keyboard-auth` Coordination

- Patched Resolute `libfprint-2.so.2.0.0` and `libfprint-2-tod.so.1` (preserving 144-byte TODv1 ABI) are staged in `/opt/piano-fingerprint/resolute-fp1/lib/aarch64-linux-gnu/` instead of overwriting `/usr/lib/aarch64-linux-gnu/`.
- Reference root-owned system files in this repository:
  - [`system/etc/udev/rules.d/70-piano-goodix-uio.rules`](../system/etc/udev/rules.d/70-piano-goodix-uio.rules) (`0644`, `root:root`)
  - [`system/etc/systemd/system/fprintd.service.d/10-piano-goodix.conf`](../system/etc/systemd/system/fprintd.service.d/10-piano-goodix.conf) (`0644`, `root:root`)
  - [`system/usr/local/libexec/piano-fp-kbauth-handoff`](../system/usr/local/libexec/piano-fp-kbauth-handoff) (`0755`, `root:root`)
- **Device access scope**: `DeviceAllow=char-uio rw` grants `fprintd.service` access to the `uio` device class (systemd cgroup device ACLs do not match sysfs `ATTR{name}` directly), while `70-piano-goodix-uio.rules` keeps `/dev/uio*` (`piano-goodix`) owned by `root:root` `0600`, alongside exact node allowances for `/dev/tee0`, `/dev/bsg/ufs-bsg0`, and `/dev/bsg/0:0:0:49476`.
- **Automatic QTEE `0x2000` coordination**: `piano-keyboard-auth.service` normally holds QTEE listener `0x2000` (read-only RPMB) for magnetic keyboard re-attachment handshakes, which conflicts with fingerprint enrollment (`Object_ERROR_BUSY -99`). The `fprintd` drop-in adds:
  ```ini
  ExecStartPre=+/usr/local/libexec/piano-fp-kbauth-handoff pause
  ExecStopPost=+/usr/local/libexec/piano-fp-kbauth-handoff resume
  ```
  `piano-fp-kbauth-handoff pause` is a no-op if `piano-keyboard-auth.service` is absent (`not-found`) or was already stopped by the administrator; only when it actively stops a running instance does it record `/run/piano-fp-kbauth-paused` (and fails startup if `stop` fails). When `fprintd.service` exits after its idle timeout, `resume` restarts `piano-keyboard-auth.service` only if that marker is present.

### PAM Policy

- Enabled via `pam-auth-update --enable fprintd` (original `/etc/pam.d/common-auth` backed up to `/var/backups/common-auth.before-fprintd`), with `max-tries=3 timeout=10` tuned for the narrow side sensor.
- Password authentication (`pam_unix.so`) remains enabled as fallback, and SSH remains public-key-only (`system/etc/ssh/sshd_config.d/10-key-only.conf`).

## 3. FM19511 NFC Type 2 Tag

### Hardware Capability Boundary

- Xiaomi Pad 8 Pro does **not** include an active NFC reader/card-emulation controller; its front top-right corner houses a passive dual-interface **Fudan FM19511 NFC Type 2 tag** on `I2C10` (`0x57`) with interrupt line `GPIO209`.
- **Expected behavior**:
  - **Active NFC readers (e.g., phones)** tapping the tablet's front top-right corner read the tag and trigger Linux `GPIO209` interrupts.
  - **Passive NFC accessories (e.g., NFC-pairing headphones, transit/access cards)** cannot trigger or pair with the tablet because two passive tags emit no RF carrier field.

### Linux Interfaces

- `/dev/ndef0` (`root:root`, `0600`): Type 2 NDEF message read/write (`type=2`, `readonly=0`; `capacity` is computed dynamically by `type2.c` and reports `318` bytes on the observed factory FM19511 layout).
- `/sys/bus/nvmem/devices/fm19511-*/nvmem` (`root:root`, `0400`/`force_ro=1` by default): 408-byte raw Type 2 user area.
- `/sys/bus/counter/devices/counter0` (`name=fm19511`): `count0/count` (RF activity) and `count1/count` (RF field removal) driven by `GPIO209` falling-edge IRQ (`msmgpio 209 Edge 4-0057`).

Before writing any custom NDEF message to `/dev/ndef0`, back up the stock 128-byte MiLink record locally outside Git:

```bash
umask 077
sudo cat /dev/ndef0 > ~/piano-original.ndef
sudo cat /sys/bus/nvmem/devices/fm19511-*/nvmem > ~/piano-original.bin
```

## 4. Persistent Deployment & Rollback

- Standard `dracut` generates `/boot/initrd.img-7.4.0-rc2-piano113-fp1` (keeping `ath12k_wifi7` out of the initrd so Wi-Fi loads after rootfs mount).
- `piano-boot-update 7.4.0-rc2-piano113-fp1` + `piano-boot-switch to-ubuntu --only-if-ubuntu` builds the OS4 AVB-signed v4 set and writes `boot_a`, `init_boot_a`, and `vendor_boot_a` (leaving `dtbo_a` untouched).
- **Rollback**:
  - Boot set: `/var/lib/piano/switch/ubuntu.prev` retains the previous verified `7.4.0-rc2-piano113` set and `/var/lib/piano/switch/android` retains the stock Android set. Check integrity with `sudo piano-boot-switch verify`; to actually roll back Slot A to stock `7.4.0-rc2-piano113`, flash the three images from `/var/lib/piano/switch/ubuntu.prev/` (`boot.img`, `init_boot.img`, `vendor_boot.img`) from bootloader Fastboot or rebuild/switch via `sudo piano-boot-update 7.4.0-rc2-piano113`.
  - PAM: `sudo pam-auth-update --disable fprintd` (or restore `/var/backups/common-auth.before-fprintd`).
  - `fprintd` & `udev`: first stop `fprintd.service` (so `ExecStopPost` runs `resume` while the drop-in is still active), then remove `/etc/systemd/system/fprintd.service.d/10-piano-goodix.conf`, `/usr/local/libexec/piano-fp-kbauth-handoff`, and `/etc/udev/rules.d/70-piano-goodix-uio.rules`; run `sudo udevadm control --reload-rules && sudo systemctl daemon-reload`; if `/run/piano-fp-kbauth-paused` remains, remove it and run `sudo systemctl start piano-keyboard-auth.service`.
- **APT update note**: Future `linux-image-*-piano*` APT updates may invoke `zz-piano-boot` and replace Slot A with the upstream kernel; keep `hardware/fingerprint-nfc/` handy to forward-port or re-apply.
