"""
VoiceSmith MCP Server

A Model Context Protocol server providing local TTS (Kokoro ONNX) and STT
(faster-whisper) capabilities. Runs over stdio transport.

Usage:
    python server.py          # Normal MCP server mode
    python server.py --test   # Quick smoke test
"""

import asyncio
import json
import os
import platform
import queue as queue_mod
import signal
import subprocess
import sys
import threading
import time
from http.server import HTTPServer, ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from shared import (
    ALL_VOICE_IDS,
    VOICE_METADATA,
    SAMPLE_RATE,
    STT_SAMPLE_RATE,
    SILENCE_THRESHOLD,
    LISTEN_TIMEOUT,
    REGISTRY_SAVE_INTERVAL,
    DEFAULT_HTTP_PORT,
    READY_SOUND,
    SpeakResult,
    ListenResult,
    TTSEngineError,
    STTEngineError,
    VADError,
    get_logger,
)
from config import load_config, save_config, get_config_path, AppConfig
from session_registry import (
    claim_pending_session_id,
    find_host,
    register_session,
    rename_session,
    unregister_session,
    update_session_id,
)
from voice_floor import VoiceFloor, FloorBusyError, get_default_floor
from server_state import read_state, update_state, clamp_volume, is_globally_muted
from tts.media_duck import duck, unduck, is_bluetooth_output


async def _deferred_unduck(paused_apps: list[str], delay: float = 0.3) -> None:
    """Unduck after a brief delay so the MCP response reaches the client first.

    On Bluetooth output, extends the delay to 3s to allow for the HFP → A2DP
    codec switch that macOS performs when the microphone session ends.
    """
    if is_bluetooth_output():
        delay = max(delay, 3.0)
    await asyncio.sleep(delay)
    unduck(paused_apps)

logger = get_logger("server")

# ─── Global State ─────────────────────────────────────────────────────────────

mcp = FastMCP("voicesmith")

# Engine instances (initialized at startup)
_tts_engine = None
_audio_player = None
_speech_queue = None
_stt_engine = None
_vad = None
_mic_capture = None
_registry = None
_config: AppConfig = None

# State flags
_muted = False
_listen_cancel_event: asyncio.Event = None
_listen_active = False
_suppress_duck = False  # Set by speak_then_listen to prevent inner duck/unduck gaps
_wake_queue = queue_mod.Queue(maxsize=1)  # Wake word message queue (menu bar → listen)
_startup_time = time.time()
_last_tool_call = time.time()  # Updated on every MCP tool call
_session_info: dict = None
_event_loop: asyncio.AbstractEventLoop = None
_wake_listener = None
_voice_floor: VoiceFloor = None  # Cross-session speaker+mic arbitration
_session_volume = None  # Per-session volume override (0.0-1.0); None = use global


# ─── Startup / Shutdown ──────────────────────────────────────────────────────

def _init_tts(config: AppConfig):
    """Initialize TTS engine, audio player, and speech queue."""
    global _tts_engine, _audio_player, _speech_queue

    from tts.audio_player import AudioPlayer
    from tts.speech_queue import SpeechQueue

    if config.engine.enabled:
        # Remote mode: models live in the shared engine service (one copy
        # for all sessions instead of ~1.5 GB per session).
        from engine_client import RemoteTTSEngine
        _tts_engine = RemoteTTSEngine()
        _audio_player = AudioPlayer(
            config.tts.audio_player, config.tts.audio_output_device,
            mute_provider=_effective_mute, volume_provider=_playback_gain,
        )
        _speech_queue = SpeechQueue(
            _tts_engine, _audio_player,
            duck_media=config.tts.duck_media,
            phase_reporter=_report_floor_phase,
        )
        logger.info("TTS subsystem initialized (remote engine service)")
        return

    from tts.kokoro_engine import KokoroEngine

    try:
        _tts_engine = KokoroEngine(config.tts.model_path, config.tts.voices_path)
        _audio_player = AudioPlayer(
            config.tts.audio_player, config.tts.audio_output_device,
            mute_provider=_effective_mute, volume_provider=_playback_gain,
        )
        _speech_queue = SpeechQueue(
            _tts_engine, _audio_player,
            duck_media=config.tts.duck_media,
            phase_reporter=_report_floor_phase,
        )
        logger.info("TTS subsystem initialized")
    except TTSEngineError as e:
        logger.error(f"TTS initialization failed: {e}")
        _tts_engine = None


def _init_stt(config: AppConfig):
    """Initialize STT engine, VAD, and mic capture."""
    global _stt_engine, _vad, _mic_capture

    from stt.whisper_engine import WhisperEngine
    from stt.vad import VoiceActivityDetector
    from stt.mic_capture import MicCapture

    try:
        if config.engine.enabled:
            from engine_client import RemoteSTTEngine
            _stt_engine = RemoteSTTEngine()
        else:
            _stt_engine = WhisperEngine(config.stt.model_size, config.stt.language)
    except STTEngineError as e:
        logger.error(f"STT initialization failed: {e}")
        _stt_engine = None

    try:
        _vad = VoiceActivityDetector(threshold=config.stt.vad_threshold)
    except VADError as e:
        logger.warning(f"VAD initialization failed: {e}")
        _vad = None

    if _stt_engine is not None:
        _mic_capture = MicCapture(STT_SAMPLE_RATE, config.stt.audio_input_device)
        logger.info("STT subsystem initialized"
                    + (" (remote engine service)" if config.engine.enabled else ""))


def _init_registry(config: AppConfig):
    """Initialize voice registry."""
    global _registry

    from voice_registry import VoiceRegistry

    config_path = get_config_path()
    _registry = VoiceRegistry(
        config_path=config_path if config_path.exists() else None,
        preloaded_registry=config.voice_registry or None,
        default_voice=config.tts.default_voice,
    )
    logger.info(f"Voice registry initialized ({_registry.size} entries)")


def _init_wake(config: AppConfig):
    """Initialize wake word listener if enabled."""
    global _wake_listener

    if not config.wake_word.enabled:
        logger.info("Wake word listener disabled")
        return

    if _stt_engine is None or _vad is None:
        logger.warning("Cannot start wake listener: STT or VAD not loaded")
        return

    try:
        from wake_listener import WakeWordListener

        tmux_session = os.environ.get("VOICESMITH_TMUX")
        _wake_listener = WakeWordListener(
            stt_engine=_stt_engine,
            vad=_vad,
            wake_model_name=config.wake_word.model,
            threshold=config.wake_word.threshold,
            tmux_session=tmux_session,
            ready_sound=config.wake_word.ready_sound,
            recording_timeout=config.wake_word.recording_timeout,
            no_speech_timeout=config.wake_word.no_speech_timeout,
        )
        _wake_listener.start()
        logger.info("Wake word listener initialized and started")
    except ImportError:
        logger.info("openWakeWord not installed — wake word feature unavailable")
    except Exception as e:
        logger.warning(f"Failed to initialize wake listener: {e}")


# ─── HTTP Listener (Push-to-Talk) ─────────────────────────────────────────────

