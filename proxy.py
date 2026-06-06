#!/usr/bin/env python3
from flask import Flask, request, Response, stream_with_context
import requests
import json
import uuid
from config_manager import config

app = Flask(__name__)

API_KEY = config.get("api.key")
BASE_URL = config.get("api.base_url", "https://api.deepseek.com")


# ---- CORS ----
@app.after_request
def add_cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
    return resp


def _normalize_model_id(model_id):
    """Normalize DeepSeek's lowercase model IDs to match config's canonical names."""
    if not model_id:
        return model_id
    # Build reverse map from config's model_properties keys (case-insensitive)
    props = config.get("model_properties", {})
    for key in props:
        if key.lower() == model_id.lower():
            return key
    return model_id


@app.route("/v1/responses", methods=["POST"])
def proxy():
    body = request.get_json()

    stream = body.get("stream", True)
    messages, tools, tool_choice = extract_messages(body)

    chat_body = {
        "model": body.get("model", config.get("models.default", "DeepSeek-V4-flash")),
        "messages": messages,
        "stream": stream,
    }

    # ---- thinking / reasoning ----
    reasoning_body = body.get("reasoning") or {}
    if reasoning_body.get("effort"):
        chat_body["reasoning_effort"] = reasoning_body["effort"]

    thinking = body.get("thinking")
    if isinstance(thinking, dict) and thinking.get("type") == "enabled":
        chat_body["thinking"] = {"type": "enabled"}
    else:
        chat_body["thinking"] = {"type": "disabled"}

    if stream:
        chat_body["stream_options"] = {"include_usage": True}

    if "max_output_tokens" in body:
        chat_body["max_output_tokens"] = body["max_output_tokens"]

    if "temperature" in body:
        chat_body["temperature"] = body["temperature"]

    if "top_p" in body:
        chat_body["top_p"] = body["top_p"]

    if "response_format" in body:
        rf = body["response_format"]
        if isinstance(rf, dict) and rf.get("type") == "json_schema":
            return {
                "error": {
                    "message": "json_schema response_format is not supported by DeepSeek",
                    "type": "invalid_request_error",
                }
            }, 400
        chat_body["response_format"] = rf

    if "user" in body:
        chat_body["user_id"] = body["user"]

    if tools:
        chat_body["tools"] = tools
        if tool_choice != "auto":
            chat_body["tool_choice"] = tool_choice

    # Auto-detect strict mode tools or prefix completion → use beta endpoint
    base_url = BASE_URL
    if tools:
        for tool in tools:
            if isinstance(tool, dict) and tool.get("function", {}).get("strict"):
                base_url = "https://api.deepseek.com/beta"
                break
    if base_url == BASE_URL:
        for msg in messages:
            if isinstance(msg, dict) and msg.get("prefix") is True:
                base_url = "https://api.deepseek.com/beta"
                break

    headers = {"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"}

    resp = requests.post(
        f"{base_url}/v1/chat/completions",
        headers=headers,
        json=chat_body,
        stream=stream,
    )

    if resp.status_code != 200:
        error_body = resp.text
        try:
            error_body = resp.json()
        except Exception:
            pass
        if stream:
            # For streaming requests, return error as SSE response.failed
            response_id = f"resp_{uuid.uuid4().hex[:12]}"
            model = body.get("model", "")

            def error_stream():
                yield format_sse(
                    "response.failed",
                    {
                        "type": "response.failed",
                        "response": {
                            "id": response_id,
                            "object": "response",
                            "status": "failed",
                            "model": _normalize_model_id(model),
                            "error": {
                                "message": str(error_body),
                                "type": "upstream_error",
                            },
                            "output": [],
                            "usage": None,
                        },
                    },
                )

            return Response(
                error_stream(),
                mimetype="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        return {"error": error_body}, resp.status_code

    if not chat_body.get("stream"):
        data = resp.json()
        return convert_response(data)

    return Response(
        stream_with_context(convert_stream(resp.iter_lines())),
        mimetype="text/event-stream",
    )


@app.route("/v1/models", methods=["GET"])
def models():
    headers = {"Authorization": f"Bearer {API_KEY}"}
    try:
        resp = requests.get(f"{BASE_URL}/v1/models", headers=headers)
        if resp.status_code == 200:
            data = resp.json()
            return _enrich_models(data)
        return resp.json(), resp.status_code
    except:
        return _build_fallback_models()


def _enrich_models(data):
    """Merge model_properties from config into each model entry."""
    props = config.get("model_properties", {})
    for model in data.get("data", []):
        model_id = model.get("id", "")
        # Case-insensitive match (upstream may return different casing)
        for key, val in props.items():
            if key.lower() == model_id.lower():
                model["id"] = key  # Normalize to canonical name
                model["properties"] = val
                break
    return data


def _build_fallback_models():
    """Build models list from config when upstream is unreachable."""
    available = config.get("models.available", [])
    props = config.get("model_properties", {})
    data = []
    for name in available:
        entry = {"id": name, "object": "model"}
        for key, val in props.items():
            if key.lower() == name.lower():
                entry["properties"] = val
                break
        data.append(entry)
    return {"object": "list", "data": data}


def _clean_schema(obj):
    """Recursively remove JSON Schema fields that DeepSeek does not support."""
    if not isinstance(obj, dict):
        return obj
    cleaned = {}
    for k, v in obj.items():
        if k == "additionalProperties":
            continue
        if isinstance(v, dict):
            cleaned[k] = _clean_schema(v)
        elif isinstance(v, list):
            cleaned[k] = [_clean_schema(i) if isinstance(i, dict) else i for i in v]
        else:
            cleaned[k] = v
    return cleaned


def convert_tools(tools):
    """Convert Responses API tool format to Chat Completions API format.

    Responses API:  {type, name, description, parameters, ...}
    Chat Completions: {type, function: {name, description, parameters}}
    """
    if not tools:
        return None
    converted = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") != "function":
            continue
        func = {
            "name": tool.get("name", ""),
            "description": tool.get("description", ""),
        }
        if "parameters" in tool:
            func["parameters"] = _clean_schema(tool["parameters"])
        converted.append({"type": "function", "function": func})
    return converted


def format_sse(event_type, data):
    """Format a server-sent event with event: field per the SSE spec."""
    return f"event: {event_type}\ndata: {json.dumps(data)}\n\n"


def convert_response(data):
    try:
        choice = data["choices"][0]
    except (KeyError, IndexError, TypeError):
        return {
            "id": f"resp_{uuid.uuid4().hex[:16]}",
            "object": "response",
            "status": "completed",
            "model": data.get("model", ""),
            "output": [],
            "usage": {},
        }

    msg = choice.get("message", {})
    content = msg.get("content", "")

    output = []

    reasoning_content = msg.get("reasoning_content", "")

    if content:
        output_item = {
            "id": f"msg_{uuid.uuid4().hex[:12]}",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": content}],
        }
        if reasoning_content:
            output_item["reasoning_content"] = reasoning_content
        output.append(output_item)

    ds_usage = data.get("usage", {})
    return {
        "id": f"resp_{uuid.uuid4().hex[:16]}",
        "object": "response",
        "status": "completed",
        "model": _normalize_model_id(data.get("model", "")),
        "output": output,
        "usage": (
            {
                "input_tokens": ds_usage.get("prompt_tokens", 0),
                "output_tokens": ds_usage.get("completion_tokens", 0),
                "total_tokens": ds_usage.get("total_tokens", 0),
            }
            if ds_usage
            else {}
        ),
    }


def convert_stream(lines):
    response_id = f"resp_{uuid.uuid4().hex[:16]}"
    model = ""

    # Emit response.created + response.in_progress upfront
    yield format_sse(
        "response.created",
        {
            "type": "response.created",
            "response": {
                "id": response_id,
                "object": "response",
                "status": "in_progress",
                "model": model,
                "output": [],
            },
        },
    )
    yield format_sse(
        "response.in_progress",
        {
            "type": "response.in_progress",
            "response": {
                "id": response_id,
                "object": "response",
                "status": "in_progress",
            },
        },
    )

    # ---- State trackers ----
    text_item_id = f"item_{uuid.uuid4().hex[:12]}"
    full_text = ""
    full_reasoning = ""
    has_text = False
    text_started = False

    # Tool call accumulators: index → {id, name, arguments, item_id, started}
    tool_calls_acc = {}

    input_tokens = 0
    output_tokens = 0

    try:
        for raw_line in lines:
            if not raw_line:
                continue
            try:
                line = raw_line.decode("utf-8").strip()
            except UnicodeDecodeError:
                continue

            if not line.startswith("data: "):
                continue
            data_str = line[6:]
            if data_str == "[DONE]":
                continue

            try:
                chunk = json.loads(data_str)
            except json.JSONDecodeError:
                continue

            if "error" in chunk:
                err = chunk["error"]
                raise Exception(f"DeepSeek API error: {err.get('message', str(err))}")

            usage = chunk.get("usage")
            if usage:
                input_tokens = usage.get("prompt_tokens", 0)
                output_tokens = usage.get("completion_tokens", 0)

            choices = chunk.get("choices")
            if not choices or not isinstance(choices, list) or len(choices) == 0:
                continue

            delta = choices[0].get("delta", {})
            model = _normalize_model_id(chunk.get("model", model))

            # ---- reasoning_content (DeepSeek thinking mode) ----
            reasoning_delta = delta.get("reasoning_content", "")
            if reasoning_delta:
                full_reasoning += reasoning_delta

            # ---- Text content ----
            content = delta.get("content", "")
            if content:
                if not text_started:
                    text_started = True
                    has_text = True
                    # Lazily emit output_item.added + content_part.added
                    yield format_sse(
                        "response.output_item.added",
                        {
                            "type": "response.output_item.added",
                            "output_index": 0,
                            "item": {
                                "id": text_item_id,
                                "type": "message",
                                "status": "in_progress",
                                "role": "assistant",
                                "content": [],
                            },
                        },
                    )
                    yield format_sse(
                        "response.content_part.added",
                        {
                            "type": "response.content_part.added",
                            "item_id": text_item_id,
                            "output_index": 0,
                            "content_index": 0,
                            "part": {"type": "output_text", "text": ""},
                        },
                    )
                full_text += content
                yield format_sse(
                    "response.output_text.delta",
                    {
                        "type": "response.output_text.delta",
                        "delta": content,
                        "item_id": text_item_id,
                        "output_index": 0,
                        "content_index": 0,
                    },
                )

            # ---- Tool calls ----
            for tc in delta.get("tool_calls", []):
                idx = tc.get("index", 0)
                if idx not in tool_calls_acc:
                    item_id = f"item_{uuid.uuid4().hex[:12]}"
                    tool_calls_acc[idx] = {
                        "id": "",
                        "name": "",
                        "arguments": "",
                        "item_id": item_id,
                        "started": False,
                    }

                acc = tool_calls_acc[idx]
                if tc.get("id"):
                    acc["id"] = tc["id"]
                func = tc.get("function", {})
                if func.get("name"):
                    acc["name"] = func["name"]

                args_delta = func.get("arguments", "")
                if args_delta:
                    acc["arguments"] += args_delta
                    out_idx = (1 if has_text else 0) + sorted(
                        tool_calls_acc.keys()
                    ).index(idx)

                    if not acc["started"]:
                        acc["started"] = True
                        yield format_sse(
                            "response.output_item.added",
                            {
                                "type": "response.output_item.added",
                                "output_index": out_idx,
                                "item": {
                                    "id": acc["item_id"],
                                    "type": "function_call",
                                    "status": "in_progress",
                                    "call_id": acc["id"],
                                    "name": acc["name"],
                                    "arguments": "",
                                },
                            },
                        )

                    yield format_sse(
                        "response.function_call_arguments.delta",
                        {
                            "type": "response.function_call_arguments.delta",
                            "item_id": acc["item_id"],
                            "output_index": out_idx,
                            "delta": args_delta,
                        },
                    )

        # ===== Stream ended — emit completion events =====

        # Text completion
        if has_text:
            yield format_sse(
                "response.output_text.done",
                {
                    "type": "response.output_text.done",
                    "text": full_text,
                    "item_id": text_item_id,
                    "output_index": 0,
                    "content_index": 0,
                },
            )
            yield format_sse(
                "response.content_part.done",
                {
                    "type": "response.content_part.done",
                    "item_id": text_item_id,
                    "output_index": 0,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": full_text},
                },
            )
            text_output_item = {
                "id": text_item_id,
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": full_text}],
            }
            if full_reasoning:
                text_output_item["reasoning_content"] = full_reasoning
            yield format_sse(
                "response.output_item.done",
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": text_output_item,
                },
            )

        # Tool call completion
        output_items = []
        if has_text:
            output_items.append(
                {
                    "id": text_item_id,
                    "type": "message",
                    "status": "completed",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": full_text}],
                    **({"reasoning_content": full_reasoning} if full_reasoning else {}),
                }
            )

        for idx in sorted(tool_calls_acc.keys()):
            acc = tool_calls_acc[idx]
            out_idx = (1 if has_text else 0) + sorted(tool_calls_acc.keys()).index(idx)

            yield format_sse(
                "response.function_call_arguments.done",
                {
                    "type": "response.function_call_arguments.done",
                    "item_id": acc["item_id"],
                    "output_index": out_idx,
                    "arguments": acc["arguments"],
                },
            )

            func_item = {
                "id": acc["item_id"],
                "type": "function_call",
                "status": "completed",
                "call_id": acc["id"],
                "name": acc["name"],
                "arguments": acc["arguments"],
            }
            if full_reasoning:
                func_item["reasoning_content"] = full_reasoning
            yield format_sse(
                "response.output_item.done",
                {
                    "type": "response.output_item.done",
                    "output_index": out_idx,
                    "item": func_item,
                },
            )

            output_items.append(
                {
                    "id": acc["item_id"],
                    "type": "function_call",
                    "status": "completed",
                    "call_id": acc["id"],
                    "name": acc["name"],
                    "arguments": acc["arguments"],
                    **({"reasoning_content": full_reasoning} if full_reasoning else {}),
                }
            )

        # response.completed
        yield format_sse(
            "response.completed",
            {
                "type": "response.completed",
                "response": {
                    "id": response_id,
                    "object": "response",
                    "status": "completed",
                    "model": model,
                    "output": (
                        output_items
                        if output_items
                        else [
                            {
                                "id": text_item_id,
                                "type": "message",
                                "status": "completed",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": full_text}],
                                **(
                                    {"reasoning_content": full_reasoning}
                                    if full_reasoning
                                    else {}
                                ),
                            }
                        ]
                    ),
                    "usage": {
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                        "total_tokens": input_tokens + output_tokens,
                    },
                },
            },
        )

    except Exception as e:
        yield format_sse(
            "response.failed",
            {
                "type": "response.failed",
                "response": {
                    "id": response_id,
                    "object": "response",
                    "status": "failed",
                    "model": model,
                    "error": {"message": str(e), "type": "upstream_error"},
                    "output": [],
                    "usage": None,
                },
            },
        )

    yield "data: [DONE]\n\n"


