"""iExam client: DSV's Moodle examination platform (read-only).

Lists a course's quizzes and downloads quiz reports (grades overview and
responses), the same files a teacher gets from the report page's download
button. The client only issues GET requests after the SSO login.
"""

import logging
import re
from urllib.parse import unquote

import httpx

from .auth.cache_backend import CacheBackend
from .base import BaseAsyncClient, BaseClient
from .exceptions import ParseError
from .models import IExamQuiz, QuizReport, QuizReportFormat, QuizReportMode
from .parsers import iexam as iexam_parsers
from .utils import DSV_URLS

logger = logging.getLogger(__name__)

_FILENAME_STAR_RE = re.compile(r"filename\*=(?:UTF-8'')?([^;]+)", re.I)
_FILENAME_RE = re.compile(r'filename="?([^";]+)"?', re.I)


def _report_filename(response: httpx.Response, cmid: int, mode: str, fmt: str) -> str:
    cd = response.headers.get("content-disposition", "")
    m = _FILENAME_STAR_RE.search(cd) or _FILENAME_RE.search(cd)
    if m:
        return unquote(m.group(1).strip().strip('"'))
    ext = {"excel": "xlsx"}.get(fmt, fmt)
    return f"quiz-{cmid}-{mode}.{ext}"


def _report_params(html: str, fmt: str) -> tuple[str, dict[str, str]]:
    action, params = iexam_parsers.parse_report_download_params(html)
    params["download"] = fmt
    return action, params


def _check_report(response: httpx.Response) -> None:
    response.raise_for_status()
    if response.headers.get("content-type", "").startswith("text/html"):
        raise ParseError("iExam returned a page instead of the report file")


class IExamClient(BaseClient):
    """Synchronous, read-only iExam client."""

    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        cache_backend: CacheBackend | None = None,
        cache_ttl: int = 86400,
    ):
        super().__init__(
            username,
            password,
            "iexam",
            DSV_URLS["iexam"],
            cache_backend=cache_backend,
            cache_ttl=cache_ttl,
        )

    def get_course_quizzes(self, course_id: int) -> list[IExamQuiz]:
        """Quiz activities in an iExam course (e.g. the exam quiz of a sitting)."""
        self._ensure_authenticated()
        r = self._client.get(
            f"{self.base_url}/course/view.php", params={"id": course_id}, timeout=60
        )
        r.raise_for_status()
        return iexam_parsers.parse_course_quizzes(r.text)

    def download_quiz_report(
        self, cmid: int, mode: QuizReportMode = "overview", fmt: QuizReportFormat = "excel"
    ) -> QuizReport:
        """Download a quiz report (``overview`` = grades, ``responses``)."""
        self._ensure_authenticated()
        page = self._client.get(
            f"{self.base_url}/mod/quiz/report.php", params={"id": cmid, "mode": mode}, timeout=60
        )
        page.raise_for_status()
        action, params = _report_params(page.text, fmt)
        r = self._client.get(
            action or f"{self.base_url}/mod/quiz/report.php", params=params, timeout=300
        )
        _check_report(r)
        return QuizReport(filename=_report_filename(r, cmid, mode, fmt), content=r.content)


class AsyncIExamClient(BaseAsyncClient):
    """Asynchronous, read-only iExam client."""

    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        cache_backend: CacheBackend | None = None,
        cache_ttl: int = 86400,
    ):
        super().__init__(
            username,
            password,
            "iexam",
            DSV_URLS["iexam"],
            cache_backend=cache_backend,
            cache_ttl=cache_ttl,
        )

    async def get_course_quizzes(self, course_id: int) -> list[IExamQuiz]:
        """Quiz activities in an iExam course (e.g. the exam quiz of a sitting)."""
        await self._ensure_authenticated()
        r = await self._client.get(
            f"{self.base_url}/course/view.php", params={"id": course_id}, timeout=60
        )
        r.raise_for_status()
        return iexam_parsers.parse_course_quizzes(r.text)

    async def download_quiz_report(
        self, cmid: int, mode: QuizReportMode = "overview", fmt: QuizReportFormat = "excel"
    ) -> QuizReport:
        """Download a quiz report (``overview`` = grades, ``responses``)."""
        await self._ensure_authenticated()
        page = await self._client.get(
            f"{self.base_url}/mod/quiz/report.php", params={"id": cmid, "mode": mode}, timeout=60
        )
        page.raise_for_status()
        action, params = _report_params(page.text, fmt)
        r = await self._client.get(
            action or f"{self.base_url}/mod/quiz/report.php", params=params, timeout=300
        )
        _check_report(r)
        return QuizReport(filename=_report_filename(r, cmid, mode, fmt), content=r.content)
