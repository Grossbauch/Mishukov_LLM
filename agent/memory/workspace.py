"""One active assignment per teacher. Only preferences survive /new."""

import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, Field

from grading.grader import Rubric


class Paper(BaseModel):
    label: str
    text: str = Field(min_length=1, max_length=12000)
    result: dict | None = None
    table_index: int | None = None
    row_index: int | None = None


class ColumnPlan(BaseModel):
    answers: list[int] = Field(max_length=100)
    score: int | None = None
    comment: int | None = None
    score_title: str | None = Field(default=None, max_length=100)
    comment_title: str | None = Field(default=None, max_length=100)
    question: str = Field(default="", max_length=400)


class WorkTable(BaseModel):
    rows: list[list[str | int | float | bool | None]]
    plan: ColumnPlan


class Workspace(BaseModel):
    uid: str = Field(default_factory=lambda: uuid4().hex)
    menu: str = Field(default_factory=lambda: uuid4().hex[:16])
    preferences: str = ""
    assignment: str = ""
    materials: list[str] = Field(default_factory=list)
    instructions: str = ""
    search_query: str = ""
    found: list[dict[str, str]] = Field(default_factory=list)
    sources: list[dict[str, str]] = Field(default_factory=list)
    method_note: str = ""
    papers: list[Paper] = Field(default_factory=list)
    tables: list[WorkTable] = Field(default_factory=list)
    pending_table: WorkTable | None = None
    rubric: Rubric | None = None
    explanation: str = ""
    course_notes: str = ""
    version: int = 0
    approved: bool = False
    pending: str = ""

    def invalidate(self):
        self.approved = False
        self.rubric = None
        self.explanation = self.course_notes = ""
        for paper in self.papers:
            paper.result = None

    def teacher(self):
        return {"global": self.preferences, "current_task": self.instructions}


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS workspaces (teacher INTEGER PRIMARY KEY, data TEXT NOT NULL)")

    def load(self, teacher: int) -> Workspace:
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT data FROM workspaces WHERE teacher=?", (teacher,)).fetchone()
        return Workspace.model_validate_json(row[0]) if row else Workspace()

    def save(self, teacher: int, space: Workspace):
        space.menu = uuid4().hex[:16]
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR REPLACE INTO workspaces VALUES (?, ?)", (teacher, space.model_dump_json()))
