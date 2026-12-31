#!/usr/bin/env python3
"""Offline unit tests for mipad-charge-ctl (B1 root helper) and mipad-hw-ctl."""

from __future__ import annotations

import fcntl
import importlib.machinery
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def load_script(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


charge_ctl = load_script("mipad_charge_ctl", REPO / "system/usr/local/libexec/mipad-charge-ctl")
hw_ctl = load_script("mipad_hw_ctl", REPO / "bin/mipad-hw-ctl")


class FakeChargeRig:
    def __init__(self, tmp: Path, *, behav="auto", start=93, end=98, upower=True, shared_sync=False):
        self.root = tmp / "power_supply"
        self.udev = tmp / "etc/udev/rules.d/80-piano-charge-limit.rules"
        self.behav_file = tmp / "var/lib/tablet-charge/behaviour"
        self.lock = tmp / "run/mipad-charge-ctl.lock"

        self.upower_state = {"battery_bq27z561_0": upower, "battery_bq27z561_1": upower}
        self.commands: list[list[str]] = []
        self.fail_on_cmd: str | None = None
        self.upower_not_ready_polls = 0
        self.now = 0.0
        self.write_order: list[tuple[str, str, str]] = []
        self.shared_sync = shared_sync

        for b in charge_ctl.BATTERIES:
            d = self.root / b
            d.mkdir(parents=True)
            (d / "charge_behaviour").write_text(
                "[auto] inhibit-charge\n" if behav == "auto" else "auto [inhibit-charge]\n",
                encoding="utf-8",
            )
            (d / "charge_control_start_threshold").write_text(f"{start}\n", encoding="utf-8")
            (d / "charge_control_end_threshold").write_text(f"{end}\n", encoding="utf-8")

        self.udev.parent.mkdir(parents=True)
        self.udev.write_text(charge_ctl.format_udev_rule(93, 98), encoding="utf-8")

        self.behav_file.parent.mkdir(parents=True)
        self.behav_file.write_text(f"{behav}\n", encoding="utf-8")

        self.env = charge_ctl.RuntimeEnv(
            power_supply_root=self.root,
            udev_rule_path=self.udev,
            behav_state_path=self.behav_file,
            lock_path=self.lock,
            geteuid=lambda: 0,
            run_cmd=self.run_cmd,
            chown_enabled=False,
            sleep=self._sleep,
            monotonic=self._monotonic,
        )

    def _sleep(self, sec: float) -> None:
        self.now += sec

    def _monotonic(self) -> float:
        return self.now

    def run_cmd(self, argv, **kwargs):
        self.commands.append(list(argv))
        joined = " ".join(argv)
        if self.fail_on_cmd and self.fail_on_cmd in joined:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="simulated failure")

        if argv[0] == charge_ctl.BIN_GDBUS:
            dev = Path(argv[argv.index("--object-path") + 1]).name
            method = argv[argv.index("--method") + 1]
            if method.endswith("Properties.Get"):
                prop = argv[-1]
                if prop == "ChargeThresholdSupported":
                    if self.upower_not_ready_polls > 0:
                        self.upower_not_ready_polls -= 1
                        return subprocess.CompletedProcess(
                            argv, 1, stdout="", stderr="Error: org.freedesktop.DBus.Error.NameHasNoOwner"
                        )
                    return subprocess.CompletedProcess(argv, 0, stdout="(<true>,)\n", stderr="")
                if prop == "ChargeThresholdEnabled":
                    val = "true" if self.upower_state[dev] else "false"
                    return subprocess.CompletedProcess(argv, 0, stdout=f"(<{val}>,)\n", stderr="")
            if method.endswith("EnableChargeThreshold"):
                self.upower_state[dev] = argv[-1] == "true"
                return subprocess.CompletedProcess(argv, 0, stdout="()\n", stderr="")

        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")


