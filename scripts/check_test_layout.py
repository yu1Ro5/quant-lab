import sys
from collections import defaultdict
from pathlib import Path

LAYOUT_EXCEPTIONS = {
    "tests/backtest/test_data.py": "共通の market_data/data.py に移設された Parquet 読み込み・OHLCV 検証の既存テスト。",
    "tests/backtest/test_entry.py": "backtest のセッション準備と strategies/entry/orb.py の寄り付き判定を組み合わせて検証。",
    "tests/backtest/test_exit.py": "固定・追尾・時間の各決済戦略とエンジン連携をまとめて検証。",
    "tests/backtest/test_experiment_config.py": "backtest/config.py の実験 YAML 検証を別名で置いた既存テスト。",
    "tests/backtest/test_experiment_e2e.py": "YAML を使った CLI 起動から取引・成果物の出力と再現性までを検証。",
    "tests/backtest/test_experiment_metrics.py": "backtest/metrics.py の実験集計を別名で置いた既存テスト。",
    "tests/backtest/test_orb_timing.py": "ORB とエンジンを通じて確定足の判定時刻・次足での約定を検証。",
    "tests/backtest/test_quality_gate.py": "品質レビュー・診断モード・実験実行・CLI の連携を検証。",
    "tests/backtest/test_sample_data.py": "scripts/generate_backtest_parquet.py がサンプル Parquet を再現することを検証。",
    "tests/backtest/test_sizing.py": "backtest/strategies/sizing/fixed_shares.py の固定株数を別名で検証。",
    "tests/live/test_signal_probe.py": "scripts/verify_signal_service.py と受信・足生成・戦略判定を人工約定で検証。",
    "tests/market_data/test_verify_market_data_store.py": "scripts/verify_market_data_store.py の実行結果と確定足の照合条件を検証。",
}


def check_test_layout(root: Path) -> list[str]:
    source_root = root / "src/quant_lab"
    expected_by_name: dict[str, set[str]] = defaultdict(set)
    for source in source_root.rglob("*.py"):
        relative = source.relative_to(source_root)
        test_name = f"test_{relative.name}"
        expected_by_name[test_name].add((Path("tests") / relative.with_name(test_name)).as_posix())

    errors = []
    used_exceptions = set()
    test_packages: set[Path] = set()
    for test in sorted((root / "tests").rglob("test*.py")):
        if not test.is_file():
            continue
        relative_test = test.relative_to(root)
        test_path = relative_test.as_posix()
        test_packages.update(relative_test.parents[:-1])

        expected = expected_by_name.get(test.name, set())
        if test_path in expected:
            continue
        if test_path in LAYOUT_EXCEPTIONS:
            used_exceptions.add(test_path)
        elif expected:
            errors.append(f"{test_path}: expected {' or '.join(sorted(expected))}")
        else:
            errors.append(
                f"{test_path}: no matching module under src/quant_lab. "
                "Use the corresponding module name and path, or document the reason "
                "in LAYOUT_EXCEPTIONS in scripts/check_test_layout.py."
            )

    for package in sorted(test_packages):
        init = package / "__init__.py"
        if not (root / init).is_file():
            errors.append(f"{init.as_posix()}: required for unittest discovery")
    for unused in sorted(LAYOUT_EXCEPTIONS.keys() - used_exceptions):
        errors.append(f"{unused}: remove unused entry from LAYOUT_EXCEPTIONS")
    return errors


if __name__ == "__main__":
    errors = check_test_layout(Path(__file__).resolve().parents[1])
    if errors:
        print("\n".join(errors), file=sys.stderr)
        sys.exit(1)
    print("Test layout check passed.")
