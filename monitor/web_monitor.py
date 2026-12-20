"""监控与模型管理窗口: 模型状态 / token 用量 / 故障档案 / 决策事件 一页展示

独立进程运行 (不混进 bot 主进程, bot 挂了窗口仍可查):
    python -m monitor.web_monitor

数据源:
- MCP (常驻 mso 会话): mso.list_models / mso.model_health → 模型清单与健康/冷却
- model-switch-optimize data/: stats.json (token 统计) / faults/ (故障档) /
  events/ (决策事件流 → 决策模型) / config/model_prefs.md (模型标签)
- qq-agent data/llm_usage.jsonl: 主链路调用流水 (llm.py 每次调用记账)

状态查询只读。模型增删和保底设置会写入清单，测试、能力探测和跑分可能产生费用。
"""
import asyncio
import json
import logging
import os
import re
from datetime import date
from pathlib import Path

import yaml
from aiohttp import web

from mcp_integration.client_manager import MCPClientManager

logger = logging.getLogger("monitor")

AGENT_ROOT = Path(__file__).resolve().parent.parent
AGENT_DATA = AGENT_ROOT / "data"
USAGE_FILE = AGENT_DATA / "llm_usage.jsonl"
RUNTIME_FILE = AGENT_DATA / "runtime_status.json"
# model-switch-optimize 项目根 (yaml cwd 同源; 可用环境变量覆盖)
MSO_ROOT = Path(os.environ.get(
    "MSO_ROOT", "D:/Desktop/test/model-switch-optimize"))
MSO_STATS = MSO_ROOT / "data" / "stats.json"
MSO_FAULTS = MSO_ROOT / "data" / "faults"
MSO_EVENTS = MSO_ROOT / "data" / "events"
MSO_PREFS = MSO_ROOT / "config" / "model_prefs.md"

HOST = os.environ.get("MONITOR_HOST", "127.0.0.1")
PORT = int(os.environ.get("MONITOR_PORT", "8310"))

# 决策相关事件类型 (展示"决策模型"用)
DECISION_EVENTS = {"DECISION_MODEL_PICKED", "DECISION_MADE"}

manager = MCPClientManager()


