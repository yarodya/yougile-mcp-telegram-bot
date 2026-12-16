# Official YouGile MCP contract

Verified read-only against the official server on 2026-11-27. Exact input schemas are
in tests/fixtures/yougile_tools.json; they contain no company or task records.

- search_tasks: projectId/columnId scope, all unused filters explicitly null,
  nextCursor pagination, items records with technical id and human-readable taskId.
- get_task_data: id and cursor; full record is under taskFullInfo. Task chat pagination
  is independent of the complete task description and not used to claim Inbox coverage.
- manage_tasks: exactly one task with id=null and the approved title/description/column;
  color=primary, complete=null, archived=null. Parse createdTasks, updatedTasks and errors;
  read the resulting card after creation. Never retry an ambiguous write.
- send_chat_message: chatId, approved plain text, textHtml=null, attachmentUrls=null.
  Require a nonempty messageId as confirmation.
- get_project_tree: used by doctor when target IDs are not configured.

Live verification read Inbox, one full card and the project tree via an already authenticated
Codex MCP client. The revised adapter and doctor parsed these real responses. No live writes
were performed; write payloads were validated against actual server schemas and fake responses
in regression tests. These checks do not prove a live create/comment cycle or model quality.

Startup and diagnostics have bounded MCP requests. Doctor exits outside all async MCP contexts,
so a missing tool no longer becomes SystemExit inside an AnyIO ExceptionGroup. Error reporting
unwraps grouped network failures without printing credentials or response bodies.

No OAuth credentials were copied into the bot. Production still uses its separately provisioned
YOUGILE_MCP_TOKEN. The app-server protocol was used only as a local authenticated test client;
it is not a new runtime dependency of the Telegram bot.

Codex has explicit chatgpt and api_key modes. In chatgpt mode, API credential variables
are removed and forced_login_method=chatgpt is set. In api_key mode, the configured
OpenAI key is passed as CODEX_API_KEY. Device login, status and planning share the same
/data/codex volume directory, with file-based credential storage. No developer account
credentials are copied into the container. Audio API transcription is disabled by default.

## NPVPN-2557

- Read list_stickers on the Inbox board, including all availableStickers pages.
  The board ID comes from Inbox records or the project tree for an empty Inbox.
- Revalidate the catalog before creating a card. For each approved state call
  set_sticker with the technical task ID, stickerId and value. Require result=ok
  and check taskFullInfo.stickers after the writes. Parent is a sticker, independent
  of parentTaskIds. Existing tasks retain their classification.
- Telegram originals first use a separate
  [YouGile REST API](https://ru.yougile.com/api/) key for POST /api-v2/upload-file
  and GET/PUT /api-v2/tasks/{id}. Check the uploaded bytes without forwarding
  credentials to the file host. PUT only the description and verify image sources.
- If description delivery fails, recheck the project and send_chat_message with
  attachmentUrls for the same task. Reuse verified URLs or batch inline originals
  within the tool limit. Require messageId for each batch. Never retry task creation.
