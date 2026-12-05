# liorium-speech

TTS / ASR 统一接口与实现：配置、provider、本地 ASR Processor、GPT-SoVITS 服务管理与安装器。

**依赖方向**：只依赖 `liorium-core` 与 `liorium-processor`；不 import `liorium.agent` /
`liorium.realm_base` / `liorium.frontend`。调用方（例如 `liorium-avatar-interact`）依赖本包，
反向禁止。

## 配置

`~/.liorium/speech.json`（0600；CLI 写入时自动 chmod），环境变量可覆盖单值：

| 环境变量 | 覆盖 |
|---|---|
| `LIORIUM_SPEECH_TTS_PROVIDER` | `tts.provider` |
| `LIORIUM_SPEECH_ASR_PROVIDER` | `asr.provider` |
| `LIORIUM_SPEECH_GPT_SOVITS_ROOT` | `tts.gpt_sovits.root` |
| `LIORIUM_SPEECH_OPENAI_BASE_URL` / `_KEY` | OpenAI 兼容端点（TTS/ASR 共用） |
| `LIORIUM_SPEECH_MIMO_KEY` | MiMo key |
| `LIORIUM_SPEECH_DEEPSEEK_BASE_URL` / `_KEY` | DeepSeek 端点（TTS/ASR 共用） |
| `LIORIUM_SPEECH_FAUSTBOT_BASE_URL` / `_SERVICE_KEY` | FaustBot Cloud |

## CLI

```bash
liorium-speech config show [--json]          # 打码后的配置
liorium-speech config set tts.provider=edge   # 点路径赋值（值按 JSON 解析）
liorium-speech doctor [--json]                # 依赖/端点/安装状态自检
liorium-speech gpt-sovits status|install|upgrade|verify|remove
liorium-speech tts start|stop|status
```

## 代码

```python
from liorium.speech import synthesize, transcribe, load_config

cfg = load_config()
audio, mime = await synthesize("你好呀。", config=cfg)          # AudioResult
text = await transcribe(audio_bytes, filename="a.wav", mime="audio/wav", config=cfg)
```

- TTS provider：`gpt-sovits`、`edge`、`openai`、`mimo`、`deepseek`、`faustbot_cloud`
- ASR provider：`funasr` / `whisper`（子进程 Processor，本地加载模型，不启 HTTP）、
  `openai`、`mimo`、`deepseek`、`faustbot_cloud`（主进程直接 HTTP）

所有 provider 主进程调用；GPT-SoVITS 是外部服务，由本包管理其进程（只杀自己拉起的）。
