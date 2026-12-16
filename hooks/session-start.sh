#!/bin/bash
# VoiceSmith MCP — SessionStart hook
# 1. Receives session_id from Claude Code via stdin JSON
# 2. Sends session_id to the MCP server's POST /session endpoint
# 3. Server reconciles voice with sibling sessions (same session_id)
# 4. Returns the assigned voice name as additionalContext

SESSIONS_FILE="$HOME/.local/share/voicesmith-mcp/sessions.json"
INPUT=$(cat)

# Parse session_id from hook input (all hooks receive session_id via stdin)
SESSION_ID=$(echo "$INPUT" | python3 -c "
import sys, json
try:
    data = json.load(sys.stdin)
    print(data.get('session_id', ''))
except:
    pass
" 2>/dev/null)

SESSION_NAME=""
SESSION_VOICE=""

if [ -f "$SESSIONS_FILE" ]; then
    # Binding any server but this client's own renames another session's voice.
    PORT=$(SESSIONS_FILE="$SESSIONS_FILE" SESSION_ID="$SESSION_ID" python3 -c "
import fcntl, json, os, subprocess, time

# The walk stops at the first ancestor that owns a VoiceSmithMCP launcher: that
# is this hook's client, and any client above it is an outer one. With no
# launcher in sight, a client further than NEAR processes up is taken as outer.
NEAR = 4
LIMIT = 16

def alive(s):
    try:
        os.kill(s['pid'], 0)
        return True
    except (OSError, KeyError, TypeError):
        return False

def load():
    try:
        with open(os.environ['SESSIONS_FILE']) as f:
            return [s for s in json.load(f).get('sessions', []) if isinstance(s, dict) and s.get('kind') != 'service' and alive(s)]
    except (OSError, ValueError, AttributeError):
        return []

def ancestors():
    parent, clients = {}, set()
    out = subprocess.run(['ps', '-axo', 'pid=,ppid=,comm='], capture_output=True, text=True, timeout=1).stdout
    for line in out.splitlines():
        fields = line.split(None, 2)
        if len(fields) >= 2 and fields[0].isdigit() and fields[1].isdigit():
            parent[int(fields[0])] = int(fields[1])
            if len(fields) == 3 and fields[2].endswith('/VoiceSmithMCP'):
                clients.add(int(fields[1]))
    chain, pid = [], os.getppid()
    while pid > 1 and pid not in chain and len(chain) < LIMIT:
        chain.append(pid)
        if pid in clients:
            return chain
        pid = parent.get(pid, 0)
    return chain[:NEAR]

def own(sessions, chain):
    best = None
    for s in sessions:
        pid = str(s.get('host') or '').split('@', 1)[0]
        if pid.isdigit() and int(pid) in chain:
            if best is None or chain.index(int(pid)) <= chain.index(int(best['host'].split('@', 1)[0])):
                best = s
    return best

def notes_file():
    path = os.path.join(os.path.dirname(os.environ['SESSIONS_FILE']), 'run', 'pending-sessions.json')
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    return os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), 'r+')

def edit_notes(change):
    with notes_file() as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            notes = json.loads(f.read() or '[]')
        except ValueError:
            notes = []
        now = time.time()
        notes = [n for n in notes if isinstance(n, dict) and isinstance(n.get('at'), (int, float)) and now - n['at'] <= 600]
        notes = change(notes, now)
        f.seek(0)
        f.truncate()
        json.dump(notes, f)

def leave_note(chain):
    sid = os.environ.get('SESSION_ID', '')
    if sid:
        edit_notes(lambda notes, now: notes + [{'session_id': sid, 'ancestors': chain, 'at': now}])

def take_note_back(chain):
    sid = os.environ.get('SESSION_ID', '')
    if sid:
        edit_notes(lambda notes, now: [n for n in notes if not (n.get('session_id') == sid and n.get('ancestors') == chain)])

