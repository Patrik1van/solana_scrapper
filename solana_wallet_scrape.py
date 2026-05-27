#!/usr/bin/env python3
"""
Query Solana RPC for an address balance, total USD value, and all transactions, then export CSVs.
"""

import argparse
import csv
import datetime as dt
import os
import sys
import time
import json
import requests
from typing import Any, Dict, Iterable, List, Optional, Tuple

from solana.rpc.api import Client
from solders.pubkey import Pubkey
from solders.signature import Signature

LAMPORTS_PER_SOL = 1_000_000_000
DEFAULT_RPC = "https://api.mainnet-beta.solana.com"
DEFAULT_LIMIT = 0  # 0 means no limit


def _load_dotenv(path: str = ".env") -> None:
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key and value and key not in os.environ:
                    os.environ[key] = value
    except OSError:
        return


def _unwrap_value(resp: Any) -> Any:
    if resp is None:
        return None
    if hasattr(resp, "value"):
        return resp.value
    if isinstance(resp, dict) and "result" in resp:
        return resp["result"]
    return resp


def _get_balance(client: Client, pubkey: Pubkey) -> int:
    resp = client.get_balance(pubkey)
    if hasattr(resp, "value"):
        return int(resp.value)
    if isinstance(resp, dict):
        return int(resp.get("result", {}).get("value", 0))
    return 0


def _get_wallet_usd_value(client: Client, address: str) -> float:
    pubkey = Pubkey.from_string(address)

    sol_lamports = _get_balance(client, pubkey)
    sol_balance = sol_lamports / LAMPORTS_PER_SOL

    # Native SOL is mapped to its standard wrapped Mint address for the pricing API
    assets = {"So11111111111111111111111111111111111111112": sol_balance}

    try:
        TOKEN_PROGRAM_ID = Pubkey.from_string(
            "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
        )
        token_accounts = client.get_token_accounts_by_owner_json_parsed(
            pubkey, {"programId": TOKEN_PROGRAM_ID}
        ).value

        for account in token_accounts:
            info = account.account.data.parsed["info"]
            mint = info["mint"]
            ui_amount = info["tokenAmount"]["uiAmount"]

            if ui_amount is not None and ui_amount > 0:
                assets[mint] = ui_amount
    except Exception as e:
        print(f"Warning: Failed to parse token accounts: {e}")

    # Batch Jupiter API requests (max 100 IDs per request)
    # Filter out zero balances to minimize query length
    query_mints = [mint for mint, amount in assets.items() if amount > 0]
    if not query_mints:
        return 0.0

    price_map = {}
    chunk_size = 30

    # Process mints in chunks allowed by DexScreener
    for i in range(0, len(query_mints), chunk_size):
        chunk = query_mints[i : i + chunk_size]
        mints_str = ",".join(chunk)
        dex_url = f"https://api.dexscreener.com/latest/dex/tokens/{mints_str}"

        try:
            response = requests.get(dex_url, timeout=10)
            if response.status_code == 200:
                data = response.json()
                pairs = data.get("pairs") or []
                # Map token mint to the price of its highest-liquidity pair
                for pair in pairs:
                    base_mint = pair.get("baseToken", {}).get("address")
                    price_usd = pair.get("priceUsd")
                    if base_mint and price_usd:
                        price_map[base_mint] = float(price_usd)
        except requests.exceptions.RequestException:
            # Silently continue on network failure to preserve output structure
            continue

    # Compute final wallet valuation
    total_usd = 0.0
    for mint, amount in assets.items():
        # Match against resolved prices, default to 0.0 if unlisted
        token_price = price_map.get(mint, 0.0)
        total_usd += amount * token_price

    return total_usd


