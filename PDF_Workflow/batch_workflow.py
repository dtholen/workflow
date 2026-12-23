#!/usr/bin/env python3
"""
Phase 2 Batching, Submission & Reimbursement Domain Logic for Antigravity Project #2.

Rules:
- Non-medical invoices are excluded from batching (0 batch_items).
- Receiver-based default reimbursement split:
    * Dieter (not civil servant) -> 100% Insurance ('100_0')
    * Andrea (civil servant)     -> 30% Insurance + 70% LBV ('30_70')
    * Excluded / supplements     -> 0% ('0_0')
- Batch IDs use yymmdd#n (e.g. 261220#1). Retries increment attempt_seq on the SAME batch_id.
- A batch transitions to 'finished' when no items remain in ('open', 'submitted').
"""

from __future__ import annotations

import html
import json
import re
import shutil
import sqlite3
import subprocess
import uuid
from datetime import datetime
from pathlib import Path

ARCHIVE_ROOT = Path("/home/dtholen/archive")
WORKFLOW_LOCAL_ROOT = ARCHIVE_ROOT  # Legacy alias; batches resolve to ARCHIVE_ROOT / {year} / "workflow"
DEFAULT_RCLONE_REMOTE = "gdrive"
PROCESS_SUBFOLDERS = {"insurance": "to_insurance", "lbv": "to_LBV"}
VALID_PROCESS_STATUSES = (
    "pending_send", "prepare", "prepare_info", "send_out", "submitted", "notification_received", "closed"
)

VALID_SPLIT_RULES = ("30_70", "100_0", "0_0")
SPLIT_LABELS = {
    "30_70": "30% Ins + 70% LBV",
    "100_0": "100% Insurance",
    "0_0": "0% (No Claim)",
}


def find_rclone_bin() -> str | None:
    """Locate rclone executable in PATH or user-local/conda directories."""
    for cand in (
        shutil.which("rclone"),
        str(Path.home() / ".local" / "bin" / "rclone"),
        "/home/dtholen/miniconda3/bin/rclone",
    ):
        if cand and Path(cand).exists():
            return cand
    return None


def check_rclone_status(remote_name: str = DEFAULT_RCLONE_REMOTE) -> dict:
    """Return rclone installation and configured remote status."""
    rclone_bin = find_rclone_bin()
    if not rclone_bin:
        return {"installed": False, "rclone_bin": None, "remote_configured": False, "remotes": []}
    try:
        res = subprocess.run([rclone_bin, "listremotes"], capture_output=True, text=True, timeout=5)
        remotes = [ln.strip().rstrip(":") for ln in res.stdout.splitlines() if ln.strip()]
        return {
            "installed": True,
            "rclone_bin": rclone_bin,
            "remote_configured": remote_name in remotes,
            "remotes": remotes,
            "target_remote": remote_name,
        }
    except Exception as exc:
        return {"installed": True, "rclone_bin": rclone_bin, "remote_configured": False, "remotes": [], "error": str(exc)}


def detect_recipient_and_split(
    file_name: str | None,
    raw_text: str | None,
    context_name: str | None = None,
) -> tuple[str | None, str | None]:
    """Detect receiver (Dieter vs Andrea) and default split rule ('100_0' vs '30_70')."""
    text_no_email = re.sub(r"\S+@\S+", " ", (raw_text or "").lower())
    fname = (file_name or "").lower()

    recipient: str | None = None
    if re.search(r"\b(?:andrea\s+tholen|tholen\s*,\s*andrea|frau\s+andrea)\b", text_no_email):
        recipient = "Andrea"
    elif re.search(r"\b(?:dieter\s+tholen|tholen\s*,\s*dieter|herrn?\s+dieter)\b", text_no_email):
        recipient = "Dieter"
    elif re.search(r"\btholen\b|\bhelm\w{2,4}\b|\bhergenrath\b|\bkelmis\b|\b4728\b", text_no_email) and re.search(r"\bandrea\b|\b29\.09\.60\b", text_no_email):
        recipient = "Andrea"
    elif re.search(r"\btholen\b|\bhelm\w{2,4}\b|\bhergenrath\b|\bkelmis\b|\b4728\b", text_no_email) and re.search(r"\bdieter\b|\b03\.01\.59\b", text_no_email):
        recipient = "Dieter"
    elif re.search(r"_a#\d", fname):
        recipient = "Andrea"
    elif re.search(r"_d#\d", fname):
        recipient = "Dieter"

    if context_name and context_name != "Medical_Health":
        return recipient, None

    if recipient == "Andrea":
        return "Andrea", "30_70"
    if recipient == "Dieter":
        return "Dieter", "100_0"
    return recipient, None


def compute_expected_split(total_amount: float | None, split_rule: str) -> tuple[float, float]:
    """Compute (expected_ins_amount, expected_lbv_amount) from invoice total and split rule."""
    amt = float(total_amount or 0.0)
    if amt <= 0 or split_rule == "0_0":
        return 0.0, 0.0
    if split_rule == "100_0":
        return round(amt, 2), 0.0
    if split_rule == "30_70":
        ins = round(amt * 0.30, 2)
        lbv = round(amt - ins, 2)
        return ins, lbv
    raise ValueError(f"Unsupported split_rule: {split_rule}")


def _log_batch_event(
    conn: sqlite3.Connection,
    doc_id: int | None,
    action: str,
    details: dict,
) -> None:
    conn.execute(
        """
        INSERT INTO doc_workflow_log (run_id, doc_id, workflow_id, step_index, action, status, details_json, duration_ms)
        VALUES (?, ?, NULL, 0, ?, 'success', ?, 0)
        """,
        (str(uuid.uuid4()), doc_id, action, json.dumps(details, ensure_ascii=False)),
    )


def _batch_year(batch_id: str, created_at: str | None = None) -> str:
    """Resolve 4-digit year for a batch_id (yymmdd#n, yyyymmdd#n, or created_at fallback)."""
    bid = (batch_id or "").strip()
    m2 = re.match(r"^(\d{2})\d{4}#\d+$", bid)
    if m2:
        return f"20{m2.group(1)}"
    m4 = re.match(r"^(20\d{2})\d{4}#\d+$", bid)
    if m4:
        return m4.group(1)
    if created_at and re.match(r"^\d{4}", str(created_at)):
        return str(created_at)[:4]
    return str(datetime.now().year)


def suggest_batch_id(conn: sqlite3.Connection, for_date: datetime | None = None) -> dict:
    """Return today's active open batch_id (if any) and the next sequential yymmdd#n id."""
    dt = for_date or datetime.now()
    prefix = dt.strftime("%y%m%d") + "#"
    rows = conn.execute(
        "SELECT batch_id, status FROM batches WHERE batch_id LIKE ? ORDER BY created_at DESC",
        (f"{prefix}%",),
    ).fetchall()

    max_n = 0
    latest_open: str | None = None
    for r in rows:
        bid = r["batch_id"] if isinstance(r, sqlite3.Row) else r[0]
        st = r["status"] if isinstance(r, sqlite3.Row) else r[1]
        m = re.match(r"^\d{6}#(\d+)$", bid)
        if m:
            max_n = max(max_n, int(m.group(1)))
        if st == "open" and latest_open is None:
            latest_open = bid

    next_id = f"{prefix}{max_n + 1}"
    return {
        "prefix": prefix,
        "latest_open": latest_open,
        "next_batch_id": next_id,
        "default_batch_id": latest_open or next_id,
    }


def ensure_batch(conn: sqlite3.Connection, batch_id: str, notes: str | None = None) -> str:
    """Create batch_id if missing; reopen if currently finished when new open items are added."""
    bid = batch_id.strip()
    if not bid:
        raise ValueError("batch_id cannot be empty")
    row = conn.execute("SELECT batch_id, status FROM batches WHERE batch_id = ?", (bid,)).fetchone()
    if not row:
        conn.execute(
            "INSERT INTO batches (batch_id, status, notes) VALUES (?, 'open', ?)",
            (bid, notes),
        )
    elif row[1] == "finished":
        conn.execute(
            "UPDATE batches SET status = 'open', finished_at = NULL WHERE batch_id = ?",
            (bid,),
        )
    return bid


def recompute_batch_status(conn: sqlite3.Connection, batch_id: str) -> str:
    """Set batch to 'finished' when items exist and none are open/submitted."""
    rows = conn.execute(
        "SELECT item_status FROM batch_items WHERE batch_id = ?",
        (batch_id,),
    ).fetchall()
    statuses = [r[0] for r in rows]
    has_active = any(s in ("open", "submitted") for s in statuses)
    new_status = "finished" if (statuses and not has_active) else "open"
    if new_status == "finished":
        conn.execute(
            "UPDATE batches SET status = 'finished', finished_at = COALESCE(finished_at, CURRENT_TIMESTAMP) WHERE batch_id = ?",
            (batch_id,),
        )
        conn.execute(
            "UPDATE batch_processes SET status = 'closed', updated_at = CURRENT_TIMESTAMP WHERE batch_id = ? AND status != 'closed'",
            (batch_id,),
        )
    else:
        conn.execute(
            "UPDATE batches SET status = 'open', finished_at = NULL WHERE batch_id = ?",
            (batch_id,),
        )
    return new_status


