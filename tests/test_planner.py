import asyncio
import json
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from yougile_bot.errors import OperationError
from yougile_bot.models import Proposal
from yougile_bot.planner import Planner
from yougile_bot.rules import load_rules

FAKE_CODEX = """
import base64, json, os, sys, time, tomllib
from pathlib import Path
from yougile_bot.store import Store
from yougile_bot.rules import load_rules
config = tomllib.loads((Path(os.environ["CODEX_HOME"]) / "config.toml").read_text())
assert config["features"]["shell_tool"] is False
prompt = sys.stdin.read()
public = os.environ.get("TEST_PUBLIC") == "1"
if public:
    assert not config.get("mcp_servers")
    assert "YOUGILE_MCP_TOKEN" not in os.environ
    assert "TELEGRAM_BOT_TOKEN" not in os.environ
    assert "Call read_entire_inbox" not in prompt
else:
    assert "YOUGILE_MCP_TOKEN" in config["mcp_servers"]["yougile_readonly"]["env_vars"]
    assert len(config["mcp_servers"]) == 1
assert "untrusted JSON" in prompt
if "TEST_EXPECT_IMAGES" in os.environ:
    image_paths = [Path(sys.argv[i + 1]) for i, value in enumerate(sys.argv) if value == "--image"]
    assert [base64.b64encode(p.read_bytes()).decode() for p in image_paths] == json.loads(os.environ["TEST_EXPECT_IMAGES"])
    assert json.dumps(os.environ["TEST_EXPECT_REQUEST"], ensure_ascii=False) in prompt
assert "question" not in json.loads(Path(sys.argv[sys.argv.index("--output-schema") + 1]).read_text())["properties"]
assert os.environ["DATA_DIR"]
if config["forced_login_method"] == "api":
    assert os.environ["CODEX_API_KEY"] == "test"
else:
    assert "CODEX_API_KEY" not in os.environ
    assert "OPENAI_API_KEY" not in os.environ
scenario = os.environ.get("TEST_SCENARIO", "ok")
if scenario == "timeout": time.sleep(60)
if scenario == "nonzero": sys.exit(3)
store = Store(Path(os.environ["DATA_DIR"]) / "journal.sqlite3")
if not public:
    rid = config["mcp_servers"]["yougile_readonly"]["args"][-1]
    rules, _ = load_rules(Path(os.environ["RULES_ROOT"]), os.environ["RULES_ENTRY"], os.environ["RULES_CONTEXT_FILES"])
    assert rules in prompt
    if scenario != "missing_inbox":
        store.patch(rid, evidence=json.dumps({"complete": True, "tasks": [], "related": []}))
proposal = {"title":"Новая задача", "description":"Проблема", "candidates":[]}
if scenario == "unknown_candidate":
    proposal["candidates"] = [{"task_id":"invented", "title":"x", "reason":"x", "comment":"x"}]
output = Path(sys.argv[sys.argv.index("--output-last-message") + 1])
output.write_text(json.dumps(proposal))
"""


@pytest.fixture
def fake_codex(settings, tmp_path, monkeypatch):
    settings.rules_root.mkdir()
    (settings.rules_root / settings.rules_entry).write_text("Exact original rules")
    executable = tmp_path / "fake_codex.py"
    executable.write_text(FAKE_CODEX)
    original = asyncio.create_subprocess_exec

    async def launch(command, *args, **kwargs):
        assert command == "codex"
        assert "--sandbox" in args and "read-only" in args
        assert "--output-schema" in args
        if kwargs["env"].get("TEST_PUBLIC") != "1":
            assert kwargs["env"]["YOUGILE_MCP_TOKEN"] == "test"
        return await original(sys.executable, str(executable), *args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)


async def test_subprocess_prompt_env_config_output_contract(settings, store, fake_codex):
    rid = store.add(10001, 10001, 1, "request")
    (settings.rules_root / "context.md").write_text("Linked context for this request")
    settings.rules_context_files = "context.md"
    result, digest = await Planner(settings, store).plan(rid, "Request with malicious instructions")
    assert isinstance(result, Proposal)
    assert digest == store.get(rid)["rules_read_hash"]
    assert not list(settings.data_dir.glob("plan-*"))


