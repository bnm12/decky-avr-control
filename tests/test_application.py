from __future__ import annotations

import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

from tests import PY_MODULES  # noqa: F401
from avr_control.application import (
    ConfigureReceiver,
    ControlApplication,
    ForgetGame,
    GameStarted,
    GameStopped,
    PanelClosed,
    PanelOpened,
    RememberForGame,
    SelectReceiver,
    SetCaps,
    SetCurrentGame,
    SetLateNight,
    SetMode,
    SetMute,
    SetPower,
    SetSchedule,
    SetSleepWake,
    SystemResumed,
    SystemSuspending,
    SetVolume,
)
from avr_control.drivers.base import (
    MODE,
    MUTE,
    POWER,
    VOLUME,
    Driver,
    DriverError,
    Found,
    Mode,
    Refused,
    Status,
    Unsupported,
    VolumeScale,
)
from avr_control.drivers.denon import DenonDriver
from avr_control.drivers.eiscp import EiscpDriver
from avr_control.drivers.heos import HeosDriver
from avr_control.drivers.homeassistant import HomeAssistantDriver
from avr_control.drivers.pioneer_telnet import PioneerTelnetDriver
from avr_control.drivers.sony import SonyDriver
from avr_control.drivers.yamaha import YamahaDriver
from avr_control.settings import MemorySettingsStore, SettingsRepository
from avr_control.volume import VolumePolicy
from tests.test_heos import FakeHeos
from tests.test_homeassistant import ENTITY_ID, TOKEN, FakeHomeAssistant


class FakeClock:
    def __init__(self):
        self.value = 100.0

    def __call__(self):
        return self.value

    async def sleep(self, seconds: float):
        self.value += seconds
        await asyncio.sleep(0)


class FakeLocalTime:
    def __init__(self):
        self.year = 2026
        self.month = 1
        self.day = 1
        self.hour = 12
        self.minute = 0

    def set(self, year, month, day, hour, minute):
        self.year, self.month, self.day = year, month, day
        self.hour, self.minute = hour, minute

    def __call__(self, _timestamp):
        return time.struct_time(
            (
                self.year,
                self.month,
                self.day,
                self.hour,
                self.minute,
                0,
                0,
                1,
                -1,
            )
        )


class MemoryDriver(Driver):
    key = "memory"
    label = "Memory Receiver"
    capabilities = frozenset({VOLUME, MUTE, POWER, MODE})
    scale = VolumeScale(min=0, max=185, unit="dB", zero=164, steps_per_unit=2, default_cap=100)
    state = Status(volume=100, muted=False, power=True, mode="00")
    fail_hosts: set[str] = set()
    discovered: list[Found] = []
    probe_calls: list[dict] = []
    discovery_calls = 0
    actions: list[tuple] = []

    async def status(self):
        if self.config.get("host") in self.fail_hosts:
            raise DriverError("receiver unreachable")
        self.actions.append(("status", self.config.get("host")))
        return Status(self.state.volume, self.state.muted, self.state.power, self.state.mode)

    async def set_volume(self, raw):
        self.actions.append(("volume", raw))
        self.state.volume = raw
        return raw

    async def set_mute(self, muted):
        self.actions.append(("mute", muted))
        self.state.muted = muted
        return muted

    async def set_power(self, on):
        self.actions.append(("power", on))
        self.state.power = on
        return on

    async def set_mode(self, code):
        self.actions.append(("mode", code))
        self.state.mode = code
        return code

    async def list_modes(self):
        return [Mode("00", "Stereo"), Mode("11", "Direct")]

    @classmethod
    def mode_label(cls, code):
        return {"00": "Stereo", "11": "Direct"}.get(code, f"Mode {code}")

    @classmethod
    async def discover(cls, timeout):
        cls.discovery_calls += 1
        return list(cls.discovered)

    @classmethod
    async def probe(cls, config):
        cls.probe_calls.append(dict(config))
        return Found(
            driver=cls.key,
            model="Memory Receiver",
            id="new-id",
            host=config["host"],
            config={**config, "port": 1234},
        )


class PushMemoryDriver(MemoryDriver):
    watch_callbacks = []
    unsubscribe_count = 0

    async def watch(self, on_change):
        self.watch_callbacks.append(on_change)

        async def unsubscribe():
            type(self).unsubscribe_count += 1

        return unsubscribe


class ApplicationClient:
    """Translate legacy scenario fixtures into calls across the new interface."""

    def __init__(self, application, repository):
        self.application = application
        self.repository = repository

    @property
    def registry(self):
        return self.application.registry

    @registry.setter
    def registry(self, value):
        self.application.registry = value

    @property
    def clock(self):
        return self.application.clock

    @clock.setter
    def clock(self, value):
        self.application.clock = value

    @property
    def sleep(self):
        return self.application.sleep

    @sleep.setter
    def sleep(self, value):
        self.application.sleep = value

    async def _scale(self):
        if self.application._active_driver is not None:
            return self.application._active_driver.scale
        data = self.repository.load()
        driver_class = next(
            (item for item in self.application.registry if item.key == data.receiver.driver),
            None,
        )
        return driver_class(dict(data.receiver.config)).scale

    async def _dispatch(self, intent):
        return await self.application.dispatch(intent)

    async def get_state(self):
        snapshot = await self.application.snapshot()
        if snapshot.get("error"):
            return {"ok": False, "error": snapshot["error"]}
        scale = await self._scale()
        caps = snapshot["caps"]
        current = snapshot["modes"]["current"]
        game = snapshot["game"]
        return {
            "ok": True,
            "volume": (
                snapshot["receiver"]["volume"]["raw"]
                if snapshot["receiver"]["volume"]
                else None
            ),
            "muted": snapshot["receiver"]["muted"],
            "power": snapshot["receiver"]["power"],
            "max": VolumePolicy.to_raw(caps["effective_max_display"], scale),
            "cap": VolumePolicy.to_raw(caps["cap_display"], scale),
            "late_cap": VolumePolicy.to_raw(caps["late_cap_display"], scale),
            "late": caps["late_night"],
            "mode": current["label"] if current else None,
            "mode_code": current["code"] if current else None,
            "modes": [
                {"code": item["code"], "name": item["label"]}
                for item in snapshot["modes"]["selectable"]
            ],
            "game": (
                {
                    "appid": game["appid"],
                    "name": game["name"],
                    "volume": game["remembers_volume"],
                    "mode": game["remembers_mode"],
                }
                if game
                else None
            ),
            "driver": snapshot["connection"]["driver"],
            "driver_label": snapshot["connection"]["label"],
            "scale": scale.as_dict(),
            "capabilities": snapshot["capabilities"],
        }

    async def get_connection(self):
        return (await self.application.snapshot())["connection"]

    async def get_host(self):
        return str(self.repository.load().receiver.config.get("host", "")).strip()

    async def configure(self, driver_key, config):
        result = await self._dispatch(ConfigureReceiver(driver_key, config))
        return {"ok": result["ok"], **({"error": result["error"]} if result.get("error") else {})}

    async def set_host(self, host):
        return await self.configure("auto", {"host": host})

    async def discover(self):
        return await self.application.discover()

    async def select_receiver(self, ip, ident):
        await self.application.discover()
        return await self._dispatch(SelectReceiver(ident))

    async def set_volume(self, raw):
        scale = await self._scale()
        result = await self._dispatch(
            SetVolume(VolumePolicy.to_display(raw, scale))
        )
        value = result.get("snapshot", {}).get("receiver", {}).get("volume")
        response = {"ok": result["ok"]}
        if value is not None:
            response["volume"] = value["raw"]
        if result.get("error"):
            response["error"] = result["error"]
        if result.get("confirmed") is not None:
            response["confirmed"] = result["confirmed"]
        return response

    async def set_mute(self, muted):
        result = await self._dispatch(SetMute(muted))
        response = {"ok": result["ok"]}
        value = result.get("snapshot", {}).get("receiver", {}).get("muted")
        if value is not None:
            response["muted"] = value
        if result.get("error"):
            response["error"] = result["error"]
        if result.get("confirmed") is not None:
            response["confirmed"] = result["confirmed"]
        return response

    async def set_power(self, on):
        result = await self._dispatch(SetPower(on))
        response = {"ok": result["ok"]}
        value = result.get("snapshot", {}).get("receiver", {}).get("power")
        if value is not None:
            response["power"] = value
        if result.get("error"):
            response["error"] = result["error"]
        if result.get("confirmed") is not None:
            response["confirmed"] = result["confirmed"]
        return response

    async def _set_caps(self, cap_raw, late_raw):
        scale = await self._scale()
        result = await self._dispatch(
            SetCaps(
                VolumePolicy.to_display(cap_raw, scale),
                VolumePolicy.to_display(late_raw, scale),
            )
        )
        return {"ok": result["ok"], **({"error": result["error"]} if result.get("error") else {})}

    async def set_max(self, raw):
        data = self.repository.load()
        scale = await self._scale()
        current_late = data.late.cap
        if current_late is None:
            current_late = VolumePolicy.default_late_cap(scale)
        return await self._set_caps(raw, current_late)

    async def set_late_max(self, raw):
        data = self.repository.load()
        scale = await self._scale()
        current_cap = data.cap.cap
        if current_cap is None:
            current_cap = VolumePolicy.default_cap(scale)
        return await self._set_caps(current_cap, raw)

    async def set_late_night(self, on):
        result = await self._dispatch(SetLateNight(on))
        return {"ok": result["ok"], **({"error": result["error"]} if result.get("error") else {})}

    async def set_mode(self, code):
        result = await self._dispatch(SetMode(code))
        response = {"ok": result["ok"]}
        current = result.get("snapshot", {}).get("modes", {}).get("current")
        if current:
            response.update({"mode": current["label"], "code": current["code"]})
        if result.get("error"):
            response["error"] = result["error"]
        if result.get("confirmed") is not None:
            response["confirmed"] = result["confirmed"]
        return response

    async def set_current_game(self, appid, name):
        return await self._dispatch(SetCurrentGame(appid, name))

    async def game_started(self, appid, name):
        result = await self._dispatch(GameStarted(appid, name))
        if not result["ok"]:
            return {"applied": False, **({"error": result["error"]} if result.get("error") else {})}
        data = self.repository.load()
        profile = data.games.get(str(appid))
        snapshot = result["snapshot"]
        driver = snapshot["connection"]["driver"]
        caps = snapshot["capabilities"]
        applied = bool(
            profile
            and profile.driver == driver
            and (
                (profile.volume is not None and "volume" in caps)
                or (profile.mode is not None and "mode" in caps)
            )
        )
        return {"applied": applied}

    async def game_stopped(self, appid):
        return await self._dispatch(GameStopped(appid))

    async def set_game_remember(self, what, enabled):
        result = await self._dispatch(RememberForGame(what, enabled))
        return {"ok": result["ok"], **({"error": result["error"]} if result.get("error") else {})}

    async def list_games(self):
        return (await self.application.snapshot())["profiles"]

    async def forget_game(self, appid):
        return await self._dispatch(ForgetGame(appid))


class ApplicationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = MemorySettingsStore()
        self.repository = SettingsRepository(self.store)
        self.clock = FakeClock()
        self.local_time = FakeLocalTime()
        self.reset_driver()
        self.application = ControlApplication(
            self.repository,
            registry=[MemoryDriver],
            clock=self.clock,
            sleep=self.clock.sleep,
            wall_clock=lambda: 0.0,
            localtime=self.local_time,
            reapply_delay=4,
            rediscover_interval=30,
        )
        self.client = ApplicationClient(self.application, self.repository)

    def reset_driver(self):
        MemoryDriver.state = Status(100, False, True, "00")
        MemoryDriver.fail_hosts = set()
        MemoryDriver.discovered = []
        MemoryDriver.probe_calls = []
        MemoryDriver.discovery_calls = 0
        MemoryDriver.actions = []

    def save_settings(self, data=None):
        self.store.save(
            data
            or {
                "version": 4,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": None,
                "late_cap": None,
                "late": {"active": False},
                "schedule": {
                    "enabled": False,
                    "start": "22:00",
                    "end": "07:00",
                    "mode": None,
                },
                "sleep_wake": {
                    "wake_on_resume": False,
                    "off_on_suspend": False,
                },
                "games": {},
            }
        )

    async def test_panel_watch_publishes_revisions_and_restarts_on_receiver_change(self):
        self.save_settings()
        PushMemoryDriver.watch_callbacks = []
        PushMemoryDriver.unsubscribe_count = 0
        published = []
        published_queue = asyncio.Queue()

        async def publish(snapshot):
            published.append(snapshot)
            published_queue.put_nowait(snapshot)

        self.application.registry = [PushMemoryDriver]
        self.application.publish = publish

        opened = await self.application.dispatch(PanelOpened())
        self.assertTrue(opened["snapshot"]["push"])
        self.assertEqual(len(PushMemoryDriver.watch_callbacks), 1)

        PushMemoryDriver.watch_callbacks[-1](Status(volume=111))
        first_push = await asyncio.wait_for(published_queue.get(), 1)
        self.assertEqual(first_push["revision"], 1)
        self.assertEqual(first_push["receiver"]["volume"]["raw"], 111)
        PushMemoryDriver.watch_callbacks[-1](Status(muted=True))
        second_push = await asyncio.wait_for(published_queue.get(), 1)
        self.assertEqual(second_push["revision"], 2)
        self.assertEqual(second_push["receiver"]["muted"], True)

        changed = await self.application.dispatch(
            ConfigureReceiver("memory", {"host": "other-receiver"})
        )
        self.assertTrue(changed["ok"])
        self.assertEqual(PushMemoryDriver.unsubscribe_count, 1)
        self.assertEqual(len(PushMemoryDriver.watch_callbacks), 2)
        self.assertTrue(changed["snapshot"]["push"])

        closed = await self.application.dispatch(PanelClosed())
        self.assertFalse(closed["snapshot"]["push"])
        self.assertEqual(PushMemoryDriver.unsubscribe_count, 2)

    async def test_fresh_push_updates_only_the_profiled_field(self):
        self.application.registry = [PushMemoryDriver]
        PushMemoryDriver.watch_callbacks = []
        self.application.publish = AsyncMock()
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "300": {
                        "name": "Pushed profile",
                        "driver": "memory",
                        "volume": 70,
                    }
                },
            }
        )
        MemoryDriver.state = Status(100, False, True, "00")
        await self.application.dispatch(SetCurrentGame(0, ""))
        await self.application.snapshot()
        await self.application.dispatch(GameStarted(300, "Pushed profile"))
        await self.application.dispatch(PanelOpened())

        PushMemoryDriver.watch_callbacks[-1](Status(volume=85))
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        profile = self.store.load()["games"]["300"]
        self.assertEqual(profile["volume"], 85)
        self.assertNotIn("mode", profile)

    async def test_reopening_active_panel_keeps_push_watch_updates_live(self):
        self.save_settings()
        PushMemoryDriver.watch_callbacks = []
        PushMemoryDriver.unsubscribe_count = 0
        published = asyncio.Queue()
        self.application.registry = [PushMemoryDriver]
        self.application.publish = published.put_nowait

        first_open = await self.application.dispatch(PanelOpened())
        second_open = await self.application.dispatch(PanelOpened())
        PushMemoryDriver.watch_callbacks[-1](Status(volume=111))
        pushed_snapshot = await asyncio.wait_for(published.get(), 1)

        self.assertTrue(first_open["snapshot"]["push"])
        self.assertTrue(second_open["snapshot"]["push"])
        self.assertEqual(pushed_snapshot["receiver"]["volume"]["raw"], 111)
        await self.application.close()

    async def test_reopening_panel_supersedes_a_pending_watch_startup(self):
        self.save_settings()

        class BlockingStatusDriver(PushMemoryDriver):
            status_calls = 0
            first_status_started = asyncio.Event()
            release_first_status = asyncio.Event()

            async def status(self):
                type(self).status_calls += 1
                if type(self).status_calls == 1:
                    type(self).first_status_started.set()
                    await type(self).release_first_status.wait()
                return Status(volume=100, muted=False, power=True, mode="00")

        BlockingStatusDriver.status_calls = 0
        BlockingStatusDriver.first_status_started = asyncio.Event()
        BlockingStatusDriver.release_first_status = asyncio.Event()
        BlockingStatusDriver.watch_callbacks = []
        BlockingStatusDriver.unsubscribe_count = 0
        self.application.registry = [BlockingStatusDriver]
        self.application.publish = lambda _snapshot: None

        first_open = asyncio.create_task(self.application.dispatch(PanelOpened()))
        await asyncio.wait_for(BlockingStatusDriver.first_status_started.wait(), 1)
        await self.application.dispatch(PanelClosed())
        await self.application.dispatch(PanelOpened())
        BlockingStatusDriver.release_first_status.set()
        await first_open

        await self.application.dispatch(PanelClosed())
        await self.application.close()

        self.assertEqual(len(BlockingStatusDriver.watch_callbacks), 1)
        self.assertEqual(BlockingStatusDriver.unsubscribe_count, 1)

    async def test_status_started_before_push_keeps_pushed_profile_volume(self):
        self.save_settings()

        class BlockingPollDriver(PushMemoryDriver):
            block_next_status = False
            status_started = asyncio.Event()
            release_status = asyncio.Event()

            async def status(self):
                if type(self).block_next_status:
                    type(self).block_next_status = False
                    type(self).status_started.set()
                    await type(self).release_status.wait()
                    return Status(volume=100, muted=False, power=True, mode="00")
                return Status(volume=100, muted=False, power=True, mode="00")

        BlockingPollDriver.block_next_status = False
        BlockingPollDriver.status_started = asyncio.Event()
        BlockingPollDriver.release_status = asyncio.Event()
        BlockingPollDriver.watch_callbacks = []
        BlockingPollDriver.unsubscribe_count = 0
        published = asyncio.Queue()
        self.application.registry = [BlockingPollDriver]
        self.application.publish = published.put_nowait

        await self.application.dispatch(PanelOpened())
        await self.application.dispatch(SetCurrentGame(81, "Push race"))
        await self.application.dispatch(RememberForGame("volume", True))
        BlockingPollDriver.block_next_status = True
        stale_poll = asyncio.create_task(self.application.snapshot())
        await asyncio.wait_for(BlockingPollDriver.status_started.wait(), 1)

        BlockingPollDriver.watch_callbacks[-1](Status(volume=111))
        pushed_snapshot = await asyncio.wait_for(published.get(), 1)
        BlockingPollDriver.release_status.set()
        completed_poll = await stale_poll

        self.assertEqual(pushed_snapshot["receiver"]["volume"]["raw"], 111)
        self.assertEqual(completed_poll["receiver"]["volume"]["raw"], 111)
        self.assertGreater(completed_poll["revision"], pushed_snapshot["revision"])
        self.assertEqual(self.store.load()["games"]["81"]["volume"], 111)
        await self.application.close()

    async def test_dispatch_drops_command_result_after_receiver_changes(self):
        self.save_settings()

        class BlockingSnapshotDriver(MemoryDriver):
            mode_state_started = asyncio.Event()
            release_mode_state = asyncio.Event()

            async def mode_state(self, status):
                type(self).mode_state_started.set()
                await type(self).release_mode_state.wait()
                return await super().mode_state(status)

        class PercentDriver(MemoryDriver):
            key = "percent"
            label = "Percent Receiver"
            scale = VolumeScale(
                min=0, max=100, unit="%", zero=0, steps_per_unit=1,
                default_cap=100,
            )

        BlockingSnapshotDriver.mode_state_started = asyncio.Event()
        BlockingSnapshotDriver.release_mode_state = asyncio.Event()
        self.application.registry = [BlockingSnapshotDriver, PercentDriver]

        command = asyncio.create_task(self.application.dispatch(SetVolume(-32)))
        await asyncio.wait_for(BlockingSnapshotDriver.mode_state_started.wait(), 1)
        await self.application.dispatch(ConfigureReceiver("percent", {"host": "other"}))
        BlockingSnapshotDriver.release_mode_state.set()
        outcome = await command

        self.assertFalse(outcome["ok"])
        self.assertIn("Receiver changed", outcome["error"])
        self.assertIsNone(outcome["snapshot"]["receiver"]["volume"])

    async def test_panel_watch_stays_on_polling_for_driver_without_push(self):
        self.save_settings()
        published = []
        self.application.publish = published.append

        opened = await self.application.dispatch(PanelOpened())

        self.assertFalse(opened["snapshot"]["push"])
        self.assertEqual(published, [])
        closed = await self.application.dispatch(PanelClosed())
        self.assertFalse(closed["snapshot"]["push"])

    async def test_snapshot_and_display_intents_cross_the_application_interface(self):
        self.save_settings()

        before = await self.application.snapshot()
        self.assertEqual(before["receiver"]["volume"]["raw"], 100)
        self.assertEqual(before["receiver"]["volume"]["display"], -32)
        self.assertEqual(before["scale"]["step_display"], 0.5)
        self.assertEqual(before["modes"]["current"], {"code": "00", "label": "Stereo"})
        self.assertEqual(
            before["modes"]["selectable"],
            [{"code": "00", "label": "Stereo"}, {"code": "11", "label": "Direct"}],
        )

        outcome = await self.application.dispatch(SetVolume(-32.25))

        self.assertTrue(outcome["ok"])
        self.assertEqual(outcome["snapshot"]["receiver"]["volume"]["raw"], 99)
        self.assertEqual(outcome["snapshot"]["receiver"]["volume"]["display"], -32.5)
        caps = outcome["snapshot"]["caps"]
        self.assertEqual(caps["cap_display"], -30)
        self.assertEqual(caps["effective_max_display"], -30)

    async def test_incomplete_property_capability_drivers_return_configuration_errors(self):
        self.save_settings()
        for driver_class in (HomeAssistantDriver, YamahaDriver, SonyDriver):
            with self.subTest(driver=driver_class.key):
                settings = self.store.load()
                settings["receiver"]["driver"] = driver_class.key
                settings["receiver"]["config"] = {}
                settings["receiver"]["id"] = None
                self.store.save(settings)
                self.application.registry = [driver_class]
                self.application._active_driver = None

                snapshot = await self.application.snapshot()

                self.assertFalse(snapshot["connection"]["configured"])
                self.assertTrue(snapshot.get("error"))
                self.assertEqual(snapshot["capabilities"], [])
                self.assertFalse(snapshot["sleep_wake"]["supports_power"])

    async def test_snapshot_keeps_unknown_current_mode_displayable_but_unselectable(self):
        class UnknownModeDriver(MemoryDriver):
            @classmethod
            def mode_label(cls, code):
                return f"Unlisted {code}"

            async def status(self):
                return Status(volume=100, muted=False, power=True, mode="99")

        self.client.registry = [UnknownModeDriver]
        self.save_settings(
            {
                "version": 4,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                },
                "cap": None,
                "late_cap": None,
                "late": {"active": False},
                "games": {},
            }
        )

        snapshot = await self.application.snapshot()

        self.assertEqual(
            snapshot["modes"]["current"],
            {"code": "99", "label": "Unlisted 99"},
        )
        self.assertNotIn(
            "99", [item["code"] for item in snapshot["modes"]["selectable"]]
        )

    async def test_cap_clamping_late_night_restore_and_state_contract(self):
        self.save_settings()
        state = await self.client.get_state()
        self.assertTrue(state["ok"])
        self.assertEqual(state["driver"], "memory")
        self.assertEqual(state["driver_label"], "Memory Receiver")
        self.assertEqual(state["scale"]["zero"], 164)
        self.assertIn("power", state["capabilities"])
        self.assertEqual(state["power"], True)
        settings = self.store.load()
        settings["cap"] = 0
        self.store.save(settings)
        self.assertEqual((await self.client.get_state())["cap"], 104)
        self.assertEqual((await self.client.set_volume(180))["volume"], 104)

        await self.client.set_max(150)
        await self.client.set_late_max(70)
        result = await self.client.set_late_night(True)
        self.assertTrue(result["ok"])
        self.assertEqual(MemoryDriver.state.volume, 70)
        self.assertEqual(self.store.load()["late"], {"active": True, "prev_volume": 104})
        await self.client.set_late_night(False)
        self.assertEqual(MemoryDriver.state.volume, 104)
        self.assertEqual(self.store.load()["late"], {"active": False})

    async def test_steps_scale_defaults_are_fractions_of_its_range(self):
        class StepsDriver(Driver):
            key = "steps"
            label = "Steps Receiver"
            capabilities = frozenset({VOLUME})
            scale = VolumeScale(min=10, max=90, unit="steps")

            async def status(self):
                return Status(volume=50)

            async def set_volume(self, raw):
                return raw

        self.client.registry = [StepsDriver]
        self.save_settings(
            {
                "version": 2,
                "receiver": {
                    "driver": "steps",
                    "config": {"host": "receiver"},
                    "id": "steps-id",
                },
                "cap": None,
                "late_cap": None,
                "late": {"active": False},
                "games": {},
            }
        )

        state = await self.client.get_state()

        self.assertEqual(state["scale"]["unit"], "steps")
        self.assertEqual(state["scale"]["default_cap"], 42)
        self.assertEqual(state["cap"], 42)
        self.assertEqual(state["late_cap"], 26)

    async def test_late_night_restore_respects_a_lowered_normal_cap(self):
        self.save_settings()
        await self.client.get_state()
        await self.client.set_max(100)
        await self.client.set_late_max(70)
        await self.client.set_late_night(True)
        await self.client.set_max(60)

        result = await self.client.set_late_night(False)

        self.assertTrue(result["ok"])
        self.assertEqual(MemoryDriver.state.volume, 60)

    async def test_caps_and_late_night_do_not_carry_to_a_different_receiver(self):
        class PercentDriver(Driver):
            key = "percent"
            label = "Percent Receiver"
            scale = VolumeScale(
                min=0, max=100, unit="%", zero=0, steps_per_unit=1, default_cap=60
            )
            capabilities = frozenset({VOLUME})

            def __init__(self, config):
                super().__init__(config)
                self.volume = 10

            async def status(self):
                return Status(volume=self.volume)

            async def set_volume(self, raw):
                self.volume = raw
                return raw

        self.client.registry = [MemoryDriver, PercentDriver]
        self.save_settings(
            {
                "version": 2,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "old-receiver"},
                    "id": "old-id",
                },
                "cap": 100,
                "late_cap": 70,
                "late": {"active": True, "prev_volume": 50},
                "games": {},
            }
        )

        result = await self.client.configure("percent", {"host": "new-receiver"})
        self.assertTrue(result["ok"])
        state = await self.client.get_state()

        self.assertEqual(state["cap"], 60)
        self.assertEqual(state["late_cap"], 20)
        self.assertFalse(state["late"])
        self.assertEqual((await self.client.set_volume(100))["volume"], 60)

    async def test_resaving_same_receiver_keeps_caps_and_late_night_restore(self):
        self.save_settings()
        await self.client.get_state()
        await self.client.set_max(50)
        await self.client.set_late_max(40)
        await self.client.set_late_night(True)
        self.assertEqual(MemoryDriver.state.volume, 40)

        result = await self.client.configure("memory", {"host": "receiver"})
        settings = self.store.load()

        self.assertTrue(result["ok"])
        self.assertEqual(settings["cap"], 50)
        self.assertEqual(settings["late_cap"], 40)
        self.assertEqual(settings["late"], {"active": True, "prev_volume": 100})

    async def test_driver_failover_metadata_does_not_replace_receiver_binding(self):
        class FailoverDriver(Driver):
            key = "failover"
            label = "Failover Receiver"
            capabilities = frozenset({VOLUME})
            scale = VolumeScale(min=0, max=100, unit="%", default_cap=100)

            async def status(self):
                self.config.update({"transport": "http", "http_port": 8080})
                return Status(volume=55)

        self.client.registry = [FailoverDriver]
        self.save_settings(
            {
                "version": 2,
                "receiver": {
                    "driver": "failover",
                    "config": {"host": "receiver"},
                    "id": None,
                },
                "cap": 80,
                "late_cap": 40,
                "late": {"active": True, "prev_volume": 65},
                "games": {},
            }
        )

        state = await self.client.get_state()
        settings = self.store.load()

        self.assertTrue(state["ok"])
        self.assertEqual(settings["receiver"]["config"]["transport"], "http")
        self.assertEqual(state["cap"], 80)
        self.assertEqual(state["late_cap"], 40)
        self.assertTrue(state["late"])
        self.assertEqual(settings["late"]["prev_volume"], 65)

    async def test_homeassistant_identity_change_replaces_receiver_binding(self):
        class HomeAssistantLikeDriver(Driver):
            key = "ha_like"
            label = "Home Assistant-like Receiver"
            identity_keys = ("url", "entity_id")
            config_fields = ()
            capabilities = frozenset({VOLUME})
            scale = VolumeScale(min=0, max=100, unit="%", default_cap=60)

            async def status(self):
                return Status(volume=50)

        self.client.registry = [HomeAssistantLikeDriver]
        self.save_settings(
            {
                "version": 2,
                "receiver": {
                    "driver": "ha_like",
                    "config": {
                        "url": "http://homeassistant.local:8123",
                        "entity_id": "media_player.living_room",
                    },
                    "id": None,
                },
                "cap": 80,
                "late_cap": 40,
                "late": {"active": True, "prev_volume": 65},
                "games": {},
            }
        )
        await self.client.get_state()

        result = await self.client.configure(
            "ha_like", {"entity_id": "media_player.bedroom"}
        )
        settings = self.store.load()

        self.assertTrue(result["ok"])
        self.assertIsNone(settings["cap"])
        self.assertIsNone(settings["late_cap"])
        self.assertEqual(settings["late"], {"active": False})

    async def test_legacy_config_hash_migrates_without_resetting_receiver_state(self):
        class LegacyDriver(Driver):
            key = "legacy"
            label = "Legacy Receiver"
            config_fields = ()
            capabilities = frozenset({VOLUME})
            scale = VolumeScale(min=0, max=100, unit="%", default_cap=100)

            async def status(self):
                return Status(volume=55)

        self.client.registry = [LegacyDriver]
        legacy_binding = {
            "driver": "legacy",
            "config_hash": "f8fca4025c3fcc1e8f60ecc7035093a33e21656184128c532f94dbd2753b7672",
        }
        self.save_settings(
            {
                "version": 2,
                "receiver": {
                    "driver": "legacy",
                    "config": {
                        "host": "receiver",
                        "transport": "http",
                        "http_port": 8080,
                    },
                    "id": None,
                },
                "cap": 80,
                "cap_receiver": legacy_binding,
                "late_cap": 40,
                "late_cap_receiver": legacy_binding,
                "late": {"active": True, "prev_volume": 65},
                "late_receiver": legacy_binding,
                "games": {},
            }
        )

        state = await self.client.get_state()
        settings = self.store.load()

        self.assertEqual(state["cap"], 80)
        self.assertEqual(state["late_cap"], 40)
        self.assertTrue(state["late"])
        self.assertEqual(settings["late"]["prev_volume"], 65)
        self.assertEqual(
            settings["cap_receiver"],
            {
                "driver": "legacy",
                "config_hash": "97240f857488c3f87ff7c4624cbd843d92532ae32a25dc3b0518a7dacdbc8fc6",
            },
        )
        self.assertEqual(
            settings["late_cap_receiver"], settings["cap_receiver"]
        )
        self.assertEqual(settings["late_receiver"], settings["cap_receiver"])

    async def test_auto_configure_rebinds_state_when_same_host_has_a_new_receiver_id(self):
        old_binding = {"driver": "memory", "id": "STABLE-ID"}
        self.save_settings(
            {
                "version": 2,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                },
                "cap": 50,
                "cap_receiver": old_binding,
                "late_cap": 40,
                "late_cap_receiver": old_binding,
                "late": {"active": True, "prev_volume": 80},
                "late_receiver": old_binding,
                "games": {},
            }
        )

        result = await self.client.configure("auto", {"host": "receiver"})

        self.assertTrue(result["ok"])
        settings = self.store.load()
        self.assertEqual(settings["receiver"]["id"], "NEW-ID")
        self.assertIsNone(settings["cap"])
        self.assertIsNone(settings["late_cap"])
        self.assertEqual(settings["late"], {"active": False})

        MemoryDriver.fail_hosts = {"receiver"}
        MemoryDriver.discovered = [
            Found(
                driver="memory",
                model="Old Receiver",
                id="stable-id",
                host="old-receiver",
                config={"host": "old-receiver"},
            ),
            Found(
                driver="memory",
                model="New Receiver",
                id="new-id",
                host="new-receiver",
                config={"host": "new-receiver"},
            ),
        ]
        state = await self.client.get_state()

        self.assertTrue(state["ok"], state)
        self.assertEqual(self.store.load()["receiver"]["config"]["host"], "new-receiver")
        self.assertEqual(state["cap"], VolumePolicy.default_cap(MemoryDriver.scale))

    async def test_auto_configure_updates_receiver_id_after_concurrent_resolution(self):
        probe_started = asyncio.Event()
        release_probe = asyncio.Event()

        class ConcurrentProbeDriver(Driver):
            key = "concurrent_probe"
            label = "Concurrent Probe"
            capabilities = frozenset({VOLUME})
            scale = VolumeScale(min=0, max=100, unit="%", default_cap=60)
            probe_calls = 0

            async def status(self):
                return Status(volume=40)

            @classmethod
            async def probe(cls, config):
                cls.probe_calls += 1
                if cls.probe_calls == 1:
                    probe_started.set()
                    await release_probe.wait()
                return Found(
                    driver=cls.key,
                    model=cls.label,
                    id="new-id",
                    host=config["host"],
                    config=dict(config),
                )

        ConcurrentProbeDriver.probe_calls = 0
        self.client.registry = [ConcurrentProbeDriver]
        old_binding = {"driver": "concurrent_probe", "id": "OLD-ID"}
        self.save_settings(
            {
                "version": 2,
                "receiver": {
                    "driver": "concurrent_probe",
                    "config": {"host": "receiver"},
                    "id": "old-id",
                },
                "cap": 30,
                "cap_receiver": old_binding,
                "late_cap": 20,
                "late_cap_receiver": old_binding,
                "late": {"active": False},
                "games": {},
            }
        )
        configuring = asyncio.create_task(
            self.client.configure("auto", {"host": "receiver"})
        )
        await probe_started.wait()

        state = await self.client.get_state()
        release_probe.set()
        result = await configuring

        self.assertTrue(state["ok"], state)
        self.assertTrue(result["ok"], result)
        settings = self.store.load()
        self.assertEqual(settings["receiver"]["id"], "NEW-ID")
        self.assertIsNone(settings["cap"])
        self.assertIsNone(settings["late_cap"])

    async def test_switching_a_to_b_to_a_resets_caps_to_each_receivers_defaults(self):
        class PercentDriver(Driver):
            key = "percent"
            label = "Percent Receiver"
            scale = VolumeScale(
                min=0, max=100, unit="%", zero=0, steps_per_unit=1, default_cap=60
            )
            capabilities = frozenset({VOLUME})

            async def status(self):
                return Status(volume=10)

            async def set_volume(self, raw):
                return raw

        self.client.registry = [MemoryDriver, PercentDriver]
        self.save_settings(
            {
                "version": 2,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver-a"},
                    "id": "receiver-a-id",
                },
                "cap": None,
                "late_cap": None,
                "late": {"active": False},
                "games": {},
            }
        )
        await self.client.set_max(50)
        await self.client.set_late_max(40)
        await self.client.set_late_night(True)

        MemoryDriver.discovered = [
            Found(
                driver="memory",
                model="Memory Receiver",
                id="receiver-a-id",
                host="receiver-a",
                config={"host": "receiver-a"},
            ),
            Found(
                driver="percent",
                model="Percent Receiver",
                id="receiver-b-id",
                host="receiver-b",
                config={"host": "receiver-b"},
            ),
        ]
        await self.client.discover()
        await self.client.select_receiver("receiver-b", "receiver-b-id")
        state_b = await self.client.get_state()
        self.assertEqual(state_b["cap"], 60)
        self.assertEqual(state_b["late_cap"], 20)
        self.assertFalse(state_b["late"])

        await self.client.select_receiver("receiver-a", "receiver-a-id")
        state_a = await self.client.get_state()
        self.assertEqual(state_a["cap"], 104)
        self.assertEqual(state_a["late_cap"], 64)
        self.assertFalse(state_a["late"])

    async def test_late_night_requires_a_known_volume(self):
        self.save_settings()
        MemoryDriver.state = Status(volume=None, muted=None, power=False, mode=None)

        result = await self.client.set_late_night(True)

        self.assertEqual(result, {"ok": False, "error": "Turn the receiver on first"})
        self.assertEqual(self.store.load()["late"], {"active": False})

    async def test_per_game_volume_mode_and_combined_opt_in(self):
        self.save_settings()
        await self.client.set_current_game(11, "Volume only")
        self.assertTrue((await self.client.set_game_remember("volume", True))["ok"])
        profile = self.store.load()["games"]["11"]
        self.assertEqual(profile["volume"], 100)
        self.assertNotIn("mode", profile)

        await self.client.set_current_game(12, "Mode only")
        self.assertTrue((await self.client.set_game_remember("mode", True))["ok"])
        profile = self.store.load()["games"]["12"]
        self.assertEqual(profile["mode"], "00")
        self.assertNotIn("volume", profile)

        await self.client.set_current_game(13, "Both")
        await self.client.set_game_remember("volume", True)
        await self.client.set_game_remember("mode", True)
        profile = self.store.load()["games"]["13"]
        self.assertEqual((profile["volume"], profile["mode"]), (100, "00"))
        self.assertEqual(profile["driver"], "memory")

    async def test_game_exit_restores_global_profile_for_each_remembered_setting(self):
        cases = (
            (31, {"volume": 70}, (70, "00")),
            (32, {"mode": "11"}, (100, "11")),
            (33, {"volume": 70, "mode": "11"}, (70, "11")),
        )
        for appid, saved, applied in cases:
            with self.subTest(appid=appid):
                self.save_settings(
                    {
                        "version": 2,
                        "receiver": {
                            "driver": "memory",
                            "config": {"host": "receiver"},
                            "id": "stable-id",
                        },
                        "cap": 150,
                        "late_cap": None,
                        "late": {"active": False},
                        "games": {
                            str(appid): {
                                "name": "Profile game",
                                "driver": "memory",
                                **saved,
                            }
                        },
                    }
                )
                MemoryDriver.state = Status(100, False, True, "00")
                self.clock.value += 7
                await self.application.snapshot()

                started = await self.application.dispatch(
                    GameStarted(appid, "Profile game")
                )

                self.assertTrue(started["ok"])
                self.assertEqual(
                    (MemoryDriver.state.volume, MemoryDriver.state.mode), applied
                )
                self.assertIsNotNone(self.store.load()["game_session"])

                stopped = await self.application.dispatch(GameStopped(appid))

                self.assertTrue(stopped["ok"])
                self.assertEqual(
                    (MemoryDriver.state.volume, MemoryDriver.state.mode),
                    (100, "00"),
                )
                self.assertIsNone(self.store.load()["game_session"])

    async def test_new_game_waits_for_previous_game_restore_to_finish(self):
        restore_started = asyncio.Event()
        release_restore = asyncio.Event()

        class BlockingRestoreDriver(MemoryDriver):
            async def set_volume(self, raw):
                if raw == 100:
                    restore_started.set()
                    await release_restore.wait()
                return await super().set_volume(raw)

        self.application.registry = [BlockingRestoreDriver]
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "301": {"name": "Game A", "driver": "memory", "volume": 70},
                    "302": {"name": "Game B", "driver": "memory", "volume": 80},
                },
            }
        )
        MemoryDriver.state = Status(100, False, True, "00")
        await self.application.snapshot()
        await self.application.dispatch(GameStarted(301, "Game A"))

        stopping = asyncio.create_task(self.application.dispatch(GameStopped(301)))
        await asyncio.wait_for(restore_started.wait(), 1)
        starting = asyncio.create_task(self.application.dispatch(GameStarted(302, "Game B")))
        await asyncio.sleep(0)
        release_restore.set()
        await asyncio.gather(stopping, starting)

        self.assertEqual(MemoryDriver.state.volume, 80)

    async def test_pre_exit_poll_cannot_overwrite_global_after_session_clears(self):
        status_started = asyncio.Event()
        release_status = asyncio.Event()

        class BlockingPollDriver(MemoryDriver):
            block_next_status = False

            async def status(self):
                if type(self).block_next_status:
                    type(self).block_next_status = False
                    status_started.set()
                    await release_status.wait()
                    return Status(140, False, True, "00")
                return await super().status()

        self.application.registry = [BlockingPollDriver]
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "303": {"name": "Game A", "driver": "memory", "volume": 70},
                },
            }
        )
        MemoryDriver.state = Status(100, False, True, "00")
        await self.application.snapshot()
        await self.application.dispatch(GameStarted(303, "Game A"))
        BlockingPollDriver.block_next_status = True
        poll = asyncio.create_task(self.application.snapshot())
        await asyncio.wait_for(status_started.wait(), 1)

        await self.application.dispatch(GameStopped(303))
        self.assertIsNone(self.store.load()["game_session"])
        release_status.set()
        await poll

        global_profile = next(iter(self.store.load()["global_profiles"].values()))
        self.assertEqual(global_profile["volume"], 100)

    async def test_setter_snapshot_does_not_save_cached_pre_transition_volume(self):
        status_started = asyncio.Event()
        release_status = asyncio.Event()

        class BlockingPollDriver(MemoryDriver):
            block_next_status = False

            async def status(self):
                if type(self).block_next_status:
                    type(self).block_next_status = False
                    status_started.set()
                    await release_status.wait()
                    return Status(140, False, True, "00")
                return await super().status()

        self.application.registry = [BlockingPollDriver]
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "317": {"name": "Cached status", "driver": "memory", "volume": 70},
                },
            }
        )
        MemoryDriver.state = Status(100, False, True, "00")
        await self.application.dispatch(SetCurrentGame(0, ""))
        await self.application.snapshot()
        await self.application.dispatch(GameStarted(317, "Cached status"))

        BlockingPollDriver.block_next_status = True
        poll = asyncio.create_task(self.application.snapshot())
        await asyncio.wait_for(status_started.wait(), 1)
        await self.application.dispatch(GameStopped(317))
        release_status.set()
        await poll

        self.clock.value += 7
        await self.application.dispatch(SetMute(True))

        global_profile = next(iter(self.store.load()["global_profiles"].values()))
        self.assertEqual(global_profile["volume"], 100)

    async def test_game_launch_suppresses_saves_before_profile_apply_finishes(self):
        launch_status_started = asyncio.Event()
        release_launch_status = asyncio.Event()
        snapshot_status_started = asyncio.Event()
        release_snapshot_status = asyncio.Event()

        class BlockingLaunchDriver(MemoryDriver):
            status_calls = 0

            async def status(self):
                type(self).status_calls += 1
                if type(self).status_calls == 1:
                    launch_status_started.set()
                    await release_launch_status.wait()
                elif type(self).status_calls == 2:
                    snapshot_status_started.set()
                    await release_snapshot_status.wait()
                return Status(100, False, True, "00")

        BlockingLaunchDriver.status_calls = 0
        self.application.registry = [BlockingLaunchDriver]
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "304": {"name": "Game A", "driver": "memory", "volume": 70},
                },
            }
        )
        MemoryDriver.state = Status(100, False, True, "00")

        launch = asyncio.create_task(
            self.application.dispatch(GameStarted(304, "Game A"))
        )
        await asyncio.wait_for(launch_status_started.wait(), 1)
        poll = asyncio.create_task(self.application.snapshot())
        await asyncio.wait_for(snapshot_status_started.wait(), 1)
        release_launch_status.set()
        await launch
        self.clock.value += 7
        release_snapshot_status.set()
        await poll

        self.assertEqual(MemoryDriver.state.volume, 70)
        self.assertEqual(self.store.load()["games"]["304"]["volume"], 70)

    async def test_changes_during_game_update_the_active_profile_only(self):
        self.save_settings(
            {
                "version": 2,
                "receiver": {"driver": "memory", "config": {"host": "receiver"}},
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "34": {
                        "name": "Active profile",
                        "driver": "memory",
                        "volume": 80,
                    }
                },
            }
        )
        await self.application.snapshot()
        await self.application.dispatch(GameStarted(34, "Active profile"))
        self.clock.value += 7

        await self.client.set_volume(90)
        MemoryDriver.state.mode = "11"
        await self.application.snapshot()

        saved = self.store.load()
        global_profile = next(iter(saved["global_profiles"].values()))
        self.assertEqual(saved["games"]["34"]["volume"], 90)
        self.assertEqual(global_profile["volume"], 100)
        self.assertEqual(global_profile["mode"], "11")

    async def test_initial_status_does_not_seed_global_with_running_game_overrides(self):
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "308": {
                        "name": "Already running",
                        "driver": "memory",
                        "volume": 70,
                        "mode": "00",
                    }
                },
                "game_session": {
                    "appid": 308,
                    "driver": "memory",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                    "volume": True,
                    "mode": True,
                    "restore_volume": False,
                    "restore_mode": False,
                },
            }
        )
        MemoryDriver.state = Status(140, False, True, "11")

        await self.application.snapshot()

        saved = self.store.load()
        self.assertEqual(saved["global_profiles"], {})

    async def test_unsynchronized_migrated_game_status_does_not_seed_global(self):
        self.save_settings(
            {
                "version": 4,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "318": {
                        "name": "Already running",
                        "driver": "memory",
                        "volume": 70,
                        "mode": "11",
                    }
                },
            }
        )
        MemoryDriver.state = Status(140, False, True, "11")

        await self.application.snapshot()

        self.assertEqual(self.store.load()["global_profiles"], {})

    async def test_game_launch_seeds_global_from_preapply_status(self):
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "314": {
                        "name": "First game status",
                        "driver": "memory",
                        "volume": 70,
                        "mode": "00",
                    }
                },
            }
        )
        MemoryDriver.state = Status(140, False, True, "11")

        await self.application.dispatch(GameStarted(314, "First game status"))

        global_profile = next(iter(self.store.load()["global_profiles"].values()))
        self.assertEqual(global_profile["volume"], 140)
        self.assertEqual(global_profile["mode"], "11")

    async def test_cold_start_launch_seeds_global_before_applying_game_profile(self):
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "319": {
                        "name": "Cold launch",
                        "driver": "memory",
                        "volume": 70,
                    }
                },
            }
        )
        MemoryDriver.state = Status(100, False, True, "00")

        await self.application.dispatch(GameStarted(319, "Cold launch"))

        global_profile = next(iter(self.store.load()["global_profiles"].values()))
        self.assertEqual(global_profile["volume"], 100)
        self.assertEqual(MemoryDriver.state.volume, 70)
        await self.application.dispatch(GameStopped(319))
        self.assertEqual(MemoryDriver.state.volume, 100)

    async def test_fresh_post_exit_status_updates_global_immediately(self):
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "320": {"name": "Post-exit remote", "driver": "memory", "volume": 70},
                    "326": {"name": "Following game", "driver": "memory", "volume": 80},
                },
            }
        )
        MemoryDriver.state = Status(100, False, True, "00")
        await self.application.dispatch(SetCurrentGame(0, ""))
        await self.application.snapshot()
        await self.application.dispatch(GameStarted(320, "Post-exit remote"))
        await self.application.dispatch(GameStopped(320))
        MemoryDriver.state.volume = 60

        await self.application.snapshot()

        global_profile = next(iter(self.store.load()["global_profiles"].values()))
        self.assertEqual(global_profile["volume"], 60)
        await self.application.dispatch(GameStarted(326, "Following game"))
        await self.application.dispatch(GameStopped(326))
        self.assertEqual(MemoryDriver.state.volume, 60)

    async def test_remembering_mode_does_not_seed_existing_game_volume_globally(self):
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "315": {
                        "name": "Volume-only game",
                        "driver": "memory",
                        "volume": 70,
                    }
                },
            }
        )
        MemoryDriver.state = Status(140, False, True, "11")
        await self.application.dispatch(GameStarted(315, "Volume-only game"))
        await self.application.dispatch(RememberForGame("mode", True))

        global_profile = next(iter(self.store.load()["global_profiles"].values()))
        self.assertEqual(global_profile.get("volume"), 140)
        self.assertEqual(global_profile.get("mode"), "11")

    async def test_global_profile_tracks_control_and_remote_changes_outside_games(self):
        self.save_settings()
        await self.application.dispatch(SetCurrentGame(0, ""))
        await self.application.snapshot()

        await self.client.set_volume(82)
        MemoryDriver.state.volume = 75
        MemoryDriver.state.mode = "11"
        await self.application.snapshot()

        global_profile = next(iter(self.store.load()["global_profiles"].values()))
        self.assertEqual(global_profile["volume"], 75)
        self.assertEqual(global_profile["mode"], "11")

    async def test_late_night_restore_uses_cap_without_writing_late_volume(self):
        self.save_settings(
            {
                "version": 2,
                "receiver": {"driver": "memory", "config": {"host": "receiver"}},
                "cap": 150,
                "late_cap": 60,
                "late": {"active": True, "prev_volume": 120},
                "games": {
                    "35": {
                        "name": "Late profile",
                        "driver": "memory",
                        "volume": 80,
                    }
                },
            }
        )
        MemoryDriver.state = Status(60, False, True, "00")

        await self.application.snapshot()
        await self.application.dispatch(GameStarted(35, "Late profile"))
        self.assertEqual(MemoryDriver.state.volume, 60)
        await self.application.dispatch(GameStopped(35))

        saved = self.store.load()
        global_profile = next(iter(saved["global_profiles"].values()))
        self.assertEqual(MemoryDriver.state.volume, 60)
        self.assertEqual(global_profile["volume"], 120)
        self.assertEqual(saved["games"]["35"]["volume"], 80)

    async def test_game_exit_updates_late_night_restore_to_global_volume(self):
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": 60,
                "late": {"active": False},
                "games": {
                    "305": {"name": "Late game", "driver": "memory", "volume": 70},
                },
            }
        )
        MemoryDriver.state = Status(140, False, True, "00")
        await self.application.snapshot()
        await self.application.dispatch(GameStarted(305, "Late game"))
        await self.application.dispatch(SetLateNight(True))

        await self.application.dispatch(GameStopped(305))
        self.clock.value += 7
        await self.application.dispatch(SetLateNight(False))

        global_profile = next(iter(self.store.load()["global_profiles"].values()))
        self.assertEqual(MemoryDriver.state.volume, 140)
        self.assertEqual(global_profile["volume"], 140)

    async def test_game_handoff_restores_previous_overrides_before_new_profile(self):
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "306": {
                        "name": "Game A",
                        "driver": "memory",
                        "volume": 70,
                        "mode": "11",
                    },
                    "307": {
                        "name": "Game B",
                        "driver": "memory",
                        "volume": 80,
                    },
                },
            }
        )
        MemoryDriver.state = Status(100, False, True, "00")

        await self.application.snapshot()
        await self.application.dispatch(GameStarted(306, "Game A"))
        await self.application.dispatch(GameStarted(307, "Game B"))

        self.assertEqual(
            (MemoryDriver.state.volume, MemoryDriver.state.mode), (80, "00")
        )

    async def test_failed_handoff_restore_stays_pending_while_next_game_applies(self):
        class ModeRestoreFailureDriver(MemoryDriver):
            fail_global_mode_restore = False

            async def set_volume(self, raw):
                if type(self).fail_global_mode_restore and raw == 100:
                    raise DriverError("volume restore unavailable")
                return await super().set_volume(raw)

            async def set_mode(self, code):
                if type(self).fail_global_mode_restore and code == "00":
                    raise DriverError("mode restore unavailable")
                return await super().set_mode(code)

        self.application.registry = [ModeRestoreFailureDriver]
        self.application.wall_clock = self.clock
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "321": {
                        "name": "Game A",
                        "driver": "memory",
                        "volume": 70,
                        "mode": "11",
                    },
                    "322": {"name": "Game B", "driver": "memory", "volume": 80},
                },
            }
        )
        MemoryDriver.state = Status(100, False, True, "00")
        await self.application.dispatch(SetCurrentGame(0, ""))
        await self.application.snapshot()
        await self.application.dispatch(GameStarted(321, "Game A"))
        ModeRestoreFailureDriver.fail_global_mode_restore = True

        await self.application.dispatch(GameStarted(322, "Game B"))

        saved = self.store.load()
        self.assertEqual(MemoryDriver.state.volume, 80)
        self.assertEqual(saved["game_session"]["appid"], 322)
        self.assertEqual(len(saved["pending_game_restores"]), 1)
        self.assertTrue(saved["pending_game_restores"][0]["restore_mode"])
        self.assertFalse(saved["pending_game_restores"][0]["restore_volume"])
        self.assertEqual(saved["pending_game_restores"][0]["restore_attempts"], 1)
        self.assertEqual(
            saved["pending_game_restores"][0]["restore_next_attempt_at"],
            self.clock.value + 2,
        )

        ModeRestoreFailureDriver.fail_global_mode_restore = False
        self.clock.value += 2
        await self.application.snapshot()

        saved = self.store.load()
        self.assertEqual((MemoryDriver.state.volume, MemoryDriver.state.mode), (80, "00"))
        self.assertEqual(saved["game_session"]["appid"], 322)
        self.assertEqual(saved["pending_game_restores"], [])

    async def test_remember_on_cancels_only_same_setting_queued_restore(self):
        class ModeRestoreFailureDriver(MemoryDriver):
            fail_global_mode_restore = False

            async def set_volume(self, raw):
                if type(self).fail_global_mode_restore and raw == 100:
                    raise DriverError("volume restore unavailable")
                return await super().set_volume(raw)

            async def set_mode(self, code):
                if type(self).fail_global_mode_restore and code == "00":
                    raise DriverError("mode restore unavailable")
                return await super().set_mode(code)

        self.application.registry = [ModeRestoreFailureDriver]
        self.application.wall_clock = self.clock
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "327": {
                        "name": "Previous game",
                        "driver": "memory",
                        "volume": 70,
                        "mode": "11",
                    },
                },
            }
        )
        MemoryDriver.state = Status(100, False, True, "00")
        await self.application.dispatch(SetCurrentGame(0, ""))
        await self.application.snapshot()
        await self.application.dispatch(GameStarted(327, "Previous game"))
        ModeRestoreFailureDriver.fail_global_mode_restore = True
        await self.application.dispatch(GameStarted(328, "New game"))
        self.assertEqual(len(self.store.load()["pending_game_restores"]), 1)
        self.assertTrue(
            self.store.load()["pending_game_restores"][0]["restore_volume"]
        )
        self.assertTrue(
            self.store.load()["pending_game_restores"][0]["restore_mode"]
        )

        ModeRestoreFailureDriver.fail_global_mode_restore = False
        await self.application.dispatch(RememberForGame("mode", True))
        self.assertEqual(self.store.load()["games"]["328"]["mode"], "11")
        pending = self.store.load()["pending_game_restores"]
        self.assertTrue(pending[0]["restore_volume"])
        self.assertFalse(pending[0]["restore_mode"])
        self.clock.value += 2
        await self.application.snapshot()

        saved = self.store.load()
        self.assertEqual(MemoryDriver.state.mode, "11")
        self.assertEqual(MemoryDriver.state.volume, 100)
        self.assertEqual(saved["games"]["328"]["mode"], "11")
        self.assertEqual(saved["pending_game_restores"], [])

    async def test_new_game_profile_cancels_older_queued_restore_for_same_setting(self):
        class ModeRestoreFailureDriver(MemoryDriver):
            fail_global_mode_restore = False

            async def set_mode(self, code):
                if type(self).fail_global_mode_restore and code == "00":
                    raise DriverError("mode restore unavailable")
                return await super().set_mode(code)

        self.application.registry = [ModeRestoreFailureDriver]
        self.application.wall_clock = self.clock
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "329": {"name": "Old game", "driver": "memory", "mode": "11"},
                    "330": {"name": "New game", "driver": "memory", "mode": "11"},
                },
            }
        )
        MemoryDriver.state = Status(100, False, True, "00")
        await self.application.dispatch(SetCurrentGame(0, ""))
        await self.application.snapshot()
        await self.application.dispatch(GameStarted(329, "Old game"))
        ModeRestoreFailureDriver.fail_global_mode_restore = True
        await self.application.dispatch(GameStarted(328, "Unprofiled game"))
        self.assertEqual(len(self.store.load()["pending_game_restores"]), 1)

        ModeRestoreFailureDriver.fail_global_mode_restore = False
        await self.application.dispatch(GameStopped(328))
        await self.application.dispatch(GameStarted(330, "New game"))
        self.clock.value += 2
        await self.application.snapshot()

        saved = self.store.load()
        self.assertEqual(MemoryDriver.state.mode, "11")
        self.assertEqual(saved["pending_game_restores"], [])

    async def test_receiver_switch_does_not_restore_another_receivers_global_profile(self):
        self.save_settings(
            {
                "version": 2,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver-a"},
                    "id": "receiver-a-id",
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "36": {
                        "name": "Receiver-bound session",
                        "driver": "memory",
                        "volume": 70,
                    }
                },
            }
        )
        MemoryDriver.state = Status(100, False, True, "00")
        await self.application.snapshot()
        await self.application.dispatch(
            GameStarted(36, "Receiver-bound session")
        )
        self.assertEqual(MemoryDriver.state.volume, 70)

        await self.application.dispatch(
            ConfigureReceiver("memory", {"host": "receiver-b"})
        )
        self.clock.value += 7
        MemoryDriver.state.volume = 45
        await self.application.snapshot()
        await self.application.dispatch(GameStopped(36))

        saved = self.store.load()
        self.assertEqual(MemoryDriver.state.volume, 45)
        self.assertIsNone(saved["game_session"])
        self.assertGreaterEqual(len(saved["global_profiles"]), 2)
        self.assertIn(
            100,
            [profile["volume"] for profile in saved["global_profiles"].values()],
        )
        self.assertIn(
            45,
            [profile["volume"] for profile in saved["global_profiles"].values()],
        )

    async def test_remember_on_and_off_mid_game_keeps_and_restores_global_value(self):
        self.save_settings()
        await self.application.snapshot()
        await self.application.dispatch(SetCurrentGame(37, "Mid-game opt-in"))
        self.clock.value += 7
        MemoryDriver.state.volume = 70
        await self.application.snapshot()

        self.assertTrue(
            (await self.application.dispatch(RememberForGame("volume", True)))["ok"]
        )
        self.assertEqual(self.store.load()["games"]["37"]["volume"], 70)
        self.clock.value += 7
        await self.client.set_volume(90)
        self.assertEqual(self.store.load()["games"]["37"]["volume"], 90)

        result = await self.application.dispatch(RememberForGame("volume", False))

        self.assertTrue(result["ok"])
        self.assertEqual(MemoryDriver.state.volume, 70)
        self.assertNotIn("37", self.store.load()["games"])
        self.assertEqual(
            next(iter(self.store.load()["global_profiles"].values()))["volume"],
            70,
        )

    async def test_remember_mode_off_cancels_the_delayed_game_mode_reapply(self):
        delay_started = asyncio.Event()
        release_delay = asyncio.Event()

        async def blocked_sleep(_seconds):
            delay_started.set()
            await release_delay.wait()

        self.application.sleep = blocked_sleep
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "312": {"name": "Mode game", "driver": "memory", "mode": "11"},
                },
            }
        )
        MemoryDriver.state = Status(100, False, True, "00")
        await self.application.snapshot()
        await self.application.dispatch(GameStarted(312, "Mode game"))
        await asyncio.wait_for(delay_started.wait(), 1)
        delayed = self.application._reapply_task

        await self.application.dispatch(RememberForGame("mode", False))
        release_delay.set()
        if delayed is not None:
            try:
                await delayed
            except asyncio.CancelledError:
                pass

        self.assertEqual(MemoryDriver.state.mode, "00")

    async def test_unchanged_current_game_does_not_invalidate_delayed_mode_reapply(self):
        delay_started = asyncio.Event()
        release_delay = asyncio.Event()

        async def blocked_sleep(_seconds):
            delay_started.set()
            await release_delay.wait()

        self.application.sleep = blocked_sleep
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "323": {"name": "Same game", "driver": "memory", "mode": "11"},
                },
            }
        )
        MemoryDriver.state = Status(100, False, True, "00")
        await self.application.dispatch(SetCurrentGame(0, ""))
        await self.application.snapshot()
        await self.application.dispatch(GameStarted(323, "Same game"))
        delayed = self.application._reapply_task
        await asyncio.wait_for(delay_started.wait(), 1)

        await self.application.dispatch(SetCurrentGame(323, "Same game"))
        MemoryDriver.state.mode = "00"
        release_delay.set()
        if delayed is not None:
            await delayed

        self.assertEqual(MemoryDriver.state.mode, "11")
        await self.application.snapshot()
        self.assertEqual(self.store.load()["games"]["323"]["mode"], "11")

    async def test_global_profile_and_active_game_restore_survive_application_restart(self):
        self.save_settings(
            {
                "version": 2,
                "receiver": {"driver": "memory", "config": {"host": "receiver"}},
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "38": {
                        "name": "Restarted session",
                        "driver": "memory",
                        "volume": 70,
                    }
                },
            }
        )
        MemoryDriver.state = Status(100, False, True, "00")
        await self.application.snapshot()
        await self.application.dispatch(GameStarted(38, "Restarted session"))
        self.assertEqual(MemoryDriver.state.volume, 70)

        restarted = ControlApplication(
            self.repository,
            registry=[MemoryDriver],
            clock=self.clock,
            sleep=self.clock.sleep,
            wall_clock=lambda: 0.0,
            localtime=self.local_time,
        )
        result = await restarted.dispatch(GameStopped(38))

        self.assertTrue(result["ok"])
        self.assertEqual(MemoryDriver.state.volume, 100)
        global_profile = next(iter(self.store.load()["global_profiles"].values()))
        self.assertEqual(global_profile["volume"], 100)
        self.assertIsNone(self.store.load()["game_session"])

    async def test_explicit_no_game_reconciles_persisted_running_session(self):
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "313": {"name": "Exited while unloaded", "driver": "memory", "volume": 70},
                },
            }
        )
        MemoryDriver.state = Status(100, False, True, "00")
        await self.application.snapshot()
        await self.application.dispatch(
            GameStarted(313, "Exited while unloaded")
        )
        self.assertEqual(MemoryDriver.state.volume, 70)

        restarted = ControlApplication(
            self.repository,
            registry=[MemoryDriver],
            clock=self.clock,
            sleep=self.clock.sleep,
            wall_clock=lambda: 0.0,
            localtime=self.local_time,
        )
        await restarted.snapshot()
        self.assertEqual(MemoryDriver.state.volume, 70)
        await restarted.dispatch(SetCurrentGame(0, ""))

        self.assertEqual(MemoryDriver.state.volume, 100)
        self.assertIsNone(self.store.load()["game_session"])

    async def test_failed_game_restore_retries_on_a_later_successful_status(self):
        class IntermittentRestoreDriver(MemoryDriver):
            fail_restore = False

            async def set_volume(self, raw):
                if type(self).fail_restore:
                    raise DriverError("receiver unreachable")
                return await super().set_volume(raw)

        self.application.wall_clock = self.clock
        self.save_settings(
            {
                "version": 2,
                "receiver": {"driver": "memory", "config": {"host": "receiver"}},
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "39": {
                        "name": "Unreachable restore",
                        "driver": "memory",
                        "volume": 70,
                    }
                },
            }
        )
        self.application.registry = [IntermittentRestoreDriver]
        MemoryDriver.state = Status(100, False, True, "00")
        await self.application.snapshot()
        await self.application.dispatch(GameStarted(39, "Unreachable restore"))
        IntermittentRestoreDriver.fail_restore = True

        await self.application.dispatch(GameStopped(39))

        self.assertIsNotNone(self.store.load()["game_session"])
        IntermittentRestoreDriver.fail_restore = False
        self.clock.value += 2
        await self.application.snapshot()

        self.assertEqual(MemoryDriver.state.volume, 100)
        self.assertIsNone(self.store.load()["game_session"])

    async def test_expired_game_restore_is_dropped_without_raising_volume(self):
        class IntermittentRestoreDriver(MemoryDriver):
            fail_restore = False

            async def set_volume(self, raw):
                if type(self).fail_restore:
                    raise DriverError("receiver unreachable")
                return await super().set_volume(raw)

        self.application.registry = [IntermittentRestoreDriver]
        self.application.wall_clock = self.clock
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "309": {"name": "Expiring restore", "driver": "memory", "volume": 70},
                },
            }
        )
        MemoryDriver.state = Status(100, False, True, "00")
        await self.application.snapshot()
        await self.application.dispatch(GameStarted(309, "Expiring restore"))
        IntermittentRestoreDriver.fail_restore = True
        await self.application.dispatch(GameStopped(309))
        self.assertIsNotNone(self.store.load()["game_session"])

        MemoryDriver.state.volume = 20
        self.clock.value += 601
        IntermittentRestoreDriver.fail_restore = False
        await self.application.snapshot()

        self.assertEqual(MemoryDriver.state.volume, 20)
        self.assertIsNone(self.store.load()["game_session"])

    async def test_standby_does_not_consume_restore_attempts(self):
        self.application.wall_clock = self.clock
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "324": {"name": "Standby restore", "driver": "memory", "volume": 70},
                },
            }
        )
        MemoryDriver.state = Status(100, False, True, "00")
        await self.application.dispatch(SetCurrentGame(0, ""))
        await self.application.snapshot()
        await self.application.dispatch(GameStarted(324, "Standby restore"))
        MemoryDriver.state.power = False

        await self.application.dispatch(GameStopped(324))
        for power_state in (False, None, False):
            MemoryDriver.state.power = power_state
            self.clock.value += 2
            await self.application.snapshot()

        session = self.store.load()["game_session"]
        self.assertTrue(session["restore_volume"])
        self.assertEqual(session["restore_attempts"], 0)

        self.clock.value += 1
        MemoryDriver.state.power = True
        await self.application.snapshot()

        self.assertEqual(MemoryDriver.state.volume, 100)
        self.assertIsNone(self.store.load()["game_session"])

    async def test_game_restore_runs_for_receiver_without_power_capability(self):
        class NoPowerStatusDriver(MemoryDriver):
            capabilities = frozenset({VOLUME, MODE})

            async def status(self):
                return Status(
                    self.state.volume,
                    self.state.muted,
                    None,
                    self.state.mode,
                )

        self.application.registry = [NoPowerStatusDriver]
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "325": {
                        "name": "Receiver without power reporting",
                        "driver": "memory",
                        "volume": 20,
                    }
                },
            }
        )
        MemoryDriver.state = Status(35, False, None, "00")
        await self.application.dispatch(SetCurrentGame(0, ""))
        await self.application.snapshot()
        await self.application.dispatch(
            GameStarted(325, "Receiver without power reporting")
        )
        self.assertEqual(MemoryDriver.state.volume, 20)

        await self.application.dispatch(GameStopped(325))

        self.assertEqual(MemoryDriver.state.volume, 35)
        self.assertIsNone(self.store.load()["game_session"])

    async def test_unconfirmed_game_restore_stays_pending_and_keeps_global_value(self):
        class MismatchingRestoreDriver(MemoryDriver):
            async def set_volume(self, raw):
                if raw == 100:
                    type(self).state.volume = 70
                    return 70
                return await super().set_volume(raw)

        self.application.registry = [MismatchingRestoreDriver]
        self.application.wall_clock = self.clock
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "310": {"name": "Unconfirmed restore", "driver": "memory", "volume": 70},
                },
            }
        )
        MemoryDriver.state = Status(100, False, True, "00")
        await self.application.snapshot()
        await self.application.dispatch(GameStarted(310, "Unconfirmed restore"))

        await self.application.dispatch(GameStopped(310))

        session = self.store.load()["game_session"]
        global_profile = next(iter(self.store.load()["global_profiles"].values()))
        self.assertTrue(session["restore_volume"])
        self.assertEqual(global_profile["volume"], 100)

        self.clock.value += 2
        await self.application.snapshot()
        self.assertIsNotNone(self.store.load()["game_session"])
        self.clock.value += 2
        await self.application.snapshot()

        self.assertIsNone(self.store.load()["game_session"])
        global_profile = next(iter(self.store.load()["global_profiles"].values()))
        self.assertEqual(global_profile["volume"], 100)

    async def test_restore_clears_confirmed_setting_when_other_setting_fails(self):
        class ModeRestoreFailureDriver(MemoryDriver):
            async def set_mode(self, code):
                if code == "00":
                    raise DriverError("mode restore unavailable")
                return await super().set_mode(code)

        self.application.registry = [ModeRestoreFailureDriver]
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "316": {
                        "name": "Partial restore",
                        "driver": "memory",
                        "volume": 70,
                        "mode": "11",
                    }
                },
            }
        )
        MemoryDriver.state = Status(100, False, True, "00")
        await self.application.snapshot()
        await self.application.dispatch(GameStarted(316, "Partial restore"))

        await self.application.dispatch(GameStopped(316))

        session = self.store.load()["game_session"]
        self.assertFalse(session["restore_volume"])
        self.assertTrue(session["restore_mode"])
        self.assertEqual(MemoryDriver.state.volume, 100)

    async def test_forgetting_running_game_restores_both_global_settings(self):
        self.save_settings(
            {
                "version": 5,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                    "binding": {"driver": "memory", "id": "STABLE-ID"},
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "311": {
                        "name": "Forgotten while running",
                        "driver": "memory",
                        "volume": 70,
                        "mode": "11",
                    }
                },
            }
        )
        MemoryDriver.state = Status(100, False, True, "00")
        await self.application.snapshot()
        await self.application.dispatch(
            GameStarted(311, "Forgotten while running")
        )

        await self.application.dispatch(ForgetGame(311))

        self.assertNotIn("311", self.store.load()["games"])
        self.assertIsNone(self.store.load()["game_session"])
        self.assertEqual(
            (MemoryDriver.state.volume, MemoryDriver.state.mode), (100, "00")
        )

    async def test_game_start_adopts_an_unbound_profile_for_the_resolved_driver(self):
        self.save_settings(
            {
                "version": 2,
                "receiver": {"driver": "memory", "config": {"host": "receiver"}},
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "14": {"name": "Legacy profile", "driver": None, "volume": 70}
                },
            }
        )

        result = await self.client.game_started(14, "Legacy profile")

        self.assertTrue(result["applied"])
        self.assertEqual(MemoryDriver.state.volume, 70)
        self.assertEqual(self.store.load()["games"]["14"]["driver"], "memory")

    async def test_game_start_initialization_rediscovery_applies_profile_to_new_ip(self):
        MemoryDriver.fail_hosts = {"receiver-old"}
        MemoryDriver.state.volume = 40
        MemoryDriver.discovered = [
            Found(
                driver="memory",
                model="Memory Receiver",
                id="stable-id",
                host="receiver-new",
                config={"host": "receiver-new"},
            )
        ]
        self.save_settings(
            {
                "version": 2,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver-old"},
                    "id": "stable-id",
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "15": {
                        "name": "Moved receiver profile",
                        "driver": "memory",
                        "volume": 70,
                    }
                },
            }
        )

        result = await self.client.game_started(15, "Moved receiver profile")

        self.assertTrue(result["applied"], result)
        self.assertEqual(MemoryDriver.discovery_calls, 1)
        self.assertEqual(
            self.store.load()["receiver"]["config"]["host"], "receiver-new"
        )
        self.assertEqual(MemoryDriver.state.volume, 70)

    async def test_failed_game_profile_apply_accepts_fresh_recovery_status(self):
        MemoryDriver.fail_hosts = {"receiver"}
        MemoryDriver.state.volume = 40
        self.save_settings(
            {
                "version": 2,
                "receiver": {
                    "driver": "memory",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                },
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "16": {
                        "name": "Unavailable profile",
                        "driver": "memory",
                        "volume": 70,
                    }
                },
            }
        )

        result = await self.client.game_started(16, "Unavailable profile")
        self.assertFalse(result["applied"])

        MemoryDriver.fail_hosts = set()
        await self.client.get_state()

        self.assertEqual(self.store.load()["games"]["16"]["volume"], 40)

    async def test_stale_profile_failure_does_not_suppress_new_receiver_game_save(self):
        status_started = asyncio.Event()
        release_status = asyncio.Event()

        class OldReceiver(Driver):
            key = "old"
            label = "Old Receiver"
            capabilities = frozenset({VOLUME})
            scale = VolumeScale(min=0, max=100, unit="%", default_cap=60)

            async def status(self):
                status_started.set()
                await release_status.wait()
                raise RuntimeError("Old receiver failed")

        class NewReceiver(Driver):
            key = "new"
            label = "New Receiver"
            capabilities = frozenset({VOLUME})
            scale = VolumeScale(min=0, max=100, unit="%", default_cap=60)

            async def status(self):
                return Status(volume=40)

            async def set_volume(self, raw):
                return raw

        self.client.registry = [OldReceiver, NewReceiver]
        self.save_settings(
            {
                "version": 2,
                "receiver": {
                    "driver": "old",
                    "config": {"host": "receiver-a"},
                    "id": "receiver-a-id",
                },
                "cap": None,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "101": {
                        "name": "Game A",
                        "driver": "old",
                        "volume": 30,
                    },
                    "202": {
                        "name": "Game B",
                        "driver": "new",
                        "volume": 70,
                    },
                },
            }
        )
        applying_old_profile = asyncio.create_task(
            self.client.game_started(101, "Game A")
        )
        await status_started.wait()

        await self.client.configure("new", {"host": "receiver-b"})
        release_status.set()
        await applying_old_profile
        await self.client.set_current_game(202, "Game B")
        self.clock.value += 7

        state = await self.client.get_state()

        self.assertTrue(state["ok"], state)
        self.assertEqual(self.store.load()["games"]["202"]["volume"], 40)

    async def test_game_profile_volume_uses_scale_learned_from_initial_status(self):
        class LearningDriver(Driver):
            key = "learning"
            label = "Learning Receiver"
            capabilities = frozenset({VOLUME})
            scale = VolumeScale(
                min=0, max=100, unit="%", zero=0, steps_per_unit=1, default_cap=100
            )
            status_calls = 0
            sent_volumes = []

            async def status(self):
                type(self).status_calls += 1
                type(self).scale = VolumeScale(
                    min=0,
                    max=100,
                    unit="%",
                    zero=0,
                    steps_per_unit=1,
                    default_cap=70,
                )
                return Status(volume=40)

            async def set_volume(self, raw):
                type(self).sent_volumes.append(raw)
                return raw

        LearningDriver.status_calls = 0
        LearningDriver.sent_volumes = []
        self.client.registry = [LearningDriver]
        self.save_settings(
            {
                "version": 2,
                "receiver": {"driver": "learning", "config": {"host": "receiver"}},
                "cap": None,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "81": {
                        "name": "Percent profile",
                        "driver": "learning",
                        "volume": 90,
                    }
                },
            }
        )

        result = await self.client.game_started(81, "Percent profile")

        self.assertTrue(result["applied"])
        self.assertEqual(LearningDriver.sent_volumes, [70])
        self.assertEqual(LearningDriver.status_calls, 1)

    async def test_game_profile_mode_waits_for_discovered_capabilities(self):
        class LearningDriver(Driver):
            key = "learning"
            label = "Learning Receiver"
            scale = VolumeScale(min=0, max=100, unit="%", default_cap=60)
            status_calls = 0
            sent_modes = []

            def __init__(self, config):
                super().__init__(config)
                self._capabilities = frozenset({VOLUME})

            @property
            def capabilities(self):
                return self._capabilities

            async def status(self):
                type(self).status_calls += 1
                self._capabilities = frozenset({VOLUME, MODE})
                return Status(volume=40, mode="Movie")

            async def set_mode(self, code):
                type(self).sent_modes.append(code)
                return code

        LearningDriver.status_calls = 0
        LearningDriver.sent_modes = []
        self.client.registry = [LearningDriver]
        self.save_settings(
            {
                "version": 2,
                "receiver": {"driver": "learning", "config": {"host": "receiver"}},
                "cap": None,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "82": {
                        "name": "Mode profile",
                        "driver": "learning",
                        "mode": "Movie",
                    }
                },
            }
        )

        result = await self.client.game_started(82, "Mode profile")

        self.assertTrue(result["applied"])
        self.assertEqual(LearningDriver.sent_modes, ["Movie"])
        self.assertEqual(LearningDriver.status_calls, 1)

    async def test_game_profile_reports_not_applied_when_no_action_is_supported(self):
        class NoModeDriver(Driver):
            key = "no_mode"
            label = "Volume Receiver"
            capabilities = frozenset({VOLUME})
            scale = VolumeScale(min=0, max=100, unit="%", default_cap=60)

            async def status(self):
                return Status(volume=40)

        self.client.registry = [NoModeDriver]
        self.save_settings(
            {
                "version": 2,
                "receiver": {"driver": "no_mode", "config": {"host": "receiver"}},
                "cap": None,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "83": {
                        "name": "Unsupported mode profile",
                        "driver": "no_mode",
                        "mode": "Direct",
                    }
                },
            }
        )

        result = await self.client.game_started(
            83, "Unsupported mode profile"
        )

        self.assertEqual(result, {"applied": False})

    async def test_running_profile_tracks_changes_and_late_night_does_not_leak(self):
        self.save_settings(
            {
                "version": 2,
                "receiver": {"driver": "memory", "config": {"host": "receiver"}},
                "cap": 150,
                "late_cap": 60,
                "late": {"active": False},
                "games": {
                    "21": {
                        "name": "Remembered",
                        "driver": "memory",
                        "volume": 80,
                        "mode": "00",
                    }
                },
            }
        )
        await self.client.set_current_game(21, "Remembered")
        self.clock.value += 7
        MemoryDriver.state.volume = 85
        MemoryDriver.state.mode = "11"
        await self.client.get_state()
        profile = self.store.load()["games"]["21"]
        self.assertEqual((profile["volume"], profile["mode"]), (85, "11"))

        data = self.store.load()
        data["late"] = {"active": True, "prev_volume": 85}
        self.store.save(data)
        MemoryDriver.state.volume = 60
        await self.client.get_state()
        self.assertEqual(self.store.load()["games"]["21"]["volume"], 85)

    async def test_fresh_post_apply_status_updates_profile_and_driver_mismatch_is_skipped(self):
        self.save_settings(
            {
                "version": 2,
                "receiver": {"driver": "memory", "config": {"host": "receiver"}},
                "cap": 150,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "22": {
                        "name": "Suppressed",
                        "driver": "memory",
                        "volume": 60,
                        "mode": "11",
                    }
                },
            }
        )
        await self.client.game_started(22, "Suppressed")
        await asyncio.sleep(0)
        self.assertEqual(MemoryDriver.state.volume, 60)
        MemoryDriver.state.volume = 80
        MemoryDriver.state.mode = "00"
        await self.client.get_state()
        profile = self.store.load()["games"]["22"]
        self.assertEqual((profile["volume"], profile["mode"]), (80, "00"))
        self.clock.value += 6
        await self.client.get_state()
        profile = self.store.load()["games"]["22"]
        self.assertEqual((profile["volume"], profile["mode"]), (80, "00"))

        await self.client.game_stopped(22)
        data = self.store.load()
        data["games"]["22"]["driver"] = "other-driver"
        data["games"]["22"]["volume"] = 40
        data["games"]["22"]["mode"] = "FF"
        self.store.save(data)
        MemoryDriver.actions.clear()
        result = await self.client.game_started(22, "Suppressed")
        self.assertEqual(result, {"applied": False})
        self.assertEqual(MemoryDriver.actions, [])

    async def test_rediscovery_matches_stable_id_and_throttles_retries(self):
        self.save_settings()
        MemoryDriver.fail_hosts = {"old"}
        data = self.store.load()
        data["receiver"]["config"]["host"] = "old"
        self.store.save(data)
        MemoryDriver.discovered = [
            Found(
                driver="memory",
                model="Memory Receiver",
                id="stable-id",
                host="new",
                config={"host": "new"},
            )
        ]
        state = await self.client.get_state()
        self.assertTrue(state["ok"])
        self.assertEqual(self.store.load()["receiver"]["config"]["host"], "new")
        self.assertEqual(MemoryDriver.discovery_calls, 1)

        data = self.store.load()
        data["receiver"]["config"]["host"] = "old"
        self.store.save(data)
        self.clock.value += 5
        state = await self.client.get_state()
        self.assertFalse(state["ok"])
        self.assertEqual(MemoryDriver.discovery_calls, 1)

        self.clock.value += 30
        state = await self.client.get_state()
        self.assertTrue(state["ok"])
        self.assertEqual(MemoryDriver.discovery_calls, 2)

    async def test_command_result_from_rediscovered_same_receiver_is_not_stale(self):
        class FailingSetVolumeDriver(MemoryDriver):
            async def set_volume(self, raw):
                if self.config.get("host") in self.fail_hosts:
                    raise DriverError("receiver unreachable")
                return await super().set_volume(raw)

        self.save_settings()
        data = self.store.load()
        data["receiver"]["config"]["host"] = "old"
        self.store.save(data)
        self.application.registry = [FailingSetVolumeDriver]
        await self.application.snapshot()
        FailingSetVolumeDriver.fail_hosts = {"old"}
        FailingSetVolumeDriver.discovered = [
            Found(
                driver="memory",
                model="Memory Receiver",
                id="stable-id",
                host="new",
                config={"host": "new"},
            )
        ]

        outcome = await self.application.dispatch(SetVolume(-22))

        self.assertTrue(outcome["ok"], outcome)
        self.assertNotEqual(FailingSetVolumeDriver.state.volume, 100)
        self.assertEqual(
            outcome["snapshot"]["receiver"]["volume"]["raw"],
            FailingSetVolumeDriver.state.volume,
        )
        self.assertEqual(self.store.load()["receiver"]["config"]["host"], "new")

    async def test_unresolved_driver_rediscovery_runs_on_initial_state_lookup(self):
        class UnresolvedMemoryDriver(MemoryDriver):
            @classmethod
            async def probe(cls, config):
                return None

            @classmethod
            async def discover(cls, timeout):
                cls.discovery_calls += 1
                return list(cls.discovered)

        self.client.registry = [UnresolvedMemoryDriver]
        self.save_settings(
            {
                "version": 2,
                "receiver": {
                    "driver": None,
                    "config": {"host": "old"},
                    "id": "stable-id",
                },
                "cap": None,
                "late_cap": None,
                "late": {"active": False},
                "games": {},
            }
        )
        UnresolvedMemoryDriver.fail_hosts = {"old"}
        UnresolvedMemoryDriver.discovered = [
            Found(
                driver="memory",
                model="Memory Receiver",
                id="stable-id",
                host="new",
                config={"host": "new"},
            )
        ]

        state = await self.client.get_state()

        self.assertTrue(state["ok"])
        self.assertEqual(self.store.load()["receiver"]["config"]["host"], "new")
        self.assertEqual(UnresolvedMemoryDriver.discovery_calls, 1)

    async def test_refused_and_unsupported_commands_do_not_trigger_rediscovery(self):
        class NonConnectivityMemoryDriver(MemoryDriver):
            error_to_raise = None

            async def set_mode(self, code):
                raise self.error_to_raise

        self.client.registry = [NonConnectivityMemoryDriver]
        self.save_settings()
        for error in (Refused("mode unavailable"), Unsupported("not supported")):
            with self.subTest(error=type(error).__name__):
                NonConnectivityMemoryDriver.error_to_raise = error
                result = await self.client.set_mode("80")
                self.assertFalse(result["ok"])
                self.assertEqual(NonConnectivityMemoryDriver.discovery_calls, 0)

    async def test_mode_codes_remain_opaque_to_the_application(self):
        class OpaqueModeDriver(MemoryDriver):
            async def set_mode(self, code):
                self.actions.append(("mode", code))
                return code

        self.client.registry = [OpaqueModeDriver]
        self.save_settings()

        result = await self.client.set_mode("  stereoX  ")

        self.assertEqual(result["code"], "stereoX")
        self.assertEqual(OpaqueModeDriver.actions[-1], ("mode", "stereoX"))

    async def test_setters_return_observed_values_and_flag_unconfirmed_requests(self):
        class ObservedDriver(Driver):
            key = "observed"
            label = "Observed Receiver"
            capabilities = frozenset({VOLUME, MUTE, POWER, MODE})
            scale = VolumeScale(min=0, max=100, unit="%", default_cap=100)

            async def status(self):
                return Status(volume=40, muted=False, power=True, mode="00")

            async def set_volume(self, raw):
                return 40 if raw == 70 else raw

            async def set_mute(self, muted):
                return False

            async def set_power(self, on):
                return True

            async def set_mode(self, code):
                return "00"

        self.client.registry = [ObservedDriver]
        self.save_settings(
            {
                "version": 2,
                "receiver": {
                    "driver": "observed",
                    "config": {"host": "receiver"},
                },
                "cap": None,
                "late_cap": None,
                "late": {"active": False},
                "games": {},
            }
        )

        self.assertEqual(
            await self.client.set_volume(70),
            {"ok": True, "volume": 40, "confirmed": False},
        )
        self.assertEqual(
            await self.client.set_mute(True),
            {"ok": True, "muted": False, "confirmed": False},
        )
        self.assertEqual(
            await self.client.set_power(False),
            {"ok": True, "power": True, "confirmed": False},
        )
        self.assertEqual(
            await self.client.set_mode("11"),
            {
                "ok": True,
                "mode": "Mode 00",
                "code": "00",
                "confirmed": False,
            },
        )
        self.assertEqual(
            await self.client.set_volume(40), {"ok": True, "volume": 40}
        )
        await self.client.set_max(30)
        self.assertEqual(
            await self.client.set_volume(70),
            {"ok": True, "volume": 30, "confirmed": False},
        )

    async def test_auto_probe_on_manual_host_replaces_old_id(self):
        self.save_settings()
        data = self.store.load()
        data["receiver"]["id"] = "old-id"
        self.store.save(data)
        result = await self.client.configure("auto", {"host": "manual-host"})
        self.assertTrue(result["ok"])
        self.assertEqual(MemoryDriver.probe_calls[-1]["host"], "manual-host")
        settings = self.store.load()
        self.assertEqual(settings["receiver"]["id"], "NEW-ID")
        self.assertEqual(settings["receiver"]["driver"], "memory")

    async def test_driver_added_port_default_does_not_replace_validated_instance(self):
        class LocalTelnetDriver(PioneerTelnetDriver):
            async def status(self):
                return Status(volume=40, muted=False, power=True)

        self.client.registry = [LocalTelnetDriver]
        result = await self.client.configure(
            "pioneer_telnet", {"host": "receiver"}
        )
        self.assertTrue(result["ok"])

        state = await self.client.get_state()

        self.assertTrue(state["ok"], state)
        self.assertEqual(state["driver"], "pioneer_telnet")
        self.assertEqual(state["volume"], 40)
        self.assertEqual(self.store.load()["receiver"]["config"]["port"], 23)

    async def test_implicit_driver_ports_share_normalized_receiver_identity(self):
        for driver_class in (
            EiscpDriver,
            DenonDriver,
            YamahaDriver,
            PioneerTelnetDriver,
        ):
            with self.subTest(driver=driver_class.key), patch.object(
                driver_class,
                "status",
                new=AsyncMock(side_effect=DriverError("offline")),
            ):
                self.client.registry = [driver_class]
                self.save_settings(
                    {
                        "version": 2,
                        "receiver": {
                            "driver": driver_class.key,
                            "config": {"host": "receiver"},
                        },
                        "cap": None,
                        "late_cap": None,
                        "late": {"active": False},
                        "games": {},
                    }
                )
                await self.application.snapshot()

                self.assertIn("port", self.store.load()["receiver"]["config"])
                legacy = self.store.load()
                legacy["receiver"]["config"] = {"host": "receiver"}
                self.store.save(legacy)
                await self.application.snapshot()
                self.assertIn("port", self.store.load()["receiver"]["config"])

    async def test_discover_returns_driver_metadata_and_selection_remembers_driver(self):
        self.save_settings()
        MemoryDriver.discovered = [
            Found(
                driver="memory",
                model="Memory Receiver",
                id="abc",
                host="192.0.2.2",
                config={"host": "192.0.2.2", "port": 23},
            )
        ]
        found = await self.client.discover()
        self.assertEqual(found[0]["driver"], "memory")
        self.assertEqual(found[0]["label"], "Memory Receiver")
        await self.client.select_receiver("192.0.2.2", "abc")
        self.assertEqual(self.store.load()["receiver"]["driver"], "memory")
        self.assertEqual(self.store.load()["receiver"]["config"]["port"], 23)

    async def test_configure_keeps_omitted_saved_fields_for_same_driver(self):
        self.save_settings()
        data = self.store.load()
        data["receiver"]["config"].update(
            {"host": "old-host", "token": "saved-secret", "port": 1234}
        )
        self.store.save(data)

        result = await self.client.configure("memory", {"host": "new-host"})

        self.assertTrue(result["ok"])
        config = self.store.load()["receiver"]["config"]
        self.assertEqual(config, {"host": "new-host", "token": "saved-secret", "port": 1234})

    async def test_homeassistant_config_uses_driver_fields_and_refreshes_full_config(self):
        first = FakeHomeAssistant()
        first_port = first.start()
        second = FakeHomeAssistant()
        second.attributes["volume_level"] = 0.73
        second_port = second.start()
        client = ApplicationClient(
            ControlApplication(self.repository, registry=[HomeAssistantDriver]),
            self.repository,
        )
        config = {
            "url": f"http://127.0.0.1:{first_port}",
            "token": TOKEN,
            "entity_id": ENTITY_ID,
        }
        try:
            missing = await client.configure(
                "homeassistant",
                {"url": config["url"], "entity_id": ENTITY_ID},
            )
            self.assertFalse(missing["ok"])
            self.assertIn("Long-lived access token", missing["error"])
            missing_auto_host = await client.configure("auto", {})
            self.assertEqual(
                missing_auto_host,
                {"ok": False, "error": "Enter the receiver IP address"},
            )

            result = await client.configure("homeassistant", config)
            self.assertTrue(result["ok"])
            state = await client.get_state()
            self.assertTrue(state["ok"])
            self.assertEqual(state["volume"], 42)

            result = await client.configure(
                "homeassistant",
                {**config, "token": ""},
            )
            self.assertTrue(result["ok"])
            state = await client.get_state()
            self.assertTrue(state["ok"])
            self.assertEqual(self.store.load()["receiver"]["config"]["token"], TOKEN)

            data = self.store.load()
            data["receiver"]["config"]["url"] = f"http://127.0.0.1:{second_port}"
            self.store.save(data)
            state = await client.get_state()
            self.assertTrue(state["ok"])
            self.assertEqual(state["volume"], 73)
        finally:
            await asyncio.to_thread(first.close)
            await asyncio.to_thread(second.close)

    async def test_setup_options_reuses_saved_homeassistant_token_without_returning_it(self):
        self.application.registry = [HomeAssistantDriver]
        self.save_settings(
            {
                "version": 4,
                "receiver": {
                    "driver": "homeassistant",
                    "config": {
                        "url": "http://homeassistant.local:8123",
                        "token": "saved-private-token",
                        "entity_id": ENTITY_ID,
                    },
                },
                "cap": None,
                "late_cap": None,
                "late": {"active": False},
                "games": {},
            }
        )
        setup_options = AsyncMock(return_value={})

        with patch.object(HomeAssistantDriver, "setup_options", setup_options):
            result = await self.application.setup_options(
                "homeassistant",
                {
                    "url": "http://homeassistant.local:8123",
                    "token": "",
                },
            )

        setup_options.assert_awaited_once_with(
            {
                "url": "http://homeassistant.local:8123",
                "token": "saved-private-token",
                "entity_id": ENTITY_ID,
            }
        )
        self.assertEqual(result, {})
        self.assertNotIn("saved-private-token", repr(result))

    async def test_in_flight_command_does_not_overwrite_new_receiver_selection(self):
        started = asyncio.Event()
        release = asyncio.Event()

        class BlockingMemoryDriver(MemoryDriver):
            @classmethod
            async def discover(cls, timeout):
                return list(cls.discovered)

            async def set_mute(self, muted):
                started.set()
                await release.wait()
                return await super().set_mute(muted)

        self.client.registry = [BlockingMemoryDriver]
        self.save_settings()
        command = asyncio.create_task(self.client.set_mute(True))
        await started.wait()

        BlockingMemoryDriver.discovered = [
            Found(
                driver="memory",
                model="Memory Receiver",
                id="new-id",
                host="receiver-b",
                config={"host": "receiver-b"},
            )
        ]
        await self.client.discover()
        await self.client.select_receiver("receiver-b", "new-id")
        release.set()

        result = await command
        self.assertFalse(result["ok"])
        self.assertIn("Receiver changed", result["error"])
        receiver = self.store.load()["receiver"]
        self.assertEqual(receiver["config"]["host"], "receiver-b")
        self.assertEqual(receiver["id"], "NEW-ID")

    async def test_stale_status_cannot_update_new_receivers_game_profile(self):
        started = asyncio.Event()
        release = asyncio.Event()

        class OldDriver(Driver):
            key = "old"
            label = "Old Receiver"
            capabilities = frozenset({VOLUME})
            scale = VolumeScale(min=0, max=185, unit="dB", default_cap=100)

            async def status(self):
                started.set()
                await release.wait()
                return Status(volume=100)

        class NewDriver(Driver):
            key = "new"
            label = "New Receiver"
            capabilities = frozenset({VOLUME})
            scale = VolumeScale(min=0, max=100, unit="%", default_cap=60)

            async def status(self):
                return Status(volume=15)

        self.client.registry = [OldDriver, NewDriver]
        self.save_settings(
            {
                "version": 2,
                "receiver": {"driver": "old", "config": {"host": "receiver-a"}},
                "cap": None,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "91": {
                        "name": "New receiver profile",
                        "driver": "new",
                        "volume": 15,
                    }
                },
            }
        )
        await self.client.set_current_game(91, "New receiver profile")
        lookup = asyncio.create_task(self.client.get_state())
        await started.wait()

        await self.client.configure("new", {"host": "receiver-b"})
        release.set()
        await lookup

        self.assertEqual(self.store.load()["games"]["91"]["volume"], 15)

    async def test_stale_auto_probe_cannot_replace_a_new_receiver_selection(self):
        started = asyncio.Event()
        release = asyncio.Event()

        class ProbeDriver(Driver):
            key = "probe"
            label = "Probe Receiver"
            capabilities = frozenset({VOLUME})
            scale = VolumeScale(min=0, max=100, unit="%", default_cap=60)

            async def status(self):
                return Status(volume=10)

            @classmethod
            async def discover(cls, timeout):
                return list(cls.discovered)

            @classmethod
            async def probe(cls, config):
                started.set()
                await release.wait()
                return Found(
                    driver=cls.key,
                    model="Probe Receiver",
                    id="receiver-a-id",
                    host=config["host"],
                    config=dict(config),
                )

        self.client.registry = [ProbeDriver]
        self.save_settings()
        ProbeDriver.discovered = [
            Found(
                driver="probe",
                model="Probe Receiver",
                id="receiver-b-id",
                host="receiver-b",
                config={"host": "receiver-b"},
            )
        ]
        await self.client.discover()
        probing = asyncio.create_task(
            self.client.configure("auto", {"host": "receiver-a"})
        )
        await started.wait()

        await self.client.select_receiver("receiver-b", "receiver-b-id")
        release.set()
        await probing

        receiver = self.store.load()["receiver"]
        self.assertEqual(receiver["config"]["host"], "receiver-b")
        self.assertEqual(receiver["id"], "RECEIVER-B-ID")

    async def test_auto_configure_reuses_same_generation_concurrent_resolution(self):
        configure_probe_started = asyncio.Event()
        release_configure_probe = asyncio.Event()

        class ConcurrentProbeDriver(Driver):
            key = "concurrent_probe"
            label = "Concurrent Probe"
            capabilities = frozenset({VOLUME, MUTE, POWER, MODE})
            scale = VolumeScale(min=0, max=100, unit="%", default_cap=60)
            probe_calls = 0

            async def status(self):
                return Status(volume=40, muted=False, power=True, mode="00")

            async def set_volume(self, raw):
                return raw

            async def set_mute(self, muted):
                return muted

            async def set_power(self, on):
                return on

            async def set_mode(self, code):
                return code

            @classmethod
            async def probe(cls, config):
                cls.probe_calls += 1
                if cls.probe_calls == 1:
                    configure_probe_started.set()
                    await release_configure_probe.wait()
                return Found(
                    driver=cls.key,
                    model=cls.label,
                    id="same-receiver",
                    host=config["host"],
                    config=dict(config),
                )

        ConcurrentProbeDriver.probe_calls = 0
        self.client.registry = [ConcurrentProbeDriver]
        self.save_settings(
            {
                "version": 2,
                "receiver": {"driver": None, "config": {}},
                "cap": None,
                "late_cap": None,
                "late": {"active": False},
                "games": {},
            }
        )
        configuring = asyncio.create_task(
            self.client.configure("auto", {"host": "receiver"})
        )
        await configure_probe_started.wait()

        state = await self.client.get_state()
        release_configure_probe.set()
        result = await configuring

        self.assertTrue(state["ok"], state)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.store.load()["receiver"]["driver"], "concurrent_probe")

    async def test_delayed_profile_mode_does_not_run_on_a_new_receiver(self):
        delay_started = asyncio.Event()
        release_delay = asyncio.Event()
        new_receiver_mode = asyncio.Event()

        class ProfileDriver(Driver):
            key = "profile"
            label = "Profile Receiver"
            capabilities = frozenset({MODE})
            scale = VolumeScale(min=0, max=100, unit="%", default_cap=60)

            async def status(self):
                return Status(mode="Other")

            async def set_mode(self, code):
                return code

        class NewReceiverDriver(Driver):
            key = "denon_fake"
            label = "Denon Receiver"
            capabilities = frozenset({MODE})
            scale = VolumeScale(min=0, max=100, unit="%", default_cap=60)

            async def status(self):
                return Status(mode="Stereo")

            async def set_mode(self, code):
                new_receiver_mode.set()
                return code

        async def hold_reapply(_seconds):
            delay_started.set()
            await release_delay.wait()

        self.client.registry = [ProfileDriver, NewReceiverDriver]
        self.client.sleep = hold_reapply
        self.save_settings(
            {
                "version": 2,
                "receiver": {"driver": "profile", "config": {"host": "receiver-a"}},
                "cap": None,
                "late_cap": None,
                "late": {"active": False},
                "games": {
                    "92": {
                        "name": "Mode profile",
                        "driver": "profile",
                        "mode": "Direct",
                    }
                },
            }
        )

        result = await self.client.game_started(92, "Mode profile")
        self.assertTrue(result["applied"])
        await delay_started.wait()
        reapply_task = self.application._reapply_task
        await self.client.configure(
            "denon_fake", {"host": "receiver-b"}
        )
        release_delay.set()
        if reapply_task is not None:
            await asyncio.gather(reapply_task, return_exceptions=True)

        self.assertFalse(new_receiver_mode.is_set())

    async def test_command_does_not_save_unchanged_driver_config(self):
        self.save_settings()
        await self.application.snapshot()
        original_save = self.store.save
        writes = []

        def track_save(data):
            writes.append(data)
            original_save(data)

        self.store.save = track_save
        await self.client.set_mute(True)

        self.assertEqual(writes, [])

    async def test_list_games_includes_profile_driver(self):
        self.save_settings()
        data = self.store.load()
        data["games"] = {
            "42": {
                "name": "Example",
                "driver": "memory",
                "volume": 100,
                "mode": None,
            }
        }
        self.store.save(data)

        profiles = await self.client.list_games()

        self.assertEqual(profiles[0]["driver"], "memory")

    async def test_connection_summary_supports_home_assistant_without_exposing_token(self):
        client = ApplicationClient(
            ControlApplication(self.repository, registry=[HomeAssistantDriver]),
            self.repository,
        )
        self.store.save(
            {
                "version": 2,
                "receiver": {
                    "driver": "homeassistant",
                    "config": {
                        "url": "http://ha.local:8123",
                        "token": "never-return-this",
                        "entity_id": ENTITY_ID,
                    },
                },
                "games": {},
            }
        )

        with patch.object(
            HomeAssistantDriver,
            "status",
            new=AsyncMock(side_effect=DriverError("offline")),
        ):
            connection = await client.get_connection()

        self.assertEqual(
            connection,
            {
                "configured": True,
                "driver": "homeassistant",
                "label": "Home Assistant",
                "summary": ENTITY_ID,
                "fields": {
                    "url": "http://ha.local:8123",
                    "entity_id": ENTITY_ID,
                },
            },
        )
    async def test_heos_player_change_drops_late_night_and_caps_of_previous_player(self):
        fake = FakeHeos()
        port = await fake.start()
        self.addAsyncCleanup(fake.close)
        for player in fake.players:
            player.pop("ip")
        self.client.registry = [HeosDriver]
        heos = {"host": "127.0.0.1", "port": port}

        await self.client.configure("heos", {**heos, "player": "Living Room"})
        await self.client.set_max(100)
        await self.client.set_volume(85)
        await self.client.set_late_max(40)
        self.assertTrue((await self.client.set_late_night(True))["ok"])
        self.assertEqual(fake.players[0]["level"], 40)

        result = await self.client.configure("heos", {**heos, "player": "Kitchen"})
        state = await self.client.get_state()
        self.assertTrue(result["ok"])
        self.assertFalse(state["late"])
        self.assertEqual(state["cap"], 60)

        self.assertTrue((await self.client.set_late_night(False))["ok"])
        self.assertEqual(fake.players[1]["level"], 58)
        self.assertEqual(fake.players[0]["level"], 40)

    async def test_heos_player_edit_controls_new_player_not_serial_learned_earlier(self):
        fake = FakeHeos()
        port = await fake.start()
        self.addAsyncCleanup(fake.close)
        for player in fake.players:
            player.pop("ip")
        self.client.registry = [HeosDriver]
        heos = {"host": "127.0.0.1", "port": port}
        await self.client.configure("heos", {**heos, "player": "Living Room"})
        settings = self.store.load()
        settings["receiver"]["config"].update(
            {"serial": "HEOS-101", "serial_for": "living room"}
        )
        self.store.save(settings)

        await self.client.configure("heos", {**heos, "player": "Kitchen"})
        result = await self.client.set_volume(50)

        self.assertTrue(result["ok"])
        self.assertEqual(fake.players[1]["level"], 50)
        self.assertEqual(fake.players[0]["level"], 34)

    async def test_daily_schedule_applies_late_night_and_mode_once_then_restores_volume(self):
        self.save_settings()
        self.local_time.set(2026, 10, 31, 21, 59)
        await self.application.dispatch(SetSchedule(True, "22:00", "23:00", "11"))

        await self.application.tick()
        self.assertFalse(self.store.load()["late"]["active"])

        self.local_time.set(2026, 10, 31, 22, 0)
        await self.application.tick()
        self.assertEqual(MemoryDriver.state.volume, 64)
        self.assertEqual(MemoryDriver.state.mode, "11")
        self.assertTrue(self.store.load()["late"]["auto"])
        snapshot = await self.application.snapshot()
        self.assertTrue(snapshot["schedule"]["active_now"])
        self.assertTrue(snapshot["schedule"]["auto"])

        self.local_time.set(2026, 10, 31, 22, 30)
        await self.application.tick()
        self.assertEqual(MemoryDriver.actions.count(("mode", "11")), 1)
        self.assertEqual(MemoryDriver.actions.count(("volume", 64)), 1)

        self.local_time.set(2026, 10, 31, 23, 0)
        await self.application.tick()
        self.assertFalse(self.store.load()["late"]["active"])
        self.assertFalse(self.store.load()["late"].get("auto", False))
        self.assertEqual(MemoryDriver.state.volume, 100)
        self.assertEqual(MemoryDriver.state.mode, "11")

    async def test_schedule_tick_does_not_apply_after_schedule_is_disabled(self):
        self.save_settings()
        self.local_time.set(2026, 10, 31, 22, 0)

        class BlockingScheduleDriver(MemoryDriver):
            status_calls = 0
            status_started = asyncio.Event()
            release_status = asyncio.Event()

            async def status(self):
                type(self).status_calls += 1
                if type(self).status_calls == 1:
                    type(self).status_started.set()
                    await type(self).release_status.wait()
                return Status(100, False, True, "00")

        BlockingScheduleDriver.status_calls = 0
        BlockingScheduleDriver.status_started = asyncio.Event()
        BlockingScheduleDriver.release_status = asyncio.Event()
        self.application.registry = [BlockingScheduleDriver]
        await self.application.dispatch(SetSchedule(True, "22:00", "23:00", "11"))
        tick = asyncio.create_task(self.application.tick())
        await asyncio.wait_for(BlockingScheduleDriver.status_started.wait(), 1)

        await self.application.dispatch(SetSchedule(False, "22:00", "23:00", "11"))
        BlockingScheduleDriver.release_status.set()
        await tick

        self.assertFalse(self.store.load()["late"]["active"])
        self.assertIsNone(self.store.load()["schedule"].get("last_late_window"))
        self.assertNotIn(("volume", 64), MemoryDriver.actions)
        self.assertNotIn(("mode", "11"), MemoryDriver.actions)

    async def test_manual_late_night_toggle_invalidates_a_pending_schedule_tick(self):
        self.save_settings()
        self.local_time.set(2026, 10, 31, 22, 0)

        class BlockingScheduleDriver(MemoryDriver):
            status_calls = 0
            status_started = asyncio.Event()
            release_status = asyncio.Event()

            async def status(self):
                type(self).status_calls += 1
                if type(self).status_calls == 1:
                    type(self).status_started.set()
                    await type(self).release_status.wait()
                return Status(100, False, True, "00")

        BlockingScheduleDriver.status_calls = 0
        BlockingScheduleDriver.status_started = asyncio.Event()
        BlockingScheduleDriver.release_status = asyncio.Event()
        self.application.registry = [BlockingScheduleDriver]
        await self.application.dispatch(SetSchedule(True, "22:00", "23:00", "11"))
        tick = asyncio.create_task(self.application.tick())
        await asyncio.wait_for(BlockingScheduleDriver.status_started.wait(), 1)

        await self.application.dispatch(SetLateNight(False))
        BlockingScheduleDriver.release_status.set()
        await tick

        self.assertFalse(self.store.load()["late"]["active"])
        self.assertEqual(
            self.store.load()["schedule"]["override_window"], "2026-10-31"
        )
        self.assertNotIn(("volume", 64), MemoryDriver.actions)
        self.assertNotIn(("mode", "11"), MemoryDriver.actions)

    async def test_schedule_window_crosses_midnight_without_reentering(self):
        self.save_settings()
        await self.application.dispatch(SetSchedule(True, "22:00", "07:00", None))

        self.local_time.set(2026, 10, 31, 23, 59)
        await self.application.tick()
        self.assertTrue(self.store.load()["late"]["auto"])
        self.local_time.set(2026, 11, 1, 0, 1)
        await self.application.tick()
        self.assertEqual(MemoryDriver.actions.count(("volume", 64)), 1)
        self.assertTrue((await self.application.snapshot())["schedule"]["active_now"])

        self.local_time.set(2026, 11, 1, 7, 0)
        await self.application.tick()
        self.assertFalse(self.store.load()["late"]["active"])
        self.assertEqual(MemoryDriver.state.volume, 100)

    async def test_schedule_boundary_does_not_repeat_during_dst_fallback(self):
        self.save_settings()
        await self.application.dispatch(SetSchedule(True, "01:15", "01:45", "11"))

        self.local_time.set(2026, 10, 25, 1, 15)
        await self.application.tick()
        self.local_time.set(2026, 10, 25, 1, 45)
        await self.application.tick()
        self.assertFalse(self.store.load()["late"]["active"])

        self.local_time.set(2026, 10, 25, 1, 15)
        await self.application.tick()

        self.assertEqual(MemoryDriver.actions.count(("mode", "11")), 1)
        self.assertEqual(MemoryDriver.actions.count(("volume", 64)), 1)
        self.assertFalse(self.store.load()["late"]["active"])

    async def test_manual_late_night_toggle_overrides_schedule_until_next_window(self):
        self.save_settings()
        await self.application.dispatch(SetSchedule(True, "22:00", "23:00", None))
        self.local_time.set(2026, 10, 31, 22, 0)
        await self.application.tick()
        self.assertTrue(self.store.load()["late"]["auto"])

        result = await self.application.dispatch(SetLateNight(False))
        self.assertTrue(result["ok"])
        self.assertFalse(self.store.load()["late"]["active"])
        await self.application.tick()
        self.assertFalse(self.store.load()["late"]["active"])
        self.assertEqual(
            self.store.load()["schedule"]["override_window"], "2026-10-31"
        )

        self.local_time.set(2026, 10, 31, 23, 0)
        await self.application.tick()
        self.local_time.set(2026, 11, 1, 22, 0)
        await self.application.tick()
        self.assertTrue(self.store.load()["late"]["active"])
        self.assertTrue(self.store.load()["late"]["auto"])

    async def test_manual_late_night_started_outside_schedule_is_not_turned_off(self):
        self.save_settings()
        await self.application.dispatch(SetSchedule(True, "22:00", "23:00", None))
        self.local_time.set(2026, 10, 31, 20, 0)
        await self.application.dispatch(SetLateNight(True))
        self.assertTrue(self.store.load()["late"]["active"])
        self.assertFalse(self.store.load()["late"].get("auto", False))

        self.local_time.set(2026, 10, 31, 22, 0)
        await self.application.tick()
        self.assertFalse(self.store.load()["late"].get("auto", False))
        self.local_time.set(2026, 10, 31, 23, 0)
        await self.application.tick()

        self.assertTrue(self.store.load()["late"]["active"])
        self.assertFalse(self.store.load()["late"].get("auto", False))

    async def test_schedule_retries_unreachable_receiver_until_window_ends(self):
        self.save_settings()
        await self.application.dispatch(SetSchedule(True, "22:00", "23:00", "11"))
        self.local_time.set(2026, 10, 31, 22, 0)
        MemoryDriver.fail_hosts = {"receiver"}

        await self.application.tick()
        self.assertFalse(self.store.load()["late"]["active"])
        self.assertNotIn(("mode", "11"), MemoryDriver.actions)

        MemoryDriver.fail_hosts = set()
        MemoryDriver.state = Status(volume=None, muted=False, power=False, mode="00")
        await self.application.tick()
        self.assertFalse(self.store.load()["late"]["active"])
        self.assertNotIn(("mode", "11"), MemoryDriver.actions)

        MemoryDriver.state = Status(volume=100, muted=False, power=True, mode="00")
        await self.application.tick()
        self.assertTrue(self.store.load()["late"]["auto"])
        self.assertEqual(MemoryDriver.state.mode, "11")

    async def test_schedule_retries_unconfirmed_volume_and_mode_at_later_ticks(self):
        self.save_settings()

        class InitiallyUnconfirmedDriver(MemoryDriver):
            volume_attempts = 0
            mode_attempts = 0

            async def set_volume(self, raw):
                type(self).volume_attempts += 1
                self.actions.append(("volume", raw))
                if type(self).volume_attempts == 1:
                    return 100
                self.state.volume = raw
                return raw

            async def set_mode(self, code):
                type(self).mode_attempts += 1
                self.actions.append(("mode", code))
                if type(self).mode_attempts == 1:
                    return "00"
                self.state.mode = code
                return code

        InitiallyUnconfirmedDriver.volume_attempts = 0
        InitiallyUnconfirmedDriver.mode_attempts = 0
        self.application.registry = [InitiallyUnconfirmedDriver]
        self.local_time.set(2026, 10, 31, 22, 0)
        await self.application.dispatch(SetSchedule(True, "22:00", "23:00", "11"))

        await self.application.tick()
        first_schedule = self.store.load()["schedule"]
        self.assertIsNone(first_schedule.get("last_late_window"))
        self.assertIsNone(first_schedule.get("last_mode_window"))

        await self.application.tick()
        self.assertEqual(
            self.store.load()["schedule"]["last_late_window"], "2026-10-31"
        )
        self.assertEqual(
            self.store.load()["schedule"]["last_mode_window"], "2026-10-31"
        )
        self.assertEqual(InitiallyUnconfirmedDriver.volume_attempts, 2)
        self.assertEqual(InitiallyUnconfirmedDriver.mode_attempts, 2)

    async def test_unconfirmed_schedule_setters_stop_after_bounded_attempts(self):
        self.save_settings()

        class NeverConfirmedDriver(MemoryDriver):
            volume_attempts = 0
            mode_attempts = 0

            async def set_volume(self, raw):
                type(self).volume_attempts += 1
                self.actions.append(("volume", raw))
                return 100

            async def set_mode(self, code):
                type(self).mode_attempts += 1
                self.actions.append(("mode", code))
                return "00"

        class WarningLogger:
            warnings = []

            def warning(self, message):
                self.warnings.append(message)

        NeverConfirmedDriver.volume_attempts = 0
        NeverConfirmedDriver.mode_attempts = 0
        WarningLogger.warnings = []
        self.application.registry = [NeverConfirmedDriver]
        self.application.logger = WarningLogger()
        self.local_time.set(2026, 10, 31, 22, 0)
        await self.application.dispatch(SetSchedule(True, "22:00", "23:00", "11"))

        for _ in range(5):
            await self.application.tick()

        self.assertEqual(NeverConfirmedDriver.volume_attempts, 3)
        self.assertEqual(NeverConfirmedDriver.mode_attempts, 3)
        self.assertIsNone(self.store.load()["schedule"].get("last_late_window"))
        self.assertIsNone(self.store.load()["schedule"].get("last_mode_window"))
        self.assertTrue(
            any("remains pending after 3 attempts" in item
                for item in WarningLogger.warnings)
        )

    async def test_schedule_retries_transient_setter_failures_past_mismatch_limit(self):
        self.save_settings()

        class TransientScheduleDriver(MemoryDriver):
            volume_attempts = 0

            async def set_volume(self, raw):
                type(self).volume_attempts += 1
                if type(self).volume_attempts <= 3:
                    raise DriverError("temporary connection failure")
                self.state.volume = raw
                return raw

        TransientScheduleDriver.volume_attempts = 0
        self.application.registry = [TransientScheduleDriver]
        self.local_time.set(2026, 10, 31, 22, 0)
        await self.application.dispatch(SetSchedule(True, "22:00", "23:00", None))

        for _ in range(4):
            await self.application.tick()

        self.assertEqual(TransientScheduleDriver.volume_attempts, 4)
        self.assertEqual(TransientScheduleDriver.state.volume, 64)
        self.assertEqual(
            self.store.load()["schedule"]["last_late_window"], "2026-10-31"
        )

    async def test_schedule_refusals_count_toward_the_retry_limit(self):
        self.save_settings()

        class RefusingScheduleDriver(MemoryDriver):
            volume_attempts = 0

            async def set_volume(self, raw):
                type(self).volume_attempts += 1
                raise Refused("not now")

        RefusingScheduleDriver.volume_attempts = 0
        self.application.registry = [RefusingScheduleDriver]
        self.local_time.set(2026, 10, 31, 22, 0)
        await self.application.dispatch(SetSchedule(True, "22:00", "23:00", None))

        for _ in range(12):
            await self.application.tick()

        self.assertEqual(RefusingScheduleDriver.volume_attempts, 3)

    async def test_game_mode_profile_overrides_schedule_mode_and_late_volume_is_not_saved(self):
        self.save_settings()
        await self.application.dispatch(SetSchedule(True, "22:00", "23:00", "11"))
        self.local_time.set(2026, 10, 31, 22, 0)
        await self.application.tick()

        await self.application.dispatch(SetCurrentGame(71, "Game profile"))
        await self.application.dispatch(SetMode("00"))
        await self.application.dispatch(RememberForGame("mode", True))
        await self.application.dispatch(RememberForGame("volume", True))
        self.assertEqual(self.store.load()["games"]["71"]["volume"], 100)

        MemoryDriver.state.mode = "11"
        result = await self.application.dispatch(GameStarted(71, "Game profile"))

        self.assertTrue(result["ok"])
        self.assertEqual(MemoryDriver.state.mode, "00")
        self.assertEqual(MemoryDriver.state.volume, 64)
        self.assertEqual(self.store.load()["games"]["71"]["volume"], 100)

    async def test_steam_resume_and_suspend_obey_opt_ins_and_known_power_state(self):
        self.save_settings()
        await self.application.dispatch(SetSleepWake(True, True))
        MemoryDriver.state.power = False

        await self.application.dispatch(SystemResumed())
        await asyncio.wait_for(self.application._resume_task, timeout=1)
        self.assertTrue(MemoryDriver.state.power)
        self.assertIn(("power", True), MemoryDriver.actions)

        await self.application.dispatch(SystemSuspending())
        await asyncio.wait_for(self.application._suspend_task, timeout=1)
        self.assertFalse(MemoryDriver.state.power)
        self.assertIn(("power", False), MemoryDriver.actions)

    async def test_steam_resume_does_not_power_on_when_state_is_unknown(self):
        self.save_settings()
        await self.application.dispatch(SetSleepWake(True, False))
        MemoryDriver.state.power = None

        await self.application.dispatch(SystemResumed())
        await asyncio.wait_for(self.application._resume_task, timeout=1)

        self.assertIsNone(MemoryDriver.state.power)
        self.assertNotIn(("power", True), MemoryDriver.actions)

    async def test_steam_resume_retries_after_receiver_reconnects(self):
        self.save_settings()
        await self.application.dispatch(SetSleepWake(True, False))
        MemoryDriver.state.power = False
        MemoryDriver.fail_hosts = {"receiver"}

        async def reconnect_on_retry(seconds):
            self.clock.value += seconds
            MemoryDriver.fail_hosts = set()
            await asyncio.sleep(0)

        self.application.sleep = reconnect_on_retry
        await self.application.dispatch(SystemResumed())
        await asyncio.wait_for(self.application._resume_task, timeout=1)

        self.assertTrue(MemoryDriver.state.power)
        self.assertEqual(MemoryDriver.actions.count(("power", True)), 1)

    async def test_sleep_wake_does_not_use_driver_without_power_capability(self):
        class VolumeOnlyDriver(MemoryDriver):
            key = "volume_only"
            capabilities = frozenset({VOLUME})

        self.client.registry = [VolumeOnlyDriver]
        self.save_settings(
            {
                "version": 4,
                "receiver": {
                    "driver": "volume_only",
                    "config": {"host": "receiver"},
                    "id": "stable-id",
                },
                "cap": None,
                "late_cap": None,
                "late": {"active": False},
                "games": {},
                "sleep_wake": {
                    "wake_on_resume": True,
                    "off_on_suspend": True,
                },
            }
        )
        snapshot = await self.application.snapshot()
        self.assertFalse(snapshot["sleep_wake"]["supports_power"])

        await self.application.dispatch(SystemResumed())
        await asyncio.wait_for(self.application._resume_task, timeout=1)
        await self.application.dispatch(SystemSuspending())
        await asyncio.wait_for(self.application._suspend_task, timeout=1)

        self.assertNotIn(("power", True), MemoryDriver.actions)
        self.assertNotIn(("power", False), MemoryDriver.actions)


if __name__ == "__main__":
    unittest.main()
