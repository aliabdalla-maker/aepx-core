"""Verified format handlers for the virtual file system (VFS-07, VFS-08).

Every handler reads a stored, already malware-scanned blob and never executes or renders it server-side:
- Office Open XML (docx, xlsx, pptx): text / cell extraction from the package XML.
  Hardened against zip bombs and XML entity attacks:
    * Member count, per-member and aggregate-size caps are enforced against the ACTUAL bytes a
      member decompresses to as it is streamed out (see _Pkg._read_bounded), not only against
      the file_size a member declares in the ZIP central directory. A crafted archive can
      understate that declared size while its compressed data inflates to far more -- relying on
      the declared value alone (as an earlier revision of this module did, via a single
      sum(i.file_size for i in infos) check before anything was read) would let such an archive
      pass the check and then be decompressed in full before any limit applied.
    * A cheap declared-size check still runs first in __init__ (member count, declared aggregate
      size, duplicate member names) so an obviously-oversized or obviously-ambiguous archive is
      rejected before any member is opened at all; it is a fast-reject heuristic layered in front
      of the real, streaming enforcement, not a replacement for it. A declared-compression-ratio
      check was deliberately left out -- see the comment above _Pkg.__init__'s duplicate-name
      check for why.
    * XML is parsed with defusedxml; DTDs, entity expansion and external references are all
      structurally refused, not detected by a pre-parse byte-pattern check that encoding
      (UTF-16, numeric character references, mixed case) could evade.
- Archives (zip, tar, gzip): a listing of entries only; nothing is extracted to disk.
- PDF, images, audio, video: served inline with their real MIME type, nosniff and a restrictive CSP, so the
  browser's own sandboxed viewer or media player renders them.
"""
from __future__ import annotations

import csv
import gzip
import io
import re
import tarfile
import zipfile
from pathlib import Path
from xml.etree.ElementTree import Element, ParseError

import defusedxml.ElementTree as ET
from defusedxml.common import DefusedXmlException

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
OFFICE = (DOCX, XLSX, PPTX)
ARCHIVES = ("application/zip", "application/x-tar", "application/gzip")
INLINE_MEDIA_PREFIXES = ("image/", "audio/", "video/")

MAX_MEMBERS = 5000
MAX_MEMBER_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 60 * 1024 * 1024
MAX_LIST = 1000
MAX_ROWS = 5000
MAX_TEXT = 1024 * 1024
_READ_CHUNK_BYTES = 256 * 1024

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


class HandlerError(ValueError):
    """The file does not parse as its format, or exceeds a safety limit."""


