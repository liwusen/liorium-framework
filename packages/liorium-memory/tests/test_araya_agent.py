"""Araya 的 LioriumAgent 封装、Artifact 工具与多模态记忆读取。"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from liorium.agent.runtime.output_store import OutputStore
from liorium_testkit import ScriptedChatModel

from araya_helpers import (
    start_araya_realm,
    stop_araya_realm,
    wait_for_predicate,
    wait_for_realm_idle,
)
from liorium.memory.araya import (
    ArayaTimeoutError,
    ArayaToolContext,
    ArayaToolRealm,
    build_araya_tools,
    run_araya_agent,
)

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGA"
    "hKmMIQAAAABJRU5ErkJggg=="
)


def _tool_call(name: str, args: dict[str, Any], call_id: str = "c1") -> dict[str, Any]:
    return {"name": name, "args": dict(args), "id": call_id, "type": "tool_call"}


async def _call(tools: dict[str, Any], name: str, args: dict[str, Any]) -> dict[str, Any]:
    raw = await tools[name].ainvoke(args)
    return json.loads(raw)


def _tool_map(tool_ctx: ArayaToolContext) -> dict[str, Any]:
    return {str(tool.name): tool for tool in build_araya_tools(tool_ctx)}


async def test_artifact_tool_reads_shared_store_ranges_and_errors(tmp_path: Path) -> None:
    store = OutputStore()
    shared = store.put(
        "\n".join(f"line {i}" for i in range(1, 11)),
        tool_name="custom",
    )
    media = store.put_multimodal(
        {
            "kind": "multimodal_tool_result",
            "text": "图片说明",
            "images": [{"data": TINY_PNG, "mime": "image/png"}],
        },
        tool_name="read",
    )
    realm, ctx, mem_store = await start_araya_realm(tmp_path, artifacts=store)
    try:
        tool_ctx = ArayaToolContext(
            realm=realm,
            run_id="20261216_140000",
            window_start=0.0,
            scan_ts=1.0,
            artifacts=store,
        )
        tools = _tool_map(tool_ctx)
        assert "artifact" in tools
        assert "artifact" not in {str(t.name) for t in realm.tools()}

        first = await _call(
            tools,
            "artifact",
            {"artifact_id": shared, "begin_line": 2, "end_line": 4},
        )
        assert first["status"] == "ok"
        assert first["text"] == "line 2\nline 3\nline 4"
        assert first["total_lines"] == 10
        assert (first["begin_line"], first["end_line"]) == (2, 4)
        assert first["truncated"] is False

        for ref in (f"artifact://{shared}", f"artifacts://{shared}"):
            result = await _call(
                tools, "artifact", {"artifact_id": ref, "begin_line": 2, "end_line": 4}
            )
            assert result["text"] == first["text"]

        neg = await _call(
            tools, "artifact", {"artifact_id": shared, "begin_line": -3, "end_line": -1}
        )
        assert neg["text"] == "line 8\nline 9\nline 10"
        swapped = await _call(
            tools, "artifact", {"artifact_id": shared, "begin_line": 4, "end_line": 2}
        )
        assert swapped["text"] == "line 2\nline 3\nline 4"
        clamped = await _call(
            tools, "artifact", {"artifact_id": shared, "begin_line": 0, "end_line": 999}
        )
        assert clamped["text"].startswith("line 1\nline 2")
        assert clamped["text"].endswith("line 10")

        for bad in (
            {"artifact_id": "", "begin_line": 1, "end_line": 1},
            {"artifact_id": "missing_9", "begin_line": 1, "end_line": 1},
            {"artifact_id": shared, "begin_line": "2", "end_line": 4},
            {"artifact_id": shared, "begin_line": True, "end_line": 4},
            {"artifact_id": "memory://foo", "begin_line": 1, "end_line": 1},
        ):
            error = await _call(tools, "artifact", bad)
            assert error["status"] == "error"
            assert error["error"]

        media_result = await _call(
            tools,
            "artifact",
            {"artifact_id": media, "begin_line": 1, "end_line": 1},
        )
        assert media_result["status"] == "ok"
        assert media_result["content_type"] == "multimodal"
        assert media_result["media_count"] == 1
        assert media_result["media"][0]["kind"] == "image"
        assert media_result["media"][0]["mime"] == "image/png"
        assert media_result["text"] == "图片说明"
        rendered = json.dumps(media_result, ensure_ascii=False)
        assert "base64" not in rendered
        assert "data:image" not in rendered
    finally:
        await stop_araya_realm(realm, ctx, mem_store)


async def test_run_araya_agent_uses_shared_artifacts_and_mounts(tmp_path: Path) -> None:
    store = OutputStore()
    kept_id = store.put("保留内容", tool_name="seed")
    chat = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    _tool_call("araya_read_file", {"path": "/long.md"}, "call-long")
                ],
            ),
            "阅读完成",
        ]
    )
    realm, ctx, mem_store = await start_araya_realm(
        tmp_path, chat_model=chat, artifacts=store
    )
    try:
        long_text = "\n".join(f"第 {i} 行" for i in range(1, 41))
        mem_store.write("/long.md", long_text)
        tool_ctx = ArayaToolContext(
            realm=realm,
            run_id="20261216_140001",
            window_start=0.0,
            scan_ts=1.0,
        )

        mounts = ArayaToolRealm(tool_ctx).mounts()
        assert "/memories" in mounts
        assert mounts["/memories"].readonly is True
        assert mounts["/memories"].vfs is realm.mounts()["/memories"].vfs

        final = await run_araya_agent(
            ctx,
            tool_ctx,
            instruction="读取 /long.md",
            max_steps=4,
            timeout=5.0,
        )
        assert final == "阅读完成"
        assert tool_ctx.artifacts is store
        assert store.get(kept_id) is not None
        assert any(
            item is not None and item.tool_name == "araya_read_file"
            for item in (store.get(artifact_id) for artifact_id in store.list_ids())
        )
        tool_messages = [
            message
            for message in chat.calls[1]
            if isinstance(message, ToolMessage)
        ]
        assert tool_messages and "第 1 行" in str(tool_messages[-1].content)
        assert len(chat.calls) == 2
    finally:
        await stop_araya_realm(realm, ctx, mem_store)


async def test_run_araya_agent_fallback_artifact_store_is_usable(tmp_path: Path) -> None:
    chat = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    _tool_call("araya_read_file", {"path": "/long.md"}, "call-long")
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    _tool_call(
                        "artifact",
                        {
                            "artifact_id": "araya_read_f_1",
                            "begin_line": 1,
                            "end_line": 1,
                        },
                        "call-artifact",
                    )
                ],
            ),
            "完成",
        ]
    )
    realm, ctx, mem_store = await start_araya_realm(tmp_path, chat_model=chat)
    try:
        mem_store.write(
            "/long.md",
            "\n".join(f"第 {i} 行" for i in range(1, 41)),
        )
        tool_ctx = ArayaToolContext(
            realm=realm,
            run_id="20261216_140004",
            window_start=0.0,
            scan_ts=1.0,
        )
        assert ctx.artifacts is None
        final = await run_araya_agent(
            ctx, tool_ctx, instruction="读取 artifact", max_steps=4, timeout=5.0
        )
        assert final == "完成"
        assert tool_ctx.artifacts is not None
        assert len(chat.calls) == 3
        tool_messages = [
            message for message in chat.calls[2] if isinstance(message, ToolMessage)
        ]
        artifact_payload = json.loads(str(tool_messages[-1].content))
        assert artifact_payload["status"] == "ok"
        assert artifact_payload["artifact_id"] == "araya_read_f_1"
        assert "第 2 行" in artifact_payload["text"]
    finally:
        await stop_araya_realm(realm, ctx, mem_store)


async def test_araya_multimodal_read_bridges_image_without_inline_bytes(
    tmp_path: Path,
) -> None:
    store = OutputStore()
    chat = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    _tool_call(
                        "araya_read_file",
                        {"path": "/images/cat.png"},
                        "call-image",
                    )
                ],
            ),
            "看到图片了",
        ]
    )
    realm, ctx, mem_store = await start_araya_realm(
        tmp_path, chat_model=chat, artifacts=store
    )
    try:
        realm.write_attachment(
            "/images/cat.png",
            TINY_PNG,
            content_type="image/png",
            description="一只猫",
        )
        assert await realm._maintainer.trigger("manual") == {"status": "scheduled"}  # noqa: SLF001
        done = await wait_for_realm_idle(realm)
        assert done["last_run_status"] == "done"
        assert len(chat.calls) == 2

        tool_messages = [
            message
            for message in chat.calls[1]
            if isinstance(message, ToolMessage)
        ]
        assert len(tool_messages) == 1
        payload = json.loads(str(tool_messages[0].content))
        assert payload["kind"] == "multimodal_tool_result"
        assert payload["image_refs"] == ["memories://images/cat.png"]
        assert payload["path"] == "/images/cat.png"
        assert payload["content_type"] == "image/png"
        assert payload["description"] == "一只猫"
        rendered_tool = json.dumps(payload, ensure_ascii=False)
        assert "base64" not in rendered_tool
        assert "data:image" not in rendered_tool
        # 工具结果只是引用：共享 OutputStore 不保存任何图片 artifact。
        assert len(store) == 0

        # mm_bridge 只在模型请求期解析 memories://，临时注入图片块。
        image_urls = [
            block["image_url"]["url"]
            for message in chat.calls[1]
            if isinstance(message, HumanMessage)
            and isinstance(message.content, list)
            for block in message.content
            if isinstance(block, dict) and block.get("type") == "image_url"
        ]
        assert image_urls, "mm_bridge 应解析 memories:// 图片引用"
        assert image_urls[0].startswith("data:image/png;base64,")
        assert "data:image" not in rendered_tool

        run_id = done["last_run"]["run_id"]
        log = mem_store.read(f"/araya/log/{run_id}.md")
        assert log.text is not None
        assert "base64" not in log.text
        assert "data:image" not in log.text
    finally:
        await stop_araya_realm(realm, ctx, mem_store)


async def test_araya_read_file_audio_video_binary_and_text_contracts(
    tmp_path: Path,
) -> None:
    store = OutputStore()
    realm, ctx, mem_store = await start_araya_realm(tmp_path, artifacts=store)
    try:
        realm.write_attachment(
            "/media/voice.wav",
            b"RIFF-audio",
            content_type="audio/wav",
            description="语音",
        )
        realm.write_attachment(
            "/media/clip.mp4",
            b"video-bytes",
            content_type="video/mp4",
            description="视频",
        )
        realm.write_attachment(
            "/media/blob.bin",
            b"\x00\x01\x02",
            content_type="application/octet-stream",
            description="二进制",
        )
        realm.write_attachment(
            "/images/cat.png",
            TINY_PNG,
            content_type="image/png",
            description="猫",
        )
        mem_store.write("/notes/a.md", "第一行\n第二行")
        tools = _tool_map(
            ArayaToolContext(
                realm=realm,
                run_id="20261216_140002",
                window_start=0.0,
                scan_ts=1.0,
                artifacts=store,
            )
        )

        text = await _call(tools, "araya_read_file", {"path": "/notes/a.md"})
        assert text["status"] == "ok"
        assert text["text"] == "第一行\n第二行"

        image = await _call(tools, "araya_read_file", {"path": "/images/cat.png"})
        assert image["kind"] == "multimodal_tool_result"
        assert image["image_refs"] == ["memories://images/cat.png"]

        audio = await _call(tools, "araya_read_file", {"path": "/media/voice.wav"})
        assert audio["kind"] == "multimodal_tool_result"
        assert audio["audio_refs"] == ["memories://media/voice.wav"]
        assert "base64" not in json.dumps(audio)
        video = await _call(tools, "araya_read_file", {"path": "/media/clip.mp4"})
        assert video["kind"] == "multimodal_tool_result"
        assert video["video_refs"] == ["memories://media/clip.mp4"]
        assert "base64" not in json.dumps(video)

        binary = await _call(tools, "araya_read_file", {"path": "/media/blob.bin"})
        assert binary["status"] == "ok"
        assert binary["text"] is None
        assert binary["bytes"] == 3
        assert "kind" not in binary
        assert "base64" not in json.dumps(binary)

        listing = await _call(tools, "araya_list_tree", {"path": "/images"})
        assert listing["items"][0]["content_type"] == "image/png"
    finally:
        await stop_araya_realm(realm, ctx, mem_store)


async def test_run_araya_agent_timeout_maps_to_araya_timeout(tmp_path: Path) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    class HangingModel(ScriptedChatModel):
        async def _astream(
            self,
            messages: Any,
            stop: Any = None,
            run_manager: Any = None,
            **kwargs: Any,
        ) -> Any:
            entered.set()
            await release.wait()
            if False:  # pragma: no cover - 保持 async generator 形态
                yield messages

    store = OutputStore()
    realm, ctx, mem_store = await start_araya_realm(
        tmp_path, chat_model=HangingModel(responses=["never"]), artifacts=store
    )
    try:
        tool_ctx = ArayaToolContext(
            realm=realm,
            run_id="20261216_140005",
            window_start=0.0,
            scan_ts=1.0,
        )
        task = asyncio.create_task(
            run_araya_agent(ctx, tool_ctx, instruction="超时测试", timeout=0.5)
        )
        await wait_for_predicate(entered.is_set)
        with pytest.raises(ArayaTimeoutError, match="维护循环超时"):
            await task
        assert len(store) == 0
    finally:
        release.set()
        await stop_araya_realm(realm, ctx, mem_store)


async def test_cancel_cleans_temporary_agent_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import liorium.memory.araya.agent as araya_agent

    created: list[Path] = []
    original_mkdtemp = araya_agent.tempfile.mkdtemp

    def _record_mkdtemp(*args: Any, **kwargs: Any) -> str:
        path = original_mkdtemp(*args, **kwargs)
        created.append(Path(path))
        return path

    monkeypatch.setattr(araya_agent.tempfile, "mkdtemp", _record_mkdtemp)

    entered = asyncio.Event()
    release = asyncio.Event()

    class BlockingModel(ScriptedChatModel):
        async def _astream(
            self,
            messages: Any,
            stop: Any = None,
            run_manager: Any = None,
            **kwargs: Any,
        ) -> Any:
            entered.set()
            await release.wait()
            async for chunk in super()._astream(
                messages, stop=stop, run_manager=run_manager, **kwargs
            ):
                yield chunk

    store = OutputStore()
    realm, ctx, mem_store = await start_araya_realm(
        tmp_path, chat_model=BlockingModel(responses=["never"]), artifacts=store
    )
    try:
        tool_ctx = ArayaToolContext(
            realm=realm,
            run_id="20261216_140003",
            window_start=0.0,
            scan_ts=1.0,
        )
        task = asyncio.create_task(
            run_araya_agent(ctx, tool_ctx, instruction="取消测试", timeout=30.0)
        )
        await wait_for_predicate(entered.is_set)
        assert created
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert all(not path.exists() for path in created)
        assert len(store) == 0
    finally:
        release.set()
        await stop_araya_realm(realm, ctx, mem_store)


def test_araya_prompt_mentions_artifact_and_multimodal_rules() -> None:
    from liorium.memory.araya import MAINTENANCE_SYSTEM_PROMPT

    assert "artifact(artifact_id, begin_line, end_line)" in MAINTENANCE_SYSTEM_PROMPT
    assert "memories://" in MAINTENANCE_SYSTEM_PROMPT
    assert "base64" in MAINTENANCE_SYSTEM_PROMPT
