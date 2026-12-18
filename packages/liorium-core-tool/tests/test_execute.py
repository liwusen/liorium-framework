"""``execute``：常驻 Shell / 常驻 Python / 一次性 / 超时 / cwd / 会话状态。"""

from __future__ import annotations

import base64
import json
import shutil
import sys
import time
from pathlib import Path

import pytest

PYTHON = sys.executable
IS_WINDOWS = sys.platform == "win32"


def _python(code: str) -> str:
    return f'"{PYTHON}" -c "{code}"'


def _payload(output: str) -> str:
    """去掉首行 ``[Shell/Python: ...]`` 与可选的 ``[Session: ...]``，换行统一成 ``\\n``。"""
    lines = output.split("\n")
    assert lines and lines[0].startswith(("[Shell: ", "[Python: ")), output
    assert lines[0].endswith("]")
    lines = lines[1:]
    if lines and lines[0].startswith("[Session: "):
        lines = lines[1:]
    return "\n".join(lines).replace("\r\n", "\n")


def _label(output: str) -> str:
    return output.split("\n", 1)[0].split(": ", 1)[1][:-1]


def _session(output: str) -> str | None:
    lines = output.split("\n")
    if len(lines) > 1 and lines[1].startswith("[Session: "):
        return lines[1][len("[Session: ") : -1]
    return None


async def test_execute_default_is_persistent(execute_tool) -> None:
    first = await execute_tool.ainvoke({"command": "echo hello"})
    assert _payload(first).strip() == "hello"
    assert _session(first) == "new"
    second = await execute_tool.ainvoke({"command": "echo again"})
    assert _payload(second).strip() == "again"
    assert _session(second) is None


async def test_execute_shell_is_disclosed(execute_tool) -> None:
    label = _label(await execute_tool.ainvoke({"command": "echo hi"}))
    if IS_WINDOWS:
        assert "powershell" in label.lower()
        assert "ps_agent.ps1" in label
    else:
        assert label == "sh"


async def test_execute_shell_state_survives(execute_tool) -> None:
    if IS_WINDOWS:
        await execute_tool.ainvoke({"command": "$x = 41"})
        output = await execute_tool.ainvoke({"command": "$x + 1"})
        assert _payload(output).strip() == "42"
    else:
        await execute_tool.ainvoke({"command": "x=41"})
        output = await execute_tool.ainvoke({"command": "echo $((x + 1))"})
        assert _payload(output).strip() == "42"


async def test_execute_shell_reset_clears_state(execute_tool) -> None:
    if IS_WINDOWS:
        await execute_tool.ainvoke({"command": "$x = 7"})
        output = await execute_tool.ainvoke({"command": "$x", "reset": True})
        assert _session(output) == "reset"
        assert "(无输出)" in _payload(output)
    else:
        await execute_tool.ainvoke({"command": "x=7"})
        output = await execute_tool.ainvoke({"command": "echo ${x:-empty}", "reset": True})
        assert _session(output) == "reset"
        assert _payload(output).strip() == "empty"


async def test_execute_one_shot_does_not_keep_state(execute_tool) -> None:
    if IS_WINDOWS:
        await execute_tool.ainvoke({"command": "set x=7", "persistent": False})
        output = await execute_tool.ainvoke({"command": "echo %x%", "persistent": False})
    else:
        await execute_tool.ainvoke({"command": "x=7", "persistent": False})
        output = await execute_tool.ainvoke({"command": "echo ${x:-empty}", "persistent": False})
        assert _payload(output).strip() == "empty"
        return
    assert _payload(output).strip() in ("", "(无输出)", "%x%")


async def test_execute_python_stdout_and_echo(execute_tool) -> None:
    output = await execute_tool.ainvoke({"command": "print(1 + 1)", "language": "python"})
    assert _payload(output).strip() == "2"
    echo = await execute_tool.ainvoke({"command": "40 + 2", "language": "python"})
    assert _payload(echo).strip() == "42"


async def test_execute_python_state_survives(execute_tool) -> None:
    assert _session(await execute_tool.ainvoke({"command": "x = 10", "language": "python"})) == "new"
    output = await execute_tool.ainvoke({"command": "x + 5", "language": "python"})
    assert _payload(output).strip() == "15"


async def test_execute_python_top_level_await(execute_tool) -> None:
    code = "import asyncio\nawait asyncio.sleep(0)\n7"
    output = await execute_tool.ainvoke({"command": code, "language": "python"})
    assert _payload(output).strip() == "7"


