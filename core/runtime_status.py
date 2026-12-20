"""bot 运行状态落盘 (监控窗口的"实时状态"数据源)

- 每条消息进处理管线时记录"正在处理", 处理完(finally)移除并记最近事件
- 写 data/runtime_status.json, 窗口每 10s 读一次
- fire-and-forget: 状态写失败不影响消息处理
"""
import json
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict

logger = logging.getLogger("runtime_status")


class RuntimeStatus:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._active: Dict[str, Dict[str, Any]] = {}
        self._last: Dict[str, Any] = {}

    def start(self, task_id: str, user: str, channel: str, note: str = ""):
        if not task_id:
            return
        self._active[str(task_id)] = {
            "user": str(user), "channel": channel,
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "note": note,
        }
        self._flush()

    def finish(self, task_id: str, ok: bool = True):
        task_id = str(task_id)
        info = self._active.pop(task_id, None)
        if info:
            self._last = {
                **info,
                "finished_at": datetime.now().isoformat(timespec="seconds"),
                "ok": ok,
            }
        self._flush()

    def _flush(self):
        data = {
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "active": list(self._active.values()),
            "last": self._last,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                json.dumps(data, ensure_ascii=False), encoding="utf-8"
            )
        except Exception as e:
            logger.debug(f"[runtime_status] 写状态失败(不影响主流程): {e}")
