#!/usr/bin/env python3
"""
Step 4 & 5: Document Verification, Naive-Bayes Learning Cycle, and Workflow Engine
for Antigravity Project #2.

Handles:
- Saving human-verified context/metadata edits and logging classification_feedback
- Retraining context_token_stats (smoothed log-odds weights) from verified docs
- Executing declarative `on_verify` workflows (archive copy, statement ledger, SEPA EPC QR, refund linking)
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from collections import defaultdict
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import batch_workflow  # noqa: E402

DEFAULT_DB = "/home/dtholen/db/all_media.db"
BASE_DIR = Path("/mnt/VideoCut/projects/media/work/PDF_Workflow")
QR_DIR = BASE_DIR / "qr_codes"
QRENCODE_BIN = shutil.which("qrencode")


def sanitize_filename_part(val: str | None, fallback: str = "unknown") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9äöüÄÖÜß._-]+", "_", (val or "").strip())
    cleaned = cleaned.strip("._-")
    return cleaned[:48] if cleaned else fallback


def retrain_context_model(conn: sqlite3.Connection, dry_run: bool = False) -> dict:
    """Recompute context doc_count and smoothed log-odds token weights from verified documents."""
    contexts = conn.execute("SELECT id, name FROM contexts WHERE active = 1").fetchall()
    verified_docs = conn.execute(
        """
        SELECT id, assigned_context_id
        FROM documents
        WHERE review_status = 'verified' AND assigned_context_id IS NOT NULL
        """
    ).fetchall()

    ctx_doc_counts: dict[int, int] = defaultdict(int)
    doc_to_ctx: dict[int, int] = {}
    for row in verified_docs:
        doc_id = int(row[0])
        ctx_id = int(row[1])
        doc_to_ctx[doc_id] = ctx_id
        ctx_doc_counts[ctx_id] += 1

    if not doc_to_ctx:
        return {"verified_docs": 0, "tokens_updated": 0, "dry_run": dry_run}

    token_rows = conn.execute(
        f"""
        SELECT dt.doc_id, dt.token, dt.tf
        FROM document_tokens dt
        WHERE dt.doc_id IN ({",".join("?" for _ in doc_to_ctx)})
        """,
        list(doc_to_ctx.keys()),
    ).fetchall()

    ctx_token_df: dict[tuple[int, str], int] = defaultdict(int)
    ctx_token_tf: dict[tuple[int, str], int] = defaultdict(int)
    ctx_total_tf: dict[int, int] = defaultdict(int)
    vocab: set[str] = set()

    for doc_id, token, tf in token_rows:
        ctx_id = doc_to_ctx[int(doc_id)]
        tf_val = int(tf)
        ctx_token_df[(ctx_id, token)] += 1
        ctx_token_tf[(ctx_id, token)] += tf_val
        ctx_total_tf[ctx_id] += tf_val
        vocab.add(token)

    total_all_tf = sum(ctx_total_tf.values())
    vocab_size = max(1, len(vocab))

    # Global per-token totals across all verified contexts
    global_token_tf: dict[str, int] = defaultdict(int)
    for (_cid, tok), tf_val in ctx_token_tf.items():
        global_token_tf[tok] += tf_val

    stats_rows: list[tuple[int, str, int, int, float]] = []
    alpha = 1.0
    for ctx_id, _name in contexts:
        c_tf = ctx_total_tf.get(ctx_id, 0)
        other_tf = max(0, total_all_tf - c_tf)
        if c_tf == 0:
            continue
        for tok in vocab:
            tf_c = ctx_token_tf.get((ctx_id, tok), 0)
            df_c = ctx_token_df.get((ctx_id, tok), 0)
            if tf_c == 0:
                continue
            tf_other = max(0, global_token_tf[tok] - tf_c)
            p_c = (tf_c + alpha) / (c_tf + alpha * vocab_size)
            p_other = (tf_other + alpha) / (other_tf + alpha * vocab_size)
            weight = round(math.log(p_c / p_other), 4)
            stats_rows.append((ctx_id, tok, df_c, tf_c, weight))

    if not dry_run:
        conn.execute("DELETE FROM context_token_stats")
        conn.executemany(
            """
            INSERT INTO context_token_stats (context_id, token, doc_freq, total_tf, weight, updated_at)
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """,
            stats_rows,
        )
        for ctx_id, _name in contexts:
            conn.execute(
                "UPDATE contexts SET doc_count = ? WHERE id = ?",
                (ctx_doc_counts.get(ctx_id, 0), ctx_id),
            )
        conn.commit()

    return {
        "verified_docs": len(doc_to_ctx),
        "vocab_size": vocab_size,
        "tokens_updated": len(stats_rows),
        "dry_run": dry_run,
    }


def generate_epc_qr_png(
    output_path: Path,
    recipient_name: str,
    iban: str,
    amount_eur: float,
    reference: str,
) -> Path:
    """Generate a SEPA EPC069-12 Banking QR PNG using qrencode."""
    if not QRENCODE_BIN:
        raise RuntimeError("qrencode binary not found on PATH")
    clean_iban = re.sub(r"\s+", "", (iban or "").upper())
    if not clean_iban:
        raise ValueError("Cannot generate SEPA EPC QR code without recipient IBAN")
    amt = abs(float(amount_eur))
    if amt <= 0:
        raise ValueError("Cannot generate SEPA EPC QR code without positive amount")

    name_line = (recipient_name or "Recipient").strip()[:70]
    ref_line = (reference or "").strip()[:140]
    # Standard EPC069-12 QR payload
    epc_payload = "\n".join(
        [
            "BCD",
            "002",
            "1",
            "SCT",
            "",  # BIC optional in SEPA
            name_line,
            clean_iban,
            f"EUR{amt:.2f}",
            "",
            ref_line,
            "",
        ]
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [QRENCODE_BIN, "-s", "6", "-m", "2", "-o", str(output_path)],
        input=epc_payload.encode("utf-8"),
        check=True,
        capture_output=True,
        timeout=15,
    )
    return output_path


def _workflow_matches(wf_def: dict, doc: dict, context_name: str) -> bool:
    trig = wf_def.get("trigger") or {}
    if trig.get("doc_type") and doc.get("doc_type") != trig["doc_type"]:
        return False
    if trig.get("payment_status") and doc.get("payment_status") != trig["payment_status"]:
        return False
    allowed_ctx = trig.get("context_in") or ["*"]
    if "*" not in allowed_ctx and context_name not in allowed_ctx:
        return False
    return True


def execute_workflows_for_doc(
    conn: sqlite3.Connection,
    doc_id: int,
    run_id: str,
    dry_run: bool = False,
    doc_override: dict | None = None,
    move_to_archive: bool = False,
) -> list[dict]:
    """Run matching `on_verify` workflows for a verified document."""
    doc_row = conn.execute(
        """
        SELECT d.*, c.name AS assigned_context_name
        FROM documents d
        LEFT JOIN contexts c ON c.id = d.assigned_context_id
        WHERE d.id = ?
        """,
        (doc_id,),
    ).fetchone()
    if not doc_row:
        raise ValueError(f"Document {doc_id} not found")
    doc = dict(doc_row)
    if doc_override:
        doc.update(doc_override)
    if doc.get("assigned_context_id") and not doc_override:
        pass
    elif doc.get("assigned_context_id"):
        crow = conn.execute("SELECT name FROM contexts WHERE id = ?", (doc["assigned_context_id"],)).fetchone()
        if crow:
            doc["assigned_context_name"] = crow[0]
    context_name = doc.get("assigned_context_name") or "General_Correspondence"

    wf_rows = conn.execute(
        "SELECT workflow_id, definition_json FROM workflows WHERE enabled = 1 ORDER BY priority ASC"
    ).fetchall()

    results: list[dict] = []
    created_statement_id: int | None = None
    existing_stmt = conn.execute("SELECT id FROM statements WHERE doc_id = ? ORDER BY id DESC LIMIT 1", (doc_id,)).fetchone()
    if existing_stmt:
        created_statement_id = int(existing_stmt[0])

    for wf_row in wf_rows:
        wf_id = wf_row[0]
        wf_def = json.loads(wf_row[1])
        if wf_def.get("execution_mode", "on_verify") != "on_verify":
            continue
        if not _workflow_matches(wf_def, doc, context_name):
            continue

        for step in wf_def.get("steps", []):
            t0 = time.perf_counter()
            step_idx = int(step.get("step", 0))
            action = step.get("action", "")
            params = step.get("params") or {}
            status = "dry_run" if dry_run else "success"
            details: dict = {"action": action}

            try:
                if action == "move_or_copy_file":
                    doc_date = doc.get("doc_date") or datetime.now().strftime("%Y-%m-%d")
                    year = doc_date[:4] if re.match(r"^\d{4}", doc_date) else str(datetime.now().year)
                    sender_slug = sanitize_filename_part(doc.get("sender_name"), "unknown")
                    ref_slug = sanitize_filename_part(doc.get("reference_number"), f"doc{doc_id}")
                    target_dir = Path(
                        params.get("target_dir", "/home/dtholen/archive/{year}/{context}")
                        .replace("{year}", year)
                        .replace("{context}", context_name)
                    )
                    tpl = params.get("filename_template", "{doc_date}_{sender}_{ref}.pdf")
                    target_name = (
                        tpl.replace("{doc_date}", doc_date)
                        .replace("{sender}", sender_slug)
                        .replace("{ref}", ref_slug)
                    )
                    src_path = Path(doc["file_path"])
                    dst_path = target_dir / target_name
                    effective_mode = "move" if move_to_archive else params.get("mode", "copy")
                    details["mode"] = effective_mode
                    details["source"] = str(src_path)
                    if not dry_run:
                        target_dir.mkdir(parents=True, exist_ok=True)
                        if not src_path.exists():
                            raise FileNotFoundError(f"Source file missing: {src_path}")
                        if src_path.resolve() != dst_path.resolve():
                            # Avoid overwriting an existing archive file or colliding with another doc's file_path
                            stem, suffix = dst_path.stem, dst_path.suffix
                            candidate = dst_path
                            counter = 1
                            while candidate.exists() or conn.execute(
                                "SELECT 1 FROM documents WHERE file_path = ? AND id != ?",
                                (str(candidate), doc_id),
                            ).fetchone():
                                suffix_tag = f"_doc{doc_id}" if counter == 1 else f"_doc{doc_id}_{counter}"
                                candidate = target_dir / f"{stem}{suffix_tag}{suffix}"
                                counter += 1
                            dst_path = candidate
                            if effective_mode == "move":
                                conn.execute(
                                    "UPDATE documents SET file_path = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                    (str(dst_path), doc_id),
                                )
                                shutil.move(str(src_path), str(dst_path))
                                doc["file_path"] = str(dst_path)
                            else:
                                shutil.copy2(str(src_path), str(dst_path))
                        details["destination"] = str(dst_path)
                        details["archived"] = True
                    else:
                        details["destination"] = str(dst_path)

                elif action == "create_statement":
                    raw_amt = doc.get("total_amount")
                    if raw_amt is None or float(raw_amt) == 0.0:
                        status = "skipped"
                        details["reason"] = "No non-zero total_amount on document"
                    else:
                        sign = int(params.get("sign", -1))
                        signed_amt = round(sign * abs(float(raw_amt)), 2)
                        booking_status = params.get("booking_status", "to_be_paid")
                        reimbursable = int(params.get("reimbursable", 0))
                        stmt_date = doc.get("doc_date") or datetime.now().strftime("%Y-%m-%d")
                        details.update(
                            {
                                "amount": signed_amt,
                                "booking_status": booking_status,
                                "statement_date": stmt_date,
                            }
                        )
                        if not dry_run:
                            if created_statement_id is not None:
                                conn.execute(
                                    """
                                    UPDATE statements
                                    SET context_id = ?, statement_date = ?, counterparty = ?,
                                        reference_number = ?, iban = ?, amount = ?,
                                        booking_status = ?, reimbursable = ?, updated_at = CURRENT_TIMESTAMP
                                    WHERE id = ?
                                    """,
                                    (
                                        doc.get("assigned_context_id"),
                                        stmt_date,
                                        doc.get("sender_name"),
                                        doc.get("reference_number"),
                                        doc.get("iban"),
                                        signed_amt,
                                        booking_status,
                                        reimbursable,
                                        created_statement_id,
                                    ),
                                )
                            else:
                                cur = conn.execute(
                                    """
                                    INSERT INTO statements (
                                        doc_id, context_id, statement_date, counterparty,
                                        reference_number, iban, amount, currency,
                                        booking_status, reimbursable
                                    )
                                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                    """,
                                    (
                                        doc_id,
                                        doc.get("assigned_context_id"),
                                        stmt_date,
                                        doc.get("sender_name"),
                                        doc.get("reference_number"),
                                        doc.get("iban"),
                                        signed_amt,
                                        doc.get("currency") or "EUR",
                                        booking_status,
                                        reimbursable,
                                    ),
                                )
                                created_statement_id = int(cur.lastrowid)
                            details["statement_id"] = created_statement_id

                elif action == "generate_epc_qr":
                    iban = doc.get("iban") or ""
                    amt = doc.get("total_amount")
                    if not iban or not amt or float(amt) <= 0:
                        status = "skipped"
                        details["reason"] = "Missing IBAN or positive amount for EPC QR"
                    else:
                        out_dir = Path(params.get("output_dir", str(QR_DIR)))
                        qr_name = f"epc_doc{doc_id}" + (f"_stmt{created_statement_id}" if created_statement_id else "") + ".png"
                        qr_path = out_dir / qr_name
                        details["qr_code_path"] = str(qr_path)
                        if not dry_run:
                            generate_epc_qr_png(
                                qr_path,
                                recipient_name=doc.get("sender_name") or "Recipient",
                                iban=iban,
                                amount_eur=float(amt),
                                reference=doc.get("reference_number") or doc.get("file_name") or "",
                            )
                            if created_statement_id is not None:
                                conn.execute(
                                    "UPDATE statements SET qr_code_path = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                    (str(qr_path), created_statement_id),
                                )

                elif action == "link_refund_candidate":
                    debeka_res = batch_workflow.match_and_book_debeka_refund(
                        conn,
                        doc_id=doc_id,
                        refund_statement_id=created_statement_id,
                        dry_run=dry_run,
                    )
                    if debeka_res.get("is_debeka"):
                        details["debeka_match"] = debeka_res
                    else:
                        lbv_res = batch_workflow.match_and_book_lbv_refund(
                            conn,
                            doc_id=doc_id,
                            refund_statement_id=created_statement_id,
                            dry_run=dry_run,
                        )
                        if lbv_res.get("is_lbv"):
                            details["lbv_match"] = lbv_res
                        elif created_statement_id is None and not dry_run:
                            status = "skipped"
                            details["reason"] = "No credit statement created to link"
                        else:
                            lookback = int(params.get("lookback_days", 180))
                            refund_amt = abs(float(doc.get("total_amount") or 0))
                            candidates = conn.execute(
                                """
                                SELECT s.id, s.amount, s.counterparty, s.statement_date
                                FROM statements s
                                JOIN contexts c ON c.id = s.context_id
                                WHERE c.name = ? AND s.amount < 0 AND s.booking_status IN ('already_paid', 'booked', 'to_be_paid')
                                  AND ABS(ABS(s.amount) - ?) < 1.0
                                ORDER BY s.statement_date DESC
                                LIMIT 5
                                """,
                                (params.get("match_context", "Medical_Health"), refund_amt),
                            ).fetchall()
                            details["matched_candidates"] = [dict(r) for r in candidates]
                            details["lookback_days"] = lookback
                            if not dry_run and candidates and created_statement_id is not None:
                                for cand in candidates[:1]:
                                    conn.execute(
                                        """
                                        INSERT OR IGNORE INTO statement_links (
                                            refund_statement_id, invoice_statement_id, allocated_amount, match_method
                                        )
                                        VALUES (?, ?, ?, 'auto_exact_amount')
                                        """,
                                        (created_statement_id, cand[0], min(refund_amt, abs(float(cand[1])))),
                                    )

            except Exception as exc:
                status = "error"
                details["error"] = str(exc)

            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            if not dry_run:
                conn.execute(
                    """
                    INSERT INTO doc_workflow_log (run_id, doc_id, workflow_id, step_index, action, status, details_json, duration_ms)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (run_id, doc_id, wf_id, step_idx, action, status, json.dumps(details, ensure_ascii=False), elapsed_ms),
                )
            results.append({"workflow_id": wf_id, "step": step_idx, "action": action, "status": status, "details": details})

    if not dry_run:
        conn.commit()
    return results


