"""
Live Executor – on-chain splits/merges/redeems via Gnosis Safe proxy wallet
+ CLOB limit orders via py-clob-client

CRITICAL: Splits/merges/redeems MUST go through the CTF contract directly,
NOT the NegRiskAdapter. The NegRiskAdapter creates different internal token IDs
that don't match CLOB token IDs, causing "SafeMath: subtraction overflow" errors.

Architecture:
- Proxy wallet (Gnosis Safe 1-of-1) holds all funds
- Signer EOA signs transactions and pays gas
- All on-chain ops route through Safe.execTransaction with ECDSA signatures
- CLOB orders use funder=proxy_address with signature_type=2

CTF splitPosition params:
  collateralToken = USDC address
  parentCollectionId = bytes32(0) for CLOB tokens
  conditionId = market condition ID
  partition = [1, 2] for binary YES/NO
  amount = USDC amount in raw units (6 decimals)

Contract addresses (Polygon):
  CTF: 0x4D97DCd97eC945f40cF65F87097ACe5EA0476045
  NEG_RISK_CTF_EXCHANGE: 0xC5d563A36AE78145C45a50134d48A1215220f80a
  USDC: 0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174
"""

import asyncio
import logging
import os
import time
from typing import Callable, Optional

from web3 import Web3
from py_clob_client.client import ClobClient
from py_clob_client.clob_types import OrderArgs, MarketOrderArgs, OrderType
from py_clob_client.order_builder.constants import BUY, SELL

log = logging.getLogger(__name__)

# ── Contract addresses (Polygon mainnet) ──────────────────────
# CTF = Conditional Tokens Framework — the ERC1155 token + split/merge contract
CTF_ADDRESS       = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
# Exchange for neg-risk markets (CLOB orders settle here)
NEG_RISK_EXCHANGE = "0xC5d563A36AE78145C45a50134d48A1215220f80a"
# USDC on Polygon (6 decimals)
USDC_ADDRESS      = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"

MAX_UINT256 = 2**256 - 1
ZERO_ADDR = "0x0000000000000000000000000000000000000000"
ZERO_BYTES32 = b'\x00' * 32  # parentCollectionId = bytes32(0)
BINARY_PARTITION = [1, 2]     # YES=1, NO=2 for binary markets

# ── ABIs ──────────────────────────────────────────────────────

