"""
client.py — Wilma HTTP client (pure Python, no HA dependencies)
===============================================================
PURPOSE
    Handles all communication with the Wilma school portal: login (incl. MFA),
    discovering children linked to the account, and fetching exams, messages,
    schedule, homework, grades, attendance notes and news for a child. This
    file has no knowledge of Home Assistant — coordinator.py calls it from a
    background thread.

HOW IT WORKS
    WilmaClient wraps a requests.Session. login() must be called before any
    fetch; the coordinator does it on every poll so the session is fresh.

    Session cookie bug: after the first successful login Wilma redirects
    GET /login to the home page because the session already has valid
    cookies. Fixed by resetting self.session at the start of every login.

    Stale sessions: Wilma can answer an expired session with the login page
    and an ordinary HTTP 200. _request() detects that, logs in again and
    retries once, so callers never see the failure.

    One session per account: Wilma allows exactly one active session per
    username; a second concurrent login is rejected as "Päällekkäinen
    kirjautuminen" (common-34). login() waits briefly and retries once
    before raising WilmaAccountInUseError. One login serves every child —
    the child is chosen per request through the /!{child_id}/ URL prefix.

    MFA: if the account has two-factor authentication, login() needs the
    TOTP secret (base32 key or otpauth:// URI) and answers the challenge
    itself. Without it, WilmaMfaRequired is raised.

    /!{child_id}/overview is a JSON document that carries the timetable
    (Schedule), homework (Groups[].Homework) and grades (Exams). One request
    feeds all three; the static helpers below flatten it.
"""

from __future__ import annotations

import html as html_lib
import json
import logging
import re
import time
from datetime import date, timedelta
from urllib.parse import parse_qs, urlparse

import requests
from bs4 import BeautifulSoup

_BODY_PREVIEW_LEN = 1000
_REQUEST_TIMEOUT = 30
_ACCOUNT_IN_USE_RETRY_SECONDS = 5

_LOGGER = logging.getLogger(__name__)

_ACCOUNT_IN_USE_RE = re.compile(
    r"(päällekkäinen kirjautuminen|jo käytössä|already (?:in use|logged in)"
    r"|upptagen|används redan)",
    re.IGNORECASE,
)
_MFA_FORMKEY_RE = re.compile(r'id="mfa-formkey"\s+value="([^"]+)"')
_LOGIN_PASSWORD_RE = re.compile(r"""name=["']Password["']""", re.IGNORECASE)
_LOGIN_LOGIN_RE = re.compile(r"""name=["']Login["']""", re.IGNORECASE)
_TP_CLASS_RE = re.compile(r"\bat-tp\d+\b")
_FI_DATE_RE = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})")
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")


# ── Errors ────────────────────────────────────────────────────────────────────

class WilmaAuthError(RuntimeError):
    """Login failed (bad credentials, or Wilma refused the login)."""


class WilmaAccountInUseError(WilmaAuthError):
    """Wilma rejected the login because the account is already logged in
    elsewhere (browser, phone app, another guardian's device)."""


class WilmaMfaRequired(WilmaAuthError):
    """The account has MFA enabled and no TOTP secret was supplied."""

    def __init__(self, formkey: str = "") -> None:
        super().__init__("MFA verification required")
        self.formkey = formkey


# ── Date helpers ──────────────────────────────────────────────────────────────

def _parse_date_iso(date_str: str) -> str | None:
    """Parse Finnish exam date like 'Ti 14.4.2026' to '2026-04-14'."""
    match = _FI_DATE_RE.search(date_str or "")
    if match:
        day, month, year = match.groups()
        return f"{year}-{int(month):02d}-{int(day):02d}"
    return None


def _to_iso(value: str) -> str:
    """Normalise an ISO or Finnish date (or tänään/eilen) to YYYY-MM-DD.

    Returns "" when the value is not a recognisable date.
    """
    text = (value or "").strip()
    iso = _ISO_DATE_RE.match(text)
    if iso:
        return "-".join(iso.groups())
    fi = _parse_date_iso(text)
    if fi:
        return fi
    lowered = text.lower()
    if lowered in ("tänään", "today", "idag", "i dag"):
        return date.today().isoformat()
    if lowered in ("eilen", "yesterday", "igår", "i går"):
        return (date.today() - timedelta(days=1)).isoformat()
    return ""


