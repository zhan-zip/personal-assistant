"""离线回归：长任务、模型路由、识图、资讯、监控、动态。"""
import asyncio
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_core_regression import _new_bot
from core.memory_store import MemoryStore
from core.planner import Planner, valid_steps
from core.model_pool import build_llm_pool
from protocols.base import Message
from proactive.proactive import ProactiveManager
from qzone.qzone_browser import QZoneBrowser
from llm.llm import LLMClient
from monitor import web_monitor
from services.services import SearchClient


async def test_planner():
    b = _new_bot()
    with tempfile.TemporaryDirectory() as tmp, patch.object(web_monitor, "AGENT_ROOT", Path(tmp)):
        b.memory_store = MemoryStore(str(Path(tmp) / "memory.db"))
        await b.memory_store.init()
        b.planner = p = Planner(b)
        msg = Message("web", "web:1", "1", text="你好")
        try:
            assert not await p.handle(msg)
            assert not valid_steps(["步骤"] * 7, 6)
            assert not valid_steps([""], 6)
            msg.text = "#任务 查阅文件并总结"
            b.llm = SimpleNamespace(_chat_json=AsyncMock(side_effect=[
                {"steps": ["查阅", "整理"]}, {"action": "adjust", "steps": ["总结资料"]}]))
            generate = b.message_processor.generate_response = AsyncMock(side_effect=["资料", "报告"])
            await b.message_processor.process(msg)
            assert "2 步" in b.sent[0][-1]
            await p.worker
            plan = await b.memory_store.load_plan(p.owner(msg))
            assert plan["results"] == ["资料", "报告"] and plan["steps"][-1] == "总结资料"
            assert web_monitor.recent_plans()[0]["done"] == 2
            assert "报告" in b.sent[-1][-1]
            plan.update(status="running", results=["资料"])
            await b.memory_store.save_plan(plan)
            await b.memory_store.interrupt_plans()
            assert (await b.memory_store.load_plan(p.owner(msg)))["status"] == "interrupted"
            msg.text = "#任务 恢复"
            generate.side_effect = ["恢复成功"]
            await p.handle(msg)
            assert p.context(msg)
            other = Message("web", "web:2", "2", text="#任务")
            assert not p.context(other)
            await p.handle(other)
            assert "暂无任务" in b.sent[-1][-1]
            await p.worker
            assert generate.await_count == 3 and any("恢复成功" in m[-1] for m in b.sent)

            async def wait(*args, **kwargs):
                await asyncio.sleep(10)
            generate.side_effect = wait
            b.llm._chat_json.side_effect = None
            b.llm._chat_json.return_value = {"steps": ["查询"]}
            msg.text = "请帮我先搜一下然后汇总最后写文章"
            await p.handle(msg)
            await asyncio.sleep(0)
            await p.handle(msg)
            assert "已有任务" in b.sent[-1][-1]
            msg.text = "#任务 取消"
            await p.handle(msg)
            assert (await b.memory_store.load_plan(p.owner(msg)))["status"] == "interrupted"
            with patch("core.planner.TIMEOUT", 0.01):
                msg.text = "#任务 恢复"
                await p.handle(msg)
                await p.worker
                assert (await b.memory_store.load_plan(p.owner(msg)))["status"] == "blocked"
        finally:
            await p.close()
            await b.memory_store.close()


async def test_media_and_search():
    b = _new_bot()
    b._download_image_from_qq = AsyncMock(return_value="data:image/png;base64,TEST")
    b._call_vision = AsyncMock(return_value="红色")
    b.llm = SimpleNamespace(chat_vision=AsyncMock(return_value="直出"),
                            chat_with_tools=AsyncMock(return_value=SimpleNamespace(content="备用", tool_calls=[])))
    msg = Message("web", "web:1", "1", images=[{}], text="图中是什么？")
    await b.message_processor.process(msg)
    assert b.sent[-1][-1] == "直出" and not b._call_vision.called
    assert str(b.llm.chat_vision.call_args).count("图中是什么？") == 1
    assert "data:image/png;base64,TEST" in str(b.llm.chat_vision.call_args)
    b.llm.chat_vision.return_value = ""
    await b.message_processor.process(msg)
    assert "没有可用的识图模型" in b.sent[-1][-1] and not b._call_vision.called
    assert "base64" not in str(b.chat_memory)
    b.llm.chat_with_tools.assert_not_called()
    from services.services import MediaService
    media = MediaService(b)
    b._send_ws_request = AsyncMock(return_value={"type": "jpg", "data": "TEST"})
    assert await media.download_qq_image({"file": "图片"}) == "data:image/jpeg;base64,TEST"
    b._send_ws_request.return_value = "data:image/png;base64,TEST"
    assert await media.download_qq_image({"file": "图片"}) == b._send_ws_request.return_value
    for raw, kind in [("/9j/AA==", "jpeg"), ("R0lGODlh", "gif"),
                      ("iVBORw0KGgo=", "png"), ("UklGRgAAAABXRUJQ", "webp")]:
        for value in (raw, {"type": "png", "data": raw}):
            b._send_ws_request.return_value = value
            assert await media.download_qq_image({"file": "图片"}) == f"data:image/{kind};base64,{raw}"
    b._web_search = AsyncMock(return_value=None)
    news = ProactiveManager(b)
    assert await news._ai_news({}) == ""
    b._web_search.return_value = "新闻来源"
    b.llm.chat = AsyncMock(return_value="资讯")
    assert await news._ai_news({"keywords": ["技术"]}) == "资讯"
    client = SearchClient("备用", "https://example.org", deepseek_key="官方")
    with patch("services.services._get_bot_session") as session:
        response = session.return_value.post.return_value.__aenter__.return_value
        response.raise_for_status = Mock()
        response.json.side_effect = [
            {"results": [{"title": "官网", "summary": "摘要"}]},
            {"results": []}, {"code": 200, "data": {"pages": [{"title": "博查"}]}}]
        assert "摘要" in await client.search("查询")
        assert "博查" in await client.search("查询")


