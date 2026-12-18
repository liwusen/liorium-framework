"""MultimodalBridgeMiddleware：`vfs-output-mw.md` §9.1 的 8 条断言 + 多图/块形状。

桥接只做三件事：从 ``ToolMessage`` 里认出 artifact 引用、从 ``OutputStore``
取回图片、追加一条带 ``image_url`` 块的 ``HumanMessage``。它**永不删除消息**，
且注入幂等（``_mm_bridge_source``）。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import sys

import pytest
from langchain_core.messages import HumanMessage, RemoveMessage, ToolMessage
from liorium.agent.runtime.middleware.mm_bridge import (
    GENERATED_FIELD,
    IMAGE_UNAVAILABLE_TEXT,
    SOURCE_KEY_FIELD,
    MultimodalBridgeMiddleware,
)
from liorium.agent.runtime.output_store import OutputStore
from liorium.agent.spec import ImageModalityOptions, MediaOptions, ModalityOptions

# 1×1 PNG（无需 Pillow 即可构造合法图片字节）
TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGA"
    "hKmMIQAAAABJRU5ErkJggg=="
)
TINY_PNG = base64.b64decode(TINY_PNG_B64)


def _ref_message(
    artifact_id: str, *, tool_call_id: str = "c1", message_id: str = "t1"
) -> ToolMessage:
    ref = json.dumps(
        {
            "kind": "multimodal_tool_result",
            "text": f"截图\n[图片: artifact://{artifact_id}]",
            "artifact": artifact_id,
        },
        ensure_ascii=False,
    )
    return ToolMessage(content=ref, tool_call_id=tool_call_id, id=message_id)


def _state(artifact_id: str) -> dict:
    return {"messages": [HumanMessage(content="看图", id="u1"), _ref_message(artifact_id)]}


def _image_urls(messages: list) -> list[str]:
    urls: list[str] = []
    for message in messages:
        if not isinstance(message, HumanMessage):
            continue
        if not (message.additional_kwargs or {}).get(GENERATED_FIELD):
            continue
        content = message.content
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "image_url":
                urls.append(str(block["image_url"]["url"]))
    return urls


def _put_image(store: OutputStore, *, text: str = "截图", data: bytes = TINY_PNG) -> str:
    return store.put_multimodal(
        {
            "kind": "multimodal_tool_result",
            "text": text,
            "images": [{"data": data, "mime": "image/png"}],
        },
        tool_name="read",
    )


def _png_bytes(width: int, height: int) -> bytes:
    image_module = pytest.importorskip("PIL.Image")
    image = image_module.new("RGB", (width, height), (200, 30, 30))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


# ── §9.1：从 artifact 引用还原 ───────────────────────────────────────────


def test_bridge_rehydrates_image_from_artifact_ref():
    """只有引用时，桥接从 OutputStore 取回图片，并按 max_pixels 缩放。"""
    image_module = pytest.importorskip("PIL.Image")
    store = OutputStore()
    artifact_id = _put_image(store, data=_png_bytes(1200, 1200))

    out = MultimodalBridgeMiddleware(store, max_pixels=640000).before_model(
        _state(artifact_id), None
    )
    urls = _image_urls(out["messages"])

    assert len(urls) == 1
    assert urls[0].startswith("data:image/png;base64,")
    with image_module.open(io.BytesIO(base64.b64decode(urls[0].split(",", 1)[1]))) as sent:
        assert sent.width * sent.height <= 640000
        assert sent.width < 1200


def test_bridge_skips_ref_without_artifact():
    """artifact 已被清理（新对话/重启）时不注入任何消息，上下文保持干净。"""
    store = OutputStore()

    assert MultimodalBridgeMiddleware(store).before_model(_state("gone_1"), None) is None


def test_bridge_never_removes_messages():
    """回归：桥接只新增消息，绝不删除源 ToolMessage（否则 tool_calls 悬空）。"""
    store = OutputStore()
    artifact_id = _put_image(store)
    out = MultimodalBridgeMiddleware(store).before_model(_state(artifact_id), None)

    assert out is not None
    assert not any(isinstance(message, RemoveMessage) for message in out["messages"])
    assert all(isinstance(message, HumanMessage) for message in out["messages"])


def test_bridge_is_idempotent_across_restart():
    """进程重启（内存状态丢失）后不得重复注入同一张图。"""
    store = OutputStore()
    artifact_id = _put_image(store)
    state = _state(artifact_id)

    first = MultimodalBridgeMiddleware(store).before_model(state, None)
    assert first is not None and len(first["messages"]) == 1

    merged = {**state, "messages": [*state["messages"], *first["messages"]]}
    assert MultimodalBridgeMiddleware(store).before_model(merged, None) is None


def test_bridge_injects_only_unbridged_sources():
    """已有桥接消息的源跳过，只注入缺失的那一条。"""
    store = OutputStore()
    first_id = _put_image(store, text="第一张")
    second_id = _put_image(store, text="第二张")

    state = _state(first_id)
    first = MultimodalBridgeMiddleware(store).before_model(state, None)
    assert first is not None

    state_with_second = {
        "messages": [
            *state["messages"],
            *first["messages"],
            _ref_message(second_id, tool_call_id="c2", message_id="t2"),
        ]
    }
    out = MultimodalBridgeMiddleware(store).before_model(state_with_second, None)

    assert out is not None
    assert len(out["messages"]) == 1
    assert _image_urls(out["messages"])


def test_bridge_scans_all_messages_without_scan_limit():
    """回归：早期图片（超出旧 MAX_SCAN 窗口）也必须被桥接。"""
    store = OutputStore()
    artifact_id = _put_image(store)
    messages: list = [
        HumanMessage(content="看图", id="u1"),
        _ref_message(artifact_id, tool_call_id="c0", message_id="t0"),
    ]
    for index in range(1, 7):
        messages.append(
            ToolMessage(content="普通工具结果", tool_call_id=f"c{index}", id=f"t{index}")
        )

    out = MultimodalBridgeMiddleware(store).before_model({"messages": messages}, None)

    assert out is not None
    assert len(out["messages"]) == 1
    assert _image_urls(out["messages"])


# ── 多图 / 块形状 ────────────────────────────────────────────────────────


def test_bridge_injects_all_images_of_one_artifact():
    store = OutputStore()
    artifact_id = store.put_multimodal(
        {
            "kind": "multimodal_tool_result",
            "text": "两张图",
            "images": [
                {"data": TINY_PNG, "mime": "image/png"},
                {"data": TINY_PNG, "mime": "image/jpeg"},
            ],
        },
        tool_name="read",
    )

    out = MultimodalBridgeMiddleware(store).before_model(_state(artifact_id), None)
    urls = _image_urls(out["messages"])

    assert len(urls) == 2
    assert urls[0].startswith("data:image/png;base64,")
    assert urls[1].startswith("data:image/jpeg;base64,")


def test_bridge_block_shape_matches_spec():
    """逐字形状：text 块在前、``image_url`` 块在后、两个标记齐全。"""
    store = OutputStore()
    artifact_id = _put_image(store)
    out = MultimodalBridgeMiddleware(store).before_model(_state(artifact_id), None)

    message = out["messages"][0]
    assert isinstance(message, HumanMessage)
    assert message.content[0] == {
        "type": "text",
        "text": "截图\n[图片: artifact://read_1]",
    }
    assert message.content[1]["type"] == "image_url"
    assert list(message.content[1]["image_url"]) == ["url"]
    assert message.additional_kwargs[GENERATED_FIELD] is True
    assert message.additional_kwargs[SOURCE_KEY_FIELD] == "t1"


def test_bridge_accepts_both_artifact_reference_spellings():
    """``artifact://<id>``（冻结文本）与 ``artifacts://<id>``（挂载点）等价。"""
    store = OutputStore()
    artifact_id = _put_image(store)
    for spelling in (f"artifact://{artifact_id}", f"artifacts://{artifact_id}", artifact_id):
        message = ToolMessage(
            content=json.dumps(
                {
                    "kind": "multimodal_tool_result",
                    "text": "截图",
                    "artifact": spelling,
                },
                ensure_ascii=False,
            ),
            tool_call_id=f"c-{spelling}",
            id=f"t-{spelling}",
        )

        out = MultimodalBridgeMiddleware(store).before_model({"messages": [message]}, None)

        assert out is not None, spelling
        assert len(_image_urls(out["messages"])) == 1, spelling