async def test_execute_python_exception_keeps_kernel(execute_tool) -> None:
    output = await execute_tool.ainvoke({"command": "1/0", "language": "python"})
    body = _payload(output)
    assert "ZeroDivisionError" in body
    assert "[exit code: 1]" in body
    again = await execute_tool.ainvoke({"command": "2+2", "language": "python"})
    assert _payload(again).strip() == "4"


async def test_execute_python_reset(execute_tool) -> None:
    await execute_tool.ainvoke({"command": "x = 9", "language": "python"})
    output = await execute_tool.ainvoke(
        {"command": "x", "language": "python", "reset": True}
    )
    assert _session(output) == "reset"
    assert "NameError" in _payload(output)


async def test_execute_python_one_shot(execute_tool) -> None:
    await execute_tool.ainvoke(
        {"command": "x = 9", "language": "python", "persistent": False}
    )
    output = await execute_tool.ainvoke(
        {"command": "print('fresh')", "language": "python", "persistent": False}
    )
    assert _payload(output).strip() == "fresh"


async def test_execute_python_cwd_resets_each_cell(execute_tool, workspace: Path) -> None:
    code = "import os; print(os.getcwd())"
    first = await execute_tool.ainvoke(
        {"command": code, "language": "python", "cwd": str(workspace)}
    )
    assert str(workspace) in _payload(first)
    second = await execute_tool.ainvoke({"command": "print(os.getcwd())", "language": "python"})
    assert str(workspace) in _payload(second)


async def test_execute_shell_cwd_persists(execute_tool, workspace: Path) -> None:
    command = "(Get-Location).Path" if IS_WINDOWS else "pwd"
    first = await execute_tool.ainvoke({"command": command, "cwd": str(workspace)})
    assert str(workspace) in _payload(first)
    second = await execute_tool.ainvoke({"command": command})
    assert str(workspace) in _payload(second)


async def test_execute_nonzero_exit(execute_tool) -> None:
    command = _python("import sys; sys.stderr.write('boom'); sys.exit(3)")
    body = _payload(await execute_tool.ainvoke({"command": command}))
    assert body == "[stderr]\nboom\n[exit code: 3]"


async def test_execute_no_output(execute_tool) -> None:
    body = _payload(await execute_tool.ainvoke({"command": _python("pass")}))
    assert body == "(无输出)"


async def test_execute_multiline_python_keeps_every_line(execute_tool) -> None:
    code = "\nprint(1)\nprint(2)"
    output = await execute_tool.ainvoke({"command": f'"{PYTHON}" -c "{code}"'})
    assert _payload(output) == "1\n2"


async def test_execute_multiline_failure_propagates(execute_tool) -> None:
    code = "\nimport sys\nsys.stderr.write('boom')\nsys.exit(4)"
    body = _payload(await execute_tool.ainvoke({"command": f'"{PYTHON}" -c "{code}"'}))
    assert "[stderr]\nboom" in body
    assert "[exit code: 4]" in body


async def test_execute_forced_cmd_refuses_multiline(execute_tool) -> None:
    if not IS_WINDOWS:
        pytest.skip("cmd.exe 只在 Windows")
    output = await execute_tool.ainvoke({"command": "echo A\necho B", "shell": "cmd"})
    assert "换行" in output and "截断" in output
    assert "echo B" not in output


async def test_execute_unknown_shell_is_rejected(execute_tool) -> None:
    assert await execute_tool.ainvoke({"command": "echo x", "shell": "zsh"}) == (
        "错误: shell 只能是 auto/cmd/powershell/sh，收到 'zsh'"
    )


async def test_execute_unknown_language_is_rejected(execute_tool) -> None:
    output = await execute_tool.ainvoke({"command": "x", "language": "ruby"})
    assert "language 只能是 shell/python" in output


async def test_execute_python_rejects_shell(execute_tool) -> None:
    output = await execute_tool.ainvoke(
        {"command": "1", "language": "python", "shell": "powershell"}
    )
    assert "shell 只能是" in output


async def test_execute_reset_requires_persistent(execute_tool) -> None:
    output = await execute_tool.ainvoke(
        {"command": "x", "persistent": False, "reset": True}
    )
    assert "reset=True 需要 persistent=True" in output


async def test_execute_shell_timeout_marks_session_lost(execute_tool) -> None:
    started = time.monotonic()
    command = "Start-Sleep -Seconds 30" if IS_WINDOWS else "sleep 30"
    output = await execute_tool.ainvoke({"command": command, "timeout": 0.5})
    elapsed = time.monotonic() - started
    assert "命令超时 (0.5s)" in output
    assert _session(output) == "lost"
    assert elapsed < 15


