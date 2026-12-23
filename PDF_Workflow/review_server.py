#!/usr/bin/env python3
"""
Web-based Document Review, Verification, Learning & Ledger UI for Antigravity Project #2.
Serves on port 8082 with zero external dependencies (Python stdlib + SQLite + PyMuPDF/qrencode).
"""

from __future__ import annotations

import argparse
import json
import smtplib
import sqlite3
import sys
import urllib.parse
from datetime import datetime, timedelta
from email.message import EmailMessage
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PDF_WORKFLOW_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PDF_WORKFLOW_DIR))

import batch_workflow  # noqa: E402
import classify_doc  # noqa: E402
import ingest_docs  # noqa: E402
import pm4py_explore  # noqa: E402
import verify_and_learn  # noqa: E402

DEFAULT_DB = Path("/home/dtholen/db/all_media.db")
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8082
QR_DIR = PDF_WORKFLOW_DIR / "qr_codes"
PM4PY_DIR = PDF_WORKFLOW_DIR / "pm4py_output"
NOTES_DIR = PDF_WORKFLOW_DIR / "notes"
SMTP_CONFIG_PATH = Path.home() / ".config" / "pdf-workflow" / "smtp.json"
VALID_NOTE_STATUSES = ("new", "in work", "done", "deleted")
DEFAULT_NOTE_MAIL = "dieter.tholen@web.de"

HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Document Review — Antigravity Project #2</title>
<style>
  :root {
    --bg: #f4f6f9;
    --surface: #ffffff;
    --surface-2: #f8fafc;
    --border: #dfe4ec;
    --text: #18202c;
    --muted: #5d6b80;
    --accent: #2563eb;
    --accent-hover: #1d4ed8;
    --ok: #15803d;
    --ok-bg: #dcfce7;
    --warn: #b45309;
    --warn-bg: #fef3c7;
    --danger: #b91c1c;
    --danger-bg: #fee2e2;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: Inter, system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    height: 100vh;
    display: flex;
    flex-direction: column;
  }
  header {
    background: #0f172a;
    color: #f8fafc;
    padding: 10px 18px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
  }
  header h1 { font-size: 16px; margin: 0; font-weight: 600; }
  .stats-bar { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; font-size: 12px; }
  .pill {
    background: rgba(255,255,255,0.12);
    padding: 4px 10px;
    border-radius: 999px;
    white-space: nowrap;
  }
  .tabs { display: flex; gap: 6px; }
  .tab-btn {
    border: 1px solid rgba(255,255,255,0.22);
    background: transparent;
    color: #e2e8f0;
    padding: 5px 12px;
    border-radius: 6px;
    cursor: pointer;
    font-size: 13px;
  }
  .tab-btn.active { background: var(--accent); border-color: var(--accent); color: #fff; }
  .toolbar {
    background: var(--surface);
    border-bottom: 1px solid var(--border);
    padding: 8px 16px;
    display: flex;
    gap: 8px;
    align-items: center;
    flex-wrap: wrap;
  }
  input, select, button, textarea {
    font-family: inherit;
    font-size: 13px;
  }
  input[type="text"], input[type="number"], input[type="date"], select {
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 6px 9px;
    background: #fff;
    color: var(--text);
  }
  .btn {
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--text);
    padding: 6px 12px;
    border-radius: 6px;
    cursor: pointer;
    font-weight: 500;
  }
  .btn:hover { background: var(--surface-2); }
  .btn-primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  .btn-primary:hover { background: var(--accent-hover); }
  .btn-ok { background: var(--ok); border-color: var(--ok); color: #fff; }
  .btn-ok:hover { filter: brightness(0.95); }
  .btn-warn { background: var(--warn-bg); border-color: #f59e0b; color: var(--warn); }
  .btn-danger { background: var(--danger-bg); border-color: #ef4444; color: var(--danger); }
  .btn:disabled { opacity: 0.55; cursor: not-allowed; }
  .main {
    flex: 1;
    display: grid;
    grid-template-columns: 320px 1fr 430px;
    min-height: 0;
  }
  .pane {
    overflow: auto;
    border-right: 1px solid var(--border);
    background: var(--surface);
  }
  .pane:last-child { border-right: none; }
  .doc-item {
    padding: 10px 12px;
    border-bottom: 1px solid var(--border);
    cursor: pointer;
  }
  .doc-item:hover { background: var(--surface-2); }
  .doc-item.active { background: #eff6ff; border-left: 3px solid var(--accent); }
  .doc-title { font-weight: 600; font-size: 13px; word-break: break-word; }
  .doc-meta { font-size: 11px; color: var(--muted); margin-top: 4px; display: flex; gap: 6px; flex-wrap: wrap; align-items: center; }
  .badge {
    display: inline-block;
    padding: 2px 6px;
    border-radius: 4px;
    font-size: 11px;
    font-weight: 600;
  }
  .b-pending { background: var(--warn-bg); color: var(--warn); }
  .b-verified { background: var(--ok-bg); color: var(--ok); }
  .b-ignored { background: #e2e8f0; color: #475569; }
  .b-ctx { background: #dbeafe; color: #1e40af; }
  .viewer-pane {
    background: #334155;
    display: flex;
    flex-direction: column;
    min-height: 0;
  }
  .viewer-bar {
    background: #1e293b;
    color: #e2e8f0;
    padding: 6px 12px;
    display: flex;
    justify-content: space-between;
    align-items: center;
    font-size: 12px;
  }
  .viewer-frame { flex: 1; border: none; width: 100%; background: #fff; }
  .ocr-box {
    flex: 1;
    overflow: auto;
    background: #0f172a;
    color: #e2e8f0;
    padding: 14px;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 12px;
    white-space: pre-wrap;
    display: none;
  }
  .form-pane { padding: 14px 16px; display: flex; flex-direction: column; gap: 10px; }
  .field { display: flex; flex-direction: column; gap: 4px; }
  .field label { font-size: 11px; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: 0.03em; }
  .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
  .card {
    background: var(--surface-2);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 10px 12px;
    font-size: 12px;
  }
  .actions-row { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 4px; }
  .qr-box { text-align: center; padding: 8px; background: #fff; border: 1px solid var(--border); border-radius: 8px; }
  .qr-box img { max-width: 190px; border: 1px solid #eee; }
  #ledgerView, #prepView, #batchesView, #pm4pyView { display: none; flex: 1; overflow: auto; padding: 16px; background: var(--bg); }
  tr.ledger-refund-head td { background: #f0fdf4; border-top: 2px solid #86efac; font-weight: 500; }
  tr.ledger-child td { background: #fafafa; }
  tr.ledger-child td:first-child { border-left: 4px solid #16a34a; padding-left: 14px; }
  .tree-branch { font-family: monospace; color: #16a34a; font-weight: 700; margin-right: 4px; }
  .batch-card {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 10px; padding: 14px 16px; margin-bottom: 14px;
    box-shadow: 0 1px 2px rgba(0,0,0,0.04);
  }
  .batch-head {
    display: flex; flex-wrap: wrap; justify-content: space-between;
    align-items: center; gap: 10px; padding-bottom: 10px;
    border-bottom: 1px solid var(--border); margin-bottom: 10px;
  }
  .grid-3 { display: grid; grid-template-columns: 1fr 1.2fr 1fr; gap: 8px; }
  .b-resub { background: #fee2e2; color: #991b1b; }
  table { width: 100%; border-collapse: collapse; background: var(--surface); border-radius: 8px; overflow: hidden; box-shadow: 0 1px 2px rgba(0,0,0,0.05); }
  th, td { text-align: left; padding: 9px 12px; border-bottom: 1px solid var(--border); font-size: 13px; }
  th { background: var(--surface-2); font-size: 11px; text-transform: uppercase; color: var(--muted); }
  .amt-neg { color: var(--danger); font-weight: 600; }
  .amt-pos { color: var(--ok); font-weight: 600; }
  .toast {
    position: fixed; bottom: 16px; right: 16px;
    background: #0f172a; color: #fff; padding: 10px 14px;
    border-radius: 8px; font-size: 13px; display: none; z-index: 99;
    box-shadow: 0 4px 16px rgba(0,0,0,0.2);
  }
  .modal-backdrop {
    position: fixed; inset: 0; background: rgba(15,23,42,0.55);
    display: none; align-items: center; justify-content: center; z-index: 120;
  }
  .modal-card {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 10px; max-width: 460px; width: 92%; padding: 18px;
    box-shadow: 0 12px 32px rgba(0,0,0,0.25);
  }
  .modal-card h3 { margin: 0 0 8px 0; font-size: 16px; }
  .modal-card p { margin: 0 0 12px 0; font-size: 13px; color: var(--muted); word-break: break-word; }
  @media (max-width: 1100px) {
    .main { grid-template-columns: 260px 1fr 360px; }
  }
</style>
</head>
<body>
<header>
  <div style="display:flex;align-items:center;gap:14px;">
    <h1>PDF Document Review</h1>
    <div class="tabs">
      <button class="tab-btn active" id="tabReviewBtn" title="Inspect pending, verified, or ignored PDFs and run verification workflows" onclick="switchTab('review')">Review Queue</button>
      <button class="tab-btn" id="tabPrepBtn" title="Step 1: Check verified medical invoices and group them into a Batch ID (yymmdd#n)" onclick="switchTab('prep')">Batch Prep</button>
      <button class="tab-btn" id="tabBatchesBtn" title="Step 2 & 3: Assign Insurance/LBV processes, record payouts, and Finish/Ignore/Retry per invoice" onclick="switchTab('batches')">Batches &amp; Claims</button>
      <button class="tab-btn" id="tabLedgerBtn" title="View payment ledger entries, status, and scannable SEPA EPC QR codes" onclick="switchTab('ledger')">Financial Ledger &amp; QR</button>
      <button class="tab-btn" id="tabPm4pyBtn" title="Run PM4Py process discovery, conformance metrics, and view or export PDF reports" onclick="switchTab('pm4py')">Process Mining (PM4Py)</button>
    </div>
  </div>
  <div class="stats-bar" id="statsBar">Loading...</div>
</header>

<div id="reviewView" style="display:flex;flex-direction:column;flex:1;min-height:0;">
  <div class="toolbar">
    <select id="filterStatus" title="Filter document list by review status" onchange="loadDocs()">
      <option value="pending">Pending</option>
      <option value="verified">Verified</option>
      <option value="ignored">Ignored</option>
      <option value="all">All Documents</option>
    </select>
    <select id="filterContext" title="Filter document list by assigned context" onchange="loadDocs()">
      <option value="">All Contexts</option>
    </select>
    <input type="text" id="searchQuery" title="Full-text search across OCR text, sender, and reference number (press Enter)" placeholder="Full-text search (sender, ref, OCR text)..." style="min-width:260px;" onkeydown="if(event.key==='Enter')loadDocs()" />
    <button class="btn" title="Search documents using FTS5 full-text search" onclick="loadDocs()">Search</button>
    <div style="margin-left:auto;display:flex;gap:8px;align-items:center;">
      <button class="btn" title="Download &amp; deduplicate new Debeka Gesundheit PDFs from Google Drive root into scans/, ingest, and classify" onclick="pullDriveRefunds()" id="btnPullDrive">Pull Drive Refunds</button>
      <button class="btn btn-ok" title="Verify, archive, book credit statements &amp; match all pending insurance_refund documents" onclick="bookAllRefunds()" id="btnBookRefunds">Book All Refunds</button>
      <button class="btn" title="Ingest new PDFs from scans (skips duplicate SHA-256 content hashes) and run classification" onclick="ingestNewPdfs()" id="btnIngest">Scan New PDFs</button>
      <button class="btn" title="Create a new document category/context with optional seed keywords" onclick="addContextPrompt()">+ Context</button>
    </div>
  </div>

  <div class="main">
    <div class="pane" id="docListPane"></div>

    <div class="viewer-pane">
      <div class="viewer-bar">
        <span id="viewerTitle">Select a document</span>
        <div style="display:flex;gap:6px;">
          <button class="btn" style="padding:3px 8px;font-size:11px;" title="Display the embedded PDF file" onclick="setViewerMode('pdf')">PDF Preview</button>
          <button class="btn" style="padding:3px 8px;font-size:11px;" title="Display extracted/OCR plain text used for classification and search" onclick="setViewerMode('ocr')">OCR Text</button>
        </div>
      </div>
      <iframe id="pdfFrame" class="viewer-frame" src="about:blank"></iframe>
      <pre id="ocrBox" class="ocr-box"></pre>
    </div>

    <div class="pane form-pane" id="detailPane">
      <div class="card" style="color:var(--muted);">Select a document from the left list to review its AI classification and extracted metadata.</div>
    </div>
  </div>
</div>

<div id="prepView">
  <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;margin-bottom:12px;">
    <div>
      <h2 style="margin:0;font-size:17px;">Step 1 — Verified Medical Invoices (Batch Preparation)</h2>
      <div style="font-size:12px;color:var(--muted);">Non-medical invoices are excluded. Select verified medical invoices and group them into a Batch ID (yymmdd#n).</div>
    </div>
    <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
      <label style="font-size:12px;display:flex;align-items:center;gap:5px;cursor:pointer;">
        <input type="checkbox" id="prepIncludeBatched" onchange="loadPrepCandidates()" />
        <span>Include already batched</span>
      </label>
      <label style="font-size:12px;">Batch ID:</label>
      <input type="text" id="prepBatchId" style="width:105px;" title="Batch ID format yymmdd#n (e.g. 261220#1)" />
      <button class="btn" title="Suggest next sequential yymmdd#n batch ID for today" onclick="useNextBatchId()">New #n</button>
      <button class="btn btn-primary" title="Add checked medical invoices into the specified Batch ID" onclick="addSelectedToBatch()">Add Selected to Batch</button>
    </div>
  </div>
  <table>
    <thead>
      <tr>
        <th style="width:32px;"><input type="checkbox" id="prepSelectAll" onclick="togglePrepAll(this.checked)" /></th>
        <th>ID</th>
        <th>Date</th>
        <th>Sender</th>
        <th>Receiver</th>
        <th>Split Rule</th>
        <th>Total (EUR)</th>
        <th>Expected Ins / LBV</th>
        <th>Current Batch</th>
      </tr>
    </thead>
    <tbody id="prepBody"></tbody>
  </table>
</div>

<div id="batchesView">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;flex-wrap:wrap;gap:8px;">
    <div>
      <h2 style="margin:0;font-size:17px;">Step 2 &amp; 3 — Batches, Submissions &amp; Per-Invoice Verification</h2>
      <div style="font-size:12px;color:var(--muted);">Assign 0:n processes per Batch ID, prepare Drive folders (<code>to_insurance</code> / <code>to_LBV</code>), mark <code>send_out</code>, and resolve each invoice.</div>
    </div>
    <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
      <span id="rcloneBadge" class="badge b-ignored">Checking Google Drive...</span>
      <button class="btn" title="Reload batches, process statuses, and reimbursement payouts" onclick="loadBatches()">Refresh Batches</button>
    </div>
  </div>
  <div id="batchesList"></div>
</div>

<div id="ledgerView">
  <div class="batch-card" id="ledgerNotesPanel" style="margin-bottom:14px;">
    <div class="batch-head" style="margin-bottom:8px;padding-bottom:8px;">
      <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
        <h2 style="margin:0;font-size:16px;">Ledger Notes &amp; To-Dos</h2>
        <span class="badge b-ctx" id="notesSummaryBadge">0 shown</span>
        <span id="notesStmtFilterBadge" style="display:none;font-size:12px;"></span>
      </div>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
        <select id="notesStatusFilter" title="Filter notes by status" onchange="loadLedgerNotes()">
          <option value="active">Active (new / in work)</option>
          <option value="non_deleted">All (excl. deleted)</option>
          <option value="new">new</option>
          <option value="in work">in work</option>
          <option value="done">done</option>
          <option value="deleted">deleted</option>
          <option value="all">all</option>
        </select>
        <button class="btn btn-primary" title="Create a new ledger note (stored as JSON + DB)" onclick="openNoteModal()">+ Add Note</button>
      </div>
    </div>
    <div style="overflow:auto;">
      <table>
        <thead>
          <tr>
            <th>ID / JSON</th>
            <th>Topic &amp; Body</th>
            <th>Type</th>
            <th>Status</th>
            <th>Due Date</th>
            <th>Mail Remark</th>
            <th>Created / Updated</th>
            <th>Action</th>
          </tr>
        </thead>
        <tbody id="notesBody"></tbody>
      </table>
    </div>
  </div>

  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;flex-wrap:wrap;gap:8px;">
    <h2 style="margin:0;font-size:17px;">Financial Statements &amp; SEPA EPC QR Codes</h2>
    <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
      <select id="ledgerViewMode" title="Switch how refunds and invoices are grouped" onchange="loadStatements()">
        <option value="refunds">View: Refund → Invoices (Default)</option>
        <option value="invoices">View: Invoice → Refunds (Control)</option>
        <option value="flat">View: Flat Chronological</option>
      </select>
      <button class="btn" title="Reload financial statements, QR code links, and ledger notes" onclick="loadLedgerTab()">Refresh Ledger</button>
    </div>
  </div>
  <table>
    <thead>
      <tr>
        <th title="Statement ID / Document ID (click Doc ID to open in Review Queue, or PDF to view file)">ID / Doc</th>
        <th>Date</th>
        <th>Counterparty</th>
        <th>Context</th>
        <th>Reference</th>
        <th>IBAN</th>
        <th>Amount</th>
        <th>Status</th>
        <th>EPC QR</th>
        <th>Action</th>
      </tr>
    </thead>
    <tbody id="ledgerBody"></tbody>
  </table>
</div>

<div id="pm4pyView">
  <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;margin-bottom:12px;">
    <div>
      <h2 style="margin:0;font-size:17px;">Process Mining &amp; Conformance (PM4Py)</h2>
      <div style="font-size:12px;color:var(--muted);">Discover Frequency/Performance DFGs, BPMN, Petri Nets, and Token-Based Replay conformance from your live workflow log.</div>
    </div>
    <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
      <label style="font-size:12px;display:flex;align-items:center;gap:5px;cursor:pointer;" title="Also build the printable 7-page vector A4 PDF report">
        <input type="checkbox" id="pm4pyGenPdf" checked />
        <span>Also generate PDF</span>
      </label>
      <button class="btn btn-primary" id="btnPm4pyRun" title="Re-run PM4Py discovery and conformance on the live database" onclick="runPm4pyReport()">Generate Report</button>
      <a class="btn btn-ok" id="btnPm4pyPdf" href="/api/pm4py/pdf" target="_blank" style="text-decoration:none;display:none;" title="Open the printable A4 PM4Py PDF report in a new tab">Open PDF Report</a>
      <a class="btn" id="btnPm4pyXes" href="/api/pm4py/xes" style="text-decoration:none;display:none;" title="Download IEEE XES event log for ProM / Celonis">Download XES</a>
    </div>
  </div>

  <div id="pm4pyContent" class="card" style="color:var(--muted);">Click <b>Generate Report</b> to run PM4Py process discovery on your live database.</div>
</div>

<div class="toast" id="toast"></div>

<div class="modal-backdrop" id="reimbModal">
  <div class="modal-card">
    <h3>Record Reimbursement Payout</h3>
    <p id="reimbModalMsg"></p>
    <div style="display:flex;flex-direction:column;gap:10px;margin-bottom:12px;">
      <div class="grid-2">
        <div class="field">
          <label>Source</label>
          <select id="rSource">
            <option value="insurance">Insurance</option>
            <option value="lbv">LBV (Beihilfe)</option>
          </select>
        </div>
        <div class="field">
          <label>Reimbursed Amount (EUR)</label>
          <input type="number" step="0.01" id="rAmount" />
        </div>
      </div>
      <div class="grid-2">
        <div class="field">
          <label>Received Date</label>
          <input type="date" id="rDate" />
        </div>
        <div class="field">
          <label>Notification Document (optional)</label>
          <select id="rNotifDocId"><option value="">(Manual / No PDF linked)</option></select>
        </div>
      </div>
      <div class="field">
        <label>Notes (optional)</label>
        <input type="text" id="rNotes" placeholder="e.g. Partial payout or reference note" />
      </div>
    </div>
    <div class="actions-row" style="justify-content:flex-end;">
      <button class="btn" onclick="closeReimbModal()">Cancel</button>
      <button class="btn btn-ok" onclick="submitReimbursement()">Save Payout</button>
    </div>
  </div>
</div>

<div class="modal-backdrop" id="deleteModal">
  <div class="modal-card">
    <h3>Delete Document?</h3>
    <p id="deleteModalMsg"></p>
    <div class="actions-row" style="justify-content:flex-end;">
      <button class="btn" title="Close without deleting" onclick="closeDeleteModal()">Cancel</button>
      <button class="btn btn-warn" title="Remove document record, tokens, feedback, statements, and QR PNGs; keep the PDF file on disk" onclick="confirmDeleteDoc(false)">Delete DB Entry Only</button>
      <button class="btn btn-danger" title="Remove all DB records and QR PNGs AND permanently delete the PDF file from disk" onclick="confirmDeleteDoc(true)">Delete DB + PDF File</button>
    </div>
  </div>
</div>

<div class="modal-backdrop" id="noteModal">
  <div class="modal-card" style="max-width:560px;">
    <h3 id="noteModalTitle">Add Ledger Note</h3>
    <p id="noteModalMeta" style="font-size:11px;margin-bottom:10px;"></p>
    <div style="display:flex;flex-direction:column;gap:10px;margin-bottom:14px;">
      <div class="field">
        <label>Topic *</label>
        <input type="text" id="nTopic" placeholder="e.g. Follow up with LBV on batch 261222#1" />
      </div>
      <div class="grid-3">
        <div class="field">
          <label>Type</label>
          <input type="text" id="nType" list="noteTypeSuggestions" value="todo" />
          <datalist id="noteTypeSuggestions">
            <option value="todo"></option>
            <option value="follow_up"></option>
            <option value="done_log"></option>
            <option value="lbv"></option>
            <option value="debeka"></option>
            <option value="dispute"></option>
            <option value="reminder"></option>
            <option value="info"></option>
          </datalist>
        </div>
        <div class="field">
          <label>Status</label>
          <select id="nStatus">
            <option value="new">new</option>
            <option value="in work">in work</option>
            <option value="done">done</option>
            <option value="deleted">deleted</option>
          </select>
        </div>
        <div class="field">
          <label>Due Date</label>
          <input type="date" id="nDueDate" />
        </div>
      </div>
      <div class="grid-2">
        <div class="field">
          <label>Send To (Mail Address)</label>
          <input type="text" id="nMail" placeholder="dieter.tholen@web.de" />
        </div>
        <div class="field">
          <label>Linked Statement (optional)</label>
          <select id="nStmtId"><option value="">(General Ledger Note)</option></select>
        </div>
      </div>
      <div class="field">
        <label>Body</label>
        <textarea id="nBody" rows="4" style="width:100%;border:1px solid var(--border);border-radius:6px;padding:8px;resize:vertical;" placeholder="What needs to be done or what was done..."></textarea>
      </div>
      <label style="display:flex;align-items:center;gap:6px;font-size:12px;cursor:pointer;">
        <input type="checkbox" id="nSendMail" checked />
        <span>Send email to this address on Save</span>
      </label>
    </div>
    <div class="actions-row" style="justify-content:space-between;align-items:center;">
      <div>
        <button class="btn btn-danger" id="btnModalDeleteNote" style="display:none;" onclick="softDeleteNoteFromModal()">Delete Note</button>
      </div>
      <div style="display:flex;gap:8px;">
        <button class="btn" onclick="closeNoteModal()">Cancel</button>
        <button class="btn btn-primary" onclick="saveNoteModal()">Save Note</button>
      </div>
    </div>
  </div>
</div>

<script>
let state = {
  overview: null, docs: [], selectedId: null, viewerMode: 'pdf', currentDoc: null,
  prepDocs: [], batchesData: null, ledgerStatements: [], ledgerNotes: [],
  notesStmtFilter: null, editingNoteId: null, smtpConfigured: false
};

function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.style.display = 'none'; }, 3500);
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function switchTab(tab) {
  document.getElementById('reviewView').style.display = tab === 'review' ? 'flex' : 'none';
  document.getElementById('prepView').style.display = tab === 'prep' ? 'block' : 'none';
  document.getElementById('batchesView').style.display = tab === 'batches' ? 'block' : 'none';
  document.getElementById('ledgerView').style.display = tab === 'ledger' ? 'block' : 'none';
  document.getElementById('pm4pyView').style.display = tab === 'pm4py' ? 'block' : 'none';
  document.getElementById('tabReviewBtn').classList.toggle('active', tab === 'review');
  document.getElementById('tabPrepBtn').classList.toggle('active', tab === 'prep');
  document.getElementById('tabBatchesBtn').classList.toggle('active', tab === 'batches');
  document.getElementById('tabLedgerBtn').classList.toggle('active', tab === 'ledger');
  document.getElementById('tabPm4pyBtn').classList.toggle('active', tab === 'pm4py');
  if (tab === 'prep') loadPrepCandidates();
  if (tab === 'batches') loadBatches();
  if (tab === 'ledger') loadLedgerTab();
  if (tab === 'pm4py') loadPm4pyStatus();
}

function setViewerMode(mode) {
  state.viewerMode = mode;
  document.getElementById('pdfFrame').style.display = mode === 'pdf' ? 'block' : 'none';
  document.getElementById('ocrBox').style.display = mode === 'ocr' ? 'block' : 'none';
}

async function api(url, opts) {
  const res = await fetch(url, opts);
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
  return data;
}

async function loadOverview() {
  const ov = await api('/api/overview');
  state.overview = ov;
  document.getElementById('statsBar').innerHTML = `
    <span class="pill">Pending: <b>${ov.counts.pending}</b></span>
    <span class="pill">Verified: <b>${ov.counts.verified}</b></span>
    <span class="pill">Open Batches: <b>${ov.open_batches || 0}</b></span>
    <span class="pill">Learned Vocab: <b>${ov.vocab_tokens}</b> tokens</span>
    <span class="pill">To Be Paid: <b>${ov.to_be_paid_count}</b> (${ov.to_be_paid_sum.toFixed(2)} EUR)</span>
  `;
  const sel = document.getElementById('filterContext');
  const prev = sel.value;
  sel.innerHTML = '<option value="">All Contexts</option>' +
    ov.contexts.map(c => `<option value="${c.id}">${esc(c.name)} (${c.doc_count})</option>`).join('');
  sel.value = prev;
}

async function loadDocs() {
  const status = document.getElementById('filterStatus').value;
  const ctx = document.getElementById('filterContext').value;
  const q = document.getElementById('searchQuery').value.trim();
  const params = new URLSearchParams({ status, context_id: ctx, q });
  const data = await api('/api/docs?' + params.toString());
  state.docs = data.docs;
  const pane = document.getElementById('docListPane');
  if (!data.docs.length) {
    pane.innerHTML = '<div style="padding:16px;color:var(--muted);font-size:13px;">No matching documents.</div>';
    return;
  }
  pane.innerHTML = data.docs.map(d => {
    const active = d.id === state.selectedId ? 'active' : '';
    const statusCls = 'b-' + d.review_status;
    const ctxName = d.assigned_context_name || d.suggested_context_name || 'Unassigned';
    const amt = d.total_amount != null ? `${Number(d.total_amount).toFixed(2)} ${d.currency || 'EUR'}` : '';
    return `
      <div class="doc-item ${active}" onclick="selectDoc(${d.id})">
        <div class="doc-title">${esc(d.file_name)}</div>
        <div class="doc-meta">
          <span class="badge ${statusCls}">${esc(d.review_status)}</span>
          <span class="badge b-ctx">${esc(ctxName)}</span>
          ${amt ? `<span><b>${esc(amt)}</b></span>` : ''}
          ${d.doc_date ? `<span>${esc(d.doc_date)}</span>` : ''}
        </div>
      </div>
    `;
  }).join('');
  if (!state.selectedId && data.docs.length) {
    selectDoc(data.docs[0].id);
  }
}

async function selectDoc(id) {
  state.selectedId = id;
  loadDocsSelectionHighlight();
  const data = await api('/api/doc/' + id);
  const d = data.doc;
  state.currentDoc = data;

  document.getElementById('viewerTitle').textContent = `#${d.id} — ${d.file_name} (${d.page_count || '?'} pages, ${d.extraction_method || '?'})`;
  document.getElementById('pdfFrame').src = `/api/doc/${d.id}/pdf`;
  document.getElementById('ocrBox').textContent = d.raw_text || '(no OCR text)';

  const ctxOptions = state.overview.contexts.map(c => {
    const sel = (d.assigned_context_id || d.suggested_context_id) === c.id ? 'selected' : '';
    return `<option value="${c.id}" ${sel}>${esc(c.name)}</option>`;
  }).join('');

  const docTypes = ['invoice','prescription','insurance_refund','Beihilfe_Information','order','confirmation','letter','other'];
  if (d.doc_type && !docTypes.includes(d.doc_type)) docTypes.unshift(d.doc_type);
  const payStatuses = ['unpaid','already_paid','refund','not_applicable','unknown'];
  const confPct = d.suggestion_confidence != null ? Math.round(d.suggestion_confidence * 100) + '%' : '?';

  const qrHtml = (data.statements || []).filter(s => s.qr_code_path).map(s => {
    const fname = s.qr_code_path.split('/').pop();
    return `<div class="qr-box">
      <div style="font-weight:600;font-size:12px;margin-bottom:4px;">SEPA EPC Banking QR (${Math.abs(s.amount).toFixed(2)} EUR)</div>
      <img src="/api/qr/${encodeURIComponent(fname)}" alt="EPC QR" />
      <div style="font-size:11px;color:var(--muted);margin-top:4px;">Scan with KBC / Sparkasse app</div>
    </div>`;
  }).join('');

  const wfHtml = (data.logs || []).slice(0, 6).map(l =>
    `<div>• <b>${esc(l.action)}</b> <span class="badge ${l.status==='success'?'b-verified':'b-pending'}">${esc(l.status)}</span></div>`
  ).join('');

  const batchHistHtml = (data.batch_items || []).length
    ? `<div style="margin-top:4px;font-size:12px;"><b>Batches:</b> ` + data.batch_items.map(bi =>
        `<span class="badge b-ctx">${esc(bi.batch_id)} #${bi.attempt_seq} (${esc(bi.item_status)})</span>`
      ).join(' ') + `</div>`
    : '';

  const selCtxName = (state.overview.contexts.find(c => c.id === (d.assigned_context_id || d.suggested_context_id)) || {}).name || '';
  const isMedicalInv = selCtxName === 'Medical_Health' && (d.doc_type === 'invoice' || d.doc_type === 'prescription');
  const recVal = d.recipient_person || '';
  const splitVal = d.split_rule || (recVal === 'Andrea' ? '30_70' : (recVal === 'Dieter' ? '100_0' : ''));
  const defaultBatch = isMedicalInv && !(data.batch_items || []).some(bi => ['open','submitted','finished','ignored'].includes(bi.item_status))
    ? ((state.overview.batch_suggestion && state.overview.batch_suggestion.default_batch_id) || '')
    : '';

  const probDups = data.probable_duplicates || [];
  const dupWarnHtml = probDups.length
    ? `<div class="card" style="border-color:var(--warn);background:rgba(245,158,11,0.12);">
        <div style="font-weight:700;color:var(--warn);">⚠️ Possible Re-Scan / Duplicate Document</div>
        <div style="font-size:12px;margin-top:4px;">Matches existing document(s) despite a different file/hash:</div>
        ${probDups.map(m => `<div style="font-size:12px;margin-top:3px;">• <b>#${m.id}</b> — ${esc(m.file_name)} (<span class="badge ${m.review_status==='verified'?'b-verified':'b-pending'}">${esc(m.review_status)}</span>) · ${esc(m.match_reason || '')}</div>`).join('')}
      </div>`
    : '';

  document.getElementById('detailPane').innerHTML = `
    ${dupWarnHtml}
    <div class="card">
      <div><b>AI Suggestion:</b> <span class="badge b-ctx">${esc(d.suggested_context_name || 'None')}</span> (${confPct}, <code>${esc(d.suggestion_source || 'none')}</code>)</div>
      <div style="margin-top:4px;color:var(--muted);">${esc(d.suggestion_reason || '')}</div>
      ${batchHistHtml}
    </div>

    <div class="field">
      <label>Assigned Context</label>
      <select id="fContext">${ctxOptions}</select>
    </div>

    <div class="grid-2">
      <div class="field">
        <label>Document Type</label>
        <select id="fDocType" onchange="document.getElementById('rxMetaRow').style.display=(this.value==='prescription'||document.getElementById('fPharmacyIk').value||document.getElementById('fRxItems').value)?'grid':'none'">${docTypes.map(t => `<option value="${t}" ${d.doc_type===t?'selected':''}>${t}</option>`).join('')}</select>
      </div>
      <div class="field">
        <label>Payment Status</label>
        <select id="fPayStatus">${payStatuses.map(p => `<option value="${p}" ${d.payment_status===p?'selected':''}>${p}</option>`).join('')}</select>
      </div>
    </div>

    <div class="grid-3">
      <div class="field">
        <label title="Detected patient/receiver controls default reimbursement split">Receiver</label>
        <select id="fRecipient" onchange="onReviewReceiverChange()">
          <option value="" ${!recVal?'selected':''}>—</option>
          <option value="Dieter" ${recVal==='Dieter'?'selected':''}>Dieter</option>
          <option value="Andrea" ${recVal==='Andrea'?'selected':''}>Andrea</option>
          <option value="Other" ${recVal==='Other'?'selected':''}>Other</option>
        </select>
      </div>
      <div class="field">
        <label title="Dieter = 100% Insurance; Andrea = 30% Ins + 70% LBV; 0% = Non-reimbursable">Split Rule</label>
        <select id="fSplitRule">
          <option value="" ${!splitVal?'selected':''}>— (Non-medical)</option>
          <option value="100_0" ${splitVal==='100_0'?'selected':''}>100% Insurance</option>
          <option value="30_70" ${splitVal==='30_70'?'selected':''}>30% Ins + 70% LBV</option>
          <option value="0_0" ${splitVal==='0_0'?'selected':''}>0% (No Claim)</option>
        </select>
      </div>
      <div class="field">
        <label title="Optional yymmdd#n Batch ID to group on Verify (clear to group later in Batch Prep)">Batch ID</label>
        <input type="text" id="fBatchId" value="${esc(defaultBatch)}" placeholder="yymmdd#n" />
      </div>
    </div>

    <div class="grid-2">
      <div class="field">
        <label>Sender / Payment Recipient</label>
        <input type="text" id="fSender" value="${esc(d.sender_name || '')}" />
      </div>
      <div class="field">
        <label title="Treating doctor or hospital when billed via PVS/clearinghouse or lab">On Behalf Of (Treating Dr.)</label>
        <input type="text" id="fOnBehalfOf" value="${esc(d.on_behalf_of || '')}" placeholder="e.g. Weeda Rahmaty-Delonge" />
      </div>
    </div>

    <div class="grid-2">
      <div class="field">
        <label>Document Date</label>
        <input type="date" id="fDate" value="${esc(d.doc_date || '')}" />
      </div>
      <div class="field">
        <label>Amount (EUR)</label>
        <input type="number" step="0.01" id="fAmount" value="${d.total_amount != null ? d.total_amount : ''}" />
      </div>
    </div>

    <div class="grid-2" id="rxMetaRow" style="display:${(d.doc_type==='prescription'||d.pharmacy_ik||d.rx_items)?'grid':'none'};">
      <div class="field">
        <label title="Pharmacy IK / Apotheken-Nummer (+...+ stamp)">Apotheken-Nr (IK)</label>
        <input type="text" id="fPharmacyIk" value="${esc(d.pharmacy_ik || '')}" placeholder="e.g. 4108746" />
      </div>
      <div class="field">
        <label title="Arzneimittel / Hilfsmittel / Heilmittel &amp; PZN items">Arznei-/Hilfsmittel (PZN)</label>
        <input type="text" id="fRxItems" value="${esc(d.rx_items || '')}" placeholder="e.g. PZN20166116 (Flucelvax)" />
      </div>
    </div>

    <div class="field">
      <label>Reference / Fallnummer / OGM</label>
      <input type="text" id="fRef" value="${esc(d.reference_number || '')}" />
    </div>

    <div class="field">
      <label>Recipient IBAN</label>
      <input type="text" id="fIban" value="${esc(d.iban || '')}" />
    </div>

    <label title="Checked: moves the PDF into the archive folder and updates its DB path. Unchecked: copies to archive and keeps the original in scans." style="display:flex;align-items:center;gap:8px;font-size:12px;cursor:pointer;margin-top:2px;">
      <input type="checkbox" id="fMoveFile" checked />
      <span>Move original PDF to archive (uncheck = copy, keeps original in scans)</span>
    </label>

    <div class="actions-row">
      <button class="btn btn-ok" title="Save edits, mark verified, retrain context model, archive PDF (move or copy), create statement, and generate SEPA QR" onclick="submitVerify(${d.id})">Verify &amp; Run Workflows</button>
      <button class="btn btn-warn" title="Mark ignored to remove from Pending without running workflows or retraining" onclick="ignoreDoc(${d.id})">Ignore</button>
      <button class="btn" title="Fast re-classification (&lt;1s) using learned token weights, seed keywords, and rules (no Ollama call)" onclick="reclassifyDoc(${d.id}, false)">Re-run Fast (Stage A)</button>
      <button class="btn" title="Re-classify using Ollama LLM (~46s warm on remote CPU) for semantic context and metadata extraction" onclick="reclassifyDoc(${d.id}, true)">Re-run Ollama</button>
      ${d.review_status !== 'pending' ? `<button class="btn" title="Set status back to pending to re-edit or re-verify (keeps existing archive files and statements)" onclick="resetDoc(${d.id})">Reset Pending</button>` : ''}
      <button class="btn btn-danger" title="Delete DB record (and optionally the PDF file on disk) after confirmation" onclick="openDeleteModal(${d.id})">Delete</button>
    </div>

    ${qrHtml}
    ${wfHtml ? `<div class="card"><div style="font-weight:600;margin-bottom:4px;">Recent Actions &amp; Workflows</div>${wfHtml}</div>` : ''}
  `;
}

function loadDocsSelectionHighlight() {
  document.querySelectorAll('.doc-item').forEach(el => {
    el.classList.toggle('active', el.getAttribute('onclick') === `selectDoc(${state.selectedId})`);
  });
}

function onReviewReceiverChange() {
  const rec = document.getElementById('fRecipient').value;
  const splitEl = document.getElementById('fSplitRule');
  if (rec === 'Dieter') splitEl.value = '100_0';
  else if (rec === 'Andrea') splitEl.value = '30_70';
}

async function submitVerify(id) {
  const body = {
    assigned_context_id: Number(document.getElementById('fContext').value),
    doc_type: document.getElementById('fDocType').value,
    payment_status: document.getElementById('fPayStatus').value,
    recipient_person: document.getElementById('fRecipient').value || null,
    split_rule: document.getElementById('fSplitRule').value || null,
    batch_id: document.getElementById('fBatchId').value.trim() || null,
    sender_name: document.getElementById('fSender').value.trim() || null,
    on_behalf_of: document.getElementById('fOnBehalfOf').value.trim() || null,
    pharmacy_ik: document.getElementById('fPharmacyIk').value.trim() || null,
    rx_items: document.getElementById('fRxItems').value.trim() || null,
    doc_date: document.getElementById('fDate').value.trim() || null,
    total_amount: document.getElementById('fAmount').value !== '' ? Number(document.getElementById('fAmount').value) : null,
    reference_number: document.getElementById('fRef').value.trim() || null,
    iban: document.getElementById('fIban').value.trim() || null,
    move_file: document.getElementById('fMoveFile').checked,
  };
  try {
    const res = await api(`/api/doc/${id}/verify`, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body),
    });
    const wfOk = (res.workflows || []).filter(w => w.status === 'success').length;
    const batchTxt = res.batch_result ? `, batched -> ${res.batch_result.batch_id}` : '';
    toast(`Verified #${id}! Model retrained (${res.retrain.tokens_updated || 0} weights), ${wfOk} workflow step(s)${batchTxt}.`);
    await loadOverview();
    await selectDoc(id);
    await loadDocs();
  } catch (e) {
    alert('Verify failed: ' + e.message);
  }
}

async function ignoreDoc(id) {
  await api(`/api/doc/${id}/ignore`, { method: 'POST' });
  toast(`Marked #${id} as ignored.`);
  state.selectedId = null;
  await loadOverview();
  await loadDocs();
}

async function resetDoc(id) {
  await api(`/api/doc/${id}/reset`, { method: 'POST' });
  toast(`Reset #${id} to pending.`);
  await loadOverview();
  await selectDoc(id);
  await loadDocs();
}

async function reclassifyDoc(id, useLlm) {
  toast(useLlm ? 'Running Ollama classification (may take ~45s)...' : 'Running Stage A classification...');
  await api(`/api/doc/${id}/reclassify`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ use_llm: useLlm }),
  });
  toast(`Re-classified #${id}.`);
  await selectDoc(id);
  await loadDocs();
}

let pendingDeleteId = null;

function openDeleteModal(id) {
  pendingDeleteId = id;
  const d = state.currentDoc?.doc;
  const stmtCount = (state.currentDoc?.statements || []).length;
  const extra = stmtCount ? ` (${stmtCount} linked ledger statement(s) & QR will also be removed)` : '';
  document.getElementById('deleteModalMsg').innerHTML =
    `<b>#${id} — ${esc(d?.file_name || '')}</b><br/><small>${esc(d?.file_path || '')}</small><br/><br/>Choose whether to remove only the database entry or also delete the PDF file from disk.${esc(extra)}`;
  document.getElementById('deleteModal').style.display = 'flex';
}

function closeDeleteModal() {
  pendingDeleteId = null;
  document.getElementById('deleteModal').style.display = 'none';
}

async function confirmDeleteDoc(deleteFile) {
  if (!pendingDeleteId) return;
  const id = pendingDeleteId;
  closeDeleteModal();
  try {
    const res = await api(`/api/doc/${id}/delete`, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ delete_file: deleteFile }),
    });
    toast(`Deleted #${id}${res.file_deleted ? ' + PDF file' : ' (DB entry only)'}.`);
    state.selectedId = null;
    document.getElementById('pdfFrame').src = 'about:blank';
    document.getElementById('ocrBox').textContent = '';
    document.getElementById('viewerTitle').textContent = 'Select a document';
    document.getElementById('detailPane').innerHTML =
      '<div class="card" style="color:var(--muted);">Document deleted. Select another document from the list.</div>';
    await loadOverview();
    await loadDocs();
  } catch (e) {
    alert('Delete failed: ' + e.message);
  }
}

async function pullDriveRefunds() {
  const btn = document.getElementById('btnPullDrive');
  btn.disabled = true;
  btn.textContent = 'Pulling Drive...';
  try {
    const res = await api('/api/ingest/drive_refunds', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({}) });
    const p = res.pull || {};
    const ing = res.ingest || {};
    toast(`Drive: ${p.unique_downloaded || 0} unique (${p.drive_duplicates_removed || 0} dup removed), indexed ${ing.indexed || 0}.`);
    await loadOverview();
    await loadDocs();
  } catch (e) {
    alert('Pull Drive failed: ' + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = 'Pull Drive Refunds';
  }
}

async function bookAllRefunds() {
  const btn = document.getElementById('btnBookRefunds');
  btn.disabled = true;
  btn.textContent = 'Booking Refunds...';
  try {
    const res = await api('/api/refunds/process_all', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({ move_file: true }) });
    toast(`Booked ${res.processed_count || 0} refunds (${Number(res.total_payout || 0).toFixed(2)} EUR), ${res.matched_batch_items || 0} batch matches, ${res.exceptions || 0} exception(s).`);
    await loadOverview();
    await loadDocs();
  } catch (e) {
    alert('Book refunds failed: ' + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = 'Book All Refunds';
  }
}

async function ingestNewPdfs() {
  const btn = document.getElementById('btnIngest');
  btn.disabled = true;
  btn.textContent = 'Scanning...';
  try {
    const res = await api('/api/ingest', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({}) });
    const dupMsg = res.duplicates ? `, skipped ${res.duplicates} duplicate(s)` : '';
    toast(`Ingested ${res.indexed || 0} new PDF(s), skipped ${res.skipped_unchanged || 0} unchanged${dupMsg}.`);
    if (res.duplicate_details && res.duplicate_details.length) {
      const lines = res.duplicate_details.map(d => `• ${d.file} (already doc_id=${d.existing_doc_id}: ${d.existing_path})`);
      alert('Duplicate PDFs skipped (already indexed by content hash):\n\n' + lines.join('\n'));
    }
    if (res.probable_duplicates && res.probable_duplicates.length) {
      const lines = res.probable_duplicates.map(d => `• ${d.file} (doc #${d.doc_id}) matches #${d.matched_doc_id} ${d.matched_file} [${d.matched_status}] (${d.match_reason})`);
      alert('⚠️ Possible re-scan duplicates detected (different PDF hash, matching invoice details):\n\n' + lines.join('\n'));
    }
    await loadOverview();
    await loadDocs();
  } catch (e) {
    alert('Ingest failed: ' + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = 'Scan New PDFs';
  }
}

async function addContextPrompt() {
  const name = prompt('New context name (e.g. Travel_Holidays):');
  if (!name) return;
  const description = prompt('Short description:') || '';
  const keywords_seed = prompt('Comma-separated seed keywords (optional):') || '';
  await api('/api/contexts', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ name, description, keywords_seed }),
  });
  toast(`Added context "${name}".`);
  await loadOverview();
  if (state.selectedId) await selectDoc(state.selectedId);
}

async function openDocInReview(docId) {
  document.getElementById('filterStatus').value = 'all';
  document.getElementById('filterContext').value = '';
  document.getElementById('searchQuery').value = '';
  switchTab('review');
  state.selectedId = docId;
  await loadDocs();
  await selectDoc(docId);
  const activeEl = document.querySelector('#docListPane .doc-item.active');
  if (activeEl) activeEl.scrollIntoView({ block: 'nearest' });
}

let pm4pyActiveImg = 'pm4py_dfg_freq.png';

async function loadPm4pyStatus() {
  const data = await api('/api/pm4py/status');
  renderPm4py(data);
}

async function runPm4pyReport() {
  const btn = document.getElementById('btnPm4pyRun');
  const genPdf = document.getElementById('pm4pyGenPdf').checked;
  btn.disabled = true;
  btn.textContent = genPdf ? 'Generating + PDF...' : 'Generating...';
  try {
    const res = await api('/api/pm4py/generate', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ generate_pdf: genPdf }),
    });
    toast(genPdf ? 'PM4Py analysis & PDF report generated.' : 'PM4Py analysis refreshed.');
    renderPm4py(res);
  } catch (e) {
    alert('PM4Py generation failed: ' + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = 'Generate Report';
  }
}

function showPm4pyImg(fname) {
  pm4pyActiveImg = fname;
  const img = document.getElementById('pm4pyImgPreview');
  if (img) img.src = `/api/pm4py/img/${encodeURIComponent(fname)}?t=${Date.now()}`;
  document.querySelectorAll('.pm4py-img-btn').forEach(b => {
    b.classList.toggle('btn-primary', b.dataset.img === fname);
  });
}

function renderPm4py(data) {
  document.getElementById('btnPm4pyPdf').style.display = data.has_pdf ? 'inline-block' : 'none';
  document.getElementById('btnPm4pyXes').style.display = data.has_xes ? 'inline-block' : 'none';
  const host = document.getElementById('pm4pyContent');
  if (!data.summary) {
    host.innerHTML = '<div class="card" style="color:var(--muted);">No PM4Py report generated yet. Click <b>Generate Report</b> above.</div>';
    return;
  }
  const s = data.summary;
  const dur = s.dur_stats || {};
  const metricRows = (s.metrics || []).map(m => `
    <tr>
      <td><b>${esc(m.label)}</b></td>
      <td><b>${Number(m.fitness).toFixed(3)}</b></td>
      <td><b>${Number(m.precision).toFixed(3)}</b></td>
      <td>${Number(m.generalization).toFixed(3)}</td>
      <td>${Number(m.simplicity).toFixed(3)}</td>
      <td>${m.places} / ${m.transitions}</td>
    </tr>
  `).join('');
  const varRows = (s.variants || []).slice(0, 8).map(v => `
    <tr>
      <td>V${v.rank}</td>
      <td><b>${v.count}</b></td>
      <td style="font-family:monospace;font-size:11px;">${esc((v.cases || []).join(', '))}</td>
      <td style="font-size:11px;">${esc((v.trace || []).join(' -> '))}</td>
    </tr>
  `).join('');
  const devRows = (s.deviations || []).map(dv => `
    <tr>
      <td style="font-family:monospace;font-size:11px;">${esc(dv.case_id)}</td>
      <td><b>${Number(dv.fitness).toFixed(3)}</b></td>
      <td style="font-size:11px;">${esc((dv.trace || []).join(' -> '))}</td>
    </tr>
  `).join('');

  host.innerHTML = `
    <div class="card" style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
      <span class="pill">Generated: <b>${esc(s.generated_at || '')}</b></span>
      <span class="pill">Raw Events: <b>${s.total_events}</b> (${s.total_cases} cases)</span>
      <span class="pill">Clean Log: <b>${s.clean_cases}</b> cases / <b>${s.variant_count}</b> variants</span>
      <span class="pill">Median Throughput: <b>${esc(dur.median || '—')}</b> (max ${esc(dur.max || '—')})</span>
    </div>

    <div class="batch-card">
      <div class="batch-head">
        <b>Discovered Process Diagrams</b>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button class="btn pm4py-img-btn ${pm4pyActiveImg==='pm4py_dfg_freq.png'?'btn-primary':''}" data-img="pm4py_dfg_freq.png" onclick="showPm4pyImg('pm4py_dfg_freq.png')">Frequency DFG</button>
          <button class="btn pm4py-img-btn ${pm4pyActiveImg==='pm4py_dfg_perf.png'?'btn-primary':''}" data-img="pm4py_dfg_perf.png" onclick="showPm4pyImg('pm4py_dfg_perf.png')">Performance DFG</button>
          <button class="btn pm4py-img-btn ${pm4pyActiveImg==='pm4py_bpmn_inductive.png'?'btn-primary':''}" data-img="pm4py_bpmn_inductive.png" onclick="showPm4pyImg('pm4py_bpmn_inductive.png')">BPMN (noise=0.2)</button>
          <button class="btn pm4py-img-btn ${pm4pyActiveImg==='pm4py_petri_inductive.png'?'btn-primary':''}" data-img="pm4py_petri_inductive.png" onclick="showPm4pyImg('pm4py_petri_inductive.png')">Petri Net (noise=0.0)</button>
        </div>
      </div>
      <div style="text-align:center;overflow:auto;max-height:720px;background:#fff;border:1px solid var(--border);border-radius:6px;padding:8px;">
        <img id="pm4pyImgPreview" src="/api/pm4py/img/${encodeURIComponent(pm4pyActiveImg)}?t=${Date.now()}" alt="PM4Py Diagram" style="max-width:100%;height:auto;" />
      </div>
    </div>

    <div class="batch-card">
      <div style="font-weight:700;margin-bottom:8px;">Wil van der Aalst's 4 Quality Dimensions</div>
      <table>
        <thead><tr><th>Model</th><th>Fitness</th><th>Precision</th><th>Generalization</th><th>Simplicity</th><th>Places / Trans.</th></tr></thead>
        <tbody>${metricRows}</tbody>
      </table>
    </div>

    <div class="batch-card">
      <div style="font-weight:700;margin-bottom:8px;">Top Trace Variants (showing up to 8 of ${s.variant_count})</div>
      <table>
        <thead><tr><th>Var</th><th>n</th><th>Cases</th><th>Activity Sequence</th></tr></thead>
        <tbody>${varRows}</tbody>
      </table>
    </div>

    <div class="batch-card">
      <div style="font-weight:700;margin-bottom:8px;">Conformance Deviations vs Simplified Model (noise=0.2, ${s.deviation_total || 0} traces &lt; 1.0 fitness)</div>
      <table>
        <thead><tr><th>Case</th><th>Fitness</th><th>Observed Trace</th></tr></thead>
        <tbody>${devRows || '<tr><td colspan="3" style="color:var(--muted);">No deviating traces.</td></tr>'}</tbody>
      </table>
    </div>
  `;
}

function _renderLedgerRow(s, opts = {}) {
  const amtCls = s.amount < 0 ? 'amt-neg' : 'amt-pos';
  const docCell = s.doc_id
    ? `${s.id} / <a href="#" title="Open Doc #${s.doc_id} (${esc(s.file_name || '')}) in Review Queue" onclick="event.preventDefault();openDocInReview(${s.doc_id})">#${s.doc_id}</a> <a href="/api/doc/${s.doc_id}/pdf" target="_blank" title="Open PDF file in new tab" style="font-size:11px;text-decoration:none;">[PDF]</a>`
    : `${s.id} / —`;
  const treePrefix = opts.branch ? `<span class="tree-branch">${opts.branch}</span>` : '';
  const qrCell = s.qr_code_path
    ? `<a href="/api/qr/${encodeURIComponent(s.qr_code_path.split('/').pop())}" target="_blank">View QR</a>`
    : '—';
  const markBtn = s.booking_status === 'to_be_paid'
    ? `<button class="btn btn-ok" style="padding:3px 8px;font-size:11px;" title="Mark this statement as paid (updates status from to_be_paid to paid)" onclick="markPaid(${s.id})">Mark Paid</button>`
    : '';
  const noteBadgeBtn = (s.note_count || 0) > 0
    ? `<button class="btn ${s.active_note_count > 0 ? 'btn-warn' : ''}" style="padding:3px 7px;font-size:11px;" title="Show notes linked to statement #${s.id}" onclick="filterNotesByStmt(${s.id})">Notes (${s.note_count})</button>`
    : '';
  const addNoteBtn = `<button class="btn" style="padding:3px 7px;font-size:11px;" title="Add a note linked to statement #${s.id}" onclick="openNoteModal(null, ${s.id})">+ Note</button>`;
  const actionCell = `<div style="display:flex;gap:4px;align-items:center;flex-wrap:wrap;">${markBtn}${noteBadgeBtn}${addNoteBtn}</div>`;
  const linkInfo = opts.linkBadge || '';
  const trClass = opts.rowClass ? ` class="${opts.rowClass}"` : '';
  return `<tr${trClass}>
    <td style="white-space:nowrap;">${treePrefix}${docCell}</td>
    <td>${esc(s.statement_date)}</td>
    <td>${esc(s.counterparty || '')}</td>
    <td>${esc(s.context_name || '')}</td>
    <td>${esc(s.reference_number || '')}</td>
    <td><code>${esc(s.iban || '')}</code></td>
    <td class="${amtCls}">${Number(s.amount).toFixed(2)} ${esc(s.currency)}</td>
    <td><span class="badge ${s.booking_status==='to_be_paid'?'b-pending':'b-verified'}">${esc(s.booking_status)}</span>${linkInfo}</td>
    <td>${qrCell}</td>
    <td>${actionCell}</td>
  </tr>`;
}

async function loadLedgerTab() {
  await Promise.all([loadStatements(), loadLedgerNotes()]);
}

function _defaultDueDateStr() {
  const d = new Date(Date.now() + 7 * 86400000);
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

function _noteStatusBadgeCls(st) {
  if (st === 'new') return 'b-pending';
  if (st === 'in work') return 'b-ctx';
  if (st === 'done') return 'b-verified';
  return 'b-ignored';
}

async function loadLedgerNotes() {
  const statusFilter = document.getElementById('notesStatusFilter')?.value || 'active';
  let url = '/api/notes?status=' + encodeURIComponent(statusFilter);
  if (state.notesStmtFilter) url += '&statement_id=' + encodeURIComponent(state.notesStmtFilter);
  const data = await api(url);
  const notes = data.notes || [];
  state.ledgerNotes = notes;
  state.smtpConfigured = Boolean(data.smtp_configured);

  document.getElementById('notesSummaryBadge').textContent = `${notes.length} shown`;
  const stmtBadgeEl = document.getElementById('notesStmtFilterBadge');
  const smtpText = state.smtpConfigured
    ? `<span class="badge b-verified" title="SMTP active via ${esc(data.smtp_config_path || '')}">SMTP Ready</span>`
    : `<span class="badge b-pending" title="${esc(data.smtp_reason || 'Configure password in ~/.config/pdf-workflow/smtp.json')}">SMTP: Setup Needed</span>`;
  if (state.notesStmtFilter) {
    stmtBadgeEl.style.display = 'inline-flex';
    stmtBadgeEl.innerHTML = `${smtpText} <span class="badge b-ctx" style="margin-left:4px;">Stmt #${state.notesStmtFilter} <a href="#" onclick="event.preventDefault();clearNotesStmtFilter()" style="margin-left:4px;text-decoration:none;color:inherit;">✕</a></span>`;
  } else {
    stmtBadgeEl.style.display = 'inline-flex';
    stmtBadgeEl.innerHTML = smtpText;
  }

  const todayIso = new Date().toISOString().slice(0, 10);
  const tbody = document.getElementById('notesBody');
  if (!notes.length) {
    tbody.innerHTML = `<tr><td colspan="8" style="color:var(--muted);padding:12px;">No notes match this filter. Click <b>+ Add Note</b> to add one.</td></tr>`;
    return;
  }

  tbody.innerHTML = notes.map(n => {
    const isOverdue = n.due_date && n.due_date < todayIso && (n.status === 'new' || n.status === 'in work');
    const dueHtml = n.due_date
      ? `<span class="badge ${isOverdue ? 'b-resub' : 'b-ignored'}" title="${isOverdue ? 'Overdue' : 'Due date'}">${esc(n.due_date)}</span>`
      : '—';
    const stmtLink = n.statement_id
      ? `<span class="badge b-ctx" title="${esc(n.statement_counterparty || '')}">Stmt #${n.statement_id}${n.statement_amount != null ? ' (' + Number(n.statement_amount).toFixed(2) + ')' : ''}</span>`
      : '';
    const docLink = n.doc_id
      ? `<a href="#" style="font-size:11px;" onclick="event.preventDefault();openDocInReview(${n.doc_id})">Doc #${n.doc_id}</a>`
      : '';
    const delRestoreBtn = n.status !== 'deleted'
      ? `<button class="btn btn-danger" style="padding:3px 7px;font-size:11px;" title="Mark note as deleted (keeps JSON file & DB record)" onclick="deleteLedgerNote(${n.id})">Delete</button>`
      : `<button class="btn" style="padding:3px 7px;font-size:11px;" title="Restore note back to status new" onclick="quickNoteStatus(${n.id}, 'new')">Restore</button>`;
    return `<tr style="${n.status==='deleted' ? 'opacity:0.6;' : ''}">
      <td style="white-space:nowrap;">
        <b>#${n.id}</b>
        <div><a href="/api/note/${n.id}/json" target="_blank" style="font-size:11px;" title="${esc(n.json_path || '')}">[JSON]</a></div>
      </td>
      <td style="max-width:340px;">
        <div style="font-weight:600;">${esc(n.topic)} ${stmtLink} ${docLink}</div>
        ${n.body ? `<div style="font-size:12px;color:var(--muted);white-space:pre-wrap;margin-top:3px;">${esc(n.body)}</div>` : ''}
      </td>
      <td><span class="badge b-ignored">${esc(n.note_type)}</span></td>
      <td>
        <select onchange="quickNoteStatus(${n.id}, this.value)" style="padding:3px 6px;font-size:12px;" title="Update note status">
          <option value="new" ${n.status==='new'?'selected':''}>new</option>
          <option value="in work" ${n.status==='in work'?'selected':''}>in work</option>
          <option value="done" ${n.status==='done'?'selected':''}>done</option>
          <option value="deleted" ${n.status==='deleted'?'selected':''}>deleted</option>
        </select>
      </td>
      <td style="white-space:nowrap;">${dueHtml}</td>
      <td>
        <code style="font-size:11px;">${esc(n.mail_address || '')}</code>
        ${n.mail_sent_at ? `<div style="font-size:10px;color:var(--ok);">Sent: ${esc(n.mail_sent_at.replace('T', ' ').slice(0, 16))}</div>` : `<div style="font-size:10px;color:var(--muted);">Not sent</div>`}
      </td>
      <td style="font-size:11px;color:var(--muted);white-space:nowrap;">
        <div>C: ${esc((n.created_at || '').replace('T', ' ').slice(0, 16))}</div>
        <div>U: ${esc((n.updated_at || '').replace('T', ' ').slice(0, 16))}</div>
      </td>
      <td style="white-space:nowrap;">
        <div style="display:flex;gap:4px;">
          <button class="btn" style="padding:3px 8px;font-size:11px;" onclick="openNoteModal(${n.id})">Edit</button>
          ${n.status !== 'deleted' ? `<button class="btn btn-primary" style="padding:3px 7px;font-size:11px;" title="Send note via email to ${esc(n.mail_address || '')}" onclick="sendNoteMail(${n.id})">${n.mail_sent_at ? 'Re-send' : 'Send'}</button>` : ''}
          ${delRestoreBtn}
        </div>
      </td>
    </tr>`;
  }).join('');
}

function filterNotesByStmt(stmtId) {
  state.notesStmtFilter = stmtId;
  const sel = document.getElementById('notesStatusFilter');
  if (sel && sel.value === 'active') sel.value = 'non_deleted';
  loadLedgerNotes();
  document.getElementById('ledgerNotesPanel')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

function clearNotesStmtFilter() {
  state.notesStmtFilter = null;
  loadLedgerNotes();
}

function _populateNoteStmtDropdown(selectedStmtId) {
  const sel = document.getElementById('nStmtId');
  const opts = ['<option value="">(General Ledger Note)</option>'];
  for (const s of (state.ledgerStatements || [])) {
    const lbl = `#${s.id} · ${s.statement_date || ''} · ${(s.counterparty || '').slice(0, 28)} (${Number(s.amount).toFixed(2)} ${s.currency || 'EUR'})`;
    opts.push(`<option value="${s.id}" ${Number(selectedStmtId) === Number(s.id) ? 'selected' : ''}>${esc(lbl)}</option>`);
  }
  sel.innerHTML = opts.join('');
}

function openNoteModal(noteId = null, prefillStmtId = null) {
  state.editingNoteId = noteId;
  const note = noteId ? (state.ledgerNotes || []).find(n => Number(n.id) === Number(noteId)) : null;
  const delBtn = document.getElementById('btnModalDeleteNote');
  const metaEl = document.getElementById('noteModalMeta');
  if (note) {
    document.getElementById('noteModalTitle').textContent = `Edit Note #${note.id}`;
    document.getElementById('nTopic').value = note.topic || '';
    document.getElementById('nType').value = note.note_type || 'todo';
    document.getElementById('nStatus').value = note.status || 'new';
    document.getElementById('nDueDate').value = note.due_date || '';
    document.getElementById('nMail').value = note.mail_address || 'dieter.tholen@web.de';
    document.getElementById('nBody').value = note.body || '';
    _populateNoteStmtDropdown(note.statement_id || '');
    metaEl.innerHTML = `Created: <b>${esc(note.created_at)}</b> · Updated: <b>${esc(note.updated_at)}</b>${note.mail_sent_at ? ` · Sent: <b>${esc(note.mail_sent_at)}</b>` : ''} · JSON: <a href="/api/note/${note.id}/json" target="_blank">${esc(note.json_path || '')}</a>`;
    document.getElementById('nSendMail').checked = false;
    delBtn.style.display = note.status !== 'deleted' ? 'inline-block' : 'none';
  } else {
    document.getElementById('noteModalTitle').textContent = prefillStmtId ? `New Note for Statement #${prefillStmtId}` : 'New Ledger Note';
    const stmt = prefillStmtId ? (state.ledgerStatements || []).find(s => Number(s.id) === Number(prefillStmtId)) : null;
    document.getElementById('nTopic').value = stmt ? `Stmt #${stmt.id} — ${stmt.counterparty || 'Statement'} (${Number(stmt.amount).toFixed(2)} EUR)` : '';
    document.getElementById('nType').value = 'todo';
    document.getElementById('nStatus').value = 'new';
    document.getElementById('nDueDate').value = _defaultDueDateStr();
    document.getElementById('nMail').value = 'dieter.tholen@web.de';
    document.getElementById('nBody').value = '';
    _populateNoteStmtDropdown(prefillStmtId || '');
    metaEl.textContent = 'Stored as a JSON file in notes/ and referenced in the database.';
    document.getElementById('nSendMail').checked = true;
    delBtn.style.display = 'none';
  }
  document.getElementById('noteModal').style.display = 'flex';
  document.getElementById('nTopic').focus();
}

function closeNoteModal() {
  document.getElementById('noteModal').style.display = 'none';
  state.editingNoteId = null;
}

async function saveNoteModal() {
  const payload = {
    topic: document.getElementById('nTopic').value.trim(),
    type: document.getElementById('nType').value.trim() || 'todo',
    status: document.getElementById('nStatus').value,
    due_date: document.getElementById('nDueDate').value || null,
    mail_address: document.getElementById('nMail').value.trim() || 'dieter.tholen@web.de',
    statement_id: document.getElementById('nStmtId').value ? Number(document.getElementById('nStmtId').value) : null,
    body: document.getElementById('nBody').value,
    send_mail: document.getElementById('nSendMail').checked,
  };
  if (!payload.topic) return alert('Please enter a Topic.');
  let res;
  if (state.editingNoteId) {
    res = await api(`/api/note/${state.editingNoteId}`, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload),
    });
  } else {
    res = await api('/api/notes', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload),
    });
  }
  const m = res.mail;
  if (m && m.sent) {
    toast(`Note #${res.note.id} saved & emailed to ${m.to}.`);
  } else if (m && m.error) {
    toast(`Note #${res.note.id} saved, mail NOT sent: ${m.error}`);
  } else {
    toast(`Note #${res.note.id} saved.`);
  }
  closeNoteModal();
  await loadLedgerTab();
}

