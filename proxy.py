#!/usr/bin/env python3
"""
codex-deepseek: Adapter that lets OpenAI Codex CLI use DeepSeek API.

Translates Responses API (/responses) to Chat Completions (/chat/completions).

Usage:
    python proxy.py --api-key sk-xxx        # start with DeepSeek API key
    DEEPSEEK_API_KEY=sk-xxx python proxy.py  # or via env var

Codex config (~/.codex/config.toml):
    model_provider = "deepseek"
    model = "deepseek-v4-pro"

    [model_providers.deepseek]
    name = "DeepSeek"
    base_url = "http://127.0.0.1:9099"
"""

import argparse
import json
import os
import subprocess
import sys
import uuid

try:
    from aiohttp import web, ClientSession, ClientTimeout
except ImportError:
    print("Installing aiohttp...", flush=True)
    subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "aiohttp"])
    from aiohttp import web, ClientSession, ClientTimeout

__version__ = "0.1.0"

DEFAULT_PORT = 9099
DEFAULT_UPSTREAM = "https://api.deepseek.com/chat/completions"

# Roles that DeepSeek doesn't recognize — mapped to system.
ROLE_MAP = {"developer": "system"}


def gen_id(prefix=""):
    return f"{prefix}{uuid.uuid4().hex[:24]}"


# ── Request conversion ──────────────────────────────────────────────


def convert_input_to_messages(body: dict) -> list[dict]:
    """Convert Responses API input/instructions into Chat Completions messages."""
    messages = []

    if instructions := body.get("instructions"):
        messages.append({"role": "system", "content": instructions})

    raw_input = body.get("input", "")

    if isinstance(raw_input, str):
        messages.append({"role": "user", "content": raw_input})
        return messages

    for item in raw_input:
        item_type = item.get("type", "")
        role = item.get("role", "")

        if item_type == "message":
            msg_role = ROLE_MAP.get(role, role)
            content = _convert_content(item.get("content", ""))
            msg = {"role": msg_role, "content": content}
            if msg_role == "assistant":
                msg["reasoning_content"] = ""
            messages.append(msg)

        elif item_type == "function_call":
            call_id = item.get("call_id", gen_id("call_"))
            tc = {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": item.get("name", ""),
                    "arguments": item.get("arguments", ""),
                },
            }
            if (
                messages
                and messages[-1].get("role") == "assistant"
                and "tool_calls" in messages[-1]
            ):
                messages[-1]["tool_calls"].append(tc)
            else:
                messages.append({
                    "role": "assistant",
                    "content": None,
                    "reasoning_content": "",
                    "tool_calls": [tc],
                })

        elif item_type == "function_call_output":
            messages.append({
                "role": "tool",
                "tool_call_id": item.get("call_id", ""),
                "content": item.get("output", ""),
            })

    return messages


def _convert_content(content):
    """Normalize Responses API content parts to Chat Completions format."""
    if not isinstance(content, list):
        return content
    parts = []
    for part in content:
        ptype = part.get("type", "")
        if ptype == "input_text":
            parts.append({"type": "text", "text": part.get("text", "")})
        elif ptype == "input_image":
            parts.append({"type": "image_url", "image_url": {"url": part.get("image_url", "")}})
        else:
            parts.append({"type": "text", "text": part.get("text", str(part))})
    if len(parts) == 1 and parts[0].get("type") == "text":
        return parts[0]["text"]
    return parts or ""


def convert_tools(tools: list | None) -> list | None:
    """Keep only function-type tools; normalize to Chat Completions format."""
    if not tools:
        return None
    result = []
    for t in tools:
        if t.get("type") != "function":
            continue
        if "function" in t:
            result.append(t)
        else:
            result.append({
                "type": "function",
                "function": {
                    "name": t.get("name", ""),
                    "description": t.get("description", ""),
                    "parameters": t.get("parameters", {}),
                },
            })
    return result or None


