"""
外部 API 包装: 视觉模型 / 联网搜索 / 图片下载 / URL 抓取
LLM 客户端在 llm.py, 这里只做 LLM 之外的服务

所有 HTTP 请求统一走 aiohttp (异步非阻塞), 共享 bot.get_http_session() 连接池
"""
import asyncio
import aiohttp
import base64
import logging
import os
import re
from typing import TYPE_CHECKING, Optional, Dict

from bs4 import BeautifulSoup

from core.utils import MIME_BY_EXT

if TYPE_CHECKING:
    from bot import QQBot

logger = logging.getLogger("services")


class SearchClient:
    """优先使用 DeepSeek 官方搜索，失败或无结果时回退博查。"""

    def __init__(self, api_key: str, base_url: str, freshness: str = "noLimit", deepseek_key: str = ""):
        self.deepseek_key = deepseek_key
        self.api_key = api_key
        self.base_url = base_url
        self.freshness = freshness

    async def search(self, query: str, count: int = 5) -> Optional[str]:
        if self.deepseek_key:
            try:
                async with _get_bot_session().post(
                    "https://api.deepseek.com/v1/tools/search",
                    headers={"Authorization": f"Bearer {self.deepseek_key}"},
                    json={"query": query, "count": min(50, max(1, count))},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    resp.raise_for_status()
                    pages = (await resp.json()).get("results", [])
                lines = [f"{i}. {p.get('title', '')} {p.get('url', '')}\n{p.get('summary', '')}"
                         for i, p in enumerate(pages[:count], 1) if p.get("title") or p.get("summary")]
                if lines:
                    return "\n".join(lines)
            except (aiohttp.ClientError, TimeoutError, ValueError, AttributeError, TypeError) as exc:
                logger.warning("官方搜索不可用，尝试博查：%s", type(exc).__name__)
        if not self.api_key:
            return None
        try:
            headers = {
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json"
            }
            payload = {
                "query": query,
                "freshness": self.freshness,
                "count": count,
                "answer": True
            }
            # 获取 bot 实例的共享 session (需要在运行时注入)
            # search 方法在 bot 实例化后被调用, 此时可通过全局 or 传参拿到 session
            # 这里用 _get_bot_session() 小工具函数
            session = _get_bot_session()
            async with session.post(self.base_url, json=payload, headers=headers,
                                    timeout=aiohttp.ClientTimeout(total=15)) as resp:
                data = await resp.json()

            logger.info(f"搜索API响应(raw): {str(data)[:500]}")

            if data.get("code") != 200:
                logger.error(f"搜索API错误: {data}")
                return None

            lines = []
            result_data = data.get("data", {})
            if result_data.get("answer"):
                lines.append(str(result_data["answer"]))
            pages = (result_data.get("pages")
                     or result_data.get("webPages", {}).get("value", []))
            for i, page in enumerate(pages[:count], 1):
                title = page.get("title") or page.get("name", "")
                snippet = page.get("snippet", "")
                if title or snippet:
                    lines.append(f"{i}. {title}: {snippet}")
            result = "\n".join(lines) if lines else None
            if result:
                logger.info(f"联网搜索完成: {result[:100]}...")
            return result
        except Exception as e:
            logger.error(f"搜索失败: {e}")
            return None


def _image_data_url(data: str, hint: str = "") -> str:
    """优先按文件头判定格式，兼容 NapCat 缺失类型和 CDN 通用响应头。"""
    if data.startswith("data:image/"):
        hint, data = data[5:].split(",", 1)
    kind = (hint or "").split(";")[0].lower().removeprefix("image/")
    if kind in ("jpg", "jfif"):
        kind = "jpeg"
    header = base64.b64decode(data[:16])
    if header.startswith(b"\xff\xd8\xff"):
        kind = "jpeg"
    elif header.startswith(b"\x89PNG\r\n\x1a\n"):
        kind = "png"
    elif header.startswith((b"GIF87a", b"GIF89a")):
        kind = "gif"
    elif header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        kind = "webp"
    if kind not in ("jpeg", "png", "gif", "webp"):
        raise ValueError("无法确定支持的图片格式")
    return f"data:image/{kind};base64,{data}"


class MediaService:
    """图片下载 / URL 抓取 (aiohttp 异步)"""

    def __init__(self, bot: "QQBot"):
        self.bot = bot

    async def download_qq_image(self, image_info: Dict) -> Optional[str]:
        vcfg = self.bot.config.get("vision", {})
        if vcfg.get("download_via_napcat", True):
            try:
                file_param = image_info.get("file", "")
                data = await self.bot._send_ws_request("get_image", {
                    "file": file_param
                }, timeout=10)
                if data:
                    # 情况1: dict 中有 base64
                    if isinstance(data, dict):
                        if isinstance(data.get("data"), str) and data["data"]:
                            return _image_data_url(data["data"], data.get("type"))
                        # 情况2: dict 中只有 file → 本地路径
                        if data.get("file"):
                            return self._read_local_as_data_url(data["file"])
                    # 情况3: 字符串
                    if isinstance(data, str) and data:
                        if data.startswith("data:image/"):
                            return _image_data_url(data)
                        if len(data) <= 1024 and os.path.isfile(data):
                            return self._read_local_as_data_url(data)
                        return _image_data_url(data)
            except Exception as e:
                logger.error(f"NapCat下载图片失败: {e}")

        img_url = image_info.get("url", "")
        if img_url:
            try:
                headers = {
                    "Referer": "https://qq.com/",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                }
                async with self.bot.get_http_session().get(
                    img_url, headers=headers,
                    timeout=aiohttp.ClientTimeout(total=10)
                ) as resp:
                    if resp.status == 200:
                        img_bytes = await resp.read()
                        img_data = base64.b64encode(img_bytes).decode()
                        mime = resp.headers.get("Content-Type", "image/png")
                        logger.info(f"下载图片成功: {img_url[:60]}...")
                        return _image_data_url(img_data, mime)
            except Exception as e:
                logger.error(f"下载图片失败: {img_url[:60]}... {e}")

        return None

    @staticmethod
    def _read_local_as_data_url(file_path: str) -> Optional[str]:
        try:
            with open(file_path, "rb") as f:
                img_bytes = f.read()
            b64 = base64.b64encode(img_bytes).decode()
            ext = os.path.splitext(file_path)[1].lower()
            mime = MIME_BY_EXT.get(ext, "image/png")
            logger.info(f"本地图片转base64成功, size={len(img_bytes)}")
            return _image_data_url(b64, mime)
        except Exception as e:
            logger.error(f"读取本地图片失败: {file_path} -> {e}")
            return None

    async def fetch_url(self, url: str) -> Optional[str]:
        try:
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            }
            async with self.bot.get_http_session().get(
                url, headers=headers,
                timeout=aiohttp.ClientTimeout(total=10),
                allow_redirects=True
            ) as resp:
                content_type = resp.headers.get("Content-Type", "")

                if "image" in content_type:
                    img_bytes = await resp.read()
                    img_data = base64.b64encode(img_bytes).decode()
                    data_url = _image_data_url(img_data, content_type)
                    desc = await self.bot._call_vision(data_url)
                    return f"[图片]\n{desc}" if desc else "[图片]\n(无法识别)"
                else:
                    html = await resp.text()
                    # 使用 BeautifulSoup 提取可读文本
                    soup = BeautifulSoup(html, "html.parser")

                    # 移除无用标签
                    for tag in soup(["script", "style", "nav", "footer", "header",
                                     "noscript", "iframe", "svg", "form",
                                     "button", "input", "select"]):
                        tag.decompose()

                    # 提取标题
                    title = ""
                    if soup.title and soup.title.string:
                        title = soup.title.string.strip()

                    # 提取 meta description
                    meta_desc = ""
                    meta = soup.find("meta", attrs={"name": "description"})
                    if meta and meta.get("content"):
                        meta_desc = meta["content"].strip()
                    if not meta_desc:
                        meta = soup.find("meta", attrs={"property": "og:description"})
                        if meta and meta.get("content"):
                            meta_desc = meta["content"].strip()

                    # 提取正文文本
                    body = soup.body if soup.body else soup
                    text = body.get_text(separator="\n", strip=True)
                    # 清理空行和多余空白
                    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
                    text = "\n".join(lines)

                    # 组装结果: 标题 + 描述 + 正文 (截断)
                    parts = []
                    if title:
                        parts.append(f"标题: {title}")
                    if meta_desc:
                        parts.append(f"摘要: {meta_desc[:200]}")
                    if text:
                        # 取前 1000 字
                        display = text[:1000] if len(text) > 1000 else text
                        if len(text) > 1000:
                            display += "\n...(内容过长已截断)"
                        parts.append(display)
                    result = "\n\n".join(parts) if parts else None
                    if result:
                        logger.info(f"fetch_url 网页摘要: {result[:150]}...")
                    return f"[网页摘要]\n{result}" if result else "[网页内容为空]"
        except Exception as e:
            logger.error(f"访问URL失败: {e}")
            return None


# ── 工具函数：获取 bot 的共享 session ──────────────────

_bot_instance: Optional["QQBot"] = None


def set_bot_instance(bot: "QQBot"):
    """在 bot 初始化后调用，让 services 模块能访问共享 session"""
    global _bot_instance
    _bot_instance = bot


def _get_bot_session() -> aiohttp.ClientSession:
    """获取 bot 的共享 aiohttp session"""
    if _bot_instance is None:
        raise RuntimeError("bot 实例尚未初始化，请先调用 set_bot_instance()")
    return _bot_instance.get_http_session()
