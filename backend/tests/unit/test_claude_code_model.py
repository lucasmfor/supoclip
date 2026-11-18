"""ClaudeCodeModel: pydantic-ai model that runs the local `claude -p` CLI."""

import json
import os
import stat
import sys
import textwrap

import pytest
from pydantic import BaseModel
from pydantic_ai import Agent, NativeOutput
from pydantic_ai.exceptions import ModelHTTPError

from src import ai
from src.claude_code_model import ClaudeCodeModel, _render_messages


class Colors(BaseModel):
    colors: list[str]


def _fake_claude(tmp_path, body: str) -> str:
    """A stand-in `claude` that records its argv/stdin and prints `body`."""
    script = tmp_path / "claude"
    record = tmp_path / "record.json"
    script.write_text(
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, os, sys
            prompt = sys.stdin.read()
            args = sys.argv[1:]
            system = ""
            if "--system-prompt-file" in args:
                system = open(args[args.index("--system-prompt-file") + 1]).read()
            json.dump({{"args": args, "prompt": prompt, "system": system,
                       "env_api_key": os.environ.get("ANTHROPIC_API_KEY"),
                       "env_claudecode": os.environ.get("CLAUDECODE")}},
                      open({str(record)!r}, "w"))
            sys.stdout.write({body!r})
            """
        )
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


@pytest.mark.asyncio
async def test_structured_output_uses_json_schema_and_system_prompt(tmp_path, monkeypatch):
    body = json.dumps({
        "is_error": False,
        "result": "",
        "structured_output": {"colors": ["blue", "green"]},
        "usage": {"input_tokens": 3, "output_tokens": 7},
        "modelUsage": {"claude-sonnet-5-5": {}},
    })
    monkeypatch.setenv("CLAUDE_CODE_BIN", _fake_claude(tmp_path, body))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-leak")
    monkeypatch.setenv("CLAUDECODE", "1")

    agent = Agent(ClaudeCodeModel("sonnet"), output_type=NativeOutput(Colors), system_prompt="Be terse.")
    result = await agent.run("Two colors")

    assert result.output == Colors(colors=["blue", "green"])
    assert result.response.model_name == "claude-sonnet-5-5"
    record = json.loads((tmp_path / "record.json").read_text())
    args = record["args"]
    assert args[args.index("--model") + 1] == "sonnet"
    schema = json.loads(args[args.index("--json-schema") + 1])
    assert "colors" in schema["properties"]
    assert args[args.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in args and "--no-session-persistence" in args
    assert record["system"] == "Be terse."
    assert record["prompt"] == "Two colors"
    # Billing must stay on the subscription; nested-session markers are stripped.
    assert record["env_api_key"] is None
    assert record["env_claudecode"] is None


@pytest.mark.asyncio
async def test_cli_error_is_raised_as_transient_http_error(tmp_path, monkeypatch):
    body = json.dumps({"is_error": True, "result": "Overloaded", "api_error_status": 529})
    monkeypatch.setenv("CLAUDE_CODE_BIN", _fake_claude(tmp_path, body))

    agent = Agent(ClaudeCodeModel("sonnet"), output_type=NativeOutput(Colors))
    with pytest.raises(ModelHTTPError) as excinfo:
        await agent.run("Two colors")
    assert excinfo.value.status_code == 529
    assert ai._is_transient_model_error(excinfo.value)


@pytest.mark.asyncio
async def test_not_logged_in_is_a_clear_error(tmp_path, monkeypatch):
    body = json.dumps({"is_error": True, "result": "Not logged in · Please run /login"})
    monkeypatch.setenv("CLAUDE_CODE_BIN", _fake_claude(tmp_path, body))

    agent = Agent(ClaudeCodeModel("sonnet"), output_type=NativeOutput(Colors))
    with pytest.raises(RuntimeError, match="not logged in"):
        await agent.run("Two colors")


def test_provider_wiring(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_BIN", _fake_claude(tmp_path, "{}"))
    config = type("Cfg", (), {})()
    assert ai._get_missing_llm_key_error("claude-code:sonnet", config) is None
    assert ai._uses_native_output("claude-code:sonnet")
    model = ai._build_transcript_model(config, "claude-code:opus")
    assert isinstance(model, ClaudeCodeModel) and model.model_name == "opus"

    monkeypatch.setenv("CLAUDE_CODE_BIN", os.path.join(tmp_path, "missing"))
    assert "not found" in ai._get_missing_llm_key_error("claude-code:sonnet", config)


def test_repair_round_renders_whole_exchange():
    from pydantic_ai.messages import (
        ModelRequest, ModelResponse, RetryPromptPart, SystemPromptPart, TextPart, UserPromptPart,
    )

    messages = [
        ModelRequest(parts=[SystemPromptPart("sys"), UserPromptPart("question")]),
        ModelResponse(parts=[TextPart("bad answer")]),
        ModelRequest(parts=[RetryPromptPart("fix it")]),
    ]
    system, prompt = _render_messages(messages)
    assert system == "sys"
    assert "<user_turn>\nquestion" in prompt
    assert "<assistant_turn>\nbad answer" in prompt
    assert "fix it" in prompt
