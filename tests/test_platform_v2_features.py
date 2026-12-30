"""
Integration and UI verification tests for Platform v2 upgrades (PR A & PR B):
- Persistent Query History & ACL-validated Snapshot Replay
- Document Re-index & Per-Document Entity Provenance
- Custom Benchmark Evaluation & Metric Deltas
- ACL-Scoped Graph Topology Analytics (Centrality Hubs & Bridges)
- Synchronized v2 Frontend & Public UI Controls
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.auth import reset_rate_limiter_state
from backend.config import settings
from backend.database import init_db
from backend.main import app, invalidate_runtime_config_cache


@pytest.fixture()
def isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Configure an isolated SQLite DB per test."""
    db_file = str(tmp_path / "platform_v2.db")
    monkeypatch.setattr(settings, "sqlite_db_path", db_file)
    invalidate_runtime_config_cache()
    reset_rate_limiter_state(db_file)
    init_db(db_file)
    return db_file


@pytest.fixture()
def client(isolated_db: str) -> TestClient:
    """Create a FastAPI TestClient wired to an isolated DB."""
    return TestClient(app)


def test_query_history_persistence_replay_and_acl_revocation(client: TestClient) -> None:
    admin_headers = {"X-API-Key": "dev-admin-key"}
    viewer_headers = {"X-API-Key": "dev-viewer-key"}
    beta_headers = {"X-API-Key": "dev-beta-key"}

    up = client.post(
        "/api/documents/upload",
        headers=admin_headers,
        data={"visibility": "tenant", "allowed_roles": "admin,analyst,viewer"},
        files={
            "file": (
                "settlement_guide.md",
                (
                    "# Settlement Architecture\n"
                    "Helios Payment Gateway depends on Chronos Consensus Engine v2.4 for finality.\n"
                ).encode("utf-8"),
                "text/markdown",
            )
        },
    )
    assert up.status_code == 200
    doc_id = up.json()["doc_id"]

    # Viewer runs a grounded query -> snapshot persisted
    q_resp = client.post(
        "/api/query",
        headers=viewer_headers,
        json={"question": "What does Helios Payment Gateway depend on?", "strategy": "hybrid"},
    )
    assert q_resp.status_code == 200
    q_data = q_resp.json()
    query_id = q_data["query_id"]

    # Viewer sees their own query in history & can replay snapshot
    hist = client.get("/api/query/history?limit=10", headers=viewer_headers)
    assert hist.status_code == 200
    items = hist.json()
    assert len(items) == 1
    assert items[0]["query_id"] == query_id
    assert items[0]["has_snapshot"] is True

    replay = client.get(f"/api/query/history/{query_id}", headers=viewer_headers)
    assert replay.status_code == 200
    assert replay.json()["answer"] == q_data["answer"]
    assert replay.json()["query_id"] == query_id

    # Cross-tenant user cannot see or replay the query
    beta_replay = client.get(f"/api/query/history/{query_id}", headers=beta_headers)
    assert beta_replay.status_code == 404

    # Admin restricts the cited document to private -> viewer replay is now blocked with 403
    acl_upd = client.put(
        f"/api/documents/{doc_id}/acl",
        headers=admin_headers,
        json={"visibility": "private", "allowed_roles": ["admin"]},
    )
    assert acl_upd.status_code == 200
    revoked_replay = client.get(f"/api/query/history/{query_id}", headers=viewer_headers)
    assert revoked_replay.status_code == 403


def test_document_reindex_preserves_acl_and_lists_entity_provenance(client: TestClient) -> None:
    admin_headers = {"X-API-Key": "dev-admin-key"}
    viewer_headers = {"X-API-Key": "dev-viewer-key"}

    up = client.post(
        "/api/documents/upload",
        headers=admin_headers,
        data={"visibility": "restricted", "allowed_roles": "admin,analyst"},
        files={
            "file": (
                "risk_brief.md",
                (
                    "# Risk Brief\n"
                    "Aurelia Financial Cloud operates Helios Payment Gateway in Frankfurt.\n"
                    "DORA Article 19 regulates Aurelia Financial Cloud.\n"
                ).encode("utf-8"),
                "text/markdown",
            )
        },
    )
    assert up.status_code == 200
    doc_id = up.json()["doc_id"]

    # Viewer cannot inspect entities of restricted doc or trigger re-index
    assert client.get(f"/api/documents/{doc_id}/entities", headers=viewer_headers).status_code == 403
    assert client.post(f"/api/documents/{doc_id}/reindex", headers=viewer_headers).status_code == 403

    # Admin inspects extracted entities for the document
    ents_resp = client.get(f"/api/documents/{doc_id}/entities", headers=admin_headers)
    assert ents_resp.status_code == 200
    ents = ents_resp.json()
    names = {e["canonical_name"] for e in ents}
    assert "Aurelia Financial Cloud" in names
    assert "Helios Payment Gateway" in names
    assert all(e["mention_count"] >= 1 for e in ents)

    # Admin re-indexes document -> succeeds, preserves restricted ACL, records audit event
    re_resp = client.post(f"/api/documents/{doc_id}/reindex", headers=admin_headers)
    assert re_resp.status_code == 200
    assert re_resp.json()["doc_id"] == doc_id
    assert re_resp.json()["entity_count"] >= 2

    docs_after = client.get("/api/documents", headers=admin_headers).json()
    doc_row = next(d for d in docs_after if d["doc_id"] == doc_id)
    assert doc_row["visibility"] == "restricted"
    assert sorted(doc_row["allowed_roles"]) == ["admin", "analyst"]

    logs = client.get("/api/audit-logs?page_size=20", headers=admin_headers).json()["items"]
    assert any(ev["action"] == "document.reindex" and ev["target_id"] == doc_id for ev in logs)