def build_cc_request(body: dict) -> dict:
    """Build a Chat Completions request from a Responses API request."""
    cc: dict = {
        "model": body.get("model", "deepseek-v4-pro"),
        "messages": convert_input_to_messages(body),
        "stream": True,
    }
    if tools := convert_tools(body.get("tools")):
        cc["tools"] = tools
    for key in ("temperature", "top_p", "max_tokens"):
        if key in body:
            cc[key] = body[key]
    if "max_output_tokens" in body:
        cc["max_tokens"] = body["max_output_tokens"]
    return cc


# ── Response conversion (SSE) ───────────────────────────────────────


async def stream_responses(request: web.Request) -> web.StreamResponse:
    """Handle POST /responses — the core proxy endpoint."""
    body = await request.json()
    cc_req = build_cc_request(body)

    auth = request.headers.get("Authorization", "")
    if request.app["api_key"]:
        auth = f"Bearer {request.app['api_key']}"

    resp_id = gen_id("resp_")
    msg_id = gen_id("msg_")

    response = web.StreamResponse(
        status=200,
        headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"},
    )
    await response.prepare(request)

    async def emit(event: str, data: dict):
        await response.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())

    resp_obj = {
        "id": resp_id,
        "object": "response",
        "status": "in_progress",
        "model": cc_req["model"],
        "output": [],
    }
    await emit("response.created", {"type": "response.created", "response": resp_obj})

    full_text = ""
    tool_calls: dict[int, dict] = {}

    timeout = ClientTimeout(total=300, sock_read=120)
    async with ClientSession(timeout=timeout) as session:
        try:
            async with session.post(
                request.app["upstream"],
                json=cc_req,
                headers={"Authorization": auth, "Content-Type": "application/json"},
            ) as upstream:
                if upstream.status != 200:
                    err = await upstream.text()
                    print(f"[ERROR] upstream {upstream.status}: {err[:300]}", file=sys.stderr, flush=True)
                    await emit("error", {"type": "error", "message": f"upstream {upstream.status}: {err}"})
                    await response.write_eof()
                    return response

                output_index = 0
                text_started = False

                async for raw_line in upstream.content:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data: "):
                        continue
                    payload = line[6:]
                    if payload == "[DONE]":
                        break
                    try:
                        chunk = json.loads(payload)
                    except json.JSONDecodeError:
                        continue

                    delta = chunk.get("choices", [{}])[0].get("delta", {})

                    # ── Text content ──
                    if delta.get("content"):
                        if not text_started:
                            text_started = True
                            await emit("response.output_item.added", {
                                "type": "response.output_item.added",
                                "output_index": output_index,
                                "item": {"id": msg_id, "type": "message", "role": "assistant", "content": []},
                            })
                            await emit("response.content_part.added", {
                                "type": "response.content_part.added",
                                "output_index": output_index,
                                "content_index": 0,
                                "part": {"type": "output_text", "text": ""},
                            })
                        full_text += delta["content"]
                        await emit("response.output_text.delta", {
                            "type": "response.output_text.delta",
                            "output_index": output_index,
                            "content_index": 0,
                            "delta": delta["content"],
                        })

                    # ── Tool calls ──
                    for tc in delta.get("tool_calls", []):
                        idx = tc.get("index", 0)
                        if idx not in tool_calls:
                            tc_id = tc.get("id", gen_id("call_"))
                            tool_calls[idx] = {
                                "id": tc_id,
                                "call_id": tc_id,
                                "name": tc.get("function", {}).get("name", ""),
                                "arguments": "",
                                "output_index": output_index + (1 if text_started else 0) + len(tool_calls),
                            }
                            await emit("response.output_item.added", {
                                "type": "response.output_item.added",
                                "output_index": tool_calls[idx]["output_index"],
                                "item": {
                                    "id": tc_id,
                                    "type": "function_call",
                                    "name": tool_calls[idx]["name"],
                                    "arguments": "",
                                    "call_id": tc_id,
                                },
                            })
                        tc_info = tool_calls[idx]
                        fn = tc.get("function", {})
                        if name := fn.get("name", ""):
                            tc_info["name"] = name
                        if args := fn.get("arguments", ""):
                            tc_info["arguments"] += args
                            await emit("response.function_call_arguments.delta", {
                                "type": "response.function_call_arguments.delta",
                                "output_index": tc_info["output_index"],
                                "delta": args,
                            })

                # ── Finalize text ──
                if text_started:
                    text_part = {"type": "output_text", "text": full_text}
                    await emit("response.output_text.done", {
                        "type": "response.output_text.done",
                        "output_index": output_index,
                        "content_index": 0,
                        "text": full_text,
                    })
                    await emit("response.content_part.done", {
                        "type": "response.content_part.done",
                        "output_index": output_index,
                        "content_index": 0,
                        "part": text_part,
                    })
                    await emit("response.output_item.done", {
                        "type": "response.output_item.done",
                        "output_index": output_index,
                        "item": {
                            "id": msg_id,
                            "type": "message",
                            "role": "assistant",
                            "content": [text_part],
                        },
                    })

                # ── Finalize tool calls ──
                for tc_info in tool_calls.values():
                    await emit("response.function_call_arguments.done", {
                        "type": "response.function_call_arguments.done",
                        "output_index": tc_info["output_index"],
                        "arguments": tc_info["arguments"],
                    })
                    await emit("response.output_item.done", {
                        "type": "response.output_item.done",
                        "output_index": tc_info["output_index"],
                        "item": {
                            "id": tc_info["id"],
                            "type": "function_call",
                            "name": tc_info["name"],
                            "arguments": tc_info["arguments"],
                            "call_id": tc_info["call_id"],
                        },
                    })

                # ── response.completed ──
                output = []
                if text_started:
                    output.append({
                        "id": msg_id,
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": full_text}],
                    })
                for tc_info in tool_calls.values():
                    output.append({
                        "id": tc_info["id"],
                        "type": "function_call",
                        "name": tc_info["name"],
                        "arguments": tc_info["arguments"],
                        "call_id": tc_info["call_id"],
                    })
                resp_obj["status"] = "completed"
                resp_obj["output"] = output
                await emit("response.completed", {"type": "response.completed", "response": resp_obj})

        except Exception as e:
            await emit("error", {"type": "error", "message": str(e)})

    await response.write_eof()
    return response


