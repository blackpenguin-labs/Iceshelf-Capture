"""Bounded MIME parsing and the one-PDF attachment rule (#67)."""

import base64
import math

import pytest

from iceshelf_capture.mail_message import MailRejected, MessageLimits, extract_pdf
from tests.mail_helpers import PDF, RECIPIENT, SENDER, message, pdf_message


def reason(raw: bytes, limits: MessageLimits | None = None) -> str:
    with pytest.raises(MailRejected) as caught:
        extract_pdf(raw, limits)
    return caught.value.reason


def test_scanner_like_message_yields_exact_pdf_bytes():
    data = PDF + bytes(range(256)) * 50
    assert extract_pdf(pdf_message(data)) == data


def test_message_without_text_body_and_with_lf_line_ends():
    raw = message(("application/pdf", PDF, "scan.pdf"), body=None).replace(b"\r\n", b"\n")
    assert extract_pdf(raw) == PDF


@pytest.mark.parametrize(
    ("attachments", "expected"),
    [
        ((), "no_pdf"),
        ((("application/pdf", PDF, "a.pdf"), ("application/pdf", PDF, "b.pdf")), "multiple_pdf"),
        ((("image/png", b"\x89PNG\r\n", "scan.png"),), "other_attachment"),
        ((("application/pdf", PDF, "a.pdf"), ("text/plain", b"x", "a.txt")), "other_attachment"),
        ((("application/octet-stream", PDF, "scan.pdf"),), "other_attachment"),
        ((("application/pdf", b"PK\x03\x04 not a pdf", "scan.pdf"),), "not_pdf"),
        ((("application/pkcs7-mime", b"\x30\x80", "smime.p7m"),), "encrypted"),
    ],
)
def test_attachment_rule(attachments, expected):
    assert reason(message(*attachments)) == expected


def _raw(content_type: str, body: bytes, extra: bytes = b"") -> bytes:
    return (
        f"From: {SENDER}\r\nTo: {RECIPIENT}\r\nContent-Type: {content_type}\r\n".encode()
        + extra
        + b"\r\n"
        + body
    )


def _single_pdf_part(payload: bytes, encoding: str = "base64") -> bytes:
    return _raw(
        "application/pdf",
        payload,
        f"Content-Transfer-Encoding: {encoding}\r\n".encode(),
    )


def test_encrypted_multipart_container_is_refused():
    body = b"--b\r\nContent-Type: application/pgp-encrypted\r\n\r\nVersion: 1\r\n--b--\r\n"
    raw = _raw('multipart/encrypted; boundary="b"; protocol="application/pgp-encrypted"', body)
    assert reason(raw) == "encrypted"


def test_broken_base64_is_malformed():
    assert reason(_single_pdf_part(b"JVBERi0x!!!\r\n")) == "malformed"


def test_unknown_transfer_encoding_is_malformed():
    assert reason(_single_pdf_part(PDF, "x-uuencode")) == "malformed"


def test_multipart_without_closing_boundary_is_malformed():
    encoded = base64.b64encode(PDF)
    body = (
        b"--b\r\nContent-Type: application/pdf\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        + encoded
        + b"\r\n"
    )
    assert reason(_raw('multipart/mixed; boundary="b"', body)) == "malformed"


def test_decoded_pdf_above_limit():
    limits = MessageLimits(max_pdf_bytes=len(PDF) - 1)
    assert reason(pdf_message(), limits) == "pdf_too_large"
    assert extract_pdf(pdf_message(), MessageLimits(max_pdf_bytes=len(PDF))) == PDF


def _nested(depth: int) -> bytes:
    inner = (
        b"Content-Type: application/pdf\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        + base64.b64encode(PDF)
        + b"\r\n"
    )
    for level in range(depth):
        boundary = f"b{level}".encode()
        inner = (
            b'Content-Type: multipart/mixed; boundary="'
            + boundary
            + b'"\r\n\r\n--'
            + boundary
            + b"\r\n"
            + inner
            + b"\r\n--"
            + boundary
            + b"--\r\n"
        )
    return f"From: {SENDER}\r\n".encode() + inner


def test_mime_depth_limit():
    assert extract_pdf(_nested(3), MessageLimits(max_depth=3)) == PDF
    assert reason(_nested(4), MessageLimits(max_depth=3)) == "limits"


def test_deep_nesting_is_refused_before_parsing():
    assert reason(_nested(5000)) == "limits"


def test_part_count_limit():
    attachments = [("text/plain", b"x", f"{i}.txt") for i in range(20)]
    assert reason(message(*attachments), MessageLimits(max_parts=8)) == "limits"


