"""
triage.py — rule-based "what needs attention" summary
=====================================================
PURPOSE
    Classifies one child's data into an "always" bucket (act on it) and a
    "brief" bucket (worth a mention). Backs the Actionable summary sensor.

SCOPE
    Deterministic rules only: lesson-note types, message subject keywords
    and date proximity for exams and homework. It does not read message
    text for buried logistics ("school starts at 9:30 tomorrow") — that
    needs language understanding. Hand the sensor's `messages` to a
    conversation agent in an automation if you want that.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from .const import TRIAGE_ALWAYS, TRIAGE_BRIEF

ALWAYS_NOTE_KEYWORDS = (
    "selvittämätön poissaolo",  # unexplained absence
    "häiritsi",  # disrupted class
    "puuttui opiskeluvälineitä",  # missing study materials
)
BRIEF_NOTE_KEYWORDS = (
    "terveydellinen syy",  # medical
    "muu selvitetty poissaolo",  # other explained absence
)
WEEKLY_LETTER_KEYWORDS = ("viikkoviesti", "weekly letter")
MONTHLY_NEWSLETTER_KEYWORDS = ("kuukausitiedote", "monthly newsletter")
LOW_SIGNAL_SENDER_KEYWORDS = ("vanhempainyhdistys", "parent union", "kaupunki", "municipality")

DEADLINE_WINDOW_DAYS = 3


def _within_days(date_str: str | None, days: int, today: date) -> bool:
    try:
        day = datetime.strptime(date_str or "", "%Y-%m-%d").date()
    except ValueError:
        return False
    return today <= day <= today + timedelta(days=days)


def build_triage_summary(child_data: dict[str, Any], today: date | None = None) -> dict[str, Any]:
    """Return {"items": [...], "counts": {"always": n, "brief": n}}.

    ``child_data`` is one child's entry of coordinator.data.
    """
    today = today or date.today()
    items: list[dict[str, str]] = []

    for exam in child_data.get("exams", []):
        if _within_days(exam.get("date_iso"), DEADLINE_WINDOW_DAYS, today):
            items.append({
                "bucket": TRIAGE_ALWAYS,
                "category": "exam",
                "text": f"{exam['date_iso']} {exam.get('subject', '')}: {exam.get('topic', '')}",
            })

    for hw in child_data.get("homework", [])[:10]:
        if _within_days(hw.get("date"), DEADLINE_WINDOW_DAYS, today):
            items.append({
                "bucket": TRIAGE_BRIEF,
                "category": "homework",
                "text": f"{hw['date']} {hw.get('subject', '')}: {hw.get('text', '')}",
            })

    for note in child_data.get("attendance", []):
        label = (note.get("type_label") or "").lower()
        text = f"{note.get('subject', '')}: {note.get('type_label', '')}".strip(": ")
        if any(k in label for k in ALWAYS_NOTE_KEYWORDS):
            items.append({"bucket": TRIAGE_ALWAYS, "category": "lesson_note", "text": text})
        elif any(k in label for k in BRIEF_NOTE_KEYWORDS):
            items.append({"bucket": TRIAGE_BRIEF, "category": "lesson_note", "text": text})

    for msg in child_data.get("messages", [])[:10]:
        subject = msg.get("subject", "")
        lower = subject.lower()
        sender = (msg.get("sender") or "").lower()
        if any(k in lower for k in WEEKLY_LETTER_KEYWORDS):
            items.append({"bucket": TRIAGE_ALWAYS, "category": "message", "text": f"Viikkoviesti: {subject}"})
        elif any(k in lower for k in MONTHLY_NEWSLETTER_KEYWORDS):
            items.append({"bucket": TRIAGE_BRIEF, "category": "message", "text": f"Kuukausitiedote: {subject}"})
        elif not any(k in sender for k in LOW_SIGNAL_SENDER_KEYWORDS):
            items.append({"bucket": TRIAGE_BRIEF, "category": "message", "text": subject})

    items.sort(key=lambda i: 0 if i["bucket"] == TRIAGE_ALWAYS else 1)
    return {
        "items": items,
        "counts": {
            TRIAGE_ALWAYS: sum(1 for i in items if i["bucket"] == TRIAGE_ALWAYS),
            TRIAGE_BRIEF: sum(1 for i in items if i["bucket"] == TRIAGE_BRIEF),
        },
    }
