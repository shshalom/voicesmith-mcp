"""find_host identifies the client (Claude Code, Codex, Cursor) that started a server."""

import session_registry

LAUNCHER = "/Users/x/.local/share/voicesmith-mcp/VoiceSmithMCP.app/Contents/MacOS/VoiceSmithMCP"


def process_table(rows):
    """rows: pid -> (ppid, command, start)."""
    return dict(
        parent_of=lambda pid: rows[pid][0],
        command_of=lambda pid: rows[pid][1],
        start_of=lambda pid: rows[pid][2],
    )


class TestFindHost:
    def test_the_host_is_the_client_that_started_the_launcher(self):
        rows = {
            300: (200, "python server.py", "t3"),
            200: (100, LAUNCHER, "t2"),
            100: (1, "claude", "t1"),
        }
        assert session_registry.find_host(300, **process_table(rows)) == "100@t1"

    def test_without_the_launcher_the_host_is_the_direct_parent(self):
        rows = {300: (150, "python server.py", "t3"), 150: (1, "codex", "t5")}
        assert session_registry.find_host(300, **process_table(rows)) == "150@t5"

    def test_a_reused_pid_is_a_different_host(self):
        first = {300: (100, "python", "a"), 100: (1, "claude", "09:00")}
        later = {300: (100, "python", "a"), 100: (1, "claude", "15:00")}
        assert session_registry.find_host(300, **process_table(first)) != session_registry.find_host(
            300, **process_table(later)
        )

    def test_an_orphaned_server_has_no_host(self):
        rows = {300: (1, "python server.py", "t3")}
        assert session_registry.find_host(300, **process_table(rows)) is None
