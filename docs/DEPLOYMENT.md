# Phase 6 部署与联调

## 容器和模型

在 GTX 1650 目标机上确认 `nvidia-smi` 可以看到显卡，并已配置 Docker 的 NVIDIA 容器运行时。将 `.env.example` 复制为 `.env`，填写 Meta 和云端对话配置。将 `OLLAMA_MODEL` 设为已准备验证的本地 E4B 4-bit 模型名。

```bash
docker compose --profile inference up -d --build
docker compose exec ollama ollama pull medgemma2:e4b-q4_K_M
docker compose exec ollama ollama list
docker compose ps
```

仓库中的 Ollama 服务需要 GPU，并受 1.5 GiB 容器内存限制。官方标签的模型文件大小为 6.6 GB。上线前用样例报告测量适配性。用 `docker stats` 记录两个容器的峰值内存，用 `nvidia-smi --loop=1` 记录请求前、单页请求期间和最后一次请求结束三分钟后的显存。同时记录单页请求耗时。验收以应用和 Ollama 合计 ≤ 3.5 GiB、峰值显存 < 4 GB，以及空闲后 Ollama 进程显存是否释放为准。

## 公网回调

在已授权的 Cloudflare 账号创建命名 Tunnel 和 DNS 记录。以 [cloudflared.yml.example](../deploy/cloudflared.yml.example) 为模板，填写隧道 UUID、凭据文件绝对路径和回调域名。该示例只转发 `/webhook/whatsapp`，其余路径返回 404。

```bash
cloudflared tunnel --config /path/to/medkin.yml ingress validate
cloudflared tunnel --config /path/to/medkin.yml run
```

在 Meta 应用的 WhatsApp Webhook 设置中填写 HTTPS 域名加 `/webhook/whatsapp`，Verify Token 使用 `.env` 中的同一值，订阅 `messages` 字段。验证通过后，确认签名请求返回 200，以及公网访问 `/debug/message` 和 `/docs` 均返回 404。[Cloudflare ingress 文档](https://developers.cloudflare.com/tunnel/features/locally-managed-tunnels/configuration-file/)

## 家庭账号验收

在真实目标库中为授权测试成员登记 WhatsApp 手机号。按顺序发送一条中文症状语音、在 10 秒窗口内发送三张样例报告图片，然后请求近期就诊摘要。分别核对语音转写和症状入库、三图仅生成一份报告和一次分析结果，以及摘要读取了该成员的历史记录。
