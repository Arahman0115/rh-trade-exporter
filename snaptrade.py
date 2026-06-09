"""
SnapTrade Client
================
Wraps the official snaptrade-python-sdk with .env-based config.
Provides helpers for fetching accounts and options order history.

Usage:
  python snaptrade_client.py          # runs a quick diagnostics dump
"""

import os
import json
from dotenv import load_dotenv
from snaptrade_client import SnapTrade

load_dotenv()

CLIENT_ID     = os.environ["SNAPTRADE_CLIENT_ID"]
CONSUMER_KEY  = os.environ["SNAPTRADE_CONSUMER_KEY"]
USER_ID       = os.environ["SNAPTRADE_USER_ID"]
USER_SECRET   = os.environ["SNAPTRADE_USER_SECRET"]


def get_client() -> SnapTrade:
    return SnapTrade(client_id=CLIENT_ID, consumer_key=CONSUMER_KEY)


def get_accounts(st: SnapTrade) -> list:
    resp = st.account_information.get_all_user_holdings(
        user_id=USER_ID,
        user_secret=USER_SECRET,
    )
    return resp.body if resp.body else []


def get_option_positions(st: SnapTrade, account_id: str) -> list:
    resp = st.options.list_option_holdings(
        user_id=USER_ID,
        user_secret=USER_SECRET,
        account_id=account_id,
    )
    return resp.body if resp.body else []


def get_orders(st: SnapTrade, account_id: str) -> list:
    resp = st.account_information.get_user_account_orders(
        user_id=USER_ID,
        user_secret=USER_SECRET,
        account_id=account_id,
    )
    return resp.body if resp.body else []


def get_transactions(st: SnapTrade) -> list:
    resp = st.transactions_and_reporting.get_activities(
        user_id=USER_ID,
        user_secret=USER_SECRET,
    )
    return resp.body if resp.body else []


if __name__ == "__main__":
    st = get_client()

    print("\n=== Accounts / Holdings ===")
    accounts = get_accounts(st)
    print(json.dumps(accounts, indent=2, default=str))

    for acct in accounts:
        acct_id = acct.get("account", {}).get("id") if isinstance(acct, dict) else None
        if not acct_id:
            continue

        print(f"\n=== Orders — {acct_id} ===")
        orders = get_orders(st, acct_id)
        print(json.dumps(orders[:3], indent=2, default=str))

        print(f"\n=== Option Positions — {acct_id} ===")
        opts = get_option_positions(st, acct_id)
        print(json.dumps(opts[:3], indent=2, default=str))

    print("\n=== Transactions (first 3) ===")
    txns = get_transactions(st)
    print(json.dumps(txns[:3], indent=2, default=str))