class _Pkg:
    def __init__(self, path: Path):
        try:
            self.z = zipfile.ZipFile(path)
        except (zipfile.BadZipFile, OSError) as exc:
            raise HandlerError("not a valid Office Open XML package") from exc
        infos = self.z.infolist()
        if len(infos) > MAX_MEMBERS:
            raise HandlerError("too many members in package")
        names_seen: set[str] = set()
        for i in infos:
            if i.filename in names_seen:
                # Two entries sharing a name is itself a known zip-parser confusion vector
                # (different tools -- or this process at different times -- can disagree on
                # which one "wins"), so it is rejected outright rather than silently picking one.
                raise HandlerError(f"duplicate member name {i.filename!r} in package")
            names_seen.add(i.filename)
        # A declared-compression-ratio check was deliberately NOT added here: legitimate,
        # highly-repetitive XML (deep indentation, runs of whitespace, repeated boilerplate
        # elements) can legitimately compress at ratios in the hundreds-to-thousands, so any
        # fixed ratio threshold either misses real zip bombs or flags real documents. The
        # streaming cap in _read_bounded below is what actually bounds memory, against the real
        # decompressed byte count rather than a declared ratio, so it isn't fooled either way.
        #
        # Fast-reject heuristic on declared sizes only -- see module docstring. The real limit is
        # enforced in _read_bounded against bytes actually decompressed, because file_size here
        # is attacker-controlled metadata, not a guarantee.
        if sum(i.file_size for i in infos) > MAX_TOTAL_BYTES:
            raise HandlerError("package inflates beyond the safety limit")
        self.names = names_seen
        self._total_read = 0

    def _read_bounded(self, name: str, limit: int) -> bytes:
        """Read a package member, enforcing `limit` (and the package-wide MAX_TOTAL_BYTES)
        against the actual decompressed byte count as it streams out of the ZIP, rather than
        against the member's declared file_size. zipfile.read() happily decompresses a member
        fully into memory regardless of what its declared size says, so a member whose true
        decompressed size is far larger than it claims would otherwise be read to completion
        -- and held in memory in full -- before any check ran. Reading incrementally means an
        oversized member is caught, and the read aborted, partway through."""
        chunks: list[bytes] = []
        total = 0
        with self.z.open(name) as member:
            while True:
                chunk = member.read(_READ_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit or self._total_read + total > MAX_TOTAL_BYTES:
                    raise HandlerError(f"part {name} exceeds the safety limit")
                chunks.append(chunk)
        self._total_read += total
        return b"".join(chunks)

    def xml(self, name: str) -> Element:
        if name not in self.names:
            raise HandlerError(f"missing part {name}")
        data = self._read_bounded(name, MAX_MEMBER_BYTES)
        try:
            # defusedxml structurally rejects DTDs, entity expansion and external
            # references regardless of encoding or how the DOCTYPE is spelled, rather
            # than relying on a pre-parse byte-pattern check that encoding tricks
            # (UTF-16, numeric character references, mixed case) can evade.
            return ET.fromstring(data, forbid_dtd=True, forbid_entities=True, forbid_external=True)
        except DefusedXmlException as exc:
            raise HandlerError(f"part {name} contains a disallowed DTD, entity or external reference") from exc
        except ParseError as exc:
            raise HandlerError(f"part {name} is not well-formed XML") from exc

    def close(self) -> None:
        self.z.close()


def _natural(name: str) -> tuple:
    return tuple(int(t) if t.isdigit() else t for t in re.split(r"(\d+)", name))


def docx_text(path: Path) -> str:
    pkg = _Pkg(path)
    try:
        root = pkg.xml("word/document.xml")
        paras = ["".join(t.text or "" for t in p.iter(f"{_W}t")) for p in root.iter(f"{_W}p")]
        return "\n".join(paras)[:MAX_TEXT]
    finally:
        pkg.close()


def pptx_slides(path: Path) -> list[dict]:
    pkg = _Pkg(path)
    try:
        slides = sorted((n for n in pkg.names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)), key=_natural)
        out = []
        for i, name in enumerate(slides, 1):
            root = pkg.xml(name)
            lines = ["".join(t.text or "" for t in p.iter(f"{_A}t")) for p in root.iter(f"{_A}p")]
            out.append({"slide": i, "text": "\n".join(line for line in lines if line)})
        return out
    finally:
        pkg.close()


def _col_index(ref: str) -> int:
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group(0):
        n = n * 26 + ord(ch) - 64
    return n - 1


def xlsx_sheets(path: Path) -> list[dict]:
    pkg = _Pkg(path)
    try:
        shared = []
        if "xl/sharedStrings.xml" in pkg.names:
            shared = ["".join(t.text or "" for t in si.iter(f"{_S}t")) for si in pkg.xml("xl/sharedStrings.xml").iter(f"{_S}si")]
        wb = pkg.xml("xl/workbook.xml")
        rels = {}
        if "xl/_rels/workbook.xml.rels" in pkg.names:
            for rel in pkg.xml("xl/_rels/workbook.xml.rels"):
                rels[rel.get("Id")] = "xl/" + rel.get("Target", "").lstrip("/").removeprefix("xl/")
        sheets = []
        for i, s in enumerate(wb.iter(f"{_S}sheet"), 1):
            part = rels.get(s.get(f"{_R}id"), f"xl/worksheets/sheet{i}.xml")
            rows, truncated = [], False
            for r in pkg.xml(part).iter(f"{_S}row"):
                if len(rows) >= MAX_ROWS:
                    truncated = True
                    break
                vals: dict[int, str] = {}
                for c in r.iter(f"{_S}c"):
                    t, v = c.get("t"), c.find(f"{_S}v")
                    if t == "inlineStr":
                        val = "".join(x.text or "" for x in c.iter(f"{_S}t"))
                    elif v is None:
                        val = ""
                    elif t == "s":
                        idx = int(v.text or 0)
                        val = shared[idx] if 0 <= idx < len(shared) else ""
                    else:
                        val = v.text or ""
                    vals[_col_index(c.get("r", "A1")) if c.get("r") else len(vals)] = val
                width = max(vals) + 1 if vals else 0
                rows.append([vals.get(j, "") for j in range(width)])
            sheets.append({"name": s.get("name", f"Sheet{i}"), "rows": rows, "truncated": truncated})
        return sheets
    finally:
        pkg.close()


