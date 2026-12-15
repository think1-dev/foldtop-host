"""Wayland screen capture, input injection, lock-state detection, and clipboard
via xdg-desktop-portal (ScreenCast + RemoteDesktop) and PipeWire.

Works on GNOME (49/50+, Ubuntu 25.10/26.04+), KDE Plasma, and wlroots compositors
without touching GDM or system display-server settings.

All D-Bus calls go through a small `_PortalBus` abstraction so the entire portal
handshake, restore-token persistence, monitor discovery, and input mapping are
unit-tested cleanly even on an X11 workstation.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from . import protocol as P
from .keymap import ScrollAccumulator, hid_to_evdev, text_keysyms

log = logging.getLogger("foldtop.wayland")

PORTAL_BUS_NAME = "org.freedesktop.portal.Desktop"
PORTAL_OBJECT_PATH = "/org/freedesktop/portal/desktop"
PORTAL_REMOTE_DESKTOP = "org.freedesktop.portal.RemoteDesktop"
PORTAL_SCREEN_CAST = "org.freedesktop.portal.ScreenCast"
PORTAL_REQUEST = "org.freedesktop.portal.Request"
PORTAL_SESSION = "org.freedesktop.portal.Session"

# Device bitmask for RemoteDesktop.SelectDevices
DEVICE_KEYBOARD = 1
DEVICE_POINTER = 2
DEVICE_ALL = DEVICE_KEYBOARD | DEVICE_POINTER

# Source bitmask for ScreenCast.SelectSources
SOURCE_MONITOR = 1

# Cursor modes for ScreenCast.SelectSources
CURSOR_HIDDEN = 1
CURSOR_EMBEDDED = 2

# Persist modes for portal sessions (2 = persist until explicitly revoked)
PERSIST_UNTIL_REVOKED = 2

# Linux evdev pointer button codes (input-event-codes.h)
_EVDEV_BUTTONS = {
    1: 0x110,  # BTN_LEFT (272)
    2: 0x112,  # BTN_MIDDLE (274)
    3: 0x111,  # BTN_RIGHT (273)
}

_AXIS_VERTICAL = 0
_AXIS_HORIZONTAL = 1
_MAX_SCROLL_STEPS = 40

RESTORE_TOKEN_FILENAME = "wayland-restore-token"


class WaylandError(RuntimeError):
    """Raised when the Wayland portal session or input backend fails."""


class WaylandConsentDenied(WaylandError):
    """Raised when the user cancels or denies the workstation portal prompt."""


class WaylandScreenLocked(WaylandError):
    """Raised when the Wayland session is locked and cannot grant screen access."""


@dataclass(frozen=True)
class WaylandStream:
    """One monitor stream returned by ScreenCast / RemoteDesktop Start."""
    node_id: int
    name: str
    x: int
    y: int
    width: int
    height: int
    primary: bool = False

    def contains(self, px: int, py: int) -> bool:
        return self.x <= px < self.x + self.width and self.y <= py < self.y + self.height


# --------------------------------------------------------------------------- restore token storage

def load_restore_token(state_dir: Path) -> Optional[str]:
    path = state_dir / RESTORE_TOKEN_FILENAME
    try:
        token = path.read_text().strip()
        return token or None
    except OSError:
        return None


def save_restore_token(state_dir: Path, token: str) -> None:
    if not token:
        return
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / RESTORE_TOKEN_FILENAME
    tmp = state_dir / f".{RESTORE_TOKEN_FILENAME}.tmp"
    old_umask = os.umask(0o177)
    try:
        tmp.write_text(token + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        os.umask(old_umask)


def clear_restore_token(state_dir: Path) -> None:
    try:
        (state_dir / RESTORE_TOKEN_FILENAME).unlink()
    except FileNotFoundError:
        pass


# --------------------------------------------------------------------------- D-Bus / portal probe & lock check

def portal_available() -> tuple[bool, str]:
    """Check whether xdg-desktop-portal exposes ScreenCast + RemoteDesktop on the session bus."""
    try:
        from gi.repository import Gio, GLib
    except Exception as exc:
        return False, f"PyGObject (python3-gi) not available ({exc})"
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    except Exception as exc:
        return False, f"session D-Bus unavailable ({exc})"
    missing: list[str] = []
    versions: dict[str, int] = {}
    for iface in (PORTAL_SCREEN_CAST, PORTAL_REMOTE_DESKTOP):
        try:
            res = bus.call_sync(
                PORTAL_BUS_NAME,
                PORTAL_OBJECT_PATH,
                "org.freedesktop.DBus.Properties",
                "Get",
                GLib.Variant("(ss)", (iface, "version")),
                GLib.VariantType("(v)"),
                Gio.DBusCallFlags.NONE,
                3000,
                None,
            )
            versions[iface.rsplit(".", 1)[-1]] = int(res.unpack()[0])
        except Exception:
            missing.append(iface.rsplit(".", 1)[-1])
    if missing:
        return False, f"missing portal interface(s): {', '.join(missing)} (install xdg-desktop-portal and your desktop's portal backend)"
    desc = ", ".join(f"{k} v{v}" for k, v in versions.items())
    return True, desc


def is_screen_locked() -> bool:
    """Best-effort check whether the graphical session screen is currently locked."""
    try:
        from gi.repository import Gio, GLib

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        for service, path, iface in (
            ("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver", "org.gnome.ScreenSaver"),
            ("org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver", "org.freedesktop.ScreenSaver"),
        ):
            try:
                res = bus.call_sync(
                    service, path, iface, "GetActive",
                    None, GLib.VariantType("(b)"),
                    Gio.DBusCallFlags.NONE, 1000, None,
                )
                if bool(res.unpack()[0]):
                    return True
            except Exception:
                continue
    except Exception:
        pass
    try:
        sid = (os.environ.get("XDG_SESSION_ID") or "").strip() or "auto"
        out = subprocess.run(
            ["loginctl", "show-session", sid, "-p", "LockedHint", "--value"],
            capture_output=True, text=True, timeout=2,
        )
        if out.returncode == 0 and out.stdout.strip().lower() == "yes":
            return True
    except (OSError, subprocess.SubprocessError):
        pass
    return False


# --------------------------------------------------------------------------- D-Bus transport

class _PortalBus:
    """Thin wrapper over Gio.DBusConnection for xdg-desktop-portal calls."""

    def __init__(self) -> None:
        from gi.repository import Gio, GLib

        self._Gio = Gio
        self._GLib = GLib
        self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        unique = self._bus.get_unique_name() or ""
        self._sender = unique.lstrip(":").replace(".", "_")

    def _new_token(self, prefix: str = "foldtop") -> str:
        return f"{prefix}_{uuid.uuid4().hex[:12]}"

    def _request_path(self, token: str) -> str:
        return f"/org/freedesktop/portal/desktop/request/{self._sender}/{token}"

    def _to_variant_dict(self, options: dict[str, Any]):
        GLib = self._GLib
        out = {}
        for k, v in options.items():
            if isinstance(v, GLib.Variant):
                out[k] = v
            elif isinstance(v, bool):
                out[k] = GLib.Variant("b", v)
            elif isinstance(v, int):
                out[k] = GLib.Variant("u", v)
            elif isinstance(v, str):
                out[k] = GLib.Variant("s", v)
            else:
                raise TypeError(f"unsupported portal option {k}={v!r}")
        return out

    def call_request(
        self,
        interface: str,
        method: str,
        args_sig: str,
        args: tuple[Any, ...],
        options: dict[str, Any],
        timeout: float = 15.0,
    ) -> tuple[int, dict[str, Any]]:
        """Invoke a portal method that returns a Request handle and wait for its Response signal."""
        Gio, GLib = self._Gio, self._GLib
        token = self._new_token()
        req_path = self._request_path(token)
        opts = dict(options)
        opts["handle_token"] = token

        result_box: list[tuple[int, dict[str, Any]]] = []
        done = threading.Event()
        ctx = GLib.MainContext.new()
        loop = GLib.MainLoop.new(ctx, False)

        def on_response(_conn, _sender, _path, _iface, _signal, params):
            code, results = params.unpack()
            result_box.append((int(code), dict(results)))
            done.set()
            loop.quit()

        sub_id = self._bus.signal_subscribe(
            PORTAL_BUS_NAME,
            PORTAL_REQUEST,
            "Response",
            req_path,
            None,
            Gio.DBusSignalFlags.NO_MATCH_RULE,
            on_response,
        )
        timed_out = False

        def on_timeout():
            nonlocal timed_out
            timed_out = True
            loop.quit()
            return False

        timeout_src = GLib.timeout_source_new(int(timeout * 1000))
        timeout_src.set_callback(on_timeout)
        timeout_src.attach(ctx)

        try:
            full_sig = f"({args_sig}a{{sv}})"
            vdict = self._to_variant_dict(opts)
            self._bus.call_sync(
                PORTAL_BUS_NAME,
                PORTAL_OBJECT_PATH,
                interface,
                method,
                GLib.Variant(full_sig, (*args, vdict)),
                GLib.VariantType("(o)"),
                Gio.DBusCallFlags.NONE,
                10000,
                None,
            )
            if not done.is_set():
                ctx.push_thread_default()
                try:
                    loop.run()
                finally:
                    ctx.pop_thread_default()
        finally:
            timeout_src.destroy()
            self._bus.signal_unsubscribe(sub_id)

        if timed_out or not result_box:
            raise WaylandError(f"timed out waiting for {interface}.{method} approval")
        return result_box[0]

    def open_pipewire_remote(self, session_handle: str) -> int:
        Gio, GLib = self._Gio, self._GLib
        res, fd_list = self._bus.call_with_unix_fd_list_sync(
            PORTAL_BUS_NAME,
            PORTAL_OBJECT_PATH,
            PORTAL_SCREEN_CAST,
            "OpenPipeWireRemote",
            GLib.Variant("(oa{sv})", (session_handle, {})),
            GLib.VariantType("(h)"),
            Gio.DBusCallFlags.NONE,
            10000,
            None,
            None,
        )
        if fd_list is None:
            raise WaylandError("OpenPipeWireRemote did not return a file descriptor")
        idx = int(res.unpack()[0])
        fd = fd_list.get(idx)
        return os.dup(fd)

    def call_session_notify(self, method: str, sig: str, args: tuple[Any, ...]) -> None:
        Gio, GLib = self._Gio, self._GLib
        self._bus.call_sync(
            PORTAL_BUS_NAME,
            PORTAL_OBJECT_PATH,
            PORTAL_REMOTE_DESKTOP,
            method,
            GLib.Variant(sig, args),
            None,
            Gio.DBusCallFlags.NONE,
            2000,
            None,
        )

    def close_session(self, session_handle: str) -> None:
        Gio = self._Gio
        try:
            self._bus.call_sync(
                PORTAL_BUS_NAME,
                session_handle,
                PORTAL_SESSION,
                "Close",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                2000,
                None,
            )
        except Exception:
            pass


# --------------------------------------------------------------------------- Portal Session Manager

def _parse_streams(raw_streams: Any) -> list[WaylandStream]:
    streams: list[WaylandStream] = []
    if not raw_streams:
        return streams
    for idx, entry in enumerate(raw_streams):
        node_id, props = entry
        props = dict(props) if props else {}
        pos = props.get("position") or (0, 0)
        size = props.get("size") or (1920, 1080)
        x, y = int(pos[0]), int(pos[1])
        w, h = max(int(size[0]), 2), max(int(size[1]), 2)
        raw_id = props.get("id")
        name = str(raw_id) if raw_id else f"wayland-{idx}"
        streams.append(WaylandStream(
            node_id=int(node_id),
            name=name,
            x=x, y=y, width=w, height=h,
            primary=(idx == 0),
        ))
    return streams


class WaylandPortalSession:
    """Owns one combined RemoteDesktop + ScreenCast portal session and its PipeWire fd.

    Thread-safe: may be queried from executor threads (monitors, PipeWire fd) and the
    input-injection thread.
    """

    def __init__(
        self,
        state_dir: Path,
        *,
        bus_factory: Optional[Callable[[], Any]] = None,
        lock_check: Optional[Callable[[], bool]] = None,
        start_timeout: float = 60.0,
    ) -> None:
        self._state_dir = state_dir
        self._bus_factory = bus_factory or _PortalBus
        self._lock_check = lock_check or is_screen_locked
        self._start_timeout = start_timeout
        self._lock = threading.RLock()
        self._bus: Any = None
        self._session_handle: Optional[str] = None
        self._pw_fd: int = -1
        self._streams: list[WaylandStream] = []
        self._devices: int = 0

    @property
    def active(self) -> bool:
        with self._lock:
            return self._session_handle is not None and self._pw_fd >= 0 and bool(self._streams)

    @property
    def streams(self) -> list[WaylandStream]:
        with self._lock:
            return list(self._streams)

    @property
    def session_handle(self) -> Optional[str]:
        with self._lock:
            return self._session_handle

    def ensure_started(self) -> list[WaylandStream]:
        """Start the portal session if not already active; returns available monitor streams."""
        with self._lock:
            if self.active:
                return list(self._streams)
            if self._lock_check():
                raise WaylandScreenLocked("Workstation screen is locked — unlock it to resume.")
            token = load_restore_token(self._state_dir)
            try:
                return self._start_once(token)
            except WaylandError:
                if token is not None:
                    # Stale or revoked restore token: clear it and retry once so the user gets a fresh prompt.
                    log.info("Wayland restore token was rejected; retrying with a fresh approval prompt")
                    clear_restore_token(self._state_dir)
                    self.close()
                    if self._lock_check():
                        raise WaylandScreenLocked("Workstation screen is locked — unlock it to resume.")
                    return self._start_once(None)
                raise

    def _start_once(self, restore_token: Optional[str]) -> list[WaylandStream]:
        bus = self._bus_factory()
        self._bus = bus

        # 1. CreateSession
        session_token = f"foldtop_sess_{uuid.uuid4().hex[:12]}"
        code, res = bus.call_request(
            PORTAL_REMOTE_DESKTOP, "CreateSession", "", (),
            {"session_handle_token": session_token},
            timeout=10.0,
        )
        if code != 0 or not res.get("session_handle"):
            raise WaylandError(f"RemoteDesktop.CreateSession failed (response={code})")
        handle = str(res["session_handle"])
        self._session_handle = handle

        # 2. SelectDevices (keyboard + pointer, persistent across reboots)
        dev_opts: dict[str, Any] = {
            "types": DEVICE_ALL,
            "persist_mode": PERSIST_UNTIL_REVOKED,
        }
        if restore_token:
            dev_opts["restore_token"] = restore_token
        code, _res = bus.call_request(
            PORTAL_REMOTE_DESKTOP, "SelectDevices", "o", (handle,),
            dev_opts,
            timeout=10.0,
        )
        if code != 0:
            self.close()
            raise WaylandError(f"RemoteDesktop.SelectDevices failed (response={code})")

        # 3. SelectSources (monitors, cursor embedded in video, persistent)
        src_opts: dict[str, Any] = {
            "types": SOURCE_MONITOR,
            "multiple": True,
            "cursor_mode": CURSOR_EMBEDDED,
            "persist_mode": PERSIST_UNTIL_REVOKED,
        }
        code, _res = bus.call_request(
            PORTAL_SCREEN_CAST, "SelectSources", "o", (handle,),
            src_opts,
            timeout=10.0,
        )
        if code != 0:
            self.close()
            raise WaylandError(f"ScreenCast.SelectSources failed (response={code})")

        # 4. Start (shows one-time approval prompt on first run; silent with restore_token)
        code, res = bus.call_request(
            PORTAL_REMOTE_DESKTOP, "Start", "os", (handle, ""),
            {},
            timeout=self._start_timeout,
        )
        if code == 1:
            self.close()
            if self._lock_check():
                raise WaylandScreenLocked("Workstation screen is locked — unlock it to resume.")
            raise WaylandConsentDenied(
                "Screen-sharing permission was cancelled on the workstation. "
                "Approve the prompt on the computer to connect."
            )
        if code != 0:
            self.close()
            if self._lock_check():
                raise WaylandScreenLocked("Workstation screen is locked — unlock it to resume.")
            raise WaylandError(f"RemoteDesktop.Start failed (response={code})")

        new_token = res.get("restore_token")
        if isinstance(new_token, str) and new_token:
            save_restore_token(self._state_dir, new_token)
            log.info("saved Wayland restore token for unattended reconnect")

        streams = _parse_streams(res.get("streams"))
        if not streams:
            self.close()
            raise WaylandError("the Wayland portal returned no monitor streams")

        pw_fd = bus.open_pipewire_remote(handle)
        self._pw_fd = pw_fd
        self._streams = streams
        self._devices = int(res.get("devices", DEVICE_ALL))
        log.info("Wayland portal session ready (%d monitor stream(s), devices=0x%x)",
                 len(streams), self._devices)
        return list(streams)

    def dup_pipewire_fd(self) -> int:
        """Return a duplicated PipeWire fd for a GStreamer pipewiresrc element to own."""
        with self._lock:
            if self._pw_fd < 0:
                raise WaylandError("Wayland portal session is not active")
            return os.dup(self._pw_fd)

    def notify(self, method: str, sig: str, args: tuple[Any, ...]) -> None:
        with self._lock:
            bus = self._bus
            handle = self._session_handle
            if bus is None or handle is None:
                return
            bus.call_session_notify(method, sig, (handle, *args))

    def close(self) -> None:
        with self._lock:
            fd, self._pw_fd = self._pw_fd, -1
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            handle, self._session_handle = self._session_handle, None
            bus, self._bus = self._bus, None
            self._streams = []
            self._devices = 0
            if bus is not None and handle is not None:
                bus.close_session(handle)


# --------------------------------------------------------------------------- Wayland Input Injector

class WaylandInjector:
    """Pointer and keyboard injection through xdg-desktop-portal RemoteDesktop.

    Exposes the same interface as X11's `inject.Injector` (`apply`, `set_region`,
    `release_all`, `was_recent_abs`, `cleanup_idle`, `close`).
    """

    def __init__(self, portal: WaylandPortalSession) -> None:
        self._portal = portal
        self._stream_node_id: int = 0
        self._region = (0, 0, 1920, 1080)
        self._held_keys: set[int] = set()
        self._held_buttons: set[int] = set()
        self._scroll = ScrollAccumulator()

    def set_stream(self, node_id: int, width: int, height: int) -> None:
        self._stream_node_id = int(node_id)
        self._region = (0, 0, max(int(width), 1), max(int(height), 1))

    def set_region(self, x: int, y: int, width: int, height: int) -> None:
        self._region = (x, y, max(int(width), 1), max(int(height), 1))
        if not self._stream_node_id:
            streams = self._portal.streams
            if streams:
                self._stream_node_id = streams[0].node_id

    def was_recent_abs(self, _x: int, _y: int) -> bool:
        return False

    def cleanup_idle(self) -> None:
        pass

    def close(self) -> None:
        self.release_all()

    def apply(self, events: Iterable[P.InputEvent]) -> None:
        for ev in events:
            if isinstance(ev, P.MoveAbs):
                self.move_abs(ev.x, ev.y)
            elif isinstance(ev, P.MoveRel):
                self.move_rel(ev.dx, ev.dy)
            elif isinstance(ev, P.Button):
                self.button(ev.button, ev.down)
            elif isinstance(ev, P.Scroll):
                self.scroll(ev.dx, ev.dy)
            elif isinstance(ev, P.Key):
                self.key(ev.usage, ev.down)
            elif isinstance(ev, P.Text):
                self.type_text(ev.text)
            elif isinstance(ev, P.ReleaseAll):
                self.release_all()

    def abs_to_stream_coords(self, x: int, y: int) -> tuple[float, float]:
        """Map normalised 0..65535 phone coordinates onto the active stream's logical pixels."""
        _rx, _ry, rw, rh = self._region
        sx = (x * (rw - 1)) / 65535.0 if rw > 1 else 0.0
        sy = (y * (rh - 1)) / 65535.0 if rh > 1 else 0.0
        return sx, sy

    def move_abs(self, x: int, y: int) -> None:
        node_id = self._stream_node_id
        if not node_id:
            streams = self._portal.streams
            if not streams:
                return
            node_id = streams[0].node_id
            self._stream_node_id = node_id
        sx, sy = self.abs_to_stream_coords(x, y)
        self._portal.notify(
            "NotifyPointerMotionAbsolute",
            "(oa{sv}udd)",
            ({}, node_id, sx, sy),
        )

    def move_rel(self, dx: int, dy: int) -> None:
        if dx or dy:
            self._portal.notify(
                "NotifyPointerMotion",
                "(oa{sv}dd)",
                ({}, float(dx), float(dy)),
            )

    def button(self, button: int, down: bool) -> None:
        evdev_btn = _EVDEV_BUTTONS.get(button)
        if evdev_btn is None:
            return
        if down:
            self._held_buttons.add(evdev_btn)
        else:
            self._held_buttons.discard(evdev_btn)
        self._portal.notify(
            "NotifyPointerButton",
            "(oa{sv}iu)",
            ({}, evdev_btn, 1 if down else 0),
        )

    def scroll(self, dx: int, dy: int) -> None:
        cx, cy = self._scroll.add(dx, dy)
        if cy:
            steps = max(-_MAX_SCROLL_STEPS, min(_MAX_SCROLL_STEPS, cy))
            self._portal.notify(
                "NotifyPointerAxisDiscrete",
                "(oa{sv}ui)",
                ({}, _AXIS_VERTICAL, steps),
            )
        if cx:
            steps = max(-_MAX_SCROLL_STEPS, min(_MAX_SCROLL_STEPS, cx))
            self._portal.notify(
                "NotifyPointerAxisDiscrete",
                "(oa{sv}ui)",
                ({}, _AXIS_HORIZONTAL, steps),
            )

    def key(self, usage: int, down: bool) -> None:
        evdev_code = hid_to_evdev(usage)
        if not evdev_code:
            return
        if down:
            self._held_keys.add(evdev_code)
        elif evdev_code in self._held_keys:
            self._held_keys.discard(evdev_code)
        else:
            return
        self._portal.notify(
            "NotifyKeyboardKeycode",
            "(oa{sv}iu)",
            ({}, evdev_code, 1 if down else 0),
        )

    def type_text(self, text: str) -> None:
        for keysym in text_keysyms(text):
            self._portal.notify("NotifyKeyboardKeysym", "(oa{sv}iu)", ({}, keysym, 1))
            self._portal.notify("NotifyKeyboardKeysym", "(oa{sv}iu)", ({}, keysym, 0))

    def release_all(self) -> None:
        for code in sorted(self._held_keys):
            self._portal.notify("NotifyKeyboardKeycode", "(oa{sv}iu)", ({}, code, 0))
        for btn in sorted(self._held_buttons):
            self._portal.notify("NotifyPointerButton", "(oa{sv}iu)", ({}, btn, 0))
        self._held_keys.clear()
        self._held_buttons.clear()
        self._scroll.reset()

    @property
    def held_keys(self) -> frozenset[int]:
        return frozenset(self._held_keys)

    @property
    def held_buttons(self) -> frozenset[int]:
        return frozenset(self._held_buttons)


