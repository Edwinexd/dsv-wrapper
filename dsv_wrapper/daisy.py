"""Daisy client for room booking and schedule management."""

import asyncio
import logging
import re
from datetime import date, time
from urllib.parse import unquote

import httpx

from .auth.cache_backend import CacheBackend
from .base import BaseAsyncClient, BaseClient
from .exceptions import (
    BookingError,
    DaisySubmissionError,
    NetworkError,
    ParseError,
    RoomNotAvailableError,
)
from .models import (
    CourseExam,
    CourseStaff,
    DaisyCourse,
    DaisyFile,
    DaisySubmission,
    ExamSitting,
    GradeIdColumn,
    GradeImportMode,
    InstitutionID,
    RoomActivity,
    RoomCategory,
    Schedule,
    Semester,
    Staff,
    Student,
)
from .parsers import daisy as daisy_parsers
from .utils import (
    DSV_URLS,
    build_url,
    extract_text,
    parse_html,
)

logger = logging.getLogger(__name__)

# Default concurrency for bulk operations
DEFAULT_MAX_CONCURRENT = 20

# Daisy returns up to 20 course-search results per page
COURSE_SEARCH_PAGE_SIZE = 20


def _validate_language(language: str) -> None:
    """Reject page languages Daisy does not serve."""
    if language not in {"sv", "en"}:
        raise ValueError("language must be 'sv' or 'en'")


def _build_course_search_form(
    *,
    semester: Semester | None,
    semester_from: Semester | None,
    semester_to: Semester | None,
    beteckning: str,
    name: str,
    institution_id: str | InstitutionID,
    query_page: int,
) -> dict[str, str]:
    """Build POST form data for ``/sok/sokmoment.jspa``.

    ``semester`` (single term) takes precedence over ``semester_from``/``semester_to``.
    A semester value of ``None`` on either bound omits that filter, returning
    courses across all terms available in Daisy.
    """
    if semester is not None:
        semester_from = semester_to = semester
    inst_val = institution_id.value if hasattr(institution_id, "value") else institution_id
    form: dict[str, str] = {
        "beteckning": beteckning or "",
        "namn": name or "",
        "kursID": "",
        "searchTerm": "",
        "momentansvID": "",
        "institution": inst_val or "",
        "searchInstInUnits": "true",
        "nyckelbegrepp": "",
        "fromTerminID": semester_from.termin_id if semester_from else "",
        "tomTerminID": semester_to.termin_id if semester_to else "",
    }
    if query_page > 0:
        form["querypage"] = str(query_page)
    return form


_EXAM_PATH = "/anstalld/moment/exam"
_GRADE_ID_COLUMNS = ("PERSONID", "PERSONNUMMER", "ANONYMKOD", "ANVANDARNAMN")
_GRADE_IMPORT_MODES = ("LAGG_TILL", "ERSATT", "ERSATT_OCH_TOM")
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _require_confirm(confirm: bool, action: str) -> None:
    """Writes to Daisy change official records; refuse unless explicitly confirmed."""
    if confirm is not True:
        raise ValueError(f"Refusing to {action} in Daisy without confirm=True")


def _grade_import_form(
    examtillf_id: int, momenttillf_id: int, id_column: str, mode: str
) -> dict[str, str]:
    if id_column not in _GRADE_ID_COLUMNS:
        raise ValueError(f"id_column must be one of {_GRADE_ID_COLUMNS}")
    if mode not in _GRADE_IMPORT_MODES:
        raise ValueError(f"mode must be one of {_GRADE_IMPORT_MODES}")
    return {
        "examtillfID": str(examtillf_id),
        "momenttillfID": str(momenttillf_id),
        "kolumnInnehall": id_column,
        "importMode": mode,
    }


def _pdf_file(response: httpx.Response, examtillf_id: int) -> DaisyFile:
    response.raise_for_status()
    if not response.headers.get("content-type", "").startswith("application/pdf"):
        raise ParseError("Daisy did not return the scanned exams PDF")
    cd = response.headers.get("content-disposition", "")
    m = re.search(r"filename\*=(?:UTF-8'')?([^;]+)", cd, re.I)
    name = unquote(m.group(1).strip().strip('"')) if m else f"scanned-exams-{examtillf_id}.pdf"
    return DaisyFile(filename=name, content=response.content)


def _form_url(base_url: str, form: str, examtillf_id: int, momenttillf_id: int) -> str:
    return (
        f"{base_url}{_EXAM_PATH}/{form}.jspa"
        f"?examtillfID={examtillf_id}&momenttillfID={momenttillf_id}"
    )


def _referer_headers(base_url: str, form_response: httpx.Response) -> dict[str, str]:
    """Daisy accepts a write only "from within Daisy": posted from the page
    holding its form. Without this it answers 200 with "Otillåtet anrop" and
    does nothing."""
    form_response.raise_for_status()
    return {"Referer": str(form_response.url), "Origin": base_url}


def _submission(response: httpx.Response) -> DaisySubmission:
    """Daisy's verdict on a write, read from its reply page (always HTTP 200)."""
    response.raise_for_status()
    messages, errors = daisy_parsers.parse_submission_reply(response.text)
    if errors:
        raise DaisySubmissionError("; ".join(errors))
    if not messages:
        raise DaisySubmissionError(
            "Daisy did not confirm the submission (no result message on its reply page)"
        )
    return DaisySubmission(
        status_code=response.status_code, url=str(response.url), message="; ".join(messages)
    )


