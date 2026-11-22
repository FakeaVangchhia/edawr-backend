"""Online payment: from an unpaid order to a paid one, and back to a refund.

**The lifecycle.**

    checkout (payment_method="online")
        -> Order created as `Awaiting payment`, stock reserved   [checkout.py]
        -> start(): a Razorpay order for exactly `grand_total`   [here]
        -> the browser opens Razorpay Checkout with that id
        -> confirm(): verify, fetch, check amount, capture       [here]
        -> Order moves to `Placed`, `paid_at` stamped
           ... the ordinary state machine from here on ...
    cancel_order() on a paid online order -> refund on commit    [here]
    window closes unpaid -> expire_unpaid_orders() cancels and restocks

**Nothing about money is trusted from the browser.** The browser reports a
payment id and a signature. The signature proves Razorpay issued the pair; it
does not say how much was paid. So `confirm` always fetches the payment from
Razorpay and checks that it belongs to *this* order's Razorpay order, is in
INR, and is for exactly `to_paise(order.grand_total)` — the total the server
computed. A mismatch is refused, never "corrected".

**Three routes to confirm, one function.** The browser's verify call (fast,
the usual case); the signed webhook (catches a customer who closed the tab);
and `expire_unpaid_orders`, which asks Razorpay before cancelling anything (so
a deployment without a webhook still never cancels an order that was paid).
All three converge on `confirm`, which is idempotent: the second caller finds
the order already paid by that payment and returns it unchanged.

**No third-party call is made while a row lock is held,** except `refund`,
which holds one order row's lock across the call on purpose — a double refund
is the one outcome here worse than a slow request. Same reasoning as
`api/push.py`, which never calls out under `select_for_update`.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from api import razorpay
from api.exceptions import Conflict, PaymentGatewayError, PaymentsUnavailable
from api.models import Order

logger = logging.getLogger(__name__)

# Razorpay payment states that mean the money has moved, or can be moved by us.
CAPTURED = "captured"
AUTHORIZED = "authorized"


def ensure_enabled() -> None:
    if not settings.ONLINE_PAYMENTS_ENABLED:
        raise PaymentsUnavailable()


def _gateway(call, *args, **kwargs):
    """Run a Razorpay call, turning its failure into a 502 for the view."""
    try:
        return call(*args, **kwargs)
    except razorpay.RazorpayError as exc:
        raise PaymentGatewayError(
            "The payment provider could not be reached. Please try again."
        ) from exc


# --------------------------------------------------------------------------
# Starting a payment
# --------------------------------------------------------------------------
def start(order: Order) -> dict:
    """The parameters the browser needs to open Razorpay Checkout.

    Creates the Razorpay order on first call and reuses it after, so a page
    reload or a "Pay now" retry from the tracking page pays the same Razorpay
    order rather than opening a second one. Called by checkout and by
    `POST /api/store/orders/{token}/payment`.
    """
    ensure_enabled()
    if order.payment_method != Order.ONLINE:
        raise Conflict("This order is cash on delivery.")
    if order.status != Order.AWAITING_PAYMENT:
        raise Conflict("This order is not waiting for payment.")

    if not order.razorpay_order_id:
        created = _gateway(
            razorpay.create_order,
            amount_paise=razorpay.to_paise(order.grand_total),
            # Shown in the Razorpay dashboard; the order id is what a manager
            # will search for when a customer rings about a charge.
            receipt=f"edawr-{order.pk}",
            notes={"order_id": str(order.pk)},
        )
        # Conditional, outside any lock: two tabs starting payment at once each
        # create a Razorpay order, exactly one is recorded, and the other is an
        # unused Razorpay order that expires on its own. Holding the row lock
        # across the HTTP call instead would block the verify that follows.
        Order.objects.filter(pk=order.pk, razorpay_order_id__isnull=True).update(
            razorpay_order_id=created["id"]
        )
        order.refresh_from_db(fields=["razorpay_order_id"])

    expires_at = order.payment_expires_at
    remaining = int((expires_at - timezone.now()).total_seconds()) if expires_at else 0
    return {
        "provider": "razorpay",
        "key_id": settings.RAZORPAY_KEY_ID,
        "razorpay_order_id": order.razorpay_order_id,
        "amount": razorpay.to_paise(order.grand_total),
        "currency": "INR",
        "name": settings.STORE_NAME,
        "description": f"Order #{order.pk}",
        "expires_at": expires_at,
        # Checkout's own `timeout` (seconds). A minute short of our expiry, so
        # the modal closes before the sweep can cancel an order the customer is
        # still typing a card number into. Never below 60, which Razorpay
        # rejects as too short to be usable.
        "timeout": max(remaining - 60, 60),
        "prefill": {"name": order.customer_name, "contact": order.customer_phone},
    }


# --------------------------------------------------------------------------
# Confirming a payment
# --------------------------------------------------------------------------
def verify_from_browser(
    order: Order, *, razorpay_order_id: str, razorpay_payment_id: str, signature: str
) -> Order:
    """The Checkout success handler's report. Signature first, then `confirm`."""
    ensure_enabled()
    if order.payment_method != Order.ONLINE or not order.razorpay_order_id:
        raise Conflict("This order has no online payment to verify.")
    # The order id in the body must be this order's. Without the check a
    # signature valid for *another* Razorpay order would pass, since the
    # signature only binds the pair it was issued for.
    if razorpay_order_id != order.razorpay_order_id or not razorpay.payment_signature_valid(
        razorpay_order_id=razorpay_order_id,
        razorpay_payment_id=razorpay_payment_id,
        signature=signature,
    ):
        logger.warning("payment signature rejected", extra={"order_id": order.pk})
        raise ValidationError("That payment could not be verified.")
    return confirm(order, razorpay_payment_id)


