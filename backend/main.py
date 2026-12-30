"""FastAPI application entry point for Automated GraphRAG."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
import urllib.parse
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Literal, Optional, Set, Tuple

from fastapi import (
    BackgroundTasks,
    Body,
    Cookie,
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from backend.auth import (
    SESSION_COOKIE_NAME,
    authenticate_user_credentials,
    format_sanitized_user,
    get_authorized_doc_ids_for_principal,
    hash_password,
    record_audit_event,
    revoke_all_user_sessions,
    revoke_session_by_token,
    rotate_user_token_version_for_password_change,
    verify_password,
)
from backend.config import ROLE_PERMISSION_MATRIX, Principal, settings
from backend.database import get_db_connection, get_db_path, init_db
from backend.demo_fixtures import SYNTHETIC_DEMO_DOCUMENTS
from backend.evaluation import run_comparative_evaluation
from backend.generation import synthesize_grounded_answer, verify_answer_citations
from backend.graph_store import KnowledgeGraphStore, utc_now_iso
from backend.ingestion import compute_doc_id
from backend.pipeline import (
    ingest_and_index_document,
    ingest_and_index_document_async,
    mark_stale_running_jobs_failed,
    prepare_queued_document_and_job,
    run_background_ingestion_job,
)
from backend.retrieval import execute_hybrid_retrieval
from backend.schemas import (
    ApiKeyCreateRequest,
    ConfigUpdateRequest,
    CustomEvaluationRequest,
    DocumentACLUpdateRequest,
    DocumentSummary,
    LoginRequest,
    PasswordChangeRequest,
    QueryRequest,
    QueryResponse,
    UncertainMatchResolveRequest,
    UserCreateRequest,
    UserUpdateRequest,
)
from backend.security import (
    CypherGuard,
    hash_api_key,
    require_permission,
    require_role,
    resolve_principal,
    validate_upload_file,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("automated_graphrag")


RUNTIME_SETTING_ALLOWED_KEYS = {
    "llm_provider",
    "embedding_provider",
    "openai_model",
    "ollama_base_url",
    "ollama_model",
    "default_top_k_chunks",
    "default_max_graph_hops",
    "similarity_threshold",
    "chunk_size_chars",
    "chunk_overlap_chars",
}
_RUNTIME_CONFIG_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
RUNTIME_CONFIG_CACHE_TTL_SEC = 5.0
_INITIALIZED_DB_PATHS: Set[str] = set()
_INIT_DB_LOCK = threading.Lock()


def _ensure_db_initialized() -> Path:
    """Initialize SQLite schema once per resolved DB path per worker process."""
    resolved_path = get_db_path()
    key = str(resolved_path)
    with _INIT_DB_LOCK:
        if key not in _INITIALIZED_DB_PATHS or not resolved_path.exists():
            init_db(key)
            _INITIALIZED_DB_PATHS.add(key)
    return resolved_path


def validate_ollama_base_url(raw_url: str) -> str:
    """Validate ollama_base_url against SSRF targeting cloud metadata, private hosts in prod, or invalid schemes."""
    cleaned = raw_url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="ollama_base_url must be a valid http:// or https:// URL with a hostname.",
        )
    host = parsed.hostname.lower().strip("[]").rstrip(".")
    if host in {"metadata.google.internal", "metadata", "169.254.169.254", "fd00:ec2::254"}:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Blocked disallowed metadata host in ollama_base_url.",
        )
    # Reject bare numeric/hex/octal IPv4 obfuscations such as 2130706433, 0x7f000001, or 0177.0.0.1
    if host.isdigit() or host.startswith("0x") or (
        "." in host and all(part.isdigit() for part in host.split(".")) and any(len(p) > 1 and p.startswith("0") for p in host.split("."))
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Disallowed non-canonical numeric IP representation in ollama_base_url.",
        )
    try:
        ip_obj = ipaddress.ip_address(host)
        ip_targets = [ip_obj]
        mapped_v4 = getattr(ip_obj, "ipv4_mapped", None)
        if mapped_v4 is not None:
            ip_targets.append(mapped_v4)
        for target_ip in ip_targets:
            if (
                target_ip.is_link_local
                or target_ip.is_multicast
                or target_ip.is_unspecified
                or target_ip.is_reserved
                or (settings.is_production and (target_ip.is_private or target_ip.is_loopback))
            ):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="Disallowed link-local, metadata, multicast, reserved, or internal IP address in ollama_base_url.",
                )
    except ValueError:
        pass
    return cleaned


def _get_persisted_runtime_overrides(
    use_cache: bool = True, tenant_id: Optional[str] = None
) -> Dict[str, Any]:
    """Read runtime configuration overrides from `runtime_settings` and tenant-scoped `tenant_runtime_settings`."""
    db_key = f"{get_db_path()}::{tenant_id or '__global__'}"
    now_mono = time.monotonic()
    if use_cache and db_key in _RUNTIME_CONFIG_CACHE:
        cached_at, cached_vals = _RUNTIME_CONFIG_CACHE[db_key]
        if now_mono - cached_at < RUNTIME_CONFIG_CACHE_TTL_SEC:
            return dict(cached_vals)

    overrides: Dict[str, Any] = {}
    try:
        with get_db_connection() as conn:
            rows = conn.execute(
                "SELECT setting_key, value_json FROM runtime_settings"
            ).fetchall()
            for r in rows:
                k = str(r["setting_key"])
                if k in RUNTIME_SETTING_ALLOWED_KEYS:
                    overrides[k] = json.loads(r["value_json"])
            if tenant_id:
                t_rows = conn.execute(
                    "SELECT setting_key, value_json FROM tenant_runtime_settings WHERE tenant_id = ?",
                    (tenant_id,),
                ).fetchall()
                for r in t_rows:
                    k = str(r["setting_key"])
                    if k in RUNTIME_SETTING_ALLOWED_KEYS:
                        overrides[k] = json.loads(r["value_json"])
    except Exception:
        return {}

    _RUNTIME_CONFIG_CACHE[db_key] = (now_mono, dict(overrides))
    return overrides


def load_persisted_runtime_config() -> None:
    """Apply persisted default-tenant/global runtime_settings overrides onto runtime settings."""
    overrides = _get_persisted_runtime_overrides(
        use_cache=False, tenant_id=settings.initial_admin_tenant
    )
    for k, v in overrides.items():
        if hasattr(settings, k):
            setattr(settings, k, v)


def invalidate_runtime_config_cache() -> None:
    """Clear cached runtime_settings for the active database across all tenants."""
    prefix = f"{get_db_path()}::"
    for k in [key for key in _RUNTIME_CONFIG_CACHE if key.startswith(prefix)]:
        _RUNTIME_CONFIG_CACHE.pop(k, None)


@asynccontextmanager
async def lifespan(app: FastAPI) -> Iterator[None]:
    """Validate production security invariants, initialize SQLite schema, and recover stale jobs."""
    settings.validate_production_security()
    resolved_path = get_db_path()
    init_db(str(resolved_path))
    with _INIT_DB_LOCK:
        _INITIALIZED_DB_PATHS.add(str(resolved_path))
    load_persisted_runtime_config()
    recovered = mark_stale_running_jobs_failed(str(resolved_path))
    if recovered:
        logger.warning("Marked %d interrupted indexing job(s) from prior run as failed.", recovered)
    logger.info("Automated GraphRAG database schema initialized at %s", resolved_path)
    yield


app = FastAPI(
    title="Automated GraphRAG Enterprise API",
    version="1.1.0",
    description=(
        "Production-oriented Automated GraphRAG system with structure-aware ingestion, "
        "schema-validated extraction, entity resolution, provenance-backed knowledge graph, "
        "hybrid retrieval, evidence-grounded synthesis, and RBAC + Document ACL security."
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.parse_allowed_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-CSRF-Token", "X-API-Key"],
)


@app.middleware("http")
async def vercel_path_rewrite_middleware(request: Request, call_next):
    """Restore original API path if request was rewritten to index.py on Vercel."""
    scope = request.scope
    current_path = scope.get("path", "")
    is_vercel_rewrite = bool(os.environ.get("VERCEL")) or current_path in ("/api/index.py", "/api/index")
    if is_vercel_rewrite and current_path in ("/api/index.py", "/api/index", "/api", "/api/"):
        headers = request.headers
        target_path = (
            headers.get("x-matched-path")
            or headers.get("x-invoke-path")
            or headers.get("x-forwarded-uri")
            or headers.get("x-original-url")
        )
        if (not target_path or target_path in ("/api", "/api/index.py", "/api/index")) and "__url" in request.query_params:
            target_path = request.query_params.get("__url", "")

        if target_path and target_path.startswith("/api/"):
            raw_qs = scope.get("query_string", b"").decode("utf-8")
            params = urllib.parse.parse_qs(raw_qs, keep_blank_values=True)
            params.pop("__url", None)
            if "?" in target_path:
                clean_path, embedded_qs = target_path.split("?", 1)
                for ek, ev in urllib.parse.parse_qs(embedded_qs, keep_blank_values=True).items():
                    if ek != "__url" and ek not in params:
                        params[ek] = ev
            else:
                clean_path = target_path
            scope["query_string"] = urllib.parse.urlencode(params, doseq=True).encode("utf-8")
            scope["path"] = clean_path
            scope["raw_path"] = clean_path.encode("utf-8")

    return await call_next(request)


def _client_ip(request: Request) -> str:
    """Resolve caller IP address safely for rate limiting and audit logging."""
    if settings.trust_proxy_headers:
        xff = request.headers.get("x-forwarded-for", "").strip()
        if xff:
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            # Prefer the rightmost client IP added by the edge proxy unless single hop
            for candidate in reversed(parts):
                try:
                    ipaddress.ip_address(candidate)
                    return candidate[:64]
                except ValueError:
                    continue
        real_ip = request.headers.get("x-real-ip", "").strip()
        if real_ip:
            try:
                ipaddress.ip_address(real_ip)
                return real_ip[:64]
            except ValueError:
                pass
    if request.client and request.client.host:
        return request.client.host
    return "127.0.0.1"


@app.get("/api/auth/client-config")
def get_auth_client_config() -> Dict[str, Any]:
    """Return non-sensitive client authentication flags (quick-fill disabled in production)."""
    return {
        "app_env": settings.app_env,
        "quick_fill_enabled": settings.quick_fill_enabled,
    }


@app.get("/api/health")
def health_check() -> Dict[str, Any]:
    """System health check without leaking secrets."""
    _ensure_db_initialized()
    with get_db_connection() as conn:
        doc_count = conn.execute("SELECT COUNT(*) AS c FROM documents").fetchone()["c"]
    return {
        "status": "healthy",
        "version": "1.1.0",
        "graph_backend": settings.graph_backend,
        "llm_provider": settings.llm_provider,
        "embedding_provider": settings.embedding_provider,
        "total_documents_all_tenants": int(doc_count),
        "timestamp": utc_now_iso(),
    }


# ==============================================================================
# AUTHENTICATION & SESSION MANAGEMENT ENDPOINTS
# ==============================================================================


@app.post("/api/auth/login")
def login_endpoint(
    req: LoginRequest,
    request: Request,
    response: Response,
) -> Dict[str, Any]:
    """
    Authenticate user with username/email and password.
    Sets an HttpOnly, SameSite=Lax session cookie and returns CSRF token + user profile.
    """
    _ensure_db_initialized()
    ip_addr = _client_ip(request)
    user_agent = request.headers.get("user-agent", "")
    auth_result = authenticate_user_credentials(
        identifier=req.identifier,
        password=req.password,
        ip_address=ip_addr,
        user_agent=user_agent,
    )

    max_age_seconds = max(300, settings.session_ttl_minutes * 60)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=auth_result["session_token"],
        httponly=True,
        samesite="lax",
        secure=settings.effective_cookie_secure,
        max_age=max_age_seconds,
        path="/",
    )

    user_dict = auth_result["user"]
    role = user_dict.get("role", "viewer")
    return {
        "status": "authenticated",
        "user": user_dict,
        "csrf_token": auth_result["csrf_token"],
        "session_token": auth_result["session_token"],
        "expires_at": auth_result["expires_at"],
        "permissions": ROLE_PERMISSION_MATRIX.get(role, []),
    }


@app.post("/api/auth/logout")
def logout_endpoint(
    request: Request,
    response: Response,
    session_cookie: Optional[str] = Cookie(default=None, alias=SESSION_COOKIE_NAME),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Revoke the caller's active server-side session and clear session cookie."""
    token_to_revoke: Optional[str] = None
    if authorization and authorization.lower().startswith("bearer "):
        token_to_revoke = authorization[7:].strip()
    if not token_to_revoke:
        token_to_revoke = session_cookie

    revoked = False
    if token_to_revoke:
        revoked = revoke_session_by_token(token_to_revoke)

    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.effective_cookie_secure,
    )
    record_audit_event(
        tenant_id=principal.tenant_id,
        actor_user_id=principal.user_id,
        actor_username=principal.username,
        actor_role=principal.role,
        action="auth.logout",
        target_type="session",
        target_id=principal.user_id,
        status="success",
        ip_address=_client_ip(request),
        details={"session_revoked": revoked},
    )
    return {"status": "logged_out", "session_revoked": revoked}


