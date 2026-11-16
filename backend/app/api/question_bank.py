"""HR's interview question bank (Recruitment -> Question bank).

HR admins add, edit, disable and delete questions; recruiters and hiring
managers read the bank and pick from it when scheduling an AI interview;
interviewers have no access (services/recruitment_service.py
ROLE_PERMISSIONS). A scheduled interview stores the chosen questions' text,
so later edits here never change an interview already booked.
"""
import uuid
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from .. import models
from ..database import get_db
from ..services import recruitment_service as rs
from .deps import get_current_user

router = APIRouter(prefix="/recruitment/question-bank", tags=["recruitment"])


class QuestionIn(BaseModel):
    text: str = Field(..., min_length=3, max_length=500)
    interview_type: str = Field("general")
    role_id: Optional[str] = None  # None = every job
    active: bool = True

    @field_validator("text")
    @classmethod
    def _tidy(cls, value: str) -> str:
        value = " ".join(value.split())
        if len(value) < 3:
            raise ValueError("Write the question out in full.")
        return value

    @field_validator("interview_type")
    @classmethod
    def _type(cls, value: str) -> str:
        if value not in models.QUESTION_TYPES:
            raise ValueError(f"interview_type must be one of {', '.join(models.QUESTION_TYPES)}")
        return value


class QuestionPatch(BaseModel):
    text: Optional[str] = Field(None, min_length=3, max_length=500)
    interview_type: Optional[str] = None
    role_id: Optional[str] = None
    clear_role: bool = False  # set to make the question apply to every job
    active: Optional[bool] = None

    _tidy = field_validator("text")(lambda cls, v: " ".join(v.split()) if v else v)

    @field_validator("interview_type")
    @classmethod
    def _type(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and value not in models.QUESTION_TYPES:
            raise ValueError(f"interview_type must be one of {', '.join(models.QUESTION_TYPES)}")
        return value


def _serialize(q: models.InterviewQuestion, role_titles: dict) -> dict:
    return {
        "id": q.id,
        "text": q.text,
        "interview_type": q.interview_type,
        "role_id": q.role_id,
        "role_title": role_titles.get(q.role_id) if q.role_id else None,
        "active": bool(q.active),
        "created_by": q.created_by,
        "created_at": q.created_at.isoformat() if q.created_at else None,
        "updated_at": q.updated_at.isoformat() if q.updated_at else None,
    }


def _role_titles(db: Session, ids) -> dict:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return {r.id: r.title for r in db.query(models.Role).filter(models.Role.id.in_(ids))}


def _check_role(db: Session, role_id: Optional[str]) -> None:
    if role_id and db.get(models.Role, role_id) is None:
        raise HTTPException(status_code=400, detail="That job no longer exists.")


@router.get("")
def list_questions(
    role_id: Optional[str] = Query(None, description="Questions for this job, plus those for every job"),
    interview_type: Optional[str] = Query(None),
    include_inactive: bool = Query(False),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    rs.require_permission(user, rs.ACTION_VIEW_QUESTIONS)
    q = db.query(models.InterviewQuestion)
    if role_id:
        q = q.filter((models.InterviewQuestion.role_id == role_id) | (models.InterviewQuestion.role_id.is_(None)))
    if interview_type:
        q = q.filter(models.InterviewQuestion.interview_type == interview_type)
    if not include_inactive:
        q = q.filter(models.InterviewQuestion.active.is_(True))
    rows = q.order_by(models.InterviewQuestion.created_at.asc()).all()
    titles = _role_titles(db, (r.role_id for r in rows))
    return {
        "questions": [_serialize(r, titles) for r in rows],
        "types": list(models.QUESTION_TYPES),
        "can_manage": rs.has_permission(user, rs.ACTION_MANAGE_QUESTIONS),
    }


@router.post("", status_code=201)
def create_question(body: QuestionIn, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    rs.require_permission(user, rs.ACTION_MANAGE_QUESTIONS)
    _check_role(db, body.role_id)
    row = models.InterviewQuestion(
        id=str(uuid.uuid4()), text=body.text, interview_type=body.interview_type,
        role_id=body.role_id, active=body.active, created_by=user.email,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _serialize(row, _role_titles(db, [row.role_id]))


@router.patch("/{question_id}")
def update_question(
    question_id: str, body: QuestionPatch, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)
):
    rs.require_permission(user, rs.ACTION_MANAGE_QUESTIONS)
    row = db.get(models.InterviewQuestion, question_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Question not found.")
    if body.text is not None:
        row.text = body.text
    if body.interview_type is not None:
        row.interview_type = body.interview_type
    if body.clear_role:
        row.role_id = None
    elif body.role_id is not None:
        _check_role(db, body.role_id)
        row.role_id = body.role_id
    if body.active is not None:
        row.active = body.active
    db.commit()
    db.refresh(row)
    return _serialize(row, _role_titles(db, [row.role_id]))


@router.delete("/{question_id}")
def delete_question(question_id: str, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    rs.require_permission(user, rs.ACTION_MANAGE_QUESTIONS)
    row = db.get(models.InterviewQuestion, question_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Question not found.")
    db.delete(row)
    db.commit()
    return {"deleted": True}
