"""
calendar.py — timetable calendar entity
=======================================
PURPOSE
    One calendar per child showing the school timetable (lessons with
    subject, room and teacher), built from the same coordinator data as the
    sensors — no extra Wilma requests.

HOW IT WORKS (HA concepts)
    CalendarEntity
        `event` is the lesson in progress, else the next one (it drives the
        calendar's on/off state and "next event" display).
        `async_get_events(hass, start, end)` is what the calendar card and
        calendar triggers call to list events in a date range.
        Lessons are naive local times in Wilma, so they are given the
        Home Assistant time zone.
"""

from __future__ import annotations

from datetime import date, datetime, time

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [WilmaScheduleCalendar(coordinator, child, entry.entry_id) for child in coordinator.children]
    )


def _to_event(lesson: dict) -> CalendarEvent | None:
    try:
        day = date.fromisoformat(lesson["date"])
        start = datetime.combine(day, time.fromisoformat(lesson["start"]), tzinfo=dt_util.DEFAULT_TIME_ZONE)
        end = datetime.combine(day, time.fromisoformat(lesson["end"]), tzinfo=dt_util.DEFAULT_TIME_ZONE)
    except (KeyError, ValueError):
        return None
    return CalendarEvent(
        start=start,
        end=end,
        summary=lesson.get("subject") or lesson.get("short") or "Lesson",
        location=lesson.get("room") or None,
        description=lesson.get("teacher") or None,
    )


class WilmaScheduleCalendar(CoordinatorEntity, CalendarEntity):
    _attr_icon = "mdi:timetable"

    def __init__(self, coordinator, child: dict, entry_id: str) -> None:
        super().__init__(coordinator)
        self._child_name = child["name"]
        self._child_id = child["id"]
        self._entry_id = entry_id

    @property
    def name(self) -> str:
        return f"Wilma {self._child_name} Timetable"

    @property
    def unique_id(self) -> str:
        return f"{self._entry_id}_{self._child_id}_calendar"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self._entry_id}_{self._child_id}")},
            name=f"Wilma {self._child_name}",
            manufacturer="Visma",
            model="Wilma",
        )

    def _events(self) -> list[CalendarEvent]:
        lessons = (self.coordinator.data or {}).get(self._child_name, {}).get("schedule", [])
        events = [e for e in (_to_event(l) for l in lessons) if e is not None]
        events.sort(key=lambda e: e.start)
        return events

    @property
    def event(self) -> CalendarEvent | None:
        now = dt_util.now()
        return next((e for e in self._events() if e.end > now), None)

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        return [e for e in self._events() if e.end > start_date and e.start < end_date]
