#!/bin/sh
# Opens the live demo console. Needs Python 3.10 or newer, nothing else.
cd "$(dirname "$0")" && exec python3 -m rca_agent "$@"