def _parse_totp_secret(raw: str) -> str:
    """Accept either a bare base32 key or an otpauth:// URI."""
    raw = (raw or "").strip()
    if raw.startswith("otpauth://"):
        secret = parse_qs(urlparse(raw).query).get("secret", [None])[0]
        if not secret:
            raise WilmaAuthError("No 'secret' parameter found in otpauth:// URI")
        return secret
    return raw.replace(" ", "").replace("-", "").replace("=", "").upper()


class WilmaClient:
    _HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "fi-FI,fi;q=0.9,en;q=0.8",
    }

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        totp_secret: str | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.totp_secret = totp_secret or None
        self.session = requests.Session()
        self.session.headers.update(self._HEADERS)

    # ── Auth ──────────────────────────────────────────────────────────────────

    def login(self) -> None:
        """Log in. Retries once if Wilma reports the account is in use."""
        try:
            self._login_once()
        except WilmaAccountInUseError:
            _LOGGER.warning(
                "Wilma account is in use elsewhere (overlapping login); "
                "retrying once in %ss",
                _ACCOUNT_IN_USE_RETRY_SECONDS,
            )
            time.sleep(_ACCOUNT_IN_USE_RETRY_SECONDS)
            try:
                self._login_once()
            except WilmaAccountInUseError as err:
                raise WilmaAccountInUseError(
                    "Wilma account is in use elsewhere (Päällekkäinen "
                    "kirjautuminen) — retried once, still blocked"
                ) from err

    def _login_once(self) -> None:
        # Reset session before each login so stale cookies from a previous
        # poll don't cause Wilma to redirect /login → home page.
        self.session = requests.Session()
        self.session.headers.update(self._HEADERS)
        r = self.session.get(f"{self.base_url}/login", timeout=_REQUEST_TIMEOUT)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        session_input = soup.find("input", {"name": "SESSIONID"})
        if session_input is None:
            _LOGGER.error(
                "SESSIONID not found on Wilma login page. "
                "Status: %s, URL: %s, Body snippet: %.500s",
                r.status_code, r.url, r.text,
            )
            raise RuntimeError(
                f"SESSIONID input not found on login page (status {r.status_code}, url {r.url})"
            )
        session_id = session_input["value"]

        r = self.session.post(
            f"{self.base_url}/login",
            data={
                "Login":      self.username,
                "Password":   self.password,
                "SESSIONID":  session_id,
                "returnpath": "",
                "submit":     "Kirjaudu sisään",
            },
            allow_redirects=True,
            timeout=_REQUEST_TIMEOUT,
        )
        r.raise_for_status()

        mfa = _MFA_FORMKEY_RE.search(r.text)
        if mfa:
            self._answer_mfa(mfa.group(1))
            return

        if self._is_login_page(r.text):
            if _ACCOUNT_IN_USE_RE.search(html_lib.unescape(r.text)):
                raise WilmaAccountInUseError("Wilma account is in use elsewhere")
            raise WilmaAuthError("Login failed – check your username/password")

    def _answer_mfa(self, formkey: str) -> None:
        if not self.totp_secret:
            raise WilmaMfaRequired(formkey)
        try:
            import pyotp
        except ImportError as err:  # pragma: no cover - HA installs requirements
            raise WilmaAuthError("pyotp is required for MFA logins") from err

        code = pyotp.TOTP(_parse_totp_secret(self.totp_secret)).now()
        r = self.session.post(
            f"{self.base_url}/api/v1/accounts/me/mfa/otp/check",
            data={
                "formkey": formkey,
                "payload": json.dumps({"otp": code, "action": "login"}),
            },
            headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
            timeout=_REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        try:
            data = r.json()
        except ValueError as err:
            raise WilmaAuthError("MFA verification failed: unexpected response") from err
        success = (data.get("payload") or {}).get("success", data.get("success", False))
        if not success:
            raise WilmaAuthError("MFA verification failed: check the TOTP secret")

    @staticmethod
    def _is_login_page(text: str) -> bool:
        return bool(_LOGIN_PASSWORD_RE.search(text) and _LOGIN_LOGIN_RE.search(text))

    # ── Requests ──────────────────────────────────────────────────────────────

    def _request(self, path: str) -> requests.Response:
        """GET a path. If Wilma answers with the login page (an expired
        session returns HTTP 200, not 401), log in again and retry once."""
        url = f"{self.base_url}{path}"
        for attempt in (1, 2):
            r = self.session.get(url, timeout=_REQUEST_TIMEOUT)
            r.raise_for_status()
            content_type = r.headers.get("content-type", "").lower()
            if "json" in content_type or not self._is_login_page(r.text):
                return r
            if attempt == 2:
                raise WilmaAuthError(
                    "Wilma session expired and logging in again did not help"
                )
            _LOGGER.info("Wilma session looks expired; logging in again")
            self.login()
        raise AssertionError("unreachable")  # pragma: no cover

    def _get_json(self, path: str):
        r = self._request(path)
        try:
            return r.json()
        except ValueError as err:
            raise RuntimeError(f"{path} did not return JSON") from err

    # ── Children ──────────────────────────────────────────────────────────────

    def get_children(self) -> list[dict]:
        """
        Discover children linked to the logged-in account by parsing the
        Wilma home page. Returns a list of dicts with 'name' and 'id' keys.

        Child links follow the pattern /!{child_id}/ in the page HTML.
        Must be called after login().
        """
        r = self._request("/")
        soup = BeautifulSoup(r.text, "html.parser")

        seen: dict[str, str] = {}
        for a in soup.find_all("a", href=re.compile(r"^/!\d+")):
            m = re.match(r"^/!(\d+)/", a["href"])
            if m:
                child_id = m.group(1)
                # Use only the first text node — the link may contain nested
                # elements with school/class info that must not be included.
                name = next(a.strings, "").strip()
                if child_id not in seen and name:
                    seen[child_id] = name

        return [{"name": name, "id": cid} for cid, name in seen.items()]

    # ── Messages ─────────────────────────────────────────────────────────────

    def get_messages(self, child_id: str) -> list[dict]:
        """
        Fetch metadata for all inbox messages for a child via the JSON list API.
        Sorted newest-first by TimeStamp. Does NOT fetch bodies.

        Each returned dict has: id, subject, sender, sender_id, sender_type,
        sent (YYYY-MM-DD HH:MM), url, is_unread.
        """
        data = self._get_json(f"/!{child_id}/messages/list")
        if data.get("Status") != 200:
            raise RuntimeError(
                f"messages/list returned status {data.get('Status')} for child {child_id}"
            )

        messages = []
        for item in sorted(data.get("Messages", []), key=lambda x: x.get("TimeStamp", ""), reverse=True):
            message_id = str(item["Id"])
            sender = item.get("Sender", "")
            sender_id_match = re.search(r"\(([^)]+)\)$", sender)
            messages.append({
                "id":          message_id,
                "subject":     item.get("Subject", ""),
                "sender":      sender,
                "sender_id":   sender_id_match.group(1) if sender_id_match else "",
                "sender_type": item.get("SenderType"),
                "sent":        item.get("TimeStamp", ""),
                "url":         f"{self.base_url}/!{child_id}/messages/{message_id}",
                "is_unread":   item.get("Status") == 1,
            })

        return messages

    def fetch_message_body(self, child_id: str, message_id: str) -> str:
        """
        Fetch the plain-text body of a single message, truncated to
        _BODY_PREVIEW_LEN characters. Body lives in <div class="ckeditor">.
        """
        r = self._request(f"/!{child_id}/messages/{message_id}")
        soup = BeautifulSoup(r.text, "html.parser")

        body_div = soup.find("div", class_="ckeditor")
        if not body_div:
            return ""
        text = body_div.get_text("\n", strip=True)
        text = text.replace("\\n", "\n")
        text = "\n".join(line for line in text.splitlines() if line.strip())
        if len(text) > _BODY_PREVIEW_LEN:
            text = text[:_BODY_PREVIEW_LEN] + "…"
        return text

    # ── Overview: schedule, homework, grades ─────────────────────────────────

    def get_overview(self, child_id: str) -> dict:
        """Fetch /!{child_id}/overview and return the raw JSON dict.

        Keys used here: ``Schedule`` (recurring lesson slots with a
        ``DateArray`` of actual dates), ``Groups`` (each with ``Homework``
        and ``Exams``) and ``Exams`` (top-level, graded exams).
        """
        data = self._get_json(f"/!{child_id}/overview")
        if not isinstance(data, dict):
            raise RuntimeError(f"overview for child {child_id} was not a JSON object")
        return data

    @staticmethod
    def schedule_events(overview: dict) -> list[dict]:
        """Flatten an /overview payload into concrete lesson events.

        Each event: ``date`` (ISO), ``start``/``end`` (HH:MM), ``subject``,
        ``short``, ``teacher``, ``room``, ``class_name``.
        """
        events: list[dict] = []
        for slot in overview.get("Schedule") or []:
            groups = slot.get("Groups") or []
            primary = groups[0] if groups else {}
            subject = primary.get("FullCaption") or primary.get("Caption") or slot.get("Class", "")
            short = primary.get("Caption") or subject
            teacher = ", ".join(
                t.get("LongCaption") or t.get("Caption", "")
                for t in primary.get("Teachers") or []
                if t.get("LongCaption") or t.get("Caption")
            )
            room = ", ".join(
                r.get("Caption", "")
                for r in primary.get("Rooms") or []
                if r.get("Caption")
            )
            for date_iso in slot.get("DateArray") or []:
                events.append({
                    "date": date_iso,
                    "start": slot.get("Start", ""),
                    "end": slot.get("End", ""),
                    "subject": subject,
                    "short": short,
                    "teacher": teacher,
                    "room": room,
                    "class_name": slot.get("Class", ""),
                })
        events.sort(key=lambda e: (e["date"], e["start"]))
        return events

    @staticmethod
    def homework_entries(overview: dict, lookback_days: int = 14) -> list[dict]:
        """Flatten the Homework arrays inside each Group of /overview.

        Each entry: ``date`` (ISO), ``subject``, ``course_code``, ``text``,
        ``teacher``. Newest first; entries older than ``lookback_days`` are
        dropped so sensor attributes stay small.
        """
        cutoff = (date.today() - timedelta(days=lookback_days)).isoformat()
        out: list[dict] = []
        for group in overview.get("Groups") or []:
            subject = group.get("CourseName") or group.get("Caption") or ""
            code = group.get("CourseCode") or ""
            teachers = group.get("Teachers") or []
            teacher = (teachers[0].get("TeacherName") or "") if teachers else ""
            for hw in group.get("Homework") or []:
                day = _to_iso(hw.get("Date") or "")
                text = (hw.get("Homework") or "").replace("\r\n", "\n").strip()
                if not text or not day or day < cutoff:
                    continue
                out.append({
                    "date": day,
                    "subject": subject,
                    "course_code": code,
                    "text": text,
                    "teacher": teacher,
                })
        out.sort(key=lambda h: (h["date"], h["subject"]), reverse=True)
        return out

    @staticmethod
    def grade_entries(overview: dict) -> list[dict]:
        """Graded exams from the top-level ``Exams`` list, newest first.

        Each entry: ``date`` (ISO), ``name``, ``subject``, ``grade``,
        ``info``, ``teacher``.
        """
        out: list[dict] = []
        for exam in overview.get("Exams") or []:
            grade = str(exam.get("Grade") or "").strip()
            if not grade:
                continue
            teachers = exam.get("Teachers") or []
            teacher = (teachers[0].get("TeacherName") or "") if teachers else ""
            out.append({
                "date": _to_iso(exam.get("Date") or ""),
                "name": exam.get("Name") or "",
                "subject": exam.get("CourseTitle") or "",
                "grade": grade,
                "info": (exam.get("Info") or "").strip(),
                "teacher": teacher,
            })
        out.sort(key=lambda g: g["date"], reverse=True)
        return out

    # ── Attendance notes (merkinnät) ─────────────────────────────────────────

    def get_attendance(self, child_id: str, lookback_days: int = 30) -> list[dict]:
        """Fetch lesson notes from /!{child_id}/attendance/view."""
        r = self._request(f"/!{child_id}/attendance/view")
        return self.parse_attendance_html(r.text, lookback_days)

    @staticmethod
    def parse_attendance_html(html: str, lookback_days: int = 30) -> list[dict]:
        """Parse the attendance grid into lesson notes, newest first.

        The table is a grid: <thead> declares hour groups such as
        <th colspan="3">9</th>, and <tbody> rows mix filler and event cells
        with varying colspans. To find an event's hour, walk cumulative grid
        columns (sum of colspans) — counting cells alone drifts.

        Each note: ``date`` (ISO), ``start``/``end`` (HH:MM, hour precision),
        ``subject``, ``type_label``, ``teacher``.
        """
        cutoff = (date.today() - timedelta(days=lookback_days)).isoformat()
        soup = BeautifulSoup(html, "html.parser")
        notes: list[dict] = []

        for table in soup.select("table"):
            hour_map: list[int] = []
            for th in table.select("thead th"):
                try:
                    hour = int(th.get_text().strip())
                except ValueError:
                    continue
                if 0 <= hour <= 23:
                    hour_map.extend([hour] * int(th.get("colspan", "1") or "1"))
            if not hour_map:
                continue  # not the attendance table (e.g. the legend)

            for row in table.select("tbody tr"):
                cells = row.find_all("td")
                if len(cells) < 3:
                    continue
                row_date = _to_iso(cells[1].get_text().strip())
                if not row_date or row_date < cutoff:
                    continue

                grid_col = 0
                for cell in cells[2:]:
                    colspan = int(cell.get("colspan", "1") or "1")
                    classes = cell.get("class") or []
                    tp_class = next((c for c in classes if _TP_CLASS_RE.match(c)), None)
                    if tp_class:
                        title = (cell.get("title") or "").strip()
                        subject = ""
                        type_label = ""
                        teacher = cell.get_text().strip()
                        if title:
                            rest = title
                            semi = rest.find(";")
                            if semi > 0:
                                subject = rest[:semi].strip()
                                rest = rest[semi + 1:].strip()
                            slash = rest.rfind(" /")
                            if slash > 0:
                                type_label = rest[:slash].strip()
                                teacher = rest[slash + 2:].strip()

                        start = end = ""
                        end_col = grid_col + colspan - 1
                        if grid_col < len(hour_map) and end_col < len(hour_map):
                            start = f"{hour_map[grid_col]:02d}:00"
                            end = f"{hour_map[end_col]:02d}:45"
                        notes.append({
                            "date": row_date,
                            "start": start,
                            "end": end,
                            "subject": subject,
                            "type_label": type_label or tp_class.replace("at-tp", "Type "),
                            "teacher": teacher,
                        })
                    grid_col += colspan

        notes.sort(key=lambda n: (n["date"], n["start"]), reverse=True)
        return notes

    # ── News (bulletins) ──────────────────────────────────────────────────────

    def get_news(self, child_id: str, limit: int = 10) -> list[dict]:
        """Fetch the bulletin list from /!{child_id}/news (newest first).

        Each item: ``id``, ``title``, ``subtitle``, ``author``,
        ``published`` (ISO date or ""), ``url``.
        """
        r = self._request(f"/!{child_id}/news")
        base = f"{self.base_url}/!{child_id}/news"
        text = r.text.lstrip()
        if text.startswith("["):
            try:
                items = self.parse_news_json(r.json(), base)
            except ValueError:
                items = []
        else:
            items = self.parse_news_html(r.text, base)
        items.sort(key=lambda n: (n["published"], int(n["id"])), reverse=True)
        return items[:limit]

    @staticmethod
    def parse_news_json(data, base_news_url: str) -> list[dict]:
        out = []
        for item in data if isinstance(data, list) else []:
            news_id = item.get("id", item.get("Id"))
            if news_id is None:
                continue
            out.append({
                "id": str(news_id),
                "title": str(item.get("Title", item.get("title", ""))),
                "subtitle": "",
                "author": "",
                "published": _to_iso(str(item.get("Published", item.get("published", "")))),
                "url": f"{base_news_url}/{news_id}",
            })
        return out

    @staticmethod
    def parse_news_html(html: str, base_news_url: str) -> list[dict]:
        """Parse the bulletin list page: a date <h2 class="no-border"> header
        followed by one block per bulletin that links to /news/{id}."""
        soup = BeautifulSoup(html, "html.parser")
        items: list[dict] = []
        seen: set[str] = set()

        for header in soup.select("h2.no-border"):
            published = _to_iso(header.get_text().strip())
            sib = header.find_next_sibling()
            while sib is not None:
                if sib.name == "h2" and "no-border" in (sib.get("class") or []):
                    break
                classes = sib.get("class") or []
                if sib.name == "div" and ("well" in classes or "margin-bottom" in classes):
                    link = sib.select_one("a[href*='/news/']")
                    match = re.search(r"/news/(\d+)", link.get("href", "")) if link else None
                    if match and match.group(1) not in seen:
                        news_id = match.group(1)
                        seen.add(news_id)
                        title_el = sib.select_one("h1, h2, h3, h4")
                        title = (
                            (title_el.get_text().strip() if title_el else "")
                            or link.get_text().strip()
                            or "Untitled"
                        )
                        sub_el = sib.select_one("p.sub-text")
                        author = ""
                        meta = sib.select_one("p.small")
                        if meta is not None:
                            who = meta.select_one("a.profile-link") or meta.select_one("span.tooltip")
                            if who is not None:
                                author = who.get("title") or who.get_text().strip()
                        items.append({
                            "id": news_id,
                            "title": title,
                            "subtitle": sub_el.get_text().strip() if sub_el else "",
                            "author": author,
                            "published": published,
                            "url": f"{base_news_url}/{news_id}",
                        })
                sib = sib.find_next_sibling()
        return items

    # ── Exams ─────────────────────────────────────────────────────────────────

    def get_exams(self, child_id: str) -> list[dict]:
        """
        Fetch upcoming exams for a child from /!{child_id}/exams/calendar.

        Returns a list of dicts with keys:
          date, date_iso, topic, subject, group, group_url, teacher, details
        """
        r = self._request(f"/!{child_id}/exams/calendar")

        soup = BeautifulSoup(r.text, "html.parser")
        exams = []

        for table in soup.select("div.table-responsive table.table-grey"):
            rows = table.find_all("tr")
            if not rows:
                continue

            exam = {}

            for i, row in enumerate(rows):
                cells = row.find_all(["td", "th"])
                if len(cells) < 2:
                    continue

                label = cells[0].get_text(strip=True)
                value = cells[1].get_text(" ", strip=True)

                if i == 0:
                    exam["date"] = label
                    exam["date_iso"] = _parse_date_iso(label)

                    parts = [p.strip() for p in value.split(":")]
                    exam["topic"]   = parts[0] if len(parts) > 0 else value
                    exam["subject"] = parts[1] if len(parts) > 1 else ""
                    exam["group"]   = parts[2] if len(parts) > 2 else ""

                    link = cells[1].find("a")
                    exam["group_url"] = (self.base_url + link["href"]) if link else None

                else:
                    if label == "Opettaja":
                        exam["teacher"] = value
                    elif label == "Kokeen lisätiedot":
                        exam["details"] = value
                    else:
                        exam[label] = value

            exams.append(exam)

        return exams
