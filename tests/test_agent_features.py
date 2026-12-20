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
    b.vision_client = object()
    b._download_image_from_qq = AsyncMock(return_value="data:image/png;base64,TEST")
    b._call_vision = AsyncMock(return_value="红色")
    b.llm = SimpleNamespace(supports_vision=lambda: True, chat_vision=AsyncMock(return_value="直出"),
                            chat_with_tools=AsyncMock(return_value=SimpleNamespace(content="备用", tool_calls=[])))
    msg = Message("web", "web:1", "1", images=[{}])
    await b.message_processor.process(msg)
    assert b.sent[-1][-1] == "直出" and not b._call_vision.called
    b.llm.chat_vision.return_value = ""
    await b.message_processor.process(msg)
    assert b.sent[-1][-1] == "备用" and b._call_vision.called
    assert "base64" not in str(b.chat_memory)
    assert "红色" in str(b.llm.chat_with_tools.call_args)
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


def test_feeds_and_models():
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
    asyncio.run(test_planner())
    asyncio.run(test_media_and_search())
    test_startup()
    test_feeds_and_models()
    print("任务、识图、资讯、搜索、监控、动态与路由回归通过")
