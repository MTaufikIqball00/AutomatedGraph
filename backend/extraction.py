"""Schema-validated entity and relationship extraction with provenance and confidence."""
from __future__ import annotations

import asyncio
import json
import re
from typing import Awaitable, Callable, Dict, List, Optional, Tuple

import httpx
from pydantic import ValidationError

from backend.config import settings
from backend.schemas import (
    ChunkExtractionResult,
    ChunkRecord,
    EntityType,
    ExtractedEntity,
    ExtractedRelationship,
    RelationshipType,
)

# High-precision bilingual (English + Indonesian) domain patterns for deterministic local extraction
KNOWN_ENTITY_PATTERNS: List[Tuple[re.Pattern[str], EntityType]] = [
    # Dates & Quarters (EN + ID)
    (re.compile(r"\b(Q[1-4]\s+(?:19|20)\d{2}|Kuartal\s+[1-4]\s+(?:19|20)\d{2}|(?:19|20)\d{2}-\d{2}-\d{2}|(?:January|February|March|April|May|June|July|August|September|October|November|December|Januari|Februari|Maret|Mei|Juni|Juli|Agustus|Oktober|Desember)\s+\d{1,2},?\s+(?:19|20)\d{2}|\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|October|November|December|Januari|Februari|Maret|April|Mei|Juni|Juli|Agustus|Oktober|November|Desember)\s+(?:19|20)\d{2})\b"), EntityType.DATE),
    # Metrics & SLAs (EN + ID)
    (re.compile(r"(\b\d+(?:[.,]\d+)?%\s+(?:uptime|SLA|availability|packet loss|error rate|latency|revenue|reduction|increase|ketersediaan|error|penurunan|kenaikan)\b|(?:(?<!\w)\$\s*\d+|\b\d+)(?:\.\d+)?\s*(?:million|billion|M|B)(?:\s+(?:USD|penalty|fine|revenue|cost|loss))?\b|\bRp\s*\d+(?:[.,]\d+)?\s*(?:juta|miliar|triliun)(?:\s+(?:rupiah|denda|penalti|kerugian|pendapatan|biaya))?\b|\b(?:MTTR|RTO)\s+(?:of|sebesar)?\s*\d+\s*(?:minutes|hours|menit|jam)\b)", re.IGNORECASE), EntityType.METRIC),
    # Policies, Standards & Regulations (EN + ID)
    (re.compile(r"\b(ISO/IEC\s+\d+|SOC\s*2\s+Type\s+II|DORA\s+Article\s+\d+|DORA\s+Regulation|GDPR\s+Article\s+\d+|NIST\s+SP\s+800-\d+|PCI-DSS\s+v\d+(?:\.\d+)?|Zero-Trust\s+Mandate\s+[A-Z0-9-]+|Policy\s+[A-Z]{2,5}-\d+|(?:UU|PP|POJK|Permen|Peraturan|Kebijakan)\s+(?:No\.?\s*)?[A-Z0-9./-]+(?:\s+Tahun\s+20\d{2})?|Pasal\s+\d+[A-Za-z]?)\b"), EntityType.POLICY),
    # Incidents & Events (EN + ID)
    (re.compile(r"\b((?:Incident|Insiden|Audit)\s+(?:INC|AUD)-\d{4}-\d+|Outage\s+OUT-\d{4}-\d+|(?:Gangguan|Insiden|Proyek|Operasi)\s+[A-Z][a-zA-Z0-9_-]+|Operation\s+[A-Z][a-zA-Z0-9_-]+|Project\s+[A-Z][a-zA-Z0-9_-]+|Migration\s+Wave\s+\d+|CVE-\d{4}-\d{4,7})\b"), EntityType.EVENT),
    # Systems & Platforms (EN + ID)
    (re.compile(r"\b((?:[A-Z][a-zA-Z0-9_-]*[ \t]+){1,3}(?:Core|Engine|Gateway|Platform|Cluster|Database|Ledger|API|Mesh|Vault|Pipeline|Router|Service|Fabric|Grid|Sistem|Gerbang|Mesin|Jaringan)(?:[ \t]+(?:v\d+(?:\.\d+)?|US|UK|EU|APAC|ID))?)\b"), EntityType.SYSTEM),
    # Technologies
    (re.compile(r"\b(Kubernetes|PostgreSQL\s*\d*|Kafka|Redis|GraphQL|TLS\s*1\.[23]|eBPF|OpenTelemetry|gRPC|Terraform|Neo4j|Qdrant|BGP\s+Anycast|pgvector)\b"), EntityType.TECHNOLOGY),
    # Organizations (EN + ID)
    (re.compile(r"\b((?:PT|CV|Perum)[ \t]+[A-Z][a-zA-Z0-9&._-]*(?:[ \t]+[A-Z][a-zA-Z0-9&._-]*){0,4}(?:[ \t]+Tbk\.?)?|(?:Kementerian|Otoritas|Badan|Lembaga|Bank)[ \t]+[A-Z][a-zA-Z0-9&_-]*(?:[ \t]+[A-Z][a-zA-Z0-9&_-]*){0,4}|[A-Z][a-zA-Z0-9&_-]+(?:[ \t]+[A-Z][a-zA-Z0-9&_-]+){0,3}[ \t]+(?:Corp|Corporation|Inc|LLC|Ltd|Systems|Technologies|Labs|Holdings|Bank|Financial|Cloud|Group|Authority|Agency|Networks|Security)(?:[ \t]+(?:Cloud|Systems|Group|Holdings|Corp|Inc|LLC|Ltd))?)\b"), EntityType.ORGANIZATION),
    # Locations / Regions (EN + ID)
    (re.compile(r"\b(us-east-\d|eu-central-\d|ap-southeast-\d|eu-west-\d|Frankfurt\s+Data\s+Center|Tokyo\s+Region|Northern\s+Virginia\s+Hub|London\s+Metro\s+Zone|Singapore\s+Availability\s+Zone|European\s+Union|United\s+States|United\s+Kingdom|(?:Pusat\s+Data|Wilayah|Zona)\s+[A-Z][a-zA-Z0-9_-]+(?:\s+[A-Z][a-zA-Z0-9_-]+)?|Jakarta\s+(?:Selatan|Pusat|Barat|Timur|Utara))\b"), EntityType.LOCATION),
    # Persons with Titles/Roles (EN + ID)
    (re.compile(r"\b((?:Dr\.|Prof\.|Ir\.|VP|CTO|CISO|Director|Direktur|Kepala|Manajer|Lead[ \t]+Architect|Chief[ \t]+Risk[ \t]+Officer)[ \t]+[A-Z][a-z]+[ \t]+[A-Z][a-z]+)\b"), EntityType.PERSON),
]

