"""空间详情、按需识图与会话隔离回归。"""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.commands import CommandHandler
from qzone.qzone_browser import QZoneBrowser
from qzone.details import line, picture_url


async def main():
    llm = SimpleNamespace(chat_vision=AsyncMock(return_value="图像说明"))
    bot = SimpleNamespace(llm=llm, config={"vision": {"enabled": True}})
    handler = CommandHandler(bot)
    row = dict(uin=1, tid="x", content="附言", rt_tid="原动态",
               rt_uinname="原作者", rt_con={"content": "原文" * 90 + "结尾"},
               pic=[{"url2": f"http://a.photo.store.qq.com/{n}"} for n in range(5)])
    entries = QZoneBrowser._personal_entries([row], "1")
    preview = line(entries[0], preview=True)
    assert "附言 [转发自 原作者]" in preview and "配图5张" in preview
    assert "结尾" not in preview and "http" not in preview
    assert not picture_url("https://a.qpic.cn.example.org/x")
    assert not picture_url("file:///x")
    handler.recent.save(1, None, entries)
    assert "过期" in await handler.handle(1, "#动态详情 1", 123)
    assert "过期" in await handler.handle(2, "#动态详情 1")
    llm.chat_vision.assert_not_awaited()
    with patch("qzone.details.download", new=AsyncMock(return_value="data:image/jpeg;base64,AA==")) as fetch:
        result = await handler.handle(1, "#动态详情 1")
        assert "结尾" in result and "图像说明" in result and "#动态详情 1 4" in result
        assert fetch.await_count == 3
        more = await handler.handle(1, "#动态详情 1 4")
        assert "2/5" in more and fetch.await_count == 5
        fetch.return_value = None
        assert "读取失败" in await handler.handle(1, "#动态详情 1")
        assert llm.chat_vision.await_count == 2
    with patch("qzone.details.time.monotonic", return_value=10**14):
        assert not handler.recent.lookup(1, None, 1)
    print("空间详情回归通过")


if __name__ == "__main__":
    asyncio.run(main())
