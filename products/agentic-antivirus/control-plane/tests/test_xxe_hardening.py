"""BANDIT-10 / BANDIT-12 regression coverage: hardened XML parsing (defusedxml) in file_handlers.py
(Office Open XML preview/convert) and objectstore.py (ListObjectsV2 response parsing).

Covers the full positive/negative matrix requested in the remediation programme: valid XML, UTF-8,
UTF-16, a bare DOCTYPE with no entity, classic entity-expansion ("billion laughs"), an external
("XXE") entity, malformed XML, and oversized input -- for both call sites, using the actual parsing
path (defusedxml), not a byte-pattern pre-check that an encoding trick could evade.
"""
from __future__ import annotations

import io
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import file_handlers as fh
from app import objectstore

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def _pkg(parts: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        for name, data in parts.items():
            z.writestr(name, data if isinstance(data, bytes) else data.encode("utf-8"))
    return buf.getvalue()


def _docx_part(xml_bytes: bytes) -> bytes:
    return _pkg({"word/document.xml": xml_bytes})


def _write(tmp_path, name, data):
    p = tmp_path / name
    p.write_bytes(data)
    return p


# ---------------------------------------------------------------------------
# file_handlers.py: docx_text() -> _Pkg.xml() -> defusedxml.ElementTree.fromstring
# ---------------------------------------------------------------------------

def test_valid_utf8_docx_parses_normally(tmp_path):
    xml = f'<?xml version="1.0" encoding="UTF-8"?><w:document {W}><w:body><w:p><w:r><w:t>héllo wörld</w:t></w:r></w:p></w:body></w:document>'.encode("utf-8")
    path = _write(tmp_path, "ok.docx", _docx_part(xml))
    assert fh.docx_text(path) == "héllo wörld"


def test_valid_utf16_docx_parses_normally(tmp_path):
    xml = f'<?xml version="1.0" encoding="UTF-16"?><w:document {W}><w:body><w:p><w:r><w:t>utf16 ok</w:t></w:r></w:p></w:body></w:document>'.encode("utf-16")
    path = _write(tmp_path, "ok16.docx", _docx_part(xml))
    assert fh.docx_text(path) == "utf16 ok"


def test_bare_doctype_with_no_entity_is_still_refused(tmp_path):
    # No entity at all -- a byte-pattern check for "<!ENTITY" alone would have let this through.
    # defusedxml's forbid_dtd=True rejects the DOCTYPE declaration itself, structurally.
    xml = f'<?xml version="1.0"?><!DOCTYPE w:document><w:document {W}><w:body/></w:document>'.encode("utf-8")
    path = _write(tmp_path, "bare_doctype.docx", _docx_part(xml))
    with pytest.raises(fh.HandlerError, match="DTD"):
        fh.docx_text(path)


def test_entity_expansion_billion_laughs_is_refused(tmp_path):
    xml = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE w:document ['
        b'<!ENTITY lol "lol">'
        b'<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
        b'<!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">'
        b']>'
        + f'<w:document {W}><w:body><w:p><w:r><w:t>&lol3;</w:t></w:r></w:p></w:body></w:document>'.encode()
    )
    path = _write(tmp_path, "bomb.docx", _docx_part(xml))
    with pytest.raises(fh.HandlerError, match="DTD|entity"):
        fh.docx_text(path)


def test_external_entity_xxe_is_refused(tmp_path):
    xml = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE w:document [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        + f'<w:document {W}><w:body><w:p><w:r><w:t>&xxe;</w:t></w:r></w:p></w:body></w:document>'.encode()
    )
    path = _write(tmp_path, "xxe.docx", _docx_part(xml))
    with pytest.raises(fh.HandlerError, match="DTD|entity|external"):
        fh.docx_text(path)


def test_malformed_xml_is_refused_as_a_parse_error_not_a_crash(tmp_path):
    xml = f'<w:document {W}><w:body><w:p>unclosed'.encode("utf-8")
    path = _write(tmp_path, "malformed.docx", _docx_part(xml))
    with pytest.raises(fh.HandlerError, match="not well-formed"):
        fh.docx_text(path)


def test_oversized_member_is_refused_before_parsing(tmp_path):
    # Exercises the existing per-member size cap, still enforced ahead of the XML parser.
    oversized = b"<a>" + b" " * (fh.MAX_MEMBER_BYTES + 1) + b"</a>"
    path = _write(tmp_path, "huge.docx", _docx_part(oversized))
    with pytest.raises(fh.HandlerError, match="safety limit"):
        fh.docx_text(path)


# ---------------------------------------------------------------------------
# objectstore.py: ObjectStore.list() -> defusedxml.ElementTree.fromstring
# ---------------------------------------------------------------------------

def _xml_server(body_factory):
    """A bare HTTP server that returns whatever bytes body_factory() produces for any GET,
    without checking SigV4 auth -- this test exercises XML-parsing robustness in list(),
    not the (separately tested) request signing."""
    class _H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = body_factory()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _store(endpoint):
    return objectstore.ObjectStore(endpoint, "uk-london-1", "aav-backups", "AK", "secret", check_egress=False)


S3_NS = "http://s3.amazonaws.com/doc/2006-03-01/"


def _valid_list_body() -> bytes:
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<ListBucketResult xmlns="{S3_NS}">'
        f'<Contents><Key>backups/a.dump.enc</Key><Size>42</Size>'
        f'<LastModified>2026-11-27T03:00:00.000Z</LastModified></Contents>'
        f'</ListBucketResult>'
    ).encode("utf-8")


