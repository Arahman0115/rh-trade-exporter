"""FastAPI dashboard server — multi-user, Firebase Auth + SnapTrade."""

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import requests
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, Depends, Query
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

load_dotenv()

app = FastAPI(title="RH Trade Dashboard")

BASE_DIR = Path(__file__).resolve().parent
OUTPUTS_DIR = BASE_DIR / "outputs"
STATIC_DIR = BASE_DIR / "static"
JOBS_DIR = OUTPUTS_DIR / ".admin_jobs"

# ── Firebase ──────────────────────────────────────────────────────────────────

_firebase_ready = False

def _init_firebase():
    global _firebase_ready
    if _firebase_ready:
        return
    try:
        from firebase_setup import init_firebase
        init_firebase()
        _firebase_ready = True
    except Exception as e:
        print(f"⚠ Firebase init failed: {e}. Auth will be disabled.")

_init_firebase()

# ── Auth ──────────────────────────────────────────────────────────────────────

async def verify_firebase_token(request: Request, token: Optional[str] = Query(None)) -> dict:
    """Verify Firebase ID token from Authorization header or ?token= param.
    Returns decoded token claims. Raises 401 on failure.
    If Firebase isn't configured, returns a dev-mode stub so the server still works locally.
    """
    if not _firebase_ready:
        # Dev mode — no auth
        return {"uid": "dev-user", "email": "dev@local"}

    raw = token
    if not raw:
        auth_header = request.headers.get("authorization", "")
        if auth_header.startswith("Bearer "):
            raw = auth_header[7:].strip()
    if not raw:
        raise HTTPException(status_code=401, detail="Missing auth token")
    try:
        from firebase_admin import auth as fb_auth
        decoded = fb_auth.verify_id_token(raw)
        return decoded
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Invalid token: {e}")


# ── SnapTrade client ───────────────────────────────────────────────────────────

def _snaptrade_client():
    from snaptrade_client import SnapTrade
    return SnapTrade(
        client_id=os.environ["SNAPTRADE_CLIENT_ID"],
        consumer_key=os.environ["SNAPTRADE_CONSUMER_KEY"],
    )

# ── Onboarding endpoints ───────────────────────────────────────────────────────

@app.post("/api/auth/register")
async def register_user(request: Request, claims: dict = Depends(verify_firebase_token)):
    """
    Called after Firebase sign-in on first visit.
    1. Checks if user already exists in Firestore.
    2. If new: registers them with SnapTrade, stores userId+secret in Firestore.
    Returns user profile + whether broker is connected.
    """
    import db
    uid = claims["uid"]
    user = db.get_user(uid)
    if user:
        return {"uid": uid, "new": False, "broker_connected": user.get("broker_connected", False)}

    # New user — register with SnapTrade
    st = _snaptrade_client()
    try:
        resp = st.authentication.register_snap_trade_user(body={"userId": uid})
        st_secret = resp.body.get("userSecret") or resp.body.get("user_secret", "")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"SnapTrade registration failed: {e}")

    user = db.create_user(
        uid=uid,
        email=claims.get("email", ""),
        display_name=claims.get("name", ""),
        snaptrade_user_id=uid,
        snaptrade_user_secret=st_secret,
    )
    return {"uid": uid, "new": True, "broker_connected": False}


@app.get("/api/auth/connect-broker")
async def connect_broker(
    redirect_uri: str = Query(..., description="Where to send the user after connecting"),
    claims: dict = Depends(verify_firebase_token),
):
    """
    Generates a SnapTrade brokerage connection portal URL for the user.
    Frontend redirects the user to the returned URL.
    After connecting, SnapTrade redirects back to redirect_uri.
    """
    import db
    uid = claims["uid"]
    user = db.get_user(uid)
    if not user:
        raise HTTPException(status_code=404, detail="User not registered. Call /api/auth/register first.")

    st = _snaptrade_client()
    try:
        resp = st.authentication.login_snap_trade_user(
            user_id=user["snaptrade_user_id"],
            user_secret=user["snaptrade_user_secret"],
            body={
                "broker": "ROBINHOOD",
                "immediateRedirect": True,
                "customRedirect": redirect_uri,
            },
        )
        portal_url = resp.body.get("redirectURI") or resp.body.get("redirect_uri", "")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"SnapTrade portal error: {e}")

    return {"portal_url": portal_url}


