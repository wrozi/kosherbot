from dataclasses import dataclass


@dataclass
class WindowInventory:
    """Tracks Up/Down share inventory for a single market window."""

    up_shares: float = 0
    down_shares: float = 0
    split_amount: float = 0
    usdc_from_sells: float = 0
    usdc_from_merge: float = 0
    usdc_from_redeem: float = 0
    usdc_spent_buying: float = 0

    @property
    def balanced_pairs(self) -> float:
        return min(self.up_shares, self.down_shares)

    @property
    def excess_up(self) -> float:
        return max(0, self.up_shares - self.down_shares)

    @property
    def excess_down(self) -> float:
        return max(0, self.down_shares - self.up_shares)

    def apply_split(self, amount: float):
        self.up_shares += amount
        self.down_shares += amount
        self.split_amount = amount

    def apply_sell(self, side: str, size: float, price: float):
        if side == "Up":
            self.up_shares = max(0, self.up_shares - size)
        else:
            self.down_shares = max(0, self.down_shares - size)
        self.usdc_from_sells += size * price

    def apply_buy(self, side: str, size: float, price: float):
        if side == "Up":
            self.up_shares += size
        else:
            self.down_shares += size
        self.usdc_spent_buying += size * price

    def apply_merge(self, amount: float):
        amount = min(amount, self.balanced_pairs)
        self.up_shares -= amount
        self.down_shares -= amount
        self.usdc_from_merge += amount

    def apply_redeem(self, amount: float, side: str = "Up"):
        self.usdc_from_redeem += amount
        if side == "Up":
            self.up_shares = max(0, self.up_shares - amount)
        else:
            self.down_shares = max(0, self.down_shares - amount)

    def compute_pnl(self) -> float:
        total_received = self.usdc_from_sells + self.usdc_from_merge + self.usdc_from_redeem
        total_spent = self.split_amount + self.usdc_spent_buying
        return total_received - total_spent

    def summary(self) -> dict:
        return {
            "split": self.split_amount,
            "up_shares": self.up_shares,
            "down_shares": self.down_shares,
            "balanced_pairs": self.balanced_pairs,
            "sells_proceeds": self.usdc_from_sells,
            "buys_cost": self.usdc_spent_buying,
            "merge_recovered": self.usdc_from_merge,
            "redeem_value": self.usdc_from_redeem,
            "pnl": self.compute_pnl(),
        }