def test_custom_benchmark_evaluation_and_summary_deltas(client: TestClient) -> None:
    admin_headers = {"X-API-Key": "dev-admin-key"}
    viewer_headers = {"X-API-Key": "dev-viewer-key"}

    up = client.post(
        "/api/documents/upload",
        headers=admin_headers,
        data={"visibility": "tenant", "allowed_roles": "admin,analyst,viewer"},
        files={
            "file": (
                "custom_eval_doc.md",
                (
                    "# Core Ledger\n"
                    "Meridian Retail Bank relies on Helios Payment Gateway with 99.95% uptime SLA.\n"
                ).encode("utf-8"),
                "text/markdown",
            )
        },
    )
    assert up.status_code == 200

    # Viewer cannot run custom benchmark
    assert (
        client.post(
            "/api/evaluation/run",
            headers=viewer_headers,
            json={
                "questions": [
                    {
                        "question": "What uptime SLA does Helios Payment Gateway maintain?",
                        "expected_facts": ["99.95%"],
                    }
                ]
            },
        ).status_code
        == 403
    )

    # Admin runs custom 2-question evaluation suite (1 factual + 1 abstention)
    eval_resp = client.post(
        "/api/evaluation/run",
        headers=admin_headers,
        json={
            "dataset_label": "Custom SLA Verification Suite",
            "questions": [
                {
                    "question": "What uptime SLA is reported for Helios Payment Gateway?",
                    "expected_facts": ["99.95%", "Helios Payment Gateway"],
                    "should_abstain": False,
                    "category": "custom_sla",
                },
                {
                    "question": "What was the lunar mining yield of Saturn Quantum Corp in 2099?",
                    "expected_facts": [],
                    "should_abstain": True,
                    "category": "custom_abstention",
                },
            ],
        },
    )
    assert eval_resp.status_code == 200
    body = eval_resp.json()
    assert body["is_custom"] is True
    assert body["dataset_label"] == "Custom SLA Verification Suite"
    assert body["question_count"] == 2
    assert "summary_deltas" in body
    assert set(body["summary_deltas"].keys()) >= {
        "fact_recall_delta",
        "citation_accuracy_delta",
        "multi_doc_coverage_delta",
        "abstention_accuracy_delta",
        "latency_delta_ms",
    }
    assert body["hybrid_graphrag_summary"]["abstention_accuracy"] == 1.0


def test_graph_topology_analytics_and_acl_isolation(client: TestClient) -> None:
    admin_headers = {"X-API-Key": "dev-admin-key"}
    viewer_headers = {"X-API-Key": "dev-viewer-key"}

    client.post(
        "/api/documents/upload",
        headers=admin_headers,
        data={"visibility": "tenant", "allowed_roles": "admin,analyst,viewer"},
        files={
            "file": (
                "public_graph.md",
                (
                    "# Public Topology\n"
                    "Helios Payment Gateway depends on Chronos Consensus Engine.\n"
                    "Aurelia Financial Cloud operates Helios Payment Gateway.\n"
                ).encode("utf-8"),
                "text/markdown",
            )
        },
    )
    client.post(
        "/api/documents/upload",
        headers=admin_headers,
        data={"visibility": "private", "allowed_roles": "admin"},
        files={
            "file": (
                "private_vault.md",
                (
                    "# Private Vault\n"
                    "Shadow Vault Core caused Incident INC-2026-777.\n"
                ).encode("utf-8"),
                "text/markdown",
            )
        },
    )

    admin_analytics = client.get("/api/graph/analytics", headers=admin_headers)
    assert admin_analytics.status_code == 200
    a_data = admin_analytics.json()
    assert a_data["node_count"] >= 4
    assert a_data["edge_count"] >= 2
    assert a_data["connected_components"] >= 1
    assert 0.0 <= a_data["explicit_ratio"] <= 1.0
    assert len(a_data["top_hubs"]) >= 1

    viewer_analytics = client.get("/api/graph/analytics", headers=viewer_headers)
    assert viewer_analytics.status_code == 200
    v_data = viewer_analytics.json()
    viewer_hub_names = {h["canonical_name"] for h in v_data["top_hubs"]}
    assert "Shadow Vault Core" not in viewer_hub_names
    assert v_data["node_count"] < a_data["node_count"]


def test_frontend_v2_ui_modernization_and_public_sync() -> None:
    root = Path(__file__).resolve().parent.parent
    for folder in ("frontend", "public"):
        html = (root / folder / "index.html").read_text(encoding="utf-8")
        app_js = (root / folder / "app.js").read_text(encoding="utf-8")

        assert 'id="cmd-palette-modal"' in html
        assert 'id="btn-open-cmd-palette"' in html
        assert 'id="graph-analytics-panel"' in html
        assert 'id="top-hubs-list"' in html
        assert 'id="upload-dropzone"' in html
        assert 'id="doc-entities-modal"' in html
        assert 'id="query-doc-scope-container"' in html
        assert 'id="query-history-list"' in html
        assert 'id="btn-download-svg"' in html
        assert 'id="custom-eval-form"' in html

        assert "/api/graph/analytics" in app_js
        assert "/api/query/history" in app_js
        assert "/reindex" in app_js
        assert "openCommandPalette" in app_js
        assert "renderEvaluationReport" in app_js
