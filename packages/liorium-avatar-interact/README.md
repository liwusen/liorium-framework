# liorium-avatar-interact

Live2D 语音交互的 Python 侧：表演 realm（六个 agent 工具）+ VAD Processor + live Web 前端
（FastAPI 路由 / WebSocket 协议 v1 / TTS/ASR 端点），以及不依赖 gateway 的独立 CLI。

```
麦克风 → VAD → ASR → Agent → 流式文本 → TTS 分块 → 顺序播放 → 口型 + 表演覆盖
```

- `AvatarRealm`（id `avatar`）：`listAvatarCapabilities` / `setAvatarEmotion` /
  `setAvatarExpression` / `playAvatarMotion` / `setAvatarParameters` /
  `clearAvatarPerformance`；交互分级（light 注入、heavy 打断+push）；VFS 节点
  `avatar://capabilities.json`、`avatar://interactions.json`。
- `AvatarFrontend`：FastAPI 子应用（`/`、`/assets/*`、`/models/*`、`/api/models`、
  `/healthz`、`WS /ws`、`POST /tts`、`POST /asr`、`WS /vad`），token/Origin/路径安全。
- `VadProcessor`（`NAME="VAD"`）：silero-vad，512 samples @16k，子进程内运行。

## 配置

```jsonc
{
  "version": 1,
  "id": "alice",
  "model": "deepseek::chat",
  "realms": [{ "id": "avatar", "source": "liorium.avatar_interact:AvatarRealm" }],
  "frontends": [
    {
      "id": "avatar",
      "source": "liorium.avatar_interact:AvatarFrontend",
      "config": {
        "http_prefix": "/avatar/${conversation}",
        "models_dir": "~/.liorium/models/live2d",
        "default_model": "hiyori_pro_zh/hiyori_pro_t11.model3.json",
        "tts_provider": "gpt-sovits",
        "asr_provider": "funasr"
      }
    }
  ]
}
```

## 两种运行方式

```bash
# 1) 挂在 gateway 上（推荐）：pool.json 里声明 profile，前端自己 mount 到 /f
liorium-gateway --pool pool.json --host 127.0.0.1 --port 8080

# 2) 独立进程（不需要 gateway）
liorium-avatar --profile personas/alice.json --host 127.0.0.1 --port 8080
```

页面地址会打到日志；`GET /gateway/mounts` 也能看到当前挂载。模型与 Cubism Core
由用户提供，Cubism Core 默认走官方 CDN（`cubism_core_path` 可指向本地文件）。
