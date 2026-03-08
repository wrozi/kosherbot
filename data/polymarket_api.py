import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import aiohttp

from config import Config

logger = logging.getLogger(__name__)


@dataclass
class MarketInfo:
    condition_id: str
    question: str
    asset: str
    timeframe: int
    up_token_id: str
    down_token_id: str
    strike_price: float
    start_time: datetime
    end_time: datetime
    resolved: bool = False
    outcome: Optional[str] = None

    @property
    def duration_seconds(self) -> float:
        return (self.end_time - self.start_time).total_seconds()

    @property
    def time_remaining(self) -> float:
        now = datetime.now(timezone.utc)
        return max(0, (self.end_time - now).total_seconds())

    @property
    def time_elapsed_pct(self) -> float:
        now = datetime.now(timezone.utc)
        elapsed = (now - self.start_time).total_seconds()
        return min(1.0, max(0.0, elapsed / self.duration_seconds))

    @property
    def is_active(self) -> bool:
        now = datetime.now(timezone.utc)
        return self.start_time <= now <= self.end_time and not self.resolved


class PolymarketAPI:
    SLUG_TEMPLATES = {
        "BTC": "btc-updown-{tf}m-{ts}",
        "ETH": "eth-updown-{tf}m-{ts}",
        "SOL": "sol-updown-{tf}m-{ts}",
    }

    def __init__(self):
        self._session: Optional[aiohttp.ClientSession] = None

    async def start(self):
        self._session = aiohttp.ClientSession()

    async def stop(self):
        if self._session:
            await self._session.close()

    async def discover_active_markets(self, asset: str, timeframe: int = 5) -> list[MarketInfo]:
        try:
            window_seconds = timeframe * 60
            now = int(time.time())
            current_window_start = (now // window_seconds) * window_seconds
            markets = []

            for offset in [0, window_seconds]:
                ts = current_window_start + offset
                slug = self.SLUG_TEMPLATES[asset].format(tf=timeframe, ts=ts)
                event = await self._fetch_event_by_slug(slug)
                if event:
                    market_info = self._parse_event(event, asset, timeframe, ts, window_seconds)
                    if market_info and market_info.time_remaining > 0:
                        markets.append(market_info)

            markets.sort(key=lambda m: m.end_time)
            return markets
        except Exception as e:
            logger.error(f"Market discovery error: {e}")
            return []

    async def _fetch_event_by_slug(self, slug: str) -> Optional[dict]:
        try:
            url = f"{Config.GAMMA_BASE_URL}/events"
            params = {"slug": slug}
            async with self._session.get(url, params=params) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if data:
                        return data[0] if isinstance(data, list) else data
        except Exception as e:
            logger.error(f"Event fetch error for slug {slug}: {e}")
        return None

    def _parse_event(self, event: dict, asset: str, timeframe: int,
                     window_start_ts: int, window_seconds: int) -> Optional[MarketInfo]:
        try:
            event_markets = event.get("markets", [])
            if not event_markets:
                return None

            market = event_markets[0]
            condition_id = market.get("conditionId", market.get("condition_id", ""))
            question = market.get("question", "")

            # Parse token IDs — handle both string JSON and list formats
            raw_tokens = market.get("clobTokenIds", "[]")
            tokens = json.loads(raw_tokens) if isinstance(raw_tokens, str) else raw_tokens

            if not tokens or len(tokens) < 2:
                tokens_arr = market.get("tokens", [])
                if isinstance(tokens_arr, list) and len(tokens_arr) >= 2:
                    if isinstance(tokens_arr[0], dict):
                        tokens = [tokens_arr[0].get("token_id", ""), tokens_arr[1].get("token_id", "")]
                    else:
                        tokens = [str(tokens_arr[0]), str(tokens_arr[1])]

            if len(tokens) < 2:
                logger.error(f"Could not find 2 token IDs for {question}")
                return None

            # Ensure Up token is first, Down token is second
            outcomes = market.get("outcomes", ["Up", "Down"])
            up_token = tokens[0]
            down_token = tokens[1]
            if len(outcomes) >= 2 and "down" in str(outcomes[0]).lower():
                up_token, down_token = down_token, up_token

            # Strike price set by market_maker from Binance
            end_date = market.get("endDate", market.get("end_date_iso", ""))
            if end_date:
                end_time = datetime.fromisoformat(end_date.replace("Z", "+00:00"))
            else:
                end_time = datetime.fromtimestamp(window_start_ts + window_seconds, tz=timezone.utc)

            start_time = datetime.fromtimestamp(window_start_ts, tz=timezone.utc)

            return MarketInfo(
                condition_id=condition_id, question=question,
                asset=asset, timeframe=timeframe,
                up_token_id=up_token, down_token_id=down_token,
                strike_price=0.0, start_time=start_time, end_time=end_time,
            )
        except Exception as e:
            logger.error(f"Event parse error: {e}")
            return None

    async def check_resolution(self, condition_id: str) -> Optional[str]:
        try:
            url = f"{Config.GAMMA_BASE_URL}/markets"
            params = {"condition_id": condition_id}
            async with self._session.get(url, params=params) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if data:
                        market = data[0] if isinstance(data, list) else data
                        if market.get("closed") or market.get("resolved"):
                            outcome_prices = market.get("outcomePrices", [])
                            outcomes = market.get("outcomes", [])
                            if outcome_prices and len(outcome_prices) >= 2:
                                try:
                                    prices = [float(p) for p in outcome_prices]
                                    if prices[0] > prices[1]:
                                        return str(outcomes[0]) if outcomes else "Up"
                                    else:
                                        return str(outcomes[1]) if len(outcomes) > 1 else "Down"
                                except (ValueError, IndexError):
                                    pass
                            outcome = market.get("outcome", "")
                            if "up" in outcome.lower():
                                return "Up"
                            elif "down" in outcome.lower():
                                return "Down"
        except Exception as e:
            logger.error(f"Resolution check error: {e}")
        return None
