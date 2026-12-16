"""
Session registry for multi-session coordination.

Tracks active MCP server sessions in a shared JSON file.
Uses flock for safe concurrent access.
"""

import fcntl
import json
import os
import signal
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from shared import (
    SESSIONS_FILE_NAME,
    DEFAULT_HTTP_PORT,
    VOICE_NAME_MAP,
    ALL_VOICE_IDS,
    get_logger,
)

logger = get_logger("session-registry")


def _sessions_path() -> Path:
    """Return the path to the sessions file."""
    return Path.home() / ".local" / "share" / "voicesmith-mcp" / SESSIONS_FILE_NAME


def _ps_pid_exists(pid: int) -> bool:
    """Check process existence via ps. False only on CONFIRMED absence.

    A ps that errors entirely (sandbox, load) returns True — an unknown
    probe must never orphan a session.
    """
    try:
        result = subprocess.run(
            ["ps", "-o", "pid=", "-p", str(pid)],
            capture_output=True, text=True, timeout=2,
        )
        if result.returncode == 0 and result.stdout.strip():
            return True
        if result.returncode == 1:
            return False  # ps ran and found nothing → confirmed dead
        return True  # ps itself failed → unknown, keep the session
    except Exception:
        return True


def _pid_alive(pid: int) -> bool:
    """Check if a process is alive.

    os.kill(pid, 0) is the fast path, but sandboxed agent processes
    (T3 Code's seatbelt runs) get EPERM when signaling OTHER sessions'
    processes. Treating that as "dead" made every cleanup pass wipe the
    whole registry while the sessions were alive. On EPERM, fall back
    to ps.
    """
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return _ps_pid_exists(pid)
    except (OSError, ProcessLookupError):
        return False


def _read_sessions(path: Path) -> list[dict]:
    """Read sessions from file (caller must hold flock)."""
    if not path.exists():
        return []
    try:
        with open(path) as f:
            data = json.load(f)
        return data.get("sessions", [])
    except (json.JSONDecodeError, OSError):
        return []


