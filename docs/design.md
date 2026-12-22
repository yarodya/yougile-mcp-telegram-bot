# MVP design and implementation plan

The SQLite journal admits one active request per Telegram user. When fresh material arrives,
the journal remembers the first unconfirmed message and the previous text length.
Until the owner chooses to combine or restart, neither version can be submitted.
Restart cancels the old request and transfers only fresh material to its replacement
in one transaction. Original files keep their paths. One album stays together.
An explicit request for more context preselects append for the next message or album.
Only the owner's current button can queue work. For team users, local ranking and a bounded
Mini query precede drafting. A match requires an explicit choice of destination. Public users
skip internal search. A comment uses the original transcript and attachments. Only a new card
uses Astra. Telegram shows a linked task key, title and column for matches and confirmed writes.
History and late image prompts reuse the saved snapshot. The task URL is stored separately
for recovery if readback fails. No generated preview is sent.
Required sticker values come from the board catalog. Missing values are selected by the owner.
The service verifies writes via MCP and uploads originals via REST.

No web admin, Backlog scan, automatic writes, VPS access during implementation,
commits/push without a separate request. Admin ID is configured, initial value set in the operator .env.

Sources inspected: npvpn/telegram_bot task-writing SKILL.md, linked convention at f4fe91ef,
product context references; stack in pyproject.toml. Deployment reference: yarodya/rodya-ru deploy.yml
(self-hosted runner, rsync, startup verification). Public example rules are independently authored;
private rules and access details are not distributed.

Modules: settings → SQLite journal → audio cleanup → MCP transport/contract → OpenAI API planner → confirmation service → Telegram polling. Plans run one at a time. Telegram
updates are handled sequentially; callback state transitions are additionally guarded in SQLite.
The language model receives data without tools. The application owns all external writes and exact payloads.
Only allowlisted users and the admin can search internal tasks. Public intake can create new tasks and add images to its own creations. For internal search, Inbox is fetched with all authors and explicit pagination; incomplete reads fail closed. Linked tasks
may be followed but other columns are never enumerated. Recheck before writing detects concurrent
manual changes. On ambiguous external write the state is uncertain; no automatic retry.

Persistent volume: SQLite, pending confirmations, request identity, and heartbeat.
Rules: external mount :ro, host-only git pull --ff-only, SHA256 recorded per proposal. Missing private
rules never fall back to the public example. Rules updates during planning invalidate the plan.

Implementation checks: pytest with fake MCP and OpenAI API boundaries, ruff, shell syntax, Compose config,
Docker build if the local daemon is available. Real MCP schemas/auth, transcription, Telegram actions
and closed-laptop acceptance require operator-supplied .env and are a separate smoke test. No real
cards are created as tests. `doctor` is read-only and detects contract mismatch before startup.

## Authentication

Drafting and optional audio use the same server API project. No local login, CLI, shell or
model tool access is required. The planner reads the Inbox and explicitly linked tasks,
ranks candidates locally and sends up to eight excerpts to the search model. It checks
the returned indices before displaying up to five links. Only the original request, rules,
images and catalog states reach the drafting model. Both stages use image previews and
store=false. The cache boundary precedes variable input.

## Reporting

Each API attempt has a local usage record, including failures. An independent coroutine
sends the previous Moscow day's aggregate at 00:05. The recipient list is separate from
search permissions. A delivery receipt is keyed by date and recipient.
