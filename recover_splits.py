"""
Recover $100 from two old $50 splits (March 7).
Run: cd ~/Documents/happybtcbots/hkhkbot && python3 recover_splits.py
"""

import os
import sys
import time
import pathlib
from dotenv import load_dotenv
from web3 import Web3

# Load .env
for p in [pathlib.Path.cwd() / ".env",
          pathlib.Path(__file__).parent / ".env",
          pathlib.Path.home() / "Documents" / "happybtcbots" / "hkhkbot" / ".env"]:
    if p.exists():
        load_dotenv(dotenv_path=str(p))
        print(f"Loaded .env from: {p}")
        break

PRIVATE_KEY = os.getenv("POLYMARKET_PRIVATE_KEY", "")
PROXY_ADDRESS = os.getenv("POLYMARKET_PROXY_ADDRESS", "")

CTF_ADDRESS = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
USDC_ADDRESS = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
ZERO_ADDR = "0x0000000000000000000000000000000000000000"
ZERO_BYTES32 = b'\x00' * 32
BINARY_PARTITION = [1, 2]

# Hardcoded condition IDs
MARKETS = [
    ("Bitcoin Up or Down - March 7, 6:25PM-6:30PM ET",
     "0x8deca69e54b20c29edecf5f3e164bd51be303c2906ccf3ad14ddb7664e3d0063"),
    ("Bitcoin Up or Down - March 7, 9:00PM-9:05PM ET",
     "0x8da908b4fa9d61bbf7893ae6bcb8b3d48853851527fe0c36dcc74150ad8e589a"),
]

CTF_ABI = [
    {
        "inputs": [
            {"name": "collateralToken", "type": "address"},
            {"name": "parentCollectionId", "type": "bytes32"},
            {"name": "conditionId", "type": "bytes32"},
            {"name": "partition", "type": "uint256[]"},
            {"name": "amount", "type": "uint256"},
        ],
        "name": "mergePositions", "outputs": [],
        "stateMutability": "nonpayable", "type": "function",
    },
    {
        "inputs": [
            {"name": "collateralToken", "type": "address"},
            {"name": "parentCollectionId", "type": "bytes32"},
            {"name": "conditionId", "type": "bytes32"},
            {"name": "indexSets", "type": "uint256[]"},
        ],
        "name": "redeemPositions", "outputs": [],
        "stateMutability": "nonpayable", "type": "function",
    },
]