async function sendNoteMail(noteId) {
  try {
    const res = await api(`/api/note/${noteId}/send_mail`, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: '{}',
    });
    toast(`Note #${noteId} emailed to ${res.mail.to}.`);
    await loadLedgerTab();
  } catch (err) {
    alert(`Could not send Note #${noteId} email:\n${err.message}`);
  }
}

async function quickNoteStatus(noteId, newStatus) {
  await api(`/api/note/${noteId}`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ status: newStatus }),
  });
  toast(`Note #${noteId} status -> ${newStatus}.`);
  await loadLedgerTab();
}

async function deleteLedgerNote(noteId) {
  await api(`/api/note/${noteId}/delete`, { method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}' });
  toast(`Note #${noteId} marked deleted.`);
  await loadLedgerTab();
}

async function softDeleteNoteFromModal() {
  if (!state.editingNoteId) return;
  const nid = state.editingNoteId;
  closeNoteModal();
  await deleteLedgerNote(nid);
}

function _buildCombinedRecoveryBadge(inv, refundsForInv, showSingleLinkAmt = null) {
  if (!refundsForInv || !refundsForInv.length) return '';
  const invAbs = Math.abs(Number(inv.amount || 0));
  const totalAlloc = refundsForInv.reduce((acc, x) => acc + Number(x.allocated_amount || 0), 0);
  const diff = Number((totalAlloc - invAbs).toFixed(2));
  const anyExc = refundsForInv.some(x => String(x.match_method || '').includes('exception'));
  const allSelbst = !anyExc && refundsForInv.every(x => String(x.match_method || '').includes('selbstbehalt'));
  const countTag = refundsForInv.length > 1 ? `${refundsForInv.length}x ` : '';

  let statusCls = 'b-pending';
  let statusTxt = `${Math.abs(diff).toFixed(2)} open`;
  if (Math.abs(diff) <= 0.02 && invAbs > 0) {
    statusCls = 'b-verified';
    statusTxt = '100% ✓';
  } else if (allSelbst) {
    statusCls = 'b-verified';
    statusTxt = 'Selbstbehalt ✓';
  } else if (anyExc || diff > 0.02) {
    statusCls = 'b-resub';
    statusTxt = `Diff ${diff >= 0 ? '+' : ''}${diff.toFixed(2)}`;
  }

  const partBadge = showSingleLinkAmt != null
    ? ` <span class="badge ${anyExc ? 'b-resub' : 'b-ctx'}" title="Allocated from this refund">↳ +${Number(showSingleLinkAmt).toFixed(2)}</span>`
    : '';
  const summaryTitle = refundsForInv.map(x => `Refund #${x.refund_statement_id}: +${Number(x.allocated_amount || 0).toFixed(2)} (${x.match_method || ''})`).join('\n');
  return `${partBadge} <span class="badge ${statusCls}" title="${esc(summaryTitle)}">${countTag}Total ${totalAlloc.toFixed(2)} / ${invAbs.toFixed(2)} (${statusTxt})</span>`;
}

async function loadStatements() {
  const data = await api('/api/statements');
  const tbody = document.getElementById('ledgerBody');
  const stmts = data.statements || [];
  state.ledgerStatements = stmts;
  const links = data.links || [];
  const mode = document.getElementById('ledgerViewMode')?.value || 'refunds';

  const byId = new Map(stmts.map(s => [s.id, s]));
  const childrenByRefund = new Map();
  const refundsByInvoice = new Map();
  const linkedInvoiceIds = new Set();
  for (const lk of links) {
    if (!childrenByRefund.has(lk.refund_statement_id)) childrenByRefund.set(lk.refund_statement_id, []);
    childrenByRefund.get(lk.refund_statement_id).push(lk);
    if (!refundsByInvoice.has(lk.invoice_statement_id)) refundsByInvoice.set(lk.invoice_statement_id, []);
    refundsByInvoice.get(lk.invoice_statement_id).push(lk);
    linkedInvoiceIds.add(lk.invoice_statement_id);
  }

  if (mode === 'flat' || !links.length) {
    tbody.innerHTML = stmts.map(s => _renderLedgerRow(s, {
      linkBadge: s.amount < 0 ? _buildCombinedRecoveryBadge(s, refundsByInvoice.get(s.id) || []) : ''
    })).join('');
    return;
  }

  const htmlRows = [];
  if (mode === 'invoices') {
    const linkedInvoices = stmts.filter(s => s.amount < 0 && refundsByInvoice.has(s.id));
    const matchedRefundIds = new Set();
    for (const inv of linkedInvoices) {
      const invLinks = refundsByInvoice.get(inv.id) || [];
      const combBadge = _buildCombinedRecoveryBadge(inv, invLinks);
      htmlRows.push(_renderLedgerRow(inv, { rowClass: 'ledger-refund-head', linkBadge: combBadge }));
      invLinks.forEach((lk, idx) => {
        const ref = byId.get(lk.refund_statement_id);
        if (!ref) return;
        matchedRefundIds.add(ref.id);
        const branch = idx === invLinks.length - 1 ? '└─' : '├─';
        const isExc = String(lk.match_method || '').includes('exception');
        const refChildBadge = ` <span class="badge ${isExc ? 'b-resub' : 'b-ctx'}" title="${esc(lk.match_method || '')} for invoice #${inv.id}">↳ +${Number(lk.allocated_amount).toFixed(2)}</span>`;
        htmlRows.push(_renderLedgerRow(ref, { rowClass: 'ledger-child', branch, linkBadge: refChildBadge }));
      });
    }
    for (const s of stmts) {
      if (refundsByInvoice.has(s.id) || matchedRefundIds.has(s.id)) continue;
      const badge = s.amount > 0 ? ' <span class="badge b-ignored">unlinked refund</span>' : '';
      htmlRows.push(_renderLedgerRow(s, { linkBadge: badge }));
    }
    tbody.innerHTML = htmlRows.join('');
    return;
  }

  // Default ('refunds'): Refund first, linked invoice statements directly underneath with combined Total badge
  const matchedRefunds = stmts.filter(s => s.amount > 0 && childrenByRefund.has(s.id));
  for (const ref of matchedRefunds) {
    const refLinks = childrenByRefund.get(ref.id) || [];
    const allocSum = refLinks.reduce((acc, x) => acc + Number(x.allocated_amount || 0), 0);
    const refBadge = ` <span class="badge b-verified" title="Matched to ${refLinks.length} invoice statement(s)">Linked ${refLinks.length} (+${allocSum.toFixed(2)})</span>`;
    htmlRows.push(_renderLedgerRow(ref, { rowClass: 'ledger-refund-head', linkBadge: refBadge }));
    refLinks.forEach((lk, idx) => {
      const inv = byId.get(lk.invoice_statement_id);
      if (!inv) return;
      const branch = idx === refLinks.length - 1 ? '└─' : '├─';
      const invBadge = _buildCombinedRecoveryBadge(inv, refundsByInvoice.get(inv.id) || [lk], lk.allocated_amount);
      htmlRows.push(_renderLedgerRow(inv, { rowClass: 'ledger-child', branch, linkBadge: invBadge }));
    });
  }

  // Remaining unmatched refunds & statements in date-descending order
  const matchedRefundIds = new Set(matchedRefunds.map(r => r.id));
  for (const s of stmts) {
    if (matchedRefundIds.has(s.id) || linkedInvoiceIds.has(s.id)) continue;
    const badge = s.amount > 0 ? ' <span class="badge b-ignored">unlinked refund</span>' : '';
    htmlRows.push(_renderLedgerRow(s, { linkBadge: badge }));
  }

  tbody.innerHTML = htmlRows.join('');
}

async function markPaid(stmtId) {
  await api(`/api/statement/${stmtId}/status`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ booking_status: 'already_paid' }),
  });
  toast(`Statement #${stmtId} marked paid.`);
  await loadOverview();
  await loadStatements();
}

