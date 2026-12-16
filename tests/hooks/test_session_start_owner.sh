#!/usr/bin/env bash
# Tests that hooks/session-start.sh binds only the server its own client started.
#
# The test script stands in for the client: the hook runs as its child, so a
# server whose host is this script's pid is "ours", and a server whose host is
# an unrelated live process belongs to another session.
set -e

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
HOOK="$ROOT/hooks/session-start.sh"
TMP=$(mktemp -d)
VS="$TMP/.local/share/voicesmith-mcp"
mkdir -p "$VS/run"
sleep 60 &
OTHER_CLIENT=$!
# A client owns a VoiceSmithMCP launcher process; this script is the test's client.
LAUNCHER="$TMP/VoiceSmithMCP.app/Contents/MacOS/VoiceSmithMCP"
mkdir -p "$(dirname "$LAUNCHER")"
ln -s /bin/sleep "$LAUNCHER"
"$LAUNCHER" 120 &
MY_LAUNCHER=$!
trap 'kill $MOCK_PID $OTHER_CLIENT $MY_LAUNCHER 2>/dev/null; rm -rf "$TMP"' EXIT

# Two mock servers that record every POST /session body.
python3 - "$TMP" <<'PY' &
import http.server, json, os, sys, threading
d = sys.argv[1]
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        with open(os.path.join(d, f"posts-{self.server.server_port}"), "a") as f:
            f.write(body + "\n")
        name = "Mine" if self.server is servers[0] else "Other"
        out = json.dumps({"session": {"name": name, "voice": "am_eric"}}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(out)
    do_GET = do_POST
    def log_message(self, *a): pass
servers = [http.server.HTTPServer(("127.0.0.1", 0), H) for _ in range(2)]
with open(os.path.join(d, "ports.tmp"), "w") as f:
    f.write(" ".join(str(s.server_port) for s in servers) + "\n")
os.replace(os.path.join(d, "ports.tmp"), os.path.join(d, "ports"))
threading.Thread(target=servers[1].serve_forever, daemon=True).start()
servers[0].serve_forever()
PY
MOCK_PID=$!
for _ in $(seq 1 50); do [ -s "$TMP/ports" ] && break; sleep 0.1; done
read -r MINE OTHER < "$TMP/ports"

entry() { # name port session_id host [tmux]
    local sid=null host="" tmux=null
    [ -n "$3" ] && sid="\"$3\""
    [ -n "$4" ] && host=", \"host\": \"$4\""
    [ -n "$5" ] && tmux="\"$5\""
    printf '{"name": "%s", "voice": "am_eric", "port": %s, "pid": %s, "session_id": %s, "kind": "mcp", "tmux_session": %s%s}' \
        "$1" "$2" "$MOCK_PID" "$sid" "$tmux" "$host"
}
sessions() { printf '{"sessions": [%s]}' "$1" > "$VS/sessions.json"; }
reset() { rm -f "$TMP"/posts-* "$VS/run/pending-sessions.json"; }
run_hook() { HOME="$TMP" VOICESMITH_CONFIG="$TMP/none.json" bash "$HOOK" <<< "{\"session_id\":\"$1\"}" > "$TMP/out"; }
noted() { # session_id pid
    python3 - "$VS/run/pending-sessions.json" "$1" "$2" <<'PY'
import json, sys
notes = json.load(open(sys.argv[1]))
assert any(n["session_id"] == sys.argv[2] and int(sys.argv[3]) in n["ancestors"] for n in notes), notes
PY
}
posted() { [ -s "$TMP/posts-$1" ] && grep -q "\"$2\"" "$TMP/posts-$1"; }

# Case 1: this session's server is bound already, another session's newer server is unbound.
reset
sessions "$(entry Mine "$MINE" first-sid "$$@start"), $(entry Other "$OTHER" "" "$OTHER_CLIENT@start")"
run_hook resumed-sid
posted "$MINE" resumed-sid || { echo "FAIL 1: the hook didn't bind its own server"; exit 1; }
[ ! -e "$TMP/posts-$OTHER" ] || { echo "FAIL 1: the hook bound another session's unbound server"; exit 1; }
echo "PASS 1: a resumed session binds its own server, not another session's unbound one"

# Case 2: every server is bound; the newest belongs to another session.
reset
sessions "$(entry Mine "$MINE" first-sid "$$@start"), $(entry Other "$OTHER" other-sid "$OTHER_CLIENT@start")"
run_hook resumed-sid
[ ! -e "$TMP/posts-$OTHER" ] || { echo "FAIL 2: the hook rebound another session's server"; exit 1; }
posted "$MINE" resumed-sid || { echo "FAIL 2: the hook didn't bind its own server"; exit 1; }
echo "PASS 2: the newest server isn't taken when it belongs to another session"

# Case 3: the hook runs before this session's server has registered.
reset
sessions "$(entry Other "$OTHER" "" "$OTHER_CLIENT@start")"
run_hook early-sid
[ ! -e "$TMP/posts-$OTHER" ] || { echo "FAIL 3: an early hook bound another session's server"; exit 1; }
noted early-sid $$ || { echo "FAIL 3: no note for the server to claim"; exit 1; }
grep -q ToolSearch "$TMP/out" || { echo "FAIL 3: an early hook gave the model no voice instructions"; exit 1; }
CLAIMED=$(HOME="$TMP" python3 -c "
import sys; sys.path.insert(0, '$ROOT')
import session_registry
print(session_registry.claim_pending_session_id('$$@start'))")
[ "$CLAIMED" = early-sid ] || { echo "FAIL 3: the server didn't claim the hook's note ($CLAIMED)"; exit 1; }
echo "PASS 3: an early hook leaves a note that its own server claims, instead of guessing"

# Case 4: servers from an older version record no host; they keep the old behavior.
reset
sessions "$(entry Legacy "$OTHER" "" "")"
run_hook legacy-sid
posted "$OTHER" legacy-sid || { echo "FAIL 4: an older server lost the old binding"; exit 1; }
echo "PASS 4: a server without a recorded host is still bound the old way"

# Case 5: two clients in one tmux session; the other pane's server is newer.
reset
sessions "$(entry Mine "$MINE" first-sid "$$@start" work), $(entry Other "$OTHER" other-sid "$OTHER_CLIENT@start" work)"
VOICESMITH_TMUX=work run_hook resumed-sid
[ ! -e "$TMP/posts-$OTHER" ] || { echo "FAIL 5: a shared tmux session let the hook take the other pane's server"; exit 1; }
posted "$MINE" resumed-sid || { echo "FAIL 5: the hook didn't bind its own server"; exit 1; }
echo "PASS 5: a shared tmux session doesn't override the host match"

# Case 6: an early hook while an older server of another client is still running.
reset
sessions "$(entry Legacy "$OTHER" "" ""), $(entry Other "$OTHER" "" "$OTHER_CLIENT@start")"
run_hook early-sid
[ ! -e "$TMP/posts-$OTHER" ] || { echo "FAIL 6: an early hook took an older server during an upgrade"; exit 1; }
noted early-sid $$ || { echo "FAIL 6: no note for the server to claim"; exit 1; }
echo "PASS 6: an older server isn't guessed once any server records its host"

# Case 7: a client nested under this one (a CLI started from its shell) whose server isn't up yet.
reset
sessions "$(entry Mine "$MINE" "" "$$@start")"
cat > "$TMP/nest.sh" <<'SH'
# nest.sh <levels> <innermost owns a launcher: 1|0> <session_id>
if [ "$1" -gt 0 ]; then bash "$0" $(( $1 - 1 )) "$2" "$3"; true; exit; fi
[ "$2" = 1 ] && { "$LAUNCHER" 5 & }
bash "$HOOK" <<< "{\"session_id\":\"$3\"}" >/dev/null
true
SH
nest() { HOME="$TMP" VOICESMITH_CONFIG="$TMP/none.json" HOOK="$HOOK" LAUNCHER="$LAUNCHER" bash "$TMP/nest.sh" "$@"; }
nest 1 1 inner-sid
[ ! -e "$TMP/posts-$MINE" ] || { echo "FAIL 7: a nested client's hook bound the outer client's server"; exit 1; }
CLAIMED=$(HOME="$TMP" python3 -c "
import sys; sys.path.insert(0, '$ROOT')
import session_registry
print(session_registry.claim_pending_session_id('$$@start'))")
[ "$CLAIMED" = None ] || { echo "FAIL 7: the outer client's server claimed the nested client's note"; exit 1; }
echo "PASS 7: an outer client's server neither binds nor claims for a nested client"

# Case 8: this session's server registers while the hook is running.
reset
sessions "$(entry Other "$OTHER" "" "$OTHER_CLIENT@start")"
run_hook late-sid &
HOOK_PID=$!
sleep 0.3
sessions "$(entry Other "$OTHER" "" "$OTHER_CLIENT@start"), $(entry Mine "$MINE" "" "$$@start")"
wait $HOOK_PID
posted "$MINE" late-sid || { echo "FAIL 8: a server that registered during the hook wasn't bound"; exit 1; }
! grep -q late-sid "$VS/run/pending-sessions.json" 2>/dev/null || { echo "FAIL 8: the note outlived the bind"; exit 1; }
grep -q 'voice for this session is: Mine' "$TMP/out" || { echo "FAIL 8: the model wasn't told its voice name"; exit 1; }
echo "PASS 8: a server that registers while the hook runs is bound and named"

# Case 9: an early hook in a tmux session shared with another client's server.
reset
sessions "$(entry Other "$OTHER" "" "$OTHER_CLIENT@start" work)"
VOICESMITH_TMUX=work run_hook early-sid
[ ! -e "$TMP/posts-$OTHER" ] || { echo "FAIL 9: an early hook took the other pane's server by its tmux name"; exit 1; }
echo "PASS 9: a tmux name matches only servers that record no host"

# Case 10: the hook's own client and an outer client are both in its chain.
reset
cat > "$TMP/inner.sh" <<'SH'
echo $$ > "$TMP/inner-pid"
sleep 0.4
bash "$HOOK" <<< '{"session_id":"inner-sid"}' >/dev/null
true
SH
HOME="$TMP" VOICESMITH_CONFIG="$TMP/none.json" HOOK="$HOOK" TMP="$TMP" bash "$TMP/inner.sh" &
INNER_SHELL=$!
for _ in $(seq 1 20); do [ -s "$TMP/inner-pid" ] && break; sleep 0.05; done
sessions "$(entry Inner "$MINE" "" "$(cat "$TMP/inner-pid")@start"), $(entry Outer "$OTHER" "" "$$@start")"
wait $INNER_SHELL
posted "$MINE" inner-sid || { echo "FAIL 10: the hook didn't bind its nearest client's server"; exit 1; }
[ ! -e "$TMP/posts-$OTHER" ] || { echo "FAIL 10: the hook bound the outer client's server"; exit 1; }
echo "PASS 10: the nearest client's server wins over an outer client's"

# Case 11: wrappers between the hook and its client (a plugin runner, env, a shell).
reset
sessions "$(entry Mine "$MINE" first-sid "$$@start")"
nest 5 0 wrapped-sid
posted "$MINE" wrapped-sid || { echo "FAIL 11: wrappers hid the hook's own client"; exit 1; }
echo "PASS 11: the hook finds its client behind several wrapper processes"

# Case 12: no launcher anywhere in the chain, and a client far above the hook.
reset
cat > "$TMP/outer.sh" <<'SH'
echo $$ > "$TMP/outer-pid"
sleep 0.4
bash "$TMP/nest.sh" 4 0 detached-sid
echo done > "$TMP/outer-done"
SH
( HOME="$TMP" VOICESMITH_CONFIG="$TMP/none.json" HOOK="$HOOK" LAUNCHER="$LAUNCHER" TMP="$TMP" bash "$TMP/outer.sh" & )
for _ in $(seq 1 20); do [ -s "$TMP/outer-pid" ] && break; sleep 0.05; done
sessions "$(entry Far "$MINE" "" "$(cat "$TMP/outer-pid")@start")"
for _ in $(seq 1 60); do [ -s "$TMP/outer-done" ] && break; sleep 0.1; done
[ ! -e "$TMP/posts-$MINE" ] || { echo "FAIL 12: with no launcher, a client far above the hook was bound"; exit 1; }
echo "PASS 12: with no launcher in sight, only a nearby client counts"

echo "All session-start owner tests passed."