class _VoiceHTTPHandler(BaseHTTPRequestHandler):
    """HTTP handler for push-to-talk and menu bar app. Runs in a daemon thread."""

    def do_GET(self):
        if self.path == "/status":
            self._handle_status()
        else:
            self.send_error(404)

    def do_POST(self):
        handlers = {
            "/listen": self._handle_listen,
            "/speak": self._handle_speak,
            "/session": self._handle_session_update,
            "/config": self._handle_config,
            "/set_voice": self._handle_set_voice,
            "/stop": self._handle_stop,
            "/mute": self._handle_mute,
            "/unmute": self._handle_unmute,
            "/mute_all": self._handle_mute_all,
            "/mute_subagents": self._handle_mute_subagents,
            "/mute_mic": self._handle_mute_mic,
            "/volume": self._handle_volume,
            "/session_volume": self._handle_session_volume,
            "/t3_thread": self._handle_t3_thread,
            "/wake_enable": self._handle_wake_enable,
            "/wake_disable": self._handle_wake_disable,
            "/transcribe": self._handle_transcribe,
            "/wake_message": self._handle_wake_message,
            "/audio_devices": self._handle_audio_devices,
            "/channel_send": self._handle_channel_send,
        }
        handler = handlers.get(self.path)
        if handler:
            handler()
        else:
            self.send_error(404)

    def _handle_status(self):
        """Extended status matching MCP status tool — used by menu bar app."""
        data = {
            "ready": True,
            "name": _session_info.get("name") if _session_info else None,
            "voice": _session_info.get("voice") if _session_info else None,
            "port": _session_info.get("port") if _session_info else None,
            "pid": _session_info.get("pid") if _session_info else None,
            "session_id": _session_info.get("session_id") if _session_info else None,
            "t3_thread_id": _session_info.get("t3_thread_id") if _session_info else None,
            "tmux_session": _session_info.get("tmux_session") if _session_info else None,
            "started_at": _session_info.get("started_at") if _session_info else None,
            "mcp_connected": _event_loop is not None,
            "uptime_s": round(time.time() - _startup_time),
            "last_tool_call_age_s": round(time.time() - _last_tool_call),
            "muted": _muted,
            "effectively_muted": _effective_mute(),
            "mic_muted": _effective_mic_mute(),
            "is_subagent": _session_is_subagent(),
            "volume": {
                "session": _session_volume,
                "effective": round(_playback_gain(), 3),
            },
            "listening": _listen_active,
            "tts": {
                "loaded": _tts_engine is not None and _tts_engine.is_loaded(),
                "model": "kokoro-v1.0.onnx" if _tts_engine else None,
                "voices": len(ALL_VOICE_IDS) if _tts_engine else 0,
                "duck_media": _config.tts.duck_media if _config else False,
            },
            "stt": {
                "loaded": _stt_engine is not None and _stt_engine.is_loaded(),
                "model": f"whisper-{_config.stt.model_size}" if _stt_engine and _config else None,
                "language": _config.stt.language if _config else None,
                "nudge_on_timeout": _config.stt.nudge_on_timeout if _config else False,
            },
            "vad": {
                "loaded": _vad is not None and _vad.is_loaded(),
            },
            "wake_word": {
                "enabled": _config.wake_word.enabled if _config else False,
                "listening": _wake_listener.is_listening if _wake_listener else False,
                "state": _wake_listener.state if _wake_listener else "disabled",
                "model": _config.wake_word.model if _config else None,
            },
            "queue_depth": _speech_queue.depth if _speech_queue else 0,
            "registry_size": _registry.size if _registry else 0,
            "floor": _floor_status(),
            "engine_service": _engine_service_status(),
        }
        self._json_response(200, data)

    def _handle_session_update(self):
        """Receive session_id from the SessionStart hook and reconcile voice."""
        global _session_info

        params = self._read_json_body()
        if params is None:
            return

        session_id = params.get("session_id")
        if not session_id:
            self._json_response(400, {"error": "missing_session_id"})
            return

        from session_registry import update_session_id
        updated = update_session_id(os.getpid(), session_id)

        if updated:
            _session_info = updated
            logger.info(f"Session updated: session_id={session_id}, name={updated['name']}")
            self._json_response(200, {"success": True, "session": updated})
        else:
            self._json_response(404, {"error": "session_not_found"})

    def _handle_speak(self):
        """Synthesize and play speech via HTTP."""
        if _event_loop is None:
            self._json_response(500, {"error": "server_not_ready"})
            return

        params = self._read_json_body()
        if params is None:
            return

        default_name = _config.main_agent if _config else "Eric"
        name = params.get("name", _session_info.get("name", default_name) if _session_info else default_name)
        text = params.get("text", "")
        speed = params.get("speed", 1.0)
        block = params.get("block", True)

        if not text:
            self._json_response(400, {"error": "missing_text"})
            return

        future = asyncio.run_coroutine_threadsafe(
            speak(name, text, speed, block=block),
            _event_loop,
        )
        try:
            result = future.result(timeout=30)
            self._json_response(200, result)
        except Exception as e:
            self._json_response(500, {"error": "speak_failed", "message": str(e)})

    def _handle_listen(self):
        """Record mic → transcribe → return JSON."""
        if _event_loop is None:
            self._json_response(500, {"error": "server_not_ready"})
            return

        future = asyncio.run_coroutine_threadsafe(
            listen(timeout=15, prompt="push-to-talk", silence_threshold=1.5),
            _event_loop,
        )
        try:
            result = future.result(timeout=30)
            self._json_response(200, result)
        except Exception as e:
            self._json_response(500, {"error": "listen_failed", "message": str(e)})

    def _handle_config(self):
        """Update a config value. Single writer for config.json — prevents race conditions."""
        params = self._read_json_body()
        if params is None:
            return

        key = params.get("key")
        value = params.get("value")
        if not key:
            self._json_response(400, {"error": "missing_key"})
            return

        if _config is None:
            self._json_response(500, {"error": "config_not_loaded"})
            return

        # Navigate dotted key path (e.g., "tts.duck_media")
        parts = key.split(".")
        obj = _config
        for part in parts[:-1]:
            obj = getattr(obj, part, None)
            if obj is None:
                self._json_response(400, {"error": f"invalid_config_key: {key}"})
                return

        field = parts[-1]
        if not hasattr(obj, field):
            self._json_response(400, {"error": f"invalid_config_key: {key}"})
            return

        setattr(obj, field, value)

        try:
            save_config(_config)
        except Exception as e:
            self._json_response(500, {"error": "save_failed", "message": str(e)})
            return

        # Apply side effects
        if key == "wake_word.enabled" and _event_loop:
            tool = wake_enable if value else wake_disable
            try:
                future = asyncio.run_coroutine_threadsafe(tool(), _event_loop)
                future.result(timeout=10)
            except Exception:
                pass

        logger.info(f"Config updated via HTTP: {key} = {value}")
        self._json_response(200, {"success": True, "key": key, "value": value})

    def _handle_set_voice(self):
        """Change session voice. Bridges to async set_voice MCP tool."""
        if _event_loop is None:
            self._json_response(500, {"error": "server_not_ready"})
            return

        params = self._read_json_body()
        if params is None:
            return

        voice = params.get("voice")
        if not voice:
            self._json_response(400, {"error": "missing_voice"})
            return

        name = _session_info.get("name", "Agent") if _session_info else "Agent"
        future = asyncio.run_coroutine_threadsafe(
            set_voice(name, voice),
            _event_loop,
        )
        try:
            result = future.result(timeout=10)
            self._json_response(200, result)
        except Exception as e:
            self._json_response(500, {"error": "set_voice_failed", "message": str(e)})

    def _handle_t3_thread(self):
        """Bind this session to its T3 Code thread (companion-driven)."""
        if _event_loop is None:
            self._json_response(500, {"error": "server_not_ready"})
            return

        params = self._read_json_body()
        if params is None:
            return

        thread_id = params.get("thread_id")
        if not thread_id:
            self._json_response(400, {"error": "missing_thread_id"})
            return

        future = asyncio.run_coroutine_threadsafe(set_thread(thread_id), _event_loop)
        try:
            result = future.result(timeout=15)
            self._json_response(200, result)
        except Exception as e:
            self._json_response(500, {"error": "thread_bind_failed", "message": str(e)})

    def _handle_stop(self):
        """Stop playback and cancel active listen."""
        if _event_loop is None:
            self._json_response(500, {"error": "server_not_ready"})
            return

        future = asyncio.run_coroutine_threadsafe(stop(), _event_loop)
        try:
            result = future.result(timeout=10)
            self._json_response(200, result)
        except Exception as e:
            self._json_response(500, {"error": "stop_failed", "message": str(e)})

    def _handle_mute(self):
        """Mute voice output."""
        global _muted
        _muted = True
        logger.info("Muted via HTTP")
        self._json_response(200, {"success": True, "muted": True})

    def _handle_unmute(self):
        """Unmute voice output."""
        global _muted
        _muted = False
        logger.info("Unmuted via HTTP")
        self._json_response(200, {"success": True, "muted": False})

    def _handle_mute_all(self):
        """Global meeting mute — applies to every session, now and future."""
        params = self._read_json_body()
        if params is None:
            return
        muted = bool(params.get("muted", True))
        state = update_state(mute_all=muted)
        logger.info(f"Mute-all set to {muted} via HTTP")
        self._json_response(200, {"success": True, **state})

    def _handle_mute_subagents(self):
        """Mute agent-spawned sessions only; user's main threads unaffected."""
        params = self._read_json_body()
        if params is None:
            return
        muted = bool(params.get("muted", True))
        state = update_state(mute_subagents=muted)
        logger.info(f"Mute-subagents set to {muted} via HTTP")
        self._json_response(200, {"success": True, **state})

    def _handle_mute_mic(self):
        """Late-night mode: speech stays audible, mic stays closed."""
        params = self._read_json_body()
        if params is None:
            return
        muted = bool(params.get("muted", True))
        state = update_state(mute_mic=muted)
        logger.info(f"Mute-mic set to {muted} via HTTP")
        self._json_response(200, {"success": True, **state})

    def _handle_volume(self):
        """Set the shared default volume (sessions without their own override)."""
        params = self._read_json_body()
        if params is None:
            return
        if "volume" not in params:
            self._json_response(400, {"error": "missing_volume"})
            return
        v = clamp_volume(params.get("volume"))
        state = update_state(volume=v)
        logger.info(f"Global volume set to {v:.2f} via HTTP")
        self._json_response(200, {"success": True, "volume": v, "state": state})

    def _handle_session_volume(self):
        """Set this session's volume override (null clears it)."""
        global _session_volume
        params = self._read_json_body()
        if params is None:
            return
        raw = params.get("volume")
        if raw is None:
            _session_volume = None
            self._json_response(200, {"success": True, "cleared": True,
                                      "volume": _playback_gain()})
            return
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            self._json_response(400, {"error": "invalid_volume"})
            return
        v = clamp_volume(raw)
        _session_volume = v
        logger.info(f"Session volume set to {v:.2f} via HTTP")
        self._json_response(200, {"success": True, "volume": v})

    def _handle_wake_enable(self):
        """Enable wake word listener."""
        if _event_loop is None:
            self._json_response(500, {"error": "server_not_ready"})
            return

        future = asyncio.run_coroutine_threadsafe(wake_enable(), _event_loop)
        try:
            result = future.result(timeout=10)
            self._json_response(200, result)
        except Exception as e:
            self._json_response(500, {"error": "wake_enable_failed", "message": str(e)})

    def _handle_wake_disable(self):
        """Disable wake word listener."""
        if _event_loop is None:
            self._json_response(500, {"error": "server_not_ready"})
            return

        future = asyncio.run_coroutine_threadsafe(wake_disable(), _event_loop)
        try:
            result = future.result(timeout=10)
            self._json_response(200, result)
        except Exception as e:
            self._json_response(500, {"error": "wake_disable_failed", "message": str(e)})

    def _handle_transcribe(self):
        """Transcribe pre-recorded audio without opening the mic."""
        if _event_loop is None:
            self._json_response(500, {"error": "server_not_ready"})
            return

        if _stt_engine is None:
            self._json_response(500, {"error": "stt_unavailable"})
            return

        try:
            content_length = int(self.headers.get("Content-Length", 0))
            if content_length == 0:
                self._json_response(400, {"error": "missing_audio_data"})
                return
            import numpy as np
            audio_bytes = self.rfile.read(content_length)
            audio = np.frombuffer(audio_bytes, dtype=np.float32).copy()
        except Exception as e:
            self._json_response(400, {"error": "invalid_audio", "message": str(e)})
            return

        future = asyncio.run_coroutine_threadsafe(
            _transcribe_audio(audio),
            _event_loop,
        )
        try:
            result = future.result(timeout=30)
            self._json_response(200, result)
        except Exception as e:
            self._json_response(500, {"error": "transcription_failed", "message": str(e)})

    def _handle_wake_message(self):
        """Receive a wake word message from the menu bar app."""
        params = self._read_json_body()
        if params is None:
            return

        text = params.get("text", "")
        if not text:
            self._json_response(400, {"error": "missing_text"})
            return

        # Clear old message, put new one
        while not _wake_queue.empty():
            try:
                _wake_queue.get_nowait()
            except queue_mod.Empty:
                break
        _wake_queue.put({
            "text": text,
            "confidence": params.get("confidence", 1.0),
        })
        logger.info(f"Wake message queued: {text[:50]}")
        self._json_response(200, {"success": True, "queued": True})

    def _handle_channel_send(self):
        """Test: send a channel notification to Claude Code via stdout."""
        params = self._read_json_body()
        if params is None:
            return
        text = params.get("text", "")
        if not text:
            self._json_response(400, {"error": "missing_text"})
            return
        notification = json.dumps({
            "jsonrpc": "2.0",
            "method": "notifications/claude/channel",
            "params": {
                "content": text,
                "meta": {"source": "voicesmith"}
            }
        })
        # Write directly to stdout — the MCP transport to Claude Code
        import sys
        sys.stdout.write(notification + "\n")
        sys.stdout.flush()
        logger.info(f"Channel notification sent: {text[:50]}")
        self._json_response(200, {"success": True, "sent": True})

    def _handle_audio_devices(self):
        """List audio devices — used by menu bar for device picker."""
        if _event_loop is None:
            self._json_response(500, {"error": "server_not_ready"})
            return
        future = asyncio.run_coroutine_threadsafe(list_audio_devices(), _event_loop)
        try:
            result = future.result(timeout=10)
            self._json_response(200, result)
        except Exception as e:
            self._json_response(500, {"error": str(e)})

    def _read_json_body(self):
        """Read and parse JSON body. Returns dict or None (sends error response on failure)."""
        try:
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            return json.loads(body)
        except (json.JSONDecodeError, ValueError):
            self._json_response(400, {"error": "invalid_json"})
            return None

    def _json_response(self, code, data):
        body = json.dumps(data)
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, format, *args):
        """Redirect HTTP logs to our logger instead of stderr."""
        logger.debug(f"HTTP: {format % args}")


