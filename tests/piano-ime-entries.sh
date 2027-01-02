#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
BIN_DIR="$REPO_ROOT/bin"

PASS_COUNT=0
FAIL_COUNT=0

TMP_ROOT="$(mktemp -d)"
trap 'rm -rf "$TMP_ROOT"' EXIT

pass() {
  PASS_COUNT=$((PASS_COUNT + 1))
  printf '[PASS] %s\n' "$1"
}

fail() {
  FAIL_COUNT=$((FAIL_COUNT + 1))
  printf '[FAIL] %s: %s\n' "$1" "$2" >&2
}

assert_eq() {
  local name="$1" expected="$2" actual="$3"
  if [[ "$expected" == "$actual" ]]; then
    pass "$name"
  else
    fail "$name" "$(printf '\n  expected:\n%s\n  actual:\n%s' "$expected" "$actual")"
  fi
}

assert_contains() {
  local name="$1" needle="$2" haystack="$3"
  if [[ "$haystack" == *"$needle"* ]]; then
    pass "$name"
  else
    fail "$name" "expected substring [$needle] in output [$haystack]"
  fi
}

assert_not_contains() {
  local name="$1" needle="$2" haystack="$3"
  if [[ "$haystack" != *"$needle"* ]]; then
    pass "$name"
  else
    fail "$name" "did not expect substring [$needle] in output [$haystack]"
  fi
}

assert_no_line() {
  local name="$1" line="$2" haystack="$3"
  if ! printf '%s\n' "$haystack" | grep -Fxq -- "$line"; then
    pass "$name"
  else
    fail "$name" "did not expect exact line [$line] in output [$haystack]"
  fi
}

assert_file_exists() {
  local name="$1" path="$2"
  if [[ -e "$path" ]]; then
    pass "$name"
  else
    fail "$name" "expected file to exist: $path"
  fi
}

assert_file_absent() {
  local name="$1" path="$2"
  if [[ ! -e "$path" && ! -L "$path" ]]; then
    pass "$name"
  else
    fail "$name" "expected file to be absent: $path"
  fi
}

# ---------------------------------------------------------------------------
# Fake binaries for isolated execution
# ---------------------------------------------------------------------------
FAKE_BIN="$TMP_ROOT/fake-bin"
mkdir -p "$FAKE_BIN"

cat >"$FAKE_BIN/fake-chrome" <<'EOF'
#!/usr/bin/env bash
printf 'CHROME_CONFIG_HOME=%s\n' "${CHROME_CONFIG_HOME-}"
printf 'EXEC_TARGET=fake-chrome\n'
for a in "$@"; do
  printf 'ARG=%s\n' "$a"
done
EOF
chmod +x "$FAKE_BIN/fake-chrome"

cat >"$FAKE_BIN/fake-feishu" <<'EOF'
#!/usr/bin/env bash
printf 'EXEC_TARGET=fake-feishu\n'
for a in "$@"; do
  printf 'ARG=%s\n' "$a"
done
EOF
chmod +x "$FAKE_BIN/fake-feishu"

# Fake flatpak that implements `override --user` against XDG_DATA_HOME/flatpak/overrides
# and refuses --reset or com.qq.QQ to assert safety invariants.
cat >"$FAKE_BIN/fake-flatpak" <<'EOF'
#!/usr/bin/env python3
import os, sys
from pathlib import Path

args = sys.argv[1:]
log_file = os.environ.get("FAKE_FLATPAK_LOG")
if log_file:
    with open(log_file, "a", encoding="utf-8") as fh:
        fh.write(" ".join(args) + "\n")

if "--reset" in args:
    print("FORBIDDEN: --reset must never be called", file=sys.stderr)
    sys.exit(99)
if "com.qq.QQ" in args:
    print("FORBIDDEN: com.qq.QQ must never be touched", file=sys.stderr)
    sys.exit(98)

if len(args) < 3 or args[0] != "override" or "--user" not in args:
    print(f"unsupported fake-flatpak invocation: {args}", file=sys.stderr)
    sys.exit(2)

app_id = args[-1]
flags = args[1:-1]

fp_dir = Path(os.environ["FLATPAK_USER_DIR"]) if os.environ.get("FLATPAK_USER_DIR") else (
    Path(os.environ.get("XDG_DATA_HOME") or (Path(os.environ["HOME"]) / ".local/share")) / "flatpak"
)
ov_file = fp_dir / "overrides" / app_id
ov_file.parent.mkdir(parents=True, exist_ok=True)

# Parse existing keyfile minimally
sections = {}
order = []
cur = None
if ov_file.exists():
    for raw in ov_file.read_text(encoding="utf-8").splitlines():
        s = raw.strip()
        if s.startswith("[") and s.endswith("]"):
            cur = s[1:-1]
            if cur not in sections:
                sections[cur] = []
                order.append(cur)
        elif cur is not None and s:
            sections[cur].append(raw)

env_map = {}
for line in sections.get("Environment", []):
    if "=" in line:
        k, v = line.split("=", 1)
        env_map[k] = v

unset_list = []
ctx_other = []
for line in sections.get("Context", []):
    if line.startswith("unset-environment="):
        unset_list = [x for x in line.split("=", 1)[1].split(";") if x]
    else:
        ctx_other.append(line)

for f in flags:
    if f == "--user":
        continue
    elif f.startswith("--env="):
        kv = f[6:]
        k, v = kv.split("=", 1)
        env_map[k] = v
        unset_list = [x for x in unset_list if x != k]
    elif f.startswith("--unset-env="):
        k = f[12:]
        env_map[k] = ""
        if k not in unset_list:
            unset_list.append(k)

if unset_list or ctx_other:
    if "Context" not in sections:
        order.append("Context")
    sections["Context"] = list(ctx_other)
    if unset_list:
        sections["Context"].append("unset-environment=" + ";".join(unset_list) + ";")
elif "Context" in sections:
    del sections["Context"]
    order = [o for o in order if o != "Context"]

if env_map:
    if "Environment" not in sections:
        order.append("Environment")
    sections["Environment"] = [f"{k}={v}" for k, v in env_map.items()]

out_chunks = []
for sec in order:
    if sections.get(sec):
        out_chunks.append(f"[{sec}]\n" + "\n".join(sections[sec]) + "\n")
ov_file.write_text("\n".join(out_chunks), encoding="utf-8")
EOF
chmod +x "$FAKE_BIN/fake-flatpak"

# ---------------------------------------------------------------------------
# Part 1: Wrapper tests (google-chrome & feishu-wayland)
# ---------------------------------------------------------------------------
WRAP_HOME="$TMP_ROOT/wrap-home"
mkdir -p "$WRAP_HOME"

# 1.1 Chrome dry-run on Wayland: injects 3 IME flags + original user-data-dir & debug port
out="$(
  env -i HOME="$WRAP_HOME" PATH="$PATH" \
    XDG_SESSION_TYPE=wayland WAYLAND_DISPLAY=wayland-0 \
    REAL_CHROME_BIN="$FAKE_BIN/fake-chrome" \
    CHROME_WRAPPER_DRY_RUN=1 \
    "$BIN_DIR/google-chrome" https://example.com
)"
expected="$(printf '%s\n' \
  "CHROME_CONFIG_HOME=$WRAP_HOME/.cache/chrome-nondefault-anchor" \
  "EXEC=$FAKE_BIN/fake-chrome" \
  "ARG=--ozone-platform=wayland" \
  "ARG=--enable-wayland-ime" \
  "ARG=--wayland-text-input-version=3" \
  "ARG=--user-data-dir=$WRAP_HOME/.config/google-chrome" \
  "ARG=--remote-debugging-port=9222" \
  "ARG=https://example.com")"
assert_eq "chrome dry-run Wayland injects 3 IME args + preserves profile/debug" "$expected" "$out"

# 1.2 Chrome real exec with explicit profile/PWA (--user-data-dir): IME injected independently, no anchor/debug-port added
out="$(
  env -i HOME="$WRAP_HOME" PATH="$PATH" \
    XDG_SESSION_TYPE=wayland WAYLAND_DISPLAY=wayland-0 \
    REAL_CHROME_BIN="$FAKE_BIN/fake-chrome" \
    "$BIN_DIR/google-chrome" \
      --user-data-dir="$WRAP_HOME/.config/google-chrome" \
      --profile-directory=Default \
      --app-id=epibkhlfabllkckhjfoemmefbbooghfk
)"
expected="$(printf '%s\n' \
  "CHROME_CONFIG_HOME=" \
  "EXEC_TARGET=fake-chrome" \
  "ARG=--ozone-platform=wayland" \
  "ARG=--enable-wayland-ime" \
  "ARG=--wayland-text-input-version=3" \
  "ARG=--user-data-dir=$WRAP_HOME/.config/google-chrome" \
  "ARG=--profile-directory=Default" \
  "ARG=--app-id=epibkhlfabllkckhjfoemmefbbooghfk")"
assert_eq "chrome explicit --user-data-dir / Kodex PWA injects IME independently" "$expected" "$out"