async function loadPrepCandidates() {
  const inc = document.getElementById('prepIncludeBatched').checked ? '1' : '0';
  const data = await api('/api/batches/prep?include_batched=' + inc);
  state.prepDocs = data.candidates || [];
  const bidEl = document.getElementById('prepBatchId');
  if (!bidEl.value && data.suggestion) bidEl.value = data.suggestion.default_batch_id;
  const tbody = document.getElementById('prepBody');
  if (!state.prepDocs.length) {
    tbody.innerHTML = '<tr><td colspan="9" style="color:var(--muted);padding:16px;">No verified medical invoices waiting for batching. Verify invoices in Review Queue first.</td></tr>';
    return;
  }
  tbody.innerHTML = state.prepDocs.map(d => {
    const checkedAttr = d.is_already_batched ? '' : 'checked';
    return `<tr>
      <td><input type="checkbox" class="prep-chk" data-doc-id="${d.id}" ${checkedAttr} /></td>
      <td>${d.id}</td>
      <td>${esc(d.doc_date || '')}</td>
      <td><b>${esc(d.sender_name || d.file_name)}</b>${d.on_behalf_of ? `<div style="font-size:11px;color:var(--accent);">im Auftrag: ${esc(d.on_behalf_of)}</div>` : ''}${d.rx_items ? `<div style="font-size:11px;color:var(--warn);">Rx: ${esc(d.rx_items)}</div>` : ''}<div style="font-size:11px;color:var(--muted);">${esc(d.reference_number || '')}${d.pharmacy_ik ? ' · IK:' + esc(d.pharmacy_ik) : ''}</div></td>
      <td>
        <select id="prepRec_${d.id}" onchange="onPrepChange(${d.id}, true)" style="width:95px;">
          <option value="Dieter" ${d.recipient_person==='Dieter'?'selected':''}>Dieter</option>
          <option value="Andrea" ${d.recipient_person==='Andrea'?'selected':''}>Andrea</option>
          <option value="Other" ${d.recipient_person==='Other'?'selected':''}>Other</option>
        </select>
      </td>
      <td>
        <select id="prepSplit_${d.id}" onchange="onPrepChange(${d.id}, false)" style="width:150px;">
          <option value="100_0" ${d.split_rule==='100_0'?'selected':''}>100% Insurance</option>
          <option value="30_70" ${d.split_rule==='30_70'?'selected':''}>30% Ins + 70% LBV</option>
          <option value="0_0" ${d.split_rule==='0_0'?'selected':''}>0% (No Claim)</option>
        </select>
      </td>
      <td><b>${Number(d.total_amount || 0).toFixed(2)}</b></td>
      <td id="prepExp_${d.id}" style="font-size:12px;">Ins: <b>${d.expected_ins_amount.toFixed(2)}</b> / LBV: <b>${d.expected_lbv_amount.toFixed(2)}</b></td>
      <td>${d.latest_batch_info ? `<span class="badge b-ctx">${esc(d.latest_batch_info)}</span>` : '<span style="color:var(--muted);">Unbatched</span>'}</td>
    </tr>`;
  }).join('');
}

