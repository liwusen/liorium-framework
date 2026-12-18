r"""真模型多模态端到端（``@pytest.mark.live``，默认跳过）。

本仓库的 ``glm-5.3-flash`` 元数据 ``modalities.input`` 包含 text / image / video，
但不含音频。用例覆盖：

- ``read`` 读取磁盘图片和视频：请求期产生 image_url / video_url 原生块；
- ``execute`` 内 ``toolMMOutput.putFile`` 提交视频：后续请求收到视频块；
- 音频引用在无音频能力模型上降级成显式文本且不报错；
- ``media.video.enabled=false`` 时视频降级成显式文本。

本地运行前设置（密钥从环境变量读；不要写入仓库）：

```powershell
$env:OPENCODE_GO_MODEL = "glm-5.3-flash"
$env:OPENCODE_GO_KEY = (Get-Content ~/.liorium/providers.json -Raw |
  ConvertFrom-Json).providers | Where-Object name -eq 'Go' | ForEach-Object key
.\.venv\Scripts\python.exe -m pytest tests/test_live_multimodal.py -m live -q -s
```
"""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any, ClassVar

import pytest
from langchain_openai import ChatOpenAI

from liorium.agent import (
    AgentSpec,
    Limits,
    LioriumAgent,
    MediaOptions,
    ModalityOptions,
    RealmSpec,
)
from liorium.core_tool_realm import CoreToolRealm
from live_support import live_config

pytestmark = pytest.mark.live

GLM_MODALITIES = (
    "text",
    "image/jpeg",
    "image/png",
    "video/mp4",
    "video/x-matroska",
    "video/quicktime",
)


class CapturingChatOpenAI(ChatOpenAI):
    """记录每次发往 provider 的请求 payload（含转换后的媒体块）。"""

    captured: ClassVar[list[dict[str, Any]]] = []

    def _get_request_payload(self, input_, *, stop=None, **kwargs):  # type: ignore[no-untyped-def]
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        type(self).captured.append(payload)
        return payload


def _capturing_factory():
    cfg = live_config()
    if not cfg["key"]:
        pytest.skip("缺少 OPENCODE_GO_KEY，跳过真模型用例")
    session_id = os.environ.get("OPENCODE_GO_SESSION") or uuid.uuid4().hex
    CapturingChatOpenAI.captured.clear()
    if os.environ.get("OPENCODE_GO_BASE_URL"):
        cfg["base_url"] = os.environ["OPENCODE_GO_BASE_URL"]

    def factory(label: str) -> ChatOpenAI:
        model_name = cfg["model"]
        if label and "::" in label:
            model_name = label.split("::", 1)[1]
        return CapturingChatOpenAI(
            model=model_name,
            base_url=cfg["base_url"],
            api_key=cfg["key"],
            temperature=0.2,
            timeout=120,
            max_retries=1,
            default_headers={"x-opencode-session": session_id},
        )

    return factory


def _spec(
    workspace: Path,
    model_label: str,
    *,
    media: MediaOptions | None = None,
) -> AgentSpec:
    return AgentSpec(
        id="live-multimodal",
        inbox_dir=workspace,
        model=model_label,
        realms=(RealmSpec(id="core"),),
        limits=Limits(context_window=200_000, max_turns=10),
        media=media if media is not None else MediaOptions(),
        workspace_root=workspace,
    )


def _model_label() -> str:
    return f"opencode-go::{live_config()['model']}"


async def _make_agent(
    workspace: Path,
    *,
    media: MediaOptions | None = None,
    modalities: tuple[str, ...] = GLM_MODALITIES,
) -> LioriumAgent:
    agent = LioriumAgent(
        spec=_spec(workspace, _model_label(), media=media),
        model_factory=_capturing_factory(),
        realm_factories={"core": CoreToolRealm},
        model_input_modalities=modalities,
        api_format="openai_chat",
        tool_names=("read", "execute"),
    )
    await agent.start()
    return agent


def _all_captured_blocks() -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for payload in CapturingChatOpenAI.captured:
        for message in payload.get("messages") or ():
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if isinstance(content, list):
                blocks.extend(block for block in content if isinstance(block, dict))
    return blocks


def _delta_text(events: list[Any]) -> str:
    return "".join(
        str(event.get("content") or "") for event in events if event.type == "delta"
    )


def _tool_outputs(events: list[Any], name: str) -> list[str]:
    return [
        str(event.get("output") or "")
        for event in events
        if event.type == "tool_result" and event.get("tool_name") == name
    ]


def _make_image(path: Path) -> None:
    from PIL import Image

    Image.new("RGB", (64, 64), (220, 20, 20)).save(path, format="PNG")


def _make_video(path: Path) -> bool:
    if shutil.which("ffmpeg") is None:
        return False
    result = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=160x120:d=1",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-r",
            "10",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0 and path.is_file() and path.stat().st_size > 0


def _wav_bytes() -> bytes:
    # 最小可识别的 WAV 头（read / mm_bridge 只校验 RIFF/WAVE 签名，不解码）
    return b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32