STOP_ENTITY_NAMES = {
    "The", "This", "That", "These", "Those", "However", "Therefore", "Furthermore",
    "In Addition", "Document Overview", "Section", "Summary", "Table", "Figure",
    "Root", "Page", "System", "Service", "Platform", "Company", "Organization",
    "Ringkasan", "Bagian", "Halaman", "Tabel", "Gambar", "Sistem", "Layanan",
    "Perusahaan", "Organisasi", "Namun", "Oleh Karena Itu", "Selanjutnya",
}

# Relationship cue patterns (EN + ID verb/preposition phrases mapping to RelationshipType)
RELATIONSHIP_CUES: List[Tuple[re.Pattern[str], RelationshipType]] = [
    (re.compile(r"\b(depends\s+on|relies\s+on|requires|backed\s+by|hosted\s+on|runs\s+on|bergantung\s+pada|membutuhkan|didukung\s+oleh|berjalan\s+di)\b", re.IGNORECASE), RelationshipType.DEPENDS_ON),
    (re.compile(r"\b(caused\s+by|triggered\s+by|resulted\s+from|stemmed\s+from|induced\s+by|due\s+to|disebabkan\s+oleh|dipicu\s+oleh|diakibatkan\s+oleh|berasal\s+dari)\b", re.IGNORECASE), RelationshipType.CAUSED_BY),
    (re.compile(r"\b(operates|manages|maintains|administers|controls|hosts|mengoperasikan|mengelola|memelihara|mengendalikan|operated\s+by|dioperasikan\s+oleh|dikelola\s+oleh)\b", re.IGNORECASE), RelationshipType.OPERATES),
    (re.compile(r"\b(acquired|purchased|bought|merged\s+with|absorbed|mengakuisisi|diakuisisi\s+oleh|membeli|bergabung\s+dengan)\b", re.IGNORECASE), RelationshipType.ACQUIRED),
    (re.compile(r"\b(partnered\s+with|collaborated\s+with|contracted\s+with|integrated\s+with|supplied\s+by|bermitra\s+dengan|bekerja\s+sama\s+dengan|terintegrasi\s+dengan)\b", re.IGNORECASE), RelationshipType.PARTNERED_WITH),
    (re.compile(r"\b(regulated\s+by|governed\s+by|audited\s+under|subject\s+to|mandated\s+by|compliant\s+with|violated|diatur\s+oleh|tunduk\s+pada|diaudit\s+berdasarkan|sesuai\s+dengan|melanggar)\b", re.IGNORECASE), RelationshipType.REGULATED_BY),
    (re.compile(r"\b(located\s+in|deployed\s+in|hosted\s+in|based\s+in|headquartered\s+in|routed\s+through|berlokasi\s+di|ditempatkan\s+di|berbasis\s+di|berkantor\s+pusat\s+di)\b", re.IGNORECASE), RelationshipType.LOCATED_IN),
    (re.compile(r"\b(developed\s+by|engineered\s+by|authored\s+by|built\s+by|led\s+by|designed\s+by|dikembangkan\s+oleh|dibangun\s+oleh|dirancang\s+oleh|dipimpin\s+oleh)\b", re.IGNORECASE), RelationshipType.DEVELOPED_BY),
    (re.compile(r"\b(impacts|impacted|affected|disrupted|degraded|delayed|damaged|compromised|caused|berdampak\s+pada|memengaruhi|mempengaruhi|mengganggu|menyebabkan)\b", re.IGNORECASE), RelationshipType.IMPACTS),
    (re.compile(r"\b(reported|recorded|achieved|incurred|measured|logged|suffered|breached|melaporkan|mencatat|mencapai|mengalami|mengukur)\b", re.IGNORECASE), RelationshipType.REPORTED_METRIC),
    (re.compile(r"\b(succeeded\s+by|replaced\s+by|superseded\s+by|upgraded\s+to|migrated\s+to|digantikan\s+oleh|ditingkatkan\s+ke|dimigrasikan\s+ke)\b", re.IGNORECASE), RelationshipType.SUCCEEDED_BY),
]