async def test_native_routes():
    from llm.claude import make_payload

    route = "YYAPI.group.claude-sonnet-4-6"
    slow = "YYAPI.group.claude-sonnet-5"
    config = {
        "providers": {
            "deepseek": {"models": {"chat": "deepseek-chat"}},
            route: {"vision": True}, slow: {"vision": True},
            "backup": {"vision": False, "models": {"chat": "text-only"}},
        },
        "routing": {"default": "deepseek.chat", "fallback_chain": ["backup", slow, route],
                    "manual_only": ["claude-sonnet-5"]},
    }
    client = SimpleNamespace(base_url="https://www.yyapi.cloud/v1/", api_key="测试")
    llm = LLMClient({"deepseek": Mock(), route: client, slow: client, "backup": Mock()}, config)
    assert [r[0] for r in llm._vision_routes()] == ["deepseek", route]
    config["routing"]["default"] = "deepseek"
    assert next(llm._iter_providers("default"))[2] == "deepseek-chat"
    config["routing"]["default"] = slow
    assert next(llm._iter_providers("default"))[0] == slow
    config["routing"]["default"] = "deepseek.chat"
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,TEST"}}
    messages = [{"role": "user", "content": [{"type": "text", "text": "识图"}, image]}]
    with patch.object(llm, "_chat_sync", side_effect=[TimeoutError(), "识图成功"]) as call:
        assert await llm.chat_vision(messages) == "识图成功"
        assert call.call_args.args[0] is client
    config["routing"]["default"] = route
    config["routing"]["fallback_chain"] = [route]
    tools = [{"function": {"name": "food.search", "parameters": {"type": "object"}}}]
    deepseek = Mock(base_url="https://api.deepseek.com/v1")
    create = deepseek.chat.completions.create
    fn = SimpleNamespace(name="food__search")
    create.return_value.choices = [SimpleNamespace(message=SimpleNamespace(
        content=None, tool_calls=[SimpleNamespace(function=fn)]))]
    previous = {"role": "assistant", "tool_calls": [{"function": {"name": "food.search"}}]}
    llm._complete(deepseek, model="deepseek-chat", tools=tools, messages=[previous])
    sent = create.call_args.kwargs
    assert sent["tools"][0]["function"]["name"] == "food__search"
    assert sent["messages"][0]["tool_calls"][0]["function"]["name"] == "food__search"
    assert fn.name == tools[0]["function"]["name"] == "food.search"
    assert previous["tool_calls"][0]["function"]["name"] == "food.search"
    messages.insert(0, {"role": "system", "content": "助手"})
    body, aliases = make_payload("claude-sonnet-4-6", messages, tools, 200, 0.1)
    assert body["system"] == "助手" and aliases["food__search"] == "food.search"
    assert body["messages"][0]["content"][1]["source"]["data"] == "TEST"
    with patch("llm.claude.requests.post") as post, patch("llm.llm._log_usage"):
        response = post.return_value
        response.status_code = 200
        response.json.return_value = {"content": [
            {"type": "tool_use", "id": "id1", "name": "food__search", "input": {"q": "苹果"}}]}
        reply = await llm.chat_with_tools(messages, tools)
        assert reply.tool_calls[0].function.name == "food.search"
        assert post.call_args.args[0] == "https://www.yyapi.cloud/v1/messages"
        messages.extend([
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "id1", "function": {"name": "food.search", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "id1", "content": "苹果"}])
        response.json.return_value = {"content": [{"type": "text", "text": "完成"}]}
        assert await llm.chat(messages) == "完成"
        turns = post.call_args.kwargs["json"]["messages"]
        assert turns[-1]["content"][0]["tool_use_id"] == "id1"
        assert turns[-2]["content"][0]["name"] == "food__search"
        empty = {"content": [], "stop_reason": "end_turn", "usage": {"input_tokens": 11}}
        post.reset_mock()
        response.json.side_effect = [empty, {"content": [{"type": "text", "text": "苹果"}],
                                             "usage": {"input_tokens": 13, "output_tokens": 2}}]
        result = llm._complete(client, model="claude-sonnet-4-6", messages=messages,
                               tools=tools, max_tokens=200, temperature=0.1)
        assert result.choices[0].message.content == "苹果" and result.usage.total_tokens == 26
        assert post.call_count == 2 and post.call_args_list[0] == post.call_args_list[1]
        post.reset_mock()
        response.json.side_effect = None
        response.json.return_value = empty
        assert await llm.chat(messages) == ""
        assert post.call_count == 2


