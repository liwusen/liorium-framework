"""``UsageLedger``：累计、原子落盘、损坏容错与重置。"""

from __future__ import annotations

import json
from pathlib import Path

from liorium.agent.runtime.usage import Usage
from liorium.agent.runtime.usage_ledger import UsageLedger


def _usage(
    *,
    input_tokens: int = 100,
    output_tokens: int = 20,
    cache_read: int = 40,
    cache_creation: int = 10,
    reasoning: int = 5,
    total: int = 120,
    context: int = 120,
) -> Usage:
    return Usage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        cache_creation_tokens=cache_creation,
        reasoning_tokens=reasoning,
        total_tokens=total,
        context_tokens=context,
    )


async def test_usage_totals_accumulate_and_persist(tmp_path: Path) -> None:
    path = tmp_path / "usage.json"
    ledger = UsageLedger(path)
    ledger.record(_usage(context=120))
    ledger.record(
        _usage(input_tokens=200, output_tokens=30, total=230, context=230)
    )

    assert ledger.totals.calls == 2
    assert ledger.totals.input_tokens == 300
    assert ledger.totals.output_tokens == 50
    assert ledger.totals.cache_read_tokens == 80
    assert ledger.totals.cache_creation_tokens == 20
    assert ledger.totals.reasoning_tokens == 10
    assert ledger.totals.total_tokens == 350
    assert ledger.totals.context_tokens == 230
    assert ledger.totals.updated_at

    await ledger.flush()
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["version"] == 1
    assert raw["calls"] == 2

    restored = UsageLedger(path)
    assert restored.totals == ledger.totals


async def test_zero_usage_is_ignored(tmp_path: Path) -> None:
    ledger = UsageLedger(tmp_path / "usage.json")
    ledger.record(None)
    ledger.record(Usage())
    assert ledger.totals.calls == 0
    await ledger.flush()
    assert not (tmp_path / "usage.json").exists()


async def test_corrupt_file_falls_back_to_empty(tmp_path: Path) -> None:
    path = tmp_path / "usage.json"
    path.write_text("{not json", encoding="utf-8")
    ledger = UsageLedger(path)
    assert ledger.totals.calls == 0

    ledger.record(_usage())
    await ledger.flush()
    assert UsageLedger(path).totals.calls == 1


async def test_unknown_version_falls_back_to_empty(tmp_path: Path) -> None:
    path = tmp_path / "usage.json"
    path.write_text(json.dumps({"version": 99, "calls": 7}), encoding="utf-8")
    assert UsageLedger(path).totals.calls == 0


async def test_reset_clears_and_persists(tmp_path: Path) -> None:
    path = tmp_path / "usage.json"
    ledger = UsageLedger(path)
    ledger.record(_usage())
    await ledger.flush()

    await ledger.reset()
    assert ledger.totals.calls == 0
    assert ledger.totals.total_tokens == 0
    assert ledger.totals.updated_at
    assert UsageLedger(path).totals.calls == 0


async def test_context_stale_survives_restart_and_clears_on_record(
    tmp_path: Path,
) -> None:
    path = tmp_path / "usage.json"
    ledger = UsageLedger(path)
    ledger.record(_usage())
    ledger.mark_context_stale()
    await ledger.flush()
    assert UsageLedger(path).context_stale is True

    ledger.record(_usage(context=200))
    assert ledger.context_stale is False
    await ledger.flush()
    assert UsageLedger(path).context_stale is False
