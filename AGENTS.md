# Project Instructions

## Product Identity

This project is a small Telegram gateway for remotely using native AI CLIs such as Codex, Claude Code, Grok, and Pi.

It is not a general agent platform and it is not a smaller OpenClaw. The native CLIs own model access, authentication, reasoning, tool use, permissions, context, and their native sessions. This project should only provide the thin control layer that Telegram needs: access control, session selection, input and attachment forwarding, streamed output, interruption, and reliable delivery.

The project should develop its own style around native CLI capabilities. OpenClaw and other systems may provide useful implementation lessons, but their architecture is reference material, not a target to reproduce.

## Core Engineering Principle

Build the smallest runnable end-to-end loop from mature capabilities first. Evolve the architecture only from real usage, observed failures, and stable boundaries.

Do not add complexity for hypothetical requirements. Do not present a temporary implementation as a permanent abstraction. Do not add technical spectacle or novelty for its own sake. Write only the clear, reliable, maintainable code required by the current feature.

## Decision Rules

Before adding a feature or abstraction, establish all of the following:

1. A current user workflow or observed failure requires it.
2. The gateway, rather than a native CLI or Telegram, is the correct owner.
3. The smallest implementation provides meaningful end-to-end value.
4. Its state, failure behavior, and deletion or rollback path are understood.
5. It can be tested without constructing a second platform around it.

If these conditions are not met, defer the work and record the concrete trigger that would justify revisiting it.

## Architecture Boundaries

- Keep one long-running gateway process unless a demonstrated reliability requirement demands another component.
- Prefer the Python standard library and the existing runtime. Add a dependency only when a mature library materially reduces correctness or maintenance risk.
- Keep Telegram transport concerns separate from CLI protocol parsing and persistent session state, but do not create layers that have only one trivial implementation.
- Prefer each CLI's structured, supported protocol. Use terminal emulation only when no stable structured interface exists.
- Represent backend differences explicitly and locally. Introduce a shared capability interface only after at least two implementations need the same stable contract.
- Let native CLIs own model routing, tool execution, context management, memory, skills, and provider authentication.
- Keep gateway-owned state small, bounded, inspectable, and recoverable. JSON is acceptable while it remains sufficient; migrate storage only for a demonstrated transactional or query need.
- Refactor code when a current change exposes duplication, unsafe coupling, or an unstable boundary. Do not refactor solely to make the architecture look more sophisticated.

## Reliability Rules

- Never automatically replay a CLI turn after output or external side effects may have occurred.
- Treat CLI execution and Telegram delivery as separate outcomes.
- Telegram updates from every entrance are dispatched one at a time. Run slow, self-contained work (uploads, native status probes, CLI listings, Pi compaction) on a worker thread, and never hold the state lock across network or subprocess waits, so `/interrupt` and other chats are never held up.
- Persist only the minimum state needed for user-visible recovery. Do not persist token-level streams or duplicate native CLI transcripts.
- Use atomic file replacement for persistent state and keep collections bounded.
- Make restart behavior explicit: resume only through a backend's supported native mechanism; otherwise report interruption instead of guessing.
- Keep Telegram update processing idempotent where duplicate delivery is plausible.
- A streaming preview may be best-effort. A completed answer must either be delivered or fail visibly and remain recoverable when that requirement is implemented.
- Do not use Telegram Rich Message Drafts for streaming: an interrupted draft cannot be finalized or removed by the gateway, leaving a permanent "loading" bubble that re-renders on every chat open. Edit only the active persistent segment; preserve sealed reading segments and keep them out of duplicate-card cleanup. Use native answer phases when available to separate progress from the final answer; Claude marks a message that ends in a tool call as narration (`stop_reason: tool_use`), and only that may be sealed during the run; the answer is named only by a `result` event, and one process emits another result for each added request it answers after its reply, so a message without a phase stays live until the process ends. Without phases the streamed text is the answer: keep one live card and finalize it in place, because sealing it into reading segments posts the answer twice.
- Never silently switch a user-selected CLI or model after a turn has started.

## Security Model

- Allowlisted Telegram users are trusted high-privilege operators because the CLIs run in bypass mode.
- Protect the bot token, Telegram account, operating-system account, and runtime directory as the real security boundary.
- Do not describe `ALLOWED_WORKDIRS` as a sandbox. It limits gateway-selected working directories and outbound files, not what bypassed CLIs can access.
- Validate callback ownership, local paths, attachment size, and destructive targets at the gateway boundary.
- Direct command extension manifests are trusted configuration, not user input, but their
  `command` names must not shadow built-in commands, and their `cwd` and artifacts are still
  subject to `ALLOWED_WORKDIRS` validation.
- An artifact over `TELEGRAM_MAX_FILE_BYTES` is never uploaded and never offered as a send
  button; it is reported as a local path instead. Do not add retry or chunking workarounds
  for the Bot API upload limit; raising it requires a self-hosted Local Bot API Server.
  `TELEGRAM_LOCAL_API_URL` explicitly selects a loopback server running with `--local`;
  it must share the gateway's absolute filesystem paths. Local uploads pass file URIs instead
  of buffering large files, and local `getFile` paths are copied with the same size checks.
  Never switch a live bot to this endpoint before its cloud `logOut` and an idle gateway.
- Never log tokens, credentials, raw environment files, or unnecessary conversation contents.
- For provider-policy reviews, verify current terms for the exact authentication route and usage pattern. A documented CLI flag alone does not establish permission for a gateway; distinguish billing restrictions, account enforcement, and credential sharing.

## Implementation Style

