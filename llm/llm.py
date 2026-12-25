"""
LLM 客户端 + 高层对话助手

所有调用大模型的入口都收口在本模块:
- LLMClient: 多 provider 路由 + 容灾 (failover)
    - 每个 provider 一个 OpenAI client (deepseek / backup / ...)
    - 按 task_type 路由到指定 provider + model
    - 主 provider 调用失败时自动切 fallback_chain 里的备用 provider
- chat_with_persona: 把人设 + 用户消息打包, 调用 LLM, 返回纯文本
- extract_json_decision: 容错从 LLM 输出中抠出 JSON
"""
import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from openai import OpenAI

logger = logging.getLogger("llm")

USAGE_FILE = (
    Path(os.environ["LLM_USAGE_FILE"]) if os.environ.get("LLM_USAGE_FILE")
    else Path(__file__).resolve().parent.parent / "data" / "llm_usage.jsonl"
)


def _log_usage(provider: str = "", model: str = "", kind: str = "",
               ok: bool = True, latency_ms: int = 0, error: str = "",
               usage=None, task_type: str = ""):
    """追加一条 LLM 调用流水到 data/llm_usage.jsonl (监控窗口数据源)

    fire-and-forget: 记账失败只记 debug, 绝不影响主流程。
    """
    entry = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "provider": provider,
        "model": model,
        "kind": kind,                # chat / tools / embedding
        "task_type": task_type,
        "ok": ok,
        "error": error[:200],
        "latency_ms": latency_ms,
        "input_tokens": getattr(usage, "prompt_tokens", None),
        "output_tokens": getattr(usage, "completion_tokens", None),
        "total_tokens": getattr(usage, "total_tokens", None),
    }
    try:
        USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(USAGE_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        logger.debug(f"[usage] 记账失败(不影响主流程): {e}")


def extract_json_decision(content: str) -> Optional[Dict]:
    """容错解析 LLM 输出的 JSON (整段 JSON / 嵌入文本的 JSON / 失败返回 None)"""
    if not content:
        return None
    # 1. 整段就是 JSON
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        pass
    # 2. 从文本里抠 {...} (贪婪取最外层)
    m = re.search(r'\{[\s\S]*\}', content)
    if m:
        try:
            return json.loads(m.group())
        except json.JSONDecodeError:
            return None
    return None


class LLMClient:
    """多 provider LLM 客户端

    - providers: {"deepseek": OpenAI-client, "backup": OpenAI-client, ...}
    - config: llm 配置段, 含 providers / routing / fallback_chain
    - routing 决定 task_type → (provider, model_role) 的映射:
        e.g. routing.default = "deepseek.chat"
             routing.reasoner = "deepseek.reasoner"   (预留位, 暂不启用)
    - 识图从默认路由中筛选支持图片的模型，优先使用 DeepSeek。
    - fallback_chain: ["deepseek", "backup"] 主 provider 失败时按序切换
    """

    def __init__(self, providers: Dict[str, OpenAI], config: Dict,
                 temperature: float = 0.6,
                 max_tokens: int = 2048):
        self.providers = providers
        self._cooldown = {}
        self.config = config or {}
        self.temperature = temperature
        self.max_tokens = max_tokens

    # ── 路由 ──────────────────────────────────────────
    def _resolve(self, task_type: str = "default"):
        """返回 (主条目, model_role, 容灾 chain)

        条目名两种形态:
        - 两段式 "provider.role": config.yaml 静态服务商, 模型名查 models[role]
        - 三段式 "provider.group.model": 模型池条目 (由 mso 清单生成), 前两段之后为模型名
        """
        routing = self.config.get("routing", {}) or {}
        key = routing.get(task_type) or routing.get("default") or "deepseek.chat"
        prov, separator, role = key.partition(".")
        if not separator:
            role = "chat"
        # 三段式 ref: 主条目用完整 ref 作为池 key (与 fallback_chain 同构)
        if key.count(".") >= 2 and key in self.providers:
            prov = key
        chain = routing.get("fallback_chain") or [prov]
        return prov, role, chain

    def _model_name(self, prov: str, role: str) -> str:
        prov_cfg = self.config.get("providers", {}).get(prov, {})
        models = prov_cfg.get("models", {}) or {}
        if role in models:
            return models[role]
        # 三段式池条目: 条目名 provider.group.model → 保留模型名中的点
        if prov.count(".") >= 2:
            return models.get("chat") or prov.split(".", 2)[2]
        return role

    def _iter_providers(self, task_type: str):
        """按优先级 yield (provider_name, client, model_name)"""
        prov, role, chain = self._resolve(task_type)
        seen = set()
        order = [prov] + [c for c in chain if c != prov]
        for name in order:
            if name in seen or self._cooldown.get(name, 0) > time.monotonic():
                continue
            seen.add(name)
            client = self.providers.get(name)
            if client is None:
                continue
            model = self._model_name(name, role)
            manual_only = self.config.get("routing", {}).get("manual_only", [])
            if name != prov and model in manual_only:
                continue
            yield name, client, model

    def _complete(self, client, **kwargs):
        from urllib.parse import urlparse
        host = urlparse(str(getattr(client, "base_url", ""))).hostname
        if host in ("www.yyapi.cloud", "yyapi.cloud") and kwargs["model"].startswith("claude-"):
            from llm.claude import complete
            response = complete(client, **kwargs)
        else:
            # API 工具名不支持 MCP 命名空间的点号。仅转换发往接口的副本。
            aliases = {}
            def encode(item):
                fn = item["function"]
                name = fn["name"]
                alias = name.replace(".", "__")
                if aliases.setdefault(alias, name) != name:
                    raise ValueError("工具名转换后重复")
                return {**item, "function": {**fn, "name": alias}}

            if kwargs.get("tools"):
                kwargs["tools"] = [encode(t) for t in kwargs["tools"]]
            kwargs["messages"] = [
                {**msg, "tool_calls": [encode(c) for c in msg["tool_calls"]]}
                if msg.get("tool_calls") else msg for msg in kwargs["messages"]
            ]
            response = client.chat.completions.create(stream=False, **kwargs)
            for call in getattr(response.choices[0].message, "tool_calls", None) or []:
                call.function.name = aliases.get(call.function.name, call.function.name)
        message = response.choices[0].message
        if not (message.content or "").strip() and not getattr(message, "tool_calls", None):
            raise ValueError("模型返回空消息")
        return response

    # ── 同步调用 (内部) ──────────────────────────────
    def _chat_sync(self, client: OpenAI, model: str, messages: List[Dict],
                   temperature: Optional[float] = None,
                   max_tokens: Optional[int] = None,
                   usage_ctx: Optional[Dict] = None) -> str:
        t0 = time.perf_counter()
        ctx = usage_ctx or {}
        try:
            resp = self._complete(client,
                model=model,
                messages=messages,
                temperature=temperature if temperature is not None else self.temperature,
                max_tokens=max_tokens if max_tokens is not None else self.max_tokens,
            )
        except Exception as e:
            _log_usage(provider=ctx.get("provider", ""), model=model,
                       kind=ctx.get("kind", "chat"), ok=False,
                       latency_ms=int((time.perf_counter() - t0) * 1000),
                       error=str(e), task_type=ctx.get("task_type", ""))
            raise
        _log_usage(provider=ctx.get("provider", ""), model=model,
                   kind=ctx.get("kind", "chat"), ok=True,
                   latency_ms=int((time.perf_counter() - t0) * 1000),
                   usage=getattr(resp, "usage", None),
                   task_type=ctx.get("task_type", ""))
        return resp.choices[0].message.content.strip()

    def _vision_routes(self):
        """优先使用 DeepSeek，只有明确支持图像的模型才能收到图片。"""
        routes = list(self._iter_providers("default"))
        for name, client, model in sorted(routes, key=lambda r: r[0].split(".")[0] != "deepseek"):
            cfg = self.config.get("providers", {}).get(name, {})
            if cfg.get("vision", name == "deepseek" and model == "deepseek-chat") is True:
                yield name, client, model

    def _record_failure(self, name, exc):
        if (getattr(exc, "status_code", None) == 402
                or getattr(exc, "code", None) in ("Arrearage", "InsufficientBalance")):
            self._cooldown[name] = time.monotonic() + 300
            logger.warning("模型 %s 返回余额不足，暂停调用五分钟", name)

    async def chat_vision(self, messages):
        for name, client, model in self._vision_routes():
            try:
                result = await asyncio.to_thread(
                    self._chat_sync, client, model, messages,
                    usage_ctx={"provider": name, "kind": "vision"})
                if result:
                    return result
            except Exception as exc:
                self._record_failure(name, exc)
                logger.warning("识图模型 %s 调用失败：%s", model, type(exc).__name__)
        return ""

    async def chat(self, messages: List[Dict],
                   temperature: Optional[float] = None,
                   max_tokens: Optional[int] = None,
                   task_type: str = "default") -> str:
        """普通对话, 失败自动切备用 provider, 全部失败返回空串"""
        last_err = None
        for name, client, model in self._iter_providers(task_type):
            try:
                return await asyncio.to_thread(
                    self._chat_sync, client, model, messages, temperature, max_tokens,
                    {"provider": name, "kind": "chat", "task_type": task_type},
                )
            except Exception as e:
                last_err = e
                self._record_failure(name, e)
                logger.error(f"LLM {name}/{model} 调用失败: {e}")
        logger.error(f"LLM 所有 provider 均失败: {last_err}")
        return ""

    # ── Tool-calling 支持 ────────────────────────────
    def _chat_sync_with_tools(self, client: OpenAI, model: str,
                              messages: List[Dict], tools: List[Dict],
                              temperature: Optional[float] = None,
                              max_tokens: Optional[int] = None,
                              usage_ctx: Optional[Dict] = None):
        """同步调用 LLM (带 tools), 返回完整 message 对象"""
        t0 = time.perf_counter()
        ctx = usage_ctx or {}
        try:
            resp = self._complete(client,
                model=model,
                messages=messages,
                tools=tools,
                tool_choice="auto",
                temperature=temperature if temperature is not None else self.temperature,
                max_tokens=max_tokens if max_tokens is not None else self.max_tokens,
            )
        except Exception as e:
            _log_usage(provider=ctx.get("provider", ""), model=model,
                       kind=ctx.get("kind", "tools"), ok=False,
                       latency_ms=int((time.perf_counter() - t0) * 1000),
                       error=str(e), task_type=ctx.get("task_type", ""))
            raise
        _log_usage(provider=ctx.get("provider", ""), model=model,
                   kind=ctx.get("kind", "tools"), ok=True,
                   latency_ms=int((time.perf_counter() - t0) * 1000),
                   usage=getattr(resp, "usage", None),
                   task_type=ctx.get("task_type", ""))
        return resp.choices[0].message

    async def chat_with_tools(self, messages: List[Dict],
                              tools: List[Dict],
                              temperature: Optional[float] = None,
                              max_tokens: Optional[int] = None,
                              task_type: str = "default"):
        """带工具对话, 失败自动切备用 provider, 全部失败返回 None"""
        last_err = None
        for name, client, model in self._iter_providers(task_type):
            if self.config.get("providers", {}).get(name, {}).get("tool_use") is False:
                continue
            try:
                return await asyncio.to_thread(
                    self._chat_sync_with_tools, client, model,
                    messages, tools, temperature, max_tokens,
                    {"provider": name, "kind": "tools", "task_type": task_type},
                )
            except Exception as e:
                last_err = e
                self._record_failure(name, e)
                logger.error(f"LLM tool-calling {name}/{model} 失败: {e}")
        logger.error(f"LLM tool-calling 所有 provider 均失败: {last_err}")
        return None

    # ── 高层助手 ──────────────────────────────────
    async def chat_with_persona(self, persona: str, system_extra: str,
                                user_content: str,
                                temperature: Optional[float] = None,
                                max_tokens: Optional[int] = None) -> str:
        """把人设 + 系统上下文 + 用户内容打包, 单轮 LLM 调用"""
        system = persona.strip()
        if system_extra:
            system = f"{system}\n\n{system_extra.strip()}"
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user_content},
        ]
        return await self.chat(messages, temperature=temperature, max_tokens=max_tokens)

    async def _chat_json(self, prompt: str,
                         temperature: float = 0.9,
                         max_tokens: int = 300):
        """发送 prompt 并期望返回 JSON, 返回解析后的 Python 对象或 None"""
        messages = [
            {"role": "system", "content": "你只输出JSON，不要任何解释。"},
            {"role": "user", "content": prompt},
        ]
        raw = ""
        try:
            raw = await self.chat(messages, temperature=temperature, max_tokens=max_tokens)
            if not raw:
                return None
            # 容错：去除 markdown code block
            raw = raw.strip()
            if raw.startswith("```"):
                raw = re.sub(r'^```\w*\n?', '', raw)
                raw = re.sub(r'\n?```$', '', raw)
            # 1. 整体是合法 JSON
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                pass
            # 2. 多行 JSON（LLM 每行输出一个独立 JSON，如进度消息池）
            for line in raw.splitlines():
                line = line.strip()
                if line.startswith("[") or line.startswith("{"):
                    try:
                        return json.loads(line)
                    except json.JSONDecodeError:
                        continue
            return None
        except Exception as e:
            logger.warning(f"_chat_json 解析失败: {e}, raw={raw[:200]}")
            return None

    # ── 向量化 (RAG 语义记忆) ────────────────────