@app.post("/api/auth/change-password")
def change_password_endpoint(
    req: PasswordChangeRequest,
    request: Request,
    response: Response,
    session_cookie: Optional[str] = Cookie(default=None, alias=SESSION_COOKIE_NAME),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Verify current password, update to a new hashed password, rotate token_version, and log audit event."""
    if req.current_password == req.new_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password must be different from your current password.",
        )

    denied_pw_mismatch = False
    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT user_id, password_hash FROM users WHERE tenant_id = ? AND user_id = ?",
            (principal.tenant_id, principal.user_id),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="User account record not found.")

        if not verify_password(req.current_password, row["password_hash"]):
            denied_pw_mismatch = True
        else:
            new_hash = hash_password(req.new_password)
            conn.execute(
                "UPDATE users SET password_hash = ?, updated_at = ? WHERE tenant_id = ? AND user_id = ?",
                (new_hash, utc_now_iso(), principal.tenant_id, principal.user_id),
            )

    if denied_pw_mismatch:
        record_audit_event(
            tenant_id=principal.tenant_id,
            actor_user_id=principal.user_id,
            actor_username=principal.username,
            actor_role=principal.role,
            action="auth.change_password",
            target_type="user",
            target_id=principal.user_id,
            status="denied",
            ip_address=_client_ip(request),
            details={"reason": "incorrect_current_password"},
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password verification failed.",
        )

    current_token: Optional[str] = None
    if authorization and authorization.lower().startswith("bearer "):
        current_token = authorization[7:].strip()
    if not current_token:
        current_token = session_cookie

    refreshed = rotate_user_token_version_for_password_change(
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        current_raw_token=current_token,
        ip_address=_client_ip(request),
        user_agent=request.headers.get("user-agent", ""),
    )
    if refreshed:
        max_age_seconds = max(300, settings.session_ttl_minutes * 60)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=refreshed["session_token"],
            httponly=True,
            samesite="lax",
            secure=settings.effective_cookie_secure,
            max_age=max_age_seconds,
            path="/",
        )

    record_audit_event(
        tenant_id=principal.tenant_id,
        actor_user_id=principal.user_id,
        actor_username=principal.username,
        actor_role=principal.role,
        action="auth.change_password",
        target_type="user",
        target_id=principal.user_id,
        status="success",
        ip_address=_client_ip(request),
        details={"sessions_rotated": True},
    )
    out: Dict[str, Any] = {"status": "password_updated"}
    if refreshed:
        out["session_token"] = refreshed["session_token"]
        out["csrf_token"] = refreshed["csrf_token"]
    return out


@app.get("/api/auth/whoami")
def whoami(principal: Principal = Depends(resolve_principal)) -> Dict[str, Any]:
    """Return caller's verified principal identity, role, and permission set."""
    data = principal.model_dump()
    data["permissions"] = ROLE_PERMISSION_MATRIX.get(principal.role, [])
    data["role_permission_matrix"] = ROLE_PERMISSION_MATRIX
    return data


@app.get("/api/auth/permissions")
def get_permission_matrix(
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Return the documented RBAC permission matrix and the caller's active permissions."""
    return {
        "caller_role": principal.role,
        "caller_permissions": ROLE_PERMISSION_MATRIX.get(principal.role, []),
        "matrix": ROLE_PERMISSION_MATRIX,
    }


# ==============================================================================
# USER MANAGEMENT & AUDIT LOG ENDPOINTS (ADMIN ONLY)
# ==============================================================================


@app.get("/api/users")
def list_users(
    search: Optional[str] = Query(default=None, max_length=120),
    role: Optional[str] = Query(default=None),
    is_active: Optional[bool] = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """List users in the admin's tenant with search, filtering, and pagination."""
    require_permission(principal, "users:read")
    t_id = principal.tenant_id

    clauses = ["tenant_id = ?"]
    params: List[Any] = [t_id]

    if search and search.strip():
        q = f"%{search.strip().lower()}%"
        clauses.append("(LOWER(username) LIKE ? OR LOWER(email) LIKE ? OR LOWER(full_name) LIKE ?)")
        params.extend([q, q, q])

    if role and role in ("admin", "analyst", "viewer"):
        clauses.append("role = ?")
        params.append(role)

    if is_active is not None:
        clauses.append("is_active = ?")
        params.append(1 if is_active else 0)

    where_sql = " AND ".join(clauses)
    offset = (page - 1) * page_size
    now_iso = utc_now_iso()

    with get_db_connection() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) AS c FROM users WHERE {where_sql}",
            tuple(params),
        ).fetchone()["c"]

        rows = conn.execute(
            f"""
            SELECT user_id, tenant_id, username, email, full_name, role,
                   is_active, allowed_doc_ids_json, created_at, updated_at, last_login_at
            FROM users
            WHERE {where_sql}
            ORDER BY created_at ASC
            LIMIT ? OFFSET ?
            """,
            tuple(params + [page_size, offset]),
        ).fetchall()

        users_out: List[Dict[str, Any]] = []
        for r in rows:
            u = format_sanitized_user(r)
            active_sess = conn.execute(
                """
                SELECT COUNT(*) AS c FROM user_sessions
                WHERE user_id = ? AND revoked_at IS NULL AND expires_at > ?
                """,
                (u["user_id"], now_iso),
            ).fetchone()["c"]
            u["active_sessions"] = int(active_sess)
            users_out.append(u)

    return {
        "items": users_out,
        "total": int(total),
        "page": page,
        "page_size": page_size,
        "total_pages": max(1, (int(total) + page_size - 1) // page_size),
    }


@app.post("/api/users", status_code=status.HTTP_201_CREATED)
def create_user(
    req: UserCreateRequest,
    request: Request,
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Create a new user account within the administrator's tenant."""
    require_permission(principal, "users:manage")
    t_id = principal.tenant_id
    username_clean = req.username.strip().lower()
    email_clean = req.email.strip().lower()

    if "@" not in email_clean or "." not in email_clean.split("@")[-1]:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Please provide a valid email address.",
        )

    now = utc_now_iso()
    user_id = f"user-{secrets.token_hex(6)}"
    pw_hash = hash_password(req.password)
    allowed_docs_json = (
        json.dumps(req.allowed_doc_ids) if req.allowed_doc_ids is not None else '["*"]'
    )

    try:
        with get_db_connection(immediate=True) as conn:
            existing = conn.execute(
                "SELECT user_id, username, email FROM users WHERE LOWER(username) = ? OR LOWER(email) = ?",
                (username_clean, email_clean),
            ).fetchone()
            if existing:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="A user with that username or email already exists.",
                )

            conn.execute(
                """
                INSERT INTO users (
                    user_id, tenant_id, username, email, full_name, password_hash,
                    role, is_active, allowed_doc_ids_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    t_id,
                    username_clean,
                    email_clean,
                    req.full_name.strip(),
                    pw_hash,
                    req.role,
                    1 if req.is_active else 0,
                    allowed_docs_json,
                    now,
                    now,
                ),
            )
            created_row = conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
    except sqlite3.IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A user with that username or email already exists.",
        ) from exc

    sanitized = format_sanitized_user(created_row)
    sanitized["active_sessions"] = 0

    record_audit_event(
        tenant_id=t_id,
        actor_user_id=principal.user_id,
        actor_username=principal.username,
        actor_role=principal.role,
        action="users.create",
        target_type="user",
        target_id=user_id,
        status="success",
        ip_address=_client_ip(request),
        details={
            "created_username": username_clean,
            "role": req.role,
            "is_active": req.is_active,
            "restricted_doc_scope": bool(req.allowed_doc_ids and req.allowed_doc_ids != ["*"]),
        },
    )
    return sanitized


@app.patch("/api/users/{user_id}")
def update_user(
    user_id: str,
    req: UserUpdateRequest,
    request: Request,
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Update a user's profile, role, active status, document access scope, or password."""
    require_permission(principal, "users:manage")
    t_id = principal.tenant_id

    new_pw_hash = hash_password(req.new_password) if req.new_password else None
    try:
        with get_db_connection(immediate=True) as conn:
            target = conn.execute(
                "SELECT * FROM users WHERE tenant_id = ? AND user_id = ?",
                (t_id, user_id),
            ).fetchone()
            if not target:
                raise HTTPException(status_code=404, detail="User not found in tenant scope.")

            # Prevent self-lockout or self-demotion
            if user_id == principal.user_id:
                if req.is_active is False:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Administrators cannot deactivate their own active account.",
                    )
                if req.role is not None and req.role != "admin":
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Administrators cannot demote their own role.",
                    )

            # Prevent removing or deactivating the last active admin in the tenant
            if target["role"] == "admin" and (
                (req.role is not None and req.role != "admin") or req.is_active is False
            ):
                other_admins = conn.execute(
                    """
                    SELECT COUNT(*) AS c FROM users
                    WHERE tenant_id = ? AND role = 'admin' AND is_active = 1 AND user_id != ?
                    """,
                    (t_id, user_id),
                ).fetchone()["c"]
                if int(other_admins) == 0:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Cannot deactivate or demote the last active administrator in the tenant.",
                    )

            updates: List[str] = []
            params: List[Any] = []
            audit_changes: Dict[str, Any] = {}
            revoke_sessions_needed = False

            if req.full_name is not None:
                updates.append("full_name = ?")
                params.append(req.full_name.strip())
                audit_changes["full_name"] = req.full_name.strip()

            if req.email is not None:
                email_clean = req.email.strip().lower()
                if "@" not in email_clean:
                    raise HTTPException(status_code=422, detail="Invalid email address.")
                dup = conn.execute(
                    "SELECT user_id FROM users WHERE LOWER(email) = ? AND user_id != ?",
                    (email_clean, user_id),
                ).fetchone()
                if dup:
                    raise HTTPException(status_code=409, detail="Email is already in use by another user.")
                updates.append("email = ?")
                params.append(email_clean)
                audit_changes["email"] = email_clean

            if req.role is not None and req.role != target["role"]:
                updates.append("role = ?")
                params.append(req.role)
                audit_changes["old_role"] = target["role"]
                audit_changes["new_role"] = req.role
                revoke_sessions_needed = True

            if req.is_active is not None and bool(req.is_active) != bool(target["is_active"]):
                updates.append("is_active = ?")
                params.append(1 if req.is_active else 0)
                audit_changes["is_active"] = req.is_active
                if not req.is_active:
                    revoke_sessions_needed = True

            # Check if allowed_doc_ids was explicitly provided in payload (including null to clear restriction)
            raw_fields_set = getattr(req, "model_fields_set", set())
            if "allowed_doc_ids" in raw_fields_set:
                allowed_json = (
                    json.dumps(req.allowed_doc_ids) if req.allowed_doc_ids is not None else '["*"]'
                )
                if allowed_json != target["allowed_doc_ids_json"]:
                    revoke_sessions_needed = True
                updates.append("allowed_doc_ids_json = ?")
                params.append(allowed_json)
                audit_changes["allowed_doc_ids"] = req.allowed_doc_ids

            if new_pw_hash:
                updates.append("password_hash = ?")
                params.append(new_pw_hash)
                audit_changes["password_reset_by_admin"] = True
                revoke_sessions_needed = True

            if updates:
                updates.append("updated_at = ?")
                params.append(utc_now_iso())
                params.extend([t_id, user_id])
                conn.execute(
                    f"UPDATE users SET {', '.join(updates)} WHERE tenant_id = ? AND user_id = ?",
                    tuple(params),
                )

            updated_row = conn.execute(
                "SELECT * FROM users WHERE tenant_id = ? AND user_id = ?",
                (t_id, user_id),
            ).fetchone()
    except sqlite3.IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email or username conflict while updating user.",
        ) from exc

    revoked_count = 0
    if revoke_sessions_needed:
        revoked_count = revoke_all_user_sessions(t_id, user_id)
        audit_changes["revoked_sessions"] = revoked_count

    record_audit_event(
        tenant_id=t_id,
        actor_user_id=principal.user_id,
        actor_username=principal.username,
        actor_role=principal.role,
        action="users.update",
        target_type="user",
        target_id=user_id,
        status="success",
        ip_address=_client_ip(request),
        details=audit_changes,
    )

    sanitized = format_sanitized_user(updated_row)
    with get_db_connection() as conn:
        active_sess = conn.execute(
            """
            SELECT COUNT(*) AS c FROM user_sessions
            WHERE user_id = ? AND revoked_at IS NULL AND expires_at > ?
            """,
            (user_id, utc_now_iso()),
        ).fetchone()["c"]
        sanitized["active_sessions"] = int(active_sess)
    return sanitized


