from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from runway.analysis import runtime as runtime_module
from runway.analysis.runtime import (
    AgentUsageLimitReached,
    CodexAgentRuntime,
    MockAgentRuntime,
    PaidApiAuthenticationBlocked,
    runtime_for,
)
from runway.analysis.schemas import (
    CandidateAnalysis,
    CaptionCandidateSet,
    CaptionGroundingAudit,
    HistoricalAnnotation,
    SearchPlan,
    ShadowEditorialRecommendation,
    StyleSummary,
)
from runway.config import Settings


def _candidate_output() -> dict[str, object]:
    return {
        "franchise": "Fixture Show",
        "characters": ["Fixture Character"],
        "scene_archetype": "reaction",
        "composition": "centered",
        "emotion": "surprise",
        "text_overlay": False,
        "watermark_probability": 0.01,
        "unsafe_probability": 0.0,
        "personal_artwork_probability": 0.0,
        "fan_art_probability": 0.0,
        "caption_potential": 0.82,
        "confidence": 0.9,
        "entities": [],
        "objects": [],
        "actions": [],
        "relationships": [],
        "setting": "unknown",
        "ocr_text": [],
        "field_confidence": {
            "entities": 0.9,
            "emotion": 0.9,
            "actions": 0.9,
            "scene": 0.9,
            "ocr": 0.9,
        },
    }


def _assert_strict_object_schemas(value: object) -> None:
    if isinstance(value, list):
        for item in value:
            _assert_strict_object_schemas(item)
        return
    if not isinstance(value, dict):
        return
    properties = value.get("properties")
    if value.get("type") == "object" and isinstance(properties, dict):
        assert value.get("additionalProperties") is False
        assert set(value.get("required", [])) == set(properties)
    for item in value.values():
        _assert_strict_object_schemas(item)


@pytest.mark.parametrize(
    "schema",
    [
        HistoricalAnnotation,
        StyleSummary,
        SearchPlan,
        CandidateAnalysis,
        CaptionCandidateSet,
        CaptionGroundingAudit,
        ShadowEditorialRecommendation,
    ],
)
def test_codex_output_schemas_require_every_property(schema: type[Any]) -> None:
    _assert_strict_object_schemas(schema.model_json_schema())


@pytest.mark.asyncio
async def test_codex_runtime_uses_chatgpt_guardrails_and_real_image(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        agent_runtime="codex",
        codex_model="gpt-6-luna",
        codex_reasoning_effort="high",
    )
    image = tmp_path / "candidate.png"
    image.write_bytes(b"fixture-image")
    calls: list[tuple[list[str], dict[str, Any]]] = []
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-leak")
    monkeypatch.setenv("CODEX_API_KEY", "must-not-leak")
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "must-not-leak")
    monkeypatch.setenv("RUNWAY_SEARCH_API_KEY", "must-not-leak")
    monkeypatch.setenv("GH_TOKEN", "must-not-leak")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "must-not-leak")
    monkeypatch.setenv("RUNWAY_TEST_VISIBLE", "kept")

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((command, kwargs))
        if command[-2:] == ["login", "status"]:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout="Logged in using ChatGPT\n",
                stderr="",
            )
        output_path = Path(command[command.index("--output-last-message") + 1])
        output_path.write_text(json.dumps(_candidate_output()), encoding="utf-8")
        usage_event = {
            "type": "turn.completed",
            "usage": {"input_tokens": 12, "cached_input_tokens": 2, "output_tokens": 8},
        }
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps(usage_event),
            stderr="",
        )

    monkeypatch.setattr(runtime_module.subprocess, "run", fake_run)
    runtime = CodexAgentRuntime(settings, command_prefix=["codex-test"])
    result = await runtime.analyze_candidate_image({"candidate_id": 7, "_image_path": str(image)})

    assert result.caption_potential == 0.82
    assert runtime.last_token_usage["input_tokens"] == 12
    exec_command, exec_kwargs = calls[1]
    assert exec_command[:4] == ["codex-test", "--ask-for-approval", "never", "exec"]
    assert exec_command[exec_command.index("--sandbox") + 1] == "read-only"
    assert exec_command[exec_command.index("--model") + 1] == "gpt-6-luna"
    assert 'model_reasoning_effort="high"' in exec_command
    assert 'web_search="disabled"' in exec_command
    assert exec_command[exec_command.index("--image") + 1] == str(image.resolve())
    assert exec_command[-1] == "-"
    assert Path(exec_kwargs["cwd"]).parent.name == "codex-runtime"
    assert "Analyze only the supplied candidate image and context." in exec_kwargs["input"]
    assert "A channel may concern any domain." in exec_kwargs["input"]
    assert "OPENAI_API_KEY" not in exec_kwargs["env"]
    assert "CODEX_API_KEY" not in exec_kwargs["env"]
    assert "CODEX_ACCESS_TOKEN" not in exec_kwargs["env"]
    assert "must-not-leak" not in exec_kwargs["env"].values()
    assert exec_kwargs["env"]["RUNWAY_TEST_VISIBLE"] == "kept"


