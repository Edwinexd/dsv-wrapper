"""Offline tests for iExam/Daisy exam transfers (no network, no credentials).

Every client gets dummy credentials and an ``httpx.MockTransport``; nothing
here reaches iExam or Daisy. Write paths are only exercised against the mock.
"""

import inspect

import httpx
import pytest

from dsv_wrapper import AsyncIExamClient, IExamClient
from dsv_wrapper.daisy import AsyncDaisyClient, DaisyClient
from dsv_wrapper.exceptions import DaisySubmissionError, ParseError
from dsv_wrapper.parsers.daisy import parse_exam_sittings
from dsv_wrapper.parsers.iexam import parse_course_quizzes, parse_report_download_params

SITTINGS_HTML = """
<html><body>
<h2>Tentamen, 4 hp (Salsskrivning) (IDST)</h2>
<h3>Ordinarie tenta, 2026-09-26 08-11</h3>
<h4>Digital examinationsplattform: iExam</h4>
<div class="flow">
  <a href="https://iexam.dsv.su.se/course/view.php?id=493">Examinationstillfället i iExam</a>
  <a href="/anstalld/moment/exam/statistik.jspa?momenttillfID=7689&examtillfID=24559">Statistik</a>
  <a href="/anstalld/moment/exam/skannadeTentor.jspa?examtillfID=24559&momenttillfID=7689">pdf</a>
</div>
<h3>Omtenta, 2026-12-07 09-12</h3>
<div class="flow">
  <a href="https://iexam.dsv.su.se/course/view.php?id=477">Examinationstillfället i iExam</a>
  <a href="/anstalld/moment/exam/statistik.jspa?momenttillfID=7689&examtillfID=24481">Statistik</a>
</div>
<h2>Inlämningsuppgift, 3,5 hp (Utan anmälan) (IDSI)</h2>
<div class="flow">
  <a href="/anstalld/moment/exam/statistik.jspa?momenttillfID=7689&examtillfID=24635">Statistik</a>
</div>
</body></html>
"""

COURSE_HTML = """
<html><body id="page-course-view-topics">
<a href="https://iexam.dsv.su.se/mod/forum/view.php?id=5546">Forum</a>
<a href="https://iexam.dsv.su.se/mod/quiz/view.php?id=5548">
  <span class="instancename">IDSV HT2026 Omtentamen 2026-12-07
    <span class="accesshide">Quiz</span></span>
</a>
</body></html>
"""

REPORT_HTML = """
<html><body>
<form method="get" action="https://iexam.dsv.su.se/mod/quiz/report.php">
  <input type="hidden" name="sesskey" value="abc">
  <input type="hidden" name="id" value="5548">
  <input type="hidden" name="mode" value="overview">
  <input type="hidden" name="attempts" value="enrolled_with">
  <select name="download"><option value="excel">Excel</option></select>
  <button type="submit">Download</button>
</form>
</body></html>
"""

XLSX = b"PK\x03\x04fake-xlsx"
DUMMY = {"username": "user", "password": "pass"}


def _sync(client, handler):
    client._client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    client._authenticated = True
    return client


def _async(client, handler):
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    client._authenticated = True
    return client


def _forbid(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"unexpected request: {request.method} {request.url}")


# --- parsers -----------------------------------------------------------------


def test_parse_exam_sittings_links_iexam_course_per_section():
    s = parse_exam_sittings(SITTINGS_HTML, 7689)
    assert [x.examtillf_id for x in s] == [24559, 24481, 24635]
    assert [x.iexam_course_id for x in s] == [493, 477, None]
    assert s[1].title == "Omtenta, 2026-12-07 09-12"
    assert s[1].examination.startswith("Tentamen, 4 hp")
    assert s[2].title == "" and s[2].examination.startswith("Inlämningsuppgift")
    assert all(x.momenttillf_id == 7689 for x in s)


def test_parse_exam_sittings_rejects_other_pages():
    with pytest.raises(ParseError):
        parse_exam_sittings("<html><body><p>login</p></body></html>", 1)


def test_parse_course_quizzes_strips_accessibility_suffix():
    quizzes = parse_course_quizzes(COURSE_HTML)
    assert [(q.cmid, q.name) for q in quizzes] == [(5548, "IDSV HT2026 Omtentamen 2026-12-07")]


def test_parse_course_quizzes_rejects_non_course_page():
    with pytest.raises(ParseError):
        parse_course_quizzes("<html><body id='page-login-index'></body></html>")


