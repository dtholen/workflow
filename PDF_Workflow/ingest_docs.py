#!/usr/bin/env python3
"""
Step 2: PDF Ingestion, Hybrid Native/OCR Text Extraction & Token Indexing
for Antigravity Project #2.
"""

import argparse
import base64
import hashlib
import io
import json
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import urllib.request
import uuid
from collections import Counter
from datetime import date, datetime
from pathlib import Path

DEFAULT_DB = "/home/dtholen/db/all_media.db"
DEFAULT_INPUT = f"/home/dtholen/archive/{datetime.now().year}/scans"
print (DEFAULT_INPUT)

STOPWORDS = {
    # German
    "der", "die", "das", "den", "dem", "des", "ein", "eine", "einer", "eines", "einem", "einen",
    "und", "oder", "aber", "als", "auch", "auf", "aus", "bei", "bis", "durch", "für", "gegen",
    "in", "mit", "nach", "ohne", "seit", "über", "um", "unter", "von", "vor", "während", "wegen",
    "zu", "zum", "zur", "ist", "sind", "war", "waren", "wird", "werden", "wurde", "wurden",
    "haben", "hat", "hatte", "ich", "sie", "wir", "ihr", "es", "sich", "nicht", "noch", "nur",
    "sehr", "bitte", "herr", "frau", "seite", "datum", "betrag", "eur", "euro", "summe", "gesamt",
    # English
    "the", "and", "for", "are", "but", "not", "you", "all", "can", "had", "her", "was", "one",
    "our", "out", "has", "his", "how", "its", "may", "new", "now", "old", "see", "two", "way",
    "who", "did", "get", "let", "put", "say", "she", "too", "use", "from", "with", "this", "that",
    "have", "will", "your", "page", "date", "total", "amount",
    # French (helpful for Belgian docs)
    "les", "des", "une", "dans", "pour", "par", "sur", "avec", "sans", "sous", "entre", "vers",
    "chez", "est", "sont", "ont", "aux", "cet", "cette", "ces", "mon", "ton", "son", "nos", "vos"
}

IBAN_RE = re.compile(r"\b([A-Z]{2}\d{2}(?:[ \t]?[A-Z0-9]{4}){2,7}(?:[ \t]?[A-Z0-9]{1,3})?)\b")
IBAN_COUNTRY_LENGTHS = {
    "AT": 20, "BE": 16, "CH": 21, "DE": 22, "DK": 18, "ES": 24,
    "FI": 18, "FR": 27, "GB": 22, "IE": 22, "IT": 27, "LU": 20,
    "NL": 18, "NO": 15, "PL": 28, "PT": 25, "SE": 24,
}
OGM_RE = re.compile(r"\+{3}\s*(\d{3}[/\s]?\d{4}[/\s]?\d{5})\s*\+{3}")
DATE_DMY_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(20\d{2})\b")
DATE_DMY_SHORT_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(2[0-9])\b")
DATE_PHARM_STAMP_RE = re.compile(r"(?:Bezugsdatum|\b|\s)(\d{2})(\d{2})(20\d{2}|2[0-9])\s*=?\s*(?:\||\+)")
DATE_ISO_RE = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
DATE_TEXT_MONTH_RE = re.compile(r"\b(\d{1,2})\.?\s+([A-Za-zäöüÄÖÜéèêàâîôûç]{3,12})\.?,?\s+(20\d{2})\b")
MONTH_NAME_MAP = {
    # German
    "januar": 1, "jän": 1, "jan": 1, "februar": 2, "feb": 2, "märz": 3, "maerz": 3, "mrz": 3,
    "april": 4, "apr": 4, "mai": 5, "juni": 6, "jun": 6, "juli": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9, "oktober": 10, "okt": 10,
    "november": 11, "nov": 11, "dezember": 12, "dez": 12,
    # French
    "janvier": 1, "janv": 1, "février": 2, "fevrier": 2, "févr": 2, "fevr": 2, "mars": 3,
    "avril": 4, "avr": 4, "juin": 6, "juillet": 7, "juil": 7, "août": 8, "aout": 8,
    "septembre": 9, "octobre": 10, "oct": 10, "novembre": 11,
    "décembre": 12, "decembre": 12, "déc": 12, "dec": 12,
    # English
    "january": 1, "february": 2, "march": 3, "may": 5, "june": 6, "july": 7,
    "october": 10, "december": 12,
}
AMOUNT_RE = re.compile(
    r"(?:EUR|€)?\s*([0-9]{1,3}(?:[.,][0-9]{3})*[.,][0-9]{2})\s*(?:EUR|€)?",
    re.IGNORECASE,
)
REF_RE = re.compile(
    r"(?:Rechnungs?(?:-?Nr\.?|nummer)|Rechn\.-?\s*Nr\.?|Beleg(?:-?Nr\.?)?|Antrags-?nummer|Beihilfe-?nummer|Bestell(?:-?Nr\.?)?|Invoice(?:\s*No\.?)?|Facture|Referenz|Ref\.?|Auftrag)\s*[:#]?\s*([A-Za-z0-9\-_]{2,20}(?:/\s?[A-Za-z0-9\-_]{2,20})+|[A-Za-z0-9\-/_]{3,30})",
    re.IGNORECASE,
)
WORD_RE = re.compile(r"\b[a-zA-ZäöüÄÖÜßéèêàâîôûç]{3,35}\b")


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def extract_text_native(pdf_path: Path) -> tuple[str, int]:
    """Try PyMuPDF (fitz) first, fallback to pypdf."""
    try:
        import fitz  # PyMuPDF

        doc = fitz.open(pdf_path)
        page_count = len(doc)
        texts = [page.get_text("text") or "" for page in doc]
        doc.close()
        return "\n".join(texts).strip(), page_count
    except ImportError:
        pass

    try:
        from pypdf import PdfReader

        reader = PdfReader(str(pdf_path))
        page_count = len(reader.pages)
        texts = [p.extract_text() or "" for p in reader.pages]
        return "\n".join(texts).strip(), page_count
    except ImportError as exc:
        raise RuntimeError("Neither PyMuPDF (fitz) nor pypdf is installed.") from exc