@app.post("/api/auth/broker-connected")
async def broker_connected_callback(claims: dict = Depends(verify_firebase_token)):
    """
    Called by frontend after user returns from SnapTrade portal.
    Marks broker as connected and kicks off the initial trade fetch.
    """
    import db
    uid = claims["uid"]
    db.mark_broker_connected(uid)

    # Kick off initial data fetch in background
    threading.Thread(target=_fetch_user_trades, args=(uid,), daemon=True).start()
    return {"ok": True, "message": "Broker connected. Fetching your trades in the background."}


@app.get("/api/auth/me")
async def get_me(claims: dict = Depends(verify_firebase_token)):
    """Returns the current user's profile."""
    import db
    uid = claims["uid"]
    user = db.get_user(uid)
    if not user:
        return {"uid": uid, "registered": False}
    return {
        "uid": uid,
        "registered": True,
        "email": user.get("email"),
        "display_name": user.get("display_name"),
        "broker_connected": user.get("broker_connected", False),
        "broker_connected_at": str(user.get("broker_connected_at") or ""),
    }


# ── Background trade fetch ─────────────────────────────────────────────────────

def _fetch_user_trades(uid: str):
    """Run snaptrade_hood logic for a specific user, write results to Firestore."""
    try:
        import db
        user = db.get_user(uid)
        if not user:
            return

        # Import the core functions from snaptrade_hood
        sys.path.insert(0, str(BASE_DIR))
        import snaptrade_hood as sh
        from snaptrade_client import SnapTrade

        st = SnapTrade(
            client_id=os.environ["SNAPTRADE_CLIENT_ID"],
            consumer_key=os.environ["SNAPTRADE_CONSUMER_KEY"],
        )

        # Patch credentials for this user
        sh.USER_ID = user["snaptrade_user_id"]
        sh.USER_SECRET = user["snaptrade_user_secret"]

        accounts = sh.fetch_accounts(st)
        if not accounts:
            print(f"[fetch_user_trades] No accounts for {uid}")
            return

        all_orders = sh.fetch_all_orders(st, accounts)
        buckets = sh.classify_orders(all_orders)
        executions = sh.parse_executions(buckets["filled"])
        trade_rows, unmatched = sh.pair_into_trade_rows(executions)

        if trade_rows:
            market = sh.fetch_market_data(trade_rows)
            trade_dates = [r["entry_time"].strftime("%Y-%m-%d") for r in trade_rows if r["entry_time"]]
            vix = sh.fetch_vix(list(set(trade_dates)))
            sh.enrich_intraday(trade_rows)

            spy_rows   = [r for r in trade_rows if r["symbol"].upper() == "SPY"]
            other_rows = [r for r in trade_rows if r["symbol"].upper() != "SPY"]

            import pandas as pd
            spy_df   = sh.build_trade_df(spy_rows, market, vix)
            other_df = sh.build_trade_df(other_rows, market, vix)

            all_df = pd.concat([spy_df, other_df], ignore_index=True) if not spy_df.empty or not other_df.empty else pd.DataFrame()
            if not all_df.empty:
                db.upsert_trades(uid, all_df.to_dict("records"))

        if unmatched:
            db.upsert_unmatched(uid, sh.build_unmatched_df(unmatched).to_dict("records"))

        print(f"[fetch_user_trades] Done for {uid}: {len(trade_rows)} trades")

    except Exception as e:
        print(f"[fetch_user_trades] Error for {uid}: {e}")


# ── CSV helpers (kept for admin/single-user fallback) ─────────────────────────

import csv

