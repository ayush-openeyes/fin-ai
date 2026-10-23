"""Questions for HR to answer about a job description, for Ingenium's job
request form. HR's answers are saved in Ingenium as the job's hiring criteria.

Uses Fin AI's normal LLM path (llm_service.generate_json: Groq keys, then
Gemini). If the model is unavailable the caller still gets a sensible standard
set, marked ``source="fallback"``, so the form never comes back empty.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

MAX_QUESTIONS = 8

SYSTEM_INSTRUCTION = (
    "You help an HR team turn a job description into clear hiring criteria. "
    "Read the job details and write between 6 and 8 short, specific questions that HR "
    "must answer so recruiters and interviewers know exactly what to look for. Focus on "
    "what the description leaves unclear or open: must-have versus nice-to-have skills, "
    "deal-breakers, the depth of experience expected in the key skills, budget or salary "
    "range, notice period the team can accept, work mode and location flexibility, who the "
    "person reports to and team size, and what success looks like in the first 90 days. "
    "Do not ask about anything the description already states clearly. Each question must "
    "be one sentence, plain English, answerable by HR in a line or two. "
    'Return only JSON: {"questions": ["...", "..."]}'
)


def _brief(jd: Dict[str, Any]) -> str:
    parts = []
    for label, key in (
        ("Job title", "job_title"), ("Department", "department"), ("Location", "location"),
        ("Total experience (years)", "total_experience_years"),
        ("Relevant experience (years)", "relevant_experience_years"),
        ("Required skills", "required_skills"), ("Education", "education"),
        ("Job description", "job_description"), ("Responsibilities", "responsibilities"),
        ("Preferred qualifications", "preferred_qualifications"),
    ):
        value = jd.get(key)
        if value not in (None, "", []):
            parts.append(f"{label}: {str(value).strip()[:6000]}")
    return "\n".join(parts)


def fallback_questions(jd: Dict[str, Any]) -> List[str]:
    title = str(jd.get("job_title") or "this role").strip() or "this role"
    questions = [
        f"Which skills are must-haves for {title}, and which are only nice to have?",
        "What would make you reject an otherwise strong candidate (deal-breakers)?",
        "What is the budget or salary range for this position?",
        "What is the longest notice period the team can accept?",
        "Is the role fully on-site, hybrid, or remote, and is relocation acceptable?",
        "Who will this person report to, and how big is the team?",
        "What should this person have achieved in their first 90 days?",
    ]
    if not str(jd.get("required_skills") or "").strip():
        questions.insert(1, f"Which technical skills must a candidate for {title} have?")
    return questions[:MAX_QUESTIONS]


def generate(jd: Dict[str, Any]) -> Dict[str, Any]:
    brief = _brief(jd if isinstance(jd, dict) else {})
    if not brief:
        return {"source": "fallback", "questions": fallback_questions({})}
    try:
        from ...services.llm_service import generate_json

        result = generate_json(brief, SYSTEM_INSTRUCTION)
        raw = result.get("questions") if isinstance(result, dict) else result
        questions = [str(q).strip() for q in (raw or []) if isinstance(q, str) and str(q).strip()]
        seen, unique = set(), []
        for q in questions:
            key = q.lower()
            if key not in seen:
                seen.add(key)
                unique.append(q[:500])
        if len(unique) >= 3:
            return {"source": "ai", "questions": unique[:MAX_QUESTIONS]}
        raise ValueError("model returned too few questions")
    except Exception as exc:  # noqa: BLE001 - never fail the form over the model
        logger.warning("[ingenium] jd_questions fell back: %s", exc)
        return {"source": "fallback", "questions": fallback_questions(jd)}