def verify_document(
    conn: sqlite3.Connection,
    doc_id: int,
    assigned_context_id: int,
    updates: dict | None = None,
    review_status: str = "verified",
    execute_workflows: bool = True,
    move_to_archive: bool = False,
    dry_run: bool = False,
) -> dict:
    """Verify or ignore a document, log feedback, retrain token stats, and execute workflows."""
    conn.row_factory = sqlite3.Row
    doc_row = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if not doc_row:
        raise ValueError(f"Document {doc_id} not found")
    doc = dict(doc_row)
    updates = updates or {}
    run_id = str(uuid.uuid4())

    allowed_fields = (
        "doc_type", "payment_status", "sender_name", "doc_date",
        "reference_number", "total_amount", "iban", "recipient_person", "split_rule", "on_behalf_of",
        "pharmacy_ik", "rx_items",
    )
    new_vals = {k: updates.get(k, doc.get(k)) for k in allowed_fields}
    if new_vals["iban"]:
        new_vals["iban"] = re.sub(r"\s+", "", str(new_vals["iban"]).upper())
    if new_vals["total_amount"] not in (None, ""):
        new_vals["total_amount"] = float(new_vals["total_amount"])
    else:
        new_vals["total_amount"] = None

    was_corrected = 1 if (doc.get("suggested_context_id") and int(doc["suggested_context_id"]) != int(assigned_context_id)) else 0

    if not dry_run:
        conn.execute(
            """
            UPDATE documents
            SET assigned_context_id = ?,
                review_status = ?,
                doc_type = ?,
                payment_status = ?,
                sender_name = ?,
                doc_date = ?,
                reference_number = ?,
                total_amount = ?,
                iban = ?,
                recipient_person = ?,
                split_rule = ?,
                on_behalf_of = ?,
                pharmacy_ik = ?,
                rx_items = ?,
                reviewed_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                assigned_context_id if review_status != "ignored" else doc.get("assigned_context_id"),
                review_status,
                new_vals["doc_type"],
                new_vals["payment_status"],
                new_vals["sender_name"],
                new_vals["doc_date"],
                new_vals["reference_number"],
                new_vals["total_amount"],
                new_vals["iban"],
                new_vals["recipient_person"],
                new_vals["split_rule"],
                new_vals["on_behalf_of"],
                new_vals["pharmacy_ik"],
                new_vals["rx_items"],
                doc_id,
            ),
        )
        if review_status == "verified":
            conn.execute(
                """
                INSERT INTO classification_feedback (
                    doc_id, suggested_context_id, final_context_id, was_corrected, model_version
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    doc_id,
                    doc.get("suggested_context_id"),
                    assigned_context_id,
                    was_corrected,
                    doc.get("suggestion_source"),
                ),
            )
        conn.commit()

    train_stats = retrain_context_model(conn, dry_run=dry_run) if review_status == "verified" else {}
    dry_override = {**new_vals, "assigned_context_id": assigned_context_id} if dry_run else None
    wf_results = (
        execute_workflows_for_doc(
            conn,
            doc_id,
            run_id=run_id,
            dry_run=dry_run,
            doc_override=dry_override,
            move_to_archive=move_to_archive,
        )
        if (review_status == "verified" and execute_workflows)
        else []
    )
    batch_res = None
    batch_id_req = (updates.get("batch_id") or "").strip() if isinstance(updates, dict) else ""
    if not dry_run and review_status == "verified" and batch_id_req:
        ctx_row = conn.execute("SELECT name FROM contexts WHERE id = ?", (assigned_context_id,)).fetchone()
        if ctx_row and ctx_row[0] == "Medical_Health" and new_vals["doc_type"] in ("invoice", "prescription"):
            batch_res = batch_workflow.add_doc_to_batch(
                conn,
                doc_id=doc_id,
                batch_id=batch_id_req,
                recipient_person=new_vals.get("recipient_person"),
                split_rule=new_vals.get("split_rule"),
            )
    return {
        "doc_id": doc_id,
        "review_status": review_status,
        "assigned_context_id": assigned_context_id,
        "was_corrected": bool(was_corrected),
        "retrain": train_stats,
        "workflows": wf_results,
        "batch_result": batch_res,
        "dry_run": dry_run,
    }


