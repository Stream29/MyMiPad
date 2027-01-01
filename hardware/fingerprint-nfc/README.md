# Piano Power-Key Fingerprint & FM19511 NFC Open-Source Bringup Assets

This directory tracks the open-source kernel patches, out-of-tree NFC module sources, Ubuntu 26.04 Resolute `libfprint` patches, and device-local read-only firmware extraction scripts used on Xiaomi Pad 8 Pro (`piano`, SM8750, `7.4.0-rc2-piano113-fp1`).

> **Security & Licensing Boundary**
>
> **Never commit proprietary vendor firmware, extracted model binaries, per-unit MAC addresses, device serial numbers, signing keys, or user biometric data.** Stock `gfpia.elf` and the three Goodix algorithm models (`piano-goodix-cap-s.bin`, `piano-goodix-cap-t.bin`, `piano-goodix-dubai-u4.bin`) must be extracted locally from the tablet's own partitions and installed privately under `/lib/firmware/updates/`.

## Contents

### 1. Kernel Patches (`patches/kernel/`)

Applied in order with `git apply` / `patch -p1` against `yzddmr6/linux-sm8750@e87020348141086978e542fcd9661fbf4359e82a` (`7.4.0-rc2-piano113`; note `0006` is a plain unified diff without a `git format-patch` header):

1. `0001-uio-piano-fingerprint-control-linux-7.4.patch` — Linux 7.4 port of the UIO board-control driver (`xiaomi,piano-goodix-control`, `drivers/uio/uio_piano_fingerprint.c`; GPIO73 reset, GPIO85 IRQ, L9B regulator lifecycle, SMP IRQ locking fixes).
2. `0002-arm64-dts-qcom-sm8750-xiaomi-piano-fingerprint-control-draft.patch` — Board DTS baseline adding `vreg_l9b_3p3` (`3296000..3296000` uV HPM, no unverified `bob1`/`vdd-l8-l9-supply`) and `/fingerprint` in disabled state.
3. `0003-qcomtee-cma-public-and-large-linux-7.4.patch` — Combines Project-SunUEFI `0434` and `0438` on `drivers/tee/qcomtee/shm.c` so both large signed TAs (> 4 MiB) and public SHM buffers use the low-4 GiB default CMA pool (`0xf0c00000`, 32 MiB) while keeping small `TEE_SHM_PRIV` messages on buddy allocation.
4. `0004-piano-enable-goodix-control.patch` — Enables `vreg_l9b_3p3` and `/fingerprint` (`status = "okay"`).
5. `0005-arm64-dts-qcom-sm8750-piano-add-disabled-fm19511-nfc-tag.patch` — Adds `&i2c10` (`400 kHz`), `eeprom@57` (`fmsh,fm19511`, `GPIO209` falling-edge IRQ), and sleep/IRQ pinctrl states in disabled state.
6. `0006-piano-enable-fm19511-nfc-strong-pullup.patch` — Enables `&i2c10` and `eeprom@57` (writable `/dev/ndef0`, default NVMEM `force_ro=1`) and applies the stock OS4 strong I2C pull-up (`bias-pull-up = <2200>` on `&qup_i2c10_data_clk`).

### 2. Out-of-Tree FM19511 + NDEF Kernel Modules (`nfc-ext-module/`)

Built cleanly against an already-compiled `7.4.0-rc2-piano113-fp1` kernel tree via external Kbuild (`M=...`) without modifying `vmlinux`:

- `ndef.ko` (`core.c`, `type2.c`, `internal.h`, `include/linux/ndef.h`): exposes `/dev/ndef0` for Type 2 NDEF read/write (`type2.c` dynamically computes the writable ceiling before lock/reserved/trailing metadata; on the observed factory FM19511 layout this preserves the trailing 80-byte UID/config region and exposes `318 B` writable capacity).
- `fm19511.ko` (`fm19511.c`): exposes the 408-byte Type 2 NVMEM area (`/sys/bus/nvmem/devices/fm19511-*/nvmem`), binds `/dev/ndef0`, and reports GPIO209 RF field enter/leave events via Linux `counter` (`counter0`, `name=fm19511`).

### 3. Ubuntu 26.04 Resolute `libfprint` Patches (`patches/libfprint/`)

Applied in order against Ubuntu `libfprint` `1:1.95.1+tod1-0ubuntu2`:

1. `0001-resolute-named-uio.patch` — Adds `FPI_DEVICE_UDEV_SUBTYPE_UIO` and `uio_name` enumeration while adjusting `TOD_PADDING_ALIGNED` to preserve the 144-byte `FpIdEntry` TODv1 layout and existing field offsets (`driver_data` before the udev union).
2. `0002-resolute-piano-goodix-backend.patch` — Integrates the `piano_goodix` driver, native `/dev/tee0` QTEE backend, and pinned QCBOR sources directly into Resolute's Meson build (`-Ddrivers=all -Dtod=true`). Deployed into a versioned private library directory (`/opt/piano-fingerprint/resolute-fp1/lib/aarch64-linux-gnu/`) scoped solely to `fprintd.service` so system `/usr/lib` packages remain untouched.

### 4. Device-Local Read-Only Extraction Scripts (`extract/`)

All three scripts open inputs strictly read-only, refuse to write inside any Git working tree, and refuse (even with `--force`) to overwrite non-regular files, symlinks, or their own input paths:

- `reconstruct-goodix.py` — Reassembles `gfpia.elf` from stock `modem_a` (`/image/gfpia.mdt` + `.bNN`) via `/usr/bin/mtype` or a local extracted directory.
- `read-lp-odm.py` — Strict read-only Android LP metadata parser & logical partition inspector/exporter (verifies primary/backup geometry and slot SHA-256 checksums, distinguishes 0-byte COW placeholders from non-empty COW snapshots, probes ext4/EROFS superblocks).
- `extract-models.py` — Extracts `__asp_CAP_S_2_bin` (308,544 B), `__asp_CAP_T_2_bin` (308,544 B), and `DLWeightLightDubaiU4_12_10_14MisTouch` (298,120 B) from stock `/odm/lib64/libgf_hal.so` via ELF64 `SHT_DYNSYM`.

## Upstream Sources & Licenses

- **Kernel baseline**: `yzddmr6/linux-sm8750` (`e87020348141086978e542fcd9661fbf4359e82a`), `GPL-2.0-only` / DTS `BSD-3-Clause`.
- **Fingerprint QTEE/UIO/libfprint backend & FM19511/NDEF drivers**: `slwyts/Project-SunUEFI` (`0434`, `0437`, `0438`, `0678`, `0719`–`0725`, `linux/userspace/fingerprint/*`, `patches/libfprint/1.94.100/*`), preserving original authors (`slwyts`, `Cryolitia PukNgae`) and original SPDX licenses (`GPL-2.0-only`, `BSD-3-Clause`, `BSD-3-Clause-Clear`, `LGPL-2.1-or-later`).
- **QCBOR**: `laurencelundblade/QCBOR` (`d38b27141766c17f1a2e85747277d5c9af578452`), `BSD-3-Clause`.
- **Camera loopback**: `third_party/v4l2loopback` from `yzddmr6/xiaomipad-8pro-mainline` (`GPL-2.0-only`), built out-of-tree against the same `7.4.0-rc2-piano113-fp1` kernel tree.

For full architecture, PAM integration, `fprintd` / `piano-keyboard-auth` coordination, NFC passive-tag hardware boundaries, and rollback steps, see [`../../docs/fingerprint-and-nfc.md`](../../docs/fingerprint-and-nfc.md).
