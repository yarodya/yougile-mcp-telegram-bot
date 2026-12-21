# MVP design and implementation plan

Approved scope: text / Telegram voice / audio → OpenAI transcription → OpenAI Responses API with the
original mounted task-writing skill → official server MCP YouGile → proposal → explicit Telegram
confirmation → create in Inbox OR one comment on a selected task → link.
New cards require approved Project, Parent and Источник states from the board catalog.
The writer verifies them via MCP. Only confirmed images use REST to upload originals before creating
the description. The planner receives previews and has no REST key.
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
uses the search model to select up to five matches by number, and gives the drafting model
only the selected cards, rules, classification options and original request. Both stages receive
image previews and use store=false. Candidate IDs are checked against the shortlist before confirmation.
