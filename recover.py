"""
Recovery script: Redeem all old resolved markets to recover stuck funds.
Scans proxy wallet's past split transactions to find condition IDs,
then calls redeemPositions for each one.
"""
import asyncio
import json
import logging
import os
import sys
import time

from dotenv import load_dotenv
from web3 import Web3

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("recover")

# Contracts
CTF_ADDRESS = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
USDC_ADDRESS = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
ZERO_ADDR = "0x0000000000000000000000000000000000000000"
BINARY_PARTITION = [1, 2]

SAFE_ABI = [
    {"inputs": [{"name": "to", "type": "address"}, {"name": "value", "type": "uint256"}, {"name": "data", "type": "bytes"}, {"name": "operation", "type": "uint8"}, {"name": "safeTxGas", "type": "uint256"}, {"name": "baseGas", "type": "uint256"}, {"name": "gasPrice", "type": "uint256"}, {"name": "gasToken", "type": "address"}, {"name": "refundReceiver", "type": "address"}, {"name": "signatures", "type": "bytes"}], "name": "execTransaction", "outputs": [{"name": "success", "type": "bool"}], "stateMutability": "payable", "type": "function"},
    {"inputs": [], "name": "nonce", "outputs": [{"name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "to", "type": "address"}, {"name": "value", "type": "uint256"}, {"name": "data", "type": "bytes"}, {"name": "operation", "type": "uint8"}, {"name": "safeTxGas", "type": "uint256"}, {"name": "baseGas", "type": "uint256"}, {"name": "gasPrice", "type": "uint256"}, {"name": "gasToken", "type": "address"}, {"name": "refundReceiver", "type": "address"}, {"name": "_nonce", "type": "uint256"}], "name": "getTransactionHash", "outputs": [{"name": "", "type": "bytes32"}], "stateMutability": "view", "type": "function"},
]

CTF_ABI = [
    {"inputs": [{"name": "collateralToken", "type": "address"}, {"name": "parentCollectionId", "type": "bytes32"}, {"name": "conditionId", "type": "bytes32"}, {"name": "indexSets", "type": "uint256[]"}], "name": "redeemPositions", "outputs": [], "stateMutability": "nonpayable", "type": "function"},
    {"inputs": [{"name": "collateralToken", "type": "address"}, {"name": "parentCollectionId", "type": "bytes32"}, {"name": "conditionId", "type": "bytes32"}, {"name": "partition", "type": "uint256[]"}, {"name": "amount", "type": "uint256"}], "name": "mergePositions", "outputs": [], "stateMutability": "nonpayable", "type": "function"},
]

USDC_ABI = [
    {"inputs": [{"name": "account", "type": "address"}], "name": "balanceOf", "outputs": [{"name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
]

# splitPosition event signature to find condition IDs from past transactions
# PositionSplit(address indexed stakeholder, IERC20 collateralToken, bytes32 indexed parentCollectionId, bytes32 indexed conditionId, uint256[] partition, uint256 amount)
POSITION_SPLIT_TOPIC = Web3.keccak(text="PositionSplit(address,address,bytes32,bytes32,uint256[],uint256)")


def main():
    # Setup Web3
    rpc = os.getenv("POLYGON_RPC_URL", "https://polygon-bor-rpc.publicnode.com")
    w3 = Web3(Web3.HTTPProvider(rpc, request_kwargs={"timeout": 30}))
    if not w3.is_connected():
        log.error("Cannot connect to RPC")
        sys.exit(1)

    private_key = os.getenv("POLYMARKET_PRIVATE_KEY", "")
    account = w3.eth.account.from_key(private_key)
    signer = account.address
    proxy = Web3.to_checksum_address(os.getenv("POLYMARKET_PROXY_ADDRESS", ""))

    log.info("Signer: %s | Proxy: %s", signer, proxy)

    ctf = w3.eth.contract(address=Web3.to_checksum_address(CTF_ADDRESS), abi=CTF_ABI)
    safe = w3.eth.contract(address=proxy, abi=SAFE_ABI)
    usdc = w3.eth.contract(address=Web3.to_checksum_address(USDC_ADDRESS), abi=USDC_ABI)

    # Check USDC balance before
    usdc_before = usdc.functions.balanceOf(proxy).call() / 1e6
    log.info("USDC balance before: $%.2f", usdc_before)

    # Find all condition IDs from PositionSplit events involving our proxy
    log.info("Scanning for past split events (this may take a moment)...")
    current_block = w3.eth.block_number

    # Scan last ~3 days of blocks (~130000 blocks at 2s/block)
    from_block = max(0, current_block - 130000)

    condition_ids = set()
    try:
        # Pad proxy address to 32 bytes for topic filter
        proxy_topic = "0x" + proxy.lower().replace("0x", "").zfill(64)
        event_sig_hex = "0x" + POSITION_SPLIT_TOPIC.hex()

        # Get logs for PositionSplit events where stakeholder is our proxy
        # PositionSplit(address indexed stakeholder, address collateralToken,
        #   bytes32 indexed parentCollectionId, bytes32 indexed conditionId,
        #   uint256[] partition, uint256 amount)
        # topics: [0]=sig, [1]=stakeholder, [2]=parentCollectionId, [3]=conditionId

        # Scan in chunks of 10000 blocks to avoid RPC limits
        chunk_size = 10000
        all_logs = []
        scan_from = from_block
        while scan_from < current_block:
            scan_to = min(scan_from + chunk_size - 1, current_block)
            log.info("Scanning blocks %d-%d...", scan_from, scan_to)
            try:
                chunk_logs = w3.eth.get_logs({
                    "address": Web3.to_checksum_address(CTF_ADDRESS),
                    "fromBlock": scan_from,
                    "toBlock": scan_to,
                    "topics": [
                        event_sig_hex,
                        proxy_topic,   # stakeholder = our proxy
                    ],
                })
                all_logs.extend(chunk_logs)
            except Exception as chunk_err:
                log.warning("Chunk %d-%d failed: %s, trying smaller chunks...", scan_from, scan_to, chunk_err)
                # Try smaller chunks
                mini_size = 2000
                mini_from = scan_from
                while mini_from < scan_to:
                    mini_to = min(mini_from + mini_size - 1, scan_to)
                    try:
                        mini_logs = w3.eth.get_logs({
                            "address": Web3.to_checksum_address(CTF_ADDRESS),
                            "fromBlock": mini_from,
                            "toBlock": mini_to,
                            "topics": [event_sig_hex, proxy_topic],
                        })
                        all_logs.extend(mini_logs)
                    except Exception:
                        pass
                    mini_from = mini_to + 1
            scan_from = scan_to + 1

        log.info("Found %d PositionSplit events from proxy in last ~3 days", len(all_logs))

        for event_log in all_logs:
            if len(event_log["topics"]) >= 4:
                cond_id = "0x" + event_log["topics"][3].hex()
                condition_ids.add(cond_id)
    except Exception as e:
        log.error("Event scan failed: %s", e)
        log.info("Trying alternative approach — scanning split tx hashes from logs...")

    if not condition_ids:
        # Fallback: get condition IDs from split transaction receipts
        log.info("Trying to decode split transactions from bot logs...")
        try:
            with open("logs/bot.log", "r") as f:
                for line in f:
                    if "SPLIT OK" in line and "tx:" in line:
                        tx_hash = line.split("tx: ")[-1].strip()
                        try:
                            receipt = w3.eth.get_transaction_receipt(tx_hash)
                            for event_log in receipt["logs"]:
                                if (event_log["address"].lower() == CTF_ADDRESS.lower()
                                        and len(event_log["topics"]) >= 4
                                        and event_log["topics"][0].hex() == POSITION_SPLIT_TOPIC.hex()):
                                    cond_id = event_log["topics"][3].hex()
                                    condition_ids.add(cond_id)
                                    log.info("Found condition: %s (from tx %s)", cond_id[:20], tx_hash[:16])
                        except Exception as e2:
                            log.warning("Could not decode tx %s: %s", tx_hash[:16], e2)
                            continue
        except FileNotFoundError:
            log.error("No bot.log found")

    log.info("Found %d unique condition IDs to try redeeming", len(condition_ids))

    if not condition_ids:
        log.info("No condition IDs found. Nothing to recover.")
        return

    # Track nonce
    last_nonce = None

    def get_nonce():
        nonlocal last_nonce
        confirmed = w3.eth.get_transaction_count(signer, "latest")
        nonce = confirmed
        if last_nonce is not None and last_nonce >= confirmed:
            nonce = last_nonce + 1
        last_nonce = nonce
        return nonce

    def get_gas_price():
        try:
            base = w3.eth.gas_price
            boosted = int(base * 1.5)
            floor = w3.to_wei(35, "gwei")
            cap = w3.to_wei(200, "gwei")
            return max(floor, min(boosted, cap))
        except Exception:
            return w3.to_wei(50, "gwei")

    def exec_safe_tx(to_addr, call_data, label=""):
        zero = Web3.to_checksum_address(ZERO_ADDR)
        safe_nonce = safe.functions.nonce().call()

        safe_tx_hash = safe.functions.getTransactionHash(
            to_addr, 0, call_data, 0, 0, 0, 0, zero, zero, safe_nonce
        ).call()

        try:
            signed = account.unsafe_sign_hash(safe_tx_hash)
        except AttributeError:
            signed = account.signHash(safe_tx_hash)

        sig = signed.r.to_bytes(32, "big") + signed.s.to_bytes(32, "big") + bytes([signed.v])

        tx = safe.functions.execTransaction(
            to_addr, 0, call_data, 0, 0, 0, 0, zero, zero, sig
        ).build_transaction({
            "from": signer, "nonce": get_nonce(),
            "gas": 500_000, "gasPrice": get_gas_price(), "value": 0, "chainId": 137,
        })

        signed_tx = account.sign_transaction(tx)
        tx_hash = w3.eth.send_raw_transaction(signed_tx.raw_transaction)
        log.info("[%s] sent: %s", label, tx_hash.hex())

        receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=60)
        if receipt["status"] != 1:
            log.warning("[%s] REVERTED (gas used: %d) — probably no tokens to redeem", label, receipt["gasUsed"])
            return False
        log.info("[%s] SUCCESS (gas used: %d)", label, receipt["gasUsed"])
        return True

    # Try to redeem each condition
    redeemed = 0
    failed = 0
    for cond_hex in sorted(condition_ids):
        clean_hex = cond_hex.replace("0x", "")
        cond_bytes = bytes.fromhex(clean_hex)
        label = f"REDEEM-{clean_hex[:12]}"
        log.info("Trying %s...", label)

        try:
            # Encode redeemPositions call data (compatible with all web3.py versions)
            fn = ctf.functions.redeemPositions(
                Web3.to_checksum_address(USDC_ADDRESS),
                b'\x00' * 32,  # parentCollectionId
                cond_bytes,
                BINARY_PARTITION,
            )
            try:
                call_data = fn._encode_transaction_data()
            except AttributeError:
                tx_data = fn.build_transaction({
                    "from": signer, "gas": 0, "gasPrice": 0, "nonce": 0,
                })
                call_data = tx_data["data"]
            if isinstance(call_data, str):
                call_data = bytes.fromhex(call_data.replace("0x", ""))

            success = exec_safe_tx(Web3.to_checksum_address(CTF_ADDRESS), call_data, label)
            if success:
                redeemed += 1
            else:
                failed += 1

            time.sleep(2)  # Don't spam RPCon

        except Exception as e:
            log.error("[%s] Error: %s", label, e)
            failed += 1
            time.sleep(2)

    # Check USDC balance after
    usdc_after = usdc.functions.balanceOf(proxy).call() / 1e6
    recovered = usdc_after - usdc_before
    log.info("")
    log.info("=" * 50)
    log.info("RECOVERY COMPLETE")
    log.info("Conditions tried: %d", len(condition_ids))
    log.info("Successful redeems: %d", redeemed)
    log.info("Failed/empty: %d", failed)
    log.info("USDC before: $%.2f", usdc_before)
    log.info("USDC after:  $%.2f", usdc_after)
    log.info("RECOVERED:   $%.2f", recovered)
    log.info("=" * 50)


if __name__ == "__main__":
    main()