def confirm(order: Order, razorpay_payment_id: str, payment: dict | None = None) -> Order:
    """Mark an order paid by `razorpay_payment_id`, after checking it with Razorpay.

    `payment` is the payment entity when the caller already has it (the
    webhook carries it, signed); otherwise it is fetched. Either way it is
    checked against the order before anything is written.

    Outcomes:
    - Awaiting payment, valid payment -> Placed, paid. The normal case.
    - Already paid by this payment -> returned unchanged (a replay).
    - Cancelled before the money arrived (the window closed) -> the payment
      is recorded and refunded, because the customer must get it back and the
      stock may already be gone.
    - Already paid by a *different* payment -> the second one is refunded.
    """
    if payment is None:
        payment = _gateway(razorpay.fetch_payment, razorpay_payment_id)

    expected = razorpay.to_paise(order.grand_total)
    if (
        payment.get("id") != razorpay_payment_id
        or payment.get("order_id") != order.razorpay_order_id
        or payment.get("currency") != "INR"
        or int(payment.get("amount") or 0) != expected
    ):
        logger.error(
            "payment does not match order",
            extra={
                "order_id": order.pk,
                "payment_id": razorpay_payment_id,
                "payment_order_id": payment.get("order_id"),
                "payment_amount": payment.get("amount"),
                "expected_amount": expected,
            },
        )
        raise ValidationError("That payment does not match this order.")

    state = payment.get("status")
    if state not in (CAPTURED, AUTHORIZED):
        raise ValidationError("The payment has not been completed.")

    # Read before capturing: an authorised-but-uncaptured payment for an order
    # that has already been cancelled is better left alone — Razorpay releases
    # an uncaptured authorisation by itself — than captured and refunded.
    current = Order.objects.only("status", "razorpay_payment_id").get(pk=order.pk)
    if state == AUTHORIZED:
        if current.status != Order.AWAITING_PAYMENT:
            logger.info(
                "authorised payment left uncaptured; order no longer awaiting",
                extra={"order_id": order.pk, "payment_id": razorpay_payment_id},
            )
            return Order.objects.get(pk=order.pk)
        # Only on an account set to manual capture; the default captures
        # automatically and the payment arrives here already `captured`.
        _gateway(razorpay.capture_payment, razorpay_payment_id, expected)

    with transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order.pk)

        if locked.razorpay_payment_id == razorpay_payment_id:
            return locked  # replay

        if locked.razorpay_payment_id:
            # Paid twice (two tabs, two cards). Keep the first; refund this one.
            logger.error(
                "second payment for an already-paid order; refunding it",
                extra={"order_id": locked.pk, "payment_id": razorpay_payment_id},
            )
            transaction.on_commit(
                lambda: _refund_stray_payment(locked.pk, razorpay_payment_id, expected)
            )
            return locked

        now = timezone.now()
        locked.razorpay_payment_id = razorpay_payment_id
        locked.paid_at = now
        locked.amount_collected = locked.grand_total
        changed = ["razorpay_payment_id", "paid_at", "amount_collected"]

        if locked.status == Order.AWAITING_PAYMENT:
            changed += locked.advance_status(Order.PLACED)
            locked.save(update_fields=changed)
            logger.info(
                "online payment confirmed",
                extra={"order_id": locked.pk, "payment_id": razorpay_payment_id},
            )
        else:
            # The window closed and the order was cancelled (stock returned)
            # before the money arrived. Record the payment so the refund has a
            # row to hang on, and send the money back.
            locked.save(update_fields=changed)
            logger.warning(
                "payment arrived for a cancelled order; refunding",
                extra={"order_id": locked.pk, "payment_id": razorpay_payment_id},
            )
            refund_on_commit(locked)

    return locked