# 1.3 Chrome -- headless / version / help: passthrough only, zero IME injection
for special in --headless --headless=new --version --help -h; do
  out="$(
    env -i HOME="$WRAP_HOME" PATH="$PATH" \
      XDG_SESSION_TYPE=wayland WAYLAND_DISPLAY=wayland-0 \
      REAL_CHROME_BIN="$FAKE_BIN/fake-chrome" \
      CHROME_WRAPPER_DRY_RUN=1 \
      "$BIN_DIR/google-chrome" "$special"
  )"
  assert_not_contains "chrome $special skips IME injection" "--ozone-platform=wayland" "$out"
  assert_not_contains "chrome $special skips debug port" "--remote-debugging-port=" "$out"
done

# 1.4 `--` truncation: flags after `--` are ignored by option parser, so IME flags are still injected
out="$(
  env -i HOME="$WRAP_HOME" PATH="$PATH" \
    XDG_SESSION_TYPE=wayland WAYLAND_DISPLAY=wayland-0 \
    REAL_CHROME_BIN="$FAKE_BIN/fake-chrome" \
    "$BIN_DIR/google-chrome" --user-data-dir="$WRAP_HOME/p" -- --ozone-platform=x11 --disable-wayland-ime --headless
)"
assert_contains "chrome -- truncation ignores post--- non-wayland/disable flags" "ARG=--ozone-platform=wayland" "$out"
assert_contains "chrome -- truncation injects enable-wayland-ime" "ARG=--enable-wayland-ime" "$out"
assert_contains "chrome -- truncation injects v3" "ARG=--wayland-text-input-version=3" "$out"
assert_contains "chrome -- truncation preserves post--- args" "ARG=--ozone-platform=x11" "$out"

# 1.5 Partial flags: --k=v and --k v fill only missing ones
out="$(
  env -i HOME="$WRAP_HOME" PATH="$PATH" \
    XDG_SESSION_TYPE=wayland WAYLAND_DISPLAY=wayland-0 \
    REAL_CHROME_BIN="$FAKE_BIN/fake-chrome" \
    "$BIN_DIR/google-chrome" --user-data-dir="$WRAP_HOME/p" --ozone-platform wayland --wayland-text-input-version 3
)"
expected="$(printf '%s\n' \
  "CHROME_CONFIG_HOME=" \
  "EXEC_TARGET=fake-chrome" \
  "ARG=--enable-wayland-ime" \
  "ARG=--user-data-dir=$WRAP_HOME/p" \
  "ARG=--ozone-platform" \
  "ARG=wayland" \
  "ARG=--wayland-text-input-version" \
  "ARG=3")"
assert_eq "chrome partial --k v fills only missing --enable-wayland-ime" "$expected" "$out"

out="$(
  env -i HOME="$WRAP_HOME" PATH="$PATH" \
    XDG_SESSION_TYPE=wayland WAYLAND_DISPLAY=wayland-0 \
    REAL_CHROME_BIN="$FAKE_BIN/fake-chrome" \
    "$BIN_DIR/google-chrome" --user-data-dir="$WRAP_HOME/p" --ozone-platform-hint=auto --enable-wayland-ime
)"
expected="$(printf '%s\n' \
  "CHROME_CONFIG_HOME=" \
  "EXEC_TARGET=fake-chrome" \
  "ARG=--wayland-text-input-version=3" \
  "ARG=--user-data-dir=$WRAP_HOME/p" \
  "ARG=--ozone-platform-hint=auto" \
  "ARG=--enable-wayland-ime")"
assert_eq "chrome --ozone-platform-hint=auto + --enable-wayland-ime fills only v3" "$expected" "$out"

# 1.6 Explicit non-wayland / disabled IME / non-v3 version -> whole group NOT injected (both --k=v and --k v)
declare -a SKIP_CASES=(
  "--ozone-platform=x11"
  "--ozone-platform x11"
  "--ozone-platform-hint=x11"
  "--ozone-platform-hint x11"
  "--disable-wayland-ime"
  "--enable-wayland-ime=false"
  "--enable-wayland-ime=0"
  "--wayland-text-input-version=1"
  "--wayland-text-input-version 2"
  "--wayland-text-input-version=0"
)
for spec in "${SKIP_CASES[@]}"; do
  # shellcheck disable=SC2206
  parts=($spec)
  out="$(
    env -i HOME="$WRAP_HOME" PATH="$PATH" \
      XDG_SESSION_TYPE=wayland WAYLAND_DISPLAY=wayland-0 \
      REAL_CHROME_BIN="$FAKE_BIN/fake-chrome" \
      "$BIN_DIR/google-chrome" --user-data-dir="$WRAP_HOME/p" "${parts[@]}"
  )"
  assert_no_line "chrome [$spec] skips ozone" "ARG=--ozone-platform=wayland" "$out"
  assert_no_line "chrome [$spec] skips enable-wayland-ime" "ARG=--enable-wayland-ime" "$out"
  assert_no_line "chrome [$spec] skips v3" "ARG=--wayland-text-input-version=3" "$out"
done

# 1.6b Chrome explicit --profile-directory (without --user-data-dir) preserves default user-data-dir + debug port + IME
out="$(
  env -i HOME="$WRAP_HOME" PATH="$PATH" \
    XDG_SESSION_TYPE=wayland WAYLAND_DISPLAY=wayland-0 \
    REAL_CHROME_BIN="$FAKE_BIN/fake-chrome" \
    "$BIN_DIR/google-chrome" --profile-directory="Profile 1"
)"
expected="$(printf '%s\n' \
  "CHROME_CONFIG_HOME=$WRAP_HOME/.cache/chrome-nondefault-anchor" \
  "EXEC_TARGET=fake-chrome" \
  "ARG=--ozone-platform=wayland" \
  "ARG=--enable-wayland-ime" \
  "ARG=--wayland-text-input-version=3" \
  "ARG=--user-data-dir=$WRAP_HOME/.config/google-chrome" \
  "ARG=--remote-debugging-port=9222" \
  "ARG=--profile-directory=Profile 1")"
assert_eq "chrome explicit --profile-directory keeps IME + user-data-dir + debug port" "$expected" "$out"

# 1.6c Partial --k=v and --k v with matching values plus conflicting flag -> whole group skipped
out="$(
  env -i HOME="$WRAP_HOME" PATH="$PATH" \
    XDG_SESSION_TYPE=wayland WAYLAND_DISPLAY=wayland-0 \
    REAL_CHROME_BIN="$FAKE_BIN/fake-chrome" \
    "$BIN_DIR/google-chrome" --user-data-dir="$WRAP_HOME/p" --ozone-platform=wayland --wayland-text-input-version=1
)"
assert_no_line "chrome conflicting v1 skips enable-wayland-ime" "ARG=--enable-wayland-ime" "$out"
assert_no_line "chrome conflicting v1 skips v3" "ARG=--wayland-text-input-version=3" "$out"

# 1.7 PIANO_WAYLAND_IME=0 disables IME injection completely (while preserving profile/debug logic)
out="$(
  env -i HOME="$WRAP_HOME" PATH="$PATH" \
    XDG_SESSION_TYPE=wayland WAYLAND_DISPLAY=wayland-0 \
    PIANO_WAYLAND_IME=0 \
    REAL_CHROME_BIN="$FAKE_BIN/fake-chrome" \
    "$BIN_DIR/google-chrome" https://example.com
)"
assert_not_contains "chrome PIANO_WAYLAND_IME=0 skips IME" "ARG=--ozone-platform=wayland" "$out"
assert_contains "chrome PIANO_WAYLAND_IME=0 keeps user-data-dir" "ARG=--user-data-dir=$WRAP_HOME/.config/google-chrome" "$out"
assert_contains "chrome PIANO_WAYLAND_IME=0 keeps debug port" "ARG=--remote-debugging-port=9222" "$out"

# 1.8 Non-wayland session or missing WAYLAND_DISPLAY skips IME injection
out="$(
  env -i HOME="$WRAP_HOME" PATH="$PATH" \
    XDG_SESSION_TYPE=x11 WAYLAND_DISPLAY=wayland-0 \
    REAL_CHROME_BIN="$FAKE_BIN/fake-chrome" \
    "$BIN_DIR/google-chrome" --user-data-dir="$WRAP_HOME/p"
)"
assert_not_contains "chrome XDG_SESSION_TYPE=x11 skips IME" "ARG=--ozone-platform=wayland" "$out"

out="$(
  env -i HOME="$WRAP_HOME" PATH="$PATH" \
    XDG_SESSION_TYPE=wayland \
    REAL_CHROME_BIN="$FAKE_BIN/fake-chrome" \
    "$BIN_DIR/google-chrome" --user-data-dir="$WRAP_HOME/p"
)"
assert_not_contains "chrome missing WAYLAND_DISPLAY skips IME" "ARG=--ozone-platform=wayland" "$out"

# 1.9 Feishu wrapper tests (Wayland inject, PIANO_WAYLAND_IME=0, non-wayland skip, -- truncation)
out="$(
  env -i HOME="$WRAP_HOME" PATH="$PATH" \
    XDG_SESSION_TYPE=wayland WAYLAND_DISPLAY=wayland-0 \
    REAL_FEISHU_BIN="$FAKE_BIN/fake-feishu" \
    "$BIN_DIR/feishu-wayland" "feishu://open"
)"
expected="$(printf '%s\n' \
  "EXEC_TARGET=fake-feishu" \
  "ARG=--ozone-platform=wayland" \
  "ARG=--enable-wayland-ime" \
  "ARG=--wayland-text-input-version=3" \
  "ARG=feishu://open")"
