#!/usr/bin/env python3
"""Read-only, Range-capable HTTP file server for local media playback from KML/KMZ links."""

from __future__ import annotations

import argparse
import mimetypes
import os
import re
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DEFAULT_ROOT = Path("/home/dtholen/photo")
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8080
CHUNK_SIZE = 256 * 1024

mimetypes.add_type("image/jpeg", ".jpg")
mimetypes.add_type("image/jpeg", ".jpeg")
mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("video/quicktime", ".mov")

RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


class MediaRequestHandler(BaseHTTPRequestHandler):
    """Serve read-only media files with HTTP byte-range support (no directory listings)."""

    root_dir: Path = DEFAULT_ROOT
    server_version = "LocalMediaServer/1.0"

    def log_message(self, format: str, *args) -> None:
        # Compact single-line request logs for journald
        sys_msg = format % args
        print(f"{self.address_string()} - {sys_msg}", flush=True)

    def _resolve_safe_file(self) -> Path | None:
        parsed = urllib.parse.urlsplit(self.path)
        rel_raw = urllib.parse.unquote(parsed.path).lstrip("/")
        if not rel_raw:
            self.send_error(HTTPStatus.FORBIDDEN, "Directory listing is disabled")
            return None

        # Reject hidden segments and Synology metadata directories
        parts = Path(rel_raw).parts
        if any(p.startswith(".") or p == "@eaDir" for p in parts):
            self.send_error(HTTPStatus.FORBIDDEN, "Access denied")
            return None

        root_resolved = self.root_dir.resolve()
        candidate = (root_resolved / rel_raw).resolve()
        if not candidate.is_relative_to(root_resolved):
            self.send_error(HTTPStatus.FORBIDDEN, "Path outside media root")
            return None

        if not candidate.exists():
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return None

        if not candidate.is_file():
            self.send_error(HTTPStatus.FORBIDDEN, "Directory listing is disabled")
            return None

        return candidate

    def _send_file(self, send_body: bool) -> None:
        target = self._resolve_safe_file()
        if target is None:
            return

        file_size = target.stat().st_size
        ctype, _ = mimetypes.guess_type(target.name)
        if not ctype:
            ctype = "application/octet-stream"

        range_header = self.headers.get("Range")
        start = 0
        end = file_size - 1
        status = HTTPStatus.OK

        if range_header and file_size > 0:
            m = RANGE_RE.match(range_header.strip())
            if not m or (not m.group(1) and not m.group(2)):
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.end_headers()
                return
            if m.group(1) and m.group(2):
                start = int(m.group(1))
                end = min(int(m.group(2)), file_size - 1)
            elif m.group(1):
                start = int(m.group(1))
                end = file_size - 1
            else:
                suffix = int(m.group(2))
                start = max(0, file_size - suffix)
                end = file_size - 1

            if start > end or start >= file_size:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.end_headers()
                return
            status = HTTPStatus.PARTIAL_CONTENT

        content_len = (end - start + 1) if file_size > 0 else 0
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(content_len))
        self.send_header("Cache-Control", "private, max-age=3600")
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.end_headers()

        if not send_body or content_len == 0:
            return

        try:
            with target.open("rb") as fh:
                fh.seek(start)
                remaining = content_len
                while remaining > 0:
                    chunk = fh.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_HEAD(self) -> None:
        self._send_file(send_body=False)

    def do_GET(self) -> None:
        self._send_file(send_body=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only Range-capable HTTP server for local media files.")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="Media root directory")
    parser.add_argument("--host", default=DEFAULT_HOST, help="Bind address (default 0.0.0.0)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Listen port (default 8080)")
    args = parser.parse_args()

    MediaRequestHandler.root_dir = args.root.resolve()
    server = ThreadingHTTPServer((args.host, args.port), MediaRequestHandler)
    print(f"Serving {MediaRequestHandler.root_dir} on http://{args.host}:{args.port} (read-only)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
