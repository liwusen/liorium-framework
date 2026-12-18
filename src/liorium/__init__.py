"""Liorium：可嵌入的 LLM Agent 框架。

一个发行版（``pip install liorium``）内含全部模块：

- ``liorium.core`` —— 类型 / URI / 指纹 / 日志（代码层面零第三方依赖）
- ``liorium.vfs`` —— 虚拟文件系统（挂载树 / 读写锁，代码层面零第三方依赖）
- ``liorium.realm_base`` —— realm 契约与写作 API（``BaseRealm`` / ``@realm_tool``）
- ``liorium.core_tool`` / ``liorium.core_tool_realm`` —— 六个核心工具与其 realm 外壳
- ``liorium.agent`` —— Agent 运行时（turn loop / scheduler / middlewares / realms）
- ``liorium.memory`` / ``liorium.skills`` / ``liorium.mcp`` / ``liorium.todo_realm`` / ``liorium.trigger_realm`` —— 能力包
- ``liorium.nimble`` —— 灵动窗口（HTTP 前端 + realm + Quick Tunnel）
- ``liorium.provider`` —— LLM provider 管理（schema / 四种 API 格式 / models.dev）
- ``liorium.cli`` —— 命令行 Agent（``liorium-cli`` 入口）
- ``liorium.frontend`` / ``liorium.frontend_wechat`` —— 外部通道附件（微信 iLink Bot）
- ``liorium.pool`` / ``liorium.gateway`` —— Agent 池（森林）与 ``liorium-gateway`` 入口
  （gateway 自 0.4 起是 FastAPI/uvicorn 宿主，前端子应用运行期挂到 ``/f``）
- ``liorium.processor`` —— 子进程计算框架（``Processor`` / worker / lease；无内置 Processor）
- ``liorium.speech`` —— TTS/ASR 统一接口、GPT-SoVITS 管理与 ``liorium-speech`` 入口
- ``liorium.avatar_interact`` —— Live2D 表演 realm + VAD Processor + live 页面
  （``liorium-avatar`` 入口）

依赖分档（只有第三方库才需要选装）：

- 基础安装：``pip install liorium`` —— langchain / langgraph / pydantic / httpx /
  fastapi / uvicorn / psutil（后四个服务 gateway、子进程框架与 live 页面）
- 全量能力：``pip install "liorium[all]"`` —— 再加 MCP / 向量记忆 / 三家 provider 适配 /
  图片 / 语音（不含 torch）
- 单项：``[mcp]`` / ``[vector]`` / ``[openai]`` / ``[anthropic]`` / ``[google]`` /
  ``[images]`` / ``[speech]`` / ``[avatar]`` / ``[vad]``（silero-vad 要 torch）

``core`` 与 ``vfs`` 的**代码**仍然零第三方依赖（有架构守卫测试钉着），
所以只想要 URI / VFS 时也可以把这两个目录单独 vendored 走。
"""

from __future__ import annotations

__version__ = "1.0.0-rc.1"

__all__ = ["__version__"]
