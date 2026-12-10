"""
Integration and unit tests for enterprise features added in PR 2:
- Feature A: QA citation verification grounding & ACL-scoped subgraph JSON/Markdown export
- Feature B: Dynamic tenant-scoped SQLite API keys CRUD, doc ACL scoping, expiry, and revocation
- Feature C: Upgraded interactive SVG graph renderer & frontend controls
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.auth import reset_rate_limiter_state
from backend.config import settings
from backend.database import get_db_connection, init_db
from backend.main import app, invalidate_runtime_config_cache
from backend.security import hash_api_key


@pytest.fixture()
def isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Configure an isolated SQLite DB per test."""
    db_file = str(tmp_path / "enterprise_features.db")
    monkeypatch.setattr(settings, "sqlite_db_path", db_file)
    invalidate_runtime_config_cache()
    reset_rate_limiter_state(db_file)
    init_db(db_file)
    return db_file


@pytest.fixture()
def client(isolated_db: str) -> TestClient:
    """Create a FastAPI TestClient wired to an isolated DB."""
    return TestClient(app)


def test_query_citation_verification_and_subgraph_export_acl(client: TestClient) -> None:
    admin_headers = {"X-API-Key": "dev-admin-key"}
    viewer_headers = {"X-API-Key": "dev-viewer-key"}

    up_public = client.post(
        "/api/documents/upload",
        headers=admin_headers,
        data={"visibility": "tenant", "allowed_roles": "admin,analyst,viewer"},
        files={
            "file": (
                "public_ops.md",
                (
                    "# Public Payment Telemetry\n"
                    "Helios Payment Gateway depends on Chronos Consensus Engine for deterministic settlement.\n"
                    "Vertex Clearing Hub operates settlement routing in Frankfurt.\n"
                ).encode("utf-8"),
                "text/markdown",
            )
        },
    )
    assert up_public.status_code == 200

    up_secret = client.post(
        "/api/documents/upload",
        headers=admin_headers,
        data={"visibility": "private", "allowed_roles": "admin"},
        files={
            "file": (
                "secret_audit.md",
                (
                    "# Restricted Settlement Vault\n"
                    "Obsidian Secret Ledger caused Incident INC-2026-999 during failover drills.\n"
                ).encode("utf-8"),
                "text/markdown",
            )
        },
    )
    assert up_secret.status_code == 200
    secret_doc_id = up_secret.json()["doc_id"]

    # Query verification returns citation_verification metadata and grounding ratio
    q_resp = client.post(
        "/api/query",
        headers=viewer_headers,
        json={"question": "What does Helios Payment Gateway depend on?", "strategy": "hybrid"},
    )
    assert q_resp.status_code == 200
    q_data = q_resp.json()
    assert q_data["abstained"] is False
    cv = q_data["citation_verification"]
    assert isinstance(cv, dict)
    assert cv["has_grounded_citation"] is True
    assert cv["unverified_citations"] == []
    assert cv["grounding_ratio"] == 1.0
    assert q_data["metrics"]["citation_grounding_ratio"] == 1.0

    # Admin JSON export includes both scopes & writes Content-Disposition + audit log
    exp_admin_json = client.get("/api/graph/export?format=json", headers=admin_headers)
    assert exp_admin_json.status_code == 200
    assert 'filename="graph-subgraph-export.json"' in exp_admin_json.headers.get("content-disposition", "")
    admin_json_body = exp_admin_json.json()
    admin_names = {n["canonical_name"] for n in admin_json_body["nodes"]}
    assert "Helios Payment Gateway" in admin_names
    assert "Obsidian Secret Ledger" in admin_names

    # Viewer Markdown export excludes private entities cleanly
    exp_viewer_md = client.get("/api/graph/export?format=markdown", headers=viewer_headers)
    assert exp_viewer_md.status_code == 200
    assert exp_viewer_md.headers.get("content-type", "").startswith("text/markdown")
    assert 'filename="graph-subgraph-export.md"' in exp_viewer_md.headers.get("content-disposition", "")
    md_text = exp_viewer_md.text
    assert "# Automated GraphRAG — Knowledge Graph Subgraph Export" in md_text
    assert "Helios Payment Gateway" in md_text
    assert "Obsidian Secret Ledger" not in md_text

    # Viewer requesting private doc_id in export is forbidden
    exp_denied = client.get(
        f"/api/graph/export?format=json&doc_id={secret_doc_id}",
        headers=viewer_headers,
    )
    assert exp_denied.status_code == 403

    # Verify audit event recorded
    logs_resp = client.get("/api/audit-logs?page_size=15", headers=admin_headers)
    assert logs_resp.status_code == 200
    actions = {ev["action"] for ev in logs_resp.json()["items"]}
    assert "graph.export" in actions


