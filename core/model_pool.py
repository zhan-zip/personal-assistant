"""对话池同步: 从 mso (model-switch-optimize) 的模型清单生成 llm.py 可用池

- mso 的 config/models.yaml 是唯一真源 (网页/QQ 命令增删改都落在它上面)
- 每个 (provider, group, model) 生成一个池条目, 条目名 = 三段 ref "prov.group.model"
- key 从 mso 项目 .env 读 (KEY_*), 缺 key 的分组跳过
- routing.default 提供未匹配本地偏好时的保底模型, fallback_chain = 全部清单序 (保底开头)
- embedding 等专用 provider 不在清单管辖内, 仍走 config.yaml
"""
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Tuple

import yaml

logger = logging.getLogger("model_pool")

DEFAULT_MSO_ROOT = Path(os.environ.get("MSO_ROOT", "D:/Desktop/test/model-switch-optimize"))


def _read_env_keys(env_path: Path) -> Dict[str, str]:
    keys: Dict[str, str] = {}
    if not env_path.exists():
        return keys
    for line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        keys[k.strip()] = v.strip()
    return keys


def build_llm_pool(mso_root: Path | str = DEFAULT_MSO_ROOT) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """从 mso 清单生成对话池

    返回 (providers_spec, routing):
    - providers_spec: {ref: {"base_url", "api_key", "models": {"chat": model}}} — 由调用方创建 OpenAI client 后注入 llm.providers
    - routing: {"default": ref, "fallback_chain": [ref, ...]} — 注入 llm.config["routing"]
    """
    root = Path(mso_root)
    models_path = root / "config" / "models.yaml"
    try:
        raw = yaml.safe_load(models_path.read_text(encoding="utf-8-sig")) or {}
    except Exception as e:
        logger.warning(f"[model_pool] 读 mso 清单失败: {e}")
        return {}, {}

    try:
        probes = json.loads((root / "data/capabilities.json").read_text(encoding="utf-8-sig"))["models"]
    except (OSError, ValueError, KeyError, TypeError):
        probes = {}
    keys = _read_env_keys(root / ".env")
    fb = raw.get("fallback") or {}
    fb_ref = ".".join(str(fb.get(k, "")).strip() for k in ("provider", "group", "model") if fb.get(k))

    providers_spec: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    skipped: List[str] = []
    for p in raw.get("providers") or []:
        base_url = str(p.get("base_url", "")).strip()
        for g in p.get("groups") or []:
            key_env = str(g.get("key_env", "")).strip()
            api_key = keys.get(key_env, "")
            if not api_key:
                for m in g.get("models") or []:
                    name = m.get("name") if isinstance(m, dict) else m
                    skipped.append(f"{p.get('name')}/{g.get('name')}/{name}")
                continue
            for m in g.get("models") or []:
                name = m.get("name") if isinstance(m, dict) else str(m).strip()
                if not name:
                    continue
                ref = f"{p.get('name')}.{g.get('name')}.{name}"
                caps = m.get("capabilities", []) if isinstance(m, dict) else []
                tested = probes.get(f"{p.get('name')}/{g.get('name')}/{name}", {})
                # 中转站的兼容接口探测结果不能覆盖原生协议的实测声明。
                native = p.get("name", "").lower() == "yyapi" and name.startswith("claude-")
                if native and caps:
                    tested = {}
                vision = "vision" in caps or (p.get("name") == "deepseek" and name == "deepseek-chat")
                providers_spec[ref] = {
                    "vision": tested.get("vision", {}).get("supported", vision),
                    "tool_use": tested.get("tool_use", {}).get("supported", True),
                    "base_url": base_url,
                    "api_key": api_key,
                    "models": {"chat": name},
                }
                order.append(ref)

    if not providers_spec:
        logger.warning("[model_pool] mso 清单无可用的对话池条目 (key 未配置或清单为空)")
        return {}, {}

    if fb_ref and fb_ref in providers_spec:
        order = [fb_ref] + [r for r in order if r != fb_ref]
    elif order:
        fb_ref = order[0]

    if skipped:
        logger.info(f"[model_pool] 跳过缺 key 的 {len(skipped)} 个模型 (如 {skipped[0]})")
    logger.info(f"[model_pool] 对话池就绪: {len(providers_spec)} 个模型, 保底={fb_ref}")
    return providers_spec, {"default": fb_ref, "fallback_chain": order}
