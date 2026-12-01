"""
sensor.py — Wilma sensor entities
=================================
PURPOSE
    Creates these sensors per child, all fed by one coordinator so a single
    poll updates them together:

        Exams        sensor.wilma_<child>             count of upcoming exams
        Messages     sensor.wilma_<child>_messages    unread count
        Homework     sensor.wilma_<child>_homework    latest homework
        Grades       sensor.wilma_<child>_grades      latest grade
        Attendance   sensor.wilma_<child>_attendance  latest lesson note
        News         sensor.wilma_<child>_news        latest bulletin
        Schedule     sensor.wilma_<child>_schedule    current/next lesson
        Summary      sensor.wilma_<child>_summary     actionable item count

HOW IT WORKS (HA concepts)
    async_setup_entry(hass, entry, async_add_entities)
        HA calls this after __init__.py forwards setup to the sensor
        platform. We create one of each sensor per child.

    CoordinatorEntity (base class)
        Wires the entity into the coordinator's update cycle.

    State vs attributes
        A sensor state is capped at 255 characters and is meant to be one
        glanceable value, so the state is a short summary and the full
        lists live in `extra_state_attributes` (read with state_attr()).
        Lists are capped so attributes stay under HA's recorder limit
        (16 KB); use a Markdown card to display them.

    wilma_login_error
        Set on every sensor while the latest refresh failed. The data shown
        is then from the last successful refresh.

    unique_id
        Config entry ID + child ID (+ suffix), so it stays unique across
        multiple Wilma accounts. The exam sensor keeps its original ID.
"""

from datetime import date, timedelta

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .triage import build_triage_summary

WEEKDAYS_FI = ["Maanantai", "Tiistai", "Keskiviikko", "Torstai", "Perjantai", "Lauantai", "Sunnuntai"]

MAX_STATE_LEN = 255
ATTR_HOMEWORK_ITEMS = 30
ATTR_ATTENDANCE_ITEMS = 20


def _short(text: str) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= MAX_STATE_LEN else text[: MAX_STATE_LEN - 1] + "…"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id]
    entities = []
    for child in coordinator.children:
        for cls in (
            WilmaExamSensor,
            WilmaMessageSensor,
            WilmaHomeworkSensor,
            WilmaGradeSensor,
            WilmaAttendanceSensor,
            WilmaNewsSensor,
            WilmaScheduleSensor,
            WilmaSummarySensor,
        ):
            entities.append(cls(coordinator, child, entry.entry_id))
    async_add_entities(entities, True)


class WilmaChildSensor(CoordinatorEntity, SensorEntity):
    """Base class: one sensor of one child, attached to the child's device."""

    _suffix = ""  # unique_id and name suffix; "" for the original exam sensor
    _label = ""   # appended to the entity name
    _icon = "mdi:school"

    def __init__(self, coordinator, child: dict, entry_id: str) -> None:
        super().__init__(coordinator)
        self._child_name = child["name"]
        self._child_id = child["id"]
        self._entry_id = entry_id

    @property
    def name(self) -> str:
        return f"Wilma {self._child_name}{(' ' + self._label) if self._label else ''}"

    @property
    def unique_id(self) -> str:
        return f"{self._entry_id}_{self._child_id}{self._suffix}"

    @property
    def icon(self) -> str:
        return self._icon

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self._entry_id}_{self._child_id}")},
            name=f"Wilma {self._child_name}",
            manufacturer="Visma",
            model="Wilma",
        )

    @property
    def _data(self) -> dict:
        return (self.coordinator.data or {}).get(self._child_name, {})

    def _list(self, key: str) -> list:
        return self._data.get(key, [])

    @property
    def extra_state_attributes(self) -> dict:
        attrs = {"child": self._child_name, **self._attributes()}
        if self.coordinator.last_error:
            attrs["wilma_login_error"] = self.coordinator.last_error
        return attrs

    def _attributes(self) -> dict:
        return {}


# ── Exams ─────────────────────────────────────────────────────────────────────

class WilmaExamSensor(WilmaChildSensor):
    @property
    def native_value(self) -> int | str:
        exams = self._list("exams")
        return len(exams) if exams else "Ei kokeita"

    @property
    def native_unit_of_measurement(self) -> str | None:
        return "koetta" if self._list("exams") else None

    def _attributes(self) -> dict:
        exams = self._list("exams")
        attrs: dict = {"exams": exams}
        if exams:
            attrs["next_exam"] = exams[0]
            attrs["next_exam_date"] = exams[0].get("date_iso")
        return attrs


# ── Messages ──────────────────────────────────────────────────────────────────

class WilmaMessageSensor(WilmaChildSensor):
    _suffix = "_msg"
    _label = "Messages"
    _icon = "mdi:message-text"

    @property
    def native_value(self) -> int:
        return sum(1 for m in self._list("messages") if m.get("is_unread"))

    @property
    def native_unit_of_measurement(self) -> str | None:
        return "unread" if self.native_value else None

    def _attributes(self) -> dict:
        messages = self._list("messages")
        attrs: dict = {"messages": messages}
        if messages:
            attrs["latest_message"] = messages[0]
        return attrs


# ── Homework ──────────────────────────────────────────────────────────────────

class WilmaHomeworkSensor(WilmaChildSensor):
    """State: latest item, e.g. "Matematiikka: s.42 teht. 1-5"."""

    _suffix = "_homework"
    _label = "Homework"
    _icon = "mdi:book-open-page-variant"

    @property
    def native_value(self) -> str:
        items = self._list("homework")
        if not items:
            return "Ei läksyjä"
        return _short(f"{items[0]['subject']}: {items[0]['text']}")

    def _attributes(self) -> dict:
        items = self._list("homework")
        attrs: dict = {"count": len(items), "items": items[:ATTR_HOMEWORK_ITEMS]}
        if items:
            attrs["latest_homework"] = items[0]
            attrs["subjects"] = sorted({h["subject"] for h in items if h.get("subject")})
        return attrs