try:
    sessions = load()
    chain = ancestors()
    mine = own(sessions, chain)
    if mine is None:
        unhosted = [s for s in sessions if 'host' not in s]
        tmux = os.environ.get('VOICESMITH_TMUX', '')
        mine = next((s for s in unhosted if tmux and s.get('tmux_session') == tmux), None)
        if mine is None and unhosted and len(unhosted) == len(sessions):
            mine = next((s for s in reversed(unhosted) if not s.get('session_id')), unhosted[-1])
    if mine is None:
        # The server registers after loading its models; it claims the note then.
        leave_note(chain)
        for _ in range(6):
            time.sleep(0.25)
            mine = own(load(), chain)
            if mine is not None:
                # Bound below; a note left behind would rebind a later restart to this id.
                take_note_back(chain)
                break
    if mine is not None:
        print(mine['port'])
except Exception:
    pass
" 2>/dev/null)

    # Send session_id to the server if we have both port and session_id
    # Retry up to 3 times — the HTTP listener may not be ready yet
    if [ -n "$PORT" ] && [ -n "$SESSION_ID" ]; then
        RESPONSE=""
        for attempt in 1 2 3; do
            RESPONSE=$(curl -s --max-time 3 -X POST \
                -H "Content-Type: application/json" \
                -d "{\"session_id\": \"$SESSION_ID\"}" \
                "http://127.0.0.1:$PORT/session" 2>/dev/null)
            [ -n "$RESPONSE" ] && break
            sleep 0.5
        done

        if [ -n "$RESPONSE" ]; then
            SESSION_NAME=$(echo "$RESPONSE" | python3 -c "
import sys, json
try:
    d = json.load(sys.stdin)
    s = d.get('session', {})
    print(s.get('name', ''))
except:
    pass
" 2>/dev/null)
            SESSION_VOICE=$(echo "$RESPONSE" | python3 -c "
import sys, json
try:
    d = json.load(sys.stdin)
    s = d.get('session', {})
    print(s.get('voice', ''))
except:
    pass
" 2>/dev/null)
        fi
    fi

    # Fallback: query the server's /status endpoint for the actual name
    if [ -z "$SESSION_NAME" ] && [ -n "$PORT" ]; then
        STATUS=$(curl -s --max-time 2 "http://127.0.0.1:$PORT/status" 2>/dev/null)
        if [ -n "$STATUS" ]; then
            SESSION_NAME=$(echo "$STATUS" | python3 -c "
import sys, json
try:
    d = json.load(sys.stdin)
    # Check session object first (new servers), fall back to top-level name
    s = d.get('session') or d
    print(s.get('name', ''))
except:
    pass
" 2>/dev/null)
            SESSION_VOICE=$(echo "$STATUS" | python3 -c "
import sys, json
try:
    d = json.load(sys.stdin)
    s = d.get('session') or d
    print(s.get('voice', ''))
except:
    pass
" 2>/dev/null)
        fi
    fi
fi

if [ -n "$SESSION_NAME" ]; then
    cat <<EOF
{
  "hookSpecificOutput": {
    "hookEventName": "SessionStart",
    "additionalContext": "Your assigned voice for this session is: ${SESSION_NAME} (voice: ${SESSION_VOICE}). Use name: \"${SESSION_NAME}\" for all speak calls.\n\nIMPORTANT: The voicesmith MCP tools are deferred — their schemas are not loaded by default. Before your first response, call ToolSearch with query \"select:mcp__voicesmith__speak,mcp__voicesmith__speak_then_listen,mcp__voicesmith__listen,mcp__voicesmith__status,mcp__voicesmith__get_voice_registry,mcp__voicesmith__set_voice,mcp__voicesmith__stop,mcp__voicesmith__mute,mcp__voicesmith__unmute\" to load them. Then follow the voice rules (speak openings when meaningful, always speak closings with block=true, use speak_then_listen for questions)."
  }
}
EOF
else
    cat <<'EOF'
{
  "hookSpecificOutput": {
    "hookEventName": "SessionStart",
    "additionalContext": "Your voicesmith server is still starting, so call mcp__voicesmith__status for your session name and use that name for all speak calls.\n\nIMPORTANT: The voicesmith MCP tools are deferred — their schemas are not loaded by default. Before your first response, call ToolSearch with query \"select:mcp__voicesmith__speak,mcp__voicesmith__speak_then_listen,mcp__voicesmith__listen,mcp__voicesmith__status,mcp__voicesmith__get_voice_registry,mcp__voicesmith__set_voice,mcp__voicesmith__stop,mcp__voicesmith__mute,mcp__voicesmith__unmute\" to load them."
  }
}
EOF
fi

exit 0
