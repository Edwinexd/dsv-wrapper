"""Parsing functions for iExam (Moodle) pages."""

import re

from ..exceptions import ParseError
from ..models import IExamQuiz
from ..utils import extract_text, parse_html

_QUIZ_RE = re.compile(r"/mod/quiz/view\.php\?id=(\d+)")


def parse_course_quizzes(html: str) -> list[IExamQuiz]:
    """Quiz activities linked from an iExam course page, in page order.

    Raises:
        ParseError: If the page is not a Moodle course page.
    """
    soup = parse_html(html)
    body = soup.find("body")
    if body is None or not str(body.get("id", "")).startswith("page-course-view"):
        raise ParseError("iExam did not return a course page")
    quizzes: dict[int, IExamQuiz] = {}
    for a in soup.find_all("a", href=True):
        m = _QUIZ_RE.search(a["href"])
        if not m:
            continue
        cmid = int(m.group(1))
        label = a.find(class_="instancename") or a
        # Moodle appends a screen-reader-only activity type ("Quiz") to the name.
        for hidden in label.find_all(class_="accesshide"):
            hidden.decompose()
        name = re.sub(r"\s+(Quiz|Test)$", "", extract_text(label))
        if cmid not in quizzes or (name and not quizzes[cmid].name):
            quizzes[cmid] = IExamQuiz(cmid=cmid, name=name)
    return list(quizzes.values())


def parse_report_download_params(html: str) -> tuple[str, dict[str, str]]:
    """The quiz report's download form: its action URL and default fields.

    The form is a GET (it only downloads), carrying ``sesskey`` and the current
    report options; callers add ``download=<format>``.

    Raises:
        ParseError: If the page has no GET download form (e.g. no permission).
    """
    soup = parse_html(html)
    for form in soup.find_all("form"):
        if not form.find(attrs={"name": "download"}):
            continue
        if (form.get("method") or "get").lower() != "get":
            raise ParseError("iExam report download form is not a GET form")
        params = {
            i["name"]: i.get("value", "")
            for i in form.find_all("input")
            if i.get("name") and i.get("type") != "submit"
        }
        return form.get("action") or "", params
    raise ParseError("iExam quiz report has no download form (missing permission?)")
