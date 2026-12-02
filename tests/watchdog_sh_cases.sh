#!/bin/bash
# Exercise watchdog.sh's branches in a sandboxed HOME with launchctl stubbed out,
# so a "relaunch" is observable but never restarts the real VoiceClip.
set -uo pipefail

WD="$1"
SANDBOX=$(mktemp -d)
export HOME="$SANDBOX"
mkdir -p "$HOME/.voice-clip" "$SANDBOX/bin"

# Stub launchctl: record a relaunch instead of performing it (#407).
cat > "$SANDBOX/bin/launchctl" <<'EOF'
#!/bin/bash
case "$*" in
  *kickstart*com.riaanfourie.voiceclip)
    echo "RELAUNCH_CALLED" >> "$HOME/.voice-clip/relaunch.calls"
    exit "${FAKE_KICKSTART_RC:-0}" ;;
esac
EOF
chmod +x "$SANDBOX/bin/launchctl"

# Stub osascript: the dead-window sweep (#407) asks Terminal for windows whenever
# Terminal is open. An empty count reads as "nothing to reap".
cat > "$SANDBOX/bin/osascript" <<'EOF'
#!/bin/bash
cat >/dev/null
EOF
chmod +x "$SANDBOX/bin/osascript"

# Stub sysctl: report the last wake as $FAKE_WAKETIME (default: never slept), so a
# case never depends on when the machine running the tests last woke (#630). The
# last boot is $FAKE_BOOTTIME (default: the epoch, so any closed flag is newer).
cat > "$SANDBOX/bin/sysctl" <<'EOF'
#!/bin/bash
case "$*" in
  *kern.boottime*) echo "{ sec = ${FAKE_BOOTTIME:-0}, usec = 0 } Thu Jan  1 00:00:00 1970" ;;
  *) echo "{ sec = ${FAKE_WAKETIME:-0}, usec = 0 } Thu Jan  1 00:00:00 1970" ;;
esac
EOF
chmod +x "$SANDBOX/bin/sysctl"
export PATH="$SANDBOX/bin:$PATH"

STATE="$HOME/.voice-clip"
pass=0; fail=0
check() { # check <label> <expected> <actual>
  if [ "$2" = "$3" ]; then echo "  ok   — $1"; pass=$((pass+1));
  else echo "  FAIL — $1 (expected '$2', got '$3')"; fail=$((fail+1)); fi
}
relaunches() { [ -f "$STATE/relaunch.calls" ] && wc -l < "$STATE/relaunch.calls" | tr -d ' ' || echo 0; }
reset_state() { rm -f "$STATE"/{relaunch.calls,watchdog.laststart,heartbeat,voiceclip.pid,watchdog.log,closed,watchdog.closed-seen,watchdog.closed-alive}; }
closed_logs() { local n; n=$(grep -c "closed on purpose" "$STATE/watchdog.log" 2>/dev/null); echo "${n:-0}"; }

# A process whose command line looks like the real app, so running_pid() matches.
# stdout/stderr MUST be redirected: a background child inheriting the command
# substitution's pipe keeps it open, so `pid=$(fake_app)` would block until the
# sleep finished rather than returning immediately.
#
# Like the real app, it holds the pidfile open read-write (fd 7, inherited across
# the exec), which is how the watchdog confirms who VoiceClip is (#1107).
fake_app() { bash -c 'exec 7<>"$0"; exec -a "python main.py" sleep 120' "$STATE/voiceclip.pid" >/dev/null 2>&1 & echo $!; }
# The same, but it ignores SIGTERM like a wedged run loop. SIG_IGN survives exec.
fake_wedged_app() { bash -c 'trap "" TERM; exec 7<>"$0"; exec -a "python main.py" sleep 120' "$STATE/voiceclip.pid" >/dev/null 2>&1 & echo $!; }
# A process that only LOOKS like VoiceClip: right command line, no hold on the
# pidfile. What a stale pid reused by another `python main.py` looks like.
fake_impostor() { bash -c 'exec -a "python main.py" sleep 120' >/dev/null 2>&1 & echo $!; }
alive() { ps -p "$1" -o stat= 2>/dev/null | grep -qv Z && echo alive || echo dead; }

echo "== 1. no pidfile → relaunch =="
reset_state
bash "$WD" >/dev/null 2>&1
check "relaunched" 1 "$(relaunches)"

echo "== 2. alive + FRESH heartbeat → do nothing =="
reset_state
pid=$(fake_app); echo "$pid" > "$STATE/voiceclip.pid"
echo "$(date +%s) $pid" > "$STATE/heartbeat"
bash "$WD" >/dev/null 2>&1
check "no relaunch" 0 "$(relaunches)"
check "process untouched" "alive" "$(ps -p "$pid" >/dev/null 2>&1 && echo alive || echo dead)"
kill "$pid" 2>/dev/null

