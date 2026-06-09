"""
SnapTrade Options Trade Exporter
=================================
Replaces hood.py — pulls options orders via SnapTrade's legitimate OAuth API,
FIFO-pairs opens→closes, enriches with OHLC / VWAP / 8 EMA / VIX, writes CSVs.

OUTPUT FILES (in --output-dir, default ./outputs/):
  spy_trades.csv         SPY round-trip trades
  other_trades.csv       Non-SPY round-trip trades
  unmatched_opens.csv    Open positions with no matching close
  cancelled.csv          Cancelled/rejected orders

SETUP:
  pip install snaptrade-python-sdk python-dotenv yfinance pandas
  Fill in .env with SNAPTRADE_* credentials.

EXAMPLES:
  python3.11 snaptrade_hood.py
  python3.11 snaptrade_hood.py --start 2026-01-01
  python3.11 snaptrade_hood.py --symbol SPY
  python3.11 snaptrade_hood.py --output-dir ./exports
"""

import argparse
import os
import json
import sys
import time as time_module
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf
from dotenv import load_dotenv
from snaptrade_client import SnapTrade

load_dotenv()

# ──────────────────────────────────────────────
# CONFIG
# ──────────────────────────────────────────────
CLIENT_ID    = os.environ["SNAPTRADE_CLIENT_ID"]
CONSUMER_KEY = os.environ["SNAPTRADE_CONSUMER_KEY"]
USER_ID      = os.environ["SNAPTRADE_USER_ID"]
USER_SECRET  = os.environ["SNAPTRADE_USER_SECRET"]

ET = ZoneInfo("America/New_York")
SCRIPT_DIR = Path(__file__).resolve().parent


# ──────────────────────────────────────────────
# CLIENT
# ──────────────────────────────────────────────
def get_client() -> SnapTrade:
    return SnapTrade(client_id=CLIENT_ID, consumer_key=CONSUMER_KEY)


# ──────────────────────────────────────────────
# ACCOUNTS
# ──────────────────────────────────────────────
def fetch_accounts(st: SnapTrade) -> list[dict]:
    resp = st.account_information.list_user_accounts(user_id=USER_ID, user_secret=USER_SECRET)
    accounts = resp.body or []
    # Only investment accounts, skip crypto
    return [a for a in accounts if isinstance(a, dict) and a.get("meta", {}).get("type") != "DIGITALASSET"]


# ──────────────────────────────────────────────
# ORDERS
# ──────────────────────────────────────────────
def fetch_orders(st: SnapTrade, account_id: str, days: int = 365) -> list[dict]:
    resp = st.account_information.get_user_account_orders(
        user_id=USER_ID,
        user_secret=USER_SECRET,
        account_id=account_id,
        days=days,
    )
    return resp.body or []


def fetch_all_orders(st: SnapTrade, accounts: list[dict], days: int = 365) -> list[dict]:
    all_orders = []
    for acct in accounts:
        acct_id = acct["id"]
        acct_num = acct.get("number", acct_id)
        orders = fetch_orders(st, acct_id, days=days)
        for o in orders:
            o["_account_id"] = acct_id
            o["_account_number"] = acct_num
        all_orders.extend(orders)
        print(f"  Fetched {len(orders)} orders from account {acct_num}")
    return all_orders


# ──────────────────────────────────────────────
# ORDER CLASSIFICATION
# ──────────────────────────────────────────────
def is_option_order(order: dict) -> bool:
    return order.get("option_symbol") is not None


def classify_orders(orders: list[dict]) -> dict:
    buckets = {"filled": [], "cancelled": [], "rejected": [], "other": []}
    for o in orders:
        if not is_option_order(o):
            continue
        status = (o.get("status") or "").upper()
        if status == "EXECUTED":
            buckets["filled"].append(o)
        elif status in ("CANCELED", "CANCELLED"):
            buckets["cancelled"].append(o)
        elif status == "REJECTED":
            buckets["rejected"].append(o)
        else:
            buckets["other"].append(o)
    return buckets


# ──────────────────────────────────────────────
# EXECUTION PARSING
# ──────────────────────────────────────────────
def parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone(ET)
    except Exception:
        return None


