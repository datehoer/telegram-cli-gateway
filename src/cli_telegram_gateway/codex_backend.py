from __future__ import annotations

import json
import logging
import queue
import subprocess
import threading
from collections.abc import Callable
from typing import Any

from .attachments import Attachment

LOGGER = logging.getLogger("telegram-cli-gateway.codex")


class CodexBackendError(RuntimeError):
    def __init__(self, message: str, *, ambiguous: bool = False) -> None:
        super().__init__(message)
        self.ambiguous = ambiguous


NotificationHandler = Callable[[str, dict[str, Any]], None]
ServerRequestHandler = Callable[[str | int, str, dict[str, Any]], None]


class CodexAppServer:
    """Small JSONL/JSON-RPC client for `codex app-server --stdio`."""

    def __init__(
        self,
        command: tuple[str, ...],
        on_notification: NotificationHandler,
        on_server_request: ServerRequestHandler,
        on_disconnect: Callable[[], None] | None = None,
    ) -> None:
        self.command = command
        self.on_notification = on_notification
        self.on_server_request = on_server_request
        self.on_disconnect = on_disconnect
        self.process: subprocess.Popen[str] | None = None
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._next_id = 1
        self._settings: dict[str, tuple[str | None, str | None]] = {}
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._closing = threading.Event()
        self._disconnected = threading.Event()

    def start(self) -> None:
        if self.process and self.process.poll() is None:
            return
        self._settings.clear()
        self._closing.clear()
        self._disconnected.clear()
        try:
            self.process = subprocess.Popen(
                [*self.command, "app-server", "--stdio"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except OSError as exc:
            raise CodexBackendError(f"could not start codex app-server: {exc}") from exc

        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            name="codex-app-server-reader",
            daemon=True,
        )
        self._stderr_thread = threading.Thread(
            target=self._stderr_loop,
            name="codex-app-server-stderr",
            daemon=True,
        )
        self._reader_thread.start()
        self._stderr_thread.start()

        try:
            self.request(
                "initialize",
                {
                    "clientInfo": {
                        "name": "telegram-cli-gateway",
                        "title": "Telegram CLI Gateway",
                        "version": "0.1.0",
                    }
                },
            )
            self.notify("initialized", {})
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
        self.process = None

    def begin_shutdown(self) -> None:
        """Mark an expected service shutdown before systemd signals child processes."""
        self._closing.set()

    def _send_message(self, message: dict[str, Any]) -> None:
        process = self.process
        if self._disconnected.is_set() or not process or process.poll() is not None or not process.stdin:
            raise CodexBackendError("codex app-server is not running")
        encoded = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        with self._write_lock:
            try:
                process.stdin.write(encoded + "\n")
                process.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                raise CodexBackendError("codex app-server connection closed", ambiguous=True) from exc

    def request(self, method: str, params: dict[str, Any], timeout: float = 30) -> Any:
        with self._pending_lock:
            request_id = self._next_id
            self._next_id += 1
            response_queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
            self._pending[request_id] = response_queue
        try:
            self._send_message({"id": request_id, "method": method, "params": params})
            try:
                response = response_queue.get(timeout=timeout)
            except queue.Empty as exc:
                raise CodexBackendError(f"codex app-server request timed out: {method}", ambiguous=True) from exc
        finally:
            with self._pending_lock:
                self._pending.pop(request_id, None)
        if "error" in response:
            error = response["error"]
            detail = error.get("message", "unknown error") if isinstance(error, dict) else str(error)
            raise CodexBackendError(f"codex {method} failed: {detail}", ambiguous=bool(response.get("connection_closed")))
        return response.get("result")

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self._send_message({"method": method, "params": params})

    def respond(self, request_id: str | int, result: dict[str, Any]) -> None:
        self._send_message({"id": request_id, "result": result})

    def _reader_loop(self) -> None:
        process = self.process
        if not process or not process.stdout:
            return
        try:
            for line in process.stdout:
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    LOGGER.warning("ignored malformed line from codex app-server")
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
                        with self._pending_lock:
                            response_queue = self._pending.get(request_id)
                        if response_queue:
                            try:
                                response_queue.put_nowait(message)
                            except queue.Full:
                                pass  # Ignore a duplicate response, never block the reader.
                    elif isinstance(method, str):
                        params = message.get("params")
                        self.on_notification(method, params if isinstance(params, dict) else {})
                except Exception:
                    LOGGER.exception("could not handle codex app-server event")
        finally:
            self._disconnected.set()
            with self._pending_lock:
                for response_queue in self._pending.values():
                    try:
                        response_queue.put_nowait({"error": {"message": "app-server connection closed"}, "connection_closed": True})
                    except queue.Full:
                        pass
            if not self._closing.is_set():
                LOGGER.warning("codex app-server stdout closed unexpectedly")
                if self.on_disconnect:
                    self.on_disconnect()

    def _stderr_loop(self) -> None:
        process = self.process
        if not process or not process.stderr:
            return
        for line in process.stderr:
            line = line.strip()
            if line:
                LOGGER.debug("app-server: %s", line)

    def start_thread(
        self, cwd: str, ephemeral: bool = False, model: str | None = None
    ) -> str:
        params: dict[str, Any] = {
            "cwd": cwd,
            "approvalPolicy": "never",
            "sandbox": "danger-full-access",
            "ephemeral": ephemeral,
        }
        if model:
            params["model"] = model
        result = self.request("thread/start", params)
        try:
            thread_id = str(result["thread"]["id"])
            self.record_settings(thread_id, result)
            return thread_id
        except (KeyError, TypeError) as exc:
            raise CodexBackendError("thread/start response did not include a thread ID") from exc

    def resume_thread(self, thread_id: str, model: str | None = None) -> None:
        params: dict[str, Any] = {
            "threadId": thread_id,
            "approvalPolicy": "never",
            "sandbox": "danger-full-access",
        }
        if model:
            params["model"] = model
        self.record_settings(thread_id, self.request("thread/resume", params))

    def record_settings(self, thread_id: str, result: Any) -> None:
        if isinstance(result, dict):
            model = result.get("model")
            effort = result.get("reasoningEffort", result.get("effort"))
            self._settings[thread_id] = (
                model if isinstance(model, str) else None,
                effort if isinstance(effort, str) else None,
            )

    def settings(self, thread_id: str) -> tuple[str | None, str | None]:
        return self._settings.get(thread_id, (None, None))

    def start_turn(
        self,
        thread_id: str,
        text: str,
        attachments: tuple[Attachment, ...] = (),
        model: str | None = None,
        effort: str | None = None,
    ) -> str:
        inputs = self._turn_inputs(text, attachments)
        params: dict[str, Any] = {
            "threadId": thread_id,
            "input": inputs,
        }
        if model:
            params["model"] = model
        if effort:
            params["effort"] = effort
        result = self.request("turn/start", params)
        try:
            return str(result["turn"]["id"])
        except (KeyError, TypeError) as exc:
            raise CodexBackendError("turn/start response did not include a turn ID") from exc

    @staticmethod
    def _turn_inputs(
        text: str, attachments: tuple[Attachment, ...] = ()
    ) -> list[dict[str, Any]]:
        inputs: list[dict[str, Any]] = [{"type": "text", "text": text}]
        documents: list[str] = []
        for attachment in attachments:
            if attachment.is_image:
                inputs.append({"type": "localImage", "path": str(attachment.path)})
            else:
                documents.append(f"- {attachment.name}: {attachment.path}")
        if documents:
            inputs.append(
                {
                    "type": "text",
                    "text": "The user also uploaded these local files; read them as the request needs:\n" + "\n".join(documents),
                }
            )
        return inputs

    def steer_turn(
        self,
        thread_id: str,
        turn_id: str,
        text: str,
        attachments: tuple[Attachment, ...] = (),
    ) -> str:
        result = self.request(
            "turn/steer",
            {
                "threadId": thread_id,
                "expectedTurnId": turn_id,
                "input": self._turn_inputs(text, attachments),
            },
        )
        try:
            returned_turn_id = result.get("turnId") or result["turn"]["id"]
            return str(returned_turn_id)
        except (KeyError, TypeError) as exc:
            raise CodexBackendError("turn/steer response did not include a turn ID") from exc

    def interrupt(self, thread_id: str, turn_id: str) -> None:
        self.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})

    def compact_thread(self, thread_id: str) -> None:
        """Compact a thread's context manually (native thread/compact/start)."""
        self.request("thread/compact/start", {"threadId": thread_id})

    def read_rate_limits(self) -> Any:
        """Read account quotas without starting an inference turn."""
        return self.request("account/rateLimits/read", {}, timeout=5)

    def get_goal(self, thread_id: str, timeout: float = 10) -> dict[str, Any] | None:
        """Read the thread's native goal (thread/goal/get)."""
        result = self.request("thread/goal/get", {"threadId": thread_id}, timeout=timeout)
        if not isinstance(result, dict):
            raise CodexBackendError("thread/goal/get response was not an object")
        goal = result.get("goal")
        return goal if isinstance(goal, dict) else None

    def set_goal(
        self,
        thread_id: str,
        *,
        objective: str | None = None,
        status: str | None = None,
        token_budget: int | None = None,
    ) -> dict[str, Any]:
        """Create or update a thread's native goal (thread/goal/set)."""
        params: dict[str, Any] = {
            "threadId": thread_id,
            "origin": "user",
        }
        if objective is not None:
            params["objective"] = objective
        if status is not None:
            params["status"] = status
        if token_budget is not None:
            params["tokenBudget"] = token_budget
        result = self.request("thread/goal/set", params)
        goal = result.get("goal") if isinstance(result, dict) else None
        if not isinstance(goal, dict):
            raise CodexBackendError("thread/goal/set response did not include a goal")
        return goal

    def clear_goal(self, thread_id: str) -> bool:
        """Clear a thread's native goal (thread/goal/clear)."""
        result = self.request(
            "thread/goal/clear",
            {"threadId": thread_id, "origin": "user"},
        )
        if not isinstance(result, dict):
            raise CodexBackendError("thread/goal/clear response was not an object")
        return bool(result.get("cleared"))

    def archive_thread(self, thread_id: str) -> None:
        """Archive a thread so it leaves the active list (/clear archives the old thread)."""
        self.request("thread/archive", {"threadId": thread_id})
        self._settings.pop(thread_id, None)
