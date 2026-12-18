"""Python 内核进程（由 ``PythonSessionRunner`` 启动，纯标准库）。

控制通道是回环 TCP（宿主先监听，子进程连过去），用户 stdout/stderr 走普通管道；
因此用户代码写 stdout/stderr / 启动子进程都不会污染控制协议。

帧（NDJSON，一行一个 JSON 对象）：

- 子 → 宿主：``{"type":"ready"}`` / ``started`` / ``done``
- 宿主 → 子：``{"type":"cell","id":1,"code":...,"cwd":...,"env":{}}`` /
  ``{"type":"interrupt","id":1}`` / ``{"type":"exit"}``
"""

from __future__ import annotations

import ast
import asyncio
import base64
import binascii
import builtins
import inspect
import json
import os
from pathlib import Path
import queue
import socket
import sys
import tempfile
import threading
import ctypes
import traceback


class _Interrupt(BaseException):
    """cell 被宿主中断（不是用户代码的异常）。"""


def _decode_mm_base64(value: str) -> bytes:
    """解 ``toolMMOutput.put`` 的 base64 / data URL；非法输入抛 ValueError。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("媒体 base64 数据为空")
    encoded = value.strip()
    if encoded.startswith("data:"):
        _, separator, encoded = encoded.partition(",")
        if not separator:
            raise ValueError("data URL 缺少 base64 数据")
    try:
        raw = base64.b64decode("".join(encoded.split()), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"媒体 base64 非法: {exc}") from None
    if not raw:
        raise ValueError("媒体数据为空")
    return raw


_CELL_ACTIVE = threading.Event()


def _main_thread_id() -> int:
    return int(threading.main_thread().ident or 0)


def _set_interrupt() -> None:
    """在主机线程注入 ``_Interrupt``。

    不用 ``sys.settrace``：trace 会让 asyncio / 桥调用慢一个数量级。异步异常在
    普通循环里会被 ``_run_cell`` 接住；裸 ``while True: pass`` 偶尔会穿透内层
    ``except``，由主循环的 ``except BaseException`` 兜底。
    """
    tid = _main_thread_id()
    if tid:
        ctypes.pythonapi.PyThreadState_SetAsyncExc(
            ctypes.c_ulong(tid), ctypes.py_object(_Interrupt)
        )


def _clear_interrupt() -> None:
    tid = _main_thread_id()
    if tid:
        ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(tid), None)


def _send(sock: socket.socket, payload: dict) -> None:
    data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    sock.sendall(data)


def _recv_loop(sock: socket.socket, frames: "queue.Queue[dict]") -> None:
    reader = sock.makefile("r", encoding="utf-8", newline="\n")
    try:
        for line in reader:
            line = line.strip()
            if not line:
                continue
            try:
                frame = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(frame, dict):
                if frame.get("type") == "interrupt":
                    if _CELL_ACTIVE.is_set():
                        _set_interrupt()
                else:
                    frames.put(frame)
    except (OSError, ValueError):
        pass
    finally:
        frames.put({"type": "eof"})


def _compile_cell(code: str):
    flags = ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
    tree = ast.parse(code, "<execute>", "exec")
    if not tree.body:
        return None
    last = tree.body[-1]
    if isinstance(last, ast.Expr):
        expr = ast.Expression(last.value)
        return (
            "expr",
            compile(expr, "<execute>", "eval", flags=flags),
            compile(
                ast.Module(body=tree.body[:-1], type_ignores=[]),
                "<execute>",
                "exec",
                flags=flags,
            ),
        )
    return (
        "exec",
        compile(tree, "<execute>", "exec", flags=flags),
        None,
    )


def _run_awaitable(loop: asyncio.AbstractEventLoop, value):
    if inspect.isawaitable(value):
        return loop.run_until_complete(value)
    return value


def _run_cell(code: str, cwd: str | None, env: dict, loop: asyncio.AbstractEventLoop, ns: dict) -> tuple[str, int]:
    if env:
        os.environ.update({str(k): str(v) for k, v in env.items()})
    if cwd:
        os.chdir(cwd)
        if cwd not in sys.path:
            sys.path.insert(0, cwd)

    compiled = _compile_cell(code)
    if compiled is None:
        return "ok", 0
    mode, code_obj, body_obj = compiled
    _clear_interrupt()
    try:
        if body_obj is not None:
            body_value = eval(body_obj, ns)
            _run_awaitable(loop, body_value)
        value = eval(code_obj, ns)
        value = _run_awaitable(loop, value)
        if mode == "expr" and value is not None:
            print(repr(value))
    except (_Interrupt, KeyboardInterrupt):
        return "interrupted", 130
    except SystemExit as exc:
        traceback.print_exc(file=sys.stderr)
        return "error", int(exc.code) if isinstance(exc.code, int) else 1
    except BaseException:  # noqa: BLE001 - 用户代码的任何异常都不能杀内核
        traceback.print_exc(file=sys.stderr)
        return "error", 1
    finally:
        try:
            sys.stdout.flush()
        except Exception:
            pass
        try:
            sys.stderr.flush()
        except Exception:
            pass
    return "ok", 0


def _install_bridge(ns: dict):
    """把 ``liorium_bridge`` 的同步代理包成 async 代理注入命名空间。

    同步 HTTP 调用放线程里执行，避免阻塞内核事件循环；模块缺失（例如独立单测）时
    不注入，用户代码会得到 NameError（而不是一个静默失败的空对象）。

    2026-12-04：额外注入能力包模块代理（``agile`` / ``equeue``）与通用
    ``modules`` 命名空间。代理是**惰性**的（每次访问才发 RPC），因此 execute 启动后
    再注册的模块同样可用；返回的 refresh 在每个 cell 前同步顶层名字（best effort）。
    """
    try:
        import liorium_bridge as bridge  # type: ignore[import-not-found]
    except Exception:
        return None

    class _AsyncProxy:
        def __init__(self, target):
            self._target = target

        def __getattr__(self, name):
            fn = getattr(self._target, name)

            async def call(*args, **kwargs):
                return await asyncio.to_thread(fn, *args, **kwargs)

            return call

    class _ModuleProxy:
        def __init__(self, name: str):
            self._name = str(name)

        def __getattr__(self, method: str):
            if method.startswith("_"):
                raise AttributeError(method)

            async def call(*args, **kwargs):
                return await asyncio.to_thread(
                    bridge.module_call, self._name, method, args, kwargs
                )

            return call

        def __repr__(self) -> str:
            return f"<agile-module {self._name!r}>"

    class _ModulesProxy:
        async def names(self) -> list[str]:
            """当前已注册的能力包模块名（如 agile / equeue / stream / araya）。"""
            try:
                return [str(name) for name in await asyncio.to_thread(bridge.module_names)]
            except Exception:
                return []

        def __getattr__(self, name: str):
            if name.startswith("_"):
                raise AttributeError(name)
            return _ModuleProxy(name)

        def __getitem__(self, name: str):
            return _ModuleProxy(name)

        def __contains__(self, name: str) -> bool:
            try:
                return str(name) in bridge.module_names()
            except Exception:
                return False

    class _ToolMMOutputProxy:
        """本次 cell 的媒体收集器：put / putFile 后并入 execute 的多模态结果。"""

        def __init__(self, target):
            self._target = target
            self._refs: list[dict[str, str]] = []

        def reset(self) -> None:
            self._refs.clear()

        @property
        def refs(self) -> tuple[dict[str, str], ...]:
            return tuple(dict(item) for item in self._refs)

        def _record(self, result):
            if not isinstance(result, dict):
                return
            uri = str(result.get("uri") or "")
            kind = str(result.get("kind") or "")
            if uri and kind:
                self._refs.append({"kind": kind, "uri": uri})

        async def put(self, data_base64: str, *, mime: str = ""):
            try:
                raw = _decode_mm_base64(data_base64)
            except ValueError as exc:
                raise bridge.BridgeError("bad_request", str(exc)) from None
            staging = os.environ.get("LIORIUM_BRIDGE_STAGING", "")
            if not staging or not os.path.isdir(staging):
                raise RuntimeError("LIORIUM_BRIDGE_STAGING 不可用，无法暂存媒体")
            fd, temp_name = tempfile.mkstemp(prefix="mm-", suffix=".bin", dir=staging)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(raw)
                result = await asyncio.to_thread(
                    self._target.put_media, temp_name, mime=mime, cleanup=True
                )
            finally:
                try:
                    os.unlink(temp_name)
                except FileNotFoundError:
                    pass
                except OSError:
                    pass
            self._record(result)
            return result

        async def putFile(self, path: str, *, mime: str = ""):
            target = Path(path).expanduser().resolve()
            result = await asyncio.to_thread(
                self._target.put_media, str(target), mime=mime, cleanup=False
            )
            self._record(result)
            return result

    ns["tool"] = _AsyncProxy(bridge.tool)
    ns["vfs"] = _AsyncProxy(bridge.vfs)
    ns["harness"] = _AsyncProxy(bridge.harness)
    ns["artifacts"] = _AsyncProxy(bridge.artifacts)
    ns["toolMMOutput"] = _ToolMMOutputProxy(bridge.artifacts)
    ns["BridgeError"] = bridge.BridgeError
    ns["modules"] = _ModulesProxy()

    _BUILTIN = {
        "tool",
        "vfs",
        "harness",
        "artifacts",
        "toolMMOutput",
        "BridgeError",
        "modules",
    }

    def refresh() -> None:
        """把当前注册的模块名注入顶层（已有的用户变量不覆盖）。"""
        try:
            names = bridge.module_names()
        except Exception:
            return
        for name in names:
            if name in _BUILTIN or name in ns:
                continue
            ns[name] = _ModuleProxy(name)

    refresh()
    return refresh


def main() -> int:
    port = int(os.environ.get("LIORIUM_KERNEL_PORT", "0"))
    token = os.environ.get("LIORIUM_KERNEL_TOKEN", "")
    if not port or not token:
        print("liorium kernel: missing LIORIUM_KERNEL_PORT/TOKEN", file=sys.stderr)
        return 2
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=15)
    except OSError as exc:
        print(f"liorium kernel: connect failed: {exc}", file=sys.stderr)
        return 2
    sock.settimeout(None)
    try:
        _send(sock, {"type": "hello", "token": token})
        _send(sock, {"type": "ready", "pid": os.getpid()})
    except OSError as exc:
        print(f"liorium kernel: handshake failed: {exc}", file=sys.stderr)
        return 2

    # 前台内核的 stdin 是 EOF/NUL；job 模式保留管道给用户代码 input()。
    if os.environ.get("LIORIUM_PYTHON_KEEP_STDIN") != "1":
        try:
            devnull = os.open(os.devnull, os.O_RDONLY)
            os.dup2(devnull, 0)
            os.close(devnull)
        except OSError:
            pass

    frames: "queue.Queue[dict]" = queue.Queue()
    threading.Thread(target=_recv_loop, args=(sock, frames), daemon=True).start()

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    ns: dict = {"__name__": "__main__", "__builtins__": builtins}
    refresh_modules = _install_bridge(ns)
    try:
        while True:
            try:
                frame = frames.get()
            except (_Interrupt, KeyboardInterrupt):
                continue
            kind = frame.get("type")
            if kind == "exit" or kind == "eof":
                break
            if kind == "interrupt":
                if _CELL_ACTIVE.is_set():
                    _set_interrupt()
                continue
            if kind != "cell":
                continue
            if refresh_modules is not None:
                # execute 启动后新注册的能力包模块也要在顶层可见（惰性代理，代价一次 RPC）。
                refresh_modules()
            cell_id = frame.get("id")
            tool_mm = ns.get("toolMMOutput")
            reset_tool_mm = getattr(tool_mm, "reset", None)
            if callable(reset_tool_mm):
                reset_tool_mm()
            _CELL_ACTIVE.set()
            try:
                _send(sock, {"type": "started", "id": cell_id})
                status, exit_code = _run_cell(
                    str(frame.get("code") or ""),
                    frame.get("cwd") or None,
                    dict(frame.get("env") or {}),
                    loop,
                    ns,
                )
            except _Interrupt:
                status, exit_code = "interrupted", 130
            except KeyboardInterrupt:
                status, exit_code = "interrupted", 130
            except BaseException:  # noqa: BLE001 - 内核自身错误也要回包
                traceback.print_exc(file=sys.stderr)
                status, exit_code = "error", 1
            finally:
                _CELL_ACTIVE.clear()
                _clear_interrupt()
            refs = [dict(item) for item in (getattr(tool_mm, "refs", ()) or ())]
            try:
                _send(
                    sock,
                    {
                        "type": "done",
                        "id": cell_id,
                        "status": status,
                        "exit_code": exit_code,
                        "tool_mm_refs": refs,
                    },
                )
            except OSError:
                break
    finally:
        try:
            sock.close()
        except OSError:
            pass
        try:
            loop.close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
