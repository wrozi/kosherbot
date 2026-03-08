import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import List, Optional

import websockets

logger = logging.getLogger(__name__)

WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"


@dataclass
class OrderbookLevel:
    price: float
    size: float


@dataclass
class Orderbook:
    bids: List[OrderbookLevel] = field(default_factory=list)
    asks: List[OrderbookLevel] = field(default_factory=list)
    timestamp: float = 0

    @property
    def best_bid(self) -> Optional[float]:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> Optional[float]:
        return self.asks[0].price if self.asks else None

    @property
    def mid_price(self) -> Optional[float]:
        if self.best_bid and self.best_ask:
            return (self.best_bid + self.best_ask) / 2
        return self.best_bid or self.best_ask


class PolymarketWS:
    def __init__(self):
        self._running = False
        self._ws = None
        self._subscribed_tokens: set[str] = set()
        self._orderbooks: dict[str, Orderbook] = {}
        self._last_message_time: float = 0

    async def start(self):
        self._running = True
        backoff = 1
        while self._running:
            try:
                async with websockets.connect(WS_URL, ping_interval=30, ping_timeout=60, close_timeout=10) as ws:
                    self._ws = ws
                    self._last_message_time = time.time()
                    logger.info("Polymarket WS connected")
                    backoff = 1
                    for token_id in self._subscribed_tokens:
                        await self._send_subscribe(ws, token_id)

                    # Use wait_for with timeout to detect silent data freeze
                    while self._running:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=30.0)
                        except asyncio.TimeoutError:
                            # No data for 30s — known Polymarket WS silent freeze bug
                            silence = time.time() - self._last_message_time
                            if silence > 30 and self._subscribed_tokens:
                                logger.warning(
                                    "WS SILENT FREEZE detected (%.0fs no data with %d subs) — force reconnecting",
                                    silence, len(self._subscribed_tokens)
                                )
                                await ws.close()
                                break
                            continue
                        if not self._running:
                            break
                        try:
                            data = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        self._handle_message(data)
            except websockets.ConnectionClosed:
                if not self._running:
                    break
                logger.warning("Polymarket WS disconnected, reconnecting in %ss", backoff)
                self._ws = None
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)
            except Exception as e:
                if not self._running:
                    break
                logger.error("Polymarket WS error: %s, reconnecting in %ss", e, backoff)
                self._ws = None
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)

    async def stop(self):
        self._running = False
        if self._ws:
            await self._ws.close()

    async def subscribe(self, token_id: str):
        self._subscribed_tokens.add(token_id)
        if self._ws:
            await self._send_subscribe(self._ws, token_id)

    async def unsubscribe(self, token_id: str):
        self._subscribed_tokens.discard(token_id)
        self._orderbooks.pop(token_id, None)

    def get_orderbook(self, token_id: str) -> Optional[Orderbook]:
        return self._orderbooks.get(token_id)

    def is_book_fresh(self, token_id: str, max_age_sec: float = 10.0) -> bool:
        """Check if orderbook data is recent (detects WS dropout bug)."""
        book = self._orderbooks.get(token_id)
        if not book or book.timestamp == 0:
            return False
        return (time.time() - book.timestamp) <= max_age_sec

    async def _send_subscribe(self, ws, token_id: str):
        msg = json.dumps({
            "auth": {}, "type": "subscribe",
            "markets": [], "assets_ids": [token_id], "channels": ["book"],
        })
        await ws.send(msg)
        logger.info("Subscribed to orderbook: %s...%s", token_id[:8], token_id[-6:])

    def _handle_message(self, data):
        self._last_message_time = time.time()
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    self._handle_book_snapshot(item)
            return
        msg_type = data.get("type", data.get("event_type", ""))
        if msg_type == "book" or ("bids" in data and "asks" in data):
            self._handle_book_snapshot(data)
        elif msg_type in ("book_delta", "price_change") or "price_changes" in data:
            self._handle_book_delta(data)

    def _handle_book_snapshot(self, data):
        token_id = data.get("asset_id", data.get("market", ""))
        if not token_id:
            return
        book = Orderbook(timestamp=time.time())
        for bid in data.get("bids", []):
            book.bids.append(OrderbookLevel(float(bid["price"]), float(bid["size"])))
        for ask in data.get("asks", []):
            book.asks.append(OrderbookLevel(float(ask["price"]), float(ask["size"])))
        book.bids.sort(key=lambda x: x.price, reverse=True)
        book.asks.sort(key=lambda x: x.price)
        self._orderbooks[token_id] = book

    def _handle_book_delta(self, data):
        token_id = data.get("asset_id", data.get("market", ""))
        if not token_id:
            return
        book = self._orderbooks.get(token_id)
        if not book:
            book = Orderbook()
            self._orderbooks[token_id] = book
        book.timestamp = time.time()
        changes = data.get("price_changes", data.get("changes", []))
        for change in changes:
            side = change.get("side", "").lower()
            price = float(change["price"])
            size = float(change["size"])
            levels = book.bids if side == "buy" else book.asks
            found = False
            for i, level in enumerate(levels):
                if abs(level.price - price) < 1e-9:
                    if size == 0:
                        levels.pop(i)
                    else:
                        level.size = size
                    found = True
                    break
            if not found and size > 0:
                levels.append(OrderbookLevel(price, size))
            if side == "buy":
                book.bids.sort(key=lambda x: x.price, reverse=True)
            else:
                book.asks.sort(key=lambda x: x.price)
