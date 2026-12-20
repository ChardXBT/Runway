from __future__ import annotations

import importlib.util
import os
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest


def _load_module():
    path = Path(__file__).parents[2] / "scripts" / "freeze_intelligence_baseline.py"
    spec = importlib.util.spec_from_file_location("freeze_intelligence_baseline", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_git_sha_uses_an_explicit_timeout_and_preserves_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_module()
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout="abc123\n", stderr="")

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    assert module._git_sha(tmp_path) == "abc123"

    command, kwargs = calls[0]
    assert command == ["git", "rev-parse", "HEAD"]
    assert kwargs["cwd"] == tmp_path
    assert kwargs["capture_output"] is True
    assert kwargs["text"] is True
    assert kwargs["check"] is True
    assert kwargs["timeout"] == module._GIT_REV_PARSE_TIMEOUT_SECONDS


def test_git_sha_timeout_fails_the_freeze_with_a_clear_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_module()
    timeouts: list[float] = []

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        timeout = kwargs["timeout"]
        timeouts.append(timeout)
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="git rev-parse HEAD exceeded the 5-second timeout"):
        module._git_sha(tmp_path)

    assert timeouts == [module._GIT_REV_PARSE_TIMEOUT_SECONDS]


@pytest.mark.skipif(os.name != "posix", reason="the fake slow git executable uses POSIX sh")
def test_git_sha_slow_git_child_is_stopped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_module()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pid_file = tmp_path / "git.pid"
    fake_git = bin_dir / "git"
    fake_git.write_text(
        f"#!/bin/sh\necho $$ > {shlex.quote(str(pid_file))}\nexec /bin/sleep 5\n",
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr(module, "_GIT_REV_PARSE_TIMEOUT_SECONDS", 0.5)

    started = time.monotonic()
    with pytest.raises(RuntimeError, match="baseline freeze cannot continue"):
        module._git_sha(tmp_path)
    elapsed = time.monotonic() - started

    assert elapsed < 2
    child_pid = int(pid_file.read_text(encoding="utf-8"))
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)