assert_eq "feishu-wayland injects 3 IME args and forwards URI" "$expected" "$out"

out="$(
  env -i HOME="$WRAP_HOME" PATH="$PATH" \
    XDG_SESSION_TYPE=wayland WAYLAND_DISPLAY=wayland-0 \
    PIANO_WAYLAND_IME=0 \
    REAL_FEISHU_BIN="$FAKE_BIN/fake-feishu" \
    "$BIN_DIR/feishu-wayland" "feishu://open"
)"
expected="$(printf '%s\n' \
  "EXEC_TARGET=fake-feishu" \
  "ARG=feishu://open")"
assert_eq "feishu-wayland PIANO_WAYLAND_IME=0 passes args untouched" "$expected" "$out"

out="$(
  env -i HOME="$WRAP_HOME" PATH="$PATH" \
    XDG_SESSION_TYPE=wayland WAYLAND_DISPLAY=wayland-0 \
    REAL_FEISHU_BIN="$FAKE_BIN/fake-feishu" \
    "$BIN_DIR/feishu-wayland" --ozone-platform x11 "feishu://open"
)"
expected="$(printf '%s\n' \
  "EXEC_TARGET=fake-feishu" \
  "ARG=--ozone-platform" \
  "ARG=x11" \
  "ARG=feishu://open")"
assert_eq "feishu-wayland skips whole group on --ozone-platform x11" "$expected" "$out"

# ---------------------------------------------------------------------------
# Part 2: Installer tests (dry-run, apply, idempotency, rollback, manual edit guard,
#         Kodex mismatch & regen, Telegram opt-in & 3-key rollback, QQ untouched)
# ---------------------------------------------------------------------------
ISO_HOME="$TMP_ROOT/iso-home"
SYS_APPS="$TMP_ROOT/sys-apps"
USER_APPS="$ISO_HOME/.local/share/applications"
LOCAL_BIN="$ISO_HOME/.local/bin"
STATE_DIR="$ISO_HOME/.local/state/piano-ime"
FP_OVERRIDES="$ISO_HOME/.local/share/flatpak/overrides"
FP_LOG="$TMP_ROOT/fake-flatpak.log"
QQ_DIR="$ISO_HOME/.var/app/com.qq.QQ/config"

mkdir -p "$SYS_APPS" "$USER_APPS" "$FP_OVERRIDES" "$QQ_DIR"

# Seed system desktop files
cat >"$SYS_APPS/google-chrome.desktop" <<'EOF'
[Desktop Entry]
Version=1.0
Name=Google Chrome
Exec=/usr/bin/google-chrome-stable %U
Type=Application

[Desktop Action new-window]
Name=New Window
Exec=/usr/bin/google-chrome-stable

[Desktop Action new-private-window]
Name=New Incognito Window
Exec=/usr/bin/google-chrome-stable --incognito
EOF

cat >"$SYS_APPS/bytedance-feishu.desktop" <<'EOF'
[Desktop Entry]
Version=1.0
Name=Feishu
Name[zh_CN]=飞书
Comment=Feishu desktop
Exec=/usr/bin/bytedance-feishu-stable %U
Icon=bytedance-feishu
Type=Application
MimeType=x-scheme-handler/feishu;
EOF

# Seed pre-existing user google-chrome.desktop (different custom path to test exact restore)
cat >"$USER_APPS/google-chrome.desktop" <<'EOF'
[Desktop Entry]
Version=1.0
Name=Google Chrome
# User comment preserved
Exec=/usr/bin/google-chrome-stable %U
Type=Application

[Desktop Action new-window]
Name=New Window
Exec=/usr/bin/google-chrome-stable

[Desktop Action new-private-window]
Name=New Incognito Window
Exec=/usr/bin/google-chrome-stable --incognito
EOF
ORIG_CHROME_DESKTOP="$(cat "$USER_APPS/google-chrome.desktop")"

# Seed pre-existing Kodex PWA desktop
KODEX_DESKTOP="$USER_APPS/chrome-epibkhlfabllkckhjfoemmefbbooghfk-Default.desktop"
cat >"$KODEX_DESKTOP" <<EOF
[Desktop Entry]
Version=1.0
Terminal=false
Type=Application
Name=Kodex
Exec=/opt/google/chrome/google-chrome --user-data-dir=$ISO_HOME/.config/google-chrome --profile-directory=Default --app-id=epibkhlfabllkckhjfoemmefbbooghfk
Icon=$ISO_HOME/.local/share/icons/hicolor/512x512/apps/chrome-epibkhlfabllkckhjfoemmefbbooghfk-Default.png
StartupWMClass=chrome-epibkhlfabllkckhjfoemmefbbooghfk-Default
EOF
ORIG_KODEX_DESKTOP="$(cat "$KODEX_DESKTOP")"

# Seed pre-existing Telegram override with unrelated entries + pre-existing QT_QPA_PLATFORM + unset KEEP_UNSET
cat >"$FP_OVERRIDES/org.telegram.desktop" <<'EOF'
[Session Bus Policy]
org.example.Keep=talk

[Context]
unset-environment=KEEP_UNSET;

[Environment]
KEEP_ENV=preserve-me
KEEP_UNSET=
QT_QPA_PLATFORM=xcb
QT_IM_MODULE=ibus
EOF
ORIG_TG_OVERRIDE="$(cat "$FP_OVERRIDES/org.telegram.desktop")"

# Seed pre-existing QQ override (must remain untouched)
cat >"$FP_OVERRIDES/com.qq.QQ" <<'EOF'
[Environment]
QQ_CUSTOM=1
EOF
ORIG_QQ_OVERRIDE="$(cat "$FP_OVERRIDES/com.qq.QQ")"

run_installer() {
  env -i HOME="$ISO_HOME" PATH="$PATH" \
    XDG_DATA_HOME="$ISO_HOME/.local/share" \
    XDG_STATE_HOME="$ISO_HOME/.local/state" \
    PIANO_IME_SYS_APPS_DIR="$SYS_APPS" \
    PIANO_IME_FLATPAK_BIN="$FAKE_BIN/fake-flatpak" \
    FAKE_FLATPAK_LOG="$FP_LOG" \
    "$BIN_DIR/install-piano-ime" "$@"
}

# 2.1 Default mode is --dry-run and writes nothing (and excludes telegram by default)
out="$(run_installer)"
assert_contains "default installer is dry-run" "[dry-run]" "$out"
assert_not_contains "default installer does not include telegram" "org.telegram.desktop" "$out"
assert_file_absent "dry-run does not create ~/.local/bin/google-chrome" "$LOCAL_BIN/google-chrome"
assert_file_absent "dry-run does not create ~/.local/bin/feishu-wayland" "$LOCAL_BIN/feishu-wayland"
assert_file_absent "dry-run does not create user feishu desktop" "$USER_APPS/bytedance-feishu.desktop"
assert_file_absent "dry-run does not create state dir" "$STATE_DIR/state.json"
assert_eq "dry-run leaves chrome desktop unchanged" "$ORIG_CHROME_DESKTOP" "$(cat "$USER_APPS/google-chrome.desktop")"
assert_eq "dry-run leaves kodex desktop unchanged" "$ORIG_KODEX_DESKTOP" "$(cat "$KODEX_DESKTOP")"

# 2.2 --apply (default targets: chrome, kodex, feishu; telegram remains untouched)
out="$(run_installer --apply)"
assert_contains "apply updates google-chrome.desktop" "APPLIED: $USER_APPS/google-chrome.desktop" "$out"
assert_contains "apply updates kodex desktop" "APPLIED: $KODEX_DESKTOP" "$out"
assert_contains "apply creates feishu desktop" "APPLIED: $USER_APPS/bytedance-feishu.desktop" "$out"
assert_file_exists "apply installs piano-wayland-ime" "$LOCAL_BIN/piano-wayland-ime"
assert_file_exists "apply installs google-chrome wrapper" "$LOCAL_BIN/google-chrome"
assert_file_exists "apply installs feishu-wayland wrapper" "$LOCAL_BIN/feishu-wayland"
assert_file_exists "apply writes private state file" "$STATE_DIR/state.json"
assert_eq "state dir mode is 700" "700" "$(stat -c '%a' "$STATE_DIR")"
assert_eq "state file mode is 600" "600" "$(stat -c '%a' "$STATE_DIR/state.json")"

# Verify exact Exec lines in all 3 desktop entries
assert_contains "chrome Exec desktop entry" "Exec=$LOCAL_BIN/google-chrome %U" "$(cat "$USER_APPS/google-chrome.desktop")"
assert_contains "chrome Exec new-window" "$(printf '[Desktop Action new-window]\nName=New Window\nExec=%s' "$LOCAL_BIN/google-chrome")" "$(cat "$USER_APPS/google-chrome.desktop")"
assert_contains "chrome Exec incognito" "Exec=$LOCAL_BIN/google-chrome --incognito" "$(cat "$USER_APPS/google-chrome.desktop")"
assert_contains "chrome comment preserved" "# User comment preserved" "$(cat "$USER_APPS/google-chrome.desktop")"
assert_contains "kodex Exec updated while preserving profile & app-id" \
  "Exec=$LOCAL_BIN/google-chrome --user-data-dir=$ISO_HOME/.config/google-chrome --profile-directory=Default --app-id=epibkhlfabllkckhjfoemmefbbooghfk" \
  "$(cat "$KODEX_DESKTOP")"
