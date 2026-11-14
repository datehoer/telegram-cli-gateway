"""Bounded result lists; the gateway owns their category and paging controls."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from .i18n import tr

RESULTS_PREFIX = "@@RESULTS "
MAX_RESULTS_BYTES = 1024 * 1024
MAX_RESULT_ITEMS = 1000
MAX_RESULT_CATEGORIES = 16
MAX_RESULT_MESSAGE_UNITS = 2400
RESULT_VIEW_TTL = 3600
MAX_RESULT_VIEWS = 32


def _text(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    value = value.encode("utf-8", errors="replace").decode("utf-8")
    value = " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", value).split())
    # Upstream metadata is text, not Markdown or local artifact output.
    value = value.translate(str.maketrans("`*_[<>]", "′＊＿［‹›］"))
    return value[:limit]


def _usable_url(value: object) -> bool:
    if not isinstance(value, str) or not 1 <= len(value) <= 1500:
        return False
    if any(c.isspace() or ord(c) < 32 or c in "`<>[]" for c in value):
        return False
    try:
        value.encode("utf-8")
        parsed = urlsplit(value)
        if parsed.scheme in {"http", "https"}:
            return bool(parsed.hostname) and parsed.username is None and parsed.password is None
        return parsed.scheme in {"magnet", "ed2k"}
    except (ValueError, UnicodeError):
        return False


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


@dataclass(frozen=True)
class ResultItem:
    category: str
    title: str
    url: str
    password: str = ""


@dataclass(frozen=True)
class CommandResults:
    title: str
    items: tuple[ResultItem, ...]
    labels: dict[str, str]
    page_size: int = 5
    initial_category: str = ""
    truncated: bool = False

    @classmethod
    def from_json(cls, text: str) -> CommandResults:
        if len(text.encode("utf-8")) > MAX_RESULTS_BYTES:
            raise ValueError("result payload exceeds the byte limit")
        value = json.loads(text)
        if not isinstance(value, dict):
            raise ValueError("results must be an object")
        rows, labels = value.get("items"), value.get("category_labels", {})
        if not isinstance(rows, list) or len(rows) > MAX_RESULT_ITEMS:
            raise ValueError("invalid result item list")
        if not isinstance(labels, dict) or len(labels) > MAX_RESULT_CATEGORIES:
            raise ValueError("invalid result categories")
        page_size = value.get("page_size", 5)
        if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 20:
            raise ValueError("invalid result page size")
        items, seen, categories = [], set(), set()
        for row in rows:
            if not isinstance(row, dict) or not _usable_url(row.get("url")):
                continue
            category = row.get("category")
            if not isinstance(category, str) or not re.fullmatch(r"[a-z0-9_]{1,24}", category):
                continue
            if row["url"] in seen:
                continue
            seen.add(row["url"])
            categories.add(category)
            if len(categories) > MAX_RESULT_CATEGORIES:
                raise ValueError("too many result categories")
            items.append(ResultItem(category, _text(row.get("title"), 120), row["url"],
                                    _text(row.get("password"), 40)))
        return cls(
            title=_text(value.get("title"), 120), items=tuple(items),
            labels={name: _text(labels.get(name), 32) or name for name in categories},
            page_size=page_size, initial_category=value.get("initial_category", ""),
            truncated=value.get("truncated") is True,
        )

    @property
    def categories(self) -> tuple[str, ...]:
        return ("", *dict.fromkeys(item.category for item in self.items))

    @property
    def initial_index(self) -> int:
        return self.categories.index(self.initial_category) if self.initial_category in self.categories else 0

    def _pages(self, category: str) -> list[list[str]]:
        pages: list[list[str]] = [[]]
        rows = [item for item in self.items if not category or item.category == category]
        for number, item in enumerate(rows, 1):
            text = f"{number}. [{self.labels[item.category]}] {item.title}\n{item.url}"
            if item.password:
                text += "\n" + tr("Code: {code}", code=item.password)
            if pages[-1] and (len(pages[-1]) >= self.page_size
                             or _units("\n\n".join([*pages[-1], text])) > MAX_RESULT_MESSAGE_UNITS - 400):
                pages.append([])
            pages[-1].append(text)
        return pages

    def render(self, token: str, category_index: int, page: int) -> tuple[str, dict | None]:
        categories = self.categories
        if not 0 <= category_index < len(categories):
            raise ValueError("invalid result category")
        category = categories[category_index]
        pages = self._pages(category)
        if not 0 <= page < len(pages):
            raise ValueError("invalid result page")
        if not self.items:
            return tr("No results for “{title}”.", title=self.title), None
        count = sum(not category or item.category == category for item in self.items)
        label = self.labels[category] if category else tr("All")
        heading = tr("Search: {title}", title=self.title)
        heading += "\n" + tr("{category} · {count} links · Page {page}/{pages}",
                              category=label, count=count, page=page + 1, pages=len(pages))
        text = heading + "\n\n" + "\n\n".join(pages[page])
        if self.truncated:
            text += "\n\n" + tr("First {count} results loaded; narrow your search for more.", count=len(self.items))
        buttons = []
        for index, name in enumerate(categories):
            total = sum(item.category == name for item in self.items) if name else len(self.items)
            title = self.labels[name] if name else tr("All")
            selected = "✓ " if category_index == index else ""
            buttons.append({"text": f"{selected}{title} ({total})",
                            "callback_data": f"results:{token}:{index}:0"})
        keyboard = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
        navigation = []
        if page:
            navigation.append({"text": tr("‹ Previous"), "callback_data": f"results:{token}:{category_index}:{page - 1}"})
        navigation.append({"text": f"{page + 1}/{len(pages)}", "callback_data": f"results:{token}:{category_index}:{page}"})
        if page + 1 < len(pages):
            navigation.append({"text": tr("Next ›"), "callback_data": f"results:{token}:{category_index}:{page + 1}"})
        keyboard.append(navigation)
        return text, {"inline_keyboard": keyboard}


@dataclass
class CommandResultView:
    results: CommandResults
    command: str
    chat_id: int
    user_id: int
    bot_key: str
    message_id: int | None
    rich_mode: bool
    created_at: float
    category: int = 0
    page: int = 0
    revision: int = 0
    pending: bool = False
