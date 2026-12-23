#!/usr/bin/env python3
"""
Step 3: Context & Metadata Classification Engine for Antigravity Project #2.
Combines Stage A (statistical token affinity + seed keywords + rules) and
Stage B (local Ollama structured JSON reasoning) to classify documents and
populate structured financial/ordering metadata.
"""

import argparse
import base64
import json
import math
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import batch_workflow  # noqa: E402
import ingest_docs  # noqa: E402

DEFAULT_DB = "/home/dtholen/db/all_media.db"
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434/api/generate"
FALLBACK_OLLAMA_URL = "http://192.168.2.19:11434/api/generate"
DEFAULT_OLLAMA_MODEL = "gemma3:latest"



VALID_DOC_TYPES = {
    "invoice",
    "prescription",
    "insurance_refund",
    "Beihilfe_Information",
    "order",
    "confirmation",
    "letter",
    "other",
}
VALID_PAYMENT_STATUSES = {
    "unpaid",
    "already_paid",
    "refund",
    "not_applicable",
    "unknown",
}


def detect_ollama_model(ollama_url: str, preferred_model: str) -> str | None:
    """Check if Ollama is reachable and return preferred_model or first available model."""
    tags_url = ollama_url.replace("/api/generate", "/api/tags")
    try:
        req = urllib.request.Request(tags_url, method="GET")
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            models = [m.get("name", "") for m in data.get("models", [])]
            if not models:
                return None
            if preferred_model in models:
                return preferred_model
            for m in models:
                if preferred_model.split(":")[0] in m:
                    return m
            return models[0]
    except Exception:
        return None


def score_statistical(conn: sqlite3.Connection, doc_id: int, raw_text: str) -> dict:
    """
    Stage A: Score each active context using learned context_token_stats weights
    plus cold-start keywords_seed matches.
    """
    contexts = conn.execute(
        "SELECT id, name, description, keywords_seed, doc_count FROM contexts WHERE active = 1"
    ).fetchall()
    doc_tokens = dict(
        conn.execute(
            "SELECT token, tf FROM document_tokens WHERE doc_id = ?", (doc_id,)
        ).fetchall()
    )

    text_lower = (raw_text or "").lower()
    scores: list[dict] = []

    for ctx in contexts:
        ctx_id = ctx["id"]
        score = 0.0
        matched_terms: list[str] = []

        # 1. Learned token weights (from train_context_model.py)
        if doc_tokens:
            placeholders = ",".join("?" for _ in doc_tokens)
            rows = conn.execute(
                f"""
                SELECT token, weight FROM context_token_stats
                WHERE context_id = ? AND token IN ({placeholders})
                """,
                [ctx_id, *doc_tokens.keys()],
            ).fetchall()
            for r in rows:
                tf = doc_tokens.get(r["token"], 1)
                contrib = r["weight"] * (1.0 + math.log1p(tf))
                score += contrib
                if contrib > 0:
                    matched_terms.append(r["token"])

        # 2. Cold-start seed keyword boost
        seeds = [s.strip().lower() for s in (ctx["keywords_seed"] or "").split(",") if s.strip()]
        for seed in seeds:
            if seed in doc_tokens:
                score += 1.5 * (1.0 + math.log1p(doc_tokens[seed]))
                if seed not in matched_terms:
                    matched_terms.append(seed)
            elif seed in text_lower:
                score += 1.2
                if seed not in matched_terms:
                    matched_terms.append(seed)

        scores.append(
            {
                "context_id": ctx_id,
                "context_name": ctx["name"],
                "description": ctx["description"],
                "raw_score": round(score, 3),
                "matched_terms": matched_terms[:8],
            }
        )

    scores.sort(key=lambda x: x["raw_score"], reverse=True)
    top = scores[0] if scores else None
    second = scores[1] if len(scores) > 1 else None

    if not top or top["raw_score"] <= 0:
        confidence = 0.25
    else:
        margin = top["raw_score"] - (second["raw_score"] if second else 0.0)
        confidence = min(0.95, round(0.45 + 0.12 * top["raw_score"] + 0.08 * margin, 3))

    return {
        "top_context_id": top["context_id"] if top else None,
        "top_context_name": top["context_name"] if top else "General_Correspondence",
        "confidence": confidence,
        "matched_terms": top["matched_terms"] if top else [],
        "ranking": scores,
    }


