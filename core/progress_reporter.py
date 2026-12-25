"""按当前请求的真实执行阶段报告进度，快请求不额外发消息。"""
import asyncio
import logging
import time
from contextvars import ContextVar

_current = ContextVar("progress", default=None)
logger = logging.getLogger("progress")


def report_stage(stage: str):
    state = _current.get()
    if state is not None:
        state["stage"] = stage


class ProgressReporter:
    FIRST_DELAY = 3
    INTERVAL = 6

    def __init__(self, bot):
        self.bot = bot

    async def with_progress(self, action, coro, user_id, group_id, channel="onebot"):
        state = {"stage": action}
        token = _current.set(state)
        started = time.monotonic()

        async def notify():
            last = None
            await asyncio.sleep(self.FIRST_DELAY)
            while True:
                stage = state["stage"]
                if stage != last:
                    elapsed = int(time.monotonic() - started)
                    try:
                        await self.bot.send_text(channel, user_id, group_id,
                                                 f"已用 {elapsed} 秒｜{stage}")
                        last = stage
                    except Exception as exc:
                        logger.warning("进度发送失败 %s", type(exc).__name__)
                await asyncio.sleep(self.INTERVAL)

        worker = asyncio.create_task(notify())
        try:
            return await coro
        finally:
            _current.reset(token)
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
