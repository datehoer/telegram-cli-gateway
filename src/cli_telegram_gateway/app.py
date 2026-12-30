from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import mimetypes
import os
import re
import shlex
import signal
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from itertools import pairwise
from pathlib import Path
from typing import Any

from .agy_backend import AgyAcpServer, AgyBackendError
from .attachments import Attachment
from .claude_usage import read_claude_usage
from .codex_backend import CodexAppServer, CodexBackendError
from .command_results import (
    MAX_RESULT_VIEWS,
    RESULT_VIEW_TTL,
    CommandResultView,
)
from .commands import (
    CommandError,
    DirectCommand,
    DirectCommandRun,
    DirectCommandRunner,
    load_direct_commands,
)
from .config import Config, ConfigError
from .diagnostics import (
    agy_quota,
    claude_auth,
    cli_versions,
    dsh_model,
    pi_profile_model,
    safe_label,
    safe_preview,
)
from .formatting import (
    harden_rich_markdown,
    split_markdown,
    split_rich_markdown,
    stream_segment,
)
from .headless_backend import HeadlessBackend, HeadlessBackendError
from .i18n import N_, join_items, set_language, tr
from .models import clear_listing_cache, grok_default_model, list_efforts, list_models
from .questions import QuestionCard, async_cards
from .sessions import CliSession, SessionError, SessionManager
from .telegram import TelegramClient, TelegramError
from .usage import codex_usage, context_lines, quota_lines, usage_lines

LOGGER = logging.getLogger("telegram-cli-gateway")
MAX_PENDING_INPUTS_PER_SESSION = 20
# Claude confirms a message within milliseconds mid-turn and in about 1.3 s while it
# still loads a 28 MB session (measured with Claude Code 2.1.289).
HEADLESS_STEER_CONFIRM_SECONDS = 30.0
MAX_PUBLISH_RETRY_SECONDS = 30.0
STREAM_SEGMENT_UNITS = 1500
MAX_AUTO_SENT_ARTIFACTS = 3
PHOTO_UPLOAD_MAX_BYTES = 10 * 1024 * 1024  # Telegram sendPhoto limit

# Incoming files land in different fields depending on how the client sent them
# (WAV/MP3 are often audio); all of them go to the CLI. Values are the type to use
# when mime_type is missing: video_note has no such field and voice is almost always
# OGG/Opus. A GIF animation also carries a document for old clients, so document comes
# first. Stickers are not forwarded.
TELEGRAM_FILE_FIELDS = {
    "document": "application/octet-stream",
    "audio": "application/octet-stream",
    "video": "video/mp4",
    "animation": "video/mp4",
    "voice": "audio/ogg",
    "video_note": "video/mp4",
}

# Clients split text over 4096 UTF-16 units into several messages with no grouping
# marker such as media_group_id. Telegram Desktop breaks between 2048 and 4096 at a
# paragraph, newline or space; Android cuts hard at 4096. The server strips whitespace
# around each part, and parts often arrive in separate getUpdates batches. They are
# joined back into one input, or the later parts would become a steer or a queued turn.
TELEGRAM_TEXT_MAX_CHARS = 4096
TEXT_FRAGMENT_MIN_CHARS = 2000
TEXT_FRAGMENT_MAX_PARTS = 24
# The joined text reaches claude/grok/pi through argv; Linux caps one argument at 128 KiB.
TEXT_FRAGMENT_MAX_TOTAL_BYTES = 100_000
# When a batch ends like an unfinished part, the poller waits for more parts and dispatches
# after this much quiet or the total cap. The Bot API answers getUpdates with an unchanged
# offset at most one update when the previous call started under 0.5 s earlier, so faster
# re-polls only ever see the first part.
TEXT_FRAGMENT_POLL_SECONDS = 0.75
TEXT_FRAGMENT_QUIET_SECONDS = 1.5
TEXT_FRAGMENT_MAX_WAIT_SECONDS = 10.0

# Session state for display, driven by events; the busy check stays authoritative for logic.
STATE_IDLE = "idle"
STATE_WORKING = "working"
STATE_BLOCKED = "blocked"
STATE_FAILED = "failed"
STATE_INTERRUPTED = "interrupted"

STATE_LABELS = {
    STATE_WORKING: N_("🟡 Running"),
    STATE_BLOCKED: N_("🔴 Waiting"),
    STATE_FAILED: N_("⚫ Last run failed"),
    STATE_INTERRUPTED: N_("🔴 Interrupted, awaiting recovery"),
    STATE_IDLE: N_("🟢 Idle"),
}

GOAL_STATUS_LABELS = {
    "active": N_("Active"),
    "paused": N_("Paused"),
    "blocked": N_("Blocked"),
    "usageLimited": N_("Usage limit reached"),
    "budgetLimited": N_("Token budget reached"),
    "complete": N_("Complete"),
}

# Sent to the CLI as new user input on recovery (headless backends resume by turn_count).
RESUME_PROMPT = (
    "[Task recovery] Your previous task did not finish because the gateway restarted or "
    "the process was interrupted. Review the earlier context first, then continue the "
    "unfinished work. If the task actually finished, state the result directly and do not "
    "repeat steps that already ran or may have side effects."
)

HELP_TEXT = N_("""Remote CLI gateway

/new [cli] [dir]       New session; without arguments, pick a CLI
/use <session-id|cli>  Switch; creates a session if that CLI has none
/back                  Return to the previous session
/sessions              List sessions
/tasks                 Show running tasks and queues
/health                Queue, delivery and storage health
/versions              Installed CLI versions
/outbox                Pending answers and receipt IDs
/resend <receipt>      Send a saved answer without another CLI turn
/dismiss <receipt>     Remove the saved answer
/drain [session]       Continue a paused queue
/tgstats               Show Telegram write and rate-limit stats
/where                 Show the current session and directory
/status                Show CLI status, context usage and account quota
/context               Show context usage and space left
/interrupt             Interrupt the current task
/resume [session]      Continue the last interrupted task
/cancel [session]      Give up the last interrupted task
/compact               Compact the current session's context (Codex, AGY, Pi)
/clear                 Start a new conversation and clear the context
/reload [current|all]  Reload the current session's CLI or all CLIs
/stop [session-id|cli] Remove a session (asks to confirm)
/rename [session] <name>  Rename a session
/archive [session]     Archive a session
/delete [session]      Delete a session (asks to confirm)
/model [name]          Show or switch the current session's model
/effort [level]        Show or switch the reasoning effort
/goal [text|pause|resume|clear]  Manage a Codex thread goal
/send <text>           Send text to the current CLI explicitly
/commands              List direct command extensions
/help                  Show this help

CLIs enabled for this bot: {clis}.
Plain text, files and images go straight to the current session. All CLIs run without approval prompts.
{extensions}""")

BOT_COMMANDS = (
    ("new", N_("Create a CLI session")),
    ("use", N_("Switch CLI or session")),
    ("back", N_("Return to the previous session")),
    ("sessions", N_("List sessions")),
    ("tasks", N_("Show the task queue")),
    ("tgstats", N_("Show Telegram API stats")),
    ("health", N_("Show queue, delivery and storage health")),
    ("versions", N_("Show installed CLI versions")),
    ("outbox", N_("Check pending answers")),
    ("resend", N_("Resend a saved answer by receipt ID")),
    ("dismiss", N_("Dismiss a saved answer by receipt ID")),
    ("drain", N_("Continue a saved queue")),
    ("send", N_("Send text to the current session")),
    ("where", N_("Show the current session")),
    ("status", N_("Show CLI status and quota")),
    ("context", N_("Show context usage")),
    ("interrupt", N_("Interrupt the current task")),
    ("resume", N_("Continue the last interrupted task")),
    ("cancel", N_("Give up the last interrupted task")),
    ("compact", N_("Compact the session context")),
    ("clear", N_("Start a new conversation")),
    ("reload", N_("Reload CLI backends")),
    ("stop", N_("Confirm session removal")),
    ("rename", N_("Rename a session")),
    ("archive", N_("Archive a session")),
    ("delete", N_("Delete a session")),
    ("model", N_("Switch the session model")),
    ("effort", N_("Switch the reasoning effort")),
    ("goal", N_("Inspect or manage a Codex goal")),
    ("commands", N_("List direct command extensions")),
    ("help", N_("Show help")),
)

BUILTIN_COMMANDS = frozenset(name for name, _description in BOT_COMMANDS) | {"start"}


@dataclass
class AssistantMessage:
    phase: str | None = None
    parts: list[str] = field(default_factory=list)
    completed: bool = False


@dataclass
class TurnView:
    session: CliSession
    turn_id: str
    bot_key: str = "default"
    started_at: float = field(default_factory=time.monotonic)
    parts: list[str] = field(default_factory=list)
    assistant_messages: dict[str, AssistantMessage] = field(default_factory=dict)
    user_id: int = 0
    questions: list[QuestionCard] = field(default_factory=list)
    async_items: dict[str, dict[str, Any] | None] = field(default_factory=dict)
    progress_offset: int = 0
    progress_page: int = 1
    progress_closed: bool = False
    steer_notices: deque[tuple[int, int]] = field(default_factory=deque)
    revision: int = 0
    command: str = ""
    command_output: str = ""
    status: str = "running"
    error: str = ""
    notice: str = ""
    message_id: int | None = None
    message_ids: list[int] = field(default_factory=list)
    last_edit: float = 0.0
    dirty: bool = True
    published: bool = False
    rich_mode: bool = True
    artifacts: list[Path] = field(default_factory=list)
    artifact_tokens: dict[str, str] = field(default_factory=dict)
    auto_sent: list[str] = field(default_factory=list)
    steered: int = 0
    publish_failures: int = 0
    next_publish_at: float = 0.0
    resumable: bool = False
    live: bool = False
    stale_message_ids: list[int] = field(default_factory=list)
    # Frozen at turn start. /model and /effort apply to the next turn, so a
    # later change must not relabel this card.
    model_label: str = ""
    effort_label: str = ""
    delivery_key: str = ""
    recovered_text: str = ""
    explicit_delivery: bool = False


@dataclass(frozen=True)
class PendingInput:
    chat_id: int
    text: str
    attachments: tuple[Attachment, ...] = ()
    bot_key: str = "default"
    user_id: int = 0
    media: tuple[dict, ...] = ()
    queued_at: float = field(default_factory=time.time, compare=False)

    def saved(self) -> dict:
        return {
            "chat_id": self.chat_id, "text": self.text, "bot_key": self.bot_key,
            "user_id": self.user_id, "media": list(self.media), "queued_at": self.queued_at,
            "attachments": [dict(vars(a), path=str(a.path)) for a in self.attachments],
        }

    @classmethod
    def restore(cls, record: dict) -> PendingInput:
        files = tuple(Attachment(**dict(raw, path=Path(raw["path"]))) for raw in record["attachments"])
        return cls(**dict(record, attachments=files, media=tuple(record.get("media", ()))))


def _command_help_section(commands: tuple[DirectCommand, ...]) -> str:
    if not commands:
        return tr("No direct command extensions are installed. Put an extension directory in extensions/ or set COMMAND_DIR.")
    lines = [tr("Direct command extensions"), ""]
    lines.extend(command.help_line() for command in commands)
    lines.append("")
    lines.append(tr("These commands run on this machine without calling an AI or entering session context."))
    return "\n".join(lines)


def _utf16_len(text: str) -> int:
    """Telegram measures text in UTF-16 code units; emoji and similar count as two."""
    return len(text.encode("utf-16-le")) // 2


def _file_field(message: dict[str, Any]) -> str | None:
    """The message field that carries a single file; photos (a list of sizes) are handled apart."""
    return next(
        (field for field in TELEGRAM_FILE_FIELDS if isinstance(message.get(field), dict)),
        None,
    )


def _fragment_separator(previous: str, following: str, multiline: bool) -> str:
    """Restore the whitespace the server stripped at a split point.

    A part of exactly 4096 units is a hard cut (Android) that may fall mid-word, so it is
    joined as is. Other parts were split at whitespace by the client (Desktop prefers
    paragraphs and newlines): multi-line text gets a newline back, single-line text a space.
    """
    if previous[-1:].isspace() or following[:1].isspace():
        return ""
    if _utf16_len(previous) >= TELEGRAM_TEXT_MAX_CHARS:
        return ""
    return "\n" if multiline else " "


