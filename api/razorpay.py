"""The wire to Razorpay: a handful of API calls and two signature checks.

Deliberately thin and deliberately standard-library. The official SDK is a
wrapper around `requests` that adds nothing this needs — six endpoints, Basic
auth, JSON — and every dependency on the money path is one more thing to audit.
Everything that *decides* anything lives in `api/payments.py`; this module only
talks.

**Amounts cross this boundary in paise, as integers.** Razorpay has no decimal
type; `amount: 24950` means ₹249.50. `to_paise()` is the one conversion, and it
refuses a value that is not already a whole number of paise rather than
rounding it — every total reaching here was quantised by `api/pricing.py`, so a
fraction of a paisa is a bug upstream, not something to paper over.

**Signatures are compared with `hmac.compare_digest`**, never `==`, so the
comparison takes the same time however many leading characters match.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import urllib.error
import urllib.request
from decimal import Decimal

from django.conf import settings

logger = logging.getLogger(__name__)


class RazorpayError(Exception):
    """Razorpay could not be reached, or refused the request.

    `status` is the HTTP status when there was a response (None for a network
    failure). Views answer **502** for this: the request was fine, the upstream
    was not.
    """

    def __init__(self, message: str, status: int | None = None, payload: dict | None = None):
        super().__init__(message)
        self.status = status
        self.payload = payload or {}


def to_paise(amount: Decimal) -> int:
    paise = Decimal(amount) * 100
    if paise != paise.to_integral_value():
        raise ValueError(f"{amount} is not a whole number of paise.")
    return int(paise)


def _request(method: str, path: str, body: dict | None = None) -> dict:
    url = f"{settings.RAZORPAY_API_BASE}{path}"
    credentials = f"{settings.RAZORPAY_KEY_ID}:{settings.RAZORPAY_KEY_SECRET}"
    headers = {
        "Authorization": "Basic " + base64.b64encode(credentials.encode()).decode(),
        "Accept": "application/json",
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=settings.RAZORPAY_TIMEOUT_SECONDS) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read() or b"{}")
        except ValueError:
            payload = {}
        description = (payload.get("error") or {}).get("description") or exc.reason
        # Logged without the body we sent: it carries the customer's notes.
        logger.warning(
            "razorpay request refused",
            extra={"path": path, "status": exc.code, "description": description},
        )
        raise RazorpayError(str(description), status=exc.code, payload=payload) from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        logger.warning("razorpay unreachable", extra={"path": path, "error": str(exc)})
        raise RazorpayError("The payment provider could not be reached.") from exc


# --- the calls -------------------------------------------------------------
def create_order(*, amount_paise: int, receipt: str, notes: dict) -> dict:
    """POST /orders. Returns Razorpay's order, whose `id` starts `order_`."""
    return _request(
        "POST",
        "/orders",
        {"amount": amount_paise, "currency": "INR", "receipt": receipt, "notes": notes},
    )


def fetch_payment(payment_id: str) -> dict:
    return _request("GET", f"/payments/{payment_id}")


def fetch_order_payments(razorpay_order_id: str) -> dict:
    """GET /orders/{id}/payments — every attempt against one Razorpay order."""
    return _request("GET", f"/orders/{razorpay_order_id}/payments")


def capture_payment(payment_id: str, amount_paise: int) -> dict:
    """Only needed on an account set to manual capture; see payments.confirm."""
    return _request(
        "POST",
        f"/payments/{payment_id}/capture",
        {"amount": amount_paise, "currency": "INR"},
    )


def refund_payment(payment_id: str, *, amount_paise: int, notes: dict) -> dict:
    return _request(
        "POST",
        f"/payments/{payment_id}/refund",
        {"amount": amount_paise, "notes": notes},
    )


# --- signatures ------------------------------------------------------------
def _hmac_hex(secret: str, message: bytes) -> str:
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def payment_signature_valid(*, razorpay_order_id: str, razorpay_payment_id: str, signature: str) -> bool:
    """The signature Checkout hands the browser after a successful payment.

    HMAC-SHA256 of `"<order_id>|<payment_id>"` under the **API key secret**.
    It proves Razorpay issued this pair; it does not by itself prove the amount,
    which is why `payments.confirm` also fetches the payment.
    """
    if not (settings.RAZORPAY_KEY_SECRET and signature):
        return False
    expected = _hmac_hex(
        settings.RAZORPAY_KEY_SECRET,
        f"{razorpay_order_id}|{razorpay_payment_id}".encode(),
    )
    return hmac.compare_digest(expected, signature)


def webhook_signature_valid(body: bytes, signature: str) -> bool:
    """HMAC-SHA256 of the raw request body under the **webhook secret**.

    The raw bytes, not a re-serialised parse: re-encoding JSON changes spacing
    and key order, and the signature is over exactly what was sent.
    """
    if not (settings.RAZORPAY_WEBHOOK_SECRET and signature):
        return False
    return hmac.compare_digest(_hmac_hex(settings.RAZORPAY_WEBHOOK_SECRET, body), signature)