TEMPORAL_CUE_RE = re.compile(
    r"\b(Q[1-4]\s+(?:19|20)\d{2}|Kuartal\s+[1-4]\s+(?:19|20)\d{2}|(?:19|20)\d{2}-\d{2}-\d{2}|(?:Jan|Feb|Mar|Apr|May|Mei|Jun|Jul|Aug|Agu|Sep|Oct|Okt|Nov|Dec|Des)[a-z]*\s+\d{1,2},?\s+(?:19|20)\d{2}|\d{1,2}\s+(?:Januari|Februari|Maret|April|Mei|Juni|Juli|Agustus|Oktober|November|Desember|January|February|March|April|May|June|July|August|September|October|November|December)\s+(?:19|20)\d{2}|(?:in|pada)\s+(?:19|20)\d{2})\b",
    re.IGNORECASE,
)

# Passive voice active-verb phrases where semantic actor is the right-hand entity ("X was acquired by Y" -> Y ACQUIRED X)
PASSIVE_REVERSE_CUE_RE = re.compile(
    r"\b(?:was|were|is|are|been)?\s*(?:acquired\s+by|purchased\s+by|bought\s+by|operated\s+by|managed\s+by|maintained\s+by|controlled\s+by|diakuisisi\s+oleh|dioperasikan\s+oleh|dikelola\s+oleh|dikendalikan\s+oleh)\b",
    re.IGNORECASE,
)