def add_doc_to_batch(
    conn: sqlite3.Connection,
    doc_id: int,
    batch_id: str,
    recipient_person: str | None = None,
    split_rule: str | None = None,
    notes: str | None = None,
) -> dict:
    """Add a verified medical invoice to batch_id with the next per-document attempt_seq."""
    conn.row_factory = sqlite3.Row
    doc = conn.execute(
        """
        SELECT d.*, c.name AS context_name
        FROM documents d
        LEFT JOIN contexts c ON c.id = COALESCE(d.assigned_context_id, d.suggested_context_id)
        WHERE d.id = ?
        """,
        (doc_id,),
    ).fetchone()
    if not doc:
        raise ValueError(f"Document {doc_id} not found")

    bid = ensure_batch(conn, batch_id)

    # Prevent duplicate active item for the same (batch_id, doc_id)
    active_dup = conn.execute(
        """
        SELECT id, attempt_seq, item_status
        FROM batch_items
        WHERE batch_id = ? AND doc_id = ? AND item_status IN ('open', 'submitted')
        ORDER BY attempt_seq DESC LIMIT 1
        """,
        (bid, doc_id),
    ).fetchone()
    if active_dup:
        return {
            "batch_item_id": active_dup["id"],
            "batch_id": bid,
            "doc_id": doc_id,
            "attempt_seq": active_dup["attempt_seq"],
            "already_present": True,
        }

    det_rec, det_split = detect_recipient_and_split(doc["file_name"], doc["raw_text"], doc["context_name"])
    rec = recipient_person or doc["recipient_person"] or det_rec or "Dieter"
    rule = split_rule or doc["split_rule"] or det_split or ("30_70" if rec == "Andrea" else "100_0")
    if rule not in VALID_SPLIT_RULES:
        raise ValueError(f"Invalid split_rule: {rule}")

    exp_ins, exp_lbv = compute_expected_split(doc["total_amount"], rule)
    max_seq = conn.execute(
        "SELECT COALESCE(MAX(attempt_seq), 0) FROM batch_items WHERE doc_id = ?",
        (doc_id,),
    ).fetchone()[0]
    next_seq = int(max_seq) + 1

    # Sync receiver/split defaults onto documents row
    conn.execute(
        "UPDATE documents SET recipient_person = ?, split_rule = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        (rec, rule, doc_id),
    )

    cur = conn.execute(
        """
        INSERT INTO batch_items (
            batch_id, doc_id, attempt_seq, recipient_person, split_rule,
            expected_ins_amount, expected_lbv_amount, item_status, notes
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?)
        """,
        (bid, doc_id, next_seq, rec, rule, exp_ins, exp_lbv, notes),
    )
    item_id = cur.lastrowid
    recompute_batch_status(conn, bid)
    _log_batch_event(
        conn,
        doc_id,
        "batch_add_item",
        {
            "batch_id": bid,
            "batch_item_id": item_id,
            "attempt_seq": next_seq,
            "recipient": rec,
            "split_rule": rule,
            "expected_ins": exp_ins,
            "expected_lbv": exp_lbv,
        },
    )
    conn.commit()
    return {
        "batch_item_id": item_id,
        "batch_id": bid,
        "doc_id": doc_id,
        "attempt_seq": next_seq,
        "recipient_person": rec,
        "split_rule": rule,
        "expected_ins_amount": exp_ins,
        "expected_lbv_amount": exp_lbv,
        "already_present": False,
    }


def assign_batch_processes(
    conn: sqlite3.Connection,
    batch_id: str,
    process_types: list[str],
    mark_submitted: bool = False,
) -> dict:
    """Assign 0:n processes ('insurance', 'lbv') to a batch, optionally marking them submitted."""
    conn.row_factory = sqlite3.Row
    bid = batch_id.strip()
    batch = conn.execute("SELECT * FROM batches WHERE batch_id = ?", (bid,)).fetchone()
    if not batch:
        raise ValueError(f"Batch {bid} not found")

    cleaned = []
    for pt in process_types:
        if pt not in ("insurance", "lbv"):
            raise ValueError(f"Invalid process_type: {pt}")
        if pt not in cleaned:
            cleaned.append(pt)

    # 0 processes -> mark open non-claim items finished/ignored and finish batch
    if not cleaned:
        conn.execute(
            """
            UPDATE batch_items
            SET item_status = 'ignored', updated_at = CURRENT_TIMESTAMP
            WHERE batch_id = ? AND item_status = 'open'
            """,
            (bid,),
        )
        batch_status = recompute_batch_status(conn, bid)
        _log_batch_event(conn, None, "batch_assign_processes", {"batch_id": bid, "processes": [], "batch_status": batch_status})
        conn.commit()
        return {"batch_id": bid, "processes": [], "batch_status": batch_status}

    created_or_updated = []
    for pt in cleaned:
        active = conn.execute(
            """
            SELECT * FROM batch_processes
            WHERE batch_id = ? AND process_type = ? AND status IN ('pending_send', 'prepare', 'prepare_info', 'send_out', 'submitted')
            ORDER BY process_round DESC LIMIT 1
            """,
            (bid, pt),
        ).fetchone()

        if active:
            proc_id = active["id"]
            if mark_submitted and active["status"] in ("pending_send", "prepare", "prepare_info"):
                conn.execute(
                    """
                    UPDATE batch_processes
                    SET status = 'send_out', submitted_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (proc_id,),
                )
            proc_round = active["process_round"]
        else:
            max_round = conn.execute(
                "SELECT COALESCE(MAX(process_round), 0) FROM batch_processes WHERE batch_id = ? AND process_type = ?",
                (bid, pt),
            ).fetchone()[0]
            proc_round = int(max_round) + 1
            init_status = "send_out" if mark_submitted else "pending_send"
            cur = conn.execute(
                """
                INSERT INTO batch_processes (batch_id, process_type, process_round, status, submitted_at)
                VALUES (?, ?, ?, ?, CASE WHEN ? = 'send_out' THEN CURRENT_TIMESTAMP ELSE NULL END)
                """,
                (bid, pt, proc_round, init_status, init_status),
            )
            proc_id = cur.lastrowid

        created_or_updated.append({"id": proc_id, "process_type": pt, "process_round": proc_round, "submitted": mark_submitted})

    if mark_submitted:
        conn.execute(
            """
            UPDATE batch_items
            SET item_status = 'submitted', updated_at = CURRENT_TIMESTAMP
            WHERE batch_id = ? AND item_status = 'open'
            """,
            (bid,),
        )

    batch_status = recompute_batch_status(conn, bid)
    _log_batch_event(
        conn,
        None,
        "batch_assign_processes",
        {"batch_id": bid, "processes": created_or_updated, "mark_submitted": mark_submitted},
    )
    conn.commit()
    return {"batch_id": bid, "processes": created_or_updated, "batch_status": batch_status}


def update_process_status(conn: sqlite3.Connection, process_id: int, new_status: str) -> dict:
    """Advance a batch_processes row status (pending_send | prepare | prepare_info | send_out | notification_received | closed)."""
    if new_status not in VALID_PROCESS_STATUSES:
        raise ValueError(f"Invalid process status: {new_status}")
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT batch_id, process_type, process_round, status FROM batch_processes WHERE id = ?", (process_id,)).fetchone()
    if not row:
        raise ValueError(f"Batch process {process_id} not found")
    bid = row["batch_id"]
    ptype = row["process_type"]

    conn.execute(
        """
        UPDATE batch_processes
        SET status = ?,
            prepared_at = CASE WHEN ? IN ('prepare', 'prepare_info') THEN COALESCE(prepared_at, CURRENT_TIMESTAMP) ELSE prepared_at END,
            submitted_at = CASE WHEN ? IN ('send_out', 'submitted') THEN COALESCE(submitted_at, CURRENT_TIMESTAMP) ELSE submitted_at END,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (new_status, new_status, new_status, process_id),
    )
    if new_status in ("send_out", "submitted"):
        amt_col = "expected_ins_amount" if ptype == "insurance" else "expected_lbv_amount"
        conn.execute(
            f"""
            UPDATE batch_items
            SET item_status = 'submitted', updated_at = CURRENT_TIMESTAMP
            WHERE batch_id = ? AND item_status = 'open' AND {amt_col} > 0
            """,
            (bid,),
        )
    _log_batch_event(
        conn,
        None,
        f"batch_process_{new_status}",
        {"batch_id": bid, "process_id": process_id, "process_type": ptype, "old_status": row["status"], "new_status": new_status},
    )
    conn.commit()
    return {"process_id": process_id, "batch_id": bid, "process_type": ptype, "status": new_status}


def _format_de_date(val: str | None) -> str:
    """Format YYYY-MM-DD as DD.MM.YYYY (keeping original if non-ISO)."""
    s = (val or "").strip()
    if not s:
        return "—"
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", s)
    if m:
        return f"{m.group(3)}.{m.group(2)}.{m.group(1)}"
    return s


def _parse_rx_items_rows(raw_rx: str | None) -> list[tuple[str, str, str]]:
    """Parse stored rx_items (JSON list or comma/PZN text) into (pzn, description, price) tuples."""
    s = (raw_rx or "").strip()
    if not s:
        return []

    rows: list[tuple[str, str, str]] = []
    parts: list[str] = []
    if s.startswith("["):
        parsed = None
        try:
            parsed = json.loads(s)
        except Exception:
            try:
                import ast
                parsed = ast.literal_eval(s)
            except Exception:
                parsed = None
        if isinstance(parsed, list):
            for entry in parsed:
                if isinstance(entry, dict):
                    pzn = str(entry.get("pzn") or entry.get("PZN") or "").strip()
                    name = str(entry.get("name") or entry.get("description") or entry.get("item") or "").strip()
                    price = str(entry.get("price") or entry.get("amount") or "").strip()
                    rows.append((pzn or "—", name or "—", price or ""))
                elif str(entry).strip():
                    parts.append(str(entry).strip())
            if rows and not parts:
                return rows

    if not parts:
        # Split text on PZN boundaries when multiple PZN entries are comma-separated
        if re.search(r"\bPZN[\s:\-]*\d{6,9}\b", s, flags=re.IGNORECASE):
            chunks = re.split(r"(?:,\s*|\n+|;\s*)(?=(?:PZN[\s:\-]*)?\d{7,8}\b)", s, flags=re.IGNORECASE)
            parts = [c.strip(" ,;") for c in chunks if c.strip(" ,;")]
        else:
            parts = [c.strip() for c in re.split(r"[\n;]+", s) if c.strip()]

    for part in parts:
        m_pzn = re.match(r"^(?:PZN[\s:\-]*)?(\d{6,9})\b(.*)$", part, flags=re.IGNORECASE)
        if m_pzn:
            pzn = f"PZN {m_pzn.group(1)}"
            rest = m_pzn.group(2).strip(" -:")
            if rest.startswith("(") and rest.endswith(")"):
                rest = rest[1:-1].strip()
            price = ""
            m_price = re.search(r"(?:—|-|,)?\s*(\d+[.,]\d{2}\s*(?:€|EUR)?)\s*$", rest)
            if m_price:
                price = m_price.group(1).strip()
                rest = rest[:m_price.start()].strip(" —-,")
            rows.append((pzn, rest or "—", price))
        else:
            rows.append(("—", part, ""))
    return rows


