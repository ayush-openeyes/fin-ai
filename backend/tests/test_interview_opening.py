"""The scripted, polite opening of an AI interview (services/interview_opening.py)."""
import asyncio

from app.services import interview_opening as op
from app.services import interview_service, llm_stream


def turns(*lines):
    return [{"role": "interviewer" if i % 2 == 0 else "candidate", "text": t} for i, t in enumerate(lines)]


def test_greeting_uses_the_first_name():
    assert op.greeting("Riya Popat") == "Hello Riya! How are you doing today?"
    assert op.greeting(None) == "Hello! How are you doing today?"
    assert op.greeting("  ") == "Hello! How are you doing today?"


def test_scripted_sequence_then_llm():
    g = op.greeting("Riya")
    assert op.next_line(turns(g, "I'm good, thanks")) == op.READY
    assert op.next_line(turns(g, "good", op.READY, "Yes, ready")) == op.INTRO
    assert op.next_line(turns(g, "good", op.READY, "yes", op.INTRO, "I am Riya...")) is None


def test_not_ready_gets_one_take_your_time():
    g = op.greeting("Riya")
    assert op.next_line(turns(g, "fine", op.READY, "Not yet, give me a minute")) == op.NOT_READY
    assert op.next_line(turns(g, "fine", op.READY, "no", op.NOT_READY, "still no")) == op.INTRO
    # "now I'm ready" and "No, I'm ready" are ready.
    assert op.next_line(turns(g, "fine", op.READY, "now I'm ready")) == op.INTRO
    assert op.next_line(turns(g, "fine", op.READY, "No, I'm ready")) == op.INTRO


def test_older_interviews_keep_their_behaviour():
    hist = turns("Tell me about your Django project.", "I built ...")
    assert op.next_line(hist) is None
    assert op.counted_answers(hist) == 1


def test_small_talk_is_not_counted():
    g = op.greeting("Riya")
    hist = turns(g, "good", op.READY, "yes", op.INTRO, "I am Riya", "Q1?", "A1")
    assert op.counted_answers(hist) == 2  # the introduction and A1


