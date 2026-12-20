#!/data/data/com.termux/files/usr/bin/sh
# shift-live bootstrapper for Termux: installs prerequisites, shift-mcp and
# shift-live, and optionally a Termux:Boot autostart script.
#
# Usage (in Termux):
#   sh install-live.sh [--boot] [--no-tunnel] [--port 8765]
#
# Until the packages are on PyPI they are installed from GitHub.
set -eu

BOOT=0
TUNNEL_FLAG=""
PORT=8765
MCP_SPEC="${SHIFT_MCP_SPEC:-git+https://github.com/fitzyracing1/shift-mcp}"
LIVE_SPEC="${SHIFT_LIVE_SPEC:-git+https://github.com/fitzyracing1/shift-live}"

while [ $# -gt 0 ]; do
  case "$1" in
    --boot) BOOT=1; shift ;;
    --no-tunnel) TUNNEL_FLAG="--no-tunnel"; shift ;;
    --port) PORT="$2"; shift 2 ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

if [ -z "${PREFIX:-}" ] || ! printf '%s' "$PREFIX" | grep -q com.termux; then
  echo "Note: this does not look like Termux; continuing anyway." >&2
fi

if command -v pkg >/dev/null 2>&1; then
  echo "Installing Termux packages: python git termux-api cloudflared"
  pkg install -y python git termux-api || echo "pkg install failed; install python and git manually" >&2
  if [ -z "$TUNNEL_FLAG" ]; then
    pkg install -y cloudflared || echo "cloudflared not installed; rerun later or use --no-tunnel" >&2
  fi
else
  echo "pkg not found; make sure python3 and git are installed." >&2
fi

command -v python >/dev/null 2>&1 || { echo "python is required" >&2; exit 1; }

echo "Installing shift-mcp and shift-live"
python -m pip install --upgrade "$MCP_SPEC" "$LIVE_SPEC"

if [ "$BOOT" -eq 1 ]; then
  shift-live install-boot --port "$PORT" $TUNNEL_FLAG
fi

echo
echo "Done. Start the always-on server with:"
echo "  shift-live start --port $PORT $TUNNEL_FLAG"
echo "Check it with:"
echo "  shift-live status"
echo "  shift-live check --port $PORT"
echo "Stop it with:"
echo "  shift-live stop"