SAFE_ABI = [
    {"inputs": [{"name": "to", "type": "address"}, {"name": "value", "type": "uint256"}, {"name": "data", "type": "bytes"}, {"name": "operation", "type": "uint8"}, {"name": "safeTxGas", "type": "uint256"}, {"name": "baseGas", "type": "uint256"}, {"name": "gasPrice", "type": "uint256"}, {"name": "gasToken", "type": "address"}, {"name": "refundReceiver", "type": "address"}, {"name": "signatures", "type": "bytes"}], "name": "execTransaction", "outputs": [{"name": "success", "type": "bool"}], "stateMutability": "payable", "type": "function"},
    {"inputs": [], "name": "nonce", "outputs": [{"name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "to", "type": "address"}, {"name": "value", "type": "uint256"}, {"name": "data", "type": "bytes"}, {"name": "operation", "type": "uint8"}, {"name": "safeTxGas", "type": "uint256"}, {"name": "baseGas", "type": "uint256"}, {"name": "gasPrice", "type": "uint256"}, {"name": "gasToken", "type": "address"}, {"name": "refundReceiver", "type": "address"}, {"name": "_nonce", "type": "uint256"}], "name": "getTransactionHash", "outputs": [{"name": "", "type": "bytes32"}], "stateMutability": "view", "type": "function"},
]

USDC_ABI = [
    {"inputs": [{"name": "account", "type": "address"}], "name": "balanceOf", "outputs": [{"name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
]


def encode_fn(contract, fn_name, args):
    """Encode function call — compatible with all web3.py versions."""
    fn = getattr(contract.functions, fn_name)(*args)
    try:
        # web3.py v6+
        data = fn._encode_transaction_data()
    except AttributeError:
        # web3.py v5 fallback
        tx = fn.build_transaction({
            "from": "0x0000000000000000000000000000000000000000",
            "gas": 0, "gasPrice": 0, "nonce": 0,
        })
        data = tx["data"]
    if isinstance(data, bytes):
        return data
    return bytes.fromhex(str(data).replace("0x", ""))


def connect_web3():
    for url in [os.getenv("POLYGON_RPC_URL", ""),
                "https://polygon-rpc.com",
                "https://rpc.ankr.com/polygon",
                "https://polygon-bor-rpc.publicnode.com"]:
        if not url:
            continue
        try:
            w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 15}))
            if w3.is_connected():
                print(f"Connected to RPC: {url}")
                return w3
        except Exception:
            continue
    raise RuntimeError("Could not connect to any Polygon RPC")


def ecdsa_sign(account, safe_tx_hash):
    try:
        signed = account.unsafe_sign_hash(safe_tx_hash)
    except AttributeError:
        try:
            signed = account.signHash(safe_tx_hash)
        except AttributeError:
            from eth_account import Account
            signed = Account._sign_hash(safe_tx_hash, PRIVATE_KEY)
    return signed.r.to_bytes(32, "big") + signed.s.to_bytes(32, "big") + bytes([signed.v])


def exec_safe_tx(w3, safe, account, to, call_data, label):
    to_addr = Web3.to_checksum_address(to)
    zero = Web3.to_checksum_address(ZERO_ADDR)

    safe_nonce = safe.functions.nonce().call()
    print(f"  [{label}] Safe nonce: {safe_nonce}")

    safe_tx_hash = safe.functions.getTransactionHash(
        to_addr, 0, call_data, 0, 0, 0, 0, zero, zero, safe_nonce,
    ).call()

    sig = ecdsa_sign(account, safe_tx_hash)
    print(f"  [{label}] Signed (v={sig[64]})")

    nonce = w3.eth.get_transaction_count(account.address, "latest")
    gas_price = max(w3.to_wei(35, "gwei"), int(w3.eth.gas_price * 1.5))
    gas_price = min(gas_price, w3.to_wei(300, "gwei"))

    tx = safe.functions.execTransaction(
        to_addr, 0, call_data, 0, 0, 0, 0, zero, zero, sig,
    ).build_transaction({
        "from": account.address, "nonce": nonce,
        "gas": 800_000, "gasPrice": gas_price,
        "value": 0, "chainId": 137,
    })

    signed_tx = account.sign_transaction(tx)
    tx_hash = w3.eth.send_raw_transaction(signed_tx.raw_transaction)
    print(f"  [{label}] Sent: {tx_hash.hex()} ({gas_price // 10**9} gwei)")

    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=90)
    if receipt["status"] != 1:
        raise RuntimeError(f"{label} REVERTED: {tx_hash.hex()}")

    print(f"  [{label}] Confirmed block {receipt['blockNumber']}")
    return tx_hash.hex()


def main():
    if not PRIVATE_KEY or not PROXY_ADDRESS:
        print(f"ERROR: POLYMARKET_PRIVATE_KEY={'set' if PRIVATE_KEY else 'MISSING'}, "
              f"POLYMARKET_PROXY_ADDRESS={'set' if PROXY_ADDRESS else 'MISSING'}")
        sys.exit(1)

    w3 = connect_web3()
    account = w3.eth.account.from_key(PRIVATE_KEY)
    proxy = Web3.to_checksum_address(PROXY_ADDRESS)

    print(f"Signer: {account.address}")
    print(f"Proxy:  {proxy}")

    ctf = w3.eth.contract(address=Web3.to_checksum_address(CTF_ADDRESS), abi=CTF_ABI)
    safe = w3.eth.contract(address=proxy, abi=SAFE_ABI)
    usdc = w3.eth.contract(address=Web3.to_checksum_address(USDC_ADDRESS), abi=USDC_ABI)

    usdc_before = usdc.functions.balanceOf(proxy).call() / 1e6
    matic = float(w3.from_wei(w3.eth.get_balance(account.address), "ether"))
    print(f"\nProxy USDC: ${usdc_before:.2f}")
    print(f"Signer MATIC: {matic:.4f}")

    for question, condition_id in MARKETS:
        print(f"\n{'='*60}")
        print(f"Market: {question}")
        print(f"Condition: {condition_id}")
        print(f"{'='*60}")

        cond_bytes = bytes.fromhex(condition_id.replace("0x", ""))
        usdc_addr = Web3.to_checksum_address(USDC_ADDRESS)

        # Try MERGE first (50 pairs → $50 USDC)
        print("\nAttempting MERGE (50 pairs → $50 USDC)...")
        try:
            call_data = encode_fn(ctf, "mergePositions", [
                usdc_addr, ZERO_BYTES32, cond_bytes, BINARY_PARTITION, int(50 * 1e6),
            ])
            tx = exec_safe_tx(w3, safe, account, CTF_ADDRESS, call_data, "MERGE $50")
            print(f"  MERGE OK: $50 recovered! tx: {tx}")
            time.sleep(3)
            continue
        except Exception as e:
            print(f"  Merge failed: {e}")

        # Try REDEEM (for resolved markets)
        print("\nAttempting REDEEM...")
        try:
            call_data = encode_fn(ctf, "redeemPositions", [
                usdc_addr, ZERO_BYTES32, cond_bytes, BINARY_PARTITION,
            ])
            tx = exec_safe_tx(w3, safe, account, CTF_ADDRESS, call_data, "REDEEM")
            print(f"  REDEEM OK! tx: {tx}")
            time.sleep(3)
        except Exception as e:
            print(f"  Redeem failed: {e}")

    time.sleep(5)
    usdc_after = usdc.functions.balanceOf(proxy).call() / 1e6
    print(f"\n{'='*60}")
    print(f"USDC before: ${usdc_before:.2f}")
    print(f"USDC after:  ${usdc_after:.2f}")
    print(f"Recovered:   ${usdc_after - usdc_before:.2f}")
    print(f"{'='*60}")


if __name__ == "__main__":
    main()
