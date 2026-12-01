"""
config_flow.py — UI configuration flow for the Wilma integration
=================================================================
PURPOSE
    Replaces YAML-based configuration. The user sets up the integration
    through Settings → Devices & Services → Add Integration → Wilma.

FLOW
    Step 1 (user):
        Base URL, username, password. We log in and discover the children.
    Step 2 (mfa) — only if the account has two-factor authentication:
        The user pastes the TOTP secret (base32 key or otpauth:// URI) from
        their authenticator setup. A one-time code is not enough: the
        integration logs in on every poll and has to generate codes itself.
    Step 3 (students) — only if the account has more than one child:
        Pick which children get entities.

    Options flow (post-setup, via the Configure button):
        Poll interval, sender filters, message limit, and which children
        are active. Changing options reloads the entry.

ERROR KEYS (shown in the UI via strings.json)
    cannot_connect         — network/HTTP error reaching Wilma
    invalid_auth           — credentials were wrong
    account_in_use         — Wilma reports the account is logged in elsewhere
    invalid_totp           — the TOTP secret was rejected
    no_children            — login worked but no children found
    no_students_selected   — the student selection was empty
"""

from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import config_validation as cv

from .client import (
    WilmaAccountInUseError,
    WilmaAuthError,
    WilmaClient,
    WilmaMfaRequired,
)
from .const import (
    CONF_BASE_URL,
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_TOTP_SECRET,
    CONF_SCAN_INTERVAL,
    CONF_CHILDREN,
    CONF_SELECTED_CHILDREN,
    CONF_SENDER_FILTERS,
    CONF_MESSAGE_LIMIT,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_MESSAGE_LIMIT,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


class WilmaConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle the initial setup flow."""

    VERSION = 1

    def __init__(self) -> None:
        self._user_input: dict = {}
        self._totp_secret: str | None = None
        self._children: list[dict] = []

    # ── Step 1: URL and credentials ──────────────────────────────────────────

    async def async_step_user(self, user_input: dict | None = None) -> FlowResult:
        if user_input is None:
            return self._show_user_form()
        self._user_input = {
            CONF_BASE_URL: user_input[CONF_BASE_URL].strip().rstrip("/"),
            CONF_USERNAME: user_input[CONF_USERNAME].strip(),
            CONF_PASSWORD: user_input[CONF_PASSWORD],
        }
        self._totp_secret = None
        return await self._async_login(step_id="user")

    def _show_user_form(self, errors: dict[str, str] | None = None) -> FlowResult:
        defaults = self._user_input
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_BASE_URL, default=defaults.get(CONF_BASE_URL, "")): str,
                    vol.Required(CONF_USERNAME, default=defaults.get(CONF_USERNAME, "")): str,
                    vol.Required(CONF_PASSWORD): str,
                }
            ),
            errors=errors or {},
        )

    # ── Step 2: MFA (TOTP secret) ────────────────────────────────────────────

    async def async_step_mfa(self, user_input: dict | None = None) -> FlowResult:
        if user_input is None:
            return self._show_mfa_form()
        self._totp_secret = user_input[CONF_TOTP_SECRET].strip()
        return await self._async_login(step_id="mfa")

    def _show_mfa_form(self, errors: dict[str, str] | None = None) -> FlowResult:
        return self.async_show_form(
            step_id="mfa",
            data_schema=vol.Schema({vol.Required(CONF_TOTP_SECRET): str}),
            errors=errors or {},
        )

    # ── Login shared by steps 1 and 2 ────────────────────────────────────────

    async def _async_login(self, step_id: str) -> FlowResult:
        errors: dict[str, str] = {}
        try:
            children = await self.hass.async_add_executor_job(
                _test_credentials,
                self._user_input[CONF_BASE_URL],
                self._user_input[CONF_USERNAME],
                self._user_input[CONF_PASSWORD],
                self._totp_secret,
            )
        except WilmaMfaRequired:
            return await self.async_step_mfa()
        except WilmaAccountInUseError:
            errors["base"] = "account_in_use"
        except WilmaAuthError as err:
            _LOGGER.debug("Wilma auth error: %s", err)
            errors["base"] = "invalid_totp" if step_id == "mfa" else "invalid_auth"
        except RuntimeError as err:
            _LOGGER.debug("Wilma auth error: %s", err)
            errors["base"] = "invalid_auth"
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("Unexpected error connecting to Wilma: %s", err)
            errors["base"] = "cannot_connect"
        else:
            if not children:
                errors["base"] = "no_children"
            else:
                return await self._async_login_ok(children)

        return self._show_mfa_form(errors) if step_id == "mfa" else self._show_user_form(errors)

    async def _async_login_ok(self, children: list[dict]) -> FlowResult:
        base_url = self._user_input[CONF_BASE_URL]
        username = self._user_input[CONF_USERNAME]

        # Unique ID is base_url + username, so several accounts (e.g. both
        # parents) can be added for the same school, but the same account
        # can't be added twice.
        await self.async_set_unique_id(f"{base_url.lower()}|{username.lower()}")
        self._abort_if_unique_id_configured()

        # Also catch entries created before this change, whose unique ID is
        # just the base URL.
        for entry in self._async_current_entries():
            if (
                entry.data.get(CONF_BASE_URL, "").rstrip("/").lower() == base_url.lower()
                and entry.data.get(CONF_USERNAME, "").strip().lower() == username.lower()
            ):
                return self.async_abort(reason="already_configured")

        self._children = children
        if len(children) == 1:
            return self._create_entry([c["id"] for c in children])
        return await self.async_step_students()

    # ── Step 3: choose students ──────────────────────────────────────────────

    async def async_step_students(self, user_input: dict | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            selected = user_input[CONF_SELECTED_CHILDREN]
            if selected:
                return self._create_entry(selected)
            errors["base"] = "no_students_selected"

        names = {c["id"]: c["name"] for c in self._children}
        return self.async_show_form(
            step_id="students",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SELECTED_CHILDREN, default=list(names)): cv.multi_select(names),
                }
            ),
            errors=errors,
        )

    def _create_entry(self, selected_ids: list[str]) -> FlowResult:
        data = {
            CONF_BASE_URL: self._user_input[CONF_BASE_URL],
            CONF_USERNAME: self._user_input[CONF_USERNAME],
            CONF_PASSWORD: self._user_input[CONF_PASSWORD],
            CONF_CHILDREN: self._children,
            CONF_SELECTED_CHILDREN: selected_ids,
            CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
        }
        if self._totp_secret:
            data[CONF_TOTP_SECRET] = self._totp_secret
        return self.async_create_entry(
            title=f"{self._user_input[CONF_BASE_URL]} ({self._user_input[CONF_USERNAME]})",
            data=data,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> WilmaOptionsFlow:
        return WilmaOptionsFlow()


class WilmaOptionsFlow(config_entries.OptionsFlow):
    """Options after setup: poll interval, filters, message limit, students."""

    async def async_step_init(self, user_input: dict | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(CONF_SELECTED_CHILDREN):
                return self.async_create_entry(title="", data=user_input)
            errors["base"] = "no_students_selected"

        def _opt(key, default):
            return self.config_entry.options.get(
                key, self.config_entry.data.get(key, default)
            )

        names = {c["id"]: c["name"] for c in self.config_entry.data[CONF_CHILDREN]}
        selected = [i for i in _opt(CONF_SELECTED_CHILDREN, list(names)) if i in names]

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SCAN_INTERVAL, default=_opt(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)): int,
                    vol.Optional(CONF_SENDER_FILTERS, default=_opt(CONF_SENDER_FILTERS, "")): str,
                    vol.Required(CONF_MESSAGE_LIMIT, default=_opt(CONF_MESSAGE_LIMIT, DEFAULT_MESSAGE_LIMIT)): int,
                    vol.Required(CONF_SELECTED_CHILDREN, default=selected): cv.multi_select(names),
                }
            ),
            errors=errors,
        )


# ── Helpers ───────────────────────────────────────────────────────────────────

def _test_credentials(
    base_url: str, username: str, password: str, totp_secret: str | None = None
) -> list[dict]:
    """Blocking: login and return discovered children. Runs in executor."""
    client = WilmaClient(base_url, username, password, totp_secret)
    client.login()
    return client.get_children()
