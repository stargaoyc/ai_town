"""记忆检索质量离线评估与消融对比 CLI。

用法（在 packages/backend 目录）：
    # 1. 从本地 PG 抽样已向量化记忆，生成待人工校对的 qrels 标注草稿（推荐先跑）
    uv run python -m scripts.eval_retrieval --mine-draft 30 --out-draft eval_data/qrels_draft.yaml

    # 2. 跑三路受控消融（纯向量 HNSW vs SQL 混合分 vs 四信号轻图 RRF + Paired Bootstrap 95% CI）
    uv run python -m scripts.eval_retrieval --compare --qrels eval_data/retrieval_qrels.yaml --top-k 10
    uv run python -m scripts.eval_retrieval --compare --output eval_data/retrieval_ablation_report.md
    uv run python -m scripts.eval_retrieval --ablation --json

    # 3. 兼容旧版单路评估与 --stub 管道自检
    uv run python -m scripts.eval_retrieval --top-k 10
    uv run python -m scripts.eval_retrieval --stub

说明：
- 消融模式下每条 query 只调一次真实 Embedding，三组臂共享同一查询向量，且每组臂后回滚只读事务，
  绝不污染线上 memory_episodes.access_count，避免跨臂实验漂移；
- --stub 仅用 one-hot 向量验证管道连通，不具备语义，禁止用于基线决策。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import yaml
from sqlalchemy import text

from src.config import settings
from src.db.repositories import MemoryRepository
from src.db.session import db
from src.memory.retrieval_eval import evaluate_ranking
from src.memory.retrieval_service import RetrievalService

_DEFAULT_QRELS = Path(__file__).resolve().parent.parent / "eval_data" / "retrieval_qrels.yaml"
_METRIC_KEYS: tuple[str, ...] = ("recall@k", "precision@k", "mrr", "hit@k", "ndcg@k")


class _StubEmbedder:
    """Stub embedding：one-hot 单位向量（仅管道验证，无语义）。"""

    async def embed(self, text_in: str) -> list[float]:
        vec = [0.0] * settings.embedding_dim
        vec[hash(text_in) % settings.embedding_dim] = 1.0
        return vec

    async def query_vector(self, query_id: int) -> list[float]:
        vec = [0.0] * settings.embedding_dim
        vec[query_id % settings.embedding_dim] = 1.0
        return vec


def _load_qrels(path: Path) -> list[dict[str, Any]]:
    """读取标注集并校验必填字段（可选支持 co_present_character_ids / entity_ids）。"""
    if not path.is_file():
        sys.exit(f"标注集不存在: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    queries = (data or {}).get("queries")
    if not isinstance(queries, list) or not queries:
        sys.exit(f"标注集格式错误或为空: {path}")
    for q in queries:
        if not q.get("query") or "relevant_ids" not in q or not q.get("character_id"):
            sys.exit(f"标注条目缺少字段 query/relevant_ids/character_id: {q}")
        try:
            UUID(str(q["character_id"]))
        except ValueError:
            sys.exit(f"character_id 非 UUID: {q['character_id']}")
        for extra_field in ("co_present_character_ids", "entity_ids"):
            raw_ids = q.get(extra_field)
            if raw_ids is not None:
                if not isinstance(raw_ids, list):
                    sys.exit(f"{extra_field} 必须为列表: {q}")
                for item_id in raw_ids:
                    try:
                        UUID(str(item_id))
                    except ValueError:
                        sys.exit(f"{extra_field} 含非法 UUID: {item_id}")
    return queries


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * p)))
    return ordered[idx]


def bootstrap_paired_ci(
    base_vals: list[float],
    treat_vals: list[float],
    *,
    n_boot: int = 2000,
    seed: int = 42,
) -> tuple[float, float, float]:
    """计算配对差值 (treat - base) 的均值与 95% Bootstrap 置信区间。"""
    n = min(len(base_vals), len(treat_vals))
    if n == 0:
        return 0.0, 0.0, 0.0
    diffs = [treat_vals[i] - base_vals[i] for i in range(n)]
    mean_diff = sum(diffs) / n
    if n == 1:
        return round(mean_diff, 4), round(mean_diff, 4), round(mean_diff, 4)
    rng = random.Random(seed)
    samples: list[float] = []
    for _ in range(n_boot):
        acc = 0.0
        for _ in range(n):
            acc += diffs[rng.randrange(n)]
        samples.append(acc / n)
    samples.sort()
    lo = samples[int(0.025 * n_boot)]
    hi = samples[min(n_boot - 1, int(0.975 * n_boot))]
    return round(mean_diff, 4), round(lo, 4), round(hi, 4)


_paired_bootstrap_ci = bootstrap_paired_ci


async def _search_pure_vector(session: Any, character_id: UUID, query_vec: list[float], top_k: int) -> list[str]:
    """纯向量 HNSW 基线：仅按 cosine 距离排序，无重要度/时间衰减/1-hop GIN/RRF。"""
    connection = await session.connection()
    raw_conn = await connection.get_raw_connection()
    dbapi_conn = raw_conn.driver_connection
    if dbapi_conn is None:
        raise RuntimeError("AsyncPG driver connection unavailable")
    await dbapi_conn.execute(f"SET LOCAL hnsw.ef_search = {int(settings.hnsw_ef_search)}")
    vec_str = "[" + ",".join(str(v) for v in query_vec) + "]"
    rows = await dbapi_conn.fetch(
        """
        SELECT id
        FROM memory_episodes
        WHERE character_id = $1 AND materialized = TRUE
          AND is_duplicate = FALSE AND embedding IS NOT NULL
        ORDER BY embedding <=> $2::halfvec
        LIMIT $3
        """,
        character_id,
        vec_str,
        top_k,
    )
    return [str(r["id"]) for r in rows]


async def _mine_qrels_draft(limit: int, out_path: Path) -> int:
    """从 PG 抽取已向量化记忆（优先含同场关联角色的记忆）生成待人工润色的 qrels 草稿。"""
    async with db.session_factory() as session:
        result = await session.execute(
            text(
                """
                SELECT m.id, m.character_id, c.name AS character_name, m.content,
                       m.location, m.importance, m.related_characters
                FROM memory_episodes m
                JOIN characters c ON c.id = m.character_id
                WHERE m.materialized = TRUE
                  AND m.is_duplicate = FALSE
                  AND m.embedding IS NOT NULL
                  AND length(m.content) >= 12
                ORDER BY (cardinality(m.related_characters) > 0) DESC, m.importance DESC, m.timestamp DESC
                LIMIT :limit
                """
            ),
            {"limit": limit},
        )
        rows = result.mappings().all()

    if not rows:
        print("未在 memory_episodes 找到已向量化记忆（materialized=TRUE），请先运行小镇产生并向量化记忆。")
        return 1

    queries_out: list[dict[str, Any]] = []
    for row in rows:
        rel_chars = [str(x) for x in (row["related_characters"] or [])]
        snippet = str(row["content"]).replace("\n", " ").strip()
        entry: dict[str, Any] = {
            "character_id": str(row["character_id"]),
            "character_name": str(row["character_name"]),
            "query": f"请改写为自然提问（原记忆参考：{snippet[:42]}）",
            "relevant_ids": [str(row["id"])],
            "source_preview": snippet[:120],
        }
        if rel_chars:
            entry["co_present_character_ids"] = rel_chars
        queries_out.append(entry)

    payload = {
        "meta": {
            "top_k": 10,
            "generated_at": datetime.now(UTC).isoformat(),
            "description": "自动抽样草稿：请把每条 query 改写为真实自然语言提问，并可补充同主题相关 relevant_ids",
        },
        "queries": queries_out,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")
    with_graph = sum(1 for q in queries_out if q.get("co_present_character_ids"))
    print(f"已导出 {len(queries_out)} 条候选标注（其中 {with_graph} 条含同场关联角色）-> {out_path}")
    print("下一步：人工改写 query 为自然问句并剔除 source_preview，再用 --ablation 跑对比基线。")
    return 0


def render_compare_markdown(report: dict[str, Any]) -> str:
    """将结构化三路消融评估报告渲染为 Markdown。"""
    mode_labels = {
        "pure_vector": "A. 纯向量 HNSW（基线）",
        "sql_hybrid": "B. HNSW + SQL 混合打分（无 RRF）",
        "rrf_light_graph": "C. 四信号轻图 RRF（生产线上）",
    }
    lines = [
        "# AI Town 记忆检索离线消融评估报告",
        "",
        f"- **评估时间**: {report['timestamp']}",
        f"- **标注集**: `{report['qrels']}`（有效 `{report['evaluated']}/{report['total_queries']}` 条，"
        f"`top_k={report['top_k']}`，跳过 `{report['skipped']}` 条）",
        f"- **Embedding 模式**: `{report['embed_mode']}`（`EMBEDDING_DIM={settings.embedding_dim}`）",
        "",
        "## 1. 三路受控消融对比",
        "",
        "| 实验臂 | Recall@k | Precision@k | MRR | Hit@k | NDCG@k | P50 延迟(ms) | P95 延迟(ms) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    modes: dict[str, dict[str, float]] = report["modes"]
    for key in ("pure_vector", "sql_hybrid", "rrf_light_graph"):
        m = modes[key]
        lines.append(
            f"| {mode_labels[key]} (`{key}`) | {m['recall@k']:.4f} | {m['precision@k']:.4f} | "
            f"{m['mrr']:.4f} | {m['hit@k']:.4f} | {m['ndcg@k']:.4f} | "
            f"{m['p50_ms']:.1f} | {m['p95_ms']:.1f} |"
        )
    lines.extend(
        [
            "",
            "## 2. 净增益与 Paired Bootstrap 95% 置信区间（`rrf_light_graph − pure_vector`）",
            "",
            "| 指标 | 绝对增量 Δ | 95% CI | 统计显著性（CI 不含 0） |",
            "| :--- | :---: | :---: | :---: |",
        ]
    )
    ci_map: dict[str, dict[str, float]] = report["bootstrap_ci"]
    for key in ("recall@k", "mrr", "ndcg@k"):
        entry = ci_map[key]
        lo, hi = entry["ci_low"], entry["ci_high"]
        sig = "显著提升" if lo > 0 else ("显著下降" if hi < 0 else "样本量不足/区间含 0")
        lines.append(f"| `{key}` | {entry['delta']:+.4f} | `[{lo:+.4f}, {hi:+.4f}]` | {sig} |")
    return "\n".join(lines) + "\n"


async def _run_ablation(args: argparse.Namespace) -> int:
    qrels_path = Path(args.qrels)
    queries = _load_qrels(qrels_path)
    top_k = args.top_k

    from src.llm.client import LLMClient

    embedder: Any = _StubEmbedder() if args.stub else LLMClient()
    arm_rows: dict[str, list[dict[str, float]]] = {"pure_vector": [], "sql_hybrid": [], "rrf_light_graph": []}
    arm_latencies: dict[str, list[float]] = {"pure_vector": [], "sql_hybrid": [], "rrf_light_graph": []}
    skipped: list[tuple[int, str]] = []

    try:
        async with db.session_factory() as session:
            repo = MemoryRepository(session)
            for idx, item in enumerate(queries):
                character_id = UUID(str(item["character_id"]))
                query = str(item["query"])
                relevant = {str(x) for x in item["relevant_ids"]}
                co_present = item.get("co_present_character_ids") or None
                entity_ids = item.get("entity_ids") or None

                try:
                    query_vec = await (embedder.query_vector(idx) if args.stub else embedder.embed(query))
                except Exception as exc:
                    skipped.append((idx, f"embed 失败: {str(exc)[:100]}"))
                    continue

                try:
                    t0 = time.perf_counter()
                    ids_pure = await _search_pure_vector(session, character_id, query_vec, top_k)
                    arm_latencies["pure_vector"].append((time.perf_counter() - t0) * 1000.0)
                    await session.rollback()

                    t1 = time.perf_counter()
                    res_hybrid = await repo.search_hybrid(character_id, query_vec, top_k)
                    arm_latencies["sql_hybrid"].append((time.perf_counter() - t1) * 1000.0)
                    await session.rollback()

                    t2 = time.perf_counter()
                    res_rrf = await repo.search_hybrid(
                        character_id,
                        query_vec,
                        top_k,
                        query_text=query,
                        entity_ids=entity_ids,
                        co_present_character_ids=co_present,
                    )
                    arm_latencies["rrf_light_graph"].append((time.perf_counter() - t2) * 1000.0)
                    await session.rollback()
                except Exception as exc:
                    await session.rollback()
                    skipped.append((idx, f"检索失败: {str(exc)[:100]}"))
                    continue

                arm_rows["pure_vector"].append(evaluate_ranking(ids_pure, relevant, k=top_k))
                arm_rows["sql_hybrid"].append(evaluate_ranking([str(r["id"]) for r in res_hybrid], relevant, k=top_k))
                arm_rows["rrf_light_graph"].append(evaluate_ranking([str(r["id"]) for r in res_rrf], relevant, k=top_k))
    finally:
        if hasattr(embedder, "close"):
            await embedder.close()

    evaluated = len(arm_rows["pure_vector"])
    if evaluated == 0:
        print("无任何成功评估条目，请确认 PG 18 与 Embedding 服务可达且 qrels 有效。")
        return 1

    modes_summary: dict[str, dict[str, float]] = {}
    for arm, rows in arm_rows.items():
        lats = arm_latencies[arm]
        modes_summary[arm] = {
            **{k: round(sum(r[k] for r in rows) / evaluated, 4) for k in _METRIC_KEYS},
            "p50_ms": round(_percentile(lats, 0.5), 1),
            "p95_ms": round(_percentile(lats, 0.95), 1),
        }

    ci_summary: dict[str, dict[str, float]] = {}
    for k in ("recall@k", "mrr", "ndcg@k"):
        delta, lo, hi = bootstrap_paired_ci(
            [r[k] for r in arm_rows["pure_vector"]],
            [r[k] for r in arm_rows["rrf_light_graph"]],
        )
        ci_summary[k] = {"delta": delta, "ci_low": lo, "ci_high": hi}

    report_payload: dict[str, Any] = {
        "timestamp": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        "qrels": str(qrels_path),
        "top_k": top_k,
        "embed_mode": "STUB（仅管道验证）" if args.stub else settings.model_embedding,
        "total_queries": len(queries),
        "evaluated": evaluated,
        "skipped": len(skipped),
        "modes": modes_summary,
        "bootstrap_ci": ci_summary,
    }
    output_text = (
        json.dumps(report_payload, ensure_ascii=False, indent=2)
        if args.as_json
        else render_compare_markdown(report_payload)
    )
    print(output_text)
    if skipped:
        print(f"[警告] 跳过 {len(skipped)} 条：{skipped[:5]}", file=sys.stderr)
    if args.output:
        out_file = Path(args.output)
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(output_text, encoding="utf-8")
        print(f"报告已写入: {out_file}")
    return 0


async def _run_single(args: argparse.Namespace) -> int:
    qrels_path = Path(args.qrels)
    queries = _load_qrels(qrels_path)
    top_k = args.top_k

    print("=" * 88)
    print(f"检索质量评估 - {datetime.now(UTC).strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"标注集: {qrels_path}  条目数: {len(queries)}  top_k: {top_k}")
    print(f"模式: {'STUB（管道验证，无语义）' if args.stub else 'REAL（真实 embedding）'}")
    print("=" * 88)

    from src.llm.client import LLMClient

    rows: list[dict[str, Any]] = []
    skipped: list[tuple[int, str]] = []
    llm = cast(LLMClient, _StubEmbedder()) if args.stub else LLMClient()
    try:
        async with db.session_factory() as session:
            repo = MemoryRepository(session)
            service = RetrievalService(llm, repo)

            for idx, item in enumerate(queries):
                character_id = UUID(str(item["character_id"]))
                query = str(item["query"])
                relevant = {str(x) for x in item["relevant_ids"]}
                co_present = item.get("co_present_character_ids") or None
                entity_ids = item.get("entity_ids") or None

                try:
                    vec = await (_StubEmbedder().query_vector(idx) if args.stub else llm.embed(query))
                    results = await service.search_with_vec(
                        character_id,
                        vec,
                        top_k,
                        query_text=query,
                        entity_ids=entity_ids,
                        co_present_character_ids=co_present,
                        use_cache=False,
                    )
                    await session.rollback()
                except Exception as exc:
                    await session.rollback()
                    skipped.append((idx, f"{query[:40]}... -> {str(exc)[:120]}"))
                    continue

                retrieved = [str(r["id"]) for r in results]
                metrics = evaluate_ranking(retrieved, relevant, k=top_k)
                rows.append(
                    {
                        "idx": idx,
                        "character_id": str(character_id),
                        "query": query,
                        "hits": sum(1 for x in retrieved if x in relevant),
                        **metrics,
                    }
                )
    finally:
        if not args.stub and hasattr(llm, "close"):
            await llm.close()

    if skipped:
        print("\n[警告] 以下条目检索失败已跳过：")
        for idx, msg in skipped:
            print(f"  #{idx}: {msg}")
    if not rows:
        print("\n无任何成功检索的条目。评估未完成。")
        return 1

    avg = {k: sum(r[k] for r in rows) / len(rows) for k in _METRIC_KEYS}
    for k, val in avg.items():
        print(f"  {k:<12} {val:.4f}")
    print(f"\n完成：{len(rows)}/{len(queries)} 条成功评估，{len(skipped)} 条跳过。")
    return 0


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="记忆检索质量离线评估与三路消融 CLI")
    parser.add_argument("--qrels", default=str(_DEFAULT_QRELS), help="标注集 YAML 路径")
    parser.add_argument("--top-k", type=int, default=10, help="评估截断 k（默认 10）")
    parser.add_argument("--stub", action="store_true", help="Stub 模式：one-hot 向量，仅验证管道")
    parser.add_argument(
        "--ablation",
        "--compare",
        dest="ablation",
        action="store_true",
        help="三路消融：纯向量 HNSW vs SQL 混合 vs 四信号 RRF",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON 格式报告")
    parser.add_argument("--output", default="", help="消融报告输出路径")
    parser.add_argument("--mine-draft", type=int, default=0, help="从 PG 抽样 N 条已向量化记忆导出标注草稿")
    parser.add_argument("--out-draft", default="eval_data/qrels_draft.yaml", help="标注草稿输出路径")
    args = parser.parse_args()

    if args.top_k <= 0:
        sys.exit("top-k 必须为正整数")
    if args.mine_draft > 0:
        raise SystemExit(asyncio.run(_mine_qrels_draft(args.mine_draft, Path(args.out_draft))))
    if args.ablation:
        raise SystemExit(asyncio.run(_run_ablation(args)))
    raise SystemExit(asyncio.run(_run_single(args)))


if __name__ == "__main__":
    main()
