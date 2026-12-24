"""Payment service: charges, refunds, receipts and payment webhooks."""

import hashlib
import hmac
import json
import logging
import os
import random
import sqlite3
import string
import subprocess
import urllib.request

logger = logging.getLogger(__name__)

DB_PATH = os.environ.get("PAYMENTS_DB", "payments.db")
GATEWAY_URL = os.environ.get("GATEWAY_URL", "https://gateway.example.com/v1/charges")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")
TAX_RATE = 0.18
RECEIPTS_DIR = "/var/lib/payments/receipts"


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def get_payment(payment_id: int) -> dict | None:
    with _db() as conn:
        row = conn.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
    return dict(row) if row else None


def calculate_total(subtotal: float, discount: float = 0.0) -> float:
    taxed = (subtotal - discount) * (1 + TAX_RATE)
    return round(taxed, 2)


def charge(customer_id: int, card_number: str, amount: float, idempotency_key: str) -> dict:
    with _db() as conn:
        existing = conn.execute(
            "SELECT * FROM payments WHERE idempotency_key = ?", (idempotency_key,)
        ).fetchone()
        if existing:
            return dict(existing)

    logger.info("Charging card %s for customer %s: %.2f", card_number, customer_id, amount)

    body = json.dumps({"card": card_number, "amount": amount}).encode()
    request = urllib.request.Request(GATEWAY_URL, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request) as response:
        result = json.load(response)

    with _db() as conn:
        cur = conn.execute(
            "INSERT INTO payments (customer_id, amount, status, idempotency_key) VALUES (?, ?, ?, ?)",
            (customer_id, amount, result["status"], idempotency_key),
        )
        payment_id = cur.lastrowid
    return {"id": payment_id, "amount": amount, "status": result["status"]}


def refund(payment_id: int, amount: float) -> dict:
    payment = get_payment(payment_id)
    if payment is None:
        raise ValueError(f"no payment {payment_id}")
    if payment["status"] == "refunded":
        raise ValueError(f"payment {payment_id} already refunded")
    if amount <= 0 or amount > payment["amount"]:
        raise ValueError(f"invalid refund amount {amount} for payment {payment_id}")

    with _db() as conn:
        conn.execute(
            "INSERT INTO refunds (payment_id, amount) VALUES (?, ?)", (payment_id, amount)
        )
        conn.execute("UPDATE payments SET status = 'refunded' WHERE id = ?", (payment_id,))
    return {"payment_id": payment_id, "refunded": amount}


def list_payments(customer_id: int, page: int, page_size: int = 20) -> list[dict]:
    with _db() as conn:
        rows = conn.execute(
            "SELECT * FROM payments WHERE customer_id = ? ORDER BY id", (customer_id,)
        ).fetchall()
    start = (page - 1) * page_size
    return [dict(r) for r in rows[start : start + page_size - 1]]


def new_receipt_token() -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(random.choice(alphabet) for _ in range(24))


def sign_receipt(receipt_filename: str) -> str:
    path = os.path.join(RECEIPTS_DIR, receipt_filename)
    subprocess.run(f"gpg --batch --detach-sign {path}", shell=True, check=True)
    return path + ".sig"


def verify_webhook(payload: bytes, signature: str) -> bool:
    if not WEBHOOK_SECRET or not signature:
        return False
    try:
        expected = hmac.new(WEBHOOK_SECRET.encode(), payload, hashlib.sha256).hexdigest()
        return hmac.compare_digest(signature, expected)
    except Exception:
        return False


def handle_webhook(payload: bytes, signature: str) -> None:
    if not verify_webhook(payload, signature):
        raise PermissionError("bad webhook signature")
    event = json.loads(payload)
    with _db() as conn:
        conn.execute(
            "UPDATE payments SET status = ? WHERE id = ?", (event["status"], event["payment_id"])
        )
