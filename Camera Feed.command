#!/bin/sh
# caffeinate -s keeps a plugged-in Mac awake while this window is open, so your phone can reach it.
cd "$(dirname "$0")" && exec caffeinate -s python3 server.py