@pytest.mark.asyncio
async def test_live_read_image_reaches_model_as_image_block(agent_workspace: Path) -> None:
    from liorium_testkit import collect_turn

    image_path = agent_workspace / "shot.png"
    _make_image(image_path)
    agent = await _make_agent(agent_workspace)
    try:
        events = await collect_turn(
            agent,
            f"请调用 read 工具读取 {image_path.name}，然后用中文告诉我这张图片的主要颜色。",
            timeout=180.0,
        )
        outputs = _tool_outputs(events, "read")
        assert outputs and "image_refs" in outputs[0]
        assert "file://" in outputs[0]
        blocks = _all_captured_blocks()
        image_blocks = [
            block
            for block in blocks
            if block.get("type") == "image_url"
            and str(block.get("image_url", {}).get("url", "")).startswith("data:image/png;base64,")
        ]
        assert image_blocks, f"模型未收到 image_url 块: {_delta_text(events)[:300]}"
        text = _delta_text(events).lower()
        assert ("红" in text or "red" in text), text[:300]
    finally:
        await agent.close()


@pytest.mark.asyncio
async def test_live_read_video_reaches_model_as_video_url(agent_workspace: Path) -> None:
    from liorium_testkit import collect_turn

    clip = agent_workspace / "clip.mp4"
    if not _make_video(clip):
        pytest.skip("缺少 ffmpeg，跳过视频 live 用例")
    agent = await _make_agent(agent_workspace)
    try:
        events = await collect_turn(
            agent,
            f"请调用 read 工具读取 {clip.name}，然后用中文告诉我这段视频的主要颜色。",
            timeout=180.0,
        )
        outputs = _tool_outputs(events, "read")
        assert outputs and "video_refs" in outputs[0]
        blocks = _all_captured_blocks()
        video_blocks = [
            block
            for block in blocks
            if block.get("type") == "video_url"
            and str(block.get("video_url", {}).get("url", "")).startswith("data:video/mp4;base64,")
        ]
        assert video_blocks, f"模型未收到 video_url 块: {_delta_text(events)[:300]}"
        text = _delta_text(events).lower()
        assert ("红" in text or "red" in text), text[:300]
    finally:
        await agent.close()


@pytest.mark.asyncio
async def test_live_execute_put_file_video_reaches_model(agent_workspace: Path) -> None:
    from liorium_testkit import collect_turn

    clip = agent_workspace / "clip.mp4"
    if not _make_video(clip):
        pytest.skip("缺少 ffmpeg，跳过视频 live 用例")
    agent = await _make_agent(agent_workspace)
    try:
        code = f"await toolMMOutput.putFile({str(clip)!r}, mime='video/mp4')"
        events = await collect_turn(
            agent,
            "请调用 execute 工具，参数 language='python'，执行下面这段代码（不要修改）：\n"
            f"{code}\n"
            "然后告诉我收到的视频主要是什么颜色。",
            timeout=180.0,
        )
        outputs = _tool_outputs(events, "execute")
        assert outputs and "video_refs" in outputs[0], outputs[:2]
        blocks = _all_captured_blocks()
        assert any(
            block.get("type") == "video_url"
            and str(block.get("video_url", {}).get("url", "")).startswith("data:video/mp4;base64,")
            for block in blocks
        ), f"execute 视频未送达模型: {_delta_text(events)[:300]}"
        text = _delta_text(events).lower()
        assert ("红" in text or "red" in text), text[:300]
    finally:
        await agent.close()


@pytest.mark.asyncio
async def test_live_audio_is_explicitly_degraded_on_glm(agent_workspace: Path) -> None:
    from liorium_testkit import collect_turn

    voice = agent_workspace / "voice.wav"
    voice.write_bytes(_wav_bytes())
    agent = await _make_agent(agent_workspace)
    try:
        events = await collect_turn(
            agent,
            f"请调用 read 工具读取 {voice.name}。如果音频无法输入，请原样复述你收到的提示文字。",
            timeout=180.0,
        )
        outputs = _tool_outputs(events, "read")
        assert outputs and "audio_refs" in outputs[0]
        blocks = _all_captured_blocks()
        assert not [
            block
            for block in blocks
            if block.get("type") in {"audio", "input_audio"}
            or (block.get("type") == "file" and str(block.get("mime_type", "")).startswith("audio/"))
        ]
        assert any(
            block.get("type") == "text"
            and "当前模型不支持原生音频" in str(block.get("text", ""))
            for block in blocks
        )
        assert events[-1].type == "done"
    finally:
        await agent.close()


@pytest.mark.asyncio
async def test_live_video_disabled_degrades_to_text(agent_workspace: Path) -> None:
    from liorium_testkit import collect_turn

    clip = agent_workspace / "clip.mp4"
    if not _make_video(clip):
        pytest.skip("缺少 ffmpeg，跳过视频 live 用例")
    media = MediaOptions(video=ModalityOptions(enabled=False))
    agent = await _make_agent(agent_workspace, media=media)
    try:
        events = await collect_turn(
            agent,
            f"请调用 read 工具读取 {clip.name}。如果视频无法输入，请原样复述你收到的提示文字。",
            timeout=180.0,
        )
        outputs = _tool_outputs(events, "read")
        assert outputs and "video_refs" in outputs[0]
        blocks = _all_captured_blocks()
        assert not [block for block in blocks if block.get("type") == "video_url"]
        assert any(
            block.get("type") == "text"
            and "视频输入已在配置中关闭" in str(block.get("text", ""))
            for block in blocks
        )
        assert events[-1].type == "done"
    finally:
        await agent.close()
