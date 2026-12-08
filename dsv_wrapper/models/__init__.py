"""Pydantic models for DSV systems.

This module exports all models from the system-specific submodules.
You can import from specific modules:
    from dsv_wrapper.models.daisy import RoomCategory, Room
    from dsv_wrapper.models.handledning import QueueStatus, QueueEntry
    from dsv_wrapper.models.actlab import Slide, Show
    from dsv_wrapper.models.clickmap import Placement
    from dsv_wrapper.models.common import Student, Teacher

Or from the main models module (backward compatible):
    from dsv_wrapper.models import RoomCategory, Room, Student, Teacher, Slide, Placement
"""

# Common models
# ACT Lab models
from .actlab import Show, Slide, SlideUploadResult

# Clickmap models
from .clickmap import Placement
from .common import Course, Student, Teacher

# Daisy models
from .daisy import (
    ActivityType,
    BookableRoom,
    BookingSlot,
    Break,
    CourseExam,
    CourseResponsibility,
    CourseStaff,
    DaisyCourse,
    DaisyFile,
    DaisySubmission,
    ExamSitting,
    GradeIdColumn,
    GradeImportMode,
    InstitutionID,
    Room,
    RoomActivity,
    RoomCategory,
    RoomRestriction,
    RoomTime,
    Schedule,
    Semester,
    Staff,
    SyllabusCourse,
    TermSeason,
)

# Handledning models
from .handledning import HandledningSession, QueueEntry, QueueStatus

# iExam models
from .iexam import IExamQuiz, QuizReport, QuizReportFormat, QuizReportMode

# Mail models
from .mail import (
    BodyType,
    EmailAddress,
    EmailMessage,
    Importance,
    MailFolder,
    SendEmailResult,
)
from .play import (
    PlayCourse,
    Presentation,
    Presenter,
    TrackDownload,
    TrackInfo,
    TranscriptCue,
    VideoSource,
)

# Play models
from .syllabus import (
    LiteratureList,
    SyllabusArchiveEntry,
    SyllabusLink,
    SyllabusVersion,
)

__all__ = [
    # Common models
    "Student",
    "Teacher",
    "Course",
    # Daisy models
    "InstitutionID",
    "RoomCategory",
    "RoomTime",
    "Room",
    "RoomRestriction",
    "BookingSlot",
    "RoomActivity",
    "BookableRoom",
    "Schedule",
    "Break",
    "ActivityType",
    "Staff",
    "Semester",
    "TermSeason",
    "DaisyCourse",
    "CourseStaff",
    "CourseExam",
    "ExamSitting",
    "DaisyFile",
    "DaisySubmission",
    "GradeIdColumn",
    "GradeImportMode",
    "SyllabusCourse",
    # Syllabus archive models
    "SyllabusArchiveEntry",
    "SyllabusVersion",
    "SyllabusLink",
    "LiteratureList",
    "CourseResponsibility",
    # iExam models
    "IExamQuiz",
    "QuizReport",
    "QuizReportFormat",
    "QuizReportMode",
    # Handledning models
    "QueueStatus",
    "QueueEntry",
    "HandledningSession",
    # ACT Lab models
    "Slide",
    "Show",
    "SlideUploadResult",
    # Clickmap models
    "Placement",
    # Play models
    "PlayCourse",
    "Presenter",
    "VideoSource",
    "Presentation",
    "TrackDownload",
    "TrackInfo",
    "TranscriptCue",
    # Mail models
    "BodyType",
    "EmailAddress",
    "EmailMessage",
    "Importance",
    "MailFolder",
    "SendEmailResult",
]