SENTENCE_SPLIT_RE = re.compile(
    r"(?<!\bTbk\.)(?<!\bInc\.)(?<!\bLtd\.)(?<!\bCorp\.)(?<!\bDr\.)(?<!\bProf\.)(?<!\bIr\.)(?<!\bNo\.)(?<!\bPT\.)(?<!\bCV\.)(?<=[.!?])\s+|\n+"
)

ALIAS_PAREN_RE = re.compile(r"([A-Z][A-Za-z0-9\s&_-]{3,60})\s+\(([A-Z0-9-]{2,15})\)")


def _extract_local_deterministic(chunk: ChunkRecord) -> ChunkExtractionResult:
    """
    Deterministic, high-precision entity and relationship extractor with exact character spans,
    alias capture, temporal marker attachment, and explicit vs. inferred distinction.
    """
    text = chunk.text
    found_entities: Dict[str, ExtractedEntity] = {}
    alias_map: Dict[str, List[str]] = {}

    # 1. Detect explicit parenthetical aliases, e.g., "Helios Payment Gateway (HPG)"
    for match in ALIAS_PAREN_RE.finditer(text):
        full_name = " ".join(match.group(1).strip().split())
        acronym = match.group(2).strip()
        if full_name not in STOP_ENTITY_NAMES:
            alias_map.setdefault(full_name, [])
            if acronym not in alias_map[full_name]:
                alias_map[full_name].append(acronym)

    # 2. Extract typed entities via domain rules
    for pattern, ent_type in KNOWN_ENTITY_PATTERNS:
        for match in pattern.finditer(text):
            raw_name = " ".join(match.group(1).strip().split())
            if raw_name in STOP_ENTITY_NAMES or len(raw_name) < 2:
                continue
            start_idx, end_idx = match.span(1)
            # Extract sentence context as evidence quote
            sent_start = max(0, text.rfind(".", 0, start_idx) + 1)
            sent_end_dot = text.find(".", end_idx)
            sent_end = len(text) if sent_end_dot == -1 else min(len(text), sent_end_dot + 1)
            quote = " ".join(text[sent_start:sent_end].strip().split())
            if len(quote) < 3:
                quote = raw_name

            aliases = list(alias_map.get(raw_name, []))
            # Also check if acronym appears right after raw_name in text
            after_text = text[end_idx : end_idx + 20]
            acr_match = re.match(r"^\s*\(([A-Z0-9-]{2,12})\)", after_text)
            if acr_match and acr_match.group(1) not in aliases:
                aliases.append(acr_match.group(1))

            if raw_name not in found_entities:
                found_entities[raw_name] = ExtractedEntity(
                    name=raw_name,
                    entity_type=ent_type,
                    aliases=aliases,
                    description=f"{ent_type.value} mentioned in section '{chunk.section_title}' (Page {chunk.page_number}).",
                    confidence=0.92,
                    evidence_quote=quote[:580],
                    char_start=chunk.char_start + start_idx,
                    char_end=chunk.char_start + end_idx,
                )
            else:
                for a in aliases:
                    if a not in found_entities[raw_name].aliases:
                        found_entities[raw_name].aliases.append(a)

    # 3. Extract explicit intra-sentence relationships
    sentences = SENTENCE_SPLIT_RE.split(text)
    relationships: List[ExtractedRelationship] = []
    seen_edges = set()

    entity_list = list(found_entities.values())
    # Map surface forms (including aliases) back to canonical entity name in this chunk
    surface_to_entity: List[Tuple[str, ExtractedEntity]] = []
    for ent in entity_list:
        surface_to_entity.append((ent.name, ent))
        for al in ent.aliases:
            if len(al) >= 2:
                surface_to_entity.append((al, ent))
    # Sort longest surface form first to prevent partial substring collisions
    surface_to_entity.sort(key=lambda x: len(x[0]), reverse=True)

    running_offset = 0
    for sent in sentences:
        sent_stripped = sent.strip()
        if len(sent_stripped) < 8:
            running_offset += len(sent) + 1
            continue

        sent_pos = text.find(sent_stripped, running_offset)
        if sent_pos == -1:
            sent_pos = running_offset
        running_offset = sent_pos + len(sent_stripped)

        # Find all entities mentioned in this sentence with their positions
        sent_mentions: List[Tuple[int, int, ExtractedEntity]] = []
        occupied_spans: List[Tuple[int, int]] = []
        for surf, ent in surface_to_entity:
            pat = (
                (r"\b" if surf[0].isalnum() else r"(?<!\w)")
                + re.escape(surf)
                + (r"\b" if surf[-1].isalnum() else r"(?!\w)")
            )
            for m in re.finditer(pat, sent_stripped):
                s_idx, e_idx = m.span()
                if any(not (e_idx <= os or s_idx >= oe) for os, oe in occupied_spans):
                    continue
                occupied_spans.append((s_idx, e_idx))
                sent_mentions.append((s_idx, e_idx, ent))

        sent_mentions.sort(key=lambda x: x[0])
        if len(sent_mentions) < 2:
            continue

        temp_match = TEMPORAL_CUE_RE.search(sent_stripped)
        temporal_marker = temp_match.group(1) if temp_match else None

        # Check pairs of entities in sentence order
        for i in range(len(sent_mentions)):
            for j in range(i + 1, len(sent_mentions)):
                pos_a, end_a, ent_a = sent_mentions[i]
                pos_b, end_b, ent_b = sent_mentions[j]
                if ent_a.name == ent_b.name:
                    continue

                between_text = sent_stripped[end_a:pos_b]
                matched_rel: Optional[RelationshipType] = None
                cue_region = ""
                for cue_re, rel_type in RELATIONSHIP_CUES:
                    if cue_re.search(between_text):
                        matched_rel = rel_type
                        cue_region = between_text
                        break

                # Fallback check across whole sentence if only 2 entities in sentence
                if matched_rel is None and len(sent_mentions) == 2:
                    for cue_re, rel_type in RELATIONSHIP_CUES:
                        if cue_re.search(sent_stripped):
                            matched_rel = rel_type
                            cue_region = sent_stripped
                            break

                is_inferred = False
                confidence = 0.90
                src_ent = ent_a
                tgt_ent = ent_b
                if matched_rel in (RelationshipType.OPERATES, RelationshipType.ACQUIRED) and PASSIVE_REVERSE_CUE_RE.search(cue_region):
                    src_ent, tgt_ent = ent_b, ent_a
                if matched_rel is None:
                    # Infer typed edge based on entity type semantics if adjacent in same clause
                    if (pos_b - end_a) <= 85:
                        is_inferred = True
                        confidence = 0.72
                        if ent_b.entity_type == EntityType.METRIC:
                            matched_rel = RelationshipType.REPORTED_METRIC
                        elif ent_b.entity_type == EntityType.LOCATION:
                            matched_rel = RelationshipType.LOCATED_IN
                        elif ent_b.entity_type == EntityType.POLICY:
                            matched_rel = RelationshipType.REGULATED_BY
                        elif ent_a.entity_type == EntityType.EVENT and ent_b.entity_type in (EntityType.SYSTEM, EntityType.ORGANIZATION):
                            matched_rel = RelationshipType.IMPACTS
                        else:
                            matched_rel = RelationshipType.ASSOCIATED_WITH

                if matched_rel is not None:
                    edge_key = (src_ent.name, tgt_ent.name, matched_rel.value)
                    if edge_key not in seen_edges:
                        seen_edges.add(edge_key)
                        relationships.append(
                            ExtractedRelationship(
                                source_entity=src_ent.name,
                                target_entity=tgt_ent.name,
                                relationship_type=matched_rel,
                                is_inferred=is_inferred,
                                confidence=confidence,
                                evidence_quote=" ".join(sent_stripped.split())[:580],
                                char_start=chunk.char_start + sent_pos,
                                char_end=chunk.char_start + sent_pos + len(sent_stripped),
                                temporal_marker=temporal_marker,
                            )
                        )

    return ChunkExtractionResult(
        chunk_id=chunk.chunk_id,
        doc_id=chunk.doc_id,
        entities=list(found_entities.values()),
        relationships=relationships,
        extraction_method="local_deterministic",
    )