async def test_execute_python_timeout_keeps_kernel(execute_tool) -> None:
    output = await execute_tool.ainvoke(
        {"command": "while True: pass", "language": "python", "timeout": 0.5}
    )
    assert "命令超时 (0.5s)" in output
    assert _session(output) is None  # 内核被中断后保留
    again = await execute_tool.ainvoke({"command": "1+1", "language": "python"})
    assert _payload(again).strip() == "2"


async def test_execute_chinese_output(execute_tool) -> None:
    output = await execute_tool.ainvoke({"command": _python("print('中文输出🚀')")})
    assert "中文输出🚀" in output


async def test_execute_python_forces_utf8_stdio(execute_tool) -> None:
    code = (
        "import os, sys\n"
        "print(os.environ['PYTHONUTF8'], os.environ['PYTHONIOENCODING'])\n"
        "print(sys.stdout.encoding)\n"
        "print('中文🚀')"
    )
    output = await execute_tool.ainvoke({"command": code, "language": "python"})
    assert "1 utf-8" in output
    assert "utf-8" in output.lower()
    assert "中文🚀" in output


async def test_execute_cwd(execute_tool, workspace: Path) -> None:
    command = _python("import os; print(os.path.basename(os.getcwd()))")
    output = await execute_tool.ainvoke({"command": command, "cwd": str(workspace)})
    assert _payload(output).strip() == workspace.name


async def test_execute_missing_cwd(execute_tool, workspace: Path) -> None:
    missing = workspace / "nope"
    output = await execute_tool.ainvoke({"command": "echo hi", "cwd": str(missing)})
    assert output.startswith("工作目录不存在: ")
    assert str(missing) in output


async def test_execute_empty_command(execute_tool) -> None:
    assert await execute_tool.ainvoke({"command": "   "}) == "错误: command 不能为空"


def test_clamp_timeout_uses_runtime_default() -> None:
    from liorium.core_tool.execute import _clamp_timeout

    assert _clamp_timeout(None, 7.0) == 7.0
    assert _clamp_timeout(0, 7.0) == 7.0
    assert _clamp_timeout(-1, 7.0) == 7.0
    assert _clamp_timeout(99999, 7.0) == 3600.0


async def test_execute_shell_stdin_is_nul(execute_tool) -> None:
    """用户命令的 stdin 必须是 EOF/NUL，不能吃掉后续命令流。"""
    output = await execute_tool.ainvoke(
        {"command": _python("print(input())"), "timeout": 10}
    )
    assert "命令超时" not in output
    assert "EOFError" in output
    assert _session(output) is None or _session(output) == "new"
    again = await execute_tool.ainvoke({"command": "echo alive"})
    assert _payload(again).strip() == "alive"


async def test_execute_python_stdin_is_nul(execute_tool) -> None:
    output = await execute_tool.ainvoke(
        {"command": "input()", "language": "python", "timeout": 10}
    )
    assert "EOFError" in output
    again = await execute_tool.ainvoke({"command": "1+1", "language": "python"})
    assert _payload(again).strip() == "2"


@pytest.mark.skipif(shutil.which("sh") is None, reason="需要 POSIX sh")
async def test_execute_posix_sh_session(execute_tool, workspace: Path) -> None:
    await execute_tool.ainvoke({"command": "x=41", "shell": "sh"})
    output = await execute_tool.ainvoke({"command": "echo $((x + 1))", "shell": "sh"})
    assert _payload(output).strip() == "42"
    # stdin 是 /dev/null：read 立即失败，但命令流没被吃掉。
    read = await execute_tool.ainvoke({"command": "read x", "shell": "sh", "timeout": 10})
    assert "命令超时" not in read
    alive = await execute_tool.ainvoke({"command": "echo alive", "shell": "sh"})
    assert _payload(alive).strip() == "alive"
    # cd 持久
    first = await execute_tool.ainvoke(
        {"command": "pwd", "shell": "sh", "cwd": str(workspace)}
    )
    assert str(workspace).split("\\")[-1] in _payload(first)
    second = await execute_tool.ainvoke({"command": "pwd", "shell": "sh"})
    assert str(workspace).split("\\")[-1] in _payload(second)


async def test_execute_shell_cd_persists_without_cwd(execute_tool, workspace: Path) -> None:
    sub = workspace / "sub"
    sub.mkdir()
    command = (
        f"Set-Location -LiteralPath '{sub}'" if IS_WINDOWS else f"cd -- '{sub}'"
    )
    await execute_tool.ainvoke({"command": command})
    output = await execute_tool.ainvoke(
        {"command": "(Get-Location).Path" if IS_WINDOWS else "pwd"}
    )
    assert "sub" in _payload(output)


