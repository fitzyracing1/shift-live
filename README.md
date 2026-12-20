# shift-live

Option 3 of [Shift](https://github.com/fitzyracing1/shift): **build and wire Termux into your phone as a live, always-on MCP**.

`shift-live` is a self-healing watchdog supervisor. It starts [shift-mcp](https://github.com/fitzyracing1/shift-mcp) as a Streamable HTTP server on loopback plus a `cloudflared` quick tunnel, checks `/health` on an interval, restarts a crashed or unhealthy server (and an exited tunnel) with exponential backoff, records the tunnel URL, and writes status to `~/.config/shift-live/status.json` (`0600`, never contains the token). It can autostart with Termux:Boot and runs a live end-to-end MCP handshake check.

Python 3.9+ standard library only. MIT licensed.

Siblings: [shift-mcp](https://github.com/fitzyracing1/shift-mcp), [shift-connect](https://github.com/fitzyracing1/shift-connect), [shift-bridge](https://github.com/fitzyracing1/shift-bridge).

## Install (Termux)

~~~sh
sh scripts/install-live.sh          # installs python, git, termux-api, cloudflared, shift-mcp, shift-live
sh scripts/install-live.sh --boot   # also installs the Termux:Boot autostart script
~~~

Or manually:

~~~sh
pkg install python git termux-api cloudflared
pip install git+https://github.com/fitzyracing1/shift-mcp git+https://github.com/fitzyracing1/shift-live
~~~

## Use

~~~sh
shift-live start                 # start the supervisor in the background (--port 8765, --no-tunnel, --enable GROUP)
shift-live status                # human view of status.json (--json)
shift-live check                 # /health + MCP initialize/tools/list against the local server
shift-live check --url https://xyz.trycloudflare.com
shift-live run                   # run the supervisor in the foreground
shift-live stop
shift-live doctor
shift-live install-boot          # write ~/.termux/boot/shift-live.sh
~~~

The remote endpoint is shown by `shift-live status` once cloudflared prints its URL. Clients send `Authorization: Bearer <token>`; the token is the shift-mcp token (`shift-mcp token`).

## Autostart on boot

1. Install the **Termux:Boot** app from F-Droid and open it once.
2. Run `shift-live install-boot` (or copy `scripts/termux-boot-shift.sh` to `~/.termux/boot/shift-live.sh` and `chmod 700` it).
3. Optionally run `termux-wake-lock` so Android does not suspend Termux.

The quick-tunnel URL changes whenever cloudflared restarts, so check `shift-live status` for the current endpoint.

## Supervision behaviour

- Health check every `--interval` seconds (default 5). After a startup grace period, 3 failed `/health` checks restart the server.
- Restart delay grows exponentially: 1, 2, 4, ... seconds, capped at 60.
- If the server restarts, the tunnel is restarted too.
- If `cloudflared` is missing, the server keeps running locally and the log says to run `pkg install cloudflared`.
- Files in `~/.config/shift-live/` (override with `SHIFT_LIVE_DIR`): `status.json`, `shift-live.log`, `supervisor.pid`.

## Development

~~~sh
python3 -m unittest discover -s tests -v
~~~

## License

MIT (c) 2026 Joshua Almeida (fitzyracing1)