def infer_doc_type_and_payment_rules(file_name: str, raw_text: str) -> tuple[str, str]:
    """Deterministic German/English/French rules for doc_type and payment_status."""
    blob = f"{file_name}\n{raw_text}".lower()

    # Health insurance / LBV Beihilfe refund notification
    if any(k in blob for k in ("erstattung", "leistungsabrechnung", "leistungsmitteilung", "rückerstattung", "remboursement", "krankenkasse", "beihilfe", "beihilfebescheid", "beihilfefähige", "anteiliger beihilfe", "dkv", "debeka", "mutualité")):
        if any(k in blob for k in ("gutschrift", "überweisen wir", "erstattungsbetrag", "erhalten sie", "remboursement", "beihilfebescheid", "überweisungsbetrag", "gezahlt", "erstattet", "ausgezahlt", "wird auf das konto", "überwiesen", "berechnung", "leistungsbetrag", "die zahlung haben wir", "leistungsauftrag")):
            return "insurance_refund", "refund"

    # Pharmacy / Medical prescription (word boundary avoids matching e.g. 'Apotheker- und Ärztebank')
    if re.search(
        r"\b(?:rezept|verordnung|privatrezept|ordonnance|apothekes?|pharmacie|rezeptdruck|gesamt-brutto|arzneimittel)\b|\bpzn\s*\d{6,8}\b|\brp\.(?:\s|\()",
        blob,
    ):
        invoice_markers = (
            "rechnung", "rechnungsnummer", "rechnungs-nr", "rechnungsbetrag", "endabrechnung",
            "honorar", "krankenhaus", "uniklinik", "zahlungsaufforderung", "fällig", "iban",
        )
        if not any(k in blob for k in invoice_markers):
            return "prescription", "already_paid"

    # Invoice / Endabrechnung
    if any(k in blob for k in ("rechnung", "endabrechnung", "honorar", "invoice", "facture", "zahlungsaufforderung", "fällig")):
        direct_debit_terms = (
            "bereits bezahlt", "dankend erhalten", "lastschrift", "einzugsermächtigung",
            "sepa-basislastschrift", "sepa-lastschrift", "abbuchung", "abgebucht",
            "domiciliation", "prélèvement", "prelevement", "direct debit",
            "already paid", "paid", "payé",
        )
        if any(k in blob for k in direct_debit_terms) or re.search(
            r"\bvon\s+ihrem\s+konto\s+(?:eingezogen|abgebucht)\b|\bwird\b.{0,140}\b(?:eingezogen|abgebucht)\b",
            blob,
        ):
            return "invoice", "already_paid"
        return "invoice", "unpaid"

    if any(k in blob for k in ("bestellbestätigung", "auftragsbestätigung", "order confirmation")):
        return "confirmation", "not_applicable"

    if any(k in blob for k in ("bestellung", "purchase order", "lieferschein")):
        return "order", "not_applicable"

    return "letter", "not_applicable"


GENERIC_SENDER_WORDS = {
    "gmbh", "mbh", "ag", "kg", "ohg", "gbr", "ug", "ev", "e.v", "inc", "ltd", "sarl",
    "sprl", "srl", "nv", "bv", "rechts", "öffentlichen", "oeffentlichen", "stadt",
    "land", "kreis", "kasse", "ambulant", "stationär", "rechnung", "endrechnung",
    "endabrechnung", "praxis", "klinik", "krankenhaus", "nrw", "aachen", "brüssel",
    "kelmis", "belgien", "deutschland",
}


def load_verified_sender_profiles(conn: sqlite3.Connection) -> dict:
    """Build IBAN -> sender_name, pharmacy_ik -> sender_name, and sender_name maps from verified docs."""
    rows = conn.execute(
        """
        SELECT sender_name, iban, pharmacy_ik
        FROM documents
        WHERE review_status = 'verified'
          AND sender_name IS NOT NULL
          AND TRIM(sender_name) != ''
        ORDER BY reviewed_at DESC, id DESC
        """
    ).fetchall()

    iban_to_senders: dict[str, Counter[str]] = {}
    ik_to_senders: dict[str, Counter[str]] = {}
    sender_counts: Counter[str] = Counter()

    for r in rows:
        name = str(r["sender_name"]).strip()
        if not name:
            continue
        sender_counts[name] += 1
        clean_iban = ingest_docs.extract_valid_iban(r["iban"] or "")
        if clean_iban:
            iban_to_senders.setdefault(clean_iban, Counter())[name] += 1
        ik = str(r["pharmacy_ik"] or "").strip()
        if ik:
            ik_to_senders.setdefault(ik, Counter())[name] += 1

    return {"iban_to_senders": iban_to_senders, "ik_to_senders": ik_to_senders, "sender_counts": sender_counts}