# ── 数据读取 ────────────────────────────────────────
def _read_json(path: Path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except Exception:
        return ""


def _read_jsonl(path: Path, limit: int, only_types=None) -> list:
    out = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if only_types and rec.get("type") not in only_types:
                    continue
                out.append(rec)
    except Exception:
        pass
    return out[-limit:]


def agent_usage_summary() -> dict:
    """qq-agent 主链路: 当前模型 / 今日 token / 最近流水"""
    records = _read_jsonl(USAGE_FILE, 500)
    current, today_in, today_out = None, 0, 0
    today = date.today().isoformat()
    for r in records:
        if r.get("ok") is not False and r.get("kind") != "embedding":
            current = {k: r.get(k) for k in ("provider", "model", "task_type")}
        if str(r.get("ts", "")).startswith(today):
            today_in += r.get("input_tokens") or 0
            today_out += r.get("output_tokens") or 0
    return {
        "current": current,
        "today_input": today_in,
        "today_output": today_out,
        "recent": list(reversed(records[-20:])),
        "file_exists": USAGE_FILE.exists(),
    }


def mso_stats_summary() -> dict:
    """model_switch 侧 stats.json: 每模型 token 聚合"""
    stats = _read_json(MSO_STATS, {})
    result = {}
    for ref, v in stats.items():
        records = v.get("records") if isinstance(v, dict) else None
        if records is None and isinstance(v, list):
            records = v
        records = records or []
        result[ref] = {
            "calls": len(records),
            "ok": sum(1 for r in records if r.get("ok")),
            "input_tokens": sum(r.get("input_tokens") or 0 for r in records),
            "output_tokens": sum(r.get("output_tokens") or 0 for r in records),
            "last_ts": max((r.get("ts") or "" for r in records), default=""),
        }
    return result


def mso_faults() -> list:
    if not MSO_FAULTS.exists():
        return []
    files = sorted(MSO_FAULTS.glob("fault-*.json"), reverse=True)[:10]
    return [_read_json(p, {}) for p in files]


def mso_decision_events() -> list:
    """最近决策事件 (决策模型是谁 / 选了什么)"""
    events = []
    if MSO_EVENTS.exists():
        for f in sorted(MSO_EVENTS.glob("*.jsonl"), reverse=True):
            events = _read_jsonl(f, 30, only_types=DECISION_EVENTS)
            if events:
                break
    return list(reversed(events))


def _mso_fallback_ref() -> str:
    """mso models.yaml 的保底模型 ref（provider/group/model）"""
    try:
        raw = yaml.safe_load((MSO_ROOT / "config" / "models.yaml").read_text(encoding="utf-8-sig"))
        fb = raw.get("fallback") or {}
        return f"{fb.get('provider')}/{fb.get('group')}/{fb.get('model')}"
    except Exception:
        return ""


def _parse_prefs() -> dict:
    """解析 model_prefs.md 的标签表 → {model_ref: 标签文本}"""
    import re as _re
    out = {}
    for line in _read_text(MSO_PREFS).splitlines():
        m = _re.match(r"^\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|$", line.strip())
        if not m:
            continue
        ref = m.group(1)
        if ref in ("模型", "---", "---:") or ref.startswith("-"):
            continue
        out[ref] = m.group(2)
    return out


def agent_health_by_model() -> dict:
    """主链路健康：按模型名聚合 llm_usage.jsonl 近 20 条（规则镜像 mso：样本≥3、连续失败≥3 或成功率<50% unhealthy、<80% degraded、其余 healthy）"""
    records = _read_jsonl(USAGE_FILE, 500)
    by_model: dict = {}
    for r in records:
        by_model.setdefault(r.get("model") or "", []).append(r)
    out = {}
    for model, recs in by_model.items():
        recent = recs[-20:]
        if len(recent) < 3:
            out[model] = {"health": "样本不足", "samples": len(recent)}
            continue
        ok_n = sum(1 for r in recent if r.get("ok") is not False)
        rate = ok_n / len(recent) * 100
        consec = 0
        for r in reversed(recent):
            if r.get("ok") is False:
                consec += 1
            else:
                break
        if consec >= 3 or rate < 50:
            h = "unhealthy"
        elif rate < 80:
            h = "degraded"
        else:
            h = "healthy"
        out[model] = {"health": h, "samples": len(recent), "rate": round(rate)}
    return out


async def mso_snapshot() -> dict:
    """经 MCP 取模型清单与健康 (连接失败不炸页面)"""
    try:
        if not manager.clients:
            await manager.load_all()
        if "model_switch" not in manager.clients:
            return {"available": False, "reason": "mso server 未连接"}
        models = await manager.call_tool("mso.list_models", {})
        health = await manager.call_tool("mso.model_health", {})
        caps = await manager.call_tool("mso.model_capabilities", {"model_ref": "", "refresh": False})
        return {
            "available": True,
            "models": _read_json_str(models),
            "health": _read_json_str(health),
            "capabilities": (_read_json_str(caps) or {}).get("capabilities", _read_json_str(caps)),
            "fallback_ref": _mso_fallback_ref(),
            "prefs": _parse_prefs(),
        }
    except Exception as e:
        return {"available": False, "reason": str(e)[:200]}


def _read_json_str(s):
    try:
        return json.loads(s)
    except Exception:
        return []


# ── HTTP ──────────────────────────────────────────
def _normalize_key_env(provider: str, group: str) -> str:
    """生成合法环境变量名：中文/特殊符号折叠为下划线，纯非法名用哈希兜底"""
    import hashlib
    raw = f"KEY_{provider}_{group}".upper()
    cleaned = re.sub(r"[^A-Z0-9_]", "_", raw)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned or cleaned == "KEY" or re.search(r"[^A-Z0-9_]", raw):
        cleaned = (cleaned or "KEY") + "_" + hashlib.sha256(raw.encode()).hexdigest()[:8].upper()
    return cleaned


async def _mso_call(body: dict, tool: str, args_builder) -> web.Response:
    try:
        if "model_switch" not in manager.clients:
            return web.Response(text=json.dumps(
                {"ok": False, "error": "mso server 未连接"}, ensure_ascii=False),
                content_type="application/json", charset="utf-8")
        result = await manager.call_tool(tool, args_builder(body))
        return web.Response(text=result, content_type="application/json", charset="utf-8")
    except Exception as e:
        return web.Response(text=json.dumps({"ok": False, "error": str(e)[:200]},
                                            ensure_ascii=False),
                            content_type="application/json", charset="utf-8")


async def api_models_add(request) -> web.Response:
    body = await request.json()
    provider = str(body.get("provider", "")).strip()
    group = str(body.get("group", "")).strip() or provider
    key_env = str(body.get("key_env", "")).strip().upper() or _normalize_key_env(provider, group)
    models = str(body.get("models", "")).strip()
    result = await _mso_call(body, "mso.add_model", lambda b: {
        "provider": provider,
        "base_url": str(b.get("base_url", "")).strip(),
        "group": group,
        "key_env": key_env,
        "key": str(b.get("key", "")).strip(),
        "models": models,
        "capabilities": "",
        "set_as_fallback": bool(body.get("set_as_fallback")),
    })
    data = json.loads(result.text)

    # 添加成功后自动跑一遍测试打标签 (连通 + 能力探测, mso 内部实测)
    if data.get("ok") and data.get("added"):
        first_ref = data["added"][0]
        test = await _mso_call(body, "mso.test_connectivity",
                               lambda b: {"model_ref": first_ref, "timeout": 20})
        caps = await _mso_call(body, "mso.model_capabilities",
                               lambda b: {"model_ref": first_ref, "refresh": True})
        data["auto_test"] = json.loads(test.text)
        data["auto_caps"] = json.loads(caps.text)
        data["tested_ref"] = first_ref
    return web.Response(
        text=json.dumps(data, ensure_ascii=False, default=str),
        content_type="application/json", charset="utf-8",
    )


async def api_models_delete(request) -> web.Response:
    body = await request.json()
    return await _mso_call(body, "mso.delete_model", lambda b: {"ref": b.get("ref", "")})


async def api_models_set_fallback(request) -> web.Response:
    body = await request.json()
    return await _mso_call(body, "mso.set_fallback", lambda b: {"ref": b.get("ref", "")})


async def api_models_test(request) -> web.Response:
    body = await request.json()
    return await _mso_call(body, "mso.test_connectivity",
                           lambda b: {"model_ref": b.get("ref", ""), "timeout": 20})


async def api_models_caps(request) -> web.Response:
    body = await request.json()
    return await _mso_call(body, "mso.model_capabilities",
                           lambda b: {"model_ref": b.get("ref", ""), "refresh": True})


async def api_models_benchmark(request) -> web.Response:
    body = await request.json()
    return await _mso_call(body, "mso.run_benchmark",
                           lambda b: {"per_group": bool(b.get("per_group", True))})


def recent_plans():
    import sqlite3
    from contextlib import closing
    path = AGENT_ROOT / "memory.db"
    if not path.exists():
        return []
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
            rows = db.execute("SELECT status, plan_json FROM plans ORDER BY updated_at DESC LIMIT 5")
            plans = []
            for status, raw in rows:
                p = json.loads(raw)
                plans.append(dict(status=status, goal=p["goal"][:100], done=len(p["results"]),
                                  total=len(p["steps"]), note=p["note"][:180]))
            return plans
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        return []


async def api_status(_request) -> web.Response:
    data = {
        "agent": agent_usage_summary(),
        "agent_health": agent_health_by_model(),
        "plans": await asyncio.to_thread(recent_plans),
        "runtime": _read_json(RUNTIME_FILE, {}),
        "mso_stats": mso_stats_summary(),
        "faults": mso_faults(),
        "decisions": mso_decision_events(),
        "prefs_md": _read_text(MSO_PREFS),
        "mso": await mso_snapshot(),
    }
    return web.Response(
        text=json.dumps(data, ensure_ascii=False, default=str),
        content_type="application/json", charset="utf-8",
    )


async def index(_request) -> web.Response:
    html = (Path(__file__).parent / "index.html").read_text(encoding="utf-8")
    return web.Response(text=html, content_type="text/html", charset="utf-8")


async def on_startup(app):
    await manager.load_all()   # 连 mso (失败不影响窗口其余数据源)


async def on_cleanup(app):
    await manager.close_all()


def main():
    logging.basicConfig(level=logging.INFO)
    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/api/status", api_status)
    app.router.add_post("/api/models/add", api_models_add)
    app.router.add_post("/api/models/delete", api_models_delete)
    app.router.add_post("/api/models/set_fallback", api_models_set_fallback)
    app.router.add_post("/api/models/test", api_models_test)
    app.router.add_post("/api/models/caps", api_models_caps)
    app.router.add_post("/api/models/benchmark", api_models_benchmark)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    logger.info(f"[monitor] http://{HOST}:{PORT} (127.0.0.1 本地, 含清单管理)")
    web.run_app(app, host=HOST, port=PORT, print=None)


if __name__ == "__main__":
    main()
