"""バックテスト設定を共通のセッション生成に渡す。"""

import pandas as pd

from quant_lab.market_data.data import DataValidationError as DataValidationError
from quant_lab.market_data.data import validate_data as validate_data
from quant_lab.market_data.models import Bar as Bar
from quant_lab.market_data.models import PreparedData
from quant_lab.market_data.models import Session as Session
from quant_lab.market_data.sessions import prepare_sessions as _prepare_sessions

from .config import ExperimentConfig


def prepare_sessions(data: pd.DataFrame, config: ExperimentConfig) -> PreparedData:
    return _prepare_sessions(
        data,
        timezone=config.data.timezone,
        bar_timestamp=config.data.bar_timestamp,
        start=config.start,
        end=config.end,
    )
