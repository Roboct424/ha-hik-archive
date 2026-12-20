"""Switch временного удалённого доступа к регистратору через VPS (frpc-туннель)."""
from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from . import DOMAIN, HikTunnelManager


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities) -> None:
    data = hass.data.setdefault(DOMAIN, {})
    manager: HikTunnelManager | None = data.get("tunnel")
    if manager is None:
        manager = HikTunnelManager(hass, data.get("config") or {})
        data["tunnel"] = manager
    entity = HikRemoteAccessSwitch(manager)
    async_add_entities([entity])


class HikRemoteAccessSwitch(SwitchEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "remote_access"
    _attr_icon = "mdi:shield-lock-open"

    def __init__(self, manager: HikTunnelManager) -> None:
        self._manager = manager
        self._attr_unique_id = f"{manager.entry_id}_remote_access"

    async def async_added_to_hass(self) -> None:
        self._manager.set_listener(self.async_write_ha_state)

    async def async_will_remove_from_hass(self) -> None:
        self._manager.set_listener(None)

    @property
    def is_on(self) -> bool:
        return self._manager.is_running

    @property
    def extra_state_attributes(self) -> dict:
        cfg = self._manager.cfg
        return {
            "vps_host": cfg.get("vps_host"),
            "remote_port": cfg.get("remote_port"),
            "access_minutes": cfg.get("access_minutes"),
            "expires_at": self._manager.expires_at.isoformat() if self._manager.expires_at else None,
            "public_urls": self._manager.public_urls(),
        }

    async def async_turn_on(self, **kwargs) -> None:
        try:
            await self._manager.async_start()
        except Exception as err:  # noqa: BLE001
            raise HomeAssistantError(f"Не удалось открыть доступ: {err}") from err
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        await self._manager.async_stop()
        self.async_write_ha_state()
