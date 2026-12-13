#!/bin/sh
# Stub-run test for deploy/bambuddy-kiosk-action's display verbs.
#
# Exercises display-off/display-on with fake id/getent/runuser/sudo/wlopm on a
# temporary PATH and a fake runtime dir, verifying:
#   - the exact env+wlopm command run through each switch-user resolution path
#     (runuser on PATH, /usr/sbin/runuser, and the sudo -u fallback)
#   - the exit 69 paths (no Wayland socket, missing wlopm)
#
# Nothing touches the real system. The fake runtime dir is bound over
# /run/user/1000 inside a user+mount namespace (unshare -Urm) so the test is
# deterministic even when a real Wayland session is present; if unshare is not
# available the namespace checks are skipped. Run from the repo root; exits
# non-zero if any check fails.
set -eu

here="$(cd "$(dirname "$0")" && pwd)"
script="${here}/../deploy/bambuddy-kiosk-action"
if [ ! -f "$script" ]; then
  echo "FAIL: $script not found" >&2
  exit 1
fi

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

bash -c 'true' 2>/dev/null # no-op; keeps sh builders honest

# --- fake tools ----------------------------------------------------------- #
fake="$tmp/fake"              # id/getent/sudo/wlopm (no runuser)
fake_run="$tmp/fake-runuser"  # adds a runuser for the command -v path
fake_sbin="$tmp/fake-sbin"    # executable runuser to bind over /usr/sbin
noexec="$tmp/noexec"          # non-executable marker to blank /usr/sbin/runuser
fake_nw="$tmp/fake-nw"        # id/getent only (no wlopm) for the missing-wlopm path
mkdir -p "$fake" "$fake_run" "$fake_sbin" "$fake_nw"

cat > "$fake/id" <<'EOF'
#!/bin/sh
if [ "${1-}" = "-u" ]; then
  case "${2-}" in
    pi) echo 1000 ;;
    *) echo 0 ;;
  esac
else
  echo 1000
fi
EOF

cat > "$fake/getent" <<'EOF'
#!/bin/sh
if [ "${1-}" = "passwd" ]; then
  case "${2-}" in
    pi) echo "pi:x:1000:1000:Pi:/home/pi:/bin/bash" ;;
    *) : ;;
  esac
fi
exit 0
EOF

cat > "$fake/sudo" <<'EOF'
#!/bin/sh
printf 'sudo>'
for a in "$@"; do printf ' %s' "$a"; done
printf '\n'
EOF

cat > "$fake/wlopm" <<'EOF'
#!/bin/sh
printf 'wlopm>'
for a in "$@"; do printf ' %s' "$a"; done
printf '\n'
EOF

cat > "$fake_run/runuser" <<'EOF'
#!/bin/sh
printf 'runuser>'
for a in "$@"; do printf ' %s' "$a"; done
printf '\n'
EOF

cat > "$fake_sbin/runuser" <<'EOF'
#!/bin/sh
printf 'sbin-runuser>'
for a in "$@"; do printf ' %s' "$a"; done
printf '\n'
EOF

printf '#!/bin/sh\nexit 0\n' > "$noexec"
cp "$fake/id" "$fake_nw/id"
cp "$fake/getent" "$fake_nw/getent"

