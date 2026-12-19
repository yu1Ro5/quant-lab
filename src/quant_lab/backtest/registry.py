"""安全な明示的レジストリ。新戦略はここへ登録しEngineを変更しない。"""

from collections.abc import Callable
from typing import Any, Generic, TypeVar

from quant_lab._validation import ConfigError
from quant_lab.strategies.entry import EntryStrategy, Orb

from .strategies import FixedShares, FixedStop
from .strategies.entry.sma_cross import SmaCross
from .strategies.exit import ExitStrategy
from .strategies.exit.time_exit import TimeExit
from .strategies.exit.trailing_stop import TrailingStop
from .strategies.sizing import SizingStrategy

T = TypeVar("T")


class Registry(Generic[T]):
    def __init__(self) -> None:
        self.factories: dict[str, Callable[..., T]] = {}

    def register(self, name: str, factory: Callable[..., T]) -> None:
        if name in self.factories:
            raise ConfigError(f"strategy登録名が重複しています: {name}")
        self.factories[name] = factory

    def create(self, name: str, params: dict[str, Any]) -> T:
        if name not in self.factories:
            raise ConfigError(f"未知のstrategy: {name}; 候補={sorted(self.factories)}")
        try:
            return self.factories[name](**params)
        except (TypeError, ValueError) as error:
            raise ConfigError(f"{name}.params: {error}") from error


ENTRY: Registry[EntryStrategy] = Registry()
EXIT: Registry[ExitStrategy] = Registry()
SIZING: Registry[SizingStrategy] = Registry()
ENTRY.register("orb", Orb)
ENTRY.register("sma_cross", SmaCross)
EXIT.register("fixed_stop", FixedStop)
EXIT.register("trailing_stop", TrailingStop)
EXIT.register("time_exit", TimeExit)
SIZING.register("fixed_shares", FixedShares)