# CTF contract — splitPosition, mergePositions, redeemPositions (5-param / 4-param versions)
CTF_ABI = [
    # splitPosition(IERC20 collateralToken, bytes32 parentCollectionId, bytes32 conditionId, uint256[] partition, uint256 amount)
    {
        "inputs": [
            {"name": "collateralToken", "type": "address"},
            {"name": "parentCollectionId", "type": "bytes32"},
            {"name": "conditionId", "type": "bytes32"},
            {"name": "partition", "type": "uint256[]"},
            {"name": "amount", "type": "uint256"},
        ],
        "name": "splitPosition",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    # mergePositions(IERC20 collateralToken, bytes32 parentCollectionId, bytes32 conditionId, uint256[] partition, uint256 amount)
    {
        "inputs": [
            {"name": "collateralToken", "type": "address"},
            {"name": "parentCollectionId", "type": "bytes32"},
            {"name": "conditionId", "type": "bytes32"},
            {"name": "partition", "type": "uint256[]"},
            {"name": "amount", "type": "uint256"},
        ],
        "name": "mergePositions",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    # redeemPositions(IERC20 collateralToken, bytes32 parentCollectionId, bytes32 conditionId, uint256[] indexSets)
    {
        "inputs": [
            {"name": "collateralToken", "type": "address"},
            {"name": "parentCollectionId", "type": "bytes32"},
            {"name": "conditionId", "type": "bytes32"},
            {"name": "indexSets", "type": "uint256[]"},
        ],
        "name": "redeemPositions",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    # ERC1155 setApprovalForAll (CTF is also an ERC1155)
    {
        "inputs": [
            {"name": "operator", "type": "address"},
            {"name": "approved", "type": "bool"},
        ],
        "name": "setApprovalForAll",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    # ERC1155 isApprovedForAll
    {
        "inputs": [
            {"name": "account", "type": "address"},
            {"name": "operator", "type": "address"},
        ],
        "name": "isApprovedForAll",
        "outputs": [{"name": "", "type": "bool"}],
        "stateMutability": "view",
        "type": "function",
    },
]

USDC_ABI = [
    {"inputs": [{"name": "spender", "type": "address"}, {"name": "amount", "type": "uint256"}], "name": "approve", "outputs": [{"name": "", "type": "bool"}], "stateMutability": "nonpayable", "type": "function"},
    {"inputs": [{"name": "owner", "type": "address"}, {"name": "spender", "type": "address"}], "name": "allowance", "outputs": [{"name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "account", "type": "address"}], "name": "balanceOf", "outputs": [{"name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
]

# Gnosis Safe ABI
SAFE_ABI = [
    {"inputs": [{"name": "to", "type": "address"}, {"name": "value", "type": "uint256"}, {"name": "data", "type": "bytes"}, {"name": "operation", "type": "uint8"}, {"name": "safeTxGas", "type": "uint256"}, {"name": "baseGas", "type": "uint256"}, {"name": "gasPrice", "type": "uint256"}, {"name": "gasToken", "type": "address"}, {"name": "refundReceiver", "type": "address"}, {"name": "signatures", "type": "bytes"}], "name": "execTransaction", "outputs": [{"name": "success", "type": "bool"}], "stateMutability": "payable", "type": "function"},
    {"inputs": [], "name": "nonce", "outputs": [{"name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "getThreshold", "outputs": [{"name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "getOwners", "outputs": [{"name": "", "type": "address[]"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "to", "type": "address"}, {"name": "value", "type": "uint256"}, {"name": "data", "type": "bytes"}, {"name": "operation", "type": "uint8"}, {"name": "safeTxGas", "type": "uint256"}, {"name": "baseGas", "type": "uint256"}, {"name": "gasPrice", "type": "uint256"}, {"name": "gasToken", "type": "address"}, {"name": "refundReceiver", "type": "address"}, {"name": "_nonce", "type": "uint256"}], "name": "getTransactionHash", "outputs": [{"name": "", "type": "bytes32"}], "stateMutability": "view", "type": "function"},
]


class LiveExecutor:
    """Handles on-chain ops via Gnosis Safe proxy + CLOB orders.

    Key concepts:
    - PROXY wallet (Gnosis Safe) holds all funds
    - SIGNER wallet (EOA) signs transactions and pays gas
    - Split/merge/redeem go through CTF contract directly (NOT NegRiskAdapter)
    - CLOB orders use py-clob-client with funder=proxy, signature_type=2
    """

    def __init__(self):

        # Web3 setup — try multiple RPCs for reliability
        rpc = os.getenv("POLYGON_RPC_URL", "")
        rpc_candidates = [rpc] if rpc else []
        rpc_candidates += [
            "https://polygon-rpc.com",
            "https://rpc.ankr.com/polygon",
            "https://1rpc.io/matic",
        ]
        self.w3 = None
        for url in rpc_candidates:
            if not url:
                continue
            try:
                _w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 15}))
                if _w3.is_connected():
                    self.w3 = _w3
                    log.info("Connected to RPC: %s", url)
                    break
            except Exception:
                continue
        if not self.w3:
            self.w3 = Web3(Web3.HTTPProvider("https://polygon-rpc.com"))

        # Signer wallet (EOA) — signs transactions, pays gas
        self.private_key = os.getenv("POLYMARKET_PRIVATE_KEY", "")
        if not self.private_key:
            self.private_key = os.getenv("PRIVATE_KEY", "")
        self.account = self.w3.eth.account.from_key(self.private_key)
        self.address = self.account.address

        # Proxy wallet (Gnosis Safe) — holds all funds
        self.proxy_address = os.getenv("POLYMARKET_PROXY_ADDRESS", "")
        if not self.proxy_address:
            raise ValueError("POLYMARKET_PROXY_ADDRESS is required (your Polymarket proxy wallet)")
        self.proxy_address = Web3.to_checksum_address(self.proxy_address)

        self._last_nonce = None
        self._fill_callbacks: list[Callable] = []
        self._cached_gas_price = None
        self._gas_price_time = 0

        # Contract instances
        self.usdc = self.w3.eth.contract(
            address=Web3.to_checksum_address(USDC_ADDRESS), abi=USDC_ABI,
        )
        self.ctf = self.w3.eth.contract(
            address=Web3.to_checksum_address(CTF_ADDRESS), abi=CTF_ABI,
        )
        self.safe = self.w3.eth.contract(
            address=self.proxy_address, abi=SAFE_ABI,
        )

        # CLOB client — initialized in initialize()
        self._clob_host = os.getenv("CLOB_API_URL", "https://clob.polymarket.com")
        self._chain_id = int(os.getenv("CHAIN_ID", "137"))
        self.clob = None

        self._initialized = False

    # ── Async initialization ──────────────────────────────────
    async def initialize(self):
        if self._initialized:
            return

        if not self.w3.is_connected():
            raise RuntimeError("Cannot connect to Polygon RPC")

        log.info("Connected to Polygon | Signer: %s | Proxy: %s",
                 self.address, self.proxy_address)

        loop = asyncio.get_event_loop()

        # Verify Safe ownership
        try:
            owners = await loop.run_in_executor(None, self.safe.functions.getOwners().call)
            threshold = await loop.run_in_executor(None, self.safe.functions.getThreshold().call)
            log.info("Safe owners: %s | Threshold: %d", owners, threshold)
            if self.address.lower() not in [o.lower() for o in owners]:
                log.error("CRITICAL: Signer %s is NOT a Safe owner! Owners: %s", self.address, owners)
            else:
                log.info("Signer confirmed as Safe owner")
        except Exception as e:
            log.warning("Could not verify Safe: %s (might not be standard Gnosis Safe)", e)

        # Set up approvals via Safe
        try:
            await loop.run_in_executor(None, self._ensure_proxy_approvals)
        except Exception as e:
            log.error("Approval setup failed: %s", e)

        # Setup CLOB client
        await self._setup_clob_client()

        # Log balances
        try:
            balances = await self.check_balances()
            log.info("Balances — MATIC: %.4f (signer) | USDC: $%.2f (proxy)",
                     balances["matic"], balances["usdc"])
        except Exception as e:
            log.warning("Could not fetch balances: %s", e)

        self._initialized = True

    async def _setup_clob_client(self):
        api_key = os.getenv("POLYMARKET_API_KEY", "")
        api_secret = os.getenv("POLYMARKET_API_SECRET", "")
        api_passphrase = os.getenv("POLYMARKET_API_PASSPHRASE", "")

        if api_key and api_secret and api_passphrase:
            from py_clob_client.clob_types import ApiCreds
            creds = ApiCreds(
                api_key=api_key, api_secret=api_secret, api_passphrase=api_passphrase,
            )
            self.clob = ClobClient(
                self._clob_host, key=self.private_key, chain_id=self._chain_id,
                creds=creds, funder=self.proxy_address, signature_type=2,
            )
            log.info("CLOB client initialized with provided API credentials")
        else:
            log.info("No CLOB API creds — attempting to derive...")
            try:
                temp_client = ClobClient(
                    self._clob_host, key=self.private_key, chain_id=self._chain_id,
                    funder=self.proxy_address, signature_type=2,
                )
                loop = asyncio.get_event_loop()
                # Use create_or_derive_api_creds (recommended by Polymarket docs)
                try:
                    creds = await loop.run_in_executor(None, temp_client.create_or_derive_api_creds)
                except AttributeError:
                    creds = await loop.run_in_executor(None, temp_client.derive_api_key)
                log.info("Derived CLOB API credentials successfully")

                self.clob = ClobClient(
                    self._clob_host, key=self.private_key, chain_id=self._chain_id,
                    creds=creds, funder=self.proxy_address, signature_type=2,
                )
                # Also explicitly set creds on the client
                try:
                    self.clob.set_api_creds(creds)
                except Exception:
                    pass
            except Exception as e:
                log.warning("Could not derive CLOB API creds: %s", e)
                self.clob = ClobClient(
                    self._clob_host, key=self.private_key, chain_id=self._chain_id,
                    funder=self.proxy_address, signature_type=2,
                )

    async def check_balances(self) -> dict:
        matic_wei = self.w3.eth.get_balance(self.address)
        matic = float(self.w3.from_wei(matic_wei, "ether"))
        usdc_raw = self.usdc.functions.balanceOf(self.proxy_address).call()
        usdc = usdc_raw / 1e6
        return {"matic": matic, "usdc": usdc}

    def on_fill(self, callback: Callable):
        self._fill_callbacks.append(callback)

    # ── Call-data encoding ────────────────────────────────────
    def _encode_fn_call(self, contract, fn_name: str, args: list) -> bytes:
        """Encode a contract function call to raw bytes."""
        try:
            hex_data = contract.encodeABI(fn_name=fn_name, args=args)
        except (AttributeError, TypeError):
            fn = getattr(contract.functions, fn_name)(*args)
            try:
                hex_data = fn._encode_transaction_data()
            except AttributeError:
                tx = fn.build_transaction({
                    "from": self.address, "gas": 0, "gasPrice": 0, "nonce": 0,
                })
                hex_data = tx["data"]
        if isinstance(hex_data, bytes):
            return hex_data
        return bytes.fromhex(str(hex_data).replace("0x", ""))

    # ── Proxy approvals via Safe ──────────────────────────────
    def _ensure_proxy_approvals(self):
        """Ensure proxy has approved USDC and CTF tokens to the correct contracts.

        Required approvals:
        1. USDC → CTF contract (for splitPosition)
        2. CTF tokens → NEG_RISK_EXCHANGE (for CLOB sell orders)
        3. USDC → NEG_RISK_EXCHANGE (for CLOB buy orders)
        """
        ctf_addr = Web3.to_checksum_address(CTF_ADDRESS)
        exchange_addr = Web3.to_checksum_address(NEG_RISK_EXCHANGE)

        # 1. USDC approval: proxy → CTF contract (for splits)
        self._ensure_usdc_approval(ctf_addr, "CTF (for splits)")

        # 2. CTF ERC1155 approval: proxy → Exchange (for CLOB sells)
        self._ensure_ctf_approval(exchange_addr, "Exchange (for sells)")

        # 3. USDC approval: proxy → Exchange (for CLOB buys)
        self._ensure_usdc_approval(exchange_addr, "Exchange (for buys)")

    def _ensure_usdc_approval(self, spender: str, label: str):
        try:
            current = self.usdc.functions.allowance(self.proxy_address, spender).call()
            if current < 10**12:
                log.info("Approving USDC: proxy → %s (%s)...", spender[:10], label)
                call_data = self._encode_fn_call(
                    self.usdc, "approve", [spender, MAX_UINT256]
                )
                tx_hash = self._exec_safe_tx(
                    Web3.to_checksum_address(USDC_ADDRESS), call_data,
                    f"USDC_approve→{label}"
                )
                log.info("USDC approved for %s: %s", label, tx_hash)
            else:
                log.info("USDC already approved for %s (allowance: %d)", label, current)
        except Exception as e:
            log.error("USDC approval for %s FAILED: %s", label, e)

    def _ensure_ctf_approval(self, operator: str, label: str):
        try:
            approved = self.ctf.functions.isApprovedForAll(
                self.proxy_address, operator
            ).call()
            if not approved:
                log.info("Approving CTF: proxy → %s (%s)...", operator[:10], label)
                call_data = self._encode_fn_call(
                    self.ctf, "setApprovalForAll", [operator, True]
                )
                tx_hash = self._exec_safe_tx(
                    Web3.to_checksum_address(CTF_ADDRESS), call_data,
                    f"CTF_approve→{label}"
                )
                log.info("CTF approved for %s: %s", label, tx_hash)
            else:
                log.info("CTF already approved for %s", label)
        except Exception as e:
            log.error("CTF approval for %s FAILED: %s", label, e)

    # ── ECDSA signing for Gnosis Safe ─────────────────────────
    def _ecdsa_sign_safe_hash(self, safe_tx_hash: bytes) -> bytes:
        """Sign Safe transaction hash using standard ECDSA (v=27 or v=28)."""
        try:
            signed = self.account.unsafe_sign_hash(safe_tx_hash)
        except AttributeError:
            try:
                signed = self.account.signHash(safe_tx_hash)
            except AttributeError:
                from eth_account import Account
                signed = Account._sign_hash(safe_tx_hash, self.private_key)

        r_bytes = signed.r.to_bytes(32, "big")
        s_bytes = signed.s.to_bytes(32, "big")
        v_byte = bytes([signed.v])  # 27 or 28
        return r_bytes + s_bytes + v_byte

    # ── Gnosis Safe execTransaction ───────────────────────────
    def _exec_safe_tx(self, to: str, call_data: bytes, label: str = "") -> str:
        """Execute a transaction through the Gnosis Safe proxy.

        1. Get Safe nonce
        2. Compute Safe transaction hash
        3. ECDSA sign with owner's private key
        4. Call execTransaction from signer EOA
        """
        to_addr = Web3.to_checksum_address(to)
        zero = Web3.to_checksum_address(ZERO_ADDR)

        safe_nonce = self.safe.functions.nonce().call()
        log.info("[%s] Safe nonce: %d", label, safe_nonce)

        safe_tx_hash = self.safe.functions.getTransactionHash(
            to_addr, 0, call_data, 0,   # to, value, data, operation
            0, 0, 0,                      # safeTxGas, baseGas, gasPrice
            zero, zero,                   # gasToken, refundReceiver
            safe_nonce,
        ).call()
        log.info("[%s] Safe tx hash: %s", label, safe_tx_hash.hex())

        sig = self._ecdsa_sign_safe_hash(safe_tx_hash)
        log.info("[%s] Signed: v=%d", label, sig[64])

        tx = self.safe.functions.execTransaction(
            to_addr, 0, call_data, 0,
            0, 0, 0,
            zero, zero,
            sig,
        ).build_transaction(self._tx_params(gas=800_000))

        return self._sign_and_send(tx, label or "safe_exec")

    # ── On-chain: Split via CTF directly ──────────────────────
    async def split(self, condition_id: str, amount: float) -> bool:
        """Split USDC into YES + NO tokens.

        Calls CTF.splitPosition(USDC, bytes32(0), conditionId, [1,2], amount)
        through the Gnosis Safe proxy.
        """
        try:
            amount_raw = int(amount * 1e6)  # USDC has 6 decimals
            condition_bytes = bytes.fromhex(condition_id.replace("0x", ""))

            log.info("SPLIT: $%.2f (raw: %d) | condition: %s",
                     amount, amount_raw, condition_id[:20] + "...")

            # CTF.splitPosition(collateralToken, parentCollectionId, conditionId, partition, amount)
            call_data = self._encode_fn_call(
                self.ctf, "splitPosition",
                [
                    Web3.to_checksum_address(USDC_ADDRESS),  # collateralToken
                    ZERO_BYTES32,                              # parentCollectionId (bytes32(0))
                    condition_bytes,                           # conditionId
                    BINARY_PARTITION,                          # partition [1, 2]
                    amount_raw,                                # amount
                ]
            )
            log.info("SPLIT call_data: %s... (%d bytes)", call_data[:10].hex(), len(call_data))

            loop = asyncio.get_event_loop()
            tx_hash = await loop.run_in_executor(
                None, self._exec_safe_tx,
                Web3.to_checksum_address(CTF_ADDRESS),  # Call CTF contract directly
                call_data, "SPLIT"
            )
            log.info("SPLIT OK: $%.2f via CTF+Safe | tx: %s", amount, tx_hash)
            return True
        except Exception as e:
            log.error("SPLIT FAILED ($%.2f): %s", amount, e, exc_info=True)
            return False

    # ── On-chain: Merge via CTF directly ──────────────────────
    async def merge(self, condition_id: str, amount: float) -> bool:
        """Merge YES + NO tokens back into USDC.

        Calls CTF.mergePositions(USDC, bytes32(0), conditionId, [1,2], amount)
        through the Gnosis Safe proxy.
        """
        try:
            amount_raw = int(amount * 1e6)
            condition_bytes = bytes.fromhex(condition_id.replace("0x", ""))

            call_data = self._encode_fn_call(
                self.ctf, "mergePositions",
                [
                    Web3.to_checksum_address(USDC_ADDRESS),
                    ZERO_BYTES32,
                    condition_bytes,
                    BINARY_PARTITION,
                    amount_raw,
                ]
            )

            loop = asyncio.get_event_loop()
            tx_hash = await loop.run_in_executor(
                None, self._exec_safe_tx,
                Web3.to_checksum_address(CTF_ADDRESS),
                call_data, "MERGE"
            )
            log.info("MERGE OK: %.2f pairs via CTF+Safe | tx: %s", amount, tx_hash)
            return True
        except Exception as e:
            log.error("MERGE FAILED (%.2f pairs): %s", amount, e, exc_info=True)
            return False

    # ── On-chain: Redeem via CTF directly ─────────────────────
    async def redeem(self, condition_id: str) -> Optional[float]:
        """Redeem winning tokens for USDC after market resolution.

        Calls CTF.redeemPositions(USDC, bytes32(0), conditionId, [1,2])
        through the Gnosis Safe proxy.
        """
        try:
            condition_bytes = bytes.fromhex(condition_id.replace("0x", ""))

            call_data = self._encode_fn_call(
                self.ctf, "redeemPositions",
                [
                    Web3.to_checksum_address(USDC_ADDRESS),
                    ZERO_BYTES32,
                    condition_bytes,
                    BINARY_PARTITION,  # indexSets [1, 2]
                ]
            )

            loop = asyncio.get_event_loop()
            tx_hash = await loop.run_in_executor(
                None, self._exec_safe_tx,
                Web3.to_checksum_address(CTF_ADDRESS),
                call_data, "REDEEM"
            )
            log.info("REDEEM OK: %s via CTF+Safe | tx: %s", condition_id[:16], tx_hash)
            return 0.0
        except Exception as e:
            log.error("REDEEM FAILED (%s): %s", condition_id[:16], e, exc_info=True)
            return None

    # ── CLOB: Place limit order ───────────────────────────────
    async def place_limit_order(
        self, token_id: str, side: str, price: float, size: float,
        post_only: bool = False
    ) -> Optional[str]:
        if not self.clob:
            log.error("CLOB client not initialized")
            return None
        try:
            clob_side = BUY if side.lower() == "buy" else SELL
            order_args = OrderArgs(
                price=price, size=round(size, 2), side=clob_side, token_id=token_id,
            )
            loop = asyncio.get_event_loop()
            signed_order = await loop.run_in_executor(None, self.clob.create_order, order_args)
            resp = await loop.run_in_executor(
                None, self.clob.post_order, signed_order, OrderType.GTC, post_only
            )
            order_id = resp.get("orderID") or resp.get("id") or str(resp)
            log.info("ORDER %s: %s %.2f @ %.4f %s| id: %s",
                     side.upper(), token_id[:8], size, price,
                     "(post_only) " if post_only else "", order_id)
            return order_id
        except Exception as e:
            err_msg = str(e)
            # If post_only was rejected (would cross spread), retry without it
            if post_only and ("would cross" in err_msg.lower() or "reject" in err_msg.lower()):
                log.info("POST_ONLY rejected (would cross spread), retrying as regular GTC")
                return await self.place_limit_order(token_id, side, price, size, post_only=False)
            log.error("ORDER FAILED (%s %.2f @ %.4f): %s", side, size, price, e)
            return None

    # ── CLOB: Place FAK (Fill-and-Kill) market sell ──────────
    async def place_fak_order(
        self, token_id: str, side: str, size: float, price: float = 0
    ) -> Optional[str]:
        """Place a Fill-and-Kill order — fills what's available immediately, cancels rest.
        Use for emergency end-of-window sells when GTC hasn't filled."""
        if not self.clob:
            log.error("CLOB client not initialized")
            return None
        try:
            clob_side = BUY if side.lower() == "buy" else SELL
            order_args = MarketOrderArgs(
                token_id=token_id, amount=round(size, 2), side=clob_side,
                price=price, order_type=OrderType.FAK,
            )
            loop = asyncio.get_event_loop()
            signed_order = await loop.run_in_executor(
                None, self.clob.create_market_order, order_args
            )
            resp = await loop.run_in_executor(
                None, self.clob.post_order, signed_order, OrderType.FAK
            )
            order_id = resp.get("orderID") or resp.get("id") or str(resp)
            log.info("FAK ORDER %s: %s %.2f @ %.4f | id: %s",
                     side.upper(), token_id[:8], size, price, order_id)
            return order_id
        except Exception as e:
            log.error("FAK ORDER FAILED (%s %.2f): %s", side, size, e)
            return None

    # ── CLOB: REST API price fallback ─────────────────────────
    async def get_last_trade_price(self, token_id: str) -> Optional[float]:
        """Fetch last trade price from REST API — fallback when WS is stale."""
        if not self.clob:
            return None
        try:
            loop = asyncio.get_event_loop()
            resp = await loop.run_in_executor(
                None, self.clob.get_last_trade_price, token_id
            )
            price = float(resp.get("price", 0))
            if price > 0:
                log.info("REST last_trade_price for %s: %.4f", token_id[:8], price)
                return price
            return None
        except Exception as e:
            log.warning("get_last_trade_price(%s) failed: %s", token_id[:8], e)
            return None

    async def get_orderbook_rest(self, token_id: str) -> Optional[dict]:
        """Fetch orderbook from REST API — fallback when WS is stale."""
        if not self.clob:
            return None
        try:
            loop = asyncio.get_event_loop()
            book = await loop.run_in_executor(
                None, self.clob.get_order_book, token_id
            )
            if book:
                return {
                    "best_bid": float(book.bids[0].price) if book.bids else None,
                    "best_ask": float(book.asks[0].price) if book.asks else None,
                    "last_trade": float(book.last_trade_price) if book.last_trade_price else None,
                }
            return None
        except Exception as e:
            log.warning("get_orderbook_rest(%s) failed: %s", token_id[:8], e)
            return None

    async def cancel_order(self, order_id: str) -> bool:
        if not self.clob:
            return False
        try:
            loop = asyncio.get_event_loop()
            resp = await loop.run_in_executor(None, self.clob.cancel, order_id)
            log.info("CANCEL: %s | %s", order_id, resp)
            # Check if actually cancelled vs already filled
            if isinstance(resp, dict):
                not_canceled = resp.get("not_canceled", {})
                if not_canceled:
                    log.warning("CANCEL MISSED: %s not cancelled (may be filled already)", order_id)
                    return False
            return True
        except Exception as e:
            log.error("CANCEL FAILED (%s): %s", order_id, e)
            return False

    async def cancel_all(self) -> bool:
        if not self.clob:
            return False
        try:
            loop = asyncio.get_event_loop()
            resp = await loop.run_in_executor(None, self.clob.cancel_all)
            log.info("CANCEL ALL: %s", resp)
            return True
        except Exception as e:
            log.error("CANCEL ALL FAILED: %s", e)
            return False

    async def get_order_status(self, order_id: str) -> Optional[dict]:
        if not self.clob:
            return None
        try:
            loop = asyncio.get_event_loop()
            return await loop.run_in_executor(None, self.clob.get_order, order_id)
        except Exception as e:
            log.warning("get_order_status(%s): %s", order_id, e)
            return None

    # ── Internal helpers ──────────────────────────────────────
    def _get_signer_nonce(self) -> int:
        """Get the correct nonce for the signer EOA.
        Uses only confirmed count + local tracking to avoid stale pending data.
        """
        confirmed = self.w3.eth.get_transaction_count(self.address, "latest")
        nonce = confirmed
        if self._last_nonce is not None and self._last_nonce >= confirmed:
            nonce = self._last_nonce + 1
        self._last_nonce = nonce
        log.debug("Signer nonce: confirmed=%d, using=%d", confirmed, nonce)
        return nonce

    def _get_gas_price(self) -> int:
        """Get gas price — cached for 10s to avoid extra RPC calls."""
        now = time.time()
        if self._cached_gas_price and (now - self._gas_price_time) < 10:
            return self._cached_gas_price
        try:
            base = self.w3.eth.gas_price
            boosted = int(base * 1.5)
            floor = self.w3.to_wei(35, "gwei")
            cap = self.w3.to_wei(300, "gwei")
            result = max(floor, min(boosted, cap))
            self._cached_gas_price = result
            self._gas_price_time = now
            return result
        except Exception:
            return self._cached_gas_price or self.w3.to_wei(50, "gwei")

    def _tx_params(self, gas: int = 300_000) -> dict:
        return {
            "from": self.address,
            "nonce": self._get_signer_nonce(),
            "gas": gas,
            "gasPrice": self._get_gas_price(),
            "value": 0,
            "chainId": self._chain_id,
        }

    def _sign_and_send(self, tx: dict, label: str, retries: int = 2) -> str:
        last_error = None
        for attempt in range(retries + 1):
            try:
                if attempt > 0:
                    log.info("[%s] retry %d/%d", label, attempt, retries)
                    self._last_nonce = None  # Reset to get fresh confirmed nonce
                    time.sleep(3)
                    fresh = self._tx_params(gas=tx.get("gas", 300_000))
                    # Bump gas price significantly on retry
                    fresh["gasPrice"] = int(fresh["gasPrice"] * (1.5 + 0.5 * attempt))
                    tx.update(fresh)

                signed = self.account.sign_transaction(tx)
                tx_hash = self.w3.eth.send_raw_transaction(signed.raw_transaction)
                log.info("[%s] sent: %s (gas=%d gwei, nonce=%d)",
                         label, tx_hash.hex(),
                         tx.get("gasPrice", 0) // 10**9,
                         tx.get("nonce", -1))

                # Fast timeout — Polygon has 2s blocks, 30s is plenty
                receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=30)

                if receipt["status"] != 1:
                    log.error("[%s] TX REVERTED: %s | gas_used: %d / %d",
                             label, tx_hash.hex(),
                             receipt.get("gasUsed", 0), tx.get("gas", 0))
                    raise RuntimeError(
                        f"{label} reverted on-chain: {tx_hash.hex()} "
                        f"(gas used: {receipt.get('gasUsed', 0)})"
                    )

                log.info("[%s] confirmed block %d (gas used: %d)",
                         label, receipt["blockNumber"], receipt["gasUsed"])
                return tx_hash.hex()

            except Exception as e:
                last_error = e
                err = str(e).lower()
                if "replacement transaction underpriced" in err:
                    log.warning("[%s] underpriced — bumping gas", label)
                    continue
                elif "nonce too low" in err:
                    log.warning("[%s] nonce too low — refreshing", label)
                    self._last_nonce = None
                    continue
                elif "already known" in err:
                    log.warning("[%s] already in mempool — waiting", label)
                    time.sleep(5)
                    continue
                elif attempt < retries:
                    log.warning("[%s] attempt %d failed: %s", label, attempt + 1, e)
                    continue
                else:
                    raise

        raise RuntimeError(f"{label} failed after {retries + 1} attempts: {last_error}")