assert_contains "feishu Exec updated" "Exec=$LOCAL_BIN/feishu-wayland %U" "$(cat "$USER_APPS/bytedance-feishu.desktop")"
assert_contains "feishu MimeType preserved" "MimeType=x-scheme-handler/feishu;" "$(cat "$USER_APPS/bytedance-feishu.desktop")"
assert_eq "default apply does not touch telegram override" "$ORIG_TG_OVERRIDE" "$(cat "$FP_OVERRIDES/org.telegram.desktop")"
assert_file_absent "default apply does not invoke flatpak" "$FP_LOG"

# 2.3 Repeated --apply is idempotent with zero changes
out2="$(run_installer --apply)"
assert_not_contains "second apply has no APPLIED lines" "APPLIED:" "$out2"
assert_contains "second apply reports UNCHANGED chrome desktop" "UNCHANGED: $USER_APPS/google-chrome.desktop" "$out2"
assert_contains "second apply reports UNCHANGED kodex desktop" "UNCHANGED: $KODEX_DESKTOP" "$out2"
assert_contains "second apply reports UNCHANGED feishu desktop" "UNCHANGED: $USER_APPS/bytedance-feishu.desktop" "$out2"

# 2.4 Manual edit protection: modify feishu desktop manually -> --apply refuses overwrite, --rollback refuses overwrite
printf '\n# Manual user tweak\n' >>"$USER_APPS/bytedance-feishu.desktop"
MANUAL_FEISHU="$(cat "$USER_APPS/bytedance-feishu.desktop")"
set +e
out_mod="$(run_installer --apply --only feishu 2>&1)"
rc_mod=$?
set -e
assert_eq "apply on manually edited feishu desktop returns non-zero" "1" "$rc_mod"
assert_contains "apply reports SKIP-MODIFIED on manual edit" "SKIP-MODIFIED:" "$out_mod"
assert_eq "manual edit content is preserved" "$MANUAL_FEISHU" "$(cat "$USER_APPS/bytedance-feishu.desktop")"

set +e
out_rb_mod="$(run_installer --rollback --only feishu 2>&1)"
rc_rb_mod=$?
set -e
assert_eq "rollback on manually edited feishu desktop returns non-zero" "1" "$rc_rb_mod"
assert_contains "rollback reports SKIP-MODIFIED on manual edit" "SKIP-MODIFIED:" "$out_rb_mod"
assert_eq "rollback preserves manually edited feishu desktop" "$MANUAL_FEISHU" "$(cat "$USER_APPS/bytedance-feishu.desktop")"
assert_file_exists "B13-1 rollback conflict preserves feishu-wayland wrapper" "$LOCAL_BIN/feishu-wayland"
assert_file_exists "B13-1 rollback conflict preserves shared piano-wayland-ime wrapper" "$LOCAL_BIN/piano-wayland-ime"
python3 - "$STATE_DIR/state.json" <<'PY'
import json, sys
st = json.loads(open(sys.argv[1], encoding="utf-8").read())
assert "feishu" in st["targets"], "feishu target state must remain on rollback conflict"
assert "feishu" in st["wrappers"]["feishu-wayland"]["owners"], "feishu must remain owner of feishu-wayland"
assert "feishu" in st["wrappers"]["piano-wayland-ime"]["owners"], "feishu must remain owner of piano-wayland-ime"
PY
pass "B13-1 rollback conflict preserves feishu target state and wrapper ownership"

# Restore feishu desktop back to managed content so subsequent clean rollback can be verified
sed -i '/^# Manual user tweak$/d' "$USER_APPS/bytedance-feishu.desktop"
python3 - "$USER_APPS/bytedance-feishu.desktop" <<'PY'
from pathlib import Path
import sys
p = Path(sys.argv[1])
data = p.read_text(encoding="utf-8")
if data.endswith("\n\n"):
    p.write_text(data[:-1], encoding="utf-8")
PY

# 2.5 Kodex PWA regeneration (Chrome resets Exec back to /opt/google/chrome/google-chrome) is idempotently re-applied
printf '%s\n' "$ORIG_KODEX_DESKTOP" >"$KODEX_DESKTOP"
out_regen="$(run_installer --apply --only kodex)"
assert_contains "regenerated Kodex PWA is re-applied cleanly" "APPLIED: $KODEX_DESKTOP" "$out_regen"
assert_contains "regenerated Kodex Exec points to wrapper" "Exec=$LOCAL_BIN/google-chrome --user-data-dir=" "$(cat "$KODEX_DESKTOP")"

# 2.6 Kodex mismatch guard: wrong Exec program or wrong app-id is rejected without overwriting
MISMATCH_HOME="$TMP_ROOT/mismatch-home"
mkdir -p "$MISMATCH_HOME/.local/share/applications"
cat >"$MISMATCH_HOME/.local/share/applications/chrome-epibkhlfabllkckhjfoemmefbbooghfk-Default.desktop" <<'EOF'
[Desktop Entry]
Name=Kodex
Exec=/usr/bin/custom-browser --app-id=epibkhlfabllkckhjfoemmefbbooghfk
StartupWMClass=chrome-epibkhlfabllkckhjfoemmefbbooghfk-Default
EOF
ORIG_MISMATCH="$(cat "$MISMATCH_HOME/.local/share/applications/chrome-epibkhlfabllkckhjfoemmefbbooghfk-Default.desktop")"
set +e
out_mm="$(
  env -i HOME="$MISMATCH_HOME" PATH="$PATH" \
    XDG_DATA_HOME="$MISMATCH_HOME/.local/share" \
    XDG_STATE_HOME="$MISMATCH_HOME/.local/state" \
    PIANO_IME_SYS_APPS_DIR="$SYS_APPS" \
    "$BIN_DIR/install-piano-ime" --apply --only kodex 2>&1
)"
rc_mm=$?
set -e
assert_eq "Kodex mismatched Exec returns non-zero" "1" "$rc_mm"
assert_contains "Kodex mismatch reports SKIP-MISMATCH" "SKIP-MISMATCH:" "$out_mm"
assert_eq "Kodex mismatch does not overwrite file" "$ORIG_MISMATCH" "$(cat "$MISMATCH_HOME/.local/share/applications/chrome-epibkhlfabllkckhjfoemmefbbooghfk-Default.desktop")"

# 2.7 Opt-in Telegram Flatpak override + idempotency + precise 3-key rollback (preserving other keys & never --reset)
out_tg_dry="$(run_installer --dry-run --only telegram)"
assert_contains "telegram dry-run prints flatpak override command" "QT_IM_MODULES=wayland;ibus" "$out_tg_dry"
assert_file_absent "telegram dry-run does not execute flatpak" "$FP_LOG"

out_tg_apply="$(run_installer --apply --only telegram)"
assert_contains "telegram opt-in apply succeeds" "APPLIED: flatpak user override for org.telegram.desktop" "$out_tg_apply"
TG_AFTER="$(cat "$FP_OVERRIDES/org.telegram.desktop")"
assert_contains "telegram sets QT_QPA_PLATFORM=wayland" "QT_QPA_PLATFORM=wayland" "$TG_AFTER"
assert_contains "telegram sets QT_IM_MODULES=wayland;ibus" "QT_IM_MODULES=wayland;ibus" "$TG_AFTER"
assert_contains "telegram unsets QT_IM_MODULE while keeping KEEP_UNSET" "unset-environment=KEEP_UNSET;QT_IM_MODULE;" "$TG_AFTER"
assert_contains "telegram preserves unrelated KEEP_ENV" "KEEP_ENV=preserve-me" "$TG_AFTER"
assert_contains "telegram preserves unrelated Session Bus Policy" "org.example.Keep=talk" "$TG_AFTER"

# Repeated telegram apply is idempotent
out_tg_apply2="$(run_installer --apply --only telegram)"
assert_contains "second telegram apply is UNCHANGED" "UNCHANGED: flatpak user override for org.telegram.desktop" "$out_tg_apply2"

# Simulate user adding an unrelated override AFTER install; rollback must keep it and restore only the 3 keys
printf 'USER_ADDED_AFTER=yes\n' >>"$FP_OVERRIDES/org.telegram.desktop"

out_tg_rb="$(run_installer --rollback --only telegram)"
assert_contains "telegram rollback succeeds" "RESTORED: flatpak user override for org.telegram.desktop" "$out_tg_rb"
TG_RESTORED="$(cat "$FP_OVERRIDES/org.telegram.desktop")"
assert_contains "telegram rollback restores QT_QPA_PLATFORM=xcb" "QT_QPA_PLATFORM=xcb" "$TG_RESTORED"
assert_contains "telegram rollback restores QT_IM_MODULE=ibus" "QT_IM_MODULE=ibus" "$TG_RESTORED"
assert_not_contains "telegram rollback removes QT_IM_MODULES (previously absent)" "QT_IM_MODULES=" "$TG_RESTORED"
assert_contains "telegram rollback keeps KEEP_UNSET and removes QT_IM_MODULE from unset-environment" "unset-environment=KEEP_UNSET;" "$TG_RESTORED"
assert_not_contains "telegram rollback removes QT_IM_MODULE from unset-environment" "QT_IM_MODULE;" "$TG_RESTORED"
assert_contains "telegram rollback preserves KEEP_ENV" "KEEP_ENV=preserve-me" "$TG_RESTORED"
assert_contains "telegram rollback preserves USER_ADDED_AFTER" "USER_ADDED_AFTER=yes" "$TG_RESTORED"
assert_contains "telegram rollback preserves Session Bus Policy" "org.example.Keep=talk" "$TG_RESTORED"
assert_not_contains "flatpak --reset was never invoked" "--reset" "$(cat "$FP_LOG")"

