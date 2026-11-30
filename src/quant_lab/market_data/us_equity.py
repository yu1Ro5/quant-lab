"""米国株の日足保存と立会時刻の共通処理。"""

from __future__ import annotations

import json
import os
import shutil
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import mkdtemp
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

NY = ZoneInfo("America/New_York")


VALUES = ["open", "high", "low", "close", "volume"]


class DailyError(ValueError):
    """設定・通信・品質検証の失敗。"""


def completed_end(requested: date, now: datetime | None = None,
                  close_hour: int = 16) -> date:
    """東部時間の立会終了前は当日を除外する。"""
    current = (now or datetime.now(timezone.utc)).astimezone(NY)
    last = current.date() if current.hour >= close_hour else current.date() - timedelta(days=1)
    return min(requested, last)


def save(data: pd.DataFrame, base: Path, metadata: dict[str, Any]) -> dict[str, str]:
    base.parent.mkdir(parents=True, exist_ok=True)
    paths = {kind: str(Path(str(base) + suffix)) for kind, suffix in
             [("csv", ".csv"), ("parquet", ".parquet"),
              ("metadata", "_metadata.json")]}
    metadata = {**metadata, "count": len(data), "first_date": data.date.iloc[0],
                "last_date": data.date.iloc[-1]}
    # 同じファイルシステムで全出力と旧版のコピーを準備してから置換する。
    staging = Path(mkdtemp(prefix=f".{base.name}-", dir=base.parent))
    backups: dict[str, Path] = {}
    replaced: list[str] = []
    keep_recovery = False
    try:
        data[["date", *VALUES]].to_csv(staging / "csv", index=False, encoding="utf-8")
        data.to_parquet(staging / "parquet", index=False)
        (staging / "metadata").write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        for kind, target in paths.items():
            if Path(target).exists():
                backup = staging / f"previous-{kind}"
                shutil.copy2(target, backup)
                backups[kind] = backup
        for kind, target in paths.items():
            os.replace(staging / kind, target)
            replaced.append(kind)
    except BaseException as error:
        failed = []
        for kind in reversed(replaced):
            try:
                if kind in backups:
                    os.replace(backups[kind], paths[kind])
                else:
                    Path(paths[kind]).unlink()
            except OSError:
                failed.append(paths[kind])
        if failed:
            keep_recovery = True
            raise DailyError(
                f"保存失敗後の復元に失敗しました: {failed}。旧版の退避先: {staging}"
            ) from error
        raise
    finally:
        if not keep_recovery:
            shutil.rmtree(staging)
    return paths