- Prefer straightforward data structures, explicit control flow, and descriptive names.
- Keep changes narrow. Preserve existing behavior unless the task explicitly changes it.
- Avoid speculative registries, plugin systems, generic workflow engines, event buses, dependency injection frameworks, and distributed components.
- Avoid broad configuration surfaces. Add a setting only when users need to choose between valid behaviors.
- Keep user-facing Telegram messages concise and actionable.
- Write user-facing text in English and pass it through `tr()` (mark constants with `N_()`), with its Chinese in `i18n.py`; `tests/test_i18n.py` fails on a missing or stale entry. `GATEWAY_LANGUAGE` picks the language. Logs, comments and prompts sent to CLIs are English only. Bundled extensions follow `TG_LANGUAGE` the same way.
- Comments should explain non-obvious constraints or failure semantics, not restate the code.
- Temporary compatibility code must be labeled by its concrete removal condition.

## Testing and Verification

- Add or update focused tests for every behavior change and regression.
- Prefer tests at stable boundaries: Telegram request payloads, backend event parsing, session state transitions, path validation, queue behavior, and restart recovery.
- Run the smallest relevant tests while iterating, then run the full suite before handoff.
- For changes to a real CLI integration, perform a bounded smoke test when it can be done without exposing credentials or modifying unrelated user state.
- Do not claim durability, resume support, isolation, or delivery guarantees beyond what was actually tested.

## Scope Guidance

Features that fit this project when there is a concrete need include:

- reliable switching among native CLI sessions;
- forwarding text, images, and files;
- streaming meaningful progress and final responses;
- interruption and backend-supported steering;
- small, visible task queues;
- bounded restart and delivery recovery;
- concise health and diagnostic information;
- locally installed direct command extensions for deterministic, non-AI operator tasks;
- optional voice-note transcription or speech output through a narrow adapter.

Features that are out of scope without a new, concrete requirement include:

- a model-provider abstraction owned by the gateway;
- a plugin marketplace or general plugin runtime, including extension hot reload, extension-owned
  persistent state, inter-extension communication, and arbitrary extension-defined Telegram UI;
- a gateway-owned agent, memory, skill, or tool platform;
- multi-agent orchestration, workboards, workflow engines, or cloud-worker fleets;
- a web control plane, telemetry platform, or distributed node system;
- automatic cross-CLI failover or replay;
- features copied from OpenClaw only for architectural similarity.

## Direct Command Extensions

A direct command extension is a directory with a `manifest.json` plus an executable entry
point. When its command is invoked, the gateway spawns that local process directly. No AI CLI
runs, no conversation turn is created, and no model context or token is consumed.

This is deliberately **not** the plugin system the Architecture Boundaries and Scope Guidance
sections reject. The justification required by Decision Rules:

1. **Workflow.** Deterministic operator tasks (download a video, fetch a status) must not burn
   tokens, pollute CLI context, or depend on a model deciding to call a tool.
2. **Ownership.** The gateway already owns the Telegram boundary and local process lifecycle.
   A manifest plus one `subprocess.Popen` adds no new runtime ownership: no daemon, no IPC, no
   plugin marketplace, no DSL, no inter-plugin communication, no plugin-owned state.
3. **Smallest implementation.** One manifest parser, one runner, and reuse of the existing
   artifact validation and send-button path. Standard library only.
4. **State and failure.** Deleting the directory uninstalls the extension. Timeouts kill the
   process group. Nothing new is persisted. A manifest that fails validation is skipped with a
   warning and cannot break gateway startup.
5. **Testability.** Covered by `tests/test_commands.py` and `tests/test_app_commands.py` using
   local scripts, with no second platform to stand up.

The extension contract is intentionally narrow, and these stay out of scope: plugin hot reload,
a plugin marketplace, inter-plugin communication, plugin-owned persistent state, arbitrary
plugin-defined Telegram UI, and any AI orchestration driven by a plugin.

The user-requested PanSou category and paging controls are a narrow exception to the original
text-only result contract. An opt-in `result_view: paged` command may emit one bounded
`@@RESULTS` list. The gateway owns the buttons, callback validation and ephemeral cache;
extensions provide data, never callback code or arbitrary keyboard definitions. Limit each
list to 1,000 items and 1 MiB, keep at most 32 views for one hour, and bind every callback to
the original user, chat, bot and message. A restart expires these views. Paging must edit the
same card without another command process, search request or AI call. This does not authorize
extension-owned persistence or a general UI/plugin platform.

The bundled `extensions/bilibili` proves the contract end to end. Its constraints are
documented there and must not be re-derived: `api.bilibili.com` rejects browser-like user
agents with HTTP 412 while the media CDNs reject generic clients with 403, so one
non-browser user agent is used for both; `fnval` must have every bit set (4048); and
`playurl` requires `cid`. Keep credentials inside the extension directory, never in `.env`.

Extension processes run with the gateway's operating-system permissions, exactly like the
bypass-mode CLIs. The gateway guarantees only three things: `exec` is an argv array executed
without a shell, `cwd` and outbound artifact paths must stay inside `ALLOWED_WORKDIRS`, and a
run past `timeout_seconds` is terminated. There is no sandbox and none should be implied.

## Change Discipline

When proposing the next step, start from the current working loop and identify the smallest missing behavior that users can exercise immediately. State why it belongs in the gateway, what failure it fixes, and what is deliberately left out.

When evidence later contradicts these instructions, update this file explicitly as part of the same change. Do not silently grow the architecture around an obsolete assumption.

## Media generation phases

When the user prioritizes proving a generation pipeline, produce and deliver the complete draft set first, with known defects marked. Do not let repeated per-shot quality re-renders delay that first complete delivery. Start a quality pass only when it is part of the current user priority or has a stated bounded iteration budget.
