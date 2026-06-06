# Free-Codex Proxy

A lightweight translation proxy that lets [Codex CLI](https://github.com/openai/codex) use [DeepSeek](https://deepseek.com) as its backend — with full support for thinking mode, tool calls, JSON output, context caching, and more.

## What it does

Codex speaks the **Responses API** (`/v1/responses`). DeepSeek speaks the **Chat Completions API** (`/v1/chat/completions`). This proxy sits between them and translates every request and response on the fly:

- **Request translation**: messages, tools, `response_format`, streaming flags, `user` → `user_id`
- **Response translation**: SSE event streams and JSON responses mapped to Responses API format
- **Model metadata**: `/v1/models` enriched with capabilities from config so Codex knows what each model supports

## Supported features

| Feature | Status |
|---|---|
| Thinking mode (`reasoning.effort`) | ✅ |
| Tool calls (including parallel) | ✅ |
| JSON output (`response_format`) | ✅ |
| Context caching (`user` → `user_id`) | ✅ |
| Strict mode tools (beta endpoint) | ✅ |
| Chat prefix completion (beta endpoint) | ✅ |
| Vision / multimodal | ❌ Not supported by DeepSeek |

## Quick start

### 1. Get a DeepSeek API key

Sign up at [platform.deepseek.com](https://platform.deepseek.com) and grab your key.

### 2. Configure

```bash
cp config.example.toml config.toml
```

Edit `config.toml`:

```toml
[api]
key = "sk-your-deepseek-key-here"
base_url = "https://api.deepseek.com"

[models]
available = ["DeepSeek-V4-pro", "DeepSeek-V4-flash"]
default = "DeepSeek-V4-pro"
```

### 3. Install dependencies

```bash
pip install flask requests
```

### 4. Run the proxy

```bash
python proxy.py
```

The proxy starts on `http://127.0.0.1:8787`.

### 5. Point Codex at it

```bash
codex --base-url http://127.0.0.1:8787
```

Or set it in your Codex config so it persists across sessions.

## How it fits DeepSeek

### Model ID normalization

DeepSeek's API returns model IDs in lowercase (`deepseek-v4-pro`), but Codex may use mixed-case names (`DeepSeek-V4-pro`) from your config. The proxy normalizes model IDs everywhere — in responses, SSE events, and the `/v1/models` listing — so Codex always finds matching model metadata.

### Responses API → Chat Completions

Codex sends requests shaped like this:

```json
{
  "model": "DeepSeek-V4-pro",
  "input": [
    {"type": "message", "role": "user", "content": "Hello"}
  ],
  "tools": [...],
  "reasoning": {"effort": "high"},
  "stream": true
}
```

The proxy converts them to DeepSeek's Chat Completions format:

```json
{
  "model": "DeepSeek-V4-pro",
  "messages": [{"role": "user", "content": "Hello"}],
  "tools": [{"type": "function", "function": {...}}],
  "thinking": {"type": "enabled"},
  "reasoning_effort": "high",
  "stream": true
}
```

And maps the streaming/non-streaming responses back into the Responses API SSE event format that Codex expects.

### Thinking mode

When Codex sends `"reasoning": {"effort": "high"}`, the proxy sets `"thinking": {"type": "enabled"}` and passes the effort level as `reasoning_effort`. DeepSeek returns `reasoning_content` in its response, which the proxy threads into the appropriate SSE events (`response.output_text.delta` and `response.output_item.done`).

### Tool calls with strict mode

If any tool in the request has `"strict": true` on its function definition, the proxy automatically switches to DeepSeek's beta endpoint (`https://api.deepseek.com/beta`), where strict mode is supported.

### Chat prefix completion

When the last assistant message has `"prefix": true`, the proxy preserves it and routes the request to the beta endpoint. DeepSeek will complete the partial assistant message rather than generating from scratch.

## Config reference

### `[server]`

| Key | Default | Description |
|---|---|---|
| `host` | `127.0.0.1` | Bind address |
| `port` | `8787` | Listen port |

### `[api]`

| Key | Default | Description |
|---|---|---|
| `key` | — | DeepSeek API key (required) |
| `base_url` | `https://api.deepseek.com` | DeepSeek API base URL |
| `timeout` | `30` | Request timeout in seconds |

### `[models]`

| Key | Description |
|---|---|
| `available` | List of model names Codex can use |
| `default` | Fallback model when none specified |

### `[model_properties."Model-Name"]`

Declares what each model supports so Codex can enable/disable features accordingly.

| Property | Type | Description |
|---|---|---|
| `context_window` | int | Max input tokens |
| `max_output_tokens` | int | Max output tokens |
| `supports_tool_calls` | bool | Tool/function calling |
| `supports_parallel_tool_calls` | bool | Multiple tool calls per turn |
| `supports_reasoning` | bool | Thinking/reasoning mode |
| `supports_reasoning_summaries` | bool | Reasoning summaries (not supported by DeepSeek) |
| `supports_json_output` | bool | `response_format: json_object` |
| `supports_context_caching` | bool | `user`-based cache isolation |
| `input_modalities` | list | e.g. `["text"]` |