def test_turn_generators_speak_the_script_without_the_llm(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("LLM must not be called during the opening")

    monkeypatch.setattr(interview_service, "generate_json", boom)
    monkeypatch.setattr(llm_stream, "stream_text", boom)
    hist = turns(op.greeting("Riya"), "good")
    assert interview_service.generate_next_turn(hist, max_turns=1) == {"question": op.READY, "is_final": False}
    result = {}

    async def run():
        return [d async for d in interview_service.stream_next_turn(hist, max_turns=1, result=result)]

    assert "".join(asyncio.run(run())) == op.READY and result["is_final"] is False


def test_turn_limit_counts_only_real_answers(monkeypatch):
    monkeypatch.setattr(interview_service, "generate_json", lambda p, s: {"question": "Next?", "is_final": False})
    g = op.greeting("Riya")
    hist = turns(g, "good", op.READY, "yes", op.INTRO, "intro", "Q1?", "A1", "Q2?", "A2")
    # 5 candidate answers in total, but only 3 count: under a limit of 4.
    assert interview_service.generate_next_turn(hist, max_turns=4)["is_final"] is False
    hist += turns("Q3?", "A3")[:0] + [{"role": "interviewer", "text": "Q3?"}, {"role": "candidate", "text": "A3"}]
    assert interview_service.generate_next_turn(hist, max_turns=4)["is_final"] is True


# ── Proctoring: natural glances cannot drain the score ──────────────────

def test_soft_flags_are_capped_hard_flags_are_not():
    from types import SimpleNamespace as F

    from app.api.screening import flag_deduction

    glances = [F(type="looking_away")] * 40 + [F(type="reading_detected")] * 40
    assert flag_deduction(glances) == 10  # all eye movement together, however long
    assert flag_deduction([F(type="tab_switch")] * 4) == 20
    # Face detection misses / reflections: capped, and all detection-based
    # signals together never take more than 30 (0007436).
    assert flag_deduction([F(type="no_face")] * 30) == 30
    assert flag_deduction([F(type="multi_face")] * 50) == 30
    noisy = [F(type=t) for t in ("no_face", "multi_face", "looking_away", "reading_detected", "background_noise", "cross_talk")] * 20
    assert flag_deduction(noisy) == 30
    # Deliberate actions are added on top, uncapped.
    assert flag_deduction(noisy + [F(type="tab_switch")] * 3 + [F(type="paste_attempt")]) == 30 + 15 + 8

    # A second monitor plugged in for the whole interview counts once; blocked
    # shortcuts and pastes have a ceiling (they used to drain the score to 0).
    assert flag_deduction([F(type="multi_screen")] * 180) == 10
    assert flag_deduction([F(type="devtools_opened")] * 20) == 15
    assert flag_deduction([F(type="paste_attempt")] * 20) == 16
    # An honest 30-minute interview with every false alarm at once still ends
    # at 60 or more: 30 (camera/mic) + 10 (second monitor), tab switches aside.
    assert flag_deduction(noisy * 5 + [F(type="multi_screen")] * 180) == 40


# ── HR's own questions ───────────────────────────────────────────────────

HR_QS = ["Why do you want to join us?", "What is your notice period?"]


def test_hr_questions_follow_the_introduction_in_order():
    g = op.greeting("Riya")
    assert op.custom_next(turns(g, "good"), HR_QS) is None  # still in the welcome
    after_intro = turns(g, "good", op.READY, "yes", op.INTRO, "I am Riya")
    assert op.custom_next(after_intro, HR_QS) == HR_QS[0]
    hist = after_intro + [{"role": "interviewer", "text": HR_QS[0]}, {"role": "candidate", "text": "Growth"}]
    assert op.custom_next(hist, HR_QS) == HR_QS[1]
    hist += [{"role": "interviewer", "text": HR_QS[1]}, {"role": "candidate", "text": "30 days"}]
    assert op.custom_next(hist, HR_QS) is None
    assert op.custom_next(after_intro, []) is None


def test_generator_asks_hr_questions_word_for_word_then_the_llm(monkeypatch):
    monkeypatch.setattr(interview_service, "generate_json", lambda p, s: {"question": "LLM question?", "is_final": False})
    after_intro = turns(op.greeting("Riya"), "good", op.READY, "yes", op.INTRO, "I am Riya")
    r = interview_service.generate_next_turn(after_intro, max_turns=6, custom_questions=HR_QS)
    assert r == {"question": HR_QS[0], "is_final": False}
    done = after_intro + [
        {"role": "interviewer", "text": HR_QS[0]}, {"role": "candidate", "text": "a"},
        {"role": "interviewer", "text": HR_QS[1]}, {"role": "candidate", "text": "b"},
    ]
    assert interview_service.generate_next_turn(done, max_turns=6, custom_questions=HR_QS)["question"] == "LLM question?"


def test_time_up_closes_even_with_hr_questions_left(monkeypatch):
    monkeypatch.setattr(interview_service, "generate_json", lambda p, s: {"question": "Thanks!", "is_final": True})
    after_intro = turns(op.greeting("Riya"), "good", op.READY, "yes", op.INTRO, "I am Riya")
    r = interview_service.generate_next_turn(
        after_intro, custom_questions=HR_QS, time_budget={"duration_minutes": 30, "remaining_seconds": 30}
    )
    assert r["is_final"] is True


def test_streamed_turn_speaks_the_hr_question(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("LLM must not be called for an HR question")

    monkeypatch.setattr(llm_stream, "stream_text", boom)
    after_intro = turns(op.greeting("Riya"), "good", op.READY, "yes", op.INTRO, "I am Riya")
    result = {}

    async def run():
        return [d async for d in interview_service.stream_next_turn(after_intro, result=result, custom_questions=HR_QS)]

    assert "".join(asyncio.run(run())) == HR_QS[0] and result["is_final"] is False
