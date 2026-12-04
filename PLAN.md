## 4. `PLAN.md`

```markdown
# Family Health Assistant 开发计划与 Agent 执行指南

## 给开发模型/Agent 的全局编码约束
在编写任何代码之前，请严格遵守以下规则：
1. **遵循硬件红线**：阅读 `docs/ARCHITECTURE.md` 第 2 节。所有涉及 Ollama 和 Whisper 的调用必须串行排队、低显存/内存占用，严禁并发加载多模型。
2. **Mock 优先**：开发与自测阶段不要阻塞在 Meta WhatsApp 官方审核上。先实现 `mock_cli.py`（提供本地 `/debug/chat` 和 `/debug/upload` 接口），确保全链路可脱离外网独立测试。
3. **异步防超时**：WhatsApp Webhook 路由必须在 500ms 内返回 `200 OK`，所有 LLM、ASR、图像处理逻辑必须异步执行。
4. **敏感数据零外泄**：体检报告图片、PDF 原件绝不允许发给云端 LLM API，必须严格路由到本地 Ollama。
5. **增量交付**：每完成一个 Phase，必须运行对应的单元测试或本地接口验证通过后，再进入下一个 Phase。

---

## Phase 1：项目骨架、配置与 SQLite 数据库
- [x] 初始化目录结构、`requirements.txt`、`.env.example`、`Dockerfile`、`docker-compose.yml`。
- [x] 实现 `app/config.py`（使用 `pydantic-settings` 管理所有环境变量）。
- [x] 根据 `docs/DATABASE.md` 创建 `app/db/schema.sql` 与 `app/db/database.py`（启动时自动建表、开启 WAL 和外键）。
- [x] 实现 `app/db/repositories.py`：
  - 成员管理（含按手机号查人、按昵称/别名模糊查人）
  - 会话读写（支持按成员拉取最近 N 条）
  - 症状记录增改查、用药增改查
  - 体检报告与单项指标批量入库、**按 `member_id + item_code/item_name` 查询历年趋势**
- [x] 编写 `tests/test_db.py` 并运行通过。
- **验收标准**：运行 `pytest tests/test_db.py` 全绿；提供初始化脚本可预置 2~3 位家庭成员。

---

## Phase 2：消息适配器与 Webhook 异步底座
- [x] 定义 `app/adapters/base.py` 抽象类（`send_text`, `download_media`, `parse_webhook`）。
- [x] 实现 `app/adapters/mock_cli.py` 与本地调试路由（`POST /debug/message`，支持传文本、语音文件、图片/PDF 文件，直接返回或打印回复）。
- [x] 实现 `app/adapters/whatsapp_cloud.py`：
  - `GET /webhook/whatsapp`（Meta Verify Token 校验）
  - `POST /webhook/whatsapp`（校验签名、解析 text/audio/image/document、立即返回 200 OK 并投递后台任务）
  - 封装 Meta Cloud API 发送文本与下载媒体文件方法。
- **验收标准**：通过 `curl` 或 FastAPI Swagger (`/docs`) 调用 `/debug/message` 能完整走通消息收发，且 Webhook 响应时间 < 100ms。

---

## Phase 3：危急红线拦截 + 云端对话层与工具调用
- [x] 实现 `app/services/guardrail.py`（按 `docs/PROMPTS_AND_TOOLS.md` Layer 0 规则实现拦截与高危自动落库），并编写 `tests/test_guardrail.py`。
- [x] 实现 `app/services/tools.py` 中的 5 个核心业务工具函数，对接 `repositories.py`。
- [x] 实现 `app/services/cloud_chat.py`：
  - 组装 System Prompt + 最近 10 轮历史 + 当前消息。
  - 实现标准的 OpenAI Tool Calling 循环（最多 3 轮 tool_calls 防止死循环）。
  - 持久化用户消息与助手回复到 `conversations` 表。
- **验收标准**：
  1. 发送“胸口剧烈压榨痛喘不上气”，立即触发红线急救提示且不调用云端 LLM。
  2. 发送“我妈昨晚没睡好，早上测血压 148/92”，能自动识别代记并写入 `symptom_logs`；接着发“记错了是 138/88”，能正确更新上一条记录。
  3. 发送“整理一下我妈最近 30 天记录准备复诊”，能调出结构化《就诊备忘录》。

---

## Phase 4：CPU 语音转写 + 多图防抖缓冲与 PDF 拆页
- [x] 实现 `app/services/asr_service.py`：
  - 使用 `faster-whisper` (`small`, `int8`, `device="cpu"`).
  - 实现懒加载与闲置自动释放（如 5 分钟无语音请求则卸载模型释放内存），并通过 `asyncio.Lock` 保证串行推理。
- [x] 实现 `app/services/media_buffer.py`：
  - 针对同一成员连续发送的多张图片，实现 **10 秒防抖缓冲窗口**（10 秒内收到新图则重置定时器，超时后打包合并触发一次分析任务）。
  - 使用 `PyMuPDF` 将 PDF 逐页渲染为 PNG，并将所有图片长边等比缩放至 ≤1600px，归档至 `data/files/`。
- [x] 编写 `tests/test_media_buffer.py` 验证防抖合并逻辑。
- **验收标准**：连发 3 张测试图片，10 秒后仅触发 1 次聚合回调；上传 15 秒中文语音能准确转写为文本并进入对话流。

---

## Phase 5：本地 MedGemma 2 E4B 体检报告解析管线
- [x] 实现 `app/services/local_medgemma.py`：
  - 内置全局 `asyncio.Queue` + 单 Worker 协程，确保任何时候只有 1 个本地视觉推理任务在执行。
  - 接收打包后的图片列表后，先通过 Adapter 发送“正在分析”回执。
  - **逐页串行**调用 Ollama `/api/chat`（强制 `num_ctx=8192`, `format="json"`, `temperature=0.1`），带 JSON 解析失败时的 1 次重试与容错跳过机制。
  - 合并所有页面的 `items` 并写入 `checkup_reports` 与 `checkup_items`。
  - 查询该成员历年同名指标，生成三段式大白话总结（若需语言润色，仅将**不含姓名/医院的纯数值同比 JSON**交给总结模板，或直接由本地 MedGemma 2 生成）。
- **验收标准**：上传一份真实（或样例）3 页体检 PDF，系统不爆显存（峰值显存 < 4GB）、成功入库结构化指标，并输出带同比趋势的三段式解读；3 分钟后 `nvidia-smi` 显示显存自动归零。
- **验证状态**：三页样例 PDF 已通过模拟 Ollama 的上传、入库和历史趋势测试。GTX 1650 的显存峰值与空闲卸载待实机验证。

---

## Phase 6：容器化部署与联调上线
- [ ] 在目标服务器验证 `docker compose up -d` 拉起 `ollama` 与 `app`，确认 GPU 透传正常。
  - [x] 当前机器完成应用镜像构建与 Compose 启动，真实 CPU Whisper 转写写入 SQLite。Docker GPU 探测失败，当前机器只有 Intel 集显。
- [ ] 拉取/导入 MedGemma 2 E4B 量化模型到 Ollama，实测单页解析耗时与内存峰值。
- [ ] 配置 Cloudflare Tunnel（或 Tailscale Funnel）暴露 HTTPS 回调地址并绑定 Meta WhatsApp Cloud API Webhook。
  - [x] 校验 Cloudflare ingress 模板。临时 Cloudflare Quick Tunnel 通过公网 HTTPS challenge 和签名 POST 验证，调试路由返回 404。临时隧道已关闭。
- [ ] 用真实家庭成员手机号完成端到端验收：语音报症状、连拍 3 张化验单、查询历史就诊摘要。


**本地回归**：`pytest` 58 项通过，Compose 配置检查通过。目标机资源测量和真实家庭账号联调仍待验证。部署步骤见 [DEPLOYMENT.md](docs/DEPLOYMENT.md)。
