"""
coordinator.py — DataUpdateCoordinator for the Wilma integration
================================================================
PURPOSE
    The coordinator is the single source of truth for all Wilma data. It
    owns the polling loop, calls the Wilma HTTP client, detects new exams,
    messages and homework, and makes the data available to every entity.
    One login per poll serves every child.

HOW IT WORKS (HA concepts)
    DataUpdateCoordinator (HA base class)
        Manages the update_interval timer and calls _async_update_data().
        All entities subscribed to the coordinator refresh when it returns.

    async_add_executor_job()
        The requests library is blocking, so the fetch runs in a thread
        pool to keep HA's event loop free.

    hass.bus.async_fire()
        Fires "wilma_new_exam", "wilma_new_message" and "wilma_new_homework"
        with the item as event data, for use as automation triggers.

    New-item detection
        Each exam/homework item is fingerprinted; message IDs are the
        cursor for messages. The first poll only records what exists, so
        nothing fires at startup. Later polls fire for unseen items.

    Keeping data on failure
        If a poll fails (Wilma down, account in use elsewhere, ...) and we
        already have data, the previous data is returned unchanged and the
        error is kept in `last_error`. Entities show it as the
        `wilma_login_error` attribute, so dashboards never go blank. Only
        a failed *first* poll raises UpdateFailed.

        Grades, schedule, homework, attendance and news are "optional":
        if one of them fails (a Wilma page changed, say) the rest still
        update, that section keeps its previous data and a warning is
        logged. Exams and messages are required, as before.

    Message filtering
        sender_filters is a list of glob patterns (e.g. ['*smith*']).
        All metadata is fetched in one JSON call, filtered client-side,
        and bodies are fetched only for the top message_limit matches.
        An empty list passes all senders through.

    Data structure
        coordinator.data[child_name] = {
            "exams":      [...],  # upcoming exams
            "messages":   [...],  # messages (with body)
            "homework":   [...],  # recent homework
            "grades":     [...],  # graded exams, newest first
            "schedule":   [...],  # lessons with ISO dates
            "attendance": [...],  # lesson notes (merkinnät)
            "news":       [...],  # school bulletins
        }
"""

import fnmatch
import logging
from datetime import timedelta
from typing import Any, Callable

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import WilmaClient
from .const import (
    ATTENDANCE_LOOKBACK_DAYS,
    DOMAIN,
    EVENT_NEW_EXAM,
    EVENT_NEW_HOMEWORK,
    EVENT_NEW_MESSAGE,
    GRADES_LIMIT,
    HOMEWORK_LOOKBACK_DAYS,
    NEWS_LIMIT,
)

_LOGGER = logging.getLogger(__name__)


def _sender_matches(sender: str, patterns: list[str]) -> bool:
    """Return True if sender matches any glob pattern, or if patterns is empty."""
    if not patterns:
        return True
    sender_lower = sender.lower()
    return any(fnmatch.fnmatch(sender_lower, pat.lower()) for pat in patterns)


def _exam_key(exam: dict) -> str:
    return f"{exam.get('date_iso')}|{exam.get('topic')}|{exam.get('subject')}"


def _homework_key(hw: dict) -> str:
    return f"{hw.get('date')}|{hw.get('subject')}|{hw.get('text')}"