def _fetch_signatures(
    client: Client, pubkey: Pubkey, limit: int
) -> List[Dict[str, Any]]:
    signatures: List[Dict[str, Any]] = []
    before_sig: Optional[Signature] = None
    remaining = limit if limit > 0 else None

    while True:
        batch_limit = 1000
        if remaining is not None:
            batch_limit = min(batch_limit, remaining)

        resp = client.get_signatures_for_address(
            pubkey, limit=batch_limit, before=before_sig
        )

        raw_batch = _unwrap_value(resp) or []
        if not raw_batch:
            break

        batch_dicts = []
        for item in raw_batch:
            try:
                batch_dicts.append(json.loads(item.to_json()))
            except AttributeError:
                batch_dicts.append(item)

        signatures.extend(batch_dicts)

        last_sig_str = batch_dicts[-1].get("signature")
        if last_sig_str:
            before_sig = Signature.from_string(last_sig_str)
        else:
            break

        if remaining is not None:
            remaining -= len(batch_dicts)
            if remaining <= 0:
                break

    return signatures


def _normalize_account_keys(keys: Iterable[Any]) -> List[str]:
    out: List[str] = []
    for key in keys:
        if isinstance(key, str):
            out.append(key)
        elif isinstance(key, dict) and "pubkey" in key:
            out.append(key["pubkey"])
        else:
            out.append(str(key))
    return out


def _iso_utc(block_time: Optional[int]) -> str:
    if not block_time:
        return ""
    return dt.datetime.utcfromtimestamp(block_time).isoformat() + "Z"


def _get_tx_details(
    client: Client,
    signature: str,
    address: str,
) -> Optional[Dict[str, Any]]:

    sig_obj = Signature.from_string(signature)

    resp = client.get_transaction(
        sig_obj,
        encoding="jsonParsed",
        max_supported_transaction_version=0,
    )

    raw_result = _unwrap_value(resp)
    if not raw_result:
        return None

    try:
        result = json.loads(raw_result.to_json())
    except AttributeError:
        result = raw_result

    meta = result.get("meta") or {}
    tx = result.get("transaction") or {}
    message = tx.get("message") or {}
    keys = _normalize_account_keys(message.get("accountKeys") or [])

    try:
        idx = keys.index(address)
    except ValueError:
        idx = -1

    pre_balances = meta.get("preBalances") or []
    post_balances = meta.get("postBalances") or []
    pre_sol = pre_balances[idx] if 0 <= idx < len(pre_balances) else None
    post_sol = post_balances[idx] if 0 <= idx < len(post_balances) else None

    pre_token_data = meta.get("preTokenBalances") or []
    post_token_data = meta.get("postTokenBalances") or []

    token_deltas = {}

    for item in pre_token_data:
        if item.get("owner") == address or item.get("accountIndex") == idx:
            mint = item.get("mint")
            ui_amount = item.get("uiTokenAmount", {}).get("uiAmount") or 0.0
            token_deltas[mint] = {"pre": ui_amount, "post": 0.0}

    for item in post_token_data:
        if item.get("owner") == address or item.get("accountIndex") == idx:
            mint = item.get("mint")
            ui_amount = item.get("uiTokenAmount", {}).get("uiAmount") or 0.0
            if mint not in token_deltas:
                token_deltas[mint] = {"pre": 0.0, "post": ui_amount}
            else:
                token_deltas[mint]["post"] = ui_amount

    token_changes_summary = []
    for mint, data in token_deltas.items():
        delta = data["post"] - data["pre"]
        if delta != 0.0:
            token_changes_summary.append(f"{mint}:{delta:+}")

    return {
        "signature": signature,
        "slot": result.get("slot"),
        "block_time": result.get("blockTime"),
        "fee": meta.get("fee", 0),
        "pre_balance": pre_sol,
        "post_balance": post_sol,
        "token_balances": ", ".join(token_changes_summary),
        "err": meta.get("err"),
    }


def _lamports_to_sol(value: Optional[int]) -> Optional[float]:
    if value is None:
        return None
    return value / LAMPORTS_PER_SOL