def validate_raw_llm_extraction_json(
    chunk: ChunkRecord, raw_json_str: str, provider_name: str = "llm"
) -> ChunkExtractionResult:
    """
    Parse and strictly validate untrusted LLM JSON output against ExtractedEntity and
    ExtractedRelationship Pydantic schemas. Never trusts hallucinated relationship types
    or missing provenance quotes.
    """
    warnings: List[str] = []
    try:
        # Strip markdown fences if present
        cleaned = raw_json_str.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.DOTALL).strip()
        payload = json.loads(cleaned)
    except Exception as exc:
        raise ValueError(f"Malformed LLM JSON output from {provider_name}: {exc}") from exc

    if not isinstance(payload, dict):
        raise ValueError(f"Expected JSON object from {provider_name}, got {type(payload).__name__}.")

    valid_entities: List[ExtractedEntity] = []
    raw_entities = payload.get("entities", [])
    if not isinstance(raw_entities, list):
        raise ValueError("Field 'entities' in extraction output must be a list.")

    for idx, item in enumerate(raw_entities):
        try:
            if not isinstance(item, dict):
                warnings.append(f"Skipped non-object entity at index {idx}")
                continue
            if not isinstance(item.get("evidence_quote"), str) or not item["evidence_quote"].strip():
                warnings.append(f"Rejected ungrounded entity at index {idx}: missing evidence_quote")
                continue
            ent = ExtractedEntity.model_validate(item)
            valid_entities.append(ent)
        except ValidationError as verr:
            warnings.append(f"Rejected invalid entity at index {idx}: {verr.errors()[0]['msg']}")

    valid_relationships: List[ExtractedRelationship] = []
    raw_rels = payload.get("relationships", [])
    if not isinstance(raw_rels, list):
        raise ValueError("Field 'relationships' in extraction output must be a list.")

    for idx, item in enumerate(raw_rels):
        try:
            if not isinstance(item, dict):
                warnings.append(f"Skipped non-object relationship at index {idx}")
                continue
            rel = ExtractedRelationship.model_validate(item)
            valid_relationships.append(rel)
        except ValidationError as verr:
            warnings.append(f"Rejected invalid relationship at index {idx}: {verr.errors()[0]['msg']}")

    return ChunkExtractionResult(
        chunk_id=chunk.chunk_id,
        doc_id=chunk.doc_id,
        entities=valid_entities,
        relationships=valid_relationships,
        extraction_method=provider_name,
        warnings=warnings,
    )


