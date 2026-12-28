"""Tests for DOCX generation and the document export endpoint.

Everything runs in memory: SQLite replaces PostgreSQL, S3 is disabled or stubbed,
and generated files are read from ``BytesIO``, so nothing is written to disk.

Tests marked ``xfail(strict=True)`` describe known defects. When a defect is fixed,
its test starts failing as XPASS, which is the reminder to remove the marker.
"""
import io
import zipfile

import pytest
from botocore.exceptions import ClientError
from docx import Document as open_docx
from docx.shared import Inches, Pt

from app.core import s3_service
from app.core.config import settings
from app.core.docx_generator import convert_html_to_docx
from app.core.security import create_access_token
from app.models.models import Document, DocumentAccess, User

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
DOCUMENT_ID = "doc-1"
EXPORT_URL = f"/api/documents/{DOCUMENT_ID}/export"


def assert_docx_package(data: bytes) -> None:
    """Check that the bytes are an intact ZIP whose main part is a Word document."""
    assert isinstance(data, bytes)
    assert data.startswith(b"PK\x03\x04")
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        assert package.testzip() is None
        assert "word/document.xml" in package.namelist()
        assert f"{DOCX_MIME}.main+xml" in package.read("[Content_Types].xml").decode("utf-8")


def read_docx(data: bytes):
    assert_docx_package(data)
    return open_docx(io.BytesIO(data))


def body_paragraphs(html: str):
    """Convert HTML and return the paragraphs that follow the title."""
    return read_docx(convert_html_to_docx(html, "Title")).paragraphs[1:]


def styles_and_text(html: str):
    return [(p.style.name, p.text) for p in body_paragraphs(html)]


