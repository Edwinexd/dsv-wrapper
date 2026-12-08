"""Pydantic models for iExam (DSV's Moodle examination platform)."""

from typing import Literal

from pydantic import BaseModel, Field

QuizReportMode = Literal["overview", "responses"]
"""Moodle quiz report: ``overview`` (grades per question) or ``responses``."""

QuizReportFormat = Literal["excel", "csv", "json", "ods"]


class IExamQuiz(BaseModel):
    """A quiz activity in an iExam course."""

    cmid: int = Field(description="Course-module id (the ``id`` in mod/quiz/view.php)")
    name: str

    model_config = {"frozen": True}


class QuizReport(BaseModel):
    """A downloaded quiz report file, with the file name iExam gives it."""

    filename: str
    content: bytes
