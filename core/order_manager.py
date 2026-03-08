import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Optional, Protocol

from config import Config

logger = logging.getLogger(__name__)


@dataclass
class Order:
    order_id: str
    token_id: str
    side: str  # "buy" or "sell"
    price: float
    size: float
    created_at: float = field(default_factory=time.time)
    filled: float = 0
    status: str = "open"


class OrderExecutor(Protocol):
    async def place_limit_order(self, token_id: str, side: str, price: float, size: float, post_only: bool = False) -> Optional[str]: ...
    async def place_fak_order(self, token_id: str, side: str, size: float, price: float = 0) -> Optional[str]: ...
    async def cancel_order(self, order_id: str) -> bool: ...
    async def get_order_status(self, order_id: str) -> Optional[dict]: ...
    async def get_last_trade_price(self, token_id: str) -> Optional[float]: ...


class OrderManager:
    """Places, tracks, cancels, and replaces limit orders."""

    def __init__(self, executor: OrderExecutor):
        self.executor = executor
        self._active_orders: dict[str, Order] = {}
        self._fill_log: list[dict] = []
        self._total_sold: float = 0
        self._total_sold_proceeds: float = 0
        self._total_bought: float = 0
        self._total_bought_cost: float = 0

    @property
    def active_orders(self) -> list[Order]:
        return [o for o in self._active_orders.values() if o.status == "open"]

    @property
    def active_sell_orders(self) -> list[Order]:
        return [o for o in self.active_orders if o.side == "sell"]

    @property
    def active_buy_orders(self) -> list[Order]:
        return [o for o in self.active_orders if o.side == "buy"]

    @property
    def total_sold(self) -> float:
        return self._total_sold

    @property
    def total_sold_proceeds(self) -> float:
        return self._total_sold_proceeds

    @property
    def total_bought(self) -> float:
        return self._total_bought

    @property
    def total_bought_cost(self) -> float:
        return self._total_bought_cost

    def reset(self):
        self._active_orders.clear()
        self._fill_log.clear()
        self._total_sold = 0
        self._total_sold_proceeds = 0
        self._total_bought = 0
        self._total_bought_cost = 0

    async def place_sell(self, token_id: str, price: float, size: float, post_only: bool = True) -> Optional[Order]:
        size = max(Config.ORDER_SIZE_MIN, min(Config.ORDER_SIZE_MAX, round(size, 2)))
        price = round(price, 2)
        if price <= 0 or price >= 1:
            return None
        # post_only=True: ensures we're always a maker (zero fees + rebates)
        # If it would cross the spread, executor retries without post_only
        order_id = await self.executor.place_limit_order(token_id, "sell", price, size, post_only=post_only)
        if order_id:
            order = Order(order_id=order_id, token_id=token_id, side="sell", price=price, size=size)
            self._active_orders[order_id] = order
            return order
        return None

    async def place_fak_sell(self, token_id: str, size: float, price: float = 0) -> Optional[Order]:
        """Emergency FAK sell — fills immediately whatever is available, cancels rest.
        Use when time is running out and GTC hasn't filled. Pays taker fee but better than $0."""
        size = max(Config.ORDER_SIZE_MIN, min(Config.ORDER_SIZE_MAX, round(size, 2)))
        order_id = await self.executor.place_fak_order(token_id, "sell", size, price)
        if order_id:
            order = Order(order_id=order_id, token_id=token_id, side="sell", price=price or 0.01, size=size)
            self._active_orders[order_id] = order
            return order
        return None

    async def place_buy(self, token_id: str, price: float, size: float) -> Optional[Order]:
        size = max(Config.ORDER_SIZE_MIN, min(Config.ORDER_SIZE_MAX, round(size, 2)))
        price = round(price, 2)
        if price <= 0 or price >= 1:
            return None
        order_id = await self.executor.place_limit_order(token_id, "buy", price, size)
        if order_id:
            order = Order(order_id=order_id, token_id=token_id, side="buy", price=price, size=size)
            self._active_orders[order_id] = order
            return order
        return None

    async def cancel_all(self):
        tasks = [self._cancel_order(o) for o in self.active_orders]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _cancel_order(self, order: Order):
        try:
            success = await self.executor.cancel_order(order.order_id)
            if success:
                order.status = "cancelled"
            else:
                # Order wasn't cancelled — likely already filled
                # Keep it as "open" so fill poll can detect it
                logger.info(f"Order {order.order_id[:16]} not cancelled, keeping open for fill detection")
        except Exception as e:
            logger.error(f"Cancel error for {order.order_id}: {e}")

    async def cancel_and_replace_sells(self, token_id: str, new_price: float, total_size: float):
        """Cancel stale sell orders and replace with updated price."""
        # Cancel existing sells
        sells = [o for o in self.active_sell_orders if o.token_id == token_id]
        if sells:
            await asyncio.gather(*[self._cancel_order(o) for o in sells], return_exceptions=True)

        # Recalculate actual unfilled from orders that were successfully cancelled
        # (some may have filled instead of being cancelled)
        actual_unfilled = sum(
            o.size - o.filled for o in self._active_orders.values()
            if o.token_id == token_id and o.status == "cancelled"
        )
        replace_size = min(total_size, actual_unfilled) if actual_unfilled > 0 else total_size

        # Place new sells in clean chunks
        if replace_size >= Config.ORDER_SIZE_MIN:
            remaining = replace_size
            tasks = []
            while remaining >= Config.ORDER_SIZE_MIN:
                chunk = min(Config.ORDER_SIZE_MAX, remaining)
                tasks.append(self.place_sell(token_id, new_price, chunk))
                remaining -= chunk
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    def record_fill(self, order_id: str, filled_size: float, filled_price: float):
        order = self._active_orders.get(order_id)
        if not order:
            return
        order.filled += filled_size
        order.status = "filled" if order.filled >= order.size else "partial"

        self._fill_log.append({
            "order_id": order_id, "side": order.side,
            "price": filled_price, "size": filled_size,
            "proceeds": filled_price * filled_size, "timestamp": time.time(),
        })

        if order.side == "sell":
            self._total_sold += filled_size
            self._total_sold_proceeds += filled_price * filled_size
        else:
            self._total_bought += filled_size
            self._total_bought_cost += filled_price * filled_size