class TestConvertHtmlToDocx:
    def test_title_and_page_margins(self):
        doc = read_docx(convert_html_to_docx("<p>Body</p>", "Project Plan"))

        title = doc.paragraphs[0]
        assert title.text == "Project Plan"
        assert title.runs[0].bold is True
        assert title.runs[0].font.size == Pt(24)
        assert [p.text for p in doc.paragraphs[1:]] == ["Body"]

        section = doc.sections[0]
        margins = (
            section.top_margin,
            section.bottom_margin,
            section.left_margin,
            section.right_margin,
        )
        assert margins == (Inches(1),) * 4

    @pytest.mark.parametrize("html", ["", " \n\t ", "<p></p>", "<p>  </p>", "<ul></ul>"])
    def test_empty_content_still_produces_a_readable_file(self, html):
        doc = read_docx(convert_html_to_docx(html, "Empty"))
        assert doc.paragraphs[0].text == "Empty"
        assert all(p.text == "" for p in doc.paragraphs[1:])

    def test_empty_title(self):
        doc = read_docx(convert_html_to_docx("<p>Body</p>", ""))
        assert [p.text for p in doc.paragraphs] == ["", "Body"]

    @pytest.mark.parametrize("level", range(1, 7))
    def test_headings(self, level):
        html = f"<h{level}>Heading</h{level}><p>Body</p>"
        assert styles_and_text(html) == [(f"Heading {level}", "Heading"), ("Normal", "Body")]

    @pytest.mark.parametrize(
        ("tag", "attribute"),
        [
            ("strong", "bold"),
            ("b", "bold"),
            ("em", "italic"),
            ("i", "italic"),
            ("u", "underline"),
        ],
    )
    def test_inline_formatting_applies_only_inside_the_tag(self, tag, attribute):
        [paragraph] = body_paragraphs(f"<p>before <{tag}>styled</{tag}> after</p>")
        assert [run.text for run in paragraph.runs] == ["before ", "styled", " after"]

        before, styled, after = paragraph.runs
        for name in ("bold", "italic", "underline"):
            assert bool(getattr(styled, name)) is (name == attribute)
            assert not getattr(before, name)
            assert not getattr(after, name)

    def test_nested_formatting_and_space_between_runs(self):
        [paragraph] = body_paragraphs(
            "<p><strong>bold <em><u>all</u></em></strong> <em>italic</em></p>"
        )
        assert [
            (run.text, bool(run.bold), bool(run.italic), bool(run.underline))
            for run in paragraph.runs
        ] == [
            ("bold ", True, False, False),
            ("all", True, True, True),
            (" ", False, False, False),
            ("italic", False, True, False),
        ]

    @pytest.mark.parametrize(("tag", "style"), [("ul", "List Bullet"), ("ol", "List Number")])
    def test_lists(self, tag, style):
        html = f"<{tag}><li><p>One</p></li><li><p>Two</p></li></{tag}><p>After</p>"
        assert styles_and_text(html) == [(style, "One"), (style, "Two"), ("Normal", "After")]

    def test_blockquote_with_multiple_paragraphs(self):
        html = "<blockquote><p>First</p><p>Second</p></blockquote><p>After</p>"
        assert styles_and_text(html) == [
            ("Quote", "First"),
            ("Quote", "Second"),
            ("Normal", "After"),
        ]

    def test_mixed_document_keeps_block_order(self):
        html = (
            "<h1>Report</h1><p>Intro</p><ul><li><p>Point</p></li></ul>"
            "<blockquote><p>Quote</p></blockquote><ol><li><p>Step</p></li></ol><p>End</p>"
        )
        assert styles_and_text(html) == [
            ("Heading 1", "Report"),
            ("Normal", "Intro"),
            ("List Bullet", "Point"),
            ("Quote", "Quote"),
            ("List Number", "Step"),
            ("Normal", "End"),
        ]

    def test_entities_and_unicode(self):
        doc = read_docx(
            convert_html_to_docx("<p>a &lt;b&gt; &amp; c</p><p>नमस्ते 日本語 😀</p>", "Résumé <1> & 日本")
        )
        assert [p.text for p in doc.paragraphs] == [
            "Résumé <1> & 日本",
            "a <b> & c",
            "नमस्ते 日本語 😀",
        ]

    def test_malformed_html_keeps_text(self):
        [paragraph] = body_paragraphs("<p>open <strong>bold")
        assert paragraph.text == "open bold"
        assert paragraph.runs[-1].bold is True

    @pytest.mark.parametrize(
        ("html", "expected"),
        [
            ("Plain text", ["Plain text"]),
            (
                '<p><a href="https://example.com">link</a> <s>strike</s> <mark>mark</mark></p>',
                ["link", "strike", "mark"],
            ),
            ("<pre><code>first line\n  second line</code></pre>", ["first line", "second line"]),
            (
                "<table><tbody><tr><th><p>Name</p></th><td><p>Ada</p></td></tr></tbody></table>",
                ["Name", "Ada"],
            ),
            (
                '<ul data-type="taskList"><li data-checked="true"><label><input type="checkbox">'
                "<span></span></label><div><p>Task</p></div></li></ul>",
                ["Task"],
            ),
            ('<p>Before</p><hr><img src="x.png"><p>After</p>', ["Before", "After"]),
        ],
        ids=["plain-text", "inline-marks", "code-block", "table", "task-list", "rule-and-image"],
    )
    def test_text_survives_in_structures_without_dedicated_support(self, html, expected):
        """Only text and its order are checked, so adding real support will not break this."""
        doc = read_docx(convert_html_to_docx(html, "Title"))
        text = "\n".join(node.text or "" for node in doc.element.body.iter() if node.tag.endswith("}t"))
        positions = [text.find(item) for item in expected]
        assert -1 not in positions
        assert positions == sorted(positions)

    def test_large_document(self):
        html = "".join(f"<p>Paragraph {i}</p>" for i in range(500))
        paragraphs = body_paragraphs(html)
        assert [p.text for p in paragraphs] == [f"Paragraph {i}" for i in range(500)]

    def test_conversions_do_not_share_state(self):
        convert_html_to_docx("<blockquote><p><strong>unclosed", "First")
        [paragraph] = body_paragraphs("<p>plain</p>")
        assert paragraph.style.name == "Normal"
        assert not paragraph.runs[0].bold

    @pytest.mark.xfail(strict=True, raises=AssertionError, reason="<br> is dropped, joining the lines")
    def test_line_break(self):
        [paragraph] = body_paragraphs("<p>first<br>second</p>")
        assert paragraph.text == "first\nsecond"

    @pytest.mark.xfail(
        strict=True, raises=AssertionError, reason="closing a nested list resets the outer list style"
    )
    def test_numbering_continues_after_nested_list(self):
        html = "<ol><li><p>One</p><ul><li><p>Nested</p></li></ul></li><li><p>Two</p></li></ol>"
        assert body_paragraphs(html)[-1].style.name == "List Number"

    @pytest.mark.xfail(
        strict=True, raises=ValueError, reason="control characters are not valid XML and are not removed"
    )
    def test_control_characters(self):
        [paragraph] = body_paragraphs("<p>before\x0bafter</p>")
        assert "before" in paragraph.text and "after" in paragraph.text