COLUMN_MAP = {
    "Trade #": "trade_num", "Date": "date", "Day": "day", "Account": "account",
    "Symbol": "symbol", "Expiry Date": "expiry_date", "Type": "type", "Strike": "strike",
    "Qty": "qty", "Asset Open": "open", "Asset High": "high", "Asset Low": "low",
    "Asset Close": "close", "VWAP": "vwap", "8 EMA": "ema8", "Entry Time": "entry_time",
    "Exit Time": "exit_time", "Hold Time (min)": "hold_time_min", "Entry Hour": "entry_hour",
    "Entry Cost": "entry_cost", "Risk ($)": "risk", "Exit Credit": "exit_credit",
    "P/L ($)": "pl", "Cumulative P/L ($)": "cumulative_pl", "P/L (%)": "pl_pct",
    "Win/Loss": "wl", "Is Win": "is_win", "VIX": "vix", "Delta": "delta",
    "Group ID": "group_id", "DTE": "dte",
    "Expiry": "expiry", "Side": "side", "Unmatched Qty": "unmatched_qty",
    "Entry Price/Share": "entry_price_share",
}

INT_FIELDS = {"trade_num", "qty", "entry_hour", "is_win", "dte", "unmatched_qty"}
FLOAT_FIELDS = {
    "strike", "open", "high", "low", "close", "vwap", "ema8",
    "hold_time_min", "entry_cost", "risk", "exit_credit",
    "pl", "cumulative_pl", "pl_pct", "vix", "delta", "entry_price_share",
}

def _normalize_date(d: str) -> str:
    if not d or "-" in d:
        return d
    try:
        parts = d.split("/")
        return f"{parts[2]}-{int(parts[0]):02d}-{int(parts[1]):02d}"
    except (IndexError, ValueError):
        return d

def _convert(key: str, val: str):
    if val == "":
        return None
    if key in INT_FIELDS:
        try: return int(float(val))
        except ValueError: return val
    if key in FLOAT_FIELDS:
        try: return round(float(val), 2)
        except ValueError: return val
    return val

def _compute_exit_date(entry_date, entry_time, hold_min):
    if not entry_date or not entry_time or hold_min is None:
        return entry_date
    try:
        t = str(entry_time)
        if t.count(":") == 1:
            t += ":00"
        entry_dt = datetime.fromisoformat(f"{entry_date}T{t}")
        return (entry_dt + timedelta(minutes=float(hold_min))).date().isoformat()
    except Exception:
        return entry_date

def _read_jsonl(filename: str) -> list[dict]:
    path = OUTPUTS_DIR / filename
    if not path.exists():
        return []
    items = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                items.append(json.loads(line))
    return items

# ── Trade data endpoints (per-user via Firestore) ─────────────────────────────

def _firestore_trades_to_api(rows: list[dict]) -> list[dict]:
    """Normalise Firestore trade docs to the same shape the old CSV endpoints returned."""
    import math
    out = []
    for row in rows:
        r = {}
        for csv_col, api_key in COLUMN_MAP.items():
            val = row.get(csv_col) if row.get(csv_col) is not None else row.get(api_key)
            # Convert NaN floats to None (not JSON serializable)
            if isinstance(val, float) and math.isnan(val):
                val = None
            if val is not None:
                r[api_key] = val
        # Normalise dates
        if "date" in r:
            r["date"] = _normalize_date(str(r["date"]))
        if "expiry_date" in r:
            r["expiry_date"] = _normalize_date(str(r["expiry_date"]))
        if "date" in r and "entry_time" in r and "hold_time_min" in r:
            r["exit_date"] = _compute_exit_date(r.get("date"), r.get("entry_time"), r.get("hold_time_min"))
        out.append(r)
    return out


@app.get("/api/trades")
async def get_trades(symbol: Optional[str] = None, claims: dict = Depends(verify_firebase_token)):
    import db
    rows = db.get_trades(claims["uid"], symbol)
    return _firestore_trades_to_api(rows)


