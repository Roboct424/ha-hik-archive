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
            vps_host = (user_input.get("vps_host") or "").strip() or "141.133.172.9"
            vps_token = (user_input.get("vps_token") or "").strip() or base.get("vps_token", "")
            if not re.match(r"^https?://[^/\s]+", url):
                errors["url"] = "invalid_url"
            else:
                err = await _validate(self.hass, url, username, password)
                if err:
                    errors["base"] = err
            vps_port = base.get("vps_port", 7000)
            remote_port = base.get("remote_port", 8444)
            local_port = base.get("local_port", 19443)
            access_minutes = base.get("access_minutes", 15)
            try:
                vps_port = int(str(user_input.get("vps_port") or "7000").strip())
                remote_port = int(str(user_input.get("remote_port") or "8444").strip())
                local_port = int(str(user_input.get("local_port") or "19443").strip())
                access_minutes = int(str(user_input.get("access_minutes") or "15").strip())
                if not (
                    1 <= vps_port <= 65535
                    and 1 <= remote_port <= 65535
                    and 1 <= local_port <= 65535
                    and 1 <= access_minutes <= 240
                ) or remote_port in (22, 80, 443, 7000, 8080, 8443):
                    raise ValueError
            except (TypeError, ValueError):
                errors["base"] = "invalid_tunnel"
            if not errors:
                return self.async_create_entry(data={
                    "name": name, "url": url, "username": username, "password": password,
                    "vps_host": vps_host, "vps_port": vps_port, "vps_token": vps_token,
                    "remote_port": remote_port, "local_port": local_port,
                    "access_minutes": access_minutes,
                })
            base.update({
                "name": name, "url": url, "username": username, "password": password,
                "vps_host": vps_host, "vps_port": vps_port, "vps_token": vps_token,
                "remote_port": remote_port, "local_port": local_port,
                "access_minutes": access_minutes,
            })
        return self.async_show_form(step_id="init", data_schema=self._schema(base), errors=errors)

    def _schema(self, base: dict):
        return probatio.Schema(
            {
                probatio.Optional("name", default=base.get("name") or ""): str,
                probatio.Optional("url", default=base.get("url") or ""): str,
                probatio.Optional("username", default=base.get("username") or "admin"): str,
                probatio.Optional("password", default=base.get("password") or ""): str,
                probatio.Optional("vps_host", default=str(base.get("vps_host") or "141.133.172.9")): str,
                probatio.Optional("vps_port", default=str(base.get("vps_port") or 7000)): str,
                probatio.Optional("vps_token", default=str(base.get("vps_token") or "")): str,
                probatio.Optional("remote_port", default=str(base.get("remote_port") or 8444)): str,
                probatio.Optional("local_port", default=str(base.get("local_port") or 19443)): str,
                probatio.Optional("access_minutes", default=str(base.get("access_minutes") or 15)): str,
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
