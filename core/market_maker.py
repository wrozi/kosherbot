import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Optional

from config import Config
from core.inventory import WindowInventory
from core.order_manager import OrderManager
from core.portfolio import Portfolio, WindowResult
from core.risk import RiskManager
from core.skew_engine import SkewEngine
from core.split_merge import SplitMergeManager
from data.binance_ws import BinanceWS
from data.polymarket_api import MarketInfo, PolymarketAPI
from data.polymarket_ws import PolymarketWS

logger = logging.getLogger(__name__)


class MarketMaker:
    """Main loop: Split -> Sell Losing -> Merge -> Redeem."""

    def __init__(
        self,
        binance_ws: BinanceWS,
        polymarket_ws: PolymarketWS,
        polymarket_api: PolymarketAPI,
        order_manager: OrderManager,
        split_merge: SplitMergeManager,
        portfolio: Portfolio,
        risk: RiskManager,
        skew_engine: SkewEngine,
        on_event=None,
    ):
        self.binance = binance_ws
        self.poly_ws = polymarket_ws
        self.poly_api = polymarket_api
        self.orders = order_manager
        self.split_merge = split_merge
        self.portfolio = portfolio
        self.risk = risk
        self.skew = skew_engine
        self.on_event = on_event or (lambda *a, **kw: None)

        self._running = False
        self._current_market: Optional[MarketInfo] = None
        self._current_inventory: Optional[WindowInventory] = None
        self._phase = "idle"
        self._current_skew: float = 0  # FIX: track skew as instance variable
        self._fill_poll_task: Optional[asyncio.Task] = None
        self._sell_placed_this_window: float = 0  # Track total sell size placed (not filled)

    @property
    def current_market(self) -> Optional[MarketInfo]:
        return self._current_market

    @property
    def current_inventory(self) -> Optional[WindowInventory]:
        return self._current_inventory

    @property
    def phase(self) -> str:
        return self._phase

    def _on_fill(self, order_id: str, filled_size: float, filled_price: float):
        """Called when an order is filled. Updates inventory."""
        self.orders.record_fill(order_id, filled_size, filled_price)
        order = self.orders._active_orders.get(order_id)
        if not order or not self._current_inventory or not self._current_market:
            return

        if order.token_id == self._current_market.up_token_id:
            side = "Up"
        elif order.token_id == self._current_market.down_token_id:
            side = "Down"
        else:
            return

        if order.side == "sell":
            self._current_inventory.apply_sell(side, filled_size, filled_price)
            self.on_event("fill_sell", side=side, size=filled_size, price=filled_price,
                          up=self._current_inventory.up_shares,
                          down=self._current_inventory.down_shares)
        else:
            self._current_inventory.apply_buy(side, filled_size, filled_price)
            self.on_event("fill_buy", side=side, size=filled_size, price=filled_price,
                          up=self._current_inventory.up_shares,
                          down=self._current_inventory.down_shares)

    async def run(self, asset: str, timeframe: int = 5):
        """Main loop: continuously trade each window."""
        self._running = True
        logger.info(f"MarketMaker started for {asset} {timeframe}m windows")
        self.on_event("start", asset=asset, timeframe=timeframe)

        while self._running:
            try:
                if not self.risk.check():
                    self.on_event("risk_halt", reason=self.risk.halt_reason)
                    await asyncio.sleep(60)
                    continue

                # Discover next market
                self._phase = "discovering"
                market = await self._discover_market(asset, timeframe)
                if not market:
                    await asyncio.sleep(2)
                    continue

                self._current_market = market
                self.on_event("new_window",
                    market=market.question,
                    strike=market.strike_price,
                    start=market.start_time.isoformat(),
                    end=market.end_time.isoformat(),
                    condition_id=market.condition_id,
                )

                # Subscribe to orderbook
                await self.poly_ws.subscribe(market.up_token_id)
                await self.poly_ws.subscribe(market.down_token_id)

                # Execute the window
                await self._execute_window(market, asset, timeframe)

                # Unsubscribe
                await self.poly_ws.unsubscribe(market.up_token_id)
                await self.poly_ws.unsubscribe(market.down_token_id)

                await asyncio.sleep(1)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"MarketMaker error: {e}", exc_info=True)
                self.on_event("error", error=str(e))
                await asyncio.sleep(5)

    async def stop(self):
        self._running = False
        if self._fill_poll_task:
            self._fill_poll_task.cancel()
            self._fill_poll_task = None
        await self.orders.cancel_all()

    async def _discover_market(self, asset: str, timeframe: int) -> Optional[MarketInfo]:
        """Find the current active market window."""
        markets = await self.poly_api.discover_active_markets(asset, timeframe)
        if not markets:
            return None

        now = datetime.now(timezone.utc)
        for market in markets:
            remaining = (market.end_time - now).total_seconds()
            if remaining > market.duration_seconds * 0.5:
                return market

        # Wait for next window if close
        if markets:
            next_end = markets[0].end_time
            wait_time = max(0, (next_end - now).total_seconds()) + 2
            if wait_time < 300:
                self.on_event("waiting", seconds=wait_time)
                await asyncio.sleep(wait_time)
                return await self._discover_market(asset, timeframe)

        return None

    async def _poll_fills(self):
        """Poll CLOB API for order fill updates (live mode)."""
        while self._running:
            try:
                for order in self.orders.active_orders:
                    status = await self.orders.executor.get_order_status(order.order_id)
                    if status:
                        filled_size = float(status.get("size_matched", 0))
                        if filled_size > order.filled:
                            new_fill = filled_size - order.filled
                            fill_price = float(status.get("price", order.price))
                            self._on_fill(order.order_id, new_fill, fill_price)
            except Exception as e:
                logger.error(f"Fill polling error: {e}")
            await asyncio.sleep(0.3)

    async def _execute_window(self, market: MarketInfo, asset: str, timeframe: int):
        """Execute the full Split -> Sell -> Merge -> Redeem cycle."""
        inventory = WindowInventory()
        self._current_inventory = inventory
        self._current_skew = 0  # Reset skew for new window
        self._sell_placed_this_window = 0  # Reset sell counter
        self.orders.reset()

        is_paper = hasattr(self.orders.executor, 'simulate_fills')
        if not is_paper:
            self._fill_poll_task = asyncio.create_task(self._poll_fills())

        try:
            # Set strike price from Binance BEFORE splitting
            if market.strike_price == 0:
                for _ in range(20):
                    bp = self.binance.get_price(asset)
                    if bp:
                        market.strike_price = bp
                        self.on_event("strike_set", strike=bp, asset=asset)
                        break
                    await asyncio.sleep(0.5)
                if market.strike_price == 0:
                    self.on_event("error", error="No Binance price for strike")
                    return

            # Wait for a clear signal before committing capital
            self._phase = "waiting_signal"
            signal_wait_start = time.time()
            has_signal = False
            while time.time() - signal_wait_start < 3:
                bp = self.binance.get_price(asset)
                if bp:
                    skew_check = self.skew.compute_skew(bp, market.strike_price)
                    signal_check = self.skew.compute_signal(bp, market.strike_price)
                    self._current_skew = skew_check  # Track it
                    # Fire signal event so UI stays updated during wait
                    self.on_event("signal",
                        price=bp, strike=market.strike_price,
                        signal=signal_check, skew=skew_check,
                        aggressiveness=0, losing_side=None,
                        remaining=market.time_remaining,
                    )
                    if abs(skew_check) > 0.005:  # Very low threshold — any price movement counts
                        has_signal = True
                        break
                await asyncio.sleep(0.5)

            if not has_signal:
                # Even with no clear signal, proceed if we have a price
                # The 5-min windows are binary — split and let the market work
                bp = self.binance.get_price(asset)
                if bp and market.time_remaining > 60:
                    logger.info("No strong signal, but proceeding with neutral split (remaining: %.0fs)",
                             market.time_remaining)
                    has_signal = True
                else:
                    self.on_event("skip_window", reason="No signal and insufficient time")
                    return

            # SPLIT (only after confirmed signal)
            self._phase = "splitting"
            split_amount = self.risk.get_adjusted_split_amount()
            success = await self.split_merge.split(market.condition_id, split_amount)
            if not success:
                self.on_event("split_failed", amount=split_amount)
                return

            inventory.apply_split(split_amount)
            self.on_event("split", amount=split_amount,
                          up=inventory.up_shares, down=inventory.down_shares)

            # Monitor and Sell (no market-making)
            self._phase = "monitoring"
            last_sell_time = 0
            losing_side = None
            last_log_time = 0

            while market.time_remaining > 0 and self._running:
                elapsed_pct = market.time_elapsed_pct
                remaining = market.time_remaining

                binance_price = self.binance.get_price(asset)
                if binance_price is None:
                    await asyncio.sleep(0.3)
                    continue

                skew_val = self.skew.compute_skew(binance_price, market.strike_price)
                self._current_skew = skew_val
                signal = self.skew.compute_signal(binance_price, market.strike_price)
                aggressiveness = self.skew.get_sell_aggressiveness(skew_val, elapsed_pct)
                new_losing_side = self.skew.get_losing_side(skew_val)

                self.on_event("signal",
                    price=binance_price, strike=market.strike_price,
                    signal=signal, skew=skew_val,
                    aggressiveness=aggressiveness,
                    losing_side=new_losing_side, remaining=remaining,
                )

                now = time.time()
                if now - last_log_time >= 5:
                    logger.info(
                        "MONITOR | price=%.2f strike=%.2f skew=%.4f signal=%.6f "
                        "losing=%s aggr=%.3f elapsed=%.1f%% remaining=%.0fs "
                        "up=%.1f down=%.1f active_orders=%d",
                        binance_price, market.strike_price, skew_val, signal,
                        new_losing_side or "None", aggressiveness,
                        elapsed_pct * 100, remaining,
                        inventory.up_shares, inventory.down_shares,
                        len(self.orders.active_orders),
                    )
                    last_log_time = now

                if new_losing_side:
                    if losing_side and new_losing_side != losing_side:
                        logger.info("REVERSAL: %s → %s (cancelling orders)", losing_side, new_losing_side)
                        self.on_event("reversal", old_side=losing_side, new_side=new_losing_side)
                        await self.orders.cancel_all()
                    losing_side = new_losing_side

                # EMERGENCY FAK SELL — last chance before merge if GTC hasn't filled
                # At 65%+ elapsed, if we still have unsold losing tokens and no active sells filling,
                # fire a FAK (Fill-and-Kill) to dump whatever the market will take immediately
                if (elapsed_pct >= 0.65 and elapsed_pct < Config.MERGE_TIME_PCT
                        and losing_side and not self.orders.active_sell_orders
                        and not is_paper):
                    if losing_side == "Up":
                        token_id = market.up_token_id
                        unsold = inventory.up_shares
                    else:
                        token_id = market.down_token_id
                        unsold = inventory.down_shares
                    # Only FAK if we have meaningful unsold inventory
                    fak_size = min(unsold * 0.5, Config.ORDER_SIZE_MAX)
                    if fak_size >= Config.ORDER_SIZE_MIN and unsold > inventory.split_amount * 0.5:
                        logger.info("EMERGENCY FAK | side=%s size=%.1f elapsed=%.1f%% (GTC didn't fill)",
                                    losing_side, fak_size, elapsed_pct * 100)
                        fak_order = await self.orders.place_fak_sell(token_id, fak_size)
                        if fak_order:
                            self.on_event("sell", side=losing_side, size=fak_size, price=0.01,
                                          remaining_up=inventory.up_shares, remaining_down=inventory.down_shares)
                            last_sell_time = now

                # MERGE phase
                if elapsed_pct >= Config.MERGE_TIME_PCT:
                    self._phase = "merging"
                    await self.orders.cancel_all()
                    balanced = inventory.balanced_pairs
                    if balanced > 0:
                        success = await self.split_merge.merge(market.condition_id, balanced)
                        if success:
                            inventory.apply_merge(balanced)
                            self.on_event("merge", pairs=balanced, recovered=balanced)
                    break

                # CANCEL/REPLACE stale sells — reprice 1c lower after 2.5s
                if self.orders.active_sell_orders and now - last_sell_time > 2.5:
                    for sell_order in self.orders.active_sell_orders:
                        age = now - sell_order.created_at
                        if age > 2.5:
                            new_price = max(0.05, sell_order.price - 0.01)
                            token_id = sell_order.token_id
                            unfilled = sum(
                                o.size - o.filled for o in self.orders.active_sell_orders
                                if o.token_id == token_id
                            )
                            if unfilled >= Config.ORDER_SIZE_MIN:
                                logger.info("REPRICE | stale sell (%.1fs old), lowering %.2f -> %.2f",
                                        age, sell_order.price, new_price)
                                await self.orders.cancel_and_replace_sells(token_id, new_price, unfilled)
                                last_sell_time = now
                            break

                # SELL losing side
                if (losing_side and aggressiveness > 0.01
                        and now - last_sell_time > 5.0
                        and elapsed_pct >= Config.SKEW_START_TIME_PCT
                        and not self.orders.active_sell_orders):
                    self._phase = "selling"
                    logger.info("SELL TRIGGER | side=%s aggr=%.3f skew=%.4f elapsed=%.1f%%",
                                losing_side, aggressiveness, skew_val, elapsed_pct * 100)
                    await self._sell_losing_side(market, inventory, losing_side, aggressiveness, skew_val)
                    last_sell_time = now
                    self._phase = "monitoring"

                if is_paper:
                    self.orders.executor.simulate_fills()

                await asyncio.sleep(0.3)

            # Wait for resolution and REDEEM
            self._phase = "redeeming"
            await self._wait_and_redeem(market, inventory, asset, timeframe)

        finally:
            if self._fill_poll_task:
                self._fill_poll_task.cancel()
                self._fill_poll_task = None

    async def _sell_losing_side(
        self, market: MarketInfo, inventory: WindowInventory,
        losing_side: str, aggressiveness: float, skew: float
    ):
        """Place sell orders on the losing side."""
        # Hard cap: never place more than 90% of split amount in total sell orders per window
        max_sellable = inventory.split_amount * 0.9
        if self._sell_placed_this_window >= max_sellable:
            logger.info("SELL SKIP | hard cap reached: placed=%.1f >= max=%.1f",
                        self._sell_placed_this_window, max_sellable)
            return

        if losing_side == "Up":
            token_id = market.up_token_id
            already_sold = inventory.split_amount - inventory.up_shares
            available = min(inventory.up_shares, max_sellable - self._sell_placed_this_window)
        else:
            token_id = market.down_token_id
            already_sold = inventory.split_amount - inventory.down_shares
            available = min(inventory.down_shares, max_sellable - self._sell_placed_this_window)

        logger.info("SELL CALC | side=%s available=%.1f already_sold=%.1f placed_total=%.1f max=%.1f",
                     losing_side, available, already_sold, self._sell_placed_this_window, max_sellable)

        if available < Config.ORDER_SIZE_MIN or available <= 0:
            logger.info("SELL SKIP | available=%.1f < min=%d", available, Config.ORDER_SIZE_MIN)
            return

        # Sell a meaningful chunk — at least ORDER_SIZE_MIN, capped by available
        max_sell = available * aggressiveness
        sell_size = max(Config.ORDER_SIZE_MIN, min(Config.ORDER_SIZE_MAX, round(max_sell, 2)))
        sell_size = min(sell_size, available)  # Never exceed available shares

        # Check orderbook freshness (warn only, never block sells)
        book_stale = hasattr(self.poly_ws, 'is_book_fresh') and not self.poly_ws.is_book_fresh(token_id, max_age_sec=20)
        if book_stale:
            logger.info("SELL NOTE | orderbook stale for %s, will use REST API + fallback pricing", losing_side)

        book = self.poly_ws.get_orderbook(token_id)
        base_price = None

        # Priority 1: Fresh WS orderbook best_bid
        if not book_stale and book and book.best_bid and book.best_bid >= 0.05:
            base_price = book.best_bid
            logger.info("SELL PRICE | using best_bid=%.4f from WS orderbook", base_price)

        # Priority 2: REST API last_trade_price (when WS is stale)
        if base_price is None and hasattr(self.orders.executor, 'get_last_trade_price'):
            try:
                rest_price = await self.orders.executor.get_last_trade_price(token_id)
                if rest_price and rest_price >= 0.05:
                    base_price = rest_price
                    logger.info("SELL PRICE | using REST last_trade_price=%.4f", base_price)
            except Exception as e:
                logger.warning("REST price fetch failed: %s", e)

        # Priority 3: Complement pricing (1 - winning side ask)
        if base_price is None:
            winning_token = market.down_token_id if losing_side == "Up" else market.up_token_id
            winning_book = self.poly_ws.get_orderbook(winning_token)
            if winning_book and winning_book.best_ask and winning_book.best_ask >= 0.05:
                base_price = max(0.05, round(1.0 - winning_book.best_ask, 2))
                logger.info("SELL PRICE | using complement=%.4f (1 - winning_ask=%.4f)",
                           base_price, winning_book.best_ask)

        # Priority 4: Skew-based formula (last resort)
        if base_price is None:
            base_price = max(0.10, 0.5 - abs(skew) * 0.5)
            logger.info("SELL PRICE | using formula fallback=%.4f (skew=%.4f)", base_price, skew)

        # CRITICAL LIVE PROTECTION: Don't sell tokens priced above MAX_LOSING_PRICE_TO_SELL
        # A token at 41c means 41% chance of winning — selling it is a coin flip
        # Only sell when the market clearly agrees the side is losing (cheap tokens)
        max_price = Config.MAX_LOSING_PRICE_TO_SELL
        if base_price > max_price:
            logger.info("SELL SKIP | price=%.4f > max_losing=%.2f (token not cheap enough)",
                        base_price, max_price)
            return

        sell_price = self.skew.compute_sell_price(base_price, aggressiveness)
        if sell_price < 0.05:
            logger.info("SELL SKIP | price=%.4f too low", sell_price)
            return

        logger.info("SELL ORDER | side=%s size=%.1f @ %.4f (base=%.4f aggr=%.3f)",
                     losing_side, sell_size, sell_price, base_price, aggressiveness)

        order = await self.orders.place_sell(token_id, sell_price, sell_size)
        if order:
            self._sell_placed_this_window += sell_size
            logger.info("SELL PLACED | order_id=%s (total_placed=%.1f/%.1f)",
                        order.order_id, self._sell_placed_this_window, max_sellable)
            self.on_event("sell",
                side=losing_side, size=order.size, price=sell_price,
                remaining_up=inventory.up_shares,
                remaining_down=inventory.down_shares,
            )
        else:
            logger.warning("SELL FAILED | CLOB order placement returned None")

    async def _wait_and_redeem(
        self, market: MarketInfo, inventory: WindowInventory,
        asset: str, timeframe: int
    ):
        """Wait for resolution, redeem, and record results."""
        while market.time_remaining > 0 and self._running:
            await asyncio.sleep(0.3)

        # Determine outcome from Binance (immediate — for UI display)
        outcome = None
        binance_price = self.binance.get_price(asset)
        if binance_price and market.strike_price > 0:
            outcome = "Up" if binance_price >= market.strike_price else "Down"

        if not outcome:
            outcome = "Up" if self._current_skew > 0 else "Down"

        self.on_event("resolved", outcome=outcome)

        # Merge immediately — doesn't require on-chain resolution
        merge_pairs = inventory.balanced_pairs
        if merge_pairs > 0 and inventory.usdc_from_merge == 0:
            success = await self.split_merge.merge(market.condition_id, merge_pairs)
            if success:
                inventory.apply_merge(merge_pairs)
                logger.info("MERGE OK | recovered $%.2f from %d pairs", merge_pairs, merge_pairs)
            else:
                logger.error("MERGE FAILED | %d pairs NOT recovered — counted as loss", merge_pairs)

        # REDEEM: Must wait for on-chain resolution first
        # Polymarket 5-min markets take 1-5 minutes to resolve after window ends
        winning_shares = inventory.up_shares if outcome == "Up" else inventory.down_shares
        if winning_shares > 0:
            redeem_success = False

            # Wait for on-chain resolution, then redeem (up to 5 minutes)
            for attempt in range(15):  # 15 attempts × 20s = 5 minutes max
                wait_secs = 10 if attempt == 0 else 20
                logger.info("REDEEM WAIT | attempt %d/15, waiting %ds for on-chain resolution...",
                           attempt + 1, wait_secs)
                await asyncio.sleep(wait_secs)

                # Check if market is resolved via API
                api_outcome = await self.poly_api.check_resolution(market.condition_id)
                if api_outcome:
                    logger.info("REDEEM | market resolved on-chain: %s (our prediction: %s)",
                               api_outcome, outcome)
                    # Update outcome to match on-chain reality
                    outcome = api_outcome
                    winning_shares = inventory.up_shares if outcome == "Up" else inventory.down_shares

                    if winning_shares <= 0:
                        logger.info("REDEEM SKIP | no winning shares after outcome update")
                        break

                    result_val = await self.split_merge.redeem(market.condition_id)
                    if result_val is not None:
                        inventory.apply_redeem(winning_shares, side=outcome)
                        self.on_event("redeem", shares=winning_shares, value=winning_shares)
                        logger.info("REDEEM OK | %s wins, redeemed %.1f shares", outcome, winning_shares)
                        redeem_success = True
                        break
                    else:
                        logger.warning("REDEEM TX FAILED | attempt %d, will retry...", attempt + 1)
                else:
                    # Not resolved yet — try redeem anyway (might work if resolution happened between checks)
                    if attempt >= 2:  # After 50s, start trying
                        result_val = await self.split_merge.redeem(market.condition_id)
                        if result_val is not None:
                            inventory.apply_redeem(winning_shares, side=outcome)
                            self.on_event("redeem", shares=winning_shares, value=winning_shares)
                            logger.info("REDEEM OK | redeemed %.1f shares (resolved between checks)", winning_shares)
                            redeem_success = True
                            break

            if not redeem_success:
                logger.error("REDEEM FAILED | gave up after 5 min — %.1f winning shares stuck. "
                            "Run recover.py later to reclaim them.", winning_shares)
                self.on_event("redeem_failed", shares=winning_shares, side=outcome)

        # Record result
        pnl = inventory.compute_pnl()
        result = WindowResult(
            market_id=market.condition_id, asset=asset, timeframe=timeframe,
            start_time=market.start_time.timestamp(), end_time=market.end_time.timestamp(),
            strike_price=market.strike_price, outcome=outcome,
            split_amount=inventory.split_amount, sells_proceeds=inventory.usdc_from_sells,
            buys_cost=inventory.usdc_spent_buying, merge_recovered=inventory.usdc_from_merge,
            redeem_value=inventory.usdc_from_redeem, pnl=pnl,
            num_sells=int(self.orders.total_sold), num_buys=int(self.orders.total_bought),
        )
        self.portfolio.record_window(result)
        self.portfolio.save_results()

        self.on_event("window_complete",
            pnl=pnl, sells=inventory.usdc_from_sells,
            spreads=inventory.usdc_from_sells - inventory.usdc_spent_buying,
            merge=inventory.usdc_from_merge, redeem=inventory.usdc_from_redeem,
            summary=inventory.summary(), daily_pnl=self.portfolio.daily_pnl,
            win_rate=self.portfolio.win_rate, windows=self.portfolio.windows_traded,
        )

        if hasattr(self.orders.executor, 'set_balance'):
            self.orders.executor.set_balance(self.portfolio.current_bankroll)

        self._phase = "idle"
        self._current_market = None
        self._current_inventory = None
