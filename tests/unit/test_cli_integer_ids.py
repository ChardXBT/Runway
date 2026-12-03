from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

import runway.cli.main as cli_main
from runway.cli.main import app

SQLITE_INT64_MAX = 9223372036854775807
MAX_PLUS_ONE = SQLITE_INT64_MAX + 1
HUGE_ID = 10**100


def _id_cases(gate_results: Path, review: Path, output: Path) -> list[tuple[str, list[str]]]:
    return [
        (
            "representation status",
            ["intelligence", "representations", "status", "--set-id", "{id}"],
        ),
        (
            "representation backfill",
            ["intelligence", "representations", "backfill", "--set-id", "{id}"],
        ),
        (
            "representation verify",
            ["intelligence", "representations", "verify", "--set-id", "{id}"],
        ),
        (
            "representation activate",
            [
                "intelligence",
                "representations",
                "activate",
                "--set-id",
                "{id}",
                "--reason",
                "activate",
                "--gate-results",
                str(gate_results),
                "--yes",
            ],
        ),
        (
            "representation rollback",
            [
                "intelligence",
                "representations",
                "rollback",
                "--set-id",
                "{id}",
                "--reason",
                "rollback",
                "--yes",
            ],
        ),
        (
            "representation rollback target",
            [
                "intelligence",
                "representations",
                "rollback",
                "--set-id",
                "1",
                "--to-set-id",
                "{id}",
                "--reason",
                "rollback",
                "--yes",
            ],
        ),
        (
            "annotation status",
            ["intelligence", "annotations", "status", "--run-id", "{id}"],
        ),
        (
            "annotation backfill",
            ["intelligence", "annotations", "backfill", "--run-id", "{id}"],
        ),
        (
            "annotation verify",
            ["intelligence", "annotations", "verify", "--run-id", "{id}"],
        ),
        (
            "preference evaluate",
            ["intelligence", "preference", "evaluate", "--model-id", "{id}"],
        ),
        (
            "preference activate",
            [
                "intelligence",
                "preference",
                "activate",
                "--model-id",
                "{id}",
                "--reason",
                "activate",
                "--gate-results",
                str(gate_results),
                "--yes",
            ],
        ),
        (
            "preference rollback",
            [
                "intelligence",
                "preference",
                "rollback",
                "--model-id",
                "{id}",
                "--reason",
                "rollback",
                "--yes",
            ],
        ),
        ("agent run show", ["intelligence", "runs", "show", "--run-id", "{id}"]),
        (
            "study export",
            [
                "intelligence",
                "study",
                "export",
                "--study-id",
                "{id}",
                "--output",
                str(output),
            ],
        ),
        (
            "study import",
            [
                "intelligence",
                "study",
                "import",
                "--study-id",
                "{id}",
                "--review",
                str(review),
                "--review-session",
                "session",
            ],
        ),
        ("study status", ["intelligence", "study", "status", "--study-id", "{id}"]),
        ("study report", ["intelligence", "study", "report", "--study-id", "{id}"]),
        (
            "active-learning export",
            [
                "intelligence",
                "active-learning",
                "export",
                "--batch-id",
                "{id}",
                "--output",
                str(output),
            ],
        ),
        (
            "arena export",
            [
                "intelligence",
                "arena",
                "export",
                "--study-id",
                "{id}",
                "--output",
                str(output),
            ],
        ),
        (
            "arena import",
            [
                "intelligence",
                "arena",
                "import",
                "--study-id",
                "{id}",
                "--review",
                str(review),
                "--review-session",
                "session",
            ],
        ),
        ("arena status", ["intelligence", "arena", "status", "--study-id", "{id}"]),
        ("arena report", ["intelligence", "arena", "report", "--study-id", "{id}"]),
        (
            "composed reference media",
            [
                "intelligence",
                "composed-retrieval",
                "add-example",
                "--reference-media-id",
                "{id}",
                "--target-media-id",
                "1",
                "--instruction",
                "change it",
            ],
        ),
        (
            "composed target media",
            [
                "intelligence",
                "composed-retrieval",
                "add-example",
                "--reference-media-id",
                "1",
                "--target-media-id",
                "{id}",
                "--instruction",
                "change it",
            ],
        ),
        ("retrieval inspect", ["retrieval", "inspect", "--run-id", "{id}"]),
        ("publisher prepare", ["publisher", "prepare", "--proposal-id", "{id}"]),
        (
            "publisher confirm",
            [
                "publisher",
                "confirm",
                "--attempt-id",
                "{id}",
                "--confirmation-token",
                "token",
                "--confirmation-phrase",
                "phrase",
            ],
        ),
        ("publisher verify", ["publisher", "verify", "--proposal-id", "{id}"]),
        (
            "capture reparse",
            ["capture", "reparse-snapshots", "--run-id", "{id}", "--yes"],
        ),
        ("catalog show", ["catalog", "show", "{id}"]),
        ("platform sync account", ["platforms", "sync", "--account", "{id}"]),
    ]


@pytest.fixture()
def cli_id_setup(tmp_path: Path) -> tuple[Path, Path, Path]:
    gate_results = tmp_path / "gates.json"
    gate_results.write_text('{"gate": true}', encoding="utf-8")
    review = tmp_path / "review.json"
    review.write_text('{"responses": []}', encoding="utf-8")
    output = tmp_path / "out.json"
    return gate_results, review, output


def _args(template: list[str], value: int) -> list[str]:
    return [part.format(id=str(value)) for part in template]


@pytest.mark.parametrize("value", [0, -1, MAX_PLUS_ONE, HUGE_ID])
def test_cli_database_ids_reject_values_outside_sqlite_int64(
    monkeypatch: pytest.MonkeyPatch,
    cli_id_setup: tuple[Path, Path, Path],
    value: int,
) -> None:
    sentinel = RuntimeError("database boundary reached")

    def fail_initialize_database(settings: object) -> object:
        raise sentinel

    monkeypatch.setattr(cli_main, "initialize_database", fail_initialize_database)
    runner = CliRunner()
    for name, template in _id_cases(*cli_id_setup):
        args = _args(template, value)
        if name == "catalog show" and value < 0:
            args = [*args[:2], "--", args[2]]
        result = runner.invoke(app, args)
        assert result.exit_code == 2, (name, value, result.output, result.exception)
        assert result.exception is not sentinel, (name, value)
        assert "OverflowError" not in result.output, (name, value, result.output)


def test_cli_database_ids_accept_exact_sqlite_int64_max(
    monkeypatch: pytest.MonkeyPatch,
    cli_id_setup: tuple[Path, Path, Path],
) -> None:
    sentinel = RuntimeError("database boundary reached")

    def fail_initialize_database(settings: object) -> object:
        raise sentinel

    monkeypatch.setattr(cli_main, "initialize_database", fail_initialize_database)
    runner = CliRunner()
    for name, template in _id_cases(*cli_id_setup):
        result = runner.invoke(app, _args(template, SQLITE_INT64_MAX))
        assert result.exception is sentinel, (name, result.output, result.exception)
        assert "is not in the range" not in result.output, (name, result.output)
