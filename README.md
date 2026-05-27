# Solana Wallet Scraper

Fetch a wallet balance, total USD value, and transaction history from Solana RPC and export CSVs.

## Initialize

1. Copy `env_example` to `.env` and set `RPC` to your provider URL.
	- If your provider uses a token, include it in the URL.
2. Run the script with your preferred Python environment.
	- Example below uses `uv` to resolve dependencies from `pyproject.toml`.

## Example usage

```bash
uv run solana_wallet_scrape.py <WALLET_ADDRESS> --limit 10
```

```bash
uv run solana_wallet_scrape.py <WALLET_ADDRESS> --limit 500 --out wallet_transactions.csv
```

## Outputs

- `transactions.csv` (or `--out`): detailed per-transaction rows
- `transactions_summary.csv`: rollup summary for the wallet
# solana_scrapper
# solana_scrapper