def test_bridge_without_pillow_passes_url_through(monkeypatch):
    """Pillow 不可用时不得报错：超过阈值的图片原样透传。"""
    monkeypatch.setitem(sys.modules, "PIL", None)
    store = OutputStore()
    artifact_id = _put_image(store)

    out = MultimodalBridgeMiddleware(store, max_pixels=1).before_model(
        _state(artifact_id), None
    )

    assert _image_urls(out["messages"]) == [f"data:image/png;base64,{TINY_PNG_B64}"]


def test_bridge_passes_through_http_urls_without_resizing():
    store = OutputStore()

    tool_message = ToolMessage(
        content=json.dumps(
            {
                "kind": "multimodal_tool_result",
                "text": "远程图",
                "images": [{"url": "https://example.com/a.png"}],
            }
        ),
        tool_call_id="c1",
        id="t1",
    )
    out = MultimodalBridgeMiddleware(store, max_pixels=1000).before_model(
        {"messages": [tool_message]}, None
    )

    assert _image_urls(out["messages"]) == ["https://example.com/a.png"]


def test_bridge_ignores_non_tool_messages():
    """其余类型即使内容像 payload 也不碰（只处理 ToolMessage）。"""
    store = OutputStore()
    artifact_id = _put_image(store)
    payload = json.dumps(
        {
            "kind": "multimodal_tool_result",
            "text": "伪装成工具结果",
            "artifact": artifact_id,
        }
    )
    state = {"messages": [HumanMessage(content=payload, id="u1")]}

    assert MultimodalBridgeMiddleware(store).before_model(state, None) is None


def test_bridge_handles_empty_state():
    store = OutputStore()

    assert MultimodalBridgeMiddleware(store).before_model({"messages": []}, None) is None
    assert MultimodalBridgeMiddleware(store).before_model({}, None) is None


def test_bridge_async_entry_delegates():
    store = OutputStore()
    artifact_id = _put_image(store)

    out = asyncio.run(
        MultimodalBridgeMiddleware(store).abefore_model(_state(artifact_id), None)
    )

    assert out is not None
    assert _image_urls(out["messages"])


# ── 跨格式兼容：image_url 块必须能被 Anthropic / Gemini 接受 ──────────────


