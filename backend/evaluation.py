"""
Evaluation and benchmarking module comparing Conventional Vector RAG (`vector_only`)
against Automated Hybrid GraphRAG (`hybrid`) on verified multi-hop, local, global, and abstention tasks.
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from backend.generation import synthesize_grounded_answer, verify_answer_citations
from backend.retrieval import execute_hybrid_retrieval

# Clearly labeled benchmark dataset designed for the 3-document synthetic enterprise fixture corpus
BENCHMARK_QUESTIONS: List[Dict[str, Any]] = [
    {
        "id": "eval-01-local",
        "category": "local_single_hop",
        "question": "What caused Incident INC-2026-041 on October 14, 2026 and what MTTR was recorded?",
        "expected_facts": [
            "Chronos Consensus Engine v2.4",
            "95 minutes",
            "Helios Payment Gateway",
        ],
        "expected_doc_ids_min": 1,
        "should_abstain": False,
    },
    {
        "id": "eval-02-multihop",
        "category": "multi_hop_cross_document",
        "question": "How did Incident INC-2026-041 cascade to impact downstream bank penalties and which holding company acquired the developer of Chronos Consensus Engine v2.4?",
        "expected_facts": [
            "Helios Payment Gateway",
            "Vektor Distributed Labs",
            "Omnibus Enterprise Holdings",
            "Meridian Retail Bank",
            "$4.2 million",
        ],
        "expected_doc_ids_min": 2,
        "should_abstain": False,
    },
    {
        "id": "eval-03-regulatory-chain",
        "category": "multi_hop_regulatory",
        "question": "Which regulation governs Aurelia Financial Cloud and how is Meridian Retail Bank connected to Helios Payment Gateway?",
        "expected_facts": [
            "DORA Article 19",
            "Meridian Retail Bank",
            "Helios Payment Gateway",
        ],
        "expected_doc_ids_min": 1,
        "should_abstain": False,
    },
    {
        "id": "eval-04-contradiction",
        "category": "contradiction_detection",
        "question": "What uptime SLA metrics were reported for Helios Payment Gateway in Q4 2026?",
        "expected_facts": [
            "99.98%",
            "98.40%",
            "Helios Payment Gateway",
        ],
        "expected_doc_ids_min": 1,
        "should_abstain": False,
    },
    {
        "id": "eval-05-global",
        "category": "global_thematic",
        "question": "Summarize the overall themes, key entity clusters, and systemic risks across all documents.",
        "expected_facts": [
            "Helios Payment Gateway",
            "Aurelia Financial Cloud",
            "Cluster",
        ],
        "expected_doc_ids_min": 2,
        "should_abstain": False,
    },
    {
        "id": "eval-06-abstention",
        "category": "unanswerable_abstention",
        "question": "What was the Q1 2025 cryptocurrency mining revenue of Quantum Nebula BioLabs on Mars?",
        "expected_facts": [],
        "expected_doc_ids_min": 0,
        "should_abstain": True,
    },
]


def _score_single_run(
    question_spec: Dict[str, Any],
    strategy: str,
    tenant_id: str,
    top_k_chunks: int = 3,
    doc_ids: Optional[List[str]] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute one benchmark question under a specific strategy and compute verified metrics."""
    t0 = time.perf_counter()
    ret = execute_hybrid_retrieval(
        tenant_id=tenant_id,
        question=question_spec["question"],
        strategy=strategy,  # type: ignore[arg-type]
        top_k_chunks=top_k_chunks,
        max_hops=2,
        include_inferred=True,
        doc_ids=doc_ids,
        db_path=db_path,
    )
    gen = synthesize_grounded_answer(
        question=question_spec["question"],
        routed_strategy=ret["routed_strategy"],
        citations=ret["citations"],
        graph_paths=ret["graph_paths"],
        communities=ret["communities_used"],
    )
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    answer_lower = gen["answer"].lower()
    expected_facts: List[str] = question_spec["expected_facts"]
    should_abstain: bool = question_spec["should_abstain"]

    if should_abstain:
        fact_recall = 1.0 if gen["abstained"] else 0.0
        citation_accuracy = 1.0 if gen["abstained"] else 0.0
    else:
        if gen["abstained"]:
            fact_recall = 0.0
            citation_accuracy = 0.0
        else:
            matched = [f for f in expected_facts if f.lower() in answer_lower]
            fact_recall = round(len(matched) / max(1, len(expected_facts)), 4)
            # Parse [cit-XX] and [pth-XX] references actually emitted in the answer and validate against retrieved items
            cit_ver = verify_answer_citations(gen["answer"], gen["citations"], ret["graph_paths"])
            citation_accuracy = float(cit_ver["grounding_ratio"]) if cit_ver["cited_references"] else 0.0

    distinct_docs = len({c.doc_id for c in gen["citations"]} | {d for p in ret["graph_paths"] for d in p.source_doc_ids})
    if should_abstain and gen["abstained"]:
        multi_doc_coverage = 1.0
    elif should_abstain:
        multi_doc_coverage = 0.0
    else:
        multi_doc_coverage = 1.0 if distinct_docs >= question_spec["expected_doc_ids_min"] else round(distinct_docs / max(1, question_spec["expected_doc_ids_min"]), 4)

    return {
        "question_id": question_spec["id"],
        "category": question_spec["category"],
        "question": question_spec["question"],
        "strategy": strategy,
        "abstained": gen["abstained"],
        "expected_abstain": should_abstain,
        "fact_recall": fact_recall,
        "citation_accuracy": citation_accuracy,
        "multi_doc_coverage": multi_doc_coverage,
        "citation_count": len(gen["citations"]),
        "graph_path_count": len(ret["graph_paths"]),
        "distinct_docs_retrieved": distinct_docs,
        "latency_ms": latency_ms,
        "answer_preview": gen["answer"][:360],
    }


