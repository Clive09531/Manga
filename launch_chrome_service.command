#!/bin/bash
cd "$(dirname "$0")"
exec ./launch.command --headless "$@"
