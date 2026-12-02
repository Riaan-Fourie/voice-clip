#!/bin/bash
# Exercise scripts/voiceclip, the SwiftBar plugin and install-control.sh (#1107) in
# a sandboxed HOME with launchctl and sysctl stubbed out, so nothing here ever
# stops, starts or reads the real VoiceClip.
set -uo pipefail

REPO="$1"
VC="$REPO/scripts/voiceclip"
PLUGIN="$REPO/scripts/swiftbar/voiceclip-closed.10s.sh"
INSTALL="$REPO/scripts/install-control.sh"

SANDBOX=$(mktemp -d)
export HOME="$SANDBOX"
STATE="$HOME/.voice-clip"
mkdir -p "$STATE" "$SANDBOX/bin"

# Stub launchctl: record each call, never touch launchd.
cat > "$SANDBOX/bin/launchctl" <<'EOF'
#!/bin/bash
echo "$*" >> "$HOME/.voice-clip/launchctl.calls"
exit "${FAKE_LAUNCHCTL_RC:-0}"
EOF
chmod +x "$SANDBOX/bin/launchctl"

# Stub sysctl: the last boot is $FAKE_BOOTTIME (default: the epoch).
cat > "$SANDBOX/bin/sysctl" <<'EOF'
#!/bin/bash
echo "{ sec = ${FAKE_BOOTTIME:-0}, usec = 0 } Thu Jan  1 00:00:00 1970"
EOF
chmod +x "$SANDBOX/bin/sysctl"
export PATH="$SANDBOX/bin:$PATH"

pass=0; fail=0
check() { # check <label> <expected> <actual>
  if [ "$2" = "$3" ]; then echo "  ok   - $1"; pass=$((pass+1));
  else echo "  FAIL - $1 (expected '$2', got '$3')"; fail=$((fail+1)); fi
}
reset_state() { rm -f "$STATE"/{closed,closed.tmp,voiceclip.pid,launchctl.calls}; }
calls() { cat "$STATE/launchctl.calls" 2>/dev/null; }
alive() { ps -p "$1" -o stat= 2>/dev/null | grep -qv Z && echo alive || echo dead; }

# A process that looks like the real app AND, like it, holds the pidfile open
# read-write (fd 7, inherited across the exec). See watchdog_sh_cases.sh for why
# stdout and stderr are redirected.
fake_app() { bash -c 'exec 7<>"$0"; exec -a "python main.py" sleep 120' "$STATE/voiceclip.pid" >/dev/null 2>&1 & echo $!; }
# The same, but it ignores SIGTERM, like a wedged run loop (#333). SIG_IGN
# survives exec, so the sleep inherits it.
fake_wedged_app() { bash -c 'trap "" TERM; exec 7<>"$0"; exec -a "python main.py" sleep 120' "$STATE/voiceclip.pid" >/dev/null 2>&1 & echo $!; }
# Right command line, no hold on the pidfile: a stale pid reused by another
# `python main.py`. It must never be killed or reported as running.
fake_impostor() { bash -c 'exec -a "python main.py" sleep 120' >/dev/null 2>&1 & echo $!; }

UID_NOW=$(id -u)

echo "== 1. status: no flag, not running -> down =="
reset_state
check "status" "down" "$(bash "$VC" status)"

echo "== 2. status: flag, not running -> closed =="
reset_state
echo x > "$STATE/closed"
check "status" "closed" "$(bash "$VC" status)"

echo "== 3. status: flag from before the last boot -> down =="
reset_state
echo x > "$STATE/closed"
check "status" "down" "$(FAKE_BOOTTIME=$(( $(date +%s) + 100 )) bash "$VC" status)"

echo "== 4. status: running -> running =="
reset_state
pid=$(fake_app); echo "$pid" > "$STATE/voiceclip.pid"
check "status" "running" "$(bash "$VC" status)"
kill "$pid" 2>/dev/null

echo "== 5. off, not running -> flag written, nothing to stop =="
reset_state
out=$(bash "$VC" off); rc=$?
check "exit code" 0 "$rc"
check "prints closed" "closed" "$out"
check "flag written" "yes" "$([ -f "$STATE/closed" ] && echo yes || echo no)"
check "status after" "closed" "$(bash "$VC" status)"

echo "== 6. off, running -> flag written, job stopped, process gone in under 10s =="
reset_state
pid=$(fake_app); echo "$pid" > "$STATE/voiceclip.pid"
start=$(date +%s)
out=$(bash "$VC" off); rc=$?
took=$(( $(date +%s) - start ))
check "exit code" 0 "$rc"
check "prints closed" "closed" "$out"
check "flag written" "yes" "$([ -f "$STATE/closed" ] && echo yes || echo no)"
check "launchd asked to stop the job" "kill SIGTERM gui/$UID_NOW/com.riaanfourie.voiceclip" "$(calls)"
check "process stopped" "dead" "$(alive "$pid")"
check "stopped within 10s" "yes" "$([ "$took" -lt 10 ] && echo yes || echo no)"
check "status after" "closed" "$(bash "$VC" status)"

echo "== 7. off, running but ignoring SIGTERM (wedged) -> SIGKILL after the wait =="
reset_state
pid=$(fake_wedged_app); echo "$pid" > "$STATE/voiceclip.pid"
sleep 0.3
out=$(VOICECLIP_STOP_WAIT=1 bash "$VC" off); rc=$?
check "exit code" 0 "$rc"
check "wedged process killed" "dead" "$(alive "$pid")"
kill -9 "$pid" 2>/dev/null