def infer_sender_from_verified(
    raw_text: str,
    candidate_ibans: list[str],
    profiles: dict,
    pharmacy_ik: str | None = None,
) -> tuple[str | None, str | None]:
    """Infer sender_name from verified IBAN or pharmacy_ik history first, then verified sender phrases."""
    iban_to_senders: dict[str, Counter[str]] = profiles.get("iban_to_senders", {})
    for iban in candidate_ibans:
        counts = iban_to_senders.get(iban)
        if counts:
            return counts.most_common(1)[0][0], f"iban:{iban}"

    if pharmacy_ik:
        ik_counts = profiles.get("ik_to_senders", {}).get(pharmacy_ik)
        if ik_counts:
            return ik_counts.most_common(1)[0][0], f"pharmacy_ik:{pharmacy_ik}"

    text_lower = (raw_text or "").lower()
    if not text_lower:
        return None, None
    head_lower = "\n".join(text_lower.splitlines()[:20])

    # Explicit LBV / Beihilfe letterhead takes precedence over payment-footer entities like Landeshauptkasse NRW
    if re.search(r"landesamt\s+f(?:ü|u|ti)r\s+besoldung\s+und\s+versorgung|\blbv\s+nrw\b|beihilfe-?nr\.?", head_lower):
        for name in profiles.get("sender_counts", Counter()):
            if "lbv" in name.lower() or "besoldung" in name.lower():
                return name, "sender_head_lbv"
        return "LBV NRW", "heuristic_lbv"

    sender_counts: Counter[str] = profiles.get("sender_counts", Counter())
    phrase_matches: list[tuple[int, int, str]] = []
    for search_zone, tag in ((head_lower, "sender_head"), (text_lower, "sender_phrase")):
        for name, freq in sender_counts.items():
            if len(name) < 4:
                continue
            if re.search(rf"(?<!\w){re.escape(name.lower())}(?!\w)", search_zone):
                phrase_matches.append((len(name), freq, name))
        if phrase_matches:
            phrase_matches.sort(reverse=True)
            return phrase_matches[0][2], tag

    # Fallback: match distinctive brand tokens unique to a single sender (or shared prefix cluster)
    token_to_senders: dict[str, Counter[str]] = {}
    for name, freq in sender_counts.items():
        words = [
            w for w in re.findall(r"[a-zäöüßéèêàâîôûç]{4,}", name.lower())
            if w not in GENERIC_SENDER_WORDS
        ]
        for w in set(words):
            if len(w) >= 5:
                token_to_senders.setdefault(w, Counter())[name] += freq

    matched_senders: Counter[str] = Counter()
    for token, names_counter in token_to_senders.items():
        if re.search(rf"(?<!\w){re.escape(token)}(?!\w)", text_lower):
            top_name, top_freq = names_counter.most_common(1)[0]
            matched_senders[top_name] += top_freq

    if matched_senders:
        return matched_senders.most_common(1)[0][0], "sender_token"
    return None, None


def _clean_sender_candidate(line: str) -> str:
    """Trim prefixes (Kontoinhaber:) and trailing two-column OCR text from a sender line."""
    s = line.strip()
    s = re.sub(r"^(?:Kontoinhaber|Empfänger|Zahlungsempfänger|Begünstigter)\s*:\s*", "", s, flags=re.IGNORECASE).strip()
    s = re.split(r"\s+(?:Bank\s*:|BIC\b|IBAN\b|\|)", s, maxsplit=1)[0]
    s = re.split(r"\s+[-–]\s+\d{4,5}\b", s, maxsplit=1)[0]
    s = re.sub(r"[^A-Za-z0-9äöüÄÖÜßéèêàâîôûç.&/\- ]+$", "", s).strip()
    # Drop trailing short OCR garbage tokens like 'Pe ge ea' after legal suffixes or spaces
    s = re.sub(r"\b(GbR|GmbH|AG|KG|OHG|mbH)\b(?:\s+[A-Za-z]{1,2}){1,}$", r"\1", s).strip()
    s = re.sub(r"(?:\s+[a-z]{1,2}){2,}$", "", s).strip()
    return s


def infer_sender_heuristic(raw_text: str) -> tuple[str | None, str | None]:
    """Conservative fallback heuristic for unseen senders (bank section or top letterhead)."""
    lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]
    if not lines:
        return None, None

    skip_words = (
        "bank", "sparkasse", "apotheker-", "ärztebank", "arztebank", "iban", "bic",
        "swift", "kto", "blz", "kontonummer", "tholen", "helmüs", "helmus", "helmius",
        "hergenrath", "kelmis", "patient", "telefon", "telefax", "iso 9001", "tüv",
        "rechnung", "rechn.", "datum", "seite", "geboren", "unterschrift",
    )

    # 1. Line directly below Kontoverbindung / Zahlungsempfänger / Empfänger
    for idx, ln in enumerate(lines):
        if re.match(r"^(?:kontoverbindung|bankverbindung|zahlungsempfänger|empfänger|begünstigter)\s*:", ln.lower()):
            for off in (1, 2):
                if idx + off >= len(lines):
                    break
                cand = _clean_sender_candidate(lines[idx + off])
                low = cand.lower()
                if 4 <= len(cand) <= 75 and sum(ch.isalpha() for ch in cand) >= 4:
                    if not any(w in low for w in skip_words):
                        return cand, "heuristic_bank_block"

    # 2. Pharmacy stamp on prescriptions (e.g. 'pkvd Habshuraer Apothekes 62064 Aachen')
    for ln in lines:
        if "apotheker" in ln.lower() or "ärztebank" in ln.lower() or "arztebank" in ln.lower():
            continue
        m_pharm = re.search(r"(?:\bpkv\S*\s+|\bpky\S*\s+)?([A-ZÄÖÜ][A-Za-zäöüÄÖÜß.\- ]{2,40}Apotheke)s?\b", ln, re.IGNORECASE)
        if m_pharm:
            cand = re.sub(r"^(?:pkv|pky|pkvd)\S*\s+", "", m_pharm.group(1), flags=re.IGNORECASE).strip()
            return cand, "heuristic_pharmacy"

    # 3. Top letterhead lines with legal suffixes or medical/lab prefixes
    top_lines = lines[:30]
    for pattern, tag in (
        (r"\b(?:GmbH|GbR|AG|KG|OHG|mbH|e\.V\.|SARL|SPRL|SRL)(?!\w)", "heuristic_legal"),
        (r"\b(?:Dr\.?\s+med\.?|Dres\.?|MVZ|Klinikum|Krankenhaus|Hospital|Uniklinik|Labor)(?!\w)", "heuristic_medical"),
    ):
        for ln in top_lines:
            cand = _clean_sender_candidate(ln)
            low = cand.lower()
            if 4 <= len(cand) <= 75 and sum(ch.isalpha() for ch in cand) >= 4:
                if any(w in low for w in skip_words):
                    continue
                if re.search(pattern, cand):
                    return cand, tag

    return None, None


