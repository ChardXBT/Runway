from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from runway.intelligence.reranking import JointMultimodalReranker


def _assert_nodes_in_function(path: Path, func_name: str) -> list[ast.Assert]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            return [child for child in ast.walk(node) if isinstance(child, ast.Assert)]
    raise AssertionError(f"Function {func_name!r} not found in {path}")


def test_no_runtime_asserts_in_guarded_functions() -> None:
    root = Path(__file__).resolve().parents[2]
    assert (
        _assert_nodes_in_function(root / "src/runway/captions/exposures.py", "record_decision")
        == []
    )
    assert (
        _assert_nodes_in_function(root / "src/runway/captions/preference_models.py", "train") == []
    )
    assert (
        _assert_nodes_in_function(root / "src/runway/intelligence/reranking.py", "_optimize_slate")
        == []
    )


def test_optimize_slate_raises_runtime_error_when_utilities_are_nan() -> None:
    reranker = object.__new__(JointMultimodalReranker)
    reranker.configuration = {
        "weights": {},
        "slate_pairwise_similarity_penalty": 0.1,
        "angle_repeat_penalty": 0.05,
    }
    reranker.representations = SimpleNamespace(text_vector=lambda *args, **kwargs: ({}, None))
    row = SimpleNamespace(id=1, text="hello", editorial_angle="neutral")
    nan_score = SimpleNamespace(final_score=float("nan"))
    with pytest.raises(RuntimeError, match="could not select a candidate"):
        reranker._optimize_slate(
            channel_id=1,
            rows=[row],
            scores={1: nan_score},
        )
