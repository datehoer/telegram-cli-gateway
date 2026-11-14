# PanSou direct command

`/pansou <keywords>` searches the local PanSou container and returns share titles,
links and extraction codes. It makes no AI call and creates no CLI conversation.
The existing Telegram user allowlist still applies.

Examples:

```text
/pansou 红楼梦
/pansou 红楼梦 --type quark --limit 5
/pansou --status
```

Results open in a single card with drive-category buttons, counts, a page indicator,
and previous/next controls. Pages default to five shares; `--limit` sets the page
size from 1 to 20, with shorter pages when long links need more space. Switching
category resets to its first page. `--type` chooses the initial category while
keeping the other categories available.

The gateway retains the bounded search snapshot for one hour (up to 32 cards).
Paging and category changes edit that card without another API search or process.
The buttons belong to the original user, chat, bot and message. A restart or cache
eviction expires old controls and asks the user to search again. The snapshot holds
at most 1,000 links and 1 MiB; if truncated, the card says to narrow the search.

Drive groups are interleaved, duplicate links are removed, and malformed links are
skipped. PanSou supplies the ranking and link metadata; this command does not
validate the shares or download their contents. Slow sources can add results to
the server cache after the captured search; run the command again to refresh them.

The gateway passes the entire query in `TG_RAW_ARGS`; its first argument is not
included in the child process's argv. This extension therefore reads that variable
first and supports ordinary command-line argv for local verification. With
`TG_RESULT_VIEW=paged` it emits the gateway's `@@RESULTS` data packet; otherwise
it prints a compact text result for command-line use. Keywords need no shell
quoting, and no shell commands are executed.

## Local configuration

`config.json` beside `main.py` holds `base_url`, `username` and `password`.
Its permissions must be `0600`, and it is excluded from Git. The API address must
be HTTP on loopback. HTTP environment proxies and redirects are disabled so local
credentials cannot be forwarded to an external endpoint. Tokens are obtained for
each invocation and are never persisted or printed.

The container is managed from `/srv/projects/pansou-deploy/compose.yaml`:

- One pinned `pansou-web` image provides the API and bundled web UI.
- CPU limit: 1 CPU; memory and combined memory/swap limits: 1 GiB.
- Published address: `127.0.0.1:18088`, with authentication enabled.
- Cache and logs persist under that directory's `data/` folder.
- The web UI has no public reverse-proxy route.

Search responses may be wrapped in `{code, data}` even though the API documentation
also shows a bare result object. Damaged UTF-8 title characters are replaced without
discarding otherwise usable links. Responses are bounded to 8 MiB.

New extensions require a gateway restart. Restart only after active CLI turns and
the final Telegram reply have finished; an unreadable state file must never count
as idle. Remove this extension directory and restart to uninstall. The PanSou
container can be stopped separately with `docker compose down` in its deployment
directory; this preserves its bind-mounted data.
