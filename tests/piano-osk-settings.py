#!/usr/bin/env python3
"""Offline isolated test suite for Piano OSK settings, #90 preset migration, MySettings TOML, and readiness boundaries."""

from __future__ import annotations

import ast
import contextlib
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CTL_PATH = REPO_ROOT / "bin/piano-osk-ctl"
TOML_PATH = REPO_ROOT / "home/.config/mysettings/conf.d/15-keyboard.toml"
SCHEMA_XML_PATH = REPO_ROOT / "piano-osk/extension/schemas/org.gnome.shell.extensions.piano-osk.gschema.xml"

EXPECTED_USER_BOOL_KEYS = frozenset({
    "number-row",
    "split-landscape",
    "space-cursor",
    "key-preview",
    "clipboard-history",
    "show-indicator",
    "panel-osk-toggle",
    "touch-open-on-terminal",
    "floating-vertical",
    "auto-open",
    "touch-with-hardware",
    "toolbar-expanded",
    "password-number-row",
    "clipboard-suggestion",
    "voice-button",
    "floating",
})

EXPECTED_USER_INT_RANGES: dict[str, tuple[int, int]] = {
    "height-landscape": (20, 50),
    "height-portrait": (20, 50),
    "space-step-px": (8, 32),
    "candidate-font-size": (14, 24),
    "split-gap-percent": (10, 30),
}

EXPECTED_USER_VARIANT_KEYS = frozenset({"floating-position"})
EXPECTED_USER_KEYS = EXPECTED_USER_BOOL_KEYS | frozenset(EXPECTED_USER_INT_RANGES.keys()) | EXPECTED_USER_VARIANT_KEYS
DEPRECATED_KEYS = frozenset({"space-hold-ms"})
INTERNAL_KEYS = frozenset({"android90-preset-applied", "android90-preset-backup"})

EXPECTED_DEFAULTS: dict[str, str] = {
    "number-row": "false",
    "split-landscape": "false",
    "height-landscape": "39",
    "height-portrait": "25",
    "space-cursor": "true",
    "space-step-px": "10",
    "key-preview": "true",
    "clipboard-history": "true",
    "show-indicator": "true",
    "panel-osk-toggle": "true",
    "touch-open-on-terminal": "true",
    "floating-vertical": "false",
    "candidate-font-size": "19",
    "auto-open": "true",
    "touch-with-hardware": "true",
    "toolbar-expanded": "true",
    "password-number-row": "true",
    "clipboard-suggestion": "true",
    "voice-button": "true",
    "floating": "false",
    "split-gap-percent": "16",
    "floating-position": "{}",
}


def parse_gschema(xml_path: Path) -> dict[str, dict[str, object]]:
    tree = ET.parse(xml_path)
    root = tree.getroot()
    schema_el = root.find("schema")
    assert schema_el is not None, "Missing <schema> element"
    assert schema_el.attrib.get("id") == "org.gnome.shell.extensions.piano-osk"
    keys: dict[str, dict[str, object]] = {}
    for key_el in schema_el.findall("key"):
        name = key_el.attrib["name"]
        ktype = key_el.attrib["type"]
        default_el = key_el.find("default")
        assert default_el is not None and default_el.text is not None, f"Missing default for {name}"
        range_el = key_el.find("range")
        rng = None
        if range_el is not None:
            rng = (int(range_el.attrib["min"]), int(range_el.attrib["max"]))
        keys[name] = {
            "type": ktype,
            "default": default_el.text.strip(),
            "range": rng,
        }
    return keys