def _start_http_listener(port: int):
    """Start the HTTP listener in a daemon thread."""
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), _VoiceHTTPHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        logger.info(f"HTTP listener started on 127.0.0.1:{port}")
    except OSError as e:
        logger.warning(f"Failed to start HTTP listener on port {port}: {e}")


# ─── Shutdown ─────────────────────────────────────────────────────────────────

_shutdown_lock = threading.Lock()
_shutdown_done = False


def _shutdown():
    """Graceful shutdown: stop playback, save registry, unregister session.

    Idempotent and thread-safe: the signal handler, the parent watchdog thread,
    the stdin-EOF path, and atexit can all reach it, and only the first runs.
    """
    global _shutdown_done
    with _shutdown_lock:
        if _shutdown_done:
            return
        _shutdown_done = True
    logger.info("Shutting down...")

    if _speech_queue is not None:
        _speech_queue.stop()

    if _mic_capture is not None:
        _mic_capture.stop()

    if _registry is not None:
        try:
            config_path = get_config_path()
            _registry.save(config_path)
            logger.info("Registry saved on shutdown")
        except Exception as e:
            logger.error(f"Failed to save registry on shutdown: {e}")

    if _wake_listener is not None:
        try:
            _wake_listener.stop()
        except Exception as e:
            logger.error(f"Failed to stop wake listener: {e}")

    try:
        unregister_session()
    except Exception as e:
        logger.error(f"Failed to unregister session: {e}")


# ─── Helpers ─────────────────────────────────────────────────────────────────

def _play_ready_sound():
    """Play a short ready sound (Tink) to signal the user to start speaking."""
    if _effective_mute():
        return
    if platform.system() != "Darwin":
        return
    if not os.path.exists(READY_SOUND):
        return
    try:
        subprocess.run(["afplay", READY_SOUND], capture_output=True, timeout=2)
    except Exception as e:
        logger.debug(f"Ready sound failed: {e}")


# ─── Voice floor (cross-session audio arbitration) ─────────────────────────────

def _floor_enabled() -> bool:
    """Return True if cross-session floor arbitration is active."""
    return (
        _voice_floor is not None
        and _config is not None
        and bool(getattr(_config.coordination, "enabled", True))
    )


def _floor_wait_timeout(default: float) -> float:
    """Return the configured floor wait, falling back to default on bad config."""
    if _config is None:
        return default
    try:
        return float(_config.coordination.floor_wait)
    except (TypeError, ValueError, AttributeError):
        return default


def _session_display_name() -> str:
    """Return this session's name for floor holder reporting."""
    return (_session_info or {}).get("name") or "VoiceSmith"


