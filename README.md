<div align="center">

# 🌐 Sistem Automated GraphRAG Enterprise
### Knowledge Graph Enterprise + Hybrid Vector/Lexical RAG dengan Multi-Hop Reasoning Berbasis Bukti

[![Python](https://img.shields.io/badge/Python-3.10%2B-blue.svg?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688.svg?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Tailwind CSS](https://img.shields.io/badge/Tailwind_CSS-v3.4.17-38B2AC.svg?logo=tailwind-css&logoColor=white)](https://tailwindcss.com/)
[![Tests](https://img.shields.io/badge/Tests-36%2F36%20Passed-success.svg?logo=pytest&logoColor=white)](https://docs.pytest.org/)
[![Security](https://img.shields.io/badge/Security-RBAC%20%7C%20Document%20ACL%20%7C%20CSRF-indigo.svg)](https://owasp.org/)
[![License](https://img.shields.io/badge/License-MIT-amber.svg)](LICENSE)

*Platform Automated GraphRAG enterprise berbasis bukti yang menggabungkan parsing dokumen sadar-struktur, ekstraksi entitas & relasi tervalidasi skema (bilingual Indonesia + Inggris), resolusi alias konservatif, property graph NetworkX + SQLite ACID, retrieval hibrida dense vector + BM25, deteksi komunitas Greedy Modularity, dan generasi jawaban berdasar sitasi tanpa halusinasi.*

---

[Gambaran Umum](#-gambaran-umum) •
[Tampilan Antarmuka](#-tampilan-antarmuka--tangkapan-layar) •
[Arsitektur Sistem](#-arsitektur-sistem) •
[Fitur Utama](#-fitur-utama) •
[Akun Default](#-akun-default--kredensial) •
[Panduan Memulai Cepat](#-panduan-memulai-cepat) •
[Panduan Pengujian Fitur](#-panduan-pengujian-fitur-langkah-demi-langkah) •
[Referensi API](#-referensi-api) •
[Pengujian Otomatis](#-pengujian-otomatis--verifikasi-cicd) •
[Keamanan Sistem](#-keamanan--pertahanan-berlapis) •
[Struktur Proyek](#-struktur-direktori-proyek)

</div>

---

## 📌 Gambaran Umum

**Automated GraphRAG** dirancang untuk mengatasi kelemahan utama pada sistem RAG konvensional berbasis vektor murni (*vector-only*): konteks yang terfragmentasi, ketidakmampuan mendeteksi keterhubungan sebab-akibat lintas-dokumen, halusinasi relasi, serta kegagalan dalam menjawab pertanyaan multi-langkah (*multi-hop reasoning*) yang berkembang seiring waktu.

Dengan menyatukan **parsing dokumen sadar-struktur (*structure-aware*)**, **property knowledge graph konservatif**, dan **retrieval hibrida dense vector + BM25**, sistem ini mampu menelusuri rantai inferensi lintas dokumen meskipun dokumen-dokumen tersebut tidak memiliki kesamaan kata kunci langsung dengan pertanyaan pengguna. Setiap klaim jawaban diverifikasi secara ketat melalui sitasi dokumen inline (`[cit-01]`, `[cit-02]`) dan penelusuran jalur graph (`[pth-...]`) beserta skor *live citation grounding* (`citation_verification`), serta mengembalikan **abstinensi jujur (*zero-fabrication abstention*)** jika bukti yang tersedia tidak memadai.

---

## 🖼️ Tampilan Antarmuka & Tangkapan Layar

Platform ini dilengkapi antarmuka web enterprise modern yang dibangun dengan Tailwind CSS v3, dilengkapi **Command Palette (`Ctrl+K`)**, eksplorasi knowledge graph SVG interaktif & unduh vektor SVG, analitik topologi graf (*centrality hubs*), upload drag-and-drop + re-index per dokumen, riwayat query persisten (*instant replay*), manajemen kunci API dinamis, serta **Custom Benchmark Builder**.

### 1. Penjelajah Knowledge Graph & Resolusi Entitas
*Memvisualisasikan entitas dan relasi properti pada kanvas SVG interaktif (curved parallel/self-loop paths, zoom-to-cursor, 1-hop/2-hop focus mode, 10-type legend), lengkap dengan Multi-Hop Path Finder, panel inspeksi kutipan bukti verbatim, tombol Export JSON/Markdown, serta alur review resolusi entitas ambigu (`uncertain_matches`).*

![Knowledge Graph & Entity Resolution Explorer](docs/screenshots/AutomatedGraph.png)

### 2. Workspace Tanya-Jawab Berbasis Sitasi (Multi-Hop QA)
*Menyintesis jawaban lintas dokumen dalam Bahasa Indonesia maupun Inggris dengan sitasi teks inline (`[cit-01]`, `[cit-02]`), jalur bukti graph (`[pth-...]`), badge verifikasi grounding referensi real-time, tombol ekspor JSON/Markdown, serta ringkasan tematik komunitas.*

![Evidence-Grounded Query & Citation Workspace](docs/screenshots/AutomatedGraph1.png)

### 3. Pustaka Dokumen, Pipeline Ingesti & Kontrol Akses Granular (ACL)
*Parsing dokumen multi-format (`.md`, `.pdf`, `.txt`, `.json`, `.csv`) secara sinkron maupun asinkron (`?async_mode=true` dengan antrean job), pelacakan token, dan pengaturan hak akses tingkat dokumen (`Tenant-Wide`, `Restricted`, `Private` + user allowlist).*

![Document Library & Access Control](docs/screenshots/AutomatedGraph2.png)

### 4. Evaluasi Komparatif: Baseline Vektor vs. Hybrid GraphRAG
*Tolok ukur empiris side-by-side yang mengukur Fact Recall, Akurasi Sitasi, Cakupan Lintas-Dokumen, Abstinensi, serta perbandingan latensi eksekusi dalam scope dokumen terotorisasi pengguna.*

![Comparative Evaluation Benchmark](docs/screenshots/AutomatedGraph3.png)

---

## 🏗️ Arsitektur Sistem

```mermaid
flowchart TD
    subgraph Ingestion["1. Ingesti & Prapemrosesan"]
        Doc["Upload Dokumen\n(.pdf, .md, .txt, .json, .csv)"] --> Val["Validator MIME, Batas PDF & UTF-8"]
        Val --> Chunker["Structure-Aware Chunker\n([Page N], Heading, SHA-256 ID)"]
    end

    subgraph ExtractionStore["2. Ekstraksi & Knowledge Graph"]
        Chunker --> Extractor["Bilingual Schema-Validated Extractor\n(ID+EN, Entitas, Relasi, Verbatim Span)"]
        Extractor --> Resolver["Conservative Entity Resolver\n(Alias, Akronim, Isolasi Versi & Resolusi Manual)"]
        Resolver --> GraphStore["ACID Graph Store + Versioned Cache\n(SQLite + NetworkX Property Graph)"]
        Resolver --> VectorStore["Vector & BM25 Store\n(Batch Embedding + Character N-Gram + Indeks Inversi)"]
        GraphStore --> Community["Deteksi Komunitas Greedy Modularity"]
    end

    subgraph SecurityLayer["3. Lapisan Keamanan & Kontrol Akses"]
        UserReq["Permintaan Pengguna"] --> Auth["HMAC Session + CSRF + SHA-256 API Key Resolver"]
        Auth --> ACL["Filter ACL Dokumen & Tenant Isolation\n(Tenant / Restricted / Private + User Allowlist)"]
    end

    subgraph HybridEngine["4. Engine Retrieval Hibrida & Generasi"]
        ACL --> Retrieval["Hybrid Engine\n(Dense Vector + BM25 + Multi-Hop Graph + Communities)"]
        GraphStore -.-> Retrieval
        VectorStore -.-> Retrieval
        Community -.-> Retrieval
        Retrieval --> Guard["CypherGuard & PromptInjectionGuard"]
        Guard --> Synth["Evidence-Grounded Generator\n(Sitasi [cit-XX], Jalur [pth-XX], Verifikasi Grounding)"]
        Synth --> Out["Jawaban Berbasis Bukti + Export / Abstinensi Jujur"]
    end
```

---

## ✨ Fitur Utama

### 1. Ingesti Multi-Format Sadar-Struktur & Antrean Latar Belakang (`backend/ingestion.py`, `backend/pipeline.py`)
- Mendukung `.md`, `.txt`, `.pdf` (via `pypdf`, dengan batas keamanan halaman), `.json`, dan `.csv`.
- Validasi keamanan MIME type, batas ukuran upload (`MAX_UPLOAD_SIZE_BYTES`), pengecekan null-byte, pembacaan streaming terikat ukuran, dan penjagaan kepemilikan `doc_id` saat re-upload.
- Mendukung mode sinkron maupun antrean asinkron (`?async_mode=true` → `HTTP 202` + `GET /api/jobs/{job_id}`) dengan lock per dokumen, drag-and-drop dropzone, tombol **Re-index** (`POST /api/documents/{doc_id}/reindex`), inspeksi entitas per dokumen (`GET /api/documents/{doc_id}/entities`), serta *startup recovery* otomatis bila ada job tertinggal.

### 2. Ekstraksi Bilingual ID+EN Tervalidasi Skema & Provenance (`backend/extraction.py`, `backend/nlp_multilingual.py`)
- Validasi 10 tipe `EntityType`: `ORGANIZATION`, `PERSON`, `SYSTEM`, `EVENT`, `LOCATION`, `METRIC`, `POLICY`, `TECHNOLOGY`, `CONCEPT`, `DATE`.
- Allowlist relasi `RelationshipType`: `DEPENDS_ON`, `CAUSED_BY`, `OPERATES`, `ACQUIRED`, `PARTNERED_WITH`, `REGULATED_BY`, `LOCATED_IN`, `DEVELOPED_BY`, `IMPACTS`, `REPORTED_METRIC`, `SUCCEEDED_BY`, `ASSOCIATED_WITH`.
- Normalisasi multibahasa Indonesia + Inggris (penjagaan akar kata, penanganan klitik `-nya/-lah/-kah/-pun`, glosarium sinonim lintas-bahasa, serta orientasi relasi *passive-voice* `oleh`/`by`).

### 3. Resolusi Entitas Konservatif & Workflow Review Interaktif (`backend/entity_resolution.py`, `backend/graph_store.py`)
- Deteksi alias/akronim otomatis serta pencegahan *overmerging* pada entitas dengan versi berbeda (`v2.4` vs `v1.9`), wilayah (`US` vs `UK`), atau kualifikasi korporasi Indonesia (`PT`, `Tbk`).
- Admin dan Analyst dapat menyelesaikan antrean `uncertain_matches` melalui UI Graph Explorer (**Approve Merge** atau **Keep Distinct**), tersimpan permanen di `entity_resolution_decisions` agar keputusan tetap bertahan saat dokumen di-reindex.

### 4. Property Graph ACID, SVG Renderer & Multi-Hop Path Finder (`backend/graph_store.py`, `frontend/graph-renderer.js`)
- Persistensi relasional SQLite + WAL + `PRAGMA busy_timeout` yang tersinkronisasi dengan `networkx.MultiDiGraph` beserta *tenant-scoped versioned graph cache* (`_CACHE_LOCK`).
- Menjalankan algoritma `networkx.algorithms.community.greedy_modularity_communities` untuk menghasilkan ringkasan tematik komunitas global.
- Visualisasi SVG interaktif: jalur paralel lengkung (*quadratic Bezier*), *self-loop*, pan/zoom mengikuti kursor, mode fokus 1-Hop/2-Hop, filter 10 tipe entitas, **Multi-Hop Path Finder** (dengan pintasan *Set as Path Source/Target* di inspector), analitik topologi (`GET /api/graph/analytics`), unduh graf vektor SVG, serta ekspor subgraf ke **JSON** dan **Markdown** (`GET /api/graph/export`).

### 5. Retrieval Hibrida, Live Citation Verification & Export QA (`backend/retrieval.py`, `backend/generation.py`)
- Strategi `auto`, `hybrid`, `local`, `global`, dan baseline `vector_only`.
- Setiap respons query menyertakan `citation_verification` yang memeriksa kecocokan setiap `[cit-XX]` dan `[pth-XX]` pada jawaban terhadap bukti terambil, mendeteksi kontradiksi metrik (misalnya `SLA` vs `RTO` vs `MTTR`), mendukung filter cakupan dokumen (*Document Scope Picker*), riwayat query persisten dengan *instant replay* bervalidasi ACL (`GET /api/query/history`), serta ekspor laporan QA ke **JSON** dan **Markdown**.

### 6. Autentikasi Enterprise, RBAC, Dynamic API Keys & ACL Dokumen (`backend/auth.py`, `backend/security.py`)
- **Hashing Password PBKDF2-HMAC-SHA256** (310.000 iterasi + salt kriptografis 16-byte) dengan comparison constant-time anti-timing attack.
- **Sesi HMAC-SHA256 & Cookie `HttpOnly`**: Token bertanda tangan dilengkapi `token_version` (`tv`) untuk invalidasi instan saat logout, perubahan password, perubahan `allowed_doc_ids`, penurunan peran, atau penonaktifan user, plus proteksi anti-CSRF (`X-CSRF-Token`).
- **Dynamic Tenant-Scoped API Keys**: Admin dapat menerbitkan dan mencabut key API (`agk_...`, disimpan sebagai hash SHA-256 di tabel `api_keys`) dengan batas peran, `allowed_doc_ids`, dan kedaluwarsa opsional.
- **Konfigurasi Runtime Terisolasi per Tenant**: Pengaturan pada `PUT /api/config` disimpan pada tabel `tenant_runtime_settings` per tenant dan dilindungi oleh validator anti-SSRF pada `ollama_base_url`.

---

## 👥 Akun Default & Kredensial

Saat inisialisasi pertama kali pada basis data kosong, sistem membuat 4 akun bawaan lintas dua tenant:

| Tenant | Role | Username | Email | Password Default | Ringkasan Izin Akses |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `tenant-alpha` | **Admin** | `admin` | `admin@graphrag.local` | `Admin@GraphRAG2026!` | **Akses Penuh**: Manajemen user & sesi, API keys dinamis, konfigurasi runtime, log audit, seluruh dokumen & ACL, graph explorer, query, evaluasi. |
| `tenant-alpha` | **Analyst** | `analyst` | `analyst@aurelia-cloud.internal` | `Analyst@GraphRAG2026!` | **Power User**: Unggah/hapus dokumen, atur ACL dokumen miliknya, tinjau `uncertain_matches`, jalankan query GraphRAG & benchmark evaluasi. |
| `tenant-alpha` | **Viewer** | `viewer` | `viewer@aurelia-cloud.internal` | `Viewer@GraphRAG2026!` | **Hanya Baca**: Eksplorasi graph, export subgraph terotorisasi, dan query **hanya pada dokumen yang diizinkan**. |
| `tenant-beta` | **Analyst** | `beta_analyst` | `analyst@beta-holdings.internal` | `Analyst@GraphRAG2026!` | **Tenant Terisolasi**: Akses penuh workspace pada `tenant-beta` (terisolasi sepenuhnya dari `tenant-alpha`). |

> 💡 **Catatan Keamanan Mode Produksi**: Tombol Quick-Fill login hanya aktif saat `APP_ENV=development` (atau `ENABLE_DEV_QUICK_LOGIN=true`) dan **dinonaktifkan otomatis** saat `APP_ENV=production`. Pada `APP_ENV=production`, sistem menerapkan mode *fail-closed* yang mewajibkan `SESSION_SECRET` minimal 32 karakter serta `REQUIRE_AUTH=true`.

---

## 🚀 Panduan Memulai Cepat

### Prasyarat Sistem
- **Python 3.10+**
- **Node.js 20+** *(untuk linting JS dan kompilasi Tailwind CSS v3 + sinkronisasi ke `public/`)*

### 1. Kloning & Persiapan Lingkungan
```bash
git clone https://github.com/MTaufikIqball00/AutomatedGraph.git
cd AutomatedGraph

cp .env.example .env
```

### 2. Instalasi Dependensi Python & Frontend
```bash
python -m pip install --upgrade pip
pip install -r requirements-dev.txt
npm ci
```

### 3. Build Tailwind CSS & Sinkronisasi `public/`
```bash
npm run build
```

### 4. Menjalankan Aplikasi Lokal
Gunakan salah satu peluncur (*launcher*):
- **Windows Batch:** `run.bat`
- **Windows PowerShell:** `./run.ps1`
- **Lintas Platform (Python):** `python launch.py`

*Server Uvicorn akan berjalan secara default pada `http://127.0.0.1:8765` dengan SQLite lokal pada `./data/graphrag.db`.*

### 5. Deployment Produksi (Docker Self-Hosted Baseline) & Mode Preview (Vercel)

#### Opsi Produksi Resmi — Docker Self-Hosted dengan Volume Persisten
Untuk penggunaan produksi dengan persistensi ACID penuh, antrean ingesti latar belakang (*async background jobs*), `token_version` revokasi sesi lintas-worker, dan tanpa batasan timeout serverless:
```bash
export SESSION_SECRET="$(python -c 'import secrets; print(secrets.token_hex(32))')"
export ALLOWED_ORIGINS="https://graphrag.perusahaan-anda.com"

docker compose up -d --build
```

#### Mode Preview / Ephemeral Demo — Vercel (Serverless)
Vercel tetap didukung untuk demonstrasi dan pratinjau cepat:
1. Hubungkan repository GitHub ke [Vercel](https://vercel.com).
2. Atur Environment Variables di dashboard Vercel:
   - `APP_ENV=production`
   - `REQUIRE_AUTH=true`
   - `SESSION_SECRET=<random-string-minimal-32-karakter>` *(wajib — fail-closed bila kosong)*
   - `ALLOWED_ORIGINS=https://nama-app-anda.vercel.app`
   - `TRUST_PROXY_HEADERS=true`
   - `COOKIE_SECURE=true`
   - `OPENAI_API_KEY` *(opsional bila memakai OpenAI)*
3. *Catatan Arsitektur*: Pada lingkungan serverless tanpa basis data eksternal, SQLite menggunakan `/tmp/graphrag.db` yang bersifat *ephemeral* (sementara) dengan batas eksekusi `maxDuration: 60` detik. Gunakan **Docker Self-Hosted** untuk data produksi permanen.

---

## 🧪 Panduan Pengujian Fitur Langkah demi Langkah

1. **Autentikasi & Kebersihan Sesi**: Masuk via `POST /api/auth/login` (cookie `HttpOnly` + `X-CSRF-Token`). Ubah password atau cabut sesi untuk memverifikasi rotasi `token_version`.
2. **Ingesti & ACL Dokumen**: Klik **Load Synthetic Demo Corpus (3 Docs)** (`Cloud Architecture`, `Incident INC-2026-041`, `Regulasi DORA`) atau unggah file baru (`.md/.pdf/.txt/.json/.csv`). Uji pengaturan visibilitas (`Tenant-Wide`, `Restricted`, `Private` + user allowlist).
3. **Penjelajah Knowledge Graph SVG**: Uji filter tipe entitas (termasuk `CONCEPT`), *1-Hop/2-Hop Focus Depth*, drag/zoom-to-cursor, **Multi-Hop Path Finder** (klik jalur alternatif di daftar hasil), review `uncertain_matches` (**Approve Merge** / **Keep Distinct**), dan ekspor **JSON/Markdown**.
4. **Grounded QA Copilot (ID + EN)**: Ajukan pertanyaan lintas dokumen pada **Hybrid GraphRAG**, periksa inline `[cit-XX]` / `[pth-XX]`, badge `citation_verification`, tombol salin & ekspor **JSON/Markdown**, serta abstinensi untuk topik di luar korpus.
5. **Administrasi & Dynamic API Keys (Admin)**: Pada tab **Users & RBAC**, buat user baru, terbitkan **Tenant API Key** (`agk_...`) untuk integrasi CLI (`X-API-Key` atau `Authorization: Bearer agk_...`), cabut key seketika, dan periksa `audit_logs`.
6. **Evaluasi & Observabilitas**: Jalankan **Run Evaluation Suite** untuk membandingkan Vector-Only RAG vs Hybrid GraphRAG dalam scope dokumen pengguna, dan pantau `jobs` serta telemetry query.

---

## 📡 Referensi API

Seluruh endpoint terproteksi memerlukan cookie sesi `HttpOnly` yang valid (disertai header `X-CSRF-Token` pada request mutasi) atau header `Authorization: Bearer <token>` / `X-API-Key`.

| Metode | Endpoint | Deskripsi | Peran / Izin Akses Minimal |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/health` | Status kesehatan layanan & metadata runtime non-sensitif | Publik |
| `GET` | `/api/auth/client-config` | Konfigurasi non-sensitif UI login (`quick_fill_enabled`) | Publik |
| `POST` | `/api/auth/login` | Autentikasi pengguna, signed session token, & cookie `HttpOnly` | Publik |
| `POST` | `/api/auth/logout` | Pencabutan sesi aktif & penghapusan cookie | Terautentikasi |
| `GET` | `/api/auth/whoami` | Mengambil data identitas pengguna aktif & peran | Terautentikasi |
| `POST` | `/api/auth/change-password` | Memperbarui password & merotasi `token_version` sesi | Terautentikasi |
| `GET` | `/api/overview` | Statistik ringkasan dasbor & distribusi data | Terautentikasi |
| `GET` | `/api/documents` | Daftar dokumen yang berhak diakses pengguna | `documents:read` |
| `POST` | `/api/documents/upload` | Ingesti file baru (`?async_mode=true` mengembalikan `202` + `job_id`) | `admin` / `analyst` |
| `POST` | `/api/documents/load-demo-fixtures` | Memuat 3 korpus sampel dokumen enterprise | `admin` / `analyst` |
| `GET` | `/api/documents/{doc_id}/chunks` | Daftar chunk teks terstruktur untuk suatu dokumen terotorisasi | `documents:read` |
| `GET` | `/api/documents/{doc_id}/entities` | Daftar entitas kanonikal & jumlah mention yang diekstrak dari dokumen | `documents:read` + `graph:read` |
| `POST` | `/api/documents/{doc_id}/reindex` | Menjalankan ulang ekstraksi & pengindeksan dokumen dengan preservasi ACL | `admin` / owner |
| `PUT` | `/api/documents/{doc_id}/acl` | Memperbarui visibilitas (`tenant`/`restricted`/`private`) & ACL | `admin` / owner |
| `DELETE` | `/api/documents/{doc_id}` | Menghapus dokumen, chunk, dan node graf yatim secara kaskade | `admin` / owner |
| `GET` | `/api/graph/subgraph` | Mengambil subgraf entitas & relasi terfilter ACL dokumen | `graph:read` |
| `GET` | `/api/graph/analytics` | Metrik topologi graf (density, components, hubs, bridges) terfilter ACL | `graph:read` |
| `GET` | `/api/graph/export` | Ekspor subgraf & provenance dalam format `json` atau `markdown` | `graph:read` |
| `GET` | `/api/graph/entities` | Daftar entitas terotorisasi untuk kontrol Path Finder | `graph:read` |
| `GET` | `/api/graph/shortest-path` | Menelusuri jalur terpendek multi-hop antar entitas | `graph:read` |
| `GET` | `/api/graph/uncertain-matches` | Daftar pasangan entitas ambigu (`pending` / `resolved` / `all`) | `graph:read` |
| `POST` | `/api/graph/uncertain-matches/{match_id}/resolve` | Menyetujui penggabungan (*merge*) atau pemisahan entitas | `graph:resolve_entities` |
| `GET` | `/api/graph/communities` | Mengambil ringkasan tematik komunitas terotorisasi | `graph:read` |
| `POST` | `/api/query` | Menjalankan query RAG hibrida dengan `citation_verification` | `query:execute` |
| `GET` | `/api/query/history` & `/api/query/history/{query_id}` | Riwayat query persisten & replay snapshot dengan re-validasi ACL | `query:execute` |
| `GET` | `/api/jobs` & `/api/jobs/{job_id}` | Daftar & progres real-time pekerjaan ingesti dokumen | `jobs:read` |
| `GET` | `/api/observability/logs` | Telemetry query terfilter peran & pengguna | `observability:read` |
| `GET` / `PUT` | `/api/config` | Membaca atau memperbarui konfigurasi runtime per tenant | `config:read` / Admin |
| `GET` / `POST` / `PATCH` | `/api/users` | Manajemen pengguna tenant & cakupan dokumen | `users:read` / `users:manage` |
| `POST` | `/api/users/{user_id}/revoke-sessions` | Mencabut seluruh sesi aktif user via rotasi `token_version` | `users:manage` (Admin) |
| `GET` / `POST` / `DELETE` | `/api/api-keys` & `/api/api-keys/{key_id}` | Membuat, mendaftar, dan mencabut API Key dinamis SHA-256 | `users:manage` (Admin) |
| `GET` | `/api/audit-logs` | Mengambil catatan log audit keamanan sistem | `audit:read` (Admin) |
| `POST` | `/api/evaluation/run` | Menjalankan benchmark bawaan atau kustom (`CustomEvaluationRequest`) + `summary_deltas` | `admin` / `analyst` |

---

## 🧪 Pengujian Otomatis & Verifikasi CI/CD

Proyek ini dilengkapi GitHub Actions CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)), `pyproject.toml`, `ruff`, `eslint`, serta **36 rangkaian pengujian otomatis** lintas 5 berkas tes:
- [`tests/test_graphrag_system.py`](tests/test_graphrag_system.py) (11 pengujian inti RAG, RBAC, ACL, sesi, dan UI)
- [`tests/test_engineering_hardening.py`](tests/test_engineering_hardening.py) (10 pengujian produksi: fail-closed `SESSION_SECRET`, CORS, DB rate limiter, `token_version`, config persistence, SSRF, Multi-Hop Path Finder, resolusi `uncertain_matches`, bilingual ID+EN, async 202 jobs, migrasi `graphrag.db`)
- [`tests/test_audit_fixes.py`](tests/test_audit_fixes.py) (7 pengujian regresi audit keamanan, isolasi config/eval/jobs/logs, concurrency SQLite/cache, serta passive-voice & grounding)
- [`tests/test_enterprise_features.py`](tests/test_enterprise_features.py) (3 pengujian fitur enterprise: `citation_verification`, ekspor subgraf JSON/Markdown + ACL, CRUD/ACL/expiry/revoke dynamic API keys, dan kontrol renderer SVG)
- [`tests/test_platform_v2_features.py`](tests/test_platform_v2_features.py) (5 pengujian platform v2: query history & ACL replay, document re-index & entities provenance, custom benchmark evaluation + `summary_deltas`, graph topology analytics + ACL, serta sinkronisasi UI v2)

```bash
# Menjalankan seluruh 36 pengujian otomatis Python
pytest -v

# Linter Python & JavaScript, build Tailwind CSS, serta verifikasi sinkronisasi frontend -> public
ruff check backend api tests
npm run lint:js
npm run build
npm run check:sync
```

---

## 🔒 Keamanan & Pertahanan Berlapis

1. **Keamanan Password**: PBKDF2-HMAC-SHA256 dengan salt unik per pengguna, verifikasi digest *constant-time*, dan proteksi timing oracle saat username tidak ditemukan.
2. **Keamanan Sesi & CSRF**: Signed session tokens (`HMAC-SHA256`) disertai validasi database `token_version` dan pencabutan sesi instan; cookie `HttpOnly` (`SameSite=Lax`, `Secure` di produksi) plus wajib verifikasi `X-CSRF-Token`.
3. **API Keys Dinamis Ter-Hash**: Secret `agk_...` hanya dikembalikan sekali saat pembuatan dan hanya hash SHA-256-nya yang disimpan pada SQLite, mendukung ACL per dokumen, kedaluwarsa, dan pencabutan instan.
4. **CypherGuard & PromptInjectionGuard**: Menolak sintaks injeksi Cypher/query graf dan menetralkan instruksi adversarial yang tertanam di dokumen, judul bagian, ringkasan komunitas, maupun jalur graf sebelum menyentuh LLM.
5. **Isolasi Multi-Tenant, SSRF & Production Fail-Closed**: Pengaturan konfigurasi (`tenant_runtime_settings`), vektor, graf, job, audit, dan evaluasi terisolasi per tenant/dokumen; `ollama_base_url` divalidasi terhadap IP privat/link-local metadata; dan `APP_ENV=production` menolak startup tanpa `SESSION_SECRET` (>= 32 karakter) atau jika `REQUIRE_AUTH=false`.

---

## 📂 Struktur Direktori Proyek

```text
Automated GraphRAG/
├── .github/
│   └── workflows/
│       └── ci.yml                 # CI Pipeline (Python 3.10/3.12 pytest+ruff, Node lint+build+sync, prod security)
├── api/
│   └── index.py                   # Entrypoint Serverless Function FastAPI untuk Vercel
├── backend/
│   ├── __init__.py
│   ├── auth.py                    # PBKDF2, HMAC session tokens + token_version, DB rate limiter, audit log
│   ├── config.py                  # Pydantic settings, Principal model, RBAC matrix, production fail-closed checks
│   ├── database.py                # Skema SQLite + WAL/busy_timeout, migrasi aman, api_keys & tenant_runtime_settings
│   ├── demo_fixtures.py           # Korpus sintetis enterprise 3-dokumen siap uji
│   ├── entity_resolution.py       # Resolusi alias/akronim konservatif & keputusan persisten merge/distinct
│   ├── evaluation.py              # Benchmark komparatif Vector-Only RAG vs Hybrid GraphRAG
│   ├── extraction.py              # Ekstraksi entitas & relasi tervalidasi skema (sync & async)
│   ├── generation.py              # Sintesis grounded, deteksi kontradiksi, PromptInjectionGuard, verify_answer_citations
│   ├── graph_store.py             # Property graph SQLite + NetworkX, versioned cache, shortest path, communities
│   ├── ingestion.py               # Structure-aware chunking (.md, .pdf, .txt, .json, .csv) dengan batas halaman PDF
│   ├── main.py                    # FastAPI app, REST endpoints, ACL/RBAC enforcement, /api/graph/export, /api/api-keys
│   ├── nlp_multilingual.py        # Single source of truth NLP bilingual ID+EN (stopwords, clitics, n-grams, synonim)
│   ├── pipeline.py                # Orkestrasi pipeline ingesti & indexing sinkron/asinkron + per-doc locks
│   ├── retrieval.py               # Router hybrid retrieval (Dense vector + BM25 + Multi-hop graph + Communities)
│   ├── schemas.py                 # Model Pydantic request/response, EntityType, ApiKeyCreateRequest, QueryResponse
│   ├── security.py                # Resolver principal (session + static/dynamic API keys), RBAC & CypherGuard
│   └── vector_store.py            # Batch embedding semantik + indeks leksikal BM25 & isolasi ruang vektor
├── data/                          # Penyimpanan database lokal SQLite (graphrag.db di-ignore git)
├── docs/
│   └── screenshots/               # Tangkapan layar showcase aplikasi
├── frontend/
│   ├── app.js                     # SPA controller, state management, export QA/subgraph, UI API Keys & Path Finder
│   ├── graph-renderer.js          # Interactive SVG Knowledge Graph renderer (curved edges, zoom-to-cursor, 1/2-hop)
│   ├── index.html                 # Antarmuka HTML5 semantik Tailwind CSS dengan landmark aksesibilitas
│   ├── input.css                  # Direktif Tailwind CSS v3 dan utilitas komponen kustom
│   ├── styles.css                 # Stylesheet Tailwind CSS hasil build
│   └── ui-components.js           # Komponen badge, modal, tabel, formatter sitasi aman XSS
├── public/                        # Aset statis tersinkronisasi untuk Vercel CDN
├── scripts/
│   ├── build.js                   # Orkestrasi build Tailwind CSS + sinkronisasi ke public/
│   └── sync-public.js             # Sinkronisasi & verifikasi byte-for-byte (--check) frontend/ -> public/
├── tests/
│   ├── test_audit_fixes.py        # Regresi bug P0/P1 audit keamanan, concurrency, NLP, dan grounding
│   ├── test_engineering_hardening.py # Pengujian hardening produksi, path finder, uncertain matches, async & migrasi
│   ├── test_enterprise_features.py   # Pengujian citation verification, export subgraph, dynamic API keys & UI SVG
│   ├── test_graphrag_system.py    # Pengujian inti parsing, ekstraksi, entity resolution, RBAC, ACL, & UI
│   └── test_platform_v2_features.py  # Pengujian query history replay, re-index, custom eval, graph analytics & UI v2
├── .env.example                   # Template variabel lingkungan
├── .gitignore                     # Pengecualian Git (.env, database lokal, venv, cache)
├── .python-version                # Versi Python untuk build/deployment
├── Dockerfile                     # Kontainer produksi self-hosted (non-root user + /api/health check)
├── LICENSE                        # Lisensi terbuka MIT
├── docker-compose.yml             # Orkestrasi Docker produksi dengan volume persisten /app/data
├── eslint.config.mjs              # Konfigurasi ESLint untuk linting frontend JavaScript
├── launch.py                      # Peluncur lintas platform dengan resolusi port otomatis
├── package.json & package-lock.json # Skrip build, lint JS, check:sync, dan dependensi Tailwind/ESLint
├── pyproject.toml                 # Konfigurasi pytest dan Ruff linter
├── requirements.txt               # Dependensi runtime Python produksi
├── requirements-dev.txt           # Dependensi pengembangan & pengujian (pytest, pytest-asyncio, ruff)
├── run.bat / run.ps1              # Peluncur cepat satu klik untuk Windows
├── tailwind.config.js             # Konfigurasi tema dan token Tailwind CSS v3
└── vercel.json                    # Konfigurasi serverless routing & rewrite Vercel
```

---

## 📄 Lisensi

Proyek ini didistribusikan di bawah lisensi terbuka [MIT License](LICENSE).
