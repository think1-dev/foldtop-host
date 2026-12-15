#!/usr/bin/env bash
# Foldtop host installer.
#
#   ./install.sh                              show what would be done — changes nothing
#   ./install.sh --apply                      install the systemd user unit (does not enable or start it)
#                                             and the `foldtop-host` command in ~/.local/bin
#   ./install.sh --apply --display-server M   save display server mode (auto, wayland, or x11)
#
# Nothing here needs root, and nothing here touches GDM or system display-server config.
# The unit runs the package straight from this directory.
set -euo pipefail

HOST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_SRC="$HOST_DIR/foldtop-host.service"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT_DST="$UNIT_DIR/foldtop-host.service"
STATE_DIR="${FOLDTOP_STATE_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/foldtop}"
BIN_DIR="$HOME/.local/bin"
BIN_DST="$BIN_DIR/foldtop-host"

APPLY=0
DISPLAY_SERVER=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --apply)
      APPLY=1
      shift
      ;;
    --display-server)
      if [[ $# -lt 2 ]]; then
        echo "error: --display-server requires auto, wayland, or x11" >&2
        exit 2
      fi
      DISPLAY_SERVER="$2"
      shift 2
      ;;
    --display-server=*)
      DISPLAY_SERVER="${1#*=}"
      shift
      ;;
    *)
      echo "usage: $0 [--apply] [--display-server auto|wayland|x11]" >&2
      exit 2
      ;;
  esac
done

if [[ -n "$DISPLAY_SERVER" ]]; then
  case "$DISPLAY_SERVER" in
    auto|wayland|x11) ;;
    *)
      echo "error: --display-server must be auto, wayland, or x11 (got '$DISPLAY_SERVER')" >&2
      exit 2
      ;;
  esac
fi

say() { printf '%s\n' "$*"; }
run() {
  if (( APPLY )); then
    say "  + $*"
    "$@"
  else
    say "  would run: $*"
  fi
}

if (( APPLY )); then
  say "Foldtop host — installing"
else
  say "Foldtop host — dry run (nothing is changed; pass --apply to install)"
fi
say
say "1. Display server"
DETECTED_SESSION="$(cd "$HOST_DIR" && /usr/bin/python3 -c 'from foldtop_host.display_server import detect_live_session; print(detect_live_session() or "unknown")')"
say "  Detected graphical session: $DETECTED_SESSION"
if [[ -z "$DISPLAY_SERVER" ]]; then
  if (( APPLY )) && [[ -t 0 ]]; then
    printf "  Display server [1=Auto-detect (default), 2=Wayland, 3=X11]: "
    read -r CHOICE || CHOICE=""
    case "$CHOICE" in
      ""|1|auto|Auto) DISPLAY_SERVER="auto" ;;
      2|wayland|Wayland) DISPLAY_SERVER="wayland" ;;
      3|x11|X11) DISPLAY_SERVER="x11" ;;
      *)
        say "  Unrecognised choice '$CHOICE'; using Auto-detect."
        DISPLAY_SERVER="auto"
        ;;
    esac
  else
    DISPLAY_SERVER="auto"
  fi
fi
say "  Selected display server: $DISPLAY_SERVER"
say
say "2. Checking this machine"
if ! (cd "$HOST_DIR" && /usr/bin/python3 -m foldtop_host doctor --display-server "$DISPLAY_SERVER"); then
  say
  say "   doctor reported problems; fix them first (see above)."
  if (( APPLY )); then exit 1; fi
fi
say
say "3. State directory & configuration (TLS key, paired devices, display server): $STATE_DIR"
run mkdir -p "$STATE_DIR"
run chmod 700 "$STATE_DIR"
if (( APPLY )); then
  (cd "$HOST_DIR" && /usr/bin/python3 -c '
import sys
from pathlib import Path
from foldtop_host.config import Config
Config.save_setting(Path(sys.argv[1]), "displayServer", sys.argv[2])
' "$STATE_DIR" "$DISPLAY_SERVER")
  say "  + saved displayServer=$DISPLAY_SERVER in $STATE_DIR/config.json"
else
  say "  would save: displayServer=$DISPLAY_SERVER in $STATE_DIR/config.json"
fi
say
say "4. systemd user unit: $UNIT_DST"
run mkdir -p "$UNIT_DIR"
if (( APPLY )); then
  sed "s|@FOLDTOP_HOST_DIR@|$HOST_DIR|g" "$UNIT_SRC" > "$UNIT_DST"
  say "  + wrote $UNIT_DST"
  systemctl --user daemon-reload
  say "  + systemctl --user daemon-reload"
else
  say "  would write: $UNIT_DST"
  say "               (from $UNIT_SRC with WorkingDirectory=$HOST_DIR)"
  say "  would run: systemctl --user daemon-reload"
fi
say
say "5. Command: $BIN_DST"
run mkdir -p "$BIN_DIR"
if (( APPLY )); then
  cat > "$BIN_DST" <<LAUNCHER
#!/bin/sh
# Written by Foldtop's install.sh: runs the companion from where it was installed.
PYTHONPATH="$HOST_DIR\${PYTHONPATH:+:\$PYTHONPATH}" exec /usr/bin/python3 -m foldtop_host "\$@"
LAUNCHER
  chmod 755 "$BIN_DST"
  say "  + wrote $BIN_DST"
else
  say "  would write: $BIN_DST (runs the companion from $HOST_DIR)"
fi
case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) say "  note: $BIN_DIR is not on your PATH yet; log out and in again, or run $BIN_DST directly." ;;
esac
say
say "Next steps (never done by this script):"
say "  systemctl --user enable --now foldtop-host   # start now and at every graphical login"
say "  foldtop-host pair                            # pairing code + QR for the iPhone"
say "  foldtop-host status                          # also: devices, unpair <name>, display-server, doctor"
say
say "Optional:"
say "  sudo apt install gstreamer1.0-plugins-bad         # NVENC hardware encoding (nvh264enc)"
say "  sudo ufw allow 47800/tcp                          # only if a firewall is active"
