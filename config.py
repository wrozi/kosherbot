import os
from dotenv import load_dotenv

load_dotenv()


class Config:
    # Wallet
    PRIVATE_KEY: str = os.getenv("POLYMARKET_PRIVATE_KEY", "")
    API_KEY: str = os.getenv("POLYMARKET_API_KEY", "")
    API_SECRET: str = os.getenv("POLYMARKET_API_SECRET", "")
    API_PASSPHRASE: str = os.getenv("POLYMARKET_API_PASSPHRASE", "")

    # Mode
    TEST_MODE: bool = os.getenv("TEST_MODE", "true").lower() == "true"

    # Split
    BANKROLL: float = float(os.getenv("BANKROLL", "200"))
    SPLIT_AMOUNT: float = float(os.getenv("SPLIT_AMOUNT", "160"))

    # Orders
    ORDER_SIZE_MIN: int = int(os.getenv("ORDER_SIZE_MIN", "5"))
    ORDER_SIZE_MAX: int = int(os.getenv("ORDER_SIZE_MAX", "40"))

    # Skew — AGGRESSIVE like paper mode but with price protection
    SKEW_SENSITIVITY: float = float(os.getenv("SKEW_SENSITIVITY", "500"))
    SKEW_START_TIME_PCT: float = float(os.getenv("SKEW_START_TIME_PCT", "0.10"))   # Start selling at 10% (30s)
    AGGRESSIVE_SELL_TIME_PCT: float = float(os.getenv("AGGRESSIVE_SELL_TIME_PCT", "0.30"))  # Full aggressiveness by 30%

    # Merge/Redeem
    MERGE_TIME_PCT: float = float(os.getenv("MERGE_TIME_PCT", "0.75"))
    # Risk
    MAX_DAILY_LOSS_PCT: float = float(os.getenv("MAX_DAILY_LOSS_PCT", "20"))
    MAX_CONSECUTIVE_LOSSES: int = int(os.getenv("MAX_CONSECUTIVE_LOSSES", "4"))
    SIGNAL_CONFIDENCE_THRESHOLD: float = float(os.getenv("SIGNAL_CONFIDENCE_THRESHOLD", "0.02"))  # Low — pick a side early like paper

    # CRITICAL LIVE PROTECTION: Don't sell tokens priced above this
    # A token at 41c is NOT a clear loser — selling it is a coin flip
    # Only sell when the market clearly agrees the side is losing (< 35c)
    MAX_LOSING_PRICE_TO_SELL: float = float(os.getenv("MAX_LOSING_PRICE_TO_SELL", "0.45"))

    # Markets
    TRADE_BTC: bool = os.getenv("TRADE_BTC", "true").lower() == "true"
    TRADE_ETH: bool = os.getenv("TRADE_ETH", "true").lower() == "true"
    TRADE_SOL: bool = os.getenv("TRADE_SOL", "true").lower() == "true"
    MARKET_TIMEFRAMES: list[int] = [int(x) for x in os.getenv("MARKET_TIMEFRAMES", "5").split(",")]

    # Polygon
    POLYGON_RPC_URL: str = os.getenv("POLYGON_RPC_URL", "https://polygon-bor-rpc.publicnode.com")

    # Binance symbols
    BINANCE_SYMBOLS: dict[str, str] = {
        "BTC": "btcusdt",
        "ETH": "ethusdt",
        "SOL": "solusdt",
    }

    # Polymarket
    CLOB_BASE_URL: str = "https://clob.polymarket.com"
    GAMMA_BASE_URL: str = "https://gamma-api.polymarket.com"
    WS_URL: str = "wss://ws-subscriptions-clob.polymarket.com/ws/market"

    @classmethod
    def enabled_assets(cls) -> list[str]:
        assets = []
        if cls.TRADE_BTC:
            assets.append("BTC")
        if cls.TRADE_ETH:
            assets.append("ETH")
        if cls.TRADE_SOL:
            assets.append("SOL")
        return assets

    @classmethod
    def validate(cls):
        if not cls.TEST_MODE and not cls.PRIVATE_KEY:
            raise ValueError("POLYMARKET_PRIVATE_KEY required for live mode")
        if cls.SPLIT_AMOUNT > cls.BANKROLL:
            raise ValueError("SPLIT_AMOUNT cannot exceed BANKROLL")
        if cls.SPLIT_AMOUNT <= 0:
            raise ValueError("SPLIT_AMOUNT must be positive")