class WilmaCoordinator(DataUpdateCoordinator):
    def __init__(
        self,
        hass: HomeAssistant,
        base_url: str,
        username: str,
        password: str,
        children: list[dict],
        scan_interval: int,
        sender_filters: list[str],
        message_limit: int,
        totp_secret: str | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=scan_interval),
        )
        self.client = WilmaClient(base_url, username, password, totp_secret)
        self.children = children
        self.sender_filters = sender_filters
        self.message_limit = message_limit
        self.last_error: str | None = None
        self._known_exams: dict[str, set] = {}
        self._known_homework: dict[str, set] = {}
        self._known_message_ids: dict[str, set] = {}

    async def _async_update_data(self) -> dict:
        try:
            data, exam_events, message_events, homework_events = (
                await self.hass.async_add_executor_job(self._fetch_all)
            )
        except Exception as err:
            if self.data is not None:
                self.last_error = str(err)
                _LOGGER.warning(
                    "Wilma refresh failed, keeping previous data: %s", err
                )
                return self.data
            raise UpdateFailed(f"Error fetching Wilma data: {err}") from err

        self.last_error = None
        for event_data in exam_events:
            self.hass.bus.async_fire(EVENT_NEW_EXAM, event_data)
        for event_data in message_events:
            self.hass.bus.async_fire(EVENT_NEW_MESSAGE, event_data)
        for event_data in homework_events:
            self.hass.bus.async_fire(EVENT_NEW_HOMEWORK, event_data)

        return data

    def _optional(self, previous: dict, key: str, label: str, fetch: Callable[[], Any], default: Any) -> Any:
        """Run an optional fetch; on failure keep the previous value."""
        try:
            return fetch()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Wilma %s fetch failed, keeping previous data: %s", label, err)
            return previous.get(key, default)

    def _fetch_all(self) -> tuple[dict, list[dict], list[dict], list[dict]]:
        self.client.login()

        result = {}
        exam_events: list[dict] = []
        message_events: list[dict] = []
        homework_events: list[dict] = []

        for child in self.children:
            name = child["name"]
            child_id = child["id"]
            previous = (self.data or {}).get(name, {})

            # ── Exams ────────────────────────────────────────────────────────
            exams = self.client.get_exams(child_id)

            current_keys = {_exam_key(e) for e in exams}
            known_keys = self._known_exams.get(name)
            if known_keys is not None:
                new_keys = current_keys - known_keys
                for exam in exams:
                    if _exam_key(exam) in new_keys:
                        exam_events.append({"child": name, **exam})
            self._known_exams[name] = current_keys

            # ── Messages ─────────────────────────────────────────────────────
            # Fetch all metadata (1 call), take the N newest regardless of
            # sender, then filter that window by sender. Bodies are fetched
            # only for the matched subset — at most message_limit HTTP calls.
            all_messages = self.client.get_messages(child_id)
            newest = all_messages[:self.message_limit]
            matched = [
                m for m in newest
                if _sender_matches(m["sender"], self.sender_filters)
            ]

            for msg in matched:
                msg["body"] = self.client.fetch_message_body(child_id, msg["id"])

            known_ids = self._known_message_ids.get(name)
            if known_ids is not None:
                for msg in matched:
                    if msg["id"] not in known_ids:
                        message_events.append({"child": name, **msg})
            self._known_message_ids[name] = {m["id"] for m in matched}

            # ── Overview: schedule, homework, grades (one request) ───────────
            overview = self._optional(
                previous, "_overview", "overview",
                lambda: self.client.get_overview(child_id), None,
            )
            if overview is not None:
                schedule = WilmaClient.schedule_events(overview)
                homework = WilmaClient.homework_entries(overview, HOMEWORK_LOOKBACK_DAYS)
                grades = WilmaClient.grade_entries(overview)[:GRADES_LIMIT]
            else:
                schedule = previous.get("schedule", [])
                homework = previous.get("homework", [])
                grades = previous.get("grades", [])

            hw_keys = {_homework_key(h) for h in homework}
            known_hw = self._known_homework.get(name)
            if overview is not None:
                if known_hw is not None:
                    for hw in homework:
                        if _homework_key(hw) not in known_hw:
                            homework_events.append({"child": name, **hw})
                self._known_homework[name] = hw_keys

            # ── Attendance notes and news ────────────────────────────────────
            attendance = self._optional(
                previous, "attendance", "attendance",
                lambda: self.client.get_attendance(child_id, ATTENDANCE_LOOKBACK_DAYS), [],
            )
            news = self._optional(
                previous, "news", "news",
                lambda: self.client.get_news(child_id, NEWS_LIMIT), [],
            )

            result[name] = {
                "exams": exams,
                "messages": matched,
                "homework": homework,
                "grades": grades,
                "schedule": schedule,
                "attendance": attendance,
                "news": news,
                # Kept only so a failed overview fetch can fall back to the
                # last good one; sensors do not read it.
                "_overview": overview,
            }

        return result, exam_events, message_events, homework_events