def test_header_count_and_size_limits():
    many = b"".join(f"X-Synthetic-{i}: v\r\n".encode() for i in range(80))
    assert reason(_raw("application/pdf", PDF, many)) == "limits"
    huge = b"X-Synthetic: " + b"a" * 70_000 + b"\r\n"
    assert reason(_raw("application/pdf", PDF, huge)) == "limits"


def test_message_size_cap_covers_a_base64_attachment_at_the_limit():
    limits = MessageLimits(max_pdf_bytes=57 * 1000)
    encoded_lines = math.ceil(limits.max_pdf_bytes / 57)
    assert limits.max_message_bytes >= encoded_lines * 78 + 1024 * 1024
    data = b"%PDF-" + b"x" * (limits.max_pdf_bytes - 5)
    raw = pdf_message(data)
    assert len(raw) <= limits.max_message_bytes
    assert extract_pdf(raw, limits) == data
    assert reason(b"x" * (limits.max_message_bytes + 1), limits) == "limits"


@pytest.mark.parametrize("field", ["max_pdf_bytes", "max_depth", "max_parts"])
def test_limits_must_be_positive_integers(field):
    with pytest.raises(ValueError):
        MessageLimits(**{field: 0})


@pytest.fixture
def parser_forbidden(monkeypatch):
    """Prove a rejection comes from the raw pre-scan, before any parse allocation."""
    from iceshelf_capture import mail_message

    def forbidden(*_args, **_kwargs):
        raise AssertionError("parser reached")

    monkeypatch.setattr(mail_message, "_parse", forbidden)


@pytest.fixture
def no_prescan(monkeypatch):
    """Model a pre-scan/parser differential: the parser's own budgets must still hold."""
    from iceshelf_capture import mail_message

    monkeypatch.setattr(mail_message, "_prescan", lambda raw, limits: None)


def _siblings(count: int, headers_per_part: int = 1) -> bytes:
    part_headers = b"".join(f"X-H{i}: v\r\n".encode() for i in range(headers_per_part))
    parts = b"".join(b"--b\r\n" + part_headers + b"\r\nx\r\n" for _ in range(count))
    return _raw('multipart/mixed; boundary="b"', parts + b"--b--\r\n")


def test_many_sibling_parts_are_refused_before_parsing(parser_forbidden):
    assert reason(_siblings(200_000)) == "limits"


def test_huge_part_header_block_is_refused_before_parsing(parser_forbidden):
    assert reason(_siblings(1, headers_per_part=20_000)) == "limits"


def test_attached_message_is_another_attachment():
    inner = message(("application/pdf", PDF, "scan.pdf"))
    assert reason(message(("message/rfc822", inner, "forward.eml"))) == "other_attachment"


def test_parts_without_headers_pass_the_prescan():
    body = (
        b"--b\r\n\r\nplain body without headers\r\n"
        b"--b\r\nContent-Type: application/pdf\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        + base64.b64encode(PDF)
        + b"\r\n--b--\r\n"
    )
    assert extract_pdf(_raw('multipart/mixed; boundary="b"', body)) == PDF


def test_parser_budgets_hold_without_the_prescan(no_prescan):
    assert reason(_siblings(200_000)) == "limits"
    assert reason(_siblings(1, headers_per_part=20_000)) == "limits"
    huge = b"X-H: " + b"a" * 70_000 + b"\r\n"
    assert (
        reason(_raw('multipart/mixed; boundary="b"', b"--b\r\n" + huge + b"\r\nx\r\n--b--\r\n"))
        == "limits"
    )


@pytest.mark.parametrize(
    "raw",
    [
        pdf_message().replace(b"\r\n", b"\r"),
        _raw("multipart/mixed; boundary*=utf-8''b", b"--b\r\n\r\nx\r\n--b--\r\n"),
        _raw("multipart/mixed; boundary*0=b", b"--b\r\n\r\nx\r\n--b--\r\n"),
    ],
    ids=["bare-cr", "rfc2231-boundary", "rfc2231-continuation"],
)
def test_prescan_refuses_parser_differentials(raw, parser_forbidden):
    assert reason(raw) == "malformed"


def test_digest_parts_are_attached_messages():
    body = b"--b\r\n\r\nFrom: x\r\n\r\nx\r\n--b--\r\n"
    assert reason(_raw('multipart/digest; boundary="b"', body)) == "other_attachment"


def test_body_text_quoting_mime_headers_is_accepted():
    quoted = "Forwarded note:\nContent-Type: message/rfc822\nContent-Type: multipart/digest\n"
    raw = message(("application/pdf", PDF, "scan.pdf"), body=quoted)
    assert extract_pdf(raw) == PDF


def test_line_count_bound(parser_forbidden):
    limits = MessageLimits(max_pdf_bytes=57)
    raw = pdf_message() + b"\r\n" * (limits.max_lines + 1)
    assert reason(raw, limits) == "limits"