def process_all_pending_refunds(
    conn: sqlite3.Connection,
    move_to_archive: bool = True,
    dry_run: bool = False,
) -> dict:
    """Verify, archive, create refund credit statements, and book line matches for all pending insurance_refund docs."""
    conn.row_factory = sqlite3.Row
    ctx = conn.execute("SELECT id FROM contexts WHERE name = 'Medical_Health'").fetchone()
    if not ctx:
        raise ValueError("Medical_Health context not found")
    med_ctx_id = int(ctx["id"])

    rows = conn.execute(
        """
        SELECT id, file_name, doc_date, total_amount, assigned_context_id, suggested_context_id
        FROM documents
        WHERE review_status = 'pending' AND doc_type = 'insurance_refund'
        ORDER BY COALESCE(doc_date, '9999-99-99') ASC, id ASC
        """
    ).fetchall()

    processed: list[dict] = []
    total_payout = 0.0
    total_bi_matched = 0
    total_stmt_matched = 0
    total_exceptions = 0

    for r in rows:
        did = int(r["id"])
        ctx_id = int(r["assigned_context_id"] or r["suggested_context_id"] or med_ctx_id)
        res = verify_document(
            conn,
            doc_id=did,
            assigned_context_id=ctx_id,
            review_status="verified",
            execute_workflows=True,
            move_to_archive=move_to_archive,
            dry_run=dry_run,
        )
        deb_match = None
        for wf in res.get("workflows", []):
            if wf.get("action") == "link_refund_candidate":
                d = wf.get("details") or {}
                deb_match = d.get("debeka_match") or d.get("lbv_match")
        if deb_match:
            total_bi_matched += int(deb_match.get("matched_batch_items") or 0)
            total_stmt_matched += int(deb_match.get("matched_statements") or 0)
            total_exceptions += int(deb_match.get("exceptions") or 0)
        amt = float(r["total_amount"] or 0.0)
        total_payout += amt
        processed.append(
            {
                "doc_id": did,
                "file_name": r["file_name"],
                "doc_date": r["doc_date"],
                "total_amount": round(amt, 2),
                "debeka_match": deb_match,
            }
        )

    return {
        "processed_count": len(processed),
        "total_payout": round(total_payout, 2),
        "matched_batch_items": total_bi_matched,
        "matched_statements": total_stmt_matched,
        "exceptions": total_exceptions,
        "items": processed,
    }