class TestChargeCtl(unittest.TestCase):
    def test_cli_whitelist_rejects_invalid_args_and_flags(self):
        bad_invocations = [
            [],
            ["conservation", "extra"],
            ["--path=/tmp/x"],
            ["--apply-charge-root", "conservation"],
            ["CONSERVATION"],
            ["bypass"],
            ["--help"],
        ]
        for argv in bad_invocations:
            self.assertEqual(charge_ctl.main(argv), charge_ctl.EXIT_INVALID_ARG, f"Failed for {argv}")

    def test_non_root_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            rig = FakeChargeRig(Path(td))
            rig.env.geteuid = lambda: 1000
            self.assertEqual(charge_ctl.execute_mode("conservation", rig.env), charge_ctl.EXIT_NOT_ROOT)

    def test_lock_busy_returns_exit_5(self):
        with tempfile.TemporaryDirectory() as td:
            rig = FakeChargeRig(Path(td))
            rig.lock.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(rig.lock), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(charge_ctl.execute_mode("preserve80", rig.env), charge_ctl.EXIT_LOCK_BUSY)
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

    def test_idempotent_conservation_skips_udev_and_upower_restart(self):
        with tempfile.TemporaryDirectory() as td:
            rig = FakeChargeRig(Path(td), behav="auto", start=93, end=98, upower=True)
            rc = charge_ctl.execute_mode("conservation", rig.env)
            self.assertEqual(rc, 0)
            self.assertFalse(any("systemctl" in c[0] for c in rig.commands))
            self.assertFalse(any("udevadm" in c[0] for c in rig.commands))

    def test_inhibit_touches_only_behaviour_and_state_file(self):
        with tempfile.TemporaryDirectory() as td:
            rig = FakeChargeRig(Path(td), behav="auto", start=93, end=98, upower=True)
            rc = charge_ctl.execute_mode("inhibit", rig.env)
            self.assertEqual(rc, 0)
            self.assertFalse(any("systemctl" in c[0] for c in rig.commands))
            self.assertFalse(any("udevadm" in c[0] for c in rig.commands))
            self.assertEqual(rig.behav_file.read_text(encoding="utf-8"), "inhibit-charge\n")
            self.assertIn('ENV{CHARGE_LIMIT}="93,98"', rig.udev.read_text(encoding="utf-8"))

    def test_full_disables_upower_and_preserves_last_udev_limit(self):
        with tempfile.TemporaryDirectory() as td:
            rig = FakeChargeRig(Path(td), behav="auto", start=93, end=98, upower=True)
            rc = charge_ctl.execute_mode("full", rig.env)
            self.assertEqual(rc, 0)
            self.assertEqual(rig.upower_state, {"battery_bq27z561_0": False, "battery_bq27z561_1": False})
            self.assertFalse(any("systemctl" in c[0] for c in rig.commands))
            self.assertIn('ENV{CHARGE_LIMIT}="93,98"', rig.udev.read_text(encoding="utf-8"))
            for b in charge_ctl.BATTERIES:
                self.assertEqual((rig.root / b / "charge_control_start_threshold").read_text().strip(), "0")
                self.assertEqual((rig.root / b / "charge_control_end_threshold").read_text().strip(), "100")

    def test_preserve80_and_conservation_threshold_write_order_and_upower_wait(self):
        with tempfile.TemporaryDirectory() as td:
            rig = FakeChargeRig(Path(td), behav="auto", start=93, end=98, upower=True)
            rig.upower_not_ready_polls = 2

            writes: list[tuple[str, str, int]] = []
            orig_write = Path.write_text

            def tracking_write(path_self: Path, data: str, *args, **kwargs):
                if path_self.name in {"charge_control_start_threshold", "charge_control_end_threshold"}:
                    writes.append((path_self.parent.name, path_self.name, int(data.strip())))
                return orig_write(path_self, data, *args, **kwargs)

            Path.write_text = tracking_write  # type: ignore[assignment]
            try:
                # 93,98 -> 75,80: must write start (75) BEFORE end (80).
                rc = charge_ctl.execute_mode("preserve80", rig.env)
                self.assertEqual(rc, 0)
                self.assertEqual(
                    writes[:2],
                    [
                        ("bq27z561-0", "charge_control_start_threshold", 75),
                        ("bq27z561-0", "charge_control_end_threshold", 80),
                    ],
                )
                self.assertIn('ENV{CHARGE_LIMIT}="75,80"', rig.udev.read_text(encoding="utf-8"))
                self.assertTrue(any("systemctl" in c[0] and "upower.service" in c for c in rig.commands))

                # 75,80 -> 93,98: must write end (98) BEFORE start (93).
                writes.clear()
                rc2 = charge_ctl.execute_mode("conservation", rig.env)
                self.assertEqual(rc2, 0)
                self.assertEqual(
                    writes[:2],
                    [
                        ("bq27z561-0", "charge_control_end_threshold", 98),
                        ("bq27z561-0", "charge_control_start_threshold", 93),
                    ],
                )
            finally:
                Path.write_text = orig_write  # type: ignore[assignment]

    def test_failure_rolls_back_udev_and_returns_exit_6(self):
        with tempfile.TemporaryDirectory() as td:
            rig = FakeChargeRig(Path(td), behav="auto", start=93, end=98, upower=True)
            # Fail once when enabling thresholds after udev update, then succeed on rollback.
            fail_once = {"triggered": False}
            orig_run = rig.run_cmd

            def flaky_run(argv, **kwargs):
                if "EnableChargeThreshold" in " ".join(argv) and not fail_once["triggered"]:
                    fail_once["triggered"] = True
                    return subprocess.CompletedProcess(argv, 1, stdout="", stderr="injected error")
                return orig_run(argv, **kwargs)

            rig.env.run_cmd = flaky_run
            rc = charge_ctl.execute_mode("preserve80", rig.env)
            self.assertEqual(rc, charge_ctl.EXIT_FAILED_RESTORED)
            self.assertIn('ENV{CHARGE_LIMIT}="93,98"', rig.udev.read_text(encoding="utf-8"))

    def test_external_behaviour_race_aborts_rollback_clobber(self):
        with tempfile.TemporaryDirectory() as td:
            rig = FakeChargeRig(Path(td), behav="auto", start=93, end=98, upower=True)
            snap = charge_ctl.read_snapshot(rig.env)
            # Simulate charge-indicator writing inhibit-charge concurrently.
            rig.behav_file.write_text("inhibit-charge\n", encoding="utf-8")
            restored = charge_ctl.restore_snapshot(rig.env, snap, udev_touched=False, written_behaviour=None)
            self.assertFalse(restored)
            self.assertEqual(rig.behav_file.read_text(encoding="utf-8"), "inhibit-charge\n")

    def test_user_hw_ctl_dual_cell_read_and_strict_pkexec_set(self):
        with tempfile.TemporaryDirectory() as td:
            rig = FakeChargeRig(Path(td), behav="auto", start=93, end=98, upower=True)

            mode, err = hw_ctl.read_mode(rig.root)
            self.assertIsNone(err)
            self.assertEqual(mode, "conservation")

            # Mismatched second cell fails instead of silently trusting cell 0.
            (rig.root / "bq27z561-1/charge_control_end_threshold").write_text("80\n", encoding="utf-8")
            mode_bad, err_bad = hw_ctl.read_mode(rig.root)
            self.assertIsNone(mode_bad)
            self.assertIn("mismatch", err_bad or "")

            # Missing battery directory fails instead of returning "full".
            mode_missing, err_missing = hw_ctl.read_mode(Path(td) / "nonexistent")
            self.assertIsNone(mode_missing)
            self.assertIsNotNone(err_missing)

            # set_mode rejects invalid mode & missing helper, and calls pkexec strictly with no run0/sudo fallback.
            self.assertEqual(hw_ctl.set_mode("invalid"), 2)
            self.assertEqual(hw_ctl.set_mode("conservation", helper_path=Path(td) / "missing"), 4)

            fake_helper = Path(td) / "mipad-charge-ctl"
            fake_helper.write_text("#!/bin/sh\n", encoding="utf-8")
            fake_helper.chmod(0o755)
            called: list[list[str]] = []

            def fake_runner(argv):
                called.append(argv)
                return subprocess.CompletedProcess(argv, 0)

            rc = hw_ctl.set_mode("preserve80", helper_path=fake_helper, runner=fake_runner)
            self.assertEqual(rc, 0)
            self.assertEqual(called, [[hw_ctl.PKEXEC_PATH, str(fake_helper), "preserve80"]])


if __name__ == "__main__":
    unittest.main()