@app.get("/api/trades/daily")
async def get_daily(claims: dict = Depends(verify_firebase_token)):
    import db
    trades = _firestore_trades_to_api(db.get_trades(claims["uid"], symbol="SPY"))
    daily: dict[str, dict] = {}
    for t in trades:
        d = t.get("exit_date") or t.get("date", "")
        if not d:
            continue
        if d not in daily:
            daily[d] = {"date": d, "pl": 0, "num_trades": 0, "wins": 0, "cumulative_pl": 0, "vix": t.get("vix")}
        daily[d]["pl"] += t.get("pl") or 0
        daily[d]["num_trades"] += 1
        if t.get("is_win") == 1:
            daily[d]["wins"] += 1
        if t.get("vix") is not None:
            daily[d]["vix"] = t["vix"]
    sorted_days = sorted(daily.values(), key=lambda x: x["date"])
    cum = 0
    for day in sorted_days:
        cum += day["pl"]
        day["cumulative_pl"] = round(cum, 2)
    return sorted_days


@app.get("/api/trades/open")
async def get_open(claims: dict = Depends(verify_firebase_token)):
    import db
    return db.get_unmatched(claims["uid"])


@app.get("/api/positions")
async def get_positions(claims: dict = Depends(verify_firebase_token)):
    import db
    today = datetime.now().date()
    rows = db.get_unmatched(claims["uid"])
    positions = []
    for r in rows:
        entry_date = _normalize_date(r.get("date") or "")
        expiry = _normalize_date(r.get("expiry") or r.get("expiry_date") or "")
        try:
            ed = datetime.fromisoformat(entry_date).date() if entry_date else None
            xp = datetime.fromisoformat(expiry).date() if expiry else None
        except Exception:
            ed, xp = None, None
        days_held = (today - ed).days if ed else None
        dte_remaining = (xp - today).days if xp else None
        s = r.get("strike")
        positions.append({
            "date": entry_date, "account": r.get("account"), "symbol": r.get("symbol"),
            "type": r.get("type"), "strike": s, "expiry": expiry,
            "side": r.get("side"), "qty": r.get("unmatched_qty"),
            "entry_price": r.get("entry_price_share"), "entry_time": r.get("entry_time"),
            "group_id": r.get("group_id"), "days_held": days_held, "dte_remaining": dte_remaining,
            "expired": dte_remaining is not None and dte_remaining < 0,
            "contract_key": f"{r.get('symbol','')}-{format(s,'g') if isinstance(s,(int,float)) else s}-{r.get('type','')}-{expiry}",
        })
    positions.sort(key=lambda p: ((p["dte_remaining"] if p["dte_remaining"] is not None else 99999), p["date"] or ""))
    return positions


@app.get("/api/summary")
async def get_summary(claims: dict = Depends(verify_firebase_token)):
    import db
    rows = _firestore_trades_to_api(db.get_trades(claims["uid"]))
    if not rows:
        return {"total_trades": 0}
    spy = [t for t in rows if (t.get("symbol") or "").upper() == "SPY"]
    wins = [t for t in rows if t.get("is_win") == 1]
    losses = [t for t in rows if t.get("wl") == "LOSS"]
    total_pl = sum(t.get("pl") or 0 for t in rows)
    win_pls = [t["pl"] for t in wins if t.get("pl")]
    loss_pls = [t["pl"] for t in losses if t.get("pl")]
    return {
        "total_trades": len(rows), "spy_trades": len(spy),
        "other_trades": len(rows) - len(spy),
        "total_pl": round(total_pl, 2),
        "win_rate": round(len(wins) / max(len(wins) + len(losses), 1) * 100, 1),
        "avg_win": round(sum(win_pls) / max(len(win_pls), 1), 2),
        "avg_loss": round(sum(loss_pls) / max(len(loss_pls), 1), 2),
        "best_trade": max((t.get("pl") or 0 for t in rows), default=0),
        "worst_trade": min((t.get("pl") or 0 for t in rows), default=0),
        "last_updated": max((t.get("date") or "" for t in rows), default=""),
    }


