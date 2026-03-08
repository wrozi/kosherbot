import asyncio
import json
import logging
import time
from typing import Optional

import websockets

logger = logging.getLogger(__name__)


class BinanceWS:
    """Real-time price feed from Binance via WebSocket."""

    BASE_URL = "wss://stream.binance.com:9443/ws"

    def __init__(self):
        self._prices: dict[str, float] = {}
        self._timestamps: dict[str, float] = {}
        self._ws_tasks: list[asyncio.Task] = []
        self._running = False

    def get_price(self, asset: str) -> Optional[float]:
        return self._prices.get(asset)

    async def start(self, symbols: dict[str, str]):
        self._running = True
        for asset, symbol in symbols.items():
            task = asyncio.create_task(self._stream(asset, symbol))
            self._ws_tasks.append(task)

    async def stop(self):
        self._running = False
        for task in self._ws_tasks:
            task.cancel()
        self._ws_tasks.clear()

    async def _stream(self, asset: str, symbol: str):
        url = f"{self.BASE_URL}/{symbol}@trade"
        backoff = 1
        while self._running:
            try:
                async with websockets.connect(url, ping_interval=30, ping_timeout=60, close_timeout=10) as ws:
                    logger.info(f"Binance WS connected: {asset} ({symbol})")
                    backoff = 1
                    async for msg in ws:
                        if not self._running:
                            break
                        data = json.loads(msg)
                        price = float(data["p"])
                        self._prices[asset] = price
                        self._timestamps[asset] = time.time()
            except (websockets.ConnectionClosed, ConnectionError, OSError) as e:
                if not self._running:
                    break
                logger.warning(f"Binance WS {asset} disconnected: {e}, reconnecting in {backoff}s")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)
            except Exception as e:
                if not self._running:
                    break
                logger.error(f"Binance WS {asset} error: {e}, reconnecting in {backoff}s")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)