def archive_listing(path: Path, mime: str) -> dict:
    entries = []
    try:
        if mime == "application/zip":
            with zipfile.ZipFile(path) as z:
                infos = z.infolist()
                entries = [{"name": i.filename, "size": i.file_size, "compressed": i.compress_size,
                            "dir": i.is_dir()} for i in infos[:MAX_LIST]]
                total = len(infos)
        elif mime == "application/x-tar":
            with tarfile.open(path, "r:") as t:
                members = t.getmembers()
                entries = [{"name": m.name, "size": m.size, "dir": m.isdir(), "link": m.issym() or m.islnk()}
                           for m in members[:MAX_LIST]]
                total = len(members)
        elif mime == "application/gzip":
            try:
                with tarfile.open(path, "r:gz") as t:
                    members = t.getmembers()
                    entries = [{"name": m.name, "size": m.size, "dir": m.isdir(), "link": m.issym() or m.islnk()}
                               for m in members[:MAX_LIST]]
                    total = len(members)
            except tarfile.TarError:
                with gzip.open(path) as g:
                    size = 0
                    while chunk := g.read(1024 * 1024):
                        size += len(chunk)
                        if size > MAX_TOTAL_BYTES:
                            break
                entries, total = [{"name": Path(path).stem, "size": size, "dir": False}], 1
        else:
            raise HandlerError("not an archive")
    except (zipfile.BadZipFile, tarfile.TarError, OSError, EOFError) as exc:
        raise HandlerError("archive is corrupt or unreadable") from exc
    return {"entries": entries, "total": total, "truncated": total > MAX_LIST}


def preview(path: Path, mime: str) -> dict:
    if mime == DOCX:
        return {"mime": mime, "kind": "document", "text": docx_text(path)}
    if mime == PPTX:
        return {"mime": mime, "kind": "presentation", "slides": pptx_slides(path)}
    if mime == XLSX:
        return {"mime": mime, "kind": "spreadsheet", "sheets": xlsx_sheets(path)}
    if mime in ARCHIVES:
        return {"mime": mime, "kind": "archive", **archive_listing(path, mime)}
    raise HandlerError("no structured preview for this format")


def convert(path: Path, mime: str, to: str) -> bytes:
    if mime == DOCX and to == "text/plain":
        return docx_text(path).encode()
    if mime == PPTX and to == "text/plain":
        return "\n\n".join(f"--- Slide {s['slide']} ---\n{s['text']}" for s in pptx_slides(path)).encode()
    if mime == XLSX and to == "text/csv":
        sheets = xlsx_sheets(path)
        buf = io.StringIO()
        csv.writer(buf).writerows(sheets[0]["rows"] if sheets else [])
        return buf.getvalue().encode()
    raise HandlerError("conversion not supported")


def inline_media(mime: str) -> bool:
    return mime == "application/pdf" or mime.startswith(INLINE_MEDIA_PREFIXES)


def inline_headers(mime: str) -> dict:
    # Sandbox everything except PDF, whose built-in browser viewer does not run inside a CSP sandbox; PDF gets a
    # deny-all CSP instead (no scripts, frames, forms or network from the document's origin).
    csp = "default-src 'none'; img-src 'self' data:; media-src 'self'; style-src 'unsafe-inline'"
    return {"X-Content-Type-Options": "nosniff", "Content-Disposition": "inline",
            "Content-Security-Policy": csp if mime == "application/pdf" else "sandbox; " + csp,
            "Cross-Origin-Resource-Policy": "same-origin"}