def append_prescription_info_page(
    src_pdf: Path,
    out_pdf: Path,
    item: dict,
    process_type: str = "lbv",
) -> Path:
    """
    Create out_pdf containing all original pages of src_pdf followed by a new
    high-contrast A4 German summary page at the end with extracted prescription metadata.
    """
    import pymupdf

    doc = pymupdf.open(str(src_pdf))
    try:
        page = doc.new_page(width=595, height=842)
        esc = html.escape

        is_rx = (item.get("doc_type") == "prescription") or bool(item.get("pharmacy_ik")) or bool(item.get("rx_items"))
        bid = str(item.get("batch_id") or "")
        bi_id = str(item.get("id") or "")
        target_label = "LBV Beihilfe" if process_type == "lbv" else "Krankenversicherung (PKV)"
        split_rule = str(item.get("split_rule") or "")
        split_desc = {"30_70": "30% Versicherung / 70% Beihilfe (LBV)", "100_0": "100% Versicherung", "0_100": "100% Beihilfe (LBV)"}.get(
            split_rule, split_rule or "—"
        )
        total_amt = item.get("total_amount")
        curr = str(item.get("currency") or "EUR")
        total_str = f"{float(total_amt):.2f} {curr}".replace(".", ",") if total_amt is not None else "—"
        exp_lbv = float(item.get("expected_lbv_amount") or 0)
        exp_ins = float(item.get("expected_ins_amount") or 0)
        exp_str = (
            f"{exp_lbv:.2f} {curr}".replace(".", ",")
            if process_type == "lbv"
            else f"{exp_ins:.2f} {curr}".replace(".", ",")
        )

        title_text = "Beleg-Zusatzblatt: Arzneimittelverordnung" if is_rx else "Beleg-Zusatzblatt: Rechnung / Beleg"
        date_label = "Abgabe- / Ausstellungsdatum" if is_rx else "Rechnungs- / Belegdatum"
        sender_label = "Apotheke / Rechnungssteller" if is_rx else "Rechnungssteller / Aussteller"
        amount_label = "Gesamt-Brutto (Rezeptbetrag)" if is_rx else "Gesamtbetrag (Brutto)"

        rx_section = ""
        if is_rx:
            rx_rows = _parse_rx_items_rows(item.get("rx_items"))
            if rx_rows:
                rx_html_rows = ""
                for idx, (pzn, desc, price) in enumerate(rx_rows, start=1):
                    price_cell = esc(price) if price else "—"
                    rx_html_rows += (
                        f"<tr>"
                        f"<td class='num'>{idx}</td>"
                        f"<td class='mono'>{esc(pzn)}</td>"
                        f"<td>{esc(desc)}</td>"
                        f"<td class='right'>{price_cell}</td>"
                        f"</tr>"
                    )
            else:
                rx_html_rows = "<tr><td colspan='4' class='muted'>Keine Einzelpositionen / PZN erfasst (siehe Originalscan).</td></tr>"
            rx_section = f"""
  <h2>2. Verordnete Arzneimittel / Pharmazentralnummern (PZN)</h2>
  <table class="rx">
    <thead>
      <tr><th class="num">#</th><th>PZN</th><th>Arzneimittel / Bezeichnung</th><th class="right">Taxe / Betrag</th></tr>
    </thead>
    <tbody>
      {rx_html_rows}
    </tbody>
  </table>"""

        ik_row = (
            f"<tr><td class='lbl'>Apotheken-IK / Apotheken-Nr.</td><td class='val mono'>{esc(str(item.get('pharmacy_ik') or '—'))}</td></tr>"
            if is_rx
            else ""
        )
        iban_val = (item.get("iban") or "").strip()
        iban_row = f"<tr><td class='lbl'>IBAN</td><td class='val mono'>{esc(iban_val)}</td></tr>" if (not is_rx and iban_val) else ""

        on_behalf = (item.get("on_behalf_of") or "").strip()
        on_behalf_row = (
            f"<tr><td class='lbl'>Im Auftrag / Hinweis</td><td class='val'>{esc(on_behalf)}</td></tr>"
            if on_behalf
            else ""
        )
        ref_no = (item.get("reference_number") or "").strip()
        ref_row = f"<tr><td class='lbl'>Referenz / Beleg-Nr.</td><td class='val'>{esc(ref_no)}</td></tr>" if ref_no else ""
        note_text = (
            "<b>Hinweis zur Lesbarkeit:</b> Auf den vorstehenden Originalverordnungen (Muster 16) sind die per Nadeldrucker aufgebrachten Apothekenangaben (Apotheken-IK, PZN und Gesamt-Brutto) bauartbedingt kontrastarm in Hellblau gedruckt. Dieses Zusatzblatt gibt die geprüften bzw. abgelesenen Werte des Originalbelegs in lesbarer Form wieder."
            if is_rx
            else "<b>Hinweis:</b> Dieses Zusatzblatt fasst die erfassten und geprüften Abrechnungsdaten des vorstehenden Originalbelegs in maschinenlesbarer Form zusammen."
        )
        now_str = datetime.now().strftime("%d.%m.%Y %H:%M")

        html_body = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  body {{ font-family: sans-serif; font-size: 10pt; color: #111827; margin: 0; padding: 0; }}
  .header {{ border-bottom: 2px solid #1e3a8a; padding-bottom: 8px; margin-bottom: 14px; }}
  .title {{ font-size: 15pt; font-weight: bold; color: #1e3a8a; margin: 0 0 3px 0; }}
  .subtitle {{ font-size: 9pt; color: #4b5563; margin: 0; }}
  .badge {{ display: inline-block; background: #eff6ff; border: 1px solid #93c5fd; color: #1e40af; font-weight: bold; padding: 2px 7px; border-radius: 4px; font-size: 9pt; margin-top: 6px; }}
  h2 {{ font-size: 11pt; color: #1e3a8a; margin: 14px 0 6px 0; border-bottom: 1px solid #cbd5e1; padding-bottom: 3px; }}
  table {{ width: 100%; border-collapse: collapse; margin-bottom: 10px; }}
  th, td {{ border: 1px solid #cbd5e1; padding: 6px 8px; text-align: left; vertical-align: top; }}
  td.lbl {{ width: 195px; background: #f8fafc; font-weight: bold; color: #334155; }}
  td.val {{ width: 320px; }}
  table.rx th {{ background: #eff6ff; color: #1e3a8a; font-weight: bold; }}
  .amount {{ font-size: 12pt; font-weight: bold; color: #0f172a; background: #fefce8; }}
  .mono {{ font-family: monospace; font-weight: bold; white-space: nowrap; }}
  .num {{ width: 26px; text-align: center; color: #475569; }}
  .right {{ text-align: right; white-space: nowrap; }}
  .muted {{ color: #64748b; font-style: italic; }}
  .note {{ margin-top: 14px; padding: 9px 11px; background: #f8fafc; border-left: 3px solid #1e3a8a; font-size: 8.8pt; color: #334155; line-height: 1.4; }}
  .footer {{ margin-top: 14px; font-size: 8pt; color: #64748b; border-top: 1px solid #e2e8f0; padding-top: 6px; }}
</style>
</head>
<body>
  <div class="header">
    <div class="title">{esc(title_text)}</div>
    <div class="subtitle">Maschinenlesbare Zusammenfassung zum vorstehenden Originalbeleg</div>
    <div class="badge">Beleg-ID #{esc(bi_id)} &bull; Batch {esc(bid)} &bull; Empfänger: {esc(target_label)}</div>
  </div>

  <h2>1. Beleg- und Abrechnungsdaten</h2>
  <table class="meta">
    <tr><td class="lbl">Patient / Beihilfeberechtigte(r)</td><td class="val">{esc(str(item.get("recipient_person") or "—"))}</td></tr>
    <tr><td class="lbl">{esc(date_label)}</td><td class="val">{esc(_format_de_date(item.get("doc_date")))}</td></tr>
    <tr><td class="lbl">{esc(sender_label)}</td><td class="val">{esc(str(item.get("sender_name") or "—"))}</td></tr>
    {ik_row}
    {iban_row}
    {on_behalf_row}
    {ref_row}
    <tr><td class="lbl">{esc(amount_label)}</td><td class="val amount">{esc(total_str)}</td></tr>
    <tr><td class="lbl">Erstattungsaufteilung</td><td class="val">{esc(split_desc)} (Anteil {esc(target_label)}: <b>{esc(exp_str)}</b>)</td></tr>
    <tr><td class="lbl">Originaldatei (Archiv)</td><td class="val mono">{esc(str(item.get("file_name") or ""))}</td></tr>
  </table>
  {rx_section}
  <div class="note">
    {note_text}
  </div>
  <div class="footer">
    Erstellt am {esc(now_str)} &bull; Dokument-ID #{esc(str(item.get("doc_id") or ""))} &bull; Batch-Position #{esc(bi_id)}
  </div>
</body>
</html>"""

        page.insert_htmlbox(pymupdf.Rect(38, 38, 557, 804), html_body)
        out_pdf.parent.mkdir(parents=True, exist_ok=True)
        doc.save(str(out_pdf), garbage=3, deflate=True)
    finally:
        doc.close()
    return out_pdf


def prepare_batch_submissions(
    conn: sqlite3.Connection,
    batch_id: str,
    process_types: list[str] | None = None,
    upload_to_drive: bool = True,
    remote_name: str = DEFAULT_RCLONE_REMOTE,
    local_root: Path | None = None,
    include_info: bool = False,
) -> dict:
    """
    Copy & rename batch item PDFs to {batch_item_id}.pdf (and optionally
    {batch_item_id}_with_info.pdf when include_info=True)
    under /home/dtholen/archive/{year}/workflow/{batch_id}/to_insurance|to_LBV/,
    upload via rclone to My Drive/workflow/{batch_id}/to_insurance|to_LBV/,
    set batch_processes.status = 'prepare' (or 'prepare_info'), and log every step.
    """
    conn.row_factory = sqlite3.Row
    bid = batch_id.strip()
    batch = conn.execute("SELECT * FROM batches WHERE batch_id = ?", (bid,)).fetchone()
    if not batch:
        raise ValueError(f"Batch {bid} not found")
    effective_local_root = (
        Path(local_root)
        if local_root is not None
        else (ARCHIVE_ROOT / _batch_year(bid, batch["created_at"]) / "workflow")
    )

    requested = process_types if process_types is not None else ["insurance", "lbv"]
    ordered_types = [pt for pt in ("insurance", "lbv") if pt in requested]
    if not ordered_types:
        raise ValueError("Specify at least one process ('insurance' or 'lbv') to prepare")

    items = [
        dict(r)
        for r in conn.execute(
            """
            SELECT bi.*, d.file_path, d.file_name, d.doc_type, d.sender_name,
                   d.doc_date, d.total_amount, d.currency, d.iban, d.reference_number,
                   d.recipient_person, d.split_rule, d.on_behalf_of,
                   d.pharmacy_ik, d.rx_items
            FROM batch_items bi
            JOIN documents d ON d.id = bi.doc_id
            WHERE bi.batch_id = ? AND bi.item_status IN ('open', 'submitted')
            ORDER BY bi.id
            """,
            (bid,),
        ).fetchall()
    ]
    if not items:
        raise ValueError(f"Batch {bid} has no active items to prepare")

    rclone_info = check_rclone_status(remote_name) if upload_to_drive else None
    prepared_results = []
    target_status = "prepare_info" if include_info else "prepare"

    for pt in ordered_types:
        subfolder = PROCESS_SUBFOLDERS[pt]
        amt_key = "expected_ins_amount" if pt == "insurance" else "expected_lbv_amount"
        eligible = [it for it in items if float(it.get(amt_key) or 0) > 0]
        if not eligible:
            prepared_results.append({"process_type": pt, "status": "skipped", "reason": "no_eligible_items", "files": []})
            continue

        local_dir = effective_local_root / bid / subfolder
        local_dir.mkdir(parents=True, exist_ok=True)
        drive_folder_display = f"My Drive/workflow/{bid}/{subfolder}"
        remote_target = f"{remote_name}:workflow/{bid}/{subfolder}"

        copied_files = []
        for it in eligible:
            src = Path(it["file_path"])
            if not src.exists():
                raise FileNotFoundError(f"Source PDF missing for batch_item {it['id']} (doc #{it['doc_id']}): {src}")
            dst = local_dir / f"{it['id']}.pdf"
            shutil.copy2(src, dst)
            info_local = None
            info_drive = None
            if include_info:
                info_dst = local_dir / f"{it['id']}_with_info.pdf"
                append_prescription_info_page(src, info_dst, {**it, "batch_id": bid}, process_type=pt)
                info_local = str(info_dst)
                info_drive = f"{drive_folder_display}/{it['id']}_with_info.pdf"
            copied_files.append(
                {
                    "batch_item_id": it["id"],
                    "doc_id": it["doc_id"],
                    "source_file": str(src),
                    "local_staged": str(dst),
                    "drive_file": f"{drive_folder_display}/{it['id']}.pdf",
                    "local_with_info": info_local,
                    "drive_with_info": info_drive,
                }
            )

        if upload_to_drive:
            if not rclone_info or not rclone_info["installed"]:
                raise RuntimeError("rclone binary not found. Staged locally at " + str(local_dir))
            if not rclone_info["remote_configured"]:
                raise RuntimeError(
                    f"Staged locally at {local_dir}, but rclone remote '{remote_name}:' is not configured yet. "
                    f"Run '{rclone_info['rclone_bin']} config' to connect Google Drive as '{remote_name}'."
                )
            cmd = [rclone_info["rclone_bin"], "copy", str(local_dir), remote_target, "--create-empty-src-dirs"]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            if proc.returncode != 0:
                raise RuntimeError(f"rclone copy failed ({proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")

        # Upsert active batch_processes row -> target_status ('prepare' or 'prepare_info')
        active = conn.execute(
            """
            SELECT * FROM batch_processes
            WHERE batch_id = ? AND process_type = ? AND status IN ('pending_send', 'prepare', 'prepare_info', 'send_out', 'submitted')
            ORDER BY process_round DESC LIMIT 1
            """,
            (bid, pt),
        ).fetchone()
        if active:
            proc_id = active["id"]
            proc_round = active["process_round"]
            conn.execute(
                """
                UPDATE batch_processes
                SET status = ?,
                    prepared_at = CURRENT_TIMESTAMP,
                    target_folder = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (target_status, drive_folder_display if upload_to_drive else str(local_dir), proc_id),
            )
        else:
            max_round = conn.execute(
                "SELECT COALESCE(MAX(process_round), 0) FROM batch_processes WHERE batch_id = ? AND process_type = ?",
                (bid, pt),
            ).fetchone()[0]
            proc_round = int(max_round) + 1
            cur = conn.execute(
                """
                INSERT INTO batch_processes (
                    batch_id, process_type, process_round, status, prepared_at, target_folder
                )
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP, ?)
                """,
                (bid, pt, proc_round, target_status, drive_folder_display if upload_to_drive else str(local_dir)),
            )
            proc_id = cur.lastrowid

        for cf in copied_files:
            _log_batch_event(
                conn,
                cf["doc_id"],
                "batch_prepare_file",
                {
                    "batch_id": bid,
                    "process_type": pt,
                    "process_round": proc_round,
                    "batch_item_id": cf["batch_item_id"],
                    "target_folder": drive_folder_display,
                    "drive_file": cf["drive_file"],
                    "drive_with_info": cf["drive_with_info"],
                    "local_staged": cf["local_staged"],
                    "local_with_info": cf["local_with_info"],
                    "uploaded_to_drive": upload_to_drive,
                    "include_info": include_info,
                },
            )
        _log_batch_event(
            conn,
            None,
            "batch_prepare_process",
            {
                "batch_id": bid,
                "process_id": proc_id,
                "process_type": pt,
                "process_round": proc_round,
                "status": target_status,
                "target_folder": drive_folder_display,
                "file_count": len(copied_files),
                "uploaded_to_drive": upload_to_drive,
                "include_info": include_info,
            },
        )
        prepared_results.append(
            {
                "process_id": proc_id,
                "process_type": pt,
                "process_round": proc_round,
                "status": target_status,
                "target_folder": drive_folder_display if upload_to_drive else str(local_dir),
                "files": copied_files,
            }
        )

    conn.commit()
    return {
        "batch_id": bid,
        "uploaded_to_drive": upload_to_drive,
        "include_info": include_info,
        "processes": prepared_results,
    }


def record_reimbursement(
    conn: sqlite3.Connection,
    batch_item_id: int,
    source: str,
    reimbursed_amount: float,
    notification_doc_id: int | None = None,
    received_date: str | None = None,
    verification_status: str = "pending",
    notes: str | None = None,
) -> dict:
    """Record or link an Insurance or LBV payout for one whole invoice (batch_item)."""
    if source not in ("insurance", "lbv"):
        raise ValueError(f"Invalid source: {source}")
    if verification_status not in ("pending", "verified_ok", "exception", "ignored"):
        raise ValueError(f"Invalid verification_status: {verification_status}")

    conn.row_factory = sqlite3.Row
    item = conn.execute("SELECT * FROM batch_items WHERE id = ?", (batch_item_id,)).fetchone()
    if not item:
        raise ValueError(f"batch_item {batch_item_id} not found")

    expected = item["expected_ins_amount"] if source == "insurance" else item["expected_lbv_amount"]
    amt = round(float(reimbursed_amount), 2)
    rec_date = received_date or datetime.now().strftime("%Y-%m-%d")

    cur = conn.execute(
        """
        INSERT INTO reimbursements (
            batch_item_id, doc_id, source, notification_doc_id,
            expected_amount, reimbursed_amount, received_date, verification_status, notes
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            batch_item_id,
            item["doc_id"],
            source,
            notification_doc_id,
            expected,
            amt,
            rec_date,
            verification_status,
            notes,
        ),
    )
    reimb_id = cur.lastrowid

    # Mark active process for this source as notification_received if it was pending/prepare/send_out
    conn.execute(
        """
        UPDATE batch_processes
        SET status = 'notification_received', updated_at = CURRENT_TIMESTAMP
        WHERE batch_id = ? AND process_type = ? AND status IN ('pending_send', 'prepare', 'prepare_info', 'send_out', 'submitted')
        """,
        (item["batch_id"], source),
    )
    _log_batch_event(
        conn,
        item["doc_id"],
        "record_reimbursement",
        {
            "reimbursement_id": reimb_id,
            "batch_id": item["batch_id"],
            "batch_item_id": batch_item_id,
            "source": source,
            "expected_amount": expected,
            "reimbursed_amount": amt,
            "notification_doc_id": notification_doc_id,
        },
    )
    conn.commit()
    return {
        "reimbursement_id": reimb_id,
        "batch_item_id": batch_item_id,
        "batch_id": item["batch_id"],
        "doc_id": item["doc_id"],
        "source": source,
        "expected_amount": expected,
        "reimbursed_amount": amt,
    }


def resolve_batch_item(
    conn: sqlite3.Connection,
    batch_item_id: int,
    decision: str,
    notes: str | None = None,
) -> dict:
    """Apply Finish, Ignore, or Retry (same batch_id, incremented attempt_seq) to a batch_item."""
    conn.row_factory = sqlite3.Row
    item = conn.execute("SELECT * FROM batch_items WHERE id = ?", (batch_item_id,)).fetchone()
    if not item:
        raise ValueError(f"batch_item {batch_item_id} not found")

    bid = item["batch_id"]
    doc_id = item["doc_id"]

    if decision == "finish":
        conn.execute(
            """
            UPDATE batch_items
            SET item_status = 'finished',
                notes = COALESCE(?, notes),
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (notes, batch_item_id),
        )
        conn.execute(
            """
            UPDATE reimbursements
            SET verification_status = 'verified_ok', updated_at = CURRENT_TIMESTAMP
            WHERE batch_item_id = ? AND verification_status = 'pending'
            """,
            (batch_item_id,),
        )
        batch_status = recompute_batch_status(conn, bid)
        _log_batch_event(conn, doc_id, "batch_item_finish", {"batch_id": bid, "batch_item_id": batch_item_id, "batch_status": batch_status})
        conn.commit()
        return {"batch_item_id": batch_item_id, "batch_id": bid, "item_status": "finished", "batch_status": batch_status}

    if decision == "ignore":
        conn.execute(
            """
            UPDATE batch_items
            SET item_status = 'ignored',
                notes = COALESCE(?, notes),
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (notes, batch_item_id),
        )
        conn.execute(
            """
            UPDATE reimbursements
            SET verification_status = 'ignored', updated_at = CURRENT_TIMESTAMP
            WHERE batch_item_id = ? AND verification_status = 'pending'
            """,
            (batch_item_id,),
        )
        batch_status = recompute_batch_status(conn, bid)
        _log_batch_event(conn, doc_id, "batch_item_ignore", {"batch_id": bid, "batch_item_id": batch_item_id, "batch_status": batch_status})
        conn.commit()
        return {"batch_item_id": batch_item_id, "batch_id": bid, "item_status": "ignored", "batch_status": batch_status}

    if decision == "retry":
        conn.execute(
            """
            UPDATE batch_items
            SET item_status = 'resubmitted',
                notes = COALESCE(?, notes),
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (notes, batch_item_id),
        )
        conn.execute(
            """
            UPDATE reimbursements
            SET verification_status = 'exception', updated_at = CURRENT_TIMESTAMP
            WHERE batch_item_id = ? AND verification_status = 'pending'
            """,
            (batch_item_id,),
        )
        max_seq = conn.execute(
            "SELECT COALESCE(MAX(attempt_seq), 0) FROM batch_items WHERE doc_id = ?",
            (doc_id,),
        ).fetchone()[0]
        next_seq = int(max_seq) + 1
        cur = conn.execute(
            """
            INSERT INTO batch_items (
                batch_id, doc_id, attempt_seq, recipient_person, split_rule,
                expected_ins_amount, expected_lbv_amount, item_status, notes
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?)
            """,
            (
                bid,
                doc_id,
                next_seq,
                item["recipient_person"],
                item["split_rule"],
                item["expected_ins_amount"],
                item["expected_lbv_amount"],
                notes or f"Retry of attempt #{item['attempt_seq']}",
            ),
        )
        new_item_id = cur.lastrowid
        batch_status = recompute_batch_status(conn, bid)
        _log_batch_event(
            conn,
            doc_id,
            "batch_item_retry",
            {
                "batch_id": bid,
                "old_batch_item_id": batch_item_id,
                "new_batch_item_id": new_item_id,
                "attempt_seq": next_seq,
                "batch_status": batch_status,
            },
        )
        conn.commit()
        return {
            "batch_item_id": batch_item_id,
            "new_batch_item_id": new_item_id,
            "batch_id": bid,
            "attempt_seq": next_seq,
            "item_status": "resubmitted",
            "batch_status": batch_status,
        }

    raise ValueError(f"Invalid decision: {decision}")


def get_prep_candidates(conn: sqlite3.Connection, include_batched: bool = False) -> list[dict]:
    """Return verified Medical_Health invoices/prescriptions ready for Step 1 Batch Prep."""
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT d.id, d.file_name, d.doc_type, d.payment_status, d.sender_name, d.on_behalf_of, d.pharmacy_ik, d.rx_items, d.doc_date,
               d.total_amount, d.currency, d.reference_number, d.iban,
               d.recipient_person, d.split_rule, d.raw_text,
               c.name AS context_name,
               (
                   SELECT bi.batch_id || ' (#' || bi.attempt_seq || ', ' || bi.item_status || ')'
                   FROM batch_items bi
                   WHERE bi.doc_id = d.id
                   ORDER BY bi.attempt_seq DESC, bi.id DESC LIMIT 1
               ) AS latest_batch_info,
               EXISTS (
                   SELECT 1 FROM batch_items bi
                   WHERE bi.doc_id = d.id AND bi.item_status IN ('open', 'submitted', 'finished', 'ignored')
               ) AS is_already_batched
        FROM documents d
        LEFT JOIN contexts c ON c.id = d.assigned_context_id
        WHERE d.review_status = 'verified'
          AND c.name = 'Medical_Health'
          AND d.doc_type IN ('invoice', 'prescription')
        ORDER BY d.doc_date DESC, d.id DESC
        """
    ).fetchall()

    result = []
    for r in rows:
        item = dict(r)
        raw_txt = item.pop("raw_text", "") or ""
        if not include_batched and item["is_already_batched"]:
            continue
        det_rec, det_split = detect_recipient_and_split(item["file_name"], raw_txt, item["context_name"])
        rec = item["recipient_person"] or det_rec or "Dieter"
        rule = item["split_rule"] or det_split or ("30_70" if rec == "Andrea" else "100_0")
        exp_ins, exp_lbv = compute_expected_split(item["total_amount"], rule)
        item["recipient_person"] = rec
        item["split_rule"] = rule
        item["expected_ins_amount"] = exp_ins
        item["expected_lbv_amount"] = exp_lbv
        result.append(item)
    return result


def get_batches_detail(conn: sqlite3.Connection) -> dict:
    """Return all batches with their processes, batch_items, reimbursements, and notification docs."""
    conn.row_factory = sqlite3.Row
    batches = [
        dict(r)
        for r in conn.execute("SELECT * FROM batches ORDER BY status ASC, created_at DESC, batch_id DESC").fetchall()
    ]

    for b in batches:
        bid = b["batch_id"]
        b["processes"] = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM batch_processes WHERE batch_id = ? ORDER BY process_type, process_round",
                (bid,),
            ).fetchall()
        ]
        items = [
            dict(r)
            for r in conn.execute(
                """
                SELECT bi.*, d.file_name, d.sender_name, d.on_behalf_of, d.pharmacy_ik, d.rx_items, d.doc_date, d.total_amount, d.reference_number, d.doc_type
                FROM batch_items bi
                JOIN documents d ON d.id = bi.doc_id
                WHERE bi.batch_id = ?
                ORDER BY bi.doc_id, bi.attempt_seq
                """,
                (bid,),
            ).fetchall()
        ]
        for it in items:
            reimbs = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT r.*, nd.file_name AS notification_file_name, nd.doc_date AS notification_date
                    FROM reimbursements r
                    LEFT JOIN documents nd ON nd.id = r.notification_doc_id
                    WHERE r.batch_item_id = ?
                    ORDER BY r.source, r.id
                    """,
                    (it["id"],),
                ).fetchall()
            ]
            it["reimbursements"] = reimbs
            it["received_ins_amount"] = round(sum(r["reimbursed_amount"] for r in reimbs if r["source"] == "insurance"), 2)
            it["received_lbv_amount"] = round(sum(r["reimbursed_amount"] for r in reimbs if r["source"] == "lbv"), 2)
        b["items"] = items

    notif_docs = [
        dict(r)
        for r in conn.execute(
            """
            SELECT d.id, d.file_name, d.sender_name, d.doc_date, d.total_amount, d.doc_type
            FROM documents d
            LEFT JOIN contexts c ON c.id = COALESCE(d.assigned_context_id, d.suggested_context_id)
            WHERE (d.doc_type = 'insurance_refund' OR c.name = 'Medical_Health')
              AND d.doc_type != 'invoice'
            ORDER BY d.id DESC LIMIT 100
            """
        ).fetchall()
    ]
    return {
        "batches": batches,
        "notification_docs": notif_docs,
        "suggestion": suggest_batch_id(conn),
        "rclone": check_rclone_status(),
    }


def pull_drive_refunds(
    dest_dir: Path | None = None,
    remote_name: str = DEFAULT_RCLONE_REMOTE,
    pattern: str = "Debeka*Gesundheit*.pdf",
    delete_source: bool = True,
) -> dict:
    """
    Download unique PDFs matching pattern from Google Drive root into scans/
    using Drive file IDs (rclone backend copyid) so same-name files never collide,
    deduplicate identical MD5s, verify sizes, and optionally remove Drive root copies.
    """
    info = check_rclone_status(remote_name)
    if not info["installed"]:
        raise RuntimeError("rclone binary not found")
    if not info["remote_configured"]:
        raise RuntimeError(f"rclone remote '{remote_name}:' is not configured")

    target_dir = Path(dest_dir) if dest_dir is not None else (ARCHIVE_ROOT / str(datetime.now().year) / "scans")
    target_dir.mkdir(parents=True, exist_ok=True)

    rclone_bin = info["rclone_bin"]
    ls_cmd = [
        rclone_bin,
        "lsjson",
        f"{remote_name}:",
        "--max-depth",
        "1",
        "--files-only",
        "--include",
        pattern,
        "--hash",
    ]
    ls_proc = subprocess.run(ls_cmd, capture_output=True, text=True, timeout=60)
    if ls_proc.returncode != 0:
        raise RuntimeError(f"rclone lsjson failed: {ls_proc.stderr.strip() or ls_proc.stdout.strip()}")

    entries = json.loads(ls_proc.stdout or "[]")
    if not entries:
        return {
            "found_on_drive": 0,
            "unique_downloaded": 0,
            "drive_duplicates_removed": 0,
            "deleted_from_drive": False,
            "dest_dir": str(target_dir),
            "files": [],
        }

    # Deduplicate by MD5 (keep one Drive entry per unique content hash)
    seen_md5: dict[str, dict] = {}
    dup_count = 0
    for ent in entries:
        md5 = (ent.get("Hashes") or {}).get("md5") or f"id:{ent.get('ID')}"
        if md5 in seen_md5:
            dup_count += 1
        else:
            seen_md5[md5] = ent

    used_names: set[str] = set()
    plan: list[tuple[dict, Path]] = []
    for ent in seen_md5.values():
        raw_name = Path(ent["Name"]).name
        cand = target_dir / raw_name
        stem, suffix = cand.stem, cand.suffix
        idx = 2
        while cand.name in used_names or (cand.exists() and cand.stat().st_size != int(ent.get("Size") or 0)):
            cand = target_dir / f"{stem}_{idx}{suffix}"
            idx += 1
        used_names.add(cand.name)
        plan.append((ent, cand))

    # Download unique entries by Google Drive file ID via rclone backend copyid
    copy_args: list[str] = []
    downloaded_files: list[dict] = []
    for ent, local_path in plan:
        if local_path.exists() and local_path.stat().st_size == int(ent.get("Size") or -1):
            downloaded_files.append({"drive_id": ent["ID"], "name": local_path.name, "size": ent["Size"], "status": "already_local"})
            continue
        copy_args.extend([ent["ID"], str(local_path)])
        downloaded_files.append({"drive_id": ent["ID"], "name": local_path.name, "size": ent["Size"], "status": "downloaded"})

    if copy_args:
        cp_cmd = [rclone_bin, "backend", "copyid", f"{remote_name}:", *copy_args]
        cp_proc = subprocess.run(cp_cmd, capture_output=True, text=True, timeout=180)
        if cp_proc.returncode != 0:
            raise RuntimeError(f"rclone copyid failed: {cp_proc.stderr.strip() or cp_proc.stdout.strip()}")

    # Verify every unique file exists on disk with expected byte size before removing from Drive
    for ent, local_path in plan:
        if not local_path.exists():
            raise RuntimeError(f"Download verification failed: missing {local_path}")
        if ent.get("Size") is not None and local_path.stat().st_size != int(ent["Size"]):
            raise RuntimeError(f"Size mismatch for {local_path}: expected {ent['Size']}, got {local_path.stat().st_size}")

    deleted_from_drive = False
    if delete_source:
        del_cmd = [rclone_bin, "delete", f"{remote_name}:", "--max-depth", "1", "--include", pattern]
        del_proc = subprocess.run(del_cmd, capture_output=True, text=True, timeout=60)
        if del_proc.returncode != 0:
            raise RuntimeError(f"rclone delete failed: {del_proc.stderr.strip() or del_proc.stdout.strip()}")
        deleted_from_drive = True

    return {
        "found_on_drive": len(entries),
        "unique_downloaded": len(plan),
        "drive_duplicates_removed": dup_count if deleted_from_drive else 0,
        "deleted_from_drive": deleted_from_drive,
        "dest_dir": str(target_dir),
        "files": downloaded_files,
    }


def _evaluate_debeka_line_verification(
    matched_bi: dict,
    item: dict,
    hinweise_map: dict[str, str],
    cap_fulfilled_in_year: bool,
    is_selbstbehalt_fn,
) -> tuple[str, str, bool]:
    """
    Evaluate Debeka line reimbursement against expected amount, accounting for
    Dieter's annual PN/PN+PNE Selbstbehalt (90% payout until cap fulfilled, 100% after).
    """
    rech = float(item["rechnungsbetrag"])
    leist = float(item["leistungsbetrag"])
    tarif = (item.get("tarif") or "").strip()
    kuerz = float(item.get("kuerzung") or 0.0)
    hinweis = item.get("hinweis") or ""
    exp_ins = float(matched_bi.get("expected_ins_amount") or 0.0)
    diff = round(leist - exp_ins, 2)

    ref_nums = re.findall(r"\b(\d+)\b", hinweis)
    line_cap_note = any(is_selbstbehalt_fn(hinweise_map.get(n, "")) for n in ref_nums)
    next_cap_fulfilled = cap_fulfilled_in_year or line_cap_note

    if abs(diff) <= 0.02:
        return ("verified_ok", "", next_cap_fulfilled)

    split_rule = (matched_bi.get("split_rule") or "100_0").strip()
    is_dieter_pn = (
        item.get("person") == "Dieter"
        and tarif in ("PN", "PN+PNE")
        and split_rule == "100_0"
        and abs(exp_ins - rech) <= 0.02
    )
    if is_dieter_pn and kuerz == 0.0 and leist > 0.0:
        expected_90 = round(rech * 0.90, 2)
        if not cap_fulfilled_in_year and not line_cap_note and abs(leist - expected_90) <= 0.02:
            return ("verified_ok", " | 90% PN Selbstbehalt", next_cap_fulfilled)
        if line_cap_note and expected_90 < leist < exp_ins - 0.02:
            return (
                "verified_ok",
                f" | Selbstbehalt erfüllt (Eigenanteil {abs(diff):.2f})",
                True,
            )
        if cap_fulfilled_in_year and abs(leist - expected_90) <= 0.02:
            return ("exception", " | Selbstbehalt bereits erfüllt!", next_cap_fulfilled)

    return ("exception", "", next_cap_fulfilled)


def _infer_scan_iso(fname: str | None, ref_year: str) -> str | None:
    m = re.match(r"^(\d{2})[-_](\d{2})(?:[-_A-Za-z#])", (fname or "").strip())
    if not m:
        return None
    mm, dd = int(m.group(1)), int(m.group(2))
    if 1 <= mm <= 12 and 1 <= dd <= 31:
        return f"{ref_year}-{mm:02d}-{dd:02d}"
    return None


def _refund_cand_sort_key(cand: dict, person: str, service_date: str | None, refund_date: str) -> tuple | None:
    doc_d = cand.get("inv_doc_date") or ""
    scan_d = _infer_scan_iso(cand.get("inv_file_name"), refund_date[:4])
    effective_d = scan_d or doc_d
    if doc_d and doc_d > refund_date:
        if not scan_d or scan_d > refund_date:
            return None
    if scan_d and scan_d > refund_date and (not doc_d or doc_d > refund_date):
        return None

    treat_d = service_date or ""
    person_rank = 0 if cand.get("recipient_person") == person else 1
    if doc_d and doc_d == treat_d:
        treat_rank = 0
    elif doc_d and treat_d and doc_d[5:] == treat_d[5:]:
        treat_rank = 1
    else:
        treat_rank = 2

    try:
        ref_dt = datetime.strptime(refund_date, "%Y-%m-%d")
        eff_dt = datetime.strptime(effective_d, "%Y-%m-%d") if effective_d else ref_dt
        days_before = (ref_dt - eff_dt).days
        dist_rank = days_before if days_before >= 0 else 9999 + abs(days_before)
    except Exception:
        dist_rank = 5000
    return (person_rank, treat_rank, dist_rank, int(cand["id"]))


def match_and_book_debeka_refund(
    conn: sqlite3.Connection,
    doc_id: int,
    refund_statement_id: int | None = None,
    dry_run: bool = False,
) -> dict:
    """
    Parse Debeka Leistungsmitteilung line items and match each line against open/submitted
    batch_items and Medical_Health expense statements, booking reimbursements and
    statement_links. Applies Dieter's annual PN/PN+PNE Selbstbehalt rule (90% pre-cap,
    100% post-cap) when setting reimbursements.verification_status.
    """
    import ingest_docs  # lazy import to avoid circular dependency

    conn.row_factory = sqlite3.Row
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if not doc:
        raise ValueError(f"Document {doc_id} not found")

    pdf_path = Path(doc["file_path"]) if doc["file_path"] else None
    debeka = ingest_docs.parse_debeka_leistungsmitteilung(pdf_path, doc["raw_text"])
    if not debeka or not debeka.get("line_items"):
        return {"is_debeka": False, "line_items": []}

    refund_date = debeka.get("doc_date") or doc["doc_date"] or datetime.now().strftime("%Y-%m-%d")
    hinweise_map = debeka.get("hinweise") or {}
    refund_year = refund_date[:4]
    prior_refund_docs = conn.execute(
        """
        SELECT id, raw_text
        FROM documents
        WHERE doc_type = 'insurance_refund'
          AND doc_date LIKE ?
          AND (doc_date < ? OR (doc_date = ? AND id < ?))
        """,
        (f"{refund_year}-%", refund_date, refund_date, doc_id),
    ).fetchall()
    cap_fulfilled_in_year = any(
        ingest_docs.is_debeka_selbstbehalt_fulfilled(r["raw_text"] or "")
        for r in prior_refund_docs
    )

    # Respect already-booked reimbursements for this notification_doc_id so re-runs stay idempotent
    existing_reimbs = [
        dict(r)
        for r in conn.execute(
            "SELECT id, batch_item_id, doc_id, expected_amount, reimbursed_amount, verification_status FROM reimbursements WHERE notification_doc_id = ?",
            (doc_id,),
        ).fetchall()
    ]
    remaining_existing = list(existing_reimbs)

    used_bi_ids: set[int] = {int(r["batch_item_id"]) for r in existing_reimbs}
    used_stmt_ids: set[int] = set()
    line_results: list[dict] = []
    matched_bi_count = 0
    matched_stmt_count = 0
    exception_count = 0
    unmatched_count = 0

    for item in debeka["line_items"]:
        person = item["person"]
        rech = float(item["rechnungsbetrag"])
        leist = float(item["leistungsbetrag"])
        tarif = item.get("tarif") or ""
        kuerz = float(item.get("kuerzung") or 0.0)
        hinweis = item.get("hinweis") or ""

        # Check if this line was already booked on an earlier pass for this Debeka PDF
        prior_match = None
        for idx_ex, ex in enumerate(remaining_existing):
            if abs(float(ex["reimbursed_amount"]) - leist) < 0.02:
                prior_match = remaining_existing.pop(idx_ex)
                break
        if prior_match is not None:
            matched_bi_count += 1
            if prior_match["verification_status"] == "exception":
                exception_count += 1
            line_results.append(
                {
                    **item,
                    "matched_batch_item_id": prior_match["batch_item_id"],
                    "matched_batch_id": None,
                    "matched_doc_id": prior_match["doc_id"],
                    "matched_statement_id": None,
                    "reimbursement_id": prior_match["id"],
                    "verification_status": prior_match["verification_status"],
                    "diff": round(float(prior_match["reimbursed_amount"]) - float(prior_match["expected_amount"]), 2),
                    "already_booked": True,
                }
            )
            continue

        # 1. Find best matching batch_item not yet reimbursed by insurance
        cands = conn.execute(
            """
            SELECT bi.*, d.doc_date AS inv_doc_date, d.file_name AS inv_file_name, d.sender_name AS inv_sender
            FROM batch_items bi
            JOIN documents d ON d.id = bi.doc_id
            WHERE d.total_amount IS NOT NULL
              AND ABS(d.total_amount - ?) < 0.02
              AND bi.item_status IN ('open', 'submitted')
              AND NOT EXISTS (
                  SELECT 1 FROM reimbursements r
                  WHERE r.batch_item_id = bi.id AND r.source = 'insurance'
              )
            """,
            (rech,),
        ).fetchall()

        scored_cands = []
        for c in cands:
            if c["id"] in used_bi_ids:
                continue
            cd = dict(c)
            sk = _refund_cand_sort_key(cd, person, item.get("behandlungsdatum"), refund_date)
            if sk is not None:
                scored_cands.append((sk, cd))
        scored_cands.sort(key=lambda x: x[0])
        matched_bi = scored_cands[0][1] if scored_cands else None
        if matched_bi:
            used_bi_ids.add(matched_bi["id"])

        # 2. Find matching expense statement row (< 0)
        stmt_row = None
        if matched_bi:
            stmt_row = conn.execute(
                "SELECT id, doc_id, amount, counterparty, statement_date FROM statements WHERE doc_id = ? AND amount < 0 ORDER BY id LIMIT 1",
                (matched_bi["doc_id"],),
            ).fetchone()
        if not stmt_row:
            stmt_cands = conn.execute(
                """
                SELECT s.id, s.doc_id, s.amount, s.counterparty, s.statement_date,
                       d.doc_date AS inv_doc_date, d.file_name AS inv_file_name, d.recipient_person
                FROM statements s
                JOIN contexts c ON c.id = s.context_id
                LEFT JOIN documents d ON d.id = s.doc_id
                WHERE c.name = 'Medical_Health'
                  AND s.amount < 0
                  AND ABS(ABS(s.amount) - ?) < 0.02
                  AND NOT EXISTS (SELECT 1 FROM statement_links sl WHERE sl.invoice_statement_id = s.id)
                """,
                (rech,),
            ).fetchall()
            scored_stmts = []
            for sc in stmt_cands:
                if sc["id"] in used_stmt_ids:
                    continue
                sd = dict(sc)
                if not sd.get("inv_doc_date"):
                    sd["inv_doc_date"] = sd.get("statement_date")
                sk = _refund_cand_sort_key(sd, person, item.get("behandlungsdatum"), refund_date)
                if sk is not None:
                    scored_stmts.append((sk, sc))
            scored_stmts.sort(key=lambda x: x[0])
            stmt_row = scored_stmts[0][1] if scored_stmts else None
        if stmt_row:
            used_stmt_ids.add(stmt_row["id"])

        vstatus = None
        diff = None
        reimb_id = None
        if matched_bi:
            matched_bi_count += 1
            exp_ins = float(matched_bi["expected_ins_amount"] or 0.0)
            diff = round(leist - exp_ins, 2)
            vstatus, rule_note, cap_fulfilled_in_year = _evaluate_debeka_line_verification(
                matched_bi,
                item,
                hinweise_map,
                cap_fulfilled_in_year,
                ingest_docs.is_debeka_selbstbehalt_fulfilled,
            )
            if vstatus == "exception":
                exception_count += 1
            note = (
                f"Debeka {tarif or '—'} | Rech {rech:.2f} -> Paid {leist:.2f} "
                f"(Exp {exp_ins:.2f}, Diff {diff:+.2f})"
                + rule_note
                + (f" | Kürzung {kuerz:.2f}" if kuerz else "")
                + (f" | Hinweis {hinweis}" if hinweis else "")
            )
            if not dry_run:
                existing_r = conn.execute(
                    """
                    SELECT id FROM reimbursements
                    WHERE batch_item_id = ? AND source = 'insurance' AND notification_doc_id = ?
                    """,
                    (matched_bi["id"], doc_id),
                ).fetchone()
                if not existing_r:
                    rres = record_reimbursement(
                        conn,
                        batch_item_id=matched_bi["id"],
                        source="insurance",
                        reimbursed_amount=leist,
                        notification_doc_id=doc_id,
                        received_date=refund_date,
                        verification_status=vstatus,
                        notes=note,
                    )
                    reimb_id = rres["reimbursement_id"]
                    if vstatus == "exception":
                        _log_batch_event(
                            conn,
                            matched_bi["doc_id"],
                            "refund_match_exception",
                            {
                                "notification_doc_id": doc_id,
                                "batch_id": matched_bi["batch_id"],
                                "batch_item_id": matched_bi["id"],
                                "expected_ins": exp_ins,
                                "reimbursed": leist,
                                "diff": diff,
                                "note": note,
                            },
                        )

        if stmt_row:
            matched_stmt_count += 1
            if not dry_run and refund_statement_id is not None:
                link_method = "debeka_line_exception" if vstatus == "exception" else "debeka_line_exact"
                conn.execute(
                    """
                    INSERT OR IGNORE INTO statement_links (
                        refund_statement_id, invoice_statement_id, allocated_amount, match_method
                    )
                    VALUES (?, ?, ?, ?)
                    """,
                    (refund_statement_id, stmt_row["id"], leist, link_method),
                )

        if not matched_bi and not stmt_row:
            unmatched_count += 1

        line_results.append(
            {
                **item,
                "matched_batch_item_id": matched_bi["id"] if matched_bi else None,
                "matched_batch_id": matched_bi["batch_id"] if matched_bi else None,
                "matched_doc_id": matched_bi["doc_id"] if matched_bi else (stmt_row["doc_id"] if stmt_row and "doc_id" in stmt_row.keys() else None),
                "matched_statement_id": stmt_row["id"] if stmt_row else None,
                "reimbursement_id": reimb_id,
                "verification_status": vstatus,
                "diff": diff,
            }
        )

    summary = {
        "is_debeka": True,
        "doc_id": doc_id,
        "refund_date": refund_date,
        "payout_amount": debeka["total_amount"],
        "line_count": len(line_results),
        "matched_batch_items": matched_bi_count,
        "matched_statements": matched_stmt_count,
        "exceptions": exception_count,
        "unmatched_older_bills": unmatched_count,
        "line_items": line_results,
    }
    if not dry_run:
        _log_batch_event(conn, doc_id, "debeka_refund_booked", summary)
        conn.commit()
    return summary


def _select_lbv_lines_for_amount(lines: list[dict], target_amount: float | None) -> list[dict]:
    """Select the exact table-ordered prefix/subset of LBV lines summing to target_amount."""
    if not lines or target_amount is None or target_amount <= 0:
        return lines
    total_all = round(sum(float(it["anteil_beihilfe"]) for it in lines), 2)
    if abs(total_all - target_amount) <= 0.02:
        return lines
    # Check exact prefix first (typical cumulative Bescheid carry-forward ordering)
    acc = 0.0
    for idx, it in enumerate(lines):
        acc = round(acc + float(it["anteil_beihilfe"]), 2)
        if abs(acc - target_amount) <= 0.02:
            return lines[: idx + 1]
    # Check exact suffix
    acc = 0.0
    for idx in range(len(lines) - 1, -1, -1):
        acc = round(acc + float(lines[idx]["anteil_beihilfe"]), 2)
        if abs(acc - target_amount) <= 0.02:
            return lines[idx:]
    # General deterministic DFS subset in table order
    target_cents = round(target_amount * 100)
    cents = [round(float(it["anteil_beihilfe"]) * 100) for it in lines]

    def _dfs(i: int, rem: int) -> list[int] | None:
        if abs(rem) <= 2:
            return []
        if i >= len(cents) or rem < -2:
            return None
        with_i = _dfs(i + 1, rem - cents[i])
        if with_i is not None:
            return [i] + with_i
        return _dfs(i + 1, rem)

    chosen = _dfs(0, target_cents)
    return [lines[i] for i in chosen] if chosen is not None else lines


def match_and_book_lbv_refund(
    conn: sqlite3.Connection,
    doc_id: int,
    refund_statement_id: int | None = None,
    dry_run: bool = False,
) -> dict:
    """
    Parse LBV NRW Beihilfebescheid / Berechnung PDF and match each active line (skipping
    rejected 0.01/0.02 placeholder lines) against open/submitted batch_items and Medical_Health
    expense statements, booking source='lbv' reimbursements (70%) and statement_links.
    Handles cumulative Berechnung carry-overs and earlier summary Bescheide without line tables.
    """
    import ingest_docs

    conn.row_factory = sqlite3.Row
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if not doc:
        raise ValueError(f"Document {doc_id} not found")

    pdf_path = Path(doc["file_path"]) if doc["file_path"] else None
    lbv = ingest_docs.parse_lbv_beihilfebescheid(pdf_path, doc["raw_text"], file_name=doc["file_name"])
    if not lbv or not lbv.get("is_lbv"):
        return {"is_lbv": False, "line_items": []}
    if lbv.get("is_info_letter"):
        return {"is_lbv": True, "is_info_letter": True, "line_items": []}

    refund_date = lbv.get("doc_date") or doc["doc_date"] or datetime.now().strftime("%Y-%m-%d")
    payout_amt = lbv.get("total_amount")
    if payout_amt is None and doc["total_amount"] is not None:
        payout_amt = float(doc["total_amount"])

    raw_lines = lbv.get("line_items") or []
    ignored_placeholders = [it for it in raw_lines if it.get("ignored_placeholder")]
    active_lines = [it for it in raw_lines if not it.get("ignored_placeholder") and float(it.get("anteil_beihilfe") or 0.0) > 0]

    # If summary Bescheid lacks its own Berechnung table (e.g. #172 = 190.24), pull itemized lines
    # from any companion cumulative Berechnung PDF whose letzter_ueberweisungsbetrag matches payout_amt
    if not active_lines and payout_amt:
        comp_rows = conn.execute(
            """
            SELECT id, file_name, file_path, raw_text, doc_date
            FROM documents
            WHERE id != ?
              AND doc_type = 'insurance_refund'
              AND (sender_name LIKE '%LBV%' OR sender_name LIKE '%Besoldung%' OR file_name LIKE '%Beihilfe%')
              AND COALESCE(doc_date, '9999-99-99') >= ?
            ORDER BY COALESCE(doc_date, '9999-99-99') ASC, id ASC
            """,
            (doc_id, refund_date),
        ).fetchall()
        for cr in comp_rows:
            comp = ingest_docs.parse_lbv_beihilfebescheid(
                Path(cr["file_path"]) if cr["file_path"] else None,
                cr["raw_text"],
                file_name=cr["file_name"],
            )
            if not comp or not comp.get("line_items"):
                continue
            prev_pay = comp.get("letzter_ueberweisungsbetrag")
            if prev_pay is not None and abs(float(prev_pay) - float(payout_amt)) <= 0.02:
                comp_active = [
                    it for it in comp["line_items"]
                    if not it.get("ignored_placeholder") and float(it.get("anteil_beihilfe") or 0.0) > 0
                ]
                active_lines = _select_lbv_lines_for_amount(comp_active, float(payout_amt))
                break

    # First identify lines from cumulative Berechnung already settled by an earlier LBV Bescheid
    if active_lines and payout_amt and round(sum(float(it["anteil_beihilfe"]) for it in active_lines), 2) > float(payout_amt) + 0.05:
        prior_lbv_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT r.id AS reimb_id, r.batch_item_id, r.doc_id, r.notification_doc_id,
                       r.reimbursed_amount, d.total_amount, d.doc_date AS inv_doc_date
                FROM reimbursements r
                JOIN batch_items bi ON bi.id = r.batch_item_id
                JOIN documents d ON d.id = bi.doc_id
                WHERE r.source = 'lbv' AND r.notification_doc_id != ?
                ORDER BY r.id ASC
                """,
                (doc_id,),
            ).fetchall()
        ]
        used_prior_reimb_ids: set[int] = set()
        remaining_for_this_doc: list[dict] = []
        settled_preview: list[dict] = []
        for it in active_lines:
            rech = float(it["rechnungsbetrag"])
            ant = float(it["anteil_beihilfe"])
            s_date = it.get("rechnungsdatum")
            cand_prior = [
                pr for pr in prior_lbv_rows
                if pr["reimb_id"] not in used_prior_reimb_ids
                and pr["total_amount"] is not None
                and abs(float(pr["total_amount"]) - rech) < 0.02
                and abs(float(pr["reimbursed_amount"]) - ant) < 0.02
            ]
            # Prefer exact month-day match when disambiguating identical amounts
            cand_prior.sort(
                key=lambda pr: (
                    0 if (s_date and pr.get("inv_doc_date") and pr["inv_doc_date"][5:] == s_date[5:]) else 1,
                    pr["reimb_id"],
                )
            )
            if cand_prior:
                pr = cand_prior[0]
                used_prior_reimb_ids.add(pr["reimb_id"])
                settled_preview.append(
                    {
                        **it,
                        "matched_batch_item_id": None,
                        "matched_doc_id": pr["doc_id"],
                        "reimbursement_id": None,
                        "verification_status": "already_settled_earlier",
                        "already_settled_by_doc": pr["notification_doc_id"],
                    }
                )
            else:
                remaining_for_this_doc.append(it)
        if remaining_for_this_doc:
            active_lines = _select_lbv_lines_for_amount(remaining_for_this_doc, float(payout_amt))
            pre_settled_results = settled_preview
        else:
            pre_settled_results = []
    else:
        pre_settled_results = []

    existing_reimbs = [
        dict(r)
        for r in conn.execute(
            "SELECT id, batch_item_id, doc_id, expected_amount, reimbursed_amount, verification_status FROM reimbursements WHERE notification_doc_id = ? AND source = 'lbv'",
            (doc_id,),
        ).fetchall()
    ]
    remaining_existing = list(existing_reimbs)

    used_bi_ids: set[int] = {int(r["batch_item_id"]) for r in existing_reimbs}
    used_stmt_ids: set[int] = set()
    line_results: list[dict] = list(pre_settled_results)
    matched_bi_count = 0
    matched_stmt_count = 0
    exception_count = 0
    skipped_already_settled = len(pre_settled_results)
    unmatched_count = 0

    for item in active_lines:
        person = item.get("person") or "Andrea"
        rech = float(item["rechnungsbetrag"])
        beihilfe = float(item["anteil_beihilfe"])
        lart = item.get("leistungsart") or ""
        s_date = item.get("rechnungsdatum")

        prior_match = None
        for idx_ex, ex in enumerate(remaining_existing):
            if abs(float(ex["reimbursed_amount"]) - beihilfe) < 0.02:
                prior_match = remaining_existing.pop(idx_ex)
                break
        if prior_match is not None:
            matched_bi_count += 1
            if prior_match["verification_status"] == "exception":
                exception_count += 1
            line_results.append(
                {
                    **item,
                    "matched_batch_item_id": prior_match["batch_item_id"],
                    "matched_doc_id": prior_match["doc_id"],
                    "reimbursement_id": prior_match["id"],
                    "verification_status": prior_match["verification_status"],
                    "diff": round(float(prior_match["reimbursed_amount"]) - float(prior_match["expected_amount"]), 2),
                    "already_booked": True,
                }
            )
            continue

        cands = conn.execute(
            """
            SELECT bi.*, d.doc_date AS inv_doc_date, d.file_name AS inv_file_name, d.sender_name AS inv_sender
            FROM batch_items bi
            JOIN documents d ON d.id = bi.doc_id
            WHERE d.total_amount IS NOT NULL
              AND ABS(d.total_amount - ?) < 0.02
              AND bi.item_status IN ('open', 'submitted')
              AND NOT EXISTS (
                  SELECT 1 FROM reimbursements r
                  WHERE r.batch_item_id = bi.id AND r.source = 'lbv'
              )
            """,
            (rech,),
        ).fetchall()

        scored_cands = []
        for c in cands:
            if c["id"] in used_bi_ids:
                continue
            cd = dict(c)
            sk = _refund_cand_sort_key(cd, person, s_date, refund_date)
            if sk is not None:
                scored_cands.append((sk, cd))
        scored_cands.sort(key=lambda x: x[0])
        matched_bi = scored_cands[0][1] if scored_cands else None

        # Check whether this cumulative Berechnung line was already settled by an earlier LBV Bescheid
        if not matched_bi:
            already_lbv = conn.execute(
                """
                SELECT bi.doc_id, r.notification_doc_id
                FROM reimbursements r
                JOIN batch_items bi ON bi.id = r.batch_item_id
                JOIN documents d ON d.id = bi.doc_id
                WHERE r.source = 'lbv'
                  AND r.notification_doc_id != ?
                  AND ABS(d.total_amount - ?) < 0.02
                  AND ABS(r.reimbursed_amount - ?) < 0.02
                LIMIT 1
                """,
                (doc_id, rech, beihilfe),
            ).fetchone()
            if already_lbv:
                skipped_already_settled += 1
                line_results.append(
                    {
                        **item,
                        "matched_batch_item_id": None,
                        "matched_doc_id": already_lbv["doc_id"],
                        "reimbursement_id": None,
                        "verification_status": "already_settled_earlier",
                        "already_settled_by_doc": already_lbv["notification_doc_id"],
                    }
                )
                continue

        if matched_bi:
            used_bi_ids.add(matched_bi["id"])

        stmt_row = None
        if matched_bi:
            stmt_row = conn.execute(
                "SELECT id, doc_id, amount, counterparty, statement_date FROM statements WHERE doc_id = ? AND amount < 0 ORDER BY id LIMIT 1",
                (matched_bi["doc_id"],),
            ).fetchone()
        if not stmt_row:
            stmt_cands = conn.execute(
                """
                SELECT s.id, s.doc_id, s.amount, s.counterparty, s.statement_date,
                       d.doc_date AS inv_doc_date, d.file_name AS inv_file_name, d.recipient_person
                FROM statements s
                JOIN contexts c ON c.id = s.context_id
                LEFT JOIN documents d ON d.id = s.doc_id
                WHERE c.name = 'Medical_Health'
                  AND s.amount < 0
                  AND ABS(ABS(s.amount) - ?) < 0.02
                  AND NOT EXISTS (
                      SELECT 1 FROM statement_links sl
                      WHERE sl.invoice_statement_id = s.id AND sl.match_method LIKE 'lbv%'
                  )
                """,
                (rech,),
            ).fetchall()
            scored_stmts = []
            for sc in stmt_cands:
                if sc["id"] in used_stmt_ids:
                    continue
                sd = dict(sc)
                if not sd.get("inv_doc_date"):
                    sd["inv_doc_date"] = sd.get("statement_date")
                sk = _refund_cand_sort_key(sd, person, s_date, refund_date)
                if sk is not None:
                    scored_stmts.append((sk, sc))
            scored_stmts.sort(key=lambda x: x[0])
            stmt_row = scored_stmts[0][1] if scored_stmts else None
        if stmt_row:
            used_stmt_ids.add(stmt_row["id"])

        vstatus = None
        diff = None
        reimb_id = None
        if matched_bi:
            matched_bi_count += 1
            exp_lbv = float(matched_bi["expected_lbv_amount"] or 0.0)
            diff = round(beihilfe - exp_lbv, 2)
            vstatus = "verified_ok" if abs(diff) <= 0.02 else "exception"
            if vstatus == "exception":
                exception_count += 1
            note = (
                f"LBV {lart or 'Beihilfe'} | Rech {rech:.2f} -> Paid {beihilfe:.2f} "
                f"(Exp {exp_lbv:.2f}, Diff {diff:+.2f})"
            )
            if not dry_run:
                existing_r = conn.execute(
                    """
                    SELECT id FROM reimbursements
                    WHERE batch_item_id = ? AND source = 'lbv' AND notification_doc_id = ?
                    """,
                    (matched_bi["id"], doc_id),
                ).fetchone()
                if not existing_r:
                    rres = record_reimbursement(
                        conn,
                        batch_item_id=matched_bi["id"],
                        source="lbv",
                        reimbursed_amount=beihilfe,
                        notification_doc_id=doc_id,
                        received_date=refund_date,
                        verification_status=vstatus,
                        notes=note,
                    )
                    reimb_id = rres["reimbursement_id"]
                    if vstatus == "exception":
                        _log_batch_event(
                            conn,
                            matched_bi["doc_id"],
                            "lbv_match_exception",
                            {
                                "notification_doc_id": doc_id,
                                "batch_id": matched_bi["batch_id"],
                                "batch_item_id": matched_bi["id"],
                                "expected_lbv": exp_lbv,
                                "reimbursed": beihilfe,
                                "diff": diff,
                                "note": note,
                            },
                        )

        if stmt_row:
            matched_stmt_count += 1
            if not dry_run and refund_statement_id is not None:
                link_method = "lbv_line_exception" if vstatus == "exception" else "lbv_line_exact"
                conn.execute(
                    """
                    INSERT OR IGNORE INTO statement_links (
                        refund_statement_id, invoice_statement_id, allocated_amount, match_method
                    )
                    VALUES (?, ?, ?, ?)
                    """,
                    (refund_statement_id, stmt_row["id"], beihilfe, link_method),
                )

        if not matched_bi and not stmt_row:
            unmatched_count += 1

        line_results.append(
            {
                **item,
                "matched_batch_item_id": matched_bi["id"] if matched_bi else None,
                "matched_batch_id": matched_bi["batch_id"] if matched_bi else None,
                "matched_doc_id": matched_bi["doc_id"] if matched_bi else (stmt_row["doc_id"] if stmt_row and "doc_id" in stmt_row.keys() else None),
                "matched_statement_id": stmt_row["id"] if stmt_row else None,
                "reimbursement_id": reimb_id,
                "verification_status": vstatus,
                "diff": diff,
            }
        )

    summary = {
        "is_lbv": True,
        "doc_id": doc_id,
        "refund_date": refund_date,
        "payout_amount": payout_amt,
        "line_count": len(line_results),
        "ignored_placeholders": len(ignored_placeholders),
        "skipped_already_settled": skipped_already_settled,
        "matched_batch_items": matched_bi_count,
        "matched_statements": matched_stmt_count,
        "exceptions": exception_count,
        "unmatched_older_bills": unmatched_count,
        "line_items": line_results,
    }
    if not dry_run:
        _log_batch_event(conn, doc_id, "lbv_refund_booked", summary)
        conn.commit()
    return summary