# 2.8 Telegram opt-in when no prior override file existed -> rollback deletes the newly created override file
TG_FRESH_HOME="$TMP_ROOT/tg-fresh-home"
mkdir -p "$TG_FRESH_HOME"
out_tg_fresh="$(
  env -i HOME="$TG_FRESH_HOME" PATH="$PATH" \
    XDG_DATA_HOME="$TG_FRESH_HOME/.local/share" \
    XDG_STATE_HOME="$TG_FRESH_HOME/.local/state" \
    PIANO_IME_FLATPAK_BIN="$FAKE_BIN/fake-flatpak" \
    FAKE_FLATPAK_LOG="$FP_LOG" \
    "$BIN_DIR/install-piano-ime" --apply --only telegram
)"
assert_contains "fresh telegram apply succeeds" "APPLIED:" "$out_tg_fresh"
assert_file_exists "fresh telegram override file created" "$TG_FRESH_HOME/.local/share/flatpak/overrides/org.telegram.desktop"
out_tg_fresh_rb="$(
  env -i HOME="$TG_FRESH_HOME" PATH="$PATH" \
    XDG_DATA_HOME="$TG_FRESH_HOME/.local/share" \
    XDG_STATE_HOME="$TG_FRESH_HOME/.local/state" \
    PIANO_IME_FLATPAK_BIN="$FAKE_BIN/fake-flatpak" \
    FAKE_FLATPAK_LOG="$FP_LOG" \
    "$BIN_DIR/install-piano-ime" --rollback --only telegram
)"
assert_contains "fresh telegram rollback succeeds" "RESTORED:" "$out_tg_fresh_rb"
assert_file_absent "fresh telegram rollback removes newly created override file" "$TG_FRESH_HOME/.local/share/flatpak/overrides/org.telegram.desktop"

# 2.9 Full rollback of chrome, kodex, feishu: restores pre-existing files verbatim and deletes newly created files
out_rb="$(run_installer --rollback)"
assert_contains "rollback restores google-chrome.desktop" "RESTORED: $USER_APPS/google-chrome.desktop" "$out_rb"
assert_contains "rollback restores kodex desktop" "RESTORED: $KODEX_DESKTOP" "$out_rb"
assert_contains "rollback removes newly created feishu desktop" "REMOVED: $USER_APPS/bytedance-feishu.desktop" "$out_rb"
assert_eq "google-chrome.desktop restored verbatim" "$ORIG_CHROME_DESKTOP" "$(cat "$USER_APPS/google-chrome.desktop")"
assert_eq "kodex desktop restored verbatim" "$ORIG_KODEX_DESKTOP" "$(cat "$KODEX_DESKTOP")"
assert_file_absent "feishu desktop deleted on rollback" "$USER_APPS/bytedance-feishu.desktop"
assert_file_absent "wrapper piano-wayland-ime deleted on rollback" "$LOCAL_BIN/piano-wayland-ime"
assert_file_absent "wrapper google-chrome deleted on rollback" "$LOCAL_BIN/google-chrome"
assert_file_absent "wrapper feishu-wayland deleted on rollback" "$LOCAL_BIN/feishu-wayland"
assert_file_absent "state.json cleaned up after full rollback" "$STATE_DIR/state.json"

# 2.10 com.qq.QQ was NEVER touched and qq-flags.conf was NEVER created
assert_eq "com.qq.QQ override completely untouched" "$ORIG_QQ_OVERRIDE" "$(cat "$FP_OVERRIDES/com.qq.QQ")"
assert_file_absent "qq-flags.conf never created" "$QQ_DIR/qq-flags.conf"
assert_not_contains "flatpak log never mentions com.qq.QQ" "com.qq.QQ" "$(cat "$FP_LOG")"

# 2.11 Partial --only rollback keeps shared wrappers alive while another target still owns them
PARTIAL_HOME="$TMP_ROOT/partial-home"
mkdir -p "$PARTIAL_HOME/.local/share/applications"
cp "$SYS_APPS/google-chrome.desktop" "$PARTIAL_HOME/.local/share/applications/google-chrome.desktop"
out_p1="$(
  env -i HOME="$PARTIAL_HOME" PATH="$PATH" \
    XDG_DATA_HOME="$PARTIAL_HOME/.local/share" \
    XDG_STATE_HOME="$PARTIAL_HOME/.local/state" \
    PIANO_IME_SYS_APPS_DIR="$SYS_APPS" \
    "$BIN_DIR/install-piano-ime" --apply --only chrome,feishu
)"
assert_contains "partial apply installs chrome and feishu" "APPLIED: $PARTIAL_HOME/.local/share/applications/bytedance-feishu.desktop" "$out_p1"
out_p2="$(
  env -i HOME="$PARTIAL_HOME" PATH="$PATH" \
    XDG_DATA_HOME="$PARTIAL_HOME/.local/share" \
    XDG_STATE_HOME="$PARTIAL_HOME/.local/state" \
    PIANO_IME_SYS_APPS_DIR="$SYS_APPS" \
    "$BIN_DIR/install-piano-ime" --rollback --only feishu
)"
assert_contains "partial rollback removes feishu desktop" "REMOVED: $PARTIAL_HOME/.local/share/applications/bytedance-feishu.desktop" "$out_p2"
assert_file_absent "partial rollback removes feishu-wayland wrapper" "$PARTIAL_HOME/.local/bin/feishu-wayland"
assert_file_exists "partial rollback preserves shared piano-wayland-ime for chrome" "$PARTIAL_HOME/.local/bin/piano-wayland-ime"
assert_file_exists "partial rollback preserves google-chrome wrapper for chrome" "$PARTIAL_HOME/.local/bin/google-chrome"

# 2.12 Telegram rollback with real host flatpak (if available) in isolated HOME/XDG_DATA_HOME
if command -v flatpak >/dev/null 2>&1; then
  REAL_FP_HOME="$TMP_ROOT/real-fp-home"
  mkdir -p "$REAL_FP_HOME/.local/share/flatpak/overrides"
  cat >"$REAL_FP_HOME/.local/share/flatpak/overrides/org.telegram.desktop" <<'EOF'
[Session Bus Policy]
org.example.Real=talk

[Environment]
KEEP_REAL=1
QT_IM_MODULE=fcitx
EOF
  out_rfp_apply="$(
    env -i HOME="$REAL_FP_HOME" PATH="$PATH" \
      XDG_DATA_HOME="$REAL_FP_HOME/.local/share" \
      XDG_STATE_HOME="$REAL_FP_HOME/.local/state" \
      "$BIN_DIR/install-piano-ime" --apply --only telegram
  )"
  assert_contains "real flatpak telegram apply succeeds" "APPLIED: flatpak user override for org.telegram.desktop" "$out_rfp_apply"
  out_rfp_apply2="$(
    env -i HOME="$REAL_FP_HOME" PATH="$PATH" \
      XDG_DATA_HOME="$REAL_FP_HOME/.local/share" \
      XDG_STATE_HOME="$REAL_FP_HOME/.local/state" \
      "$BIN_DIR/install-piano-ime" --apply --only telegram
  )"
  assert_contains "real flatpak second telegram apply is UNCHANGED" "UNCHANGED: flatpak user override for org.telegram.desktop" "$out_rfp_apply2"
  out_rfp_rb="$(
    env -i HOME="$REAL_FP_HOME" PATH="$PATH" \
      XDG_DATA_HOME="$REAL_FP_HOME/.local/share" \
      XDG_STATE_HOME="$REAL_FP_HOME/.local/state" \
      "$BIN_DIR/install-piano-ime" --rollback --only telegram
  )"
  assert_contains "real flatpak telegram rollback succeeds" "RESTORED: flatpak user override for org.telegram.desktop" "$out_rfp_rb"
  REAL_TG_AFTER="$(cat "$REAL_FP_HOME/.local/share/flatpak/overrides/org.telegram.desktop")"
  assert_contains "real flatpak rollback restores QT_IM_MODULE=fcitx" "QT_IM_MODULE=fcitx" "$REAL_TG_AFTER"
  assert_not_contains "real flatpak rollback removes QT_QPA_PLATFORM" "QT_QPA_PLATFORM=" "$REAL_TG_AFTER"
  assert_not_contains "real flatpak rollback removes QT_IM_MODULES" "QT_IM_MODULES=" "$REAL_TG_AFTER"
  assert_not_contains "real flatpak rollback clears unset-environment" "unset-environment=" "$REAL_TG_AFTER"
  assert_contains "real flatpak rollback keeps KEEP_REAL=1" "KEEP_REAL=1" "$REAL_TG_AFTER"
  assert_contains "real flatpak rollback keeps Session Bus Policy" "org.example.Real=talk" "$REAL_TG_AFTER"