function togglePrepAll(checked) {
  document.querySelectorAll('.prep-chk').forEach(el => { el.checked = checked; });
}

function onPrepChange(docId, recChanged) {
  const doc = state.prepDocs.find(x => x.id === docId);
  const rec = document.getElementById(`prepRec_${docId}`).value;
  const splitEl = document.getElementById(`prepSplit_${docId}`);
  if (recChanged) {
    if (rec === 'Dieter') splitEl.value = '100_0';
    else if (rec === 'Andrea') splitEl.value = '30_70';
  }
  const amt = Number((doc && doc.total_amount) || 0);
  const rule = splitEl.value;
  let ins = 0, lbv = 0;
  if (rule === '100_0') ins = amt;
  else if (rule === '30_70') { ins = Math.round(amt * 30) / 100; lbv = amt - ins; }
  document.getElementById(`prepExp_${docId}`).innerHTML = `Ins: <b>${ins.toFixed(2)}</b> / LBV: <b>${lbv.toFixed(2)}</b>`;
}

async function useNextBatchId() {
  const data = await api('/api/batches/prep?include_batched=0');
  if (data.suggestion) document.getElementById('prepBatchId').value = data.suggestion.next_batch_id;
}

async function addSelectedToBatch() {
  const batchId = document.getElementById('prepBatchId').value.trim();
  if (!batchId) return alert('Please enter a Batch ID (e.g. 261220#1)');
  const items = [];
  document.querySelectorAll('.prep-chk:checked').forEach(el => {
    const id = Number(el.dataset.docId);
    items.push({
      doc_id: id,
      recipient_person: document.getElementById(`prepRec_${id}`).value,
      split_rule: document.getElementById(`prepSplit_${id}`).value,
    });
  });
  if (!items.length) return alert('Select at least one invoice.');
  const res = await api('/api/batches/add', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ batch_id: batchId, items }),
  });
  toast(`Added ${res.added} invoice(s) to Batch ${batchId}.`);
  await loadOverview();
  switchTab('batches');
}