def load_ctl_module():
    loader = importlib.machinery.SourceFileLoader("piano_osk_ctl_under_test", str(CTL_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def compile_temp_schema(tmp_root: Path) -> Path:
    schema_dir = tmp_root / "schemas"
    schema_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(SCHEMA_XML_PATH, schema_dir / SCHEMA_XML_PATH.name)
    res = subprocess.run(
        ["glib-compile-schemas", "--strict", str(schema_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise AssertionError(f"glib-compile-schemas failed: {res.stderr.strip()}")
    return schema_dir


def isolated_env(tmp_root: Path, schema_dir: Path, *, backend: str) -> dict[str, str]:
    env = os.environ.copy()
    env["HOME"] = str(tmp_root / "home")
    env["XDG_CONFIG_HOME"] = str(tmp_root / "config")
    env["XDG_DATA_HOME"] = str(tmp_root / "data")
    env["XDG_STATE_HOME"] = str(tmp_root / "state")
    env["XDG_CACHE_HOME"] = str(tmp_root / "cache")
    env["PIANO_OSK_PREFIX"] = str(tmp_root / "local")
    env["PIANO_OSK_SCHEMA_DIR"] = str(schema_dir)
    env["GSETTINGS_BACKEND"] = backend
    env["DBUS_SESSION_BUS_ADDRESS"] = ""
    for key in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        Path(env[key]).mkdir(parents=True, exist_ok=True)
    return env


def run_ctl(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CTL_PATH), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


@contextlib.contextmanager
def _patched_environ(overrides: dict[str, str]):
    old = {k: os.environ.get(k) for k in overrides}
    os.environ.update(overrides)
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class PianoOskSettingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.schema_keys = parse_gschema(SCHEMA_XML_PATH)
        cls.ctl = load_ctl_module()
        cls.toml_raw = TOML_PATH.read_text(encoding="utf-8")
        cls.toml_data = tomllib.loads(cls.toml_raw)

    def test_a_schema_ctl_toml_consistency_and_no_space_hold_ms(self) -> None:
        # 1. Verify XML schema keys, defaults, and ranges
        self.assertEqual(
            set(self.schema_keys.keys()),
            set(EXPECTED_USER_KEYS | DEPRECATED_KEYS | INTERNAL_KEYS),
        )
        for key, expected_default in EXPECTED_DEFAULTS.items():
            self.assertEqual(
                self.schema_keys[key]["default"],
                expected_default,
                f"Schema default mismatch for {key}",
            )
        for key, expected_range in EXPECTED_USER_INT_RANGES.items():
            self.assertEqual(
                self.schema_keys[key]["range"],
                expected_range,
                f"Schema range mismatch for {key}",
            )

        # 2. Verify piano-osk-ctl key sets & ranges align exactly and exclude space-hold-ms
        self.assertEqual(self.ctl.BOOL_KEYS, EXPECTED_USER_BOOL_KEYS)
        self.assertEqual(self.ctl.INT_KEY_RANGES, EXPECTED_USER_INT_RANGES)
        self.assertEqual(self.ctl.VARIANT_KEYS, EXPECTED_USER_VARIANT_KEYS)
        self.assertEqual(self.ctl.SCHEMA_KEYS, EXPECTED_USER_KEYS)
        for dep in DEPRECATED_KEYS:
            self.assertNotIn(dep, self.ctl.BOOL_KEYS)
            self.assertNotIn(dep, self.ctl.INT_KEYS)
            self.assertNotIn(dep, self.ctl.VARIANT_KEYS)
            self.assertNotIn(dep, self.ctl.SCHEMA_KEYS)

        # 3. Verify 15-keyboard.toml has zero references to deprecated space-hold-ms
        self.assertNotIn("space-hold-ms", self.toml_raw)

        # 4. Walk all items in 15-keyboard.toml and reconcile keys, types, defaults, and ranges
        seen_bool_keys: set[str] = set()
        seen_int_keys: set[str] = set()
        seen_variant_keys: set[str] = set()
        seen_actions: set[tuple[str, ...]] = set()

        for page in self.toml_data["pages"]:
            for group in page["groups"]:
                for item in group["items"]:
                    kind = item["type"]
                    if kind == "switch":
                        check = item["check"]
                        turn_on = item["turn_on"]
                        turn_off = item["turn_off"]
                        if len(check) == 3 and check[1] == "check":
                            key = check[2]
                            self.assertIn(key, EXPECTED_USER_BOOL_KEYS, f"Unexpected switch key {key}")
                            self.assertEqual(turn_on[1:], ["set", key, "true"])
                            self.assertEqual(turn_off[1:], ["set", key, "false"])
                            seen_bool_keys.add(key)
                    elif kind == "choice":
                        get_cmd = item["get"]
                        set_cmd = item["set"]
                        self.assertEqual(get_cmd[1], "get")
                        self.assertEqual(set_cmd[1], "set")
                        key = get_cmd[2]
                        self.assertEqual(set_cmd[2], key)
                        self.assertEqual(set_cmd[3], "{value}")
                        self.assertIn(key, EXPECTED_USER_INT_RANGES, f"Unexpected choice key {key}")
                        lo, hi = EXPECTED_USER_INT_RANGES[key]
                        opts = item["options"]
                        vals = [int(opt["value"]) for opt in opts]
                        self.assertEqual(min(vals), lo, f"Min option mismatch for {key}")
                        self.assertEqual(max(vals), hi, f"Max option mismatch for {key}")
                        for v in vals:
                            self.assertGreaterEqual(v, lo)
                            self.assertLessEqual(v, hi)
                        default_opts = [opt["value"] for opt in opts if "(Default)" in opt["label"]]
                        self.assertEqual(
                            default_opts,
                            [EXPECTED_DEFAULTS[key]],
                            f"Default option label mismatch for {key}",
                        )
                        seen_int_keys.add(key)
                    elif kind == "action":
                        cmd = tuple(item["command"][1:])
                        seen_actions.add(cmd)
                        if cmd[0] == "reset" and len(cmd) == 2 and cmd[1] in EXPECTED_USER_VARIANT_KEYS:
                            seen_variant_keys.add(cmd[1])

        self.assertEqual(seen_bool_keys, EXPECTED_USER_BOOL_KEYS)
        self.assertEqual(seen_int_keys, set(EXPECTED_USER_INT_RANGES.keys()))
        self.assertEqual(seen_variant_keys, EXPECTED_USER_VARIANT_KEYS)
        self.assertIn(("preset-apply",), seen_actions)
        self.assertIn(("preset-rollback",), seen_actions)

    def test_b_keyboard_toml_structure_valid(self) -> None:
        pages = self.toml_data.get("pages")
        self.assertIsInstance(pages, list)
        self.assertGreaterEqual(len(pages), 1)
        seen_item_ids: set[str] = set()
        valid_types = {"switch", "choice", "action", "monitor"}

        for page in pages:
            self.assertIsInstance(page.get("id"), str)
            self.assertTrue(page["id"].strip())
            self.assertIsInstance(page.get("title"), str)
            groups = page.get("groups")
            self.assertIsInstance(groups, list)
            self.assertGreaterEqual(len(groups), 1)
            for group in groups:
                self.assertIsInstance(group.get("id"), str)
                self.assertIsInstance(group.get("title"), str)
                items = group.get("items")
                self.assertIsInstance(items, list)
                self.assertGreaterEqual(len(items), 1)
                for item in items:
                    item_id = item.get("id")
                    self.assertIsInstance(item_id, str)
                    self.assertTrue(item_id.strip())
                    self.assertNotIn(item_id, seen_item_ids, f"Duplicate item id {item_id}")
                    seen_item_ids.add(item_id)
                    kind = item.get("type")
                    self.assertIn(kind, valid_types)
                    self.assertIsInstance(item.get("title"), str)
                    if kind == "switch":
                        for field in ("check", "turn_on", "turn_off"):
                            self.assertIsInstance(item.get(field), list)
                            self.assertGreaterEqual(len(item[field]), 2)
                    elif kind == "choice":
                        for field in ("get", "set"):
                            self.assertIsInstance(item.get(field), list)
                            self.assertGreaterEqual(len(item[field]), 2)
                        opts = item.get("options")
                        self.assertIsInstance(opts, list)
                        self.assertGreaterEqual(len(opts), 1)
                        opt_vals = set()
                        for opt in opts:
                            self.assertIsInstance(opt.get("value"), str)
                            self.assertIsInstance(opt.get("label"), str)
                            self.assertNotIn(opt["value"], opt_vals)
                            opt_vals.add(opt["value"])
                    elif kind == "action":
                        self.assertIsInstance(item.get("command"), list)
                        self.assertGreaterEqual(len(item["command"]), 2)
                        self.assertIsInstance(item.get("button_label"), str)
                        self.assertTrue(item["button_label"].strip())

    def test_a_and_c_memory_backend_defaults_validation_and_preset_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory(prefix="piano-osk-mem-") as td:
            tmp_root = Path(td)
            schema_dir = compile_temp_schema(tmp_root)
            env = isolated_env(tmp_root, schema_dir, backend="memory")

            # 1. CLI reads under GSETTINGS_BACKEND=memory verify every key's default & reject deprecated key
            for key, expected in EXPECTED_DEFAULTS.items():
                res = run_ctl(["get", key], env)
                self.assertEqual(res.returncode, 0, f"get {key} failed: {res.stderr}")
                self.assertEqual(res.stdout.strip(), expected, f"memory default mismatch for {key}")

            for key in EXPECTED_USER_BOOL_KEYS:
                res = run_ctl(["check", key], env)
                expected_rc = 0 if EXPECTED_DEFAULTS[key] == "true" else 1
                self.assertEqual(res.returncode, expected_rc, f"check {key} rc mismatch")

            for bad_args in (
                ["get", "space-hold-ms"],
                ["set", "space-hold-ms", "400"],
                ["check", "space-hold-ms"],
                ["reset", "space-hold-ms"],
            ):
                res = run_ctl(bad_args, env)
                self.assertEqual(res.returncode, 2, f"{bad_args} should be rejected")
                self.assertIn("Deprecated", res.stderr)

            # 2. In-process single-runtime check under GSETTINGS_BACKEND=memory for stateful migration & rollback
            inproc_script = f"""
import importlib.machinery, importlib.util, json
loader = importlib.machinery.SourceFileLoader("ctl", {str(CTL_PATH)!r})
spec = importlib.util.spec_from_loader(loader.name, loader)
ctl = importlib.util.module_from_spec(spec)
loader.exec_module(ctl)

s = ctl._open_settings()
# Pre-migration: 3 user-set keys + 1 unset key (height-portrait) + 1 unrelated key
assert ctl.cmd_set("number-row", "true") == 0
assert ctl.cmd_set("height-landscape", "38") == 0
assert ctl.cmd_set("space-step-px", "14") == 0
assert ctl.cmd_set("candidate-font-size", "22") == 0
assert s.get_user_value("height-portrait") is None

# First #90 migration applies once
assert ctl.cmd_preset_apply() == 0
assert s.get_boolean("android90-preset-applied") is True
assert s.get_boolean("number-row") is False
assert s.get_int("height-portrait") == 25
assert s.get_int("height-landscape") == 39
assert s.get_int("space-step-px") == 10
assert s.get_int("candidate-font-size") == 22
backup = json.loads(s.get_string("android90-preset-backup"))
assert backup["number-row"] == {{"hadUserValue": True, "value": True}}
assert backup["height-portrait"] == {{"hadUserValue": False, "value": None}}
assert backup["height-landscape"] == {{"hadUserValue": True, "value": 38}}
assert backup["space-step-px"] == {{"hadUserValue": True, "value": 14}}

# Subsequent user manual edits MUST NOT be overwritten by a second migration call
assert ctl.cmd_set("number-row", "true") == 0
assert ctl.cmd_set("height-portrait", "33") == 0
assert ctl.cmd_set("height-landscape", "44") == 0
assert ctl.cmd_set("space-step-px", "16") == 0
assert ctl.cmd_preset_apply() == 0
assert s.get_boolean("number-row") is True
assert s.get_int("height-portrait") == 33
assert s.get_int("height-landscape") == 44
assert s.get_int("space-step-px") == 16
assert json.loads(s.get_string("android90-preset-backup")) == backup

# Exact rollback restores original user values AND original unset bit
assert ctl.cmd_preset_rollback() == 0
assert s.get_user_value("number-row").unpack() is True
assert s.get_user_value("height-portrait") is None
assert s.get_int("height-portrait") == 25
assert s.get_user_value("height-landscape").unpack() == 38
assert s.get_user_value("space-step-px").unpack() == 14
assert s.get_user_value("android90-preset-applied") is None
assert s.get_boolean("android90-preset-applied") is False
assert s.get_user_value("android90-preset-backup") is None
assert s.get_string("android90-preset-backup") == ""
assert s.get_int("candidate-font-size") == 22

# Idempotent second rollback does not clobber user values
assert ctl.cmd_preset_rollback() == 0
assert s.get_user_value("number-row").unpack() is True
assert s.get_user_value("height-portrait") is None
print("MEMORY_PRESET_LIFECYCLE_OK")
"""
            res = subprocess.run(
                [sys.executable, "-c", inproc_script],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(res.returncode, 0, f"memory preset test failed: {res.stderr}\n{res.stdout}")
            self.assertIn("MEMORY_PRESET_LIFECYCLE_OK", res.stdout)

    def test_c_keyfile_cli_ranges_floating_position_and_preset_persistence(self) -> None:
        with tempfile.TemporaryDirectory(prefix="piano-osk-kf-") as td:
            tmp_root = Path(td)
            schema_dir = compile_temp_schema(tmp_root)
            env = isolated_env(tmp_root, schema_dir, backend="keyfile")

            # 1. Range enforcement on all integer keys (min/max pass; min-1 / max+1 fail)
            for key, (lo, hi) in EXPECTED_USER_INT_RANGES.items():
                self.assertEqual(run_ctl(["set", key, str(lo)], env).returncode, 0)
                self.assertEqual(run_ctl(["get", key], env).stdout.strip(), str(lo))
                self.assertEqual(run_ctl(["set", key, str(hi)], env).returncode, 0)
                self.assertEqual(run_ctl(["get", key], env).stdout.strip(), str(hi))
                self.assertEqual(run_ctl(["set", key, str(lo - 1)], env).returncode, 2)
                self.assertEqual(run_ctl(["set", key, str(hi + 1)], env).returncode, 2)
                self.assertEqual(run_ctl(["reset", key], env).returncode, 0)

            # 2. floating-position a{s(dd)} validation, set, get, and reset
            valid_fp = "{'landscape': (0.4, 0.8), 'portrait': (0.5, 0.9)}"
            res = run_ctl(["set", "floating-position", valid_fp], env)
            self.assertEqual(res.returncode, 0, res.stderr)
            got_fp = run_ctl(["get", "floating-position"], env)
            self.assertEqual(got_fp.returncode, 0)
            self.assertIn("landscape", got_fp.stdout)
            self.assertIn("portrait", got_fp.stdout)
            self.assertEqual(run_ctl(["set", "floating-position", "{'bogus': (0.1, 0.2)}"], env).returncode, 2)
            self.assertEqual(run_ctl(["reset", "floating-position"], env).returncode, 0)
            self.assertEqual(run_ctl(["get", "floating-position"], env).stdout.strip(), "{}")

            # 3. Cross-process CLI #90 preset migration (1st apply, manual edit, 2nd apply no-op, exact rollback)
            self.assertEqual(run_ctl(["set", "number-row", "true"], env).returncode, 0)
            self.assertEqual(run_ctl(["set", "height-landscape", "38"], env).returncode, 0)
            self.assertEqual(run_ctl(["set", "space-step-px", "14"], env).returncode, 0)
            # Leave height-portrait intentionally unset!

            r_apply1 = run_ctl(["preset-apply"], env)
            self.assertEqual(r_apply1.returncode, 0, r_apply1.stderr)
            st1 = json.loads(run_ctl(["preset-status"], env).stdout)
            self.assertTrue(st1["applied"])
            self.assertTrue(st1["has_backup"])
            self.assertEqual(st1["keys"]["number-row"], {"value": False, "has_user_value": True})
            self.assertEqual(st1["keys"]["height-portrait"], {"value": 25, "has_user_value": True})
            self.assertEqual(st1["keys"]["height-landscape"], {"value": 39, "has_user_value": True})
            self.assertEqual(st1["keys"]["space-step-px"], {"value": 10, "has_user_value": True})
            self.assertEqual(st1["backup"]["height-portrait"], {"hadUserValue": False, "value": None})

            # User manually changes values after migration
            self.assertEqual(run_ctl(["set", "height-portrait", "31"], env).returncode, 0)
            self.assertEqual(run_ctl(["set", "number-row", "true"], env).returncode, 0)
            r_apply2 = run_ctl(["preset-apply"], env)
            self.assertEqual(r_apply2.returncode, 0, r_apply2.stderr)
            self.assertIn("already applied", r_apply2.stdout)
            self.assertEqual(run_ctl(["get", "height-portrait"], env).stdout.strip(), "31")
            self.assertEqual(run_ctl(["get", "number-row"], env).stdout.strip(), "true")

            # Rollback restores exact pre-migration values AND unset bit for height-portrait
            r_rb = run_ctl(["preset-rollback"], env)
            self.assertEqual(r_rb.returncode, 0, r_rb.stderr)
            st2 = json.loads(run_ctl(["preset-status"], env).stdout)
            self.assertFalse(st2["applied"])
            self.assertFalse(st2["has_backup"])
            self.assertEqual(st2["keys"]["number-row"], {"value": True, "has_user_value": True})
            self.assertEqual(st2["keys"]["height-portrait"], {"value": 25, "has_user_value": False})
            self.assertEqual(st2["keys"]["height-landscape"], {"value": 38, "has_user_value": True})
            self.assertEqual(st2["keys"]["space-step-px"], {"value": 14, "has_user_value": True})

            # 4. All-unset migration -> rollback leaves all 4 keys unset again
            for k in ("number-row", "height-portrait", "height-landscape", "space-step-px"):
                self.assertEqual(run_ctl(["reset", k], env).returncode, 0)
            self.assertEqual(run_ctl(["preset-apply"], env).returncode, 0)
            self.assertEqual(run_ctl(["preset-rollback"], env).returncode, 0)
            st3 = json.loads(run_ctl(["preset-status"], env).stdout)
            for k in ("number-row", "height-portrait", "height-landscape", "space-step-px"):
                self.assertFalse(st3["keys"][k]["has_user_value"], f"{k} should return to unset state")

    def test_d_readiness_distinction_and_no_rime_or_apply_user_config(self) -> None:
        ctl_text = CTL_PATH.read_text(encoding="utf-8")

        # 1. Static check: zero Rime or apply-user-config touch in bin/piano-osk-ctl
        forbidden_patterns = (
            r"apply-user-config",
            r"\brime\b",
            r"rime_ice",
            r"fcitx5/config",
            r"fcitx5/profile",
            r"vinput\.conf",
        )
        for pat in forbidden_patterns:
            self.assertIsNone(
                re.search(pat, ctl_text, flags=re.IGNORECASE),
                f"bin/piano-osk-ctl must not reference or touch {pat!r}",
            )

        # Verify Python AST parses cleanly and cmd_enable wording explicitly distinguishes readiness vs acceptance
        tree = ast.parse(ctl_text, filename=str(CTL_PATH))
        string_literals = [
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        ]
        combined_literals = "\n".join(string_literals).lower()
        self.assertIn("readiness", combined_literals)
        self.assertIn("acceptance", combined_literals)
        self.assertNotIn("enabled and verified", combined_literals)

        # 2. Runtime check: `piano-osk-ctl status` explicitly marks readiness-only scope
        with tempfile.TemporaryDirectory(prefix="piano-osk-status-") as td:
            tmp_root = Path(td)
            schema_dir = compile_temp_schema(tmp_root)
            env = isolated_env(tmp_root, schema_dir, backend="memory")

            res = run_ctl(["status"], env)
            self.assertEqual(res.returncode, 0, res.stderr)
            payload = json.loads(res.stdout)
            self.assertIn("readiness", payload)
            readiness = payload["readiness"]
            self.assertEqual(readiness["level"], "readiness-only")
            scope_note = readiness["scope_note"].lower()
            self.assertIn("readiness", scope_note)
            self.assertIn("not", scope_note)
            self.assertIn("acceptance", scope_note)

            # 3. Runtime check: `piano-osk-ctl install` installs ONLY piano-osk extension (no Rime/fcitx files)
            res_inst = run_ctl(["install", str(REPO_ROOT / "piano-osk")], env)
            self.assertEqual(res_inst.returncode, 0, res_inst.stderr)
            data_root = Path(env["XDG_DATA_HOME"])
            top_entries = sorted(p.name for p in data_root.iterdir())
            self.assertEqual(top_entries, ["gnome-shell"])
            installed_ext = data_root / "gnome-shell/extensions/piano-osk@device-management"
            self.assertTrue((installed_ext / "metadata.json").is_file())
            self.assertTrue((installed_ext / "schemas/gschemas.compiled").is_file())
            self.assertFalse((data_root / "fcitx5").exists())

            # 4. Runtime check: `install-bridge --dry-run` only targets fcitx5-focus-bridge
            res_br = run_ctl(["install-bridge", str(REPO_ROOT / "piano-osk"), "--dry-run"], env)
            self.assertEqual(res_br.returncode, 0, res_br.stderr)
            self.assertIn("fcitx5-focus-bridge", res_br.stdout)
            self.assertIn("bridge-manifest.json", res_br.stdout)
            self.assertNotIn("apply-user-config", res_br.stdout.lower())
            self.assertNotIn("rime", res_br.stdout.lower())

    def test_e_bridge_manifest_allowlist_and_deferred_so_cleanup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="piano-osk-bridge-") as td:
            tmp_root = Path(td)
            schema_dir = compile_temp_schema(tmp_root)
            env = isolated_env(tmp_root, schema_dir, backend="memory")
            data_home = Path(env["XDG_DATA_HOME"]).resolve()
            state_home = Path(env["XDG_STATE_HOME"]).resolve()
            prefix_dir = Path(env["PIANO_OSK_PREFIX"]).resolve()

            conf_dest = data_home / "fcitx5/addon/pianofocus.conf"
            lib_dest = prefix_dir / "lib/piano-osk/libpianofocus.so"
            manifest_path = state_home / "piano-osk/bridge-manifest.json"
            victim_lib = (tmp_root / "victim-outside.so").resolve()
            victim_lib.write_bytes(b"SENSITIVE_VICTIM_BINARY")

            def make_stage(conf_text: str, lib_bytes: bytes, *, include_extras: bool = True) -> Path:
                stage = Path(tempfile.mkdtemp(prefix="stage-", dir=str(tmp_root)))
                staged_conf = stage / conf_dest.relative_to("/")
                staged_lib = stage / lib_dest.relative_to("/")
                staged_conf.parent.mkdir(parents=True, exist_ok=True)
                staged_lib.parent.mkdir(parents=True, exist_ok=True)
                staged_conf.write_text(conf_text, encoding="utf-8")
                staged_lib.write_bytes(lib_bytes)
                os.chmod(staged_conf, 0o644)
                os.chmod(staged_lib, 0o755)
                if include_extras:
                    extra_xml = stage / (data_home / "dbus-1/interfaces/org.deviceManagement.PianoFocus1.xml").relative_to("/")
                    extra_lib64 = stage / (prefix_dir / "lib64/piano-osk/libpianofocus.so").relative_to("/")
                    extra_xml.parent.mkdir(parents=True, exist_ok=True)
                    extra_lib64.parent.mkdir(parents=True, exist_ok=True)
                    extra_xml.write_text("<node/>", encoding="utf-8")
                    extra_lib64.write_bytes(b"EXTRA_LIB64")
                return stage

            with _patched_environ(env):
                # 1. Install from stage writes ONLY the 2 fixed allowlist targets and atomically persists manifest (0700/0600)
                conf_body = f"[Addon]\nName=Piano Focus Bridge\nLibrary={lib_dest.with_suffix('')}\n"
                lib_body = b"\x7fELF-fake-libpianofocus-v1"
                stage1 = make_stage(conf_body, lib_body, include_extras=True)
                installed = self.ctl._install_bridge_from_stage(stage1)
                self.assertEqual(set(installed), {conf_dest, lib_dest})
                self.assertTrue(conf_dest.is_file())
                self.assertTrue(lib_dest.is_file())
                self.assertFalse((data_home / "dbus-1/interfaces/org.deviceManagement.PianoFocus1.xml").exists())
                self.assertFalse((prefix_dir / "lib64/piano-osk/libpianofocus.so").exists())

                self.assertTrue(manifest_path.is_file())
                self.assertEqual(stat.S_IMODE(manifest_path.parent.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(manifest_path.stat().st_mode), 0o600)
                mf = json.loads(manifest_path.read_text(encoding="utf-8"))
                self.assertEqual(mf["pending_so_cleanup"], False)
                self.assertEqual(set(mf["files"].keys()), {"addon_conf", "library"})
                self.assertEqual(mf["files"]["addon_conf"]["path"], str(conf_dest))
                self.assertEqual(mf["files"]["addon_conf"]["existed_before"], False)
                self.assertEqual(
                    mf["files"]["addon_conf"]["installed_sha256"],
                    hashlib.sha256(conf_body.encode("utf-8")).hexdigest(),
                )
                self.assertEqual(mf["files"]["library"]["path"], str(lib_dest))
                self.assertEqual(mf["files"]["library"]["existed_before"], False)
                self.assertEqual(
                    mf["files"]["library"]["installed_sha256"],
                    hashlib.sha256(lib_body).hexdigest(),
                )

                # 2a. Rewriting Library= inside pianofocus.conf causes hash mismatch -> refuses deletion of .conf, .so, AND victim!
                tampered_conf = f"[Addon]\nName=Piano Focus Bridge\nLibrary={victim_lib.with_suffix('')}\n"
                conf_dest.write_text(tampered_conf, encoding="utf-8")
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc = self.ctl.cmd_rollback_bridge(proc_root=tmp_root / "empty-proc")
                self.assertEqual(rc, 1)
                self.assertIn("SKIP-MODIFIED", err_buf.getvalue())
                self.assertTrue(victim_lib.is_file(), "Must never delete Library= target from .conf")
                self.assertTrue(conf_dest.is_file(), "Modified .conf must not be deleted")
                self.assertTrue(lib_dest.is_file(), "Library must remain while modified .conf is kept")

                # Restore original conf content so we can test 2b and 3 cleanly
                conf_dest.write_text(conf_body, encoding="utf-8")

                # 2b. Even when a conf baked with Library=<victim> matches manifest hash, rollback NEVER deletes victim!
                stage_victim_ref = make_stage(
                    f"[Addon]\nName=Piano Focus Bridge\nLibrary={victim_lib.with_suffix('')}\n",
                    lib_body,
                    include_extras=False,
                )
                self.ctl._install_bridge_from_stage(stage_victim_ref)
                out_buf = io.StringIO()
                with contextlib.redirect_stdout(out_buf):
                    rc = self.ctl.cmd_rollback_bridge(proc_root=tmp_root / "empty-proc")
                self.assertEqual(rc, 0)
                self.assertTrue(victim_lib.is_file(), "Library= text in .conf must NEVER authorize deletion")
                self.assertFalse(conf_dest.exists())
                self.assertFalse(lib_dest.exists())
                self.assertFalse(manifest_path.exists())

                # 2c. Without bridge-manifest.json, rollback refuses to delete untracked files or parse Library=
                conf_dest.parent.mkdir(parents=True, exist_ok=True)
                lib_dest.parent.mkdir(parents=True, exist_ok=True)
                conf_dest.write_text(tampered_conf, encoding="utf-8")
                lib_dest.write_bytes(b"UNTRACKED_USER_SO")
                out_buf = io.StringIO()
                with contextlib.redirect_stdout(out_buf):
                    rc = self.ctl.cmd_rollback_bridge(proc_root=tmp_root / "empty-proc")
                self.assertEqual(rc, 0)
                self.assertIn("No bridge install manifest", out_buf.getvalue())
                self.assertTrue(conf_dest.is_file())
                self.assertTrue(lib_dest.is_file())
                self.assertTrue(victim_lib.is_file())
                conf_dest.unlink()
                lib_dest.unlink()

                # 2d. Tampered manifest pointing to outside-allowlist path (even with matching SHA-256) is rejected!
                tampered_mf = {
                    "version": 1,
                    "pending_so_cleanup": False,
                    "files": {
                        "library": {
                            "role": "library",
                            "path": str(victim_lib),
                            "existed_before": False,
                            "installed_sha256": hashlib.sha256(victim_lib.read_bytes()).hexdigest(),
                            "owned_by_install": True,
                            "status": "installed",
                        }
                    },
                }
                self.ctl._save_bridge_manifest(tampered_mf)
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc = self.ctl.cmd_rollback_bridge(proc_root=tmp_root / "empty-proc")
                self.assertEqual(rc, 1)
                self.assertIn("outside allowed target", err_buf.getvalue())
                self.assertTrue(victim_lib.is_file(), "Out-of-allowlist manifest path must NEVER be deleted")
                manifest_path.unlink()

                # 3. Mapped .so in running fcitx5 (/proc/<pid>/maps): delete .conf first, keep .so + pending_so_cleanup,
                #    then remove .so and manifest on next session once unmapped.
                stage_map = make_stage(conf_body, lib_body, include_extras=False)
                self.ctl._install_bridge_from_stage(stage_map)
                fake_proc = tmp_root / "fake-proc"
                (fake_proc / "4242").mkdir(parents=True)
                (fake_proc / "4242/comm").write_text("fcitx5\n", encoding="utf-8")
                (fake_proc / "4242/maps").write_text(
                    f"7f0000000000-7f0000010000 r-xp 00000000 08:01 12345 {lib_dest}\n",
                    encoding="utf-8",
                )
                (fake_proc / "4243").mkdir(parents=True)
                (fake_proc / "4243/comm").write_text("other-app\n", encoding="utf-8")
                (fake_proc / "4243/maps").write_text(
                    f"7f0000000000-7f0000010000 r-xp 00000000 08:01 12345 {lib_dest}\n",
                    encoding="utf-8",
                )

                err_buf = io.StringIO()
                out_buf = io.StringIO()
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    rc = self.ctl.cmd_rollback_bridge(proc_root=fake_proc)
                self.assertEqual(rc, 0)
                self.assertIn("Removed", out_buf.getvalue())
                self.assertIn("pending_so_cleanup", err_buf.getvalue())
                self.assertFalse(conf_dest.exists(), "pianofocus.conf must be deleted first even when .so is mapped")
                self.assertTrue(lib_dest.is_file(), "Mapped libpianofocus.so must be kept until next session")
                self.assertTrue(manifest_path.is_file())
                self.assertEqual(stat.S_IMODE(manifest_path.stat().st_mode), 0o600)
                mf_pending = json.loads(manifest_path.read_text(encoding="utf-8"))
                self.assertTrue(mf_pending["pending_so_cleanup"])
                self.assertEqual(mf_pending["files"]["addon_conf"]["status"], "removed")
                self.assertEqual(mf_pending["files"]["library"]["status"], "pending_so_cleanup")

                # Unmap from fcitx5 (other-app still lists it, verifying comm == 'fcitx5' filtering) -> second rollback removes .so & manifest
                (fake_proc / "4242/maps").write_text(
                    "7f0000000000-7f0000010000 r-xp 00000000 08:01 999 /usr/lib/libfcitx5core.so\n",
                    encoding="utf-8",
                )
                out_buf = io.StringIO()
                with contextlib.redirect_stdout(out_buf):
                    rc = self.ctl.cmd_rollback_bridge(proc_root=fake_proc)
                self.assertEqual(rc, 0)
                self.assertFalse(lib_dest.exists(), "Unmapped libpianofocus.so must be cleaned up on follow-up rollback")
                self.assertFalse(manifest_path.exists(), "Manifest must be removed once cleanup completes")

                # 4. Modified libpianofocus.so (hash mismatch after install) must not be deleted
                self.ctl._install_bridge_from_stage(make_stage(conf_body, lib_body, include_extras=False))
                lib_dest.write_bytes(b"USER_MODIFIED_LIBRARY_BYTES")
                err_buf = io.StringIO()
                out_buf = io.StringIO()
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    rc = self.ctl.cmd_rollback_bridge(proc_root=tmp_root / "empty-proc")
                self.assertEqual(rc, 1)
                self.assertIn("SKIP-MODIFIED", err_buf.getvalue())
                self.assertFalse(conf_dest.exists())
                self.assertTrue(lib_dest.is_file(), "Modified .so must not be deleted")
                lib_dest.unlink()
                manifest_path.unlink()

                # 5. Pre-existing files (existed_before=True) are recorded in manifest and restored verbatim on rollback
                conf_dest.parent.mkdir(parents=True, exist_ok=True)
                lib_dest.parent.mkdir(parents=True, exist_ok=True)
                pre_conf = "[Addon]\nName=Pre-existing Conf\n"
                pre_lib = b"PRE_EXISTING_LIB_BYTES"
                conf_dest.write_text(pre_conf, encoding="utf-8")
                lib_dest.write_bytes(pre_lib)
                self.ctl._install_bridge_from_stage(make_stage(conf_body, lib_body, include_extras=False))
                mf_pre = json.loads(manifest_path.read_text(encoding="utf-8"))
                self.assertTrue(mf_pre["files"]["addon_conf"]["existed_before"])
                self.assertTrue(mf_pre["files"]["library"]["existed_before"])
                self.assertEqual(
                    mf_pre["files"]["addon_conf"]["orig_sha256"],
                    hashlib.sha256(pre_conf.encode("utf-8")).hexdigest(),
                )
                self.assertEqual(
                    mf_pre["files"]["library"]["orig_sha256"],
                    hashlib.sha256(pre_lib).hexdigest(),
                )
                out_buf = io.StringIO()
                with contextlib.redirect_stdout(out_buf):
                    rc = self.ctl.cmd_rollback_bridge(proc_root=tmp_root / "empty-proc")
                self.assertEqual(rc, 0)
                self.assertEqual(conf_dest.read_text(encoding="utf-8"), pre_conf)
                self.assertEqual(lib_dest.read_bytes(), pre_lib)
                self.assertFalse(manifest_path.exists())
                conf_dest.unlink()
                lib_dest.unlink()

                # 6. R6: Pre-existing pianofocus.conf (different content) + mapped .so deferred two-pass rollback
                pre_conf_r6 = "[Addon]\nName=Original User Focus Conf\nLibrary=/custom/user/lib\n"
                conf_dest.parent.mkdir(parents=True, exist_ok=True)
                conf_dest.write_text(pre_conf_r6, encoding="utf-8")
                self.ctl._install_bridge_from_stage(make_stage(conf_body, lib_body, include_extras=False))
                self.assertEqual(conf_dest.read_text(encoding="utf-8"), conf_body)
                self.assertTrue(lib_dest.is_file())

                # Simulate libpianofocus.so still mapped in running fcitx5 during Pass 1
                (fake_proc / "4242/maps").write_text(
                    f"7f0000000000-7f0000010000 r-xp 00000000 08:01 55555 {lib_dest}\n",
                    encoding="utf-8",
                )
                out_buf = io.StringIO()
                err_buf = io.StringIO()
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    rc = self.ctl.cmd_rollback_bridge(proc_root=fake_proc)
                self.assertEqual(rc, 0, err_buf.getvalue())
                self.assertIn("Restored", out_buf.getvalue())
                self.assertIn("pending_so_cleanup", err_buf.getvalue())
                self.assertEqual(conf_dest.read_text(encoding="utf-8"), pre_conf_r6)
                self.assertTrue(lib_dest.is_file())
                self.assertTrue(manifest_path.is_file())
                mf_r6 = json.loads(manifest_path.read_text(encoding="utf-8"))
                self.assertTrue(mf_r6["pending_so_cleanup"])
                self.assertEqual(mf_r6["files"]["addon_conf"]["status"], "restored")
                self.assertEqual(mf_r6["files"]["library"]["status"], "pending_so_cleanup")

                # Pass 2 after unmapping: skips already-restored addon_conf, removes .so & manifest, preserves pre_conf_r6!
                (fake_proc / "4242/maps").write_text(
                    "7f0000000000-7f0000010000 r-xp 00000000 08:01 999 /usr/lib/libfcitx5core.so\n",
                    encoding="utf-8",
                )
                out_buf = io.StringIO()
                err_buf = io.StringIO()
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    rc = self.ctl.cmd_rollback_bridge(proc_root=fake_proc)
                self.assertEqual(rc, 0, f"Pass 2 rollback must succeed on restored conf: {err_buf.getvalue()}")
                self.assertNotIn("SKIP-MODIFIED", err_buf.getvalue())
                self.assertFalse(lib_dest.exists())
                self.assertFalse(manifest_path.exists())
                self.assertEqual(conf_dest.read_text(encoding="utf-8"), pre_conf_r6)
                conf_dest.unlink()

                # 7. R6: Pre-existing symlink pianofocus.conf + mapped .so deferred two-pass rollback + external symlink guard
                orig_symlink_target = (tmp_root / "orig-conf-target.conf").resolve()
                orig_symlink_body = "[Addon]\nName=Original Symlink Target Conf\n"
                orig_symlink_target.write_text(orig_symlink_body, encoding="utf-8")
                os.symlink(str(orig_symlink_target), conf_dest)
                self.ctl._install_bridge_from_stage(make_stage(conf_body, lib_body, include_extras=False))
                self.assertFalse(conf_dest.is_symlink(), "Install must atomically replace symlink with regular file")
                self.assertEqual(orig_symlink_target.read_text(encoding="utf-8"), orig_symlink_body)

                (fake_proc / "4242/maps").write_text(
                    f"7f0000000000-7f0000010000 r-xp 00000000 08:01 66666 {lib_dest}\n",
                    encoding="utf-8",
                )
                out_buf = io.StringIO()
                err_buf = io.StringIO()
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    rc = self.ctl.cmd_rollback_bridge(proc_root=fake_proc)
                self.assertEqual(rc, 0, err_buf.getvalue())
                self.assertTrue(conf_dest.is_symlink(), "Pass 1 must atomically restore original symlink")
                self.assertEqual(os.readlink(conf_dest), str(orig_symlink_target))
                self.assertEqual(orig_symlink_target.read_text(encoding="utf-8"), orig_symlink_body)
                mf_sym = json.loads(manifest_path.read_text(encoding="utf-8"))
                self.assertEqual(mf_sym["files"]["addon_conf"]["status"], "restored")
                self.assertEqual(mf_sym["files"]["library"]["status"], "pending_so_cleanup")
                self.assertTrue(mf_sym["pending_so_cleanup"])

                # Pass 2 after unmapping: restored symlink at pianofocus.conf must NOT be unconditionally rejected
                (fake_proc / "4242/maps").write_text(
                    "7f0000000000-7f0000010000 r-xp 00000000 08:01 999 /usr/lib/libfcitx5core.so\n",
                    encoding="utf-8",
                )
                out_buf = io.StringIO()
                err_buf = io.StringIO()
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    rc = self.ctl.cmd_rollback_bridge(proc_root=fake_proc)
                self.assertEqual(rc, 0, f"Pass 2 rollback must accept restored symlink: {err_buf.getvalue()}")
                self.assertFalse(lib_dest.exists())
                self.assertFalse(manifest_path.exists())
                self.assertTrue(conf_dest.is_symlink())
                self.assertEqual(os.readlink(conf_dest), str(orig_symlink_target))
                self.assertEqual(orig_symlink_target.read_text(encoding="utf-8"), orig_symlink_body)
                conf_dest.unlink()

                # 8. Unowned / escaped symlink substituted after install must STILL be rejected without touching victim
                self.ctl._install_bridge_from_stage(make_stage(conf_body, lib_body, include_extras=False))
                conf_dest.unlink()
                os.symlink(str(victim_lib), conf_dest)
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc = self.ctl.cmd_rollback_bridge(proc_root=tmp_root / "empty-proc")
                self.assertEqual(rc, 1)
                self.assertIn("symlink", err_buf.getvalue().lower())
                self.assertTrue(conf_dest.is_symlink())
                self.assertTrue(victim_lib.is_file())
                self.assertTrue(lib_dest.is_file())
                conf_dest.unlink()
                lib_dest.unlink()
                manifest_path.unlink()

    def test_f_preset_write_order_and_explicit_trigger_copy(self) -> None:
        # 1. Verify exact write order in cmd_preset_apply() and cmd_preset_rollback() via a recording Settings proxy
        with tempfile.TemporaryDirectory(prefix="piano-osk-preset-order-") as td:
            tmp_root = Path(td)
            schema_dir = compile_temp_schema(tmp_root)
            env = isolated_env(tmp_root, schema_dir, backend="memory")

            order_script = f"""
import importlib.machinery, importlib.util, json
loader = importlib.machinery.SourceFileLoader("ctl", {str(CTL_PATH)!r})
spec = importlib.util.spec_from_loader(loader.name, loader)
ctl = importlib.util.module_from_spec(spec)
loader.exec_module(ctl)

real_settings = ctl._require_gio_settings_for_preset()
# Seed pre-preset state: 3 set keys + 1 unset key (height-portrait)
real_settings.set_boolean("number-row", True)
real_settings.set_int("height-landscape", 42)
real_settings.set_int("space-step-px", 16)
assert real_settings.get_user_value("height-portrait") is None

ops = []
class RecordingSettings:
    def __init__(self, inner):
        self._inner = inner
    @property
    def props(self):
        return self._inner.props
    def get_boolean(self, k):
        return self._inner.get_boolean(k)
    def get_int(self, k):
        return self._inner.get_int(k)
    def get_string(self, k):
        return self._inner.get_string(k)
    def get_user_value(self, k):
        return self._inner.get_user_value(k)
    def set_string(self, k, v):
        ops.append(("set_string", k, v))
        return self._inner.set_string(k, v)
    def set_boolean(self, k, v):
        ops.append(("set_boolean", k, v))
        return self._inner.set_boolean(k, v)
    def set_int(self, k, v):
        ops.append(("set_int", k, v))
        return self._inner.set_int(k, v)
    def reset(self, k):
        ops.append(("reset", k))
        return self._inner.reset(k)

proxy = RecordingSettings(real_settings)
ctl._require_gio_settings_for_preset = lambda: proxy

# Apply must strictly write backup FIRST, then the 4 settings, then applied=True LAST
assert ctl.cmd_preset_apply() == 0
assert len(ops) == 6, f"Expected 6 write ops, got {{ops}}"
assert ops[0][0] == "set_string" and ops[0][1] == "android90-preset-backup", f"Backup not written first: {{ops}}"
backup_payload = json.loads(ops[0][2])
assert backup_payload == {{
    "number-row": {{"hadUserValue": True, "value": True}},
    "height-portrait": {{"hadUserValue": False, "value": None}},
    "height-landscape": {{"hadUserValue": True, "value": 42}},
    "space-step-px": {{"hadUserValue": True, "value": 16}},
}}
middle_keys = {{op[1] for op in ops[1:5]}}
assert middle_keys == {{"number-row", "height-portrait", "height-landscape", "space-step-px"}}
assert ops[5] == ("set_boolean", "android90-preset-applied", True), f"applied flag not written last: {{ops}}"

# Rollback must restore all 4 keys (including reset for unset height-portrait) BEFORE clearing applied & backup
ops.clear()
assert ctl.cmd_preset_rollback() == 0
assert len(ops) == 6, f"Expected 6 rollback ops, got {{ops}}"
assert ("reset", "height-portrait") in ops[:4]
assert ("set_boolean", "number-row", True) in ops[:4]
assert ("set_int", "height-landscape", 42) in ops[:4]
assert ("set_int", "space-step-px", 16) in ops[:4]
assert ops[4] == ("reset", "android90-preset-applied")
assert ops[5] == ("reset", "android90-preset-backup")

# Interrupted apply recovery: existing valid backup with applied=False must be preserved, never overwritten
real_settings.set_string("android90-preset-backup", json.dumps(backup_payload, sort_keys=True))
real_settings.set_boolean("number-row", False)
ops.clear()
assert ctl.cmd_preset_apply() == 0
assert all(op[1] != "android90-preset-backup" for op in ops), f"Interrupted backup must not be clobbered: {{ops}}"
assert ops[-1] == ("set_boolean", "android90-preset-applied", True)
assert json.loads(real_settings.get_string("android90-preset-backup")) == backup_payload

# Failure-path checks: Gio.Settings.set_*() returning False MUST abort immediately
class FailingSettings(RecordingSettings):
    def __init__(self, inner, fail_keys):
        super().__init__(inner)
        self._fail_keys = set(fail_keys)
    def set_string(self, k, v):
        ops.append(("set_string", k, v))
        if k in self._fail_keys:
            return False
        return self._inner.set_string(k, v)
    def set_boolean(self, k, v):
        ops.append(("set_boolean", k, v))
        if k in self._fail_keys:
            return False
        return self._inner.set_boolean(k, v)
    def set_int(self, k, v):
        ops.append(("set_int", k, v))
        if k in self._fail_keys:
            return False
        return self._inner.set_int(k, v)

# Case F1: Backup write returns False -> abort immediately, zero target keys mutated, applied stays False
assert ctl.cmd_preset_rollback() == 0
real_settings.set_boolean("number-row", True)
real_settings.set_int("height-landscape", 42)
real_settings.set_int("space-step-px", 16)
real_settings.reset("height-portrait")
ops.clear()
ctl._require_gio_settings_for_preset = lambda: FailingSettings(real_settings, {{"android90-preset-backup"}})
assert ctl.cmd_preset_apply() == 1
assert len(ops) == 1 and ops[0][1] == "android90-preset-backup", f"Should abort after failed backup write: {{ops}}"
assert real_settings.get_boolean("number-row") is True
assert real_settings.get_int("height-landscape") == 42
assert real_settings.get_int("space-step-px") == 16
assert real_settings.get_user_value("height-portrait") is None
assert real_settings.get_boolean("android90-preset-applied") is False
assert real_settings.get_string("android90-preset-backup") == ""

# Case F2: Target key write returns False -> abort and NEVER set android90-preset-applied=True
ops.clear()
ctl._require_gio_settings_for_preset = lambda: FailingSettings(real_settings, {{"height-landscape"}})
assert ctl.cmd_preset_apply() == 1
assert all(op[1] != "android90-preset-applied" for op in ops), f"Must not mark applied=True on target write failure: {{ops}}"
assert real_settings.get_boolean("android90-preset-applied") is False
assert real_settings.get_string("android90-preset-backup") != ""

# Case F3: Marker write (android90-preset-applied) returns False -> return 1
ops.clear()
ctl._require_gio_settings_for_preset = lambda: FailingSettings(real_settings, {{"android90-preset-applied"}})
assert ctl.cmd_preset_apply() == 1
assert real_settings.get_boolean("android90-preset-applied") is False

# Complete apply cleanly, then test Case F4: rollback set_* failure aborts and preserves backup & applied flag
ctl._require_gio_settings_for_preset = lambda: proxy
assert ctl.cmd_preset_apply() == 0
assert real_settings.get_boolean("android90-preset-applied") is True
ops.clear()
ctl._require_gio_settings_for_preset = lambda: FailingSettings(real_settings, {{"space-step-px"}})
assert ctl.cmd_preset_rollback() == 1
assert all(op != ("reset", "android90-preset-applied") for op in ops), f"Must not clear applied flag on rollback failure: {{ops}}"
assert all(op != ("reset", "android90-preset-backup") for op in ops), f"Must not clear backup on rollback failure: {{ops}}"
assert real_settings.get_boolean("android90-preset-applied") is True
assert real_settings.get_string("android90-preset-backup") != ""
print("PRESET_WRITE_ORDER_OK")
"""
            res = subprocess.run(
                [sys.executable, "-c", order_script],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(res.returncode, 0, f"preset write order test failed: {res.stderr}\n{res.stdout}")
            self.assertIn("PRESET_WRITE_ORDER_OK", res.stdout)

        # 2. Verify CLI help/copy and 15-keyboard.toml explicitly document explicit preset-apply trigger & no auto-apply on enable()
        ctl_text = CTL_PATH.read_text(encoding="utf-8").lower()
        self.assertIn("preset-apply", ctl_text)
        self.assertIn("enable()", ctl_text)
        self.assertIn("never auto-appl", ctl_text)

        preset_groups = [
            g
            for p in self.toml_data["pages"]
            for g in p["groups"]
            if g["id"] == "preset-android90"
        ]
        self.assertEqual(len(preset_groups), 1)
        group_blob = json.dumps(preset_groups[0]).lower()
        self.assertIn("preset-apply", group_blob)
        self.assertIn("enable()", group_blob)
        self.assertIn("never auto-appl", group_blob)

    def test_g_bridge_interrupted_pending_retry_preserves_original_backup_and_no_private_home_paths(self) -> None:
        # B4: 15-keyboard.toml must not leak machine-specific `/home/<user>` paths.
        self.assertNotIn("/home/", self.toml_raw, "15-keyboard.toml must use portable PATH lookup instead of /home/<user>")

        # B3: Retrying _install_bridge_from_stage after an interrupted pending install must NOT overwrite
        # the original pre-install backup with the newly written staged file.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            state_dir = tmp_path / "state"
            stage_root = tmp_path / "stage"
            dest_lib = home / ".local/lib/fcitx5/libpianofocus.so"
            dest_conf = home / ".local/share/fcitx5/addon/pianofocus.conf"
            dest_lib.parent.mkdir(parents=True, exist_ok=True)
            dest_conf.parent.mkdir(parents=True, exist_ok=True)
            staged_lib = stage_root / dest_lib.relative_to("/")
            staged_conf = stage_root / dest_conf.relative_to("/")
            staged_lib.parent.mkdir(parents=True, exist_ok=True)
            staged_conf.parent.mkdir(parents=True, exist_ok=True)

            dest_lib.write_bytes(b"ORIGINAL_SO_BYTES")
            dest_conf.write_bytes(b"ORIGINAL_CONF_BYTES")
            staged_lib.write_bytes(b"NEW_SO_BYTES")
            staged_conf.write_bytes(b"NEW_CONF_BYTES")

            orig_state_dir = self.ctl._state_dir
            orig_allowed = self.ctl._bridge_allowed_targets
            orig_save = self.ctl._save_bridge_manifest
            try:
                self.ctl._state_dir = lambda: state_dir
                self.ctl._bridge_allowed_targets = lambda: {
                    "library": dest_lib,
                    "addon_conf": dest_conf,
                }

                # Simulate crash right after writing dest_lib (second _save_bridge_manifest raises).
                calls = {"n": 0}
                def crash_on_second_save(manifest):
                    calls["n"] += 1
                    if calls["n"] == 2:
                        raise RuntimeError("simulated crash after library write")
                    return orig_save(manifest)

                self.ctl._save_bridge_manifest = crash_on_second_save
                with self.assertRaises(RuntimeError):
                    self.ctl._install_bridge_from_stage(stage_root)

                # Verify dest_lib has NEW bytes while backup still holds ORIGINAL bytes and manifest is pending.
                self.assertEqual(dest_lib.read_bytes(), b"NEW_SO_BYTES")
                self.assertEqual((state_dir / "bridge-backups/library").read_bytes(), b"ORIGINAL_SO_BYTES")

                # Restore normal save and retry install with new staged bytes (v2).
                self.ctl._save_bridge_manifest = orig_save
                staged_lib.write_bytes(b"NEW_SO_BYTES_V2")
                self.ctl._install_bridge_from_stage(stage_root)

                # Original backup MUST still be ORIGINAL_SO_BYTES (never overwritten by NEW_SO_BYTES!).
                self.assertEqual((state_dir / "bridge-backups/library").read_bytes(), b"ORIGINAL_SO_BYTES")
                self.assertEqual((state_dir / "bridge-backups/addon_conf").read_bytes(), b"ORIGINAL_CONF_BYTES")
                self.assertEqual(dest_lib.read_bytes(), b"NEW_SO_BYTES_V2")

                # Tampered file under pending state must be rejected rather than silently clobbered.
                manifest = self.ctl._load_bridge_manifest()
                manifest["files"]["library"]["status"] = "pending"
                manifest["files"]["library"]["pending_sha256"] = "0" * 64
                orig_save(manifest)
                dest_lib.write_bytes(b"UNKNOWN_EXTERNAL_BYTES")
                with self.assertRaises(RuntimeError):
                    self.ctl._install_bridge_from_stage(stage_root)

                # B3-extra 1: Unknown symlink under pending state must be rejected (never adopted as new orig).
                dest_lib.unlink()
                dest_lib.symlink_to("/tmp/untrusted-target")
                with self.assertRaises(RuntimeError):
                    self.ctl._install_bridge_from_stage(stage_root)

                # B3-extra 2: Missing target when existed_before=True under pending state must be rejected.
                dest_lib.unlink()
                with self.assertRaises(RuntimeError):
                    self.ctl._install_bridge_from_stage(stage_root)

                # B3-extra 3: Consecutive double interruption (A -> B written/crash -> C manifest/crash before C write)
                # must keep B recognizable for both retry AND rollback back to A!
                dest_lib.write_bytes(b"ORIGINAL_SO_BYTES")
                dest_conf.write_bytes(b"ORIGINAL_CONF_BYTES")
                self.ctl._bridge_manifest_file().unlink(missing_ok=True)
                staged_lib.write_bytes(b"VER_B_SO")
                staged_conf.write_bytes(b"VER_B_CONF")
                # First crash: after writing B to dest_lib (2nd save)
                calls["n"] = 0
                self.ctl._save_bridge_manifest = crash_on_second_save
                with self.assertRaises(RuntimeError):
                    self.ctl._install_bridge_from_stage(stage_root)
                self.assertEqual(dest_lib.read_bytes(), b"VER_B_SO")

                # Second crash: retry with C, fail AFTER writing new pending manifest (1st save) but BEFORE writing C!
                staged_lib.write_bytes(b"VER_C_SO")
                orig_atomic = self.ctl._atomic_write_bytes
                def crash_before_c_write(path, data, mode=0o644):
                    if path == dest_lib:
                        raise RuntimeError("simulated crash before writing C")
                    return orig_atomic(path, data, mode=mode)
                self.ctl._save_bridge_manifest = orig_save
                self.ctl._atomic_write_bytes = crash_before_c_write
                try:
                    with self.assertRaises(RuntimeError):
                        self.ctl._install_bridge_from_stage(stage_root)
                finally:
                    self.ctl._atomic_write_bytes = orig_atomic

                # Verify disk still has B, manifest recognizes B for ownership, and retry to C succeeds while preserving A!
                self.assertEqual(dest_lib.read_bytes(), b"VER_B_SO")
                cur_manifest = self.ctl._load_bridge_manifest()
                self.assertTrue(
                    self.ctl._bridge_entry_matches_ownership(dest_lib, cur_manifest["files"]["library"]),
                    "B must remain recognized by rollback ownership after consecutive interruption",
                )
                self.ctl._install_bridge_from_stage(stage_root)
                self.assertEqual(dest_lib.read_bytes(), b"VER_C_SO")
                self.assertEqual((state_dir / "bridge-backups/library").read_bytes(), b"ORIGINAL_SO_BYTES")

                # B3-extra 4: Corrupt manifest JSON must raise instead of silently starting a fresh install.
                self.ctl._bridge_manifest_file().write_text("{corrupt json", encoding="utf-8")
                with self.assertRaises((json.JSONDecodeError, RuntimeError)):
                    self.ctl._install_bridge_from_stage(stage_root)

                # B3-extra 5: Malformed manifest structures (`{"files": {}}` and `{"files": {"library": null}}`)
                # and unknown status strings (`"pendng"`) must be rejected before overwriting backups.
                bad_status_manifest = {
                    "version": 1,
                    "files": {
                        "library": {
                            "role": "library",
                            "path": str(dest_lib),
                            "existed_before": True,
                            "backup_file": "bridge-backups/library",
                            "status": "pendng",
                        },
                        "addon_conf": {
                            "role": "addon_conf",
                            "path": str(dest_conf),
                            "existed_before": True,
                            "backup_file": "bridge-backups/addon_conf",
                            "status": "installed",
                        },
                    },
                }
                for bad_manifest in ({"files": {}}, {"files": {"library": None, "addon_conf": None}}, bad_status_manifest):
                    orig_save(bad_manifest)
                    with self.assertRaises(RuntimeError):
                        self.ctl._install_bridge_from_stage(stage_root)
                    self.assertEqual((state_dir / "bridge-backups/library").read_bytes(), b"ORIGINAL_SO_BYTES")

                # B3-extra 6: Interrupted pending install -> rollback while .so mapped (pending_so_cleanup)
                # -> unmap -> retry rollback cleanly restores original A without losing ownership.
                dest_lib.write_bytes(b"ORIGINAL_A_LIB")
                dest_conf.write_bytes(b"ORIGINAL_A_CONF")
                self.ctl._bridge_manifest_file().unlink(missing_ok=True)
                staged_lib.write_bytes(b"VER_B_LIB")
                staged_conf.write_bytes(b"VER_B_CONF")
                calls["n"] = 0
                self.ctl._save_bridge_manifest = crash_on_second_save
                with self.assertRaises(RuntimeError):
                    self.ctl._install_bridge_from_stage(stage_root)
                self.ctl._save_bridge_manifest = orig_save
                self.assertEqual(dest_lib.read_bytes(), b"VER_B_LIB")
                self.assertEqual((state_dir / "bridge-backups/library").read_bytes(), b"ORIGINAL_A_LIB")

                # Simulate fcitx5 holding VER_B_LIB mapped in proc_root.
                proc_root = tmp_path / "proc"
                fake_pid = proc_root / "12345"
                fake_pid.mkdir(parents=True, exist_ok=True)
                (fake_pid / "comm").write_text("fcitx5\n", encoding="utf-8")
                (fake_pid / "maps").write_text(
                    f"7f000000-7f001000 r-xp 00000000 00:00 0 {dest_lib.resolve()}\n",
                    encoding="utf-8",
                )
                rc_mapped = self.ctl.cmd_rollback_bridge(proc_root=proc_root)
                self.assertEqual(rc_mapped, 0, "mapped rollback should defer cleanly with pending_so_cleanup")
                self.assertEqual(dest_lib.read_bytes(), b"VER_B_LIB")
                self.assertEqual(dest_conf.read_bytes(), b"ORIGINAL_A_CONF")

                # Now fcitx5 exits (unmapped); second rollback MUST recognize VER_B_LIB and restore ORIGINAL_A_LIB!
                (fake_pid / "maps").write_text("", encoding="utf-8")
                rc_unmapped = self.ctl.cmd_rollback_bridge(proc_root=proc_root)
                self.assertEqual(rc_unmapped, 0, "unmapped retry rollback must succeed")
                self.assertEqual(dest_lib.read_bytes(), b"ORIGINAL_A_LIB")
                self.assertFalse(self.ctl._bridge_manifest_file().exists())

                # B3-extra 7: External file modification occurring DURING /proc map scan must NOT be claimed
                # into installed_sha256 when deferring pending_so_cleanup.
                dest_lib.write_bytes(b"ORIGINAL_A_LIB")
                dest_conf.write_bytes(b"ORIGINAL_A_CONF")
                staged_lib.write_bytes(b"VER_B_LIB")
                staged_conf.write_bytes(b"VER_B_CONF")
                calls["n"] = 0
                self.ctl._save_bridge_manifest = crash_on_second_save
                with self.assertRaises(RuntimeError):
                    self.ctl._install_bridge_from_stage(stage_root)
                self.ctl._save_bridge_manifest = orig_save
                orig_is_mapped = self.ctl._is_library_mapped_in_fcitx5
                def mutate_during_scan(lib_path, *, proc_root=None):
                    lib_path.write_bytes(b"EXTERNAL_TAMPER_C")
                    return True
                self.ctl._is_library_mapped_in_fcitx5 = mutate_during_scan
                try:
                    rc_tamper = self.ctl.cmd_rollback_bridge(proc_root=proc_root)
                finally:
                    self.ctl._is_library_mapped_in_fcitx5 = orig_is_mapped
                self.assertEqual(rc_tamper, 1, "tampering during map scan must abort instead of claiming external hash")
                mf_after = self.ctl._load_bridge_manifest()
                self.assertNotEqual(
                    mf_after["files"]["library"].get("installed_sha256"),
                    self.ctl._sha256_bytes(b"EXTERNAL_TAMPER_C"),
                    "external hash must NEVER be written to installed_sha256",
                )

                # B3-extra 8: Swapping regular file to symlink OR unlinking during /proc scan must also abort (rc=1).
                for mode_name in ("symlink-swap", "unlink"):
                    dest_lib.unlink(missing_ok=True)
                    dest_lib.write_bytes(b"ORIGINAL_A_LIB")
                    dest_conf.write_bytes(b"ORIGINAL_A_CONF")
                    self.ctl._bridge_manifest_file().unlink(missing_ok=True)
                    staged_lib.write_bytes(b"VER_B_LIB")
                    staged_conf.write_bytes(b"VER_B_CONF")
                    calls["n"] = 0
                    self.ctl._save_bridge_manifest = crash_on_second_save
                    with self.assertRaises(RuntimeError):
                        self.ctl._install_bridge_from_stage(stage_root)
                    self.ctl._save_bridge_manifest = orig_save

                    def mutate_type_during_scan(lib_path, *, proc_root=None, _mode=mode_name):
                        lib_path.unlink()
                        if _mode == "symlink-swap":
                            lib_path.symlink_to("/tmp/evil-target")
                        return True

                    self.ctl._is_library_mapped_in_fcitx5 = mutate_type_during_scan
                    try:
                        rc_type = self.ctl.cmd_rollback_bridge(proc_root=proc_root)
                    finally:
                        self.ctl._is_library_mapped_in_fcitx5 = orig_is_mapped
                    self.assertEqual(rc_type, 1, f"{mode_name} during map scan must abort with rc=1")
                    mf_t = self.ctl._load_bridge_manifest()
                    self.assertFalse(mf_t.get("pending_so_cleanup"), f"{mode_name} must not record pending_so_cleanup=True")
            finally:
                self.ctl._state_dir = orig_state_dir
                self.ctl._bridge_allowed_targets = orig_allowed
                self.ctl._save_bridge_manifest = orig_save


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(PianoOskSettingsTests)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