fi

# ---------------------------------------------------------------------------
# 2.13 B13 Root Cause 1: multi-target rollback with desktop SKIP-MODIFIED conflict
#      must NOT delete wrappers referenced by the kept desktop entry or clear its state.
# ---------------------------------------------------------------------------
B13_CONFLICT_HOME="$TMP_ROOT/b13-conflict-home"
mkdir -p "$B13_CONFLICT_HOME/.local/share/applications"
cp "$SYS_APPS/google-chrome.desktop" "$B13_CONFLICT_HOME/.local/share/applications/google-chrome.desktop"
B13_ORIG_CHROME="$(cat "$B13_CONFLICT_HOME/.local/share/applications/google-chrome.desktop")"

run_b13_conflict() {
  env -i HOME="$B13_CONFLICT_HOME" PATH="$PATH" \
    XDG_DATA_HOME="$B13_CONFLICT_HOME/.local/share" \
    XDG_STATE_HOME="$B13_CONFLICT_HOME/.local/state" \
    PIANO_IME_SYS_APPS_DIR="$SYS_APPS" \
    "$BIN_DIR/install-piano-ime" "$@"
}

out_c_apply="$(run_b13_conflict --apply --only chrome,feishu)"
assert_contains "B13-1 multi apply installs chrome" "APPLIED: $B13_CONFLICT_HOME/.local/share/applications/google-chrome.desktop" "$out_c_apply"
assert_contains "B13-1 multi apply installs feishu" "APPLIED: $B13_CONFLICT_HOME/.local/share/applications/bytedance-feishu.desktop" "$out_c_apply"

# User edits feishu desktop after install; rollback all targets
printf '# Keep my feishu tweak\n' >>"$B13_CONFLICT_HOME/.local/share/applications/bytedance-feishu.desktop"
B13_FEISHU_EDITED="$(cat "$B13_CONFLICT_HOME/.local/share/applications/bytedance-feishu.desktop")"

set +e
out_c_rb="$(run_b13_conflict --rollback 2>&1)"
rc_c_rb=$?
set -e
assert_eq "B13-1 full rollback with feishu conflict returns non-zero" "1" "$rc_c_rb"
assert_contains "B13-1 full rollback reports SKIP-MODIFIED for feishu" "SKIP-MODIFIED:" "$out_c_rb"
assert_eq "B13-1 chrome desktop restored cleanly despite feishu conflict" "$B13_ORIG_CHROME" "$(cat "$B13_CONFLICT_HOME/.local/share/applications/google-chrome.desktop")"
assert_file_absent "B13-1 chrome-only wrapper removed once chrome rolled back" "$B13_CONFLICT_HOME/.local/bin/google-chrome"
assert_eq "B13-1 edited feishu desktop kept intact" "$B13_FEISHU_EDITED" "$(cat "$B13_CONFLICT_HOME/.local/share/applications/bytedance-feishu.desktop")"
assert_file_exists "B13-1 feishu-wayland wrapper NOT deleted on conflict (no dangling Exec=)" "$B13_CONFLICT_HOME/.local/bin/feishu-wayland"
assert_file_exists "B13-1 shared piano-wayland-ime wrapper NOT deleted while feishu conflict keeps dependency" "$B13_CONFLICT_HOME/.local/bin/piano-wayland-ime"
python3 - "$B13_CONFLICT_HOME/.local/state/piano-ime/state.json" <<'PY'
import json, sys
st = json.loads(open(sys.argv[1], encoding="utf-8").read())
assert "chrome" not in st["targets"]
assert "feishu" in st["targets"]
assert "google-chrome" not in st["wrappers"]
assert st["wrappers"]["feishu-wayland"]["owners"] == ["feishu"]
assert st["wrappers"]["piano-wayland-ime"]["owners"] == ["feishu"]
PY
pass "B13-1 full rollback keeps exact feishu state and wrapper dependencies"

# Once user reverts the manual edit, rollback --only feishu cleans up desktop, both wrappers, and state.json
sed -i '/^# Keep my feishu tweak$/d' "$B13_CONFLICT_HOME/.local/share/applications/bytedance-feishu.desktop"
out_c_rb2="$(run_b13_conflict --rollback --only feishu)"
assert_contains "B13-1 follow-up rollback removes feishu desktop" "REMOVED: $B13_CONFLICT_HOME/.local/share/applications/bytedance-feishu.desktop" "$out_c_rb2"
assert_file_absent "B13-1 follow-up rollback removes feishu-wayland" "$B13_CONFLICT_HOME/.local/bin/feishu-wayland"
assert_file_absent "B13-1 follow-up rollback removes piano-wayland-ime" "$B13_CONFLICT_HOME/.local/bin/piano-wayland-ime"
assert_file_absent "B13-1 follow-up rollback cleans up state.json" "$B13_CONFLICT_HOME/.local/state/piano-ime/state.json"

# ---------------------------------------------------------------------------
# 2.14 B13 Root Cause 2: Kodex PWA regeneration refreshes recovery baseline
#      so rollback restores the regenerated PWA fields, NEVER stale v1 backup.
# ---------------------------------------------------------------------------
B13_KODEX_HOME="$TMP_ROOT/b13-kodex-home"
B13_KODEX_APPS="$B13_KODEX_HOME/.local/share/applications"
B13_KODEX_FILE="$B13_KODEX_APPS/chrome-epibkhlfabllkckhjfoemmefbbooghfk-Default.desktop"
mkdir -p "$B13_KODEX_APPS"

cat >"$B13_KODEX_FILE" <<EOF
[Desktop Entry]
Version=1.0
Terminal=false
Type=Application
Name=Kodex v1
Exec=/opt/google/chrome/google-chrome --user-data-dir=$B13_KODEX_HOME/.config/google-chrome --profile-directory=Default --app-id=epibkhlfabllkckhjfoemmefbbooghfk
Icon=$B13_KODEX_HOME/.local/share/icons/kodex-v1.png
StartupWMClass=chrome-epibkhlfabllkckhjfoemmefbbooghfk-Default
EOF

run_b13_kodex() {
  env -i HOME="$B13_KODEX_HOME" PATH="$PATH" \
    XDG_DATA_HOME="$B13_KODEX_HOME/.local/share" \
    XDG_STATE_HOME="$B13_KODEX_HOME/.local/state" \
    PIANO_IME_SYS_APPS_DIR="$SYS_APPS" \
    "$BIN_DIR/install-piano-ime" "$@"
}

out_k1="$(run_b13_kodex --apply --only kodex)"
assert_contains "B13-2 initial kodex apply succeeds" "APPLIED: $B13_KODEX_FILE" "$out_k1"

# Simulate Chrome regenerating Kodex PWA with updated metadata + extra flag
cat >"$B13_KODEX_FILE" <<EOF
[Desktop Entry]
Version=1.0
Terminal=false
Type=Application
Name=Kodex v2
Comment=Regenerated by Chrome
Exec=/opt/google/chrome/google-chrome --user-data-dir=$B13_KODEX_HOME/.config/google-chrome --profile-directory=Default --app-id=epibkhlfabllkckhjfoemmefbbooghfk --new-pwa-flag=1
Icon=$B13_KODEX_HOME/.local/share/icons/kodex-v2.png
X-Chrome-PWA-Rev=2
StartupWMClass=chrome-epibkhlfabllkckhjfoemmefbbooghfk-Default
EOF
KODEX_V2_REGEN="$(cat "$B13_KODEX_FILE")"

out_k_dry="$(run_b13_kodex --dry-run --only kodex)"
assert_contains "B13-2 dry-run recognizes regenerated PWA" "(regenerated PWA entry)" "$out_k_dry"
assert_eq "B13-2 dry-run leaves regenerated PWA untouched" "$KODEX_V2_REGEN" "$(cat "$B13_KODEX_FILE")"

out_k2="$(run_b13_kodex --apply --only kodex)"
assert_contains "B13-2 re-apply on regenerated PWA succeeds" "APPLIED: $B13_KODEX_FILE" "$out_k2"
assert_contains "B13-2 re-applied PWA points to wrapper and keeps new flag" \
  "Exec=$B13_KODEX_HOME/.local/bin/google-chrome --user-data-dir=$B13_KODEX_HOME/.config/google-chrome --profile-directory=Default --app-id=epibkhlfabllkckhjfoemmefbbooghfk --new-pwa-flag=1" \
  "$(cat "$B13_KODEX_FILE")"
assert_contains "B13-2 re-applied PWA keeps regenerated Name=Kodex v2" "Name=Kodex v2" "$(cat "$B13_KODEX_FILE")"
assert_contains "B13-2 re-applied PWA keeps regenerated X-Chrome-PWA-Rev=2" "X-Chrome-PWA-Rev=2" "$(cat "$B13_KODEX_FILE")"