def _floor_busy_response(exc: FloorBusyError) -> dict:
    """Build a structured floor_busy error identifying the current holder."""
    holder = exc.holder or {}
    held_by = holder.get("name") or f"session pid {holder.get('pid')}"
    purpose = holder.get("purpose") or "audio"
    held_for = ""
    if holder.get("acquired_at"):
        held_for = f" for {round(time.time() - holder['acquired_at'], 1)}s"
    return {
        "success": False,
        "error": "floor_busy",
        "held_by": holder,
        "message": (
            f"The audio channel is in use by {held_by} ({purpose}{held_for}). "
            f"Wait a few seconds and retry, or continue in text."
        ),
    }


def _floor_status() -> dict:
    """Current floor holder for status reporting (menu bar, agents)."""
    if _voice_floor is None:
        return {"held": False}
    holder = _voice_floor.holder_info()
    if holder is None:
        return {"held": False}
    return {"held": True, **holder}


def _engine_service_status() -> dict:
    """Report shared engine service state (never spawns it)."""
    if _config is None or not getattr(_config.engine, "enabled", False):
        return {"enabled": False}
    try:
        from engine_client import service_status
        return {"enabled": True, **service_status()}
    except Exception:
        return {"enabled": True, "running": False}


def _report_floor_phase(phase: str) -> None:
    """Bridge SpeechQueue's per-chunk phases to the floor sidecar."""
    if _voice_floor is not None:
        _voice_floor.set_phase(phase)


# ─── Mute + volume (global state × session overrides) ────────────────────────

def _session_is_subagent() -> bool:
    """Is this session an agent-spawned child rather than a user thread?

    T3 Code gives user-created top-level threads plain UUID ids, while
    agent-spawned child threads get prefixed ids containing ':' (e.g.
    "thread:delegated-task:...", "mcp:launch:...", "thread:provider:...").
    Sessions without a bound thread id are treated as main threads — the
    safe default for mute_subagents is to only mute identifiable children.
    """
    tid = (_session_info or {}).get("t3_thread_id") or os.environ.get("T3CODE_THREAD_ID")
    return bool(tid) and ":" in str(tid)


def _effective_mute() -> bool:
    """True when this session must stay silent right now.

    Mute sources (any one suffices):
    - this session's own mute (MCP mute tool / menu bar per-session mute)
    - the shared "mute all" flag (meeting mode — applies to every session,
      including ones spawned after the flag was set)
    - the shared "mute subagents" flag, when this session is a subagent

    Note: the shared "mute mic" flag is NOT here — it blocks the mic while
    leaving speech audible, so it is checked by _effective_mic_mute().
    """
    if _muted:
        return True
    state = read_state()
    if state.get("mute_all"):
        return True
    if state.get("mute_subagents") and _session_is_subagent():
        return True
    return False


def _effective_mic_mute() -> bool:
    """True when this session's microphone must stay closed right now.

    Everything that mutes speech (see _effective_mute) also mutes the
    mic, plus the shared "mute mic" flag — late-night mode: the user can
    still hear agents, but never has to speak an answer.
    """
    if _effective_mute():
        return True
    return bool(read_state().get("mute_mic"))


def _playback_gain() -> float:
    """Playback gain for this session: per-session override, else global."""
    if _session_volume is not None:
        return clamp_volume(_session_volume)
    return clamp_volume(read_state().get("volume", 1.0))


# ─── MCP Tools ────────────────────────────────────────────────────────────────

@mcp.tool()
async def speak(name: str, text: str, speed: float = 1.0, block: bool = True) -> dict:
    """Synthesize and play speech for a named agent.

    Args:
        name: Agent name (e.g., "Eric", "Nova"). Maps to a voice via the registry.
        text: The text to speak.
        speed: Speech speed multiplier (default 1.0).
        block: Whether to wait for playback to complete (default true).
    """
    _capture_event_loop()

    # If the AI uses the preferred name (main_agent or last_voice_name) but
    # this session was assigned a different name (because the preferred name
    # was taken by another active session), inform the caller.
    if _session_info and _config:
        preferred = _config.last_voice_name or _config.main_agent
        if name == preferred and _session_info["name"] != preferred:
            return {
                "success": False,
                "error": "name_occupied",
                "message": f"'{preferred}' is occupied by another session. "
                           f"This session is '{_session_info['name']}'. "
                           f"Use name='{_session_info['name']}' instead.",
                "session_name": _session_info["name"],
                "session_voice": _session_info["voice"],
            }

    if _tts_engine is None or _speech_queue is None:
        return {"success": False, "error": "tts_unavailable", "message": "TTS engine not loaded"}

    if _effective_mute():
        voice_id, auto_assigned = _registry.get_voice(name)
        if block:
            return {"success": True, "voice": voice_id, "auto_assigned": auto_assigned,
                    "duration_ms": 0, "synthesis_ms": 0, "muted": True}
        else:
            return {"success": True, "voice": voice_id, "auto_assigned": auto_assigned,
                    "queued": True, "muted": True}

    voice_id, auto_assigned = _registry.get_voice(name)

    if not block:
        # Fire-and-forget: schedule a background task that acquires the
        # voice floor itself, so queued speech never overlaps another
        # session's playback or an open mic.
        asyncio.create_task(_speak_background(text, voice_id, speed))
        return {
            "success": True,
            "voice": voice_id,
            "auto_assigned": auto_assigned,
            "queued": True,
        }

    # Cross-session floor: serialize against other sessions' speak/listen.
    # purpose "synthesizing": nothing is audible yet — SpeechQueue refines
    # to "speak" at actual playback of each chunk.
    if _floor_enabled():
        try:
            await _voice_floor.acquire(
                "synthesizing", _session_display_name(),
                wait_timeout=_floor_wait_timeout(20.0),
            )
        except FloorBusyError as e:
            return _floor_busy_response(e)

    # Pause wake listener during TTS to prevent it hearing our own speech
    wake_was_listening = _wake_listener is not None and _wake_listener.is_listening
    if wake_was_listening and block:
        _wake_listener.yield_mic()

    try:
        result = await _speech_queue.speak(text, voice_id, speed, block)

        response = {
            "success": result.success,
            "voice": voice_id,
            "auto_assigned": auto_assigned,
            "duration_ms": round(result.duration_ms, 1),
            "synthesis_ms": round(result.synthesis_ms, 1),
        }
        if result.stopped:
            response["stopped"] = True  # mute engaged mid-utterance
    except asyncio.CancelledError:
        # User interrupted (Escape key) — stop audio immediately
        if _speech_queue is not None:
            _speech_queue.stop()
        logger.info("speak cancelled by user — audio stopped")
        # Re-raise so the MCP framework handles cancellation properly
        raise
    except Exception as e:
        logger.error(f"speak failed: {e}")
        response = {"success": False, "error": "speak_failed", "message": str(e)}
    finally:
        # Resume wake listener after TTS (after floor release, so the wake
        # loop doesn't open the mic against a floor we still hold)
        if _floor_enabled():
            _voice_floor.release()
        if wake_was_listening and block and _wake_listener is not None:
            _wake_listener.reclaim_mic()

    return response


async def _speak_background(text: str, voice_id: str, speed: float) -> None:
    """Fire-and-forget speak that queues politely on the voice floor.

    Used by speak(block=False). Unlike the blocking path, a busy floor
    beyond the wait timeout causes the utterance to be dropped (logged)
    rather than surfaced, since the caller already got a "queued" response.
    """
    if _floor_enabled():
        try:
            await _voice_floor.acquire(
                "synthesizing", _session_display_name(),
                wait_timeout=max(_floor_wait_timeout(20.0), 60.0),
            )
        except FloorBusyError:
            logger.warning("Background speak dropped — voice floor stayed busy")
            return
    try:
        await _speech_queue.speak(text, voice_id, speed, block=True)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"Background speak failed: {e}")
    finally:
        if _floor_enabled():
            _voice_floor.release()


