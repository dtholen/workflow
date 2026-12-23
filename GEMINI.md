# Antigravity Project #1 — Media KML/KMZ Generation

## Project Context & Spec
- **Design Doc:** https://docs.google.com/document/d/1sdZkCk4uR9oU3Eh1abWfdnx4HYWR30CwRZFt1Y5L76c/edit?tab=t.0
- **Database:** `/home/dtholen/db/all_media.db` (`media` table: 64,526 rows across 1992–2026 after symlink deduplication; pre-migration backup at `/home/dtholen/db/all_media.db.bak_20261209`)
- **Indexer & Duplicate Detector:** `/home/dtholen/video/py/media2db.py` (symlinked at `/mnt/VideoCut/projects/media/work/media2db.py`)
- **Symlink Deduplicator:** `/home/dtholen/video/py/deduplicate_symlinks.py` (audit log at `/mnt/VideoCut/projects/media/work/logs/symlink_cleanup.jsonl`)
- **Working Directory:** `/mnt/VideoCut/projects/media/work`
- **Main Script:** `/mnt/VideoCut/projects/media/work/generate_kml.py`
- **Local Media HTTP Server:** `/mnt/VideoCut/projects/media/work/media_server.py` (systemd user service `media-http-server.service` on `0.0.0.0:8080`, serving `/home/dtholen/photo` read-only with `Range` support at `http://192.168.2.129:8080/<path>`)
- **Output Directory:** `/mnt/VideoCut/projects/media/work/output`
- **Thumbnails Directory:** `/mnt/VideoCut/projects/media/work/thumbnails` (`640×640` max JPEGs organized by year)
- **Offline Geocoder Data:** `/mnt/VideoCut/projects/media/work/data/cities500.zip` & `countryInfo.txt`

## Current Status (Updated 2026-12-09)
- Migrated `media` table in `/home/dtholen/db/all_media.db` to add `content_hash TEXT`, `idx_media_content_hash`, and `idx_media_file_size`.
- Updated `/home/dtholen/video/py/media2db.py` with:
  - Incremental `(file_size, mtime)` skip (avoids re-running `exiftool` or reporting `updated` on unchanged files; override with `--force-reindex`).
  - SHA-256 `content_hash` calculation during indexing (`--hash-mode always|none`).
  - `--backfill-hashes --hash-scope collisions|all` using a 128 KiB head+tail fast fingerprint pre-filter before full SHA-256.
  - `--duplicate-report` generating `duplicates_exact.csv`, `duplicates_variants.csv`, and `duplicates_report.json` in `/mnt/VideoCut/projects/media/work/logs`.
- Indexed `1992-1998` and `1999`–`2007` (`10,630` files, `0` errors) and completed **symlink deduplication** via `deduplicate_symlinks.py --apply`:
  - Replaced **`6,329` exact duplicate files** across `4,619` groups with **relative symlinks**, freeing **`50.933 GiB`** (`54,688,910,992` bytes) on `/home/dtholen/photo` while keeping every folder intact.
  - Verified all `6,329` symlinks (`0` broken), verified `media_server.py` serves symlinked targets (`200 OK`), and removed the `6,329` duplicate rows from `media` (`64,526` rows remaining; `exact_duplicate_groups: 0` in refreshed `duplicates_report.json`).
  - `386` same-photo metadata variant groups remain (`duplicates_variants.csv`, differing file sizes/re-saves).
  - **Safety Check (`segments`/`clips` protection):** Both `media2db.py --duplicate-report` and `deduplicate_symlinks.py` enforce `segments`/`clips` protection (`protected_references_in_duplicates: 0`).
- `init_db.py` now also initializes/migrates `media` (via `media2db.ensure_media_table`) alongside workflow tables, and `media2db.py` prunes `thumbnails`, `#recycle`, `.Trash-*`, `backup`, and `@eaDir` during directory walks.
- Previously generated KML/KMZ files in `output/` cover `2023`–`2026` (all `< 1.5 MB`, `<= 1,565` features per file, `640px` hosted thumbnails + `http://192.168.2.129:8080/...` links). Re-run `generate_kml.py` (optionally with `--deduplicate`) when ready to generate `1992`–`2022` as well.

## Proposed Next Enhancements
1. Optionally review the `386` metadata variant groups (`duplicates_variants.csv`) and index `2011_DK`, `aktuell`, `movies`.
2. Group placemarks by month/trip `<Folder>` and offset identical burst coordinates.
3. Handle faulty DB records and backfill GPS for non-geotagged files (e.g., GoPro clips with `2016-01-01` reset clocks) via timestamp interpolation or GPMF tracks.

---

# Antigravity Project #2 — Indexing Ordering Documents from Different Input Channels
## Scope Definition
Support input from different sources:
1. PDF files from scanning paper (`-i / --input`, default `/home/dtholen/archive/{current year}/scans`)
2. (Priority 2) Mail: mail body and attachments
3. (Priority 3) Voice (audio file or microphone)
- Index input files, automatically suggest a context, and store data/tokens (statistics) in the database.
- Display results (web-based) and allow modifying assignments.
- Learning cycle using local AI (Ollama) to improve assignments.