@pytest.mark.skipif(shutil.which("sh") is None, reason="需要 POSIX sh")
async def test_execute_posix_export_reaches_child(execute_tool) -> None:
    await execute_tool.ainvoke({"command": "export LIORIUM_SESSION_X=ok", "shell": "sh"})
    output = await execute_tool.ainvoke(
        {"command": "printenv LIORIUM_SESSION_X", "shell": "sh"}
    )
    assert _payload(output).strip() == "ok"


async def test_execute_python_blocked_timeout_kills_kernel(execute_tool) -> None:
    started = time.monotonic()
    output = await execute_tool.ainvoke(
        {
            "command": "import time; time.sleep(30)",
            "language": "python",
            "timeout": 0.5,
        }
    )
    elapsed = time.monotonic() - started
    assert "命令超时" in output
    assert _session(output) == "lost"
    assert elapsed < 15
    again = await execute_tool.ainvoke({"command": "1+1", "language": "python"})
    assert _payload(again).strip() == "2"


TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGA"
    "hKmMIQAAAABJRU5ErkJggg=="
)


async def test_execute_tool_mm_output_merges_text_and_images(execute_tool) -> None:
    code = (
        "print('hello from python')\n"
        f"await toolMMOutput.put('{TINY_PNG_B64}')\n"
        f"await toolMMOutput.put('{TINY_PNG_B64}')"
    )
    output = await execute_tool.ainvoke({"command": code, "language": "python"})
    payload = json.loads(output)
    assert payload["kind"] == "multimodal_tool_result"
    assert "hello from python" in payload["text"]
    assert payload["text"].startswith("[Python: ")
    assert len(payload["image_refs"]) == 2
    assert all(ref.startswith("artifact://") for ref in payload["image_refs"])


async def test_execute_tool_mm_output_resets_between_cells(execute_tool) -> None:
    first = await execute_tool.ainvoke(
        {
            "command": f"await toolMMOutput.put('{TINY_PNG_B64}')",
            "language": "python",
        }
    )
    assert json.loads(first)["image_refs"]
    second = await execute_tool.ainvoke({"command": "1 + 1", "language": "python"})
    assert "multimodal_tool_result" not in second
    assert _payload(second).strip() == "2"


async def test_execute_tool_mm_output_rejects_invalid_image(execute_tool) -> None:
    output = await execute_tool.ainvoke(
        {"command": "await toolMMOutput.put('not-an-image')", "language": "python"}
    )
    assert "multimodal_tool_result" not in output
    assert "BridgeError" in output
    assert "图片" in output or "base64" in output


async def test_execute_tool_mm_output_put_file_video_and_audio(
    execute_tool, workspace: Path
) -> None:
    clip = workspace / "clip.mp4"
    clip.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 16)
    voice = workspace / "voice.wav"
    voice.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 16)
    code = (
        f"print('file-media')\n"
        f"await toolMMOutput.putFile({str(clip)!r}, mime='video/mp4')\n"
        f"await toolMMOutput.putFile({str(voice)!r}, mime='audio/wav')"
    )
    output = await execute_tool.ainvoke({"command": code, "language": "python"})
    payload = json.loads(output)
    assert payload["kind"] == "multimodal_tool_result"
    assert "file-media" in payload["text"]
    assert len(payload["video_refs"]) == 1
    assert len(payload["audio_refs"]) == 1
    assert all(ref.startswith("artifact://") for ref in payload["video_refs"])
    assert clip.exists() and voice.exists()


async def test_execute_tool_mm_output_requires_mime_for_audio(execute_tool) -> None:
    wav_b64 = base64.b64encode(
        b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 16
    ).decode("ascii")
    output = await execute_tool.ainvoke(
        {
            "command": f"await toolMMOutput.put({wav_b64!r})",
            "language": "python",
        }
    )
    assert "multimodal_tool_result" not in output
    assert "BridgeError" in output
    assert "mime" in output


async def test_execute_tool_mm_output_put_file_rejects_bad_signature(
    execute_tool, workspace: Path
) -> None:
    fake = workspace / "fake.mp4"
    fake.write_bytes(b"not-a-video")
    code = f"await toolMMOutput.putFile({str(fake)!r}, mime='video/mp4')"
    output = await execute_tool.ainvoke({"command": code, "language": "python"})
    assert "multimodal_tool_result" not in output
    assert "BridgeError" in output
    assert "签名" in output


async def test_execute_tool_mm_output_rejects_mime_mismatch(execute_tool) -> None:
    code = f"await toolMMOutput.put('{TINY_PNG_B64}', mime='image/jpeg')"
    output = await execute_tool.ainvoke({"command": code, "language": "python"})
    assert "multimodal_tool_result" not in output
    assert "mime" in output
