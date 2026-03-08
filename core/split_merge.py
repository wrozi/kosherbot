import logging
from typing import Optional, Protocol

logger = logging.getLogger(__name__)


class Executor(Protocol):
    async def split(self, condition_id: str, amount: float) -> bool: ...
    async def merge(self, condition_id: str, amount: float) -> bool: ...
    async def redeem(self, condition_id: str) -> Optional[float]: ...


class SplitMergeManager:
    """Handles Split, Merge, and Redeem operations for a market window."""

    def __init__(self, executor: Executor):
        self.executor = executor

    async def split(self, condition_id: str, amount: float) -> bool:
        logger.info(f"SPLIT: {amount} USDC -> {amount} Up + {amount} Down")
        success = await self.executor.split(condition_id, amount)
        if success:
            logger.info(f"SPLIT successful: {amount} shares each side")
        else:
            logger.error(f"SPLIT failed for {amount} USDC")
        return success

    async def merge(self, condition_id: str, amount: float) -> bool:
        if amount <= 0:
            return True
        logger.info(f"MERGE: {amount} balanced pairs -> ${amount:.2f} USDC")
        success = await self.executor.merge(condition_id, amount)
        if success:
            logger.info(f"MERGE successful: recovered ${amount:.2f} USDC")
        else:
            logger.error(f"MERGE failed for {amount} pairs")
        return success

    async def redeem(self, condition_id: str) -> Optional[float]:
        result = await self.executor.redeem(condition_id)
        if result is not None:
            logger.info(f"REDEEM: ${result:.2f} from winning shares")
        return result