@app.get("/api/notes")
async def get_notes_endpoint(claims: dict = Depends(verify_firebase_token)):
    import db
    return db.get_notes(claims["uid"])


@app.post("/api/notes")
async def save_note_endpoint(request: Request, claims: dict = Depends(verify_firebase_token)):
    import db
    body = await request.json()
    group_id = body.get("group_id")
    note = body.get("note", "")
    if not group_id:
        raise HTTPException(status_code=400, detail="group_id required")
    db.save_note(claims["uid"], group_id, note)
    return {"ok": True}


# ── SPY / cash-flow data (still from flat files — not user-specific) ───────────

@app.get("/api/spy/intraday/{date}")
async def get_spy_intraday(date: str, claims: dict = Depends(verify_firebase_token)):
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
    path = OUTPUTS_DIR / "spy_intraday" / f"{date}.json"
    if not path.exists():
        return {"date": date, "available": False, "reason": "not_cached", "bars": []}
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError:
        return {"date": date, "available": False, "reason": "corrupt", "bars": []}


@app.get("/api/spy/daily")
async def get_spy_daily(claims: dict = Depends(verify_firebase_token)):
    path = OUTPUTS_DIR / "spy_daily.json"
    if not path.exists():
        return {"days": [], "range": {"start": None, "end": None}, "generated_at": None}
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError:
        return {"days": [], "range": {"start": None, "end": None}, "generated_at": None}


@app.get("/api/cash-flow/events")
async def get_cash_flow_events(date: Optional[str] = Query(None), claims: dict = Depends(verify_firebase_token)):
    events = _read_jsonl("cash_flow_events.jsonl")
    if date:
        events = [e for e in events if e.get("date") == date]
    return sorted(events, key=lambda e: (e.get("date") or "", e.get("kind") or ""))


@app.get("/api/cash-flow")
async def get_cash_flow(claims: dict = Depends(verify_firebase_token)):
    historical = _read_jsonl("cash_flow_historical.jsonl")
    live = _read_jsonl("cash_flow.jsonl")
    by_date: dict[str, dict] = {}
    for s in historical:
        ts = s.get("timestamp") or ""
        if ts:
            by_date[ts[:10]] = s
    for s in live:
        ts = s.get("timestamp") or ""
        if ts:
            by_date[ts[:10]] = s
    return sorted(by_date.values(), key=lambda x: x.get("timestamp", ""))


# ── Admin ─────────────────────────────────────────────────────────────────────

RH_TOKEN_FILE = BASE_DIR / ".rh_token"

ADMIN_SCRIPTS = {
    "hood":              [sys.executable, str(BASE_DIR / "snaptrade_hood.py")],
    "cash_flow":         [sys.executable, str(BASE_DIR / "cash_flow.py")],
    "backfill":          [sys.executable, str(BASE_DIR / "cash_flow.py"), "--backfill"],
    "spy_daily":         [sys.executable, str(BASE_DIR / "spy_daily.py")],
    "spy_intraday":      [sys.executable, str(BASE_DIR / "spy_intraday.py")],
    "spy_intraday_back": [sys.executable, str(BASE_DIR / "spy_intraday.py"), "--backfill"],
    "daily_refresh":     [sys.executable, "-u", str(BASE_DIR / "daily_refresh.py")],
}

_jobs_lock = threading.Lock()
_jobs: dict = {}
JOBS_LOG_KEEP = 50


