import json
import logging
import os
import time
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


@dataclass
class WindowResult:
    market_id: str
    asset: str
    timeframe: int
    start_time: float
    end_time: float
    strike_price: float
    outcome: str
    split_amount: float
    sells_proceeds: float
    buys_cost: float
    merge_recovered: float
    redeem_value: float
    pnl: float
    num_sells: int
    num_buys: int


@dataclass
class Portfolio:
    """Tracks overall portfolio, daily P&L, and statistics."""

    starting_bankroll: float = 0
    current_bankroll: float = 0
    daily_pnl: float = 0
    total_pnl: float = 0
    windows_traded: int = 0
    windows_won: int = 0
    consecutive_losses: int = 0
    daily_results: list[WindowResult] = field(default_factory=list)
    start_time: float = field(default_factory=time.time)

    def initialize(self, bankroll: float):
        self.starting_bankroll = bankroll
        self.current_bankroll = bankroll

    def record_window(self, result: WindowResult):
        self.daily_results.append(result)
        self.windows_traded += 1
        self.daily_pnl += result.pnl
        self.total_pnl += result.pnl
        self.current_bankroll += result.pnl
        if result.pnl > 0:
            self.windows_won += 1
            self.consecutive_losses = 0
        elif result.pnl < 0:
            self.consecutive_losses += 1

    @property
    def win_rate(self) -> float:
        if self.windows_traded == 0:
            return 0.0
        return self.windows_won / self.windows_traded

    @property
    def daily_pnl_pct(self) -> float:
        if self.starting_bankroll == 0:
            return 0.0
        return (self.daily_pnl / self.starting_bankroll) * 100

    @property
    def avg_pnl_per_window(self) -> float:
        if self.windows_traded == 0:
            return 0.0
        return self.daily_pnl / self.windows_traded

    @property
    def uptime_seconds(self) -> float:
        return time.time() - self.start_time

    def reset_daily(self):
        self.daily_pnl = 0
        self.windows_traded = 0
        self.windows_won = 0
        self.consecutive_losses = 0
        self.daily_results.clear()
        self.starting_bankroll = self.current_bankroll

    def save_results(self, filepath: str = "logs/trades.json"):
        try:
            os.makedirs(os.path.dirname(filepath), exist_ok=True)
            results = []
            for r in self.daily_results:
                results.append({
                    "market_id": r.market_id, "asset": r.asset,
                    "timeframe": r.timeframe, "start_time": r.start_time,
                    "end_time": r.end_time, "strike_price": r.strike_price,
                    "outcome": r.outcome, "split_amount": r.split_amount,
                    "sells_proceeds": r.sells_proceeds, "buys_cost": r.buys_cost,
                    "merge_recovered": r.merge_recovered, "redeem_value": r.redeem_value,
                    "pnl": r.pnl, "num_sells": r.num_sells, "num_buys": r.num_buys,
                })
            with open(filepath, "w") as f:
                json.dump(results, f, indent=2)
        except Exception as e:
            logger.error(f"Failed to save results: {e}")