def test_dynamic_api_keys_crud_acl_expiry_and_revoke(client: TestClient) -> None:
    admin_headers = {"X-API-Key": "dev-admin-key"}
    analyst_headers = {"X-API-Key": "dev-analyst-key"}

    # Upload 2 documents to test per-key doc ACL scoping
    doc_a = client.post(
        "/api/documents/upload",
        headers=admin_headers,
        data={"visibility": "tenant", "allowed_roles": "admin,analyst,viewer"},
        files={
            "file": (
                "alpha_scope.md",
                b"# Alpha Service\nAlpha Core API depends on Redis Cluster.\n",
                "text/markdown",
            )
        },
    ).json()["doc_id"]
    doc_b = client.post(
        "/api/documents/upload",
        headers=admin_headers,
        data={"visibility": "tenant", "allowed_roles": "admin,analyst,viewer"},
        files={
            "file": (
                "beta_scope.md",
                b"# Beta Service\nBeta Ledger Gateway caused Incident INC-2026-888.\n",
                "text/markdown",
            )
        },
    ).json()["doc_id"]

    # Non-admin cannot create or list API keys
    assert client.get("/api/api-keys", headers=analyst_headers).status_code == 403
    assert (
        client.post(
            "/api/api-keys",
            headers=analyst_headers,
            json={"name": "Unauthorized Key", "role": "viewer"},
        ).status_code
        == 403
    )

    # Unknown document ID fails cleanly with 422
    bad_doc_resp = client.post(
        "/api/api-keys",
        headers=admin_headers,
        json={"name": "Bad Doc Scope Key", "role": "viewer", "allowed_doc_ids": ["nonexistent-doc"]},
    )
    assert bad_doc_resp.status_code == 422

    # Admin creates a doc-scoped dynamic API key
    create_resp = client.post(
        "/api/api-keys",
        headers=admin_headers,
        json={
            "name": "Alpha Pipeline Reader",
            "role": "viewer",
            "allowed_doc_ids": [doc_a],
            "expires_days": 30,
        },
    )
    assert create_resp.status_code == 201
    created = create_resp.json()
    raw_secret = created["api_key"]
    key_id = created["key_id"]
    assert raw_secret.startswith("agk_")
    assert created["key_prefix"] == raw_secret[:12]

    # GET /api/api-keys lists key metadata without plaintext or hash
    list_resp = client.get("/api/api-keys", headers=admin_headers)
    assert list_resp.status_code == 200
    keys = list_resp.json()
    assert len(keys) == 1
    assert keys[0]["key_id"] == key_id
    assert "key_hash" not in keys[0]
    assert "api_key" not in keys[0]

    # DB stores SHA-256 hash rather than plaintext
    with get_db_connection() as conn:
        db_row = conn.execute("SELECT key_hash FROM api_keys WHERE key_id = ?", (key_id,)).fetchone()
        assert db_row is not None
        assert db_row["key_hash"] == hash_api_key(raw_secret)

    # Dynamic key authenticates via X-API-Key AND Authorization: Bearer and enforces doc_a ACL
    dyn_headers = {"X-API-Key": raw_secret}
    who = client.get("/api/auth/whoami", headers=dyn_headers)
    assert who.status_code == 200
    assert who.json()["role"] == "viewer"
    assert who.json()["allowed_doc_ids"] == [doc_a]

    docs_visible = client.get("/api/documents", headers={"Authorization": f"Bearer {raw_secret}"})
    assert docs_visible.status_code == 200
    visible_ids = {d["doc_id"] for d in docs_visible.json()}
    assert visible_ids == {doc_a}
    assert doc_b not in visible_ids

    # Last_used_at should be recorded
    after_use_list = client.get("/api/api-keys", headers=admin_headers).json()
    assert after_use_list[0]["last_used_at"] is not None

    # Revoke the key -> immediate 401
    rev_resp = client.delete(f"/api/api-keys/{key_id}", headers=admin_headers)
    assert rev_resp.status_code == 200
    assert rev_resp.json()["status"] == "revoked"
    blocked = client.get("/api/auth/whoami", headers=dyn_headers)
    assert blocked.status_code == 401

    # Missing key returns 404
    assert client.delete("/api/api-keys/key-does-not-exist", headers=admin_headers).status_code == 404

    # Expired key is rejected with 401
    exp_resp = client.post(
        "/api/api-keys",
        headers=admin_headers,
        json={"name": "Soon Expired", "role": "viewer", "expires_days": 1},
    ).json()
    past_iso = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    with get_db_connection(immediate=True) as conn:
        conn.execute(
            "UPDATE api_keys SET expires_at = ? WHERE key_id = ?",
            (past_iso, exp_resp["key_id"]),
        )
    exp_check = client.get("/api/auth/whoami", headers={"X-API-Key": exp_resp["api_key"]})
    assert exp_check.status_code == 401


def test_frontend_svg_renderer_and_ui_enterprise_controls() -> None:
    root = Path(__file__).resolve().parent.parent
    for folder in ("frontend", "public"):
        renderer_js = (root / folder / "graph-renderer.js").read_text(encoding="utf-8")
        index_html = (root / folder / "index.html").read_text(encoding="utf-8")

        assert 'markerUnits="userSpaceOnUse"' in renderer_js
        assert "setFocusDepth(depth)" in renderer_js
        assert "_computePositions(nodes)" in renderer_js
        assert "total <= 4" in renderer_js
        assert 'stroke-width", "14"' in renderer_js
        assert "onClearSelection" in renderer_js

        assert 'id="btn-export-qa-json"' in index_html
        assert 'id="btn-export-qa-md"' in index_html
        assert 'id="btn-export-graph-json"' in index_html
        assert 'id="btn-export-graph-md"' in index_html
        assert 'id="graph-focus-depth"' in index_html
        assert 'value="CONCEPT"' in index_html
        assert 'id="api-key-form"' in index_html
