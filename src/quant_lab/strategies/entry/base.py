"""entry戦略の差し替えインターフェース。"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from quant_lab.market_data.models import Bar, Session

from .models import EntrySignal


class EntryStrategy(Protocol):
    def on_close(
        self, history: tuple[Bar, ...], session: Session
    ) -> EntrySignal | None:
        """確定済みの当日履歴だけから次足成行シグナルを返す。

        session.barsは空。未来足や次足価格は参照できない。
        """
        ...


@dataclass(frozen=True)
class EntrySkip:
    """A strategy decision withheld because required inputs are missing."""

    reason: str


type EntryDecision = EntrySignal | EntrySkip | None
type EntryEvaluator = Callable[[tuple[Bar, ...], Session], EntryDecision]
