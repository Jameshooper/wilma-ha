"""
wilma_mcp.py — MCP server for the Wilma school portal
=====================================================
Lets an MCP client (Claude Desktop, Claude Code, ...) answer questions such as
"who has an exam next week?" or "any unread messages from the teachers?".

It reuses custom_components/wilma/client.py, the same scraper the Home
Assistant integration uses, so there is one implementation of the Wilma
parsing. The file is loaded by path because importing it as a package would
run the integration's __init__.py, which needs Home Assistant.

Configuration
    Preferred: a credentials file (never commit it, the repo is public).
        Default location: ~/.config/wilma-mcp/accounts.json (override: WILMA_CONFIG)
        Format: see tools/accounts.example.json. It must be readable only by you
        (chmod 600). If it lives inside this repo it must be git-ignored,
        otherwise the server refuses to start.
    Or environment variables.
    Single account:
        WILMA_URL        https://yourschool.inschool.fi
        WILMA_USERNAME   your login email
        WILMA_PASSWORD   your password
    Several accounts (different schools or logins), instead of the above:
        WILMA_ACCOUNTS   JSON list, e.g.
                         [{"url": "https://a.inschool.fi", "username": "x", "password": "y"}]

Run (stdio transport):
    python tools/wilma_mcp.py
"""

import asyncio
import fnmatch
import importlib.util
import json
import os
import stat
import subprocess
import sys
import threading
import time
from datetime import date, timedelta
from pathlib import Path

# The MCP SDK renamed FastMCP to MCPServer in 2.x; support both.
try:
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server


# ── Load the shared Wilma client ──────────────────────────────────────────────