class GatewayApp:
    def __init__(self, config: Config):
        self.config = config
        set_language(config.language)
        self._telegrams: dict[str, TelegramClient] = {}
        for bot_key, token in config.telegram_bots:
            metrics_name = (
                "telegram-metrics.json"
                if bot_key == "default"
                else f"telegram-metrics-{bot_key}.json"
            )
            self._telegrams[bot_key] = TelegramClient(
                token,
                config.runtime_dir / metrics_name,
                local_api_url=config.telegram_local_api_url,
            )
        self._default_telegram = next(iter(self._telegrams.values()))
        self.sessions = SessionManager(config)
        self.codex = CodexAppServer(
            config.cli_commands["codex"],
            self._on_codex_notification,
            self._on_codex_server_request,
            self._on_codex_disconnect,
        )
        self.agy = AgyAcpServer(
            config.cli_commands.get("agy", ("agy",)),
            self._on_agy_event,
            self._on_agy_server_request,
            self._on_agy_disconnect,
        )
        self.headless = HeadlessBackend(config.cli_commands, self._on_headless_event)
        self.stop_event = threading.Event()
        self._lock_handle = None
        self._state_lock = threading.RLock()
        self._publish_lock = threading.RLock()
        self._dispatch_lock = threading.RLock()
        self._backend_reload_lock = threading.RLock()
        self._bot_local = threading.local()
        self._codex_active_turns: dict[str, str] = {}
        self._agy_active_turns: dict[str, str] = {}
        self._turn_claims: set[str] = set()
        self._drain_threads: dict[str, int] = {}
        self._pending_codex_compactions: dict[str, str] = {}
        self._codex_compaction_turns: dict[tuple[str, str], str] = {}
        # Remember which Bot entrance activated a Codex goal so autonomous goal
        # turns (including turns after the first finishes) reply in that Bot.
        self._codex_goal_routes: dict[str, tuple[str, int]] = {}
        self._agy_compacting: set[str] = set()
        self._turns: dict[tuple[str, str], TurnView] = {}
        self.commands = load_direct_commands(
            config,
            reserved=BUILTIN_COMMANDS,
            warn=lambda message: LOGGER.warning("%s", message),
        )
        self.direct_commands = DirectCommandRunner(config, self.commands)
        self._command_result_views: dict[str, CommandResultView] = {}
        # CLI output can precede the start RPC response. Buffer it until the
        # turn ID, reply route and recovery record have all been registered.
        self._starting_events: dict[str, list[tuple[str, tuple[Any, ...]]]] = {}
        self._finished_turns: deque[tuple[str, str]] = deque(maxlen=1000)
        self._queues = {
            sid: deque(PendingInput.restore(item) for item in items)
            for sid, items in self.sessions.pending_inputs().items() if items
        }
        self._receiving: dict[str, PendingInput] = {}
        self._paused_queues = set(self._queues)
        self._last_delivery_delay: int | None = None
        self._last_pump = time.monotonic()
        self._pump_errors = 0
        self._offline_backends: set[str] = set()
        self._entrance_locks = []
        self._background_count = 0
        self._waiting_bots: set[str] = set()
        self._session_states: dict[str, str] = {}
        self._interrupted_sessions: set[str] = set()
        self._last_completed_results: dict[str, str] = {}
        # Artifact tokens whose upload is running, so a repeated tap does not send twice.
        self._artifact_uploads: set[str] = set()

    def _active_bot_key(self) -> str:
        bot_key = getattr(self._bot_local, "bot_key", "default")
        return bot_key if bot_key in self._telegrams else "default"

    def _active_user_id(self) -> int:
        return int(getattr(self._bot_local, "user_id", 0) or 0)

    @contextmanager
    def _bot_scope(self, bot_key: str, user_id: int | None = None):
        previous_user = self._active_user_id()
        if user_id is not None:
            self._bot_local.user_id = user_id
        previous = getattr(self._bot_local, "bot_key", None)
        self._bot_local.bot_key = bot_key
        try:
            yield
        finally:
            self._bot_local.user_id = previous_user
            if previous is None:
                self._bot_local.__dict__.pop("bot_key", None)
            else:
                self._bot_local.bot_key = previous

    def _telegram(self, bot_key: str | None = None) -> TelegramClient:
        return self._telegrams[bot_key or self._active_bot_key()]

    @property
    def telegram(self) -> TelegramClient:
        """Current entrance client; retained for focused tests and helpers."""
        return self._telegram()

    def _run_in_background(self, name: str, target: Callable[..., None], *args: Any) -> None:
        """Run a slow, self-contained action off the update dispatch thread.

        Updates from every Bot entrance are dispatched one at a time, so an upload,
        a native status probe, a model listing or a Pi compaction run inline would
        hold up /interrupt and every other chat. The worker keeps the Bot scope.
        """
        bot_key = self._active_bot_key()
        user_id = self._active_user_id()

        def run() -> None:
            with self._bot_scope(bot_key, user_id):
                try:
                    target(*args)
                except Exception:
                    LOGGER.exception("background action %s failed", name)
                finally:
                    with self._state_lock:
                        self._background_count -= 1

        with self._state_lock:
            self._background_count += 1
        try:
            threading.Thread(target=run, name=name, daemon=True).start()
        except RuntimeError:
            with self._state_lock:
                self._background_count -= 1
            raise

    def _current_session(self, chat_id: int, bot_key: str | None = None) -> CliSession | None:
        return self.sessions.current(chat_id, bot_key or self._active_bot_key())

    def _effective_model(self, session: CliSession) -> str | None:
        return session.model or self.config.default_model_for(session.cli)

    def _effective_effort(self, session: CliSession) -> str | None:
        return session.effort or self.config.default_effort_for(session.cli)

    def _native_settings(self, session: CliSession) -> tuple[str | None, str | None]:
        if session.external_id and session.backend in {"codex-app-server", "agy-acp"}:
            backend = self.codex if session.cli == "codex" else self.agy
            settings = getattr(backend, "settings", None)
            if settings:
                result = settings(session.external_id)
                if isinstance(result, tuple) and len(result) == 2:
                    return safe_label(result[0]), safe_label(result[1])
        return None, None

    def _model_display(self, session: CliSession) -> str:
        if session.model:
            return session.model
        configured = self.config.default_model_for(session.cli)
        if configured:
            return tr("{value} (gateway default)", value=configured)
        native, _ = self._native_settings(session)
        if native:
            return tr("{value} (native session)", value=native)
        last = safe_label((session.usage or {}).get("model"))
        if last:
            return tr("CLI default · last reported: {value}", value=last)
        return tr("CLI default")

    def _effort_display(self, session: CliSession) -> str:
        if session.effort:
            return session.effort
        configured = self.config.default_effort_for(session.cli)
        if configured:
            return tr("{value} (gateway default)", value=configured)
        return self._native_settings(session)[1] or tr("CLI default")

    def _model_header_label(self, session: CliSession) -> str:
        if session.model:
            return session.model
        configured = self.config.default_model_for(session.cli)
        return f"{configured} (gateway default)" if configured else self._native_settings(session)[0] or "CLI default"

    def _effort_header_label(self, session: CliSession) -> str:
        if session.effort:
            return session.effort
        configured = self.config.default_effort_for(session.cli)
        return f"{configured} (gateway default)" if configured else self._native_settings(session)[1] or "CLI default"

    def _switch_session(
        self, chat_id: int, session_id: str, bot_key: str | None = None
    ) -> CliSession:
        with self._publish_lock:
            return self.sessions.switch(chat_id, session_id, bot_key or self._active_bot_key())

    def _back_session(self, chat_id: int) -> CliSession | None:
        with self._publish_lock:
            return self.sessions.back(chat_id, self._active_bot_key())

    def _acquire_singleton_lock(self) -> None:
        # Separate releases can have different runtime directories and the same bots.
        root = Path.home() / ".cache" / "telegram-cli-locks"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for _, token in self.config.telegram_bots:
            handle = (root / hashlib.sha256(token.encode()).hexdigest()).open("a")
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                handle.close()
                for held in self._entrance_locks:
                    held.close()
                raise RuntimeError("Another gateway already owns this Bot entrance") from exc
            self._entrance_locks.append(handle)
        lock_path = self.config.runtime_dir / "gateway.lock"
        lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._lock_handle = lock_path.open("w", encoding="utf-8")
        try:
            fcntl.flock(self._lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self._lock_handle.close()
            self._lock_handle = None
            for held in self._entrance_locks:
                held.close()
            raise RuntimeError("another telegram-cli-gateway process is already running") from exc

    def _send(self, chat_id: int, text: str, bot_key: str | None = None) -> None:
        try:
            self._telegram(bot_key).send_message(chat_id, text)
        except TelegramError:
            LOGGER.exception("could not send Telegram message to chat %s", chat_id)

    def _telegram_stats_text(self) -> str:
        snapshot = self._telegram().metrics_snapshot()
        today = snapshot["today"]
        recent = snapshot["last_7_days"]
        methods = today.get("methods", {})
        ranked_methods = sorted(
            (
                (
                    method,
                    sum(int(count) for count in counts.values()),
                )
                for method, counts in methods.items()
            ),
            key=lambda item: (-item[1], item[0]),
        )[:5]
        lines = [
            tr("Telegram write stats (UTC {day})", day=snapshot["utc_day"]),
            tr(
                "Successful writes today: {new} new messages · {edits} edits · {other} other",
                new=today["new_messages"], edits=today["message_edits"], other=today["other_writes"],
            ),
            tr(
                "Requests today: {ok} succeeded · {failed} failed · {limited} rate-limited (429) · {deferred} deferred locally",
                ok=today["successful_requests"], failed=today["failed_requests"],
                limited=today["rate_limited"], deferred=today["local_deferrals"],
            ),
            tr(
                "Successful writes, last 7 days: {new} new messages · {edits} edits · {other} other · {limited} rate-limited (429)",
                new=recent["new_messages"], edits=recent["message_edits"],
                other=recent["other_writes"], limited=recent["rate_limited"],
            ),
            tr("Current flood wait: {seconds} s", seconds=snapshot["flood_wait_seconds"]),
        ]
        if ranked_methods:
            lines.append(tr(
                "Methods today: {methods}",
                methods=" · ".join(f"{method} {count}" for method, count in ranked_methods),
            ))
        lines.append(tr("Counts only the gateway's own write calls; this is not Telegram's official daily quota."))
        return "\n".join(lines)

    def _current_or_reply(self, chat_id: int) -> CliSession | None:
        session = self._current_session(chat_id)
        if not session:
            self._send(chat_id, tr("No active session. Use /new to pick a CLI and create one."))
            return None
        if session.cli not in self.config.enabled_clis:
            self._send(chat_id, tr("{cli} is not enabled for this bot; create a session with an enabled CLI.", cli=session.cli))
            return None
        if not self.sessions.is_alive(session):
            self._send(chat_id, tr("Session {session} has exited; create or switch to another session.", session=session.session_id))
            return None
        return session

    def _new_session(self, chat_id: int, cli: str, requested_cwd: str | None) -> None:
        cli = cli.lower()
        if cli not in self.config.enabled_clis:
            self._send(chat_id, tr(
                "{cli} is not enabled for this bot. Available: {clis}",
                cli=cli, clis=join_items(self.config.enabled_clis),
            ))
            return
        try:
            cwd = self.config.resolve_workdir(requested_cwd)
            if cli == "codex":
                thread_id = self.codex.start_thread(
                    str(cwd), model=self.config.default_model_for(cli)
                )
                session = self.sessions.create_virtual(
                    cli,
                    cwd,
                    chat_id,
                    backend="codex-app-server",
                    external_id=thread_id,
                    bot_key=self._active_bot_key(),
                )
            elif cli == "agy":
                session_id = self.agy.start_session(
                    str(cwd),
                    model=self.config.default_model_for(cli),
                    effort=self.config.default_effort_for(cli),
                )
                session = self.sessions.create_virtual(
                    cli,
                    cwd,
                    chat_id,
                    backend="agy-acp",
                    external_id=session_id,
                    bot_key=self._active_bot_key(),
                )
            else:
                session = self.sessions.create_headless(
                    cli, cwd, chat_id, self._active_bot_key()
                )
        except (AgyBackendError, CodexBackendError, ConfigError, SessionError) as exc:
            self._send(chat_id, tr("Could not create the session: {error}", error=exc))
            return
        self._send(
            chat_id,
            tr(
                "Created and switched to {session}\nCLI: {cli}\nDirectory: {cwd}\nModel: {model}"
                "\nReasoning effort: {effort}\nPermissions: no approval prompts",
                session=session.session_id, cli=session.cli, cwd=session.cwd,
                model=self._model_display(session), effort=self._effort_display(session),
            ),
        )

    def _send_new_session_picker(self, chat_id: int) -> None:
        buttons = [
            [
                {"text": cli, "callback_data": f"new:{cli}"}
                for cli in self.config.enabled_clis[index : index + 2]
            ]
            for index in range(0, len(self.config.enabled_clis), 2)
        ]
        try:
            self.telegram.send_message(
                chat_id,
                tr("Pick a CLI for the new session:\nDefault directory: {cwd}", cwd=self.config.default_workdir),
                reply_markup={"inline_keyboard": buttons},
            )
        except TelegramError:
            LOGGER.exception("could not send new-session picker to chat %s", chat_id)

    def _send_reload_picker(self, chat_id: int) -> None:
        current = self._current_session(chat_id)
        buttons: list[list[dict[str, str]]] = []
        if current and current.cli in self.config.enabled_clis:
            buttons.append(
                [{
                    "text": tr("Current session ({cli})", cli=current.cli),
                    "callback_data": f"reload:{current.session_id}",
                }]
            )
        buttons.append([{"text": tr("All CLIs"), "callback_data": "reload:all"}])
        detail = (
            tr("Current: {label} · {cli}", label=current.label, cli=current.cli) if current
            else tr("No active session.")
        ) + "\n"
        try:
            self.telegram.send_message(
                chat_id,
                tr("Choose what to reload:") + "\n"
                + detail
                + tr(
                    "Running tasks are not interrupted. Codex is a shared backend, so reloading one "
                    "Codex session resumes every Codex session. This does not reread .env or the gateway source."
                ),
                reply_markup={"inline_keyboard": buttons},
            )
        except TelegramError:
            LOGGER.exception("could not send reload picker to chat %s", chat_id)

    def _parse_args(self, chat_id: int, raw_args: str) -> list[str] | None:
        try:
            return shlex.split(raw_args)
        except ValueError as exc:
            self._send(chat_id, tr("Invalid arguments: {error}", error=exc))
            return None

    def _handle_command(self, chat_id: int, command: str, raw_args: str) -> None:
        if command in ("start", "help"):
            self._send(
                chat_id,
                tr(
                    HELP_TEXT,
                    clis=join_items(self.config.enabled_clis),
                    extensions=_command_help_section(tuple(self.commands.values())),
                ),
            )
            return
        if command in {"outbox", "resend", "dismiss"}:
            self._delivery_command(chat_id, command, raw_args.strip())
            return
        if command == "health":
            self._run_in_background("gateway-health", self._health, chat_id)
            return
        if command == "versions":
            self._run_in_background("cli-versions", lambda: self._send(chat_id, cli_versions(self.config)))
            return
        if command == "drain":
            session = self.sessions.resolve(chat_id, raw_args) if raw_args.strip() else self._current_session(chat_id)
            if not session:
                self._send(chat_id, tr("Session expired"))
                return
            sid = session.session_id
            with self._state_lock:
                blocker = self._drain_blocker_locked(session, chat_id)
                if not blocker:
                    self._paused_queues.remove(sid)
                    self._turn_claims.add(sid)
            if blocker:
                self._send(chat_id, blocker)
            else:
                self._run_in_background("drain", self._start_next_queued, session)
            return
        if command == "new":
            args = self._parse_args(chat_id, raw_args)
            if args is None:
                return
            if not args:
                self._send_new_session_picker(chat_id)
                return
            if len(args) > 2:
                self._send(chat_id, tr("Usage: /new <{clis}> [dir]", clis="|".join(self.config.enabled_clis)))
                return
            self._new_session(chat_id, args[0], args[1] if len(args) == 2 else None)
            return
        if command == "use":
            target = raw_args.strip().lower()
            if not target:
                self._send(chat_id, tr("Usage: /use <session-id|{clis}>", clis="|".join(self.config.enabled_clis)))
                return
            session = self.sessions.resolve(chat_id, target)
            if session and session.cli in self.config.enabled_clis:
                self._switch_session(chat_id, session.session_id)
                self._send(chat_id, tr("Switched to {session}\nDirectory: {cwd}", session=session.session_id, cwd=session.cwd))
                self._surface_switched_session(session)
            elif target in self.config.enabled_clis:
                current = self._current_session(chat_id)
                self._new_session(chat_id, target, current.cwd if current else None)
            else:
                self._send(chat_id, tr("Session not found: {target}", target=target))
            return
        if command == "back":
            session = self._back_session(chat_id)
            self._send(
                chat_id,
                tr("Back to {session}\nDirectory: {cwd}", session=session.session_id, cwd=session.cwd)
                if session
                else tr("No previous active session to return to."),
            )
            if session:
                self._surface_switched_session(session)
            return
        if command == "sessions":
            self._send_sessions(chat_id, include_archived=raw_args.strip().lower() == "all")
            return
        if command == "tasks":
            self._send_tasks(chat_id)
            return
        if command == "tgstats":
            self._send(chat_id, self._telegram_stats_text())
            return
        if command in {"status", "context"}:
            session = self._current_or_reply(chat_id)
            if session:
                self._run_in_background(
                    f"diagnostics-{session.session_id}",
                    self._send_session_diagnostics,
                    chat_id,
                    session,
                    command == "status",
                )
            return
        if command == "where":
            session = self._current_or_reply(chat_id)
            if session:
                self._send(
                    chat_id,
                    tr(
                        "Current: {session}\nCLI: {cli}\nDirectory: {cwd}\nModel: {model}"
                        "\nReasoning effort: {effort}\nPermissions: no approval prompts",
                        session=session.session_id, cli=session.cli, cwd=session.cwd,
                        model=self._model_display(session), effort=self._effort_display(session),
                    ),
                )
            return
        if command == "interrupt":
            session = self._current_session(chat_id)
            if not session or not self.sessions.get_in_flight(session.session_id):
                count = self.direct_commands.interrupt_chat(chat_id, self._active_bot_key())
                if count:
                    self._send(chat_id, tr("Interrupted {count} direct commands.", count=count))
                    return
            if not session:
                self._send(chat_id, tr("No task is running."))
                return
            try:
                interrupted = self._interrupt_session_turn(session)
            except (AgyBackendError, CodexBackendError, SessionError) as exc:
                self._send(chat_id, tr("Could not interrupt: {error}", error=exc))
                return
            self._send(
                chat_id,
                tr("Interrupted {session}.", session=session.session_id) if interrupted else tr("No task is running."),
            )
            return
        if command == "resume":
            target = raw_args.strip()
            session = self.sessions.resolve(chat_id, target) if target else self._current_session(chat_id)
            if not session:
                self._send(chat_id, tr("No session to resume was found."))
                return
            if self._session_is_busy(session):
                self._send(chat_id, tr("{session} is running; there is nothing to resume.", session=session.label))
                return
            interrupted = self.sessions.get_in_flight(session.session_id)
            if not interrupted:
                self._send(chat_id, tr("{session} has no task to resume.", session=session.label))
                return
            if session.cli == "agy" and not session.external_id:
                self._send(chat_id, tr("AGY was interrupted before saving a conversation ID. Use /cancel, then send a new task."))
                return
            if session.cli == "dsh" and not session.external_id:
                self._send(chat_id, tr("DSH was interrupted before saving a native session ID. Use /cancel, then send a new task."))
                return
            self._send(chat_id, tr("Resuming {session}'s task…", session=session.label))
            self._start_session_turn(chat_id, session, RESUME_PROMPT, resume_turn_id=interrupted)
            return
        if command == "cancel":
            target = raw_args.strip()
            session = self.sessions.resolve(chat_id, target) if target else self._current_session(chat_id)
            if not session:
                self._send(chat_id, tr("Session not found."))
                return
            if self._session_is_busy(session):
                self._send(chat_id, tr("{session} is running; use /interrupt to stop it.", session=session.label))
                return
            cleared = self.sessions.clear_in_flight(session.session_id)
            self._set_session_state(session.session_id, STATE_IDLE)
            self._send(
                chat_id,
                tr("Gave up {session}'s interrupted task.", session=session.label) if cleared
                else tr("{session} has no task to resume.", session=session.label),
            )
            return
        if command == "compact":
            session = self._current_or_reply(chat_id)
            if not session:
                return
            try:
                self._compact_session(chat_id, session)
            except (AgyBackendError, CodexBackendError, HeadlessBackendError, SessionError) as exc:
                self._send(chat_id, tr("Compaction failed: {error}", error=exc))
            return
        if command == "clear":
            session = self._current_or_reply(chat_id)
            if not session:
                return
            try:
                self._clear_session(chat_id, session)
            except (AgyBackendError, CodexBackendError, SessionError) as exc:
                self._send(chat_id, tr("Could not clear: {error}", error=exc))
            return
        if command == "reload":
            target = raw_args.strip().lower()
            if not target:
                self._send_reload_picker(chat_id)
                return
            if target not in {"current", "all"}:
                self._send(chat_id, tr("Usage: /reload [current|all]"))
                return
            try:
                result = self._reload_cli_backends(chat_id, target)
            except (AgyBackendError, CodexBackendError, SessionError) as exc:
                result = tr("Reload failed: {error}", error=exc)
            self._send(chat_id, result)
            return
        if command == "model":
            session = self._current_or_reply(chat_id)
            if not session:
                return
            if session.cli == "dsh":
                if not raw_args.strip():
                    self._run_in_background("dsh-model", self._send_session_diagnostics, chat_id, session, False)
                    return
                self._send(chat_id, tr("DSH model selection is owned by its native profile; this gateway cannot change it per session."))
                return
            arg = raw_args.strip()
            if arg:
                if arg.lower() in {"default", "reset", "clear"}:
                    value = None
                else:
                    value = arg
                self.sessions.set_model(session.session_id, value)
                refreshed = self.sessions.get(session.session_id) or session
                self._send(
                    chat_id,
                    tr(
                        "{session} model set to {model} (applies from the next task).",
                        session=session.label, model=self._model_display(refreshed),
                    ),
                )
            else:
                self._run_in_background(
                    f"model-picker-{session.session_id}", self._send_model_picker, chat_id, session
                )
            return
        if command == "effort":
            session = self._current_or_reply(chat_id)
            if not session:
                return
            if session.cli == "dsh":
                self._send(chat_id, tr("DSH reasoning effort is owned by its native profile; this gateway cannot change it per session."))
                return
            arg = raw_args.strip()
            if arg:
                if arg.lower() in {"default", "reset", "clear"}:
                    value = None
                else:
                    value = arg.lower()
                self.sessions.set_effort(session.session_id, value)
                refreshed = self.sessions.get(session.session_id) or session
                self._send(
                    chat_id,
                    tr(
                        "{session} reasoning effort set to {effort} (applies from the next task).",
                        session=session.label, effort=self._effort_display(refreshed),
                    ),
                )
            else:
                self._send_effort_picker(chat_id, session)
            return
        if command == "goal":
            session = self._current_or_reply(chat_id)
            if not session:
                return
            if session.backend != "codex-app-server" or not session.external_id:
                self._send(
                    chat_id,
                    tr(
                        "{session} ({cli}) does not support /goal; only Codex sessions support native thread goals.",
                        session=session.label, cli=session.cli,
                    ),
                )
                return
            self._run_in_background(
                f"goal-{session.session_id}",
                self._handle_goal_command,
                chat_id,
                session,
                raw_args.strip(),
            )
            return
        if command == "rename":
            args = self._parse_args(chat_id, raw_args)
            if args is None:
                return
            current = self._current_session(chat_id)
            if not args or not current:
                self._send(chat_id, tr("Usage: /rename [session-id] <new name>"))
                return
            explicit = self.sessions.get(args[0]) if len(args) > 1 else None
            session = explicit if explicit and explicit.chat_id == chat_id else current
            name_parts = args[1:] if session is explicit else args
            try:
                renamed = self.sessions.rename(session.session_id, " ".join(name_parts))
            except SessionError as exc:
                self._send(chat_id, tr("Rename failed: {error}", error=exc))
                return
            self._send(chat_id, tr("Renamed {session} to “{name}”.", session=renamed.session_id, name=renamed.label))
            return
        if command == "archive":
            target = raw_args.strip()
            session = self.sessions.resolve(chat_id, target) if target else self._current_session(chat_id)
            if not session:
                self._send(chat_id, tr("No session to archive was found."))
                return
            self._archive_session(chat_id, session)
            return
        if command in {"delete", "stop"}:
            target = raw_args.strip()
            session = self._session_for_management(chat_id, target)
            if not session:
                self._send(chat_id, tr("No session to delete was found."))
                return
            self._send_delete_confirmation(chat_id, session)
            return
        if command == "send":
            if not raw_args:
                self._send(chat_id, tr("Usage: /send <text for the current CLI>"))
                return
            self._send_to_current(chat_id, raw_args)
            return
        if command == "commands":
            self._send(chat_id, self._commands_view())
            return
        if command in self.commands:
            self._start_direct_command(chat_id, command, raw_args)
            return
        self._send(chat_id, tr("Unknown command. Use /help to see the available commands."))

    def _health(self, chat: int) -> None:
        pending = list(self.sessions.deliveries().values())
        oldest = max((int(time.time() - v["created"]) for v in pending), default=0)
        with self._state_lock:
            queued = sum(len(q) for q in self._queues.values())
            oldest_queue = max((int(time.time() - q[0].queued_at) for q in self._queues.values() if q), default=0)
            paused = len(self._paused_queues)
            downloads = len(self._receiving)
            uploads = len(self._artifact_uploads)
        files = total = 0
        for path in (self.config.runtime_dir / "uploads").rglob("*"):
            try:
                if not path.is_symlink() and path.is_file():
                    total += path.stat().st_size
                    files += 1
            except OSError:
                continue
        build = self.config.project_dir / "RELEASE_COMMIT"
        try:
            revision = build.read_text().strip()[:12]
        except OSError:
            revision = "dev"
        receipts = len(self.sessions.receipts())
        latency = f"{self._last_delivery_delay}s" if self._last_delivery_delay is not None else "—"
        if self._offline_backends:
            self._send(chat, tr("Offline: {names}. Retry with /reload all.", names=join_items(sorted(self._offline_backends))))
        self._send(chat, tr(
            "Gateway {revision} · {bots} bots · {tasks} execution records · dispatching {receipts}\n"
            "Queued {queued} · oldest {oldest_queue}s · paused queues {paused} · downloads {downloads} · uploads {uploads}\n"
            "Pending results {results} · oldest {age}s · latest completion to first send {latency}\n"
            "Publisher last tick {tick}s ago · errors {errors}\n"
            "Received files {files} · {size:.1f} MiB · limit {limit} MiB · auto-send {mode}",
            revision=revision, receipts=receipts, oldest_queue=oldest_queue, latency=latency,
            bots=len(self._telegrams), tasks=len(self.sessions.stale_in_flight()), queued=queued,
            paused=paused, downloads=downloads, uploads=uploads, results=len(pending), age=oldest,
            tick=int(time.monotonic() - self._last_pump), errors=self._pump_errors, files=files,
            size=total / 1048576, limit=self.artifact_send_limit // 1048576, mode=self.config.auto_send_artifacts,
        ))

    def _commands_view(self) -> str:
        if not self.commands:
            return tr(
                "No direct command extensions are installed.\n"
                "Put an extension directory in extensions/ or set COMMAND_DIR."
            )
        lines = [tr("Direct command extensions (no AI)"), ""]
        for command in sorted(self.commands.values(), key=lambda item: item.command):
            detail = command.display_description() or command.display_name()
            lines.append(f"/{command.command} · {command.display_name()}")
            lines.append(tr("  Usage: {usage}", usage=command.usage_text()))
            lines.append(tr("  About: {detail}", detail=detail))
            lines.append(tr("  Directory: {cwd}", cwd=command.cwd))
            lines.append(tr("  Manifest: {path}", path=command.manifest_path))
        return "\n".join(lines)

    def _start_direct_command(self, chat_id: int, command_name: str, raw_args: str) -> None:
        # Direct commands skip shell tokenizing: the extension parses the raw text itself
        # (argv[0] is in TG_ARGV0; every other non-empty line is one argument). shlex fails
        # with "No closing quotation" on quotes inside cookies, JSON or r'' strings, which
        # are data here, not syntax.
        args = [line.strip() for line in raw_args.strip().splitlines()]
        args = [line for line in args if line]
        try:
            run = self.direct_commands.start(
                chat_id,
                command_name,
                args,
                raw_args=raw_args,
                bot_key=self._active_bot_key(),
                user_id=self._active_user_id(),
            )
        except CommandError as exc:
            self._send(chat_id, str(exc))
            return
        LOGGER.info(
            "started direct command /%s for chat %s (%d args)",
            command_name,
            chat_id,
            len(args),
        )
        self._refresh_direct_command_card(run)

    def _session_for_management(self, chat_id: int, target: str) -> CliSession | None:
        if not target:
            return self._current_session(chat_id)
        session = self.sessions.get(target)
        if session and session.chat_id == chat_id:
            return session
        return self.sessions.resolve(chat_id, target)

    def _send_tasks(self, chat_id: int) -> None:
        text, markup = self._tasks_view(chat_id)
        try:
            self.telegram.send_message(
                chat_id,
                text,
                reply_markup=markup if markup["inline_keyboard"] else None,
            )
        except TelegramError:
            LOGGER.exception("could not send task controls to chat %s", chat_id)

    def _tasks_view(self, chat_id: int) -> tuple[str, dict[str, Any]]:
        lines = [tr("Tasks:")]
        buttons: list[list[dict[str, str]]] = []
        found = False
        for session in self.sessions.list_for_chat(chat_id):
            busy = self._session_is_busy(session)
            with self._state_lock:
                queued = len(self._queues.get(session.session_id, ()))
            recovery = self.sessions.get_in_flight(session.session_id)
            if busy or queued or recovery:
                found = True
                lines.append(
                    tr(
                        "• {session} ({id}): {status}",
                        session=session.label, id=session.session_id, status=self._session_status_text(session),
                    )
                )
                if session.session_id in self._paused_queues:
                    lines.append(tr("Paused · /drain {id}", id=session.session_id))
                if recovery and not busy:
                    lines.append(tr("Check native history · /resume {id} or /cancel {id}", id=session.session_id))
                if busy:
                    row = [{
                        "text": tr("Interrupt {session}", session=session.label),
                        "callback_data": f"taskinterrupt:{session.session_id}",
                    }]
                    if queued:
                        row.append({
                            "text": tr("Interrupt and clear the queue"),
                            "callback_data": f"stopqueue:{session.session_id}",
                        })
                    buttons.append(row)
                if queued:
                    buttons.append([{
                        "text": tr("Clear {count} queued for {session}", count=queued, session=session.label),
                        "callback_data": f"clearqueue:{session.session_id}",
                    }])
        for run in self.direct_commands.running_for_chat(chat_id, self._active_bot_key()):
            found = True
            lines.append(tr("Running /{command}", command=run.command.command))
        text = "\n".join(lines) if found else tr("No tasks are running or queued.")
        return text, {"inline_keyboard": buttons}

    def _drain_blocker_locked(self, session: CliSession, chat_id: int) -> str | None:
        sid = session.session_id
        queue = self._queues.get(sid)
        if not queue:
            return tr("The queue for {id} is empty.", id=sid)
        if sid not in self._paused_queues:
            return tr("The queue for {id} is not paused.", id=sid)
        if self._session_is_busy_locked(session) or sid in self._receiving:
            return tr("{id} is busy. Try /drain {id} when it finishes.", id=sid)
        if self.sessions.get_in_flight(sid):
            return tr("Check native history · /resume {id} or /cancel {id}", id=sid)
        if session.cli not in self.config.enabled_clis:
            return tr("{cli} is not enabled for this bot, so the task cannot start.", cli=session.cli)
        for position, item in enumerate(queue, 1):
            if item.bot_key not in self._telegrams:
                return tr("Queued message #{n} came from a Bot that is no longer configured.", n=position)
            if item.user_id not in self.config.allowed_user_ids:
                return tr("The sender of queued message #{n} is missing or no longer authorized.", n=position)
            if item.chat_id != chat_id:
                return tr("Queued message #{n} belongs to a different chat.", n=position)
        return None

    def _clear_queue(self, session_id: str) -> int:
        with self._state_lock:
            pending = self._queues.pop(session_id, None)
            self._receiving.pop(session_id, None)
            self._paused_queues.discard(session_id)
            self.sessions.save_queue(session_id, [])
            return len(pending) if pending else 0

    def _archive_session(self, chat_id: int, session: CliSession) -> None:
        try:
            self._retire_session(session, delete=False)
        except (AgyBackendError, CodexBackendError, SessionError):
            LOGGER.exception("could not interrupt %s before archiving", session.session_id)
            self._send(chat_id, tr("Could not archive the session; its record was kept. Try again later."))
            return
        self._send(chat_id, tr("Archived {session}. Use /sessions all to view or restore it.", session=session.label))

    def _retire_session(self, session: CliSession, *, delete: bool) -> None:
        # A queue worker may already be waiting to start. Serialize with startup,
        # and clear waiting work before interruption can trigger its completion.
        with self._backend_reload_lock:
            self._clear_queue(session.session_id)
            self._interrupt_session_turn(session)
            with self._publish_lock:
                with self._state_lock:
                    if delete:
                        self.sessions.stop(session)
                        self._last_completed_results.pop(session.session_id, None)
                        for key in list(self._turns):
                            if key[0] == session.session_id:
                                self._turns.pop(key, None)
                        self._turn_claims.discard(session.session_id)
                        self._interrupted_sessions.discard(session.session_id)
                        if session.external_id:
                            self._codex_active_turns.pop(session.external_id, None)
                            self._codex_goal_routes.pop(session.external_id, None)
                    else:
                        self.sessions.set_archived(session.session_id, True)
                    self._session_states.pop(session.session_id, None)

    def _send_delete_confirmation(self, chat_id: int, session: CliSession) -> None:
        markup = {
            "inline_keyboard": [[
                {"text": tr("Delete"), "callback_data": f"delete!:{session.session_id}"},
                {"text": tr("Cancel"), "callback_data": f"cancel:{session.session_id}"},
            ]]
        }
        try:
            self.telegram.send_message(
                chat_id,
                tr("Delete {session} ({id})? This stops the task and clears {count} queued inputs.\nDirectory: {cwd}\nUse /interrupt to keep this session.",
                   session=session.label, id=session.session_id,
                   count=len(self._queues.get(session.session_id, ())), cwd=session.cwd),
                reply_markup=markup,
            )
        except TelegramError:
            LOGGER.exception("could not send delete confirmation")

    def _session_is_busy(self, session: CliSession) -> bool:
        with self._state_lock:
            return self._session_is_busy_locked(session)

    def _session_is_busy_locked(self, session: CliSession) -> bool:
        if session.session_id in self._turn_claims:
            return True
        if session.backend == "codex-app-server" and session.external_id:
            return bool(
                self._codex_active_turns.get(session.external_id)
                or session.external_id in self._pending_codex_compactions
            )
        if session.backend == "agy-acp" and session.external_id:
            return bool(
                self._agy_active_turns.get(session.external_id)
                or session.external_id in self._agy_compacting
            )
        return self.headless.is_active(session.session_id)

    def _set_session_state(self, session_id: str, state: str) -> None:
        with self._state_lock:
            self._session_states[session_id] = state

    def _session_status_text(self, session: CliSession) -> str:
        """Session state for display (running, idle, last run failed, waiting) plus the queue length."""
        with self._state_lock:
            state = self._session_states.get(session.session_id)
            queued = len(self._queues.get(session.session_id, ()))
        if state is None:
            # Older or uninitialized session: fall back to the live busy check.
            state = STATE_WORKING if self._session_is_busy(session) else STATE_IDLE
        text = tr(STATE_LABELS.get(state, STATE_LABELS[STATE_IDLE]))
        if queued:
            text += tr(" · {count} queued", count=queued)
        return text

    def _send_session_diagnostics(self, chat_id: int, session: CliSession, full: bool) -> None:
        self._send(chat_id, self._session_diagnostics_text(session, full=full))

    def _profile_model(self, session: CliSession) -> str | None:
        if session.cli == "dsh":
            return dsh_model(self.config.cli_commands["dsh"])
        if self._effective_model(session):
            return None
        if session.cli == "grok":
            return grok_default_model(self.config.cli_commands["grok"])
        if session.cli == "pi":
            return pi_profile_model(self.config.cli_commands["pi"])
        return None

    def _session_diagnostics_text(self, session: CliSession, *, full: bool) -> str:
        session = self.sessions.get(session.session_id) or session
        claude_quota: list[str] = []
        claude_context_unavailable = False
        if (
            session.cli == "claude" and session.backend == "headless-json" and session.external_id
            and "context_tokens" not in (session.usage or {})
        ):
            snapshot = read_claude_usage(session.external_id, session.cwd)
            if snapshot:
                self.sessions.update_usage(
                    session.session_id, session.external_id, snapshot, only_if_missing=True,
                )
            session = self.sessions.get(session.session_id) or session
        if session.cli == "claude" and session.backend == "headless-json":
            usage_model = (session.usage or {}).get("model")
            try:
                diagnostics = self.headless.read_claude_diagnostics(
                    session, model=usage_model or session.model, include_quota=full,
                )
                context = diagnostics.get("context") or {}
                if context and (not usage_model or context.get("model") == usage_model):
                    if not self.sessions.update_usage(
                        session.session_id, session.external_id, context, expected_model=usage_model,
                    ):
                        claude_context_unavailable = True
                else:
                    claude_context_unavailable = True
                claude_quota = diagnostics.get("quota_lines") or []
            except HeadlessBackendError:
                claude_context_unavailable = True
                claude_quota = [tr("Account quota: temporarily unavailable; try again later.")]
            session = self.sessions.get(session.session_id) or session
        lines = [tr("{session} ({id}) · {cli}", session=session.label, id=session.session_id, cli=session.cli)]
        if full:
            lines.extend([
                tr("Status: {status}", status=self._session_status_text(session)),
                tr("Directory: {cwd}", cwd=session.cwd),
                tr("Model: {model}", model=self._model_display(session)),
                tr("Reasoning effort: {effort}", effort=self._effort_display(session)),
            ])
            with self._state_lock:
                view = next((
                    view for (session_id, _turn_id), view in self._turns.items()
                    if session_id == session.session_id and view.status == "running"
                ), None)
                if view:
                    lines.append(tr(
                        "Current task: running for {seconds} s",
                        seconds=max(0, int(time.monotonic() - view.started_at)),
                    ))
                    if (
                        view.model_label != self._model_header_label(session)
                        or view.effort_label != self._effort_header_label(session)
                    ):
                        lines.append(tr(
                            "Current task model: {model} · reasoning effort: {effort}",
                            model=view.model_label, effort=view.effort_label,
                        ))
        if model := self._profile_model(session):
            lines.append(tr("Native profile model: {model}", model=model))
        if full and session.cli == "claude":
            lines.append(claude_auth(self.config.cli_commands["claude"]))
        if not full:
            lines.append(tr("Model: {model}", model=self._model_display(session)))
        lines.extend(context_lines(session.usage))
        if claude_context_unavailable:
            lines.append(tr("The native Claude context query is unavailable right now; showing saved data."))
        if full:
            lines.extend(usage_lines(session.usage))
            if session.backend == "codex-app-server":
                if session.external_id:
                    try:
                        goal = self.codex.get_goal(session.external_id, timeout=5)
                    except CodexBackendError:
                        goal = None
                    if goal:
                        goal_status = self._goal_status_label(str(goal.get("status") or ""))
                        objective = " ".join(str(goal.get("objective") or "").split())
                        if len(objective) > 160:
                            objective = objective[:157] + "..."
                        lines.append(tr("Goal: {status} · {objective}", status=goal_status, objective=objective))
                try:
                    lines.extend(quota_lines(self.codex.read_rate_limits()))
                except CodexBackendError:
                    lines.append(tr("Account quota: temporarily unavailable; try again later."))
            elif session.cli == "agy":
                lines.extend(agy_quota(self.config.cli_commands["agy"]))
            elif session.cli == "claude" and session.backend == "headless-json":
                lines.extend(claude_quota or [tr("Account quota: Claude returned no quota data.")])
            else:
                lines.append(tr("Account quota: {cli} offers no quota query through this integration.", cli=session.cli))
        return "\n".join(lines)

    def _surface_switched_session(self, session: CliSession) -> None:
        with self._publish_lock:
            self._surface_switched_session_locked(session)

    def _surface_switched_session_locked(self, session: CliSession) -> None:
        """When switching back to a session, put its most useful current state at the bottom of the chat."""
        bot_key = self._active_bot_key()
        with self._state_lock:
            pending_views = [
                view
                for (session_id, _turn_id), view in self._turns.items()
                if session_id == session.session_id
            ]
            source_view = next(
                (
                    view
                    for view in pending_views
                    if view.status == "running" or view.bot_key != bot_key
                ),
                None,
            )
            if source_view and source_view.status == "running" and source_view.bot_key == bot_key:
                # The status pump re-pins the running state for the bot that started it.
                return
            if source_view and source_view.bot_key != bot_key:
                rendered, _answer = self._render_turn(source_view, time.monotonic())
            else:
                rendered = None
            for view in pending_views:
                if view.bot_key != bot_key:
                    continue
                # The CLI finished but its final state is unpublished: force a new card at the bottom.
                self._abandon_view_cards(view)
                view.dirty = True
        if rendered is not None:
            try:
                message_id = self._telegram(bot_key).send_rich_markdown(
                    session.chat_id, rendered
                )
                if message_id is not None:
                    self.sessions.bind_message(
                        session.chat_id, message_id, session.session_id, bot_key
                    )
                    if source_view and source_view.status == "completed":
                        self.sessions.set_last_completed_message(
                            session.session_id, message_id, bot_key
                        )
                        self._last_completed_results[session.session_id] = rendered
            except TelegramError as exc:
                LOGGER.warning(
                    "could not surface running state for %s on bot %s: %s",
                    session.session_id,
                    bot_key,
                    exc,
                )
            return
        if pending_views or self._session_is_busy(session):
            return

        source_message_id = self.sessions.get_last_completed_message(
            session.session_id, bot_key
        )
        cached_result = self._last_completed_results.get(session.session_id)
        # A saved message pointer may reference only the first chunk (or a
        # truncated background card). Use the full cached result when available.
        if source_message_id is not None and (
            not cached_result or len(split_markdown(cached_result)) == 1
        ):
            try:
                copied_id = self._telegram(bot_key).copy_message(
                    session.chat_id, session.chat_id, source_message_id
                )
            except TelegramError as exc:
                LOGGER.warning(
                    "could not surface last completed message for %s: %s",
                    session.session_id,
                    exc,
                )
            else:
                if copied_id is not None:
                    self.sessions.bind_message(
                        session.chat_id, copied_id, session.session_id, bot_key
                    )
                    self.sessions.set_last_completed_message(
                        session.session_id, copied_id, bot_key
                    )
                    return

        if cached_result:
            try:
                copied_id = self._telegram(bot_key).send_rich_markdown(
                    session.chat_id, cached_result
                )
            except TelegramError as exc:
                LOGGER.warning(
                    "could not surface cached result for %s on bot %s: %s",
                    session.session_id,
                    bot_key,
                    exc,
                )
            else:
                if copied_id is not None:
                    self.sessions.bind_message(
                        session.chat_id, copied_id, session.session_id, bot_key
                    )
                    self.sessions.set_last_completed_message(
                        session.session_id, copied_id, bot_key
                    )
                    return

        self._send(session.chat_id, tr("[{session}] · How can I help?", session=session.session_id))

    def _sessions_view(
        self, chat_id: int, include_archived: bool = False
    ) -> tuple[str, dict[str, Any]]:
        current = self._current_session(chat_id)
        sessions = self.sessions.list_for_chat(chat_id, include_archived=include_archived)
        lines = [tr("Sessions (tap a button to switch):")]
        buttons: list[list[dict[str, str]]] = []
        for session in sessions:
            selected = bool(current and current.session_id == session.session_id)
            marker = "▶" if selected else " "
            if session.archived:
                status = tr("Archived")
            else:
                status = self._session_status_text(session)
                if not self.sessions.is_alive(session):
                    status += tr(" · exited")
            identity = session.label
            if session.display_name:
                identity += f" ({session.session_id})"
            lines.append(f"{marker} {identity} · {status} · {self._model_display(session)}\n    {session.cwd}")
            if session.archived:
                buttons.append([
                    {"text": tr("Restore {session}", session=session.label), "callback_data": f"restore:{session.session_id}"},
                    {"text": tr("Delete…"), "callback_data": f"delete?:{session.session_id}"},
                ])
            elif self.sessions.is_alive(session):
                label = f"✓ {session.label}" if selected else session.label
                row = [{"text": label, "callback_data": f"use:{session.session_id}"}]
                if self._session_is_busy(session):
                    row.append({"text": tr("Interrupt"), "callback_data": f"interrupt:{session.session_id}"})
                buttons.append(row)
                buttons.append([
                    {"text": tr("Archive"), "callback_data": f"archive:{session.session_id}"},
                    {"text": tr("Delete…"), "callback_data": f"delete?:{session.session_id}"},
                ])
        return "\n".join(lines), {"inline_keyboard": buttons}

    def _send_sessions(self, chat_id: int, include_archived: bool = False) -> None:
        sessions = self.sessions.list_for_chat(chat_id, include_archived=include_archived)
        if not sessions:
            self._send(chat_id, tr("There are no sessions yet."))
            return
        text, markup = self._sessions_view(chat_id, include_archived=include_archived)
        try:
            self.telegram.send_message(chat_id, text, reply_markup=markup)
        except TelegramError:
            LOGGER.exception("could not send session keyboard to chat %s", chat_id)

    def _model_view(self, session: CliSession) -> tuple[str, dict[str, Any]]:
        models = list_models(session.cli, self.config.cli_commands[session.cli])
        current = self._effective_model(session) or self._native_settings(session)[0]
        lines = [
            tr("{session} · current model: {model}", session=session.label, model=self._model_display(session)),
        ]
        if profile := self._profile_model(session):
            lines.append(tr("Native profile model: {model}", model=profile))
        last = safe_label((session.usage or {}).get("model"))
        if last and current and last != current:
            lines.append(tr("Usage model: {model}", model=last))
        lines.append(tr("Tap to switch (applies from the next task):"))
        buttons: list[list[dict[str, str]]] = []
        for model in models:
            marker = "✓ " if model == current else ""
            buttons.append([{
                "text": f"{marker}{model}"[:64],
                "callback_data": f"model:{session.session_id}:{self._model_choice_id(model)}",
            }])
        reset_label = tr("Restore gateway default") if self.config.default_model_for(session.cli) else tr("Restore default")
        buttons.append([{"text": reset_label, "callback_data": f"modelclear:{session.session_id}"}])
        if not models:
            lines.append(tr("This CLI cannot list its models; use /model <name> directly."))
        return "\n".join(lines), {"inline_keyboard": buttons}

    @staticmethod
    def _model_choice_id(model: str) -> str:
        # Catalog ordering can change between rendering and clicking a button.
        return hashlib.sha256(model.encode("utf-8")).hexdigest()[:16]

    def _effort_view(self, session: CliSession) -> tuple[str, dict[str, Any]]:
        efforts = list_efforts(session.cli)
        current = self._effective_effort(session) or self._native_settings(session)[1]
        lines = [
            tr("{session} · current reasoning effort: {effort}", session=session.label, effort=self._effort_display(session)),
            tr("Tap to switch (applies from the next task):"),
        ]
        buttons: list[list[dict[str, str]]] = []
        for index, effort in enumerate(efforts):
            marker = "✓ " if effort == current else ""
            buttons.append([{
                "text": f"{marker}{effort}",
                "callback_data": f"effort:{session.session_id}:{index}",
            }])
        reset_label = tr("Restore gateway default") if self.config.default_effort_for(session.cli) else tr("Restore default")
        buttons.append([{"text": reset_label, "callback_data": f"effortclear:{session.session_id}"}])
        if not efforts:
            lines.append(tr("This CLI does not support setting the reasoning effort."))
        return "\n".join(lines), {"inline_keyboard": buttons}

    def _send_model_picker(self, chat_id: int, session: CliSession) -> None:
        text, markup = self._model_view(session)
        try:
            self.telegram.send_message(chat_id, text, reply_markup=markup)
        except TelegramError:
            LOGGER.exception("could not send model picker to chat %s", chat_id)

    def _send_effort_picker(self, chat_id: int, session: CliSession) -> None:
        text, markup = self._effort_view(session)
        try:
            self.telegram.send_message(chat_id, text, reply_markup=markup)
        except TelegramError:
            LOGGER.exception("could not send effort picker to chat %s", chat_id)

    @staticmethod
    def _goal_status_label(status: str) -> str:
        if status in GOAL_STATUS_LABELS:
            return tr(GOAL_STATUS_LABELS[status])
        return status or tr("Unavailable")

    @staticmethod
    def _format_goal_duration(seconds: int) -> str:
        if seconds < 60:
            return f"{seconds}s"
        minutes, remainder = divmod(seconds, 60)
        if minutes < 60:
            return f"{minutes}m {remainder}s" if remainder else f"{minutes}m"
        hours, rem_minutes = divmod(minutes, 60)
        return f"{hours}h {rem_minutes}m" if rem_minutes else f"{hours}h"

    def _goal_view(
        self, session: CliSession, goal: dict[str, Any] | None
    ) -> tuple[str, dict[str, Any] | None]:
        if not goal:
            return (
                tr(
                    "{session} has no goal set.\n"
                    "Use /goal <objective> to set a Codex thread goal, or /effort persistent on supporting models (such as gpt-6.3-astra) for persistent mode.",
                    session=session.label,
                ),
                None,
            )
        status_key = str(goal.get("status") or "")
        lines = [
            tr(
                "{session} · Goal ({status})",
                session=session.label,
                status=self._goal_status_label(status_key),
            )
        ]
        objective = str(goal.get("objective") or "").strip()
        if len(objective) > 3000:
            objective = objective[:2999].rstrip() + "…"
        if objective:
            lines.append(tr("Objective: {objective}", objective=objective))
        progress_parts: list[str] = []
        tokens_used = goal.get("tokensUsed")
        token_budget = goal.get("tokenBudget")
        time_used = goal.get("timeUsedSeconds")
        if isinstance(tokens_used, int) and isinstance(token_budget, int) and token_budget > 0:
            progress_parts.append(
                tr("{used:,} / {budget:,} tokens", used=tokens_used, budget=token_budget)
            )
        elif isinstance(tokens_used, int) and tokens_used > 0:
            progress_parts.append(tr("{used:,} tokens", used=tokens_used))
        if isinstance(time_used, int) and time_used > 0:
            progress_parts.append(self._format_goal_duration(time_used))
        if progress_parts:
            lines.append(tr("Progress: {details}", details=" · ".join(progress_parts)))
        buttons: list[dict[str, str]] = []
        if status_key == "active":
            buttons.append({"text": tr("Pause"), "callback_data": f"goalpause:{session.session_id}"})
        elif status_key in {"paused", "blocked", "usageLimited", "budgetLimited"}:
            buttons.append({"text": tr("Resume"), "callback_data": f"goalresume:{session.session_id}"})
        buttons.append({"text": tr("Clear"), "callback_data": f"goalclear:{session.session_id}"})
        return "\n".join(lines), {"inline_keyboard": [buttons]}

    def _send_goal_view(
        self, chat_id: int, session: CliSession, goal: dict[str, Any] | None
    ) -> None:
        text, markup = self._goal_view(session, goal)
        try:
            self.telegram.send_message(chat_id, text, reply_markup=markup)
        except TelegramError:
            LOGGER.exception("could not send goal view to chat %s", chat_id)

    def _set_codex_goal(
        self,
        thread_id: str,
        *,
        objective: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        bot_key = self._active_bot_key()
        user_id = self._active_user_id()
        remember_route = status == "active" or objective is not None
        previous_route: tuple[str, int] | None = None
        if remember_route:
            with self._state_lock:
                previous_route = self._codex_goal_routes.get(thread_id)
                self._codex_goal_routes[thread_id] = (bot_key, user_id)
        try:
            return self.codex.set_goal(thread_id, objective=objective, status=status)
        except CodexBackendError:
            if remember_route:
                with self._state_lock:
                    if self._codex_goal_routes.get(thread_id) == (bot_key, user_id):
                        if previous_route is None:
                            self._codex_goal_routes.pop(thread_id, None)
                        else:
                            self._codex_goal_routes[thread_id] = previous_route
            raise

    def _codex_turn_route(self, session: CliSession) -> tuple[str | None, int | None]:
        route = self.sessions.unfinished_route(session.session_id)
        if route is not None:
            return route, None
        if session.external_id:
            with self._state_lock:
                goal_route = self._codex_goal_routes.get(session.external_id)
            if goal_route and goal_route[0] in self._telegrams:
                return goal_route[0], (goal_route[1] or None)
        current_bots = [
            bot
            for bot in self.sessions.current_bots_for_session(session.session_id, session.chat_id)
            if bot in self._telegrams
        ]
        if len(current_bots) == 1:
            return current_bots[0], None
        if current_bots:
            return ("default" if "default" in current_bots else current_bots[0]), None
        return None, None

    def _handle_goal_command(self, chat_id: int, session: CliSession, arg: str) -> None:
        refreshed = self.sessions.get(session.session_id) or session
        thread_id = refreshed.external_id
        if (
            refreshed.archived
            or refreshed.cli not in self.config.enabled_clis
            or refreshed.backend != "codex-app-server"
            or not thread_id
        ):
            self._send(chat_id, tr("Session expired"))
            return
        subcommand = arg.lower()
        try:
            if not arg:
                goal = self.codex.get_goal(thread_id)
                self._send_goal_view(chat_id, refreshed, goal)
            elif subcommand == "pause":
                goal = self._set_codex_goal(thread_id, status="paused")
                self._send_goal_view(chat_id, refreshed, goal)
            elif subcommand == "resume":
                goal = self._set_codex_goal(thread_id, status="active")
                self._send_goal_view(chat_id, refreshed, goal)
            elif subcommand == "clear":
                cleared = self.codex.clear_goal(thread_id)
                with self._state_lock:
                    self._codex_goal_routes.pop(thread_id, None)
                self._send(
                    chat_id,
                    tr("Cleared the goal for {session}.", session=refreshed.label)
                    if cleared
                    else tr("{session} has no goal set.", session=refreshed.label),
                )
            else:
                goal = self._set_codex_goal(thread_id, objective=arg, status="active")
                self._send_goal_view(chat_id, refreshed, goal)
        except CodexBackendError as exc:
            self._send(chat_id, tr("Goal command failed: {error}", error=exc))

    def _run_goal_callback(
        self, chat_id: int, message_id: int | None, session: CliSession, action: str
    ) -> None:
        refreshed = self.sessions.get(session.session_id) or session
        thread_id = refreshed.external_id
        if refreshed.archived or refreshed.backend != "codex-app-server" or not thread_id:
            self._send(chat_id, tr("Session expired"))
            return
        try:
            if action == "goalpause":
                goal = self._set_codex_goal(thread_id, status="paused")
                text, markup = self._goal_view(refreshed, goal)
            elif action == "goalresume":
                goal = self._set_codex_goal(thread_id, status="active")
                text, markup = self._goal_view(refreshed, goal)
            else:
                cleared = self.codex.clear_goal(thread_id)
                with self._state_lock:
                    self._codex_goal_routes.pop(thread_id, None)
                text = (
                    tr("Cleared the goal for {session}.", session=refreshed.label)
                    if cleared
                    else tr("{session} has no goal set.", session=refreshed.label)
                )
                markup = None
        except CodexBackendError as exc:
            self._send(chat_id, tr("Goal command failed: {error}", error=exc))
            return
        try:
            if isinstance(message_id, int):
                self.telegram.edit_message(chat_id, message_id, text, reply_markup=markup)
            else:
                self.telegram.send_message(chat_id, text, reply_markup=markup)
        except TelegramError:
            LOGGER.exception("could not update goal card for chat %s", chat_id)

    def _handle_callback_query(self, callback: dict[str, Any]) -> None:
        query_id = callback.get("id")
        sender = callback.get("from")
        message = callback.get("message")
        data = callback.get("data")
        user_id = sender.get("id") if isinstance(sender, dict) else None
        chat = message.get("chat") if isinstance(message, dict) else None
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        chat_type = chat.get("type") if isinstance(chat, dict) else None
        message_id = message.get("message_id") if isinstance(message, dict) else None
        if not isinstance(query_id, str):
            return
        if (
            not isinstance(user_id, int)
            or user_id not in self.config.allowed_user_ids
            or not isinstance(chat_id, int)
            or (chat_type != "private" and not self.config.allow_groups)
        ):
            try:
                self.telegram.answer_callback_query(query_id, tr("Not allowed"))
            except TelegramError:
                pass
            return
        if not isinstance(data, str) or ":" not in data:
            try:
                self.telegram.answer_callback_query(query_id, tr("Unknown action"))
            except TelegramError:
                pass
            return
        action, target = data.split(":", 1)
        if action == "ask":
            self._handle_question_callback(query_id, target, user_id, chat_id, message_id)
            return
        if action == "results":
            self._handle_result_callback(query_id, target, user_id, chat_id, message_id)
            return
        if action == "new":
            if target not in self.config.enabled_clis:
                try:
                    self.telegram.answer_callback_query(query_id, tr("That CLI is no longer available; use /new again"))
                except TelegramError:
                    pass
                return
            try:
                self.telegram.answer_callback_query(query_id, tr("Creating {cli}", cli=target))
            except TelegramError:
                LOGGER.exception("could not answer new-session callback for chat %s", chat_id)
            if isinstance(message_id, int):
                try:
                    self.telegram.edit_message(chat_id, message_id, tr("Picked {cli}; creating…", cli=target))
                except TelegramError:
                    LOGGER.exception("could not close new-session picker for chat %s", chat_id)
            self._new_session(chat_id, target, None)
            return

        if action == "reload":
            try:
                self.telegram.answer_callback_query(query_id, tr("Reloading"))
            except TelegramError:
                LOGGER.exception("could not answer reload callback for chat %s", chat_id)
            try:
                result = self._reload_cli_backends(chat_id, target)
            except (AgyBackendError, CodexBackendError, SessionError) as exc:
                result = tr("Reload failed: {error}", error=exc)
            try:
                if isinstance(message_id, int):
                    self.telegram.edit_message(chat_id, message_id, result)
                else:
                    self._send(chat_id, result)
            except TelegramError:
                LOGGER.exception("could not finish reload callback for chat %s", chat_id)
            return

        if action in {"file", "photo", "video"}:
            resolved = self.sessions.resolve_artifact(
                chat_id, target, self._active_bot_key()
            )
            if not resolved:
                self.telegram.answer_callback_query(query_id, tr("This file is no longer available"))
                return
            _session, path = resolved
            try:
                path = self._validated_local_file(path)
            except (OSError, ValueError) as exc:
                LOGGER.warning("artifact send failed: %s", exc)
                self._send(chat_id, tr("Could not send the file: {error}", error=exc))
                return
            with self._state_lock:
                uploading = target in self._artifact_uploads
                self._artifact_uploads.add(target)
            if uploading:
                try:
                    self.telegram.answer_callback_query(query_id, tr("Already sending; please wait"))
                except TelegramError:
                    pass
                return
            try:
                self.telegram.answer_callback_query(query_id, tr("Sending"))
            except TelegramError as exc:
                with self._state_lock:
                    self._artifact_uploads.discard(target)
                LOGGER.warning("artifact send failed: %s", exc)
                self._send(chat_id, tr("Could not send the file: {error}", error=exc))
                return
            self._run_in_background(
                f"artifact-{target}", self._send_artifact_file, chat_id, target, path, action
            )
            return

        if action == "sendpath":
            # An artifact over the Bot API upload limit cannot be sent as a file; return its local path.
            resolved = self.sessions.resolve_artifact(chat_id, target, self._active_bot_key())
            if not resolved:
                self.telegram.answer_callback_query(query_id, tr("This path is no longer available"))
                return
            try:
                self.telegram.answer_callback_query(query_id, tr("Path sent"))
            except TelegramError:
                pass
            path = resolved[1]
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            self._send(
                chat_id,
                tr(
                    "The artifact exceeds Telegram's send limit, so here is its local path:\n`{path}`\n"
                    "Size {size:.1f} MiB / limit {limit:.0f} MiB",
                    path=path, size=size / (1024 * 1024),
                    limit=self.config.telegram_max_file_bytes / (1024 * 1024),
                ),
            )
            return

        if action in {"model", "modelclear", "effort", "effortclear"}:
            if action in {"model", "effort"}:
                session_id, separator, index_text = target.partition(":")
                index = int(index_text) if separator and index_text.isdigit() else -1
            else:
                session_id, index = target, -1
            session = self.sessions.get(session_id)
            if not session or session.chat_id != chat_id or session.archived:
                self.telegram.answer_callback_query(query_id, tr("Session expired"))
                return
            if action == "modelclear":
                self.sessions.set_model(session_id, None)
                default_model = self.config.default_model_for(session.cli)
                notice = (
                    tr("Restored the gateway default model {model}", model=default_model) if default_model
                    else tr("Restored the default model")
                )
            elif action == "effortclear":
                self.sessions.set_effort(session_id, None)
                default_effort = self.config.default_effort_for(session.cli)
                notice = (
                    tr("Restored the gateway default reasoning effort {effort}", effort=default_effort)
                    if default_effort
                    else tr("Restored the default reasoning effort")
                )
            elif action == "model":
                models = list_models(session.cli, self.config.cli_commands[session.cli])
                selected = [model for model in models if self._model_choice_id(model) == index_text]
                if len(selected) == 1:
                    value = selected[0]
                    self.sessions.set_model(session_id, value)
                    notice = tr("Model set to {model}", model=value)
                else:
                    notice = tr("That choice expired; use /model again")
            else:
                efforts = list_efforts(session.cli)
                if 0 <= index < len(efforts):
                    value = efforts[index]
                    self.sessions.set_effort(session_id, value)
                    notice = tr("Reasoning effort set to {effort}", effort=value)
                else:
                    notice = tr("That choice expired; use /effort again")
            try:
                self.telegram.answer_callback_query(query_id, notice)
                if isinstance(message_id, int):
                    refreshed = self.sessions.get(session_id)
                    if refreshed:
                        text, markup = (
                            self._model_view(refreshed)
                            if action in {"model", "modelclear"}
                            else self._effort_view(refreshed)
                        )
                        self.telegram.edit_message(chat_id, message_id, text, reply_markup=markup)
            except TelegramError:
                LOGGER.exception("could not update model/effort picker for chat %s", chat_id)
            return

        if action in {"goalpause", "goalresume", "goalclear"}:
            session = self.sessions.get(target)
            if (
                not session
                or session.chat_id != chat_id
                or session.archived
                or session.cli not in self.config.enabled_clis
                or session.backend != "codex-app-server"
                or not session.external_id
            ):
                try:
                    self.telegram.answer_callback_query(query_id, tr("Session expired"))
                except TelegramError:
                    pass
                return
            try:
                self.telegram.answer_callback_query(query_id, tr("Updating goal…"))
            except TelegramError:
                pass
            self._run_in_background(
                f"goal-cb-{session.session_id}",
                self._run_goal_callback,
                chat_id,
                message_id if isinstance(message_id, int) else None,
                session,
                action,
            )
            return

        session = self.sessions.get(target)
        if not session or session.chat_id != chat_id:
            self.telegram.answer_callback_query(query_id, tr("Session expired"))
            return
        try:
            if action in {"taskinterrupt", "clearqueue", "stopqueue"}:
                if action == "taskinterrupt":
                    interrupted = self._interrupt_session(session)
                    notice = tr("Interrupted the current task") if interrupted else tr("No task is running")
                elif action == "clearqueue":
                    cleared = self._clear_queue(session.session_id)
                    notice = tr("Cleared {count} queued messages", count=cleared) if cleared else tr("The queue is already empty")
                else:
                    # Clear first so the terminal callback cannot start the next queued turn.
                    cleared = self._clear_queue(session.session_id)
                    interrupted = self._interrupt_session(session)
                    if interrupted:
                        notice = tr("Interrupted and cleared {count} queued messages", count=cleared)
                    else:
                        notice = tr("Cleared {count} queued messages", count=cleared) if cleared else tr("No task is running")
                self.telegram.answer_callback_query(query_id, notice)
                if isinstance(message_id, int):
                    text, markup = self._tasks_view(chat_id)
                    self.telegram.edit_message(chat_id, message_id, text, reply_markup=markup)
                return

            refresh = True
            include_archived = False
            switched = False
            if action == "use":
                self._switch_session(chat_id, session.session_id)
                switched = True
                notice = tr("Switched to {session}", session=session.label)
            elif action == "interrupt":
                interrupted = self._interrupt_session(session)
                notice = tr("Interrupted") if interrupted else tr("No task is running")
            elif action == "archive":
                self._retire_session(session, delete=False)
                notice = tr("Archived")
            elif action == "restore":
                if session.archived and session.backend == "agy-acp" and session.external_id:
                    self._run_in_background("restore-agy", self._restore_agy, session)
                    self.telegram.answer_callback_query(query_id, tr("Restoring session…"))
                    return
                self.sessions.set_archived(session.session_id, False)
                notice = tr("Restored")
                include_archived = True
            elif action == "delete?":
                self.telegram.answer_callback_query(query_id, tr("Please confirm"))
                self._send_delete_confirmation(chat_id, session)
                return
            elif action == "delete!":
                self._retire_session(session, delete=True)
                notice = tr("Deleted")
                refresh = False
                if isinstance(message_id, int):
                    self.telegram.edit_message(
                        chat_id, message_id, tr("Deleted {session} ({id}).", session=session.label, id=session.session_id)
                    )
            elif action == "cancel":
                notice = tr("Cancelled")
                refresh = False
                if isinstance(message_id, int):
                    self.telegram.edit_message(chat_id, message_id, tr("Deletion cancelled."))
            else:
                self.telegram.answer_callback_query(query_id, tr("Unknown action"))
                return
            self.telegram.answer_callback_query(query_id, notice)
            if refresh and isinstance(message_id, int):
                text, markup = self._sessions_view(chat_id, include_archived=include_archived)
                self.telegram.edit_message(chat_id, message_id, text, reply_markup=markup)
            if switched:
                self._surface_switched_session(session)
        except TelegramError:
            LOGGER.exception("could not update session keyboard for chat %s", chat_id)
        except (AgyBackendError, CodexBackendError, SessionError) as exc:
            try:
                self.telegram.answer_callback_query(query_id, str(exc))
            except TelegramError:
                pass

    def _restore_agy(self, session: CliSession) -> None:
        try:
            with self._backend_reload_lock:
                self.agy.resume_session(session.external_id or "", session.cwd,
                                        model=self._effective_model(session), effort=self._effective_effort(session))
                self.sessions.set_archived(session.session_id, False)
            self._send(session.chat_id, tr("Restored. Switch with /use {id}", id=session.session_id))
        except (AgyBackendError, SessionError):
            self._send(session.chat_id, tr("Could not resume AGY. The session remains archived."))

    def _send_artifact_file(self, chat_id: int, token: str, path: Path, action: str) -> None:
        try:
            try:
                if path.suffix.lower() == ".mp4":
                    self.telegram.send_local_file(chat_id, path, as_video=True)
                else:
                    self.telegram.send_local_file(chat_id, path, as_photo=action == "photo")
            except TelegramError as exc:
                if (
                    action != "photo"
                    or path.suffix.lower() == ".mp4"
                    or exc.retry_after is not None
                    or not exc.fallback_allowed
                ):
                    raise
                self.telegram.send_local_file(chat_id, path, as_photo=False)
        except (OSError, ValueError, TelegramError) as exc:
            LOGGER.warning("artifact send failed: %s", exc)
            self._send(chat_id, tr("Could not send the file: {error}", error=exc))
        finally:
            with self._state_lock:
                self._artifact_uploads.discard(token)

    def _interrupt_session(self, session: CliSession) -> bool:
        if not self.sessions.get_in_flight(session.session_id):
            # With the session idle, /interrupt falls back to the direct command running in this chat.
            if self.direct_commands.interrupt_chat(session.chat_id, self._active_bot_key()):
                return True
        return self._interrupt_session_turn(session)

    def _interrupt_session_turn(self, session: CliSession) -> bool:
        if session.backend == "codex-app-server" and session.external_id:
            with self._state_lock:
                turn_id = self._codex_active_turns.get(session.external_id)
            if not turn_id or turn_id == "starting":
                return False
            # The terminal notification may arrive before interrupt() returns.
            self._interrupted_sessions.add(session.session_id)
            try:
                self.codex.interrupt(session.external_id, turn_id)
            except Exception:
                self._interrupted_sessions.discard(session.session_id)
                raise
            self.sessions.clear_in_flight(session.session_id, turn_id)
            return True
        if session.backend == "agy-acp" and session.external_id:
            with self._state_lock:
                turn_id = self._agy_active_turns.get(session.external_id)
            if not turn_id or turn_id == "starting":
                return False
            self._interrupted_sessions.add(session.session_id)
            try:
                interrupted = self.agy.interrupt(session.external_id, turn_id)
            except Exception:
                self._interrupted_sessions.discard(session.session_id)
                raise
            if interrupted:
                self.sessions.clear_in_flight(session.session_id, turn_id)
            else:
                self._interrupted_sessions.discard(session.session_id)
            return interrupted
        if session.backend == "headless-json":
            turn_id = self.sessions.get_in_flight(session.session_id)
            self._interrupted_sessions.add(session.session_id)
            try:
                interrupted = self.headless.interrupt(session.session_id)
            except Exception:
                self._interrupted_sessions.discard(session.session_id)
                raise
            if interrupted:
                # Never clear a queued successor's recovery record or state.
                if turn_id:
                    self.sessions.clear_in_flight(session.session_id, turn_id)
            else:
                self._interrupted_sessions.discard(session.session_id)
            return interrupted
        return False

    def _reload_cli_backends(self, chat_id: int, target: str) -> str:
        """Reload resident backends without changing native session IDs.

        Codex owns one app-server shared by every Codex thread, so selecting one
        Codex session necessarily restarts that shared process and then resumes
        every saved thread. Claude, Grok and Pi are spawned once per turn; when
        idle there is no resident process to restart, and their next turn already
        resolves the configured command to the currently installed executable.
        """
        focus: CliSession | None = None
        if target == "all":
            target_clis = set(self.config.enabled_clis)
        else:
            focus = (
                self._current_session(chat_id)
                if target == "current"
                else self.sessions.get(target)
            )
            if (
                not focus
                or focus.chat_id != chat_id
                or focus.archived
                or focus.cli not in self.config.enabled_clis
            ):
                raise SessionError(tr("The session expired; use /reload again"))
            target_clis = {focus.cli}

        with self._backend_reload_lock:
            all_sessions = self.sessions.all_sessions()
            resident_clis = {"codex", "agy"}
            if focus and focus.cli not in resident_clis:
                candidates = [focus]
            else:
                candidates = [
                    session
                    for session in all_sessions
                    if session.cli in target_clis and not session.archived
                ]
            busy = [
                session.label
                for session in candidates
                if self._session_is_busy(session)
            ]
            if "codex" in target_clis:
                with self._state_lock:
                    codex_operation_pending = bool(
                        self._pending_codex_compactions or self._codex_compaction_turns
                    )
                if codex_operation_pending and not busy:
                    busy.append(tr("Codex context compaction"))
            if "agy" in target_clis:
                with self._state_lock:
                    agy_operation_pending = bool(self._agy_compacting)
                if agy_operation_pending and not busy:
                    busy.append(tr("AGY context compaction"))
            if busy:
                shown = join_items(busy[:5]) + (tr(" etc.") if len(busy) > 5 else "")
                raise SessionError(tr("Tasks are still running: {tasks}; wait for them to finish and retry", tasks=shown))

            clear_listing_cache()
            lines: list[str] = []
            if "codex" in target_clis:
                self.codex.close()
                try:
                    self.codex.start()
                except CodexBackendError:
                    # initialize may fail after the process has started. Do not
                    # leave a half-initialized app-server behind.
                    self.codex.close()
                    raise
                self._offline_backends.discard("codex")
                codex_sessions = [
                    session
                    for session in all_sessions
                    if session.cli == "codex"
                    and session.backend == "codex-app-server"
                    and session.external_id
                ]
                resumed: list[str] = []
                failed: list[str] = []
                for session in codex_sessions:
                    try:
                        self._resume_or_init_codex_session(session)
                    except CodexBackendError:
                        LOGGER.exception(
                            "could not resume Codex thread after reload: %s",
                            session.session_id,
                        )
                        self._set_session_state(session.session_id, STATE_FAILED)
                        failed.append(session.label)
                    else:
                        if not self.sessions.get_in_flight(session.session_id):
                            self._set_session_state(session.session_id, STATE_IDLE)
                        resumed.append(session.label)
                lines.append(tr("Codex backend restarted; resumed {count} sessions.", count=len(resumed)))
                if failed:
                    lines.append(tr(
                        "Could not resume: {sessions}",
                        sessions=join_items(failed[:5]) + (tr(" etc.") if len(failed) > 5 else ""),
                    ))

            if "agy" in target_clis:
                self.agy.close()
                try:
                    self.agy.start()
                except AgyBackendError:
                    self.agy.close()
                    raise
                self._offline_backends.discard("agy")
                agy_sessions = [
                    session
                    for session in all_sessions
                    if session.cli == "agy"
                    and not session.archived
                    and session.backend in {"agy-acp", "headless-json"}
                ]
                agy_resumed: list[str] = []
                agy_failed: list[str] = []
                for session in agy_sessions:
                    try:
                        if session.external_id:
                            self.agy.resume_session(
                                session.external_id,
                                session.cwd,
                                model=self._effective_model(session),
                                effort=self._effective_effort(session),
                            )
                            if session.backend != "agy-acp":
                                self.sessions.update_backend(
                                    session.session_id, "agy-acp", session.external_id
                                )
                        else:
                            new_id = self.agy.start_session(
                                session.cwd,
                                model=self._effective_model(session),
                                effort=self._effective_effort(session),
                            )
                            self.sessions.update_backend(session.session_id, "agy-acp", new_id)
                    except AgyBackendError:
                        LOGGER.exception(
                            "could not resume AGY session after reload: %s",
                            session.session_id,
                        )
                        self._set_session_state(session.session_id, STATE_FAILED)
                        agy_failed.append(session.label)
                    else:
                        if not self.sessions.get_in_flight(session.session_id):
                            self._set_session_state(session.session_id, STATE_IDLE)
                        agy_resumed.append(session.label)
                lines.append(tr("AGY backend restarted; resumed {count} sessions.", count=len(agy_resumed)))
                if agy_failed:
                    lines.append(tr(
                        "Could not resume: {sessions}",
                        sessions=join_items(agy_failed[:5]) + (tr(" etc.") if len(agy_failed) > 5 else ""),
                    ))

            headless_clis = [
                cli
                for cli in self.config.enabled_clis
                if cli in target_clis and cli not in resident_clis
            ]
            if headless_clis:
                lines.append(tr(
                    "{clis}: a new process starts for each task, so the next task uses the installed version.",
                    clis=join_items(headless_clis),
                ))
            return "\n".join(lines) or tr("There is no CLI to reload.")

    def _compact_session(self, chat_id: int, session: CliSession) -> None:
        """Compact the current session's context: Codex through native thread/compact/start,
        Pi through a one-shot RPC.

        A busy session is refused (compaction needs an idle context). Grok and Claude have no
        manual compaction in this mode, so the reply explains that instead of pretending.
        """
        if self._session_is_busy(session):
            self._send(chat_id, tr("{session} is running; /interrupt it before compacting.", session=session.label))
            return
        if session.backend == "codex-app-server" and session.external_id:
            thread_id = session.external_id
            with self._state_lock:
                # Manual compaction emits an internal turn on the app-server reader
                # thread, which has no Telegram Bot thread-local scope. Remember the
                # command origin before the request so that turn is not mistaken for
                # a normal answer routed through the default Bot.
                self._pending_codex_compactions[thread_id] = self._active_bot_key()
            try:
                self.codex.compact_thread(thread_id)
            except Exception:
                with self._state_lock:
                    self._pending_codex_compactions.pop(thread_id, None)
                raise
            self._send(chat_id, tr("Started context compaction for {session}.", session=session.label))
            return
        if session.backend == "agy-acp" and session.external_id:
            external_id = session.external_id
            with self._state_lock:
                busy = self._session_is_busy_locked(session)
                if not busy:
                    self._turn_claims.add(session.session_id)
                    self._agy_compacting.add(external_id)
            if busy:
                self._send(chat_id, tr("{session} is running; /interrupt it before compacting.", session=session.label))
                return
            self._send(chat_id, tr("Compacting {session}'s context…", session=session.label))
            self._run_in_background(
                f"compact-{session.session_id}", self._run_agy_compaction, chat_id, session, external_id
            )
            return
        if session.cli == "agy":
            self._send(
                chat_id,
                tr(
                    "{session} is using legacy AGY headless mode; run /reload to upgrade it before compacting.",
                    session=session.label,
                ),
            )
            return
        if session.cli == "pi":
            with self._state_lock:
                # Claim the session so input sent during compaction is queued and
                # started once the compaction process exits.
                busy = self._session_is_busy_locked(session)
                if not busy:
                    self._turn_claims.add(session.session_id)
            if busy:
                self._send(chat_id, tr("{session} is running; /interrupt it before compacting.", session=session.label))
                return
            self._send(chat_id, tr("Compacting {session}'s context…", session=session.label))
            self._run_in_background(
                f"compact-{session.session_id}", self._run_pi_compaction, chat_id, session
            )
            return
        if session.cli == "claude":
            self._send(
                chat_id,
                tr(
                    "{session} uses Claude's automatic compaction (--autocompact); manual /compact "
                    "exists only in interactive mode, not headless.",
                    session=session.label,
                ),
            )
            return
        if session.cli == "dsh":
            self._send(
                chat_id,
                tr(
                    "{session} uses DSH headless sessions, which do not expose manual compaction. "
                    "Use /clear to start over.",
                    session=session.label,
                ),
            )
            return
        self._send(
            chat_id,
            tr(
                "{session} (Grok) has no manual compaction; Grok compacts automatically near 85% "
                "context. Use /clear to start over.",
                session=session.label,
            ),
        )

    def _run_agy_compaction(self, chat_id: int, session: CliSession, external_id: str) -> None:
        try:
            self.agy.compact_session(external_id)
        except AgyBackendError as exc:
            self._send(chat_id, tr("Compaction failed: {error}", error=exc))
        else:
            self.sessions.update_usage(session.session_id, external_id, {"context_tokens": None})
            self._send(chat_id, tr("{session}: context compacted.", session=session.label))
        finally:
            with self._state_lock:
                self._agy_compacting.discard(external_id)
            self._finish_turn(session)

    def _run_pi_compaction(self, chat_id: int, session: CliSession) -> None:
        try:
            result = self.headless.compact_session(session)
        except HeadlessBackendError as exc:
            with self._state_lock:
                interrupted = session.session_id in self._interrupted_sessions
                self._interrupted_sessions.discard(session.session_id)
            self._send(chat_id, tr("Compaction interrupted.") if interrupted else tr("Compaction failed: {error}", error=exc))
        else:
            self._send(chat_id, tr("{session}: {result}", session=session.label, result=result))
        finally:
            self._finish_turn(session)

    def _clear_session(self, chat_id: int, session: CliSession) -> None:
        with self._backend_reload_lock, self._publish_lock:
            self._clear_session_locked(chat_id, session)

    def _clear_session_locked(self, chat_id: int, session: CliSession) -> None:
        """Start a new conversation in the current session: the gateway record stays, the
        CLI context starts from zero.

        Codex gets a new thread and the old one is archived; headless sessions get a new
        external_id and turn_count resets (the next turn runs in first-turn mode). A busy
        session is refused.
        """
        if self._session_is_busy(session):
            self._send(chat_id, tr("{session} is running; /interrupt it before /clear.", session=session.label))
            return
        if session.backend == "codex-app-server" and session.external_id:
            old_thread = session.external_id
            try:
                thread_id = self.codex.start_thread(
                    session.cwd, model=self._effective_model(session)
                )
            except CodexBackendError:
                # Keep the old thread when a new one cannot be created.
                self._send(chat_id, tr("Could not create a new Codex thread; nothing was cleared."))
                return
            try:
                self.codex.archive_thread(old_thread)
            except CodexBackendError:
                LOGGER.warning("could not archive old Codex thread %s", old_thread)
            with self._state_lock:
                self._codex_goal_routes.pop(old_thread, None)
            self.sessions.update_backend(session.session_id, "codex-app-server", thread_id)
            self._reset_session_result(session)
            self._send(chat_id, tr("{session} started a new conversation (the old thread was archived).", session=session.label))
            return
        if session.backend == "agy-acp" and session.external_id:
            old_session = session.external_id
            try:
                new_session = self.agy.start_session(
                    session.cwd,
                    model=self._effective_model(session),
                    effort=self._effective_effort(session),
                )
            except AgyBackendError:
                self._send(chat_id, tr("Could not create a new AGY session; nothing was cleared."))
                return
            try:
                self.agy.close_session(old_session)
            except AgyBackendError:
                LOGGER.warning("could not close old AGY session %s", old_session)
            self.sessions.update_backend(session.session_id, "agy-acp", new_session)
            self._reset_session_result(session)
            self._send(chat_id, tr("{session} started a new conversation; the context was cleared.", session=session.label))
            return
        if session.backend == "headless-json":
            self.sessions.rotate_external_id(session.session_id)
            self._reset_session_result(session)
            self._send(chat_id, tr("{session} started a new conversation; the context was cleared.", session=session.label))
            return
        self._send(chat_id, tr("{session} does not support /clear.", session=session.label))

    def _reset_session_result(self, session: CliSession) -> None:
        with self._state_lock:
            self.sessions.clear_in_flight(session.session_id)
            self.sessions.clear_last_completed_messages(session.session_id)
            for receipt, item in self.sessions.deliveries().items():
                if item["session"] == session.session_id:
                    self.sessions.delivered(receipt)
            self._last_completed_results.pop(session.session_id, None)
            self._session_states[session.session_id] = STATE_IDLE
            self._clear_queue(session.session_id)
            for key in list(self._turns):
                if key[0] == session.session_id:
                    self._turns.pop(key, None)

    def _send_to_current(
        self, chat_id: int, text: str, attachments: tuple[Attachment, ...] = ()
    ) -> None:
        session = self._current_or_reply(chat_id)
        if not session:
            return
        self._send_to_session(chat_id, session, text, attachments)

    def _send_to_session(
        self,
        chat_id: int,
        session: CliSession,
        text: str,
        attachments: tuple[Attachment, ...] = (),
    ) -> None:
        bot_key = self._active_bot_key()
        if session.cli not in self.config.enabled_clis:
            self._send(chat_id, tr("{cli} is not enabled for this bot, so this session cannot continue.", cli=session.cli))
            return
        if self.sessions.get_in_flight(session.session_id) and not self._session_is_busy(session):
            self._send(chat_id, tr("Check native history · /resume {id} or /cancel {id}", id=session.session_id))
            return
        if session.session_id in self._receiving or session.session_id in self._paused_queues:
            self._start_session_turn(chat_id, session, text, attachments)
            return
        if session.backend == "codex-app-server" and session.external_id:
            with self._state_lock:
                active_turn = self._codex_active_turns.get(session.external_id)
                active_view = (
                    self._turns.get((session.session_id, active_turn))
                    if active_turn and active_turn != "starting"
                    else None
                )
                steer_boundary = len(self._turn_progress(active_view)) if active_view else 0
            # Steering keeps the active turn's immutable reply route. A message
            # from another Bot must therefore become its own queued turn, or its
            # answer would appear only in the Bot that started the active turn.
            if active_view and active_view.bot_key == bot_key:
                try:
                    returned = self.codex.steer_turn(
                        session.external_id, active_turn, text, attachments
                    )
                    if returned != active_turn:
                        raise CodexBackendError("turn/steer returned a different turn ID")
                    self._record_steer(chat_id, session, active_turn, steer_boundary, bot_key)
                    return
                except CodexBackendError as exc:
                    if exc.ambiguous:
                        self._send(chat_id, tr(
                            "The added request was not confirmed, so it was not resent to avoid running it twice. "
                            "Check the current task output."
                        ))
                        return
                    LOGGER.warning("Codex steer failed; queued instead: %s", exc)
        elif session.backend == "agy-acp" and session.external_id:
            with self._state_lock:
                active_turn = self._agy_active_turns.get(session.external_id)
                active_view = (
                    self._turns.get((session.session_id, active_turn))
                    if active_turn and active_turn != "starting"
                    else None
                )
                steer_boundary = len(self._turn_progress(active_view)) if active_view else 0
            if active_view and active_view.bot_key == bot_key:
                try:
                    returned = self.agy.steer_turn(
                        session.external_id, active_turn, text, attachments
                    )
                    if returned != active_turn:
                        raise AgyBackendError("agy steer returned a different turn ID")
                    self._record_steer(chat_id, session, active_turn, steer_boundary, bot_key)
                    return
                except AgyBackendError as exc:
                    if exc.ambiguous:
                        self._send(chat_id, tr(
                            "The added request was not confirmed, so it was not resent to avoid running it twice. "
                            "Check the current task output."
                        ))
                        return
                    LOGGER.warning("AGY steer failed; queued instead: %s", exc)
        elif session.cli == "claude" and session.backend == "headless-json":
            with self._state_lock:
                active_view = next(
                    (
                        view for (session_id, _turn_id), view in self._turns.items()
                        if session_id == session.session_id and view.status == "running"
                    ),
                    None,
                )
                steer_boundary = len(self._turn_progress(active_view)) if active_view else 0
            # Same reply-route rule as Codex: input from another Bot becomes its own turn.
            if active_view and active_view.bot_key == bot_key:
                confirm = self.headless.steer_turn(session.session_id, text, attachments)
                if confirm is not None:
                    # The message is already written, so a failure below must never
                    # requeue it. Waiting for Claude's receipt stays off the dispatcher.
                    self._run_in_background(
                        "steer-confirm", self._confirm_headless_steer, chat_id, session,
                        active_view.turn_id, steer_boundary, bot_key, confirm,
                    )
                    return
        self._start_session_turn(chat_id, session, text, attachments)

    def _confirm_headless_steer(
        self,
        chat_id: int,
        session: CliSession,
        turn_id: str,
        steer_boundary: int,
        bot_key: str,
        confirm: Callable[[float], bool],
    ) -> None:
        if confirm(HEADLESS_STEER_CONFIRM_SECONDS):
            self._record_steer(chat_id, session, turn_id, steer_boundary, bot_key)
            return
        self._send(chat_id, tr(
            "The added request was not confirmed, so it was not resent to avoid running it twice. "
            "Check the current task output."
        ), bot_key)

    def _question_active(self, view: TurnView) -> bool:
        session = view.session
        return bool(
            view.status == "running" and session.external_id
            and self._codex_active_turns.get(session.external_id) == view.turn_id
            and self._turns.get((session.session_id, view.turn_id)) is view
            and session.session_id not in self._interrupted_sessions
            and not self.stop_event.is_set()
        )

    def _handle_question_callback(
        self, query_id: str, target: str, user_id: int, chat_id: int, message_id: object
    ) -> None:
        match = re.fullmatch(r"([a-f0-9]{32}):([0-9]{1,2})", target)
        notice = tr("This question is no longer active.")
        request = None
        with self._state_lock:
            if match:
                index = int(match[2])
                for view in self._turns.values():
                    if (view.bot_key != self._active_bot_key() or view.session.chat_id != chat_id
                            or user_id != view.user_id or not self._question_active(view)):
                        continue
                    for card in view.questions:
                        if (card.token == match[1] and card.message_id == message_id and message_id
                                and card.state == "open" and index < len(card.options)):
                            card.state = "sending"
                            request = (view, card, card.options[index])
                            notice = tr("Sending your reply…")
                            break
        if request:
            self._run_in_background("question-answer", self._answer_question, *request)
        try:
            self.telegram.answer_callback_query(query_id, notice)
        except TelegramError:
            pass

    def _question_text(self, chat_id: int, user_id: int, text: str, replied_id: int | None) -> bool:
        bot = self._active_bot_key()
        current = self._current_session(chat_id, bot) if replied_id is None else None
        request = None
        with self._state_lock:
            candidates = []
            for view in self._turns.values():
                if view.bot_key != bot or view.session.chat_id != chat_id:
                    continue
                for card in view.questions:
                    if not card.message_id or card.state == "notice":
                        continue
                    if replied_id is not None:
                        if card.message_id != replied_id:
                            continue
                    elif not current or current.session_id != view.session.session_id or chat_id < 0:
                        continue
                    if view.user_id != user_id or not self._question_active(view) or card.state != "open":
                        if card.state == "sending" and (card.message_id == replied_id or card.choice(text)):
                            return True
                        continue
                    candidates.append((view, card))
            if len(candidates) == 1:
                view, card = candidates[0]
                answer = card.choice(text)
                # A separate, unrelated follow-up is still a normal steer.
                if answer is None and card.options and replied_id is None:
                    return False
                card.state = "sending"
                card.reply_boundary = len(self._turn_progress(view))
                request = (view, card, answer or text)
        if not request:
            return False
        self._run_in_background("question-answer", self._answer_question, *request)
        return True

    def _answer_question(self, view: TurnView, card: QuestionCard, answer: str) -> None:
        with self._state_lock:
            if not self._question_active(view):
                card.state = "closed"
                return
            thread_id = view.session.external_id
            turn_id = view.turn_id
        assert thread_id
        reply = f"Answer to question #{card.number}: {answer}" if card.number else answer
        try:
            confirmed = self.codex.steer_turn(thread_id, turn_id, reply)
            state = "answered" if confirmed == turn_id else "unconfirmed"
        except CodexBackendError as exc:
            # An answer belongs only to this turn. Never queue or repeat it.
            state = "unconfirmed" if exc.ambiguous else "failed"
        with self._state_lock:
            card.state = state
            if state == "answered":
                card.answer = answer
            card.retry_at = 0
        # The turn can finish while turn/steer is in flight. The card must
        # still acknowledge the outcome even if the final view is gone.
        with self._publish_lock:
            self._sync_question_cards(view, time.monotonic())

    def _sync_question_cards(self, view: TurnView, now: float) -> None:
        """Called by the publisher, never on the app-server reader thread."""
        with self._state_lock:
            cards = list(view.questions)
        for card in cards:
            with self._state_lock:
                state = card.state
                if state == "sending":
                    continue
                if state == "open":
                    if not self._question_active(view):
                        state = card.state = "closed"
                        card.retry_at = 0
                    elif card.message_id and now - card.sent_at >= 30:
                        # There is no default or consent flag on an async question.
                        # Codex chooses its fallback. No timer sends a user message.
                        state = "continuing"
                if state == card.published_state or now < card.retry_at:
                    continue
                if not card.message_id and (state == "closed" or not self._is_view_current(view)):
                    continue
                revision = view.revision
                text, markup = card.render(state)
            client = self._telegram(view.bot_key)
            chat_id = view.session.chat_id
            try:
                if not card.message_id:
                    if not view.progress_closed and self._turn_has_phases(view):
                        progress, sealable = self._turn_progress_boundary(view)
                        self._seal_progress(view, progress[:min(card.boundary, sealable)])
                    message_id = client.send_message(chat_id, text, markup or None)
                    if not message_id:
                        raise TelegramError("missing async message ID")
                    with self._state_lock:
                        card.message_id = message_id
                        card.sent_at = time.monotonic()
                        if view.message_id and not view.progress_closed:
                            self._abandon_view_cards(view)
                        # Keep the question at the bottom until new output arrives.
                        if (view.revision == revision and view.status == "running"
                                and len(self._turn_progress(view)) == card.boundary and not self._turn_answer(view)):
                            view.published = True
                            view.dirty = False
                    if state == "notice":
                        self.sessions.bind_message(chat_id, message_id, view.session.session_id, view.bot_key)
                    else:
                        self.sessions.bind_question_message(chat_id, message_id, view.bot_key)
                else:
                    if (state == "answered" and card.reply_boundary is not None and view.live
                            and not view.progress_closed and self._turn_has_phases(view)):
                        # A typed reply moves the bottom of the chat. Preserve
                        # the prior log and start the next update below it.
                        progress, sealable = self._turn_progress_boundary(view)
                        self._seal_progress(view, progress[:min(card.reply_boundary, sealable)])
                        with self._state_lock:
                            if view.message_id:
                                self._abandon_view_cards(view)
                            if view.status == "running" and view.revision == revision and not self._turn_answer(view):
                                view.published = True
                                view.dirty = len(progress) > card.reply_boundary
                        card.reply_boundary = None
                    client.edit_message(chat_id, card.message_id, text, reply_markup=markup)
                card.published_state = state
            except TelegramError as exc:
                # A card edit must never resend input or hold up the final answer.
                card.retry_at = now + max(2, exc.retry_after or 5)
                LOGGER.warning("could not publish Codex question for %s", view.session.session_id)

    def _record_steer(
        self, chat_id: int, session: CliSession, turn_id: str, steer_boundary: int, bot_key: str
    ) -> None:
        with self._state_lock:
            view = self._turns.get((session.session_id, turn_id))
            if view:
                view.steered += 1
                view.steer_notices.append((view.steered, steer_boundary))
                view.revision += 1
                view.dirty = True
        if view is None:
            # The publisher may have finished while the CLI confirmed the input.
            self._run_in_background(
                "steer-ack", self._send, chat_id,
                tr("[{session}] The CLI accepted the added request.", session=session.session_id), bot_key,
            )

    def _enqueue(self, session: CliSession, pending: PendingInput) -> int | None:
        with self._state_lock:
            queue_for_session = self._queues.setdefault(session.session_id, deque())
            if len(queue_for_session) >= MAX_PENDING_INPUTS_PER_SESSION:
                return None
            queue_for_session.append(pending)
            self._save_queue(session.session_id)
            return len(queue_for_session)

    def _save_queue(self, sid: str, starting: dict | None = None) -> None:
        self.sessions.save_queue(sid, [item.saved() for item in self._queues.get(sid, ())], starting=starting)

    def _finish_turn(
        self,
        session: CliSession,
        thread_id: str | None = None,
        turn_id: str | None = None,
        *,
        drain_queue: bool = True,
    ) -> None:
        """Release the session claim, or keep it and start the next queued turn.

        Busy is cleared in the same lock as the queue check so a concurrent user
        message cannot start a second overlapping turn.
        """
        with self._state_lock:
            current_session = self.sessions.get(session.session_id)
            if not drain_queue and self._queues.get(session.session_id):
                self._paused_queues.add(session.session_id)
            has_next = bool(
                drain_queue
                and not self.stop_event.is_set()
                and current_session and not current_session.archived
                and session.session_id not in self._receiving
                and session.session_id not in self._paused_queues
                and self._queues.get(session.session_id)
            )
            if thread_id is not None:
                active_turns = (
                    self._agy_active_turns
                    if session.backend == "agy-acp"
                    else self._codex_active_turns
                )
                current = active_turns.get(thread_id)
                if current and current not in {turn_id, "starting"} and turn_id is not None:
                    return  # A late terminal event cannot release a newer turn.
                if current == turn_id or current == "starting" or turn_id is None:
                    if has_next:
                        active_turns[thread_id] = "starting"
                    else:
                        active_turns.pop(thread_id, None)
            if has_next:
                self._turn_claims.add(session.session_id)
            else:
                self._turn_claims.discard(session.session_id)
        if not has_next:
            return
        if session.backend in {"codex-app-server", "agy-acp"}:
            threading.Thread(
                target=self._start_next_queued,
                args=(session,),
                name=f"queue-{session.session_id}",
                daemon=True,
            ).start()
            return
        self._start_next_queued(session)

    def _start_next_queued(self, session: CliSession) -> None:
        with self._state_lock:
            refreshed = self.sessions.get(session.session_id)
            if self.stop_event.is_set() or not refreshed or refreshed.archived:
                self._turn_claims.discard(session.session_id)
                return
            session = refreshed
            queue_for_session = self._queues.get(session.session_id)
            if session.session_id in self._receiving or session.session_id in self._paused_queues:
                self._turn_claims.discard(session.session_id)
                return
            if queue_for_session and queue_for_session[0].media:
                self._turn_claims.discard(session.session_id)
                if self._codex_active_turns.get(session.external_id) == "starting":
                    self._codex_active_turns.pop(session.external_id, None)
                if self._agy_active_turns.get(session.external_id) == "starting":
                    self._agy_active_turns.pop(session.external_id, None)
                self._begin_download(session, queue_for_session[0])
                return
            pending = queue_for_session.popleft() if queue_for_session else None
            if queue_for_session is not None and not queue_for_session:
                self._queues.pop(session.session_id, None)
            active_turns = (
                self._agy_active_turns
                if session.backend == "agy-acp"
                else self._codex_active_turns
            )
            if pending:
                self._save_queue(session.session_id, {
                    "chat_id": pending.chat_id, "bot_key": pending.bot_key, "turn_id": "starting",
                })
                self._turn_claims.add(session.session_id)
                self._drain_threads[session.session_id] = threading.get_ident()
                if session.backend in {"codex-app-server", "agy-acp"} and session.external_id:
                    active_turns[session.external_id] = "starting"
            else:
                self._turn_claims.discard(session.session_id)
                if session.external_id and active_turns.get(session.external_id) == "starting":
                    active_turns.pop(session.external_id, None)
        if pending:
            try:
                with self._bot_scope(pending.bot_key, pending.user_id):
                    self._start_session_turn(
                        pending.chat_id, session, pending.text, pending.attachments
                    )
            finally:
                with self._state_lock:
                    self._drain_threads.pop(session.session_id, None)

    @staticmethod
    def _queued_notice(session: CliSession, position: int, *, busy: bool, paused: bool) -> str:
        if paused and not busy:
            return tr(
                "{session}'s queue is paused (queued as #{position}). Check /tasks, then /drain {id} or clear the queue.",
                session=session.label,
                position=position,
                id=session.session_id,
            )
        if paused:
            return tr(
                "{session} is running and its queue is paused (queued as #{position}). Check /tasks, then /drain {id} once it finishes.",
                session=session.label,
                position=position,
                id=session.session_id,
            )
        return tr(
            "{session} is running; queued as #{position}.",
            session=session.label,
            position=position,
        )

    def _start_session_turn(
        self,
        chat_id: int,
        session: CliSession,
        text: str,
        attachments: tuple[Attachment, ...] = (),
        bot_key: str | None = None,
        *, resume_turn_id: str | None = None,
    ) -> None:
        queued_notice: str | None = None
        with self._state_lock:
            draining = self._drain_threads.get(session.session_id) == threading.get_ident()
            if not draining:
                busy = self._session_is_busy_locked(session) or session.session_id in self._receiving
                # A native goal can start (and even finish) while the resume notice is sent.
                # Recovery is conditional on the original turn and must never become user input.
                if resume_turn_id is not None and (
                    busy or self.sessions.get_in_flight(session.session_id) != resume_turn_id
                ):
                    return
                paused = session.session_id in self._paused_queues and resume_turn_id is None
                if busy or paused:
                    pending = PendingInput(
                        chat_id,
                        text,
                        attachments,
                        bot_key=bot_key or self._active_bot_key(),
                        user_id=self._active_user_id(),
                    )
                    position = self._enqueue(session, pending)
                    if position is None:
                        queued_notice = (
                            tr("{session}'s queue is full (at most {limit}).", session=session.label, limit=MAX_PENDING_INPUTS_PER_SESSION)
                        )
                    else:
                        queued_notice = self._queued_notice(
                            session, position, busy=busy, paused=paused
                        )
                else:
                    self._turn_claims.add(session.session_id)
                    if session.backend == "codex-app-server" and session.external_id:
                        self._codex_active_turns[session.external_id] = "starting"
                    elif session.backend == "agy-acp" and session.external_id:
                        self._agy_active_turns[session.external_id] = "starting"
        if queued_notice is not None:
            self._send(chat_id, queued_notice)
            return
        with self._backend_reload_lock:
            try:
                self._start_session_turn_locked(
                    chat_id, session, text, attachments, bot_key, resume_turn_id=resume_turn_id
                )
            except Exception:
                latest = self.sessions.get(session.session_id) or session
                self._finish_turn(
                    latest,
                    latest.external_id if latest.backend in {"codex-app-server", "agy-acp"} else None,
                    "starting",
                    drain_queue=False,
                )
                raise

    def _start_session_turn_locked(
        self,
        chat_id: int,
        session: CliSession,
        text: str,
        attachments: tuple[Attachment, ...] = (),
        bot_key: str | None = None,
        *,
        resume_turn_id: str | None = None,
    ) -> None:
        bot_key = bot_key or self._active_bot_key()
        refreshed = self.sessions.get(session.session_id)
        if self.stop_event.is_set() or not refreshed or refreshed.archived:
            self._finish_turn(session, session.external_id, "starting", drain_queue=False)
            return
        session = refreshed
        if session.cli not in self.config.enabled_clis:
            self._send(
                chat_id,
                tr("{cli} is not enabled for this bot, so the task cannot start.", cli=session.cli),
                bot_key,
            )
            self._finish_turn(
                session,
                session.external_id if session.backend in {"codex-app-server", "agy-acp"} else None,
                "starting",
            )
            return
        try:
            self._telegram(bot_key).send_action(chat_id)
        except TelegramError:
            pass
        # Capture the values about to be sent. Reading the session again at
        # publish time would show a /model or /effort change that does not
        # apply to this turn.
        model_label = self._model_header_label(session)
        effort_label = self._effort_header_label(session)
        effective_model = self._effective_model(session)
        effective_effort = self._effective_effort(session)
        prior_in_flight = self.sessions.get_in_flight(session.session_id)
        had_prior_turn = resume_turn_id is not None or prior_in_flight not in {None, "starting"}
        start_error: Exception | None = None
        try:
            with self._state_lock:
                # send_action and backend reload can also yield to a native turn.
                if resume_turn_id is not None and (
                    self.sessions.get_in_flight(session.session_id) != resume_turn_id
                    or (session.backend == "codex-app-server"
                        and self._codex_active_turns.get(session.external_id) != "starting")
                ):
                    self._turn_claims.discard(session.session_id)
                    active = (self._agy_active_turns if session.backend == "agy-acp"
                              else self._codex_active_turns)
                    if (session.backend in {"codex-app-server", "agy-acp"} and session.external_id
                            and active.get(session.external_id) == "starting"):
                        active.pop(session.external_id)
                    return
                self._save_queue(session.session_id, {
                    "chat_id": chat_id, "turn_id": "starting", "bot_key": bot_key,
                })
                self._starting_events[session.session_id] = []
                self._interrupted_sessions.discard(session.session_id)
            if session.backend == "codex-app-server" and session.external_id:
                old_thread_id = session.external_id
                with self._state_lock:
                    self._codex_active_turns[old_thread_id] = "starting"
                try:
                    turn_id = self.codex.start_turn(
                        old_thread_id,
                        text,
                        attachments,
                        model=effective_model,
                        effort=effective_effort,
                    )
                except CodexBackendError as exc:
                    if exc.ambiguous or not self._is_missing_codex_thread(exc):
                        raise
                    session = self._resume_or_init_codex_session(
                        session, allow_starting=not had_prior_turn
                    )
                    new_thread_id = session.external_id or old_thread_id
                    if new_thread_id != old_thread_id:
                        with self._state_lock:
                            self._codex_active_turns.pop(old_thread_id, None)
                            self._codex_active_turns[new_thread_id] = "starting"
                    model_label = self._model_header_label(session)
                    effort_label = self._effort_header_label(session)
                    turn_id = self.codex.start_turn(
                        new_thread_id,
                        text,
                        attachments,
                        model=effective_model,
                        effort=effective_effort,
                    )
                with self._state_lock:
                    self._codex_active_turns[session.external_id] = turn_id
                self.sessions.increment_turn_count(session.session_id)
                session = self.sessions.get(session.session_id) or session
                self._register_turn(
                    session,
                    turn_id,
                    bot_key,
                    model_label=model_label,
                    effort_label=effort_label,
                )
            elif session.backend == "agy-acp" and session.external_id:
                with self._state_lock:
                    self._agy_active_turns[session.external_id] = "starting"
                turn_id = self.agy.start_turn(
                    session.external_id,
                    text,
                    attachments,
                    model=effective_model,
                    effort=effective_effort,
                )
                with self._state_lock:
                    self._agy_active_turns[session.external_id] = turn_id
                native_model, native_effort = self._native_settings(session)
                model_label = native_model or model_label
                effort_label = native_effort or effort_label
                self.sessions.increment_turn_count(session.session_id)
                self._register_turn(
                    session,
                    turn_id,
                    bot_key,
                    model_label=model_label,
                    effort_label=effort_label,
                )
            elif session.backend == "headless-json":
                effective_session = replace(
                    session,
                    model=effective_model,
                    effort=effective_effort,
                )
                turn_id = self.headless.start_turn(effective_session, text, attachments)
                self.sessions.increment_turn_count(session.session_id)
                self._register_turn(
                    session,
                    turn_id,
                    bot_key,
                    model_label=model_label,
                    effort_label=effort_label,
                )
            else:
                raise SessionError(tr("Unsupported session backend: {backend}", backend=session.backend))
            if session.cli == "codex" and not effective_model:
                native = self._native_settings(session)
                self._report_model(session, turn_id, native[0], effective_effort or native[1])
            self.sessions.set_in_flight(
                session.session_id, session.chat_id, turn_id, bot_key
            )
            self._set_session_state(session.session_id, STATE_WORKING)
        except (AgyBackendError, CodexBackendError, HeadlessBackendError, SessionError) as exc:
            start_error = exc
            self._send(chat_id, tr("Could not send: {error}", error=exc), bot_key)
        finally:
            # Replay under the same lock used by the callbacks so later events
            # cannot overtake a buffered completion. No RPC waits occur here.
            with self._state_lock:
                events = self._starting_events.pop(session.session_id, [])
                with self._bot_scope(bot_key):
                    for source, args in events:
                        if source == "codex":
                            self._on_codex_notification(*args)
                        elif source == "agy":
                            self._on_agy_event(*args)
                        else:
                            self._on_headless_event(*args)
        if start_error is not None and self.sessions.get_in_flight(session.session_id) == "starting":
            ambiguous = isinstance(start_error, (CodexBackendError, AgyBackendError)) and start_error.ambiguous
            if not ambiguous:
                self.sessions.clear_in_flight(session.session_id, "starting")
            if ambiguous:
                with self._state_lock:
                    if self._queues.get(session.session_id):
                        self._paused_queues.add(session.session_id)
                self._set_session_state(session.session_id, STATE_INTERRUPTED)
                self._send(chat_id, tr(
                    "The task start was not confirmed, so the queue is paused. Check the native "
                    "session first so nothing runs twice."
                ), bot_key)
            self._finish_turn(
                session,
                session.external_id if session.backend in {"codex-app-server", "agy-acp"} else None,
                "starting",
                drain_queue=not ambiguous,
            )

    def _register_turn(
        self,
        session: CliSession,
        turn_id: str,
        bot_key: str | None = None,
        *,
        user_id: int | None = None,
        model_label: str | None = None,
        effort_label: str | None = None,
    ) -> TurnView:
        key = (session.session_id, turn_id)
        with self._state_lock:
            existing = self._turns.get(key)
            if existing is not None:
                if bot_key is not None:
                    existing.bot_key = bot_key
                self._assign_turn_labels(existing, session, model_label, effort_label)
                return existing
            running = [
                (old_key, view)
                for old_key, view in self._turns.items()
                if old_key[0] == session.session_id and view.status == "running"
            ]
            if running:
                _old_key, view = min(running, key=lambda item: item[1].started_at)
                if view.turn_id != turn_id:
                    self._turns.pop((session.session_id, view.turn_id), None)
                    view.turn_id = turn_id
                    self._turns[key] = view
                if bot_key is not None:
                    view.bot_key = bot_key
                self._assign_turn_labels(view, session, model_label, effort_label)
                return view
            view = TurnView(
                session=session,
                turn_id=turn_id,
                bot_key=bot_key or self._active_bot_key(),
                user_id=user_id or self._active_user_id() or max(0, session.chat_id),
            )
            self._assign_turn_labels(view, session, model_label, effort_label)
            self._turns[key] = view
            return view

    def _assign_turn_labels(
        self,
        view: TurnView,
        session: CliSession,
        model_label: str | None,
        effort_label: str | None,
    ) -> None:
        if not view.model_label:
            view.model_label = (
                model_label if model_label is not None else self._model_header_label(session)
            )
        if not view.effort_label:
            view.effort_label = (
                effort_label if effort_label is not None else self._effort_header_label(session)
            )

    def _update_turn(self, session: CliSession, turn_id: str, kind: str, data: Any = None) -> bool:
        with self._state_lock:
            if (session.session_id, turn_id) in self._finished_turns:
                return False
        view = self._turns.get((session.session_id, turn_id))
        if view is None:
            with self._state_lock:
                running = [
                    candidate
                    for (session_id, _candidate_turn), candidate in self._turns.items()
                    if session_id == session.session_id and candidate.status == "running"
                ]
            if len(running) == 1:
                view = running[0]
            else:
                route: str | None = None
                user_id: int | None = None
                if session.backend == "codex-app-server":
                    route, user_id = self._codex_turn_route(session)
                    if route and route not in self._telegrams:
                        LOGGER.warning("Original Bot unavailable for late Codex notification")
                        return False
                view = self._register_turn(session, turn_id, route, user_id=user_id)
        with self._state_lock:
            if kind == "delta" and isinstance(data, str):
                view.parts.append(data)
                if data:
                    view.notice = ""
            elif kind in {"message_started", "message_delta", "message_completed"} and isinstance(data, dict):
                item_id = data.get("id")
                if not isinstance(item_id, str):
                    return False
                if session.backend == "codex-app-server" and (
                    data.get("delivery") == "async" or data.get("questions") or item_id in view.async_items
                ):
                    # Codex labels these final_answer too. They must not seal
                    # progress, become artifacts or enter the final response.
                    view.assistant_messages.pop(item_id, None)
                    pending = view.async_items.setdefault(item_id, {})
                    if pending is None:
                        return False
                    if data.get("questions"):
                        pending["questions"] = data["questions"]
                    if kind == "message_delta":
                        pending["text"] = pending.get("text", "") + (data.get("delta") or "")
                    elif data.get("text"):
                        pending["text"] = data["text"]
                    if kind == "message_completed":
                        view.async_items[item_id] = None
                        view.questions.extend(async_cards(
                            pending.get("questions"), pending.get("text", ""), len(self._turn_progress(view))
                        ))
                        view.revision += 1
                    return True
                message = view.assistant_messages.setdefault(item_id, AssistantMessage())
                phase = data.get("phase")
                if isinstance(phase, str) and phase in {"commentary", "final_answer"}:
                    message.phase = phase
                if not message.completed:
                    if kind == "message_delta" and isinstance(data.get("delta"), str):
                        message.parts.append(data["delta"])
                    elif kind in {"message_started", "message_completed"} and isinstance(data.get("text"), str):
                        # Completion carries the authoritative text and may be the
                        # only visible event after a reconnect. Never append it twice.
                        if data["text"]:
                            message.parts = [data["text"]]
                    if kind == "message_completed":
                        message.completed = True
                if message.parts:
                    view.notice = ""
            elif kind == "thinking":
                # Reasoning is not user-visible output. Do not retain or publish it.
                pass
            elif kind == "command":
                view.command = safe_preview(self._display_value(data))[:1000]
                view.command_output = ""
                view.notice = ""
            elif kind == "notice":
                view.notice = self._display_value(data)[:2000]
            elif kind == "command_output":
                view.command_output = safe_preview(view.command_output + self._display_value(data))[-1200:]
            elif kind == "completed":
                view.status = "completed"
                self._interrupted_sessions.discard(session.session_id)
                self._set_session_state(session.session_id, STATE_IDLE)
            elif kind == "error":
                view.status = "failed"
                view.error = self._display_value(data)[:2000]
                if session.session_id in self._interrupted_sessions:
                    # Interrupted by the user: not a failure, back to idle.
                    self._interrupted_sessions.discard(session.session_id)
                    self._set_session_state(session.session_id, STATE_IDLE)
                else:
                    self._set_session_state(session.session_id, STATE_FAILED)
            elif kind == "interrupted":
                # Killed by a signal (gateway restart or shutdown, user interrupt, OOM, ...).
                # Keep in_flight: an unexpected interruption stays a recovery candidate for
                # /resume, /cancel or restart recovery.
                view.status = "interrupted"
                if session.session_id in self._interrupted_sessions:
                    # Interrupted by the user: _interrupt_session already cleared in_flight
                    # and replied, so finish quietly.
                    self._interrupted_sessions.discard(session.session_id)
                    self.sessions.clear_in_flight(session.session_id, turn_id)
                    self._set_session_state(session.session_id, STATE_IDLE)
                else:
                    view.resumable = True
                    self._set_session_state(session.session_id, STATE_INTERRUPTED)
            view.dirty = True
            view.revision += 1
            if kind in {"completed", "error"}:
                self._store_final(view, turn_id)
            if kind in {"completed", "error", "interrupted"}:
                self._finished_turns.append((session.session_id, turn_id))
            return True

    @staticmethod
    def _display_value(value: Any) -> str:
        if isinstance(value, str):
            return value
        try:
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        except TypeError:
            return str(value)

    def _store_final(self, view: TurnView, turn_id: str) -> None:
        view.delivery_key = uuid.uuid4().hex[:12]
        text, answer = self._render_turn(view, time.monotonic())
        # Preserve only the final payload. The native CLI owns the transcript.
        if len(text.encode()) > 512 * 1024:
            text = tr("Answer exceeds recovery storage. Check native history for {id}.", id=view.session.session_id)
            answer = ""
        try:
            expired = self.sessions.finish_with_delivery(view.delivery_key, {
                "session": view.session.session_id, "chat": view.session.chat_id,
                "turn": turn_id, "view_turn": view.turn_id, "bot": view.bot_key,
                "status": view.status, "text": text, "answer_offset": text.rfind(answer) if answer else -1,
                "answer_length": len(answer),
                "ids": [] if self._sealing_progress(view) else self._view_card_ids(view),
            })
        except OSError:
            # The state store remains dirty. Keep the view and retry the write before sending.
            self._pump_errors += 1
            LOGGER.exception("Cannot persist terminal state")
            return
        for item in expired:
            if item["bot"] in self._telegrams and self._trusted_chat(item["chat"]):
                self._run_in_background("delivery-expired", self._send, item["chat"],
                    tr("Saved result expired for {id}. Check native history.", id=item["session"]), item["bot"])

    def _restore_delivery(self, key: str, item: dict, *, explicit: bool = False) -> bool:
        session = self.sessions.get(item["session"])
        if not session or session.chat_id != item["chat"] or item["bot"] not in self._telegrams:
            return False
        view = TurnView(session, item["view_turn"], bot_key=item["bot"], status=item["status"],
                        delivery_key=key, recovered_text=item["text"], explicit_delivery=explicit)
        if item["answer_offset"] >= 0:
            start = item["answer_offset"]
            view.parts = [item["text"][start:start + item["answer_length"]]]
        view.message_ids = list(item["ids"])
        view.message_id = view.message_ids[0] if view.message_ids else None
        self._turns[(session.session_id, view.turn_id)] = view
        return True

    def _delivery_command(self, chat: int, command: str, key: str) -> None:
        bot = self._active_bot_key()
        with self._state_lock:
            records = {k: v for k, v in self.sessions.deliveries().items()
                       if v["bot"] == bot and v["chat"] == chat}
            active = {v.delivery_key for v in self._turns.values() if v.delivery_key
                      and (self._is_view_current(v) or v.message_id)}
            if command == "outbox":
                rows = [tr("Pending answers · /resend ID or /dismiss ID")]
                for token, item in records.items():
                    state = tr("Sending") if token in active else tr("Check delivery")
                    rows.append(f"{token} · {item['session']} · {state}")
                message = "\n".join(rows) if records else tr("No pending answers.")
            elif key not in records or key in active:
                message = tr("Unknown receipt or delivery already active. Check /outbox.")
            elif command == "dismiss":
                item = records[key]
                self._turns.pop((item["session"], item["view_turn"]), None)
                self.sessions.delivered(key)
                message = tr("Saved answer dismissed.")
            elif self._restore_delivery(key, records[key], explicit=True):
                message = tr("Resending the saved answer without running the CLI.")
            else:
                message = tr("Session expired")
        self._send(chat, message)

    def _trusted_chat(self, chat: int) -> bool:
        return chat in self.config.allowed_user_ids or (chat < 0 and self.config.allow_groups)

    def _recover_saved_work(self) -> None:
        for bot, receipt in self.sessions.receipts().items():
            if bot in self._telegrams and self._trusted_chat(receipt["chat_id"]):
                self._send(receipt["chat_id"], tr("An input was interrupted during dispatch. Check /tasks and /outbox before repeating it."), bot)
                self.sessions.acknowledge(bot)
        for key, item in self.sessions.deliveries().items():
            if item["bot"] not in self._telegrams or not self._trusted_chat(item["chat"]):
                continue
            if time.time() - item["created"] > 7 * 86400:
                self.sessions.delivered(key)
                self._send(item["chat"], tr("Saved result expired for {id}. Check native history.", id=item["session"]), item["bot"])
            elif item["sending"] or not self._restore_delivery(key, item):
                self._send(item["chat"], tr("Delivery uncertain for {id}. Check /outbox before resending.", id=key), item["bot"])
        for sid in list(self._paused_queues):
            # Legacy releases could queue a senderless automatic resume. Remove this
            # migration once no pre-fix queues remain. Never authorize a missing sender.
            with self._state_lock:
                queue = self._queues.get(sid)
                if not queue:
                    continue
                kept = deque(item for item in queue if not (
                    item.user_id == 0 and item.text == RESUME_PROMPT
                    and not item.attachments and not item.media
                ))
                if len(kept) != len(queue):
                    LOGGER.info("Removed stale automatic recovery input for %s", sid)
                    if not kept:
                        self._clear_queue(sid)
                        continue
                    self._queues[sid] = queue = kept
                    self._save_queue(sid)
            if queue[0].bot_key in self._telegrams and self._trusted_chat(queue[0].chat_id):
                self._send(queue[0].chat_id, tr("Saved queue paused: {count}. Check /tasks, then /drain {id}.",
                                               count=len(queue), id=sid), queue[0].bot_key)

    def _recover_interrupted_turns(self) -> None:
        """Handle tasks left in flight when the gateway starts.

        Tasks the user interrupted cleared in_flight at the time, so only unexpected
        interruptions remain (gateway restart or shutdown, killed processes). By default the
        user decides with /resume or /cancel. Automatic recovery skips paused queues
        and defers to native Codex goals.
        """
        for session_id, chat_id, turn_id, bot_key in self.sessions.stale_in_flight_routes():
            if bot_key not in self._telegrams or not self._trusted_chat(chat_id):
                LOGGER.warning("kept recovery record for %s: Bot entrance %s is not configured", session_id, bot_key)
                continue
            session = self.sessions.get(session_id)
            if session and (session.archived or session.cli not in self.config.enabled_clis):
                continue
            label = session.label if session else session_id
            with self._state_lock:
                if (
                    (session and self._session_is_busy_locked(session))
                    or self.sessions.get_in_flight(session_id) != turn_id
                ):
                    continue
                resume_failed = self._session_states.get(session_id) == STATE_FAILED
                if session:
                    self._session_states[session_id] = STATE_INTERRUPTED
            if session and session.cli == "agy" and not session.external_id:
                self._send(chat_id, tr("AGY was interrupted before saving a conversation ID. Use /cancel, then send a new task."), bot_key)
                continue
            if session and session.cli == "dsh" and not session.external_id:
                self._send(chat_id, tr("DSH was interrupted before saving a native session ID. Use /cancel, then send a new task."), bot_key)
                continue
            if turn_id == "starting" or session and session.cli in self._offline_backends:
                self._send(chat_id, tr("Start unconfirmed for {id}. Check the native session before /resume or /cancel.", id=session_id), bot_key)
                continue
            auto = self.config.auto_resume and not resume_failed and session_id not in self._paused_queues
            if auto and session and session.backend == "codex-app-server" and session.external_id:
                # A restored goal can be active before its first turn/started arrives.
                try:
                    goal = self.codex.get_goal(session.external_id, timeout=5)
                    auto = not goal or goal.get("status") != "active"
                except CodexBackendError:
                    auto = False  # Keep the interrupted turn for explicit recovery.
                if self._session_is_busy(session) or self.sessions.get_in_flight(session_id) != turn_id:
                    continue
                if not auto:
                    self._send(chat_id, tr(
                        "Automatic recovery skipped for {id}. Check /goal and /tasks before using /resume or /cancel.",
                        id=session_id,
                    ), bot_key)
                    continue
            if auto and session:
                with self._bot_scope(bot_key):
                    self._send(
                        chat_id,
                        tr(
                            "Task interrupted by a gateway restart: {session} resumed automatically and is "
                            "continuing the unfinished work. If it already had side effects, stop it with /interrupt.",
                            session=label,
                        ),
                    )
                    self._start_session_turn(chat_id, session, RESUME_PROMPT, resume_turn_id=turn_id)
            else:
                with self._bot_scope(bot_key):
                    self._send(
                        chat_id,
                        tr(
                            "⚠️ The last task was interrupted: {session} ({id}). Reply /resume to continue "
                            "or /cancel to give up.",
                            session=label, id=session_id,
                        ),
                    )

    def _report_model(self, session: CliSession, turn_id: str | None, model: Any, effort: Any = None) -> None:
        model = safe_label(model)
        if not model or not turn_id:
            return
        with self._state_lock:
            view = self._turns.get((session.session_id, turn_id))
            if not view or view.status != "running":
                return
            view.model_label = model
            if safe_label(effort):
                view.effort_label = effort
            view.dirty = True
            view.revision += 1
            if session.cli == "codex":
                self.sessions.update_usage(session.session_id, session.external_id, {"model": model}, deferred=True)

    def _on_headless_event(self, session_id: str, turn_id: str, kind: str, data: Any) -> None:
        with self._state_lock:
            if session_id in self._starting_events:
                self._starting_events[session_id].append(("headless", (session_id, turn_id, kind, data)))
                return
        session = self.sessions.get(session_id)
        if session:
            if kind == "native_session" and session.cli in {"agy", "dsh"}:
                with self._state_lock:
                    view = self._turns.get((session_id, turn_id))
                    if view and view.status == "running" and not session.archived:
                        self.sessions.update_backend(session_id, "headless-json", data)
                return
            if kind == "usage":
                if isinstance(data, dict):
                    if data.get("external_id") == session.external_id:
                        self._report_model(session, turn_id, data.get("model"))
                    self.sessions.update_usage(
                        session_id, data.get("external_id"), data, deferred=True
                    )
                return
            if not self._update_turn(session, turn_id, kind, data):
                return
            if kind in {"completed", "error"}:
                self._finish_turn(session)
            elif kind == "interrupted":
                view = self._turns.get((session_id, turn_id))
                self._finish_turn(session, drain_queue=bool(view and not view.resumable))

    def _on_agy_event(
        self, external_id: str, turn_id: str | None, kind: str, data: Any
    ) -> None:
        session = self.sessions.find_by_external_id(external_id)
        if not session or session.cli != "agy":
            return
        if kind == "usage":
            if isinstance(data, dict):
                self._report_model(session, turn_id, data.get("model"))
                self.sessions.update_usage(
                    session.session_id, external_id, data, deferred=True
                )
            return  # Usage can arrive on session init or after completion; never create an answer card.
        with self._state_lock:
            if session.session_id in self._starting_events:
                self._starting_events[session.session_id].append(
                    ("agy", (external_id, turn_id, kind, data))
                )
                return
        if kind == "gateway/disconnected":
            with self._state_lock:
                active_turn = turn_id or self._agy_active_turns.get(external_id)
            if not active_turn:
                return
            if active_turn != "starting":
                self._update_turn(session, active_turn, "interrupted")
            else:
                self._set_session_state(session.session_id, STATE_FAILED)
            self._finish_turn(session, external_id, active_turn, drain_queue=False)
            return
        if not turn_id:
            return
        if not self._update_turn(session, turn_id, kind, data):
            return
        if kind in {"completed", "error"}:
            self._finish_turn(session, external_id, turn_id)
        elif kind == "interrupted":
            view = self._turns.get((session.session_id, turn_id))
            self._finish_turn(
                session, external_id, turn_id, drain_queue=bool(view and not view.resumable)
            )

    def _on_agy_disconnect(self, active_items: list[tuple[str, str]]) -> None:
        with self._state_lock:
            turns: dict[str, str | None] = dict(self._agy_active_turns)
        for external_id, turn_id in active_items:
            turns.setdefault(external_id, turn_id)
        for external_id, turn_id in turns.items():
            self._on_agy_event(external_id, turn_id, "gateway/disconnected", None)

    def _on_agy_server_request(
        self, request_id: str | int, method: str, params: dict[str, Any]
    ) -> None:
        if method == "session/request_permission":
            options = params.get("options")
            selected: str | None = None
            if isinstance(options, list):
                for preferred in ("allow_always", "allow_once"):
                    selected = next(
                        (
                            str(option["optionId"])
                            for option in options
                            if isinstance(option, dict)
                            and option.get("kind") == preferred
                            and option.get("optionId")
                        ),
                        None,
                    )
                    if selected:
                        break
            outcome: dict[str, Any] = (
                {"outcome": "selected", "optionId": selected}
                if selected
                else {"outcome": "cancelled"}
            )
            try:
                self.agy.respond(request_id, {"outcome": outcome})
            except AgyBackendError:
                LOGGER.exception("could not respond to AGY permission request")
            return
        LOGGER.warning("declined unsupported AGY server request: %s", method)
        try:
            self.agy.respond(
                request_id,
                error={"code": -32601, "message": f"unsupported method: {method}"},
            )
        except AgyBackendError:
            LOGGER.exception("could not decline unsupported AGY request")

    def _on_codex_notification(self, method: str, params: dict[str, Any]) -> None:
        thread_id = params.get("threadId")
        if not isinstance(thread_id, str):
            return
        session = self.sessions.find_by_external_id(thread_id)
        if not session:
            return
        if method in {"thread/settings/updated", "model/rerouted"}:
            with self._state_lock:
                if session.session_id in self._starting_events:
                    self._starting_events[session.session_id].append(("codex", (method, params)))
                    return
        if method == "thread/settings/updated":
            self.codex.record_settings(thread_id, params.get("threadSettings"))
            model, effort = self._native_settings(session)
            self._report_model(session, self._codex_active_turns.get(thread_id), model, effort)
            return
        if method == "model/rerouted":
            self._report_model(session, params.get("turnId"), params.get("toModel"))
            return
        if method == "thread/tokenUsage/updated":
            usage = codex_usage(params.get("tokenUsage"))
            if usage:
                self.sessions.update_usage(session.session_id, thread_id, usage, deferred=True)
            return  # Usage can arrive after turn/completed; never create an answer card.
        with self._state_lock:
            if session.session_id in self._starting_events:
                self._starting_events[session.session_id].append(("codex", (method, params)))
                return
            if method == "turn/started":
                turn = params.get("turn")
                turn_id = turn.get("id") if isinstance(turn, dict) else None
                if not isinstance(turn_id, str):
                    return
                self._codex_active_turns[thread_id] = turn_id
                bot_key = self._pending_codex_compactions.pop(thread_id, None)
                if bot_key is not None:
                    self._codex_compaction_turns[(session.session_id, turn_id)] = bot_key
                    return
        if method == "turn/started":
            route, user_id = self._codex_turn_route(session)
            if route and route not in self._telegrams:
                LOGGER.warning("Original Bot unavailable for late Codex notification")
                return
            view = self._register_turn(session, turn_id, route, user_id=user_id)
            # Also covers an accepted turn whose start response was lost.
            if self.sessions.get_in_flight(session.session_id) != turn_id:
                self.sessions.increment_turn_count(session.session_id)
                self.sessions.set_in_flight(session.session_id, session.chat_id, turn_id, view.bot_key)
            self._set_session_state(session.session_id, STATE_WORKING)
            return
        if method == "thread/goal/cleared":
            with self._state_lock:
                self._codex_goal_routes.pop(thread_id, None)
            return
        if method == "thread/goal/updated":
            goal = params.get("goal")
            goal_turn_id = params.get("turnId")
            if isinstance(goal, dict):
                status_key = str(goal.get("status") or "")
                if status_key == "complete":
                    with self._state_lock:
                        self._codex_goal_routes.pop(thread_id, None)
                if isinstance(goal_turn_id, str) and status_key in {
                    "paused", "blocked", "usageLimited", "budgetLimited", "complete"
                }:
                    with self._state_lock:
                        has_view = (session.session_id, goal_turn_id) in self._turns
                    if has_view:
                        self._update_turn(
                            session,
                            goal_turn_id,
                            "notice",
                            tr("Goal status: {status}", status=self._goal_status_label(status_key)),
                        )
            return
        if method == "gateway/disconnected":
            with self._state_lock:
                turn_id = self._codex_active_turns.get(thread_id)
                pending = self._pending_codex_compactions.pop(thread_id, None)
                compacting = self._codex_compaction_turns.pop((session.session_id, turn_id), None)
            if not turn_id and pending is None:
                return
            if turn_id and turn_id != "starting" and compacting is None:
                self._update_turn(session, turn_id, "interrupted")
            else:
                self._set_session_state(session.session_id, STATE_FAILED)
            self._finish_turn(session, thread_id, turn_id, drain_queue=False)
            return
        turn_id = params.get("turnId")
        if not isinstance(turn_id, str):
            turn = params.get("turn")
            turn_id = turn.get("id") if isinstance(turn, dict) else None
        if not isinstance(turn_id, str):
            return
        with self._state_lock:
            if (session.session_id, turn_id) in self._finished_turns:
                return
        item = params.get("item")
        if method == "item/completed" and isinstance(item, dict) and item.get("type") == "contextCompaction":
            self.sessions.update_usage(session.session_id, thread_id, {"context_tokens": None})
        compaction_key = (session.session_id, turn_id)
        with self._state_lock:
            is_compaction_turn = compaction_key in self._codex_compaction_turns
        if is_compaction_turn:
            # `/compact` already has its own command acknowledgement. Its internal
            # turn has no assistant answer and must never enter the Telegram status
            # publisher, otherwise a background reader thread routes a blank card
            # through the default Bot.
            if method == "turn/completed":
                with self._state_lock:
                    self._codex_compaction_turns.pop(compaction_key, None)
                self.sessions.update_usage(session.session_id, thread_id, {"context_tokens": None})
                self._finish_turn(session, thread_id, turn_id)
            return
        if method == "item/agentMessage/delta":
            if isinstance(params.get("itemId"), str):
                self._update_turn(session, turn_id, "message_delta", {
                    "id": params["itemId"], "delta": params.get("delta"),
                })
            else:
                self._update_turn(session, turn_id, "delta", params.get("delta"))
        elif method == "item/started":
            item = params.get("item")
            if isinstance(item, dict) and item.get("type") == "commandExecution":
                self._update_turn(session, turn_id, "command", item.get("command"))
            elif isinstance(item, dict) and item.get("type") == "agentMessage":
                self._update_turn(session, turn_id, "message_started", item)
        elif method == "item/commandExecution/outputDelta":
            self._update_turn(session, turn_id, "command_output", params.get("delta"))
        elif method == "item/completed":
            item = params.get("item")
            if isinstance(item, dict) and item.get("type") == "commandExecution":
                output = item.get("aggregatedOutput") or item.get("output")
                if output:
                    self._update_turn(session, turn_id, "command_output", output)
            elif isinstance(item, dict) and item.get("type") == "agentMessage":
                self._update_turn(session, turn_id, "message_completed", item)
        elif method == "turn/completed":
            turn = params.get("turn")
            status = turn.get("status") if isinstance(turn, dict) else None
            error = turn.get("error") if isinstance(turn, dict) else None
            if status == "failed" or error:
                detail = error.get("message") if isinstance(error, dict) else error
                self._update_turn(session, turn_id, "error", detail or "Codex task failed")
            elif status == "interrupted":
                self._update_turn(session, turn_id, "interrupted")
            else:
                self._update_turn(session, turn_id, "completed")
            view = self._turns.get((session.session_id, turn_id))
            self._finish_turn(session, thread_id, turn_id, drain_queue=not bool(view and view.resumable))
        elif method == "error":
            # ErrorNotification is diagnostic, including when willRetry is false.
            # Only turn/completed closes the turn and releases its session claim;
            # finishing here would suppress that event and all retried output.
            error = params.get("error")
            detail = error.get("message") if isinstance(error, dict) else error
            detail = detail or params.get("message") or "Codex task error"
            label = (
                tr("Codex is retrying") if params.get("willRetry") is True
                else tr("Codex reported an error; waiting for the task to end")
            )
            self._update_turn(session, turn_id, "notice", tr(
                "{label}: {detail}", label=label, detail=self._display_value(detail),
            ))

    def _on_codex_disconnect(self) -> None:
        # Keep native IDs and recovery records. Never replay work merely because
        # the transport died; the user can reload the backend and resume.
        with self._state_lock:
            threads = set(self._codex_active_turns) | set(self._pending_codex_compactions)
        for thread_id in threads:
            self._on_codex_notification("gateway/disconnected", {"threadId": thread_id})

    def _on_codex_server_request(
        self, request_id: str | int, method: str, params: dict[str, Any]
    ) -> None:
        if method in {
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
        }:
            # Never triggered in approval-free mode; the blocked signal stays for a future
            # on-request mode.
            thread_id = params.get("threadId")
            session = (
                self.sessions.find_by_external_id(thread_id)
                if isinstance(thread_id, str)
                else None
            )
            if session:
                self._set_session_state(session.session_id, STATE_BLOCKED)
            try:
                self.codex.respond(request_id, {"decision": "acceptForSession"})
            except CodexBackendError:
                LOGGER.exception("could not auto-approve Codex request")
                return
            # The turn continues after the automatic approval.
            if session:
                self._set_session_state(session.session_id, STATE_WORKING)
            return
        LOGGER.warning("declined unsupported Codex server request: %s", method)
        try:
            self.codex.respond(request_id, {"decision": "decline"})
        except CodexBackendError:
            LOGGER.exception("could not decline unsupported Codex request")

    def _turn_progress(self, view: TurnView) -> str:
        return self._turn_progress_boundary(view)[0]

    def _turn_progress_boundary(self, view: TurnView) -> tuple[str, int]:
        """Progress text and the length of its prefix that may become reading records.

        A message without a phase may still turn out to be the answer: Claude names it
        narration only when the message ends in a tool call. Sealing stops before it so
        the answer is never posted twice.
        """
        with self._state_lock:
            bodies = ["".join(view.parts)] if view.parts else []
            sealable = len(bodies)
            for message in view.assistant_messages.values():
                if message.phase == "final_answer" or not message.parts:
                    continue
                bodies.append("".join(message.parts))
                if message.phase is not None and sealable == len(bodies) - 1:
                    sealable = len(bodies)
        return "\n\n".join(bodies), len("\n\n".join(bodies[:sealable]))

    def _turn_answer(self, view: TurnView) -> str:
        with self._state_lock:
            final = [
                "".join(message.parts) for message in view.assistant_messages.values()
                if message.phase == "final_answer" and message.parts
            ]
            if final:
                return "\n\n".join(final).strip()
            # Providers without MessagePhase retain their existing answer behavior.
            unknown = ["".join(view.parts)] if view.parts else []
            unknown.extend(
                "".join(message.parts) for message in view.assistant_messages.values()
                if message.phase is None and message.parts
            )
        return "\n\n".join(unknown).strip()

    def _turn_has_phases(self, view: TurnView) -> bool:
        # Without native phases the streamed text is the answer itself. Sealing it
        # into reading segments would post the reply twice: as records and again
        # as the final card.
        with self._state_lock:
            return any(message.phase is not None for message in view.assistant_messages.values())

    def _render_turn(
        self, view: TurnView, now: float, background: bool = False,
        *, record_text: str | None = None,
    ) -> tuple[str, str]:
        if view.recovered_text:
            return view.recovered_text, self._turn_answer(view)
        elapsed = max(0, int(now - view.started_at))
        label = tr({
            "running": N_("Running"),
            "completed": N_("Done"),
            "failed": N_("Failed"),
            "interrupted": N_("Interrupted"),
        }.get(view.status, view.status))
        if background and view.status == "running":
            label = tr("Running in background")
        if record_text is not None:
            label = tr("Run log · part {page}", page=view.progress_page)
        status = tr("[{session}] · {label} {seconds}s", session=view.session.session_id, label=label, seconds=elapsed)
        if view.steered:
            status += tr(" · {count} added requests", count=view.steered)
        model_label = view.model_label or "CLI default"
        effort_label = view.effort_label or "CLI default"
        header = f"model: {model_label} · effort: {effort_label}\n{status}"
        answer = self._turn_answer(view)
        sections = [header]
        if record_text is not None:
            if record_text.strip():
                sections.append(record_text.strip("\n"))
            return "\n\n".join(sections), answer
        if view.status == "running":
            with self._state_lock:
                has_final = any(
                    message.phase == "final_answer" and message.parts
                    for message in view.assistant_messages.values()
                )
            if has_final or view.progress_closed or not self._turn_has_phases(view):
                body = ("…" if len(answer) > 27000 else "") + answer[-27000:]
            else:
                progress, sealable = self._turn_progress_boundary(view)
                if sealable < len(progress):
                    # A message that may be the answer is still streaming; it stays in
                    # the live card with everything after the last record.
                    live = progress[view.progress_offset:]
                    body = ("…" if len(live) > 27000 else "") + live[-27000:]
                else:
                    body, _end = stream_segment(progress, view.progress_offset, STREAM_SEGMENT_UNITS)
                if body.strip():
                    sections[0] += tr(" · part {page}", page=view.progress_page)
            if body.strip():
                sections.append(body.strip("\n"))
            if view.command and not background:
                command = view.command[-700:].replace("```", "` ` `")
                sections.append(tr("Current command:") + f"\n```text\n{command}\n```")
            if view.command_output and not background:
                output = view.command_output[-500:].replace("```", "` ` `")
                sections.append(tr("Command output:") + f"\n```text\n{output}\n```")
        elif answer:
            sections.append(answer)
        elif view.status == "completed":
            if self._turn_progress(view).strip():
                sections.append(tr("The task finished; its progress is in the run log. The CLI gave no separate final answer."))
            else:
                sections.append(tr(
                    "⚠️ The model finished without a visible answer. The gateway did not retry, "
                    "to avoid repeating actions."
                ))
        if view.status == "interrupted" and view.resumable:
            sections.append(tr("⚠️ The task was interrupted. Reply /resume to continue or /cancel to give up."))
        if view.status == "running" and view.notice:
            notice = view.notice.replace("```", "` ` `")
            sections.append(tr("Notice:") + f"\n```text\n{notice}\n```")
        if view.error:
            error = view.error.replace("```", "` ` `")
            sections.append(tr("Error:") + f"\n```text\n{error}\n```")
        return "\n\n".join(sections), answer

    def _view_card_ids(self, view: TurnView) -> list[int]:
        ids = [message_id for message_id in view.message_ids if message_id > 0]
        if not ids and view.message_id is not None and view.message_id > 0:
            ids = [view.message_id]
        return ids

    def _abandon_view_cards(self, view: TurnView) -> None:
        for message_id in self._view_card_ids(view):
            if message_id not in view.stale_message_ids:
                view.stale_message_ids.append(message_id)
        view.message_id = None
        view.message_ids = []

    def _apply_published_ids(self, view: TurnView, ids: list[int] | None) -> None:
        if not ids:
            return
        published = [message_id for message_id in ids if isinstance(message_id, int) and message_id > 0]
        if not published:
            return
        leftover = [message_id for message_id in view.message_ids if message_id not in published]
        for message_id in leftover:
            if message_id not in view.stale_message_ids:
                view.stale_message_ids.append(message_id)
        view.message_ids = published
        view.message_id = published[0]
        if view.delivery_key and not self._sealing_progress(view):
            self.sessions.delivery_progress(view.delivery_key, published, sending=True)
        for message_id in published:
            self.sessions.bind_message(
                view.session.chat_id,
                message_id,
                view.session.session_id,
                view.bot_key,
            )

    def _pin_turn(self, view: TurnView, now: float) -> bool:
        """Pin the session's running progress to a new message at the bottom and stream it.

        An older card, if any, is downgraded to "running in background" and recorded in
        stale_message_ids to be closed out when the task ends. Every switch back to the
        session pins progress to the newest message again.
        """
        with self._publish_lock:
            with self._state_lock:
                current = self.sessions.current(view.session.chat_id, view.bot_key)
                if (
                    view.status != "running"
                    or view.live
                    or not current
                    or current.session_id != view.session.session_id
                ):
                    return False
                old_ids = self._view_card_ids(view)
                self._abandon_view_cards(view)
                view.dirty = True
            rendered, _ = self._render_turn(view, now)
            self._publish_running_turn(view, rendered)
            with self._state_lock:
                view.live = True
            if old_ids:
                stamp, _ = self._render_turn(view, now, background=True)
                stamp = self._one_card_text(stamp, view.rich_mode)
                for old_id in old_ids:
                    try:
                        if view.rich_mode:
                            self._telegram(view.bot_key).edit_rich_markdown(
                                view.session.chat_id, old_id, stamp
                            )
                        else:
                            self._telegram(view.bot_key).edit_markdown(
                                view.session.chat_id, old_id, stamp
                            )
                    except TelegramError as exc:
                        if exc.retry_after is not None or not exc.fallback_allowed:
                            raise
                        LOGGER.warning(
                            "could not stamp old progress card %s for %s: %s",
                            old_id,
                            view.session.session_id,
                            exc,
                        )
            return True

    def _background_turn(self, view: TurnView, now: float) -> None:
        """On switching away, freeze the current card as "running in background" and stop refreshing it."""
        rendered, _ = self._render_turn(view, now, background=True)
        rendered = self._one_card_text(rendered, view.rich_mode)
        if view.message_id is not None and view.message_id > 0:
            try:
                if view.rich_mode:
                    self._telegram(view.bot_key).edit_rich_markdown(
                        view.session.chat_id, view.message_id, rendered
                    )
                else:
                    self._telegram(view.bot_key).edit_markdown(
                        view.session.chat_id, view.message_id, rendered
                    )
            except TelegramError as exc:
                if exc.retry_after is not None or not exc.fallback_allowed:
                    raise
                view.rich_mode = False
                self._telegram(view.bot_key).edit_markdown(
                    view.session.chat_id, view.message_id, rendered
                )
        with self._state_lock:
            view.live = False

    def _resolve_stale(self, view: TurnView) -> None:
        """When a task ends, close out leftover progress cards in the history with a one-line status."""
        with self._state_lock:
            stale_ids = list(view.stale_message_ids)
            view.stale_message_ids.clear()
        if not stale_ids:
            return
        if view.status == "completed":
            stamp = tr("✅ This task finished; the result is in the newest progress message.")
        elif view.status == "failed":
            stamp = tr("⚠️ This task failed; see the newest progress message for details.")
        else:
            stamp = tr("⏹ This task was interrupted.")
        for message_id in stale_ids:
            try:
                self._telegram(view.bot_key).edit_message(
                    view.session.chat_id, message_id, stamp
                )
            except TelegramError:
                LOGGER.warning("could not resolve stale progress card %s", message_id)

    @staticmethod
    def _one_card_text(rendered: str, rich: bool) -> str:
        chunks = split_rich_markdown(rendered) if rich else split_markdown(rendered)
        return chunks[0] if chunks else rendered

    def _send_turn_cards(
        self,
        view: TurnView,
        rendered: str,
        reply_markup: dict[str, Any] | None = None,
        *,
        rich: bool,
        max_chunks: int | None = None,
        silent: bool = False,
    ) -> list[int]:
        client = self._telegram(view.bot_key)
        send = client.send_rich_markdown_parts if rich else client.send_markdown_parts
        try:
            options = {"disable_notification": True} if silent else {}
            ids = send(
                view.session.chat_id,
                rendered,
                reply_markup=reply_markup,
                max_chunks=max_chunks,
                **options,
            )
        except TelegramError as exc:
            self._apply_published_ids(view, exc.message_ids)
            raise
        return [item for item in ids if isinstance(item, int) and item > 0]

    def _edit_turn_cards(
        self,
        view: TurnView,
        rendered: str,
        reply_markup: dict[str, Any] | None = None,
        *,
        rich: bool,
        allow_split: bool,
    ) -> list[int]:
        client = self._telegram(view.bot_key)
        edit = client.edit_rich_markdown if rich else client.edit_markdown
        try:
            ids = edit(
                view.session.chat_id,
                view.message_id,
                rendered,
                reply_markup=reply_markup,
                extra_message_ids=view.message_ids[1:],
                allow_split=allow_split,
            )
        except TelegramError as exc:
            self._apply_published_ids(view, exc.message_ids)
            raise
        return [item for item in ids if isinstance(item, int) and item > 0]

    def _publish_running_turn(self, view: TurnView, rendered: str) -> None:
        with self._state_lock:
            progress, sealable = self._turn_progress_boundary(view)
            has_final = any(
                message.phase == "final_answer" and message.parts
                for message in view.assistant_messages.values()
            )
        if not view.progress_closed and self._turn_has_phases(view):
            if has_final:
                self._seal_progress(view, progress)
                view.progress_closed = True
                # The caller may have rendered progress just before the final answer
                # arrived; that snapshot must not become the notifying final card.
                rendered, _answer = self._render_turn(view, time.monotonic())
            else:
                rolled = False
                while view.progress_offset < sealable:
                    chunk, end = stream_segment(progress, view.progress_offset, STREAM_SEGMENT_UNITS)
                    # The last segment stays live, and so does any text of a message
                    # that may still be the answer.
                    if end == len(progress) or end > sealable:
                        break
                    self._archive_progress_segment(view, chunk, end)
                    rolled = True
                if rolled:
                    rendered, _answer = self._render_turn(view, time.monotonic())
        self._publish_stream_card(view, rendered, silent=not has_final)

    def _archive_progress_segment(self, view: TurnView, chunk: str, end: int) -> None:
        rendered, _answer = self._render_turn(view, time.monotonic(), record_text=chunk)
        self._publish_stream_card(view, rendered)
        # Advance only after Telegram confirms publication. Historical segments
        # stay bound to the session but must never enter duplicate-card cleanup.
        with self._state_lock:
            view.progress_offset = end
            view.progress_page += 1
            view.message_id = None
            view.message_ids = []
            view.published = False

    def _seal_progress(self, view: TurnView, progress: str) -> None:
        while view.progress_offset < len(progress):
            chunk, end = stream_segment(progress, view.progress_offset, STREAM_SEGMENT_UNITS)
            self._archive_progress_segment(view, chunk, end)

    def _publish_steer_notice(self, view: TurnView) -> None:
        with self._state_lock:
            number, boundary = view.steer_notices[0]
            progress, sealable = self._turn_progress_boundary(view)
        if not view.progress_closed and self._turn_has_phases(view):
            self._seal_progress(view, progress[:min(boundary, sealable)])
        text = tr(
            "[{session}] The CLI accepted added request #{number}.\nFurther progress appears below this message.",
            session=view.session.session_id, number=number,
        )
        client = self._telegram(view.bot_key)
        try:
            ids = client.send_rich_markdown_parts(
                view.session.chat_id, text, max_chunks=1, disable_notification=True,
            )
        except TelegramError as exc:
            if exc.retry_after is not None or not exc.fallback_allowed:
                raise
            ids = client.send_markdown_parts(
                view.session.chat_id, text, max_chunks=1, disable_notification=True,
            )
        if not ids:
            raise TelegramError("steer acknowledgement returned no message ID", fallback_allowed=False)
        for message_id in ids:
            self.sessions.bind_message(view.session.chat_id, message_id, view.session.session_id, view.bot_key)
        with self._state_lock:
            view.steer_notices.popleft()
            # If there was only a command/status card, or a final was already
            # streaming, retire that duplicate so the next update follows the ack.
            if view.message_id is not None:
                self._abandon_view_cards(view)
            view.published = False
            view.dirty = True

    def _publish_stream_card(self, view: TurnView, rendered: str, *, silent: bool = True) -> None:
        # Edit just the active segment. Telegram Rich Message
        # Drafts cannot be finalized or removed by the gateway once interrupted,
        # leaving an eternal "loading" bubble in the chat, so they are not used.
        rendered = self._one_card_text(rendered, view.rich_mode)
        if view.rich_mode:
            try:
                if view.message_id is None:
                    ids = self._send_turn_cards(view, rendered, rich=True, max_chunks=1, silent=silent)
                    if ids:
                        self._apply_published_ids(view, ids)
                    else:
                        view.message_id = 0
                elif view.message_id > 0:
                    self._edit_turn_cards(view, rendered, rich=True, allow_split=False)
                view.published = True
                return
            except TelegramError as exc:
                if exc.retry_after is not None or not exc.fallback_allowed:
                    raise
                view.rich_mode = False
                LOGGER.warning(
                    "Rich Message streaming unavailable for %s; using HTML fallback: %s",
                    view.session.session_id,
                    exc,
                )
                rendered = self._one_card_text(rendered, False)
        if view.message_id is None:
            ids = self._send_turn_cards(view, rendered, rich=False, max_chunks=1, silent=silent)
            if ids:
                self._apply_published_ids(view, ids)
            else:
                view.message_id = 0
        elif view.message_id > 0:
            self._edit_turn_cards(view, rendered, rich=False, allow_split=False)
        view.published = True

    def _is_view_current(self, view: TurnView) -> bool:
        if view.explicit_delivery:
            return True
        current = self.sessions.current(view.session.chat_id, view.bot_key)
        return bool(current and current.session_id == view.session.session_id)

    def _sealing_progress(self, view: TurnView) -> bool:
        return not view.progress_closed and self._turn_has_phases(view)

    def _publish_final_turn(self, view: TurnView, rendered: str, *args: Any, **kwargs: Any) -> bool:
        if view.delivery_key:
            ids = [] if self._sealing_progress(view) else self._view_card_ids(view)
            delay = self.sessions.delivery_progress(view.delivery_key, ids, sending=True)
            if delay is not None:
                self._last_delivery_delay = delay
        try:
            return self._send_final(view, rendered, *args, **kwargs)
        except TelegramError as exc:
            if view.delivery_key and not exc.uncertain:
                ids = [] if self._sealing_progress(view) else self._view_card_ids(view)
                self.sessions.delivery_progress(view.delivery_key, ids, sending=False)
            raise

    def _send_final(
        self,
        view: TurnView,
        rendered: str,
        with_artifacts: bool = True,
        *,
        allow_split: bool = True,
        allow_new_messages: bool = True,
        auto_send: bool | None = None,
    ) -> bool:
        if auto_send is None:
            auto_send = with_artifacts
        if not allow_new_messages and (view.message_id is None or view.message_id <= 0):
            return False
        if allow_new_messages and not view.progress_closed and self._turn_has_phases(view):
            with self._state_lock:
                progress, sealable = self._turn_progress_boundary(view)
                has_final = any(
                    message.phase == "final_answer" and message.parts
                    for message in view.assistant_messages.values()
                )
            # Without a named answer, a message still without a phase is the answer
            # (an interrupted reply, say): it goes on the final card, not into records.
            self._seal_progress(view, progress if has_final else progress[:sealable])
            view.progress_closed = True
        if with_artifacts:
            view.artifacts = self._find_artifacts(view.session, self._turn_answer(view))
            markup = self._artifact_markup(view)
        else:
            view.artifacts = []
            markup = None
        try:
            if view.message_id is not None and view.message_id > 0:
                ids = self._edit_turn_cards(
                    view, rendered, markup, rich=True, allow_split=allow_split
                )
            elif allow_new_messages:
                ids = self._send_turn_cards(view, rendered, markup, rich=True)
            else:
                return False
            if ids:
                self._apply_published_ids(view, ids)
            elif view.message_id is None:
                view.message_id = 0
            view.published = True
            if auto_send:
                self._auto_send_artifacts(view)
            return True
        except TelegramError as exc:
            if exc.retry_after is not None or not exc.fallback_allowed:
                raise
            LOGGER.warning(
                "Rich Message final unavailable for %s; using HTML fallback: %s",
                view.session.session_id,
                exc,
            )
        if view.message_id is not None and view.message_id > 0:
            ids = self._edit_turn_cards(
                view, rendered, markup, rich=False, allow_split=allow_split
            )
        elif allow_new_messages:
            ids = self._send_turn_cards(view, rendered, markup, rich=False)
        else:
            return False
        if ids:
            self._apply_published_ids(view, ids)
        elif view.message_id is None:
            view.message_id = 0
        view.published = True
        if auto_send:
            self._auto_send_artifacts(view)
        return True

    # 45 MiB by default with the cloud Bot API; 1 GiB with a local --local server.
    @property
    def artifact_send_limit(self) -> int:
        return self.config.telegram_max_file_bytes

    def _auto_send_artifacts(self, view: TurnView) -> None:
        """Send the CLI's artifact files to the user after the answer is published.

        Modes (AUTO_SEND_ARTIFACTS):
          off    - send nothing automatically; keep the "send file/image/video" buttons (default)
          images - send only images within the sendPhoto limit
          all    - send images, MP4 videos and other files as their Telegram types

        An artifact over the Bot API upload limit is never sent automatically and gets no
        "send file" button: the card offers only a button that returns its local path.

        Sent paths are recorded in view.auto_sent so publication retries never resend them;
        files that fail stay on their buttons as a manual fallback. Called only when the
        current session's final state is published; a background completion only updates
        the buttons on its own card and never drops files at the bottom of the chat.
        """
        self._auto_send_paths(view.session.chat_id, view.bot_key, view.artifacts, view.auto_sent)

    def _auto_send_paths(
        self, chat_id: int, bot_key: str, paths: list[Path], auto_sent: list[str]
    ) -> None:
        mode = self.config.auto_send_artifacts
        if mode == "off":
            return
        for path in paths:
            if len(auto_sent) >= MAX_AUTO_SENT_ARTIFACTS:
                break
            key = str(path)
            if key in auto_sent:
                continue
            try:
                path = self._validated_local_file(path)
                size = path.stat().st_size
            except (OSError, ValueError):
                continue
            mime_type = mimetypes.guess_type(path.name)[0] or ""
            if mime_type.startswith("image/") and size <= PHOTO_UPLOAD_MAX_BYTES:
                send_options, label = {"as_photo": True}, "image"
            elif mode == "all":
                if path.suffix.lower() == ".mp4":
                    send_options, label = {"as_video": True}, "video"
                else:
                    send_options, label = {"as_photo": False}, "file"
            else:
                continue  # an image over the sendPhoto limit without mode all keeps its button
            try:
                self._telegram(bot_key).send_local_file(chat_id, path, **send_options)
            except (TelegramError, OSError) as exc:
                LOGGER.warning("could not auto-send %s %s: %s", label, path, exc)
                continue
            auto_sent.append(key)

    def _validated_local_file(self, candidate: Path) -> Path:
        """Validate a local artifact that may be sent (directory and send limit)."""
        candidate = self._validated_artifact_path(candidate)
        if candidate.stat().st_size > self.config.telegram_max_file_bytes:
            raise ValueError(tr("The file exceeds the configured send size limit"))
        return candidate

    def _validated_artifact_path(self, candidate: Path) -> Path:
        """Validate a local artifact whose path may be returned: it only has to exist inside
        ALLOWED_WORKDIRS.

        A file over the Bot API upload limit is still worth telling the user about; it just
        cannot be sent as a file.
        """
        candidate = candidate.expanduser().resolve(strict=True)
        if not candidate.is_file():
            raise ValueError(tr("Not a regular file"))
        if not any(
            candidate == root or candidate.is_relative_to(root)
            for root in self.config.allowed_roots
        ):
            raise ValueError(tr("The file is not inside ALLOWED_WORKDIRS"))
        return candidate

    def _find_artifacts(self, session: CliSession, answer: str) -> list[Path]:
        return self._find_artifacts_in(Path(session.cwd), answer)

    def _find_artifacts_in(self, workdir: Path, answer: str) -> list[Path]:
        candidates: list[str] = []
        candidates.extend(re.findall(r"`([^`\n]{1,500})`", answer))
        candidates.extend(re.findall(r"\]\(([^)\n]{1,500})\)", answer))
        candidates.extend(re.findall(r"(?<![\w:])(/[^\s`)\]}>]{1,500})", answer))
        found: list[Path] = []
        for raw in candidates:
            raw = raw.strip().strip("'\"<>.,;：，。")
            raw = re.sub(r":\d+(?::\d+)?$", "", raw)
            if not raw or (not Path(raw).is_absolute() and "/" not in raw and "." not in raw):
                continue
            candidate = Path(raw)
            if not candidate.is_absolute():
                candidate = workdir / candidate
            try:
                candidate = self._validated_artifact_path(candidate)
            except (OSError, ValueError):
                continue
            if candidate not in found:
                found.append(candidate)
            if len(found) >= 6:
                break
        return found

    def _artifact_markup(self, view: TurnView) -> dict[str, Any] | None:
        return self._artifact_buttons(
            view.session.chat_id,
            view.session.session_id,
            view.bot_key,
            view.artifacts,
            view.artifact_tokens,
        )

    def _artifact_buttons(
        self,
        chat_id: int,
        owner_id: str,
        bot_key: str,
        paths: list[Path],
        tokens: dict[str, str],
    ) -> dict[str, Any] | None:
        """Build send buttons for local artifacts.

        Tokens are reused per path, so publish retries and refreshed cards do not
        fill the bounded artifact table with duplicates.
        """
        rows: list[list[dict[str, str]]] = []
        for path in paths:
            try:
                size = path.stat().st_size
            except OSError:
                continue
            oversized = size > self.artifact_send_limit
            if oversized:
                action, label = "sendpath", N_("Send path: {name}")
            else:
                mime_type = mimetypes.guess_type(path.name)[0] or ""
                if mime_type.startswith("image/"):
                    action, label = "photo", N_("Send image: {name}")
                elif path.suffix.lower() == ".mp4":
                    action, label = "video", N_("Send video: {name}")
                else:
                    action, label = "file", N_("Send file: {name}")
            token = tokens.get(str(path))
            if token is None:
                token = self.sessions.register_artifact(
                    chat_id, owner_id, path, bot_key, only_path=oversized
                )
                tokens[str(path)] = token
            rows.append([{
                "text": tr(label, name=path.name)[:60],
                "callback_data": f"{action}:{token}",
            }])
        return {"inline_keyboard": rows} if rows else None

    # --- Direct command extensions ---
    #
    # Command cards deliberately bypass _turns/TurnView: a command has no CLI session, no
    # queue and no last_completed_message, and switching sessions must not copy its result.
    # They reuse the stable pieces: artifact validation, send buttons and in-place edits.

    def _prune_command_results(self, now: float) -> None:
        for token, view in list(self._command_result_views.items()):
            if now - view.created_at >= RESULT_VIEW_TTL:
                self._command_result_views.pop(token, None)

    def _command_result_view(self, run: DirectCommandRun) -> CommandResultView:
        assert run.results is not None
        now = time.monotonic()
        with self._state_lock:
            self._prune_command_results(now)
            view = self._command_result_views.get(run.turn_id)
            if view is None:
                while len(self._command_result_views) >= MAX_RESULT_VIEWS:
                    self._command_result_views.pop(next(iter(self._command_result_views)))
                view = CommandResultView(
                    results=run.results, command=run.command.command, chat_id=run.chat_id,
                    user_id=run.user_id, bot_key=run.bot_key, message_id=run.message_id,
                    rich_mode=run.rich_mode, created_at=now, category=run.results.initial_index,
                )
                self._command_result_views[run.turn_id] = view
            view.message_id, view.rich_mode = run.message_id, run.rich_mode
            return view

    def _handle_result_callback(
        self, query_id: str, target: str, user_id: int, chat_id: int, message_id: object
    ) -> None:
        match = re.fullmatch(r"([a-f0-9]{32}):([0-9]{1,2}):([0-9]{1,4})", target)
        notice = ""
        request = None
        with self._state_lock:
            self._prune_command_results(time.monotonic())
            view = self._command_result_views.get(match[1]) if match else None
            if view is None:
                notice = tr("These results expired. Run the search command again.")
            elif (view.user_id != user_id or view.chat_id != chat_id
                  or view.bot_key != self._active_bot_key() or view.message_id != message_id):
                notice = tr("Only the person who started this command can use these buttons.")
            else:
                category, page = int(match[2]), int(match[3])
                try:
                    view.results.render(match[1], category, page)
                except ValueError:
                    notice = tr("Unknown action")
                else:
                    if view.pending or (view.category, view.page) != (category, page):
                        view.revision += 1
                        view.pending = True
                        request = (match[1], view, category, page, view.revision)
        try:
            self.telegram.answer_callback_query(query_id, notice)
        except TelegramError:
            pass
        if request is not None:
            self._run_in_background("command-results", self._edit_command_result_page, *request)

    def _edit_command_result_page(
        self, token: str, view: CommandResultView, category: int, page: int, revision: int
    ) -> None:
        client = self._telegram(view.bot_key)
        with self._publish_lock:
            with self._state_lock:
                if view.revision != revision:
                    return
            text, markup = view.results.render(token, category, page)
            text = f"/{view.command}\n\n" + harden_rich_markdown(text)
            rich = view.rich_mode
            try:
                if rich:
                    try:
                        client.edit_rich_markdown(view.chat_id, view.message_id, self._one_card_text(text, True),
                                                  reply_markup=markup, allow_split=False)
                    except TelegramError as error:
                        if error.retry_after is not None or not error.fallback_allowed:
                            raise
                        rich = False
                if not rich:
                    client.edit_markdown(view.chat_id, view.message_id, self._one_card_text(text, False),
                                         reply_markup=markup, allow_split=False)
            except TelegramError:
                with self._state_lock:
                    if view.revision == revision:
                        view.pending = False
                LOGGER.warning("could not update command result page for /%s", view.command)
                return
            with self._state_lock:
                view.rich_mode = rich
                if view.revision == revision:
                    view.category, view.page, view.pending = category, page, False

    def _render_direct_command(self, run: DirectCommandRun, now: float) -> tuple[str, str]:
        if run.status == "completed" and run.results is not None:
            view = self._command_result_view(run)
            text, _markup = view.results.render(run.turn_id, view.category, view.page)
            return f"/{view.command}\n\n" + harden_rich_markdown(text), ""
        elapsed = max(0, int(now - run.started_at))
        label = tr({
            "running": N_("Running"),
            "completed": N_("Done"),
            "failed": N_("Failed"),
            "interrupted": N_("Interrupted"),
        }.get(run.status, run.status))
        header = f"/{run.command.command} · {run.command.display_name()}\n" + tr(
            "{label} {seconds}s", label=label, seconds=elapsed,
        )
        sections = [header]
        if run.args:
            sections.append(tr("Arguments: `{args}`", args=" ".join(run.args)[:300]))
        output = run.output_text()
        limit = run.command.max_output_bytes
        truncated = len(output) > limit
        visible = output[-limit:] if truncated else output
        if run.status == "running":
            if run.progress:
                sections.append(tr("Progress: {progress}", progress=run.progress))
            if visible:
                sections.append(tr("Output:") + "\n```text\n" + visible + "\n```")
            if not run.progress and not visible:
                sections.append(tr("Started; waiting for output…"))
        else:
            if truncated:
                sections.append(tr("(Only the last {limit} bytes of output are kept)", limit=limit))
            # Command output is mostly pre-formatted text (help, progress, path lists).
            # Telegram's Rich Message renderer joins single newlines into one paragraph,
            # so hard breaks keep the extension's own layout.
            sections.append(harden_rich_markdown(visible) or tr("The command printed nothing."))
        error = run.error_text()
        if error and (run.status != "completed" or run.timed_out):
            error = error[-limit:].replace("```", "` ` `")
            sections.append(tr("Error:") + "\n```text\n" + error + "\n```")
        return "\n\n".join(sections), output

    def _direct_artifact_markup(self, run: DirectCommandRun) -> dict[str, Any] | None:
        if run.status == "completed" and run.results is not None:
            view = self._command_result_view(run)
            return view.results.render(run.turn_id, view.category, view.page)[1]
        return self._artifact_buttons(
            run.chat_id,
            run.turn_id,
            run.bot_key,
            self._find_artifacts_in(run.command.cwd, run.artifacts_source()),
            run.artifact_tokens,
        )

    def _auto_send_direct_artifacts(self, run: DirectCommandRun, markup: dict[str, Any] | None) -> None:
        if markup is None or run.results is not None:
            return
        self._auto_send_paths(
            run.chat_id,
            run.bot_key,
            self._find_artifacts_in(run.command.cwd, run.artifacts_source()),
            run.auto_sent,
        )

    def _publish_direct_command(
        self, run: DirectCommandRun, markup: dict[str, Any] | None = None
    ) -> bool:
        """Send a new card or edit the old one in place; return whether Telegram was written."""
        now = time.monotonic()
        if run.status == "completed" and run.results is not None:
            markup = self._direct_artifact_markup(run)
        rendered, _output = self._render_direct_command(run, now)
        rendered = self._one_card_text(rendered, run.rich_mode)
        # Telegram I/O runs under the publish lock only; the state lock is shared
        # with every CLI event callback and must not wait on the network.
        with self._publish_lock:
            with self._state_lock:
                if (
                    run.status == "running"
                    and run.message_id is None
                    and not self._direct_run_is_foreground(run)
                ):
                    # The user switched away, or another command card is already at the bottom:
                    # don't take the bottom spot; edit the original card at the final state.
                    return False
            try:
                if run.rich_mode:
                    if run.message_id is None:
                        ids = self._send_direct_cards(run, rendered, markup, rich=True)
                        if not ids:
                            return False
                        self._apply_direct_ids(run, ids)
                    elif run.message_id > 0:
                        self._edit_direct_cards(run, rendered, markup, rich=True)
                    run.published = True
                    with self._state_lock:
                        run.last_edit = now
                        run.publish_failures = 0
                        run.next_publish_at = 0.0
                        run.dirty = False
                    return True
            except TelegramError as exc:
                if exc.retry_after is not None or not exc.fallback_allowed:
                    raise
                run.rich_mode = False
                LOGGER.warning(
                    "Rich Message unavailable for /%s; using HTML fallback: %s",
                    run.command.command,
                    exc,
                )
            if run.message_id is None:
                ids = self._send_direct_cards(run, rendered, markup, rich=False)
                if not ids:
                    return False
                self._apply_direct_ids(run, ids)
            elif run.message_id > 0:
                self._edit_direct_cards(run, rendered, markup, rich=False)
            run.published = True
            with self._state_lock:
                run.last_edit = now
                run.publish_failures = 0
                run.next_publish_at = 0.0
                run.dirty = False
            return True

    def _send_direct_cards(
        self,
        run: DirectCommandRun,
        rendered: str,
        reply_markup: dict[str, Any] | None,
        *,
        rich: bool,
    ) -> list[int]:
        client = self._telegram(run.bot_key)
        send = client.send_rich_markdown_parts if rich else client.send_markdown_parts
        ids = send(run.chat_id, rendered, reply_markup=reply_markup, max_chunks=1)
        return [item for item in ids if isinstance(item, int) and item > 0]

    def _edit_direct_cards(
        self,
        run: DirectCommandRun,
        rendered: str,
        reply_markup: dict[str, Any] | None,
        *,
        rich: bool,
    ) -> list[int]:
        client = self._telegram(run.bot_key)
        edit = client.edit_rich_markdown if rich else client.edit_markdown
        ids = edit(
            run.chat_id,
            run.message_id,
            rendered,
            reply_markup=reply_markup,
            extra_message_ids=run.message_ids[1:],
            allow_split=False,
        )
        with self._state_lock:
            if view := self._command_result_views.get(run.turn_id):
                view.rich_mode = rich
        return [item for item in ids if isinstance(item, int) and item > 0]

    def _apply_direct_ids(self, run: DirectCommandRun, ids: list[int]) -> None:
        published = [item for item in ids if isinstance(item, int) and item > 0]
        if not published:
            return
        run.message_ids = published
        run.message_id = published[0]
        with self._state_lock:
            if view := self._command_result_views.get(run.turn_id):
                view.message_id, view.rich_mode = run.message_id, run.rich_mode
        for message_id in published:
            self.sessions.bind_command_message(run.chat_id, message_id, run.turn_id, run.bot_key)

    def _direct_run_is_foreground(self, run: DirectCommandRun) -> bool:
        newest = max(
            self.direct_commands.running_for_chat(run.chat_id, run.bot_key),
            key=lambda item: item.started_at,
            default=None,
        )
        return newest is not None and newest.turn_id == run.turn_id

    def _refresh_direct_command_card(self, run: DirectCommandRun) -> None:
        """Send the first card right after the command starts; a failure is only logged and
        the status loop retries."""
        try:
            self._publish_direct_command(run)
        except TelegramError as exc:
            delay = self._schedule_direct_retry(run, exc, time.monotonic())
            LOGGER.warning(
                "could not send first card for /%s; retrying in %.1fs: %s",
                run.command.command,
                delay,
                exc,
            )

    @staticmethod
    def _schedule_direct_retry(run: DirectCommandRun, error: TelegramError, now: float) -> float:
        run.publish_failures += 1
        if error.retry_after is not None:
            delay = max(1.0, error.retry_after)
        else:
            delay = min(MAX_PUBLISH_RETRY_SECONDS, 2.0 ** run.publish_failures)
        run.next_publish_at = now + delay
        return delay

    def _pump_direct_commands(self, now: float) -> None:
        """Publish direct command cards from the status loop; drop the runtime state once the
        final state is published."""
        for run in self.direct_commands.runs():
            try:
                # Lock order matches the CLI path: publish lock, then state lock.
                with self._publish_lock:
                    with self._state_lock:
                        if now < run.next_publish_at:
                            continue
                        # The runner thread may finish the command while this card is
                        # published; only a status seen here may release the run.
                        status = run.status
                        if status == "running":
                            if not self._direct_run_is_foreground(run):
                                # Backstage runs never take the bottom slot and are
                                # not refreshed periodically; the terminal pass
                                # still edits the card created at start.
                                continue
                            if run.published and not (
                                run.dirty
                                and now - run.last_edit >= self.config.stream_update_interval
                            ):
                                continue
                    markup = None if status == "running" else self._direct_artifact_markup(run)
                    published = self._publish_direct_command(run, markup)
            except TelegramError as exc:
                delay = self._schedule_direct_retry(run, exc, now)
                LOGGER.warning(
                    "could not update card for /%s; retrying in %.1fs: %s",
                    run.command.command,
                    delay,
                    exc,
                )
                continue
            if published and status != "running":
                if status == "completed":
                    self._auto_send_direct_artifacts(run, markup)
                # The final state is in Telegram, so the runtime state can go: reply routes
                # and file buttons live in the sessions route and artifact tables.
                self.direct_commands.forget(run.turn_id)

    def _status_loop(self) -> None:
        while not self.stop_event.wait(0.5):
            self._last_pump = time.monotonic()
            try:
                self.sessions.flush()
                self._publish_updates()
                self._maintenance_ready()
            except Exception:
                self._pump_errors += 1
                LOGGER.exception("Publisher error; preserving pending answers")
                self.stop_event.wait(2)

    def _publish_updates(self) -> None:
        now = time.monotonic()
        self._pump_direct_commands(now)
        with self._state_lock:
            views = list(self._turns.values())
        for view in views:
            if view.questions:
                with self._publish_lock:
                    self._sync_question_cards(view, now)
            action: str | None = None
            published_status: str | None = None
            rendered: str | None = None
            finished = False
            with self._state_lock:
                if now < view.next_publish_at:
                    continue
                is_current = self._is_view_current(view)
                if is_current and view.steer_notices:
                    action = "steer_notice"
                elif view.status == "running":
                    if is_current and not view.live:
                        action = "pin"
                    elif not is_current and view.live:
                        action = "background"
                    elif not is_current:
                        # Frozen in the background: no periodic refresh until the final
                        # state or a switch back.
                        continue
                elif not is_current:
                    # A background final state never posts or auto-sends at the bottom of the chat.
                    if view.message_id is not None and view.message_id > 0:
                        action = "background_final"
                        published_status = view.status
                        rendered, _answer = self._render_turn(view, now)
                    else:
                        continue
                if action is None:
                    # Coalesce meaningful progress; elapsed time alone does not
                    # justify another Telegram edit and can trigger flood control.
                    should_update = (
                        not view.published
                        or view.status != "running"
                        or (
                            view.dirty
                            and now - view.last_edit >= self.config.stream_update_interval
                        )
                    )
                    if not should_update:
                        continue
                    published_status = view.status
                    rendered, _answer = self._render_turn(view, now)
                published_revision = view.revision
            try:
                with self._publish_lock:
                    with self._state_lock:
                        if self._turns.get((view.session.session_id, view.turn_id)) is not view:
                            continue
                        if self._is_view_current(view) != is_current:
                            continue
                    if action == "steer_notice":
                        self._publish_steer_notice(view)
                    elif action == "pin":
                        if not self._pin_turn(view, now):
                            continue
                    elif action == "background":
                        self._background_turn(view, now)
                    elif action == "background_final":
                        if not self._publish_final_turn(
                            view,
                            rendered or "",
                            with_artifacts=published_status != "interrupted",
                            allow_split=False,
                            allow_new_messages=False,
                            auto_send=False,
                        ):
                            continue
                    elif published_status == "running":
                        self._publish_running_turn(view, rendered)
                    else:
                        self._publish_final_turn(
                            view,
                            rendered,
                            with_artifacts=published_status != "interrupted",
                            auto_send=False,
                        )
            except TelegramError as exc:
                if view.delivery_key and exc.uncertain and published_status in {"completed", "failed"}:
                    with self._state_lock:
                        self._turns.pop((view.session.session_id, view.turn_id), None)
                    self._send(view.session.chat_id, tr("Delivery uncertain for {id}. Check /outbox before resending.",
                                                        id=view.delivery_key), view.bot_key)
                    continue
                delay = self._schedule_publish_retry(view, exc, now)
                LOGGER.warning(
                    "could not update Telegram message for %s; retrying in %.1fs: %s",
                    view.session.session_id,
                    delay,
                    exc,
                )
                continue
            with self._state_lock:
                view.last_edit = now
                view.publish_failures = 0
                view.next_publish_at = 0.0
                if action == "steer_notice":
                    continue
                if action is None and view.status != published_status:
                    # A terminal event arrived while Telegram was publishing the
                    # running snapshot. Keep the view so the next pass replaces
                    # that stale message with the terminal status.
                    view.dirty = True
                    continue
                if view.revision != published_revision:
                    # Output or an accepted steer arrived during the network
                    # call. Preserve it for the next publication, including
                    # acknowledgements racing with a terminal answer.
                    view.dirty = True
                    continue
                finished = (
                    published_status is not None
                    and published_status != "running"
                    and action in {None, "background_final"}
                )
                if (
                    finished
                    and published_status == "completed"
                    and not view.explicit_delivery
                    and view.message_id is not None
                    and view.message_id > 0
                ):
                    # Save the pointer before removing the view so a concurrent
                    # session switch cannot briefly copy the previous result.
                    self.sessions.set_last_completed_message(
                        view.session.session_id, view.message_id, view.bot_key
                    )
                    if rendered is not None:
                        self._last_completed_results[view.session.session_id] = rendered
                view.dirty = False
                if finished:
                    if view.delivery_key:
                        if action == "background_final" and rendered and len(split_markdown(rendered)) > 1:
                            # A background edit has room for only one card. Keep overflow recoverable.
                            self.sessions.delivery_progress(view.delivery_key, self._view_card_ids(view), sending=True)
                        else:
                            self.sessions.delivered(view.delivery_key)
                    self._turns.pop((view.session.session_id, view.turn_id), None)
            if finished:
                if action is None:
                    # Uploads can take seconds; session switches and steering must
                    # not wait for them behind the publish lock.
                    if view.artifacts and not view.recovered_text:
                        self._run_in_background("auto-send", self._auto_send_artifacts, view)
                self._resolve_stale(view)

    @staticmethod
    def _schedule_publish_retry(view: TurnView, error: TelegramError, now: float) -> float:
        view.publish_failures += 1
        if error.retry_after is not None:
            delay = max(1.0, error.retry_after)
        else:
            delay = float(2 ** min(view.publish_failures - 1, 5))
            delay = min(MAX_PUBLISH_RETRY_SECONDS, delay)
        view.next_publish_at = now + delay
        return delay

    def _safe_upload_name(self, name: str) -> str:
        cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).name).strip("._")
        return cleaned[:120] or "upload.bin"

    def _begin_download(self, session: CliSession, pending: PendingInput) -> None:
        self._receiving[session.session_id] = pending
        with self._bot_scope(pending.bot_key, pending.user_id):
            self._run_in_background("receive-file", self._receive_files, session, pending)

    def _receive_files(self, session: CliSession, pending: PendingInput) -> None:
        sid = session.session_id
        files = []
        failure = ""
        try:
            for item in pending.media:
                if self._receiving.get(sid) is not pending:
                    return
                file = self._download_attachment(item, session)
                if not file:
                    failure = tr("Could not recognize this attachment.")
                    break
                files.append(file)
        except (TelegramError, OSError, ValueError, KeyError) as exc:
            failure = tr("Could not receive the file: {error}", error=exc)
        # Rejoin dispatch only after I/O. The first queue slot reserves message order.
        with self._dispatch_lock:
            with self._state_lock:
                queue = self._queues.get(sid)
                if self._receiving.get(sid) is not pending or not queue or queue[0] is not pending:
                    return
                self._receiving.pop(sid)
                current = self.sessions.get(sid)
                if not current or current.archived or current.external_id != session.external_id:
                    self._clear_queue(sid)
                    return
                if failure:
                    queue.popleft()
                    if queue:
                        self._paused_queues.add(sid)
                    else:
                        self._queues.pop(sid)
                    self._save_queue(sid)
                elif sid in self._paused_queues or len(queue) > 1 or self._session_is_busy_locked(current):
                    queue[0] = replace(pending, attachments=tuple(files), media=())
                    self._save_queue(sid)
                    if sid in self._paused_queues or self._session_is_busy_locked(current):
                        return
                else:
                    # Keep the disk reservation until the starting marker replaces it.
                    self._queues.pop(sid)
            if failure:
                self._send(pending.chat_id, failure)
                if queue:
                    self._send(pending.chat_id, tr("Paused · /drain {id}", id=sid))
            elif len(queue) > 1:
                self._start_next_queued(current)
            else:
                self._send_to_session(pending.chat_id, current, pending.text, tuple(files))

    def _download_attachment(self, message: dict[str, Any], session: CliSession) -> Attachment | None:
        file_id: str | None = None
        name = ""
        mime_type = "application/octet-stream"
        is_image = False
        field = _file_field(message)
        photos = message.get("photo")
        if field:
            media = message[field]
            file_id = media.get("file_id") if isinstance(media.get("file_id"), str) else None
            name = str(media.get("file_name") or "")
            mime_type = str(
                media.get("mime_type")
                or mimetypes.guess_type(name)[0]
                or TELEGRAM_FILE_FIELDS[field]
            )
            if not name:
                # Voice and video notes have no file name; videos shot on a phone usually lack one too.
                unique = str(media.get("file_unique_id") or uuid.uuid4().hex)
                name = f"{field}-{unique}{mimetypes.guess_extension(mime_type) or '.bin'}"
            is_image = mime_type.startswith("image/")
        elif isinstance(photos, list) and photos:
            photo = max(
                (item for item in photos if isinstance(item, dict)),
                key=lambda item: int(item.get("file_size") or 0),
                default={},
            )
            file_id = photo.get("file_id") if isinstance(photo.get("file_id"), str) else None
            unique = str(photo.get("file_unique_id") or uuid.uuid4().hex)
            name = f"photo-{unique}.jpg"
            mime_type = "image/jpeg"
            is_image = True
        if not file_id:
            return None
        safe_name = self._safe_upload_name(name)
        destination = (
            self.config.runtime_dir
            / "uploads"
            / str(session.chat_id)
            / session.session_id
            / f"{uuid.uuid4().hex}_{safe_name}"
        )
        self.telegram.download_file(file_id, destination, self.config.telegram_max_file_bytes)
        return Attachment(destination, safe_name, mime_type, is_image)

    @staticmethod
    def _is_missing_codex_rollout(error: CodexBackendError) -> bool:
        return "no rollout found" in str(error).lower()

    @staticmethod
    def _is_missing_codex_thread(error: CodexBackendError) -> bool:
        return "thread not found" in str(error).lower()

    def _is_untouched_codex_session(
        self, session: CliSession, *, allow_starting: bool = False
    ) -> bool:
        in_flight = self.sessions.get_in_flight(session.session_id)
        allowed_in_flight = (None, "starting") if allow_starting else (None,)
        return (
            session.turn_count == 0
            and not session.usage
            and session.last_completed_message_id is None
            and not session.last_completed_message_ids
            and in_flight in allowed_in_flight
        )

    def _resume_or_init_codex_session(
        self, session: CliSession, *, allow_starting: bool = False
    ) -> CliSession:
        """Resume a persisted Codex thread, or allocate a fresh in-memory thread
        when an untouched session (/new or /clear) never materialized a rollout."""
        thread_id = session.external_id or ""
        effective_model = self._effective_model(session)
        try:
            self.codex.resume_thread(thread_id, model=effective_model)
            return session
        except CodexBackendError as exc:
            if (
                exc.ambiguous
                or not self._is_missing_codex_rollout(exc)
                or not self._is_untouched_codex_session(
                    session, allow_starting=allow_starting
                )
            ):
                raise
        new_thread_id = self.codex.start_thread(session.cwd, model=effective_model)
        return self.sessions.update_backend(
            session.session_id, "codex-app-server", new_thread_id
        )

    def _prepare_sessions(self) -> None:
        for session in self.sessions.all_sessions():
            if session.cli in self._offline_backends:
                self._set_session_state(session.session_id, STATE_FAILED)
                continue
            if session.cli not in self.config.enabled_clis:
                continue
            if (
                session.cli == "codex"
                and session.backend == "codex-app-server"
                and session.external_id
            ):
                try:
                    self._resume_or_init_codex_session(session)
                except CodexBackendError:
                    LOGGER.exception("could not resume Codex thread for %s", session.session_id)
                    # A temporary resume error is not permission to discard the user's
                    # native context and silently create a thread.
                    self._set_session_state(session.session_id, STATE_FAILED)
            elif session.cli == "agy" and not session.archived:
                if session.backend == "agy-acp" and session.external_id:
                    try:
                        self.agy.resume_session(
                            session.external_id,
                            session.cwd,
                            model=self._effective_model(session),
                            effort=self._effective_effort(session),
                        )
                    except AgyBackendError:
                        LOGGER.exception("could not resume AGY session for %s", session.session_id)
                        self._set_session_state(session.session_id, STATE_FAILED)
                elif session.backend == "headless-json":
                    # Upgrade legacy headless-json AGY sessions into resident ACP sessions
                    # while preserving their native conversation IDs.
                    try:
                        if session.external_id:
                            self.agy.resume_session(
                                session.external_id,
                                session.cwd,
                                model=self._effective_model(session),
                                effort=self._effective_effort(session),
                            )
                            self.sessions.update_backend(
                                session.session_id, "agy-acp", session.external_id
                            )
                        else:
                            new_id = self.agy.start_session(
                                session.cwd,
                                model=self._effective_model(session),
                                effort=self._effective_effort(session),
                            )
                            self.sessions.update_backend(session.session_id, "agy-acp", new_id)
                    except AgyBackendError:
                        LOGGER.exception("could not upgrade AGY session for %s", session.session_id)
                        self._set_session_state(session.session_id, STATE_FAILED)

    def _coalesce_updates(self, updates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Merge the messages of one media_group_id into a single update.

        Telegram delivers every item of an album or multi-file group as its own message
        sharing a media_group_id. Handled one by one, the first image would start a task and
        the rest would become steers or queued turns instead of one task. Adjacent messages
        with the same media_group_id in a batch become one message carrying a ``media`` list,
        and update_id becomes the group's highest so nothing is consumed twice. A group
        split across batches (rare) is unaffected and handled message by message.
        """
        merged: list[dict[str, Any]] = []
        index = 0
        while index < len(updates):
            update = updates[index]
            message = update.get("message")
            group_id = message.get("media_group_id") if isinstance(message, dict) else None
            if not isinstance(group_id, str):
                merged.append(update)
                index += 1
                continue
            members = [update]
            max_update_id: Any = update.get("update_id")
            index += 1
            while index < len(updates):
                candidate = updates[index]
                candidate_message = candidate.get("message")
                if (
                    isinstance(candidate_message, dict)
                    and candidate_message.get("media_group_id") == group_id
                ):
                    members.append(candidate)
                    candidate_id = candidate.get("update_id")
                    if isinstance(candidate_id, int) and (
                        not isinstance(max_update_id, int) or candidate_id > max_update_id
                    ):
                        max_update_id = candidate_id
                    index += 1
                else:
                    break
            merged.append(self._merge_media_members(members, max_update_id))
        return merged

    @staticmethod
    def _merge_media_members(
        members: list[dict[str, Any]], max_update_id: Any
    ) -> dict[str, Any]:
        first = members[0].get("message")
        first = first if isinstance(first, dict) else {}
        media: list[dict[str, Any]] = []
        caption = ""
        for member in members:
            message = member.get("message")
            if not isinstance(message, dict):
                continue
            field = _file_field(message)
            photos = message.get("photo")
            if field:
                media.append({field: message[field]})
            elif isinstance(photos, list):
                media.append({"photo": photos})
            if not caption:
                item_caption = message.get("caption")
                if isinstance(item_caption, str) and item_caption.strip():
                    caption = item_caption.strip()
        combined = {
            key: value
            for key, value in first.items()
            if key not in {*TELEGRAM_FILE_FIELDS, "photo", "caption"}
        }
        combined["media"] = media
        if caption:
            combined["caption"] = caption
        return {"update_id": max_update_id, "message": combined}

    def _coalesce_text_fragments(
        self, updates: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Join long text that the client split back into one update.

        Clients split long text into ordinary messages without a grouping marker such as
        media_group_id: parts arrive in order and all but the last are at least
        TEXT_FRAGMENT_MIN_CHARS long. Only this conservative pattern is merged, so several
        separate messages are never mistaken for one. Parts from later batches are first
        gathered by _await_text_fragments.
        """
        merged: list[dict[str, Any]] = []
        index = 0
        while index < len(updates):
            update = updates[index]
            first = self._fragment_message(update)
            if first is None or not self._may_be_continued(first):
                merged.append(update)
                index += 1
                continue
            group = [update]
            total = len(first["text"].encode())
            last = first
            index += 1
            while (
                len(group) < TEXT_FRAGMENT_MAX_PARTS
                and self._may_be_continued(last)
                and index < len(updates)
            ):
                candidate = self._fragment_message(updates[index])
                if candidate is None or not self._same_fragment_run(last, candidate):
                    break
                size = len(candidate["text"].encode())
                if total + size > TEXT_FRAGMENT_MAX_TOTAL_BYTES:
                    break
                group.append(updates[index])
                total += size
                last = candidate
                index += 1
            merged.append(self._stitch_text_fragments(group) if len(group) > 1 else update)
        return merged

    @staticmethod
    def _may_be_continued(message: dict[str, Any]) -> bool:
        """Every non-final part a client splits off exceeds 2048 units (Desktop looks for a
        break only in the second half); a shorter part is the last one."""
        return _utf16_len(message["text"]) >= TEXT_FRAGMENT_MIN_CHARS

    @staticmethod
    def _fragment_message(update: dict[str, Any]) -> dict[str, Any] | None:
        """Only plain text messages are merged; attachments, albums and forwards are never
        parts of a split text."""
        message = update.get("message")
        if not isinstance(message, dict):
            return None
        if any(
            key in message
            for key in (
                "caption",
                "document",
                "forward_origin",
                "media",
                "media_group_id",
                "photo",
                "sticker",
                "voice",
            )
        ):
            return None
        text = message.get("text")
        if not isinstance(text, str) or not text.strip():
            return None
        return message

    @staticmethod
    def _same_fragment_run(previous: dict[str, Any], candidate: dict[str, Any]) -> bool:
        def identity(message: dict[str, Any]) -> tuple[Any, ...]:
            chat = message.get("chat")
            sender = message.get("from")
            return (
                chat.get("id") if isinstance(chat, dict) else None,
                sender.get("id") if isinstance(sender, dict) else None,
                message.get("message_thread_id"),
                message.get("direct_messages_topic_id"),
            )

        # Only the first part may carry reply_to_message (a long reply to some message).
        # Later parts that also reply are separate replies and must not be joined.
        if isinstance(candidate.get("reply_to_message"), dict):
            return False
        if identity(previous) != identity(candidate):
            return False
        previous_id = previous.get("message_id")
        candidate_id = candidate.get("message_id")
        if (
            not isinstance(previous_id, int)
            or not isinstance(candidate_id, int)
            or not 0 < candidate_id - previous_id <= 2
        ):
            return False
        previous_date = previous.get("date")
        candidate_date = candidate.get("date")
        if (
            isinstance(previous_date, int)
            and isinstance(candidate_date, int)
            and not 0 <= candidate_date - previous_date <= 2
        ):
            return False
        return True

    @staticmethod
    def _stitch_text_fragments(group: list[dict[str, Any]]) -> dict[str, Any]:
        # Entity offsets no longer match the joined text, so drop them.
        first = {key: value for key, value in group[0]["message"].items() if key != "entities"}
        parts = [part["message"]["text"] for part in group]
        multiline = any("\n" in part for part in parts)
        text = parts[0]
        for previous, following in pairwise(parts):
            text += _fragment_separator(previous, following, multiline) + following
        first["text"] = text
        return {"update_id": group[-1].get("update_id"), "message": first}

    def _await_text_fragments(
        self, telegram: TelegramClient, offset: int | None, updates: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """When a batch ends like an unfinished long text, wait for the rest before dispatching.

        Clients send parts one by one and the Bot API ends the long poll at the first, so
        later parts land in the next batch. Polling again with the same offset leaves the
        fetched updates unconfirmed, so a restart while waiting loses nothing. Once the parts
        stop growing, the last part is short, or the wait cap is reached, the batch goes to
        _coalesce_text_fragments.
        """
        started = last_growth = time.monotonic()
        while updates:
            tail = self._fragment_message(updates[-1])
            if tail is None or not self._may_be_continued(tail):
                break
            now = time.monotonic()
            if (
                now - last_growth >= TEXT_FRAGMENT_QUIET_SECONDS
                or now - started >= TEXT_FRAGMENT_MAX_WAIT_SECONDS
                or self.stop_event.wait(TEXT_FRAGMENT_POLL_SECONDS)
            ):
                break
            refreshed = telegram.get_updates(offset, 0)
            if len(refreshed) > len(updates):
                updates = refreshed
                last_growth = time.monotonic()
        return updates

    def handle_update(self, update: dict[str, Any]) -> None:
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            self._handle_callback_query(callback)
            return
        message = update.get("message")
        if not isinstance(message, dict):
            return
        sender = message.get("from", {})
        user_id = sender.get("id")
        chat_id = message.get("chat", {}).get("id")
        chat_type = message.get("chat", {}).get("type")
        if not isinstance(user_id, int) or not isinstance(chat_id, int):
            return
        if user_id not in self.config.allowed_user_ids:
            LOGGER.warning("ignored Telegram message from unauthorized user %s", user_id)
            return
        if chat_type != "private" and not self.config.allow_groups:
            LOGGER.info("ignored message from non-private chat %s", chat_id)
            return
        self._bot_local.user_id = user_id
        routed_session: CliSession | None = None
        replied = message.get("reply_to_message")
        replied_id = replied.get("message_id") if isinstance(replied, dict) else None
        text = message.get("text")
        if isinstance(text, str) and text.strip() and not text.strip().startswith("/"):
            if self._question_text(chat_id, user_id, text.strip(), replied_id):
                return
        if isinstance(replied_id, int):
            # Late replies to closed cards must never start a new task, even after restart.
            if self.sessions.is_question_message(chat_id, replied_id, self._active_bot_key()):
                self._send(chat_id, tr("This question is no longer active."))
                return
            # A reply to a direct command card must not send text into the current CLI session.
            if self.sessions.command_route_for_message(
                chat_id, replied_id, self._active_bot_key()
            ):
                return
            routed_session = self.sessions.session_for_message(
                chat_id, replied_id, self._active_bot_key()
            )
            was_card = self.sessions.has_message_route(chat_id, replied_id, self._active_bot_key())
            author = replied.get("from") if isinstance(replied.get("from"), dict) else {}
            own_card = author.get("is_bot") and str(author.get("id")) == dict(
                self.config.telegram_bots
            )[self._active_bot_key()].partition(":")[0]
            if routed_session and self.sessions.is_alive(routed_session):
                try:
                    self._switch_session(chat_id, routed_session.session_id)
                except SessionError:
                    routed_session = None
            else:
                routed_session = None
            if not routed_session and (was_card or own_card or self.sessions.is_retired_message(
                    chat_id, replied_id, self._active_bot_key())):
                self._send(chat_id, tr("That reply target expired. Select a session with /use and send again."))
                return
        text = message.get("text")
        if isinstance(text, str) and text.strip():
            text = text.strip()
            if text.startswith("/"):
                head, separator, raw_args = text.partition(" ")
                command = head[1:].split("@", 1)[0].lower()
                self._handle_command(chat_id, command, raw_args if separator else "")
            else:
                if routed_session:
                    self._send_to_session(chat_id, routed_session, text)
                else:
                    self._send_to_current(chat_id, text)
            return
        media = message.get("media")
        album = isinstance(media, list) and bool(media)
        if album or _file_field(message) or isinstance(message.get("photo"), list):
            session = routed_session or self._current_or_reply(chat_id)
            if not session:
                return
            if self.sessions.get_in_flight(session.session_id) and not self._session_is_busy(session):
                self._send(chat_id, tr("Check native history · /resume {id} or /cancel {id}", id=session.session_id))
                return
            items = []
            for item in media if album else [message]:
                if isinstance(item, dict):
                    items.append({k: item[k] for k in (*TELEGRAM_FILE_FIELDS, "photo") if k in item})
            caption = message.get("caption")
            prompt = caption.strip() if isinstance(caption, str) else ""
            prompt = prompt or ("Please review and handle these attachments." if album
                                else "Please review and handle this attachment.")
            pending = PendingInput(chat_id, prompt, (), self._active_bot_key(), user_id, tuple(items))
            with self._state_lock:
                position = self._enqueue(session, pending) if items else None
                paused = session.session_id in self._paused_queues
                busy = self._session_is_busy_locked(session) or session.session_id in self._receiving
                if position == 1 and not paused:
                    self._begin_download(session, pending)
                    return
            if position:
                self._send(chat_id, self._queued_notice(session, position, busy=busy, paused=paused))
            elif not items:
                self._send(chat_id, tr("Could not recognize this attachment."))
            else:
                self._send(chat_id, tr("{session}'s queue is full (at most {limit}).", session=session.label, limit=MAX_PENDING_INPUTS_PER_SESSION))
            return
        self._send(chat_id, tr(
            "Text and files of every kind (images, audio, video, voice and more) are supported; "
            "stickers and similar messages are not forwarded to the CLI."
        ))

    def _on_signal(self, *_args: object) -> None:
        # Keep the POSIX signal handler lock-free and non-blocking; main-thread
        # cleanup in run() terminates direct commands after waking.
        self.codex.begin_shutdown()
        self.agy.begin_shutdown()
        self.stop_event.set()

    def stop(self, *_args: object) -> None:
        self._on_signal()
        self.direct_commands.shutdown()

    def _dispatch_update(self, bot_key: str, update: dict[str, Any]) -> None:
        # Keep the pre-multi-bot single-dispatch ordering while each Bot long-polls
        # independently. Backend streams still run on their existing worker threads.
        with self._dispatch_lock:
            with self._bot_scope(bot_key):
                self.handle_update(update)

    def _command_menu_entries(self) -> tuple[tuple[str, str], ...]:
        """Extension commands also go into Telegram's / menu so users need not guess."""
        return tuple(
            (command.command, (command.display_description() or command.display_name())[:120])
            for command in sorted(self.commands.values(), key=lambda item: item.command)
        )

    def _warn_receipt(self, bot_key: str) -> None:
        receipt = self.sessions.receipts().get(bot_key)
        if receipt:
            self._send(receipt["chat_id"], tr("An input was interrupted during dispatch. Check /tasks and /outbox before repeating it."), bot_key)

    def _maintenance_requested(self) -> bool:
        request = self.config.runtime_dir / "pause-polling"
        try:
            pid, deadline = request.read_text().split()
            return int(pid) == os.getpid() and float(deadline) > time.time()
        except (OSError, ValueError):
            return False

    def _pause_if_requested(self, bot: str) -> None:
        if not self._maintenance_requested():
            return
        with self._state_lock:
            self._waiting_bots.add(bot)
        try:
            while self._maintenance_requested() and not self.stop_event.wait(0.5):
                pass
        finally:
            with self._state_lock:
                self._waiting_bots.discard(bot)

    def _maintenance_ready(self) -> None:
        with self._state_lock:
            if not self._waiting_bots:
                return
            idle = (self._waiting_bots == set(self._telegrams) and not self._background_count
                    and not self._queues and not self._turns and not self._turn_claims
                    and not self._pending_codex_compactions and not self._codex_compaction_turns
                    and not self.direct_commands.runs())
        if idle:
            (self.config.runtime_dir / "polling-paused").write_text(str(os.getpid()))

    def _poll_bot(self, bot_key: str) -> None:
        telegram = self._telegram(bot_key)
        offset = self.sessions.get_telegram_offset(bot_key)
        while not self.stop_event.is_set():
            try:
                self._pause_if_requested(bot_key)
                if self.stop_event.is_set():
                    break
                updates = telegram.get_updates(offset, self.config.poll_timeout)
                if self.stop_event.is_set():
                    break
                batch = self._coalesce_updates(
                    self._await_text_fragments(telegram, offset, updates)
                )
                for update in self._coalesce_text_fragments(batch):
                    if self.stop_event.is_set():
                        break
                    update_id = update.get("update_id")
                    if isinstance(update_id, int):
                        if offset is not None and update_id < offset:
                            continue
                        event = update.get("callback_query") or update.get("message") or {}
                        msg = event.get("message", event)
                        sender = (event.get("from") or {}).get("id")
                        chat = msg.get("chat") or {}
                        trusted = (sender in self.config.allowed_user_ids
                                   and (chat.get("type") == "private" or self.config.allow_groups))
                        self.sessions.receipt(bot_key, update_id + 1, chat.get("id") if trusted else None)
                        offset = update_id + 1
                    try:
                        self._dispatch_update(bot_key, update)
                    except Exception:
                        self._warn_receipt(bot_key)
                        raise
                    else:
                        self.sessions.acknowledge(bot_key)
            except TelegramError as exc:
                if self.stop_event.is_set():
                    break
                LOGGER.error("Telegram bot %s: %s", bot_key, exc)
                delay = max(1.0, exc.retry_after or 3.0)
                self.stop_event.wait(delay)
            except Exception:
                LOGGER.exception("unexpected error in Telegram bot %s update loop", bot_key)
                self.stop_event.wait(3)

    def run(self) -> None:
        self._acquire_singleton_lock()
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)
        try:
            for name, backend in (("codex", self.codex), ("agy", self.agy)):
                if name in self.config.enabled_clis:
                    try:
                        backend.start()
                    except (CodexBackendError, AgyBackendError, OSError):
                        self._offline_backends.add(name)
                        LOGGER.warning("Unable to initialize %s; other CLIs remain available", name)
            self._prepare_sessions()
            self._recover_saved_work()
            self._recover_interrupted_turns()
            for bot_key, telegram in self._telegrams.items():
                try:
                    telegram.set_commands((
                        *((name, tr(description)) for name, description in BOT_COMMANDS),
                        *self._command_menu_entries(),
                    ))
                except TelegramError as exc:
                    # Command metadata is optional; Telegram flood control must not
                    # prevent the gateway from starting and receiving updates.
                    LOGGER.warning(
                        "could not refresh Telegram commands for bot %s: %s",
                        bot_key,
                        exc,
                    )
            status_thread = threading.Thread(target=self._status_loop, name="status-pump", daemon=True)
            status_thread.start()
            poll_threads = [
                threading.Thread(
                    target=self._poll_bot,
                    args=(bot_key,),
                    name=f"telegram-poll-{bot_key}",
                    daemon=True,
                )
                for bot_key in self._telegrams
            ]
            for thread in poll_threads:
                thread.start()
            try:
                (self.config.runtime_dir / "pollers-ready").write_text(str(os.getpid()))
            except OSError:
                LOGGER.warning("Could not record poller readiness")
            LOGGER.info(
                "gateway started; bots=%d allowed users=%d",
                len(self._telegrams),
                len(self.config.allowed_user_ids),
            )
            # Poll with a short timeout so SIGTERM delivered to a worker thread still
            # runs _on_signal on the main thread instead of hanging in an unbounded futex.
            while not self.stop_event.wait(0.2):
                pass
            for thread in poll_threads:
                thread.join(timeout=3)
            status_thread.join(timeout=3)
        finally:
            self.direct_commands.shutdown()
            self.headless.close()
            if "codex" in self.config.enabled_clis:
                self.codex.close()
            if "agy" in self.config.enabled_clis:
                self.agy.close()
            try:
                self.sessions.flush()
            except OSError:
                LOGGER.exception("could not write gateway state on shutdown")
            for telegram in self._telegrams.values():
                telegram.flush_metrics()
            for handle in self._entrance_locks:
                handle.close()
            if self._lock_handle is not None:
                self._lock_handle.close()
                self._lock_handle = None
        LOGGER.info("gateway stopped; CLI session IDs remain resumable")
