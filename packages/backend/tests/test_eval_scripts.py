"""评测脚本扩展能力单测（eval_retrieval 三路消融工具函数 + eval_llm_live mock 管道 + LLMUsage.cached_tokens）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.eval_llm_live import _compute_pass_pow_k, render_markdown, run_live_eval
from scripts.eval_retrieval import _load_qrels, bootstrap_paired_ci, render_compare_markdown
from src.llm.pricing import EMPTY_USAGE, LLMUsage


def test_llm_usage_cached_tokens_default_and_explicit() -> None:
    assert EMPTY_USAGE.cached_tokens == 0
    u_default = LLMUsage(prompt_tokens=100, completion_tokens=20, total_tokens=120, cost=0.001)
    assert u_default.cached_tokens == 0
    u_cached = LLMUsage(prompt_tokens=1000, completion_tokens=50, total_tokens=1050, cost=0.002, cached_tokens=780)
    assert u_cached.cached_tokens == 780


def test_bootstrap_paired_ci_detects_positive_gain() -> None:
    base = [0.4, 0.5, 0.3, 0.4, 0.5, 0.4, 0.3, 0.5]
    new = [0.8, 0.9, 0.7, 0.8, 0.9, 0.8, 0.7, 0.9]
    delta, lo, hi = bootstrap_paired_ci(base, new, n_boot=500, seed=42)
    assert delta == pytest.approx(0.4, abs=1e-4)
    assert lo > 0.0
    assert hi >= delta


def test_load_qrels_supports_co_present_character_ids(tmp_path: Path) -> None:
    qrels = tmp_path / "qrels.yaml"
    qrels.write_text(
        """
queries:
  - character_id: "01964000-0000-7000-8000-000000000001"
    query: "上次和林汐逛街"
    co_present_character_ids:
      - "01964000-0000-7000-8000-000000000002"
    relevant_ids:
      - "01964000-0000-7000-8000-000000000099"
""",
        encoding="utf-8",
    )
    items = _load_qrels(qrels)
    assert len(items) == 1
    assert items[0]["co_present_character_ids"] == ["01964000-0000-7000-8000-000000000002"]


def test_render_compare_markdown_contains_modes_and_ci() -> None:
    sample_mode = {
        "recall@k": 0.8,
        "precision@k": 0.3,
        "mrr": 0.75,
        "hit@k": 0.9,
        "ndcg@k": 0.78,
        "p50_ms": 8.5,
        "p95_ms": 14.2,
    }
    md = render_compare_markdown(
        {
            "timestamp": "2027-01-02 10:00:00 UTC",
            "qrels": "eval_data/retrieval_qrels.yaml",
            "top_k": 10,
            "embed_mode": "REAL",
            "total_queries": 25,
            "evaluated": 25,
            "skipped": 0,
            "modes": {
                "pure_vector": sample_mode,
                "sql_hybrid": sample_mode,
                "rrf_light_graph": sample_mode,
            },
            "bootstrap_ci": {
                "recall@k": {"delta": 0.12, "ci_low": 0.04, "ci_high": 0.2},
                "mrr": {"delta": 0.08, "ci_low": 0.01, "ci_high": 0.15},
                "ndcg@k": {"delta": 0.1, "ci_low": 0.03, "ci_high": 0.17},
            },
        }
    )
    assert "pure_vector" in md
    assert "rrf_light_graph" in md
    assert "显著提升" in md


def test_compute_pass_pow_k() -> None:
    p1, pk = _compute_pass_pow_k([[True, True, True], [True, False, True]])
    assert p1 == pytest.approx(83.33, abs=0.01)
    assert pk == pytest.approx(50.0, abs=0.01)


@pytest.mark.asyncio
async def test_eval_llm_live_mock_mode_end_to_end() -> None:
    report = await run_live_eval(repeats=2, only="all", mock=True)
    assert report["mode"] == "MOCK"
    assert len(report["suites"]) == 3
    names = [s["suite"] for s in report["suites"]]
    assert names == ["decision_structured", "person_memory_bitemporal", "chat_stream_ttft"]
    md = render_markdown(report)
    assert "decision_structured" in md
    assert "person_memory_bitemporal" in md
    assert "chat_stream_ttft" in md
