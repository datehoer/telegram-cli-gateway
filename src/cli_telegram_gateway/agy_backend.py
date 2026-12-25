from __future__ import annotations

import json
import logging
import queue
import re
import subprocess
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .attachments import Attachment
from .i18n import tr
from .usage import agy_acp_usage

LOGGER = logging.getLogger("telegram-cli-gateway.agy")


class AgyBackendError(RuntimeError):
    def __init__(self, message: str, *, ambiguous: bool = False) -> None:
        super().__init__(message)
        self.ambiguous = ambiguous


AgyEventHandler = Callable[[str, str | None, str, Any], None]
AgyServerRequestHandler = Callable[[str | int, str, dict[str, Any]], None]


@dataclass
class _ActiveTurn:
    turn_id: str
    active_request_id: int
    superseded_request_ids: set[int] = field(default_factory=set)


@dataclass
class _SessionConfig:
    default_model: str | None = None
    default_effort: str | None = None
    current_model: str | None = None
    current_effort: str | None = None


def sanitize_agy_error(detail: str) -> str:
    """Map AGY errors to safe categories without leaking OAuth URLs or tokens."""
    if re.search(r"VALIDATION_REQUIRED|verify your account|validation_url", detail, re.I):
        return tr("AGY requires Google account verification. Run agy in a terminal and complete the verification.")
    if re.search(r"authentication required|not authenticated|not logged in|invalid_grant|unauthenticated", detail, re.I):
        return tr("AGY authentication is required. Sign in with agy in a terminal.")
    if re.search(r"RESOURCE_EXHAUSTED|quota|rate limit|\b429\b", detail, re.I):
        return tr("AGY quota or rate limit reached. Wait before retrying.")
    if re.search(r"unknown model|invalid model|unsupported.*thought|invalid.*config", detail, re.I):
        return tr("AGY rejected the selected model or reasoning effort. Choose another with /model or /effort.")
    return tr("AGY failed. Check its local CLI logs and selected model before retrying.")