async function loadBatches() {
  const data = await api('/api/batches');
  state.batchesData = data;
  const rc = data.rclone || {};
  const rcEl = document.getElementById('rcloneBadge');
  if (rcEl) {
    if (rc.remote_configured) {
      rcEl.className = 'badge b-verified';
      rcEl.textContent = `Drive (${rc.target_remote}:) Ready`;
      rcEl.title = `rclone configured at ${rc.rclone_bin || ''}`;
    } else if (rc.installed) {
      rcEl.className = 'badge b-pending';
      rcEl.textContent = 'Drive: Run rclone config (remote: gdrive)';
      rcEl.title = `rclone found at ${rc.rclone_bin || ''}, but remote 'gdrive' is not configured yet`;
    } else {
      rcEl.className = 'badge b-resub';
      rcEl.textContent = 'Drive: rclone not installed';
    }
  }
  const host = document.getElementById('batchesList');
  if (!(data.batches || []).length) {
    host.innerHTML = '<div class="card" style="color:var(--muted);">No batches created yet. Group verified medical invoices in <b>Batch Prep</b> or during Review.</div>';
    return;
  }
  host.innerHTML = data.batches.map(b => {
    const bidEsc = esc(b.batch_id);
    const hasIns = b.processes.some(p => p.process_type === 'insurance' && p.status !== 'closed');
    const hasLbv = b.processes.some(p => p.process_type === 'lbv' && p.status !== 'closed');
    const needsLbv = b.items.some(it => it.expected_lbv_amount > 0);
    const insChecked = hasIns || !b.processes.length ? 'checked' : '';
    const lbvChecked = hasLbv || (!b.processes.length && needsLbv) ? 'checked' : '';

    const procBadges = b.processes.length
      ? b.processes.map(p => {
          const cls = (p.status==='send_out'||p.status==='submitted') ? 'b-pending' : (p.status==='closed'||p.status==='notification_received' ? 'b-verified' : 'b-ctx');
          const sendBtn = (p.status === 'prepare' || p.status === 'prepare_info' || p.status === 'pending_send')
            ? ` <button class="btn btn-ok" style="padding:1px 6px;font-size:10px;margin-left:3px;" title="Manually confirm this ${esc(p.process_type)} package has been sent out" onclick="setProcessStatus(${p.id}, 'send_out')">Mark Send Out</button>`
            : '';
          return `<span class="badge ${cls}" title="${esc(p.target_folder || '')}">${esc(p.process_type.toUpperCase())} R${p.process_round}: ${esc(p.status)}</span>${sendBtn}`;
        }).join(' ')
      : '<span style="color:var(--muted);font-size:12px;">No processes assigned yet</span>';

    const rowsHtml = b.items.map(it => {
      const stCls = it.item_status === 'finished' ? 'b-verified' : (it.item_status === 'resubmitted' ? 'b-resub' : (it.item_status === 'ignored' ? 'b-ignored' : 'b-pending'));
      const isDone = ['finished', 'ignored', 'resubmitted'].includes(it.item_status);
      const insDiff = it.received_ins_amount - it.expected_ins_amount;
      const lbvDiff = it.received_lbv_amount - it.expected_lbv_amount;
      const insReimbs = (it.reimbursements || []).filter(r => r.source === 'insurance');
      const insExc = insReimbs.some(r => r.verification_status === 'exception');
      const insOk = !insExc && insReimbs.some(r => r.verification_status === 'verified_ok');
      const insBadge = insExc
        ? ` <span class="badge b-resub" title="${esc(insReimbs.map(r => r.notes || '').join(' | '))}">EXCEPTION</span>`
        : (insOk ? ` <span class="badge b-verified" title="${esc(insReimbs.map(r => r.notes || '').join(' | '))}">OK</span>` : '');
      return `<tr>
        <td><b>#${it.attempt_seq}</b> <span class="badge ${stCls}">${esc(it.item_status)}</span></td>
        <td><b>${esc(it.sender_name || it.file_name)}</b>${it.on_behalf_of ? `<div style="font-size:11px;color:var(--accent);">im Auftrag: ${esc(it.on_behalf_of)}</div>` : ''}${it.rx_items ? `<div style="font-size:11px;color:var(--warn);">Rx: ${esc(it.rx_items)}</div>` : ''}<div style="font-size:11px;color:var(--muted);">doc #${it.doc_id} · ${esc(it.doc_date || '')} · ${esc(it.reference_number || '')}${it.pharmacy_ik ? ' · IK:' + esc(it.pharmacy_ik) : ''}</div></td>
        <td>${esc(it.recipient_person || '')}<div style="font-size:11px;color:var(--muted);">${esc(it.split_rule)}</div></td>
        <td><b>${Number(it.total_amount || 0).toFixed(2)}</b></td>
        <td>
          Exp: <b>${Number(it.expected_ins_amount).toFixed(2)}</b><br/>
          Rec: <b style="color:${insExc ? 'var(--danger)' : (insDiff >= -0.01 && it.expected_ins_amount > 0 && it.received_ins_amount > 0 ? 'var(--ok)' : 'inherit')}">${Number(it.received_ins_amount).toFixed(2)}</b>${insBadge}
          ${!isDone && it.expected_ins_amount > 0 ? `<button class="btn" style="padding:1px 6px;font-size:11px;margin-left:4px;" title="Record Insurance reimbursement payout" onclick="openReimbModal(${it.id}, 'insurance', ${it.expected_ins_amount})">+ Ins</button>` : ''}
        </td>
        <td>
          ${it.expected_lbv_amount > 0
            ? `Exp: <b>${Number(it.expected_lbv_amount).toFixed(2)}</b><br/>Rec: <b style="color:${lbvDiff >= -0.01 && it.received_lbv_amount > 0 ? 'var(--ok)' : 'inherit'}">${Number(it.received_lbv_amount).toFixed(2)}</b>` +
              (!isDone ? `<button class="btn" style="padding:1px 6px;font-size:11px;margin-left:4px;" title="Record LBV reimbursement payout" onclick="openReimbModal(${it.id}, 'lbv', ${it.expected_lbv_amount})">+ LBV</button>` : '')
            : '<span style="color:var(--muted);">— (0%)</span>'}
        </td>
        <td>
          ${!isDone ? `
            <div style="display:flex;gap:4px;flex-wrap:wrap;">
              <button class="btn btn-ok" style="padding:3px 8px;font-size:11px;" title="Positive match: mark this invoice attempt Finished" onclick="resolveBatchItem(${it.id}, 'finish')">Finish</button>
              <button class="btn btn-warn" style="padding:3px 8px;font-size:11px;" title="Option 2: Accept discrepancy / skip reimbursement" onclick="resolveBatchItem(${it.id}, 'ignore')">Ignore</button>
              <button class="btn btn-danger" style="padding:3px 8px;font-size:11px;" title="Option 1: Mark resubmitted and create next attempt_seq in this same Batch ID" onclick="resolveBatchItem(${it.id}, 'retry')">Retry (#${it.attempt_seq + 1})</button>
            </div>
          ` : '<span style="color:var(--muted);font-size:11px;">Closed</span>'}
        </td>
      </tr>`;
    }).join('');

    return `
      <div class="batch-card">
        <div class="batch-head">
          <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
            <span style="font-size:15px;font-weight:700;">Batch ${bidEsc}</span>
            <span class="badge ${b.status==='finished'?'b-verified':'b-pending'}">${esc(b.status)}</span>
            ${procBadges}
          </div>
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:12px;">
            <label title="Assign Insurance claim workflow"><input type="checkbox" id="procIns_${bidEsc}" ${insChecked} /> Insurance</label>
            <label title="Assign State Office (LBV) claim workflow"><input type="checkbox" id="procLbv_${bidEsc}" ${lbvChecked} /> LBV</label>
            <button class="btn" style="padding:4px 9px;font-size:11px;" title="Assign selected 0:n workflows (0 = close open items without claim)" onclick="saveBatchProcs('${bidEsc}', false)">Assign 0:n</button>
            <button class="btn btn-primary" style="padding:4px 9px;font-size:11px;" title="Copy &amp; rename batch PDFs to My Drive/workflow/${bidEsc}/to_insurance|to_LBV/{batch_item_id}.pdf and set status = prepare" onclick="prepareBatch('${bidEsc}', false)">Prepare (Drive)</button>
            <button class="btn btn-warn" style="padding:4px 9px;font-size:11px;" title="Prepare &amp; append a machine-readable info page at the end of prescriptions ({batch_item_id}_with_info.pdf) and set status = prepare_info" onclick="prepareBatch('${bidEsc}', true)">Prepare + Info (Drive)</button>
            <button class="btn btn-ok" style="padding:4px 9px;font-size:11px;" title="Mark all selected processes as send_out" onclick="saveBatchProcs('${bidEsc}', true)">All Send Out</button>
          </div>
        </div>
        <table>
          <thead>
            <tr>
              <th>Attempt</th>
              <th>Invoice</th>
              <th>Receiver / Split</th>
              <th>Total</th>
              <th>Insurance</th>
              <th>LBV (Beihilfe)</th>
              <th>Per-Invoice Decision</th>
            </tr>
          </thead>
          <tbody>${rowsHtml}</tbody>
        </table>
      </div>
    `;
  }).join('');
}

async function saveBatchProcs(batchId, markSubmitted) {
  const pts = [];
  if (document.getElementById(`procIns_${batchId}`)?.checked) pts.push('insurance');
  if (document.getElementById(`procLbv_${batchId}`)?.checked) pts.push('lbv');
  const res = await api('/api/batch/processes', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ batch_id: batchId, process_types: pts, mark_submitted: markSubmitted }),
  });
  toast(`Batch ${batchId}: ${pts.length ? pts.join(' + ') : '0 processes'} (${res.batch_status}).`);
  await loadOverview();
  await loadBatches();
}

async function prepareBatch(batchId, includeInfo = false) {
  const pts = [];
  if (document.getElementById(`procIns_${batchId}`)?.checked) pts.push('insurance');
  if (document.getElementById(`procLbv_${batchId}`)?.checked) pts.push('lbv');
  if (!pts.length) return alert('Select Insurance and/or LBV before running Prepare.');
  try {
    toast(`Preparing files${includeInfo ? ' (+ Info sheet)' : ''} for Batch ${batchId} & uploading to Google Drive...`);
    const res = await api('/api/batch/prepare', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ batch_id: batchId, process_types: pts, include_info: includeInfo, upload_to_drive: true }),
    });
    const summary = (res.processes || [])
      .map(p => `${p.process_type}: ${p.status} (${(p.files || []).length} file(s))`)
      .join(', ');
    toast(`Prepared ${batchId} -> ${summary}`);
    await loadBatches();
  } catch (e) {
    alert('Prepare failed: ' + e.message);
  }
}

async function setProcessStatus(processId, newStatus) {
  await api(`/api/batch/process/${processId}/status`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ status: newStatus }),
  });
  toast(`Process #${processId} -> ${newStatus}.`);
  await loadOverview();
  await loadBatches();
}

let pendingReimbItemId = null;
function openReimbModal(itemId, source, expectedAmt) {
  pendingReimbItemId = itemId;
  document.getElementById('rSource').value = source;
  document.getElementById('rAmount').value = Number(expectedAmt || 0).toFixed(2);
  document.getElementById('rDate').value = new Date().toISOString().slice(0, 10);
  document.getElementById('rNotes').value = '';
  const notifs = (state.batchesData && state.batchesData.notification_docs) || [];
  document.getElementById('rNotifDocId').innerHTML = '<option value="">(Manual / No PDF linked)</option>' +
    notifs.map(n => `<option value="${n.id}">#${n.id} ${esc(n.file_name)} (${esc(n.doc_date || '')})</option>`).join('');
  document.getElementById('reimbModalMsg').textContent = `Batch item #${itemId} — expected ${source.toUpperCase()}: ${Number(expectedAmt || 0).toFixed(2)} EUR`;
  document.getElementById('reimbModal').style.display = 'flex';
}

function closeReimbModal() {
  pendingReimbItemId = null;
  document.getElementById('reimbModal').style.display = 'none';
}

async function submitReimbursement() {
  if (!pendingReimbItemId) return;
  const itemId = pendingReimbItemId;
  const notifVal = document.getElementById('rNotifDocId').value;
  await api(`/api/batch/item/${itemId}/reimbursement`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      source: document.getElementById('rSource').value,
      reimbursed_amount: Number(document.getElementById('rAmount').value || 0),
      received_date: document.getElementById('rDate').value || null,
      notification_doc_id: notifVal ? Number(notifVal) : null,
      notes: document.getElementById('rNotes').value.trim() || null,
    }),
  });
  closeReimbModal();
  toast(`Recorded payout for item #${itemId}.`);
  await loadBatches();
}

async function resolveBatchItem(itemId, decision) {
  let notes = null;
  if (decision === 'retry') {
    notes = prompt('Optional note for retry / resubmission:') || null;
  }
  const res = await api(`/api/batch/item/${itemId}/resolve`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ decision, notes }),
  });
  toast(decision === 'retry'
    ? `Created retry attempt #${res.attempt_seq} in Batch ${res.batch_id}.`
    : `Item #${itemId} -> ${res.item_status} (Batch ${res.batch_id}: ${res.batch_status}).`);
  await loadOverview();
  await loadBatches();
}

(async () => {
  await loadOverview();
  await loadDocs();
})();
</script>
</body>
</html>
"""


def _default_note_due_date() -> str:
    return (datetime.now() + timedelta(days=7)).strftime("%Y-%m-%d")


def _ensure_ledger_notes_table(conn: sqlite3.Connection) -> None:
    """Idempotently create ledger_notes table and indexes."""
    conn.executescript(
        """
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
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(ledger_notes)").fetchall()}
    if "mail_sent_at" not in cols:
        conn.execute("ALTER TABLE ledger_notes ADD COLUMN mail_sent_at TEXT")