@mcp.tool()
async def export_speech(name: str, text: str, output_path: str, speed: float = 1.0) -> dict:
    """Synthesize speech and save it to an audio file (no playback).

    Like `speak`, but instead of playing audio it renders the synthesized
    samples to a file and returns the path plus timing. Useful for building
    videos and screencasts, archiving narration, or batch TTS.

    Args:
        name: Agent/voice name (e.g., "George", "Nova"). Maps to a voice via the registry.
        text: The text to synthesize.
        output_path: Where to write the audio file. The extension sets the format
            (".wav" recommended; other soundfile formats like .flac also work).
            Parent directories are created if missing.
        speed: Speech speed multiplier (default 1.0).
    """
    _capture_event_loop()

    if _tts_engine is None:
        return {"success": False, "error": "tts_unavailable", "message": "TTS engine not loaded"}

    voice_id, auto_assigned = _registry.get_voice(name)

    try:
        out = Path(output_path).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)

        def _render():
            import soundfile as sf
            res = _tts_engine.synthesize(text, voice_id, speed)
            sf.write(str(out), res.samples, res.sample_rate)
            return res

        result = await asyncio.to_thread(_render)
    except Exception as e:
        logger.error(f"export_speech failed: {e}")
        return {"success": False, "error": "export_failed", "message": str(e)}

    return {
        "success": True,
        "voice": voice_id,
        "auto_assigned": auto_assigned,
        "path": str(out),
        "duration_ms": round(result.duration_ms, 1),
        "synthesis_ms": round(result.synthesis_ms, 1),
        "sample_rate": result.sample_rate,
    }


@mcp.tool()
async def _transcribe_audio(audio) -> dict:
    """Transcribe provided audio data using faster-whisper (no mic)."""
    try:
        loop = asyncio.get_running_loop()
        start = time.perf_counter()
        result = await loop.run_in_executor(
            None, _stt_engine.transcribe, audio, STT_SAMPLE_RATE
        )
        elapsed_ms = (time.perf_counter() - start) * 1000
        return {
            "success": True,
            "text": result.text,
            "confidence": round(result.confidence, 3),
            "duration_ms": round(elapsed_ms, 1),
            "transcription_ms": round(result.transcription_ms, 1),
        }
    except Exception as e:
        logger.error(f"Audio transcription failed: {e}")
        return {"success": False, "error": "transcription_failed", "message": str(e)}


async def _listen_wake(timeout: float) -> dict:
    """Poll wake message queue until a message arrives or timeout.

    Does NOT set _listen_active — this is queue polling, not mic recording.
    The menu bar icon should not show the orange indicator during wake polling.
    """
    start = time.time()
    try:
        while time.time() - start < timeout:
            try:
                msg = _wake_queue.get_nowait()
                return {
                    "success": True,
                    "text": msg["text"],
                    "source": "wake",
                    "confidence": msg.get("confidence", 1.0),
                }
            except queue_mod.Empty:
                await asyncio.sleep(1)
        return {"success": False, "error": "timeout", "message": "No wake message received within timeout"}
    finally:
        pass  # No cleanup needed — wake mode doesn't use mic or set _listen_active


@mcp.tool()
async def listen(timeout: float = 15, prompt: str = "", silence_threshold: float = 1.5, mode: str = "mic") -> dict:
    """Activate the microphone, record speech, and return transcribed text.

    Args:
        timeout: Maximum seconds to wait for speech (default 15).
        prompt: Optional context about what the AI is asking.
        silence_threshold: Seconds of silence before stopping (default 1.5).
        mode: "mic" (default) to record from microphone, or "wake" to wait for
              a wake word message from the VoiceSmith menu bar app. In wake mode,
              the mic is NOT opened — the tool polls a message queue and returns
              when a message arrives (posted via POST /wake_message).
    """
    # Wake mode: poll message queue, no mic
    if mode == "wake":
        return await _listen_wake(timeout)

    global _listen_active, _listen_cancel_event

    if _stt_engine is None or _mic_capture is None:
        return {"success": False, "error": "stt_unavailable", "message": "STT engine not loaded"}

    if _effective_mic_mute():
        return {"success": False, "error": "muted",
                "message": "Microphone is muted (session mute, mute-all, or mute-mic). "
                           "Fall back to text input."}

    if _listen_active:
        return {"success": False, "error": "mic_busy", "message": "Another listen call is in progress"}

    # Cross-session floor: don't open the mic while another session is
    # speaking (it would record their TTS as user speech) or listening.
    # purpose "processing" covers the pre-mic window (wake yield, duck);
    # it flips to "listen" the moment the mic is actually live.
    if _floor_enabled():
        try:
            await _voice_floor.acquire(
                "processing", _session_display_name(),
                wait_timeout=min(_floor_wait_timeout(20.0), timeout + 5.0),
            )
        except FloorBusyError as e:
            return _floor_busy_response(e)

    # Yield mic from wake listener if active
    if _wake_listener is not None and _wake_listener.is_listening:
        _wake_listener.yield_mic()

    _listen_active = True
    _listen_cancel_event = asyncio.Event()

    if prompt:
        logger.info(f"Listening (prompt: {prompt})")

    # Duck media while recording so the mic doesn't pick up playback
    # Skip if speak_then_listen already holds the duck
    paused_apps = duck() if (_config and _config.tts.duck_media and not _suppress_duck) else []
    mute_watch_task = None

    try:
        loop = asyncio.get_running_loop()

        start = time.perf_counter()

        # Reset VAD state from any prior recording (LSTM hidden state + context)
        _vad.reset()

        # Play the ready sound AFTER the mic is live (via on_ready callback)
        # so the user doesn't start speaking into a dead mic.
        # The same callback marks the exact mic-open moment on the floor
        # sidecar ("listen"), for status-light companions.
        def _on_mic_ready():
            if _floor_enabled():
                _voice_floor.set_phase("listen")
            if prompt != "push-to-talk":
                _play_ready_sound()

        ready_cb = _on_mic_ready

        # Mid-recording mute watchdog: if a global mute or mic-mute engages
        # while the mic is open, close the mic within ~0.5s instead of
        # recording up to the full timeout.
        async def _mute_watch():
            while True:
                if _effective_mic_mute():
                    _listen_cancel_event.set()
                    return
                await asyncio.sleep(0.5)

        mute_watch_task = asyncio.create_task(_mute_watch())

        # Record audio with VAD
        audio = await _mic_capture.record(
            vad=_vad,
            timeout=timeout,
            silence_threshold=silence_threshold,
            cancel_event=_listen_cancel_event,
            on_ready=ready_cb,
        )

        if _listen_cancel_event.is_set():
            return {"success": False, "cancelled": True}

        if audio is None:
            return {"success": False, "error": "timeout", "message": "No speech detected within timeout"}

        recording_ms = (time.perf_counter() - start) * 1000

        # Mic closed, Whisper about to run — refine the floor phase.
        if _floor_enabled():
            _voice_floor.set_phase("transcribing")

        # Transcribe
        result = await loop.run_in_executor(
            None, _stt_engine.transcribe, audio, STT_SAMPLE_RATE
        )

        total_ms = (time.perf_counter() - start) * 1000

        return {
            "success": True,
            "text": result.text,
            "confidence": round(result.confidence, 3),
            "duration_ms": round(total_ms, 1),
            "transcription_ms": round(result.transcription_ms, 1),
        }
    except Exception as e:
        logger.error(f"listen failed: {e}")
        return {"success": False, "error": "listen_failed", "message": str(e)}
    finally:
        if mute_watch_task is not None:
            mute_watch_task.cancel()
        if paused_apps:
            asyncio.create_task(_deferred_unduck(paused_apps))
        _listen_active = False
        _listen_cancel_event = None
        if _floor_enabled():
            # Release the floor before reclaiming the mic for the wake
            # listener, so the wake loop reopens against a free floor.
            _voice_floor.release()
        # Reclaim mic for wake listener
        if _wake_listener is not None:
            _wake_listener.reclaim_mic()