echo "== 3. alive + STALE heartbeat → kill -9 and relaunch (the #333 case) =="
reset_state
pid=$(fake_app); echo "$pid" > "$STATE/voiceclip.pid"
echo "$(( $(date +%s) - 600 )) $pid" > "$STATE/heartbeat"
bash "$WD" >/dev/null 2>&1
check "relaunched" 1 "$(relaunches)"
check "wedged process killed" "dead" "$(ps -p "$pid" >/dev/null 2>&1 && echo alive || echo dead)"
check "logged the wedge" "yes" "$(grep -q 'ALIVE BUT WEDGED' "$STATE/watchdog.log" && echo yes || echo no)"
kill "$pid" 2>/dev/null

echo "== 4. alive + stale heartbeat from a DIFFERENT pid → leave it alone =="
reset_state
pid=$(fake_app); echo "$pid" > "$STATE/voiceclip.pid"
echo "$(( $(date +%s) - 600 )) 999999" > "$STATE/heartbeat"   # leftover from a prior run
bash "$WD" >/dev/null 2>&1
check "no relaunch" 0 "$(relaunches)"
check "healthy process survived" "alive" "$(ps -p "$pid" >/dev/null 2>&1 && echo alive || echo dead)"
kill "$pid" 2>/dev/null

echo "== 5. alive + NO heartbeat file (pre-#333 build) → leave it alone =="
reset_state
pid=$(fake_app); echo "$pid" > "$STATE/voiceclip.pid"
bash "$WD" >/dev/null 2>&1
check "no relaunch" 0 "$(relaunches)"
check "process survived" "alive" "$(ps -p "$pid" >/dev/null 2>&1 && echo alive || echo dead)"
kill "$pid" 2>/dev/null

echo "== 6. stale heartbeat but inside relaunch cooldown → don't kill without relaunching =="
reset_state
pid=$(fake_app); echo "$pid" > "$STATE/voiceclip.pid"
echo "$(( $(date +%s) - 600 )) $pid" > "$STATE/heartbeat"
touch "$STATE/watchdog.laststart"   # just relaunched → in cooldown
bash "$WD" >/dev/null 2>&1
check "no relaunch" 0 "$(relaunches)"
check "process NOT orphan-killed" "alive" "$(ps -p "$pid" >/dev/null 2>&1 && echo alive || echo dead)"
kill "$pid" 2>/dev/null

echo "== 7. stale heartbeat, but the Mac only just woke → leave it alone (#630) =="
reset_state
pid=$(fake_app); echo "$pid" > "$STATE/voiceclip.pid"
echo "$(( $(date +%s) - 1000 )) $pid" > "$STATE/heartbeat"   # stamped before a long sleep
FAKE_WAKETIME=$(( $(date +%s) - 4 )) bash "$WD" >/dev/null 2>&1   # a DarkWake 4s ago
check "no relaunch" 0 "$(relaunches)"
check "sleeping app not killed" "alive" "$(ps -p "$pid" >/dev/null 2>&1 && echo alive || echo dead)"
kill "$pid" 2>/dev/null

echo "== 8. stale heartbeat, awake longer than the limit since waking → kill and relaunch (#630) =="
reset_state
pid=$(fake_app); echo "$pid" > "$STATE/voiceclip.pid"
echo "$(( $(date +%s) - 1000 )) $pid" > "$STATE/heartbeat"
FAKE_WAKETIME=$(( $(date +%s) - 200 )) bash "$WD" >/dev/null 2>&1   # woke 200s ago, no stamp since
check "relaunched" 1 "$(relaunches)"
check "wedge across a sleep still killed" "dead" "$(ps -p "$pid" >/dev/null 2>&1 && echo alive || echo dead)"
check "logged awake time, not sleep" "yes" "$(grep -qE 'no heartbeat for (19[0-9]|20[0-9])s awake' "$STATE/watchdog.log" && echo yes || echo no)"
kill "$pid" 2>/dev/null

echo "== 9. the LaunchAgent is missing → the failed relaunch is logged (#407) =="
reset_state
FAKE_KICKSTART_RC=113 bash "$WD" >/dev/null 2>&1
check "relaunch attempted" 1 "$(relaunches)"
check "failure logged" "yes" "$(grep -q 'RELAUNCH FAILED: launchctl kickstart rc=113' "$STATE/watchdog.log" && echo yes || echo no)"

echo "== 10. closed on purpose, not running -> no relaunch, logged once (#1107) =="
reset_state
echo "closed on purpose: Quit from the VoiceClip menu" > "$STATE/closed"
bash "$WD" >/dev/null 2>&1
check "no relaunch" 0 "$(relaunches)"
check "logged closed on purpose" 1 "$(closed_logs)"

echo "== 11. still closed on the next polls -> still no relaunch, no new log line (#1107) =="
bash "$WD" >/dev/null 2>&1
bash "$WD" >/dev/null 2>&1
check "no relaunch" 0 "$(relaunches)"
check "logged once per close, not per poll" 1 "$(closed_logs)"

