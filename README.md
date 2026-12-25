# Personal Assistant

一个基于 LLM 的**个人 AI 助理** agent 项目，本地部署、全异步、模块化设计。

> 核心思路：**协议层与 AI 能力层分离**。底层通过协议适配层对接多种聊天渠道（目前：QQ、网页），上层是统一的"私人助理"能力（对话、工具、记忆、主动行动），并通过 MCP 与其他 AI agent 互通。

## 功能特性

- **私人助理能力**（协议无关）：
  - 自然语言对话 + tool-calling 多轮循环，LLM 自主决定是否调用工具
  - 多模型路由与容灾，支持从 model-switch 清单生成对话池
  - 后台任务规划、逐步执行、调整步骤、进度查询和中断恢复
  - 分层记忆：短期对话（SQLite + FTS5）/ 长期事实（per-user facts）/ 向量语义（ChromaDB RAG）
  - 主动行动：主动消息、自动改资料、自动发动态（LLM 判断，可跳过）
  - 反幻觉机制：撤回检测双重路径、输出过滤
- **多协议接入**（协议适配层）：
  - QQ（NapCat / OneBot v11）
  - 自制网页聊天（`http://127.0.0.1:8080`）
  - 架构可扩展其他渠道（如微信）
- **工具调用（15 个）**：联网搜索、图片识别（DeepSeek 优先，支持切换到具备视觉能力的对话模型）、资料管理、沙箱文件读写、待办管理、QQ 空间自动化
- **MCP 双向联动**：
  - 作为 **MCP Server** 被其他 AI agent 调用（`notify_user` / `get_status` / `get_bot_profile` / `read_todos`）
  - 作为 **MCP Client** 连接其他本地 agent 的 MCP server，动态并入其工具
- **稳定性**：WebSocket 自动重连、进度消息

## 技术栈

| 类别 | 技术 |
|------|------|
| 语言 | Python 3.13+ |
| 架构 | 协议适配层（adapter 模式）+ AI 核心层分离 |
| 协议 | OneBot v11（NapCat）、MCP、WebSocket |
| LLM | DeepSeek、YYAPI Claude（原生 Messages 接口） |
| 存储 | SQLite（+ FTS5 中文检索）、ChromaDB（向量） |
| 自动化 | Playwright（QQ 空间） |
| 网络 | aiohttp，模型同步请求通过 asyncio.to_thread 执行 |

## 快速开始

### 前置要求
- Python 3.13+
- （使用 QQ 渠道时）NapCat（QQ 协议桥接）

### 1. 启动 NapCat（仅 QQ 渠道需要）
进入 `napcat_shell/`，双击 `launcher.bat`，用 QQ 小号扫码登录。**登录后不要关闭窗口。**

### 2. 安装依赖
```bash
pip install -r requirements.txt
```

### 3. 配置密钥
复制 `.env.example` 为 `.env`，填入 API Key（详见文件内注释）。

### 4. 启动
```bash
python bot.py
```

## 项目结构

```
protocols/         协议适配层（onebot=QQ / web=网页）→ 统一 Message
core/              核心管线（事件路由 / 消息处理 / 指令 / 记忆 / 进度 / 反幻觉）
llm/               多 provider LLM 路由 + 容灾 + 工具注册中心
mcp_integration/   MCP Server（被外部 agent 调）+ MCP Client（接其他 agent 工具）
core/memory_store  SQLite 存储层（messages / facts / todos / events / FTS5）
core/vector_store  ChromaDB 向量语义记忆（RAG）
qzone/             QQ 空间自动化（Playwright 浏览器）
qq_profile/        资料管理（昵称/签名/头像/背景）
services/          外部服务（视觉模型 / 联网搜索 / 媒体下载）
proactive/         后台主动任务（主动消息 / 自动发动态 / 自动改资料）
```

## 测试

```bash
python tests/test_protocols_mock.py      # 协议层
python tests/test_llm_router.py          # LLM 路由与容灾
python tests/test_memory_store.py        # SQLite 记忆
python tests/test_vector_store.py        # 向量语义记忆（RAG）
python tests/test_mcp_client.py          # MCP Client 接入
python tests/test_mcp_server.py          # MCP Server
python tests/test_tools_phase4.py        # 文件/待办工具
python tests/test_core_regression.py     # 核心回归
python tests/test_nick_pattern.py        # 昵称防护
python tests/test_profile_guard.py       # 资料护栏
```