@mcp.tool()
async def speak_then_listen(
    name: str,
    text: str,
    speed: float = 1.0,
    timeout: float = 15,
    silence_threshold: float = 1.5,
) -> dict:
    """Speak a question and immediately listen for the answer in one atomic call.

    Args:
        name: Agent name for the voice.
        text: The question to speak.
        speed: Speech speed (default 1.0).
        timeout: Max seconds to wait for response (default 15).
        silence_threshold: Seconds of silence before stopping (default 1.5).
    """
    global _suppress_duck

    # Acquire the voice floor ONCE for the entire speak→listen operation.
    # Inner speak()/listen() calls re-enter (same task), so no other
    # session can start talking between our question and our open mic —
    # the gap that previously let a sibling session barge in.
    if _floor_enabled():
        try:
            await _voice_floor.acquire(
                "speak_then_listen", _session_display_name(),
                wait_timeout=_floor_wait_timeout(20.0),
            )
        except FloorBusyError as e:
            return {"speak": _floor_busy_response(e),
                    "listen": {"success": False, "error": "skipped"}}

    # Duck once for the entire speak+listen operation to avoid a
    # brief unduck gap between speak finishing and listen starting.
    should_duck = _config and _config.tts.duck_media
    paused_apps = duck() if should_duck else []

    # Suppress inner ducking in SpeechQueue and listen()
    saved_queue_duck = _speech_queue._duck_media if _speech_queue else False
    if _speech_queue and should_duck:
        _speech_queue._duck_media = False
    _suppress_duck = True

    try:
        speak_result = await speak(name, text, speed, block=True)

        if not speak_result.get("success"):
            return {"speak": speak_result, "listen": {"success": False, "error": "skipped"}}

        listen_result = await listen(timeout=timeout, silence_threshold=silence_threshold)

        # Optionally speak a nudge on timeout to prompt user to type instead
        if (listen_result.get("error") == "timeout"
                and _config and _config.stt.nudge_on_timeout
                and _speech_queue):
            nudge_text = "I didn't catch that. Go ahead and type it."
            voice, _ = _registry.get_voice(name) if _registry else (None, False)
            if voice and _tts_engine:
                try:
                    result = _tts_engine.synthesize(nudge_text, voice, speed)
                    _audio_player.play(result.samples, result.sample_rate)
                    listen_result["nudge_spoken"] = True
                except Exception:
                    pass

        return {"speak": speak_result, "listen": listen_result}
    finally:
        _suppress_duck = False
        if _speech_queue:
            _speech_queue._duck_media = saved_queue_duck
        if paused_apps:
            asyncio.create_task(_deferred_unduck(paused_apps))
        if _floor_enabled():
            _voice_floor.release()


@mcp.tool()
async def list_voices() -> dict:
    """List all available Kokoro voices."""
    return {
        "voices": VOICE_METADATA,
        "total": len(VOICE_METADATA),
    }


@mcp.tool()
async def list_audio_devices() -> dict:
    """List available audio input and output devices.

    Returns input devices (microphones) and output devices (speakers/headphones)
    with their names and indices. Use these to configure audio_input_device
    and audio_output_device in config.
    """
    result = {"input": [], "output": []}

    # Input devices (sounddevice)
    try:
        import sounddevice as sd
        devices = sd.query_devices()
        for i, d in enumerate(devices):
            if d["max_input_channels"] > 0:
                result["input"].append({
                    "index": i,
                    "name": d["name"],
                    "channels": d["max_input_channels"],
                    "default": i == sd.default.device[0],
                })
            if d["max_output_channels"] > 0:
                result["output"].append({
                    "index": i,
                    "name": d["name"],
                    "channels": d["max_output_channels"],
                    "default": i == sd.default.device[1],
                })
    except Exception as e:
        result["error"] = f"sounddevice query failed: {e}"

    # Output devices (mpv)
    if _audio_player and _audio_player._player_command == "mpv":
        try:
            import subprocess
            proc = subprocess.run(
                ["mpv", "--audio-device=help"],
                capture_output=True, text=True, timeout=5,
            )
            mpv_devices = []
            for line in proc.stdout.split("\n"):
                line = line.strip()
                if line.startswith("'") and "'" in line[1:]:
                    parts = line.split("'", 2)
                    if len(parts) >= 3:
                        mpv_devices.append({
                            "id": parts[1],
                            "name": parts[2].strip().strip("()").strip(),
                        })
            if mpv_devices:
                result["mpv_output"] = mpv_devices
        except Exception:
            pass

    # Current config
    if _config:
        result["current"] = {
            "input_device": _config.stt.audio_input_device,
            "output_device": _config.tts.audio_output_device,
        }

    return result


@mcp.tool()
async def get_voice_registry() -> dict:
    """Get current agent-to-voice mappings."""
    if _registry is None:
        return {"error": "Registry not initialized"}

    registry = _registry.get_registry()
    pool = _registry.get_available_pool()
    return {
        "registry": registry,
        "available_pool": pool,
        "total_assigned": len(registry),
        "total_available": len(pool),
    }


@mcp.tool()
async def set_voice(name: str, voice: str) -> dict:
    """Assign or reassign a voice to an agent name.

    Also renames the session so name and voice always match.
    The name is derived from the voice ID (e.g., "am_fenrir" -> "Fenrir").
    If the derived name is taken by another session, returns name_occupied error.

    Args:
        name: Agent name to assign.
        voice: Kokoro voice ID (e.g., "am_eric"). Must be valid.
    """
    if _registry is None:
        return {"success": False, "error": "registry_unavailable"}

    if voice not in ALL_VOICE_IDS:
        return {
            "success": False,
            "error": "invalid_voice",
            "message": f"Voice '{voice}' not found. Use list_voices to see available options.",
        }

    # Derive canonical name from voice ID (e.g., "am_fenrir" -> "Fenrir")
    # The voice ID format is {prefix}_{name}, so split on underscore and capitalize
    parts = voice.split("_", 1)
    new_name = parts[1].capitalize() if len(parts) == 2 else name

    old_name = _session_info["name"] if _session_info else name

    # Update sessions.json with conflict check
    if _session_info:
        try:
            updated = rename_session(os.getpid(), new_name, voice)
            if updated:
                _session_info.update(updated)
        except ValueError:
            return {
                "success": False,
                "error": "name_occupied",
                "message": f"'{new_name}' is occupied by another session.",
            }

    # Update voice registry (remove old entry, add new)
    _registry.rename_voice(old_name, new_name, voice)

    # Persist last voice name so it survives session restart / resume
    if _config is not None:
        _config.last_voice_name = new_name
        try:
            save_config(_config)
        except Exception as e:
            logger.warning(f"Failed to persist last_voice_name: {e}")

    result = {"success": True, "name": new_name, "voice": voice}
    if old_name != new_name:
        result["previous_name"] = old_name
    return result


@mcp.tool()
async def stop() -> dict:
    """Stop any currently playing audio and cancel any active listen recording."""
    stopped_playback = False
    cancelled_listen = False

    if _speech_queue is not None:
        stopped_playback = _speech_queue.stop()

    if _listen_cancel_event is not None:
        _listen_cancel_event.set()
        cancelled_listen = True

    if _mic_capture is not None and _mic_capture.is_recording:
        _mic_capture.stop()
        cancelled_listen = True

    return {
        "success": True,
        "stopped_playback": stopped_playback,
        "cancelled_listen": cancelled_listen,
    }


@mcp.tool()
async def set_thread(thread_id: str) -> dict:
    """Bind this VoiceSmith session to its T3 Code conversation thread.

    Call once, early, with YOUR OWN T3 thread id (your coordinator or
    companion knows it). Maps this voice session to its conversation so
    hardware companions (Codex Micro) and the menu bar can show which
    thread is speaking or listening. Idempotent; also repairs a registry
    entry that was wiped by an old cleanup pass.
    """
    global _session_info
    _capture_event_loop()

    if not thread_id or not isinstance(thread_id, str):
        return {"success": False, "error": "missing_thread_id"}

    from session_registry import set_session_thread_id

    fallback = None
    if set_session_thread_id(os.getpid(), thread_id) is None:
        # Our registry entry is gone (pre-fix cleanup passes wiped the
        # registry while sessions ran). Re-create it from what we know.
        if _session_info is None:
            return {"success": False, "error": "session_not_found",
                    "message": "No session metadata to register against."}
        fallback = {
            "name": _session_info.get("name"),
            "voice": _session_info.get("voice"),
            "port": _session_info.get("port"),
            "pid": os.getpid(),
            "session_id": _session_info.get("session_id"),
            "tmux_session": _session_info.get("tmux_session"),
            "started_at": _session_info.get("started_at"),
        }

    updated = set_session_thread_id(os.getpid(), thread_id, fallback_session=fallback)
    if updated is None:
        return {"success": False, "error": "thread_bind_failed"}

    _session_info = updated
    # Stamp the thread id onto every floor sidecar write from now on, so
    # companions see it on the very next hold without a restart.
    if _voice_floor is not None:
        _voice_floor.set_default_extra({"thread_id": thread_id})
    logger.info(f"Session bound to T3 thread {thread_id}")
    return {"success": True, "thread_id": thread_id, "name": updated.get("name")}