def test_bridge_message_converts_to_anthropic_image_block():
    pytest.importorskip("langchain_anthropic")
    from langchain_anthropic import ChatAnthropic

    store = OutputStore()
    artifact_id = _put_image(store)
    messages = MultimodalBridgeMiddleware(store).before_model(_state(artifact_id), None)[
        "messages"
    ]

    model = ChatAnthropic(model="claude-x", api_key="k", max_tokens=64)
    payload = model._get_request_payload(messages)

    content = payload["messages"][0]["content"]
    image_blocks = [block for block in content if block.get("type") == "image"]
    assert image_blocks, content
    assert image_blocks[0]["source"]["type"] == "base64"
    assert image_blocks[0]["source"]["media_type"] == "image/png"


def test_bridge_message_converts_to_gemini_inline_data():
    pytest.importorskip("langchain_google_genai")
    import langchain_google_genai.chat_models as google_chat_models

    store = OutputStore()
    artifact_id = _put_image(store)
    messages = MultimodalBridgeMiddleware(store).before_model(_state(artifact_id), None)[
        "messages"
    ]

    _system, history = google_chat_models._parse_chat_history(messages, model="gemini-2.5-pro")
    parts = [
        part
        for content in history
        if content is not None
        for part in (content.parts or [])
    ]
    assert any(getattr(part, "inline_data", None) for part in parts), parts


# ── image_ref / image_refs：请求期解析（P2 §8.2）───────────────────────────


def _image_vfs(path: str = "/stream/frame.png", *, data: bytes = TINY_PNG):
    """一个挂载了 ``<scheme>`` 图片节点的 VFS（模拟 stream:// 投影）。"""
    from liorium.core.types import Image as VfsImage
    from liorium.vfs.fs import VirtualFileSystem
    from liorium.vfs.node import VfsNode

    vfs = VirtualFileSystem(owner_id="bridge-test")
    parts = [part for part in path.strip("/").split("/") if part]
    root = VfsNode(name=parts[0], is_directory=True)
    cursor = root
    for name in parts[1:-1]:
        child = VfsNode(name=name, is_directory=True)
        cursor.add_child(child)
        cursor = child
    cursor.add_child(
        VfsNode(name=parts[-1], content=VfsImage(data=data, mime="image/png"))
    )
    vfs.mount_node(f"/{parts[0]}", root)
    return vfs


def _request(messages: list) -> object:
    from langchain.agents.middleware import ModelRequest

    return ModelRequest(model=object(), messages=list(messages))


def _image_url_blocks(message: HumanMessage) -> list[dict]:
    content = message.content
    if not isinstance(content, list):
        return []
    return [
        block
        for block in content
        if isinstance(block, dict) and block.get("type") == "image_url"
    ]


def test_wrap_resolves_human_image_ref_only_for_the_request():
    """image_ref 块在请求内变成 image_url；源消息（历史）一点没改。"""
    store = OutputStore()
    vfs = _image_vfs("/stream/watches/w1/frame.png")
    uri = "stream://watches/w1/frame.png"
    source = HumanMessage(
        content=[
            {"type": "text", "text": "这是新的一帧"},
            {"type": "image_ref", "uri": uri},
        ],
        id="u-ref",
    )

    seen: list[list] = []

    def handler(request):
        seen.append(list(request.messages))
        return "response"

    middleware = MultimodalBridgeMiddleware(store, vfs=vfs)
    assert middleware.wrap_model_call(_request([source]), handler) == "response"

    assert source.content[1] == {"type": "image_ref", "uri": uri}
    assert source.content[1] != seen[0][0].content[1]
    blocks = seen[0][0].content
    assert blocks[0] == {"type": "text", "text": "这是新的一帧"}
    assert blocks[1]["type"] == "image_url"
    assert blocks[1]["image_url"]["url"] == f"data:image/png;base64,{TINY_PNG_B64}"
    # 请求内的解析不落 OutputStore
    assert store.list_ids() == []


def test_wrap_missing_ref_becomes_text_and_keeps_segment_text():
    """文件过期 / 删除 ⇒ 文本替代，原 segment 文本保留，回合不中断。"""
    store = OutputStore()
    source = HumanMessage(
        content=[
            {"type": "text", "text": "00:01-00:03 有人在挥手"},
            {"type": "image_ref", "uri": "stream://gone/frame.png"},
        ],
        id="u-ref",
    )
    seen: list[list] = []

    def handler(request):
        seen.append(list(request.messages))
        return "response"

    middleware = MultimodalBridgeMiddleware(store, vfs=_image_vfs())
    middleware.wrap_model_call(_request([source]), handler)

    blocks = seen[0][0].content
    assert blocks[0] == {"type": "text", "text": "00:01-00:03 有人在挥手"}
    assert blocks[1]["type"] == "text"
    assert IMAGE_UNAVAILABLE_TEXT in blocks[1]["text"]
    assert not _image_url_blocks(seen[0][0])


