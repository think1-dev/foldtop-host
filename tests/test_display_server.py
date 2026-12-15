"""Tests for display-server selection, live session detection, and mismatch handling."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from foldtop_host.config import Config
from foldtop_host.display_server import (
    DISPLAY_SERVER_AUTO,
    DISPLAY_SERVER_WAYLAND,
    DISPLAY_SERVER_X11,
    detect_live_session,
    normalize_display_server,
    resolve_display_server,
)


class DisplayServerTests(unittest.TestCase):
    def test_normalize_valid_and_invalid(self) -> None:
        self.assertEqual(normalize_display_server(None), DISPLAY_SERVER_AUTO)
        self.assertEqual(normalize_display_server(""), DISPLAY_SERVER_AUTO)
        self.assertEqual(normalize_display_server("Auto"), DISPLAY_SERVER_AUTO)
        self.assertEqual(normalize_display_server("WAYLAND"), DISPLAY_SERVER_WAYLAND)
        self.assertEqual(normalize_display_server(" x11 "), DISPLAY_SERVER_X11)
        with self.assertRaises(ValueError):
            normalize_display_server("mir")

    def test_detect_prefers_xdg_session_type(self) -> None:
        called = []
        self.assertEqual(
            detect_live_session({"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0"}, loginctl=lambda s: called.append(s)),
            DISPLAY_SERVER_WAYLAND,
        )
        self.assertEqual(called, [])
        self.assertEqual(
            detect_live_session({"XDG_SESSION_TYPE": "x11", "WAYLAND_DISPLAY": "wayland-0"}, loginctl=lambda s: called.append(s)),
            DISPLAY_SERVER_X11,
        )
        self.assertEqual(called, [])

    def test_detect_falls_back_to_loginctl(self) -> None:
        seen: list[str] = []

        def fake_loginctl(sid: str):
            seen.append(sid)
            return "wayland"

        self.assertEqual(
            detect_live_session({"XDG_SESSION_ID": "42"}, loginctl=fake_loginctl),
            DISPLAY_SERVER_WAYLAND,
        )
        self.assertEqual(seen, ["42"])

    def test_detect_falls_back_to_display_env_vars(self) -> None:
        self.assertEqual(
            detect_live_session({"WAYLAND_DISPLAY": "wayland-0"}, loginctl=lambda _s: None),
            DISPLAY_SERVER_WAYLAND,
        )
        self.assertEqual(
            detect_live_session({"DISPLAY": ":0"}, loginctl=lambda _s: None),
            DISPLAY_SERVER_X11,
        )
        self.assertIsNone(detect_live_session({}, loginctl=lambda _s: None))

    def test_resolve_auto_never_mismatches(self) -> None:
        r = resolve_display_server("auto", env={"XDG_SESSION_TYPE": "wayland"}, loginctl=lambda _s: None)
        self.assertEqual(r.configured, "auto")
        self.assertEqual(r.live, "wayland")
        self.assertEqual(r.effective, "wayland")
        self.assertFalse(r.mismatch)
        self.assertIsNone(r.mismatch_message)

    def test_resolve_manual_matching(self) -> None:
        r = resolve_display_server("x11", env={"XDG_SESSION_TYPE": "x11"}, loginctl=lambda _s: None)
        self.assertEqual(r.effective, "x11")
        self.assertFalse(r.mismatch)

    def test_resolve_manual_mismatch(self) -> None:
        r = resolve_display_server("x11", env={"XDG_SESSION_TYPE": "wayland"}, loginctl=lambda _s: None)
        self.assertEqual(r.configured, "x11")
        self.assertEqual(r.live, "wayland")
        self.assertEqual(r.effective, "x11")
        self.assertTrue(r.mismatch)
        self.assertIn("X11", r.mismatch_message or "")
        self.assertIn("Wayland", r.mismatch_message or "")

    def test_config_save_and_load_preserves_other_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "config.json").write_text(json.dumps({"port": 47899, "name": "Engine"}) + "\n")
            Config.save_setting(state, "displayServer", "wayland")
            cfg = Config.load(state)
            self.assertEqual(cfg.port, 47899)
            self.assertEqual(cfg.name, "Engine")
            self.assertEqual(cfg.display_server, "wayland")


if __name__ == "__main__":
    unittest.main()