def _write_sessions(path: Path, sessions: list[dict]) -> None:
    """Write sessions to file (caller must hold flock)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump({"sessions": sessions}, f, indent=2)


def _get_ppid(pid: int) -> int:
    """Get the parent PID of a process. Returns -1 on failure.

    Failure must never be interpreted as orphaning: a transient `ps`
    hiccup (timeout, heavy load) would otherwise mass-SIGTERM healthy
    sessions and wipe the registry.
    """
    try:
        result = subprocess.run(
            ["ps", "-o", "ppid=", "-p", str(pid)],
            capture_output=True, text=True, timeout=2,
        )
        if result.returncode == 0 and result.stdout.strip():
            return int(result.stdout.strip())
    except Exception:
        pass
    return -1


def _session_healthy(session: dict) -> bool:
    """Check if a session is alive and its parent (IDE) is still running.

    Checks:
    1. PID alive — catches crashed server processes
    2. Parent PID — if the parent (Claude Code, Cursor, etc.) died, the
       server is orphaned. On macOS/Linux, orphaned processes get
       reparented to PID 1 (launchd/init).

    Only a CONFIRMED reparent to PID 1 proves orphaning. An unknown
    parent (-1: `ps` failed transiently) keeps the session — a failed
    probe must never orphan-kill a healthy server.
    """
    pid = session.get("pid", 0)
    if not _pid_alive(pid):
        return False

    # Skip further checks for our own PID (we know we're alive)
    if pid == os.getpid():
        return True

    # Check if the server's parent process is still alive.
    # If parent is PID 1 (launchd/init), the IDE exited and the server
    # was reparented — it's orphaned. ppid == -1 means the probe failed
    # (keep the session); a real parent pid means the IDE still runs.
    ppid = _get_ppid(pid)
    if ppid == 1:
        logger.info(
            f"Session '{session.get('name')}' (pid {pid}) orphaned "
            f"(reparented to launchd) — treating as stale"
        )
        try:
            os.kill(pid, signal.SIGTERM)
            logger.info(f"Sent SIGTERM to orphaned process {pid}")
        except OSError:
            pass
        return False

    return True


def _clean_stale(sessions: list[dict]) -> list[dict]:
    """Remove sessions that are dead or orphaned.

    Detection logic:
    1. PID dead → remove immediately
    2. Parent PID is 1 (launchd/init) → IDE exited, server orphaned → kill and remove
    """
    alive = []
    for s in sessions:
        if _session_healthy(s):
            alive.append(s)
        else:
            logger.info(f"Removed stale session: {s.get('name')} (pid {s.get('pid')})")
    return alive


# Voice name priority: American English first, then British, then the rest.
# Within each group, order is curated (not alphabetical).
_VOICE_PRIORITY = [
    # American English - Male
    ("adam", "am_adam"), ("echo", "am_echo"), ("eric", "am_eric"),
    ("fenrir", "am_fenrir"), ("liam", "am_liam"), ("michael", "am_michael"),
    ("onyx", "am_onyx"), ("puck", "am_puck"),
    # American English - Female
    ("nova", "af_nova"), ("bella", "af_bella"), ("heart", "af_heart"),
    ("jessica", "af_jessica"), ("nicole", "af_nicole"), ("river", "af_river"),
    ("sarah", "af_sarah"), ("sky", "af_sky"), ("alloy", "af_alloy"),
    ("aoede", "af_aoede"), ("kore", "af_kore"),
    # British English - Male
    ("daniel", "bm_daniel"), ("fable", "bm_fable"),
    ("george", "bm_george"), ("lewis", "bm_lewis"),
    # British English - Female
    ("alice", "bf_alice"), ("emma", "bf_emma"),
    ("isabella", "bf_isabella"), ("lily", "bf_lily"),
    # Everything else (Spanish, French, Hindi, Italian, Japanese, etc.)
    ("alex", "em_alex"), ("dora", "ef_dora"), ("siwis", "ff_siwis"),
    ("alpha", "hf_alpha"), ("beta", "hf_beta"), ("omega", "hm_omega"),
    ("psi", "hm_psi"), ("sara", "if_sara"), ("nicola", "im_nicola"),
    ("gongitsune", "jf_gongitsune"), ("nezumi", "jf_nezumi"),
    ("tebukuro", "jf_tebukuro"), ("kumo", "jm_kumo"),
    ("xiaobei", "zf_xiaobei"), ("xiaoni", "zf_xiaoni"),
    ("xiaoxiao", "zf_xiaoxiao"), ("xiaoyi", "zf_xiaoyi"),
    ("yunjian", "zm_yunjian"), ("yunxi", "zm_yunxi"),
    ("yunxia", "zm_yunxia"), ("yunyang", "zm_yunyang"),
    # Santa voices last (novelty)
    ("santa", "am_santa"),
]


def _find_available_name(taken_names: set[str], preferred: str) -> tuple[str, str]:
    """Find an available voice name.

    Returns (name, voice_id). Tries the preferred name first,
    then picks from the priority-ordered voice list (American English first,
    then British English, then everything else).
    """
    # Try preferred name
    preferred_lower = preferred.lower()
    if preferred not in taken_names and preferred_lower in VOICE_NAME_MAP:
        return preferred, VOICE_NAME_MAP[preferred_lower]

    # Pick the first available name from the priority list
    for name_lower, voice_id in _VOICE_PRIORITY:
        name = name_lower.capitalize()
        if name not in taken_names:
            return name, voice_id

    # All names taken — shouldn't happen with 54 voices, but fallback
    return preferred, VOICE_NAME_MAP.get(preferred_lower, "am_eric")


def _find_available_port(sessions: list[dict], base_port: int) -> int:
    """Find the lowest available port starting from base_port."""
    used_ports = {s.get("port") for s in sessions}
    port = base_port
    while port in used_ports:
        port += 1
    return port


def register_session(
    preferred_name: str,
    preferred_voice: str,
    base_port: int = DEFAULT_HTTP_PORT,
    tmux_session: Optional[str] = None,
    host: Optional[str] = None,
) -> dict:
    """Register this server as an active session.

    Returns the session dict with assigned name, voice, and port.
    Uses flock on sessions.json for safe concurrent access.
    """
    path = _sessions_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    # Touch the file so flock has something to lock
    if not path.exists():
        _write_sessions(path, [])

    with open(path, "r+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)

        sessions = _read_sessions(path)
        # Aggressive cleanup on startup — use short activity threshold
        # to quickly reclaim names from orphaned servers
        sessions = _clean_stale(sessions)

        taken_names = {s["name"] for s in sessions}

        if preferred_name in taken_names:
            # Wait briefly and retry — the old server may be shutting down
            fcntl.flock(f, fcntl.LOCK_UN)
            time.sleep(2)
            fcntl.flock(f, fcntl.LOCK_EX)
            sessions = _read_sessions(path)
            sessions = _clean_stale(sessions)
            _write_sessions(path, sessions)
            taken_names = {s["name"] for s in sessions}

        if preferred_name in taken_names:
            name, voice = _find_available_name(taken_names, preferred_name)
            logger.warning(
                f"'{preferred_name}' already active. Assigned '{name}' ({voice}) instead."
            )
        else:
            name = preferred_name
            voice = preferred_voice

        port = _find_available_port(sessions, base_port)

        # Read tmux session from env if not provided
        if tmux_session is None:
            tmux_session = os.environ.get("VOICESMITH_TMUX")

        session = {
            "name": name,
            "voice": voice,
            "port": port,
            "pid": os.getpid(),
            "session_id": None,  # Set later by SessionStart hook
            "tmux_session": tmux_session,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "host": host,
        }
        sessions.append(session)
        _write_sessions(path, sessions)

        # flock released when f closes

    logger.info(f"Session registered: {name} ({voice}) on port {port}")
    return session


def rename_session(pid: int, new_name: str, new_voice: str) -> Optional[dict]:
    """Rename this server's session in the registry.

    Updates the name and voice fields for the entry matching pid.
    Returns the updated session dict, or None if PID not found.
    Raises ValueError if new_name is taken by another active session.
    """
    path = _sessions_path()
    if not path.exists():
        return None

    try:
        with open(path, "r+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            sessions = _read_sessions(path)
            sessions = _clean_stale(sessions)

            # Find our entry
            our_entry = None
            for s in sessions:
                if s.get("pid") == pid:
                    our_entry = s
                    break

            if our_entry is None:
                return None

            # Check if new_name is taken by another session
            if new_name != our_entry["name"]:
                for s in sessions:
                    if s.get("name") == new_name and s.get("pid") != pid:
                        raise ValueError(
                            f"'{new_name}' is occupied by another session (pid {s.get('pid')})"
                        )

            our_entry["name"] = new_name
            our_entry["voice"] = new_voice
            _write_sessions(path, sessions)
            return dict(our_entry)
    except ValueError:
        raise
    except OSError as e:
        logger.warning(f"Failed to rename session: {e}")
        return None


def unregister_session() -> None:
    """Remove this server's session from the registry."""
    path = _sessions_path()
    if not path.exists():
        return

    pid = os.getpid()

    try:
        with open(path, "r+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            sessions = _read_sessions(path)
            sessions = [s for s in sessions if s.get("pid") != pid]
            _write_sessions(path, sessions)
    except OSError as e:
        logger.warning(f"Failed to unregister session: {e}")

    logger.info("Session unregistered")


def update_session_id(pid: int, session_id: str) -> Optional[dict]:
    """Set the session_id on this PID's entry and reconcile voice with siblings.

    When the SessionStart hook fires, it sends the session_id to the server.
    The server calls this to:
    1. Set session_id on its own entry
    2. Check if a living sibling (same session_id) already has a voice
    3. If so, adopt that voice (shared session = shared voice)

    Returns the updated session dict, or None if PID not found.
    """
    path = _sessions_path()
    if not path.exists():
        return None

    try:
        with open(path, "r+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            sessions = _read_sessions(path)
            sessions = _clean_stale(sessions)

            # Find our entry
            our_entry = None
            for s in sessions:
                if s.get("pid") == pid:
                    our_entry = s
                    break

            if our_entry is None:
                return None

            # Set session_id
            our_entry["session_id"] = session_id

            # Look for living siblings with the same session_id
            for s in sessions:
                if (s.get("session_id") == session_id
                        and s.get("pid") != pid
                        and _pid_alive(s.get("pid", 0))):
                    # Sibling found — adopt its name and voice
                    if s["name"] != our_entry["name"]:
                        logger.info(
                            f"Adopting sibling voice: {our_entry['name']} → {s['name']} "
                            f"(shared session_id {session_id})"
                        )
                        our_entry["name"] = s["name"]
                        our_entry["voice"] = s["voice"]
                    break

            _write_sessions(path, sessions)
            return dict(our_entry)
    except OSError as e:
        logger.warning(f"Failed to update session_id: {e}")
        return None


def set_session_thread_id(
    pid: int,
    thread_id: str,
    fallback_session: Optional[dict] = None,
) -> Optional[dict]:
    """Attach a T3 Code thread id to a session's registry entry.

    The T3 harness injects T3CODE_THREAD_ID into every MCP server process
    it spawns; the server stamps it here at startup so hardware companions
    can map a VoiceSmith session (and the voice floor holder) to its
    conversation.

    If the PID isn't registered (its entry was wiped by a pre-fix cleanup
    pass), a `fallback_session` dict (name/voice/port/pid/...) is appended
    as a fresh entry with the thread id set — used by the set_thread tool
    so a bind survives even while the registry is recovering.

    Returns the updated session dict, or None if the PID isn't registered
    and no fallback was given.
    """
    path = _sessions_path()

    def _entry_with_tid(entry: dict) -> dict:
        out = dict(entry)
        out["t3_thread_id"] = thread_id
        return out

    def _try_write() -> Optional[dict]:
        # Caller must hold flock.
        sessions = _read_sessions(path)
        for s in sessions:
            if s.get("pid") == pid:
                s["t3_thread_id"] = thread_id
                _write_sessions(path, sessions)
                return dict(s)
        if fallback_session is not None:
            sessions.append(_entry_with_tid(fallback_session))
            _write_sessions(path, sessions)
            return _entry_with_tid(fallback_session)
        return None

    path.parent.mkdir(parents=True, exist_ok=True)
    # Touch the file so flock has something to lock even if it was wiped
    if not path.exists():
        _write_sessions(path, [])

    try:
        with open(path, "r+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            return _try_write()
    except OSError as e:
        logger.warning(f"Failed to set t3_thread_id: {e}")
        return None


def get_active_sessions() -> list[dict]:
    """Return list of active sessions (stale PIDs filtered out)."""
    path = _sessions_path()
    if not path.exists():
        return []

    try:
        with open(path, "r+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            sessions = _read_sessions(path)
            alive = _clean_stale(sessions)
            if len(alive) != len(sessions):
                _write_sessions(path, alive)
            return alive
    except OSError:
        return []


_LAUNCHER_MARKER = "VoiceSmithMCP.app/Contents/MacOS/VoiceSmithMCP"


def _ps_field(pid: int, field: str) -> str:
    try:
        out = subprocess.run(["ps", "-o", f"{field}=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=2)
        return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def find_host(pid: int,
              parent_of=lambda p: int(_ps_field(p, "ppid") or 0),
              command_of=lambda p: _ps_field(p, "command"),
              start_of=lambda p: _ps_field(p, "lstart")) -> Optional[str]:
    """Identify the client process that owns this server, as "pid@start-time"."""
    host = parent_of(pid)
    if host > 1 and _LAUNCHER_MARKER in command_of(host):
        host = parent_of(host)
    if host <= 1:
        return None
    # The start time tells a reused pid apart from the original client.
    return f"{host}@{start_of(host)}"


def _run_dir() -> Path:
    path = _sessions_path().parent / "run"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


PENDING_NOTE_MAX_AGE_S = 600


def _pending_sessions_path() -> Path:
    return _run_dir() / "pending-sessions.json"


def claim_pending_session_id(host: Optional[str]) -> Optional[str]:
    """Take the session ID that this server's client hook left before the server registered."""
    client = str(host or "").split("@", 1)[0]
    if not client.isdigit():
        return None
    client = int(client)
    path = _pending_sessions_path()
    if not path.exists():
        return None
    with open(path, "r+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            notes = json.loads(f.read() or "[]")
        except json.JSONDecodeError:
            notes = []
        if not isinstance(notes, list):
            notes = []
        now = time.time()
        notes = [
            n for n in notes
            if isinstance(n, dict)
            and isinstance(n.get("at"), (int, float))
            and isinstance(n.get("ancestors"), list)
            and now - n["at"] <= PENDING_NOTE_MAX_AGE_S
        ]
        mine = [n for n in notes if client in n["ancestors"]]
        claimed = None
        if mine:
            newest = max(mine, key=lambda n: n["at"])
            claimed = newest.get("session_id") or None
            notes = [n for n in notes if n is not newest]
        f.seek(0)
        f.truncate()
        json.dump(notes, f)
    return claimed
