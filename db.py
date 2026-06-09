"""
Firestore data layer.

Schema
──────
users/{uid}
  email:           str
  display_name:    str
  created_at:      timestamp
  snaptrade_user_id:   str        # SnapTrade userId (== uid, by convention)
  snaptrade_user_secret: str      # SnapTrade userSecret (sensitive)
  broker_connected: bool          # True after SnapTrade brokerage auth completes
  broker_connected_at: timestamp  # when they first connected

users/{uid}/trades/{trade_id}
  (all columns from spy_trades.csv / other_trades.csv as fields)
  symbol: str
  is_spy: bool
  ...

users/{uid}/unmatched_opens/{order_id}
  ...
"""

from datetime import datetime, timezone
from firebase_setup import get_db


# ── User ──────────────────────────────────────────────────────────────────────

def get_user(uid: str) -> dict | None:
    doc = get_db().collection("users").document(uid).get()
    return doc.to_dict() if doc.exists else None


def create_user(uid: str, email: str, display_name: str,
                snaptrade_user_id: str, snaptrade_user_secret: str) -> dict:
    data = {
        "email": email,
        "display_name": display_name,
        "created_at": datetime.now(timezone.utc),
        "snaptrade_user_id": snaptrade_user_id,
        "snaptrade_user_secret": snaptrade_user_secret,
        "broker_connected": False,
        "broker_connected_at": None,
    }
    get_db().collection("users").document(uid).set(data)
    return data


def mark_broker_connected(uid: str):
    get_db().collection("users").document(uid).update({
        "broker_connected": True,
        "broker_connected_at": datetime.now(timezone.utc),
    })


# ── Trades ────────────────────────────────────────────────────────────────────

def upsert_trades(uid: str, rows: list[dict]):
    """Write trade rows to users/{uid}/trades. Dedup key = group_id + exit_time."""
    col = get_db().collection("users").document(uid).collection("trades")
    batch = get_db().batch()
    count = 0
    for row in rows:
        doc_id = f"{row.get('Group ID', '')}_{row.get('Exit Time', '')}".replace("/", "-").replace(" ", "_")
        ref = col.document(doc_id)
        batch.set(ref, row, merge=True)
        count += 1
        # Firestore batch limit is 500
        if count % 400 == 0:
            batch.commit()
            batch = get_db().batch()
    batch.commit()


def get_trades(uid: str, symbol: str | None = None) -> list[dict]:
    col = get_db().collection("users").document(uid).collection("trades")
    if symbol:
        docs = col.where("Symbol", "==", symbol.upper()).stream()
    else:
        docs = col.stream()
    return [d.to_dict() for d in docs]


def upsert_unmatched(uid: str, rows: list[dict]):
    col = get_db().collection("users").document(uid).collection("unmatched_opens")
    batch = get_db().batch()
    for row in rows:
        doc_id = row.get("Order ID", row.get("order_id", "unknown"))
        batch.set(col.document(str(doc_id)), row, merge=True)
    batch.commit()


def get_unmatched(uid: str) -> list[dict]:
    col = get_db().collection("users").document(uid).collection("unmatched_opens")
    return [d.to_dict() for d in col.stream()]


# ── Notes ─────────────────────────────────────────────────────────────────────

def get_notes(uid: str) -> dict:
    doc = get_db().collection("users").document(uid).collection("meta").document("notes").get()
    return doc.to_dict() or {} if doc.exists else {}


def save_note(uid: str, group_id: str, note: str):
    ref = get_db().collection("users").document(uid).collection("meta").document("notes")
    if note:
        ref.set({group_id: note}, merge=True)
    else:
        ref.update({group_id: firestore.DELETE_FIELD})
