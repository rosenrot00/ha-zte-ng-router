"""Home Assistant actions for ZTE routers."""

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import service

from .actions import async_run_router_action
from .const import DOMAIN
from .zte_api import ZteSmsDeleteUnsupported, normalize_sms_id


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the single-message deletion action for admins and automations."""

    async def async_delete_sms(call: ServiceCall) -> None:
        entry = service.async_get_config_entry(hass, DOMAIN, call.data["entry_id"])
        store = hass.data[DOMAIN][entry.entry_id]
        try:
            await async_run_router_action(
                store["api"].async_delete_sms(call.data["id"]),
                error_key="sms_delete_failed",
            )
        except ZteSmsDeleteUnsupported as exc:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="sms_delete_unsupported",
            ) from exc
        await store["coordinator"].async_request_refresh()

    service.async_register_admin_service(
        hass,
        DOMAIN,
        "delete_sms",
        async_delete_sms,
        schema=vol.Schema({
            vol.Required("entry_id"): str,
            vol.Required("id"): normalize_sms_id,
        }),
    )
