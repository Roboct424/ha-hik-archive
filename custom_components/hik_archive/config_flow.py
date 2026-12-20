"""Config flow / options flow для Hik Archive."""
from __future__ import annotations

import re
from typing import Any

import probatio

from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.core import callback

from . import DOMAIN, dvr_request, entry_config


def _normalize_url(value: str) -> str:
    v = (value or "").strip()
    if not re.match(r"^https?://", v, re.I):
        v = "http://" + v
    return v.rstrip("/")


async def _validate(hass, url: str, username: str, password: str) -> str | None:
    cfg = {"url": url, "username": username, "password": password}
    try:
        resp = await dvr_request(hass, cfg, "GET", "/ISAPI/System/deviceInfo")
        try:
            status = resp.status
            body = await resp.read()
        finally:
            resp.release()
    except Exception:  # noqa: BLE001
        return "cannot_connect"
    if status == 200:
        return None
    if status in (401, 403):
        return "invalid_auth"
    return f"http_{status}"


class HikArchiveOptionsFlow(OptionsFlowWithReload):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self.config_entry
        base = entry_config(entry)
        errors: dict[str, str] = {}
        if user_input is not None:
            name = (user_input.get("name") or "").strip() or base["name"]
            url = _normalize_url(user_input.get("url", ""))
            username = (user_input.get("username") or "").strip() or base["username"]
            password = user_input.get("password") or base["password"]
            if not re.match(r"^https?://[^/\s]+", url):
                errors["url"] = "invalid_url"
            else:
                err = await _validate(self.hass, url, username, password)
                if err:
                    errors["base"] = err
            if not errors:
                return self.async_create_entry(data={
                    "name": name, "url": url, "username": username, "password": password,
                })
            base.update({"name": name, "url": url, "username": username, "password": password})
        return self.async_show_form(step_id="init", data_schema=self._schema(base), errors=errors)

    def _schema(self, base: dict):
        return probatio.Schema(
            {
                probatio.Optional("name", default=base.get("name") or ""): str,
                probatio.Optional("url", default=base.get("url") or ""): str,
                probatio.Optional("username", default=base.get("username") or "admin"): str,
                probatio.Optional("password", default=base.get("password") or ""): str,
            }
        )


class HikArchiveConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> HikArchiveOptionsFlow:
        return HikArchiveOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")
        errors: dict[str, str] = {}
        data = {"name": "Архив камер", "url": "http://192.168.1.123", "username": "admin", "password": ""}
        if user_input is not None:
            name = (user_input.get("name") or "").strip() or "Архив камер"
            url = _normalize_url(user_input.get("url", ""))
            username = (user_input.get("username") or "").strip() or "admin"
            password = user_input.get("password") or ""
            if not re.match(r"^https?://[^/\s]+", url):
                errors["url"] = "invalid_url"
            else:
                err = await _validate(self.hass, url, username, password)
                if err:
                    errors["base"] = err
            if not errors:
                return self.async_create_entry(title=name, data={
                    "name": name, "url": url, "username": username, "password": password,
                })
            data.update({"name": name, "url": url, "username": username, "password": password})
        schema = probatio.Schema(
            {
                probatio.Optional("name", default=data["name"]): str,
                probatio.Optional("url", default=data["url"]): str,
                probatio.Optional("username", default=data["username"]): str,
                probatio.Optional("password", default=data["password"]): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)