@app.post("/api/users/{user_id}/revoke-sessions")
def revoke_user_sessions_endpoint(
    user_id: str,
    request: Request,
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Revoke all active sessions for a specific user in the administrator's tenant."""
    require_permission(principal, "users:manage")
    t_id = principal.tenant_id
    with get_db_connection() as conn:
        target = conn.execute(
            "SELECT user_id, username FROM users WHERE tenant_id = ? AND user_id = ?",
            (t_id, user_id),
        ).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="User not found in tenant scope.")

    count = revoke_all_user_sessions(t_id, user_id)
    record_audit_event(
        tenant_id=t_id,
        actor_user_id=principal.user_id,
        actor_username=principal.username,
        actor_role=principal.role,
        action="users.revoke_sessions",
        target_type="user",
        target_id=user_id,
        status="success",
        ip_address=_client_ip(request),
        details={"target_username": target["username"], "revoked_count": count},
    )
    return {"status": "sessions_revoked", "user_id": user_id, "revoked_count": count}


@app.get("/api/audit-logs")
def list_audit_logs(
    action: Optional[str] = Query(default=None),
    status_filter: Optional[str] = Query(default=None, alias="status"),
    search: Optional[str] = Query(default=None, max_length=120),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=30, ge=1, le=100),
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Return security and administrative audit logs for the caller's tenant (Admin only)."""
    require_permission(principal, "audit:read")
    t_id = principal.tenant_id

    clauses = ["tenant_id = ?"]
    params: List[Any] = [t_id]

    if action and action.strip():
        clauses.append("action = ?")
        params.append(action.strip())

    if status_filter and status_filter.strip():
        clauses.append("outcome = ?")
        params.append(status_filter.strip())

    if search and search.strip():
        q = f"%{search.strip().lower()}%"
        clauses.append(
            "(LOWER(actor_user_id) LIKE ? OR LOWER(action) LIKE ? OR LOWER(COALESCE(target_id, '')) LIKE ?)"
        )
        params.extend([q, q, q])

    where_sql = " AND ".join(clauses)
    offset = (page - 1) * page_size

    with get_db_connection() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) AS c FROM audit_logs WHERE {where_sql}",
            tuple(params),
        ).fetchone()["c"]

        rows = conn.execute(
            f"""
            SELECT audit_id, tenant_id, actor_user_id, actor_role,
                   action, target_type, target_id, outcome, ip_address, details_json, created_at
            FROM audit_logs
            WHERE {where_sql}
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            tuple(params + [page_size, offset]),
        ).fetchall()

    items: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        try:
            details = json.loads(d.pop("details_json", "{}") or "{}")
        except Exception:
            details = {}
        d["details"] = details
        d["status"] = d["outcome"]
        d["actor_username"] = details.get("actor_username") or d["actor_user_id"]
        items.append(d)

    return {
        "items": items,
        "total": int(total),
        "page": page,
        "page_size": page_size,
        "total_pages": max(1, (int(total) + page_size - 1) // page_size),
    }


# ==============================================================================
# OVERVIEW, DOCUMENT INGESTION, ACL MANAGEMENT & GRAPH ENDPOINTS
# ==============================================================================


@app.get("/api/overview")
def get_overview_metrics(
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Return verified dashboard metrics scoped to the caller's tenant and authorized documents."""
    t_id = principal.tenant_id
    auth_doc_ids = get_authorized_doc_ids_for_principal(principal)

    if not auth_doc_ids:
        return {
            "tenant_id": t_id,
            "documents": {"total": 0, "completed": 0, "failed": 0, "synthetic_demo_count": 0},
            "knowledge_graph": {
                "chunks": 0,
                "entities": 0,
                "relationships": 0,
                "explicit_relationships": 0,
                "inferred_relationships": 0,
                "communities": 0,
                "uncertain_entity_matches": 0,
                "entity_types": [],
                "relationship_types": [],
            },
            "queries": {
                "total": 0,
                "avg_latency_ms": 0.0,
                "abstained": 0,
                "prompt_injections_blocked": 0,
            },
        }

    placeholders = ",".join("?" for _ in auth_doc_ids)
    doc_params: Tuple[Any, ...] = (t_id, *auth_doc_ids)

    with get_db_connection() as conn:
        doc_stats = conn.execute(
            f"""
            SELECT
                COUNT(*) AS total_docs,
                SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_docs,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_docs,
                SUM(CASE WHEN is_synthetic_demo = 1 THEN 1 ELSE 0 END) AS demo_docs
            FROM documents
            WHERE tenant_id = ? AND doc_id IN ({placeholders})
            """,
            doc_params,
        ).fetchone()

        chunk_count = conn.execute(
            f"SELECT COUNT(*) AS c FROM chunks WHERE tenant_id = ? AND doc_id IN ({placeholders})",
            doc_params,
        ).fetchone()["c"]

        entity_count = conn.execute(
            f"""
            SELECT COUNT(DISTINCT entity_id) AS c
            FROM entity_mentions
            WHERE tenant_id = ? AND doc_id IN ({placeholders})
            """,
            doc_params,
        ).fetchone()["c"]

        rel_stats = conn.execute(
            f"""
            SELECT
                COUNT(*) AS total_edges,
                SUM(CASE WHEN is_inferred = 0 THEN 1 ELSE 0 END) AS explicit_edges,
                SUM(CASE WHEN is_inferred = 1 THEN 1 ELSE 0 END) AS inferred_edges
            FROM relationships
            WHERE tenant_id = ? AND doc_id IN ({placeholders})
            """,
            doc_params,
        ).fetchone()

        store = KnowledgeGraphStore()
        auth_communities = store.get_communities(t_id, doc_ids=auth_doc_ids)
        comm_count = len(auth_communities)

        uncertain_count = conn.execute(
            f"""
            SELECT COUNT(*) AS c FROM uncertain_matches um
            WHERE um.tenant_id = ? AND um.status = 'pending' AND um.doc_id IN ({placeholders})
              AND EXISTS (
                  SELECT 1 FROM entity_mentions ema
                  WHERE ema.tenant_id = um.tenant_id AND ema.entity_id = um.entity_a_id AND ema.doc_id IN ({placeholders})
              )
              AND EXISTS (
                  SELECT 1 FROM entity_mentions emb
                  WHERE emb.tenant_id = um.tenant_id AND emb.entity_id = um.entity_b_id AND emb.doc_id IN ({placeholders})
              )
            """,
            (t_id, *auth_doc_ids, *auth_doc_ids, *auth_doc_ids),
        ).fetchone()["c"]

        query_stats = conn.execute(
            """
            SELECT
                COUNT(*) AS total_queries,
                AVG(latency_ms) AS avg_latency_ms,
                SUM(CASE WHEN abstained = 1 THEN 1 ELSE 0 END) AS abstained_queries,
                SUM(prompt_injection_blocked) AS total_injections_blocked
            FROM query_logs
            WHERE tenant_id = ? AND (? = 'admin' OR user_id = ?)
            """,
            (t_id, principal.role, principal.user_id),
        ).fetchone()

        entity_type_rows = conn.execute(
            f"""
            SELECT e.entity_type, COUNT(DISTINCT e.entity_id) AS count
            FROM entities e
            JOIN entity_mentions em ON e.tenant_id = em.tenant_id AND e.entity_id = em.entity_id
            WHERE e.tenant_id = ? AND em.doc_id IN ({placeholders})
            GROUP BY e.entity_type
            ORDER BY count DESC
            """,
            doc_params,
        ).fetchall()

        rel_type_rows = conn.execute(
            f"""
            SELECT relationship_type, COUNT(*) AS count
            FROM relationships
            WHERE tenant_id = ? AND doc_id IN ({placeholders})
            GROUP BY relationship_type
            ORDER BY count DESC
            """,
            doc_params,
        ).fetchall()

    return {
        "tenant_id": t_id,
        "documents": {
            "total": int(doc_stats["total_docs"] or 0),
            "completed": int(doc_stats["completed_docs"] or 0),
            "failed": int(doc_stats["failed_docs"] or 0),
            "synthetic_demo_count": int(doc_stats["demo_docs"] or 0),
        },
        "knowledge_graph": {
            "chunks": int(chunk_count or 0),
            "entities": int(entity_count or 0),
            "relationships": int(rel_stats["total_edges"] or 0),
            "explicit_relationships": int(rel_stats["explicit_edges"] or 0),
            "inferred_relationships": int(rel_stats["inferred_edges"] or 0),
            "communities": int(comm_count or 0),
            "uncertain_entity_matches": int(uncertain_count or 0),
            "entity_types": [dict(r) for r in entity_type_rows],
            "relationship_types": [dict(r) for r in rel_type_rows],
        },
        "queries": {
            "total": int(query_stats["total_queries"] or 0),
            "avg_latency_ms": round(float(query_stats["avg_latency_ms"] or 0.0), 2),
            "abstained": int(query_stats["abstained_queries"] or 0),
            "prompt_injections_blocked": int(query_stats["total_injections_blocked"] or 0),
        },
    }


@app.get("/api/documents", response_model=List[DocumentSummary])
def list_documents(
    principal: Principal = Depends(resolve_principal),
) -> List[DocumentSummary]:
    """List documents in the caller's tenant that the caller is authorized to view."""
    require_permission(principal, "documents:read")
    t_id = principal.tenant_id
    auth_doc_ids = set(get_authorized_doc_ids_for_principal(principal))
    if not auth_doc_ids:
        return []

    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT doc_id, tenant_id, filename, mime_type, file_size, sha256,
                   status, is_synthetic_demo, owner_user_id, visibility,
                   allowed_roles_json, allowed_user_ids_json,
                   error_message, metadata_json, created_at, updated_at
            FROM documents
            WHERE tenant_id = ?
            ORDER BY updated_at DESC
            """,
            (t_id,),
        ).fetchall()

        results: List[DocumentSummary] = []
        for r in rows:
            did = r["doc_id"]
            if did not in auth_doc_ids:
                continue
            c_cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM chunks WHERE tenant_id = ? AND doc_id = ?",
                (t_id, did),
            ).fetchone()["c"]
            e_cnt = conn.execute(
                "SELECT COUNT(DISTINCT entity_id) AS c FROM entity_mentions WHERE tenant_id = ? AND doc_id = ?",
                (t_id, did),
            ).fetchone()["c"]
            r_cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM relationships WHERE tenant_id = ? AND doc_id = ?",
                (t_id, did),
            ).fetchone()["c"]
            meta = json.loads(r["metadata_json"] or "{}")
            try:
                allowed_roles = json.loads(r["allowed_roles_json"] or '["admin","analyst","viewer"]')
            except Exception:
                allowed_roles = ["admin", "analyst", "viewer"]
            try:
                allowed_users = json.loads(r["allowed_user_ids_json"] or "[]")
            except Exception:
                allowed_users = []

            results.append(
                DocumentSummary(
                    doc_id=did,
                    tenant_id=r["tenant_id"],
                    filename=r["filename"],
                    mime_type=r["mime_type"],
                    file_size=int(r["file_size"]),
                    sha256=r["sha256"],
                    status=r["status"],
                    is_synthetic_demo=bool(r["is_synthetic_demo"]),
                    owner_user_id=r["owner_user_id"] or "user-admin",
                    visibility=r["visibility"] or "tenant",
                    allowed_roles=allowed_roles,
                    allowed_user_ids=allowed_users,
                    chunk_count=int(c_cnt),
                    entity_count=int(e_cnt),
                    relationship_count=int(r_cnt),
                    error_message=r["error_message"],
                    created_at=r["created_at"],
                    updated_at=r["updated_at"],
                    metadata=meta,
                )
            )
    return results


def _is_serverless_runtime() -> bool:
    """Detect ephemeral serverless runtimes (e.g. Vercel/AWS Lambda) where background tasks freeze on return."""
    return bool(
        os.environ.get("VERCEL")
        or os.environ.get("AWS_LAMBDA_FUNCTION_NAME")
        or os.environ.get("LAMBDA_TASK_ROOT")
    )


@app.post("/api/documents/upload")
async def upload_document(
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    is_synthetic_demo: bool = Form(default=False),
    visibility: str = Form(default="tenant"),
    allowed_roles: Optional[str] = Form(default=None),
    async_mode: bool = Query(default=False),
    principal: Principal = Depends(resolve_principal),
) -> Any:
    """Validate, ingest, extract, and index an uploaded document (supports async job queuing)."""
    require_role(principal, ("admin", "analyst"))
    raw_bytes = await file.read(settings.max_upload_size_bytes + 1)
    filename = file.filename or "uploaded_document.txt"
    validate_upload_file(filename, file.content_type, raw_bytes)

    vis_clean = visibility.strip().lower()
    if vis_clean not in ("tenant", "restricted", "private"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid visibility. Allowed values: 'tenant', 'restricted', 'private'.",
        )
    roles_list = ["admin", "analyst", "viewer"]
    if allowed_roles is not None and allowed_roles.strip():
        raw_roles = [r.strip().lower() for r in allowed_roles.split(",") if r.strip()]
        invalid_roles = [r for r in raw_roles if r not in ("admin", "analyst", "viewer")]
        if invalid_roles:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Invalid role(s) in allowed_roles: {invalid_roles}",
            )
        if raw_roles:
            roles_list = list(dict.fromkeys(["admin"] + raw_roles))

    target_doc_id = compute_doc_id(principal.tenant_id, filename)
    with get_db_connection() as conn:
        existing_doc = conn.execute(
            "SELECT owner_user_id, visibility FROM documents WHERE tenant_id = ? AND doc_id = ?",
            (principal.tenant_id, target_doc_id),
        ).fetchone()
    if existing_doc and principal.role != "admin" and existing_doc["owner_user_id"] != principal.user_id:
        record_audit_event(
            tenant_id=principal.tenant_id,
            actor_user_id=principal.user_id,
            actor_username=principal.username,
            actor_role=principal.role,
            action="documents.upload",
            target_type="document",
            target_id=target_doc_id,
            status="denied",
            ip_address=_client_ip(request),
            details={"reason": "filename_collision_not_owner", "filename": filename},
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: only administrators or the existing document owner may overwrite this document.",
        )

    if async_mode and not _is_serverless_runtime():
        queued = prepare_queued_document_and_job(
            tenant_id=principal.tenant_id,
            filename=filename,
            raw_bytes=raw_bytes,
            mime_type=file.content_type or "text/plain",
            is_synthetic_demo=is_synthetic_demo,
            owner_user_id=principal.user_id,
            visibility=vis_clean,
            allowed_roles=roles_list,
        )
        background_tasks.add_task(
            run_background_ingestion_job,
            tenant_id=principal.tenant_id,
            filename=filename,
            raw_bytes=raw_bytes,
            mime_type=file.content_type or "text/plain",
            is_synthetic_demo=is_synthetic_demo,
            owner_user_id=principal.user_id,
            visibility=vis_clean,
            allowed_roles=roles_list,
            job_id=queued["job_id"],
        )
        record_audit_event(
            tenant_id=principal.tenant_id,
            actor_user_id=principal.user_id,
            actor_username=principal.username,
            actor_role=principal.role,
            action="documents.upload.queued",
            target_type="document",
            target_id=queued["doc_id"],
            status="success",
            ip_address=_client_ip(request),
            details={"job_id": queued["job_id"], "filename": filename, "visibility": vis_clean},
        )
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={
                "job_id": queued["job_id"],
                "doc_id": queued["doc_id"],
                "filename": filename,
                "status": "queued",
                "visibility": vis_clean,
                "allowed_roles": roles_list,
            },
        )

    try:
        result = await ingest_and_index_document_async(
            tenant_id=principal.tenant_id,
            filename=filename,
            raw_bytes=raw_bytes,
            mime_type=file.content_type or "text/plain",
            is_synthetic_demo=is_synthetic_demo,
            owner_user_id=principal.user_id,
            visibility=vis_clean,
            allowed_roles=roles_list,
        )
        record_audit_event(
            tenant_id=principal.tenant_id,
            actor_user_id=principal.user_id,
            actor_username=principal.username,
            actor_role=principal.role,
            action="documents.upload",
            target_type="document",
            target_id=result["doc_id"],
            status="success",
            ip_address=_client_ip(request),
            details={"filename": filename, "visibility": vis_clean, "allowed_roles": roles_list},
        )
        return result
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc


@app.post("/api/documents/load-demo-fixtures")
def load_demo_fixtures(
    request: Request,
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Load the clearly labeled 3-document synthetic demo corpus into the caller's tenant."""
    require_role(principal, ("admin", "analyst"))
    ingested: List[Dict[str, Any]] = []
    for doc in SYNTHETIC_DEMO_DOCUMENTS:
        res = ingest_and_index_document(
            tenant_id=principal.tenant_id,
            filename=doc["filename"],
            raw_bytes=doc["content"].encode("utf-8"),
            mime_type=doc["mime_type"],
            is_synthetic_demo=True,
            owner_user_id=principal.user_id,
        )
        ingested.append(res)

    record_audit_event(
        tenant_id=principal.tenant_id,
        actor_user_id=principal.user_id,
        actor_username=principal.username,
        actor_role=principal.role,
        action="documents.load_demo_fixtures",
        target_type="corpus",
        target_id=principal.tenant_id,
        status="success",
        ip_address=_client_ip(request),
        details={"ingested_count": len(ingested)},
    )
    return {
        "label": "[SYNTHETIC DEMO FIXTURE CORPUS]",
        "ingested_count": len(ingested),
        "documents": ingested,
    }


@app.put("/api/documents/{doc_id}/acl")
def update_document_acl(
    doc_id: str,
    req: DocumentACLUpdateRequest,
    request: Request,
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Update document-level visibility, allowed roles, and allowed user IDs."""
    require_role(principal, ("admin", "analyst"))
    t_id = principal.tenant_id

    denied_acl_edit = False
    with get_db_connection() as conn:
        doc = conn.execute(
            "SELECT doc_id, filename, owner_user_id, allowed_user_ids_json FROM documents WHERE tenant_id = ? AND doc_id = ?",
            (t_id, doc_id),
        ).fetchone()
        if not doc:
            raise HTTPException(status_code=404, detail="Document not found in tenant scope.")

        if principal.role != "admin" and doc["owner_user_id"] != principal.user_id:
            denied_acl_edit = True
        else:
            valid_roles = [r for r in req.allowed_roles if r in ("admin", "analyst", "viewer")]
            if "admin" not in valid_roles:
                valid_roles.insert(0, "admin")

            if req.allowed_user_ids is None:
                try:
                    raw_existing = json.loads(doc["allowed_user_ids_json"] or "[]")
                    final_allowed_users = [
                        str(u).strip() for u in (raw_existing if isinstance(raw_existing, list) else []) if str(u).strip()
                    ]
                except Exception:
                    final_allowed_users = []
            else:
                cleaned_users = list(
                    dict.fromkeys(str(u).strip() for u in req.allowed_user_ids if str(u).strip())
                )
                if cleaned_users:
                    placeholders = ",".join("?" for _ in cleaned_users)
                    valid_rows = conn.execute(
                        f"SELECT user_id FROM users WHERE tenant_id = ? AND user_id IN ({placeholders})",
                        (t_id, *cleaned_users),
                    ).fetchall()
                    valid_set = {str(r["user_id"]) for r in valid_rows}
                    invalid_users = [u for u in cleaned_users if u not in valid_set]
                    if invalid_users:
                        raise HTTPException(
                            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail=f"Invalid or cross-tenant user ID(s) in allowed_user_ids: {invalid_users}",
                        )
                final_allowed_users = cleaned_users

            conn.execute(
                """
                UPDATE documents
                SET visibility = ?, allowed_roles_json = ?, allowed_user_ids_json = ?, updated_at = ?
                WHERE tenant_id = ? AND doc_id = ?
                """,
                (
                    req.visibility,
                    json.dumps(valid_roles),
                    json.dumps(final_allowed_users),
                    utc_now_iso(),
                    t_id,
                    doc_id,
                ),
            )

    if denied_acl_edit:
        record_audit_event(
            tenant_id=t_id,
            actor_user_id=principal.user_id,
            actor_username=principal.username,
            actor_role=principal.role,
            action="documents.update_acl",
            target_type="document",
            target_id=doc_id,
            status="denied",
            ip_address=_client_ip(request),
            details={"reason": "not_document_owner"},
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators or the document owner can modify document access controls.",
        )

    record_audit_event(
        tenant_id=t_id,
        actor_user_id=principal.user_id,
        actor_username=principal.username,
        actor_role=principal.role,
        action="documents.update_acl",
        target_type="document",
        target_id=doc_id,
        status="success",
        ip_address=_client_ip(request),
        details={
            "visibility": req.visibility,
            "allowed_roles": valid_roles,
            "allowed_user_ids": final_allowed_users,
        },
    )
    return {
        "status": "acl_updated",
        "doc_id": doc_id,
        "visibility": req.visibility,
        "allowed_roles": valid_roles,
        "allowed_user_ids": final_allowed_users,
    }


@app.get("/api/documents/{doc_id}/chunks")
def get_document_chunks(
    doc_id: str,
    request: Request,
    principal: Principal = Depends(resolve_principal),
) -> List[Dict[str, Any]]:
    """Retrieve preprocessed chunks for a specific authorized document in the caller's tenant."""
    require_permission(principal, "documents:read")
    auth_docs = set(get_authorized_doc_ids_for_principal(principal))
    if doc_id not in auth_docs:
        with get_db_connection() as conn:
            exists = conn.execute(
                "SELECT doc_id FROM documents WHERE tenant_id = ? AND doc_id = ?",
                (principal.tenant_id, doc_id),
            ).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="Document not found in tenant scope.")
        record_audit_event(
            tenant_id=principal.tenant_id,
            actor_user_id=principal.user_id,
            actor_username=principal.username,
            actor_role=principal.role,
            action="documents.read_chunks",
            target_type="document",
            target_id=doc_id,
            status="denied",
            ip_address=_client_ip(request),
            details={"reason": "document_acl_restricted"},
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: you do not have permission to view this restricted document.",
        )

    with get_db_connection() as conn:
        doc = conn.execute(
            "SELECT doc_id, filename FROM documents WHERE tenant_id = ? AND doc_id = ?",
            (principal.tenant_id, doc_id),
        ).fetchone()
        if not doc:
            raise HTTPException(status_code=404, detail="Document not found in tenant scope.")

        rows = conn.execute(
            """
            SELECT chunk_id, doc_id, chunk_index, page_number, section_title,
                   text, char_start, char_end, token_count, embedding_model
            FROM chunks
            WHERE tenant_id = ? AND doc_id = ?
            ORDER BY chunk_index ASC
            """,
            (principal.tenant_id, doc_id),
        ).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/documents/{doc_id}/entities")
def get_document_entities(
    doc_id: str,
    request: Request,
    principal: Principal = Depends(resolve_principal),
) -> List[Dict[str, Any]]:
    """List canonical knowledge graph entities extracted from an authorized document."""
    require_permission(principal, "documents:read")
    require_permission(principal, "graph:read")
    auth_docs = set(get_authorized_doc_ids_for_principal(principal))
    if doc_id not in auth_docs:
        with get_db_connection() as conn:
            exists = conn.execute(
                "SELECT doc_id FROM documents WHERE tenant_id = ? AND doc_id = ?",
                (principal.tenant_id, doc_id),
            ).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="Document not found in tenant scope.")
        record_audit_event(
            tenant_id=principal.tenant_id,
            actor_user_id=principal.user_id,
            actor_username=principal.username,
            actor_role=principal.role,
            action="documents.read_entities",
            target_type="document",
            target_id=doc_id,
            status="denied",
            ip_address=_client_ip(request),
            details={"reason": "document_acl_restricted"},
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: you do not have permission to inspect entities for this restricted document.",
        )

    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT e.entity_id, e.canonical_name, e.entity_type, e.confidence,
                   e.community_id, e.description, e.aliases_json,
                   COUNT(em.mention_id) AS mention_count
            FROM entity_mentions em
            JOIN entities e ON e.tenant_id = em.tenant_id AND e.entity_id = em.entity_id
            WHERE em.tenant_id = ? AND em.doc_id = ?
            GROUP BY e.entity_id
            ORDER BY mention_count DESC, e.confidence DESC, e.canonical_name ASC
            """,
            (principal.tenant_id, doc_id),
        ).fetchall()
    result: List[Dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        item["aliases"] = json.loads(item.pop("aliases_json", "[]") or "[]")
        item["mention_count"] = int(item["mention_count"])
        result.append(item)
    return result


@app.post("/api/documents/{doc_id}/reindex")
def reindex_document(
    doc_id: str,
    request: Request,
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Re-run entity extraction, resolution, embeddings, and communities for an existing document."""
    require_role(principal, ("admin", "analyst"), action_name="reindex_document", target_id=doc_id)
    auth_docs = set(get_authorized_doc_ids_for_principal(principal))
    with get_db_connection() as conn:
        doc = conn.execute(
            """
            SELECT doc_id, filename, mime_type, is_synthetic_demo, owner_user_id,
                   visibility, allowed_roles_json, allowed_user_ids_json
            FROM documents
            WHERE tenant_id = ? AND doc_id = ?
            """,
            (principal.tenant_id, doc_id),
        ).fetchone()
        if not doc:
            raise HTTPException(status_code=404, detail="Document not found in tenant scope.")
        is_owner_or_admin = principal.role == "admin" or doc["owner_user_id"] == principal.user_id
        if doc_id not in auth_docs or not is_owner_or_admin:
            record_audit_event(
                tenant_id=principal.tenant_id,
                actor_user_id=principal.user_id,
                actor_username=principal.username,
                actor_role=principal.role,
                action="document.reindex",
                target_type="document",
                target_id=doc_id,
                status="denied",
                ip_address=_client_ip(request),
                details={"reason": "not_owner_or_unauthorized"},
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: only administrators or the document owner can re-index this document.",
            )
        chunk_rows = conn.execute(
            """
            SELECT page_number, section_title, text
            FROM chunks
            WHERE tenant_id = ? AND doc_id = ?
            ORDER BY chunk_index ASC
            """,
            (principal.tenant_id, doc_id),
        ).fetchall()

    if not chunk_rows:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Cannot re-index document because no stored text chunks were found.",
        )

    parts: List[str] = []
    last_page: Optional[int] = None
    for row in chunk_rows:
        page_num = int(row["page_number"] or 1)
        if last_page != page_num:
            if page_num > 1 or last_page is not None:
                parts.append(f"[Page {page_num}]")
            last_page = page_num
        parts.append(str(row["text"] or "").strip())
    reconstructed = "\n\n".join(p for p in parts if p)
    raw_bytes = reconstructed.encode("utf-8")

    res = ingest_and_index_document(
        tenant_id=principal.tenant_id,
        filename=str(doc["filename"]),
        raw_bytes=raw_bytes,
        mime_type=str(doc["mime_type"] or "text/markdown"),
        is_synthetic_demo=bool(doc["is_synthetic_demo"]),
        owner_user_id=str(doc["owner_user_id"]),
        visibility=str(doc["visibility"] or "tenant"),
        allowed_roles=json.loads(doc["allowed_roles_json"] or '["admin","analyst","viewer"]'),
        allowed_user_ids=json.loads(doc["allowed_user_ids_json"] or "[]"),
        override_text=reconstructed,
    )
    record_audit_event(
        tenant_id=principal.tenant_id,
        actor_user_id=principal.user_id,
        actor_username=principal.username,
        actor_role=principal.role,
        action="document.reindex",
        target_type="document",
        target_id=doc_id,
        status="success",
        ip_address=_client_ip(request),
        details={
            "filename": doc["filename"],
            "chunk_count": res.get("chunk_count"),
            "entity_count": res.get("entity_count"),
            "relationship_count": res.get("relationship_count"),
        },
    )
    return res


