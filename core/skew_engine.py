import math
import logging
from typing import Optional

from config import Config

logger = logging.getLogger(__name__)


class SkewEngine:
    """Computes directional signal from Binance price vs strike price."""

    def __init__(self):
        self.k = Config.SKEW_SENSITIVITY

    def compute_signal(self, binance_price: float, strike_price: float) -> float:
        """Raw signal: fractional distance from strike."""
        if strike_price <= 0:
            return 0.0
        return (binance_price - strike_price) / strike_price

    def compute_skew(self, binance_price: float, strike_price: float) -> float:
        """Skew factor in [-1, +1]. Positive = Up favored, Negative = Down favored."""
        signal = self.compute_signal(binance_price, strike_price)
        return math.tanh(self.k * signal)

    def get_losing_side(self, skew: float) -> Optional[str]:
        """Returns 'Up' or 'Down' indicating which side is losing, or None if unclear."""
        if abs(skew) < Config.SIGNAL_CONFIDENCE_THRESHOLD:
            return None
        return "Down" if skew > 0 else "Up"

    def get_sell_aggressiveness(self, skew: float, time_elapsed_pct: float) -> float:
        """How aggressively to sell losing side. Returns 0-1.

        AGGRESSIVE like paper mode — sell fast once time threshold is met.
        The price check in market_maker protects against bad sells.
        """
        abs_skew = abs(skew)

        # Need some directional signal
        if abs_skew < Config.SIGNAL_CONFIDENCE_THRESHOLD:
            return 0.0

        # Wait for minimum time
        if time_elapsed_pct < Config.SKEW_START_TIME_PCT:
            return 0.0

        # Fast ramp — like paper mode
        if time_elapsed_pct < Config.AGGRESSIVE_SELL_TIME_PCT:
            time_factor = (time_elapsed_pct - Config.SKEW_START_TIME_PCT) / (
                Config.AGGRESSIVE_SELL_TIME_PCT - Config.SKEW_START_TIME_PCT
            )
        else:
            time_factor = 1.0

        # Signal strength
        signal_factor = min(1.0, abs_skew / 0.3)

        # Minimum aggressiveness once conditions are met — be active like paper
        raw = signal_factor * time_factor
        return max(0.10, raw) if raw > 0 else 0.0

    def compute_sell_price(self, losing_side_book_price: float, aggressiveness: float) -> float:
        """Compute limit sell price for losing side shares.

        Sell AT best bid or tiny discount for fast fills.
        Never sell below 5c.
        """
        discount = aggressiveness * 0.03  # max 3% below book
        price = losing_side_book_price * (1 - discount)
        return max(0.05, round(price, 2))