def extract_on_behalf_of(raw_text: str) -> str | None:
    """Extract treating doctor/practice when billed by a PVS/service provider or lab."""
    text = raw_text or ""
    m = re.search(
        r"(?:Rechnungserstellung\s+erfolgt\s+|Abrechnung\s+)?im\s+Auftrag\s+von\s*[:\-]?\s*\n?\s*([^\n]{3,80})",
        text,
        re.IGNORECASE,
    )
    if m:
        cand = _clean_sender_candidate(m.group(1))
        if len(cand) >= 4 and not re.match(r"^(?:die|der|das|frau|herr)$", cand.lower()):
            return cand

    m2 = re.search(
        r"Die\s+(?:ü|ue|u|ti)ber\s+([^/\n]{4,70}?)\s*(?:/|\bin\s+Ihrem\s+Namen\b)",
        text,
        re.IGNORECASE,
    )
    if m2:
        cand = _clean_sender_candidate(m2.group(1))
        if len(cand) >= 4:
            return cand
    return None


def extract_prescription_meta(raw_text: str) -> tuple[str | None, str | None]:
    """Extract pharmacy IK number (+4108746+) and Arzneimittel/PZN items from German prescriptions."""
    text = raw_text or ""
    ik_m = re.search(r"\+(\d{6,9})\+", text)
    pharmacy_ik = ik_m.group(1) if ik_m else None

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    items: list[str] = []
    seen_pzn: set[str] = set()
    skip_rx = (
        "betriebsst", "arzt-nr", "datum", "rp.", "leerräume", "leerraume", "versicherten",
        "hilfsmittel", "arzneimittel", "faktor", "taxe", "personennummer", "****", "apotheke",
        "delonge", "trierer", "aachen", "bsnr", "lanr", "allgemeinmedizin", "tel", "praxis",
    )
    for idx, ln in enumerate(lines):
        for pzn_m in re.finditer(r"\bP[Z2]N\s*([0-9]{7,8})\b", ln, re.IGNORECASE):
            pzn = f"PZN{pzn_m.group(1)}"
            if pzn in seen_pzn:
                continue
            seen_pzn.add(pzn)
            label = None
            for back in (1, 2):
                if idx - back < 0:
                    break
                prev = re.sub(r"^[^A-Za-z0-9ÄÖÜäöü]+|^(?:ie|ia|ij|ee|re|im|am|at|ut|aut|idem)\s+", "", lines[idx - back], flags=re.IGNORECASE).strip()
                prev = re.sub(r"^idem\s+", "", prev, flags=re.IGNORECASE).strip()
                prev = re.sub(r"\s+(?:[A-Z]{1,3}|heen|a)\s+[A-Za-z]{1,4}$", "", prev).strip()
                prev_low = prev.lower()
                if 4 <= len(prev) <= 68 and not any(sw in prev_low for sw in skip_rx) and not re.search(r"\bp[z2]n\b", prev_low):
                    label = prev[:58]
                    break
            items.append(f"{pzn} ({label})" if label else pzn)

    rx_items = ", ".join(items) if items else None
    return pharmacy_ik, rx_items


def build_text_excerpt(raw_text: str, max_chars: int = 2500) -> str:
    """Keep header and footer of long OCR text so sender, date, IBAN, and totals fit in fewer tokens."""
    text = (raw_text or "").strip()
    if len(text) <= max_chars:
        return text
    head_len = int(max_chars * 0.64)
    tail_len = max_chars - head_len
    return f"{text[:head_len]}\n[...]\n{text[-tail_len:]}"


def _render_pdf_page_b64(file_path: str | None, dpi: int = 160) -> str | None:
    """Render page 1 of a PDF to base64 PNG for multimodal Ollama vision models."""
    if not file_path or not Path(file_path).exists():
        return None
    try:
        import pymupdf

        with pymupdf.open(file_path) as pdf:
            if len(pdf) == 0:
                return None
            png_bytes = pdf[0].get_pixmap(dpi=dpi).tobytes("png")
            return base64.b64encode(png_bytes).decode("ascii")
    except Exception:
        return None