@mcp.tool(name="mute")
async def mute_tool() -> dict:
    """Mute THIS session's voice output. Speak still returns success but no audio plays.

    Note: this only mutes this session. Global meeting mute is the
    menu bar's "Mute All" (or the shared state's mute_all flag), which
    applies to every session including ones spawned later.
    """
    global _muted
    _muted = True
    logger.info("Voice muted")
    return {"success": True, "muted": True}


@mcp.tool(name="unmute")
async def unmute_tool() -> dict:
    """Unmute this session's voice output (session-level mute only —
    a global "mute all" or "mute subagents" set outside this session still applies)."""
    global _muted
    _muted = False
    logger.info("Voice unmuted")
    return {"success": True, "muted": False}


@mcp.tool()
async def set_volume(volume: float, scope: str = "session") -> dict:
    """Set VoiceSmith playback volume (affects this server's speaker output only).

    Args:
        volume: 0.0 (silent) to 1.0 (full). Values 1-100 are treated as
            percentages and scaled. This adjusts VoiceSmith's own gain, so
            it works even when agents speak through a different output
            device than the system default — no device switching needed.
        scope: "session" (default) sets this session's volume, overriding
            the global one. "all" sets the shared default that every
            session without its own override uses (including future ones).
    """
    global _session_volume
    _capture_event_loop()

    if isinstance(volume, bool) or not isinstance(volume, (int, float)):
        return {"success": False, "error": "invalid_volume",
                "message": "Pass a number between 0.0 and 1.0 (or 1-100 as a percent)."}
    v = clamp_volume(volume)
    if scope == "all":
        update_state(volume=v)
        logger.info(f"Global VoiceSmith volume set to {v:.2f}")
        return {"success": True, "scope": "all", "volume": v}
    if scope != "session":
        return {"success": False, "error": "invalid_scope",
                "message": "scope must be 'session' or 'all'."}
    _session_volume = v
    logger.info(f"Session volume set to {v:.2f}")
    return {"success": True, "scope": "session", "volume": v}


@mcp.tool()
async def wake_enable() -> dict:
    """Start the wake word listener for user-initiated voice input."""
    global _wake_listener
    if _wake_listener is not None and _wake_listener.is_listening:
        return {"success": True, "already_listening": True}

    if _wake_listener is None:
        # Try to initialize
        _init_wake(_config)

    if _wake_listener is not None:
        _wake_listener.start()
        return {"success": True, "wake_word": _config.wake_word.model, "listening": True}

    return {"success": False, "error": "wake_unavailable",
            "message": "openWakeWord not installed. Install with: --with-voice-wake"}


@mcp.tool()
async def wake_disable() -> dict:
    """Stop the wake word listener and release the microphone."""
    if _wake_listener is not None:
        _wake_listener.stop()
        return {"success": True, "listening": False}
    return {"success": True, "listening": False, "was_disabled": True}


@mcp.tool()
async def status() -> dict:
    """Report server health and component status."""
    uptime_s = round(time.time() - _startup_time)

    result = {
        "tts": {
            "loaded": _tts_engine is not None and _tts_engine.is_loaded(),
            "model": "kokoro-v1.0.onnx" if _tts_engine else None,
            "voices": len(ALL_VOICE_IDS) if _tts_engine else 0,
        },
        "stt": {
            "loaded": _stt_engine is not None and _stt_engine.is_loaded(),
            "model": f"whisper-{_config.stt.model_size}" if _stt_engine and _config else None,
            "language": _config.stt.language if _config else None,
        },
        "vad": {
            "loaded": _vad is not None and _vad.is_loaded(),
        },
        "muted": _muted,
        "mute": {
            "session": _muted,
            "all": is_globally_muted(),
            "subagents": bool(read_state().get("mute_subagents")),
            "mic": bool(read_state().get("mute_mic")),
            "is_subagent": _session_is_subagent(),
            "effective": _effective_mute(),
            "listen_effective": _effective_mic_mute(),
        },
        "volume": {
            "session": _session_volume,
            "global": clamp_volume(read_state().get("volume", 1.0)),
            "effective": round(_playback_gain(), 3),
        },
        "uptime_s": uptime_s,
        "registry_size": _registry.size if _registry else 0,
        "queue_depth": _speech_queue.depth if _speech_queue else 0,
        "session": _session_info,
        "floor": _floor_status(),
        "engine_service": _engine_service_status(),
        "wake_word": {
            "enabled": _config.wake_word.enabled if _config else False,
            "listening": _wake_listener.is_listening if _wake_listener else False,
            "state": _wake_listener.state if _wake_listener else "disabled",
            "model": _config.wake_word.model if _config else None,
            "tmux_session": _session_info.get("tmux_session") if _session_info else None,
        },
    }
    return result


# ─── Server Lifecycle ─────────────────────────────────────────────────────────

def _run_smoke_test():
    """Quick smoke test: load engines, synthesize one sentence."""
    logger.info("Running smoke test...")
    config = load_config()
    _init_tts(config)
    _init_stt(config)
    _init_registry(config)

    results = []

    if _tts_engine and _tts_engine.is_loaded():
        logger.info("TTS: OK")
        results.append("TTS: OK")
    else:
        logger.error("TTS: FAILED")
        results.append("TTS: FAILED")

    if _stt_engine and _stt_engine.is_loaded():
        logger.info("STT: OK")
        results.append("STT: OK")
    else:
        logger.error("STT: FAILED")
        results.append("STT: FAILED")

    if _vad and _vad.is_loaded():
        logger.info("VAD: OK")
        results.append("VAD: OK")
    else:
        logger.warning("VAD: FAILED")
        results.append("VAD: FAILED")

    if _registry:
        voice_id, auto = _registry.get_voice("Eric")
        logger.info(f"Registry: OK (Eric -> {voice_id})")
        results.append(f"Registry: OK (Eric -> {voice_id})")

    # Try synthesis if TTS is available
    if _tts_engine and _tts_engine.is_loaded():
        try:
            result = _tts_engine.synthesize("Hello, this is a smoke test.", "am_eric", 1.0)
            logger.info(f"Synthesis: OK ({result.duration_ms:.0f}ms audio in {result.synthesis_ms:.0f}ms)")
            results.append("Synthesis: OK")

            if _audio_player:
                playback = _audio_player.play(result.samples, result.sample_rate)
                if playback.success:
                    logger.info("Playback: OK")
                    results.append("Playback: OK")
                else:
                    logger.error(f"Playback: FAILED ({playback.error})")
                    results.append("Playback: FAILED")
        except Exception as e:
            logger.error(f"Synthesis: FAILED ({e})")
            results.append("Synthesis: FAILED")

    print("\n".join(results), file=sys.stderr)