## Project Context & Current Status (`PDF_Workflow`, Updated 2026-12-16)
- **Database:** `/home/dtholen/db/all_media.db` (`documents`: 7 verified docs, `contexts`: 7 rows, `context_token_stats`: 749 learned weights, `classification_feedback`: 20 rows, `statements`: 7 rows, `doc_workflow_log`: 55 rows)
- **Working Directory:** `/mnt/VideoCut/projects/media/work/PDF_Workflow`
- **Web Review UI:** `http://localhost:8082` / `http://192.168.2.129:8082` (`pdf-review-server.service` via `systemd --user`)
- **Implemented Scripts & Assets:**
  - `migrate_pdf_workflow.py` — idempotent schema migration & seed setup (document indexing, token stats, FTS5 search, workflow defs, financial ledger statements, refund links, audit log)
  - `ingest_docs.py` — PDF ingestion, hybrid native/OCR text extraction & token indexing; skips duplicate `content_hash` PDFs by default (`--allow-duplicates` to override)
  - `classify_doc.py` — Stage A (statistical token affinity + rules) + Stage B (Ollama structured JSON classification & metadata extraction)
  - `verify_and_learn.py` — human verification/correction feedback logger, Naive-Bayes log-odds retraining (`context_token_stats`), declarative `on_verify` workflow runner (archive copy/move with `documents.file_path` update on move, `statements` ledger entry, SEPA EPC069-12 QR via `qrencode`, refund-to-invoice linking), and document deletion (`delete_document()` / `--delete-doc`, `--delete-file`)
  - `review_server.py` — zero-dependency Web Review & Financial Ledger UI running on `0.0.0.0:8082` (default `Move/Archive file` checkbox checked, duplicate notice on scan, confirmation modal for `Delete DB Entry Only` / `Delete DB + PDF File`)
  - `workflows/` — `wf_health_refund.json`, `wf_invoice_unpaid.json`, `wf_medical_prescription.json`
- **Web Review UI Actions Guide:**
  - `Scan New PDFs` — ingests new PDFs from the scans folder (skipping files whose `content_hash` is already in `documents`) and classifies newly added docs.
  - `Verify & Run Workflows` — saves edited classification/metadata fields, marks the document `verified`, records `classification_feedback`, retrains `context_token_stats`, and executes matching `on_verify` workflow steps (archive copy or move when `Move/Archive file` is checked, `statements` entry, and SEPA QR code generation).
  - `Ignore` — marks the document as ignored so it leaves the `pending` queue without running workflows or retraining on it.
  - `Re-run Fast (Stage A)` — re-classifies the selected document using `classify_doc` (`use_llm=False`, `< 1 s`) from `context_token_stats`, seed keywords, and regex/keyword rules without calling Ollama.
  - `Re-run Ollama` — re-classifies the selected document using Stage B Ollama (`192.168.2.19:11434`, `gemma3:latest`, ~46 s warm) for full structured metadata extraction.
  - `Reset Pending` — shown on non-pending documents; resets `review_status` back to `pending` (clearing `assigned_context_id` and `reviewed_at`) so you can re-verify or re-run workflows (existing archived files and `statements` rows are kept).
  - `Delete` — opens a confirmation modal to choose `Delete DB Entry Only` or `Delete DB + PDF File` (cascades `document_tokens`, `classification_feedback`, `statements`, deletes generated QR PNGs, logs `delete_doc`, and retrains `context_token_stats` if the doc was verified).
- **Verified End-to-End Milestones (2026-12-15 – 2026-12-16):**
  - **Priority 1 — Invoice Flow (`wf_invoice_unpaid`):** Tested end-to-end starting with `doc_id=1` (`2026-12-09_Uniklink_Endabrechnung#2.pdf`) via the Web Review UI — verified classification, trained `context_token_stats` (now 7 verified docs / 749 weights), archived PDF, created `to_be_paid` statements, and generated scannable SEPA EPC QR (`qr_codes/epc_doc1_stmt1.png`, confirmed working with banking app).
  - **2026-12-16 Ingestion & UI Updates:** Added `content_hash` duplicate skipping on import (`ingest_docs.py`, `review_server.py`), safe `Delete` confirmation modal & CLI `--delete-doc` (`verify_and_learn.py`, `review_server.py`), and `Move/Archive file` checked by default in the Review UI.
- **Ollama Configuration & Reliability Fixes (2026-12-14):**
  - Default endpoint: `http://192.168.2.19:11434/api/generate` (CPU-only box, `"size_vram": 0`; local `http://127.0.0.1:11434/api/generate` is also available and ~3–10× faster).
  - Default model changed from `gemma4:latest` (`8.0B`, timed out >300s on CPU at `192.168.2.19`) to **`gemma3:latest`** (`4.3B`, verified in **46.4 s** warm).
  - `classify_doc.py` uses compact head+tail OCR excerpts (`--max-chars 2500`, 64% head / 36% tail), `"think": false`, `"num_predict": 512`, `"num_ctx": 4096`, `"keep_alive": "15m"`, `--timeout 420` (s), and `--retries 1`.
- **Current Focus & Next Steps:**
  - Continue **Priority 1 (Invoice flow)** across more real PDF scans in `/home/dtholen/archive/2026/scans` (via **Scan New PDFs** in the UI or `ingest_docs.py` + `classify_doc.py`) to build up `context_token_stats` training data and tune invoice extraction edge cases (e.g., Belgian OGM `+++XXX/XXXX/XXXXX+++` structured references, already-paid/direct-debit invoices, multi-invoice batches).
  - Later priorities: Prescription / Health Refund linking (`wf_medical_prescription`, `wf_health_refund`), then Email (Priority 2) and Voice (Priority 3) channels.
