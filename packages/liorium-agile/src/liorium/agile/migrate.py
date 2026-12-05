"""迁移工具：把 faust 的 ``agile-modules`` 显式复制进一个 Agent 的 inbox。

```bash
python -m liorium.agile.migrate \\
  --source ~/.faustbot \\
  --agent-inbox <inbox_dir>
```

复制内容（不隐式扫描、不在启动时自动执行）：

- ``agile-modules/{name}.py`` → ``<inbox>/agile/modules/{name}.py``
- ``agile-modules/{name}.py.disabled`` → 同名 disabled 标记（保持禁用）
- ``plugin_data/agile-engine/{name}.json`` → ``<inbox>/agile/storage/{name}.json``
- ``agile-modules/{name}.limit`` → ``<inbox>/agile/limits/{name}.limit``

单个坏模块不阻塞其它模块：这里只做文件级复制，模块语法在执行期加载时单独报错。
"""

from __future__ import annotations

import argparse
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

MODULES_DIR = "agile-modules"
STORAGE_DIR = Path("plugin_data") / "agile-engine"


@dataclass
class MigrationReport:
    copied: list[tuple[str, str]] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.missing

    def lines(self) -> list[str]:
        out = [f"copied: {len(self.copied)}", f"skipped: {len(self.skipped)}"]
        for src, dst in self.copied:
            out.append(f"  + {src} -> {dst}")
        for src, dst in self.skipped:
            out.append(f"  = {src} (已存在，未覆盖) -> {dst}")
        for item in self.missing:
            out.append(f"  ! 缺少: {item}")
        return out


def migrate(
    source: Path | str,
    agent_inbox: Path | str,
    *,
    force: bool = False,
    dry_run: bool = False,
) -> MigrationReport:
    """执行一次迁移；返回逐文件报告（不抛错，缺源目录记进 ``missing``）。"""
    src_root = Path(source).expanduser()
    dst_root = Path(agent_inbox).expanduser() / "agile"
    report = MigrationReport()
    modules_src = src_root / MODULES_DIR
    storage_src = src_root / STORAGE_DIR
    if not modules_src.is_dir():
        report.missing.append(str(modules_src))
        return report
    if not storage_src.is_dir():
        report.missing.append(str(storage_src))

    pairs: list[tuple[Path, Path]] = []
    for item in sorted(modules_src.iterdir()):
        if not item.is_file():
            continue
        if item.name.endswith(".py") or item.name.endswith(".py.disabled"):
            pairs.append((item, dst_root / "modules" / item.name))
        elif item.suffix == ".limit":
            pairs.append((item, dst_root / "limits" / item.name))
    if storage_src.is_dir():
        for item in sorted(storage_src.iterdir()):
            if item.is_file() and item.suffix == ".json":
                pairs.append((item, dst_root / "storage" / item.name))

    for src, dst in pairs:
        if dst.exists() and not force:
            report.skipped.append((str(src), str(dst)))
            continue
        if not dry_run:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        report.copied.append((str(src), str(dst)))
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m liorium.agile.migrate",
        description="把 faust 的 agile-modules / storage / limit 复制到指定 Agent inbox",
    )
    parser.add_argument("--source", required=True, help="faust 配置根目录（如 ~/.faustbot）")
    parser.add_argument("--agent-inbox", required=True, help="目标 Agent 的 inbox_dir")
    parser.add_argument("--force", action="store_true", help="覆盖目标已存在的同名文件")
    parser.add_argument("--dry-run", action="store_true", help="只打印计划，不写文件")
    args = parser.parse_args(argv)

    report = migrate(
        args.source,
        args.agent_inbox,
        force=bool(args.force),
        dry_run=bool(args.dry_run),
    )
    for line in report.lines():
        print(line)
    return 0 if report.ok else 1


if __name__ == "__main__":  # pragma: no cover - CLI 入口
    raise SystemExit(main())


__all__ = ["MODULES_DIR", "MigrationReport", "STORAGE_DIR", "main", "migrate"]