# ── App setup ────────────────────────────────────────────────────────


def main():
    parser = argparse.ArgumentParser(
        description="codex-deepseek: Lets Codex CLI use DeepSeek API by translating Responses API to Chat Completions.",
    )
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", DEFAULT_PORT)))
    parser.add_argument("--upstream", default=os.environ.get("UPSTREAM_URL", DEFAULT_UPSTREAM),
                        help="Chat Completions endpoint URL")
    parser.add_argument("--api-key", default=os.environ.get("DEEPSEEK_API_KEY", os.environ.get("OPENAI_API_KEY", "")),
                        help="API key injected into upstream requests (or set DEEPSEEK_API_KEY / OPENAI_API_KEY)")
    parser.add_argument("--version", action="version", version=f"codex-deepseek {__version__}")
    args = parser.parse_args()

    app = web.Application()
    app["upstream"] = args.upstream
    app["api_key"] = args.api_key
    app.router.add_post("/responses", stream_responses)
    app.router.add_post("/v1/responses", stream_responses)

    print(f"codex-deepseek v{__version__}")
    print(f"  listening: http://127.0.0.1:{args.port}")
    print(f"  upstream:  {args.upstream}")
    print(f"  api key:   {'***' + args.api_key[-4:] if args.api_key else '(from request header)'}")
    web.run_app(app, host="127.0.0.1", port=args.port, print=None)


if __name__ == "__main__":
    main()
