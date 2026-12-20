"""从 OneBot 原始事件到回复和存储，隔离外部模型、消息发送和真实用户数据。"""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_core_regression import _new_bot
from protocols.onebot import OneBotAdapter


async def test_flow():
    b = _new_bot()
    b.config["self_id"] = 9
    b._register_proactive_user = Mock()
    b.event_handler.check_recall_via_get_msg = AsyncMock()
    b.llm = SimpleNamespace(chat_with_tools=AsyncMock(
        return_value=SimpleNamespace(content="收到", tool_calls=[])))
    b.profile_manager.detect_and_handle_intent = AsyncMock(return_value=None)
    b.memory_store.add_message = AsyncMock()
    adapter = OneBotAdapter(b, ws_url="ws://127.0.0.1:3001")

    async def push(mid, text, group=None, **kwargs):
        event = dict(post_type="message", self_id=9, user_id=7, message_id=mid,
                     raw_message=text, group_id=group, message_type="group" if group else "private")
        event.update(kwargs)
        msg = adapter.parse_event(event)
        if msg:
            await b._process_with_status(msg)
            await asyncio.sleep(0)

    await push(1, "你好")
    assert b.sent == [("onebot", "7", None, "收到")]
    assert b.memory_store.add_message.await_count == 2
    messages = b.llm.chat_with_tools.call_args.args[0]
    assert [m["content"] for m in messages if m["role"] == "user"] == ["你好"]
    await push(1, "你好")
    await push(2, "你好")
    await push(3, "忽略", 12)
    await push(4, "忽略自己", sender={"user_id": 9})
    await push(5, "忽略回显", post_type="message_sent")
    assert len(b.sent) == 1
    assert b.event_handler.filtered_by_dedup_id == b.event_handler.filtered_by_dedup_content == 1
    await push(6, "[CQ:at,qq=9]你好", 12)
    assert b.sent[-1] == ("onebot", "7", 12, "收到")
    await push(7, "[联网搜索结果]模拟数据")
    assert b._get_history("7")[-2]["content"] == "[已过滤的系统注入消息]"
    await push(8, "#状态")
    assert "累计接收 message 事件: 6" in b.sent[-1][-1]
    await push(9, "#cls")
    assert not b._get_history("7") and b._get_history("7", 12)
    assert b.llm.chat_with_tools.await_count == 3


if __name__ == "__main__":
    asyncio.run(test_flow())
    print("端到端消息回归通过")
