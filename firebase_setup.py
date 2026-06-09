"""
Firebase Admin SDK + Firestore initialisation.
Imported once at server startup; safe to import multiple times (guards re-init).
"""

import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

import firebase_admin
from firebase_admin import credentials, firestore

_db = None


def init_firebase():
    global _db
    if _db is not None:
        return _db
    if not firebase_admin._apps:
        # Try both possible filenames in order
        candidates = [
            os.environ.get("FIREBASE_SERVICE_ACCOUNT_PATH", ""),
            "./service_account_key.json",
            "./firebase-service-account.json",
        ]
        sa_path = next((p for p in candidates if p and Path(p).exists()), None)
        if not sa_path:
            raise FileNotFoundError(
                "Firebase service account key not found. "
                "Place it at service_account_key.json or set FIREBASE_SERVICE_ACCOUNT_PATH."
            )
        cred = credentials.Certificate(str(Path(sa_path).resolve()))
        firebase_admin.initialize_app(cred)
    _db = firestore.client()
    return _db


def get_db():
    if _db is None:
        return init_firebase()
    return _db