## 许可
[MIT](LICENSE)

## 本地语义记忆

安装可选依赖 `pip install -r requirements-memory.txt`，首次使用前执行 `hf download BAAI/bge-small-zh-v1.5` 缓存模型。运行时只从本机加载，缺少依赖或模型时跳过语义检索。首次启动会从 SQLite 历史建立独立的 512 维索引，保留原索引。检索范围限定在当前会话。

## 对话和识图

QQ 图片、头像、图片链接和 `#测试识图 <图片URL>` 共用识图路由。优先使用支持图片的 DeepSeek，失败时尝试池内其他具备视觉能力的模型。图片只随当轮请求发送，历史中保留文字和占位符。

YYAPI 的 Claude 模型通过原生 `/v1/messages` 接口调用，支持文本、图片和工具结果回传。如果中转返回正常结束但内容列表为空的响应，客户端会再请求一次，复用已有的工具结果。重试可能产生额外费用。服务商地址填写至 `/v1`。将有问题的型号放入 `llm.routing.manual_only` 可跳过自动降级，仍可通过 `#模型 切换` 手动测试。模型清单和密钥需在本机单独配置。

## QQ 空间

`#我的空间` 读取当前对话用户自己发布的说说，`#空间 <QQ号>` 读取指定用户的说说，`#好友圈` 读取好友动态。个人说说和好友圈分别读取对应页面。长查询会报告已用时间、当前阶段和已读取数量；没有读到记录时会明确说明结果尚未确认，不会推断对方没有发布动态。

## 后台任务与监控

发送 `#任务 搜索 Python 最新稳定版，整理三条主要变化并附来源`，机器人会先发计划，再在后台执行并回复结果。也可用“后台执行”或“分步执行”开头。普通对话保持原有处理方式。

| 命令 | 用途 |
| --- | --- |
| `#任务` 或 `#任务 查询` | 查看本会话最近一项任务的状态或结果 |
| `#任务 取消` | 停止运行中的任务 |
| `#任务 恢复` | 从中断或受阻的步骤继续 |
| `#模型 列表`、`#模型 刷新` | 查看对话池或重新加载清单 |
| `#模型 切换 0` | 按列表序号临时切换，刷新或重启后恢复配置 |

同一进程一次运行一个后台任务，最多 6 步，执行上限 10 分钟。支持时间查询、联网搜索、列出及读取工作区文件、查看待办和生成文字。每个会话只保留最近一项任务，新任务会替换旧记录。首次启动时自动建表，重启后需手动恢复。

运行 `python -m monitor.web_monitor`，访问 [本机监控页](http://127.0.0.1:8310)。页面可查看任务、用量、近期消息处理状态，并通过 model-switch 管理模型。页面包含私人信息且有写入功能，请仅在可信本机使用。添加模型会触发真实测试，能力探测和跑分也会产生调用费用。更新清单后在聊天中发送 `#模型 刷新`。

搜索默认优先使用 DeepSeek 官方接口，专用密钥变量为 `DEEPSEEK_SEARCH_API_KEY`，未设置时读取 `DEEPSEEK_API_KEY`。失败时回退博查。若对话密钥来自第三方，请单独配置官方搜索密钥或关闭 `search.prefer_deepseek`。定时资讯配置参考 `config.example.yaml` 的 `ai_news` 示例，需要启用主动消息和相应任务，时间采用北京时间。

### 空间配图与转发

用 `#我的空间` 或 `#好友圈` 查看列表预览及配图数量。10 分钟内在同一聊天发送 `#动态详情 1` 查看最近一次命令列表的第 1 条，显示接口已提供的正文、转发来源和配图解读。每次最多识别 3 张，`#动态详情 1 4` 从第 4 张继续。也可直接问“我最新一条说说的文字和配图是什么”。列表不识图，单条识图会将配图交给已配置的视觉模型。页面未展开或未返回的内容可能不完整。