@pytest.fixture(autouse=True)
def s3_disabled(monkeypatch):
    """Ignore AWS credentials from the environment or .env so no test can reach S3."""
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_S3_BUCKET"):
        monkeypatch.setattr(settings, name, "")


@pytest.fixture
def s3_enabled(s3_disabled, monkeypatch):
    """Pretend S3 is configured. Tests must also stub the upload."""
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_S3_BUCKET"):
        monkeypatch.setattr(settings, name, "test")


@pytest.fixture
async def export_client(client, db_engine, db_session):
    """Client signed in as the owner of DOCUMENT_ID; "outsider" has no access to it."""
    async with db_engine.begin() as conn:
        for model in (Document, DocumentAccess):
            await conn.run_sync(model.__table__.create)

    db_session.add_all(
        [
            User(id="owner", email="owner@example.com", name="Owner", password="unused"),
            User(id="outsider", email="outsider@example.com", name="Outsider", password="unused"),
            Document(id=DOCUMENT_ID, title="Stored title"),
        ]
    )
    await db_session.flush()
    db_session.add(
        DocumentAccess(id="access-1", role="owner", user_id="owner", document_id=DOCUMENT_ID)
    )
    await db_session.commit()

    client.headers["Authorization"] = f"Bearer {create_access_token('owner')}"
    return client