def test_wrap_resolves_tool_image_refs_into_request_only_message():
    """``read`` 的 image_refs → 本次请求补一条 user 消息；graph state 只留引用。"""
    store = OutputStore()
    vfs = _image_vfs("/stream/frame.png")
    tool_message = ToolMessage(
        content=json.dumps(
            {
                "kind": "multimodal_tool_result",
                "text": "图片: frame.png (68 bytes)",
                "image_refs": ["stream://frame.png"],
            }
        ),
        tool_call_id="c1",
        id="t-ref",
    )
    state = {"messages": [HumanMessage(content="看图", id="u1"), tool_message]}
    seen: list[list] = []

    def handler(request):
        seen.append(list(request.messages))
        return "response"

    MultimodalBridgeMiddleware(store, vfs=vfs).wrap_model_call(_request(state["messages"]), handler)

    # 源消息没有多出任何东西
    assert len(state["messages"]) == 2
    sent = seen[0]
    assert len(sent) == 3
    assert isinstance(sent[-1], HumanMessage)
    assert sent[-1].content[0]["type"] == "image_url"
    assert "图片: frame.png" not in json.dumps(sent[-1].content, ensure_ascii=False)
    assert store.list_ids() == []


def test_wrap_without_refs_does_not_touch_the_request():
    """没有图片引用时直接透传（不 override、不复制消息列表）。"""
    store = OutputStore()
    request = _request([HumanMessage(content="纯文本", id="u1")])
    seen: list[object] = []

    def handler(passed):
        seen.append(passed)
        return "response"

    middleware = MultimodalBridgeMiddleware(store, vfs=_image_vfs())
    assert middleware.wrap_model_call(request, handler) == "response"
    assert seen[0] is request


def test_wrap_is_idempotent_for_the_same_request_messages():
    """同一个请求重复解析结果一致（每次都从源消息重新算，不改源消息）。"""
    store = OutputStore()
    vfs = _image_vfs("/stream/frame.png")
    source = HumanMessage(
        content=[{"type": "image_ref", "uri": "stream://frame.png"}], id="u-ref"
    )
    middleware = MultimodalBridgeMiddleware(store, vfs=vfs)
    first: list[str] = []
    second: list[str] = []

    def handler(request):
        urls = [block["image_url"]["url"] for block in _image_url_blocks(request.messages[0])]
        (first if not first else second).extend(urls)
        return "response"

    middleware.wrap_model_call(_request([source]), handler)
    middleware.wrap_model_call(_request([source]), handler)

    assert first == second and first
    assert source.content == [{"type": "image_ref", "uri": "stream://frame.png"}]


@pytest.mark.parametrize(
    ("uri", "mount_path"),
    [
        ("memory://work/photo.png", "/memories/work/photo.png"),
        ("memories://work/photo.png", "/memories/work/photo.png"),
        ("skill://my-skill/diagram.png", "/skills/my-skill/diagram.png"),
        ("artifact://read_9", "/artifacts/read_9"),
        ("agent://notes/shot.png", "/notes/shot.png"),
    ],
)
def test_wrap_resolves_resource_scheme_aliases(uri: str, mount_path: str) -> None:
    """``memory://`` / ``skill://`` 等别名按**规范挂载点**解析，不按 scheme 字面拼路径。"""
    store = OutputStore()
    vfs = _image_vfs(mount_path)
    source = HumanMessage(content=[{"type": "image_ref", "uri": uri}], id="u-ref")
    seen: list[list] = []

    def handler(request):
        seen.append(list(request.messages))
        return "response"

    MultimodalBridgeMiddleware(store, vfs=vfs).wrap_model_call(_request([source]), handler)

    blocks = seen[0][0].content
    assert blocks[0]["type"] == "image_url", blocks
    assert blocks[0]["image_url"]["url"].endswith("base64," + TINY_PNG_B64)


def test_wrap_degrades_when_ref_path_holds_non_image() -> None:
    """引用路径存在但不是图片（解码 / 读取出问题）⇒ 文本替代，绝不发坏块。"""
    from liorium.core.types import Text
    from liorium.vfs.fs import VirtualFileSystem
    from liorium.vfs.node import VfsNode

    vfs = VirtualFileSystem(owner_id="bridge-test")
    root = VfsNode(name="stream", is_directory=True)
    root.add_child(VfsNode(name="broken.png", content=Text("not an image")))
    vfs.mount_node("/stream", root)

    source = HumanMessage(
        content=[{"type": "image_ref", "uri": "stream://broken.png"}], id="u-ref"
    )
    seen: list[list] = []

    def handler(request):
        seen.append(list(request.messages))
        return "response"

    MultimodalBridgeMiddleware(OutputStore(), vfs=vfs).wrap_model_call(
        _request([source]), handler
    )
    assert not _image_url_blocks(seen[0][0])
    assert IMAGE_UNAVAILABLE_TEXT in seen[0][0].content[0]["text"]


def _tool_image_refs_message(refs: list[str], *, text: str = "图片: frame.png") -> ToolMessage:
    return ToolMessage(
        content=json.dumps(
            {
                "kind": "multimodal_tool_result",
                "text": text,
                "image_refs": refs,
            }
        ),
        tool_call_id="c1",
        id="t-refs",
    )


