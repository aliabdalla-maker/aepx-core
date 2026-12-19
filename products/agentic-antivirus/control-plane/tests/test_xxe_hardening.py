"""BANDIT-10 / BANDIT-12 regression coverage: hardened XML parsing (defusedxml) in file_handlers.py
(Office Open XML preview/convert) and objectstore.py (ListObjectsV2 response parsing), plus the
bounded-streaming and bounded-extraction hardening added alongside it.

Covers the full positive/negative matrix requested in the remediation programme: valid XML, UTF-8,
UTF-16 (BOM'd, and explicit LE/BE without a BOM), a bare DOCTYPE with no entity, classic
entity-expansion ("billion laughs"), an external ("XXE") entity, malformed XML, oversized input (via
actual decompressed/received bytes, not declared metadata), a declared-but-unread oversized
Content-Length, a response with no Content-Length at all, a compressed response that inflates past
the limit, an interrupted transfer, and a package with a duplicate member name -- for both call
sites, using the actual parsing/streaming path, not a byte-pattern or declared-size pre-check that
an encoding trick or a lying endpoint could evade.
"""
from __future__ import annotations

import contextlib
import gzip
import io
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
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


@pytest.mark.parametrize("label,codec", [("UTF-16LE", "utf_16_le"), ("UTF-16BE", "utf_16_be")])
def test_utf16_le_be_without_bom_dtd_entity_is_refused(tmp_path, label, codec):
    # Explicit little/big-endian UTF-16 with no byte-order mark -- the specific encoding shape a
    # naive "look for the bytes <!DOCTYPE" pre-check tends to miss, since every other byte in an
    # ASCII-range UTF-16 stream is \x00 and a literal byte-string search for "<!DOCTYPE" (8
    # printable bytes in a row) never matches. defusedxml parses structurally instead, so it
    # doesn't matter whether a scanning-window check would have found the substring or not.
    xml = (
        f'<?xml version="1.0" encoding="{label}"?>'
        f'<!DOCTYPE w:document [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        f'<w:document {W}><w:body><w:p><w:r><w:t>&xxe;</w:t></w:r></w:p></w:body></w:document>'
    ).encode(codec)
    path = _write(tmp_path, f"xxe_{codec}.docx", _docx_part(xml))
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


def test_read_bounded_catches_a_member_whose_declared_size_understates_actual_bytes(tmp_path):
    # The declared-size check in _Pkg.__init__ is only a fast-reject heuristic (see the module
    # docstring): it reads ZipInfo.file_size, which is metadata the archive itself declares and
    # therefore cannot be trusted to be accurate. Rather than hand-forging a corrupt ZIP (fragile,
    # and liable to just fail to open at all), this drives _read_bounded directly against a fake
    # "zip member" whose declared size understates what it actually yields when read, the same
    # shape a crafted archive could present through zipfile.ZipFile.open(). The real cap must
    # still catch it, from bytes actually read, not from this (deliberately wrong) declared size.
    oversized = b"<a>" + b" " * (fh.MAX_MEMBER_BYTES + 1) + b"</a>"
    path = _write(tmp_path, "src.docx", _docx_part(b"<ok/>"))
    pkg = fh._Pkg(path)
    try:
        import contextlib as _contextlib
        import unittest.mock as mock

        fake_member = io.BytesIO(oversized)

        @_contextlib.contextmanager
        def fake_open(name):
            yield fake_member

        with mock.patch.object(pkg.z, "open", side_effect=fake_open):
            with pytest.raises(fh.HandlerError, match="safety limit"):
                pkg._read_bounded("word/document.xml", fh.MAX_MEMBER_BYTES)
    finally:
        pkg.close()


def test_duplicate_member_name_is_refused(tmp_path):
    # Two package members sharing a name is ambiguous (different readers -- or this process at
    # different times -- can disagree on which one "wins"); refuse the package outright instead
    # of silently picking one, which could otherwise be used to smuggle a part past review.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", f'<w:document {W}><w:body><w:p><w:r><w:t>first</w:t></w:r></w:p></w:body></w:document>')
        z.writestr("word/document.xml", f'<w:document {W}><w:body><w:p><w:r><w:t>second</w:t></w:r></w:p></w:body></w:document>')
    path = _write(tmp_path, "dupe.docx", buf.getvalue())
    with pytest.raises(fh.HandlerError, match="duplicate member"):
        fh.docx_text(path)