@app.delete("/api/documents/{doc_id}")
def delete_document(
    doc_id: str,
    request: Request,
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Delete a document and cascade-clean its chunks, edges, and orphaned entities."""
    require_role(principal, ("admin", "analyst"))
    auth_docs = set(get_authorized_doc_ids_for_principal(principal))
    with get_db_connection() as conn:
        doc = conn.execute(
            "SELECT doc_id, filename, owner_user_id FROM documents WHERE tenant_id = ? AND doc_id = ?",
            (principal.tenant_id, doc_id),
        ).fetchone()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found in tenant scope.")
    is_owner_or_admin = principal.role == "admin" or doc["owner_user_id"] == principal.user_id
    if doc_id not in auth_docs or not is_owner_or_admin:
        record_audit_event(
            tenant_id=principal.tenant_id,
            actor_user_id=principal.user_id,
            actor_username=principal.username,
            actor_role=principal.role,
            action="documents.delete",
            target_type="document",
            target_id=doc_id,
            status="denied",
            ip_address=_client_ip(request),
            details={"reason": "not_owner_or_unauthorized"},
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: only administrators or the document owner can delete this document.",
        )

    store = KnowledgeGraphStore()
    deleted = store.delete_document_and_artifacts(principal.tenant_id, doc_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Document not found in tenant scope.")

    record_audit_event(
        tenant_id=principal.tenant_id,
        actor_user_id=principal.user_id,
        actor_username=principal.username,
        actor_role=principal.role,
        action="documents.delete",
        target_type="document",
        target_id=doc_id,
        status="success",
        ip_address=_client_ip(request),
        details={"filename": doc["filename"]},
    )
    return {"status": "deleted", "doc_id": doc_id}


@app.get("/api/graph/subgraph")
def get_graph_subgraph(
    request: Request,
    search: Optional[str] = Query(default=None, max_length=200),
    entity_type: Optional[str] = Query(default=None),
    relationship_type: Optional[str] = Query(default=None),
    doc_id: Optional[str] = Query(default=None),
    include_inferred: bool = Query(default=True),
    limit_nodes: int = Query(default=80, ge=5, le=200),
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Explore bounded knowledge graph nodes, edges, and provenance within tenant & ACL scope."""
    require_permission(principal, "graph:read")
    if search:
        try:
            CypherGuard.reject_raw_cypher(search)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if entity_type:
        try:
            entity_type = CypherGuard.validate_label(entity_type)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if relationship_type:
        try:
            relationship_type = CypherGuard.validate_relationship_type(relationship_type)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    all_auth_docs = get_authorized_doc_ids_for_principal(principal)
    if doc_id and doc_id not in all_auth_docs:
        record_audit_event(
            tenant_id=principal.tenant_id,
            actor_user_id=principal.user_id,
            actor_username=principal.username,
            actor_role=principal.role,
            action="graph.subgraph",
            target_type="document",
            target_id=doc_id,
            status="denied",
            ip_address=_client_ip(request),
            details={"reason": "unauthorized_doc_id_filter"},
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: you are not authorized to inspect graph artifacts for that document.",
        )

    scoped_doc_ids = [doc_id] if doc_id else all_auth_docs
    store = KnowledgeGraphStore()
    return store.explore_subgraph(
        tenant_id=principal.tenant_id,
        search_query=search,
        entity_type=entity_type,
        relationship_type=relationship_type,
        doc_id=doc_id,
        doc_ids=scoped_doc_ids,
        include_inferred=include_inferred,
        limit_nodes=limit_nodes,
    )


@app.get("/api/graph/export")
def export_subgraph(
    request: Request,
    export_format: Literal["json", "markdown"] = Query(default="json", alias="format"),
    search: Optional[str] = Query(default=None),
    entity_type: Optional[str] = Query(default=None),
    relationship_type: Optional[str] = Query(default=None),
    doc_id: Optional[str] = Query(default=None),
    include_inferred: bool = Query(default=True),
    limit_nodes: int = Query(default=100, ge=1, le=250),
    principal: Principal = Depends(resolve_principal),
) -> Response:
    """Export the ACL-filtered Knowledge Graph subgraph with verbatim provenance as JSON or Markdown."""
    require_permission(principal, "graph:read")
    try:
        if search:
            CypherGuard.reject_raw_cypher(search)
            CypherGuard.assert_safe_parameter_value(search)
        if entity_type:
            entity_type = CypherGuard.validate_label(entity_type, "entity_type")
        if relationship_type:
            relationship_type = CypherGuard.validate_label(relationship_type, "relationship_type")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    all_auth_docs = get_authorized_doc_ids_for_principal(principal)
    if doc_id and doc_id not in set(all_auth_docs):
        record_audit_event(
            tenant_id=principal.tenant_id,
            actor_user_id=principal.user_id,
            actor_username=principal.username,
            actor_role=principal.role,
            action="graph.export",
            target_type="document",
            target_id=doc_id,
            status="denied",
            ip_address=_client_ip(request),
            details={"reason": "unauthorized_doc_id_filter"},
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: you are not authorized to export graph artifacts for that document.",
        )

    scoped_doc_ids = [doc_id] if doc_id else all_auth_docs
    store = KnowledgeGraphStore()
    subgraph = store.explore_subgraph(
        tenant_id=principal.tenant_id,
        search_query=search,
        entity_type=entity_type,
        relationship_type=relationship_type,
        doc_id=doc_id,
        doc_ids=scoped_doc_ids,
        include_inferred=include_inferred,
        limit_nodes=limit_nodes,
    )
    exported_at = utc_now_iso()
    record_audit_event(
        tenant_id=principal.tenant_id,
        actor_user_id=principal.user_id,
        actor_username=principal.username,
        actor_role=principal.role,
        action="graph.export",
        target_type="graph",
        target_id=doc_id or "subgraph",
        status="success",
        ip_address=_client_ip(request),
        details={
            "format": export_format,
            "returned_nodes": subgraph["returned_nodes"],
            "returned_edges": subgraph["returned_edges"],
        },
    )

    if export_format == "markdown":
        lines = [
            "# Automated GraphRAG — Knowledge Graph Subgraph Export",
            "",
            f"- **Exported At:** `{exported_at}`",
            f"- **Tenant ID:** `{principal.tenant_id}`",
            f"- **Exported By:** `{principal.username}` (`{principal.role}`)",
            f"- **Filters:** search=`{search or 'none'}`, entity_type=`{entity_type or 'all'}`, relationship_type=`{relationship_type or 'all'}`, include_inferred=`{include_inferred}`",
            f"- **Subgraph Scope:** {subgraph['returned_nodes']} / {subgraph['total_graph_nodes']} nodes, {subgraph['returned_edges']} / {subgraph['total_graph_edges']} edges",
            "",
            "## Entities",
            "",
            "| Canonical Name | Type | Confidence | Community | Aliases | Description |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for node in subgraph["nodes"]:
            aliases = ", ".join(node.get("aliases") or []) or "—"
            desc = str(node.get("description") or "").replace("|", "\\|").replace("\n", " ")
            name = str(node.get("canonical_name") or "").replace("|", "\\|")
            lines.append(
                f"| {name} | `{node.get('entity_type')}` | {round(float(node.get('confidence', 0)) * 100)}% | `{node.get('community_id') or 'none'}` | {aliases} | {desc} |"
            )
        lines.extend(["", "## Relationships & Provenance", ""])
        for edge in subgraph["edges"]:
            kind = "Inferred" if edge.get("is_inferred") else "Explicit"
            src_doc = edge.get("filename") or edge.get("doc_id") or "unknown"
            quote = str(edge.get("evidence_quote") or "").replace("\n", " ")
            lines.append(
                f"- **{edge.get('source_name')}** `-[{edge.get('relationship_type')}]->` **{edge.get('target_name')}** "
                f"({kind}, conf={edge.get('confidence')}, doc=`{src_doc}`, chunk=`{edge.get('chunk_id')}`)\n"
                f"  > \"{quote}\""
            )
        return Response(
            content="\n".join(lines),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="graph-subgraph-export.md"'},
        )

    payload = {
        "exported_at": exported_at,
        "tenant_id": principal.tenant_id,
        "exported_by": principal.username,
        "filters": {
            "search": search,
            "entity_type": entity_type,
            "relationship_type": relationship_type,
            "doc_id": doc_id,
            "include_inferred": include_inferred,
            "limit_nodes": limit_nodes,
        },
        "stats": {
            "returned_nodes": subgraph["returned_nodes"],
            "returned_edges": subgraph["returned_edges"],
            "total_graph_nodes": subgraph["total_graph_nodes"],
            "total_graph_edges": subgraph["total_graph_edges"],
        },
        "nodes": subgraph["nodes"],
        "edges": subgraph["edges"],
    }
    return JSONResponse(
        content=payload,
        headers={"Content-Disposition": 'attachment; filename="graph-subgraph-export.json"'},
    )


@app.get("/api/graph/communities")
def list_communities(
    principal: Principal = Depends(resolve_principal),
) -> List[Dict[str, Any]]:
    """Return detected knowledge graph communities scoped to the caller's authorized documents."""
    require_permission(principal, "graph:read")
    auth_doc_ids = get_authorized_doc_ids_for_principal(principal)
    store = KnowledgeGraphStore()
    return [c.model_dump() for c in store.get_communities(principal.tenant_id, doc_ids=auth_doc_ids)]


@app.get("/api/graph/analytics")
def get_graph_analytics(
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Return ACL-scoped graph topology metrics, centrality hubs, and bridge entities."""
    require_permission(principal, "graph:read")
    auth_doc_ids = get_authorized_doc_ids_for_principal(principal)
    store = KnowledgeGraphStore()
    return store.compute_graph_analytics(tenant_id=principal.tenant_id, doc_ids=auth_doc_ids)


@app.get("/api/graph/entities")
def list_graph_entities(
    limit: int = Query(default=200, ge=1, le=500),
    principal: Principal = Depends(resolve_principal),
) -> List[Dict[str, Any]]:
    """List canonical entities within the caller's authorized document scope (for Path Finder controls)."""
    require_permission(principal, "graph:read")
    auth_doc_ids = get_authorized_doc_ids_for_principal(principal)
    store = KnowledgeGraphStore()
    return store.list_authorized_entities(
        tenant_id=principal.tenant_id,
        doc_ids=auth_doc_ids,
        limit=limit,
    )


@app.get("/api/graph/shortest-path")
def get_shortest_graph_path(
    source_id: str = Query(..., min_length=2, max_length=100),
    target_id: str = Query(..., min_length=2, max_length=100),
    max_hops: int = Query(default=4, ge=1, le=6),
    include_inferred: bool = Query(default=True),
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Find shortest multi-hop provenance paths between two authorized entities."""
    require_permission(principal, "graph:read")
    try:
        CypherGuard.assert_safe_parameter_value(source_id)
        CypherGuard.assert_safe_parameter_value(target_id)
        CypherGuard.reject_raw_cypher(source_id)
        CypherGuard.reject_raw_cypher(target_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    auth_doc_ids = get_authorized_doc_ids_for_principal(principal)
    store = KnowledgeGraphStore()
    return store.find_shortest_paths(
        tenant_id=principal.tenant_id,
        source_entity_id=source_id.strip(),
        target_entity_id=target_id.strip(),
        max_hops=max_hops,
        include_inferred=include_inferred,
        max_paths=3,
        doc_ids=auth_doc_ids,
    )


@app.get("/api/graph/uncertain-matches")
def list_uncertain_matches(
    status_filter: Literal["pending", "resolved", "all"] = Query(default="pending", alias="status"),
    principal: Principal = Depends(resolve_principal),
) -> List[Dict[str, Any]]:
    """Return tracked uncertain entity resolution pairs scoped to authorized documents."""
    require_permission(principal, "graph:read")
    auth_doc_ids = get_authorized_doc_ids_for_principal(principal)
    if not auth_doc_ids:
        return []
    placeholders = ",".join("?" for _ in auth_doc_ids)
    status_sql = ""
    if status_filter == "pending":
        status_sql = " AND status = 'pending'"
    elif status_filter == "resolved":
        status_sql = " AND status != 'pending'"

    with get_db_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT um.match_id, um.tenant_id, um.entity_a_id, um.entity_a_name,
                   um.entity_b_id, um.entity_b_name, um.entity_type,
                   um.similarity_score, um.reason, um.doc_id, um.status,
                   um.resolved_by, um.resolved_at, um.resolution_note, um.created_at
            FROM uncertain_matches um
            WHERE um.tenant_id = ? AND um.doc_id IN ({placeholders}){status_sql}
              AND EXISTS (
                  SELECT 1 FROM entity_mentions ema
                  WHERE ema.tenant_id = um.tenant_id AND ema.entity_id = um.entity_a_id AND ema.doc_id IN ({placeholders})
              )
              AND EXISTS (
                  SELECT 1 FROM entity_mentions emb
                  WHERE emb.tenant_id = um.tenant_id AND emb.entity_id = um.entity_b_id AND emb.doc_id IN ({placeholders})
              )
            ORDER BY um.similarity_score DESC
            """,
            (principal.tenant_id, *auth_doc_ids, *auth_doc_ids, *auth_doc_ids),
        ).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/graph/uncertain-matches/{match_id}/resolve")
def resolve_uncertain_match_endpoint(
    match_id: str,
    req: UncertainMatchResolveRequest,
    request: Request,
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Approve merging two candidate entities or mark them permanently distinct (Admin/Analyst)."""
    require_role(principal, ("admin", "analyst"), action_name="resolve_uncertain_match", target_id=match_id)
    require_permission(principal, "graph:resolve_entities", target_id=match_id)
    auth_doc_ids = get_authorized_doc_ids_for_principal(principal)
    store = KnowledgeGraphStore()
    try:
        result = store.resolve_uncertain_match(
            tenant_id=principal.tenant_id,
            match_id=match_id,
            action=req.action,
            actor_user_id=principal.user_id,
            canonical_entity_id=req.canonical_entity_id,
            note=req.note,
            authorized_doc_ids=auth_doc_ids,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        record_audit_event(
            tenant_id=principal.tenant_id,
            actor_user_id=principal.user_id,
            actor_username=principal.username,
            actor_role=principal.role,
            action="graph.uncertain_match.resolve",
            target_type="uncertain_match",
            target_id=match_id,
            status="denied",
            ip_address=_client_ip(request),
            details={"reason": str(exc)},
        )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc

    record_audit_event(
        tenant_id=principal.tenant_id,
        actor_user_id=principal.user_id,
        actor_username=principal.username,
        actor_role=principal.role,
        action="graph.uncertain_match.resolve",
        target_type="uncertain_match",
        target_id=match_id,
        status="success",
        ip_address=_client_ip(request),
        details={
            "action": req.action,
            "canonical_entity_id": result.get("canonical_entity_id"),
            "merged_entity_id": result.get("merged_entity_id"),
            "note": req.note.strip(),
        },
    )
    return result


@app.post("/api/query", response_model=QueryResponse)
def execute_query(
    req: QueryRequest,
    request: Request,
    principal: Principal = Depends(resolve_principal),
) -> QueryResponse:
    """
    Execute an analytical question using hybrid GraphRAG or baseline retrieval,
    enforcing document-level ACLs before chunks, graph nodes, or citations reach the LLM.
    """
    require_permission(principal, "query:execute")
    try:
        CypherGuard.reject_raw_cypher(req.question)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    all_auth_docs = set(get_authorized_doc_ids_for_principal(principal))
    if req.doc_ids:
        unauthorized_requested = [d for d in req.doc_ids if d not in all_auth_docs]
        if unauthorized_requested:
            record_audit_event(
                tenant_id=principal.tenant_id,
                actor_user_id=principal.user_id,
                actor_username=principal.username,
                actor_role=principal.role,
                action="query.execute",
                target_type="document",
                target_id=",".join(unauthorized_requested),
                status="denied",
                ip_address=_client_ip(request),
                details={"reason": "unauthorized_doc_ids_requested"},
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: query references one or more documents outside your authorized scope.",
            )

    authorized_doc_ids = get_authorized_doc_ids_for_principal(principal, req.doc_ids)

    t0 = time.perf_counter()
    ret = execute_hybrid_retrieval(
        tenant_id=principal.tenant_id,
        question=req.question,
        strategy=req.strategy,
        top_k_chunks=req.top_k_chunks,
        max_hops=req.max_hops,
        include_inferred=req.include_inferred,
        doc_ids=authorized_doc_ids,
    )

    gen = synthesize_grounded_answer(
        question=req.question,
        routed_strategy=ret["routed_strategy"],
        citations=ret["citations"],
        graph_paths=ret["graph_paths"],
        communities=ret["communities_used"],
    )

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    citation_verification = verify_answer_citations(
        answer=gen["answer"],
        citations=gen["citations"],
        graph_paths=ret["graph_paths"],
    )
    now = utc_now_iso()
    q_hash = hashlib.sha256(
        f"{principal.tenant_id}::{req.question}::{time.time_ns()}".encode("utf-8")
    ).hexdigest()[:12]
    query_id = f"qry-{q_hash}"

    metrics = {
        "citation_count": len(gen["citations"]),
        "graph_path_count": len(ret["graph_paths"]),
        "community_count": len(ret["communities_used"]),
        "contradictions_count": len(gen["contradictions_detected"]),
        "prompt_injection_warnings_count": len(gen["prompt_injection_warnings"]),
        "authorized_doc_count": len(authorized_doc_ids),
        "citation_grounding_ratio": citation_verification["grounding_ratio"],
        "llm_provider": settings.llm_provider,
        "embedding_provider": settings.embedding_provider,
    }

    response_obj = QueryResponse(
        query_id=query_id,
        question=req.question,
        routed_strategy=ret["routed_strategy"],
        answer=gen["answer"],
        abstained=gen["abstained"],
        abstention_reason=gen["abstention_reason"],
        contradictions_detected=gen["contradictions_detected"],
        prompt_injection_warnings=gen["prompt_injection_warnings"],
        citations=gen["citations"],
        graph_paths=ret["graph_paths"],
        communities_used=ret["communities_used"],
        retrieval_explanation=ret["retrieval_explanation"],
        latency_ms=latency_ms,
        metrics=metrics,
        citation_verification=citation_verification,
    )

    with get_db_connection() as conn:
        conn.execute(
            """
            INSERT INTO query_logs (
                query_id, tenant_id, user_id, question, routed_strategy,
                abstained, latency_ms, citation_count, graph_path_count,
                prompt_injection_blocked, metrics_json, response_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                query_id,
                principal.tenant_id,
                principal.user_id,
                req.question,
                ret["routed_strategy"],
                1 if gen["abstained"] else 0,
                latency_ms,
                len(gen["citations"]),
                len(ret["graph_paths"]),
                len(gen["prompt_injection_warnings"]),
                json.dumps(metrics),
                response_obj.model_dump_json(),
                now,
            ),
        )

    return response_obj


@app.get("/api/query/history")
def list_query_history(
    limit: int = Query(default=20, ge=1, le=50),
    principal: Principal = Depends(resolve_principal),
) -> List[Dict[str, Any]]:
    """Return recent query summaries for replay (admins see tenant queries; others see own queries)."""
    require_permission(principal, "query:execute")
    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT query_id, user_id, question, routed_strategy, abstained,
                   latency_ms, citation_count, graph_path_count,
                   CASE WHEN response_json IS NOT NULL AND response_json != '' THEN 1 ELSE 0 END AS has_snapshot,
                   created_at
            FROM query_logs
            WHERE tenant_id = ? AND (? = 'admin' OR user_id = ?)
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (principal.tenant_id, principal.role, principal.user_id, limit),
        ).fetchall()
    out: List[Dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        item["abstained"] = bool(item["abstained"])
        item["has_snapshot"] = bool(item["has_snapshot"])
        out.append(item)
    return out


@app.get("/api/query/history/{query_id}")
def get_query_history_snapshot(
    query_id: str,
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Retrieve a saved QueryResponse snapshot for instant replay with live ACL re-validation."""
    require_permission(principal, "query:execute")
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT query_id, user_id, response_json
            FROM query_logs
            WHERE tenant_id = ? AND query_id = ? AND (? = 'admin' OR user_id = ?)
            """,
            (principal.tenant_id, query_id, principal.role, principal.user_id),
        ).fetchone()
    if not row or not row["response_json"]:
        raise HTTPException(
            status_code=404,
            detail="Saved query snapshot not found in your authorized history.",
        )
    try:
        snapshot = json.loads(row["response_json"])
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=500, detail="Stored query snapshot is corrupted.") from exc

    # Re-verify that every cited document in the saved snapshot is still authorized for caller
    auth_doc_ids = set(get_authorized_doc_ids_for_principal(principal))
    cited_doc_ids: Set[str] = set()
    for c in snapshot.get("citations") or []:
        if c.get("doc_id"):
            cited_doc_ids.add(str(c["doc_id"]))
    for gp in snapshot.get("graph_paths") or []:
        for d_id in gp.get("source_doc_ids") or []:
            cited_doc_ids.add(str(d_id))
    if cited_doc_ids and not cited_doc_ids.issubset(auth_doc_ids):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: one or more source documents referenced in this saved query are no longer in your authorized scope.",
        )
    return snapshot


@app.post("/api/evaluation/run")
def run_evaluation_endpoint(
    req: Optional[CustomEvaluationRequest] = Body(default=None),
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Run the built-in or custom comparative benchmark comparing Vector-Only RAG vs. Hybrid GraphRAG."""
    require_role(principal, ("admin", "analyst"))
    auth_doc_ids = get_authorized_doc_ids_for_principal(principal)
    custom_qs = [q.model_dump() for q in req.questions] if req else None
    label = req.dataset_label if req else None
    return run_comparative_evaluation(
        tenant_id=principal.tenant_id,
        doc_ids=auth_doc_ids,
        custom_questions=custom_qs,
        dataset_label=label,
    )


@app.get("/api/jobs")
def list_jobs(
    limit: int = Query(default=30, ge=1, le=100),
    principal: Principal = Depends(resolve_principal),
) -> List[Dict[str, Any]]:
    """List genuine ingestion and pipeline jobs scoped to the caller's authorized documents."""
    require_permission(principal, "jobs:read")
    auth_doc_ids = get_authorized_doc_ids_for_principal(principal)
    with get_db_connection() as conn:
        if auth_doc_ids:
            placeholders = ",".join("?" for _ in auth_doc_ids)
            rows = conn.execute(
                f"""
                SELECT job_id, tenant_id, doc_id, job_type, status, stage,
                       progress_pct, details_json, error_message, started_at, finished_at
                FROM jobs
                WHERE tenant_id = ? AND (doc_id IS NULL OR doc_id IN ({placeholders}))
                ORDER BY started_at DESC
                LIMIT ?
                """,
                (principal.tenant_id, *auth_doc_ids, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT job_id, tenant_id, doc_id, job_type, status, stage,
                       progress_pct, details_json, error_message, started_at, finished_at
                FROM jobs
                WHERE tenant_id = ? AND doc_id IS NULL
                ORDER BY started_at DESC
                LIMIT ?
                """,
                (principal.tenant_id, limit),
            ).fetchall()
    out: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["details"] = json.loads(d.pop("details_json", "{}") or "{}")
        out.append(d)
    return out


@app.get("/api/jobs/{job_id}")
def get_job_status(
    job_id: str,
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Retrieve status and stage progress for a specific authorized pipeline job."""
    require_permission(principal, "jobs:read")
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT job_id, tenant_id, doc_id, job_type, status, stage,
                   progress_pct, details_json, error_message, started_at, finished_at
            FROM jobs
            WHERE tenant_id = ? AND job_id = ?
            """,
            (principal.tenant_id, job_id),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Pipeline job not found in tenant scope.")
    if row["doc_id"]:
        auth_docs = set(get_authorized_doc_ids_for_principal(principal))
        if row["doc_id"] not in auth_docs:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: you are not authorized to inspect this document job.",
            )
    d = dict(row)
    d["details"] = json.loads(d.pop("details_json", "{}") or "{}")
    return d


@app.get("/api/observability/logs")
def list_query_logs(
    limit: int = Query(default=30, ge=1, le=100),
    principal: Principal = Depends(resolve_principal),
) -> List[Dict[str, Any]]:
    """Return safe operational query telemetry logs (admins see tenant logs; others see own queries)."""
    require_permission(principal, "observability:read")
    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT query_id, user_id, question, routed_strategy, abstained,
                   latency_ms, citation_count, graph_path_count,
                   prompt_injection_blocked, metrics_json, created_at
            FROM query_logs
            WHERE tenant_id = ? AND (? = 'admin' OR user_id = ?)
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (principal.tenant_id, principal.role, principal.user_id, limit),
        ).fetchall()
    out: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["metrics"] = json.loads(d.pop("metrics_json", "{}") or "{}")
        out.append(d)
    return out


@app.get("/api/config")
def get_sanitized_config(
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Return sanitized runtime configuration scoped cleanly per tenant (never exposes secrets)."""
    require_permission(principal, "config:read")
    cfg = settings.to_sanitized_dict()
    overrides = _get_persisted_runtime_overrides(use_cache=True, tenant_id=principal.tenant_id)
    for k, v in overrides.items():
        if k in cfg:
            cfg[k] = v
    return {
        "config": cfg,
        "caller": principal.model_dump(),
    }


@app.put("/api/config")
def update_runtime_config(
    req: ConfigUpdateRequest,
    request: Request,
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Update and persist tenant-scoped runtime model, embedding, and retrieval settings (Admin role required)."""
    require_role(principal, ("admin",))
    update_data = req.model_dump(exclude_none=True)
    if "ollama_base_url" in update_data:
        update_data["ollama_base_url"] = validate_ollama_base_url(str(update_data["ollama_base_url"]))

    current_overrides = _get_persisted_runtime_overrides(
        use_cache=False, tenant_id=principal.tenant_id
    )
    eff_chunk_size = int(update_data.get("chunk_size_chars", current_overrides.get("chunk_size_chars", settings.chunk_size_chars)))
    eff_chunk_overlap = int(update_data.get("chunk_overlap_chars", current_overrides.get("chunk_overlap_chars", settings.chunk_overlap_chars)))
    if eff_chunk_overlap >= eff_chunk_size:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="chunk_overlap_chars must be strictly less than chunk_size_chars.",
        )

    now = utc_now_iso()
    is_default_tenant = principal.tenant_id == settings.initial_admin_tenant
    with get_db_connection(immediate=True) as conn:
        for k, v in update_data.items():
            if k in RUNTIME_SETTING_ALLOWED_KEYS:
                conn.execute(
                    """
                    INSERT INTO tenant_runtime_settings (tenant_id, setting_key, value_json, updated_by, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(tenant_id, setting_key) DO UPDATE SET
                        value_json = excluded.value_json,
                        updated_by = excluded.updated_by,
                        updated_at = excluded.updated_at
                    """,
                    (principal.tenant_id, k, json.dumps(v), principal.user_id, now),
                )
                if is_default_tenant:
                    conn.execute(
                        """
                        INSERT INTO runtime_settings (setting_key, value_json, updated_by, updated_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(setting_key) DO UPDATE SET
                            value_json = excluded.value_json,
                            updated_by = excluded.updated_by,
                            updated_at = excluded.updated_at
                        """,
                        (k, json.dumps(v), principal.user_id, now),
                    )
            if is_default_tenant and hasattr(settings, k):
                setattr(settings, k, v)

    invalidate_runtime_config_cache()
    cfg = settings.to_sanitized_dict()
    overrides = _get_persisted_runtime_overrides(use_cache=False, tenant_id=principal.tenant_id)
    for k, v in overrides.items():
        if k in cfg:
            cfg[k] = v

    record_audit_event(
        tenant_id=principal.tenant_id,
        actor_user_id=principal.user_id,
        actor_username=principal.username,
        actor_role=principal.role,
        action="config.update",
        target_type="config",
        target_id="runtime_settings",
        status="success",
        ip_address=_client_ip(request),
        details=update_data,
    )
    return {
        "status": "updated",
        "config": cfg,
    }


@app.get("/api/api-keys")
def list_api_keys(
    principal: Principal = Depends(resolve_principal),
) -> List[Dict[str, Any]]:
    """List tenant-scoped dynamic API keys without exposing secret key hashes (Admin role required)."""
    require_role(principal, ("admin",), action_name="list_api_keys")
    require_permission(principal, "users:manage")
    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT key_id, tenant_id, name, key_prefix, role, allowed_doc_ids_json,
                   status, created_by, created_at, expires_at, last_used_at,
                   revoked_by, revoked_at
            FROM api_keys
            WHERE tenant_id = ?
            ORDER BY created_at DESC
            """,
            (principal.tenant_id,),
        ).fetchall()
    result: List[Dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        item["allowed_doc_ids"] = json.loads(item.pop("allowed_doc_ids_json", '["*"]') or '["*"]')
        result.append(item)
    return result


@app.post("/api/api-keys", status_code=status.HTTP_201_CREATED)
def create_api_key(
    req: ApiKeyCreateRequest,
    request: Request,
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Create a tenant-scoped dynamic API key; plaintext secret is returned once."""
    require_role(principal, ("admin",), action_name="create_api_key")
    require_permission(principal, "users:manage")

    clean_name = " ".join(req.name.strip().split())
    if len(clean_name) < 2:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="API key name must contain at least 2 non-whitespace characters.",
        )

    allowed_docs = req.allowed_doc_ids if req.allowed_doc_ids is not None else ["*"]
    if allowed_docs != ["*"]:
        cleaned_docs = list(dict.fromkeys(d.strip() for d in allowed_docs if d.strip()))
        with get_db_connection() as conn:
            if cleaned_docs:
                placeholders = ",".join("?" for _ in cleaned_docs)
                found_rows = conn.execute(
                    f"SELECT doc_id FROM documents WHERE tenant_id = ? AND doc_id IN ({placeholders})",
                    (principal.tenant_id, *cleaned_docs),
                ).fetchall()
                found_ids = {str(r["doc_id"]) for r in found_rows}
                invalid = [d for d in cleaned_docs if d not in found_ids]
                if invalid:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail=f"Unknown document IDs for tenant: {', '.join(invalid)}",
                    )
        allowed_docs = cleaned_docs

    raw_secret = f"agk_{secrets.token_urlsafe(32)}"
    key_prefix = raw_secret[:12]
    key_digest = hash_api_key(raw_secret)
    key_id = f"key-{secrets.token_hex(6)}"
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    expires_at = (now_dt + timedelta(days=req.expires_days)).isoformat() if req.expires_days else None

    with get_db_connection(immediate=True) as conn:
        conn.execute(
            """
            INSERT INTO api_keys (
                key_id, tenant_id, name, key_prefix, key_hash, role,
                allowed_doc_ids_json, status, created_by, created_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
            """,
            (
                key_id,
                principal.tenant_id,
                clean_name,
                key_prefix,
                key_digest,
                req.role,
                json.dumps(allowed_docs),
                principal.user_id,
                now,
                expires_at,
            ),
        )

    record_audit_event(
        tenant_id=principal.tenant_id,
        actor_user_id=principal.user_id,
        actor_username=principal.username,
        actor_role=principal.role,
        action="api_key.create",
        target_type="api_key",
        target_id=key_id,
        status="success",
        ip_address=_client_ip(request),
        details={"name": clean_name, "role": req.role, "allowed_doc_ids": allowed_docs, "expires_at": expires_at},
    )
    return {
        "key_id": key_id,
        "tenant_id": principal.tenant_id,
        "name": clean_name,
        "key_prefix": key_prefix,
        "api_key": raw_secret,
        "role": req.role,
        "allowed_doc_ids": allowed_docs,
        "status": "active",
        "created_by": principal.user_id,
        "created_at": now,
        "expires_at": expires_at,
    }


@app.delete("/api/api-keys/{key_id}")
def revoke_api_key(
    key_id: str,
    request: Request,
    principal: Principal = Depends(resolve_principal),
) -> Dict[str, Any]:
    """Revoke a tenant-scoped dynamic API key immediately (Admin role required)."""
    require_role(principal, ("admin",), action_name="revoke_api_key", target_id=key_id)
    require_permission(principal, "users:manage", target_id=key_id)
    now = utc_now_iso()
    with get_db_connection(immediate=True) as conn:
        row = conn.execute(
            "SELECT key_id, name, status FROM api_keys WHERE tenant_id = ? AND key_id = ?",
            (principal.tenant_id, key_id),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="API key not found in tenant scope.")
        if row["status"] == "revoked":
            return {"status": "revoked", "key_id": key_id, "already_revoked": True}
        conn.execute(
            """
            UPDATE api_keys
            SET status = 'revoked', revoked_by = ?, revoked_at = ?
            WHERE tenant_id = ? AND key_id = ?
            """,
            (principal.user_id, now, principal.tenant_id, key_id),
        )

    record_audit_event(
        tenant_id=principal.tenant_id,
        actor_user_id=principal.user_id,
        actor_username=principal.username,
        actor_role=principal.role,
        action="api_key.revoke",
        target_type="api_key",
        target_id=key_id,
        status="success",
        ip_address=_client_ip(request),
        details={"name": row["name"]},
    )
    return {"status": "revoked", "key_id": key_id, "revoked_at": now}


# Serve Frontend UI static files if present (supports public/ for Vercel and frontend/ for local development)
FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
PUBLIC_DIR = Path(__file__).resolve().parent.parent / "public"
static_target = PUBLIC_DIR if PUBLIC_DIR.exists() and (PUBLIC_DIR / "index.html").exists() else FRONTEND_DIR
if static_target.exists():
    app.mount("/", StaticFiles(directory=str(static_target), html=True), name="frontend")
