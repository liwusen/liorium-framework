"""注册表、setup marker 与上下文（不起子进程）。"""

from __future__ import annotations

import pytest
from liorium.processor.base import (
    Processor,
    ProcessorContext,
    read_setup_marker,
    resolve_data_dir,
    resolve_setup_dir,
    safe_setup_name,
    write_setup_marker,
)
from liorium.processor.errors import ProcessorError, ProcessorNotFoundError
from liorium.processor.registry import (
    get_processor,
    register_processor,
    unregister,
    unregister_owner,
)


def test_registry_rejects_incomplete_and_duplicate_processors() -> None:
    class Incomplete(Processor):
        NAME = "TEST_INCOMPLETE_REG"

    with pytest.raises(ProcessorError):
        register_processor(Incomplete, owner="test_tmp_registry")

    class Ok(Processor):
        NAME = "TEST_OK_REG"

        def start(self, ctx):
            pass

        def invoke(self, ctx, data):
            return data

    name = register_processor(
        Ok, owner="test_tmp_registry", loader="/tmp/fake_plugin.py"
    )
    assert name == "TEST_OK_REG"
    entry = get_processor(name)
    assert entry.owner == "test_tmp_registry"
    assert entry.loader == "/tmp/fake_plugin.py"
    assert entry.cls is Ok

    with pytest.raises(ProcessorError):
        register_processor(Ok, owner="test_tmp_registry", loader="/tmp/fake_plugin.py")

    assert unregister_owner("test_tmp_registry") == [name]
    with pytest.raises(ProcessorNotFoundError):
        get_processor(name)


def test_unregister_single_returns_whether_it_existed() -> None:
    class Temp(Processor):
        NAME = "TEST_TEMP_UNREG"

        def start(self, ctx):
            pass

        def invoke(self, ctx, data):
            return data

    register_processor(Temp, owner="test_tmp_registry")
    assert unregister("TEST_TEMP_UNREG") is True
    assert unregister("TEST_TEMP_UNREG") is False


def _fresh_registry_names() -> list[str]:
    """在**干净子进程**里 import 本包并读注册表（不受本进程其它测试的注册污染）。"""
    import subprocess
    import sys

    code = (
        "import liorium.processor as p;"
        "print('|'.join(p.registered_names()))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    text = result.stdout.strip()
    return [item for item in text.split("|") if item]


def test_importing_package_registers_nothing() -> None:
    """本包没有任何内置 Processor：干净进程里 import 之后注册表应为空。

    这条必须在子进程里跑：同进程的其它测试（avatar 的 VAD、speech 的 ASR、本文件的
    样例类）都会注册，全局注册表本来就不是空的。
    """
    assert _fresh_registry_names() == []


def test_empty_registry_handle_raises_not_found() -> None:
    """干净进程里 ``handle("VAD")`` 必须抛 ``ProcessorNotFoundError``。"""
    import subprocess
    import sys

    code = (
        "from liorium.processor import ProcessorNotFoundError;"
        "from liorium.processor.manager import get_processor_manager\n"
        "try:\n"
        "    get_processor_manager().handle('VAD')\n"
        "except ProcessorNotFoundError:\n"
        "    print('not-found')\n"
        "else:\n"
        "    raise SystemExit('VAD 被意外注册')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "not-found"


def test_setup_marker_roundtrip_and_broken_file(tmp_path) -> None:
    assert read_setup_marker(tmp_path) == {}
    write_setup_marker(tmp_path, "1:ch_sim|en")
    marker = read_setup_marker(tmp_path)
    assert marker["fingerprint"] == "1:ch_sim|en"
    assert marker["completed_at"]

    (tmp_path / "setup.json").write_text("{ 不是 json", encoding="utf-8")
    assert read_setup_marker(tmp_path) == {}

    (tmp_path / "setup.json").write_text("[1, 2]", encoding="utf-8")
    assert read_setup_marker(tmp_path) == {}


def test_context_log_stringifies_and_uppercases_level(tmp_path) -> None:
    seen: list[tuple[str, str]] = []
    ctx = ProcessorContext(
        name="DEMO",
        data_dir=tmp_path,
        config={"a": 1},
        log_sink=lambda level, message: seen.append((level, message)),
    )
    ctx.log(123)
    ctx.log("boom", level="warning")
    assert seen == [("INFO", "123"), ("WARNING", "boom")]
    assert ctx.config == {"a": 1}

    ctx.write_marker("fp-1")
    assert ctx.read_marker()["fingerprint"] == "fp-1"


def test_processor_defaults_and_fingerprint() -> None:
    class Demo(Processor):
        NAME = "TEST_DEFAULTS"
        SETUP_VERSION = "7"

        def start(self, ctx):
            pass

        def invoke(self, ctx, data):
            return data

    demo = Demo()
    assert demo.setup_fingerprint({"any": "config"}) == demo.setup_fingerprint({"any": "config"})
    assert demo.setup_fingerprint({"any": "config"}) != demo.setup_fingerprint({"any": "other"})
    assert demo.setup_fingerprint({}) == demo.setup_fingerprint({})
    assert demo.setup_fingerprint({}) != demo.setup_fingerprint({"a": 1})
    assert demo.setup_fingerprint({"any": "config"}).startswith("7:")
    assert demo.STREAM_QUEUE_SIZE > 0
    assert demo.STREAM_CANCEL_TIMEOUT > 0
    assert Demo.INVOKE_TIMEOUT is None
    assert Demo.LOG_BUFFER == 500
    assert Demo.DATA_DIR is None


def test_invoke_stream_default_raises_for_non_streaming_processor() -> None:
    class Plain(Processor):
        NAME = "TEST_PLAIN_STREAM"

        def start(self, ctx):
            pass

        def invoke(self, ctx, data):
            return data

    with pytest.raises(NotImplementedError):
        Plain().invoke_stream(None, None, None)  # type: ignore[arg-type]


def test_setup_dir_is_safe_and_fingerprint_scoped(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("LIORIUM_PROCESSOR_DATA", str(tmp_path / "data"))
    root = resolve_data_dir("DEMO", None)
    first = resolve_setup_dir("DEMO", None, "1:a/b:../../evil")
    second = resolve_setup_dir("DEMO", None, "1:a/b:../../evil")
    other = resolve_setup_dir("DEMO", None, "1:other")

    assert first == second
    assert first.parent == root / "setups"
    assert first != other
    # 指纹里的分隔符/穿越片段不能变成多级目录
    for path in (first, other):
        assert path.parent == first.parent
        assert path.name not in {"..", "."}
        assert "/" not in path.name and "\\" not in path.name and ":" not in path.name
    assert safe_setup_name("1:a/b") == safe_setup_name("1:a/b")
    assert safe_setup_name("1:a/b") != safe_setup_name("1:a/c")
    assert safe_setup_name("../..") not in {"..", "."}
    assert "/" not in safe_setup_name("../..") and ":" not in safe_setup_name("1:a:b")
    assert resolve_setup_dir("DEMO", str(tmp_path / "legacy"), "1:x").parent == (
        tmp_path / "legacy" / "setups"
    )