def _load_smtp_config() -> tuple[dict | None, str | None]:
    """Load local SMTP credentials from ~/.config/pdf-workflow/smtp.json."""
    if not SMTP_CONFIG_PATH.exists():
        return (None, f"Missing SMTP config file: {SMTP_CONFIG_PATH}")
    try:
        cfg = json.loads(SMTP_CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception as exc:
        return (None, f"Invalid JSON in {SMTP_CONFIG_PATH}: {exc}")
    pwd = str(cfg.get("password") or "").strip()
    if not pwd or pwd == "CHANGE_ME":
        return (None, f"Set your SMTP password in {SMTP_CONFIG_PATH}")
    if not str(cfg.get("host") or "").strip() or not str(cfg.get("username") or "").strip():
        return (None, f"host and username are required in {SMTP_CONFIG_PATH}")
    return (cfg, None)


def _build_note_email_message(note: dict, from_addr: str, to_addr: str) -> EmailMessage:
    """Construct a plain-text EmailMessage summarizing the ledger note."""
    msg = EmailMessage()
    due_part = f" (Due {note['due_date']})" if note.get("due_date") else ""
    msg["Subject"] = f"[Ledger Note #{note['id']}] [{note['status']}] {note['topic']}{due_part}"
    msg["From"] = from_addr
    msg["To"] = to_addr

    lines = [
        f"Note ID:      #{note['id']}",
        f"Topic:        {note['topic']}",
        f"Type:         {note.get('note_type') or 'todo'}",
        f"Status:       {note['status']}",
        f"Due Date:     {note.get('due_date') or '—'}",
        f"Mail To:      {to_addr}",
    ]
    if note.get("statement_id"):
        lines.append(
            f"Statement:    #{note['statement_id']} | {note.get('statement_date') or ''} | "
            f"{note.get('statement_counterparty') or ''} ({note.get('statement_amount')} {note.get('statement_currency') or 'EUR'})"
        )
    if note.get("doc_id"):
        lines.append(f"Document:     #{note['doc_id']} ({note.get('doc_file_name') or ''})")
    lines.extend(
        [
            f"Created:      {note.get('created_at') or ''}",
            f"Updated:      {note.get('updated_at') or ''}",
            "",
            "--- Note ---",
            (note.get("body") or "(empty)"),
        ]
    )
    msg.set_content("\n".join(lines), charset="utf-8")
    return msg


def _send_ledger_note_email(conn: sqlite3.Connection, note_id: int) -> dict:
    """Send a ledger note via configured SMTP and record mail_sent_at."""
    cfg, err = _load_smtp_config()
    if cfg is None:
        raise RuntimeError(err or "SMTP is not configured")

    notes = _fetch_ledger_notes(conn, status_filter="all")
    note = next((n for n in notes if n["id"] == note_id), None)
    if not note:
        raise ValueError(f"Note #{note_id} not found")

    to_addr = str(note.get("mail_address") or cfg.get("default_to") or DEFAULT_NOTE_MAIL).strip()
    from_addr = str(cfg.get("from_address") or cfg.get("username")).strip()
    msg = _build_note_email_message(note, from_addr=from_addr, to_addr=to_addr)

    host = str(cfg["host"]).strip()
    port = int(cfg.get("port") or 587)
    username = str(cfg["username"]).strip()
    password = str(cfg["password"])
    use_ssl = bool(cfg.get("use_ssl", False))
    use_starttls = bool(cfg.get("use_starttls", True))

    if use_ssl:
        with smtplib.SMTP_SSL(host, port, timeout=20) as smtp:
            smtp.login(username, password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=20) as smtp:
            smtp.ehlo()
            if use_starttls:
                smtp.starttls()
                smtp.ehlo()
            smtp.login(username, password)
            smtp.send_message(msg)

    sent_iso = datetime.now().isoformat(timespec="seconds")
    conn.execute(
        "UPDATE ledger_notes SET mail_sent_at = ?, updated_at = ? WHERE id = ?",
        (sent_iso, sent_iso, note_id),
    )
    updated_row = dict(conn.execute("SELECT * FROM ledger_notes WHERE id = ?", (note_id,)).fetchone())
    _write_note_json_file(updated_row)
    conn.commit()
    return {"sent": True, "to": to_addr, "sent_at": sent_iso}


def _write_note_json_file(row: dict) -> Path:
    """Persist note metadata + body as a readable JSON file under NOTES_DIR."""
    NOTES_DIR.mkdir(parents=True, exist_ok=True)
    note_id = int(row["id"])
    json_file = NOTES_DIR / f"note_{note_id:04d}.json"
    payload = {
        "id": note_id,
        "topic": row["topic"],
        "type": row["note_type"],
        "status": row["status"],
        "body": row["body"],
        "due_date": row.get("due_date") or None,
        "mail_address": row.get("mail_address") or DEFAULT_NOTE_MAIL,
        "mail_remark": row.get("mail_address") or DEFAULT_NOTE_MAIL,
        "mail_sent_at": row.get("mail_sent_at") or None,
        "statement_id": row.get("statement_id"),
        "doc_id": row.get("doc_id"),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "json_path": str(json_file),
    }
    json_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return json_file


def _fetch_ledger_notes(
    conn: sqlite3.Connection,
    status_filter: str = "active",
    statement_id: int | None = None,
) -> list[dict]:
    """Return ledger notes joined with linked statement and document context."""
    where: list[str] = []
    params: list = []
    if status_filter == "active":
        where.append("n.status IN ('new', 'in work')")
    elif status_filter == "non_deleted":
        where.append("n.status != 'deleted'")
    elif status_filter in VALID_NOTE_STATUSES:
        where.append("n.status = ?")
        params.append(status_filter)
    if statement_id is not None:
        where.append("n.statement_id = ?")
        params.append(statement_id)
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    rows = conn.execute(
        f"""
        SELECT n.*,
               s.statement_date AS statement_date,
               s.counterparty AS statement_counterparty,
               s.amount AS statement_amount,
               s.currency AS statement_currency,
               d.file_name AS doc_file_name
        FROM ledger_notes n
        LEFT JOIN statements s ON s.id = n.statement_id
        LEFT JOIN documents d ON d.id = COALESCE(n.doc_id, s.doc_id)
        {where_sql}
        ORDER BY
            CASE n.status WHEN 'in work' THEN 0 WHEN 'new' THEN 1 WHEN 'done' THEN 2 ELSE 3 END,
            COALESCE(NULLIF(n.due_date, ''), '9999-99-99') ASC,
            n.id DESC
        """,
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def _normalize_note_payload(payload: dict, existing: dict | None = None) -> dict:
    """Validate and normalize note input fields with defaults."""
    topic = str(payload.get("topic") if "topic" in payload else (existing["topic"] if existing else "")).strip()
    if not topic:
        raise ValueError("Note topic is required")
    note_type = str(
        payload.get("type", payload.get("note_type"))
        if ("type" in payload or "note_type" in payload)
        else (existing["note_type"] if existing else "todo")
    ).strip() or "todo"
    status = str(payload.get("status") if "status" in payload else (existing["status"] if existing else "new")).strip()
    if status not in VALID_NOTE_STATUSES:
        raise ValueError(f"Invalid note status: {status} (expected one of {VALID_NOTE_STATUSES})")
    body = str(payload.get("body") if "body" in payload else (existing["body"] if existing else ""))
    if "due_date" in payload:
        due_date = str(payload.get("due_date") or "").strip() or None
    elif existing:
        due_date = existing.get("due_date")
    else:
        due_date = _default_note_due_date()
    if "mail_address" in payload:
        mail_addr = str(payload.get("mail_address") or "").strip() or DEFAULT_NOTE_MAIL
    elif existing:
        mail_addr = existing.get("mail_address") or DEFAULT_NOTE_MAIL
    else:
        mail_addr = DEFAULT_NOTE_MAIL

    stmt_id = payload["statement_id"] if "statement_id" in payload else (existing["statement_id"] if existing else None)
    stmt_id = int(stmt_id) if stmt_id not in (None, "", 0, "0") else None
    doc_id = payload["doc_id"] if "doc_id" in payload else (existing["doc_id"] if existing else None)
    doc_id = int(doc_id) if doc_id not in (None, "", 0, "0") else None

    return {
        "topic": topic,
        "note_type": note_type,
        "status": status,
        "body": body,
        "due_date": due_date,
        "mail_address": mail_addr,
        "statement_id": stmt_id,
        "doc_id": doc_id,
    }


class ReviewHandler(BaseHTTPRequestHandler):
    """HTTP handler serving the Document Review SPA and JSON/PDF/QR endpoints."""

    db_path: Path = DEFAULT_DB
    server_version = "PDFReviewServer/1.0"

    def log_message(self, format: str, *args) -> None:
        print(f"{self.address_string()} - {format % args}", flush=True)

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _send_json(self, data: dict | list, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_HEAD(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path.startswith("/api/doc/") and parsed.path.endswith("/pdf"):
            doc_id = int(parsed.path.split("/")[3])
            with self._conn() as conn:
                row = conn.execute("SELECT file_path FROM documents WHERE id = ?", (doc_id,)).fetchone()
            if not row or not Path(row["file_path"]).exists():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            sz = Path(row["file_path"]).stat().st_size
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(sz))
            self.end_headers()
            return
        self.send_response(HTTPStatus.OK)
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        try:
            if path == "/" or path == "/index.html":
                body = HTML_PAGE.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/overview":
                with self._conn() as conn:
                    counts_rows = conn.execute(
                        "SELECT review_status, COUNT(*) c FROM documents GROUP BY review_status"
                    ).fetchall()
                    counts = {"pending": 0, "verified": 0, "ignored": 0}
                    for r in counts_rows:
                        counts[r["review_status"]] = r["c"]
                    contexts = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT id, name, description, doc_count FROM contexts WHERE active = 1 ORDER BY id"
                        ).fetchall()
                    ]
                    vocab_tokens = conn.execute("SELECT COUNT(*) FROM context_token_stats").fetchone()[0]
                    tbp = conn.execute(
                        "SELECT COUNT(*), COALESCE(SUM(ABS(amount)), 0) FROM statements WHERE booking_status = 'to_be_paid'"
                    ).fetchone()
                    open_batches = conn.execute(
                        "SELECT COUNT(*) FROM batches WHERE status = 'open'"
                    ).fetchone()[0]
                    batch_sug = batch_workflow.suggest_batch_id(conn)
                self._send_json(
                    {
                        "counts": counts,
                        "contexts": contexts,
                        "vocab_tokens": vocab_tokens,
                        "to_be_paid_count": tbp[0],
                        "to_be_paid_sum": float(tbp[1]),
                        "open_batches": open_batches,
                        "batch_suggestion": batch_sug,
                    }
                )
                return

            if path == "/api/batches/prep":
                inc = (qs.get("include_batched") or ["0"])[0] == "1"
                with self._conn() as conn:
                    self._send_json(
                        {
                            "candidates": batch_workflow.get_prep_candidates(conn, include_batched=inc),
                            "suggestion": batch_workflow.suggest_batch_id(conn),
                        }
                    )
                return

            if path == "/api/batches":
                with self._conn() as conn:
                    self._send_json(batch_workflow.get_batches_detail(conn))
                return

            if path == "/api/docs":
                status = (qs.get("status") or ["pending"])[0]
                ctx_id = (qs.get("context_id") or [""])[0].strip()
                q = (qs.get("q") or [""])[0].strip()

                sql = """
                    SELECT d.id, d.file_name, d.doc_type, d.payment_status, d.sender_name,
                           d.doc_date, d.total_amount, d.currency, d.review_status,
                           d.suggested_context_id, d.assigned_context_id, d.suggestion_confidence,
                           sc.name AS suggested_context_name,
                           ac.name AS assigned_context_name
                    FROM documents d
                    LEFT JOIN contexts sc ON sc.id = d.suggested_context_id
                    LEFT JOIN contexts ac ON ac.id = d.assigned_context_id
                """
                where: list[str] = []
                params: list = []

                if q:
                    sql += " JOIN documents_fts fts ON fts.rowid = d.id"
                    where.append("documents_fts MATCH ?")
                    params.append(" ".join(f'"{tok}"' for tok in q.split()))
                if status != "all":
                    where.append("d.review_status = ?")
                    params.append(status)
                if ctx_id:
                    where.append("COALESCE(d.assigned_context_id, d.suggested_context_id) = ?")
                    params.append(int(ctx_id))
                if where:
                    sql += " WHERE " + " AND ".join(where)
                sql += " ORDER BY d.id DESC LIMIT 250"

                with self._conn() as conn:
                    docs = [dict(r) for r in conn.execute(sql, params).fetchall()]
                self._send_json({"docs": docs})
                return

            if path.startswith("/api/doc/") and path.endswith("/pdf"):
                doc_id = int(path.split("/")[3])
                with self._conn() as conn:
                    row = conn.execute("SELECT file_path, file_name FROM documents WHERE id = ?", (doc_id,)).fetchone()
                if not row:
                    self.send_error(HTTPStatus.NOT_FOUND, "Document not found")
                    return
                pdf_path = Path(row["file_path"])
                if not pdf_path.exists():
                    self.send_error(HTTPStatus.NOT_FOUND, "PDF file missing on disk")
                    return
                data = pdf_path.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Disposition", f'inline; filename="{pdf_path.name}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if path.startswith("/api/doc/"):
                doc_id = int(path.split("/")[3])
                with self._conn() as conn:
                    row = conn.execute(
                        """
                        SELECT d.*, sc.name AS suggested_context_name, ac.name AS assigned_context_name
                        FROM documents d
                        LEFT JOIN contexts sc ON sc.id = d.suggested_context_id
                        LEFT JOIN contexts ac ON ac.id = d.assigned_context_id
                        WHERE d.id = ?
                        """,
                        (doc_id,),
                    ).fetchone()
                    if not row:
                        self._send_json({"error": "Document not found"}, status=HTTPStatus.NOT_FOUND)
                        return
                    stmts = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM statements WHERE doc_id = ? ORDER BY id DESC", (doc_id,)
                        ).fetchall()
                    ]
                    logs = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT action, status, details_json, created_at FROM doc_workflow_log WHERE doc_id = ? ORDER BY id DESC LIMIT 10",
                            (doc_id,),
                        ).fetchall()
                    ]
                    batch_items = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT id, batch_id, attempt_seq, split_rule, item_status FROM batch_items WHERE doc_id = ? ORDER BY attempt_seq DESC, id DESC",
                            (doc_id,),
                        ).fetchall()
                    ]
                    probable_duplicates = ingest_docs.find_probable_duplicates(
                        conn,
                        doc_id=doc_id,
                        reference_number=row["reference_number"],
                        total_amount=row["total_amount"],
                        iban=row["iban"],
                        sender_name=row["sender_name"],
                        doc_date=row["doc_date"],
                    )
                self._send_json({"doc": dict(row), "statements": stmts, "logs": logs, "batch_items": batch_items, "probable_duplicates": probable_duplicates})
                return

            if path.startswith("/api/qr/"):
                fname = Path(urllib.parse.unquote(path[len("/api/qr/"):])).name
                qr_file = (QR_DIR / fname).resolve()
                if not qr_file.is_relative_to(QR_DIR.resolve()) or not qr_file.exists():
                    self.send_error(HTTPStatus.NOT_FOUND, "QR image not found")
                    return
                data = qr_file.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/api/pm4py/status":
                sum_file = PM4PY_DIR / "pm4py_summary.json"
                summary = None
                if sum_file.exists():
                    try:
                        summary = json.loads(sum_file.read_text(encoding="utf-8"))
                    except Exception:
                        summary = None
                self._send_json(
                    {
                        "has_pdf": (PM4PY_DIR / "pm4py_report.pdf").exists(),
                        "has_xes": (PM4PY_DIR / "pdf_workflow.xes").exists(),
                        "summary": summary,
                    }
                )
                return

            if path == "/api/pm4py/pdf":
                pdf_file = (PM4PY_DIR / "pm4py_report.pdf").resolve()
                if not pdf_file.exists():
                    self.send_error(HTTPStatus.NOT_FOUND, "PM4Py PDF report not generated yet.")
                    return
                data = pdf_file.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Disposition", 'inline; filename="pm4py_report.pdf"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/api/pm4py/xes":
                xes_file = (PM4PY_DIR / "pdf_workflow.xes").resolve()
                if not xes_file.exists():
                    self.send_error(HTTPStatus.NOT_FOUND, "XES export not generated yet.")
                    return
                data = xes_file.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/xml")
                self.send_header("Content-Disposition", 'attachment; filename="pdf_workflow.xes"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if path.startswith("/api/pm4py/img/"):
                fname = Path(urllib.parse.unquote(path[len("/api/pm4py/img/"):])).name
                img_file = (PM4PY_DIR / fname).resolve()
                if (
                    not img_file.is_relative_to(PM4PY_DIR.resolve())
                    or img_file.suffix.lower() != ".png"
                    or not img_file.exists()
                ):
                    self.send_error(HTTPStatus.NOT_FOUND, "PM4Py diagram not found.")
                    return
                data = img_file.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "image/png")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/api/statements":
                with self._conn() as conn:
                    rows = [
                        dict(r)
                        for r in conn.execute(
                            """
                            SELECT s.*, c.name AS context_name, d.file_name, d.review_status,
                                   (SELECT COUNT(*) FROM ledger_notes n
                                    WHERE n.statement_id = s.id AND n.status != 'deleted') AS note_count,
                                   (SELECT COUNT(*) FROM ledger_notes n
                                    WHERE n.statement_id = s.id AND n.status IN ('new', 'in work')) AS active_note_count
                            FROM statements s
                            LEFT JOIN contexts c ON c.id = s.context_id
                            LEFT JOIN documents d ON d.id = s.doc_id
                            ORDER BY s.statement_date DESC, s.id DESC
                            """
                        ).fetchall()
                    ]
                    links = [
                        dict(r)
                        for r in conn.execute(
                            """
                            SELECT refund_statement_id, invoice_statement_id, allocated_amount, match_method
                            FROM statement_links
                            ORDER BY refund_statement_id DESC, invoice_statement_id ASC
                            """
                        ).fetchall()
                    ]
                self._send_json({"statements": rows, "links": links})
                return

            if path == "/api/notes":
                status_filter = (qs.get("status") or ["active"])[0].strip()
                stmt_raw = (qs.get("statement_id") or [""])[0].strip()
                stmt_id = int(stmt_raw) if stmt_raw else None
                with self._conn() as conn:
                    _ensure_ledger_notes_table(conn)
                    notes = _fetch_ledger_notes(conn, status_filter=status_filter, statement_id=stmt_id)
                smtp_cfg, smtp_err = _load_smtp_config()
                self._send_json(
                    {
                        "notes": notes,
                        "default_due_date": _default_note_due_date(),
                        "default_mail": DEFAULT_NOTE_MAIL,
                        "valid_statuses": list(VALID_NOTE_STATUSES),
                        "smtp_configured": smtp_cfg is not None,
                        "smtp_reason": smtp_err,
                        "smtp_config_path": str(SMTP_CONFIG_PATH),
                    }
                )
                return

            if path.startswith("/api/note/") and path.endswith("/json"):
                note_id = int(path.split("/")[3])
                with self._conn() as conn:
                    row = conn.execute("SELECT json_path FROM ledger_notes WHERE id = ?", (note_id,)).fetchone()
                if not row or not row["json_path"]:
                    self.send_error(HTTPStatus.NOT_FOUND, "Note JSON not found")
                    return
                jpath = Path(row["json_path"])
                if not jpath.exists():
                    self.send_error(HTTPStatus.NOT_FOUND, "Note JSON file missing on disk")
                    return
                data = jpath.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
        except Exception as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    def do_POST(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        try:
            payload = self._read_json_body()

            if path.startswith("/api/doc/") and path.endswith("/verify"):
                doc_id = int(path.split("/")[3])
                ctx_id = int(payload["assigned_context_id"])
                with self._conn() as conn:
                    res = verify_and_learn.verify_document(
                        conn,
                        doc_id=doc_id,
                        assigned_context_id=ctx_id,
                        updates=payload,
                        review_status="verified",
                        execute_workflows=True,
                        move_to_archive=bool(payload.get("move_file", False)),
                    )
                self._send_json(res)
                return

            if path.startswith("/api/doc/") and path.endswith("/ignore"):
                doc_id = int(path.split("/")[3])
                with self._conn() as conn:
                    res = verify_and_learn.verify_document(
                        conn,
                        doc_id=doc_id,
                        assigned_context_id=0,
                        review_status="ignored",
                        execute_workflows=False,
                    )
                self._send_json(res)
                return

            if path.startswith("/api/doc/") and path.endswith("/reset"):
                doc_id = int(path.split("/")[3])
                with self._conn() as conn:
                    conn.execute(
                        "UPDATE documents SET review_status = 'pending', assigned_context_id = NULL, reviewed_at = NULL WHERE id = ?",
                        (doc_id,),
                    )
                    conn.commit()
                self._send_json({"doc_id": doc_id, "review_status": "pending"})
                return

            if path.startswith("/api/doc/") and path.endswith("/delete"):
                doc_id = int(path.split("/")[3])
                delete_file = bool(payload.get("delete_file", False))
                with self._conn() as conn:
                    res = verify_and_learn.delete_document(conn, doc_id=doc_id, delete_file=delete_file)
                self._send_json(res)
                return

            if path.startswith("/api/doc/") and path.endswith("/reclassify"):
                doc_id = int(path.split("/")[3])
                use_llm = bool(payload.get("use_llm", False))
                classify_doc.classify_documents(
                    db_path=self.db_path,
                    doc_id=doc_id,
                    only_unclassified=False,
                    use_llm=use_llm,
                )
                self._send_json({"doc_id": doc_id, "reclassified": True, "use_llm": use_llm})
                return

            if path == "/api/ingest/drive_refunds":
                input_dir = Path(payload.get("input_dir") or f"/home/dtholen/archive/{datetime.now().year}/scans")
                pull_res = batch_workflow.pull_drive_refunds(
                    dest_dir=input_dir,
                    delete_source=bool(payload.get("delete_source", True)),
                )
                summary = ingest_docs.ingest_directory(input_dir=input_dir, db_path=self.db_path)
                if summary.get("indexed", 0) > 0:
                    classify_doc.classify_documents(
                        db_path=self.db_path,
                        only_unclassified=True,
                        use_llm=bool(payload.get("use_llm", False)),
                    )
                self._send_json({"pull": pull_res, "ingest": summary})
                return

            if path == "/api/refunds/process_all":
                with self._conn() as conn:
                    res = verify_and_learn.process_all_pending_refunds(
                        conn,
                        move_to_archive=bool(payload.get("move_file", True)),
                    )
                self._send_json(res)
                return

            if path == "/api/ingest":
                input_dir = Path(payload.get("input_dir") or f"/home/dtholen/archive/{datetime.now().year}/scans")
                summary = ingest_docs.ingest_directory(input_dir=input_dir, db_path=self.db_path)
                if summary.get("indexed", 0) > 0:
                    classify_doc.classify_documents(
                        db_path=self.db_path,
                        only_unclassified=True,
                        use_llm=bool(payload.get("use_llm", False)),
                    )
                self._send_json(summary)
                return

            if path == "/api/contexts":
                name = str(payload.get("name") or "").strip()
                if not name:
                    raise ValueError("Context name is required")
                desc = str(payload.get("description") or "").strip()
                seeds = str(payload.get("keywords_seed") or "").strip()
                with self._conn() as conn:
                    conn.execute(
                        "INSERT INTO contexts (name, description, keywords_seed) VALUES (?, ?, ?)",
                        (name, desc, seeds),
                    )
                    conn.commit()
                self._send_json({"created": name})
                return

            if path == "/api/notes":
                now_iso = datetime.now().isoformat(timespec="seconds")
                norm = _normalize_note_payload(payload)
                with self._conn() as conn:
                    _ensure_ledger_notes_table(conn)
                    if norm["statement_id"] and not norm["doc_id"]:
                        srow = conn.execute("SELECT doc_id FROM statements WHERE id = ?", (norm["statement_id"],)).fetchone()
                        if srow:
                            norm["doc_id"] = srow["doc_id"]
                    cur = conn.execute(
                        """
                        INSERT INTO ledger_notes (
                            statement_id, doc_id, topic, note_type, status, body,
                            due_date, mail_address, json_path, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?)
                        """,
                        (
                            norm["statement_id"],
                            norm["doc_id"],
                            norm["topic"],
                            norm["note_type"],
                            norm["status"],
                            norm["body"],
                            norm["due_date"],
                            norm["mail_address"],
                            now_iso,
                            now_iso,
                        ),
                    )
                    note_id = cur.lastrowid
                    row = dict(conn.execute("SELECT * FROM ledger_notes WHERE id = ?", (note_id,)).fetchone())
                    jfile = _write_note_json_file(row)
                    conn.execute("UPDATE ledger_notes SET json_path = ? WHERE id = ?", (str(jfile), note_id))
                    conn.commit()
                    mail_res = None
                    if bool(payload.get("send_mail")) and norm["status"] != "deleted":
                        try:
                            mail_res = _send_ledger_note_email(conn, note_id)
                        except Exception as exc:
                            mail_res = {"sent": False, "error": str(exc)}
                    notes = _fetch_ledger_notes(conn, status_filter="all")
                    created = next(n for n in notes if n["id"] == note_id)
                self._send_json({"note": created, "mail": mail_res})
                return

            if path.startswith("/api/note/") and path.endswith("/send_mail"):
                note_id = int(path.split("/")[3])
                with self._conn() as conn:
                    _ensure_ledger_notes_table(conn)
                    mail_res = _send_ledger_note_email(conn, note_id)
                    notes = _fetch_ledger_notes(conn, status_filter="all")
                    updated_note = next(n for n in notes if n["id"] == note_id)
                self._send_json({"note": updated_note, "mail": mail_res})
                return

            if path.startswith("/api/note/") and path.endswith("/delete"):
                note_id = int(path.split("/")[3])
                now_iso = datetime.now().isoformat(timespec="seconds")
                with self._conn() as conn:
                    _ensure_ledger_notes_table(conn)
                    row = conn.execute("SELECT * FROM ledger_notes WHERE id = ?", (note_id,)).fetchone()
                    if not row:
                        self._send_json({"error": f"Note #{note_id} not found"}, status=HTTPStatus.NOT_FOUND)
                        return
                    conn.execute(
                        "UPDATE ledger_notes SET status = 'deleted', updated_at = ? WHERE id = ?",
                        (now_iso, note_id),
                    )
                    updated_row = dict(conn.execute("SELECT * FROM ledger_notes WHERE id = ?", (note_id,)).fetchone())
                    jfile = _write_note_json_file(updated_row)
                    if updated_row.get("json_path") != str(jfile):
                        conn.execute("UPDATE ledger_notes SET json_path = ? WHERE id = ?", (str(jfile), note_id))
                    conn.commit()
                    notes = _fetch_ledger_notes(conn, status_filter="all")
                    deleted_note = next(n for n in notes if n["id"] == note_id)
                self._send_json({"note": deleted_note})
                return

            if path.startswith("/api/note/") and len(path.split("/")) == 4:
                note_id = int(path.split("/")[3])
                now_iso = datetime.now().isoformat(timespec="seconds")
                with self._conn() as conn:
                    _ensure_ledger_notes_table(conn)
                    ex = conn.execute("SELECT * FROM ledger_notes WHERE id = ?", (note_id,)).fetchone()
                    if not ex:
                        self._send_json({"error": f"Note #{note_id} not found"}, status=HTTPStatus.NOT_FOUND)
                        return
                    norm = _normalize_note_payload(payload, existing=dict(ex))
                    if norm["statement_id"] and not norm["doc_id"]:
                        srow = conn.execute("SELECT doc_id FROM statements WHERE id = ?", (norm["statement_id"],)).fetchone()
                        if srow:
                            norm["doc_id"] = srow["doc_id"]
                    conn.execute(
                        """
                        UPDATE ledger_notes
                        SET statement_id = ?, doc_id = ?, topic = ?, note_type = ?, status = ?,
                            body = ?, due_date = ?, mail_address = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            norm["statement_id"],
                            norm["doc_id"],
                            norm["topic"],
                            norm["note_type"],
                            norm["status"],
                            norm["body"],
                            norm["due_date"],
                            norm["mail_address"],
                            now_iso,
                            note_id,
                        ),
                    )
                    updated_row = dict(conn.execute("SELECT * FROM ledger_notes WHERE id = ?", (note_id,)).fetchone())
                    jfile = _write_note_json_file(updated_row)
                    if updated_row.get("json_path") != str(jfile):
                        conn.execute("UPDATE ledger_notes SET json_path = ? WHERE id = ?", (str(jfile), note_id))
                    conn.commit()
                    mail_res = None
                    if bool(payload.get("send_mail")) and norm["status"] != "deleted":
                        try:
                            mail_res = _send_ledger_note_email(conn, note_id)
                        except Exception as exc:
                            mail_res = {"sent": False, "error": str(exc)}
                    notes = _fetch_ledger_notes(conn, status_filter="all")
                    updated_note = next(n for n in notes if n["id"] == note_id)
                self._send_json({"note": updated_note, "mail": mail_res})
                return

            if path.startswith("/api/statement/") and path.endswith("/status"):
                stmt_id = int(path.split("/")[3])
                new_status = str(payload.get("booking_status") or "already_paid")
                paid_date = payload.get("paid_date") or datetime.now().strftime("%Y-%m-%d")
                with self._conn() as conn:
                    conn.execute(
                        "UPDATE statements SET booking_status = ?, paid_date = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (new_status, paid_date, stmt_id),
                    )
                    conn.commit()
                self._send_json({"statement_id": stmt_id, "booking_status": new_status})
                return

            if path == "/api/batches/add":
                batch_id = str(payload["batch_id"]).strip()
                items = payload.get("items") or []
                added = []
                with self._conn() as conn:
                    for it in items:
                        added.append(
                            batch_workflow.add_doc_to_batch(
                                conn,
                                doc_id=int(it["doc_id"]),
                                batch_id=batch_id,
                                recipient_person=it.get("recipient_person"),
                                split_rule=it.get("split_rule"),
                            )
                        )
                self._send_json({"batch_id": batch_id, "added": len(added), "results": added})
                return

            if path == "/api/batch/processes":
                with self._conn() as conn:
                    res = batch_workflow.assign_batch_processes(
                        conn,
                        batch_id=str(payload["batch_id"]),
                        process_types=list(payload.get("process_types") or []),
                        mark_submitted=bool(payload.get("mark_submitted", False)),
                    )
                self._send_json(res)
                return

            if path == "/api/pm4py/generate":
                gen_pdf = bool(payload.get("generate_pdf", True))
                summary = pm4py_explore.run_pm4py_analysis(
                    db_path=self.db_path,
                    out_dir=PM4PY_DIR,
                    generate_pdf=gen_pdf,
                    print_summary=False,
                )
                self._send_json(
                    {
                        "has_pdf": summary["has_pdf"],
                        "has_xes": summary["has_xes"],
                        "summary": summary,
                    }
                )
                return

            if path == "/api/batch/prepare":
                with self._conn() as conn:
                    res = batch_workflow.prepare_batch_submissions(
                        conn,
                        batch_id=str(payload["batch_id"]),
                        process_types=list(payload.get("process_types") or ["insurance", "lbv"]),
                        include_info=bool(payload.get("include_info", False)),
                        upload_to_drive=bool(payload.get("upload_to_drive", True)),
                    )
                self._send_json(res)
                return

            if path.startswith("/api/batch/process/") and path.endswith("/status"):
                proc_id = int(path.split("/")[4])
                with self._conn() as conn:
                    res = batch_workflow.update_process_status(
                        conn,
                        process_id=proc_id,
                        new_status=str(payload["status"]),
                    )
                self._send_json(res)
                return

            if path.startswith("/api/batch/item/") and path.endswith("/reimbursement"):
                item_id = int(path.split("/")[4])
                with self._conn() as conn:
                    res = batch_workflow.record_reimbursement(
                        conn,
                        batch_item_id=item_id,
                        source=str(payload["source"]),
                        reimbursed_amount=float(payload["reimbursed_amount"]),
                        notification_doc_id=int(payload["notification_doc_id"]) if payload.get("notification_doc_id") else None,
                        received_date=payload.get("received_date"),
                        notes=payload.get("notes"),
                    )
                self._send_json(res)
                return

            if path.startswith("/api/batch/item/") and path.endswith("/resolve"):
                item_id = int(path.split("/")[4])
                with self._conn() as conn:
                    res = batch_workflow.resolve_batch_item(
                        conn,
                        batch_item_id=item_id,
                        decision=str(payload["decision"]),
                        notes=payload.get("notes"),
                    )
                self._send_json(res)
                return

            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
        except Exception as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)


def main() -> int:
    parser = argparse.ArgumentParser(description="Serve the Project #2 Document Review Web UI.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()

    ReviewHandler.db_path = args.db
    NOTES_DIR.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(args.db) as init_conn:
        _ensure_ledger_notes_table(init_conn)
        init_conn.commit()
    server = ThreadingHTTPServer((args.host, args.port), ReviewHandler)
    print(f"Serving Document Review UI on http://{args.host}:{args.port} (DB={args.db})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