out_k_rb="$(run_b13_kodex --rollback --only kodex)"
assert_contains "B13-2 rollback restores regenerated PWA" "RESTORED: $B13_KODEX_FILE" "$out_k_rb"
KODEX_AFTER_RB="$(cat "$B13_KODEX_FILE")"
assert_eq "B13-2 rollback restores regenerated v2 verbatim (never stale v1)" "$KODEX_V2_REGEN" "$KODEX_AFTER_RB"
assert_not_contains "B13-2 rollback does not revert to stale Name=Kodex v1" "Name=Kodex v1" "$KODEX_AFTER_RB"
assert_not_contains "B13-2 rollback does not revert to stale kodex-v1.png" "kodex-v1.png" "$KODEX_AFTER_RB"
assert_file_absent "B13-2 rollback cleans up state.json" "$B13_KODEX_HOME/.local/state/piano-ime/state.json"

# ---------------------------------------------------------------------------
# 2.15 B13 Root Cause 3: Per-target pre-write recovery credential persistence
#      (backup + pending/manifest state atomic 0600) survives mid-run failures.
# ---------------------------------------------------------------------------
# 2.15a Mid-run exception on target #2 (feishu) after target #1 (chrome) modified files
B13_MIDFAIL_HOME="$TMP_ROOT/b13-midfail-home"
B13_MIDFAIL_APPS="$B13_MIDFAIL_HOME/.local/share/applications"
B13_MIDFAIL_STATE="$B13_MIDFAIL_HOME/.local/state/piano-ime"
mkdir -p "$B13_MIDFAIL_APPS"
cp "$SYS_APPS/google-chrome.desktop" "$B13_MIDFAIL_APPS/google-chrome.desktop"
B13_MID_ORIG_CHROME="$(cat "$B13_MIDFAIL_APPS/google-chrome.desktop")"
# Sabotage feishu target with a directory so handle_feishu raises IsADirectoryError mid-run
mkdir -p "$B13_MIDFAIL_APPS/bytedance-feishu.desktop"

run_b13_midfail() {
  env -i HOME="$B13_MIDFAIL_HOME" PATH="$PATH" \
    XDG_DATA_HOME="$B13_MIDFAIL_HOME/.local/share" \
    XDG_STATE_HOME="$B13_MIDFAIL_HOME/.local/state" \
    PIANO_IME_SYS_APPS_DIR="$SYS_APPS" \
    "$BIN_DIR/install-piano-ime" "$@"
}

set +e
out_mid="$(run_b13_midfail --apply --only chrome,feishu 2>&1)"
rc_mid=$?
set -e
if ((rc_mid != 0)); then
  pass "B13-3a mid-run exception on second target exits non-zero ($rc_mid)"
else
  fail "B13-3a mid-run exception on second target exits non-zero" "expected non-zero, got 0"
fi
assert_file_exists "B13-3a state.json persisted before mid-run failure" "$B13_MIDFAIL_STATE/state.json"
assert_eq "B13-3a state dir mode is 700" "700" "$(stat -c '%a' "$B13_MIDFAIL_STATE")"
assert_eq "B13-3a state.json mode is 600" "600" "$(stat -c '%a' "$B13_MIDFAIL_STATE/state.json")"
assert_eq "B13-3a backup file mode is 600" "600" "$(stat -c '%a' "$B13_MIDFAIL_STATE/backups/desktop-google-chrome.desktop")"
assert_contains "B13-3a chrome desktop was updated before target #2 failed" "Exec=$B13_MIDFAIL_HOME/.local/bin/google-chrome %U" "$(cat "$B13_MIDFAIL_APPS/google-chrome.desktop")"

rmdir "$B13_MIDFAIL_APPS/bytedance-feishu.desktop"
out_mid_rb="$(run_b13_midfail --rollback)"
assert_contains "B13-3a rollback restores chrome desktop after mid-run crash" "RESTORED: $B13_MIDFAIL_APPS/google-chrome.desktop" "$out_mid_rb"
assert_eq "B13-3a chrome desktop restored verbatim" "$B13_MID_ORIG_CHROME" "$(cat "$B13_MIDFAIL_APPS/google-chrome.desktop")"
assert_file_absent "B13-3a wrapper google-chrome removed on rollback" "$B13_MIDFAIL_HOME/.local/bin/google-chrome"
assert_file_absent "B13-3a wrapper piano-wayland-ime removed on rollback" "$B13_MIDFAIL_HOME/.local/bin/piano-wayland-ime"
assert_file_absent "B13-3a state.json cleaned up after recovery rollback" "$B13_MIDFAIL_STATE/state.json"

# 2.15b Pre-write persistence check: read-only USER_APPS causes atomic_write_bytes to fail AFTER
#       backup + pending state.json (0600) were already persisted, and both pre-write and post-write
#       pending states recover cleanly on --rollback.
if [[ "$(id -u)" -ne 0 ]]; then
  B13_PRE_HOME="$TMP_ROOT/b13-prewrite-home"
  B13_PRE_APPS="$B13_PRE_HOME/.local/share/applications"
  B13_PRE_STATE="$B13_PRE_HOME/.local/state/piano-ime"
  mkdir -p "$B13_PRE_APPS"
  cp "$SYS_APPS/google-chrome.desktop" "$B13_PRE_APPS/google-chrome.desktop"
  B13_PRE_ORIG="$(cat "$B13_PRE_APPS/google-chrome.desktop")"

  run_b13_pre() {
    env -i HOME="$B13_PRE_HOME" PATH="$PATH" \
      XDG_DATA_HOME="$B13_PRE_HOME/.local/share" \
      XDG_STATE_HOME="$B13_PRE_HOME/.local/state" \
      PIANO_IME_SYS_APPS_DIR="$SYS_APPS" \
      "$BIN_DIR/install-piano-ime" "$@"
  }

  chmod 555 "$B13_PRE_APPS"
  set +e
  out_pre="$(run_b13_pre --apply --only chrome 2>&1)"
  rc_pre=$?
  set -e
  chmod 755 "$B13_PRE_APPS"

  if ((rc_pre != 0)); then
    pass "B13-3b read-only target dir fails write non-zero ($rc_pre)"
  else
    fail "B13-3b read-only target dir fails write non-zero" "expected non-zero, got 0"
  fi
  assert_eq "B13-3b desktop file remained original when write failed" "$B13_PRE_ORIG" "$(cat "$B13_PRE_APPS/google-chrome.desktop")"
  assert_file_exists "B13-3b state.json persisted BEFORE attempting target file write" "$B13_PRE_STATE/state.json"
  assert_eq "B13-3b pre-write state.json mode is 600" "600" "$(stat -c '%a' "$B13_PRE_STATE/state.json")"
  assert_file_exists "B13-3b backup persisted BEFORE attempting target file write" "$B13_PRE_STATE/backups/desktop-google-chrome.desktop"
  python3 - "$B13_PRE_STATE/state.json" <<'PY'
import json, sys
st = json.loads(open(sys.argv[1], encoding="utf-8").read())
rec = st["targets"]["chrome"]
assert rec["status"] == "pending", f"expected pending status, got {rec}"
assert rec.get("pending_sha256"), "expected pending_sha256 recorded before write"
assert rec.get("backup_file") == "backups/desktop-google-chrome.desktop"
PY
  pass "B13-3b pre-write state records pending status, pending_sha256, and backup"

  # Simulate post-write / pre-confirm crash (desktop already written with pending content while state stays pending)
  python3 - "$B13_PRE_HOME" "$B13_PRE_APPS/google-chrome.desktop" "$B13_PRE_STATE/state.json" <<'PY'
import hashlib, json, sys
from pathlib import Path
home, desktop_p, state_p = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
st = json.loads(state_p.read_text(encoding="utf-8"))
text = desktop_p.read_text(encoding="utf-8")
wrapper = str(home / ".local/bin/google-chrome")
new_text = text.replace("/usr/bin/google-chrome-stable", wrapper)
assert hashlib.sha256(new_text.encode("utf-8")).hexdigest() == st["targets"]["chrome"]["pending_sha256"]
desktop_p.write_text(new_text, encoding="utf-8")
PY
  out_pre_rb="$(run_b13_pre --rollback --only chrome)"
  assert_contains "B13-3b rollback recovers post-write pending target" "RESTORED: $B13_PRE_APPS/google-chrome.desktop" "$out_pre_rb"
  assert_eq "B13-3b rollback restores original desktop verbatim from pre-write backup" "$B13_PRE_ORIG" "$(cat "$B13_PRE_APPS/google-chrome.desktop")"
  assert_file_absent "B13-3b rollback removes wrappers and cleans up state.json" "$B13_PRE_STATE/state.json"
fi

# ---------------------------------------------------------------------------
# 2.16 R5: Atomic symlink replacement & atomic symlink restoration (zero empty-path gap)
# ---------------------------------------------------------------------------
R5_HOME="$TMP_ROOT/r5-symlink-home"
R5_APPS="$R5_HOME/.local/share/applications"
R5_BIN="$R5_HOME/.local/bin"
R5_STATE="$R5_HOME/.local/state/piano-ime"
R5_ORIG_DIR="$TMP_ROOT/r5-orig-targets"
mkdir -p "$R5_APPS" "$R5_BIN" "$R5_ORIG_DIR"

cp "$SYS_APPS/google-chrome.desktop" "$R5_ORIG_DIR/custom-chrome.desktop"
printf '# Original symlink target comment\n' >>"$R5_ORIG_DIR/custom-chrome.desktop"
R5_ORIG_DESKTOP_BODY="$(cat "$R5_ORIG_DIR/custom-chrome.desktop")"
cat >"$R5_ORIG_DIR/custom-chrome-wrapper" <<'EOF'
#!/usr/bin/env bash
echo "ORIGINAL_CUSTOM_WRAPPER"
EOF
chmod +x "$R5_ORIG_DIR/custom-chrome-wrapper"
R5_ORIG_WRAPPER_BODY="$(cat "$R5_ORIG_DIR/custom-chrome-wrapper")"

