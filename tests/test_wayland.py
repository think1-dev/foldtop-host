"""Unit tests for the Wayland portal backend, restore-token persistence,
ultrawide coordinate mapping, input injection, and PipeWire capture description."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from foldtop_host import capture
from foldtop_host import protocol as P
from foldtop_host.protocol import Msg
from foldtop_host.wayland import (
    CURSOR_EMBEDDED,
    DEVICE_ALL,
    PERSIST_UNTIL_REVOKED,
    PORTAL_REMOTE_DESKTOP,
    PORTAL_SCREEN_CAST,
    SOURCE_MONITOR,
    WaylandConsentDenied,
    WaylandInjector,
    WaylandPortalSession,
    WaylandScreenLocked,
    load_restore_token,
)
from tests.helpers import HAVE_GST, SMPTE_SOURCE, ServerHarness


class _FakePortalBus:
    """In-memory mock of _PortalBus for deterministic Wayland portal tests."""

    def __init__(
        self,
        *,
        streams: list[tuple[int, dict[str, Any]]] | None = None,
        restore_token_out: str = "tok-after-approval",
        start_response: int = 0,
        reject_tokens: set[str] | None = None,
    ) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.notifies: list[tuple[str, tuple[Any, ...]]] = []
        self.closed_sessions: list[str] = []
        self.streams = streams if streams is not None else [
            (77, {"position": (0, 0), "size": (5120, 1440), "id": "DP-1"}),
        ]
        self.restore_token_out = restore_token_out
        self.start_response = start_response
        self.reject_tokens = reject_tokens or set()
        self._pipe_r, self._pipe_w = os.pipe()
        self._last_token_seen: str | None = None

    def close_pipes(self) -> None:
        for fd in (self._pipe_r, self._pipe_w):
            try:
                os.close(fd)
            except OSError:
                pass

    def call_request(self, interface, method, args_sig, args, options, timeout=15.0):
        self.calls.append((interface, method, dict(options)))
        if method == "CreateSession":
            return 0, {"session_handle": "/org/freedesktop/portal/desktop/session/1/foldtop"}
        if method == "SelectDevices":
            self._last_token_seen = options.get("restore_token")
            if self._last_token_seen in self.reject_tokens:
                return 2, {}
            return 0, {}
        if method == "SelectSources":
            return 0, {}
        if method == "Start":
            if self.start_response != 0:
                return self.start_response, {}
            out: dict[str, Any] = {"streams": self.streams, "devices": DEVICE_ALL}
            if self.restore_token_out:
                out["restore_token"] = self.restore_token_out
            return 0, out
        raise AssertionError(f"unexpected call {interface}.{method}")

    def open_pipewire_remote(self, session_handle: str) -> int:
        return os.dup(self._pipe_r)

    def call_session_notify(self, method: str, sig: str, args: tuple[Any, ...]) -> None:
        self.notifies.append((method, args))

    def close_session(self, session_handle: str) -> None:
        self.closed_sessions.append(session_handle)


class WaylandPortalTests(unittest.TestCase):
    def test_first_session_persists_restore_token_and_second_reuses_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            bus1 = _FakePortalBus(restore_token_out="tok-reboot-safe")
            try:
                sess1 = WaylandPortalSession(state, bus_factory=lambda: bus1, lock_check=lambda: False)
                streams = sess1.ensure_started()
                self.assertEqual(len(streams), 1)
                self.assertEqual(streams[0].node_id, 77)
                self.assertEqual((streams[0].width, streams[0].height), (5120, 1440))
                self.assertTrue(streams[0].primary)

                # Verify portal options
                sel_dev = [opts for iface, m, opts in bus1.calls if iface == PORTAL_REMOTE_DESKTOP and m == "SelectDevices"][0]
                self.assertEqual(sel_dev["types"], DEVICE_ALL)
                self.assertEqual(sel_dev["persist_mode"], PERSIST_UNTIL_REVOKED)
                self.assertNotIn("restore_token", sel_dev)

                sel_src = [opts for iface, m, opts in bus1.calls if iface == PORTAL_SCREEN_CAST and m == "SelectSources"][0]
                self.assertEqual(sel_src["types"], SOURCE_MONITOR)
                self.assertEqual(sel_src["cursor_mode"], CURSOR_EMBEDDED)
                self.assertEqual(sel_src["persist_mode"], PERSIST_UNTIL_REVOKED)

                # Token saved with 0600 permissions
                self.assertEqual(load_restore_token(state), "tok-reboot-safe")
                token_path = state / "wayland-restore-token"
                self.assertEqual(token_path.stat().st_mode & 0o777, 0o600)

                dup_fd = sess1.dup_pipewire_fd()
                self.assertGreaterEqual(dup_fd, 0)
                os.close(dup_fd)
                sess1.close()
                self.assertEqual(len(bus1.closed_sessions), 1)
            finally:
                bus1.close_pipes()

            # Simulate reconnect after reboot: new session reads saved token and passes it
            bus2 = _FakePortalBus(restore_token_out="tok-reboot-safe-2")
            try:
                sess2 = WaylandPortalSession(state, bus_factory=lambda: bus2, lock_check=lambda: False)
                sess2.ensure_started()
                sel_dev2 = [opts for iface, m, opts in bus2.calls if m == "SelectDevices"][0]
                self.assertEqual(sel_dev2.get("restore_token"), "tok-reboot-safe")
                self.assertEqual(load_restore_token(state), "tok-reboot-safe-2")
                sess2.close()
            finally:
                bus2.close_pipes()

    def test_stale_restore_token_is_cleared_and_retried(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "wayland-restore-token").write_text("stale-tok\n")
            buses: list[_FakePortalBus] = []

            def make_bus():
                b = _FakePortalBus(restore_token_out="fresh-tok", reject_tokens={"stale-tok"})
                buses.append(b)
                return b

            try:
                sess = WaylandPortalSession(state, bus_factory=make_bus, lock_check=lambda: False)
                streams = sess.ensure_started()
                self.assertEqual(len(streams), 1)
                self.assertEqual(len(buses), 2)
                self.assertEqual(load_restore_token(state), "fresh-tok")
                sess.close()
            finally:
                for b in buses:
                    b.close_pipes()

    def test_cancelled_prompt_raises_consent_denied(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bus = _FakePortalBus(start_response=1)
            try:
                sess = WaylandPortalSession(Path(tmp), bus_factory=lambda: bus, lock_check=lambda: False)
                with self.assertRaises(WaylandConsentDenied):
                    sess.ensure_started()
            finally:
                bus.close_pipes()

    def test_locked_screen_raises_screen_locked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bus = _FakePortalBus()
            try:
                sess = WaylandPortalSession(Path(tmp), bus_factory=lambda: bus, lock_check=lambda: True)
                with self.assertRaises(WaylandScreenLocked):
                    sess.ensure_started()
                self.assertEqual(bus.calls, [])
            finally:
                bus.close_pipes()


class WaylandInjectorTests(unittest.TestCase):
    def test_ultrawide_abs_motion_buttons_scroll_keys_text_and_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bus = _FakePortalBus(streams=[(99, {"position": (0, 0), "size": (5120, 1440), "id": "G9"})])
            try:
                sess = WaylandPortalSession(Path(tmp), bus_factory=lambda: bus, lock_check=lambda: False)
                streams = sess.ensure_started()
                inj = WaylandInjector(sess)
                inj.set_stream(streams[0].node_id, streams[0].width, streams[0].height)

                inj.apply([
                    P.MoveAbs(0, 0),
                    P.MoveAbs(65535, 65535),
                    P.Button(1, True),
                    P.Scroll(0, 120),
                    P.Key(0x04, True),      # HID 'a' -> evdev 30
                    P.Text("Hi"),
                ])

                methods = [m for m, _a in bus.notifies]
                self.assertEqual(methods[:5], [
                    "NotifyPointerMotionAbsolute",
                    "NotifyPointerMotionAbsolute",
                    "NotifyPointerButton",
                    "NotifyPointerAxisDiscrete",
                    "NotifyKeyboardKeycode",
                ])

                # Check ultrawide bounds (5120x1440)
                _, args0 = bus.notifies[0]
                self.assertEqual(args0[2], 99)
                self.assertAlmostEqual(args0[3], 0.0)
                self.assertAlmostEqual(args0[4], 0.0)

                _, args1 = bus.notifies[1]
                self.assertEqual(args1[2], 99)
                self.assertAlmostEqual(args1[3], 5119.0)
                self.assertAlmostEqual(args1[4], 1439.0)

                # Left button -> evdev BTN_LEFT (272)
                self.assertEqual(bus.notifies[2][1][2:], (272, 1))
                # Scroll down -> axis 0, +1
                self.assertEqual(bus.notifies[3][1][2:], (0, 1))
                # HID 0x04 ('a') -> evdev 30
                self.assertEqual(bus.notifies[4][1][2:], (30, 1))
                # Text "Hi" -> 4 NotifyKeyboardKeysym calls (H down/up, i down/up)
                keysym_calls = [(m, a[2:]) for m, a in bus.notifies[5:]]
                self.assertEqual(keysym_calls, [
                    ("NotifyKeyboardKeysym", (ord("H"), 1)),
                    ("NotifyKeyboardKeysym", (ord("H"), 0)),
                    ("NotifyKeyboardKeysym", (ord("i"), 1)),
                    ("NotifyKeyboardKeysym", (ord("i"), 0)),
                ])

                # ReleaseAll releases held key (30) and button (272)
                bus.notifies.clear()
                inj.release_all()
                self.assertEqual([(m, a[2:]) for m, a in bus.notifies], [
                    ("NotifyKeyboardKeycode", (30, 0)),
                    ("NotifyPointerButton", (272, 0)),
                ])
                self.assertEqual(inj.held_keys, frozenset())
                self.assertEqual(inj.held_buttons, frozenset())
                sess.close()
            finally:
                bus.close_pipes()

    def test_pipewire_capture_description(self) -> None:
        desc = capture.build_description(
            region=(0, 0, 5120, 1440),
            width=2560,
            height=720,
            fps=60,
            encoder_element="x264enc",
            codec="h264",
            show_pointer=True,
            pipewire_fd=42,
            pipewire_node=77,
        )
        self.assertIn("pipewiresrc name=src fd=42 path=77 do-timestamp=true", desc)
        self.assertNotIn("ximagesrc", desc)
        self.assertIn("width=2560,height=720", desc)


class WaylandServerIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_mismatch_refuses_stream_and_allows_one_tap_switch(self) -> None:
        with mock.patch("foldtop_host.display_server.detect_live_session", return_value="x11"):
            async with ServerHarness(display_server="wayland", audio=False, clipboard=False) as h:
                client, creds = await h.paired_client()
                ds = client.auth_ok.get("displayServer")
                self.assertEqual(ds, {
                    "configured": "wayland",
                    "live": "x11",
                    "effective": "wayland",
                    "mismatch": True,
                })
                # Sending START while mismatched must return BYE(display-server-mismatch), never a blank stream
                client._send_json(Msg.START, {
                    "monitor": "primary", "maxWidth": 1280, "maxHeight": 720,
                    "fps": 30, "bitrateKbps": 4000, "codec": "h264", "cursor": "local",
                })
                await asyncio.wait_for(client.eof.wait(), 5.0)
                self.assertIsNotNone(client.bye)
                self.assertEqual(client.bye["reason"], "display-server-mismatch")
                self.assertEqual(client.bye["configured"], "wayland")
                self.assertEqual(client.bye["live"], "x11")
                self.assertIn("X11", client.bye["detail"])
                await client.close()

                # Reconnect and send SET_DISPLAY_SERVER to switch to x11 without re-pairing
                client2 = await h.device_client(creds)
                client2._send_json(Msg.SET_DISPLAY_SERVER, {"mode": "x11"})
                await asyncio.wait_for(client2.eof.wait(), 5.0)
                self.assertIsNotNone(client2.bye)
                self.assertEqual(client2.bye["reason"], "display-server-changed")
                await client2.close()

                # Verify persisted in config.json and active on reconnect
                saved = json.loads((h.dir / "config.json").read_text())
                self.assertEqual(saved["displayServer"], "x11")

                client3 = await h.device_client(creds)
                self.assertEqual(client3.auth_ok["displayServer"]["configured"], "x11")
                self.assertFalse(client3.auth_ok["displayServer"]["mismatch"])
                await client3.close()

    async def test_wayland_locked_screen_sends_screen_locked_bye(self) -> None:
        bus = _FakePortalBus()
        try:
            with mock.patch("foldtop_host.display_server.detect_live_session", return_value="wayland"):
                async with ServerHarness(display_server="auto", audio=False, clipboard=False) as h:
                    h.server._wayland_portal_factory = lambda: WaylandPortalSession(
                        h.dir, bus_factory=lambda: bus, lock_check=lambda: True,
                    )
                    client, _creds = await h.paired_client()
                    self.assertEqual(client.auth_ok["displayServer"]["effective"], "wayland")
                    client._send_json(Msg.START, {
                        "monitor": "primary", "maxWidth": 1280, "maxHeight": 720,
                        "fps": 30, "bitrateKbps": 4000, "codec": "h264", "cursor": "local",
                    })
                    await asyncio.wait_for(client.eof.wait(), 5.0)
                    self.assertIsNotNone(client.bye)
                    self.assertEqual(client.bye["reason"], "screen-locked")
                    self.assertIn("locked", client.bye["detail"].lower())
                    await client.close()
        finally:
            bus.close_pipes()

    @unittest.skipUnless(HAVE_GST, "GStreamer required")
    async def test_wayland_stream_and_ultrawide_input(self) -> None:
        bus = _FakePortalBus(streams=[(88, {"position": (0, 0), "size": (5120, 1440), "id": "OdysseyG9"})])
        try:
            with mock.patch("foldtop_host.display_server.detect_live_session", return_value="wayland"):
                async with ServerHarness(
                    display_server="auto",
                    test_source=SMPTE_SOURCE,
                    audio=False,
                    clipboard=False,
                ) as h:
                    h.server._wayland_portal_factory = lambda: WaylandPortalSession(
                        h.dir, bus_factory=lambda: bus, lock_check=lambda: False,
                    )
                    client, _creds = await h.paired_client()
                    client._send_json(Msg.START, {
                        "monitor": "primary", "maxWidth": 1920, "maxHeight": 1080,
                        "fps": 30, "bitrateKbps": 4000, "codec": "h264", "cursor": "local",
                    })
                    frame = await asyncio.wait_for(client.frames.get(), 10.0)
                    self.assertIsNotNone(frame)
                    cfg = client.stream_config
                    self.assertIsNotNone(cfg)
                    self.assertEqual(cfg["cursor"], "video")
                    self.assertEqual(cfg["monitor"]["name"], "OdysseyG9")
                    self.assertEqual(cfg["monitor"]["width"], 5120)
                    self.assertEqual(cfg["monitor"]["height"], 1440)

                    # Send ultrawide MoveAbs and verify it reaches the mock portal
                    client._send(Msg.INPUT, P.encode_input([P.MoveAbs(65535, 32768)]))
                    for _ in range(40):
                        if bus.notifies:
                            break
                        await asyncio.sleep(0.05)
                    self.assertTrue(bus.notifies)
                    method, args = bus.notifies[0]
                    self.assertEqual(method, "NotifyPointerMotionAbsolute")
                    self.assertEqual(args[2], 88)
                    self.assertAlmostEqual(args[3], 5119.0)
                    await client.close()
        finally:
            bus.close_pipes()


if __name__ == "__main__":
    unittest.main()