class AgyAcpServer:
    """Resident JSON-RPC 2.0 client for `agy acp --dangerously-skip-permissions`."""

    def __init__(
        self,
        command: tuple[str, ...],
        on_event: AgyEventHandler,
        on_server_request: AgyServerRequestHandler,
        on_disconnect: Callable[[list[tuple[str, str]]], None] | None = None,
    ) -> None:
        self.command = command
        self.on_event = on_event
        self.on_server_request = on_server_request
        self.on_disconnect = on_disconnect
        self.process: subprocess.Popen[str] | None = None
        self._write_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._active_turns: dict[str, _ActiveTurn] = {}
        self._prompt_requests: dict[int, str] = {}
        self._session_configs: dict[str, _SessionConfig] = {}
        self._next_id = 1
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._closing = threading.Event()
        self._disconnected = threading.Event()

    def start(self) -> None:
        if self.process and self.process.poll() is None:
            return
        self._closing.clear()
        self._disconnected.clear()
        try:
            self.process = subprocess.Popen(
                [*self.command, "acp", "--dangerously-skip-permissions"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except OSError as exc:
            raise AgyBackendError(f"could not start agy acp: {exc}") from exc

        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            name="agy-acp-reader",
            daemon=True,
        )
        self._stderr_thread = threading.Thread(
            target=self._stderr_loop,
            name="agy-acp-stderr",
            daemon=True,
        )
        self._reader_thread.start()
        self._stderr_thread.start()

        try:
            result = self.request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {
                        "name": "telegram-cli-gateway",
                        "title": "Telegram CLI Gateway",
                        "version": "0.1.0",
                    },
                },
            )
            if not isinstance(result, dict) or not result.get("protocolVersion"):
                raise AgyBackendError("agy acp initialize returned an invalid response")
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        process = self.process
        if not process:
            return
        self._closing.set()
        if process.stdin:
            try:
                process.stdin.close()
            except OSError:
                pass
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        if self._reader_thread:
            self._reader_thread.join(timeout=2)
        if self._stderr_thread:
            self._stderr_thread.join(timeout=2)
        for stream in (process.stdout, process.stderr):
            if stream:
                stream.close()
        with self._state_lock:
            self._active_turns.clear()
            self._prompt_requests.clear()
            self._session_configs.clear()
        self.process = None

    def begin_shutdown(self) -> None:
        """Mark an expected service shutdown before systemd signals child processes."""
        self._closing.set()

    def _send_message(self, message: dict[str, Any]) -> None:
        process = self.process
        if self._disconnected.is_set() or not process or process.poll() is not None or not process.stdin:
            raise AgyBackendError("agy acp is not running")
        payload = {"jsonrpc": "2.0", **message}
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with self._write_lock:
            try:
                process.stdin.write(encoded + "\n")
                process.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                raise AgyBackendError("agy acp connection closed", ambiguous=True) from exc

    def request(self, method: str, params: dict[str, Any], timeout: float = 30) -> Any:
        response_queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        with self._state_lock:
            request_id = self._next_id
            self._next_id += 1
            self._pending[request_id] = response_queue
        try:
            self._send_message({"id": request_id, "method": method, "params": params})
            try:
                response = response_queue.get(timeout=timeout)
            except queue.Empty as exc:
                raise AgyBackendError(f"agy acp request timed out: {method}", ambiguous=True) from exc
        finally:
            with self._state_lock:
                self._pending.pop(request_id, None)
        if "error" in response:
            error = response["error"]
            detail = error.get("message", "unknown error") if isinstance(error, dict) else str(error)
            raise AgyBackendError(
                sanitize_agy_error(detail) if method != "session/resume" else f"agy {method} failed: {detail}",
                ambiguous=bool(response.get("connection_closed")),
            )
        return response.get("result")

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self._send_message({"method": method, "params": params})

    def respond(
        self,
        request_id: str | int,
        result: dict[str, Any] | None = None,
        *,
        error: dict[str, Any] | None = None,
    ) -> None:
        if error is not None:
            self._send_message({"id": request_id, "error": error})
        else:
            self._send_message({"id": request_id, "result": result if result is not None else {}})

    def start_session(
        self,
        cwd: str,
        model: str | None = None,
        effort: str | None = None,
    ) -> str:
        result = self.request("session/new", {"cwd": cwd, "mcpServers": []})
        session_id = result.get("sessionId") if isinstance(result, dict) else None
        if not isinstance(session_id, str) or not session_id:
            raise AgyBackendError("agy session/new response did not include a session ID")
        try:
            uuid.UUID(session_id)
        except ValueError as exc:
            raise AgyBackendError("agy session/new returned an invalid session ID") from exc
        self._record_session_config(session_id, result, initial=True)
        if model or effort:
            self._apply_config(session_id, model=model, effort=effort)
        return session_id

    def resume_session(
        self,
        session_id: str,
        cwd: str,
        model: str | None = None,
        effort: str | None = None,
    ) -> None:
        result = self.request(
            "session/resume",
            {"sessionId": session_id, "cwd": cwd, "mcpServers": []},
        )
        if isinstance(result, dict):
            self._record_session_config(session_id, result, initial=True)
        if model or effort:
            self._apply_config(session_id, model=model, effort=effort)

    def close_session(self, session_id: str) -> None:
        with self._state_lock:
            self._session_configs.pop(session_id, None)
        self.request("session/close", {"sessionId": session_id}, timeout=10)

    def start_turn(
        self,
        session_id: str,
        text: str,
        attachments: tuple[Attachment, ...] = (),
        model: str | None = None,
        effort: str | None = None,
    ) -> str:
        with self._state_lock:
            if session_id in self._active_turns:
                raise AgyBackendError("the previous task is still running")
        self._apply_config(session_id, model=model, effort=effort)
        prompt_text = self._attachment_prompt(text, attachments)
        turn_id = str(uuid.uuid4())
        with self._state_lock:
            if session_id in self._active_turns:
                raise AgyBackendError("the previous task is still running")
            request_id = self._next_id
            self._next_id += 1
            self._active_turns[session_id] = _ActiveTurn(
                turn_id=turn_id,
                active_request_id=request_id,
            )
            self._prompt_requests[request_id] = session_id
        try:
            self._send_message(
                {
                    "id": request_id,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": session_id,
                        "prompt": [{"type": "text", "text": prompt_text}],
                    },
                }
            )
        except Exception:
            with self._state_lock:
                active = self._active_turns.get(session_id)
                if active and active.active_request_id == request_id:
                    self._active_turns.pop(session_id, None)
                self._prompt_requests.pop(request_id, None)
            raise
        return turn_id

    def steer_turn(
        self,
        session_id: str,
        expected_turn_id: str,
        text: str,
        attachments: tuple[Attachment, ...] = (),
    ) -> str:
        """Steer an active ACP turn by sending a concurrent session/prompt.

        ACP resolves the earlier session/prompt immediately when steered and
        continues streaming notifications under the new request ID. Moving the
        old request ID into superseded_request_ids suppresses that handoff
        response so the gateway keeps one continuous turn.
        """
        prompt_text = self._attachment_prompt(text, attachments)
        with self._state_lock:
            active = self._active_turns.get(session_id)
            if active is None or active.turn_id != expected_turn_id:
                raise AgyBackendError("no active AGY turn to steer")
            previous_request_id = active.active_request_id
            request_id = self._next_id
            self._next_id += 1
            active.superseded_request_ids.add(previous_request_id)
            active.active_request_id = request_id
            self._prompt_requests[request_id] = session_id
        try:
            self._send_message(
                {
                    "id": request_id,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": session_id,
                        "prompt": [{"type": "text", "text": prompt_text}],
                    },
                }
            )
        except Exception:
            with self._state_lock:
                current = self._active_turns.get(session_id)
                if current is active and current.active_request_id == request_id:
                    current.superseded_request_ids.discard(previous_request_id)
                    current.active_request_id = previous_request_id
                self._prompt_requests.pop(request_id, None)
            raise
        return expected_turn_id

    def interrupt(self, session_id: str, expected_turn_id: str | None = None) -> bool:
        with self._state_lock:
            active = self._active_turns.get(session_id)
            if active is None:
                return False
            if expected_turn_id is not None and active.turn_id != expected_turn_id:
                return False
        self.notify("session/cancel", {"sessionId": session_id})
        return True

    def compact_session(self, session_id: str, timeout: float = 120) -> None:
        """Run AGY's native /compact slash command on an idle ACP session."""
        with self._state_lock:
            if session_id in self._active_turns:
                raise AgyBackendError("the previous task is still running")
        result = self.request(
            "session/prompt",
            {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": "/compact"}],
            },
            timeout=timeout,
        )
        if isinstance(result, dict) and result.get("stopReason") == "cancelled":
            raise AgyBackendError("AGY compaction was cancelled")

    def _record_session_config(
        self, session_id: str, payload: dict[str, Any], *, initial: bool = False
    ) -> None:
        options = payload.get("configOptions")
        if not isinstance(options, list):
            options = []
        model_val: str | None = None
        effort_val: str | None = None
        for option in options:
            if not isinstance(option, dict):
                continue
            option_id = option.get("id")
            current = option.get("currentValue")
            if option_id == "model" and isinstance(current, str) and current:
                model_val = current
            elif option_id == "thought_level" and isinstance(current, str) and current:
                effort_val = current
        # Prefer full modelId when ACP provides it on session/new or session/resume.
        models_block = payload.get("models")
        if isinstance(models_block, dict):
            current_model_id = models_block.get("currentModelId")
            if isinstance(current_model_id, str) and current_model_id:
                model_val = current_model_id
        with self._state_lock:
            cfg = self._session_configs.setdefault(session_id, _SessionConfig())
            if model_val is not None:
                if initial and cfg.default_model is None:
                    cfg.default_model = model_val
                if not (cfg.current_model and cfg.current_model.startswith(model_val + "-")):
                    cfg.current_model = model_val
            if effort_val is not None:
                if initial and cfg.default_effort is None:
                    cfg.default_effort = effort_val
                cfg.current_effort = effort_val

    def settings(self, session_id: str) -> tuple[str | None, str | None]:
        with self._state_lock:
            cfg = self._session_configs.get(session_id)
            return (cfg.current_model, cfg.current_effort) if cfg else (None, None)

    def _apply_config(
        self,
        session_id: str,
        *,
        model: str | None = None,
        effort: str | None = None,
    ) -> None:
        with self._state_lock:
            cfg = self._session_configs.get(session_id)
            target_model = model if model is not None else (cfg.default_model if cfg else None)
            current_model = cfg.current_model if cfg else None
            current_effort = cfg.current_effort if cfg else None
            default_effort = cfg.default_effort if cfg else None

        # Apply model before thought_level: a full model slug such as
        # "gemini-4-neon-high" updates both model and thought_level in ACP, so
        # an explicit /effort override must run second.
        if target_model and target_model != current_model:
            result = self.request(
                "session/set_config_option",
                {"sessionId": session_id, "configId": "model", "value": target_model},
            )
            if isinstance(result, dict):
                self._record_session_config(session_id, result)
            with self._state_lock:
                updated = self._session_configs.setdefault(session_id, _SessionConfig())
                updated.current_model = target_model
                current_effort = updated.current_effort

        target_effort = effort if effort is not None else (default_effort if model is None else None)
        if target_effort and target_effort != current_effort:
            result = self.request(
                "session/set_config_option",
                {"sessionId": session_id, "configId": "thought_level", "value": target_effort},
            )
            if isinstance(result, dict):
                self._record_session_config(session_id, result)
            with self._state_lock:
                self._session_configs.setdefault(session_id, _SessionConfig()).current_effort = target_effort

    @staticmethod
    def _attachment_prompt(text: str, attachments: tuple[Attachment, ...]) -> str:
        if not attachments:
            return text
        listed = "\n".join(f"- {item.name}: {item.path}" for item in attachments)
        return f"{text}\n\nThe user also uploaded these local files; read or view them as the request needs:\n{listed}"

    def _reader_loop(self) -> None:
        process = self.process
        if not process or not process.stdout:
            return
        try:
            for line in process.stdout:
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    LOGGER.warning("ignored malformed line from agy acp")
                    continue
                if not isinstance(message, dict):
                    continue
                request_id = message.get("id")
                method = message.get("method")
                try:
                    if isinstance(request_id, (str, int)) and isinstance(method, str):
                        params = message.get("params")
                        self.on_server_request(
                            request_id, method, params if isinstance(params, dict) else {}
                        )
                    elif isinstance(request_id, (str, int)):
                        self._handle_response(request_id, message)
                    elif isinstance(method, str):
                        params = message.get("params")
                        self._handle_notification(method, params if isinstance(params, dict) else {})
                except Exception:
                    LOGGER.exception("could not handle agy acp event")
        finally:
            self._disconnected.set()
            with self._state_lock:
                pending = list(self._pending.values())
                active_items = [
                    (session_id, active.turn_id)
                    for session_id, active in self._active_turns.items()
                ]
                self._active_turns.clear()
                self._prompt_requests.clear()
            for response_queue in pending:
                try:
                    response_queue.put_nowait(
                        {"error": {"message": "agy acp connection closed"}, "connection_closed": True}
                    )
                except queue.Full:
                    pass
            if not self._closing.is_set():
                LOGGER.warning("agy acp stdout closed unexpectedly")
                if self.on_disconnect:
                    self.on_disconnect(active_items)

    def _stderr_loop(self) -> None:
        process = self.process
        if not process or not process.stderr:
            return
        for line in process.stderr:
            line = line.strip()
            if line:
                LOGGER.debug("agy-acp: %s", line)

    def _handle_response(self, request_id: str | int, message: dict[str, Any]) -> None:
        with self._state_lock:
            response_queue = self._pending.get(request_id) if isinstance(request_id, int) else None
            if response_queue is not None:
                try:
                    response_queue.put_nowait(message)
                except queue.Full:
                    pass
                return
            if not isinstance(request_id, int):
                return
            session_id = self._prompt_requests.pop(request_id, None)
            if session_id is None:
                return
            active = self._active_turns.get(session_id)
            if active is None:
                return
            if request_id in active.superseded_request_ids:
                active.superseded_request_ids.discard(request_id)
                return
            if request_id != active.active_request_id:
                return
            turn_id = active.turn_id
            for old_id in active.superseded_request_ids:
                self._prompt_requests.pop(old_id, None)
            self._active_turns.pop(session_id, None)

        if "error" in message:
            error = message["error"]
            detail = error.get("message", "unknown error") if isinstance(error, dict) else str(error)
            self.on_event(session_id, turn_id, "error", sanitize_agy_error(detail))
            return

        result = message.get("result")
        result = result if isinstance(result, dict) else {}
        usage = agy_acp_usage(result.get("usage"))
        if usage:
            self.on_event(session_id, turn_id, "usage", usage)
        stop_reason = result.get("stopReason")
        if stop_reason == "cancelled":
            self.on_event(session_id, turn_id, "interrupted", None)
        elif stop_reason in {None, "end_turn"}:
            self.on_event(session_id, turn_id, "completed", None)
        elif stop_reason == "max_tokens":
            self.on_event(
                session_id,
                turn_id,
                "error",
                tr("AGY stopped before completing the answer because the model output limit was reached."),
            )
        else:
            self.on_event(session_id, turn_id, "error", sanitize_agy_error(str(stop_reason)))

    def _handle_notification(self, method: str, params: dict[str, Any]) -> None:
        if method != "session/update":
            return
        session_id = params.get("sessionId")
        update = params.get("update")
        if not isinstance(session_id, str) or not session_id or not isinstance(update, dict):
            return
        update_type = update.get("sessionUpdate")
        if update_type == "config_option_update":
            self._record_session_config(session_id, update)
            return
        with self._state_lock:
            active = self._active_turns.get(session_id)
            turn_id = active.turn_id if active else None

        if update_type == "usage_update":
            usage = agy_acp_usage(update)
            if usage:
                self.on_event(session_id, turn_id, "usage", usage)
            return

        if turn_id is None:
            return

        if update_type == "agent_message_chunk":
            content = update.get("content")
            if isinstance(content, dict) and content.get("type") == "text":
                text = content.get("text")
                if isinstance(text, str) and text:
                    self.on_event(
                        session_id,
                        turn_id,
                        "message_delta",
                        {"id": "agy-response", "delta": text},
                    )
        elif update_type == "agent_thought_chunk":
            # Reasoning is not user-visible output.
            return
        elif update_type == "tool_call":
            formatted = self._format_tool_call(update)
            if formatted:
                self.on_event(session_id, turn_id, "command", formatted)
        elif update_type == "tool_call_update":
            output = self._extract_tool_output(update)
            if output:
                self.on_event(session_id, turn_id, "command_output", output[-1200:])

    @classmethod
    def _format_tool_call(cls, update: dict[str, Any]) -> str:
        name = str(update.get("name") or "tool")
        raw_input = update.get("rawInput") if isinstance(update.get("rawInput"), dict) else update.get("args")
        if isinstance(raw_input, dict):
            for key in ("CommandLine", "command", "cmd"):
                candidate = raw_input.get(key)
                if isinstance(candidate, str) and candidate:
                    return candidate
        title = update.get("title")
        if isinstance(title, str) and title.strip():
            title = title.strip()
            return title if title.startswith(name) else f"{name} {title}"
        if raw_input is not None:
            try:
                rendered = json.dumps(raw_input, ensure_ascii=False, separators=(",", ":"))
            except TypeError:
                rendered = str(raw_input)
            return f"{name} {rendered}".strip()
        return name

    @staticmethod
    def _extract_tool_output(update: dict[str, Any]) -> str:
        raw_output = update.get("rawOutput")
        if isinstance(raw_output, dict):
            output = raw_output.get("output")
            if isinstance(output, str) and output:
                return output
        elif isinstance(raw_output, str) and raw_output:
            return raw_output
        content = update.get("content")
        if isinstance(content, list):
            parts: list[str] = []
            for entry in content:
                if not isinstance(entry, dict):
                    continue
                inner = entry.get("content") if entry.get("type") == "content" else entry
                if isinstance(inner, dict) and inner.get("type") == "text":
                    text = inner.get("text")
                    if isinstance(text, str) and text:
                        parts.append(text)
            if parts:
                return "\n".join(parts)
        return ""