echo "== 8. on, closed -> flag removed, job kickstarted without -k =="
reset_state
echo x > "$STATE/closed"
out=$(bash "$VC" on); rc=$?
check "exit code" 0 "$rc"
check "prints starting" "starting" "$out"
check "flag removed" "gone" "$([ -f "$STATE/closed" ] && echo there || echo gone)"
check "kickstarted" "kickstart gui/$UID_NOW/com.riaanfourie.voiceclip" "$(calls)"

echo "== 9. on, already running -> no kickstart =="
reset_state
pid=$(fake_app); echo "$pid" > "$STATE/voiceclip.pid"
check "prints running" "running" "$(bash "$VC" on)"
check "no launchctl call" "" "$(calls)"
check "process untouched" "alive" "$(alive "$pid")"
kill "$pid" 2>/dev/null

echo "== 10. on, LaunchAgent missing -> loud failure =="
reset_state
echo x > "$STATE/closed"
err=$(FAKE_LAUNCHCTL_RC=113 bash "$VC" on 2>&1 >/dev/null); rc=$?
check "exit code" 1 "$rc"
check "says why" "yes" "$(echo "$err" | grep -q 'install-launcher.sh' && echo yes || echo no)"

echo "== 11. bad argument -> usage, exit 2 =="
bash "$VC" restart >/dev/null 2>&1; rc=$?
check "exit code" 2 "$rc"

echo "== 12. SwiftBar plugin: closed -> one clickable line that runs 'voiceclip on' =="
reset_state
echo x > "$STATE/closed"
out=$(VOICECLIP_CMD="$VC" bash "$PLUGIN")
check "one line" 1 "$(printf '%s\n' "$out" | grep -c .)"
check "runs voiceclip on" "yes" "$(echo "$out" | grep -q "bash=\"$VC\" param1=on terminal=false refresh=true" && echo yes || echo no)"
check "no dropdown" "no" "$(echo "$out" | grep -q '^---' && echo yes || echo no)"

echo "== 13. SwiftBar plugin: running or down -> prints nothing (no item) =="
reset_state
check "down: empty" "" "$(VOICECLIP_CMD="$VC" bash "$PLUGIN")"
pid=$(fake_app); echo "$pid" > "$STATE/voiceclip.pid"
check "running: empty" "" "$(VOICECLIP_CMD="$VC" bash "$PLUGIN")"
kill "$pid" 2>/dev/null

echo "== 14. install-control.sh installs the command and the plugin =="
PLUGDIR="$SANDBOX/plugins"
SWIFTBAR_PLUGIN_DIR="$PLUGDIR" bash "$INSTALL" >/dev/null; rc=$?
check "exit code" 0 "$rc"
check "command installed, executable" "yes" "$([ -x "$HOME/.local/bin/voiceclip" ] && echo yes || echo no)"
check "plugin installed, executable" "yes" "$([ -x "$PLUGDIR/voiceclip-closed.10s.sh" ] && echo yes || echo no)"
check "installed command works" "down" "$(rm -f "$STATE/closed"; "$HOME/.local/bin/voiceclip" status)"

echo "== 15. stale pid reused by another 'python main.py' -> not running, never killed =="
reset_state
pid=$(fake_impostor); echo "$pid" > "$STATE/voiceclip.pid"
check "status: down, not running" "down" "$(bash "$VC" status)"
err=$(VOICECLIP_STOP_WAIT=1 bash "$VC" off 2>&1 >/dev/null); rc=$?
check "off: exit code" 0 "$rc"
check "off: flag written" "yes" "$([ -f "$STATE/closed" ] && echo yes || echo no)"
check "off: impostor untouched" "alive" "$(alive "$pid")"
check "off: says it killed nothing" "yes" "$(echo "$err" | grep -q 'killed nothing' && echo yes || echo no)"
check "off: launchd not asked to stop anything" "" "$(calls)"
check "status after off: closed" "closed" "$(bash "$VC" status)"
check "SwiftBar item shows" "yes" "$(VOICECLIP_CMD="$VC" bash "$PLUGIN" | grep -q 'param1=on' && echo yes || echo no)"
check "on: kickstarts (the impostor is not VoiceClip)" "starting" "$(bash "$VC" on)"
kill "$pid" 2>/dev/null

echo "== 16. lsof unavailable -> identity unknown: off writes the flag, kills nothing =="
reset_state
mkdir -p "$SANDBOX/nolsof"
printf '#!/bin/bash\nexit 1\n' > "$SANDBOX/nolsof/lsof"; chmod +x "$SANDBOX/nolsof/lsof"
pid=$(fake_app); echo "$pid" > "$STATE/voiceclip.pid"
err=$(PATH="$SANDBOX/nolsof:$PATH" VOICECLIP_STOP_WAIT=1 bash "$VC" off 2>&1 >/dev/null); rc=$?
check "exit code" 0 "$rc"
check "flag written" "yes" "$([ -f "$STATE/closed" ] && echo yes || echo no)"
check "process untouched" "alive" "$(alive "$pid")"
check "says it killed nothing" "yes" "$(echo "$err" | grep -q 'killed nothing' && echo yes || echo no)"
kill "$pid" 2>/dev/null

echo "== 17. SwiftBar plugin calls the command by its full path =="
check "absolute default path" "yes" "$(grep -qF 'VC="${VOICECLIP_CMD:-$HOME/.local/bin/voiceclip}"' "$PLUGIN" && echo yes || echo no)"
check "bash= gets the full path" "yes" "$(grep -qF 'bash=\"$VC\"' "$PLUGIN" && echo yes || echo no)"

echo
echo "passed=$pass failed=$fail"
rm -rf "$SANDBOX"
[ "$fail" -eq 0 ]