def test_report_download_params_requires_get_form():
    action, params = parse_report_download_params(REPORT_HTML)
    assert action.endswith("/mod/quiz/report.php")
    assert params["sesskey"] == "abc" and params["attempts"] == "enrolled_with"
    with pytest.raises(ParseError):
        parse_report_download_params(REPORT_HTML.replace('method="get"', 'method="post"'))


# --- iExam client (GET only) -------------------------------------------------


def _iexam_handler(seen):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.method == "GET", "iExam client must only GET"
        if request.url.path == "/course/view.php":
            return httpx.Response(200, text=COURSE_HTML)
        if request.url.params.get("download"):
            return httpx.Response(
                200,
                content=XLSX,
                headers={
                    "content-type": "application/vnd.ms-excel",
                    "content-disposition": "attachment; filename*=UTF-8''IDSV%20grades.xlsx",
                },
            )
        return httpx.Response(200, text=REPORT_HTML)

    return handler


def test_iexam_download_quiz_report_uses_get_form():
    seen: list[httpx.Request] = []
    client = _sync(IExamClient(**DUMMY), _iexam_handler(seen))
    report = client.download_quiz_report(5548, "overview")
    assert report.filename == "IDSV grades.xlsx" and report.content == XLSX
    assert seen[-1].url.params["download"] == "excel"
    assert seen[-1].url.params["sesskey"] == "abc"
    assert [q.cmid for q in client.get_course_quizzes(477)] == [5548]


def test_iexam_report_html_instead_of_file_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=REPORT_HTML, headers={"content-type": "text/html"})

    client = _sync(IExamClient(**DUMMY), handler)
    with pytest.raises(ParseError):
        client.download_quiz_report(5548)


@pytest.mark.asyncio
async def test_async_iexam_download_quiz_report():
    seen: list[httpx.Request] = []
    client = _async(AsyncIExamClient(**DUMMY), _iexam_handler(seen))
    report = await client.download_quiz_report(5548, "responses")
    assert report.content == XLSX
    assert all(r.method == "GET" for r in seen)


def test_iexam_sync_async_parity():
    def public(cls):
        return {
            n: [p for p in inspect.signature(f).parameters if p != "self"]
            for n, f in inspect.getmembers(cls, predicate=inspect.isfunction)
            if not n.startswith("_") and n != "close"
        }

    assert public(IExamClient) == public(AsyncIExamClient)


# --- Daisy reads -------------------------------------------------------------


def test_daisy_exam_sittings_and_scan_download():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if request.url.path.endswith("momentNav.jspa"):
            assert request.url.params["akt"] == "exa"
            return httpx.Response(200, text=SITTINGS_HTML)
        if request.url.path.endswith("skannadeTentor.jspa"):
            return httpx.Response(
                200,
                content=b"%PDF-1.7",
                headers={
                    "content-type": "application/pdf;charset=UTF-8",
                    "content-disposition": "inline; filename*=UTF-8''Tentor%20IDSV.pdf",
                },
            )
        raise AssertionError(request.url)

    client = _sync(DaisyClient(**DUMMY), handler)
    assert [s.iexam_course_id for s in client.get_exam_sittings(7689)] == [493, 477, None]
    f = client.download_scanned_exams(24481, 7689)
    assert f.filename == "Tentor IDSV.pdf" and f.content == b"%PDF-1.7"


def test_daisy_scan_download_rejects_html():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>login</html>", headers={"content-type": "text/html"})

    client = _sync(DaisyClient(**DUMMY), handler)
    with pytest.raises(ParseError):
        client.download_scanned_exams(24481, 7689)


# --- Daisy writes (mock only; refused without confirm) -----------------------


def test_daisy_writes_refuse_without_confirm_and_send_nothing():
    client = _sync(DaisyClient(**DUMMY), _forbid)
    with pytest.raises(ValueError, match="confirm=True"):
        client.import_grades(24481, 7689, XLSX)
    with pytest.raises(ValueError, match="confirm=True"):
        client.upload_graded_exams(24481, 7689, b"%PDF")
    with pytest.raises(ValueError, match="confirm=True"):
        client.import_grades(24481, 7689, XLSX, confirm="yes")  # type: ignore[arg-type]


def test_daisy_import_grades_validates_before_sending():
    client = _sync(DaisyClient(**DUMMY), _forbid)
    with pytest.raises(ValueError, match="mode"):
        client.import_grades(24481, 7689, XLSX, mode="WIPE", confirm=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="id_column"):
        client.import_grades(24481, 7689, XLSX, id_column="NAME", confirm=True)  # type: ignore[arg-type]


