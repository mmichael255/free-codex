# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

An HTTP proxy that translates OpenAI's **Responses API** (`/v1/responses`) requests into DeepSeek's **Chat Completions API** (`/v1/chat/completions`) format. Built with Flask.

## Commands

```bash
# Install dependencies
pip install -r requirements.txt

# Run the proxy server
python proxy.py
# Listens on 127.0.0.1:8787 by default (configure in config.toml)
```

No test suite or linting is configured yet.

Full architecture documentation (in Chinese): [`docs/architecture.md`](docs/architecture.md)

## Architecture

```
config.toml          →  config_manager.py  →  proxy.py
  (settings)              (loader + singleton)   (Flask app, uses config)
```

### `config_manager.py` — Config loading
- Reads TOML from `config.toml` alongside the script.
- Uses Python 3.11+ `tomllib`, falling back to the `tomli` package.
- `Config.get("server.port")` — dot-separated key access into nested TOML sections.
- Module-level `config` singleton is imported by `proxy.py`.

### `proxy.py` — The proxy server
- **`/v1/responses` (POST)** — the main endpoint. Translates Responses API request bodies (with `input` messages array) into Chat Completions format. Supports both streaming (SSE) and non-streaming responses.
- **`/v1/models` (GET)** — proxies the upstream `/v1/models`; returns a hardcoded fallback list if the upstream call fails.
- **Message conversion** (`convert_messages`): flattens Responses API's list-of-content-parts into a single string per message. Handles `tool_result` parts from system messages specially.
- **Streaming** (`convert_stream`): SSE generator that emits `response.created`, `response.output_item.added`, `response.content_part.added`, `response.output_item.done`, and `response.completed` events per the Responses API streaming spec.
- **Non-streaming** (`convert_response`): converts a Chat Completions response into a Responses API `response.created` shaped object.

### `config.toml`
- `[server]` — host and port for the Flask app.
- `[api]` — DeepSeek API key, base URL, and request timeout.
- `[models]` — list of available model IDs and a default model.