def extract_from_chunk(chunk: ChunkRecord) -> ChunkExtractionResult:
    """
    Extract entities and relationships from a chunk using configured LLM provider,
    falling back safely with recorded warnings if external provider is unreachable.
    """
    provider = settings.llm_provider
    if provider == "local":
        return _extract_local_deterministic(chunk)

    prompt = (
        "Extract entities and typed relationships from the text chunk below.\n"
        f"Allowed entity_type values: {[e.value for e in EntityType]}\n"
        f"Allowed relationship_type values: {[r.value for r in RelationshipType]}\n"
        "Return ONLY valid JSON with keys 'entities' and 'relationships'. Every item MUST include 'evidence_quote' copied verbatim from the chunk.\n\n"
        f"CHUNK TEXT:\n{chunk.text}"
    )

    try:
        if provider == "openai" and settings.openai_api_key:
            with httpx.Client(timeout=20.0) as client:
                resp = client.post(
                    f"{settings.openai_base_url.rstrip('/')}/chat/completions",
                    headers={"Authorization": f"Bearer {settings.openai_api_key}"},
                    json={
                        "model": settings.openai_model,
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.0,
                    },
                )
                resp.raise_for_status()
                content = resp.json()["choices"][0]["message"]["content"]
                return validate_raw_llm_extraction_json(chunk, content, provider_name="openai")

        if provider == "ollama":
            with httpx.Client(timeout=20.0) as client:
                resp = client.post(
                    f"{settings.ollama_base_url.rstrip('/')}/api/generate",
                    json={"model": settings.ollama_model, "prompt": prompt, "stream": False},
                )
                resp.raise_for_status()
                content = resp.json().get("response", "")
                return validate_raw_llm_extraction_json(chunk, content, provider_name="ollama")
    except Exception as exc:
        fallback = _extract_local_deterministic(chunk)
        fallback.warnings.append(
            f"External provider '{provider}' failed ({exc}); used deterministic local extraction fallback."
        )
        return fallback

    return _extract_local_deterministic(chunk)