def extract_messages(data):
    """
    Extract messages, tools, and tool_choice from a Responses API request body.
    Returns: (messages, tools, tool_choice)

    Handles:
      - instructions → system message
      - type: "function_call" → batched into assistant + tool_calls
      - type: "function_call_output" → role: "tool"
      - embedded tool_call content parts → tool_calls array
      - message reordering (tool msgs immediately after their assistant msg)
    """
    ROLE_MAP = {"developer": "system"}
    raw_tools = data.get("tools", [])
    tools = convert_tools(raw_tools)
    tool_choice = _convert_tool_choice(data.get("tool_choice"))

    # If the request already has "messages" (Chat Completions format), pass through
    if "input" not in data:
        if "messages" in data:
            return data["messages"], tools, tool_choice
        return [], tools, tool_choice

    inp = data["input"]

    # String input
    if isinstance(inp, str):
        messages = []
        if "instructions" in data and data["instructions"]:
            messages.append({"role": "system", "content": data["instructions"]})
        messages.append({"role": "user", "content": inp})
        return messages, tools, tool_choice

    if not isinstance(inp, list):
        return [], tools, tool_choice

    messages = []
    if "instructions" in data and data["instructions"]:
        messages.append({"role": "system", "content": data["instructions"]})

    pending_tool_calls = []  # accumulate consecutive function_call items
    pending_reasoning = ""  # reasoning_content carried by function_call

    def _flush_tool_calls():
        """Merge accumulated function_call items into one assistant message."""
        nonlocal pending_tool_calls, pending_reasoning
        if pending_tool_calls:
            msg = {
                "role": "assistant",
                "content": "",
                "tool_calls": pending_tool_calls,
            }
            if pending_reasoning:
                msg["reasoning_content"] = pending_reasoning
            messages.append(msg)
            pending_tool_calls = []
            pending_reasoning = ""

    for item in inp:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")

        if item_type == "message":
            _flush_tool_calls()
            role = item.get("role", "user")
            role = ROLE_MAP.get(role, role)
            content = item.get("content", "")

            if isinstance(content, list):
                texts = []
                tool_calls_in_msg = []
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    ptype = part.get("type")
                    if ptype in ("text", "input_text", "output_text"):
                        t = part.get("text", "")
                        if t.strip():
                            texts.append(t)
                    elif ptype == "tool_call":
                        tool_calls_in_msg.append(
                            {
                                "id": part.get("id", ""),
                                "type": "function",
                                "function": {
                                    "name": part.get("name", ""),
                                    "arguments": part.get("arguments", ""),
                                },
                            }
                        )
                text_content = "\n".join(texts)
                if tool_calls_in_msg:
                    msg = {"role": role, "content": text_content or ""}
                    msg["tool_calls"] = tool_calls_in_msg
                    if item.get("reasoning_content"):
                        msg["reasoning_content"] = item["reasoning_content"]
                    messages.append(msg)
                elif text_content:
                    msg = {"role": role, "content": text_content}
                    if item.get("reasoning_content"):
                        msg["reasoning_content"] = item["reasoning_content"]
                    messages.append(msg)
            elif isinstance(content, str) and content.strip():
                msg = {"role": role, "content": content.strip()}
                if item.get("reasoning_content"):
                    msg["reasoning_content"] = item["reasoning_content"]
                messages.append(msg)

        elif item_type == "function_call":
            pending_tool_calls.append(
                {
                    "id": item.get("call_id", ""),
                    "type": "function",
                    "function": {
                        "name": item.get("name", ""),
                        "arguments": item.get("arguments", ""),
                    },
                }
            )
            if item.get("reasoning_content") and not pending_reasoning:
                pending_reasoning = item["reasoning_content"]

        elif item_type == "function_call_output":
            _flush_tool_calls()
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": item.get("call_id", ""),
                    "content": item.get("output", ""),
                }
            )

    _flush_tool_calls()

    # ---- Reorder: ensure tool messages immediately follow their assistant ----
    # DeepSeek requires tool msgs right after the assistant msg with tool_calls.
    # Codex may inject system msgs (e.g. approval notices) between them.
    reordered = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            expected_ids = {tc["id"] for tc in msg["tool_calls"]}
            tool_msgs = []
            non_tool_msgs = []
            j = i + 1
            while j < len(messages) and expected_ids:
                nxt = messages[j]
                if (
                    nxt.get("role") == "tool"
                    and nxt.get("tool_call_id") in expected_ids
                ):
                    expected_ids.remove(nxt["tool_call_id"])
                    tool_msgs.append(nxt)
                elif nxt.get("role") in ("system", "developer"):
                    non_tool_msgs.append(nxt)
                else:
                    break
                j += 1
            reordered.extend(non_tool_msgs)
            reordered.append(msg)
            reordered.extend(tool_msgs)
            i = j
        else:
            reordered.append(msg)
            i += 1

    # ---- Preserve prefix: true on last assistant message ----
    has_prefix = any(
        isinstance(item, dict)
        and item.get("type") == "message"
        and item.get("role") == "assistant"
        and item.get("prefix") is True
        for item in (inp if isinstance(inp, list) else [])
    )
    if has_prefix:
        for msg in reversed(reordered):
            if msg.get("role") == "assistant":
                msg["prefix"] = True
                break

    return reordered, tools, tool_choice


def _convert_tool_choice(tc):
    """Convert tool_choice from Responses API format to Chat Completions format."""
    if tc is None:
        return "auto"
    if isinstance(tc, str):
        return tc
    if isinstance(tc, dict) and tc.get("type") == "function":
        return {"type": "function", "function": {"name": tc.get("name", "")}}
    return "auto"


# Register /responses (without /v1 prefix) — Codex may connect to either
app.add_url_rule("/responses", "responses", proxy, methods=["POST", "OPTIONS"])


if __name__ == "__main__":
    host = config.get("server.host", "127.0.0.1")
    port = config.get("server.port", 8787)
    app.run(host=host, port=port)
