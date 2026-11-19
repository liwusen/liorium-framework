"""``liorium.core.log.configure``：接管命名空间，别把框架日志漏进宿主输出。"""

from __future__ import annotations

import logging

import pytest

from liorium.core.log import configure, get_logger


def _reset_liorium_logger() -> None:
    logger = logging.getLogger("liorium")
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
    logger.setLevel(logging.NOTSET)
    logger.propagate = True


@pytest.fixture(autouse=True)
def pristine_logger():
    """每个用例**前后**都把 ``liorium`` logger 恢复成出厂状态（不残留 handler）。

    只清 teardown 不够：别的测试模块可能挂了非 ``configure`` 的 handler（例如 pytest
    的 ``LogCaptureHandler``），``configure`` 会"尊重宿主"而不添加自己的 stderr handler，
    于是本文件的断言读到空输出。
    """
    _reset_liorium_logger()
    yield
    _reset_liorium_logger()


class _Collector(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D102 - 库里极小
        self.messages.append(record.getMessage())


def _with_root_handler() -> tuple[logging.Handler, logging.Logger]:
    """模拟宿主：root 开了 INFO 并挂了 handler。"""
    root = logging.getLogger()
    collector = _Collector()
    root.addHandler(collector)
    root.setLevel(logging.INFO)
    return collector, root


def test_configure_does_not_propagate_to_host_root(capsys) -> None:
    collector, root = _with_root_handler()
    try:
        configure("WARNING")
        logger = get_logger("agent")
        logger.info("info 不该出现")
        logger.warning("warning 该出现")
    finally:
        root.removeHandler(collector)
        root.setLevel(logging.WARNING)

    # 宿主的 root handler 一条都不该收到（propagate=False + 自己的级别）
    assert collector.messages == []
    err = capsys.readouterr().err
    assert "warning 该出现" in err
    assert "info 不该出现" not in err


def test_configure_reapplies_level_without_duplicate_handlers(capsys) -> None:
    configure("WARNING")
    configure("INFO")  # 第二次配置只改级别，不该出现两份 handler
    get_logger("demo").info("一次就好")

    err = capsys.readouterr().err
    assert err.count("一次就好") == 1
    logger = logging.getLogger("liorium")
    assert logger.level == logging.INFO
    assert logger.propagate is False
    assert len(logger.handlers) == 1


def test_configure_reads_env_level(monkeypatch) -> None:
    monkeypatch.setenv("LIORIUM_LOG_LEVEL", "ERROR")
    configure()
    assert logging.getLogger("liorium").level == logging.ERROR


def test_configure_off_silences_everything(capsys) -> None:
    configure(logging.CRITICAL + 10)
    get_logger("quiet").critical("连 critical 也不打印")
    assert "连 critical 也不打印" not in capsys.readouterr().err