# --------------------------------------------------------------------------
# Refunds
# --------------------------------------------------------------------------
def refund_due(order: Order) -> bool:
    return (
        order.payment_method == Order.ONLINE
        and order.paid_at is not None
        and order.razorpay_payment_id is not None
        and order.refunded_at is None
    )


def refund(order: Order, *, reason: str = "") -> Order:
    """Refund an online order in full. Idempotent on `refunded_at`.

    Raises `PaymentGatewayError` (502) when Razorpay refuses, after recording
    why on `refund_error` so the console can show it.
    """
    with transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order.pk)
        if locked.refunded_at is not None:
            return locked
        if not refund_due(locked):
            raise Conflict("This order has no online payment to refund.")

        try:
            result = razorpay.refund_payment(
                locked.razorpay_payment_id,
                amount_paise=razorpay.to_paise(locked.amount_collected or locked.grand_total),
                notes={"order_id": str(locked.pk), "reason": (reason or "")[:200]},
            )
        except razorpay.RazorpayError as exc:
            locked.refund_error = str(exc)[:255]
            locked.save(update_fields=["refund_error"])
            # The save above must survive the raise below, so leave the atomic
            # block cleanly first and raise outside it.
            failed = exc
        else:
            failed = None
            locked.razorpay_refund_id = result.get("id")
            locked.refunded_at = timezone.now()
            locked.refund_error = None
            locked.save(update_fields=["razorpay_refund_id", "refunded_at", "refund_error"])
            logger.info(
                "order refunded",
                extra={"order_id": locked.pk, "refund_id": locked.razorpay_refund_id},
            )

    if failed is not None:
        logger.error("refund failed", extra={"order_id": order.pk, "error": str(failed)})
        raise PaymentGatewayError(f"Razorpay refused the refund: {failed}") from failed
    return locked


def refund_on_commit(order: Order, reason: str = "") -> None:
    """Refund after the surrounding transaction commits, never failing it.

    Used by `checkout.cancel_order`: the cancellation is the decision and must
    land whether or not Razorpay answers. A refund that fails here leaves
    `refund_error` set and `refunded_at` empty, and `POST /api/orders/{id}/refund`
    is the retry. The hook has its own `try` for the same reason `api/push.py`'s
    does — anything raised in a commit hook is a 500 on a request whose work
    already committed.
    """
    pk = order.pk

    def run():
        try:
            refund(Order.objects.get(pk=pk), reason=reason)
        except Exception:  # noqa: BLE001 — recorded on the row and logged in refund()
            logger.exception("automatic refund did not complete", extra={"order_id": pk})

    transaction.on_commit(run)