# ---------------------------------------------------------------------------
# objectstore.py: ObjectStore.list() -> ObjectStore._bounded_get() -> defusedxml.ElementTree.fromstring
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def _xml_server(handle_get):
    """A bare HTTP/1.1 server whose do_GET is the given callable, without checking SigV4 auth --
    these tests exercise XML-parsing and response-size robustness in list(), not the (separately
    tested) request signing. A context manager so every test shuts the server down, closes its
    listening socket and joins its serving thread on the way out, rather than leaving a daemon
    thread and an open socket behind for the interpreter to clean up whenever it gets around to
    it -- across a few hundred test runs in a suite that otherwise behaves, that adds up."""
    class _H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            handle_get(self)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def _send_body(handler, body: bytes, *, status: int = 200, extra_headers: dict | None = None):
    handler.send_response(status)
    handler.send_header("Content-Length", str(len(body)))
    for k, v in (extra_headers or {}).items():
        handler.send_header(k, v)
    handler.end_headers()
    handler.wfile.write(body)


def _with_content_length(body_factory):
    def handle_get(handler):
        _send_body(handler, body_factory())
    return handle_get


@contextlib.contextmanager
def _store(endpoint, **kw):
    s = objectstore.ObjectStore(endpoint, "uk-london-1", "aav-backups", "AK", "secret", check_egress=False, **kw)
    try:
        yield s
    finally:
        s.http.close()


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
    with _xml_server(_with_content_length(_valid_list_body)) as srv, \
         _store(f"http://127.0.0.1:{srv.server_address[1]}") as store:
        out = store.list()
        assert out == [{"key": "backups/a.dump.enc", "size": 42,
                        "last_modified": __import__("datetime").datetime.fromisoformat("2026-11-27T03:00:00.000+00:00")}]


def test_valid_utf16_list_response_parses_normally():
    def body():
        return _valid_list_body().decode("utf-8").replace('encoding="UTF-8"', 'encoding="UTF-16"').encode("utf-16")
    with _xml_server(_with_content_length(body)) as srv, \
         _store(f"http://127.0.0.1:{srv.server_address[1]}") as store:
        assert store.list()[0]["key"] == "backups/a.dump.enc"


@pytest.mark.parametrize("label,codec", [("UTF-16LE", "utf_16_le"), ("UTF-16BE", "utf_16_be")])
def test_list_response_utf16_le_be_without_bom_dtd_entity_is_refused(label, codec):
    def body():
        return (
            f'<?xml version="1.0" encoding="{label}"?>'
            f'<!DOCTYPE ListBucketResult [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            f'<ListBucketResult xmlns="{S3_NS}">&xxe;</ListBucketResult>'
        ).encode(codec)
    with _xml_server(_with_content_length(body)) as srv, \
         _store(f"http://127.0.0.1:{srv.server_address[1]}") as store:
        with pytest.raises(objectstore.ObjectStoreError, match="DTD|entity|external"):
            store.list()


def test_list_response_bare_doctype_is_refused():
    def body():
        return f'<?xml version="1.0"?><!DOCTYPE ListBucketResult><ListBucketResult xmlns="{S3_NS}"/>'.encode()
    with _xml_server(_with_content_length(body)) as srv, \
         _store(f"http://127.0.0.1:{srv.server_address[1]}") as store:
        with pytest.raises(objectstore.ObjectStoreError, match="DTD"):
            store.list()


def test_list_response_entity_expansion_is_refused():
    def body():
        return (
            b'<?xml version="1.0"?>'
            b'<!DOCTYPE ListBucketResult [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;">]>'
            + f'<ListBucketResult xmlns="{S3_NS}">&lol2;</ListBucketResult>'.encode()
        )
    with _xml_server(_with_content_length(body)) as srv, \
         _store(f"http://127.0.0.1:{srv.server_address[1]}") as store:
        with pytest.raises(objectstore.ObjectStoreError, match="DTD|entity"):
            store.list()


def test_list_response_external_entity_xxe_is_refused():
    def body():
        return (
            b'<?xml version="1.0"?>'
            b'<!DOCTYPE ListBucketResult [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            + f'<ListBucketResult xmlns="{S3_NS}">&xxe;</ListBucketResult>'.encode()
        )
    with _xml_server(_with_content_length(body)) as srv, \
         _store(f"http://127.0.0.1:{srv.server_address[1]}") as store:
        with pytest.raises(objectstore.ObjectStoreError, match="DTD|entity|external"):
            store.list()


def test_list_response_malformed_xml_is_refused():
    def body():
        return f'<ListBucketResult xmlns="{S3_NS}">'.encode()
    with _xml_server(_with_content_length(body)) as srv, \
         _store(f"http://127.0.0.1:{srv.server_address[1]}") as store:
        with pytest.raises(objectstore.ObjectStoreError, match="not well-formed"):
            store.list()


def test_oversized_list_response_is_refused_before_parsing():
    def body():
        return b"<a>" + b" " * (objectstore.MAX_LIST_RESPONSE_BYTES + 1) + b"</a>"
    with _xml_server(_with_content_length(body)) as srv, \
         _store(f"http://127.0.0.1:{srv.server_address[1]}") as store:
        with pytest.raises(objectstore.ObjectStoreError, match="safety limit"):
            store.list()


