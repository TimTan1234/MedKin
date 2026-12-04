# Family Health Assistant (WhatsApp + MedGemma 2) 架构设计文档

## 1. 项目定位
基于 WhatsApp 入口的家庭健康档案与就医辅助系统。采用**混合双层 AI 架构（方案 A）**：
- **日常闲聊与情绪安抚**：由云端通用大模型（OpenAI 兼容接口）负责，保证中文口语自然、响应快且不占本地显存。
- **体检报告解析与隐私建档**：由本地 Ollama 运行的 **MedGemma 2 E4B (4-bit)** 负责，原始体检图片/PDF 与家庭健康数据库 100% 留存本地，绝不上传云端。

> **安全底线**：本系统仅作为“健康记录管家”与“诊前信息整理助手”，严禁做出临床诊断或开具处方/停药建议。

---

## 2. 目标宿主机硬件基线与资源红线
系统部署在家庭本地服务器上，所有代码与容器配置必须严格遵守以下硬件约束：
- **CPU**：AMD Ryzen 5 3550H（4 核 8 线程）
- **内存**：单通道 16GB DDR4 2667MHz（扣除宿主系统后，本项目峰值内存预算 ≤ 3.5GB）
- **GPU**：NVIDIA GeForce GTX 1650（4GB 显存，整套系统最核心瓶颈）

### 必须遵守的防 OOM / 防爆显存红线
1. **单模型串行推理**：Ollama 强制配置 `OLLAMA_MAX_LOADED_MODELS=1`、`OLLAMA_NUM_PARALLEL=1`。
2. **用完即释放**：Ollama 强制配置 `OLLAMA_KEEP_ALIVE=3m`，空闲 3 分钟自动卸载显存。
3. **上下文上限**：调用本地 MedGemma 2 时，显式传入 `num_ctx: 8192`，禁止使用默认大窗口导致 KV Cache 撑爆 4GB 显存。
4. **ASR 纯 CPU 运行**：语音转文字使用 `faster-whisper (small, int8)`，强制 `device="cpu"`，绝不抢占 GTX 1650 显存。
5. **禁跑浏览器内核**：WhatsApp 接入层禁止使用基于 Chromium/Puppeteer 的重型桥接镜像。

---

## 3. 系统拓扑图

```text
[家人 WhatsApp] (文字 / 语音 / 化验单照片 / 多页 PDF)
       │
       ▼ (HTTPS Webhook & Cloud API)
[Cloudflare Tunnel / Tailscale Funnel] (内网穿透，免公网 IP)
       │
       ▼
┌─────────────────────────────────────────────────────────────────┐
│                本地后端服务 (Python 3.11 + FastAPI)              │
│                                                                 │
│  1. Adapter 层: WhatsApp 消息收发抽象 (默认 Meta Cloud API)       │
│  2. Webhook 入口: 校验签名 -> 立即返回 200 OK -> 投递异步队列      │
│  3. 身份路由: phone_number -> member_id (支持对话中代记他人)      │
│  4. 安全红线层: 危急症状硬规则拦截 (先于 LLM 执行)                 │
│  5. 媒体预处理:                                                  │
│     • 语音 -> faster-whisper (CPU, small, int8) -> 文本          │
│     • 多图 -> 10秒防抖缓冲窗口 (Debounce) 合并为同一份报告         │
│     • PDF  -> PyMuPDF 逐页渲染为 PNG (max 1600px)                │
│  6. 业务编排:                                                    │
│     • 日常对话流 -> 云端 LLM + Function Calling -> SQLite        │
│     • 体检报告流 -> 本地 Ollama (MedGemma 2 E4B) 逐页串行提取     │
└───────────────────┬──────────────────────────┬──────────────────┘
                    │                          │
        ┌───────────▼───────────┐   ┌──────────▼──────────────┐
        │     AI 推理引擎        │   │      本地持久化存储       │
        │ • 云端: OpenAI 兼容API │   │ • SQLite (WAL 模式)      │
        │ • 本地: Ollama         │   │ • 本地目录 (/data/files) │
        │   (MedGemma 2 E4B Q4) │   │   存放原始报告图片/PDF    │
        └───────────────────────┘   └─────────────────────────┘