def _b64url_decode(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def _decode_jwt_unverified(token: str) -> dict:
    raw = token.strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    parts = raw.split(".")
    if len(parts) < 2:
        return {}
    try:
        return json.loads(_b64url_decode(parts[1]))
    except Exception:
        return {}


def _read_rh_token() -> Optional[str]:
    if not RH_TOKEN_FILE.exists():
        return None
    raw = RH_TOKEN_FILE.read_text().strip()
    if not raw:
        return None
    return raw if raw.lower().startswith("bearer ") else f"Bearer {raw}"


def _mask_token(bearer: str) -> str:
    body = bearer.split(" ", 1)[1] if bearer.lower().startswith("bearer ") else bearer
    if len(body) < 16:
        return "***"
    return f"{body[:8]}…{body[-6:]}"


def _token_status_payload(probe: bool = False) -> dict:
    bearer = _read_rh_token()
    if not bearer:
        return {"valid": False, "exp": None, "expires_in_seconds": None, "masked": None, "probed": False}
    payload = _decode_jwt_unverified(bearer)
    exp = payload.get("exp")
    now = int(time.time())
    expires_in = (exp - now) if isinstance(exp, (int, float)) else None
    out = {
        "valid": expires_in is not None and expires_in > 0,
        "exp": datetime.fromtimestamp(exp, tz=timezone.utc).isoformat() if exp else None,
        "expires_in_seconds": expires_in,
        "masked": _mask_token(bearer),
        "probed": False,
    }
    if probe:
        try:
            r = requests.get("https://api.robinhood.com/user/",
                             headers={"Authorization": bearer, "Accept": "application/json", "User-Agent": "Mozilla/5.0"},
                             timeout=10)
            out.update({"probed": True, "probe_ok": r.status_code == 200, "probe_status": r.status_code})
            if r.status_code != 200:
                out["valid"] = False
        except requests.RequestException as e:
            out.update({"probed": True, "probe_ok": False, "probe_error": str(e)[:200]})
    return out


@app.get("/api/admin/token-status")
async def admin_token_status(probe: bool = Query(False), claims: dict = Depends(verify_firebase_token)):
    return _token_status_payload(probe=probe)


@app.get("/api/admin/snaptrade-status")
async def admin_snaptrade_status(claims: dict = Depends(verify_firebase_token)):
    import db
    uid = claims["uid"]
    user = db.get_user(uid)
    if not user:
        return {"connected": False, "error": "User not registered", "accounts": []}
    try:
        st = _snaptrade_client()
        resp = st.account_information.list_user_accounts(
            user_id=user["snaptrade_user_id"],
            user_secret=user["snaptrade_user_secret"],
        )
        accounts = [
            {"name": a.get("name"), "number": a.get("number"), "type": a.get("meta", {}).get("type")}
            for a in (resp.body or [])
        ]
        return {"connected": True, "accounts": accounts}
    except Exception as e:
        return {"connected": False, "error": str(e)[:300], "accounts": []}


_BEARER_RE = re.compile(r"Bearer\s+([A-Za-z0-9._\-]+)", re.IGNORECASE)


def _extract_token(blob: str) -> Optional[str]:
    if not blob:
        return None
    blob = blob.strip()
    m = _BEARER_RE.search(blob)
    if m:
        return f"Bearer {m.group(1)}"
    if re.fullmatch(r"[A-Za-z0-9._\-]+", blob) and blob.count(".") >= 2:
        return f"Bearer {blob}"
    return None


@app.post("/api/admin/token")
async def admin_set_token(request: Request, claims: dict = Depends(verify_firebase_token)):
    body = await request.json()
    raw = body.get("token", "") or body.get("blob", "")
    bearer = _extract_token(raw)
    if not bearer:
        raise HTTPException(status_code=400, detail="Could not find a Bearer token in input")
    try:
        r = requests.get("https://api.robinhood.com/user/",
                         headers={"Authorization": bearer, "Accept": "application/json", "User-Agent": "Mozilla/5.0"},
                         timeout=10)
    except requests.RequestException as e:
        raise HTTPException(status_code=502, detail=f"Could not reach RH: {e}")
    if r.status_code == 401:
        raise HTTPException(status_code=400, detail="RH rejected the token (401)")
    if r.status_code != 200:
        raise HTTPException(status_code=400, detail=f"RH returned HTTP {r.status_code}; not saving")
    RH_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".rh_token.", dir=str(RH_TOKEN_FILE.parent))
    try:
        with os.fdopen(fd, "w") as f:
            f.write(bearer + "\n")
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, RH_TOKEN_FILE)
    except Exception:
        try: os.unlink(tmp_path)
        except FileNotFoundError: pass
        raise
    return _token_status_payload(probe=False)


