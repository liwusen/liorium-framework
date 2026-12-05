"""包导入的惰性，以及 worker 子进程在源码布局下的自举。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from liorium.processor.manager import WORKER_SCRIPT

PKG_SRC = Path(__file__).resolve().parents[1] / "src"


def test_import_does_not_pull_manager_or_psutil() -> None:
    """``import liorium.processor`` 不发懒加载：worker 子进程不该被 manager 拖起来。"""
    code = (
        f"import sys; sys.path.insert(0, {str(PKG_SRC)!r});"
        "import liorium.processor as p;"
        "assert 'psutil' not in sys.modules, 'import 拉起了 psutil';"
        "assert 'liorium.processor.manager' not in sys.modules, 'import 拉起了 manager';"
        "assert p.Processor.__name__ == 'Processor';"
        "from liorium.processor import ProcessorManager;"
        "print(ProcessorManager.__name__)"
    )
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(PKG_SRC),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ProcessorManager"


def test_lazy_names_all_resolve() -> None:
    import liorium.processor as package

    for name in package.__all__:
        assert getattr(package, name) is not None


def test_worker_script_imports_package_from_source_layout(tmp_path) -> None:
    """``python -S worker.py`` 没有 site-packages：只能靠 worker.py 自己的 sys.path 自举。

    worker 子进程的真实启动路径就是「脚本 + 自带包根」，这里用 ``-S`` 把安装布局排除掉，
    确保源码布局（``packages/liorium-processor/src``）能 import 到 ``liorium.processor``。
    """
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    proc = subprocess.run(
        [sys.executable, "-S", str(WORKER_SCRIPT), "--help"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "--registry-module" in proc.stdout
    assert "--parent-pid" in proc.stdout