echo "== 12. closed, then opened, then closed again -> logged again for the new close (#1107) =="
rm -f "$STATE/closed"
pid=$(fake_app); echo "$pid" > "$STATE/voiceclip.pid"
echo "$(date +%s) $pid" > "$STATE/heartbeat"
bash "$WD" >/dev/null 2>&1                     # open and healthy: marker cleared
check "marker cleared once opened" "gone" "$([ -f "$STATE/watchdog.closed-seen" ] && echo there || echo gone)"
kill "$pid" 2>/dev/null
echo "closed on purpose: voiceclip off" > "$STATE/closed"
bash "$WD" >/dev/null 2>&1
check "no relaunch" 0 "$(relaunches)"
check "second close logged" 2 "$(closed_logs)"

echo "== 13. closed while the process still looks wedged -> no kill, no relaunch (#1107) =="
reset_state
pid=$(fake_app); echo "$pid" > "$STATE/voiceclip.pid"
echo "$(( $(date +%s) - 600 )) $pid" > "$STATE/heartbeat"
echo "closed on purpose: voiceclip off" > "$STATE/closed"
bash "$WD" >/dev/null 2>&1
check "no relaunch" 0 "$(relaunches)"
check "process not killed" "alive" "$(ps -p "$pid" >/dev/null 2>&1 && echo alive || echo dead)"
kill "$pid" 2>/dev/null

echo "== 14. closed flag from before the last boot -> ignored, relaunch (#1107) =="
reset_state
echo "closed on purpose: Quit from the VoiceClip menu" > "$STATE/closed"
FAKE_BOOTTIME=$(( $(date +%s) + 100 )) bash "$WD" >/dev/null 2>&1   # booted after the flag
check "relaunched" 1 "$(relaunches)"
check "not logged as closed" 0 "$(closed_logs)"

echo "== 15. not closed, process killed (kill -9) -> relaunch as before (#1107) =="
reset_state
pid=$(fake_app); echo "$pid" > "$STATE/voiceclip.pid"
kill -9 "$pid" 2>/dev/null; sleep 0.2
bash "$WD" >/dev/null 2>&1
check "relaunched" 1 "$(relaunches)"

echo "== 16. closed but still running on two polls -> ended on the second, no relaunch, logged once (#1107) =="
reset_state
pid=$(fake_app); echo "$pid" > "$STATE/voiceclip.pid"
echo "$(date +%s) $pid" > "$STATE/heartbeat"
echo "closed on purpose: Quit from the VoiceClip menu" > "$STATE/closed"
bash "$WD" >/dev/null 2>&1
check "first poll: left alone (a Quit may be in flight)" "alive" "$(alive "$pid")"
VOICECLIP_STOP_WAIT=2 bash "$WD" >/dev/null 2>&1
check "second poll: ended" "dead" "$(alive "$pid")"
check "no relaunch" 0 "$(relaunches)"
check "logged the end once" 1 "$(grep -c 'still running while closed on purpose' "$STATE/watchdog.log")"
bash "$WD" >/dev/null 2>&1
check "third poll: nothing more logged" 1 "$(grep -c 'still running while closed on purpose' "$STATE/watchdog.log")"
kill -9 "$pid" 2>/dev/null

echo "== 17. closed, still running and ignoring SIGTERM -> SIGKILL on the second poll (#1107) =="
reset_state
pid=$(fake_wedged_app); echo "$pid" > "$STATE/voiceclip.pid"
echo "closed on purpose: voiceclip off" > "$STATE/closed"
sleep 0.3
bash "$WD" >/dev/null 2>&1
VOICECLIP_STOP_WAIT=1 bash "$WD" >/dev/null 2>&1
check "wedged process killed" "dead" "$(alive "$pid")"
check "no relaunch" 0 "$(relaunches)"
kill -9 "$pid" 2>/dev/null

echo "== 18. closed, stale pid now used by another 'python main.py' -> never killed (#1107) =="
reset_state
pid=$(fake_impostor); echo "$pid" > "$STATE/voiceclip.pid"
echo "closed on purpose: voiceclip off" > "$STATE/closed"
bash "$WD" >/dev/null 2>&1
VOICECLIP_STOP_WAIT=1 bash "$WD" >/dev/null 2>&1
check "impostor untouched" "alive" "$(alive "$pid")"
check "no relaunch" 0 "$(relaunches)"
kill "$pid" 2>/dev/null

echo "== 19. not closed, stale pid used by an impostor with a stale heartbeat -> relaunch, impostor not killed (#1107) =="
reset_state
pid=$(fake_impostor); echo "$pid" > "$STATE/voiceclip.pid"
echo "$(( $(date +%s) - 600 )) $pid" > "$STATE/heartbeat"
bash "$WD" >/dev/null 2>&1
check "relaunched (VoiceClip is not running)" 1 "$(relaunches)"
check "impostor untouched" "alive" "$(alive "$pid")"
kill "$pid" 2>/dev/null

echo
echo "passed=$pass failed=$fail"
rm -rf "$SANDBOX"
[ "$fail" -eq 0 ]
