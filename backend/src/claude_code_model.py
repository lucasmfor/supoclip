"""pydantic-ai model backed by the local Claude Code CLI (``claude -p``).

Added 2026-11-18 to SupoClip (AGPL-3.0); distributed under the AGPL-3.0.

Lets SupoClip use a Claude Code subscription instead of an API key:
``LLM=claude-code:sonnet`` (or ``claude-code:opus`` / ``claude-code:haiku`` /
a full model id). Each request runs one non-interactive ``claude -p`` call with
SupoClip's own system prompt, no tools, no MCP servers and no user settings.
Structured output uses ``--json-schema``; the CLI returns the validated object
in ``structured_output``.

Environment variables (all optional):

- ``CLAUDE_CODE_BIN``: path to the ``claude`` executable (default: found on PATH,
  then ``~/.local/bin/claude``).
- ``CLAUDE_CODE_EFFORT``: ``low`` / ``medium`` / ``high`` / ``xhigh`` / ``max``.
- ``CLAUDE_CODE_MAX_CONCURRENCY``: parallel CLI calls per process (default 2).
- ``CLAUDE_CODE_TIMEOUT_SECONDS``: per-call timeout when the caller sets none
  (default 900).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from pydantic_ai.exceptions import ModelHTTPError, UnexpectedModelBehavior
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    SystemPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestParameters
from pydantic_ai.profiles import ModelProfile
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RequestUsage

logger = logging.getLogger(__name__)

PROVIDER = "claude-code"
_DEFAULT_TIMEOUT_SECONDS = 900.0
_semaphore: asyncio.Semaphore | None = None


def _get_semaphore() -> asyncio.Semaphore:
    global _semaphore
    if _semaphore is None:
        limit = max(1, int(os.getenv("CLAUDE_CODE_MAX_CONCURRENCY", "2") or "2"))
        _semaphore = asyncio.Semaphore(limit)
    return _semaphore


def find_claude_bin() -> str | None:
    configured = os.getenv("CLAUDE_CODE_BIN", "").strip()
    if configured:
        return configured if os.access(configured, os.X_OK) else None
    found = shutil.which("claude")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "claude"
    return str(fallback) if os.access(fallback, os.X_OK) else None


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        return "\n".join(_content_to_text(item) for item in content)
    if isinstance(content, dict):
        return json.dumps(content, ensure_ascii=False)
    return str(content)


def _render_messages(messages: list[ModelMessage]) -> tuple[str, str]:
    """Flatten the pydantic-ai history into (system prompt, prompt text).

    The first call is a single user prompt. Output-repair rounds add the model's
    previous answer and a retry request; those are rendered as a labeled
    transcript so the CLI sees the whole exchange in one prompt.
    """
    system_parts: list[str] = []
    turns: list[tuple[str, str]] = []
    for message in messages:
        if isinstance(message, ModelRequest):
            if message.instructions:
                system_parts.append(message.instructions)
            for part in message.parts:
                if isinstance(part, SystemPromptPart):
                    system_parts.append(part.content)
                elif isinstance(part, UserPromptPart):
                    turns.append(("user", _content_to_text(part.content)))
                elif isinstance(part, RetryPromptPart):
                    turns.append(("user", part.model_response()))
                elif isinstance(part, ToolReturnPart):
                    turns.append(("user", part.model_response_str()))
        elif isinstance(message, ModelResponse):
            text = "".join(p.content for p in message.parts if isinstance(p, TextPart))
            if text:
                turns.append(("assistant", text))

    system_prompt = "\n\n".join(p for p in system_parts if p)
    if len(turns) == 1:
        return system_prompt, turns[0][1]
    rendered = [
        f"<{role}_turn>\n{text}\n</{role}_turn>" for role, text in turns
    ]
    rendered.append(
        "Continue the conversation above: write only the assistant's next reply."
    )
    return system_prompt, "\n\n".join(rendered)


class ClaudeCodeModel(Model):
    """Runs each request through ``claude -p`` using the logged-in subscription."""

    def __init__(self, cli_model: str, *, settings: ModelSettings | None = None):
        self.cli_model = cli_model
        profile = ModelProfile(
            supports_json_schema_output=True,
            default_structured_output_mode="native",
        )
        super().__init__(settings=settings, profile=profile)

    @property
    def model_name(self) -> str:
        return self.cli_model

    @property
    def system(self) -> str:
        return PROVIDER

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        model_settings, params = self.prepare_request(model_settings, model_request_parameters)
        if params.function_tools:
            raise UnexpectedModelBehavior("claude-code models do not support function tools")

        schema: dict[str, Any] | None = None
        if params.output_object is not None:
            schema = params.output_object.json_schema
        elif params.output_tools:
            # Tool output mode: use the single output tool's parameters as the schema.
            schema = params.output_tools[0].parameters_json_schema

        system_prompt, prompt = _render_messages(messages)
        timeout = (model_settings or {}).get("timeout")
        if not isinstance(timeout, (int, float)):
            timeout = float(os.getenv("CLAUDE_CODE_TIMEOUT_SECONDS", _DEFAULT_TIMEOUT_SECONDS))

        async with _get_semaphore():
            data = await self._run_cli(system_prompt, prompt, schema, float(timeout))

        if schema is not None:
            structured = data.get("structured_output")
            if structured is None:
                # Let pydantic-ai validate (and request a repair) from the text.
                text = data.get("result") or ""
            else:
                text = json.dumps(structured, ensure_ascii=False)
        else:
            text = data.get("result") or ""

        usage = data.get("usage") or {}
        if params.output_tools and schema is not None and data.get("structured_output") is not None:
            tool = params.output_tools[0]
            parts: list[Any] = [ToolCallPart(tool_name=tool.name, args=text)]
        else:
            parts = [TextPart(content=text)]
        return ModelResponse(
            parts=parts,
            usage=RequestUsage(
                input_tokens=int(usage.get("input_tokens") or 0)
                + int(usage.get("cache_read_input_tokens") or 0)
                + int(usage.get("cache_creation_input_tokens") or 0),
                output_tokens=int(usage.get("output_tokens") or 0),
            ),
            model_name=next(iter(data.get("modelUsage") or {}), self.cli_model),
            provider_name=PROVIDER,
        )

    async def _run_cli(
        self,
        system_prompt: str,
        prompt: str,
        schema: dict[str, Any] | None,
        timeout: float,
    ) -> dict[str, Any]:
        claude_bin = find_claude_bin()
        if not claude_bin:
            raise RuntimeError(
                "LLM is claude-code:*, but the `claude` CLI was not found. "
                "Install Claude Code, log in, or set CLAUDE_CODE_BIN."
            )

        with tempfile.TemporaryDirectory(prefix="supoclip-claude-") as workdir:
            system_file = Path(workdir) / "system.md"
            system_file.write_text(system_prompt or "You are a helpful assistant.", encoding="utf-8")
            args = [
                claude_bin,
                "-p",
                "--output-format", "json",
                "--model", self.cli_model,
                "--system-prompt-file", str(system_file),
                "--tools", "",
                "--strict-mcp-config",
                "--setting-sources", "",
                "--no-session-persistence",
                "--disable-slash-commands",
            ]
            effort = os.getenv("CLAUDE_CODE_EFFORT", "").strip()
            if effort:
                args += ["--effort", effort]
            if schema is not None:
                args += ["--json-schema", json.dumps(schema, ensure_ascii=False)]

            env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDECODE")}
            env.pop("CLAUDE_CODE_ENTRYPOINT", None)
            # Never let an API key in the backend env silently switch billing away
            # from the subscription.
            env.pop("ANTHROPIC_API_KEY", None)

            process = await asyncio.create_subprocess_exec(
                *args,
                cwd=workdir,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(prompt.encode("utf-8")), timeout=timeout
                )
            except (asyncio.TimeoutError, asyncio.CancelledError):
                process.kill()
                await process.wait()
                raise

        try:
            data = json.loads(stdout.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            # Do not log stdout/stderr bodies: they may contain transcript text.
            logger.error(
                "claude CLI returned non-JSON output (exit %s, %s bytes stderr)",
                process.returncode,
                len(stderr),
            )
            raise ModelHTTPError(503, self.cli_model, "claude CLI returned no JSON") from None

        if data.get("is_error"):
            status = data.get("api_error_status")
            result = str(data.get("result") or data.get("subtype") or "error")
            if "not logged in" in result.lower() or "/login" in result:
                raise RuntimeError(
                    "Claude Code is not logged in for this user. Run `claude` and /login."
                )
            # 429/5xx and overloads are transient for the shared retry loop.
            code = int(status) if isinstance(status, int) or str(status).isdigit() else 503
            logger.warning("claude CLI error (status %s, subtype %s)", status, data.get("subtype"))
            raise ModelHTTPError(code, self.cli_model, result[:300])
        return data
