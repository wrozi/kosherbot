#!/usr/bin/env python3
"""
Polymarket Split-and-Sell Market-Making Bot
Strategy: Split -> Sell Losing Side -> Market-Make -> Merge -> Redeem
"""
import asyncio
import logging
import os
import signal
import sys
from datetime import date
from logging.handlers import RotatingFileHandler

from config import Config
from core.market_maker import MarketMaker
from core.order_manager import OrderManager
from core.portfolio import Portfolio
from core.risk import RiskManager
from core.skew_engine import SkewEngine
from core.split_merge import SplitMergeManager
from data.binance_ws import BinanceWS
from data.polymarket_api import PolymarketAPI
from data.polymarket_ws import PolymarketWS
from ui.terminal import TerminalUI

# Logging
os.makedirs("logs", exist_ok=True)
log_handler = RotatingFileHandler("logs/bot.log", maxBytes=10 * 1024 * 1024, backupCount=5)
log_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
logging.basicConfig(
    level=logging.INFO,
    handlers=[
        log_handler,
        logging.StreamHandler(sys.stdout) if not sys.stdout.isatty() else logging.NullHandler(),
    ],
)
logger = logging.getLogger(__name__)


async def main():
    Config.validate()

    # Shared components
    binance = BinanceWS()
    poly_ws = PolymarketWS()
    poly_api = PolymarketAPI()
    portfolio = Portfolio()
    portfolio.initialize(Config.BANKROLL)
    risk = RiskManager(portfolio)
    skew_engine = SkewEngine()
    ui = TerminalUI(portfolio, binance, test_mode=Config.TEST_MODE)

    # Create executor + order manager per asset
    enabled = Config.enabled_assets()
    makers: list[MarketMaker] = []

    for asset in enabled:
        if Config.TEST_MODE:
            from execution.paper_executor import PaperExecutor
            executor = PaperExecutor(polymarket_ws=poly_ws)
            executor.set_balance(Config.BANKROLL / len(enabled))
        else:
            from execution.live_executor import LiveExecutor
            executor = LiveExecutor()
            await executor.initialize()

        order_manager = OrderManager(executor)
        split_merge = SplitMergeManager(executor)
        mm = MarketMaker(
            binance_ws=binance, polymarket_ws=poly_ws,
            polymarket_api=poly_api, order_manager=order_manager,
            split_merge=split_merge, portfolio=portfolio,
            risk=risk, skew_engine=skew_engine,
            on_event=lambda event_type, **kw: ui.handle_event(event_type, **kw),
        )
        if hasattr(executor, 'on_fill'):
            executor.on_fill(mm._on_fill)
        makers.append(mm)

    # Live mode: check balances at startup
    if not Config.TEST_MODE and makers:
        executor = makers[0].orders.executor
        if hasattr(executor, 'check_balances'):
            balances = await executor.check_balances()
            ui.set_matic_balance(balances["matic"])
            if balances["matic"] < 0.1:
                ui.alert(f"Low MATIC: {balances['matic']:.4f}")
            if balances["usdc"] < Config.SPLIT_AMOUNT:
                ui.alert(f"USDC ({balances['usdc']:.2f}) < split ({Config.SPLIT_AMOUNT})")

    # Start data feeds
    await poly_api.start()
    asyncio.create_task(poly_ws.start())
    symbols = {a: Config.BINANCE_SYMBOLS[a] for a in enabled}
    await binance.start(symbols)

    # Wait for Binance price
    import time as _time
    _start = _time.time()
    while _time.time() - _start < 10:
        if binance.get_price("BTC"):
            break
        await asyncio.sleep(0.5)

    if binance.get_price("BTC"):
        logger.info(f"Binance price: ${binance.get_price('BTC'):,.2f}")

    # Start UI
    ui.start()
    mode_str = "TEST" if Config.TEST_MODE else "LIVE"
    ui.log(f"[bold magenta]Bot started in {mode_str} mode[/bold magenta]")
    ui.log(f"[dim]Bankroll: ${Config.BANKROLL:,.2f} | Split: ${Config.SPLIT_AMOUNT:,.2f}[/dim]")
    ui.log(f"[dim]Assets: {', '.join(enabled)} | Timeframes: {Config.MARKET_TIMEFRAMES}[/dim]")

    # Graceful shutdown
    shutdown_event = asyncio.Event()
    def handle_shutdown():
        ui.alert("Shutdown signal received...")
        shutdown_event.set()
    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, handle_shutdown)
        except NotImplementedError:
            pass

    # Run market makers
    tasks = []
    for i, asset in enumerate(enabled):
        for tf in Config.MARKET_TIMEFRAMES:
            tasks.append(asyncio.create_task(makers[i].run(asset, tf)))

    # UI refresh loop
    current_date = date.today()
    async def refresh_loop():
        nonlocal current_date
        while not shutdown_event.is_set():
            today = date.today()
            if today != current_date:
                portfolio.save_results()
                portfolio.reset_daily()
                risk.reset()
                current_date = today
                ui.log("[bold magenta]Daily stats reset[/bold magenta]")
            for mm in makers:
                if mm.current_market:
                    ui.update_market(mm.current_market)
                    ui.update_inventory(mm.current_inventory)
                    ui.update_phase(mm.phase)
                    ui.update_orders(len(mm.orders.active_orders))
                    break
            ui.refresh()
            await asyncio.sleep(0.5)

    refresh_task = asyncio.create_task(refresh_loop())
    await shutdown_event.wait()

    # Cleanup
    for mm in makers:
        await mm.stop()
    for task in tasks:
        task.cancel()
    refresh_task.cancel()
    await binance.stop()
    await poly_ws.stop()
    await poly_api.stop()
    portfolio.save_results()
    ui.stop()
    logger.info(f"Bot stopped. Final P&L: ${portfolio.daily_pnl:+.2f}")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nBot stopped by user.")
    except Exception as e:
        print(f"\nFatal error: {e}")
        logger.exception("Fatal error")
        sys.exit(1)
