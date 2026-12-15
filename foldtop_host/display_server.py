"""Display-server selection and live session detection (Auto-detect, Wayland, or X11).

Pure Python with no desktop library imports so `config`, `doctor`, and tests can
inspect the session without opening an X11 or D-Bus connection.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from typing import Callable, Mapping, Optional

DISPLAY_SERVER_AUTO = "auto"
DISPLAY_SERVER_WAYLAND = "wayland"
DISPLAY_SERVER_X11 = "x11"
VALID_DISPLAY_SERVERS = (DISPLAY_SERVER_AUTO, DISPLAY_SERVER_WAYLAND, DISPLAY_SERVER_X11)

_LABELS = {
    DISPLAY_SERVER_AUTO: "Auto-detect",
    DISPLAY_SERVER_WAYLAND: "Wayland",
    DISPLAY_SERVER_X11: "X11",
}


def normalize_display_server(value: Optional[str]) -> str:
    """Normalise a configured display-server choice to 'auto', 'wayland', or 'x11'."""
    if value is None:
        return DISPLAY_SERVER_AUTO
    cleaned = str(value).strip().lower()
    if not cleaned:
        return DISPLAY_SERVER_AUTO
    if cleaned in VALID_DISPLAY_SERVERS:
        return cleaned
    raise ValueError(f"invalid display server {value!r} (expected auto, wayland, or x11)")


def display_server_label(mode: Optional[str]) -> str:
    if mode is None:
        return "unknown"
    return _LABELS.get(mode, mode)


def _run_loginctl(session_id: str) -> Optional[str]:
    try:
        out = subprocess.run(
            ["loginctl", "show-session", session_id, "-p", "Type", "--value"],
            capture_output=True, text=True, timeout=3,
        )
        if out.returncode == 0 and isinstance(out.stdout, str):
            val = out.stdout.strip().lower()
            if val in (DISPLAY_SERVER_WAYLAND, DISPLAY_SERVER_X11):
                return val
            if val.startswith("type="):
                val = val.split("=", 1)[1].strip()
                if val in (DISPLAY_SERVER_WAYLAND, DISPLAY_SERVER_X11):
                    return val
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def detect_live_session(
    env: Optional[Mapping[str, str]] = None,
    *,
    loginctl: Optional[Callable[[str], Optional[str]]] = None,
) -> Optional[str]:
    """Return the active graphical session type: 'wayland', 'x11', or None.

    Checks $XDG_SESSION_TYPE first, then `loginctl show-session <id> -p Type`,
    then falls back to $WAYLAND_DISPLAY / $DISPLAY.
    """
    environ = os.environ if env is None else env
    xdg = (environ.get("XDG_SESSION_TYPE") or "").strip().lower()
    if xdg in (DISPLAY_SERVER_WAYLAND, DISPLAY_SERVER_X11):
        return xdg

    runner = _run_loginctl if loginctl is None else loginctl
    session_id = (environ.get("XDG_SESSION_ID") or "").strip() or "auto"
    detected = runner(session_id)
    if detected in (DISPLAY_SERVER_WAYLAND, DISPLAY_SERVER_X11):
        return detected

    if (environ.get("WAYLAND_DISPLAY") or "").strip():
        return DISPLAY_SERVER_WAYLAND
    if (environ.get("DISPLAY") or "").strip():
        return DISPLAY_SERVER_X11
    return None


@dataclass(frozen=True)
class ResolvedDisplayServer:
    configured: str                 # "auto" | "wayland" | "x11"
    live: Optional[str]             # "wayland" | "x11" | None
    effective: Optional[str]        # backend to use ("wayland" | "x11" | None)
    mismatch: bool                  # True when configured explicitly disagrees with live

    @property
    def mismatch_message(self) -> Optional[str]:
        if not self.mismatch:
            return None
        return (
            f"Foldtop is configured for {display_server_label(self.configured)}, "
            f"but this workstation is running {display_server_label(self.live)}."
        )

    def to_json(self) -> dict[str, object]:
        return {
            "configured": self.configured,
            "live": self.live,
            "effective": self.effective,
            "mismatch": self.mismatch,
        }


def resolve_display_server(
    configured: Optional[str],
    *,
    env: Optional[Mapping[str, str]] = None,
    loginctl: Optional[Callable[[str], Optional[str]]] = None,
) -> ResolvedDisplayServer:
    """Combine the saved display-server setting with the live graphical session."""
    mode = normalize_display_server(configured)
    live = detect_live_session(env=env, loginctl=loginctl)
    if mode == DISPLAY_SERVER_AUTO:
        return ResolvedDisplayServer(configured=mode, live=live, effective=live, mismatch=False)
    mismatch = live in (DISPLAY_SERVER_WAYLAND, DISPLAY_SERVER_X11) and live != mode
    return ResolvedDisplayServer(configured=mode, live=live, effective=mode, mismatch=mismatch)
