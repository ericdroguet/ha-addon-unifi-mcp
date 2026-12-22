"""Read-only registry bridge using the existing authenticated Protect client."""
import asyncio
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.service import async_register_admin_service

DOMAIN = "parking_vision_bridge"
_SERVICE = "read_registry"

async def async_setup_entry(hass, entry):
    lock = asyncio.Lock()

    async def read_registry(call):
        if lock.locked():
            raise HomeAssistantError("Registry query already running")
        async with lock:
            entries = [e for e in hass.config_entries.async_entries("unifiprotect")
                       if e.state == ConfigEntryState.LOADED]
            if len(entries) != 1:
                raise HomeAssistantError("Exactly one loaded UniFi Protect integration required")
            api = getattr(getattr(entries[0], "runtime_data", None), "api", None)
            if api is None or getattr(api, "is_public_only", False):
                raise HomeAssistantError("Existing Protect connection has no private API session")
            groups = []
            try:
                async with asyncio.timeout(25):
                    for page in range(1, 21):
                        data = await api.api_request(
                            "recognition/vehicle/groups", method="get",
                            params={"labels":"groupType:known","minConfidence":30,
                                    "orderBy":"name","orderDirection":"asc","pageSize":100,"page":page})
                        if not isinstance(data, dict) or not isinstance(data.get("groups"), list):
                            raise ValueError("Invalid registry response")
                        rows = data["groups"]
                        for row in rows:
                            if not isinstance(row, dict):
                                continue
                            name = row.get("name")
                            plate = row.get("matchedName") or row.get("matched_name")
                            if isinstance(name, str) and name.strip() and isinstance(plate, str) and plate.strip():
                                groups.append({"name":name, "matchedName":plate})
                        if not rows or (not (data.get("links") or {}).get("next") and len(rows)<100):
                            return {"groups":groups}
            except Exception:
                # Do not log controller response, plate numbers, or credentials.
                raise HomeAssistantError("Protect registry read failed") from None
            raise HomeAssistantError("Protect registry pagination limit")

    async_register_admin_service(hass, DOMAIN, _SERVICE, read_registry,
                                 supports_response=SupportsResponse.ONLY)
    return True


async def async_unload_entry(hass, entry):
    hass.services.async_remove(DOMAIN, _SERVICE)
    return True