def _any_running_job() -> Optional[str]:
    with _jobs_lock:
        for jid, job in _jobs.items():
            if job.get("state") == "running":
                return jid
    return None


def _prune_old_job_logs(keep: int = JOBS_LOG_KEEP) -> None:
    if not JOBS_DIR.exists():
        return
    try:
        files = sorted(
            (p for p in JOBS_DIR.iterdir() if p.is_file() and p.suffix == ".log"),
            key=lambda p: p.stat().st_mtime, reverse=True,
        )
    except OSError:
        return
    for p in files[keep:]:
        try: p.unlink()
        except OSError: pass


def _spawn_job(script: str) -> str:
    cmd = ADMIN_SCRIPTS[script]
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    _prune_old_job_logs()
    job_id = uuid.uuid4().hex[:12]
    log_path = JOBS_DIR / f"{job_id}.log"
    log_file = open(log_path, "w")
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        cmd, cwd=str(BASE_DIR), env=env,
        stdout=log_file, stderr=subprocess.STDOUT,
        bufsize=1, text=True,
    )
    job = {
        "id": job_id, "script": script, "state": "running",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "ended_at": None, "exit_code": None,
        "log_path": str(log_path), "proc": proc, "log_file_handle": log_file,
    }
    with _jobs_lock:
        _jobs[job_id] = job

    def _watch():
        rc = proc.wait()
        with _jobs_lock:
            job["state"] = "done" if rc == 0 else "failed"
            job["exit_code"] = rc
            job["ended_at"] = datetime.now(timezone.utc).isoformat()
        try:
            log_file.flush()
            log_file.close()
        except Exception:
            pass

    threading.Thread(target=_watch, daemon=True).start()
    return job_id


def _job_payload(job: dict, log_tail_bytes: int = 32768) -> dict:
    log_path = Path(job["log_path"])
    log_tail = ""
    if log_path.exists():
        try:
            size = log_path.stat().st_size
            with open(log_path, "rb") as f:
                if size > log_tail_bytes:
                    f.seek(size - log_tail_bytes)
                log_tail = f.read().decode("utf-8", errors="replace")
        except OSError:
            pass
    return {
        "id": job["id"], "script": job["script"], "state": job["state"],
        "started_at": job["started_at"], "ended_at": job["ended_at"],
        "exit_code": job["exit_code"], "log_tail": log_tail,
    }


@app.post("/api/admin/run")
async def admin_run(request: Request, claims: dict = Depends(verify_firebase_token)):
    body = await request.json()
    script = body.get("script", "")
    if script not in ADMIN_SCRIPTS:
        raise HTTPException(status_code=400, detail=f"Unknown script. Allowed: {sorted(ADMIN_SCRIPTS)}")
    busy = _any_running_job()
    if busy:
        raise HTTPException(status_code=409, detail=f"Another job is running ({busy})")
    jid = _spawn_job(script)
    with _jobs_lock:
        return _job_payload(_jobs[jid])


@app.get("/api/admin/run/{job_id}")
async def admin_run_status(job_id: str, claims: dict = Depends(verify_firebase_token)):
    with _jobs_lock:
        job = _jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="No such job")
    return _job_payload(job)


@app.get("/api/admin/runs")
async def admin_recent_runs(claims: dict = Depends(verify_firebase_token)):
    with _jobs_lock:
        jobs = list(_jobs.values())
    jobs.sort(key=lambda j: j.get("started_at") or "", reverse=True)
    return [{
        "id": j["id"], "script": j["script"], "state": j["state"],
        "started_at": j["started_at"], "ended_at": j["ended_at"], "exit_code": j["exit_code"],
    } for j in jobs[:20]]


# ── Static files ──────────────────────────────────────────────────────────────

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

@app.get("/", include_in_schema=False)
def root():
    return HTMLResponse((STATIC_DIR / "index.html").read_text())
