set -eu
cd /models
if sha256sum --status --check /model.sha256; then
    exit 0
fi

export OLLAMA_HOST=127.0.0.1:11434
ollama serve &
server=$!
trap 'kill "$server" 2>/dev/null || true' EXIT
for attempt in 1 2 3 4 5 6 7 8 9 10; do
    if ollama list >/dev/null 2>&1; then
        break
    fi
    kill -0 "$server"
    sleep 1
done
ollama pull qwen3-embedding:0.6b
sha256sum --check /model.sha256