def parse_executions(filled_orders: list[dict]) -> list[dict]:
    execs = []
    for o in filled_orders:
        opt = o.get("option_symbol", {}) or {}
        underlying = (opt.get("underlying_symbol") or {}).get("symbol", "")
        option_type = (opt.get("option_type") or "").capitalize()  # Call / Put
        strike = opt.get("strike_price")
        expiry = opt.get("expiration_date")  # YYYY-MM-DD string
        ticker = opt.get("ticker", "")

        action = (o.get("action") or "").upper()
        qty = float(o.get("filled_quantity") or 0)
        price = float(o.get("execution_price") or 0)
        time_exec = parse_dt(o.get("time_executed"))
        time_placed = parse_dt(o.get("time_placed"))

        if qty == 0:
            continue

        # Normalise action → BUY_TO_OPEN / SELL_TO_CLOSE etc.
        if action in ("BUY", "BUY_TO_OPEN"):
            side = "open"
        elif action in ("SELL", "SELL_TO_CLOSE", "SELL_CLOSE"):
            side = "close"
        elif action in ("BUY_TO_CLOSE",):
            side = "close"
        elif action in ("SELL_TO_OPEN",):
            side = "open"
        else:
            side = "open" if "BUY" in action else "close"

        execs.append({
            "order_id":       o.get("brokerage_order_id", ""),
            "account_number": o.get("_account_number", ""),
            "symbol":         underlying,
            "option_type":    option_type,
            "strike":         strike,
            "expiry":         expiry,
            "ticker":         ticker,
            "side":           side,
            "qty":            qty,
            "price":          price,
            "exec_time":      time_exec,
            "placed_time":    time_placed,
            "action":         action,
        })
    return execs


# ──────────────────────────────────────────────
# FIFO PAIRING
# ──────────────────────────────────────────────
def pair_into_trade_rows(executions: list[dict]) -> tuple[list[dict], list[dict]]:
    """
    FIFO-pair open executions to close executions per (account, symbol, strike, expiry, type).
    Returns (trade_rows, unmatched_opens).
    """
    # Sort chronologically
    execs = sorted(executions, key=lambda e: e["exec_time"] or datetime.min.replace(tzinfo=ET))

    # Buckets: key → deque of open lots
    open_lots: dict[tuple, list] = defaultdict(list)
    trade_rows: list[dict] = []
    group_counter: dict[tuple, int] = defaultdict(int)

    def lot_key(e):
        return (e["account_number"], e["symbol"], e["strike"], e["expiry"], e["option_type"])

    for e in execs:
        key = lot_key(e)
        if e["side"] == "open":
            open_lots[key].append(e)
        else:
            # Close — FIFO match against opens
            remaining = e["qty"]
            while remaining > 0 and open_lots[key]:
                opener = open_lots[key][0]
                matched = min(remaining, opener["qty"])

                group_counter[key] += 1
                group_id = f"{e['symbol']}_{e['expiry']}_{e['strike']}_{e['option_type']}_{group_counter[key]}"

                entry_cost = -(opener["price"] * matched * 100)
                exit_credit = e["price"] * matched * 100
                pnl = entry_cost + exit_credit

                hold_min = None
                if opener["exec_time"] and e["exec_time"]:
                    hold_min = round((e["exec_time"] - opener["exec_time"]).total_seconds() / 60, 1)

                trade_rows.append({
                    "group_id":       group_id,
                    "account_number": e["account_number"],
                    "symbol":         e["symbol"],
                    "expiry":         e["expiry"],
                    "option_type":    e["option_type"],
                    "strike":         e["strike"],
                    "qty":            matched,
                    "entry_time":     opener["exec_time"],
                    "exit_time":      e["exec_time"],
                    "hold_min":       hold_min,
                    "entry_price":    opener["price"],
                    "exit_price":     e["price"],
                    "entry_cost":     round(entry_cost, 2),
                    "exit_credit":    round(exit_credit, 2),
                    "pnl":            round(pnl, 2),
                    "open_order_id":  opener["order_id"],
                    "close_order_id": e["order_id"],
                })

                opener["qty"] -= matched
                if opener["qty"] <= 0:
                    open_lots[key].pop(0)
                remaining -= matched

    unmatched = [lot for lots in open_lots.values() for lot in lots if lot["qty"] > 0]
    return trade_rows, unmatched


# ──────────────────────────────────────────────
# MARKET DATA
# ──────────────────────────────────────────────
def fetch_rh_historicals(symbol: str, start: str, end: str, headers_unused=None) -> dict:
    """Fetch daily OHLC via yfinance."""
    try:
        ticker = yf.Ticker(symbol)
        df = ticker.history(start=start, end=end, interval="1d")
        result = {}
        for ts, row in df.iterrows():
            d = ts.strftime("%Y-%m-%d")
            result[d] = {
                "open":  round(float(row["Open"]), 4),
                "high":  round(float(row["High"]), 4),
                "low":   round(float(row["Low"]), 4),
                "close": round(float(row["Close"]), 4),
            }
        return result
    except Exception as e:
        print(f"  ⚠ yfinance error for {symbol}: {e}")
        return {}