CONFIRMED = '<html><ul class="actionMessage"><li><span>Antal nya betyg: 103</span></li></ul></html>'
REFUSED = (
    "<html><h1>Otillåtet anrop</h1><p>URL:en du har gått till får inte anropas på detta sätt."
    " Den får endast anropas inifrån Daisy.</p></html>"
)


def _daisy_handler(seen: list[httpx.Request], reply: str = CONFIRMED):
    """Serves the form pages on GET and ``reply`` on POST, like Daisy (200 either way)."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "GET":
            return httpx.Response(200, text="<html><form></form></html>")
        return httpx.Response(200, text=reply)

    return handler


def test_daisy_import_grades_request_shape():
    seen: list[httpx.Request] = []
    client = _sync(DaisyClient(**DUMMY), _daisy_handler(seen))
    res = client.import_grades(24481, 7689, XLSX, mode="ERSATT", confirm=True)
    form, req = seen
    assert form.method == "GET" and form.url.path.endswith("/importeraBetygForm.jspa")
    assert form.url.params["examtillfID"] == "24481"
    assert req.headers["referer"] == str(form.url)
    body = req.read().decode("latin-1")
    assert req.method == "POST" and req.url.path == "/anstalld/moment/exam/importeraBetyg.jspa"
    assert req.headers["content-type"].startswith("multipart/form-data")
    for name, value in (
        ("examtillfID", "24481"),
        ("momenttillfID", "7689"),
        ("kolumnInnehall", "PERSONID"),
        ("importMode", "ERSATT"),
    ):
        assert f'name="{name}"\r\n\r\n{value}\r\n' in body
    assert 'name="file"; filename="grades.xlsx"' in body
    assert res.status_code == 200 and res.message == "Antal nya betyg: 103"


@pytest.mark.parametrize(
    "reply", [REFUSED, "<html>ok</html>", '<ul class="actionError"><li>Felaktig fil</li></ul>']
)
def test_daisy_writes_fail_unless_daisy_confirms(reply):
    client = _sync(DaisyClient(**DUMMY), _daisy_handler([], reply))
    with pytest.raises(DaisySubmissionError):
        client.import_grades(24481, 7689, XLSX, confirm=True)
    with pytest.raises(DaisySubmissionError):
        client.upload_graded_exams(24481, 7689, b"%PDF", confirm=True)


def test_daisy_upload_graded_exams_request_shape():
    seen: list[httpx.Request] = []
    client = _sync(DaisyClient(**DUMMY), _daisy_handler(seen))
    client.upload_graded_exams(24481, 7689, b"%PDF", filename="r.pdf", confirm=True)
    form, req = seen
    assert form.url.path.endswith("/laddaUppBetygsattaTentorForm.jspa")
    assert req.headers["referer"] == str(form.url)
    body = req.read().decode("latin-1")
    assert req.url.path == "/anstalld/moment/exam/laddaUppBetygsattaTentor.jspa"
    assert 'name="file"; filename="r.pdf"' in body and 'name="examtillfID"' in body


@pytest.mark.asyncio
async def test_async_daisy_writes_refuse_without_confirm():
    client = _async(AsyncDaisyClient(**DUMMY), _forbid)
    with pytest.raises(ValueError, match="confirm=True"):
        await client.import_grades(24481, 7689, XLSX)
    with pytest.raises(ValueError, match="confirm=True"):
        await client.upload_graded_exams(24481, 7689, b"%PDF")


@pytest.mark.asyncio
async def test_async_daisy_import_grades_posts_from_form_and_reads_reply():
    seen: list[httpx.Request] = []
    client = _async(AsyncDaisyClient(**DUMMY), _daisy_handler(seen))
    res = await client.import_grades(24481, 7689, XLSX, confirm=True)
    form, req = seen
    assert req.headers["referer"] == str(form.url) and res.message == "Antal nya betyg: 103"
    client = _async(AsyncDaisyClient(**DUMMY), _daisy_handler([], REFUSED))
    with pytest.raises(DaisySubmissionError, match="Otillåtet anrop"):
        await client.upload_graded_exams(24481, 7689, b"%PDF", confirm=True)


def test_daisy_import_of_grades_already_in_place_is_not_a_failure():
    reply = '<ul class="actionError"><li>Antal betyg som inte behövde importeras: 103</li></ul>'
    client = _sync(DaisyClient(**DUMMY), _daisy_handler([], reply))
    res = client.import_grades(24481, 7689, XLSX, confirm=True)
    assert res.message == "Antal betyg som inte behövde importeras: 103"