def test_tool_image_refs_all_unreadable_leave_explicit_notice() -> None:
    """全部读不到 ⇒ 请求里仍有一条显式 ``（图片已过期或不可读） <uri>``；源消息不变。"""
    store = OutputStore()
    tool_message = _tool_image_refs_message(["stream://gone/a.png", "stream://gone/b.png"])
    state = [HumanMessage(content="看图", id="u1"), tool_message]
    seen: list[list] = []

    def handler(request):
        seen.append(list(request.messages))
        return "response"

    MultimodalBridgeMiddleware(store, vfs=_image_vfs()).wrap_model_call(
        _request(state), handler
    )

    assert state[1] is tool_message and len(state) == 2
    sent = seen[0]
    assert len(sent) == 3
    extra = sent[-1]
    assert isinstance(extra, HumanMessage)
    texts = [block["text"] for block in extra.content if block.get("type") == "text"]
    assert len(texts) == 2
    assert "图片: frame.png" not in texts
    assert any(
        IMAGE_UNAVAILABLE_TEXT in text and "stream://gone/a.png" in text for text in texts
    )
    assert any(
        IMAGE_UNAVAILABLE_TEXT in text and "stream://gone/b.png" in text for text in texts
    )
    assert not _image_url_blocks(extra)
    assert store.list_ids() == []


def test_tool_image_refs_mixed_keep_images_and_notice_failures() -> None:
    """部分可读：可读的给 image_url，失败的每个 URI 各留一条显式文本。"""
    store = OutputStore()
    vfs = _image_vfs("/stream/frame.png")
    tool_message = _tool_image_refs_message(
        ["stream://frame.png", "stream://gone/frame.png"]
    )
    seen: list[list] = []

    def handler(request):
        seen.append(list(request.messages))
        return "response"

    MultimodalBridgeMiddleware(store, vfs=vfs).wrap_model_call(
        _request([HumanMessage(content="看图", id="u1"), tool_message]), handler
    )

    extra = seen[0][-1]
    assert isinstance(extra, HumanMessage)
    assert len(_image_url_blocks(extra)) == 1
    texts = [block["text"] for block in extra.content if block.get("type") == "text"]
    assert any(
        IMAGE_UNAVAILABLE_TEXT in text and "stream://gone/frame.png" in text
        for text in texts
    )


def test_wrap_corrupt_image_bytes_degrade_to_text() -> None:
    """VFS 节点上有 bytes 但不是可解码图片 ⇒ 显式文本替代，绝不发坏 base64。"""
    from liorium.core.types import Image as VfsImage
    from liorium.vfs.fs import VirtualFileSystem
    from liorium.vfs.node import VfsNode

    vfs = VirtualFileSystem(owner_id="bridge-test")
    root = VfsNode(name="stream", is_directory=True)
    root.add_child(
        VfsNode(name="broken.png", content=VfsImage(data=b"not-a-real-png", mime="image/png"))
    )
    vfs.mount_node("/stream", root)

    source = HumanMessage(
        content=[{"type": "image_ref", "uri": "stream://broken.png"}], id="u-ref"
    )
    seen: list[list] = []

    def handler(request):
        seen.append(list(request.messages))
        return "response"

    MultimodalBridgeMiddleware(OutputStore(), vfs=vfs).wrap_model_call(
        _request([source]), handler
    )
    assert not _image_url_blocks(seen[0][0])
    assert IMAGE_UNAVAILABLE_TEXT in seen[0][0].content[0]["text"]


def test_wrap_without_pillow_degrades_visibly(monkeypatch) -> None:
    """没有 Pillow ⇒ 无法校验：显式 ``IMAGE_UNSUPPORTED_TEXT``，不发未校验 bytes。"""
    from liorium.agent.runtime.middleware.mm_bridge import IMAGE_UNSUPPORTED_TEXT

    monkeypatch.setitem(sys.modules, "PIL", None)
    store = OutputStore()
    source = HumanMessage(
        content=[{"type": "image_ref", "uri": "stream://frame.png"}], id="u-ref"
    )
    seen: list[list] = []

    def handler(request):
        seen.append(list(request.messages))
        return "response"

    MultimodalBridgeMiddleware(store, vfs=_image_vfs("/stream/frame.png")).wrap_model_call(
        _request([source]), handler
    )
    assert not _image_url_blocks(seen[0][0])
    text = seen[0][0].content[0]["text"]
    assert IMAGE_UNSUPPORTED_TEXT in text and "stream://frame.png" in text
    assert store.list_ids() == []


class _FakeFileTransport:
    disabled = False

    def supports(self, kind: str) -> bool:
        return kind in {"image", "video", "audio"}

    async def resolve(
        self, data: bytes, mime: str, *, kind: str = "image", uri: str = ""
    ):
        return {"type": "input_image", "file_id": f"file-{uri.rsplit('/', 1)[-1]}"}


def _two_image_vfs():
    from liorium.core.types import Image as VfsImage
    from liorium.vfs.fs import VirtualFileSystem
    from liorium.vfs.node import VfsNode

    vfs = VirtualFileSystem(owner_id="bridge-test")
    root = VfsNode(name="stream", is_directory=True)
    root.add_child(
        VfsNode(name="a.png", content=VfsImage(data=TINY_PNG, mime="image/png"))
    )
    root.add_child(
        VfsNode(name="b.png", content=VfsImage(data=TINY_PNG, mime="image/png"))
    )
    vfs.mount_node("/stream", root)
    return vfs


def _two_refs() -> list:
    return [
        HumanMessage(
            content=[
                {"type": "image_ref", "uri": "stream://a.png"},
                {"type": "image_ref", "uri": "stream://b.png"},
            ]
        )
    ]


