"""Telegram cards for Codex's non-blocking agent messages."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from .i18n import tr


def _short(text: str, units: int) -> str:
    encoded = text.encode("utf-16-le")
    if len(encoded) <= units * 2:
        return text
    return encoded[: (units - 1) * 2].decode("utf-16-le", errors="ignore") + "…"


@dataclass
class QuestionCard:
    title: str
    options: tuple[str, ...]
    boundary: int
    number: int = 0
    token: str = field(default_factory=lambda: uuid4().hex)
    state: str = "open"
    message_id: int | None = None
    sent_at: float = 0
    published_state: str = ""
    answer: str = ""
    reply_boundary: int | None = None
    retry_at: float = 0

    def choice(self, text: str) -> str | None:
        if text in self.options:
            return text
        for index, option in enumerate(self.options, 1):
            if text == str(index):
                return option
        return None

    def render(self, state: str) -> tuple[str, dict[str, Any]]:
        rows = []
        if state == "notice":
            return self.title, {}
        title = _short(self.title, 1900)
        if self.number:
            title = f"{self.number}. {title}"
        if state in {"open", "continuing"}:
            lines = [f"💬 {title}"]
            if self.options:
                labels = [_short(" ".join(option.split()), 22) for option in self.options]
                # Show full choices above numbered buttons when clients would truncate them.
                numbered = any(label != option for label, option in zip(labels, self.options))
                if numbered:
                    lines.append("\n".join(f"{i}. {option}" for i, option in enumerate(self.options, 1)))
                for index, label in enumerate(labels):
                    button = tr("Choose {number}", number=index + 1) if numbered else f"{index + 1}. {label}"
                    rows.append([{"text": button, "callback_data": f"ask:{self.token}:{index}"}])
            if state == "continuing":
                lines.append(tr("Still working. You may still reply. Silence grants no permission."))
            elif self.options:
                lines.append(tr("Choose an option or reply to this message. Work continues meanwhile."))
            else:
                lines.append(tr("Reply to this message. Work continues meanwhile."))
            text = "\n\n".join(lines)
        elif state == "answered":
            text = tr("✅ Reply received · {answer}", answer=_short(self.answer, 1400))
        elif state == "unconfirmed":
            text = tr("⚠️ Delivery of your reply was not confirmed. It was not repeated.")
        elif state == "closed":
            text = tr("Question closed without a reply · {title}", title=title)
        else:
            text = tr("The reply could not be sent. Check the current task.")
        return text, {"inline_keyboard": rows}


def async_cards(questions: object, text: str, boundary: int) -> list[QuestionCard]:
    cards = []
    if isinstance(questions, list):
        for question in questions:
            if not isinstance(question, dict):
                continue
            title = question.get("title")
            if not isinstance(title, str) or not title.strip():
                continue
            raw = question.get("options")
            options = ()
            if isinstance(raw, list):
                options = tuple(o.strip() for o in raw if isinstance(o, str) and o.strip())
            number = len(cards) + 1 if len(questions) > 1 else 0
            card = QuestionCard(title.strip(), options, boundary, number=number)
            # Never hide part of a choice behind a clickable, shortened permission.
            body, _ = card.render("open")
            if (len(options) > 12 or len(body.encode("utf-16-le")) > 7200
                    or title.strip() != _short(title.strip(), 1900)):
                return [QuestionCard(text or title, (), boundary, state="notice")]
            cards.append(card)
    if not cards and text.strip():
        cards.append(QuestionCard(text.strip(), (), boundary, state="notice"))
    return cards