def _auto_orient_image(img_path: Path) -> None:
    """Use Tesseract OSD (--psm 0) to rotate sideways/upside-down scanned pages upright."""
    try:
        osd = subprocess.run(
            ["tesseract", str(img_path), "stdout", "--psm", "0"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        rot_m = re.search(r"Rotate:\s*(\d+)", osd.stdout)
        conf_m = re.search(r"Orientation confidence:\s*([0-9.]+)", osd.stdout)
        if not rot_m:
            return
        rot = int(rot_m.group(1))
        conf = float(conf_m.group(1)) if conf_m else 0.0
        if rot in (90, 180, 270) and conf >= 1.5:
            from PIL import Image

            with Image.open(img_path) as im:
                # Tesseract Rotate is clockwise; PIL rotate() is counter-clockwise
                im.rotate((360 - rot) % 360, expand=True).save(img_path)
    except Exception:
        pass


def extract_text_ocr(pdf_path: Path, lang: str = "deu+eng") -> tuple[str, int]:
    """Render PDF pages to PNG via pdftoppm or PyMuPDF and run tesseract CLI."""
    if not shutil.which("tesseract"):
        raise RuntimeError("tesseract binary not found in PATH.")

    ocr_pages: list[str] = []
    with tempfile.TemporaryDirectory(prefix="pdf_ocr_") as tmpdir:
        tmp = Path(tmpdir)
        page_images: list[Path] = []

        if shutil.which("pdftoppm"):
            prefix = tmp / "page"
            subprocess.run(
                ["pdftoppm", "-png", "-r", "250", str(pdf_path), str(prefix)],
                check=True,
                capture_output=True,
            )
            page_images = sorted(tmp.glob("page-*.png"))
        else:
            import fitz

            doc = fitz.open(pdf_path)
            for idx, page in enumerate(doc, start=1):
                pix = page.get_pixmap(dpi=250)
                img_path = tmp / f"page-{idx:03d}.png"
                pix.save(str(img_path))
                page_images.append(img_path)
            doc.close()

        for img_path in page_images:
            _auto_orient_image(img_path)
            res = subprocess.run(
                ["tesseract", str(img_path), "stdout", "-l", lang, "--psm", "6"],
                check=True,
                capture_output=True,
                text=True,
            )
            ocr_pages.append(res.stdout.strip())

    return "\n\n".join(ocr_pages).strip(), len(ocr_pages)


def extract_hybrid(pdf_path: Path, ocr_threshold: int = 50, ocr_lang: str = "deu+eng") -> dict:
    native_text, page_count = extract_text_native(pdf_path)
    alnum_count = sum(c.isalnum() for c in native_text)
    avg_chars = alnum_count / max(page_count, 1)

    if avg_chars >= ocr_threshold:
        return {
            "text": native_text,
            "page_count": page_count,
            "method": "native",
            "alnum_per_page": round(avg_chars, 1),
        }

    ocr_text, ocr_pages = extract_text_ocr(pdf_path, lang=ocr_lang)
    combined = ocr_text if len(ocr_text) >= len(native_text) else f"{native_text}\n{ocr_text}".strip()
    method = "ocr" if not native_text else "hybrid"
    return {
        "text": combined,
        "page_count": max(page_count, ocr_pages),
        "method": method,
        "alnum_per_page": round(sum(c.isalnum() for c in combined) / max(page_count, 1), 1),
    }


def parse_euro_amount(raw: str) -> float | None:
    cleaned = raw.strip()
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    try:
        val = float(cleaned)
        return val if 0.01 <= val <= 500000.0 else None
    except ValueError:
        return None


def iban_mod97_valid(iban: str) -> bool:
    """Validate IBAN format, country length (if known), and ISO 7064 mod-97 checksum."""
    compact = re.sub(r"\s+", "", (iban or "").upper())
    if not re.match(r"^[A-Z]{2}\d{2}[A-Z0-9]{11,30}$", compact):
        return False
    expected_len = IBAN_COUNTRY_LENGTHS.get(compact[:2])
    if expected_len is not None and len(compact) != expected_len:
        return False
    rearranged = compact[4:] + compact[:4]
    numeric = "".join(str(ord(ch) - 55) if ch.isalpha() else ch for ch in rearranged)
    return int(numeric) % 97 == 1


def extract_valid_iban(raw: str) -> str | None:
    """Return clean valid IBAN from raw candidate, trimming trailing BIC or extra text."""
    compact = re.sub(r"\s+", "", (raw or "").upper())
    if len(compact) < 15:
        return None
    expected_len = IBAN_COUNTRY_LENGTHS.get(compact[:2])
    if expected_len is not None and len(compact) >= expected_len:
        candidate = compact[:expected_len]
        if iban_mod97_valid(candidate):
            return candidate
        return None
    if iban_mod97_valid(compact):
        return compact
    # Fallback for unlisted countries: trim trailing space-separated groups (e.g. BIC)
    parts = (raw or "").upper().split()
    for end in range(len(parts) - 1, 2, -1):
        cand = "".join(parts[:end])
        if iban_mod97_valid(cand):
            return cand
    return None


def _valid_iso_date(year: int, month: int, day: int) -> str | None:
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _extract_dates_ordered(text: str) -> list[str]:
    dated_hits: list[tuple[int, str]] = []
    for match in DATE_DMY_RE.finditer(text):
        d, m, y = int(match.group(1)), int(match.group(2)), int(match.group(3))
        iso = _valid_iso_date(y, m, d)
        if iso:
            dated_hits.append((match.start(), iso))
    for match in DATE_DMY_SHORT_RE.finditer(text):
        d, m, yy = int(match.group(1)), int(match.group(2)), 2000 + int(match.group(3))
        iso = _valid_iso_date(yy, m, d)
        if iso:
            dated_hits.append((match.start(), iso))
    for match in DATE_PHARM_STAMP_RE.finditer(text):
        d, m, y_raw = int(match.group(1)), int(match.group(2)), match.group(3)
        y = int(y_raw) if len(y_raw) == 4 else (2000 + int(y_raw))
        iso = _valid_iso_date(y, m, d)
        if iso:
            dated_hits.append((match.start(), iso))
    for match in DATE_ISO_RE.finditer(text):
        y, m, d = int(match.group(1)), int(match.group(2)), int(match.group(3))
        iso = _valid_iso_date(y, m, d)
        if iso:
            dated_hits.append((match.start(), iso))
    for match in DATE_TEXT_MONTH_RE.finditer(text):
        d = int(match.group(1))
        month_num = MONTH_NAME_MAP.get(match.group(2).lower())
        y = int(match.group(3))
        if month_num:
            iso = _valid_iso_date(y, month_num, d)
            if iso:
                dated_hits.append((match.start(), iso))
    dated_hits.sort(key=lambda item: item[0])
    return [iso for _, iso in dated_hits]


def parse_epc_qr_payload(payload: str) -> dict | None:
    """Parse a SEPA EPC069-12 (GiroCode) QR payload starting with BCD\\n001|002."""
    if not payload:
        return None
    lines = payload.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if len(lines) < 7:
        return None
    if lines[0].strip() != "BCD" or lines[1].strip() not in ("001", "002"):
        return None
    if lines[3].strip() != "SCT":
        return None

    bic = lines[4].strip() if len(lines) > 4 else ""
    recipient = lines[5].strip() if len(lines) > 5 else ""
    iban = extract_valid_iban(lines[6].strip()) if len(lines) > 6 else None
    amt_raw = lines[7].strip() if len(lines) > 7 else ""
    amount: float | None = None
    amt_match = re.match(r"^EUR\s*([0-9]+(?:\.[0-9]{1,2})?)$", amt_raw, re.IGNORECASE)
    if amt_match:
        val = float(amt_match.group(1))
        if 0.01 <= val <= 500000.0:
            amount = val

    structured_ref = lines[9].strip() if len(lines) > 9 else ""
    remittance_text = lines[10].strip() if len(lines) > 10 else ""
    reference: str | None = None
    if structured_ref:
        ogm_m = OGM_RE.search(structured_ref)
        if ogm_m:
            digits = re.sub(r"\D", "", ogm_m.group(1))
            reference = f"+++{digits[:3]}/{digits[3:7]}/{digits[7:]}+++" if len(digits) == 12 else structured_ref
        else:
            reference = structured_ref
    elif remittance_text:
        ogm_m = OGM_RE.search(remittance_text)
        ref_m = REF_RE.search(remittance_text)
        if ogm_m:
            digits = re.sub(r"\D", "", ogm_m.group(1))
            reference = f"+++{digits[:3]}/{digits[3:7]}/{digits[7:]}+++" if len(digits) == 12 else remittance_text
        elif ref_m:
            reference = ref_m.group(1).strip(".,;:")
        else:
            reference = remittance_text[:80]

    epc_dates = _extract_dates_ordered(remittance_text)
    return {
        "version": lines[1].strip(),
        "bic": bic or None,
        "sender_name": recipient or None,
        "iban": iban,
        "amount": amount,
        "reference": reference,
        "remittance_text": remittance_text or None,
        "doc_date": epc_dates[0] if epc_dates else None,
        "raw_payload": payload,
    }


def extract_epc_qr_from_pdf(pdf_path: Path, max_pages: int = 3) -> dict | None:
    """Scan up to max_pages of pdf_path for a SEPA EPC069-12 (GiroCode) QR code."""
    if not pdf_path.exists():
        return None
    try:
        import pymupdf
        import zxingcpp
        from PIL import Image
    except ImportError:
        return None

    try:
        doc = pymupdf.open(str(pdf_path))
    except Exception:
        return None

    try:
        limit = min(max_pages, len(doc))
        for page_idx in range(limit):
            page = doc[page_idx]
            for dpi in (200, 300):
                pix = page.get_pixmap(dpi=dpi)
                img = Image.open(io.BytesIO(pix.tobytes("png")))
                barcodes = zxingcpp.read_barcodes(img)
                for b in barcodes:
                    if b.format.name == "QRCode":
                        parsed = parse_epc_qr_payload(b.text)
                        if parsed:
                            parsed["page"] = page_idx + 1
                            return parsed
                if any(b.format.name == "QRCode" for b in barcodes):
                    break
    except Exception:
        return None
    finally:
        doc.close()
    return None


def _parse_de_num(val: str) -> float | None:
    s = re.sub(r"[^\d,.-]", "", (val or "").strip())
    if not s:
        return None
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return round(float(s), 2)
    except ValueError:
        return None


def _de_date_to_iso(val: str) -> str | None:
    m = re.match(r"^(\d{2})\.(\d{2})\.(\d{4})$", (val or "").strip())
    if not m:
        return None
    return _valid_iso_date(int(m.group(3)), int(m.group(2)), int(m.group(1)))


def _parse_debeka_hinweise(text: str) -> dict[str, str]:
    """Extract numbered footnote explanations from Debeka's 'Erläuterung der Hinweise' section."""
    hinweise: dict[str, str] = {}
    if not text:
        return hinweise
    m = re.search(r"Erl[äa]uterung\s+der\s+Hinweise\s*\n(.*)", text, flags=re.IGNORECASE | re.DOTALL)
    if not m:
        return hinweise
    cur_key: str | None = None
    cur_lines: list[str] = []
    for raw_line in m.group(1).splitlines():
        line = raw_line.strip()
        if not line:
            continue
        low = line.lower()
        if (
            low.startswith("mit freundlichen")
            or low.startswith("aus datenschutzrechtlichen")
            or re.match(r"^seite\s+\d+\s+von\s+\d+$", low)
        ):
            break
        m_num = re.match(r"^(\d+)\.$", line)
        if m_num:
            if cur_key is not None and cur_lines:
                hinweise[cur_key] = " ".join(cur_lines).strip()
            cur_key = m_num.group(1)
            cur_lines = []
        elif cur_key is not None:
            m_inline = re.match(r"^(\d+)\.\s+(.+)$", line)
            if m_inline:
                if cur_lines:
                    hinweise[cur_key] = " ".join(cur_lines).strip()
                cur_key = m_inline.group(1)
                cur_lines = [m_inline.group(2).strip()]
            else:
                cur_lines.append(line)
    if cur_key is not None and cur_lines:
        hinweise[cur_key] = " ".join(cur_lines).strip()
    return hinweise


def is_debeka_selbstbehalt_fulfilled(text: str) -> bool:
    """Return True when Debeka text states the calendar-year Selbstbehalt is already fulfilled."""
    if not text:
        return False
    return bool(
        re.search(
            r"selbstbehalt.{0,90}(?:bereits\s+)?erf[üu]llt",
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )
    )


def parse_debeka_leistungsmitteilung(pdf_path: Path | None, raw_text: str | None = None) -> dict | None:
    """
    Parse a Debeka Gesundheit Leistungsmitteilung PDF using PyMuPDF word coordinates
    so empty cells (e.g. unpaid items with only Kürzung) never shift columns.
    """
    text = raw_text or ""
    if pdf_path and pdf_path.exists() and not text:
        try:
            import pymupdf

            with pymupdf.open(str(pdf_path)) as doc:
                text = "\n".join(p.get_text("text") or "" for p in doc)
        except Exception:
            text = ""
    low = text.lower()
    compact = re.sub(r"\s+", "", low)
    if "debeka" not in compact or "leistungsmitteilung" not in compact:
        return None

    # Letter date right above "369 / L-KV"
    doc_date = None
    m_hdr = re.search(r"Service-Nr\.\s*[\d.]+\s+(\d{2}\.\d{2}\.\d{4})", text)
    if m_hdr:
        doc_date = _de_date_to_iso(m_hdr.group(1))

    filing_date = None
    m_fil = re.search(r"speicherten\s+wir\s+am\s+(\d{2}\.\d{2}\.\d{4})", text, flags=re.IGNORECASE)
    if m_fil:
        filing_date = _de_date_to_iso(m_fil.group(1))

    line_items: list[dict] = []
    persons_seen: list[str] = []
    payout_amount: float | None = None
    gesamtsumme_payout: float | None = None

    if pdf_path and pdf_path.exists():
        import pymupdf

        with pymupdf.open(str(pdf_path)) as doc:
                current_person: str | None = None
                in_table = False
                in_payout = False
                for page in doc:
                    words = page.get_text("words") or []
                    # Cluster words into visual lines (~2.5pt vertical tolerance)
                    rows_by_y: dict[int, list[tuple[float, str]]] = {}
                    for w in words:
                        yk = round(w[1] / 2.5)
                        rows_by_y.setdefault(yk, []).append((w[0], w[4]))

                    for yk in sorted(rows_by_y):
                        row_words = sorted(rows_by_y[yk], key=lambda x: x[0])
                        row_text = " ".join(w[1] for w in row_words).strip()
                        rlow = row_text.lower()

                        if "die zahlung haben wir" in rlow:
                            in_table = False
                            in_payout = True
                            continue
                        if in_payout:
                            if "aus datenschutzrechtlichen" in rlow or "mit freundlichen" in rlow:
                                in_payout = False
                                continue
                            # Payout row: Betrag (EUR) sits around x=304..372 (or first decimal on line)
                            amt_cands = [_parse_de_num(t) for x, t in row_words if 295 <= x <= 385 and re.match(r"^\d[\d.]*,\d{2}$", t)]
                            if amt_cands and amt_cands[0] is not None:
                                payout_amount = amt_cands[0]
                            continue

                        if "erlauterung" in rlow or "erläuterung" in rlow:
                            in_table = False
                            continue

                        # Section person header right above Kostenart table
                        if re.fullmatch(r"Dieter\s+Tholen", row_text):
                            current_person = "Dieter"
                            if "Dieter" not in persons_seen:
                                persons_seen.append("Dieter")
                            continue
                        if re.fullmatch(r"Andrea\s+Tholen", row_text):
                            current_person = "Andrea"
                            if "Andrea" not in persons_seen:
                                persons_seen.append("Andrea")
                            continue

                        if "kostenart" in rlow and "rechnungs-" in rlow:
                            in_table = True
                            continue
                        if not in_table:
                            continue
                        if rlow.startswith("zwischensumme"):
                            in_table = False
                            continue
                        if rlow.startswith("gesamtsumme"):
                            in_table = False
                            g_cands = [_parse_de_num(t) for x, t in row_words if 300 <= x < 375 and re.match(r"^\d[\d.]*,\d{2}$", t)]
                            if g_cands and g_cands[0] is not None:
                                gesamtsumme_payout = g_cands[0]
                            elif gesamtsumme_payout is None:
                                gesamtsumme_payout = 0.0
                            continue

                        # Bucket row tokens by Debeka table column x0 coordinates
                        kostenart_parts = []
                        rech_val = None
                        datum_val = None
                        leist_val = None
                        tarif_parts = []
                        kuerz_val = None
                        hinweis_parts = []
                        for x, tok in row_words:
                            if x < 165:
                                kostenart_parts.append(tok)
                            elif 165 <= x < 228:
                                v = _parse_de_num(tok)
                                if v is not None:
                                    rech_val = v
                            elif 228 <= x < 304:
                                d = _de_date_to_iso(tok)
                                if d:
                                    datum_val = d
                            elif 304 <= x < 372:
                                v = _parse_de_num(tok)
                                if v is not None:
                                    leist_val = v
                            elif 372 <= x < 445:
                                tarif_parts.append(tok)
                            elif 445 <= x < 508:
                                v = _parse_de_num(tok)
                                if v is not None:
                                    kuerz_val = v
                            else:
                                hinweis_parts.append(tok)

                        if rech_val is not None and (
                            datum_val is not None
                            or "keine erstattung" in " ".join(kostenart_parts).lower()
                            or hinweis_parts
                        ):
                            line_items.append(
                                {
                                    "person": current_person or "Dieter",
                                    "kostenart": " ".join(kostenart_parts).strip() or "—",
                                    "rechnungsbetrag": rech_val,
                                    "behandlungsdatum": datum_val,
                                    "leistungsbetrag": leist_val if leist_val is not None else 0.0,
                                    "tarif": " ".join(tarif_parts).strip(),
                                    "kuerzung": kuerz_val if kuerz_val is not None else 0.0,
                                    "hinweis": " ".join(hinweis_parts).strip(),
                                }
                            )
                        elif (
                            rech_val is None
                            and datum_val is None
                            and leist_val is not None
                            and tarif_parts
                            and line_items
                        ):
                            prev = line_items[-1]
                            prev["leistungsbetrag"] = round((prev.get("leistungsbetrag") or 0.0) + leist_val, 2)
                            extra_tarif = " ".join(tarif_parts).strip()
                            if extra_tarif:
                                prev["tarif"] = f"{prev['tarif']}+{extra_tarif}" if prev.get("tarif") else extra_tarif
                            if kuerz_val is not None:
                                prev["kuerzung"] = round((prev.get("kuerzung") or 0.0) + kuerz_val, 2)
                            if hinweis_parts:
                                extra_h = " ".join(hinweis_parts).strip()
                                prev["hinweis"] = f"{prev['hinweis']} {extra_h}".strip() if prev.get("hinweis") else extra_h

    if payout_amount is None:
        payout_amount = gesamtsumme_payout
    if payout_amount is None and line_items:
        payout_amount = round(sum(it["leistungsbetrag"] for it in line_items), 2)

    if line_items:
        item_persons = list(dict.fromkeys(it["person"] for it in line_items if it.get("person")))
        rec_person = " & ".join(item_persons) if len(item_persons) > 1 else (item_persons[0] if item_persons else None)
    else:
        rec_person = " & ".join(persons_seen) if len(persons_seen) > 1 else (persons_seen[0] if persons_seen else None)
    ref_parts = []
    if filing_date:
        ref_parts.append(f"LA {filing_date}")
    if doc_date:
        ref_parts.append(doc_date)

    hinweise_map = _parse_debeka_hinweise(text)
    selbstbehalt_flag = is_debeka_selbstbehalt_fulfilled(text) or any(
        is_debeka_selbstbehalt_fulfilled(v) for v in hinweise_map.values()
    )

    return {
        "sender_name": "Debeka Krankenversicherungsverein a. G.",
        "doc_date": doc_date or filing_date,
        "filing_date": filing_date,
        "total_amount": payout_amount,
        "recipient_person": rec_person,
        "reference_number": " / ".join(ref_parts) if ref_parts else None,
        "hinweise": hinweise_map,
        "selbstbehalt_fulfilled": selbstbehalt_flag,
        "line_items": line_items,
    }


def _coerce_float(val) -> float | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return round(float(val), 2)
    return _parse_de_num(str(val))


def _coerce_iso_date(val) -> str | None:
    if not val:
        return None
    s = str(val).strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        y, m, d = map(int, s.split("-"))
        return _valid_iso_date(y, m, d)
    return _de_date_to_iso(s)


def _parse_lbv_calc_native(pdf_path: Path) -> list[dict]:
    """Parse upright native-text LBV Berechnung table via PyMuPDF word coordinates."""
    import pymupdf

    items: list[dict] = []
    with pymupdf.open(str(pdf_path)) as doc:
        for page in doc:
            words = page.get_text("words") or []
            if not words:
                continue
            rows_by_y: dict[int, list[tuple[float, str]]] = {}
            for w in words:
                rows_by_y.setdefault(round(w[1] / 2.5), []).append((w[0], w[4]))
            for yk in sorted(rows_by_y):
                row_words = sorted(rows_by_y[yk], key=lambda x: x[0])
                toks = [t for _, t in row_words]
                if len(toks) < 7 or not re.fullmatch(r"\d{1,3}", toks[0]):
                    continue
                if toks[1] not in ("A", "D"):
                    continue
                d_rech = _de_date_to_iso(toks[2])
                if not d_rech:
                    continue
                # Extract monetary values along the row
                nums = [_parse_de_num(t) for t in toks if re.fullmatch(r"\d[\d.]*,\d{2}", t)]
                nums = [n for n in nums if n is not None]
                if len(nums) < 4:
                    continue
                rech = nums[0]
                vers = nums[1] if len(nums) > 1 else 0.0
                # Anteilige Beihilfe sits right after '100,00 %' (index -4 from Höchstbetrag/Zuschuss columns)
                pct_idx = next((i for i, t in enumerate(toks) if t == "%"), None)
                anteil = None
                if pct_idx is not None and pct_idx + 1 < len(toks):
                    anteil = _parse_de_num(toks[pct_idx + 1])
                if anteil is None:
                    anteil = nums[3] if len(nums) >= 4 else 0.0
                person = "Andrea" if toks[1] == "A" else "Dieter"
                lart = next((t for t in toks[3:6] if re.fullmatch(r"[A-Z]{2}", t)), "")
                items.append(
                    {
                        "beleg_nr": int(toks[0]),
                        "person": person,
                        "rechnungsdatum": d_rech,
                        "leistungsart": lart,
                        "rechnungsbetrag": rech,
                        "versicherungsleistung": vers,
                        "anteil_beihilfe": anteil,
                        "ignored_placeholder": bool(rech <= 0.05 and anteil == 0.0),
                    }
                )
    return items


def _parse_lbv_calc_tsv(pdf_path: Path) -> list[dict]:
    """
    Auto-orient scanned LBV Berechnung pages and extract lines via Tesseract TSV
    fractional coordinates (< 2s, no LLM needed on clear paper scans).
    """
    if not shutil.which("tesseract"):
        return []
    import pymupdf
    from PIL import Image

    items: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="lbv_tsv_") as tmpdir:
        tmp = Path(tmpdir)
        with pymupdf.open(str(pdf_path)) as doc:
            for idx, page in enumerate(doc, start=1):
                img_p = tmp / f"p{idx}.png"
                page.get_pixmap(dpi=180).save(str(img_p))
                _auto_orient_image(img_p)
                with Image.open(img_p) as im:
                    w, h = im.size
                tsv = subprocess.run(
                    ["tesseract", str(img_p), "stdout", "-l", "deu+eng", "--psm", "6", "tsv"],
                    capture_output=True, text=True, timeout=30,
                ).stdout
                words: list[tuple[float, float, str]] = []
                for line in tsv.splitlines()[1:]:
                    parts = line.split("\t")
                    if len(parts) < 12 or not parts[11].strip():
                        continue
                    x0, y0 = int(parts[6]), int(parts[7])
                    words.append((x0 / max(w, 1), y0 / max(h, 1), parts[11].strip()))

                # Cluster visual rows (~1.8% page height handles slight scan skew)
                rows: list[dict] = []
                for x, y, txt in sorted(words, key=lambda t: (t[1], t[0])):
                    if not rows or abs(y - rows[-1]["y"]) > 0.018:
                        rows.append({"y": y, "toks": [(x, txt)]})
                    else:
                        rows[-1]["toks"].append((x, txt))

                in_table = False
                for r in rows:
                    toks = sorted(r["toks"], key=lambda t: t[0])
                    line_txt = " ".join(t[1] for t in toks)
                    rlow = line_txt.lower()
                    if any(k in rlow for k in ("leistungsart", "aufwendung", "beihilfe", "satz", "prozent")) and not in_table and "antragsnummer" not in rlow and "bescheiddatum" not in rlow and "belastungsgrenze" not in rlow:
                        in_table = True
                        continue
                    if "zwischensumme" in rlow or "summe:" in rlow or "belastungsgrenze" in rlow:
                        in_table = False
                        continue
                    if not in_table:
                        continue

                    def _band_num(xmin: float, xmax: float) -> float | None:
                        for tx, tt in toks:
                            if xmin <= tx < xmax:
                                m = re.search(r"(\d[\d.]*[.,]\d{2})", tt)
                                if m:
                                    s = m.group(1)
                                    if "." in s and "," not in s and len(s.split(".")[-1]) == 2:
                                        s = s.replace(".", ",", 1)
                                    v = _parse_de_num(s)
                                    if v is not None:
                                        return v
                        return None

                    rech = _band_num(0.36, 0.445)
                    vers = _band_num(0.445, 0.495) or 0.0
                    ant = _band_num(0.665, 0.735)
                    if ant is None:
                        ant = _band_num(0.57, 0.635)
                    if rech is None or ant is None:
                        continue

                    # Parse date tokens in column 0.12..0.25 (tolerating OCR '-' / ':' separators)
                    d_iso = None
                    joined_dates = " ".join(t[1] for t in toks if 0.12 <= t[0] < 0.25)
                    cleaned_d = re.sub(r"[-:;]", ".", joined_dates)
                    cleaned_d = re.sub(r"(\d{2}\.\d{2})\s+(\d{4})", r"\1.\2", cleaned_d)
                    for dm in re.findall(r"(\d{2})\.(\d{2})\.(\d{4})", cleaned_d):
                        cand_d = _valid_iso_date(int(dm[2]), int(dm[1]), int(dm[0]))
                        if cand_d:
                            d_iso = cand_d
                            break

                    first_col = " ".join(t[1] for t in toks if t[0] < 0.12)
                    bm = re.search(r"(\d{1,3})", first_col)
                    beleg_nr = int(bm.group(1)) if bm else 0
                    person = "Dieter" if re.search(r"\bD\b", first_col) else "Andrea"
                    lart_tok = " ".join(t[1] for t in toks if 0.22 <= t[0] < 0.28)
                    lm = re.search(r"\b(AB|ZB|RP|ST|HB)\b", lart_tok)
                    items.append(
                        {
                            "beleg_nr": beleg_nr,
                            "person": person,
                            "rechnungsdatum": d_iso,
                            "leistungsart": lm.group(1) if lm else "",
                            "rechnungsbetrag": rech,
                            "versicherungsleistung": vers,
                            "beihilfesatz": 70,
                            "anteil_beihilfe": ant,
                            "ignored_placeholder": bool(rech <= 0.05 and ant == 0.0),
                        }
                    )
    return items


def _call_ollama_vision_json(img_path: Path, prompt: str, model: str = "gemma3:latest") -> dict | None:
    """Send one PNG image to local Ollama Vision and parse JSON response."""
    img_b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
    req_obj = {
        "model": model,
        "prompt": prompt,
        "format": "json",
        "images": [img_b64],
        "stream": False,
        "think": False,
        "keep_alive": "15m",
        "options": {"temperature": 0.0, "num_predict": 2048, "num_ctx": 8192},
    }
    payload = json.dumps(req_obj).encode("utf-8")
    for url in ("http://192.168.2.19:11434/api/generate", "http://127.0.0.1:11434/api/generate"):
        try:
            req = urllib.request.Request(
                url, data=payload, headers={"Content-Type": "application/json"}, method="POST"
            )
            to = 5.0 if "192.168." in url else 180.0
            with urllib.request.urlopen(req, timeout=to) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
                parsed = json.loads(raw.get("response", "{}"))
                if isinstance(parsed, dict):
                    return parsed
        except Exception:
            continue
    return None


def _parse_lbv_calc_vision(pdf_path: Path) -> dict | None:
    """Auto-orient scanned LBV Berechnung pages and extract structured lines via Ollama Vision."""
    import pymupdf

    prompt = """You are extracting an exact German LBV NRW Beihilfe "Berechnung" table from an upright scan.
Return ONLY a valid JSON object with these keys:
- "antragsnummer": string (e.g. "165") or null
- "beihilfe_nr": string (e.g. "3426727") or null
- "bescheiddatum": "YYYY-MM-DD" or "DD.MM.YYYY" or null
- "recipient_person": "Andrea" or "Dieter" (from Vorname) or null
- "cumulative_beihilfe": float (from "Beihilfe:" summary on right) or null
- "letzter_ueberweisungsbetrag": float (from "letzter Überweisungsbetrag:") or null
- "ueberweisungsbetrag": float (from final "Überweisungsbetrag:" line at bottom right) or null
- "line_items": array of row objects from the table on this page (omit if page has no Beleg rows):
  {
    "beleg_nr": int,
    "person": "Andrea" if column "Empfänger" is "A" else "Dieter",
    "rechnungsdatum": "DD.MM.YYYY",
    "leistungsart": string (e.g. "AB", "ZB", "RP"),
    "rechnungsbetrag": float,
    "versicherungsleistung": float,
    "beihilfesatz": int (e.g. 70),
    "anteil_beihilfe": float
  }
Read numbers carefully (comma is decimal separator in German: e.g. 36,08 -> 36.08, 25,26 -> 25.26, 0,01 -> 0.01). Keep all rows including 0.01/0.02 rows."""

    merged_items: list[dict] = []
    header: dict = {}
    with tempfile.TemporaryDirectory(prefix="lbv_vis_") as tmpdir:
        tmp = Path(tmpdir)
        with pymupdf.open(str(pdf_path)) as doc:
            for idx, page in enumerate(doc, start=1):
                img_p = tmp / f"p{idx}.png"
                page.get_pixmap(dpi=165).save(str(img_p))
                _auto_orient_image(img_p)
                # Quick Tesseract check: skip summary-only pages like "Belastungsgrenze" with no Beleg table
                if idx > 1 and shutil.which("tesseract"):
                    try:
                        qt = subprocess.run(
                            ["tesseract", str(img_p), "stdout", "-l", "deu+eng", "--psm", "6"],
                            capture_output=True, text=True, timeout=20,
                        ).stdout.lower()
                        if "belastungsgrenze" in qt and "zwischensumme" not in qt and "überweisungsbetrag" not in qt and "uberweisungsbetrag" not in qt:
                            continue
                    except Exception:
                        pass
                parsed = _call_ollama_vision_json(img_p, prompt)
                if not parsed:
                    continue
                for k in (
                    "antragsnummer",
                    "beihilfe_nr",
                    "bescheiddatum",
                    "recipient_person",
                    "cumulative_beihilfe",
                    "letzter_ueberweisungsbetrag",
                    "ueberweisungsbetrag",
                ):
                    if parsed.get(k) is not None and not header.get(k):
                        header[k] = parsed[k]
                for it in parsed.get("line_items") or []:
                    rech = _coerce_float(it.get("rechnungsbetrag"))
                    ant = _coerce_float(it.get("anteil_beihilfe"))
                    d_iso = _coerce_iso_date(it.get("rechnungsdatum"))
                    if rech is None or ant is None:
                        continue
                    merged_items.append(
                        {
                            "beleg_nr": int(it.get("beleg_nr") or 0),
                            "person": "Dieter" if str(it.get("person") or "").lower().startswith("d") else "Andrea",
                            "rechnungsdatum": d_iso,
                            "leistungsart": str(it.get("leistungsart") or "").strip(),
                            "rechnungsbetrag": rech,
                            "versicherungsleistung": _coerce_float(it.get("versicherungsleistung")) or 0.0,
                            "beihilfesatz": int(it.get("beihilfesatz") or 70),
                            "anteil_beihilfe": ant,
                            "ignored_placeholder": bool(rech <= 0.05 and ant == 0.0),
                        }
                    )
    if not merged_items and not header:
        return None
    header["line_items"] = merged_items
    return header


def parse_lbv_beihilfebescheid(
    pdf_path: Path | None,
    raw_text: str | None = None,
    file_name: str | None = None,
    use_vision: bool = True,
) -> dict | None:
    """
    Parse an LBV NRW Beihilfebescheid or Berechnung PDF.
    Handles native digital PDFs (Beihilfe NRW App), upright OCR text, and rotated
    paper Berechnung scans (via auto-oriented Ollama Vision + sha256 disk cache).
    """
    text = raw_text or ""
    fname = file_name or (pdf_path.name if pdf_path else "")
    native_text = ""
    if pdf_path and pdf_path.exists():
        try:
            native_text, _ = extract_text_native(pdf_path)
            if not text and native_text:
                text = native_text
        except Exception:
            pass

    blob = f"{fname}\n{text}\n{native_text}".lower()
    compact = re.sub(r"\s+", "", blob)
    if "debeka" in compact and "leistungsmitteilung" in compact:
        return None
    is_lbv = bool(
        re.search(
            r"landesamt\s+f[üu]r\s+besoldung\s+und\s+versorgung|\blbv\s+nrw\b|beihilfe-?(?:nr\.?|nummer)|beihilfebescheid|beihilfef[äa]hige\s+aufwendung|belastungsgrenze",
            blob,
        )
    )
    if not is_lbv:
        return None

    is_calc_sheet = ("berechnung" in blob) or ("_calc" in fname.lower()) or ("zwischensumme" in blob)
    is_info_letter = bool(
        not is_calc_sheet
        and (
            "_letter" in fname.lower()
            or (
                "festsetzungsentscheidung" in blob
                and ("weitere beihilfe" in blob or "nachberechnet" in blob or "schriftverkehr" in blob)
            )
        )
    )

    # Extract header fields from OCR/native text
    m_antr = re.search(r"Antragsnummer\s*[:\s]+(\d+)", text, flags=re.IGNORECASE)
    antragsnummer = m_antr.group(1) if m_antr else None
    m_bnr = re.search(r"Beihilfe-?(?:Nr\.?|nummer)\s*[:\s]+(\d+)", text, flags=re.IGNORECASE)
    beihilfe_nr = m_bnr.group(1) if m_bnr else None
    m_bdat = re.search(r"Bescheiddatum\s*[:\s]+(\d{2}\.\d{2}\.\d{4})", text, flags=re.IGNORECASE)
    doc_date = _de_date_to_iso(m_bdat.group(1)) if m_bdat else None
    if not doc_date:
        dates = _extract_dates_ordered(text[:1200])
        doc_date = dates[0] if dates else None

    m_cum = re.search(r"\bBeihilfe\s*:[\s:]*([\d.]+,\d{2})\s*€?", text, flags=re.IGNORECASE)
    cum_beihilfe = _parse_de_num(m_cum.group(1)) if m_cum else None
    m_prev = re.search(
        r"(?:letzter|bereits\s+gezahlten)\s+(?:[ÜU]berweisungsbetrag|Beihilfe(?:\s+von)?)\s*[:\s]*([\d.]+,\d{2})",
        text,
        flags=re.IGNORECASE,
    )
    prev_payout = _parse_de_num(m_prev.group(1)) if m_prev else None
    m_pay = re.search(
        r"(?:weitere\s+Beihilfe\s+(?:in\s+\S+\s+)?von\s+|Beihilfe\s+in\s+\S+\s+von\s+|(?<!letzter\s)(?<!letzten\s)[ÜU]berweisungsbetrag\s*[:\s]+)([\d.]+,\d{2})",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    payout_amount = _parse_de_num(m_pay.group(1)) if m_pay else None
    if payout_amount is None and cum_beihilfe is not None and prev_payout is not None:
        payout_amount = round(cum_beihilfe - prev_payout, 2)

    rec_person = "Andrea" if "andrea" in blob else ("Dieter" if "dieter" in blob else "Andrea")
    line_items: list[dict] = []

    if is_calc_sheet and pdf_path and pdf_path.exists():
        # Check sha256 disk cache first
        cache_dir = Path(__file__).resolve().parent / "logs" / "lbv_cache"
        cache_file = cache_dir / f"{compute_sha256(pdf_path)}.json"
        cached: dict | None = None
        if cache_file.exists():
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
            except Exception:
                cached = None

        if cached:
            line_items = cached.get("line_items") or []
            payout_amount = _coerce_float(cached.get("ueberweisungsbetrag")) if cached.get("ueberweisungsbetrag") is not None else payout_amount
            prev_payout = _coerce_float(cached.get("letzter_ueberweisungsbetrag")) if cached.get("letzter_ueberweisungsbetrag") is not None else prev_payout
            cum_beihilfe = _coerce_float(cached.get("cumulative_beihilfe")) if cached.get("cumulative_beihilfe") is not None else cum_beihilfe
            antragsnummer = cached.get("antragsnummer") or antragsnummer
            beihilfe_nr = cached.get("beihilfe_nr") or beihilfe_nr
            doc_date = _coerce_iso_date(cached.get("bescheiddatum")) or doc_date
            rec_person = cached.get("recipient_person") or rec_person
        else:
            if len(native_text.strip()) >= 80:
                line_items = _parse_lbv_calc_native(pdf_path)
            if not line_items:
                line_items = _parse_lbv_calc_tsv(pdf_path)
            if not line_items and use_vision:
                vis = _parse_lbv_calc_vision(pdf_path)
                if vis:
                    line_items = vis.get("line_items") or []
                    if payout_amount is None and vis.get("ueberweisungsbetrag") is not None:
                        payout_amount = _coerce_float(vis["ueberweisungsbetrag"])
                    if prev_payout is None and vis.get("letzter_ueberweisungsbetrag") is not None:
                        prev_payout = _coerce_float(vis["letzter_ueberweisungsbetrag"])
                    if cum_beihilfe is None and vis.get("cumulative_beihilfe") is not None:
                        cum_beihilfe = _coerce_float(vis["cumulative_beihilfe"])
                    antragsnummer = antragsnummer or vis.get("antragsnummer")
                    beihilfe_nr = beihilfe_nr or vis.get("beihilfe_nr")
                    doc_date = doc_date or _coerce_iso_date(vis.get("bescheiddatum"))
                    rec_person = rec_person or vis.get("recipient_person")
            if line_items:
                cache_dir.mkdir(parents=True, exist_ok=True)
                cache_file.write_text(
                    json.dumps(
                        {
                            "antragsnummer": antragsnummer,
                            "beihilfe_nr": beihilfe_nr,
                            "bescheiddatum": doc_date,
                            "recipient_person": rec_person,
                            "cumulative_beihilfe": cum_beihilfe,
                            "letzter_ueberweisungsbetrag": prev_payout,
                            "ueberweisungsbetrag": payout_amount,
                            "line_items": line_items,
                        },
                        indent=2,
                        ensure_ascii=False,
                    )
                    + "\n",
                    encoding="utf-8",
                )

    if is_info_letter:
        doc_type = "Beihilfe_Information"
        payment_status = "not_applicable"
    else:
        doc_type = "insurance_refund"
        payment_status = "refund"

    return {
        "is_lbv": True,
        "is_calc_sheet": is_calc_sheet,
        "is_info_letter": is_info_letter,
        "doc_type": doc_type,
        "payment_status": payment_status,
        "sender_name": "LBV NRW",
        "doc_date": doc_date,
        "reference_number": antragsnummer or beihilfe_nr,
        "antragsnummer": antragsnummer,
        "beihilfe_nr": beihilfe_nr,
        "total_amount": payout_amount,
        "cumulative_beihilfe": cum_beihilfe,
        "letzter_ueberweisungsbetrag": prev_payout,
        "recipient_person": rec_person,
        "line_items": line_items,
    }


def extract_signals_and_tokens(text: str) -> dict:
    token_counts: Counter[tuple[str, str]] = Counter()

    # 1. Word tokens
    for match in WORD_RE.findall(text.lower()):
        if match not in STOPWORDS:
            token_counts[(match, "word")] += 1

    # 2. IBANs (validated + trimmed against trailing BICs)
    ibans = []
    for m in IBAN_RE.findall(text.upper()):
        clean_iban = extract_valid_iban(m)
        if clean_iban:
            ibans.append(clean_iban)
            token_counts[(f"iban:{clean_iban}", "iban")] += 1

    # 3. Belgian OGM structured references
    ogms = []
    for m in OGM_RE.findall(text):
        digits = re.sub(r"\D", "", m)
        if len(digits) == 12:
            formatted = f"+++{digits[:3]}/{digits[3:7]}/{digits[7:]}+++"
            ogms.append(formatted)
            token_counts[(f"ogm:{formatted}", "ogm")] += 1

    # 4. Dates (numeric DD.MM.YYYY, ISO YYYY-MM-DD, and DE/FR/EN written months; kept in reading order)
    dates = _extract_dates_ordered(text)
    for iso in dates:
        token_counts[(f"date:{iso}", "date")] += 1

    # 5. Amounts (mask out dates first so DD.MM.YYYY isn't read as DD.MM EUR; include Gesamt-Brutto lookahead)
    amounts = []
    final_total_amounts = []
    has_reduction = any(k in text.lower() for k in ("minderung", "§ 6a", "§6a", "abzug", "skonto"))
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        low_ln = line.lower()
        is_amt_line = (
            "€" in line
            or "eur" in low_ln
            or "summe" in low_ln
            or "total" in low_ln
            or "betrag" in low_ln
            or "gesamt-brutto" in low_ln
            or "samt-brut" in low_ln
        )
        if is_amt_line:
            clean_ln = re.sub(r"\b\d{1,2}\.\d{1,2}\.(?:20\d{2}|\d{2})\b", " ", line)
            line_vals = []
            for raw_amt in AMOUNT_RE.findall(clean_ln):
                val = parse_euro_amount(raw_amt)
                if val is not None:
                    amounts.append(val)
                    line_vals.append(val)
                    token_counts[(f"amt:{val:.2f}", "amount")] += 1
            if ("gesamt-brutto" in low_ln or "samt-brut" in low_ln) and not amounts:
                for off in (1, 2, 3):
                    if idx + off < len(lines):
                        nxt = re.sub(r"\b\d{1,2}\.\d{1,2}\.(?:20\d{2}|\d{2})\b", " ", lines[idx + off])
                        for raw_amt in AMOUNT_RE.findall(nxt):
                            val = parse_euro_amount(raw_amt)
                            if val is not None:
                                amounts.append(val)
                                line_vals.append(val)
                                token_counts[(f"amt:{val:.2f}", "amount")] += 1
            is_final_label = any(
                k in low_ln
                for k in ("rechnungsbetrag", "endbetrag", "zahlbetrag", "zu zahlen", "zu zahlender", "überweisungsbetrag")
            ) and not any(k in low_ln for k in ("honorarsumme", "zwischensumme", "minderung", "abzug"))
            if is_final_label and line_vals:
                final_total_amounts.extend(line_vals)

    # 6. Reference numbers
    refs = []
    for m in REF_RE.findall(text):
        ref_clean = re.sub(r"\s+", "", m.strip(".,;:"))
        if any(ch.isdigit() for ch in ref_clean):
            refs.append(ref_clean)
            token_counts[(f"ref:{ref_clean.lower()}", "ref")] += 1

    primary_ref = ogms[0] if ogms else (refs[0] if refs else None)
    picked_amount = (
        final_total_amounts[-1]
        if (has_reduction and final_total_amounts)
        else (max(amounts) if amounts else None)
    )

    return {
        "tokens": token_counts,
        "total_tokens": sum(token_counts.values()),
        "iban": ibans[0] if ibans else None,
        "all_ibans": list(dict.fromkeys(ibans)),
        "doc_date": dates[0] if dates else None,
        "total_amount": picked_amount,
        "reference_number": primary_ref,
    }


def log_event(
    conn: sqlite3.Connection,
    run_id: str,
    doc_id: int | None,
    action: str,
    status: str,
    details: dict,
    duration_ms: int,
) -> None:
    conn.execute(
        """
        INSERT INTO doc_workflow_log (run_id, doc_id, workflow_id, step_index, action, status, details_json, duration_ms)
        VALUES (?, ?, NULL, 0, ?, ?, ?, ?)
        """,
        (run_id, doc_id, action, status, json.dumps(details, ensure_ascii=False), duration_ms),
    )


def find_probable_duplicates(
    conn: sqlite3.Connection,
    *,
    doc_id: int | None = None,
    reference_number: str | None = None,
    total_amount: float | None = None,
    iban: str | None = None,
    sender_name: str | None = None,
    doc_date: str | None = None,
) -> list[dict]:
    """
    Find existing documents that likely represent the same bill/document even
    when re-scanned with a different PDF SHA-256 hash.
    """
    if total_amount is None:
        return []
    ref_clean = (reference_number or "").strip()
    date_clean = (doc_date or "").strip()
    iban_clean = re.sub(r"\s+", "", (iban or "")).upper()
    sender_clean = (sender_name or "").strip()

    clauses: list[str] = []
    params: list = []
    if ref_clean:
        clauses.append("(reference_number IS NOT NULL AND LOWER(TRIM(reference_number)) = LOWER(?))")
        params.append(ref_clean)
    if date_clean and (iban_clean or sender_clean):
        sub: list[str] = []
        sub_params: list = []
        if iban_clean:
            sub.append("(iban IS NOT NULL AND UPPER(REPLACE(iban, ' ', '')) = ?)")
            sub_params.append(iban_clean)
        if sender_clean:
            sub.append("(sender_name IS NOT NULL AND LOWER(TRIM(sender_name)) = LOWER(?))")
            sub_params.append(sender_clean)
        clauses.append(f"(doc_date = ? AND ({' OR '.join(sub)}))")
        params.extend([date_clean, *sub_params])

    if not clauses:
        return []

    conn.row_factory = sqlite3.Row
    id_filter = "id != ? AND " if doc_id is not None else ""
    id_params = [doc_id] if doc_id is not None else []
    sql = f"""
        SELECT id, file_name, review_status, sender_name, reference_number, doc_date, total_amount, iban
        FROM documents
        WHERE {id_filter}total_amount IS NOT NULL
          AND ABS(total_amount - ?) < 0.01
          AND ({' OR '.join(clauses)})
        ORDER BY CASE WHEN review_status = 'verified' THEN 0 ELSE 1 END, id DESC
        LIMIT 5
    """
    rows = conn.execute(sql, [*id_params, float(total_amount), *params]).fetchall()
    matches: list[dict] = []
    for r in rows:
        d = dict(r)
        reasons: list[str] = []
        if ref_clean and (d.get("reference_number") or "").strip().lower() == ref_clean.lower():
            reasons.append(f"ref {d['reference_number']}")
        if date_clean and d.get("doc_date") == date_clean:
            reasons.append(f"date {date_clean}")
        if iban_clean and re.sub(r"\s+", "", (d.get("iban") or "")).upper() == iban_clean:
            reasons.append("IBAN")
        elif sender_clean and (d.get("sender_name") or "").strip().lower() == sender_clean.lower():
            reasons.append("sender")
        reasons.append(f"{float(d['total_amount']):.2f} EUR")
        d["match_reason"] = ", ".join(reasons)
        matches.append(d)
    return matches


def ingest_directory(
    input_dir: Path,
    db_path: Path,
    ocr_threshold: int = 50,
    ocr_lang: str = "deu+eng",
    force_reindex: bool = False,
    allow_duplicates: bool = False,
    dry_run: bool = False,
    verbose: bool = False,
) -> dict:
    if not input_dir.exists():
        raise FileNotFoundError(f"Input directory does not exist: {input_dir}")

    pdfs = sorted(p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() == ".pdf")
    print(f"Scanning {input_dir} -> found {len(pdfs)} PDF file(s)")

    run_id = str(uuid.uuid4())
    t_start = time.perf_counter()
    stats: dict = {
        "scanned": len(pdfs),
        "indexed": 0,
        "skipped_unchanged": 0,
        "duplicates": 0,
        "duplicate_details": [],
        "probable_duplicates": [],
        "errors": 0,
    }

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    try:
        for pdf_path in pdfs:
            t_file = time.perf_counter()
            st = pdf_path.stat()
            abs_path = str(pdf_path.resolve())

            existing = conn.execute(
                "SELECT id, file_size, mtime, content_hash FROM documents WHERE file_path = ?",
                (abs_path,),
            ).fetchone()

            if (
                existing
                and not force_reindex
                and existing["file_size"] == st.st_size
                and abs(existing["mtime"] - st.st_mtime) < 1e-6
            ):
                stats["skipped_unchanged"] += 1
                if verbose:
                    print(f"  [SKIP] Unchanged: {pdf_path.name}")
                continue

            if dry_run:
                content_hash = compute_sha256(pdf_path)
                dup = conn.execute(
                    "SELECT id, file_path FROM documents WHERE content_hash = ? AND file_path != ?",
                    (content_hash, abs_path),
                ).fetchone()
                if dup and not allow_duplicates:
                    stats["duplicates"] += 1
                    stats["duplicate_details"].append(
                        {"file": pdf_path.name, "existing_doc_id": dup["id"], "existing_path": dup["file_path"]}
                    )
                    print(f"  [DRY-RUN SKIP DUP] {pdf_path.name} matches doc_id={dup['id']} ({dup['file_path']})")
                    continue
                print(f"  [DRY-RUN] Would ingest: {pdf_path.name} ({st.st_size:,} bytes)")
                stats["indexed"] += 1
                continue

            try:
                content_hash = compute_sha256(pdf_path)
                dup = conn.execute(
                    "SELECT id, file_path FROM documents WHERE content_hash = ? AND file_path != ?",
                    (content_hash, abs_path),
                ).fetchone()
                if dup:
                    stats["duplicates"] += 1
                    stats["duplicate_details"].append(
                        {"file": pdf_path.name, "existing_doc_id": dup["id"], "existing_path": dup["file_path"]}
                    )
                    print(f"  [SKIP DUP] {pdf_path.name} already indexed as doc_id={dup['id']} ({dup['file_path']})")
                    if not allow_duplicates:
                        elapsed_ms = int((time.perf_counter() - t_file) * 1000)
                        log_event(
                            conn,
                            run_id,
                            dup["id"],
                            "ingest_pdf",
                            "skipped",
                            {
                                "reason": "duplicate_content_hash",
                                "file": pdf_path.name,
                                "candidate_path": abs_path,
                                "existing_doc_id": dup["id"],
                                "existing_path": dup["file_path"],
                            },
                            elapsed_ms,
                        )
                        conn.commit()
                        continue

                extracted = extract_hybrid(pdf_path, ocr_threshold=ocr_threshold, ocr_lang=ocr_lang)
                signals = extract_signals_and_tokens(extracted["text"])
                epc_qr = extract_epc_qr_from_pdf(pdf_path)
                debeka_meta = parse_debeka_leistungsmitteilung(pdf_path, extracted["text"])

                iban_val = (epc_qr["iban"] if epc_qr and epc_qr.get("iban") else None) or signals["iban"]
                ref_val = (
                    (epc_qr["reference"] if epc_qr and epc_qr.get("reference") else None)
                    or (debeka_meta["reference_number"] if debeka_meta and debeka_meta.get("reference_number") else None)
                    or signals["reference_number"]
                )
                date_val = (
                    (debeka_meta["doc_date"] if debeka_meta and debeka_meta.get("doc_date") else None)
                    or signals["doc_date"]
                    or (epc_qr["doc_date"] if epc_qr else None)
                )
                amt_val = (
                    (epc_qr["amount"] if epc_qr and epc_qr.get("amount") is not None else None)
                    or (debeka_meta["total_amount"] if debeka_meta and debeka_meta.get("total_amount") is not None else None)
                    or signals["total_amount"]
                )
                sender_val = (
                    (epc_qr["sender_name"] if epc_qr and epc_qr.get("sender_name") else None)
                    or (debeka_meta["sender_name"] if debeka_meta else None)
                )

                if epc_qr:
                    signals["tokens"][("epc_qr_present", "qr")] += 1
                    if epc_qr.get("iban"):
                        signals["tokens"][(f"iban:{epc_qr['iban']}", "iban")] += 1
                    signals["total_tokens"] = sum(signals["tokens"].values())

                if existing:
                    doc_id = existing["id"]
                    conn.execute(
                        """
                        UPDATE documents
                        SET file_name = ?, file_size = ?, mtime = ?, content_hash = ?,
                            page_count = ?, extraction_method = ?, raw_text = ?, token_count = ?,
                            iban = COALESCE(?, iban),
                            reference_number = COALESCE(?, reference_number),
                            doc_date = COALESCE(?, doc_date),
                            total_amount = COALESCE(?, total_amount),
                            sender_name = COALESCE(?, sender_name),
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                        """,
                        (
                            pdf_path.name,
                            st.st_size,
                            st.st_mtime,
                            content_hash,
                            extracted["page_count"],
                            extracted["method"],
                            extracted["text"],
                            signals["total_tokens"],
                            iban_val,
                            ref_val,
                            date_val,
                            amt_val,
                            sender_val,
                            doc_id,
                        ),
                    )
                    conn.execute("DELETE FROM document_tokens WHERE doc_id = ?", (doc_id,))
                else:
                    cur = conn.execute(
                        """
                        INSERT INTO documents (
                            source_channel, file_path, file_name, file_size, mtime, content_hash,
                            page_count, extraction_method, raw_text, token_count,
                            iban, reference_number, doc_date, total_amount, sender_name
                        ) VALUES ('pdf_scan', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            abs_path,
                            pdf_path.name,
                            st.st_size,
                            st.st_mtime,
                            content_hash,
                            extracted["page_count"],
                            extracted["method"],
                            extracted["text"],
                            signals["total_tokens"],
                            iban_val,
                            ref_val,
                            date_val,
                            amt_val,
                            sender_val,
                        ),
                    )
                    doc_id = cur.lastrowid

                token_rows = [
                    (doc_id, tok, count, tok_type)
                    for (tok, tok_type), count in signals["tokens"].items()
                ]
                conn.executemany(
                    "INSERT INTO document_tokens (doc_id, token, tf, token_type) VALUES (?, ?, ?, ?)",
                    token_rows,
                )

                elapsed_ms = int((time.perf_counter() - t_file) * 1000)
                log_event(
                    conn,
                    run_id,
                    doc_id,
                    "ingest_pdf",
                    "success",
                    {
                        "file": pdf_path.name,
                        "method": extracted["method"],
                        "pages": extracted["page_count"],
                        "tokens": signals["total_tokens"],
                        "iban": iban_val,
                        "amount": amt_val,
                        "date": date_val,
                        "ref": ref_val,
                        "epc_qr": bool(epc_qr),
                        "sender_name": sender_val,
                    },
                    elapsed_ms,
                )
                conn.commit()
                stats["indexed"] += 1

                prob_dups = find_probable_duplicates(
                    conn,
                    doc_id=doc_id,
                    reference_number=ref_val,
                    total_amount=amt_val,
                    iban=iban_val,
                    sender_name=sender_val,
                    doc_date=date_val,
                )
                if prob_dups:
                    top = prob_dups[0]
                    stats["probable_duplicates"].append(
                        {
                            "file": pdf_path.name,
                            "doc_id": doc_id,
                            "matched_doc_id": top["id"],
                            "matched_file": top["file_name"],
                            "matched_status": top["review_status"],
                            "match_reason": top["match_reason"],
                        }
                    )
                    print(
                        f"  [WARN PROBABLE DUP] {pdf_path.name} (doc_id={doc_id}) matches "
                        f"doc_id={top['id']} ({top['file_name']}, {top['review_status']}): {top['match_reason']}"
                    )

                print(
                    f"  [OK] doc_id={doc_id} | {pdf_path.name} | method={extracted['method']} "
                    f"| pages={extracted['page_count']} | tokens={signals['total_tokens']} "
                    f"| date={date_val} | amt={amt_val} "
                    f"| iban={iban_val} | ref={ref_val} | qr={bool(epc_qr)} ({elapsed_ms} ms)"
                )
                if verbose:
                    preview = extracted["text"][:400].replace("\n", " ")
                    print(f"       Text preview: {preview}...")

            except Exception as exc:
                conn.rollback()
                stats["errors"] += 1
                elapsed_ms = int((time.perf_counter() - t_file) * 1000)
                log_event(
                    conn,
                    run_id,
                    None,
                    "ingest_pdf",
                    "error",
                    {"file": pdf_path.name, "error": str(exc)},
                    elapsed_ms,
                )
                conn.commit()
                print(f"  [ERR] {pdf_path.name}: {exc}")

    finally:
        conn.close()

    total_s = time.perf_counter() - t_start
    print(
        f"\nDone in {total_s:.2f}s | scanned={stats['scanned']} indexed={stats['indexed']} "
        f"skipped={stats['skipped_unchanged']} duplicates={stats['duplicates']} errors={stats['errors']}"
    )
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingest PDF scans into all_media.db")
    parser.add_argument("-i", "--input", default=DEFAULT_INPUT, help=f"Input directory (default: {DEFAULT_INPUT})")
    parser.add_argument("--db", default=DEFAULT_DB, help=f"SQLite DB path (default: {DEFAULT_DB})")
    parser.add_argument("--ocr-threshold", type=int, default=50, help="Min alnum chars/page before OCR (default: 50)")
    parser.add_argument("--ocr-lang", default="deu+eng", help="Tesseract languages (default: deu+eng)")
    parser.add_argument("--force-reindex", action="store_true", help="Re-process unchanged files")
    parser.add_argument("--allow-duplicates", action="store_true", help="Import even if content_hash already exists in documents")
    parser.add_argument("--dry-run", action="store_true", help="Preview without modifying DB")
    parser.add_argument("--verbose", action="store_true", help="Print extracted text preview")
    args = parser.parse_args()

    ingest_directory(
        input_dir=Path(args.input),
        db_path=Path(args.db),
        ocr_threshold=args.ocr_threshold,
        ocr_lang=args.ocr_lang,
        force_reindex=args.force_reindex,
        allow_duplicates=args.allow_duplicates,
        dry_run=args.dry_run,
        verbose=args.verbose,
    )


if __name__ == "__main__":
    main()
