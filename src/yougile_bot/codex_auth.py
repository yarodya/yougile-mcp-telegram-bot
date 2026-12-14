"""Service-owned Codex credentials in the persistent data volume."""

import asyncio
import os

from .errors import OperationError


def home(settings):
    directory = settings.data_dir.resolve() / "codex"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return directory


def config_header(settings):
    method = "chatgpt" if settings.codex_auth_mode == "chatgpt" else "api"
    return (
        f'forced_login_method = "{method}"\ncli_auth_credentials_store = "file"\n'
        'approval_policy = "never"\nsandbox_mode = "read-only"\n'
    )


def environment(settings, base=None):
    env = dict(os.environ if base is None else base)
    for key in (
        "YOUGILE_REST_TOKEN",
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "CODEX_ACCESS_TOKEN",
        "OPENAI_BASE_URL",
    ):
        env.pop(key, None)
    env["CODEX_HOME"] = str(home(settings))
    if settings.codex_auth_mode == "api_key":
        env["CODEX_API_KEY"] = settings.openai_api_key.get_secret_value()
    return env


def login(settings):
    if settings.codex_auth_mode != "chatgpt":
        raise ValueError("Set CODEX_AUTH_MODE=chatgpt before running codex-login")
    directory = home(settings)
    (directory / "config.toml").write_text(config_header(settings))
    os.umask(0o077)
    os.execvpe("codex", ["codex", "login", "--device-auth"], environment(settings))


async def status(settings):
    if settings.codex_auth_mode == "api_key":
        if not settings.openai_api_key.get_secret_value():
            raise ValueError("API mode requires OPENAI_API_KEY")
        return "Codex: API key mode configured (quota/model access not tested)."
    # CLI overrides enforce the auth mode without replacing an active planner's MCP config.
    proc = await asyncio.create_subprocess_exec(
        "codex",
        "-c",
        'forced_login_method="chatgpt"',
        "-c",
        'cli_auth_credentials_store="file"',
        "login",
        "status",
        env=environment(settings),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), 15)
    except BaseException:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise
    combined = (stdout + stderr).decode(errors="replace").lower()
    if proc.returncode or "chatgpt" not in combined or "logged in" not in combined:
        raise OperationError("codex_auth")
    return "Codex: logged in with ChatGPT; subscription allowance is used."
