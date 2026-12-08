# I2 部署与联调说明（12/12 联调用）

## 1. 组合方式

所有真实适配器都按环境变量启用，配错会**拒绝启动**并说明缺什么；`GET /healthz` 返回当前组合（不含密钥）。变量表见 `brandvault_api/config.py` 顶部。

| 场景 | 推荐组合 | 需要的凭据 |
|---|---|---|
| 本地开发 / 无密钥 | `SCENE=pyscenedetect`、`ASR=faster-whisper`（`WHISPER_MODEL=small`）、`EMBEDDER=hash`、`OBJECT_STORE=local` | 无 |
| 12/12 联调（推荐） | `OBJECT_STORE=oss`、`SCENE=pyscenedetect`、`ASR=paraformer`、`EMBEDDER=dashscope` | 百炼 API Key；OSS 桶与 RAM 子账号 AK（只读该桶） |
| 联调但暂无百炼 Key | 上一行把 `ASR` 换成 `faster-whisper`、`EMBEDDER` 换成 `hash` | OSS |

变量名前缀省略了 `BRANDVAULT_`。

## 2. 启动

```bash
docker build -t brandvault-ai:i2 .                       # 加 --build-arg WITH_WHISPER=1 才带本地 ASR
docker volume create brandvault-data                     # 用具名卷；若用宿主目录，先 chown -R 10001:10001 该目录
docker run -d --name brandvault-ai -p 8080:8080 -v brandvault-data:/data \
  -e BRANDVAULT_API_TOKEN=<内部token> \
  -e BRANDVAULT_OBJECT_STORE=oss -e OSS_BUCKET=<桶> -e OSS_REGION=cn-hangzhou \
  -e OSS_ENDPOINT=https://oss-cn-hangzhou-internal.aliyuncs.com \
  -e OSS_PUBLIC_ENDPOINT=https://oss-cn-hangzhou.aliyuncs.com \
  -e OSS_ACCESS_KEY_ID=<AK> -e OSS_ACCESS_KEY_SECRET=<SK> \
  -e BRANDVAULT_SCENE=pyscenedetect -e BRANDVAULT_ASR=paraformer -e BRANDVAULT_EMBEDDER=dashscope \
  -e DASHSCOPE_API_KEY=<百炼Key> brandvault-ai:i2
curl -s localhost:8080/healthz
docker exec brandvault-ai python -m brandvault_api.admin check --object-key <一个已上传的 key>   # 实测百炼与 OSS
```

- 只能一个副本、一个进程（单进程锁）。同一 `/data` 卷起第二个容器会启动失败。
- ECS 与 OSS 同地域时 `OSS_ENDPOINT` 填内网 endpoint 省流量费，但**必须同时填 `OSS_PUBLIC_ENDPOINT`**：签给百炼的文件 URL 要能从公网访问，否则转写全部失败（只填内网 endpoint 时程序会自动用默认公网域名签名）。
- 云端转写轮询会占住执行线程（单个最长 15 分钟），默认 `BRANDVAULT_WORKERS=4`；长视频多时调大。
- 转写等可选阶段失败时任务仍是 `done`，但 `GET /ai/tasks/{id}` 的 `warnings` 和对应阶段的 `error_code` 会写明原因；排查好后**重新提交同一文件**即补做。
- OSS 凭据目前只支持环境变量里的静态 AK（或静态 STS token，不会自动刷新）；ECS RAM 角色自动轮换是后续项。
- 换了 `EMBEDDER` 或 `ASR`、或阶段版本升级：停容器 → `docker run --rm -v brandvault-data:/data -e ...（同上） brandvault-ai:i2 python -m brandvault_api.admin reprocess --all` → 再启动。它会先实测向量服务，连续 3 个素材失败即中止。

## 3. 前端联调顺序（与契约 §2 对应）

1. `POST /ai/brands` 建品牌
2. 浏览器按全栈侧签名直传到 OSS，拿到 `object_key` 与文件 `sha256`
3. `POST /ai/assets/ingest` → 立即拿到 `task_id`（202）
4. 轮询 `GET /ai/tasks/{task_id}` 至 `done`；`cached` / `skipped` 都算完成
5. `POST /ai/search`，命中结果带 `start_ts` / `end_ts`（秒）

## 4. 已验证 / 未验证（2026-12-08）

| 项 | 状态 | 证据 |
|---|---|---|
| PySceneDetect 镜头切分 | **已验证** | 现场生成的三段硬切视频，切点误差 ≤2 帧；23 秒视频 0.5 秒切完 |
| faster-whisper 本地 ASR + 词级分配到镜头 | **已验证** | LibriSpeech 三句口播拼到三个镜头：每个镜头的文本与该镜头真实口播逐句一致，三条检索各命中正确镜头 |
| 百炼多模态向量请求 / 响应 | 按官方文档实现，假服务测试 | **未用真实 Key 调用**：拿到 Key 后跑 `scripts/smoke_real_services.py embed` |
| 百炼 Paraformer 提交 / 轮询 / 结果解析 | 按官方文档实现，假服务测试 | **未用真实 Key 调用**：`scripts/smoke_real_services.py oss-asr <key>` |
| OSS 下载 / 不存在 / 无权限 / 预签名 | 真实 SDK 对本地假 OSS 服务 | **未连真实桶** |
| Docker 镜像 | 同依赖在干净 venv 安装后全部测试通过 | **未实际 build**（开发环境无 Docker） |
