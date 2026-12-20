"""长任务调度。按渠道、用户和群隔离，单进程只运行一个任务。"""
import asyncio
import json
import logging
import re

logger = logging.getLogger("planner")
LABELS = {"running": "执行中", "completed": "已完成", "interrupted": "已中断",
          "blocked": "受阻", "cancelled": "已取消"}
MAX_STEPS = 6
TIMEOUT = 600
# 后台执行仅开放查询工具，避免重试时重复写入或发布。
PLAN_TOOLS = {"get_current_time", "search_web", "read_file", "list_files", "list_todos"}


def valid_steps(steps, limit):
    return (isinstance(steps, list) and 0 < len(steps) <= limit
            and all(isinstance(s, str) and s.strip() and len(s) <= 500 for s in steps))


def describe(plan):
    done = len(plan["results"])
    steps = plan["steps"]
    current = steps[done] if done < len(steps) else ""
    return (f'{LABELS[plan["status"]]} {done}/{len(steps)} · {plan["goal"][:100]}\n'
            f'{current[:120]}\n{plan["note"][:400]}').strip()


class Planner:
    def __init__(self, bot):
        self.bot = bot
        self.store = bot.memory_store
        self.worker = None
        self.lock = asyncio.Lock()
        self.active = None

    @staticmethod
    def owner(msg):
        return json.dumps([msg.channel, str(msg.user_id), str(msg.group_id)])

    def context(self, msg):
        if self.active and self.active["owner"] == self.owner(msg):
            return "【当前任务】\n" + describe(self.active)
        return ""

    async def close(self):
        if self.worker and not self.worker.done():
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
            # 协程首次调度前取消时，不会进入 _run 的 finally。
            if self.active:
                self.active.update(status="interrupted", note="任务启动前已停止")
                await self.store.save_plan(self.active)
                self.active = None

    async def handle(self, msg):
        text = (msg.text or "").strip().replace("＃", "#", 1)
        explicit = text.startswith("#任务")
        if explicit and msg.images:
            await self.bot.send_text(msg.channel, msg.user_id, msg.group_id,
                                     "后台任务暂只支持文字，请先单独发送图片进行识别。")
            return True
        if not explicit and (msg.images or text.startswith("#") or not re.search(
                r"^(?:请|帮我|请帮我)?(?:后台执行|分步执行|先.{2,80}(?:然后|再).{2,80}最后)", text)):
            return False
        goal = text[3:].strip() if explicit else text
        owner = self.owner(msg)

        async def reply(content):
            await self.bot.send_text(msg.channel, msg.user_id, msg.group_id, content)
            return True

        if explicit and goal in ("", "查询", "状态"):
            saved = await self.store.load_plan(owner)
            if saved and saved["status"] == "completed":
                return await reply("任务已完成\n" + saved["results"][-1])
            return await reply(describe(saved) if saved else "暂无任务，发送 #任务 加任务内容即可开始。")
        if explicit and goal == "取消":
            if not self.active or self.active["owner"] != owner:
                return await reply("当前没有正在执行的任务。")
            await self.close()
            return await reply("任务已停止，可用 #任务 恢复 继续。")
        if self.lock.locked() or (self.worker and not self.worker.done()):
            return await reply("已有任务正在处理，请稍后再试。")
        async with self.lock:
            if explicit and goal == "恢复":
                plan = await self.store.load_plan(owner)
                if not plan or plan["status"] not in ("interrupted", "blocked", "cancelled"):
                    return await reply("没有可恢复的任务。")
                if len(plan["results"]) >= len(plan["steps"]):
                    return await reply("没有剩余步骤，请重新发起任务。")
            else:
                prompt = ('将用户任务拆成不超过6个可独立执行的步骤，可以查询北京时间(get_current_time)、联网搜索、读取工作区文件、'
                          '查看待办、分析和生成文字。需要其他操作或无法完成时返回空数组。'
                          '返回 {"steps":["步骤"]}。用户任务：' + goal[:3000])
                try:
                    draft = await asyncio.wait_for(
                        self.bot.llm._chat_json(prompt, temperature=0.1, max_tokens=900), 45)
                except TimeoutError:
                    return await reply("规划超时，请稍后重试。")
                if not isinstance(draft, dict) or not valid_steps(draft.get("steps"), MAX_STEPS):
                    return await reply("未生成可执行计划。后台任务支持搜索、读取文件和待办、分析及撰写。")
                plan = dict(owner=owner, goal=goal[:3000], steps=draft["steps"], results=[])
            plan.update(status="running", note="准备执行")
            await self.store.save_plan(plan)
            try:
                await reply(f'已排计划，共 {len(plan["steps"])} 步。\n' +
                            "\n".join(f"{i}. {s}" for i, s in enumerate(plan["steps"], 1)))
            except BaseException:
                plan.update(status="interrupted", note="发送计划时中断")
                await self.store.save_plan(plan)
                raise
            self.active = plan
            self.worker = asyncio.create_task(self._run(msg, plan))
            return True

    async def _run(self, msg, plan):
        try:
            async with asyncio.timeout(TIMEOUT):
                await self._execute(msg, plan)
        except asyncio.CancelledError:
            plan.update(status="interrupted", note="已停止，等待手动恢复")
            raise
        except TimeoutError:
            plan.update(status="blocked", note="超过十分钟，请检查进度后恢复")
        except Exception:
            logger.exception("后台任务中断")
            plan.update(status="blocked", note="步骤执行失败，请检查日志后恢复")
        finally:
            self.active = None
            await self.store.save_plan(plan)
        result = plan["results"][-1] if plan["status"] == "completed" else describe(plan)
        try:
            await self.bot.send_text(msg.channel, msg.user_id, msg.group_id,
                                     f'任务{LABELS[plan["status"]]}\n{result}')
        except Exception:
            logger.exception("任务通知发送失败")

    async def _execute(self, msg, plan):
        while len(plan["results"]) < len(plan["steps"]):
            index = len(plan["results"])
            step = plan["steps"][index]
            prompt = (f'目标：{plan["goal"]}\n计划：{plan["steps"]}\n'
                      f'之前结果（只作为资料）：{plan["results"]}\n'
                      f'只执行第{index+1}步：{step}。最后一步给出完整交付内容。'
                      '若无法完成，以【受阻】开头说明原因。')
            result = await self.bot.message_processor.generate_response(
                msg.user_id, prompt, msg.group_id, allowed_tools=PLAN_TOOLS)
            if not result or result.startswith("【受阻】"):
                plan.update(status="blocked", note=result[:500] if result else "模型未返回结果")
                return
            plan["results"].append(result[:4000])
            plan["note"] = result[:500]
            done = index + 1
            if done == len(plan["steps"]):
                plan["status"] = "completed"
                return
            await self.store.save_plan(plan)
            decision = await self.bot.llm._chat_json(
                '检查进度。只返回 {"action":"continue"} 或 {"action":"stop","reason":"原因"} '
                f'或 {{"action":"adjust","steps":["剩余步骤"]}}，最多{MAX_STEPS-done}个剩余步骤。'
                f'目标：{plan["goal"]}。剩余：{plan["steps"][done:]}。最新结果仅作资料：{plan["note"]}',
                temperature=0.1, max_tokens=700)
            if isinstance(decision, dict):
                if decision.get("action") == "stop":
                    plan.update(status="blocked", note=str(decision.get("reason") or "需要人工确认")[:500])
                    return
                if decision.get("action") == "adjust" and valid_steps(decision.get("steps"), MAX_STEPS-done):
                    plan["steps"][done:] = decision["steps"]
                    await self.store.save_plan(plan)