def delete_document(
    conn: sqlite3.Connection,
    doc_id: int,
    delete_file: bool = False,
    dry_run: bool = False,
) -> dict:
    """Delete a document (and cascaded tokens/feedback/statements), QR PNGs, and optionally its PDF file."""
    conn.execute("PRAGMA foreign_keys = ON")
    conn.row_factory = sqlite3.Row
    doc_row = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if not doc_row:
        raise ValueError(f"Document {doc_id} not found")
    doc = dict(doc_row)

    stmt_rows = conn.execute(
        "SELECT id, qr_code_path FROM statements WHERE doc_id = ?", (doc_id,)
    ).fetchall()
    qr_paths = [Path(r["qr_code_path"]) for r in stmt_rows if r["qr_code_path"]]

    file_path = Path(doc["file_path"])
    other_refs = conn.execute(
        "SELECT COUNT(*) FROM documents WHERE file_path = ? AND id != ?",
        (doc["file_path"], doc_id),
    ).fetchone()[0]

    file_deleted = False
    qr_deleted = 0
    was_verified = doc.get("review_status") == "verified"

    if not dry_run:
        run_id = str(uuid.uuid4())
        conn.execute(
            """
            INSERT INTO doc_workflow_log (run_id, doc_id, workflow_id, step_index, action, status, details_json, duration_ms)
            VALUES (?, NULL, NULL, 0, 'delete_doc', 'success', ?, 0)
            """,
            (
                run_id,
                json.dumps(
                    {
                        "deleted_doc_id": doc_id,
                        "file_name": doc["file_name"],
                        "file_path": doc["file_path"],
                        "delete_file": delete_file,
                        "statements_removed": len(stmt_rows),
                    },
                    ensure_ascii=False,
                ),
            ),
        )
        conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
        conn.commit()

        for qp in qr_paths:
            if qp.exists():
                qp.unlink(missing_ok=True)
                qr_deleted += 1

        if delete_file and other_refs == 0 and file_path.exists():
            file_path.unlink()
            file_deleted = True

    train_stats = retrain_context_model(conn, dry_run=dry_run) if was_verified else {}
    return {
        "deleted_doc_id": doc_id,
        "file_name": doc["file_name"],
        "file_path": doc["file_path"],
        "statements_removed": len(stmt_rows),
        "qr_deleted": qr_deleted,
        "file_deleted": file_deleted,
        "other_path_refs": other_refs,
        "retrain": train_stats,
        "dry_run": dry_run,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify documents, retrain model, and run workflows.")
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--retrain", action="store_true", help="Retrain context_token_stats from verified docs")
    parser.add_argument("--verify-doc", type=int, default=None, help="Verify a document ID via CLI")
    parser.add_argument("--delete-doc", type=int, default=None, help="Delete a document ID from DB")
    parser.add_argument("--delete-file", action="store_true", help="Also delete PDF file on disk when using --delete-doc")
    parser.add_argument("--context-id", type=int, default=None, help="Assigned context ID for --verify-doc")
    parser.add_argument("--no-workflows", action="store_true", help="Skip workflow execution on verify")
    parser.add_argument("--move", action="store_true", help="Move original PDF to archive instead of copying")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    try:
        if args.delete_doc is not None:
            res = delete_document(conn, doc_id=args.delete_doc, delete_file=args.delete_file, dry_run=args.dry_run)
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif args.verify_doc is not None:
            row = conn.execute("SELECT suggested_context_id FROM documents WHERE id = ?", (args.verify_doc,)).fetchone()
            if not row:
                raise SystemExit(f"Document {args.verify_doc} not found")
            ctx_id = args.context_id or row["suggested_context_id"]
            if not ctx_id:
                raise SystemExit("Provide --context-id (no suggested_context_id on document)")
            res = verify_document(
                conn,
                doc_id=args.verify_doc,
                assigned_context_id=int(ctx_id),
                execute_workflows=not args.no_workflows,
                move_to_archive=args.move,
                dry_run=args.dry_run,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif args.retrain:
            res = retrain_context_model(conn, dry_run=args.dry_run)
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            parser.print_help()
    finally:
        conn.close()


if __name__ == "__main__":
    main()