# ── Grades ────────────────────────────────────────────────────────────────────

class WilmaGradeSensor(WilmaChildSensor):
    """State: latest grade, e.g. "Matematiikka: 9"."""

    _suffix = "_grades"
    _label = "Grades"
    _icon = "mdi:numeric-9-box-star"

    @property
    def native_value(self) -> str:
        grades = self._list("grades")
        if not grades:
            return "Ei arvosanoja"
        return _short(f"{grades[0]['subject']}: {grades[0]['grade']}")

    def _attributes(self) -> dict:
        grades = self._list("grades")
        attrs: dict = {"count": len(grades), "recent_grades": grades}
        if grades:
            attrs["latest_grade"] = grades[0]
        return attrs


# ── Attendance notes (merkinnät) ──────────────────────────────────────────────

class WilmaAttendanceSensor(WilmaChildSensor):
    """State: latest lesson note, e.g. "MA: Selvittämätön poissaolo"."""

    _suffix = "_attendance"
    _label = "Attendance"
    _icon = "mdi:account-clock"

    @property
    def native_value(self) -> str:
        notes = self._list("attendance")
        if not notes:
            return "Ei merkintöjä"
        return _short(f"{notes[0]['subject']}: {notes[0]['type_label']}")

    def _attributes(self) -> dict:
        notes = self._list("attendance")
        attrs: dict = {"count": len(notes), "lesson_notes": notes[:ATTR_ATTENDANCE_ITEMS]}
        if notes:
            attrs["latest_note"] = notes[0]
        return attrs


# ── News ──────────────────────────────────────────────────────────────────────

class WilmaNewsSensor(WilmaChildSensor):
    """State: title of the latest school bulletin."""

    _suffix = "_news"
    _label = "News"
    _icon = "mdi:newspaper"

    @property
    def native_value(self) -> str:
        news = self._list("news")
        return _short(news[0]["title"]) if news else "Ei tiedotteita"

    def _attributes(self) -> dict:
        news = self._list("news")
        attrs: dict = {"count": len(news), "recent_news": news}
        if news:
            attrs["latest_news"] = news[0]
        return attrs


# ── Schedule ──────────────────────────────────────────────────────────────────

def _lesson_text(lesson: dict) -> str:
    return f"{lesson['start']}–{lesson['end']} {lesson['subject']}"


class WilmaScheduleSensor(WilmaChildSensor):
    """State: the lesson in progress, else the next one.

    Understands school weeks: ``next_school_day`` is the next date that
    actually has lessons in Wilma's data, so a Friday points at Monday and a
    midweek holiday is skipped. ``next_school_day_skips_a_weekday`` is true
    when a Mon–Fri day with no lessons lies in between. How far ahead this
    can see depends on how far Wilma's overview reaches.
    """

    _suffix = "_schedule"
    _label = "Schedule"
    _icon = "mdi:timetable"

    def _compute(self) -> dict:
        now = dt_util.now()
        today = now.date().isoformat()
        hhmm = now.strftime("%H:%M")
        lessons = self._list("schedule")

        today_lessons = [l for l in lessons if l["date"] == today]
        future_days = sorted({l["date"] for l in lessons if l["date"] > today})
        next_day = future_days[0] if future_days else None
        next_lessons = [l for l in lessons if l["date"] == next_day] if next_day else []

        current = next(
            (l for l in today_lessons if l["start"] <= hhmm < l["end"]), None
        )
        upcoming_today = next((l for l in today_lessons if l["start"] > hhmm), None)

        if current:
            state = f"{WEEKDAYS_FI[now.weekday()]} {_lesson_text(current)}"
        elif upcoming_today:
            state = f"{WEEKDAYS_FI[now.weekday()]} {_lesson_text(upcoming_today)}"
        elif next_lessons:
            weekday = date.fromisoformat(next_day).weekday()
            state = f"{WEEKDAYS_FI[weekday]} {_lesson_text(next_lessons[0])}"
        else:
            state = "Ei oppitunteja"

        # The first Mon–Fri date after today; if the next day with lessons is
        # later than that, a school weekday was skipped (a holiday).
        skips = False
        if next_day:
            probe = now.date() + timedelta(days=1)
            while probe.weekday() >= 5:
                probe += timedelta(days=1)
            skips = next_day != probe.isoformat()

        return {
            "state": state,
            "weekday_today": WEEKDAYS_FI[now.weekday()],
            "lessons_today": today_lessons,
            "next_school_day": next_day,
            "weekday_next_school_day": (
                WEEKDAYS_FI[date.fromisoformat(next_day).weekday()] if next_day else None
            ),
            "lessons_next_school_day": next_lessons,
            "next_school_day_skips_a_weekday": skips,
        }

    @property
    def native_value(self) -> str:
        return _short(self._compute()["state"])

    def _attributes(self) -> dict:
        attrs = self._compute()
        attrs.pop("state")
        return attrs


# ── Actionable summary ────────────────────────────────────────────────────────

class WilmaSummarySensor(WilmaChildSensor):
    """State: number of items that need attention ("always" bucket).

    Rule-based; see triage.py for what it can and cannot do.
    """

    _suffix = "_summary"
    _label = "Summary"
    _icon = "mdi:clipboard-alert-outline"

    @property
    def native_value(self) -> int:
        return self._summary()["counts"]["always"]

    def _summary(self) -> dict:
        return build_triage_summary(self._data, dt_util.now().date())

    def _attributes(self) -> dict:
        return self._summary()
