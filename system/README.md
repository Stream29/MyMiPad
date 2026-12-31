# Root-Owned System Reference Files

Copy files into `/` with `root:root` ownership and the intended mode; **never symlink `/etc` into a user-writable checkout**.

- `etc/ssh/sshd_config.d/10-key-only.conf` (`0644`, `root:root`): Enables public-key-only SSH across all interfaces (`ssh.socket`, `ufw allow 22/tcp`) and disables password/root logins. Remember to disable `piano-devmode` (`sudo piano-devmode off`) so USB gadget/sleep inhibition is released.
- `etc/systemd/system/clash-party-helper.{socket,service}` (`0644`, `root:root`): Privileged helper enabling Clash Party TUN mode without repeated elevation prompts (`systemctl daemon-reload && systemctl enable --now clash-party-helper.socket`).
- `/etc/piano/*`: Per-device private identity, boot profile, signing key, and BOE touchscreen calibration (including `"invert_y": true`). **Never commit `/etc/piano/*` to Git.**