def _refund_stray_payment(order_pk: int, payment_id: str, amount_paise: int) -> None:
    try:
        razorpay.refund_payment(
            payment_id,
            amount_paise=amount_paise,
            notes={"order_id": str(order_pk), "reason": "duplicate payment"},
        )
    except Exception:  # noqa: BLE001
        logger.exception(
            "duplicate payment could not be refunded automatically",
            extra={"order_id": order_pk, "payment_id": payment_id},
        )


# --------------------------------------------------------------------------
# Abandoned payments
# --------------------------------------------------------------------------
def expire_unpaid_orders(now=None) -> int:
    """Cancel online orders whose payment window has closed, returning stock.

    There is no background worker, so this is called lazily — at the start of
    every checkout and on every staff order listing — and by
    `manage.py expire_payments` for a cron. Cheap when there is nothing to do:
    one indexed query on `status`.

    **Asks Razorpay before cancelling.** A customer whose verify call never
    arrived and whose webhook was not configured has still paid; cancelling
    their order would take their money and their groceries. So an order with a
    Razorpay order id is checked for a captured payment first, and confirmed
    instead if there is one.
    """
    from api.checkout import cancel_order  # checkout imports this module

    now = now or timezone.now()
    cutoff = now - timedelta(minutes=settings.PAYMENT_WINDOW_MINUTES)
    stale = list(
        Order.objects.filter(status=Order.AWAITING_PAYMENT, created_at__lt=cutoff)
    )
    expired = 0
    for order in stale:
        if order.razorpay_order_id and settings.ONLINE_PAYMENTS_ENABLED:
            try:
                payments = razorpay.fetch_order_payments(order.razorpay_order_id)
            except razorpay.RazorpayError:
                # Cannot tell whether it was paid, so do not cancel it yet. The
                # next sweep asks again; the stock stays held a little longer,
                # which is the cheap side of this mistake.
                continue
            paid = next(
                (p for p in payments.get("items", []) if p.get("status") in (CAPTURED, AUTHORIZED)),
                None,
            )
            if paid is not None:
                try:
                    confirm(order, paid["id"], payment=paid)
                except Exception:  # noqa: BLE001
                    logger.exception("sweep could not confirm a paid order", extra={"order_id": order.pk})
                continue
        try:
            cancel_order(order, "Payment not completed")
            expired += 1
        except Conflict:
            continue  # moved on (paid or cancelled) since we read it
    if expired:
        logger.info("unpaid online orders expired", extra={"count": expired})
    return expired


def sweep_quietly() -> None:
    """`expire_unpaid_orders` for the lazy call sites, never raising.

    Checkout, the order board and the tracking page each sweep on the way
    past. None of them is *about* the sweep, so a failure in it — Razorpay
    answering garbage, a lock timeout — must cost a log line, not the
    customer's checkout. Same contract as `api/audit.py`.
    """
    try:
        expire_unpaid_orders()
    except Exception:  # noqa: BLE001
        logger.exception("lazy payment sweep failed")


# --------------------------------------------------------------------------
# Webhook
# --------------------------------------------------------------------------
HANDLED_EVENTS = {"payment.captured", "payment.authorized", "order.paid"}


def handle_webhook(event: dict) -> str:
    """Apply one verified webhook event. Returns a short word for the log.

    Unknown events and unknown orders are acknowledged (the view answers 200)
    rather than refused: Razorpay retries anything that is not 2xx for a day,
    and retrying an event we will never understand helps nobody.
    """
    name = event.get("event")
    if name not in HANDLED_EVENTS:
        return "ignored"

    payment = (((event.get("payload") or {}).get("payment") or {}).get("entity")) or {}
    razorpay_order_id = payment.get("order_id")
    payment_id = payment.get("id")
    if not (razorpay_order_id and payment_id):
        return "ignored"

    order = Order.objects.filter(razorpay_order_id=razorpay_order_id).first()
    if order is None:
        logger.warning(
            "webhook for an unknown razorpay order",
            extra={"razorpay_order_id": razorpay_order_id, "payment_id": payment_id},
        )
        return "unknown-order"

    # The entity is signed, so it is trusted as the payment record — but it is
    # still checked against the order by `confirm`, exactly as a fetched one is.
    confirm(order, payment_id, payment=payment)
    return "confirmed"