def test_startup():
    import bot
    spec = {
        ref: dict(api_key="测试", base_url="https://example.org", models={"chat": ref.split(".", 2)[2]},
                  vision=False, tool_use=True)
        for ref in ("other.group.chat", "deepseek.official.deepseek-chat")
    }
    routing = dict(default=next(iter(spec)), fallback_chain=list(spec))
    with patch("bot.load_dotenv"), patch("bot.OpenAI"), patch("openai.OpenAI"), \
            patch("bot.set_bot_instance"), patch("core.model_pool.build_llm_pool", return_value=(spec, routing)), \
            patch("bot.QQBot._load_profile_state"), patch("bot.QQBot._load_proactive", return_value={}), \
            patch.dict("os.environ", {"DEEPSEEK_MODEL": "deepseek-chat"}):
        b = bot.QQBot("config.example.yaml")
        assert b.planner and b.runtime_status
        assert b.llm._resolve()[0] == "deepseek.official.deepseek-chat"
        assert b._sync_model_pool() and b.llm._resolve()[0] == "deepseek.official.deepseek-chat"


async def test_space_progress():
    from core.progress_reporter import report_stage
    b = _new_bot()
    b.progress.FIRST_DELAY = b.progress.INTERVAL = 0.01
    async def read(stage):
        report_stage(stage)
        await asyncio.sleep(0.05)
        return stage
    await asyncio.gather(*(b.progress.with_progress("开始", read(stage), uid, None, "web")
                           for uid, stage in [(1, "读取个人页"), (2, "检查好友圈")]))
    assert len(b.sent) == 2
    for channel, uid, group, message in b.sent:
        assert channel == "web" and message.endswith({1: "读取个人页", 2: "检查好友圈"}[uid])
    b._ensure_qzone_browser = AsyncMock(return_value=SimpleNamespace(get_feeds=AsyncMock(return_value=[])))
    result = await b.command_handler.handle(123, "#我的空间", None)
    assert "无法判断" in result
    b._ensure_qzone_browser.return_value.get_feeds.assert_awaited_once_with(
        20, target_uin="123", mode="target")


def test_feeds_and_models():
    rows = [{"uin": 1, "tid": "a", "pic": [{}], "created_time": 100},
            {"uin": 2, "tid": "b", "content": "其他作者"},
            {"uin": "1", "tid": "c", "rt_con": {"content": "原文"}, "created_time": 200}]
    items = QZoneBrowser._personal_entries(rows + rows, "1")
    assert [i["_display_text"] for i in items] == ["[转发] 原文", "[图片]"]

    browser = QZoneBrowser.__new__(QZoneBrowser)
    for payload in [{"data": {"main": {"feeds": [{"id": 1}]}}}, {"data": {"list": [{"id": 1}]}},
                    [{"id": 1}], {"msglist": [{"id": 1}]}]:
        assert browser._collect_entries([{"text": "cb(" + json.dumps(payload) + ");"}]) == [{"id": 1}]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "config").mkdir()
        (root / ".env").write_text("KEY=mock")
        (root / "config/models.yaml").write_text(
            "providers: [{name: p, groups: [{name: g, key_env: KEY, models: [model-4.1]}]}]")
        spec, routing = build_llm_pool(root)
        llm = LLMClient(spec, {"routing": routing})
        assert next(llm._iter_providers("default"))[2] == "model-4.1"
        llm._record_failure("p.g.model-4.1", SimpleNamespace(status_code=402))
        assert not list(llm._iter_providers("default"))


if __name__ == "__main__":
    asyncio.run(test_space_progress())
    asyncio.run(test_planner())
    asyncio.run(test_media_and_search())
    asyncio.run(test_native_routes())
    test_startup()
    test_feeds_and_models()
    print("任务、识图、资讯、搜索、监控、动态与路由回归通过")
