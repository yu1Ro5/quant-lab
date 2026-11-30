"""エントリー判定の戻り値。"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class EntrySignal:
    details: dict[str, float] = field(default_factory=dict)
