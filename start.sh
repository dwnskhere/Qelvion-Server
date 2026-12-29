#!/usr/bin/env bash
while true; do
  uv run --no-dev python update.py
  uv run --no-dev python -m app
  code=$?
  [ "$code" -eq 42 ] || exit "$code"
done
