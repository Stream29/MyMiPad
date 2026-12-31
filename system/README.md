# Root-Owned System Reference Files

Copy files into `/` with `root:root` ownership and the intended mode; **never symlink `/etc` into a user-writable checkout**.

- `etc/apt/preferences.d/99-piano-block-x1e` (`0644`, `root:root`): Permanently blocks `hwe-qcom-x1e-meta` and `ubuntu-x1e-settings*` from stuffing 42 MiB of X1E laptop firmware into `dracut` initrd and overflowing the 96 MiB `boot_a` partition.
- `etc/udev/rules.d/80-piano-charge-limit.rules` (`0644`, `root:root`): Sets dual-cell `bq27z561-[01]` UPower `CHARGE_LIMIT="93,98"` (ThinkPad parity), managed interactively via `bin/mipad-hw-ctl`.
- `etc/ssh/sshd_config.d/10-key-only.conf` (`0644`, `root:root`): Enables public-key-only SSH across all interfaces (`ssh.socket`, `ufw allow 22/tcp`) and disables password/root logins.
- `etc/systemd/system/clash-party-helper.{socket,service}` (`0644`, `root:root`): Privileged helper enabling Clash Party TUN mode without repeated elevation prompts.
- `/etc/piano/*`: Per-device private identity, boot profile, signing key, and BOE touchscreen calibration (including `"invert_y": true`). **Never commit `/etc/piano/*` to Git.**
