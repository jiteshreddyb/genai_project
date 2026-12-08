#!/bin/sh
set -eu

ollama serve &
server=$!
trap 'kill "$server" 2>/dev/null || true' EXIT
trap 'exit 0' TERM INT

export OLLAMA_HOST=127.0.0.1:11434
attempt=0
until ollama list >/dev/null 2>&1; do
    if ! kill -0 "$server" 2>/dev/null || [ "$attempt" -ge 30 ]; then
        echo "Ollama failed to start" >&2
        exit 1
    fi
    attempt=$((attempt + 1))
    sleep 1
done

if ! ollama show "$OLLAMA_MODEL" >/dev/null 2>&1; then
    ollama pull "$OLLAMA_MODEL"
fi
wait "$server"