def test_valid_list_response_parses_normally():
    srv = _xml_server(_valid_list_body)
    try:
        out = _store(f"http://127.0.0.1:{srv.server_address[1]}").list()
        assert out == [{"key": "backups/a.dump.enc", "size": 42,
                        "last_modified": __import__("datetime").datetime.fromisoformat("2026-11-27T03:00:00.000+00:00")}]
    finally:
        srv.shutdown()


def test_valid_utf16_list_response_parses_normally():
    def body():
        return _valid_list_body().decode("utf-8").replace('encoding="UTF-8"', 'encoding="UTF-16"').encode("utf-16")
    srv = _xml_server(body)
    try:
        out = _store(f"http://127.0.0.1:{srv.server_address[1]}").list()
        assert out[0]["key"] == "backups/a.dump.enc"
    finally:
        srv.shutdown()


def test_list_response_bare_doctype_is_refused():
    def body():
        return f'<?xml version="1.0"?><!DOCTYPE ListBucketResult><ListBucketResult xmlns="{S3_NS}"/>'.encode()
    srv = _xml_server(body)
    try:
        with pytest.raises(objectstore.ObjectStoreError, match="DTD"):
            _store(f"http://127.0.0.1:{srv.server_address[1]}").list()
    finally:
        srv.shutdown()


def test_list_response_entity_expansion_is_refused():
    def body():
        return (
            b'<?xml version="1.0"?>'
            b'<!DOCTYPE ListBucketResult [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;">]>'
            + f'<ListBucketResult xmlns="{S3_NS}">&lol2;</ListBucketResult>'.encode()
        )
    srv = _xml_server(body)
    try:
        with pytest.raises(objectstore.ObjectStoreError, match="DTD|entity"):
            _store(f"http://127.0.0.1:{srv.server_address[1]}").list()
    finally:
        srv.shutdown()


def test_list_response_external_entity_xxe_is_refused():
    def body():
        return (
            b'<?xml version="1.0"?>'
            b'<!DOCTYPE ListBucketResult [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            + f'<ListBucketResult xmlns="{S3_NS}">&xxe;</ListBucketResult>'.encode()
        )
    srv = _xml_server(body)
    try:
        with pytest.raises(objectstore.ObjectStoreError, match="DTD|entity|external"):
            _store(f"http://127.0.0.1:{srv.server_address[1]}").list()
    finally:
        srv.shutdown()


def test_list_response_malformed_xml_is_refused():
    def body():
        return f'<ListBucketResult xmlns="{S3_NS}">'.encode()
    srv = _xml_server(body)
    try:
        with pytest.raises(objectstore.ObjectStoreError, match="not well-formed"):
            _store(f"http://127.0.0.1:{srv.server_address[1]}").list()
    finally:
        srv.shutdown()


def test_oversized_list_response_is_refused_before_parsing():
    def body():
        return b"<a>" + b" " * (objectstore.MAX_LIST_RESPONSE_BYTES + 1) + b"</a>"
    srv = _xml_server(body)
    try:
        with pytest.raises(objectstore.ObjectStoreError, match="safety limit"):
            _store(f"http://127.0.0.1:{srv.server_address[1]}").list()
    finally:
        srv.shutdown()