ln -s "$R5_ORIG_DIR/custom-chrome.desktop" "$R5_APPS/google-chrome.desktop"
ln -s "$R5_ORIG_DIR/custom-chrome-wrapper" "$R5_BIN/google-chrome"

run_r5() {
  env -i HOME="$R5_HOME" PATH="$PATH" \
    XDG_DATA_HOME="$R5_HOME/.local/share" \
    XDG_STATE_HOME="$R5_HOME/.local/state" \
    PIANO_IME_SYS_APPS_DIR="$SYS_APPS" \
    "$BIN_DIR/install-piano-ime" "$@"
}

if [[ "$(id -u)" -ne 0 ]]; then
  # 2.16a Simulate failure before atomic replace on desktop symlink (read-only apps dir):
  #       original symlink MUST remain intact (no pre-write unlink gap) and rollback must not misclassify as SKIP-MODIFIED.
  chmod 555 "$R5_APPS"
  set +e
  out_r5_fail_d="$(run_r5 --apply --only chrome 2>&1)"
  rc_r5_fail_d=$?
  set -e
  chmod 755 "$R5_APPS"
  if ((rc_r5_fail_d != 0)); then
    pass "R5a failed apply on read-only apps dir exits non-zero ($rc_r5_fail_d)"
  else
    fail "R5a failed apply on read-only apps dir exits non-zero" "expected non-zero, got 0"
  fi
  if [[ -L "$R5_APPS/google-chrome.desktop" ]]; then
    pass "R5a desktop symlink still exists after failed replace (no unlink gap)"
  else
    fail "R5a desktop symlink still exists after failed replace" "symlink missing or replaced"
  fi
  assert_eq "R5a desktop symlink still points to original target" "$R5_ORIG_DIR/custom-chrome.desktop" "$(readlink "$R5_APPS/google-chrome.desktop")"
  assert_eq "R5a original desktop target file untouched" "$R5_ORIG_DESKTOP_BODY" "$(cat "$R5_ORIG_DIR/custom-chrome.desktop")"
  out_r5_fail_rb="$(run_r5 --rollback --only chrome)"
  assert_contains "R5a rollback after failed symlink apply succeeds without SKIP-MODIFIED" "RESTORED-SYMLINK: $R5_APPS/google-chrome.desktop" "$out_r5_fail_rb"
  assert_file_absent "R5a state.json cleaned up after failed-apply rollback" "$R5_STATE/state.json"
  assert_eq "R5a wrapper symlink restored after failed-apply rollback" "$R5_ORIG_DIR/custom-chrome-wrapper" "$(readlink "$R5_BIN/google-chrome")"

  # 2.16b Simulate failure before atomic replace on wrapper symlink (read-only bin dir):
  chmod 555 "$R5_BIN"
  set +e
  out_r5_fail_w="$(run_r5 --apply --only chrome 2>&1)"
  rc_r5_fail_w=$?
  set -e
  chmod 755 "$R5_BIN"
  if ((rc_r5_fail_w != 0)); then
    pass "R5b failed apply on read-only bin dir exits non-zero ($rc_r5_fail_w)"
  else
    fail "R5b failed apply on read-only bin dir exits non-zero" "expected non-zero, got 0"
  fi
  if [[ -L "$R5_BIN/google-chrome" ]]; then
    pass "R5b wrapper symlink still exists after failed replace (no unlink gap)"
  else
    fail "R5b wrapper symlink still exists after failed replace" "symlink missing or replaced"
  fi
  assert_eq "R5b wrapper symlink still points to original target" "$R5_ORIG_DIR/custom-chrome-wrapper" "$(readlink "$R5_BIN/google-chrome")"
  assert_eq "R5b original wrapper target file untouched" "$R5_ORIG_WRAPPER_BODY" "$(cat "$R5_ORIG_DIR/custom-chrome-wrapper")"
  out_r5_fail_wrb="$(run_r5 --rollback --only chrome)"
  assert_not_contains "R5b rollback after failed wrapper apply has no SKIP-MODIFIED" "SKIP-MODIFIED:" "$out_r5_fail_wrb"
  assert_file_absent "R5b state.json cleaned up after failed-wrapper rollback" "$R5_STATE/state.json"
fi

# 2.16c Successful atomic replace of symlink targets does NOT follow symlinks and writes regular managed files
out_r5_apply="$(run_r5 --apply --only chrome)"
assert_contains "R5c apply replaces desktop symlink cleanly" "APPLIED: $R5_APPS/google-chrome.desktop" "$out_r5_apply"
assert_contains "R5c apply replaces wrapper symlink cleanly" "APPLIED: $R5_BIN/google-chrome" "$out_r5_apply"
if [[ ! -L "$R5_APPS/google-chrome.desktop" && -f "$R5_APPS/google-chrome.desktop" ]]; then
  pass "R5c desktop path is now a regular managed file (not a symlink)"
else
  fail "R5c desktop path is now a regular managed file" "unexpected file type"
fi
if [[ ! -L "$R5_BIN/google-chrome" && -f "$R5_BIN/google-chrome" ]]; then
  pass "R5c wrapper path is now a regular managed file (not a symlink)"
else
  fail "R5c wrapper path is now a regular managed file" "unexpected file type"
fi
assert_eq "R5c original desktop symlink target file was NOT overwritten" "$R5_ORIG_DESKTOP_BODY" "$(cat "$R5_ORIG_DIR/custom-chrome.desktop")"
assert_eq "R5c original wrapper symlink target file was NOT overwritten" "$R5_ORIG_WRAPPER_BODY" "$(cat "$R5_ORIG_DIR/custom-chrome-wrapper")"
assert_contains "R5c managed desktop Exec points to wrapper" "Exec=$R5_BIN/google-chrome %U" "$(cat "$R5_APPS/google-chrome.desktop")"

if [[ "$(id -u)" -ne 0 ]]; then
  # 2.16d Simulate atomic symlink rollback failure on read-only apps dir:
  #       existing managed file MUST NOT be unlinked before temp symlink creation succeeds!
  R5_APPLIED_DESKTOP_BODY="$(cat "$R5_APPS/google-chrome.desktop")"
  chmod 555 "$R5_APPS"
  set +e
  out_r5_rbfail="$(run_r5 --rollback --only chrome 2>&1)"
  rc_r5_rbfail=$?
  set -e
  chmod 755 "$R5_APPS"
  if ((rc_r5_rbfail != 0)); then
    pass "R5d rollback fails non-zero on read-only apps dir ($rc_r5_rbfail)"
  else
    fail "R5d rollback fails non-zero on read-only apps dir" "expected non-zero, got 0"
  fi
  assert_file_exists "R5d failed symlink rollback leaves managed desktop intact (no unlink gap)" "$R5_APPS/google-chrome.desktop"
  assert_eq "R5d failed symlink rollback preserves desktop content" "$R5_APPLIED_DESKTOP_BODY" "$(cat "$R5_APPS/google-chrome.desktop")"
fi

# 2.16e Clean rollback atomically restores both symlinks and cleans up state.json
out_r5_rb="$(run_r5 --rollback --only chrome)"
assert_contains "R5e rollback restores desktop symlink" "RESTORED-SYMLINK: $R5_APPS/google-chrome.desktop -> $R5_ORIG_DIR/custom-chrome.desktop" "$out_r5_rb"
assert_contains "R5e rollback restores wrapper symlink" "RESTORED-SYMLINK: $R5_BIN/google-chrome -> $R5_ORIG_DIR/custom-chrome-wrapper" "$out_r5_rb"
if [[ -L "$R5_APPS/google-chrome.desktop" ]]; then
  pass "R5e desktop path restored as symlink"
else
  fail "R5e desktop path restored as symlink" "expected symlink"
fi
if [[ -L "$R5_BIN/google-chrome" ]]; then
  pass "R5e wrapper path restored as symlink"
else
  fail "R5e wrapper path restored as symlink" "expected symlink"
fi
assert_eq "R5e restored desktop symlink points to original target" "$R5_ORIG_DIR/custom-chrome.desktop" "$(readlink "$R5_APPS/google-chrome.desktop")"
assert_eq "R5e restored wrapper symlink points to original target" "$R5_ORIG_DIR/custom-chrome-wrapper" "$(readlink "$R5_BIN/google-chrome")"
assert_eq "R5e original desktop target content verbatim" "$R5_ORIG_DESKTOP_BODY" "$(cat "$R5_ORIG_DIR/custom-chrome.desktop")"
assert_eq "R5e original wrapper target content verbatim" "$R5_ORIG_WRAPPER_BODY" "$(cat "$R5_ORIG_DIR/custom-chrome-wrapper")"
assert_file_absent "R5e state.json cleaned up after symlink rollback" "$R5_STATE/state.json"

printf '\nSummary: %d passed, %d failed\n' "$PASS_COUNT" "$FAIL_COUNT"
if ((FAIL_COUNT > 0)); then
  exit 1
fi
