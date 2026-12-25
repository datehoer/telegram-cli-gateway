#!/usr/bin/env python3
"""Query the local authenticated PanSou API through the direct-command contract."""

from __future__ import annotations

import argparse
import html
import itertools
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

CONFIG = Path(__file__).with_name("config.json")
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_MESSAGE_CHARS = 2400
DISKS = {
    "quark": "夸克", "baidu": "百度", "aliyun": "阿里", "123": "123",
    "115": "115", "uc": "UC", "xunlei": "迅雷", "tianyi": "天翼",
    "mobile": "移动", "guangya": "光鸭", "pikpak": "PikPak",
    "magnet": "磁力", "ed2k": "电驴", "others": "其他", "other": "其他",
}


def tr(english: str, chinese: str) -> str:
    return chinese if os.environ.get("TG_LANGUAGE") == "zh" else english


class SearchError(Exception):
    """An error whose message is safe to show in a Telegram command card."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self, config: dict):
        self.base = config.get("base_url", "http://127.0.0.1:18088").rstrip("/")
        parsed = urllib.parse.urlsplit(self.base)
        if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
                or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment):
            raise SearchError(tr("PanSou must use a loopback API address.", "PanSou 必须使用本机 API 地址。"))
        self.username = config.get("username")
        self.password = config.get("password")
        if not isinstance(self.username, str) or not isinstance(self.password, str):
            raise SearchError(tr("PanSou credentials are not configured.", "PanSou 登录配置不完整。"))
        # Local credentials must not pass through a gateway-wide HTTP proxy or redirect.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def request(self, path: str, payload: dict | None = None, token: str = "") -> dict:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
        request = urllib.request.Request(self.base + path, data=data, headers=headers)
        try:
            with self.opener.open(request, timeout=45 if path == "/api/search" else 5) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as error:
            error.close()
            raise SearchError(tr("PanSou request failed (HTTP {code}).", "PanSou 请求失败（HTTP {code}）。").format(code=error.code)) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise SearchError(tr("Cannot reach PanSou; try again shortly.", "暂时无法连接 PanSou，请稍后重试。")) from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise SearchError(tr("Too many results; use more specific keywords.", "结果过多，请使用更具体的关键词。"))
        try:
            # Some upstream titles contain invalid UTF-8. Preserve usable shares instead
            # of rejecting the entire response because of a damaged title character.
            value = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            raise SearchError(tr("PanSou returned an invalid response.", "PanSou 返回的数据格式异常。")) from None
        if not isinstance(value, dict) or value.get("code") not in {None, 0, 200}:
            raise SearchError(tr("PanSou returned an API error.", "PanSou 服务返回了错误。"))
        value = value.get("data", value)
        if not isinstance(value, dict):
            raise SearchError(tr("PanSou returned an invalid response.", "PanSou 返回的数据格式异常。"))
        return value

    def search(self, keyword: str, disk: str | None = None) -> dict:
        login = self.request("/api/auth/login", {"username": self.username, "password": self.password})
        token = login.get("token")
        if not isinstance(token, str) or not token:
            raise SearchError(tr("PanSou login failed.", "PanSou 登录失败。"))
        payload = {"kw": keyword, "res": "merge", "src": "all"}
        if disk:
            payload["cloud_types"] = [disk]
        return self.request("/api/search", payload, token)


def display_text(value: object, limit: int = 90) -> str:
    if not isinstance(value, str):
        return ""
    text = html.unescape(value)
    text = re.sub(r"https?://\S+", "", text)
    text = " ".join(text.split())
    text = re.sub(r"[\x00-\x1f\x7f]", "", text)
    # The gateway scans output for local artifact paths; upstream titles are untrusted.
    text = text.replace("/srv/projects", "／srv/projects")
    return text if len(text) <= limit else text[:limit - 1] + "…"


def usable_url(value: object) -> bool:
    if not isinstance(value, str) or not value or len(value) > 1500:
        return False
    if any(c.isspace() or ord(c) < 32 for c in value) or "/srv/projects" in value:
        return False
    try:
        parsed = urllib.parse.urlsplit(value)
        if parsed.scheme in {"http", "https"}:
            return bool(parsed.hostname) and parsed.username is None and parsed.password is None
        return parsed.scheme in {"magnet", "ed2k"}
    except ValueError:
        return False


def render_results(keyword: str, data: dict, limit: int, disk: str | None = None) -> str:
    merged = data.get("merged_by_type")
    if merged is None and data.get("total") == 0:
        merged = {}
    if not isinstance(merged, dict):
        raise SearchError(tr("PanSou returned no result groups.", "PanSou 返回的结果缺少网盘分类。"))
    groups = []
    for name in dict.fromkeys([*DISKS, *merged]):
        items = merged.get(name)
        if (disk is None or disk == name) and isinstance(items, list):
            groups.append([(name, item) for item in items if isinstance(item, dict)])
    seen = set()
    blocks = []
    # Interleave disk types so a large Quark group does not hide every other drive.
    for row in itertools.zip_longest(*groups):
        for pair in row:
            if pair is None:
                continue
            name, item = pair
            url = item.get("url")
            if not usable_url(url) or url in seen:
                continue
            seen.add(url)
            title = display_text(item.get("note")) or display_text(keyword)
            label = DISKS.get(name, name) if os.environ.get("TG_LANGUAGE") == "zh" else name
            block = f"{len(blocks) + 1}. [{label}] {title}\n{url}"
            password = display_text(item.get("password"), 40)
            if password:
                block += "\n" + tr("Code: ", "提取码：") + password
            if len("\n\n".join([*blocks, block])) + 220 > MAX_MESSAGE_CHARS:
                continue
            blocks.append(block)
            if len(blocks) >= limit:
                break
        if len(blocks) >= limit:
            break
    if not blocks:
        return tr("No shares found for “{keyword}”. Slow sources may still be updating; try again shortly.",
                  "没有找到“{keyword}”的分享。慢速来源可能仍在补齐，可以稍后重搜。").format(keyword=display_text(keyword))
    total = data.get("total", len(seen))
    header = tr("Search: {keyword}\nReturned {total} matches; showing {shown}.",
                "搜索：{keyword}\n服务返回 {total} 条，显示 {shown} 条。").format(
                    keyword=display_text(keyword), total=total, shown=len(blocks))
    return header + "\n\n" + "\n\n".join(blocks)


def paged_results(keyword: str, data: dict, page_size: int, disk: str | None) -> dict:
    merged = data.get("merged_by_type")
    if merged is None and data.get("total") == 0:
        merged = {}
    if not isinstance(merged, dict):
        raise SearchError(tr("PanSou returned no result groups.", "PanSou 返回的结果缺少网盘分类。"))
    groups = [[(name, item) for item in merged.get(name, []) if isinstance(item, dict)]
              for name in dict.fromkeys([*DISKS, *merged]) if isinstance(merged.get(name), list)]
    items, labels, seen, size = [], {}, set(), 0
    truncated = False
    for pair in itertools.chain.from_iterable(itertools.zip_longest(*groups)):
        if pair is None:
            continue
        name, item = pair
        name = "others" if name == "other" else name
        if not re.fullmatch(r"[a-z0-9_]{1,24}", name):
            continue
        url = item.get("url")
        if not usable_url(url) or url in seen or (name not in labels and len(labels) >= 16):
            continue
        row = {"category": name, "title": display_text(item.get("note")) or display_text(keyword),
               "url": url, "password": display_text(item.get("password"), 40)}
        row_size = len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode()) + 1
        if len(items) >= 1000 or size + row_size > 1024 * 1024 - 4096:
            truncated = True
            break
        seen.add(url)
        items.append(row)
        size += row_size
        labels[name] = DISKS.get(name, name) if os.environ.get("TG_LANGUAGE") == "zh" else name
    return {"title": keyword, "items": items, "category_labels": labels, "page_size": page_size,
            "initial_category": "others" if disk == "other" else disk or "", "truncated": truncated}


def parse_args(raw: str):
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    parser.add_argument("--type")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--status", action="store_true")
    parser.add_argument("keywords", nargs="*")
    try:
        args, unknown = parser.parse_known_args(raw.split())
    except argparse.ArgumentError:
        raise SearchError(tr("Invalid options. Use /pansou --help.", "参数不正确，请使用 /pansou --help 查看用法。")) from None
    if unknown or not 1 <= args.limit <= 20 or (args.type is not None and args.type not in DISKS):
        raise SearchError(tr("Invalid options. Use /pansou --help.", "参数不正确，请使用 /pansou --help 查看用法。"))
    args.keyword = " ".join(args.keywords)
    if (not args.keyword and not args.status) or len(args.keyword) > 200:
        raise SearchError(tr("Provide keywords of at most 200 characters.", "请输入关键词，最长 200 个字符。"))
    return args


def main(argv: list[str] | None = None) -> int:
    raw = os.environ.get("TG_RAW_ARGS")
    if raw is None:
        raw = " ".join(sys.argv[1:] if argv is None else argv)
    if not raw.strip() or raw.strip() in {"--help", "-h"}:
        print(tr(
            "/pansou <keywords> [--type quark] [--limit 5]\n/pansou --status\nDrive types: " + ", ".join(DISKS),
            "/pansou <关键词> [--type quark] [--limit 5]\n/pansou --status 查看服务状态\n网盘类型：" + "、".join(f"{key}（{value}）" for key, value in DISKS.items())))
        return 0
    try:
        args = parse_args(raw)
        try:
            config = json.loads(CONFIG.read_text())
        except (OSError, ValueError):
            raise SearchError(tr("PanSou is not configured; contact the operator.", "PanSou 尚未配置，请联系管理员。")) from None
        if not isinstance(config, dict):
            raise SearchError(tr("PanSou configuration is invalid.", "PanSou 配置格式异常。"))
        client = Client(config)
        if args.status:
            health = client.request("/api/health")
            reachable = (health.get("tg") or {}).get("reachable", False)
            print(tr("PanSou: {status}\nPlugins: {plugins}; channels: {channels}\nTelegram sources reachable: {tg}",
                     "PanSou：{status}\n插件：{plugins} 个；频道：{channels} 个\nTelegram 数据源可达：{tg}").format(
                         status=health.get("status", "unknown"), plugins=health.get("plugin_count", 0),
                         channels=health.get("channels_count", 0), tg=tr("yes", "是") if reachable else tr("no", "否")))
        else:
            print("@@PROGRESS " + tr("Searching cloud-drive sources…", "正在搜索网盘分享…"), flush=True)
            if os.environ.get("TG_RESULT_VIEW") == "paged":
                data = paged_results(args.keyword, client.search(args.keyword), args.limit, args.type)
                print("@@RESULTS " + json.dumps(data, ensure_ascii=False, separators=(",", ":")))
            else:
                print(render_results(args.keyword, client.search(args.keyword, args.type), args.limit, args.type))
        return 0
    except SearchError as error:
        print(str(error))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