def main():
    """Entry point."""
    global _config, _listen_cancel_event, _session_info, _event_loop, _voice_floor

    if "--test" in sys.argv:
        _run_smoke_test()
        return

    # Load configuration
    _config = load_config()
    _sweep_stale_config_temps(get_config_path().parent)

    # Set log level
    log_level = getattr(__import__("logging"), _config.log_level.upper(), None)
    if log_level:
        logger.setLevel(log_level)

    logger.info("Starting VoiceSmith MCP Server...")

    # Initialize subsystems
    _init_tts(_config)
    _init_stt(_config)
    _init_registry(_config)
    _init_wake(_config)

    # Check if at least one engine loaded
    tts_ok = _tts_engine is not None and _tts_engine.is_loaded()
    stt_ok = _stt_engine is not None and _stt_engine.is_loaded()

    if not tts_ok and not stt_ok:
        logger.error("Both TTS and STT failed to load. Cannot start server.")
        logger.error(f"TTS model path: {_config.tts.model_path}")
        logger.error(f"STT model size: {_config.stt.model_size}")
        _exit_process(1)  # not sys.exit: engine thread pools are already running

    if not tts_ok:
        logger.warning("TTS failed to load. Running with STT only.")
    if not stt_ok:
        logger.warning("STT failed to load. Running with TTS only.")

    logger.info(f"Server ready (TTS: {'OK' if tts_ok else 'FAILED'}, STT: {'OK' if stt_ok else 'FAILED'})")

    # Determine preferred name: use last_voice_name if set (resume scenario)
    if _config.last_voice_name:
        preferred_name = _config.last_voice_name
        preferred_voice = _config.voice_registry.get(
            preferred_name, _config.tts.default_voice
        )
        logger.info(f"Resuming with last voice: {preferred_name} ({preferred_voice})")
    else:
        preferred_name = _config.main_agent
        preferred_voice = _config.tts.default_voice

    # Register session for multi-session coordination
    host = find_host(os.getpid())
    _session_info = register_session(
        preferred_name=preferred_name,
        preferred_voice=preferred_voice,
        base_port=_config.http_port,
        host=host,
    )
    try:
        pending = claim_pending_session_id(host)
        if pending:
            _session_info.update(update_session_id(os.getpid(), pending) or {})
    except Exception as e:
        logger.warning(f"Could not claim a pending session id: {e}")

    # Attach this session to its T3 Code thread (injected by the harness
    # into every MCP server process it spawns). Lets hardware companions
    # map the voice floor holder back to the conversation that's talking
    # or listening.
    t3_thread_id = os.environ.get("T3CODE_THREAD_ID")
    if t3_thread_id:
        from session_registry import set_session_thread_id
        updated = set_session_thread_id(os.getpid(), t3_thread_id)
        if updated:
            _session_info = updated
            logger.info(f"Session linked to T3 thread {t3_thread_id}")

    # Cross-session voice floor (speaker + mic arbitration)
    if _config.coordination.enabled:
        _voice_floor = get_default_floor()
        _voice_floor.set_default_extra({"thread_id": t3_thread_id} if t3_thread_id else {})
        logger.info(
            f"Voice floor enabled (wait up to {_config.coordination.floor_wait}s "
            f"for other sessions' audio)"
        )

    # Start HTTP listener for push-to-talk
    _start_http_listener(_session_info["port"])

    # Register shutdown handlers
    def handle_signal(signum, frame):
        _exit_process(0)

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGHUP, handle_signal)  # client terminal closed

    _start_parent_watchdog()

    import atexit
    atexit.register(_shutdown)

    # Store event loop reference for HTTP→async bridge
    # FastMCP creates the loop internally; we capture it via a startup task
    _start_periodic_save_thread()
    _start_preheat_intro()
    # Event loop is captured on first MCP tool call via _capture_event_loop()
    mcp.run(transport="stdio")


def _start_preheat_intro():
    """Speak a brief intro after server starts. Preheats TTS engine.

    Only speaks if this session got its preferred name. If the preferred name
    was taken (e.g., during a session resume where the old server is still
    running), skip the intro to avoid confusing double introductions.
    """
    if _tts_engine is None or _audio_player is None:
        return

    default_name = _config.main_agent if _config else "Eric"
    default_voice = _config.tts.default_voice if _config else "am_eric"

    name = _session_info.get("name", default_name) if _session_info else default_name
    voice = _session_info.get("voice", default_voice) if _session_info else default_voice

    # Determine what name we wanted
    preferred = (_config.last_voice_name or default_name) if _config else default_name

    # Skip intro if we didn't get our preferred name — another session has it
    if name != preferred:
        logger.info(f"Skipping preheat intro: wanted '{preferred}' but got '{name}'")
        return

    def _intro():
        # Wait for server to settle — also gives the SessionStart hook
        # time to fire and update _session_info with session_id and
        # possibly a different name (multi-terminal sibling reconciliation)
        time.sleep(1.5)
        # Re-read _session_info in case the hook updated it during the sleep
        intro_name = _session_info.get("name", default_name) if _session_info else default_name
        intro_voice = _session_info.get("voice", default_voice) if _session_info else default_voice

        # Respect shared mute state — a meeting mute applies to intros too.
        if _effective_mute():
            logger.info("Skipping preheat intro — muted")
            return

        # Take the voice floor so the intro doesn't talk over another
        # session's speech or open mic. Skip the intro if the floor stays
        # busy — an intro is nice-to-have, never worth queueing for.
        if _floor_enabled():
            try:
                _voice_floor.acquire_sync("synthesizing", intro_name, wait_timeout=2.0)
            except FloorBusyError:
                logger.info("Skipping preheat intro — voice floor busy")
                return
        try:
            result = _tts_engine.synthesize(f"{intro_name} here, ready to go.", intro_voice, 1.0)
            if _floor_enabled():
                _voice_floor.set_phase("speak")  # actual audible playback
            _audio_player.play(result.samples, result.sample_rate)
            logger.info(f"Preheat intro spoken: {intro_name}")
        except Exception as e:
            logger.warning(f"Preheat intro failed: {e}")
        finally:
            if _floor_enabled():
                _voice_floor.release()

    thread = threading.Thread(target=_intro, daemon=True)
    thread.start()


def _capture_event_loop():
    """Capture the asyncio event loop and update last-activity timestamp.

    Called on every MCP tool invocation. Grabs the running loop on first call
    for use by the HTTP listener's run_coroutine_threadsafe(). Also updates
    _last_tool_call so the HTTP /status endpoint can report activity age,
    allowing stale session detection by other servers.
    """
    global _event_loop, _last_tool_call
    _last_tool_call = time.time()
    if _event_loop is None:
        try:
            _event_loop = asyncio.get_running_loop()
            logger.info(f"Captured asyncio event loop for HTTP bridge")
        except RuntimeError:
            pass


def _start_periodic_save_thread():
    """Start a daemon thread that periodically saves the registry and cleans stale sessions."""
    import threading

    def _save_loop():
        while True:
            time.sleep(REGISTRY_SAVE_INTERVAL)
            if _registry is not None:
                try:
                    config_path = get_config_path()
                    _registry.save(config_path)
                    logger.debug("Periodic registry save completed")
                except Exception as e:
                    logger.error(f"Periodic registry save failed: {e}")

            # Clean stale sessions (dead PIDs) from sessions.json
            try:
                from session_registry import get_active_sessions
                get_active_sessions()
            except Exception as e:
                logger.error(f"Periodic session cleanup failed: {e}")

    threading.Thread(target=_save_loop, daemon=True).start()
    logger.debug("Periodic save thread started")


def _exit_process(code: int) -> None:
    """Shut down and exit without Py_FinalizeEx.

    Interpreter finalization aborts (SIGABRT, "could not acquire lock for
    <stdout>") while onnxruntime/ctranslate2 native thread pools are alive, so
    every exit path must end in os._exit rather than sys.exit or a normal return.
    """
    try:
        _shutdown()
    finally:
        for handler in logger.handlers:
            try:
                handler.flush()
            except Exception:
                pass
        os._exit(code)


PARENT_WATCHDOG_INTERVAL = 2.0  # seconds


def _start_parent_watchdog() -> None:
    """Exit when the process that launched us goes away.

    The C launcher forwards SIGTERM/SIGINT, but if it (or the MCP client) is
    SIGKILLed, this process is reparented to launchd and keeps the TTS/STT
    models resident indefinitely. Orphans pile up across client restarts and
    memory grows until reboot. Polling getppid() catches every way the parent
    can die; stdin EOF alone does not if the pipe is inherited elsewhere.
    """
    original_ppid = os.getppid()
    if original_ppid == 1:
        return  # started directly by launchd; nothing to watch

    def _watch():
        while True:
            time.sleep(PARENT_WATCHDOG_INTERVAL)
            if os.getppid() != original_ppid:
                logger.warning(f"Parent process {original_ppid} exited; shutting down orphaned server")
                _exit_process(0)

    threading.Thread(target=_watch, name="parent-watchdog", daemon=True).start()


STALE_TEMP_AGE = 300  # seconds; older than any in-flight atomic write


def _sweep_stale_config_temps(config_dir: Path) -> None:
    """Remove .config-*.tmp files orphaned by atomic writes cut short.

    save_config/VoiceRegistry.save create the temp file before writing; a kill
    or os._exit in between leaves an empty file behind, one per occurrence.
    Only files older than STALE_TEMP_AGE are removed, so a concurrent session's
    in-progress write is never touched.
    """
    cutoff = time.time() - STALE_TEMP_AGE
    removed = 0
    for tmp in config_dir.glob(".config-*.tmp"):
        try:
            if tmp.stat().st_mtime < cutoff:
                tmp.unlink()
                removed += 1
        except OSError:
            pass
    if removed:
        logger.info(f"Removed {removed} stale config temp file(s)")


if __name__ == "__main__":
    exit_code = 0
    try:
        main()  # returns on stdin EOF
    except BaseException as e:  # includes SystemExit from any sys.exit()
        if isinstance(e, SystemExit):
            exit_code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        else:
            logger.exception("Server crashed")
            exit_code = 1
    _exit_process(exit_code)
