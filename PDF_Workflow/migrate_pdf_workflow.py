#!/usr/bin/env python3
"""
Step 1: Idempotent SQLite Schema Migration & Seed Setup for Antigravity Project #2.
Adds document indexing, token statistics, FTS5 search, workflow definitions,
financial ledger statements, refund links, and workflow audit logging to
/home/dtholen/db/all_media.db without touching existing media/segments/clips tables.
"""

import argparse
import json
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

DEFAULT_DB = "/home/dtholen/db/all_media.db"
BASE_DIR = Path("/mnt/VideoCut/projects/media/work/PDF_Workflow")

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

-- 1. Context / Category definitions
CREATE TABLE IF NOT EXISTS contexts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL UNIQUE,
    description     TEXT,
    keywords_seed   TEXT,
    doc_count       INTEGER NOT NULL DEFAULT 0,
    active          INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT DEFAULT CURRENT_TIMESTAMP
);

-- 2. Channel-agnostic document registry (Phase 1: pdf_scan)
CREATE TABLE IF NOT EXISTS documents (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    source_channel          TEXT NOT NULL DEFAULT 'pdf_scan',
    parent_doc_id           INTEGER REFERENCES documents(id),
    file_path               TEXT NOT NULL UNIQUE,
    file_name               TEXT NOT NULL,
    file_size               INTEGER NOT NULL,
    mtime                   REAL NOT NULL,
    content_hash            TEXT NOT NULL,
    page_count              INTEGER,
    extraction_method       TEXT CHECK(extraction_method IN ('native', 'ocr', 'hybrid', 'transcript')),
    ocr_confidence          REAL,
    raw_text                TEXT,
    token_count             INTEGER DEFAULT 0,
    -- Extracted ordering / financial metadata
    doc_type                TEXT, -- 'invoice' | 'prescription' | 'insurance_refund' | 'order' | 'confirmation' | 'letter' | 'other'
    payment_status          TEXT DEFAULT 'unknown', -- 'unpaid' | 'already_paid' | 'refund' | 'not_applicable' | 'unknown'
    sender_name             TEXT,
    iban                    TEXT,
    reference_number        TEXT,
    doc_date                TEXT, -- ISO YYYY-MM-DD
    total_amount            REAL,
    currency                TEXT DEFAULT 'EUR',
    -- Context suggestion & review workflow
    suggested_context_id    INTEGER REFERENCES contexts(id),
    suggestion_confidence   REAL,
    suggestion_source       TEXT,
    suggestion_reason       TEXT,
    assigned_context_id     INTEGER REFERENCES contexts(id),
    review_status           TEXT NOT NULL DEFAULT 'pending'
                            CHECK(review_status IN ('pending', 'auto_accepted', 'verified', 'ignored')),
    reviewed_at             TEXT,
    created_at              TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at              TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_documents_hash ON documents(content_hash);
CREATE INDEX IF NOT EXISTS idx_documents_status ON documents(review_status);
CREATE INDEX IF NOT EXISTS idx_documents_context ON documents(assigned_context_id);
CREATE INDEX IF NOT EXISTS idx_documents_doc_type ON documents(doc_type);

-- 3. Per-document token frequencies & structured entities
CREATE TABLE IF NOT EXISTS document_tokens (
    doc_id          INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    token           TEXT NOT NULL,
    tf              INTEGER NOT NULL,
    token_type      TEXT DEFAULT 'word', -- 'word' | 'iban' | 'vat_id' | 'amount' | 'date' | 'ref' | 'ogm'
    PRIMARY KEY (doc_id, token)
);

CREATE INDEX IF NOT EXISTS idx_doc_tokens_token ON document_tokens(token);

-- 4. Learned token statistics per context (Naive Bayes / log-odds weights)
CREATE TABLE IF NOT EXISTS context_token_stats (
    context_id      INTEGER NOT NULL REFERENCES contexts(id) ON DELETE CASCADE,
    token           TEXT NOT NULL,
    doc_freq        INTEGER NOT NULL DEFAULT 0,
    total_tf        INTEGER NOT NULL DEFAULT 0,
    weight          REAL NOT NULL DEFAULT 0.0,
    updated_at      TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (context_id, token)
);

-- 5. Human verification & correction feedback log
CREATE TABLE IF NOT EXISTS classification_feedback (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id                  INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    suggested_context_id    INTEGER REFERENCES contexts(id),
    final_context_id        INTEGER NOT NULL REFERENCES contexts(id),
    was_corrected           INTEGER NOT NULL,
    model_version           TEXT,
    created_at              TEXT DEFAULT CURRENT_TIMESTAMP
);

-- 6. Full-text search virtual table + sync triggers
CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
    file_name,
    sender_name,
    reference_number,
    raw_text,
    content='documents',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS trg_documents_ai AFTER INSERT ON documents BEGIN
    INSERT INTO documents_fts(rowid, file_name, sender_name, reference_number, raw_text)
    VALUES (new.id, new.file_name, new.sender_name, new.reference_number, new.raw_text);
END;

CREATE TRIGGER IF NOT EXISTS trg_documents_ad AFTER DELETE ON documents BEGIN
    INSERT INTO documents_fts(documents_fts, rowid, file_name, sender_name, reference_number, raw_text)
    VALUES ('delete', old.id, old.file_name, old.sender_name, old.reference_number, old.raw_text);
END;

CREATE TRIGGER IF NOT EXISTS trg_documents_au AFTER UPDATE ON documents BEGIN
    INSERT INTO documents_fts(documents_fts, rowid, file_name, sender_name, reference_number, raw_text)
    VALUES ('delete', old.id, old.file_name, old.sender_name, old.reference_number, old.raw_text);
    INSERT INTO documents_fts(rowid, file_name, sender_name, reference_number, raw_text)
    VALUES (new.id, new.file_name, new.sender_name, new.reference_number, new.raw_text);
END;

-- 7. Declarative workflow definitions
CREATE TABLE IF NOT EXISTS workflows (
    workflow_id     TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    description     TEXT,
    enabled         INTEGER NOT NULL DEFAULT 1,
    priority        INTEGER NOT NULL DEFAULT 100,
    definition_json TEXT NOT NULL,
    updated_at      TEXT DEFAULT CURRENT_TIMESTAMP
);

-- 8. Financial ledger statements (payables, prescriptions, refunds)
CREATE TABLE IF NOT EXISTS statements (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id              INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    context_id          INTEGER REFERENCES contexts(id),
    statement_date      TEXT NOT NULL,
    counterparty        TEXT,
    reference_number    TEXT,
    iban                TEXT,
    amount              REAL NOT NULL, -- < 0 for expense/invoice, > 0 for refund
    currency            TEXT NOT NULL DEFAULT 'EUR',
    booking_status      TEXT NOT NULL
                        CHECK(booking_status IN ('to_be_paid', 'already_paid', 'scheduled', 'booked', 'reconciled')),
    paid_date           TEXT,
    payment_account     TEXT,
    qr_code_path        TEXT,
    reimbursable        INTEGER NOT NULL DEFAULT 0,
    notes               TEXT,
    created_at          TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at          TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_statements_status ON statements(booking_status);
CREATE INDEX IF NOT EXISTS idx_statements_doc ON statements(doc_id);

-- 9. Many-to-many refund-to-invoice reconciliation links
CREATE TABLE IF NOT EXISTS statement_links (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    refund_statement_id     INTEGER NOT NULL REFERENCES statements(id) ON DELETE CASCADE,
    invoice_statement_id    INTEGER NOT NULL REFERENCES statements(id) ON DELETE CASCADE,
    allocated_amount        REAL,
    match_method            TEXT DEFAULT 'manual',
    created_at              TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(refund_statement_id, invoice_statement_id)
);

-- 10. Action execution audit log
CREATE TABLE IF NOT EXISTS doc_workflow_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id          TEXT NOT NULL,
    doc_id          INTEGER REFERENCES documents(id) ON DELETE SET NULL,
    workflow_id     TEXT REFERENCES workflows(workflow_id),
    step_index      INTEGER,
    action          TEXT NOT NULL,
    status          TEXT NOT NULL CHECK(status IN ('success', 'skipped', 'dry_run', 'error')),
    details_json    TEXT,
    duration_ms     INTEGER,
    created_at      TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_doc_wf_log_doc ON doc_workflow_log(doc_id);

-- 11. Submission batches (mmdd#n, e.g. 1217#1)
CREATE TABLE IF NOT EXISTS batches (
    batch_id        TEXT PRIMARY KEY,
    status          TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open', 'finished')),
    notes           TEXT,
    created_at      TEXT DEFAULT CURRENT_TIMESTAMP,
    finished_at     TEXT
);

CREATE INDEX IF NOT EXISTS idx_batches_status ON batches(status);

-- 12. Batch items (0:n per verified medical invoice; same batch_id across retries via attempt_seq)
CREATE TABLE IF NOT EXISTS batch_items (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id            TEXT NOT NULL REFERENCES batches(batch_id) ON DELETE CASCADE,
    doc_id              INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    attempt_seq         INTEGER NOT NULL DEFAULT 1,
    recipient_person    TEXT,
    split_rule          TEXT NOT NULL DEFAULT '100_0' CHECK(split_rule IN ('30_70', '100_0', '0_0')),
    expected_ins_amount REAL NOT NULL DEFAULT 0.0,
    expected_lbv_amount REAL NOT NULL DEFAULT 0.0,
    item_status         TEXT NOT NULL DEFAULT 'open'
                        CHECK(item_status IN ('open', 'submitted', 'finished', 'ignored', 'resubmitted')),
    notes               TEXT,
    created_at          TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at          TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(batch_id, doc_id, attempt_seq)
);

CREATE INDEX IF NOT EXISTS idx_batch_items_batch ON batch_items(batch_id);
CREATE INDEX IF NOT EXISTS idx_batch_items_doc ON batch_items(doc_id);
CREATE INDEX IF NOT EXISTS idx_batch_items_status ON batch_items(item_status);

-- 13. Processes assigned to a batch (0:n — Insurance and/or LBV, plus round for retries)
CREATE TABLE IF NOT EXISTS batch_processes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id        TEXT NOT NULL REFERENCES batches(batch_id) ON DELETE CASCADE,
    process_type    TEXT NOT NULL CHECK(process_type IN ('insurance', 'lbv')),
    process_round   INTEGER NOT NULL DEFAULT 1,
    status          TEXT NOT NULL DEFAULT 'pending_send'
                    CHECK(status IN ('pending_send', 'prepare', 'prepare_info', 'send_out', 'submitted', 'notification_received', 'closed')),
    prepared_at     TEXT,
    submitted_at    TEXT,
    target_folder   TEXT,
    notes           TEXT,
    created_at      TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at      TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(batch_id, process_type, process_round)
);

CREATE INDEX IF NOT EXISTS idx_batch_processes_batch ON batch_processes(batch_id);

-- 14. Per-invoice reimbursement matching (1 whole invoice = 1 line item on notification PDF)
CREATE TABLE IF NOT EXISTS reimbursements (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_item_id       INTEGER NOT NULL REFERENCES batch_items(id) ON DELETE CASCADE,
    doc_id              INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    source              TEXT NOT NULL CHECK(source IN ('insurance', 'lbv')),
    notification_doc_id INTEGER REFERENCES documents(id) ON DELETE SET NULL,
    expected_amount     REAL NOT NULL DEFAULT 0.0,
    reimbursed_amount   REAL NOT NULL DEFAULT 0.0,
    received_date       TEXT,
    verification_status TEXT NOT NULL DEFAULT 'pending'
                        CHECK(verification_status IN ('pending', 'verified_ok', 'exception', 'ignored')),
    notes               TEXT,
    created_at          TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at          TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_reimb_item ON reimbursements(batch_item_id);
CREATE INDEX IF NOT EXISTS idx_reimb_doc ON reimbursements(doc_id);
CREATE INDEX IF NOT EXISTS idx_reimb_notif ON reimbursements(notification_doc_id);

-- 15. Financial ledger notes (JSON file + DB reference)
CREATE TABLE IF NOT EXISTS ledger_notes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    statement_id    INTEGER REFERENCES statements(id) ON DELETE SET NULL,
    doc_id          INTEGER REFERENCES documents(id) ON DELETE SET NULL,
    topic           TEXT NOT NULL,
    note_type       TEXT NOT NULL DEFAULT 'todo',
    status          TEXT NOT NULL DEFAULT 'new'
                    CHECK(status IN ('new', 'in work', 'done', 'deleted')),
    body            TEXT NOT NULL DEFAULT '',
    due_date        TEXT,
    mail_address    TEXT NOT NULL DEFAULT 'dieter.tholen@web.de',
    mail_sent_at    TEXT,
    json_path       TEXT NOT NULL DEFAULT '',
    created_at      TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at      TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_ledger_notes_status ON ledger_notes(status);
CREATE INDEX IF NOT EXISTS idx_ledger_notes_stmt ON ledger_notes(statement_id);
CREATE INDEX IF NOT EXISTS idx_ledger_notes_due ON ledger_notes(due_date);
"""

INITIAL_CONTEXTS = [
    ("Medical_Health", "Doctor invoices, pharmacy prescriptions, lab bills, health insurance refunds (Krankenkasse/Mutualité)", "apotheke,rezept,arzt,krankenkasse,erstattung,mutualite,ordonnance,honorar"),
    ("Aviation_FCM", "Fliegerclub Merzbrück invoices, aircraft charter, medical certificate, aviation gear", "merzbrück,fcm,flugplatz,piper,cessna,charter,landegeld,aviation"),
    ("Banking_Taxes", "Bank statements, Belgian/German tax notices, pension documents, insurance policies", "steuer,finanzamt,kbc,sparkasse,rente,pension,versicherung,axa,iban"),
    ("Hardware_IT", "Computer hardware, NAS, cameras, GoPro, DJI, webhosting, software licenses", "synology,ugreen,gopro,dji,web.de,hosting,ssd,linux,elektronik"),
    ("Household_DIY", "Home maintenance, utilities, heating, bicycle parts, general purchases", "baumarkt,heizung,strom,wasser,fahrrad,rechnung,lieferschein,bestellung"),
    ("General_Correspondence", "General letters, notices, and miscellaneous documents", "mitteilung,bescheid,vertrag,bestätigung")
]

INITIAL_WORKFLOWS = [
    {
        "workflow_id": "wf_invoice_unpaid",
        "name": "Unpaid Invoice -> Statement + EPC Banking QR",
        "description": "Archives unpaid invoice, creates negative to_be_paid statement, and generates SEPA EPC QR code for KBC/Sparkasse.",
        "priority": 10,
        "trigger": {"doc_type": "invoice", "payment_status": "unpaid", "context_in": ["*"]},
        "execution_mode": "on_verify",
        "steps": [
            {"step": 1, "action": "move_or_copy_file", "params": {"mode": "copy", "target_dir": "/home/dtholen/archive/{year}/{context}/invoices", "filename_template": "{doc_date}_{sender}_{ref}.pdf"}},
            {"step": 2, "action": "create_statement", "params": {"direction": "debit", "sign": -1, "booking_status": "to_be_paid"}},
            {"step": 3, "action": "generate_epc_qr", "params": {"output_dir": "/mnt/VideoCut/projects/media/work/PDF_Workflow/qr_codes"}}
        ]
    },
    {
        "workflow_id": "wf_invoice_already_paid",
        "name": "Already Paid Invoice -> Archive + Booked Statement",
        "description": "Archives already-paid invoice and creates negative already_paid statement without generating a banking QR code.",
        "priority": 15,
        "trigger": {"doc_type": "invoice", "payment_status": "already_paid", "context_in": ["*"]},
        "execution_mode": "on_verify",
        "steps": [
            {"step": 1, "action": "move_or_copy_file", "params": {"mode": "copy", "target_dir": "/home/dtholen/archive/{year}/{context}/invoices", "filename_template": "{doc_date}_{sender}_{ref}.pdf"}},
            {"step": 2, "action": "create_statement", "params": {"direction": "debit", "sign": -1, "booking_status": "already_paid"}}
        ]
    },
    {
        "workflow_id": "wf_medical_prescription",
        "name": "Medical Prescription (Already Paid)",
        "description": "Archives prescription and creates negative already_paid reimbursable statement.",
        "priority": 20,
        "trigger": {"doc_type": "prescription", "context_in": ["Medical_Health"]},
        "execution_mode": "on_verify",
        "steps": [
            {"step": 1, "action": "move_or_copy_file", "params": {"mode": "copy", "target_dir": "/home/dtholen/archive/{year}/Medical_Health/prescriptions", "filename_template": "{doc_date}_prescription_{sender}_{ref}.pdf"}},
            {"step": 2, "action": "create_statement", "params": {"direction": "debit", "sign": -1, "booking_status": "already_paid", "reimbursable": 1}}
        ]
    },
    {
        "workflow_id": "wf_health_refund",
        "name": "Health Insurance Refund + Invoice Linking",
        "description": "Archives refund notice, creates positive booked statement, and links matching medical invoices.",
        "priority": 30,
        "trigger": {"doc_type": "insurance_refund", "context_in": ["Medical_Health"]},
        "execution_mode": "on_verify",
        "steps": [
            {"step": 1, "action": "move_or_copy_file", "params": {"mode": "copy", "target_dir": "/home/dtholen/archive/{year}/Medical_Health/refunds", "filename_template": "{doc_date}_refund_{sender}_{ref}.pdf"}},
            {"step": 2, "action": "create_statement", "params": {"direction": "credit", "sign": 1, "booking_status": "booked"}},
            {"step": 3, "action": "link_refund_candidate", "params": {"match_context": "Medical_Health", "lookback_days": 180}}
        ]
    },
    {
        "workflow_id": "wf_beihilfe_info",
        "name": "Beihilfe Information Letter (Archive Only)",
        "description": "Archives explanatory Beihilfe letter under Medical_Health/refunds without creating a ledger statement.",
        "priority": 35,
        "trigger": {"doc_type": "Beihilfe_Information", "context_in": ["Medical_Health"]},
        "execution_mode": "on_verify",
        "steps": [
            {"step": 1, "action": "move_or_copy_file", "params": {"mode": "copy", "target_dir": "/home/dtholen/archive/{year}/Medical_Health/refunds", "filename_template": "{doc_date}_info_{sender}_{ref}.pdf"}}
        ]
    }
]


def ensure_directories(dry_run: bool = False) -> None:
    dirs = [
        BASE_DIR / "workflows",
        BASE_DIR / "qr_codes",
        BASE_DIR / "logs",
        BASE_DIR / "test_data",
        BASE_DIR / "notes",
    ]
    for d in dirs:
        if dry_run:
            print(f"[DRY-RUN] Would ensure directory: {d}")
        else:
            d.mkdir(parents=True, exist_ok=True)


def backup_database(db_path: Path, dry_run: bool = False) -> Path | None:
    if not db_path.exists():
        raise FileNotFoundError(f"Database not found: {db_path}")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    bak_path = db_path.with_name(f"{db_path.name}.bak_{stamp}")
    if dry_run:
        print(f"[DRY-RUN] Would backup {db_path} -> {bak_path}")
        return None
    shutil.copy2(db_path, bak_path)
    print(f"[OK] Backup created: {bak_path} ({bak_path.stat().st_size:,} bytes)")
    return bak_path


def ensure_document_columns(conn: sqlite3.Connection) -> None:
    """Idempotently add receiver/split columns to documents for pre-filled batching defaults."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(documents)").fetchall()}
    additions = [
        ("recipient_person", "TEXT"),
        ("split_rule", "TEXT"),
        ("on_behalf_of", "TEXT"),
        ("pharmacy_ik", "TEXT"),
        ("rx_items", "TEXT"),
    ]
    for col_name, col_type in additions:
        if col_name not in cols:
            conn.execute(f"ALTER TABLE documents ADD COLUMN {col_name} {col_type}")


def ensure_batch_processes_schema(conn: sqlite3.Connection) -> None:
    """Idempotently upgrade batch_processes CHECK constraint & columns for prepare/send_out."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='batch_processes'"
    ).fetchone()
    if not row:
        return
    ddl = row[0] or ""
    if "'prepare_info'" in ddl and "'prepare'" in ddl and "'send_out'" in ddl and "target_folder" in ddl:
        return

    existing_rows = conn.execute(
        "SELECT id, batch_id, process_type, process_round, status, prepared_at, submitted_at, target_folder, notes, created_at, updated_at FROM batch_processes"
    ).fetchall()
    conn.execute("DROP TABLE batch_processes")
    conn.execute(
        """
        CREATE TABLE batch_processes (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id        TEXT NOT NULL REFERENCES batches(batch_id) ON DELETE CASCADE,
            process_type    TEXT NOT NULL CHECK(process_type IN ('insurance', 'lbv')),
            process_round   INTEGER NOT NULL DEFAULT 1,
            status          TEXT NOT NULL DEFAULT 'pending_send'
                            CHECK(status IN ('pending_send', 'prepare', 'prepare_info', 'send_out', 'submitted', 'notification_received', 'closed')),
            prepared_at     TEXT,
            submitted_at    TEXT,
            target_folder   TEXT,
            notes           TEXT,
            created_at      TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at      TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(batch_id, process_type, process_round)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_batch_processes_batch ON batch_processes(batch_id)")
    for r in existing_rows:
        conn.execute(
            """
            INSERT INTO batch_processes (
                id, batch_id, process_type, process_round, status, prepared_at, submitted_at, target_folder, notes, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            r,
        )


def ensure_ledger_notes_columns(conn: sqlite3.Connection) -> None:
    """Idempotently add newer ledger_notes columns."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(ledger_notes)").fetchall()}
    if cols and "mail_sent_at" not in cols:
        conn.execute("ALTER TABLE ledger_notes ADD COLUMN mail_sent_at TEXT")


def run_migration(db_path: Path, dry_run: bool = False, skip_backup: bool = False) -> None:
    ensure_directories(dry_run=dry_run)
    if not skip_backup:
        backup_database(db_path, dry_run=dry_run)

    if dry_run:
        print("[DRY-RUN] Would execute schema DDL for 14 tables/virtual tables, ensure document columns, and seed contexts/workflows.")
        return

    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        ensure_document_columns(conn)
        ensure_batch_processes_schema(conn)
        ensure_ledger_notes_columns(conn)

        for name, desc, seeds in INITIAL_CONTEXTS:
            conn.execute(
                """
                INSERT OR IGNORE INTO contexts (name, description, keywords_seed)
                VALUES (?, ?, ?)
                """,
                (name, desc, seeds),
            )

        for wf in INITIAL_WORKFLOWS:
            wf_json = json.dumps(wf, indent=2, ensure_ascii=False)
            conn.execute(
                """
                INSERT OR IGNORE INTO workflows (workflow_id, name, description, priority, definition_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (wf["workflow_id"], wf["name"], wf["description"], wf["priority"], wf_json),
            )
            wf_file = BASE_DIR / "workflows" / f"{wf['workflow_id']}.json"
            if not wf_file.exists():
                wf_file.write_text(wf_json + "\n", encoding="utf-8")

        conn.commit()

        # Verify table creation & existing media table integrity
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall()
        ]
        media_count = conn.execute("SELECT COUNT(*) FROM media").fetchone()[0]
        ctx_count = conn.execute("SELECT COUNT(*) FROM contexts").fetchone()[0]
        wf_count = conn.execute("SELECT COUNT(*) FROM workflows").fetchone()[0]

        print(f"[OK] Migration complete on {db_path}")
        print(f"     Existing 'media' rows intact: {media_count:,}")
        print(f"     Seeded contexts: {ctx_count} | Seeded workflows: {wf_count}")
        print(f"     Tables present: {', '.join(tables)}")
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate all_media.db for Antigravity Project #2")
    parser.add_argument("--db", default=DEFAULT_DB, help=f"Path to SQLite DB (default: {DEFAULT_DB})")
    parser.add_argument("--dry-run", action="store_true", help="Preview actions without modifying disk or DB")
    parser.add_argument("--skip-backup", action="store_true", help="Skip creating an additional backup before migrating")
    args = parser.parse_args()
    run_migration(Path(args.db), dry_run=args.dry_run, skip_backup=args.skip_backup)


if __name__ == "__main__":
    main()