async def extract_chunks_async(
    chunks: List[ChunkRecord],
    max_concurrency: int = 5,
    on_progress: Optional[Callable[[int, int], Awaitable[None]]] = None,
) -> List[ChunkExtractionResult]:
    """
    Extract entities and relationships across chunks concurrently using a shared httpx.AsyncClient,
    bounded semaphore, structured JSON mode, retry backoff, and safe deterministic fallback.
    """
    total = len(chunks)
    if total == 0:
        return []

    provider = settings.llm_provider
    if provider == "local":
        results: List[ChunkExtractionResult] = []
        for idx, chk in enumerate(chunks, start=1):
            res = await asyncio.to_thread(_extract_local_deterministic, chk)
            results.append(res)
            if on_progress is not None:
                await on_progress(idx, total)
        return results

    sem = asyncio.Semaphore(max(1, max_concurrency))
    completed_count = 0
    progress_lock = asyncio.Lock()

    def _build_prompt(chunk: ChunkRecord) -> str:
        return (
            "Extract entities and typed relationships from the text chunk below (supports Indonesian and English).\n"
            f"Allowed entity_type values: {[e.value for e in EntityType]}\n"
            f"Allowed relationship_type values: {[r.value for r in RelationshipType]}\n"
            "Return ONLY valid JSON with keys 'entities' and 'relationships'. Every item MUST include 'evidence_quote' copied verbatim from the chunk.\n\n"
            f"CHUNK TEXT:\n{chunk.text}"
        )

    async def _extract_one(client: httpx.AsyncClient, chunk: ChunkRecord) -> ChunkExtractionResult:
        nonlocal completed_count
        prompt = _build_prompt(chunk)
        result: Optional[ChunkExtractionResult] = None

        async with sem:
            last_exc: Optional[Exception] = None
            for attempt in range(3):
                try:
                    if provider == "openai" and settings.openai_api_key:
                        resp = await client.post(
                            f"{settings.openai_base_url.rstrip('/')}/chat/completions",
                            headers={"Authorization": f"Bearer {settings.openai_api_key}"},
                            json={
                                "model": settings.openai_model,
                                "messages": [{"role": "user", "content": prompt}],
                                "temperature": 0.0,
                                "response_format": {"type": "json_object"},
                            },
                        )
                        if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                            await asyncio.sleep(0.5 * (2**attempt))
                            continue
                        resp.raise_for_status()
                        content = resp.json()["choices"][0]["message"]["content"]
                        result = validate_raw_llm_extraction_json(chunk, content, provider_name="openai")
                        break
                    elif provider == "ollama":
                        resp = await client.post(
                            f"{settings.ollama_base_url.rstrip('/')}/api/generate",
                            json={
                                "model": settings.ollama_model,
                                "prompt": prompt,
                                "stream": False,
                                "format": "json",
                            },
                        )
                        if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                            await asyncio.sleep(0.5 * (2**attempt))
                            continue
                        resp.raise_for_status()
                        content = resp.json().get("response", "")
                        result = validate_raw_llm_extraction_json(chunk, content, provider_name="ollama")
                        break
                    else:
                        break
                except Exception as exc:
                    last_exc = exc
                    if attempt < 2:
                        await asyncio.sleep(0.5 * (2**attempt))

            if result is None:
                result = await asyncio.to_thread(_extract_local_deterministic, chunk)
                if last_exc is not None:
                    result.warnings.append(
                        f"External provider '{provider}' failed ({last_exc}); used deterministic local extraction fallback."
                    )

        async with progress_lock:
            completed_count += 1
            if on_progress is not None:
                await on_progress(completed_count, total)

        return result

    async with httpx.AsyncClient(timeout=30.0) as client:
        results = await asyncio.gather(*(_extract_one(client, chk) for chk in chunks))
    return list(results)
