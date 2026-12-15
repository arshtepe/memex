#!/bin/sh
# Start the Ollama daemon, then make sure the embedding model is present before we report healthy.
set -e
ollama serve &
pid=$!
until ollama list >/dev/null 2>&1; do sleep 1; done
ollama pull "${EMBED_MODEL:-nomic-embed-text}"
wait $pid