def fetch_market_data(rows: list[dict]) -> dict:
    """Fetch daily OHLC for all unique (symbol, date) combos. Returns {symbol: {date: ohlc}}."""
    by_symbol: dict[str, set] = defaultdict(set)
    for r in rows:
        if r["entry_time"]:
            by_symbol[r["symbol"]].add(r["entry_time"].strftime("%Y-%m-%d"))

    market: dict[str, dict] = {}
    for sym, dates in by_symbol.items():
        if not dates:
            continue
        start = min(dates)
        end = (datetime.strptime(max(dates), "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
        print(f"  Fetching OHLC for {sym} ({start} → {end})")
        market[sym] = fetch_rh_historicals(sym, start, end)
    return market


def fetch_vix(dates: list[str]) -> dict[str, float]:
    """Fetch VIX close for each date. Returns {date: vix_close}."""
    if not dates:
        return {}
    try:
        start = min(dates)
        end = (datetime.strptime(max(dates), "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
        df = yf.Ticker("^VIX").history(start=start, end=end, interval="1d")
        return {ts.strftime("%Y-%m-%d"): round(float(row["Close"]), 2) for ts, row in df.iterrows()}
    except Exception as e:
        print(f"  ⚠ VIX fetch error: {e}")
        return {}


def fetch_intraday_bars(symbol: str, trade_date: str) -> list[dict]:
    """Fetch 5-min bars for a symbol on a given date via yfinance."""
    try:
        start = trade_date
        end = (datetime.strptime(trade_date, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
        df = yf.Ticker(symbol).history(start=start, end=end, interval="5m")
        bars = []
        for ts, row in df.iterrows():
            bars.append({
                "time":   ts.to_pydatetime().astimezone(ET),
                "open":   float(row["Open"]),
                "high":   float(row["High"]),
                "low":    float(row["Low"]),
                "close":  float(row["Close"]),
                "volume": float(row["Volume"]),
            })
        return bars
    except Exception:
        return []


def compute_vwap(bars: list[dict], up_to: datetime) -> float | None:
    eligible = [b for b in bars if b["time"] <= up_to]
    if not eligible:
        return None
    total_vol = sum(b["volume"] for b in eligible)
    if total_vol == 0:
        return None
    vwap = sum(((b["high"] + b["low"] + b["close"]) / 3) * b["volume"] for b in eligible) / total_vol
    return round(vwap, 4)


def compute_ema(bars: list[dict], up_to: datetime, period: int = 8) -> float | None:
    eligible = [b for b in bars if b["time"] <= up_to]
    if len(eligible) < period:
        return None
    closes = [b["close"] for b in eligible]
    k = 2 / (period + 1)
    ema = closes[0]
    for c in closes[1:]:
        ema = c * k + ema * (1 - k)
    return round(ema, 4)


# Cache intraday bars to avoid redundant fetches
_intraday_cache: dict[tuple, list] = {}

def get_intraday(symbol: str, trade_date: str) -> list[dict]:
    key = (symbol, trade_date)
    if key not in _intraday_cache:
        _intraday_cache[key] = fetch_intraday_bars(symbol, trade_date)
    return _intraday_cache[key]


def enrich_intraday(rows: list[dict]):
    """Add VWAP and 8 EMA at entry time to each row in-place."""
    symbols_dates = {(r["symbol"], r["entry_time"].strftime("%Y-%m-%d"))
                     for r in rows if r["entry_time"]}
    for sym, d in symbols_dates:
        print(f"  Fetching intraday bars for {sym} on {d}")
        get_intraday(sym, d)  # prime cache

    for r in rows:
        if not r["entry_time"]:
            r["vwap"] = None
            r["ema8"] = None
            continue
        trade_date = r["entry_time"].strftime("%Y-%m-%d")
        bars = get_intraday(r["symbol"], trade_date)
        r["vwap"] = compute_vwap(bars, r["entry_time"])
        r["ema8"] = compute_ema(bars, r["entry_time"])


# ──────────────────────────────────────────────
# DATE / TIME FORMATTING
# ──────────────────────────────────────────────
def fmt_date(dt: datetime | None) -> str:
    if not dt:
        return ""
    return dt.strftime("%-m/%-d/%Y")


def fmt_time(dt: datetime | None, style: str = "excel") -> str:
    if not dt:
        return ""
    if style == "ampm":
        return dt.strftime("%-I:%M:%S %p")
    return dt.strftime("%H:%M:%S")


def day_of_week(dt: datetime | None) -> str:
    if not dt:
        return ""
    return dt.strftime("%A")


def dte(expiry: str | None, entry_time: datetime | None) -> int | None:
    if not expiry or not entry_time:
        return None
    try:
        exp = date.fromisoformat(expiry)
        return (exp - entry_time.date()).days
    except Exception:
        return None


# ──────────────────────────────────────────────
# DATAFRAME BUILDERS
# ──────────────────────────────────────────────
def build_trade_df(rows: list[dict], market: dict, vix: dict, time_style: str = "excel") -> pd.DataFrame:
    if not rows:
        return pd.DataFrame()

    # Cumulative P/L
    sorted_rows = sorted(rows, key=lambda r: r["exit_time"] or datetime.min.replace(tzinfo=ET))
    cum_pnl = 0.0
    records = []
    for i, r in enumerate(sorted_rows, 1):
        cum_pnl += r["pnl"]
        trade_date = r["entry_time"].strftime("%Y-%m-%d") if r["entry_time"] else ""
        ohlc = market.get(r["symbol"], {}).get(trade_date, {})
        entry_cost = r["entry_cost"]
        pct = round((r["pnl"] / abs(entry_cost) * 100), 2) if entry_cost else None

        if r["pnl"] > 0:
            wl = "WIN"
        elif r["pnl"] < 0:
            wl = "LOSS"
        else:
            wl = "BE"

        records.append({
            "Trade #":           i,
            "Date":              fmt_date(r["entry_time"]),
            "Day":               day_of_week(r["entry_time"]),
            "Account":           r["account_number"],
            "Symbol":            r["symbol"],
            "Expiry Date":       r["expiry"],
            "Type":              r["option_type"],
            "Strike":            r["strike"],
            "Qty":               r["qty"],
            "Asset Open":        ohlc.get("open"),
            "Asset High":        ohlc.get("high"),
            "Asset Low":         ohlc.get("low"),
            "Asset Close":       ohlc.get("close"),
            "VWAP":              r.get("vwap"),
            "8 EMA":             r.get("ema8"),
            "Entry Time":        fmt_time(r["entry_time"], time_style),
            "Exit Time":         fmt_time(r["exit_time"], time_style),
            "Hold Time (min)":   r["hold_min"],
            "Entry Hour":        r["entry_time"].hour if r["entry_time"] else None,
            "Entry Cost":        r["entry_cost"],
            "Risk ($)":          abs(entry_cost),
            "Exit Credit":       r["exit_credit"],
            "P/L ($)":           r["pnl"],
            "Cumulative P/L ($)": round(cum_pnl, 2),
            "P/L (%)":           pct,
            "Win/Loss":          wl,
            "Is Win":            1 if wl == "WIN" else 0,
            "VIX":               vix.get(trade_date),
            "Group ID":          r["group_id"],
            "DTE":               dte(r["expiry"], r["entry_time"]),
        })

    return pd.DataFrame(records)


def build_cancelled_df(orders: list[dict]) -> pd.DataFrame:
    records = []
    for o in orders:
        opt = o.get("option_symbol") or {}
        underlying = (opt.get("underlying_symbol") or {}).get("symbol", "")
        records.append({
            "Order ID":    o.get("brokerage_order_id"),
            "Account":     o.get("_account_number"),
            "Symbol":      underlying,
            "Ticker":      opt.get("ticker"),
            "Strike":      opt.get("strike_price"),
            "Expiry":      opt.get("expiration_date"),
            "Type":        (opt.get("option_type") or "").capitalize(),
            "Action":      o.get("action"),
            "Qty":         o.get("total_quantity"),
            "Limit Price": o.get("limit_price"),
            "Status":      o.get("status"),
            "Time Placed": o.get("time_placed"),
            "Time Updated":o.get("time_updated"),
        })
    return pd.DataFrame(records)


def build_unmatched_df(unmatched: list[dict]) -> pd.DataFrame:
    records = []
    for e in unmatched:
        records.append({
            "Order ID":   e["order_id"],
            "Account":    e["account_number"],
            "Symbol":     e["symbol"],
            "Type":       e["option_type"],
            "Strike":     e["strike"],
            "Expiry":     e["expiry"],
            "Qty":        e["qty"],
            "Entry Time": fmt_time(e["exec_time"]),
            "Entry Price":e["price"],
        })
    return pd.DataFrame(records)


# ──────────────────────────────────────────────
# CSV MERGE (incremental)
# ──────────────────────────────────────────────
def _row_key(row) -> tuple:
    return (str(row.get("Group ID", "")), str(row.get("Exit Time", "")))


def merge_trade_csv(existing_path: Path, new_df: pd.DataFrame) -> pd.DataFrame:
    if not existing_path.exists() or new_df.empty:
        return new_df
    try:
        old_df = pd.read_csv(existing_path, dtype=str)
    except Exception:
        return new_df

    old_keys = {_row_key(r) for _, r in old_df.iterrows()}
    new_rows = new_df[new_df.apply(_row_key, axis=1).apply(lambda k: k not in old_keys)]
    if new_rows.empty:
        return old_df

    merged = pd.concat([old_df, new_rows], ignore_index=True)
    merged["Trade #"] = range(1, len(merged) + 1)
    return merged


# ──────────────────────────────────────────────
# DATE FILTER
# ──────────────────────────────────────────────
def apply_date_filter(rows: list[dict], start: str | None, end: str | None) -> list[dict]:
    if not start and not end:
        return rows
    start_d = date.fromisoformat(start) if start else date.min
    end_d = date.fromisoformat(end) if end else date.max
    return [r for r in rows if r["entry_time"] and start_d <= r["entry_time"].date() <= end_d]


# ──────────────────────────────────────────────
# SUMMARY PRINT
# ──────────────────────────────────────────────
def print_summary(df: pd.DataFrame, label: str):
    if df.empty:
        print(f"\n{label}: no trades")
        return
    wins = (df["Win/Loss"] == "WIN").sum()
    total = len(df)
    pnl = pd.to_numeric(df["P/L ($)"], errors="coerce").sum() if "P/L ($)" in df.columns else 0
    print(f"\n{label}: {total} trades | {wins}W/{total-wins}L | P/L: ${pnl:,.2f}")


# ──────────────────────────────────────────────
# CSV → FIRESTORE BACKFILL
# ──────────────────────────────────────────────

def _backfill_csv_to_firestore(csv_path: Path, uid: str):
    """Import an existing hood.py / snaptrade_hood.py CSV into Firestore under a user."""
    from firebase_setup import init_firebase
    init_firebase()
    import db

    if not csv_path.exists():
        print(f"❌ CSV not found: {csv_path}")
        sys.exit(1)

    df = pd.read_csv(csv_path, dtype=str)
    rows = df.where(pd.notna(df), None).to_dict("records")

    # Convert numeric columns back from strings
    numeric_cols = {
        "Strike", "Qty", "Asset Open", "Asset High", "Asset Low", "Asset Close",
        "VWAP", "8 EMA", "Entry Cost", "Risk ($)", "Exit Credit",
        "P/L ($)", "Cumulative P/L ($)", "P/L (%)", "VIX", "Delta",
        "Hold Time (min)", "Entry Hour", "Is Win", "DTE", "Trade #",
    }
    for row in rows:
        for col in numeric_cols:
            if col in row and row[col] is not None:
                try:
                    row[col] = float(row[col])
                except (ValueError, TypeError):
                    pass

    print(f"\n📥 Importing {len(rows)} rows from {csv_path.name} → Firestore uid={uid}")
    db.upsert_trades(uid, rows)
    print(f"✅ Done — {len(rows)} trades written to Firestore")


# ──────────────────────────────────────────────
# MAIN
# ──────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(description="SnapTrade Options Trade Exporter")
    parser.add_argument("--start",        help="Start date filter YYYY-MM-DD (inclusive)")
    parser.add_argument("--end",          help="End date filter YYYY-MM-DD (inclusive)")
    parser.add_argument("--symbol",       help="Filter by underlying symbol (e.g. SPY)")
    parser.add_argument("--output-dir",   default="./outputs", help="Output directory for CSVs")
    parser.add_argument("--time-format",  default="excel", choices=["excel", "ampm"])
    parser.add_argument("--full",         action="store_true", help="Ignore existing CSVs, full refetch")
    parser.add_argument("--no-intraday",  action="store_true", help="Skip VWAP/EMA enrichment")
    parser.add_argument("--days",         type=int, default=365,
                        help="How many days back to fetch from SnapTrade (default 365, max ~730 for RH)")
    parser.add_argument("--backfill-csv", metavar="CSV_PATH",
                        help="Import an existing hood.py CSV into Firestore for a user. "
                             "Requires --firestore-uid.")
    parser.add_argument("--firestore-uid", help="Firebase UID to write backfill data under")
    args = parser.parse_args()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # ── CSV → Firestore backfill mode ─────────────────────────────────────
    if args.backfill_csv:
        if not args.firestore_uid:
            print("❌ --firestore-uid is required with --backfill-csv")
            sys.exit(1)
        _backfill_csv_to_firestore(Path(args.backfill_csv), args.firestore_uid)
        return

    st = get_client()

    # 1. Accounts
    print("\n📋 Fetching accounts...")
    accounts = fetch_accounts(st)
    if not accounts:
        print("❌ No investment accounts found. Make sure your RH account is connected via SnapTrade.")
        sys.exit(1)
    for a in accounts:
        print(f"  ✓ {a['name']} ({a['number']})")

    # 2. Orders
    print("\n📥 Fetching orders...")
    all_orders = fetch_all_orders(st, accounts, days=args.days)
    print(f"  Total option orders: {len([o for o in all_orders if is_option_order(o)])}")

    # 3. Classify
    buckets = classify_orders(all_orders)
    print(f"  Filled: {len(buckets['filled'])} | Cancelled: {len(buckets['cancelled'])} | Rejected: {len(buckets['rejected'])}")

    # 4. Parse executions
    print("\n🔍 Parsing executions...")
    executions = parse_executions(buckets["filled"])

    # Symbol filter
    if args.symbol:
        executions = [e for e in executions if e["symbol"].upper() == args.symbol.upper()]

    # 5. FIFO pair
    print("🔗 Pairing opens → closes (FIFO)...")
    trade_rows, unmatched = pair_into_trade_rows(executions)
    trade_rows = apply_date_filter(trade_rows, args.start, args.end)
    print(f"  Paired trades: {len(trade_rows)} | Unmatched opens: {len(unmatched)}")

    if not trade_rows:
        print("\n⚠ No paired trades found for the given filters.")
    else:
        # 6. Market data
        print("\n📈 Fetching market data...")
        market = fetch_market_data(trade_rows)

        trade_dates = [r["entry_time"].strftime("%Y-%m-%d") for r in trade_rows if r["entry_time"]]
        vix = fetch_vix(list(set(trade_dates)))

        # 7. Intraday enrichment (VWAP / EMA)
        if not args.no_intraday:
            print("\n⏱ Fetching intraday bars for VWAP / 8 EMA...")
            enrich_intraday(trade_rows)

        # 8. Build DataFrames
        spy_rows    = [r for r in trade_rows if r["symbol"].upper() == "SPY"]
        other_rows  = [r for r in trade_rows if r["symbol"].upper() != "SPY"]

        spy_df   = build_trade_df(spy_rows, market, vix, args.time_format)
        other_df = build_trade_df(other_rows, market, vix, args.time_format)

        # 9. Merge with existing CSVs (incremental)
        if not args.full:
            spy_df   = merge_trade_csv(out_dir / "spy_trades.csv", spy_df)
            other_df = merge_trade_csv(out_dir / "other_trades.csv", other_df)

        # 10. Write CSVs
        if not spy_df.empty:
            spy_df.to_csv(out_dir / "spy_trades.csv", index=False)
            print_summary(spy_df, "SPY trades")

        if not other_df.empty:
            other_df.to_csv(out_dir / "other_trades.csv", index=False)
            print_summary(other_df, "Other trades")

    # Unmatched opens
    unmatched_df = build_unmatched_df(unmatched)
    if not unmatched_df.empty:
        unmatched_df.to_csv(out_dir / "unmatched_opens.csv", index=False)
        print(f"\n⚠ {len(unmatched)} unmatched open(s) → unmatched_opens.csv")

    # Cancelled / rejected
    cancelled_df = build_cancelled_df(buckets["cancelled"] + buckets["rejected"])
    if not cancelled_df.empty:
        cancelled_df.to_csv(out_dir / "cancelled.csv", index=False)
        print(f"  {len(cancelled_df)} cancelled/rejected → cancelled.csv")

    print(f"\n✅ Done. Output in {out_dir.resolve()}/")


if __name__ == "__main__":
    main()
