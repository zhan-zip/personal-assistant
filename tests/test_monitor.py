"""监控窗口冒烟测试: 进程内起 web app, 请求 / 与 /api/status 验证"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import aiohttp
from aiohttp import web

from monitor import web_monitor as wm


async def main():
    app = web.Application()
    app.router.add_get("/", wm.index)
    app.router.add_get("/api/status", wm.api_status)
    app.on_startup.append(wm.on_startup)
    app.on_cleanup.append(wm.on_cleanup)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    base_url = f"http://127.0.0.1:{runner.addresses[0][1]}"

    try:
        async with aiohttp.ClientSession() as s:
            # 1. 首页
            async with s.get(base_url + "/") as r:
                html = await r.text()
                assert r.status == 200 and "模型监控与管理" in html and "任务进度" in html
            print("Test 1 OK: 首页渲染 (含任务进度)")

            # 2. API 聚合
            async with s.get(base_url + "/api/status") as r:
                d = json.loads(await r.text())
            assert set(d) >= {"agent", "plans", "mso_stats", "faults", "decisions", "prefs_md", "mso"}
            print("Test 2 OK: api/status 六个数据源齐全")
            print("  mso.available:", d["mso"]["available"])
            if d["mso"]["available"]:
                refs = list((d["mso"].get("health") or {}).keys())
                print("  mso 模型数:", len(refs), "示例:", refs[0] if refs else "-")
            print("  agent 记录数(最近20上限):", len(d["agent"]["recent"]))
            print("  faults:", len(d["faults"]), " decisions:", len(d["decisions"]))
            print("  prefs_md 长度:", len(d["prefs_md"]))
    finally:
        await runner.cleanup()
    print("\nAll 2 monitor smoke tests passed!")


if __name__ == "__main__":
    asyncio.run(main())