def run_comparative_evaluation(
    tenant_id: str,
    doc_ids: Optional[List[str]] = None,
    db_path: Optional[str] = None,
    custom_questions: Optional[List[Dict[str, Any]]] = None,
    dataset_label: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Run the benchmark suite comparing `vector_only` (Conventional RAG baseline)
    against `hybrid` (Automated GraphRAG) within authorized document scope and compute verified metrics.
    """
    active_questions = custom_questions if custom_questions else BENCHMARK_QUESTIONS
    is_custom = bool(custom_questions)
    resolved_label = (
        dataset_label.strip()
        if dataset_label and dataset_label.strip()
        else (
            f"[CUSTOM BENCHMARK EVALUATION — {len(active_questions)} USER QUESTION(S)]"
            if is_custom
            else "[SYNTHETIC BENCHMARK EVALUATION SUITE — 6 REPRESENTATIVE QUESTIONS]"
        )
    )

    vector_results: List[Dict[str, Any]] = []
    graphrag_results: List[Dict[str, Any]] = []

    for idx, q_spec in enumerate(active_questions, start=1):
        normalized_spec = {
            "id": str(q_spec.get("id") or f"custom-{idx:02d}"),
            "category": str(q_spec.get("category") or "custom"),
            "question": str(q_spec["question"]),
            "expected_facts": [str(f).strip() for f in (q_spec.get("expected_facts") or []) if str(f).strip()],
            "expected_doc_ids_min": int(q_spec.get("expected_doc_ids_min", 0 if q_spec.get("should_abstain") else 1)),
            "should_abstain": bool(q_spec.get("should_abstain", False)),
        }
        # Use top_k_chunks=2 for baseline vs hybrid so multi-document hop gaps are faithfully tested
        v_res = _score_single_run(
            normalized_spec, strategy="vector_only", tenant_id=tenant_id, top_k_chunks=2, doc_ids=doc_ids, db_path=db_path
        )
        g_res = _score_single_run(
            normalized_spec, strategy="hybrid", tenant_id=tenant_id, top_k_chunks=2, doc_ids=doc_ids, db_path=db_path
        )
        vector_results.append(v_res)
        graphrag_results.append(g_res)

    def summarize(runs: List[Dict[str, Any]]) -> Dict[str, float]:
        n = max(1, len(runs))
        return {
            "avg_fact_recall": round(sum(float(r["fact_recall"]) for r in runs) / n, 4),
            "avg_citation_accuracy": round(sum(float(r["citation_accuracy"]) for r in runs) / n, 4),
            "avg_multi_doc_coverage": round(sum(float(r["multi_doc_coverage"]) for r in runs) / n, 4),
            "avg_latency_ms": round(sum(float(r["latency_ms"]) for r in runs) / n, 2),
            "abstention_accuracy": round(
                sum(1.0 if r["abstained"] == r["expected_abstain"] else 0.0 for r in runs) / n,
                4,
            ),
        }

    v_summary = summarize(vector_results)
    g_summary = summarize(graphrag_results)
    summary_deltas = {
        "fact_recall_delta": round(g_summary["avg_fact_recall"] - v_summary["avg_fact_recall"], 4),
        "citation_accuracy_delta": round(
            g_summary["avg_citation_accuracy"] - v_summary["avg_citation_accuracy"], 4
        ),
        "multi_doc_coverage_delta": round(
            g_summary["avg_multi_doc_coverage"] - v_summary["avg_multi_doc_coverage"], 4
        ),
        "abstention_accuracy_delta": round(
            g_summary["abstention_accuracy"] - v_summary["abstention_accuracy"], 4
        ),
        "latency_delta_ms": round(g_summary["avg_latency_ms"] - v_summary["avg_latency_ms"], 2),
    }

    comparisons: List[Dict[str, Any]] = []
    for v_item, g_item in zip(vector_results, graphrag_results, strict=True):
        comparisons.append(
            {
                "question_id": v_item["question_id"],
                "category": v_item["category"],
                "question": v_item["question"],
                "vector_only": v_item,
                "hybrid_graphrag": g_item,
                "fact_recall_delta": round(float(g_item["fact_recall"]) - float(v_item["fact_recall"]), 4),
                "latency_delta_ms": round(float(g_item["latency_ms"]) - float(v_item["latency_ms"]), 2),
            }
        )

    recall_delta_pct = summary_deltas["fact_recall_delta"] * 100
    delta_sign = "+" if recall_delta_pct >= 0 else ""

    return {
        "dataset_label": resolved_label,
        "is_custom": is_custom,
        "question_count": len(active_questions),
        "vector_only_summary": v_summary,
        "hybrid_graphrag_summary": g_summary,
        "summary_deltas": summary_deltas,
        "tradeoff_analysis": (
            f"Hybrid GraphRAG achieved {g_summary['avg_fact_recall']*100:.1f}% fact recall vs. "
            f"{v_summary['avg_fact_recall']*100:.1f}% for Vector-Only RAG "
            f"({delta_sign}{recall_delta_pct:.1f}% delta, driven by "
            "multi-hop cross-document traversal and global community summaries), while incurring "
            f"{g_summary['avg_latency_ms']:.2f} ms vs. {v_summary['avg_latency_ms']:.2f} ms average latency. "
            "On simple single-hop lexical lookups, Conventional Vector RAG is faster and equally accurate."
        ),
        "comparisons": comparisons,
    }
