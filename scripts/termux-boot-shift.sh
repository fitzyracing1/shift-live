#!/data/data/com.termux/files/usr/bin/sh
# Termux:Boot script for shift-live.
# Copy to ~/.termux/boot/shift-live.sh (or run: shift-live install-boot), chmod 700 it,
# and install the Termux:Boot app from F-Droid, opening it once.
termux-wake-lock 2>/dev/null || true
shift-live start --port 8765