def test_files_api_never_applies_image_request_budget(monkeypatch) -> None:
    """有 Files API ⇒ 不按图片数量/请求体删图，历史 file_id 保持稳定。"""

    dropped: list[str] = []
    seen: list[list] = []

    def handler(request):
        seen.append(list(request.messages))
        return "response"

    middleware = MultimodalBridgeMiddleware(
        OutputStore(),
        vfs=_two_image_vfs(),
        transport=_FakeFileTransport(),
        media_options=MediaOptions(max_request_bytes=1),
        on_media_dropped=dropped.append,
    )
    middleware.wrap_model_call(_request(_two_refs()), handler)

    assert dropped == []
    blocks = seen[0][0].content
    assert [block["file_id"] for block in blocks] == ["file-a.png", "file-b.png"]


def test_no_files_api_budget_drops_image_warns_and_bumps_epoch(caplog) -> None:
    """没有 Files API ⇒ 超请求体上限删图：WARNING + 每次删图回调一次。"""

    dropped: list[str] = []
    seen: list[list] = []

    def handler(request):
        seen.append(list(request.messages))
        return "response"

    middleware = MultimodalBridgeMiddleware(
        OutputStore(),
        vfs=_two_image_vfs(),
        transport=None,
        media_options=MediaOptions(max_request_bytes=150),
        on_media_dropped=dropped.append,
    )
    with caplog.at_level("WARNING", logger="liorium.agent.mm_bridge"):
        middleware.wrap_model_call(_request(_two_refs()), handler)

    blocks = seen[0][0].content
    assert blocks[0]["type"] == "image_url"
    assert blocks[1]["type"] == "text"
    assert "[图片超出请求预算:" in blocks[1]["text"]
    assert dropped == ["stream://b.png"]
    assert any("CacheEpoch +1" in record.message for record in caplog.records)


class _UnsupportedFileTransport:
    """模拟 provider 的 /files 返回 404：第一次 resolve 后永久禁用。"""

    disabled = False

    def supports(self, kind: str) -> bool:
        return kind == "image"

    async def resolve(
        self, data: bytes, mime: str, *, kind: str = "image", uri: str = ""
    ):
        self.disabled = True
        return None


def test_files_api_discovery_failure_falls_back_to_request_budget() -> None:
    """探测失败 ⇒ 同一请求立即按无 Files API 兜底，不把超大 inline 塞满请求。"""

    dropped: list[str] = []
    seen: list[list] = []

    def handler(request):
        seen.append(list(request.messages))
        return "response"

    middleware = MultimodalBridgeMiddleware(
        OutputStore(),
        vfs=_two_image_vfs(),
        transport=_UnsupportedFileTransport(),
        media_options=MediaOptions(max_request_bytes=150),
        on_media_dropped=dropped.append,
    )
    middleware.wrap_model_call(_request(_two_refs()), handler)

    blocks = seen[0][0].content
    assert blocks[0]["type"] == "image_url"
    assert blocks[1]["type"] == "text"
    assert dropped == ["stream://b.png"]


def _media_vfs():
    from liorium.core.types import Binary, Image as VfsImage
    from liorium.vfs.fs import VirtualFileSystem
    from liorium.vfs.node import VfsNode

    vfs = VirtualFileSystem(owner_id="media-bridge-test")
    root = VfsNode(name="stream", is_directory=True)
    root.add_child(VfsNode(name="frame.png", content=VfsImage(data=TINY_PNG, mime="image/png")))
    root.add_child(VfsNode(name="clip.mp4", content=Binary(data=b"mp4-video", mime="video/mp4")))
    root.add_child(VfsNode(name="voice.wav", content=Binary(data=b"wav-audio", mime="audio/wav")))
    root.add_child(VfsNode(name="voice.ogg", content=Binary(data=b"ogg-audio", mime="audio/ogg")))
    vfs.mount_node("/stream", root)
    return vfs


def _wrap_seen(middleware: MultimodalBridgeMiddleware, messages: list) -> list:
    seen: list[list] = []

    def handler(request):
        seen.append(list(request.messages))
        return "response"

    assert middleware.wrap_model_call(_request(messages), handler) == "response"
    return seen[0]


def test_gemini_video_and_audio_resolve_to_native_inline_blocks() -> None:
    source = HumanMessage(
        content=[
            {"type": "text", "text": "这一段"},
            {"type": "video_ref", "uri": "stream://clip.mp4"},
            {"type": "audio_ref", "uri": "stream://voice.wav"},
        ],
        id="media",
    )
    sent = _wrap_seen(
        MultimodalBridgeMiddleware(
            OutputStore(), vfs=_media_vfs(), api_format="google_gemini"
        ),
        [source],
    )

    assert sent[0].content[1] == {
        "type": "video",
        "base64": base64.b64encode(b"mp4-video").decode("ascii"),
        "mime_type": "video/mp4",
    }
    assert sent[0].content[2] == {
        "type": "audio",
        "base64": base64.b64encode(b"wav-audio").decode("ascii"),
        "mime_type": "audio/wav",
    }
    assert source.content[1]["type"] == "video_ref"

    google_chat_models = pytest.importorskip("langchain_google_genai.chat_models")
    _system, history = google_chat_models._parse_chat_history(
        sent, model="gemini-2.5-pro"
    )
    parts = [part for content in history if content is not None for part in (content.parts or [])]
    inline = [part.inline_data for part in parts if getattr(part, "inline_data", None)]
    assert {part.mime_type for part in inline} == {"video/mp4", "audio/wav"}