def run(args: argparse.Namespace) -> int:
    pubkey = Pubkey.from_string(args.address)
    address = str(pubkey)

    client = Client(args.rpc)

    print("Fetching current balances and USD value...")
    balance = _get_balance(client, pubkey)
    balance_sol = balance / LAMPORTS_PER_SOL
    total_usd = _get_wallet_usd_value(client, address)

    print("Fetching transaction signatures...")
    signatures = _fetch_signatures(client, pubkey, args.limit)
    if not signatures:
        print("No transactions found for address.")

    tx_rows: List[Dict[str, Any]] = []
    total_delta = 0
    total_fees = 0
    total_in = 0
    total_out = 0

    print(f"Parsing {len(signatures)} transactions...")
    for item in signatures:
        sig = item.get("signature")
        if not sig:
            continue
        details = _get_tx_details(client, sig, address)
        if details is None:
            continue

        pre = details.get("pre_balance")
        post = details.get("post_balance")
        delta = None
        if pre is not None and post is not None:
            delta = int(post) - int(pre)
            total_delta += delta
            if delta > 0:
                total_in += delta
            elif delta < 0:
                total_out += abs(delta)

        fee = int(details.get("fee", 0))
        total_fees += fee

        tx_rows.append(
            {
                "signature": details.get("signature"),
                "slot": details.get("slot"),
                "block_time": _iso_utc(details.get("block_time")),
                "fee_sol": _lamports_to_sol(fee),
                "pre_balance_sol": _lamports_to_sol(pre),
                "post_balance_sol": _lamports_to_sol(post),
                "delta_sol": _lamports_to_sol(delta) if delta is not None else None,
                "token_balances": details.get("token_balances"),
                "err": str(details.get("err")) if details.get("err") else "",
            }
        )

        if args.sleep > 0:
            time.sleep(args.sleep)

    tx_path = args.out
    summary_path = args.out.replace(".csv", "_summary.csv")

    with open(tx_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "signature",
                "slot",
                "block_time",
                "fee_sol",
                "pre_balance_sol",
                "post_balance_sol",
                "delta_sol",
                "token_balances",
                "err",
            ],
        )
        writer.writeheader()
        writer.writerows(tx_rows)

    with open(summary_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "address",
                "current_balance_sol",
                "total_usd_value",
                "transaction_count",
                "total_delta_sol",
                "total_in_sol",
                "total_out_sol",
                "total_fees_sol",
            ],
        )
        writer.writeheader()
        writer.writerow(
            {
                "address": address,
                "current_balance_sol": balance_sol,
                "total_usd_value": round(total_usd, 2),
                "transaction_count": len(tx_rows),
                "total_delta_sol": _lamports_to_sol(total_delta),
                "total_in_sol": _lamports_to_sol(total_in),
                "total_out_sol": _lamports_to_sol(total_out),
                "total_fees_sol": _lamports_to_sol(total_fees),
            }
        )

    print(f"Wrote {len(tx_rows)} transactions to {tx_path}")
    print(f"Wrote summary to {summary_path}")
    return 0


def parse_args(argv: List[str]) -> argparse.Namespace:
    _load_dotenv()
    rpc_default = os.environ.get("RPC") or DEFAULT_RPC

    parser = argparse.ArgumentParser(
        description="Fetch Solana wallet balance and transactions to CSV",
    )
    parser.add_argument("address", help="Solana wallet address")
    parser.add_argument(
        "--rpc",
        default=rpc_default,
        help=f"RPC endpoint (default: $RPC or {DEFAULT_RPC})",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help="Max number of signatures to fetch (0 = all)",
    )
    parser.add_argument(
        "--out",
        default="transactions.csv",
        help="Output CSV file for transactions",
    )
    parser.add_argument(
        "--sleep",
        type=float,
        default=0.3,
        help="Sleep seconds between transaction fetches (rate limiting)",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    raise SystemExit(run(parse_args(sys.argv[1:])))