def test_list_response_with_no_content_length_still_enforces_the_limit():
    # A server can omit Content-Length entirely (HTTP/1.0-style close-delimited body, or a
    # Transfer-Encoding the test server doesn't bother emulating); _bounded_get must still cap
    # the actual bytes received as they stream in rather than depending on a header being present.
    oversized = b"<a>" + b" " * (objectstore.MAX_LIST_RESPONSE_BYTES + 1) + b"</a>"

    def handle_get(handler):
        handler.close_connection = True
        handler.send_response(200)
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(oversized)

    with _xml_server(handle_get) as srv, \
         _store(f"http://127.0.0.1:{srv.server_address[1]}") as store:
        with pytest.raises(objectstore.ObjectStoreError, match="safety limit"):
            store.list()


def test_list_response_declared_content_length_over_limit_is_rejected_before_reading_body():
    # The declared Content-Length alone is already over the limit. _bounded_get must reject this
    # as soon as it reads the response headers, without ever calling iter_bytes() to pull a body
    # that (in a real attack) might be enormous -- this test only sends a handful of bytes after
    # the header, so if the implementation regressed to reading the whole declared length before
    # checking it, it would hang waiting for bytes that never arrive rather than simply failing.
    def handle_get(handler):
        handler.send_response(200)
        handler.send_header("Content-Length", str(objectstore.MAX_LIST_RESPONSE_BYTES + 1))
        handler.end_headers()
        handler.wfile.write(b"<a/>")
        handler.close_connection = True

    with _xml_server(handle_get) as srv, \
         _store(f"http://127.0.0.1:{srv.server_address[1]}") as store:
        with pytest.raises(objectstore.ObjectStoreError, match="declared Content-Length exceeds"):
            store.list()


def test_list_response_gzip_compressed_body_that_inflates_past_the_limit_is_refused():
    # The response is small on the wire (gzip compresses the repeated-space payload extremely
    # well) but decompresses to well over the limit. httpx's streaming iter_bytes() decodes
    # Content-Encoding transparently, so the size check -- which runs against what iter_bytes()
    # yields -- sees the real, inflated byte count rather than the small wire size.
    oversized = b"<a>" + b" " * (objectstore.MAX_LIST_RESPONSE_BYTES + 1) + b"</a>"
    compressed = gzip.compress(oversized)
    assert len(compressed) < objectstore.MAX_LIST_RESPONSE_BYTES // 100  # sanity: wire size is tiny

    def handle_get(handler):
        _send_body(handler, compressed, extra_headers={"Content-Encoding": "gzip"})

    with _xml_server(handle_get) as srv, \
         _store(f"http://127.0.0.1:{srv.server_address[1]}") as store:
        with pytest.raises(objectstore.ObjectStoreError, match="safety limit"):
            store.list()


def test_list_response_interrupted_transfer_raises_a_controlled_error():
    # The server promises more bytes than it sends and then drops the connection -- a flaky
    # network, a restarted endpoint, or a proxy that gives up mid-response. This must surface as
    # a plain ObjectStoreError within a bounded time, not an unhandled httpx exception, and not a
    # hang waiting for bytes that are never coming. A short client-side timeout stands in for
    # "bounded time" here: whether the client notices the closed socket immediately (a prompt
    # transport error) or only once it gives up waiting (a timeout), either is a controlled,
    # typed failure rather than an indefinite hang.
    def handle_get(handler):
        body = b"<a>" + b"x" * 1000 + b"</a>"
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(body) * 5))
        handler.end_headers()
        handler.wfile.write(body)
        handler.wfile.flush()
        handler.connection.close()

    with _xml_server(handle_get) as srv, \
         _store(f"http://127.0.0.1:{srv.server_address[1]}", client=httpx.Client(timeout=3)) as store:
        with pytest.raises(objectstore.ObjectStoreError, match="transport error|timed out"):
            store.list()


def test_list_request_times_out_as_a_controlled_error():
    # A server that accepts the connection and then never responds must be bounded by the
    # client's configured timeout and surfaced as ObjectStoreError, not left to hang indefinitely
    # or to raise a raw httpx.TimeoutException out of list().
    import socket

    ready = threading.Event()
    stop = threading.Event()

    def _never_respond():
        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(1)
        port = srv_sock.getsockname()[1]
        ready.port = port  # type: ignore[attr-defined]
        ready.set()
        srv_sock.settimeout(5)
        try:
            conn, _ = srv_sock.accept()
            while not stop.is_set():
                stop.wait(0.05)
            conn.close()
        except OSError:
            pass
        finally:
            srv_sock.close()

    t = threading.Thread(target=_never_respond, daemon=True)
    t.start()
    ready.wait(timeout=5)
    port = ready.port  # type: ignore[attr-defined]
    try:
        with _store(f"http://127.0.0.1:{port}", client=httpx.Client(timeout=0.5)) as store:
            with pytest.raises(objectstore.ObjectStoreError, match="timed out"):
                store.list()
    finally:
        stop.set()
        t.join(timeout=2)