def _load_client_module():
    path = Path(__file__).resolve().parent.parent / "custom_components" / "wilma" / "client.py"
    spec = importlib.util.spec_from_file_location("wilma_client_shared", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


WilmaClient = _load_client_module().WilmaClient

SESSION_TTL = 10 * 60  # seconds before we proactively log in again
BODY_PREVIEW = 1000
FULL_BODY = 20000


# ── Accounts ──────────────────────────────────────────────────────────────────

class Account:
    """One Wilma login. Calls are serialised because requests.Session isn't
    safe to share between threads."""

    def __init__(self, url: str, username: str, password: str):
        self.url = url.rstrip("/")
        self.client = WilmaClient(url, username, password)
        self._lock = threading.Lock()
        self._logged_in_at = 0.0
        self._children: list[dict] | None = None

    def _ensure_login(self, force: bool = False) -> None:
        if force or time.time() - self._logged_in_at > SESSION_TTL:
            self.client.login()
            self._logged_in_at = time.time()

    def call(self, fn):
        """Run fn(client), logging in first and retrying once with a fresh
        login if the session has expired."""
        with self._lock:
            self._ensure_login()
            try:
                return fn(self.client)
            except Exception:
                self._ensure_login(force=True)
                return fn(self.client)

    def children(self) -> list[dict]:
        if self._children is None:
            self._children = self.call(lambda c: c.get_children())
        return self._children


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = Path.home() / ".config" / "wilma-mcp" / "accounts.json"


def _check_config_file_safe(path: Path) -> None:
    """Refuse credentials files that could leak: group/world readable, or
    inside this (public) repo without being git-ignored."""
    if os.name == "posix" and path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise SystemExit(
            f"{path} is readable by other users. Run: chmod 600 {path}"
        )
    real = path.resolve()
    if REPO_ROOT in real.parents:
        try:
            ignored = subprocess.run(
                ["git", "-C", str(REPO_ROOT), "check-ignore", "-q", str(real)],
                capture_output=True,
            ).returncode == 0
        except OSError:
            ignored = False
        if not ignored:
            raise SystemExit(
                f"{path} is inside the repo and not git-ignored, so it could be "
                "committed. Move it outside the repo (e.g. "
                f"{DEFAULT_CONFIG}) or add it to .gitignore."
            )


def _accounts_from_items(items, source: str) -> list[Account]:
    try:
        return [Account(i["url"], i["username"], i["password"]) for i in items]
    except (KeyError, TypeError) as err:
        raise SystemExit(
            f'{source} must be a JSON list of {{"url", "username", "password"}}: {err}'
        )


def _load_accounts() -> list[Account]:
    raw = os.environ.get("WILMA_ACCOUNTS", "").strip()
    if raw:
        try:
            return _accounts_from_items(json.loads(raw), "WILMA_ACCOUNTS")
        except ValueError as err:
            raise SystemExit(f"WILMA_ACCOUNTS is not valid JSON: {err}")

    url = os.environ.get("WILMA_URL")
    user = os.environ.get("WILMA_USERNAME")
    password = os.environ.get("WILMA_PASSWORD")
    if url and user and password:
        return [Account(url, user, password)]

    path = Path(os.environ.get("WILMA_CONFIG", DEFAULT_CONFIG)).expanduser()
    if path.is_file():
        _check_config_file_safe(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as err:
            raise SystemExit(f"{path} is not valid JSON: {err}")
        return _accounts_from_items(data, str(path))

    raise SystemExit(
        f"No Wilma credentials found. Create {path} (see tools/accounts.example.json) "
        "or set WILMA_URL, WILMA_USERNAME and WILMA_PASSWORD."
    )


_accounts: list[Account] | None = None


def _get_accounts() -> list[Account]:
    global _accounts
    if _accounts is None:
        _accounts = _load_accounts()
    return _accounts


def _resolve_children(child: str | None) -> list[tuple[Account, dict]]:
    """All (account, child) pairs, or those whose name contains `child`."""
    pairs = [(a, c) for a in _get_accounts() for c in a.children()]
    if child:
        needle = child.strip().lower()
        pairs = [(a, c) for a, c in pairs if needle in c["name"].lower()]
        if not pairs:
            names = ", ".join(c["name"] for a in _get_accounts() for c in a.children())
            raise ValueError(f"No child matching {child!r}. Known children: {names}")
    return pairs


# ── Helpers ───────────────────────────────────────────────────────────────────

def _week_bounds(day: date) -> tuple[date, date]:
    monday = day - timedelta(days=day.weekday())
    return monday, monday + timedelta(days=6)


def _date_range(
    when: str, start_date: str | None, end_date: str | None
) -> tuple[date | None, date | None]:
    if start_date or end_date:
        start = date.fromisoformat(start_date) if start_date else None
        end = date.fromisoformat(end_date) if end_date else None
        return start, end
    today = date.today()
    if when == "this_week":
        return _week_bounds(today)
    if when == "next_week":
        return _week_bounds(today + timedelta(days=7))
    if when == "next_7_days":
        return today, today + timedelta(days=7)
    if when == "all":
        return None, None
    raise ValueError("when must be one of: this_week, next_week, next_7_days, all")


def _sender_matches(sender: str, pattern: str | None) -> bool:
    if not pattern:
        return True
    pat = pattern.lower()
    if not any(ch in pat for ch in "*?["):
        pat = f"*{pat}*"
    return fnmatch.fnmatch(sender.lower(), pat)


# ── Tools ─────────────────────────────────────────────────────────────────────

mcp = _Server(
    "wilma",
    instructions=(
        "Read-only access to the Wilma school portal for the user's children: "
        "upcoming exams and inbox messages. For 'who has an exam next week' call "
        "get_exams with when='next_week'. Dates are ISO (YYYY-MM-DD); exam "
        "weekday names in the 'date' field are Finnish (Ma, Ti, Ke, To, Pe)."
    ),
)


@mcp.tool()
async def list_children() -> list[dict]:
    """List the children linked to the configured Wilma account(s)."""
    def work():
        return [{"name": c["name"], "id": c["id"], "school_portal": a.url}
                for a in _get_accounts() for c in a.children()]
    return await asyncio.to_thread(work)


@mcp.tool()
async def get_exams(
    when: str = "next_7_days",
    child: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict:
    """Upcoming exams, soonest first, optionally for one child.

    Args:
        when: "this_week" or "next_week" (Monday-Sunday), "next_7_days" (default),
            or "all" for everything Wilma lists. Ignored if start_date/end_date is given.
        child: Only this child (case-insensitive part of the name). Default: all children.
        start_date: Inclusive ISO date (YYYY-MM-DD) overriding `when`.
        end_date: Inclusive ISO date (YYYY-MM-DD) overriding `when`.

    Returns the date range used, the exams (each with child, date_iso, topic,
    subject, group, teacher, details), and which children have none.
    """
    start, end = _date_range(when, start_date, end_date)

    def work():
        exams, without = [], []
        for account, ch in _resolve_children(child):
            found = 0
            for exam in account.call(lambda c: c.get_exams(ch["id"])):
                iso = exam.get("date_iso")
                d = date.fromisoformat(iso) if iso else None
                if d is not None and ((start and d < start) or (end and d > end)):
                    continue
                exams.append({"child": ch["name"], **exam})
                found += 1
            if not found:
                without.append(ch["name"])
        exams.sort(key=lambda e: (e.get("date_iso") or "9999", e["child"]))
        return {
            "today": date.today().isoformat(),
            "range": {"from": start.isoformat() if start else None,
                      "to": end.isoformat() if end else None},
            "exams": exams,
            "children_without_exams": without,
        }

    return await asyncio.to_thread(work)


@mcp.tool()
async def get_messages(
    child: str | None = None,
    limit: int = 10,
    unread_only: bool = False,
    sender: str | None = None,
    include_body: bool = True,
) -> list[dict]:
    """Newest inbox messages, optionally for one child.

    Args:
        child: Only this child (case-insensitive part of the name). Default: all.
        limit: Max messages per child, newest first (default 10).
        unread_only: Only unread messages.
        sender: Only senders matching this text or glob (e.g. "smith" or "*smith*").
        include_body: Include the message text (first 1000 chars). Use get_message
            for the full text of one message.
    """
    def work():
        out = []
        for account, ch in _resolve_children(child):
            msgs = account.call(lambda c: c.get_messages(ch["id"]))
            msgs = [m for m in msgs
                    if (not unread_only or m["is_unread"]) and _sender_matches(m["sender"], sender)]
            for m in msgs[:max(1, limit)]:
                item = {"child": ch["name"], **m}
                if include_body:
                    item["body"] = account.call(
                        lambda c: c.fetch_message_body(ch["id"], m["id"], BODY_PREVIEW))
                out.append(item)
        out.sort(key=lambda m: m["sent"], reverse=True)
        return out

    return await asyncio.to_thread(work)


@mcp.tool()
async def get_message(child: str, message_id: str) -> dict:
    """Full text of one message.

    Args:
        child: The child the message belongs to (case-insensitive part of the name).
        message_id: The `id` from get_messages.
    """
    def work():
        pairs = _resolve_children(child)
        if len(pairs) != 1:
            raise ValueError(f"{child!r} matches {len(pairs)} children; be more specific.")
        account, ch = pairs[0]
        meta = next((m for m in account.call(lambda c: c.get_messages(ch["id"]))
                     if m["id"] == str(message_id)), None)
        if meta is None:
            raise ValueError(f"Message {message_id} not found in {ch['name']}'s inbox.")
        body = account.call(lambda c: c.fetch_message_body(ch["id"], meta["id"], FULL_BODY))
        return {"child": ch["name"], **meta, "body": body}

    return await asyncio.to_thread(work)


if __name__ == "__main__":
    _get_accounts()  # fail fast on missing configuration
    mcp.run()