# --------------------------------------------------------------------------- Wayland Clipboard (wl-clipboard)

class WaylandClipboard:
    """Clipboard bridge for Wayland using wl-copy / wl-paste (optional).

    Matches the subset of `clipboard.Clipboard` used by `FoldtopServer`.
    """

    def __init__(self, on_change: Callable[[str], None]) -> None:
        self._on_change = on_change
        self._running = False
        self._stopping = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_from_phone: Optional[str] = None
        self._last_seen: Optional[str] = None
        self._lock = threading.Lock()

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> None:
        if not (shutil.which("wl-copy") and shutil.which("wl-paste")):
            raise WaylandError("wl-clipboard (wl-copy / wl-paste) is not installed")
        self._stopping.clear()
        self._running = True
        self._thread = threading.Thread(target=self._poll, name="foldtop-wl-clipboard", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stopping.set()
        self._running = False
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=2.0)

    def set_text(self, text: str, primary: bool = False) -> bool:
        if not self._running:
            return False
        text = text.replace("\x00", "")
        if not text:
            return False
        with self._lock:
            self._last_from_phone = text
            self._last_seen = text
        try:
            subprocess.run(["wl-copy", "--"], input=text.encode("utf-8"), timeout=2, check=False)
            if primary:
                subprocess.run(["wl-copy", "--primary", "--"], input=text.encode("utf-8"), timeout=2, check=False)
            return True
        except (OSError, subprocess.SubprocessError):
            return False

    def _poll(self) -> None:
        while not self._stopping.wait(0.75):
            try:
                res = subprocess.run(
                    ["wl-paste", "--no-newline", "--type", "text/plain;charset=utf-8"],
                    capture_output=True, timeout=1.5,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if res.returncode != 0 or not res.stdout:
                continue
            text = res.stdout.decode("utf-8", "replace").replace("\x00", "")
            if not text:
                continue
            with self._lock:
                if text == self._last_seen or text == self._last_from_phone:
                    continue
                self._last_seen = text
                self._last_from_phone = None
            try:
                self._on_change(text)
            except Exception:
                log.exception("Wayland clipboard listener failed")