def classify_with_ollama(
    ollama_url: str,
    model: str,
    doc_row: sqlite3.Row,
    stats_result: dict,
    contexts: list[sqlite3.Row],
    timeout_sec: float = 420.0,
    max_chars: int = 2500,
    retries: int = 1,
) -> dict | None:
    """Stage B: Ask local Ollama model for structured JSON classification & metadata extraction."""
    ctx_list_str = "\n".join(
        f"- {c['name']}: {c['description']}" for c in contexts
    )
    text_excerpt = build_text_excerpt(doc_row["raw_text"] or "", max_chars=max_chars)
    img_b64 = (
        _render_pdf_page_b64(doc_row.get("file_path"), dpi=160)
        if doc_row.get("doc_type") == "prescription"
        else None
    )
    vision_note = (
        "\n- This is a scanned German blue Privatrezept (image attached). Read directly from the image:\n"
        "  * 'Gesamt-Brutto' (top-right box, e.g. 55,72) -> total_amount\n"
        "  * 'Apotheken-Nummer' (top-right +...+ e.g. 4109850) -> pharmacy_ik\n"
        "  * Pharmacy name/address (bottom-left PKV line / stamp) -> sender_name\n"
        "  * Prescribing doctor name (bottom-right Arztstempel) -> on_behalf_of\n"
        "  * Each dispensed PZN from 'Arzneimittel-Nr.' (right) + medication name (left) + Taxe price in EUR -> rx_items (e.g. 'PZN12572026 (Olmesartan 10mg, 19.84 EUR), ...')"
        if img_b64
        else ""
    )

    prompt = f"""You are a precise document indexing assistant for a household in Belgium/Germany (languages: German, English, French).
Analyze the document metadata and OCR text below and return ONLY a single valid JSON object with these exact keys:
- "context_name": one of [{", ".join(f'"{c["name"]}"' for c in contexts)}]
- "doc_type": one of ["invoice", "prescription", "insurance_refund", "order", "confirmation", "letter", "other"]
- "payment_status": one of ["unpaid", "already_paid", "refund", "not_applicable", "unknown"]
- "sender_name": concise name of the issuing organization/company (e.g. "Uniklinik RWTH Aachen" or "PVS rhein-ruhr GmbH"), or null
- "on_behalf_of": treating/prescribing doctor or hospital if billed by a billing service provider or on a prescription (e.g. "Weeda Rahmaty-Delonge"), or null
- "pharmacy_ik": pharmacy IK number from prescription top-right stamp (+...+), or null
- "rx_items": concise medication/PZN summary if prescription (e.g. "PZN20166116 (Flucelvax)"), or null
- "doc_date": primary document/invoice issue date in YYYY-MM-DD format, or null
- "reference_number": invoice number, Fallnummer, Buchungszeichen, or Belgian +++XXX/XXXX/XXXXX+++ reference, or null
- "total_amount": final payable or refund amount as a positive float (e.g. 760.18), or null
- "iban": recipient IBAN without spaces (e.g. "DE79390800050203309400"), or null
- "confidence": float between 0.0 and 1.0
- "reason": 1 short sentence explaining the classification

Rules:
- Medical/hospital/doctor/pharmacy bills and health insurance letters belong to "Medical_Health".
- If an invoice asks to transfer money to an IBAN and is not marked paid/direct-debit, payment_status is "unpaid".
- Statistical pre-scorer top candidate: {stats_result['top_context_name']} (matched terms: {stats_result['matched_terms']}).{vision_note}

Available Contexts:
{ctx_list_str}

Document Filename: {doc_row['file_name']}
Regex Pre-Extracted Hints: date={doc_row['doc_date']}, amount={doc_row['total_amount']}, iban={doc_row['iban']}, ref={doc_row['reference_number']}

OCR Text:
\"\"\"
{text_excerpt}
\"\"\"
"""

    req_obj: dict = {
        "model": model,
        "prompt": prompt,
        "format": "json",
        "stream": False,
        "think": False,
        "keep_alive": "15m",
        "options": {"temperature": 0.1, "num_predict": 512, "num_ctx": 4096},
    }
    if img_b64:
        req_obj["images"] = [img_b64]
    payload = json.dumps(req_obj).encode("utf-8")

    attempts = max(1, retries + 1)
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(
            ollama_url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
                parsed = json.loads(raw.get("response", "{}"))
                if isinstance(parsed, dict):
                    return parsed
                raise ValueError("Ollama returned non-object JSON")
        except Exception as exc:
            if attempt < attempts:
                print(f"    [WARN] Ollama attempt {attempt}/{attempts} failed ({exc}); retrying...")
                time.sleep(2.0)
            else:
                print(f"    [WARN] Ollama call failed ({exc}); falling back to statistical/rule classifier.")
    return None


def classify_documents(
    db_path: Path,
    doc_id: int | None = None,
    only_unclassified: bool = True,
    use_llm: bool = True,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    ollama_model: str = DEFAULT_OLLAMA_MODEL,
    timeout_sec: float = 420.0,
    max_chars: int = 2500,
    retries: int = 1,
    dry_run: bool = False,
) -> None:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    run_id = str(uuid.uuid4())

    try:
        contexts = conn.execute(
            "SELECT id, name, description, keywords_seed FROM contexts WHERE active = 1"
        ).fetchall()
        ctx_by_name = {c["name"]: c["id"] for c in contexts}
        sender_profiles = load_verified_sender_profiles(conn)

        active_model = detect_ollama_model(ollama_url, ollama_model) if use_llm else None
        if use_llm and not active_model and ollama_url == DEFAULT_OLLAMA_URL:
            fb_model = detect_ollama_model(FALLBACK_OLLAMA_URL, ollama_model)
            if fb_model:
                ollama_url = FALLBACK_OLLAMA_URL
                active_model = fb_model
        if use_llm:
            if active_model:
                print(f"Ollama available ({ollama_url}) -> using model '{active_model}'")
            else:
                print(f"Ollama not reachable ({ollama_url}) -> running Stage A (statistical + rules) only")

        if doc_id is not None:
            docs = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchall()
        elif only_unclassified:
            docs = conn.execute(
                "SELECT * FROM documents WHERE suggested_context_id IS NULL AND review_status = 'pending' ORDER BY id"
            ).fetchall()
        else:
            docs = conn.execute(
                "SELECT * FROM documents WHERE review_status != 'verified' ORDER BY id"
            ).fetchall()

        print(f"Found {len(docs)} document(s) to classify")

        for doc in docs:
            t0 = time.perf_counter()
            raw_text = doc["raw_text"] or ""
            signals = ingest_docs.extract_signals_and_tokens(raw_text)
            epc_qr = (
                ingest_docs.extract_epc_qr_from_pdf(Path(doc["file_path"]))
                if doc["file_path"]
                else None
            )
            stats_res = score_statistical(conn, doc["id"], raw_text)
            rule_doc_type, rule_pay_status = infer_doc_type_and_payment_rules(
                doc["file_name"], raw_text
            )

            chosen_ctx_id = stats_res["top_context_id"]
            chosen_ctx_name = stats_res["top_context_name"]
            confidence = stats_res["confidence"]
            source = "stats_nb"
            reason = f"Matched terms: {', '.join(stats_res['matched_terms']) or 'seed fallback'}"

            doc_type = rule_doc_type
            payment_status = rule_pay_status
            refresh_stage_a = (
                not use_llm
                and doc["review_status"] != "verified"
                and doc["suggestion_source"] in (None, "stats_nb")
            )
            doc_date = signals["doc_date"] if (refresh_stage_a and signals["doc_date"]) else (doc["doc_date"] or signals["doc_date"])
            reference_number = signals["reference_number"] if (refresh_stage_a and signals["reference_number"]) else (doc["reference_number"] or signals["reference_number"])
            total_amount = signals["total_amount"] if (refresh_stage_a and signals["total_amount"] is not None) else (doc["total_amount"] if doc["total_amount"] is not None else signals["total_amount"])
            existing_iban = doc["iban"] or ""
            iban = (
                existing_iban
                if ingest_docs.iban_mod97_valid(existing_iban)
                else (signals["iban"] or ingest_docs.extract_valid_iban(existing_iban))
            )

            sender_name = None if refresh_stage_a else doc["sender_name"]
            on_behalf_of = doc["on_behalf_of"] if "on_behalf_of" in doc.keys() else None
            if not on_behalf_of:
                on_behalf_of = extract_on_behalf_of(raw_text)

            det_ik, det_rx = extract_prescription_meta(raw_text)
            pharmacy_ik = det_ik if (refresh_stage_a and det_ik) else ((doc["pharmacy_ik"] if "pharmacy_ik" in doc.keys() else None) or det_ik)
            rx_items = det_rx if (refresh_stage_a and det_rx) else ((doc["rx_items"] if "rx_items" in doc.keys() else None) or det_rx)

            if epc_qr:
                doc_type = "invoice"
                payment_status = "already_paid" if rule_pay_status == "already_paid" else "unpaid"
                if epc_qr.get("sender_name"):
                    sender_name = epc_qr["sender_name"]
                if epc_qr.get("iban"):
                    iban = epc_qr["iban"]
                if epc_qr.get("amount") is not None:
                    total_amount = epc_qr["amount"]
                if epc_qr.get("reference"):
                    reference_number = epc_qr["reference"]
                if not doc_date and epc_qr.get("doc_date"):
                    doc_date = epc_qr["doc_date"]

                # Cross-check EPC QR against OCR-extracted IBAN and amount
                checks = []
                if epc_qr.get("iban") and signals["iban"]:
                    checks.append("IBAN match" if epc_qr["iban"] == signals["iban"] else f"IBAN OCR={signals['iban']}")
                if epc_qr.get("amount") is not None and signals["total_amount"] is not None:
                    checks.append(
                        "amount match"
                        if abs(epc_qr["amount"] - signals["total_amount"]) < 0.01
                        else f"amount OCR={signals['total_amount']}"
                    )
                reason += f" | EPC QR ({', '.join(checks) if checks else 'populated'})"

            debeka_meta = (
                ingest_docs.parse_debeka_leistungsmitteilung(
                    Path(doc["file_path"]) if doc["file_path"] else None, raw_text
                )
                if doc_type == "insurance_refund" or (
                    "debeka" in raw_text.lower() and "leistungsmitteilung" in re.sub(r"\s+", "", raw_text.lower())
                )
                else None
            )
            if debeka_meta:
                doc_type = "insurance_refund"
                payment_status = "refund"
                if debeka_meta.get("sender_name"):
                    sender_name = debeka_meta["sender_name"]
                if debeka_meta.get("doc_date"):
                    doc_date = debeka_meta["doc_date"]
                if debeka_meta.get("total_amount") is not None:
                    total_amount = debeka_meta["total_amount"]
                if debeka_meta.get("reference_number"):
                    reference_number = debeka_meta["reference_number"]
                reason += f" | Debeka ({len(debeka_meta.get('line_items') or [])} pos)"

            lbv_meta = (
                ingest_docs.parse_lbv_beihilfebescheid(
                    Path(doc["file_path"]) if doc["file_path"] else None,
                    raw_text,
                    file_name=doc["file_name"],
                )
                if not debeka_meta
                else None
            )
            if lbv_meta:
                doc_type = lbv_meta["doc_type"]
                payment_status = lbv_meta["payment_status"]
                if lbv_meta.get("sender_name"):
                    sender_name = lbv_meta["sender_name"]
                if lbv_meta.get("doc_date"):
                    doc_date = lbv_meta["doc_date"]
                if lbv_meta.get("total_amount") is not None:
                    total_amount = lbv_meta["total_amount"]
                if lbv_meta.get("reference_number"):
                    reference_number = lbv_meta["reference_number"]
                med_row = next((c for c in contexts if c["name"] == "Medical_Health"), None)
                if med_row:
                    stats_result["top_context_id"] = med_row["id"]
                    stats_result["top_context_name"] = med_row["name"]
                    stats_result["confidence"] = max(float(stats_result.get("confidence") or 0.0), 0.95)
                reason += f" | LBV Beihilfe ({len(lbv_meta.get('line_items') or [])} pos)"

            candidate_ibans = [x for x in ([iban] + signals["all_ibans"]) if x]
            if not sender_name:
                inferred_sender, sender_via = infer_sender_from_verified(
                    raw_text, candidate_ibans, sender_profiles, pharmacy_ik=pharmacy_ik
                )
                if not inferred_sender:
                    inferred_sender, sender_via = infer_sender_heuristic(raw_text)
                if inferred_sender:
                    sender_name = inferred_sender
                    reason += f" | sender={sender_via}"

            if active_model:
                hint_doc = dict(doc)
                hint_doc.update(
                    {
                        "doc_type": doc_type,
                        "doc_date": doc_date,
                        "total_amount": total_amount,
                        "iban": iban,
                        "reference_number": reference_number,
                        "sender_name": sender_name,
                    }
                )
                llm_res = classify_with_ollama(
                    ollama_url,
                    active_model,
                    hint_doc,
                    stats_res,
                    contexts,
                    timeout_sec=timeout_sec,
                    max_chars=max_chars,
                    retries=retries,
                )
                if llm_res:
                    llm_ctx = llm_res.get("context_name")
                    if llm_ctx in ctx_by_name:
                        chosen_ctx_id = ctx_by_name[llm_ctx]
                        chosen_ctx_name = llm_ctx
                    if llm_res.get("doc_type") in VALID_DOC_TYPES:
                        doc_type = llm_res["doc_type"]
                    if llm_res.get("payment_status") in VALID_PAYMENT_STATUSES:
                        payment_status = llm_res["payment_status"]
                    if llm_res.get("sender_name"):
                        sender_name = str(llm_res["sender_name"]).strip()
                    if llm_res.get("on_behalf_of"):
                        on_behalf_of = str(llm_res["on_behalf_of"]).strip()
                    if llm_res.get("pharmacy_ik"):
                        pharmacy_ik = str(llm_res["pharmacy_ik"]).strip()
                    if llm_res.get("rx_items"):
                        rx_items = str(llm_res["rx_items"]).strip()
                    if llm_res.get("doc_date") and re.match(r"^20\d{2}-\d{2}-\d{2}$", str(llm_res["doc_date"])):
                        doc_date = llm_res["doc_date"]
                    if llm_res.get("reference_number"):
                        reference_number = str(llm_res["reference_number"]).strip()
                    if isinstance(llm_res.get("total_amount"), (int, float)) and llm_res["total_amount"] > 0:
                        total_amount = float(llm_res["total_amount"])
                    if llm_res.get("iban"):
                        iban = re.sub(r"\s+", "", str(llm_res["iban"]).upper())
                    if isinstance(llm_res.get("confidence"), (int, float)):
                        confidence = round(max(0.0, min(1.0, float(llm_res["confidence"]))), 3)
                    if llm_res.get("reason"):
                        reason = str(llm_res["reason"]).strip()
                    source = f"hybrid_vision:{active_model}" if (doc_type == "prescription" and doc["file_path"]) else f"hybrid:{active_model}"

            elapsed_ms = int((time.perf_counter() - t0) * 1000)

            det_rec, det_split = batch_workflow.detect_recipient_and_split(
                doc["file_name"], raw_text, chosen_ctx_name
            )
            if debeka_meta and debeka_meta.get("recipient_person"):
                det_rec = debeka_meta["recipient_person"]
                det_split = None
            recipient_person = doc["recipient_person"] or det_rec
            split_rule = doc["split_rule"] or det_split

            if dry_run:
                print(
                    f"  [DRY-RUN] doc_id={doc['id']} ({doc['file_name']}) -> "
                    f"context={chosen_ctx_name} ({confidence:.2f}) | type={doc_type} | "
                    f"pay={payment_status} | sender={sender_name} | ref={reference_number} | amt={total_amount} | "
                    f"rec={recipient_person} ({split_rule})"
                )
                continue

            conn.execute(
                """
                UPDATE documents
                SET suggested_context_id = ?,
                    suggestion_confidence = ?,
                    suggestion_source = ?,
                    suggestion_reason = ?,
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
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    chosen_ctx_id,
                    confidence,
                    source,
                    reason,
                    doc_type,
                    payment_status,
                    sender_name,
                    doc_date,
                    reference_number,
                    total_amount,
                    iban,
                    recipient_person,
                    split_rule,
                    on_behalf_of,
                    pharmacy_ik,
                    rx_items,
                    doc["id"],
                ),
            )

            conn.execute(
                """
                INSERT INTO doc_workflow_log (run_id, doc_id, workflow_id, step_index, action, status, details_json, duration_ms)
                VALUES (?, ?, NULL, 0, 'classify_doc', 'success', ?, ?)
                """,
                (
                    run_id,
                    doc["id"],
                    json.dumps(
                        {
                            "context": chosen_ctx_name,
                            "confidence": confidence,
                            "source": source,
                            "doc_type": doc_type,
                            "payment_status": payment_status,
                            "sender_name": sender_name,
                            "reference_number": reference_number,
                            "total_amount": total_amount,
                            "epc_qr": bool(epc_qr),
                            "reason": reason,
                        },
                        ensure_ascii=False,
                    ),
                    elapsed_ms,
                ),
            )
            conn.commit()

            print(
                f"  [OK] doc_id={doc['id']} | {doc['file_name']}\n"
                f"       Context: {chosen_ctx_name} (conf={confidence:.2f}, src={source})\n"
                f"       Type: {doc_type} | Payment: {payment_status} | Sender: {sender_name}\n"
                f"       Date: {doc_date} | Ref: {reference_number} | Amount: {total_amount} EUR | IBAN: {iban}\n"
                f"       Reason: {reason} ({elapsed_ms} ms)"
            )
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Classify ingested documents and extract metadata")
    parser.add_argument("--db", default=DEFAULT_DB, help=f"SQLite DB path (default: {DEFAULT_DB})")
    parser.add_argument("--doc-id", type=int, default=None, help="Classify a specific doc_id")
    parser.add_argument("--all-unverified", action="store_true", help="Re-classify all non-verified documents")
    parser.add_argument("--no-llm", action="store_true", help="Use fast statistical + rule classifier only")
    parser.add_argument("--ollama-url", default=DEFAULT_OLLAMA_URL, help="Ollama generate endpoint")
    parser.add_argument("--model", default=DEFAULT_OLLAMA_MODEL, help=f"Preferred Ollama model (default: {DEFAULT_OLLAMA_MODEL})")
    parser.add_argument("--timeout", type=float, default=420.0, help="Ollama HTTP timeout in seconds (default: 420)")
    parser.add_argument("--max-chars", type=int, default=2500, help="Max OCR characters sent to Ollama (default: 2500)")
    parser.add_argument("--retries", type=int, default=1, help="Retries on Ollama timeout/error (default: 1)")
    parser.add_argument("--dry-run", action="store_true", help="Preview classification without DB writes")
    args = parser.parse_args()

    classify_documents(
        db_path=Path(args.db),
        doc_id=args.doc_id,
        only_unclassified=not args.all_unverified,
        use_llm=not args.no_llm,
        ollama_url=args.ollama_url,
        ollama_model=args.model,
        timeout_sec=args.timeout,
        max_chars=args.max_chars,
        retries=args.retries,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    main()
