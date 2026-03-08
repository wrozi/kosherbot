#!/bin/bash
# Deploy cleaned bot to your hkhkbot directory
# Usage: bash deploy.sh

BOT_DIR="$HOME/Documents/happybtcbots/hkhkbot"

if [ ! -d "$BOT_DIR" ]; then
    echo "ERROR: Bot directory not found: $BOT_DIR"
    exit 1
fi

# Backup first
BACKUP="$BOT_DIR.backup.$(date +%Y%m%d_%H%M%S)"
echo "Backing up to $BACKUP..."
cp -r "$BOT_DIR" "$BACKUP"

# Clear __pycache__ to avoid stale bytecode
find "$BOT_DIR" -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null

# Get the directory where this script lives
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# Copy all files (preserving .env and logs)
echo "Deploying cleaned bot..."
cp "$SCRIPT_DIR/config.py" "$BOT_DIR/config.py"
cp "$SCRIPT_DIR/main.py" "$BOT_DIR/main.py"
cp "$SCRIPT_DIR/core/market_maker.py" "$BOT_DIR/core/market_maker.py"
cp "$SCRIPT_DIR/core/skew_engine.py" "$BOT_DIR/core/skew_engine.py"
cp "$SCRIPT_DIR/core/inventory.py" "$BOT_DIR/core/inventory.py"
cp "$SCRIPT_DIR/core/portfolio.py" "$BOT_DIR/core/portfolio.py"
cp "$SCRIPT_DIR/core/risk.py" "$BOT_DIR/core/risk.py"
cp "$SCRIPT_DIR/core/split_merge.py" "$BOT_DIR/core/split_merge.py"
cp "$SCRIPT_DIR/core/order_manager.py" "$BOT_DIR/core/order_manager.py"
cp "$SCRIPT_DIR/data/binance_ws.py" "$BOT_DIR/data/binance_ws.py"
cp "$SCRIPT_DIR/data/polymarket_ws.py" "$BOT_DIR/data/polymarket_ws.py"
cp "$SCRIPT_DIR/data/polymarket_api.py" "$BOT_DIR/data/polymarket_api.py"
cp "$SCRIPT_DIR/execution/live_executor.py" "$BOT_DIR/execution/live_executor.py"
cp "$SCRIPT_DIR/execution/paper_executor.py" "$BOT_DIR/execution/paper_executor.py"
cp "$SCRIPT_DIR/ui/terminal.py" "$BOT_DIR/ui/terminal.py"

echo ""
echo "Done! Bot deployed to $BOT_DIR"
echo "Your .env and logs were preserved."
echo "Backup saved at: $BACKUP"
echo ""
echo "Run with: cd $BOT_DIR && python3 main.py"
