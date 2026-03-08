import logging
import random
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Optional

from data.polymarket_ws import PolymarketWS

logger = logging.getLogger(__name__)


@dataclass
class SimulatedOrder:
    order_id: str
    token_id: str
    side: str
    price: float
    size: float
    status: str = "open"
    created_at: float = field(default_factory=time.time)


class PaperExecutor:
    """Simulates all trading operations for test mode."""

    def __init__(self, polymarket_ws: Optional[PolymarketWS] = None):
        self._orders: dict[str, SimulatedOrder] = {}
        self._fill_callbacks: list[Callable] = []
        self._polymarket_ws = polymarket_ws
        self._usdc_balance: float = 0

    def set_balance(self, balance: float):
        self._usdc_balance = balance

    def on_fill(self, callback: Callable):
        self._fill_callbacks.append(callback)

    async def split(self, condition_id: str, amount: float) -> bool:
        if self._usdc_balance < amount:
            logger.warning(f"[PAPER] Insufficient balance: ${self._usdc_balance:.2f} < ${amount:.2f}")
            return False
        self._usdc_balance -= amount
        logger.info(f"[PAPER] SPLIT: ${amount:.2f} -> {amount} Up + {amount} Down")
        return True

    async def merge(self, condition_id: str, amount: float) -> bool:
        self._usdc_balance += amount
        logger.info(f"[PAPER] MERGE: {amount:.2f} pairs -> ${amount:.2f} USDC")
        return True

    async def redeem(self, condition_id: str) -> Optional[float]:
        logger.info(f"[PAPER] REDEEM requested for {condition_id[:16]}...")
        return 0.0

    async def place_limit_order(self, token_id: str, side: str, price: float, size: float, post_only: bool = False) -> Optional[str]:
        order_id = f"paper_{uuid.uuid4().hex[:12]}"
        order = SimulatedOrder(
            order_id=order_id, token_id=token_id,
            side=side, price=price, size=size,
        )
        self._orders[order_id] = order

        fill_prob = self._estimate_fill_probability(token_id, side, price)
        if random.random() < fill_prob:
            order.status = "filled"
            for cb in self._fill_callbacks:
                try:
                    cb(order_id, size, price)
                except Exception as e:
                    logger.error(f"Fill callback error: {e}")

        return order_id

    async def place_fak_order(self, token_id: str, side: str, size: float, price: float = 0) -> Optional[str]:
        """Simulate FAK order — immediately fills with high probability."""
        order_id = f"paper_fak_{uuid.uuid4().hex[:12]}"
        if price <= 0:
            price = 0.20  # simulate some fill price
        order = SimulatedOrder(
            order_id=order_id, token_id=token_id,
            side=side, price=price, size=size,
        )
        self._orders[order_id] = order
        # FAK fills immediately with high probability
        if random.random() < 0.85:
            order.status = "filled"
            for cb in self._fill_callbacks:
                try:
                    cb(order_id, size, price)
                except Exception as e:
                    logger.error(f"Fill callback error: {e}")
        else:
            order.status = "cancelled"  # FAK cancels unfilled portion
        return order_id

    async def get_last_trade_price(self, token_id: str) -> Optional[float]:
        """Simulate REST API price lookup."""
        if not self._polymarket_ws:
            return 0.50
        book = self._polymarket_ws.get_orderbook(token_id)
        if book and book.mid_price:
            return book.mid_price
        return 0.50

    async def cancel_order(self, order_id: str) -> bool:
        order = self._orders.get(order_id)
        if order and order.status == "open":
            order.status = "cancelled"
            return True
        return False

    async def get_order_status(self, order_id: str) -> Optional[dict]:
        order = self._orders.get(order_id)
        if order:
            return {"id": order.order_id, "status": order.status}
        return None

    def simulate_fills(self):
        """Check open orders against orderbook and simulate fills."""
        for order in list(self._orders.values()):
            if order.status != "open":
                continue
            fill_prob = self._estimate_fill_probability(order.token_id, order.side, order.price)
            age = time.time() - order.created_at
            time_bonus = min(0.3, age / 30)
            if random.random() < fill_prob + time_bonus:
                order.status = "filled"
                for cb in self._fill_callbacks:
                    try:
                        cb(order.order_id, order.size, order.price)
                    except Exception as e:
                        logger.error(f"Fill callback error: {e}")

    def _estimate_fill_probability(self, token_id: str, side: str, price: float) -> float:
        if not self._polymarket_ws:
            return 0.3
        book = self._polymarket_ws.get_orderbook(token_id)
        if not book:
            return 0.2
        if side == "sell":
            if book.best_bid is None:
                return 0.1
            if price <= book.best_bid:
                return 0.95
            elif price <= book.best_bid + 0.01:
                return 0.6
            elif price <= book.best_bid + 0.03:
                return 0.3
            return 0.05
        else:
            if book.best_ask is None:
                return 0.1
            if price >= book.best_ask:
                return 0.95
            elif price >= book.best_ask - 0.01:
                return 0.6
            elif price >= book.best_ask - 0.03:
                return 0.3
            return 0.05