class TestExportEndpoint:
    async def test_returns_docx_attachment(self, export_client):
        res = await export_client.post(
            EXPORT_URL, json={"html": "<h1>Heading</h1><p>Body</p>", "title": "My Report"}
        )
        assert res.status_code == 200
        assert res.headers["content-type"] == DOCX_MIME
        assert res.headers["content-disposition"] == 'attachment; filename="My Report.docx"'
        assert int(res.headers["content-length"]) == len(res.content) > 0
        assert [p.text for p in read_docx(res.content).paragraphs] == ["My Report", "Heading", "Body"]

    async def test_blank_editor_document_can_be_exported(self, export_client):
        """The editor sends "<p></p>" for a blank document, which is not an empty body."""
        res = await export_client.post(EXPORT_URL, json={"html": "<p></p>", "title": "Blank"})
        assert res.status_code == 200
        assert read_docx(res.content).paragraphs[0].text == "Blank"

    @pytest.mark.parametrize("payload", [{}, {"html": ""}, {"html": " \n\t "}])
    async def test_empty_content_is_rejected(self, export_client, payload):
        res = await export_client.post(EXPORT_URL, json={"title": "Empty", **payload})
        assert res.status_code == 400
        assert res.json() == {"error": "No content to export"}

    @pytest.mark.parametrize(
        ("payload", "filename"),
        [
            ({}, "document.docx"),
            ({"title": "   "}, "document.docx"),
            ({"title": "  Notes  "}, "Notes.docx"),
            ({"title": 'Q1/Q2: "Plan"'}, "Q1_Q2_ _Plan_.docx"),
            ({"title": "../../etc/passwd"}, "______etc_passwd.docx"),
            ({"title": "a\r\nX-Injected: 1"}, "a__X-Injected_ 1.docx"),
        ],
        ids=["missing", "blank", "trimmed", "punctuation", "path-traversal", "header-injection"],
    )
    async def test_filename(self, export_client, payload, filename):
        res = await export_client.post(EXPORT_URL, json={"html": "<p>Body</p>", **payload})
        assert res.status_code == 200
        assert res.headers["content-disposition"] == f'attachment; filename="{filename}"'
        assert "x-injected" not in res.headers

    async def test_requires_authentication(self, export_client):
        del export_client.headers["Authorization"]
        res = await export_client.post(EXPORT_URL, json={"html": "<p>Body</p>"})
        assert res.status_code == 401
        assert res.json() == {"error": "No token provided"}

    async def test_user_without_access_gets_404(self, export_client):
        export_client.headers["Authorization"] = f"Bearer {create_access_token('outsider')}"
        res = await export_client.post(EXPORT_URL, json={"html": "<p>Body</p>"})
        assert res.status_code == 404
        assert res.json() == {"error": "Document not found"}

    async def test_unknown_document_gets_404(self, export_client):
        res = await export_client.post("/api/documents/missing/export", json={"html": "<p>Body</p>"})
        assert res.status_code == 404
        assert res.json() == {"error": "Document not found"}

    async def test_s3_upload_returns_download_url(self, export_client, s3_enabled, monkeypatch):
        uploads = []
        monkeypatch.setattr(s3_service, "_upload_to_s3_sync", lambda *args: uploads.append(args))
        monkeypatch.setattr(
            s3_service, "_generate_presigned_url_sync", lambda key, expires_in: f"https://s3.test/{key}"
        )

        res = await export_client.post(EXPORT_URL, json={"html": "<p>Body</p>", "title": "Report"})

        key = f"exports/owner/{DOCUMENT_ID}/Report.docx"
        assert res.status_code == 200
        assert res.json() == {
            "download_url": f"https://s3.test/{key}",
            "filename": "Report.docx",
            "expires_in": 3600,
        }
        [(file_bytes, uploaded_key, content_type, filename)] = uploads
        assert (uploaded_key, content_type, filename) == (key, DOCX_MIME, "Report.docx")
        assert [p.text for p in read_docx(file_bytes).paragraphs] == ["Report", "Body"]

    async def test_s3_failure_falls_back_to_direct_download(
        self, export_client, s3_enabled, monkeypatch
    ):
        attempts = []

        def failing_upload(*args):
            attempts.append(args)
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "PutObject")

        monkeypatch.setattr(s3_service, "_upload_to_s3_sync", failing_upload)

        res = await export_client.post(EXPORT_URL, json={"html": "<p>Body</p>", "title": "Report"})
        assert len(attempts) == 1
        assert res.status_code == 200
        assert res.headers["content-type"] == DOCX_MIME
        assert_docx_package(res.content)

    @pytest.mark.xfail(
        strict=True,
        raises=UnicodeEncodeError,
        reason="Content-Disposition is built without RFC 5987 encoding for non-Latin-1 titles",
    )
    async def test_non_latin_title(self, export_client):
        res = await export_client.post(EXPORT_URL, json={"html": "<p>Body</p>", "title": "日本語"})
        assert res.status_code == 200
        assert read_docx(res.content).paragraphs[0].text == "日本語"

    @pytest.mark.xfail(
        strict=True, raises=AttributeError, reason="a null field crashes instead of being handled"
    )
    @pytest.mark.parametrize("payload", [{"html": None}, {"html": "<p>Body</p>", "title": None}])
    async def test_null_fields_do_not_crash(self, export_client, payload):
        res = await export_client.post(EXPORT_URL, json=payload)
        assert res.status_code < 500
