"""把内部对话和工具消息转换为 Claude Messages 接口格式。"""
import json
from types import SimpleNamespace

import requests


def _blocks(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content.strip() else []
    blocks = []
    for part in content or []:
        if part["type"] == "text":
            blocks.append(part)
        elif part["type"] == "image_url":
            url = part["image_url"]["url"]
            if url.startswith("data:image/"):
                header, data = url.split(",", 1)
                source = dict(type="base64", media_type=header[5:].split(";")[0], data=data)
            else:
                source = dict(type="url", url=url)
            blocks.append(dict(type="image", source=source))
    return blocks


def make_payload(model, messages, tools, max_tokens, temperature):
    system, turns = [], []
    definitions, aliases = [], {}
    for tool in tools or []:
        fn = tool["function"]
        # MCP 名称含点号，原生接口只接受字母、数字、下划线和连字符。
        alias = fn["name"].replace(".", "__")
        if alias in aliases:
            raise ValueError("工具名转换后重复")
        aliases[alias] = fn["name"]
        definitions.append(dict(name=alias, description=fn.get("description", ""),
                                input_schema=fn.get("parameters") or {"type": "object"}))
    for msg in messages:
        role = msg["role"]
        if role == "system":
            system.append(msg["content"])
            continue
        if role == "tool":
            role = "user"
            blocks = [dict(type="tool_result", tool_use_id=msg["tool_call_id"],
                           content=msg["content"])]
        else:
            blocks = _blocks(msg.get("content"))
            for call in msg.get("tool_calls") or []:
                fn = call["function"]
                blocks.append(dict(type="tool_use", id=call["id"],
                                   name=fn["name"].replace(".", "__"),
                                   input=json.loads(fn["arguments"])))
        if not blocks:
            continue
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"].extend(blocks)
        else:
            turns.append(dict(role=role, content=blocks))
    payload = dict(model=model, messages=turns, max_tokens=max_tokens,
                   temperature=max(0, min(temperature, 1)))
    if system:
        payload["system"] = "\n\n".join(system)
    if definitions:
        payload.update(tools=definitions, tool_choice={"type": "auto"})
    return payload, aliases


def _post(client, payload):
    response = requests.post(
        str(client.base_url).rstrip("/") + "/messages", json=payload,
        headers={"x-api-key": client.api_key, "anthropic-version": "2023-06-01"},
        timeout=(8, 40), allow_redirects=False)
    if response.status_code != 200:
        error = RuntimeError(f"Claude 接口返回 HTTP {response.status_code}")
        error.status_code = response.status_code
        raise error
    return response.json()


def complete(client, *, model, messages, temperature, max_tokens, tools=None, **kwargs):
    payload, aliases = make_payload(model, messages, tools, max_tokens, temperature)
    data = _post(client, payload)
    usage = data.get("usage") or {}
    incoming, outgoing = usage.get("input_tokens", 0), usage.get("output_tokens", 0)
    # 中转偶尔以空内容结束。仅重试一次正常结束的空响应，复用已生成的工具结果。
    if data.get("stop_reason") == "end_turn" and data.get("content") == []:
        data = _post(client, payload)
        usage = data.get("usage") or {}
        incoming += usage.get("input_tokens", 0)
        outgoing += usage.get("output_tokens", 0)
    texts, calls = [], []
    for block in data["content"]:
        if block["type"] == "text":
            texts.append(block["text"])
        elif block["type"] == "tool_use":
            fn = SimpleNamespace(name=aliases[block["name"]],
                                 arguments=json.dumps(block["input"], ensure_ascii=False))
            calls.append(SimpleNamespace(id=block["id"], function=fn))
    msg = SimpleNamespace(content="\n".join(texts).strip(), tool_calls=calls)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=SimpleNamespace(
        prompt_tokens=incoming, completion_tokens=outgoing, total_tokens=incoming + outgoing))