class DaisyClient(BaseClient):
    """Synchronous client for Daisy system."""

    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        service: str = "daisy_staff",
        cache_backend: CacheBackend | None = None,
        cache_ttl: int = 86400,
        max_concurrent: int = DEFAULT_MAX_CONCURRENT,
    ):
        """Initialize Daisy client.

        Args:
            username: SU username (default: read from SU_USERNAME env var)
            password: SU password (default: read from SU_PASSWORD env var)
            service: Service type (daisy_staff or daisy_student)
            cache_backend: Cache backend for authentication cookies (default: NullCache)
            cache_ttl: Cache TTL in seconds (default: 86400 = 24 hours)
            max_concurrent: Maximum concurrent requests for bulk operations (default: 20)

        Raises:
            AuthenticationError: If username/password not provided and not in env vars
        """
        super().__init__(
            username,
            password,
            service,
            DSV_URLS[service],
            cache_backend=cache_backend,
            cache_ttl=cache_ttl,
        )
        self.max_concurrent = max_concurrent

    def get_schedule(self, category: RoomCategory, schedule_date: date | None = None) -> Schedule:
        """Get room schedule for a category and date.

        Args:
            category: Room category
            schedule_date: Date to get schedule for (default: today)

        Returns:
            Schedule object with activities

        Raises:
            ParseError: If schedule parsing fails
        """
        self._ensure_authenticated()

        if schedule_date is None:
            schedule_date = date.today()

        url = f"{self.base_url}/servlet/schema.LokalSchema"

        data = {
            "lokalkategori": str(category.value),
            "year": schedule_date.year,
            "month": f"{schedule_date.month:02d}",
            "day": f"{schedule_date.day:02d}",
            "datumSubmit": "Visa",
        }

        response = self._client.post(url, data=data)
        response.raise_for_status()

        return daisy_parsers.parse_schedule(response.text)

    def book_room(
        self,
        room_id: str,
        schedule_date: date,
        start_time: time,
        end_time: time,
        purpose: str | None = None,
    ) -> bool:
        """Book a room for a specific time slot.

        Args:
            room_id: Room ID
            schedule_date: Date to book
            start_time: Start time
            end_time: End time
            purpose: Booking purpose (optional)

        Returns:
            True if booking successful

        Raises:
            BookingError: If booking fails
            RoomNotAvailableError: If room is not available
        """
        self._ensure_authenticated()

        booking_url = build_url(
            self.base_url,
            "book",
            room=room_id,
            date=schedule_date.isoformat(),
            start=start_time.strftime("%H:%M"),
            end=end_time.strftime("%H:%M"),
        )

        data = {}
        if purpose:
            data["purpose"] = purpose

        response = self._client.post(booking_url, data=data)

        if response.status_code == 409:
            raise RoomNotAvailableError(f"Room {room_id} is not available for the requested time")

        if not response.is_success:
            raise BookingError(f"Booking failed with status {response.status_code}")

        # Check if booking was successful
        soup = parse_html(response.text)
        success_msg = soup.find(text=re.compile(r"bokning|booked|success", re.I))

        if success_msg:
            return True

        error_msg = soup.find("div", class_=re.compile(r"error|alert"))
        if error_msg:
            raise BookingError(f"Booking failed: {extract_text(error_msg)}")

        return True

    def search_students(
        self,
        last_name: str = "",
        first_name: str = "",
        email: str = "",
        username: str = "",
        institution_id: str | InstitutionID = "",
        page_size: int = 25,
    ) -> list[Student]:
        """Search for students via Daisy's ``/sok/visastudent.jspa`` form.

        At least one of the name/email/username filters should be provided;
        an unfiltered search may return tens of thousands of rows. ``hogskolaID``
        is hardcoded to SU (``5``) for now.

        Args:
            last_name: ``efternamn`` field.
            first_name: ``fornamn`` field.
            email: ``epost`` field.
            username: ``anvandarnamn`` field.
            institution_id: ``institutionID`` field (DSV's id is ``4``).
            page_size: Daisy page size (25/50/75/100).

        Returns:
            List of Student rows. The returned objects have ``person_id``
            and ``profile_url`` populated but ``username=None`` – call
            :meth:`Student.get_username` to resolve.
        """
        self._ensure_authenticated()
        inst_val = institution_id.value if hasattr(institution_id, "value") else institution_id
        form = {
            "efternamn": last_name,
            "fornamn": first_name,
            "epost": email,
            "anvandarnamn": username,
            "hogskolaID": "5",
            "terminID": "",
            "institutionID": inst_val or "",
            "kursID": "",
            "programID": "",
            "pageSize": str(page_size),
            "action:sokstudent": "Sök",
        }
        response = self._client.post(f"{self.base_url}/sok/visastudent.jspa", data=form, timeout=30)
        response.raise_for_status()
        return daisy_parsers.parse_students(response.text, self.base_url)

    def get_student_details(self, person_id: str) -> Student:
        """Fetch a student's profile page and return a populated Student."""
        self._ensure_authenticated()
        url = f"{self.base_url}/anstalld/student/studentinfo.jspa?personID={person_id}"
        response = self._client.get(url, timeout=15)
        response.raise_for_status()
        return daisy_parsers.parse_student_details(person_id, response.text, self.base_url)

    def get_room_activities(
        self, room_id: str, schedule_date: date | None = None
    ) -> list[RoomActivity]:
        """Get all activities scheduled in a room.

        Args:
            room_id: Room ID
            schedule_date: Date to get activities for (default: today)

        Returns:
            List of RoomActivity objects
        """
        self._ensure_authenticated()

        if schedule_date is None:
            schedule_date = date.today()

        url = build_url(
            self.base_url,
            "rooms",
            room_id,
            "activities",
            date=schedule_date.isoformat(),
        )

        response = self._client.get(url)
        response.raise_for_status()

        return daisy_parsers.parse_activities(response.text, room_id, schedule_date)

    def search_staff(
        self,
        last_name: str = "",
        first_name: str = "",
        email: str = "",
        username: str = "",
        institution_id: str | InstitutionID = InstitutionID.DSV,
        unit_id: str = "",
    ) -> list[Staff]:
        """Search for staff members in Daisy.

        Args:
            last_name: Last name to search for
            first_name: First name to search for
            email: Email to search for
            username: Username to search for
            institution_id: Institution ID (default: InstitutionID.DSV)
            unit_id: Unit ID filter

        Returns:
            List of Staff objects with basic info
        """
        self._ensure_authenticated()

        logger.info(f"Searching for staff at institution {institution_id}")

        # Convert enum to value if needed
        institution_value = (
            institution_id.value if hasattr(institution_id, "value") else institution_id
        )

        form_data = {
            "efternamn": last_name,
            "fornamn": first_name,
            "epost": email,
            "anvandarnamn": username,
            "svenskTitel": "",
            "engelskTitel": "",
            "personalkategori": "",
            "institutionID": institution_value,
            "anstalldTyp": "ALL",
            "enhetID": unit_id,
            "action:sokanstalld": "Sök",
        }

        response = self._client.post(
            f"{self.base_url}/sok/visaanstalld.jspa", data=form_data, timeout=30
        )
        response.raise_for_status()

        return daisy_parsers.parse_staff_search(response.text, self.base_url)

    def get_staff_details(self, person_id: str) -> Staff:
        """Get detailed information for a specific staff member.

        Args:
            person_id: Person ID

        Returns:
            Staff object with complete details
        """
        self._ensure_authenticated()

        logger.debug(f"Fetching details for staff {person_id}")

        url = f"{self.base_url}/anstalld/anstalldinfo.jspa?personID={person_id}"
        response = self._client.get(url, timeout=10)
        response.raise_for_status()

        return daisy_parsers.parse_staff_details(person_id, response.text, self.base_url)

    def get_all_staff(
        self,
        institution_id: str | InstitutionID = InstitutionID.DSV,
        max_retries: int = 3,
    ) -> list[Staff]:
        """Get all staff members with complete details.

        Fetches staff details in parallel using threads, retrying failures.

        Args:
            institution_id: Institution ID (default: InstitutionID.DSV)
            max_retries: Maximum retry attempts for failed fetches (default: 3)

        Returns:
            List of Staff objects with complete details
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed

        self._ensure_authenticated()

        logger.info(f"Fetching all staff for institution {institution_id}")

        # First, search for all staff
        staff_list = self.search_staff(institution_id=institution_id)
        logger.info(f"Fetching details for {len(staff_list)} staff members...")

        detailed_staff: list[Staff] = []
        failed: list[Staff] = []

        def fetch_one(staff: Staff) -> tuple[Staff, Staff | None]:
            """Fetch details for one staff member."""
            try:
                return staff, self.get_staff_details(staff.person_id)
            except (NetworkError, ParseError, httpx.HTTPError) as e:
                logger.warning(f"Error fetching details for {staff.name}: {e}")
                return staff, None

        # First pass - fetch all in parallel
        with ThreadPoolExecutor(max_workers=self.max_concurrent) as executor:
            futures = {executor.submit(fetch_one, staff): staff for staff in staff_list}
            completed = 0

            for future in as_completed(futures):
                staff, result = future.result()
                completed += 1

                if result is not None:
                    detailed_staff.append(result)
                else:
                    failed.append(staff)

                if completed % 50 == 0:
                    logger.info(f"Progress: {completed}/{len(staff_list)}")

        # Retry failed ones
        for retry in range(max_retries):
            if not failed:
                break

            logger.info(f"Retry {retry + 1}/{max_retries}: {len(failed)} staff members")
            still_failed: list[Staff] = []

            with ThreadPoolExecutor(max_workers=self.max_concurrent) as executor:
                futures = {executor.submit(fetch_one, staff): staff for staff in failed}

                for future in as_completed(futures):
                    staff, result = future.result()
                    if result is not None:
                        detailed_staff.append(result)
                    else:
                        still_failed.append(staff)

            failed = still_failed

        if failed:
            logger.error(f"Failed to fetch {len(failed)} staff after {max_retries} retries")
            for staff in failed:
                logger.error(f"  - {staff.name} (ID: {staff.person_id})")

        logger.info(f"Completed: {len(detailed_staff)} staff members with details")
        return detailed_staff

    def download_profile_picture(self, url: str) -> bytes:
        """Download a profile picture from the given URL.

        Transient failures are retried by the client's transport.

        Args:
            url: The URL of the profile picture

        Returns:
            Image bytes

        Raises:
            NetworkError: If the download fails
            ValueError: If the response is not an image
        """
        self._ensure_authenticated()

        try:
            response = self._client.get(url, timeout=10)
            response.raise_for_status()
        except httpx.HTTPError as e:
            raise NetworkError(f"Failed to download profile picture: {e}") from e

        content_type = response.headers.get("Content-Type", "")
        if "image" not in content_type:
            raise ValueError(f"URL did not return an image (Content-Type: {content_type})")

        return response.content

    def get_courses(
        self,
        semester: Semester | None = None,
        *,
        semester_from: Semester | None = None,
        semester_to: Semester | None = None,
        beteckning: str = "",
        name: str = "",
        institution_id: str | InstitutionID = InstitutionID.DSV,
        max_pages: int | None = None,
    ) -> list[DaisyCourse]:
        """List course offerings ("moment") in Daisy.

        Auto-paginates Daisy's ``/sok/sokmoment.jspa`` search.

        Args:
            semester: Restrict to a single semester (e.g. ``Semester.from_label("VT2026")``).
                Mutually exclusive with ``semester_from``/``semester_to``.
            semester_from: Lower-bound semester (inclusive).
            semester_to: Upper-bound semester (inclusive).
            beteckning: Filter by course code substring (case-insensitive in Daisy).
            name: Filter by course name substring.
            institution_id: Institution scope (default DSV).
            max_pages: Stop after this many pages of 20 results. ``None`` = all pages.

        Returns:
            List of DaisyCourse instances with search-page data populated
            (no syllabus_url / unit – use :meth:`get_course` for that).
        """
        self._ensure_authenticated()
        if semester is not None and (semester_from or semester_to):
            raise ValueError("Pass either `semester` or `semester_from`/`semester_to`, not both")

        url = f"{self.base_url}/sok/sokmoment.jspa"
        all_courses: list[DaisyCourse] = []
        page = 0
        while True:
            form = _build_course_search_form(
                semester=semester,
                semester_from=semester_from,
                semester_to=semester_to,
                beteckning=beteckning,
                name=name,
                institution_id=institution_id,
                query_page=page,
            )
            response = self._client.post(url, data=form, timeout=30)
            response.raise_for_status()
            courses, range_from, range_to, total = daisy_parsers.parse_course_search(
                response.text, self.base_url
            )
            all_courses.extend(courses)
            if not courses or range_to is None or total is None or range_to >= total:
                break
            page += 1
            if max_pages is not None and page >= max_pages:
                break
        return all_courses

    def _get_course_page(self, servlet: str, momenttillf_id: str | int, language: str) -> str:
        """Fetch a public per-course servlet page (momentinfo, schedule) as HTML."""
        _validate_language(language)
        self._ensure_authenticated()
        response = self._client.get(
            f"{self.base_url}/servlet/{servlet}",
            params={"id": str(momenttillf_id), "daisy__lang": language},
            timeout=15,
        )
        response.raise_for_status()
        return response.text

    def get_course(self, momenttillf_id: str | int, *, language: str = "sv") -> DaisyCourse:
        """Fetch the public detail page for a course offering.

        Returns a :class:`DaisyCourse` with everything the detail page shows:
        ``ects``, ``unit``, ``level``, ``semester``, ``start_date``/``end_date``,
        language of instruction, prerequisites, web page, course analysis,
        the aim/content/instruction/examination texts, literature and the
        syllabus courses (incl. ``syllabus_url``).

        Args:
            momenttillf_id: Daisy course-offering id.
            language: Page language (``"sv"`` or ``"en"``). Names and free-text
                fields come back in this language.

        Raises:
            ValueError: If ``language`` is unsupported.
            ParseError: If the page is not a course information page.
        """
        html = self._get_course_page("momentinfo.Momentinfo", momenttillf_id, language)
        return daisy_parsers.parse_course_detail(html, str(momenttillf_id), self.base_url)

    def get_course_schedule_ical(self, momenttillf_id: str | int, *, language: str = "sv") -> str:
        """Fetch a course offering's authenticated iCalendar schedule.

        The returned RFC 5545 document is suitable for calendar synchronization.
        In particular, Daisy supplies stable ``UID`` values and ``LAST-MODIFIED``
        timestamps that consumers should use for idempotent upserts. Events removed
        from a later snapshot can be treated as deletions by the consumer.

        Args:
            momenttillf_id: Daisy course-offering id.
            language: Calendar language (``"sv"`` or ``"en"``).

        Returns:
            The complete iCalendar document as text.

        Raises:
            ValueError: If ``language`` is unsupported.
            ParseError: If Daisy does not return an iCalendar document.
        """
        self._ensure_authenticated()
        _validate_language(language)
        response = self._client.get(
            f"{self.base_url}/servlet/schema.CourseSegmentInstanceCalendarICS",
            params={"id": str(momenttillf_id), "daisy__lang": language},
            timeout=15,
        )
        response.raise_for_status()
        calendar = response.text.lstrip("\ufeff\r\n ")
        if not calendar.startswith("BEGIN:VCALENDAR") or "END:VCALENDAR" not in calendar:
            raise ParseError("Daisy did not return a valid iCalendar course schedule")
        return calendar

    def get_course_exams(
        self, momenttillf_id: str | int, *, language: str = "sv"
    ) -> list[CourseExam]:
        """Fetch the examination occasions for a course offering.

        Parses the *Examinationer* table of the public course schedule page:
        every exam sitting (ordinary, re-exam, …) with date, time and rooms,
        plus deadlines for assignments/project work (no time or rooms).
        Works for any course in Daisy.

        Args:
            momenttillf_id: Daisy course-offering id.
            language: Page language (``"sv"`` or ``"en"``). Affects the
                component name (*Tentamen* / *Written exam*) and some room
                names (*Aula NOD* / *Auditorium NOD*).

        Raises:
            ValueError: If ``language`` is unsupported.
            ParseError: If Daisy does not return a course schedule page.
        """
        html = self._get_course_page("schema.moment.Momentschema", momenttillf_id, language)
        return daisy_parsers.parse_course_exams(html)

    def get_course_participants(
        self, momenttillf_id: str | int, *, language: str = "sv"
    ) -> list[CourseStaff]:
        """Fetch the role-grouped staff/participants list for a course offering.

        Parses the *Medverkande* section of the public momentinfo page, which
        groups people by free-text role (e.g. *Kurs-/delkursansvarig*,
        *Examination*, *Handledare*, *Laborationsledare*, *Administration*).
        A person appearing under multiple groups is returned once with all
        their roles in :attr:`CourseStaff.roles`.

        Works for any course in Daisy – this endpoint is not gated to the
        course's own teaching team.

        Args:
            momenttillf_id: Daisy course-offering id.
            language: Page language (``"sv"`` or ``"en"``). Role names are
                translated by Daisy, e.g. *Handledare* becomes *Course assistant*.
        """
        html = self._get_course_page("momentinfo.Momentinfo", momenttillf_id, language)
        return daisy_parsers.parse_course_participants(html, self.base_url)

    def get_exam_sittings(self, momenttillf_id: str | int) -> list[ExamSitting]:
        """Examination sittings of a course offering, with their iExam course.

        Reads the staff *Examination* tab (requires a staff login with access
        to the course).
        """
        self._ensure_authenticated()
        r = self._client.get(
            f"{self.base_url}/anstalld/moment/momentNav.jspa",
            params={"momenttillfID": str(momenttillf_id), "akt": "exa"},
            timeout=30,
            follow_redirects=True,
        )
        r.raise_for_status()
        return daisy_parsers.parse_exam_sittings(r.text, int(momenttillf_id))

    def download_scanned_exams(self, examtillf_id: int, momenttillf_id: int) -> DaisyFile:
        """The sitting's scanned (ungraded) exams as one PDF, cover pages included.

        Daisy builds this PDF on every request, so it always reflects the
        current scan.
        """
        self._ensure_authenticated()
        r = self._client.get(
            f"{self.base_url}{_EXAM_PATH}/skannadeTentor.jspa",
            params={"examtillfID": examtillf_id, "momenttillfID": momenttillf_id},
            timeout=300,
            follow_redirects=True,
        )
        return _pdf_file(r, examtillf_id)

    def import_grades(
        self,
        examtillf_id: int,
        momenttillf_id: int,
        xlsx: bytes,
        *,
        filename: str = "grades.xlsx",
        id_column: GradeIdColumn = "PERSONID",
        mode: GradeImportMode = "LAGG_TILL",
        confirm: bool = False,
    ) -> DaisySubmission:
        """WRITE: import grades from an Excel sheet into a sitting.

        The sheet's first column holds ``id_column``. Refuses unless
        ``confirm=True``. Students missing from the sheet are unaffected and
        already reported grades never change. Raises ``DaisySubmissionError``
        unless Daisy's reply confirms the import.
        """
        _require_confirm(confirm, "import grades")
        data = _grade_import_form(examtillf_id, momenttillf_id, id_column, mode)
        self._ensure_authenticated()
        form = self._client.get(
            _form_url(self.base_url, "importeraBetygForm", examtillf_id, momenttillf_id),
            timeout=30,
            follow_redirects=True,
        )
        r = self._client.post(
            f"{self.base_url}{_EXAM_PATH}/importeraBetyg.jspa",
            headers=_referer_headers(self.base_url, form),
            data=data,
            files={"file": (filename, xlsx, XLSX_MIME)},
            timeout=120,
            follow_redirects=True,
        )
        return _submission(r)

    def upload_graded_exams(
        self,
        examtillf_id: int,
        momenttillf_id: int,
        pdf: bytes,
        *,
        filename: str = "graded.pdf",
        confirm: bool = False,
    ) -> DaisySubmission:
        """WRITE: upload the graded exams PDF for a sitting.

        Refuses unless ``confirm=True``. Raises ``DaisySubmissionError`` unless
        Daisy's reply confirms the upload.
        """
        _require_confirm(confirm, "upload graded exams")
        self._ensure_authenticated()
        form = self._client.get(
            _form_url(self.base_url, "laddaUppBetygsattaTentorForm", examtillf_id, momenttillf_id),
            timeout=30,
            follow_redirects=True,
        )
        r = self._client.post(
            f"{self.base_url}{_EXAM_PATH}/laddaUppBetygsattaTentor.jspa",
            headers=_referer_headers(self.base_url, form),
            data={"examtillfID": str(examtillf_id), "momenttillfID": str(momenttillf_id)},
            files={"file": (filename, pdf, "application/pdf")},
            timeout=600,
            follow_redirects=True,
        )
        return _submission(r)


class AsyncDaisyClient(BaseAsyncClient):
    """Asynchronous client for Daisy system."""

    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        service: str = "daisy_staff",
        cache_backend: CacheBackend | None = None,
        cache_ttl: int = 86400,
        max_concurrent: int = DEFAULT_MAX_CONCURRENT,
    ):
        """Initialize async Daisy client.

        Args:
            username: SU username (default: read from SU_USERNAME env var)
            password: SU password (default: read from SU_PASSWORD env var)
            service: Service type (daisy_staff or daisy_student)
            cache_backend: Cache backend for authentication cookies (default: NullCache)
            cache_ttl: Cache TTL in seconds (default: 86400 = 24 hours)
            max_concurrent: Maximum concurrent requests for bulk operations (default: 20)

        Raises:
            AuthenticationError: If username/password not provided and not in env vars
        """
        super().__init__(
            username,
            password,
            service,
            DSV_URLS[service],
            cache_backend=cache_backend,
            cache_ttl=cache_ttl,
            follow_redirects=False,
        )
        self.max_concurrent = max_concurrent

    async def get_schedule(
        self, category: RoomCategory, schedule_date: date | None = None
    ) -> Schedule:
        """Get room schedule for a category and date.

        Args:
            category: Room category
            schedule_date: Date to get schedule for (default: today)

        Returns:
            Schedule object with activities

        Raises:
            ParseError: If schedule parsing fails
        """
        await self._ensure_authenticated()

        if schedule_date is None:
            schedule_date = date.today()

        url = f"{self.base_url}/servlet/schema.LokalSchema"

        data = {
            "lokalkategori": str(category.value),
            "year": schedule_date.year,
            "month": f"{schedule_date.month:02d}",
            "day": f"{schedule_date.day:02d}",
            "datumSubmit": "Visa",
        }

        response = await self._client.post(url, data=data)
        response.raise_for_status()

        return daisy_parsers.parse_schedule(response.text)

    async def book_room(
        self,
        room_id: str,
        schedule_date: date,
        start_time: time,
        end_time: time,
        purpose: str | None = None,
    ) -> bool:
        """Book a room for a specific time slot.

        Args:
            room_id: Room ID
            schedule_date: Date to book
            start_time: Start time
            end_time: End time
            purpose: Booking purpose (optional)

        Returns:
            True if booking successful

        Raises:
            BookingError: If booking fails
            RoomNotAvailableError: If room is not available
        """
        await self._ensure_authenticated()

        booking_url = build_url(
            self.base_url,
            "book",
            room=room_id,
            date=schedule_date.isoformat(),
            start=start_time.strftime("%H:%M"),
            end=end_time.strftime("%H:%M"),
        )

        data = {}
        if purpose:
            data["purpose"] = purpose

        response = await self._client.post(booking_url, data=data)

        if response.status_code == 409:
            raise RoomNotAvailableError(f"Room {room_id} is not available for the requested time")

        if not response.is_success:
            raise BookingError(f"Booking failed with status {response.status_code}")

        # Check if booking was successful
        soup = parse_html(response.text)
        success_msg = soup.find(text=re.compile(r"bokning|booked|success", re.I))

        if success_msg:
            return True

        error_msg = soup.find("div", class_=re.compile(r"error|alert"))
        if error_msg:
            raise BookingError(f"Booking failed: {extract_text(error_msg)}")

        return True

    async def search_students(
        self,
        last_name: str = "",
        first_name: str = "",
        email: str = "",
        username: str = "",
        institution_id: str | InstitutionID = "",
        page_size: int = 25,
    ) -> list[Student]:
        """Search for students. See :meth:`DaisyClient.search_students`."""
        await self._ensure_authenticated()
        inst_val = institution_id.value if hasattr(institution_id, "value") else institution_id
        form = {
            "efternamn": last_name,
            "fornamn": first_name,
            "epost": email,
            "anvandarnamn": username,
            "hogskolaID": "5",
            "terminID": "",
            "institutionID": inst_val or "",
            "kursID": "",
            "programID": "",
            "pageSize": str(page_size),
            "action:sokstudent": "Sök",
        }
        response = await self._client.post(
            f"{self.base_url}/sok/visastudent.jspa", data=form, timeout=30
        )
        response.raise_for_status()
        return daisy_parsers.parse_students(response.text, self.base_url)

    async def get_student_details(self, person_id: str) -> Student:
        """Fetch a student's profile page and return a populated Student."""
        await self._ensure_authenticated()
        url = f"{self.base_url}/anstalld/student/studentinfo.jspa?personID={person_id}"
        response = await self._client.get(url, timeout=15)
        response.raise_for_status()
        return daisy_parsers.parse_student_details(person_id, response.text, self.base_url)

    async def get_room_activities(
        self, room_id: str, schedule_date: date | None = None
    ) -> list[RoomActivity]:
        """Get all activities scheduled in a room.

        Args:
            room_id: Room ID
            schedule_date: Date to get activities for (default: today)

        Returns:
            List of RoomActivity objects
        """
        await self._ensure_authenticated()

        if schedule_date is None:
            schedule_date = date.today()

        url = build_url(
            self.base_url,
            "rooms",
            room_id,
            "activities",
            date=schedule_date.isoformat(),
        )

        response = await self._client.get(url)
        response.raise_for_status()

        return daisy_parsers.parse_activities(response.text, room_id, schedule_date)

    async def search_staff(
        self,
        last_name: str = "",
        first_name: str = "",
        email: str = "",
        username: str = "",
        institution_id: str | InstitutionID = InstitutionID.DSV,
        unit_id: str = "",
    ) -> list[Staff]:
        """Search for staff members in Daisy.

        Args:
            last_name: Last name to search for
            first_name: First name to search for
            email: Email to search for
            username: Username to search for
            institution_id: Institution ID (default: InstitutionID.DSV)
            unit_id: Unit ID filter

        Returns:
            List of Staff objects with basic info
        """
        await self._ensure_authenticated()

        logger.info(f"Searching for staff at institution {institution_id}")

        # Convert enum to value if needed
        institution_value = (
            institution_id.value if hasattr(institution_id, "value") else institution_id
        )

        form_data = {
            "efternamn": last_name,
            "fornamn": first_name,
            "epost": email,
            "anvandarnamn": username,
            "svenskTitel": "",
            "engelskTitel": "",
            "personalkategori": "",
            "institutionID": institution_value,
            "anstalldTyp": "ALL",
            "enhetID": unit_id,
            "action:sokanstalld": "Sök",
        }

        response = await self._client.post(
            f"{self.base_url}/sok/visaanstalld.jspa", data=form_data, timeout=30
        )
        response.raise_for_status()

        return daisy_parsers.parse_staff_search(response.text, self.base_url)

    async def get_staff_details(self, person_id: str) -> Staff:
        """Get detailed information for a specific staff member.

        Args:
            person_id: Person ID

        Returns:
            Staff object with complete details
        """
        await self._ensure_authenticated()

        logger.debug(f"Fetching details for staff {person_id}")

        url = f"{self.base_url}/anstalld/anstalldinfo.jspa?personID={person_id}"
        response = await self._client.get(url, timeout=10)
        response.raise_for_status()

        return daisy_parsers.parse_staff_details(person_id, response.text, self.base_url)

    async def get_all_staff(
        self,
        institution_id: str | InstitutionID = InstitutionID.DSV,
        max_retries: int = 3,
    ) -> list[Staff]:
        """Get all staff members with complete details.

        Fetches staff details concurrently in batches, retrying failures.

        Args:
            institution_id: Institution ID (default: InstitutionID.DSV)
            max_retries: Maximum retry attempts for failed fetches (default: 3)

        Returns:
            List of Staff objects with complete details
        """

        # First, get list of all staff
        logger.info(f"Fetching all staff for institution {institution_id}")
        staff_list = await self.search_staff(institution_id=institution_id)
        logger.info(f"Fetching details for {len(staff_list)} staff members...")

        detailed_staff: list[Staff] = []
        failed: list[Staff] = []

        async def fetch_one(staff: Staff) -> tuple[Staff, Staff | None]:
            """Fetch details for one staff member."""
            try:
                result = await self.get_staff_details(staff.person_id)
                return staff, result
            except (NetworkError, ParseError, httpx.HTTPError) as e:
                logger.warning(f"Error fetching details for {staff.name}: {e}")
                return staff, None

        # First pass - fetch all in batches
        for i in range(0, len(staff_list), self.max_concurrent):
            batch = staff_list[i : i + self.max_concurrent]

            tasks = [fetch_one(staff) for staff in batch]
            results = await asyncio.gather(*tasks)

            for staff, result in results:
                if result is not None:
                    detailed_staff.append(result)
                else:
                    failed.append(staff)

            done = min(i + self.max_concurrent, len(staff_list))
            logger.info(f"Progress: {done}/{len(staff_list)}")

        # Retry failed ones
        for retry in range(max_retries):
            if not failed:
                break

            logger.info(f"Retry {retry + 1}/{max_retries}: {len(failed)} staff members")
            still_failed: list[Staff] = []

            tasks = [fetch_one(staff) for staff in failed]
            results = await asyncio.gather(*tasks)

            for staff, result in results:
                if result is not None:
                    detailed_staff.append(result)
                else:
                    still_failed.append(staff)

            failed = still_failed

        if failed:
            logger.error(f"Failed to fetch {len(failed)} staff after {max_retries} retries")
            for staff in failed:
                logger.error(f"  - {staff.name} (ID: {staff.person_id})")

        logger.info(f"Completed: {len(detailed_staff)} staff members with details")
        return detailed_staff

    async def get_courses(
        self,
        semester: Semester | None = None,
        *,
        semester_from: Semester | None = None,
        semester_to: Semester | None = None,
        beteckning: str = "",
        name: str = "",
        institution_id: str | InstitutionID = InstitutionID.DSV,
        max_pages: int | None = None,
    ) -> list[DaisyCourse]:
        """List course offerings ("moment") in Daisy.

        See :meth:`DaisyClient.get_courses` for argument details. Auto-paginates.
        """
        await self._ensure_authenticated()
        if semester is not None and (semester_from or semester_to):
            raise ValueError("Pass either `semester` or `semester_from`/`semester_to`, not both")

        url = f"{self.base_url}/sok/sokmoment.jspa"
        all_courses: list[DaisyCourse] = []
        page = 0
        while True:
            form = _build_course_search_form(
                semester=semester,
                semester_from=semester_from,
                semester_to=semester_to,
                beteckning=beteckning,
                name=name,
                institution_id=institution_id,
                query_page=page,
            )
            response = await self._client.post(url, data=form, timeout=30)
            response.raise_for_status()
            courses, range_from, range_to, total = daisy_parsers.parse_course_search(
                response.text, self.base_url
            )
            all_courses.extend(courses)
            if not courses or range_to is None or total is None or range_to >= total:
                break
            page += 1
            if max_pages is not None and page >= max_pages:
                break
        return all_courses

    async def _get_course_page(self, servlet: str, momenttillf_id: str | int, language: str) -> str:
        """Fetch a public per-course servlet page (momentinfo, schedule) as HTML."""
        _validate_language(language)
        await self._ensure_authenticated()
        response = await self._client.get(
            f"{self.base_url}/servlet/{servlet}",
            params={"id": str(momenttillf_id), "daisy__lang": language},
            timeout=15,
        )
        response.raise_for_status()
        return response.text

    async def get_course(self, momenttillf_id: str | int, *, language: str = "sv") -> DaisyCourse:
        """Fetch the public detail page for a course offering.

        See :meth:`DaisyClient.get_course` for details.
        """
        html = await self._get_course_page("momentinfo.Momentinfo", momenttillf_id, language)
        return daisy_parsers.parse_course_detail(html, str(momenttillf_id), self.base_url)

    async def get_course_schedule_ical(
        self, momenttillf_id: str | int, *, language: str = "sv"
    ) -> str:
        """Fetch a course offering's authenticated iCalendar schedule.

        See :meth:`DaisyClient.get_course_schedule_ical` for synchronization
        semantics.
        """
        await self._ensure_authenticated()
        _validate_language(language)
        response = await self._client.get(
            f"{self.base_url}/servlet/schema.CourseSegmentInstanceCalendarICS",
            params={"id": str(momenttillf_id), "daisy__lang": language},
            timeout=15,
        )
        response.raise_for_status()
        calendar = response.text.lstrip("\ufeff\r\n ")
        if not calendar.startswith("BEGIN:VCALENDAR") or "END:VCALENDAR" not in calendar:
            raise ParseError("Daisy did not return a valid iCalendar course schedule")
        return calendar

    async def get_course_exams(
        self, momenttillf_id: str | int, *, language: str = "sv"
    ) -> list[CourseExam]:
        """Fetch the examination occasions for a course offering.

        See :meth:`DaisyClient.get_course_exams` for details.
        """
        html = await self._get_course_page("schema.moment.Momentschema", momenttillf_id, language)
        return daisy_parsers.parse_course_exams(html)

    async def get_course_participants(
        self, momenttillf_id: str | int, *, language: str = "sv"
    ) -> list[CourseStaff]:
        """Fetch the role-grouped staff list for a course offering.

        See :meth:`DaisyClient.get_course_participants` for details.
        """
        html = await self._get_course_page("momentinfo.Momentinfo", momenttillf_id, language)
        return daisy_parsers.parse_course_participants(html, self.base_url)

    async def download_profile_picture(self, url: str) -> bytes:
        """Download a profile picture from the given URL.

        Transient failures are retried by the client's transport.

        Args:
            url: The URL of the profile picture

        Returns:
            Image bytes

        Raises:
            NetworkError: If the download fails
            ValueError: If the response is not an image
        """
        await self._ensure_authenticated()

        try:
            response = await self._client.get(url, timeout=10)
            response.raise_for_status()
        except httpx.HTTPError as e:
            raise NetworkError(f"Failed to download profile picture: {e}") from e

        content_type = response.headers.get("Content-Type", "")
        if "image" not in content_type:
            raise ValueError(f"URL did not return an image (Content-Type: {content_type})")

        return response.content

    async def get_exam_sittings(self, momenttillf_id: str | int) -> list[ExamSitting]:
        """Examination sittings of a course offering, with their iExam course.

        Reads the staff *Examination* tab (requires a staff login with access
        to the course).
        """
        await self._ensure_authenticated()
        r = await self._client.get(
            f"{self.base_url}/anstalld/moment/momentNav.jspa",
            params={"momenttillfID": str(momenttillf_id), "akt": "exa"},
            timeout=30,
            follow_redirects=True,
        )
        r.raise_for_status()
        return daisy_parsers.parse_exam_sittings(r.text, int(momenttillf_id))

    async def download_scanned_exams(self, examtillf_id: int, momenttillf_id: int) -> DaisyFile:
        """The sitting's scanned (ungraded) exams as one PDF, cover pages included.

        Daisy builds this PDF on every request, so it always reflects the
        current scan.
        """
        await self._ensure_authenticated()
        r = await self._client.get(
            f"{self.base_url}{_EXAM_PATH}/skannadeTentor.jspa",
            params={"examtillfID": examtillf_id, "momenttillfID": momenttillf_id},
            timeout=300,
            follow_redirects=True,
        )
        return _pdf_file(r, examtillf_id)

    async def import_grades(
        self,
        examtillf_id: int,
        momenttillf_id: int,
        xlsx: bytes,
        *,
        filename: str = "grades.xlsx",
        id_column: GradeIdColumn = "PERSONID",
        mode: GradeImportMode = "LAGG_TILL",
        confirm: bool = False,
    ) -> DaisySubmission:
        """WRITE: import grades from an Excel sheet into a sitting.

        The sheet's first column holds ``id_column``. Refuses unless
        ``confirm=True``. Students missing from the sheet are unaffected and
        already reported grades never change. Raises ``DaisySubmissionError``
        unless Daisy's reply confirms the import.
        """
        _require_confirm(confirm, "import grades")
        data = _grade_import_form(examtillf_id, momenttillf_id, id_column, mode)
        await self._ensure_authenticated()
        form = await self._client.get(
            _form_url(self.base_url, "importeraBetygForm", examtillf_id, momenttillf_id),
            timeout=30,
            follow_redirects=True,
        )
        r = await self._client.post(
            f"{self.base_url}{_EXAM_PATH}/importeraBetyg.jspa",
            headers=_referer_headers(self.base_url, form),
            data=data,
            files={"file": (filename, xlsx, XLSX_MIME)},
            timeout=120,
            follow_redirects=True,
        )
        return _submission(r)

    async def upload_graded_exams(
        self,
        examtillf_id: int,
        momenttillf_id: int,
        pdf: bytes,
        *,
        filename: str = "graded.pdf",
        confirm: bool = False,
    ) -> DaisySubmission:
        """WRITE: upload the graded exams PDF for a sitting.

        Refuses unless ``confirm=True``. Raises ``DaisySubmissionError`` unless
        Daisy's reply confirms the upload.
        """
        _require_confirm(confirm, "upload graded exams")
        await self._ensure_authenticated()
        form = await self._client.get(
            _form_url(self.base_url, "laddaUppBetygsattaTentorForm", examtillf_id, momenttillf_id),
            timeout=30,
            follow_redirects=True,
        )
        r = await self._client.post(
            f"{self.base_url}{_EXAM_PATH}/laddaUppBetygsattaTentor.jspa",
            headers=_referer_headers(self.base_url, form),
            data={"examtillfID": str(examtillf_id), "momenttillfID": str(momenttillf_id)},
            files={"file": (filename, pdf, "application/pdf")},
            timeout=600,
            follow_redirects=True,
        )
        return _submission(r)
