"""Exercise timer callbacks with real HA coordinators and no router traffic."""

import asyncio
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch


class PollingTimerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        try:
            from homeassistant.config_entries import ConfigEntryState
            from homeassistant.core import HomeAssistant
        except ImportError:
            self.skipTest("Install Home Assistant to run coordinator tests")
        from custom_components import zte_ng_router as integration

        directory = self.enterContext(tempfile.TemporaryDirectory())
        hass = HomeAssistant(directory)
        hass.config_entries = SimpleNamespace(
            async_forward_entry_setups=AsyncMock(),
            async_unload_platforms=AsyncMock(return_value=True),
        )
        entry = SimpleNamespace(
            entry_id="entry", title="Router", domain=integration.DOMAIN,
            state=ConfigEntryState.SETUP_IN_PROGRESS, async_on_unload=Mock(),
            data={"name": "Router", "host": "http://192.0.2.1", "password": "test"},
            options={"scan_interval": 75, "fast_scan_interval": 12},
        )
        self.timers = {}

        def schedule(_hass, callback, interval):
            seconds = interval.total_seconds()
            self.assertNotIn(seconds, self.timers)
            self.timers[seconds] = callback
            return lambda: self.timers.pop(seconds)

        self.enterContext(patch.object(integration, "async_track_time_interval", schedule))
        self.api = AsyncMock()
        self.api.async_update_all.return_value = {}
        self.api.async_update_fast.return_value = {}
        self.enterContext(patch.object(integration, "ZteRouterApi", return_value=self.api))
        await integration.async_setup_entry(hass, entry)
        self.addAsyncCleanup(integration.async_unload_entry, hass, entry)
        self.store = hass.data[integration.DOMAIN][entry.entry_id]
        self.assertEqual(set(self.timers), {12, 75})
        self.api.reset_mock()

    async def test_busy_group_drops_ticks_without_blocking_other_group(self):
        for interval, read in ((12, self.api.async_update_fast), (75, self.api.async_update_all)):
            with self.subTest(interval=interval):
                started, release = asyncio.Event(), asyncio.Event()

                async def slow_read():
                    started.set()
                    await release.wait()
                    return {}

                self.api.reset_mock()
                read.side_effect = slow_read
                first = asyncio.create_task(self.timers[interval](None))
                try:
                    await asyncio.wait_for(started.wait(), 1)
                    self.store["cancel_polling"]()
                    self.assertFalse(self.timers)
                    self.store["schedule_polling"]()
                    ticks = [callback(None) for callback in self.timers.values()]
                    await asyncio.wait_for(asyncio.gather(*ticks), 1)
                    self.assertEqual(self.api.async_update_all.await_count, 1)
                    self.assertEqual(self.api.async_update_fast.await_count, 1)
                finally:
                    release.set()
                    await first
                    read.side_effect = None
                await self.timers[interval](None)
                self.assertEqual(read.await_count, 2)

    async def test_cancellation_does_not_permanently_block_the_group(self):
        started = asyncio.Event()

        async def stuck_read():
            started.set()
            await asyncio.Event().wait()

        self.api.async_update_fast.side_effect = stuck_read
        task = asyncio.create_task(self.timers[12](None))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.api.async_update_fast.side_effect = None
        await self.timers[12](None)
        self.assertEqual(self.api.async_update_fast.await_count, 2)