def test_openai_audio_is_native_and_video_degrades_without_dropping_image() -> None:
    source = HumanMessage(
        content=[
            {"type": "text", "text": "同一段文字"},
            {"type": "image_ref", "uri": "stream://frame.png"},
            {"type": "video_ref", "uri": "stream://clip.mp4"},
            {"type": "audio_ref", "uri": "stream://voice.wav"},
        ]
    )
    sent = _wrap_seen(
        MultimodalBridgeMiddleware(
            OutputStore(), vfs=_media_vfs(), api_format="openai_chat"
        ),
        [source],
    )
    blocks = sent[0].content
    assert blocks[0] == {"type": "text", "text": "同一段文字"}
    assert blocks[1]["type"] == "image_url"
    assert blocks[2]["type"] == "text" and "不支持原生视频" in blocks[2]["text"]
    assert blocks[3] == {
        "type": "input_audio",
        "input_audio": {
            "data": base64.b64encode(b"wav-audio").decode("ascii"),
            "format": "wav",
        },
    }


def test_openai_ogg_audio_is_transcoded_to_wav_for_request(monkeypatch) -> None:
    """OpenAI 格式原生只收 wav/mp3：ogg 等先在桥里转 wav，再发 input_audio 块。"""
    from liorium.agent.runtime.middleware import mm_bridge as mm_bridge_module

    calls: list[tuple[bytes, str]] = []

    def fake_transcode(data: bytes, mime: str = "") -> bytes:
        calls.append((data, mime))
        return b"converted-wav"

    monkeypatch.setattr(mm_bridge_module, "transcode_to_wav", fake_transcode)
    source = HumanMessage(
        content=[
            {"type": "text", "text": "听听这段"},
            {"type": "audio_ref", "uri": "stream://voice.ogg"},
        ]
    )
    sent = _wrap_seen(
        MultimodalBridgeMiddleware(
            OutputStore(), vfs=_media_vfs(), api_format="openai_chat"
        ),
        [source],
    )

    assert calls == [(b"ogg-audio", "audio/ogg")]
    assert sent[0].content[1] == {
        "type": "input_audio",
        "input_audio": {
            "data": base64.b64encode(b"converted-wav").decode("ascii"),
            "format": "wav",
        },
    }
    assert source.content[1] == {"type": "audio_ref", "uri": "stream://voice.ogg"}


def test_openai_ogg_audio_degrades_when_transcode_unavailable(monkeypatch) -> None:
    from liorium.agent.runtime.middleware import mm_bridge as mm_bridge_module

    monkeypatch.setattr(
        mm_bridge_module, "transcode_to_wav", lambda data, mime="": None
    )
    source = HumanMessage(
        content=[
            {"type": "text", "text": "听听这段"},
            {"type": "audio_ref", "uri": "stream://voice.ogg"},
        ]
    )
    sent = _wrap_seen(
        MultimodalBridgeMiddleware(
            OutputStore(), vfs=_media_vfs(), api_format="openai_chat"
        ),
        [source],
    )

    block = sent[0].content[1]
    assert block["type"] == "text"
    assert "当前模型不支持该音频格式: audio/ogg" in block["text"]


@pytest.mark.parametrize("api_format", [None, "anthropic_messages"])
def test_unknown_and_anthropic_video_explicitly_degrade(api_format: str | None) -> None:
    source = HumanMessage(
        content=[
            {"type": "image_ref", "uri": "stream://frame.png"},
            {"type": "video_ref", "uri": "stream://clip.mp4"},
        ]
    )
    sent = _wrap_seen(
        MultimodalBridgeMiddleware(
            OutputStore(), vfs=_media_vfs(), api_format=api_format
        ),
        [source],
    )
    assert sent[0].content[0]["type"] == "image_url"
    assert sent[0].content[1]["type"] == "text"
    assert "不支持原生视频" in sent[0].content[1]["text"]


def test_tool_message_video_and_audio_refs_resolve_request_only() -> None:
    tool_message = ToolMessage(
        content=json.dumps(
            {
                "kind": "multimodal_tool_result",
                "text": "视频: clip.mp4",
                "video_refs": ["stream://clip.mp4"],
                "audio_refs": ["stream://voice.wav"],
            }
        ),
        tool_call_id="media-call",
        id="media-tool",
    )
    sent = _wrap_seen(
        MultimodalBridgeMiddleware(
            OutputStore(), vfs=_media_vfs(), api_format="google_gemini"
        ),
        [tool_message],
    )
    assert sent[0] is tool_message
    assert isinstance(sent[-1], HumanMessage)
    assert [block["type"] for block in sent[-1].content] == ["video", "audio"]
    assert "视频: clip.mp4" not in json.dumps(sent[-1].content, ensure_ascii=False)
    assert tool_message.content.count("_ref") == 2


def test_expired_video_and_budget_exceeded_audio_degrade_visibly() -> None:

    source = HumanMessage(
        content=[
            {"type": "text", "text": "原段文字"},
            {"type": "video_ref", "uri": "stream://gone.mp4"},
            {"type": "audio_ref", "uri": "stream://voice.wav"},
        ]
    )
    sent = _wrap_seen(
        MultimodalBridgeMiddleware(
            OutputStore(),
            vfs=_media_vfs(),
            api_format="google_gemini",
            media_options=MediaOptions(max_request_bytes=2),
        ),
        [source],
    )
    assert sent[0].content[0]["text"] == "原段文字"
    assert "视频已过期或不可读" in sent[0].content[1]["text"]
    assert "音频超出请求预算" in sent[0].content[2]["text"]