@pytest.mark.asyncio
async def test_codex_runtime_retries_temporary_model_capacity_without_api_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(data_dir=tmp_path / "data", agent_runtime="codex")
    image = tmp_path / "candidate.png"
    image.write_bytes(b"fixture-image")
    exec_attempts = 0
    delays: list[float] = []

    def fake_run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal exec_attempts
        if command[-2:] == ["login", "status"]:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout="Logged in using ChatGPT\n",
                stderr="",
            )
        exec_attempts += 1
        if exec_attempts == 1:
            return subprocess.CompletedProcess(
                command,
                1,
                stdout="",
                stderr="Selected model is at capacity. Please try a different model.",
            )
        output_path = Path(command[command.index("--output-last-message") + 1])
        output_path.write_text(json.dumps(_candidate_output()), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(runtime_module.subprocess, "run", fake_run)
    monkeypatch.setattr(runtime_module.time, "sleep", delays.append)
    runtime = CodexAgentRuntime(settings, command_prefix=["codex-test"])

    result = await runtime.analyze_candidate_image({"candidate_id": 7, "_image_path": str(image)})

    assert result.caption_potential == 0.82
    assert exec_attempts == 2
    assert delays == [5.0]


def test_codex_runtime_blocks_api_key_authentication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(data_dir=tmp_path / "data", agent_runtime="codex")

    def fake_run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            command,
            0,
            stdout="Logged in using an API key\n",
            stderr="",
        )

    monkeypatch.setattr(runtime_module.subprocess, "run", fake_run)
    runtime = CodexAgentRuntime(settings, command_prefix=["codex-test"])

    with pytest.raises(PaidApiAuthenticationBlocked):
        runtime.login_status()


@pytest.mark.parametrize("returncode", [0, 1])
def test_codex_login_interactive_uses_timeout_and_preserves_returncode(
    returncode: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(data_dir=tmp_path / "data", agent_runtime="codex")
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, returncode)

    monkeypatch.setattr(runtime_module.subprocess, "run", fake_run)
    runtime = CodexAgentRuntime(settings, command_prefix=["codex-test"])

    assert runtime.login_interactive() == returncode

    command, kwargs = calls[0]
    assert command == ["codex-test", "login"]
    assert kwargs["cwd"] == settings.project_root
    assert kwargs["check"] is False
    assert kwargs["timeout"] == runtime_module._CODEX_INTERACTIVE_LOGIN_TIMEOUT_SECONDS


def test_codex_login_interactive_timeout_returns_124_with_a_clear_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = Settings(data_dir=tmp_path / "data", agent_runtime="codex")

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(runtime_module.subprocess, "run", fake_run)
    runtime = CodexAgentRuntime(settings, command_prefix=["codex-test"])

    assert runtime.login_interactive() == 124

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Codex login exceeded the 600-second timeout" in captured.err
    assert "runway agent login" in captured.err


def test_codex_login_interactive_slow_child_is_stopped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(data_dir=tmp_path / "data", agent_runtime="codex")
    pid_file = tmp_path / "codex-login.pid"
    slow_cli = tmp_path / "slow-codex.py"
    pid_literal = repr(str(pid_file))
    slow_cli.write_text(
        "import os\n"
        "import pathlib\n"
        "import time\n"
        f"pathlib.Path({pid_literal}).write_text(str(os.getpid()), encoding='utf-8')\n"
        "time.sleep(5)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(runtime_module, "_CODEX_INTERACTIVE_LOGIN_TIMEOUT_SECONDS", 0.5)
    runtime = CodexAgentRuntime(
        settings,
        command_prefix=[sys.executable, str(slow_cli)],
    )

    started = time.monotonic()
    assert runtime.login_interactive() == 124
    elapsed = time.monotonic() - started

    assert elapsed < 2
    child_pid = int(pid_file.read_text(encoding="utf-8"))
    if os.name == "posix":
        with pytest.raises(ProcessLookupError):
            os.kill(child_pid, 0)


@pytest.mark.asyncio
async def test_codex_runtime_stops_when_included_usage_is_exhausted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(data_dir=tmp_path / "data", agent_runtime="codex")
    image = tmp_path / "candidate.png"
    image.write_bytes(b"fixture-image")

    def fake_run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[-2:] == ["login", "status"]:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout="Logged in using ChatGPT\n",
                stderr="",
            )
        return subprocess.CompletedProcess(
            command,
            1,
            stdout="",
            stderr="You've hit your usage limit. Try again later.",
        )

    monkeypatch.setattr(runtime_module.subprocess, "run", fake_run)
    runtime = CodexAgentRuntime(settings, command_prefix=["codex-test"])

    with pytest.raises(AgentUsageLimitReached, match="without API fallback"):
        await runtime.analyze_candidate_image({"candidate_id": 7, "_image_path": str(image)})


def test_runtime_factory_selects_codex_without_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(data_dir=tmp_path / "data", agent_runtime="codex")
    monkeypatch.setattr(
        CodexAgentRuntime,
        "resolve_command",
        staticmethod(lambda _settings: ["codex-test"]),
    )

    runtime = runtime_for(settings)

    assert isinstance(runtime, CodexAgentRuntime)
    assert runtime.provider == "codex-chatgpt"


@pytest.mark.asyncio
async def test_mock_runtime_supports_primary_quota_and_secondary_variety() -> None:
    runtime = MockAgentRuntime()

    analyses = [
        await runtime.analyze_candidate_image({"candidate_id": candidate_id})
        for candidate_id in range(1, 11)
    ]

    assert [row.franchise for row in analyses].count("Synthetic Ensemble") == 8
    assert [row.franchise for row in analyses].count("Synthetic Adventure") == 1
    assert [row.franchise for row in analyses].count("Synthetic Comedy") == 1
    assert len({row.scene_archetype for row in analyses}) == 10
