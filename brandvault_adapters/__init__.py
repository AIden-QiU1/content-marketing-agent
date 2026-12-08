"""brandvault_adapters —— 真实模型与云服务适配器（I2）。

核心库 brandvault/ 只定义协议、保持零依赖；这里放需要第三方库或外部服务的实现：

| 模块 | 适配器 | 依赖 |
|---|---|---|
| scene.py | PySceneDetectDetector（镜头切分） | scenedetect（含 opencv-python）、ffmpeg |
| asr.py | FasterWhisperTranscriber（本地）/ ParaformerTranscriber（百炼，需 URL） | faster-whisper / 无 |
| embed.py | DashScopeMultimodalEmbedder（百炼多模态向量，文本+画面融合） | 无（标准库 HTTP）+ ffmpeg |
| oss_store.py | OssFetcher（阿里云 OSS 拉取 + 预签名 URL） | alibabacloud-oss-v2 |

每个模块都延迟导入自己的第三方依赖，没装的适配器不影响其他适配器。
"""