def test_unknown_provider_native_video_requires_explicit_opt_in() -> None:
    source = HumanMessage(
        content=[{"type": "video_ref", "uri": "stream://clip.mp4"}]
    )
    sent = _wrap_seen(
        MultimodalBridgeMiddleware(
            OutputStore(),
            vfs=_media_vfs(),
            media_options=MediaOptions(
                video=ModalityOptions(native=True), max_request_bytes=1024
            ),
        ),
        [source],
    )
    assert sent[0].content[0]["type"] == "video"
    assert sent[0].content[0]["mime_type"] == "video/mp4"


def test_model_metadata_enables_glm_video_url_and_disables_audio() -> None:
    source = HumanMessage(
        content=[
            {"type": "video_ref", "uri": "stream://clip.mp4"},
            {"type": "audio_ref", "uri": "stream://voice.wav"},
        ]
    )
    sent = _wrap_seen(
        MultimodalBridgeMiddleware(
            OutputStore(),
            vfs=_media_vfs(),
            api_format="openai_chat",
            media_capabilities=("text", "image/png", "video/mp4"),
        ),
        [source],
    )
    blocks = sent[0].content
    assert blocks[0] == {
        "type": "video_url",
        "video_url": {
            "url": "data:video/mp4;base64,"
            + base64.b64encode(b"mp4-video").decode("ascii")
        },
    }
    assert blocks[1]["type"] == "text"
    assert "当前模型不支持原生音频" in blocks[1]["text"]
    assert not [block for block in blocks if block.get("type") == "input_audio"]


def test_enabled_false_overrides_model_capabilities_and_drops() -> None:
    dropped: list[str] = []
    source = HumanMessage(
        content=[
            {"type": "image_ref", "uri": "stream://frame.png"},
            {"type": "video_ref", "uri": "stream://clip.mp4"},
        ]
    )
    sent = _wrap_seen(
        MultimodalBridgeMiddleware(
            OutputStore(),
            vfs=_media_vfs(),
            api_format="openai_chat",
            media_capabilities=("text", "image/png", "video/mp4"),
            media_options=MediaOptions(
                image=ImageModalityOptions(enabled=False),
                video=ModalityOptions(enabled=False),
            ),
            on_media_dropped=dropped.append,
        ),
        [source],
    )
    blocks = sent[0].content
    assert "图片输入已在配置中关闭" in blocks[0]["text"]
    assert "视频输入已在配置中关闭" in blocks[1]["text"]
    assert not [block for block in blocks if block.get("type") in {"image_url", "video_url"}]
    assert dropped == ["stream://frame.png", "stream://clip.mp4"]


def test_per_modality_file_api_false_uses_inline_fallback() -> None:
    source = HumanMessage(
        content=[{"type": "image_ref", "uri": "stream://frame.png"}]
    )
    sent = _wrap_seen(
        MultimodalBridgeMiddleware(
            OutputStore(),
            vfs=_media_vfs(),
            transport=_FakeFileTransport(),
            api_format="openai_chat",
            media_options=MediaOptions(image=ImageModalityOptions(file_api=False)),
        ),
        [source],
    )
    block = sent[0].content[0]
    assert block["type"] == "image_url"
    assert block["image_url"]["url"] == f"data:image/png;base64,{TINY_PNG_B64}"


def test_file_uri_image_resolves_and_invalid_file_degrades(tmp_path) -> None:
    valid = tmp_path / "shot.png"
    valid.write_bytes(TINY_PNG)
    seen: list[list] = []

    def handler(request):
        seen.append(list(request.messages))
        return "response"

    source = HumanMessage(
        content=[{"type": "image_ref", "uri": valid.as_uri()}], id="u-file"
    )
    middleware = MultimodalBridgeMiddleware(OutputStore())
    middleware.wrap_model_call(_request([source]), handler)
    block = seen[0][0].content[0]
    assert block["type"] == "image_url"
    assert block["image_url"]["url"] == f"data:image/png;base64,{TINY_PNG_B64}"

    broken = tmp_path / "broken.png"
    broken.write_bytes(b"not-a-png")
    seen.clear()
    source_bad = HumanMessage(
        content=[{"type": "image_ref", "uri": broken.as_uri()}], id="u-bad"
    )
    middleware.wrap_model_call(_request([source_bad]), handler)
    assert not _image_url_blocks(seen[0][0])
    assert IMAGE_UNAVAILABLE_TEXT in seen[0][0].content[0]["text"]

    # 同一 file:// 引用文件变化后重新校验，不沿用旧解析结果
    other_png = TINY_PNG + b"\x00"
    valid.write_bytes(other_png)
    os.utime(valid, None)
    seen.clear()
    middleware.wrap_model_call(_request([source]), handler)
    block2 = seen[0][0].content[0]
    assert block2["type"] == "image_url"
    assert block2["image_url"]["url"] == (
        f"data:image/png;base64,{base64.b64encode(other_png).decode('ascii')}"
    )