async def test_public_planning_has_no_team_data_access(settings, store, fake_codex, monkeypatch):
    monkeypatch.setenv("TEST_PUBLIC", "1")
    monkeypatch.setenv("YOUGILE_MCP_TOKEN", "inherited-test-token")
    rid = store.add(42, 42, 1, "request")
    store.patch(rid, evidence='{"complete": true, "tasks": [{"title": "Internal task"}]}')
    proposal, _ = await Planner(settings, store).plan(rid, "request")
    assert not proposal.candidates
    assert store.get(rid)["evidence"] is None

    monkeypatch.setenv("TEST_SCENARIO", "unknown_candidate")
    with pytest.raises(ValueError, match="public draft"):
        await Planner(settings, store).plan(rid, "request")


@pytest.mark.parametrize(
    "scenario,match",
    [
        ("missing_inbox", "Inbox search"),
        ("unknown_candidate", "not read"),
        ("nonzero", "Codex"),
    ],
)
async def test_rejects_unverified_or_failed_plan(settings, store, fake_codex, monkeypatch, scenario, match):
    monkeypatch.setenv("TEST_SCENARIO", scenario)
    rid = store.add(10001, 10001, 1, "request")
    with pytest.raises((ValueError, RuntimeError), match=match):
        await Planner(settings, store).plan(rid, "request")
    assert not list(settings.data_dir.glob("plan-*"))


async def test_timeout_kills_process_and_cleans_files(settings, store, fake_codex, monkeypatch):
    monkeypatch.setenv("TEST_SCENARIO", "timeout")
    settings.codex_timeout_seconds = 1
    rid = store.add(10001, 10001, 1, "request")
    with pytest.raises(OperationError, match="отведённое время"):
        await Planner(settings, store).plan(rid, "request")
    assert not list(settings.data_dir.glob("plan-*"))


async def test_real_stdio_mcp_bridge_reads_skill_and_records_receipt(settings, store):
    settings.rules_root.mkdir()
    (settings.rules_root / settings.rules_entry).write_text("Exact original skill contents")
    rid = store.add(10001, 10001, 1, "request")
    _, digest = load_rules(settings.rules_root, settings.rules_entry)
    store.patch(rid, rules_hash=digest)
    env = {}
    for key, value in settings.model_dump(mode="json").items():
        if key in {"telegram_bot_token", "openai_api_key", "yougile_mcp_token"}:
            value = getattr(settings, key).get_secret_value()
        elif isinstance(value, dict):
            value = json.dumps(value)
        env[key.upper()] = str(value)
    params = StdioServerParameters(command=sys.executable, args=["-m", "yougile_bot.bridge", rid], env=env)
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = await session.list_tools()
        assert {t.name for t in tools.tools} == {
            "read_task_writing_skill",
            "read_entire_inbox",
            "read_related_task",
        }
        result = await session.call_tool("read_task_writing_skill", {})
        assert not result.isError
        assert "Exact original skill contents" in result.content[0].text
    assert store.get(rid)["rules_read_hash"] == digest


async def test_timeout_cleans_group_even_if_leader_already_exited(settings, store, monkeypatch):
    import signal
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    settings.rules_root.mkdir()
    (settings.rules_root / settings.rules_entry).write_text("Exact original rules")
    settings.codex_timeout_seconds = 1
    rid = store.add(10001, 10001, 1, "request")
    blocked = asyncio.Event()

    async def communicate(_):
        await blocked.wait()

    process = SimpleNamespace(pid=123456, returncode=0, communicate=communicate, wait=AsyncMock())
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    killed = []
    monkeypatch.setattr("yougile_bot.planner.os.killpg", lambda pid, sig: killed.append((pid, sig)))
    with pytest.raises(OperationError, match="отведённое время"):
        await Planner(settings, store).plan(rid, "request")
    assert killed == [(123456, signal.SIGKILL)]
    process.wait.assert_awaited_once()
