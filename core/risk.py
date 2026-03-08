import logging

from config import Config
from core.portfolio import Portfolio

logger = logging.getLogger(__name__)


class RiskManager:
    """Enforces daily loss limits, consecutive loss stops, and position limits."""

    def __init__(self, portfolio: Portfolio):
        self.portfolio = portfolio
        self._halted = False
        self._halt_reason = ""

    @property
    def is_halted(self) -> bool:
        return self._halted

    @property
    def halt_reason(self) -> str:
        return self._halt_reason

    def check(self) -> bool:
        """Check risk limits. Returns True if trading is allowed."""
        if self._halted:
            return False

        # Daily loss limit
        if self.portfolio.starting_bankroll > 0:
            loss_pct = abs(min(0, self.portfolio.daily_pnl)) / self.portfolio.starting_bankroll * 100
            if loss_pct >= Config.MAX_DAILY_LOSS_PCT:
                self._halt(f"Daily loss limit: {loss_pct:.1f}% >= {Config.MAX_DAILY_LOSS_PCT}%")
                return False

        # Consecutive losses
        if self.portfolio.consecutive_losses >= Config.MAX_CONSECUTIVE_LOSSES:
            self._halt(f"Consecutive losses: {self.portfolio.consecutive_losses}")
            return False

        # Insufficient bankroll
        if self.portfolio.current_bankroll < Config.SPLIT_AMOUNT * 0.5:
            self._halt(f"Low bankroll: ${self.portfolio.current_bankroll:.2f}")
            return False

        return True

    def _halt(self, reason: str):
        self._halted = True
        self._halt_reason = reason
        logger.warning(f"RISK HALT: {reason}")

    def reset(self):
        self._halted = False
        self._halt_reason = ""

    def get_adjusted_split_amount(self) -> float:
        return min(Config.SPLIT_AMOUNT, self.portfolio.current_bankroll * 0.95)