chmod 755 "$fake"/* "$fake_run"/* "$fake_sbin"/* "$fake_nw"/*
chmod 644 "$noexec"

# --- fake runtime dirs ---------------------------------------------------- #
# run_dir holds a real socket (wayland-77) plus its .lock; empty_dir has none.
run_dir="$tmp/runfs"
empty_dir="$tmp/emptyfs"
mkdir -p "$run_dir" "$empty_dir"
python3 - "$run_dir/wayland-77" <<'PY'
import socket, sys
s = socket.socket(socket.AF_UNIX)
s.bind(sys.argv[1])
PY
: > "$run_dir/wayland-77.lock"

# --- helpers -------------------------------------------------------------- #
fail=0
passed=0

check() {
  name="$1"; out="$2"; needle="$3"
  if printf '%s\n' "$out" | grep -qF -- "$needle"; then
    passed=$((passed + 1))
    printf 'ok   %s\n' "$name"
  else
    fail=1
    printf 'FAIL %s\n' "$name"
    printf '     wanted substring: %s\n' "$needle"
    printf '     got output      : %s\n' "$out"
  fi
}

# Run the script inside a user+mount namespace. $1 = dir bound over
# /run/user/1000, $2 = path bound over /usr/sbin/runuser (empty = leave real),
# $3 = PATH, remaining args are the script's arguments. Sets OUT and CODE.
run_ns() {
  runbind="$1"; sbinmask="$2"; pathval="$3"; shift 3
  export NB_RUNBIND="$runbind" NB_SBINMASK="$sbinmask" NB_PATH="$pathval" NB_SCRIPT="$script"
  set +e
  OUT="$(unshare -Urm sh -c '
    mount --bind "$NB_RUNBIND" /run/user/1000 2>/dev/null || { echo "SKIP: bind run dir"; exit 0; }
    if [ -n "$NB_SBINMASK" ]; then
      mount --bind "$NB_SBINMASK" /usr/sbin/runuser 2>/dev/null || { echo "SKIP: bind sbin"; exit 0; }
    fi
    PATH="$NB_PATH" KIOSK_USER=pi WAYLAND_DISPLAY= HOME= "$NB_SCRIPT" "$@" 2>&1
  ' sh "$@" 2>&1)"
  CODE=$?
  set -e
}

expect_code() {
  name="$1"; want="$2"
  if [ "$CODE" -eq "$want" ]; then
    passed=$((passed + 1))
    printf 'ok   %s (exit %s)\n' "$name" "$CODE"
  else
    fail=1
    printf 'FAIL %s (exit %s, wanted %s)\n' "$name" "$CODE" "$want"
    printf '     output: %s\n' "$OUT"
  fi
}

env_line="env HOME=/home/pi XDG_RUNTIME_DIR=/run/user/1000 WAYLAND_DISPLAY=wayland-77 wlopm"

full_path="$fake_run:$fake:/usr/bin:/bin"
no_run_path="$fake:/usr/bin:/bin"
no_wlopm_path="$fake_nw:/usr/bin:/bin"

run_namespace_checks() {
  # A) runuser found on PATH (command -v runuser), on and off.
  run_ns "$run_dir" "" "$full_path" display-on
  check "display-on via runuser" "$OUT" "runuser> -u pi -- $env_line --on *"
  check "display-on state flag" "$OUT" "wlopm --on *"
  run_ns "$run_dir" "" "$full_path" display-off
  check "display-off via runuser" "$OUT" "runuser> -u pi -- $env_line --off *"
  check "display-off state flag" "$OUT" "wlopm --off *"

  # B) runuser absent from PATH, /usr/sbin/runuser executable -> use /usr/sbin.
  run_ns "$run_dir" "$fake_sbin/runuser" "$no_run_path" display-on
  check "display-on via /usr/sbin/runuser" "$OUT" "sbin-runuser> -u pi -- $env_line --on *"

  # C) runuser absent AND /usr/sbin/runuser not executable -> sudo -u fallback.
  run_ns "$run_dir" "$noexec" "$no_run_path" display-on
  check "display-on via sudo fallback" "$OUT" "sudo> -u pi $env_line --on *"
  run_ns "$run_dir" "$noexec" "$no_run_path" display-off
  check "display-off via sudo fallback" "$OUT" "sudo> -u pi $env_line --off *"

  # D) No Wayland socket in the runtime dir -> exit 69.
  run_ns "$empty_dir" "" "$full_path" display-on
  expect_code "no Wayland socket exits 69" 69
  check "no socket message" "$OUT" "no Wayland socket"

  # E) wlopm missing -> exit 69.
  run_ns "$run_dir" "" "$no_wlopm_path" display-on
  expect_code "missing wlopm exits 69" 69
  check "missing wlopm message" "$OUT" "wlopm not found"
}

if ! command -v unshare >/dev/null 2>&1; then
  echo "SKIP: unshare not available; namespace-based checks skipped"
else
  run_namespace_checks
fi

echo "----------------------------------------"
echo "stub checks: $passed passed, $fail failed"
[ "$fail" -eq 0 ]
