# Root-Owned System Reference Files

Copy files into `/` with `root:root` ownership and the intended mode; **never symlink `/etc` or `/usr` targets into a user-writable checkout**.

- `etc/apt/preferences.d/99-piano-block-x1e` (`0644`, `root:root`): Permanently blocks `hwe-qcom-x1e-meta` and `ubuntu-x1e-settings*` from stuffing 42 MiB of X1E laptop firmware into `dracut` initrd and overflowing the 96 MiB `boot_a` partition.
- `etc/udev/rules.d/80-piano-charge-limit.rules` (`0644`, `root:root`): Sets dual-cell `bq27z561-[01]` UPower `CHARGE_LIMIT="93,98"` (ThinkPad parity), managed via `/usr/local/libexec/mipad-charge-ctl`.
- `usr/local/libexec/mipad-charge-ctl` (`0755`, `root:root`): Restricted root helper accepting strictly one of `conservation`, `preserve80`, `inhibit`, `full` with file locking, idempotency, targeted udev reload, UPower readiness wait, and rollback on failure.
- `usr/share/polkit-1/actions/io.github.stream29.mipad.charge.policy` (`0644`, `root:root`): Dedicated Polkit action `io.github.stream29.mipad.charge.set` bound exclusively to `/usr/local/libexec/mipad-charge-ctl` (default `no` for all subjects).
- `etc/polkit-1/rules.d/60-mipad-charge.rules` (`0644`, `root:root`): Authorizes local, active `sudo`-group users to invoke `io.github.stream29.mipad.charge.set` as `root` for `/usr/local/libexec/mipad-charge-ctl` without repeated password prompts.
- `etc/ssh/sshd_config.d/10-key-only.conf` (`0644`, `root:root`): Enables public-key-only SSH across all interfaces (`ssh.socket`, `ufw allow 22/tcp`) and disables password/root logins.
- `etc/systemd/system/clash-party-helper.{socket,service}` (`0644`, `root:root`): Privileged helper enabling Clash Party TUN mode without repeated elevation prompts.
- `/etc/piano/*`: Per-device private identity, boot profile, signing key, and BOE touchscreen calibration (including `"invert_y": true`). **Never commit `/etc/piano/*` to Git.**
