"""Exercise the SMS deletion action with Home Assistant and two fake routers."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

ROOT = Path(__file__).resolve().parents[1] / "custom_components/zte_ng_router"
DOMAIN = "zte_ng_router"


class SmsServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        try:
            from homeassistant.config_entries import ConfigEntryState
            from homeassistant.core import HomeAssistant
        except ImportError:
            self.skipTest("Install Home Assistant to test action registration")
        from custom_components.zte_ng_router import async_setup

        self.hass = HomeAssistant(self.enterContext(tempfile.TemporaryDirectory()))
        self.entries = {
            key: SimpleNamespace(entry_id=key, title=key, domain=DOMAIN, state=ConfigEntryState.LOADED)
            for key in ("first", "second")
        }
        self.hass.config_entries = SimpleNamespace(
            async_get_entry=Mock(side_effect=self.entries.get),
        )
        await async_setup(self.hass, {})
        self.assertTrue(self.hass.services.has_service(DOMAIN, "delete_sms"))
        self.routers = self.hass.data[DOMAIN] = {
            key: {"api": AsyncMock(), "coordinator": AsyncMock()} for key in self.entries
        }

    async def call(self, data, **kwargs):
        await self.hass.services.async_call(DOMAIN, "delete_sms", data, blocking=True, **kwargs)

    async def test_event_routes_to_its_source_and_refreshes_only_that_router(self):
        from custom_components.zte_ng_router.sms_events import sms_event_data

        for message_id in ("42", 43):
            event = sms_event_data({"id": message_id}, "second", "Router", include_content=False)
            await self.call({key: event[key] for key in ("entry_id", "id")})
            self.routers["second"]["api"].async_delete_sms.assert_awaited_with(str(message_id))
        self.assertEqual(self.routers["second"]["coordinator"].async_request_refresh.await_count, 2)
        self.routers["first"]["api"].async_delete_sms.assert_not_awaited()
        self.routers["first"]["coordinator"].async_request_refresh.assert_not_awaited()

    async def test_no_implicit_or_unloaded_target_and_no_multiple_ids(self):
        from homeassistant.config_entries import ConfigEntryState
        from homeassistant.exceptions import ServiceValidationError
        import voluptuous as vol

        for data in ({"id": 42}, {"entry_id": "first"}, {"entry_id": "first", "id": "1;2"},
                     {"entry_id": "first", "id": [1, 2]}, {"entry_id": "first", "id": True}):
            with self.subTest(data=data), self.assertRaises(vol.Invalid):
                await self.call(data)
        self.entries["first"].state = ConfigEntryState.NOT_LOADED
        self.entries["second"].domain = "other"
        for entry_id in ("first", "second", "missing"):
            with self.subTest(entry_id=entry_id), self.assertRaises(ServiceValidationError):
                await self.call({"entry_id": entry_id, "id": 42})
        for router in self.routers.values():
            router["api"].async_delete_sms.assert_not_awaited()

    async def test_non_admin_user_cannot_delete(self):
        from homeassistant.core import Context
        from homeassistant.exceptions import Unauthorized

        self.hass.auth = SimpleNamespace(async_get_user=AsyncMock(return_value=SimpleNamespace(is_admin=False)))
        with self.assertRaises(Unauthorized):
            await self.call({"entry_id": "first", "id": 42}, context=Context(user_id="user"))
        self.routers["first"]["api"].async_delete_sms.assert_not_awaited()

    async def test_errors_do_not_report_success_or_refresh(self):
        from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
        from custom_components.zte_ng_router.zte_api import ZteSmsDeleteUnsupported

        router = self.routers["first"]
        router["api"].async_delete_sms.side_effect = [False, TimeoutError(), ZteSmsDeleteUnsupported()]
        for error, key in ((HomeAssistantError, "sms_delete_failed"),
                           (HomeAssistantError, "sms_delete_failed"),
                           (ServiceValidationError, "sms_delete_unsupported")):
            with self.assertRaises(error) as raised:
                await self.call({"entry_id": "first", "id": 42})
            self.assertEqual(raised.exception.translation_key, key)
        router["coordinator"].async_request_refresh.assert_not_awaited()

    async def test_action_fields_and_translations(self):
        from homeassistant.helpers import service

        description = service._load_services_file(SimpleNamespace(domain=DOMAIN, file_path=ROOT))
        fields = description["delete_sms"]["fields"]
        self.assertEqual(fields["entry_id"]["selector"]["config_entry"]["integration"], DOMAIN)
        self.assertEqual(set(fields), {"entry_id", "id"})
        for file in ("strings.json", "translations/en.json", "translations/de.json"):
            action = json.loads((ROOT / file).read_text())["services"]["delete_sms"]
            self.assertEqual(set(action["fields"]), set(fields))
            for item in [action, *action["fields"].values()]:
                self.assertTrue(item["name"] and item["description"])
