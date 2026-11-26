"""Online payment through Razorpay — api/payments.py and its routes.

**Razorpay is never called.** `FakeRazorpay` replaces the module-level functions
in `api/razorpay.py` for every test here; settings under TESTING point the API
base at a closed port, so a test that forgot the stub would fail on connect
rather than reach the merchant account. Signatures are computed for real, with
the placeholder secrets settings installs under TESTING.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.conf import settings
from django.test import override_settings
from django.utils import timezone

from api import razorpay
from api.models import Order
from api.payments import expire_unpaid_orders
from api.tests.base import APITestBase


class FakeRazorpay:
    """In-memory Razorpay: orders, payments and refunds, and a switch to fail."""

    def __init__(self):
        self.orders: dict[str, dict] = {}
        self.payments: dict[str, dict] = {}
        self.refunds: list[dict] = []
        self.captures: list[str] = []
        self.fail: set[str] = set()
        self._n = 0

    def _next(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}_{self._n:06d}"

    def _maybe_fail(self, name: str):
        if name in self.fail:
            raise razorpay.RazorpayError("stubbed failure", status=500)

    # --- the API ----------------------------------------------------------
    def create_order(self, *, amount_paise, receipt, notes):
        self._maybe_fail("create_order")
        oid = self._next("order")
        self.orders[oid] = {"id": oid, "amount": amount_paise, "receipt": receipt, "notes": notes}
        return self.orders[oid]

    def fetch_payment(self, payment_id):
        self._maybe_fail("fetch_payment")
        if payment_id not in self.payments:
            raise razorpay.RazorpayError("not found", status=400)
        return dict(self.payments[payment_id])

    def fetch_order_payments(self, order_id):
        self._maybe_fail("fetch_order_payments")
        items = [dict(p) for p in self.payments.values() if p["order_id"] == order_id]
        return {"items": items, "count": len(items)}

    def capture_payment(self, payment_id, amount_paise):
        self._maybe_fail("capture_payment")
        self.captures.append(payment_id)
        self.payments[payment_id]["status"] = "captured"
        return dict(self.payments[payment_id])

    def refund_payment(self, payment_id, *, amount_paise, notes):
        self._maybe_fail("refund_payment")
        refund = {"id": self._next("rfnd"), "payment_id": payment_id, "amount": amount_paise}
        self.refunds.append(refund)
        return refund

    # --- test helpers -----------------------------------------------------
    def pay(self, order_id: str, amount: int | None = None, status: str = "captured") -> str:
        pid = self._next("pay")
        self.payments[pid] = {
            "id": pid,
            "order_id": order_id,
            "amount": self.orders[order_id]["amount"] if amount is None else amount,
            "currency": "INR",
            "status": status,
        }
        return pid

    def install(self, test):
        for name in (
            "create_order", "fetch_payment", "fetch_order_payments",
            "capture_payment", "refund_payment",
        ):
            patcher = mock.patch.object(razorpay, name, getattr(self, name))
            patcher.start()
            test.addCleanup(patcher.stop)


def sign(order_id: str, payment_id: str) -> str:
    return hmac.new(
        settings.RAZORPAY_KEY_SECRET.encode(),
        f"{order_id}|{payment_id}".encode(),
        hashlib.sha256,
    ).hexdigest()


class PaymentTestBase(APITestBase):
    def setUp(self):
        super().setUp()
        self.gateway = FakeRazorpay()
        self.gateway.install(self)
        self.product = self.make_product(price="100.00", stock=10)
        # Checkout needs an account; tests that post directly rely on this.
        self.as_customer(self.shopper())

    def checkout_online(self, quantity: int = 2, **overrides):
        self.as_customer(self.shopper())
        return self.client.post(
            "/api/store/orders",
            self.checkout_payload(self.product, quantity, payment_method="online", **overrides),
            format="json",
        )

    def place_online(self, quantity: int = 2) -> Order:
        response = self.checkout_online(quantity)
        assert response.status_code == 201, response.data
        return Order.objects.get(pk=response.data["id"])

    def verify(self, order: Order, payment_id: str, signature: str | None = None, order_id=None):
        rzp_order = order_id or order.razorpay_order_id
        return self.client.post(
            f"/api/store/orders/{order.tracking_token}/payment/verify",
            {
                "razorpay_order_id": rzp_order,
                "razorpay_payment_id": payment_id,
                "razorpay_signature": signature or sign(rzp_order, payment_id),
            },
            format="json",
        )

    def paid_order(self) -> Order:
        order = self.place_online()
        response = self.verify(order, self.gateway.pay(order.razorpay_order_id))
        assert response.status_code == 200, response.data
        order.refresh_from_db()
        return order


class OnlineCheckoutTests(PaymentTestBase):
    def test_config_says_online_payment_is_available(self):
        response = self.client.get("/api/store/config")
        self.assertIs(response.data["online_payments"], True)

    @override_settings(ONLINE_PAYMENTS_ENABLED=False)
    def test_config_says_no_when_keys_are_missing(self):
        response = self.client.get("/api/store/config")
        self.assertIs(response.data["online_payments"], False)

    def test_online_checkout_holds_stock_and_returns_checkout_options(self):
        response = self.checkout_online(2)

        self.assertEqual(response.status_code, 201, response.data)
        order = Order.objects.get(pk=response.data["id"])
        self.assertEqual(order.status, Order.AWAITING_PAYMENT)
        self.assertEqual(order.payment_method, Order.ONLINE)
        self.assertIsNone(order.paid_at)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 8)

        payment = response.data["payment"]
        self.assertEqual(payment["razorpay_order_id"], order.razorpay_order_id)
        self.assertEqual(payment["key_id"], settings.RAZORPAY_KEY_ID)
        self.assertEqual(payment["currency"], "INR")
        # Paise, and exactly the server's own total.
        self.assertEqual(payment["amount"], int(order.grand_total * 100))
        self.assertEqual(self.gateway.orders[order.razorpay_order_id]["amount"], payment["amount"])
        self.assertGreaterEqual(payment["timeout"], 60)
        self.assertEqual(response.data["payment_status"], "awaiting")

    def test_online_orders_pay_no_cash_fee(self):
        """And the Razorpay order is for the fee-free total, to the paisa."""
        response = self.checkout_online(2)

        order = Order.objects.get(pk=response.data["id"])
        self.assertEqual(order.cod_fee, Decimal("0.00"))
        # 200 items, free delivery from 199, 5 handling.
        self.assertEqual(order.grand_total, Decimal("205.00"))
        self.assertEqual(response.data["payment"]["amount"], 20500)

    def test_online_quote_matches_online_checkout(self):
        items = [{"product_id": self.product.id, "quantity": 2}]
        self.as_anonymous()
        quoted = self.client.post(
            "/api/store/quote", {"items": items, "payment_method": "online"}, format="json"
        )
        placed = self.checkout_online(2)
        self.assertMoney(quoted.data["grand_total"], str(placed.data["grand_total"]))
        self.assertMoney(quoted.data["cod_fee"], "0.00")

    def test_cash_checkout_is_unchanged(self):
        order = self.place_order(self.product, 1)
        self.assertEqual(order.status, Order.PLACED)
        self.assertIsNone(order.razorpay_order_id)
        self.assertEqual(self.gateway.orders, {})

    def test_cash_checkout_response_has_no_payment_block(self):
        self.as_customer(self.shopper())
        response = self.client.post(
            "/api/store/orders", self.checkout_payload(self.product, 1), format="json"
        )
        self.assertNotIn("payment", response.data)

    @override_settings(ONLINE_PAYMENTS_ENABLED=False)
    def test_online_refused_when_not_configured(self):
        response = self.checkout_online()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(Order.objects.count(), 0)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 10)

    def test_gateway_down_cancels_the_order_and_returns_stock(self):
        self.gateway.fail.add("create_order")
        response = self.checkout_online()

        self.assertEqual(response.status_code, 502)
        order = Order.objects.get()
        self.assertEqual(order.status, Order.CANCELLED)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 10)

    def test_a_retry_after_the_gateway_failed_creates_a_fresh_order(self):
        payload = self.checkout_payload(self.product, 1, payment_method="online")
        self.gateway.fail.add("create_order")
        first = self.client.post("/api/store/orders", payload, format="json", HTTP_IDEMPOTENCY_KEY="k-2")
        self.assertEqual(first.status_code, 502)

        self.gateway.fail.clear()
        retry = self.client.post("/api/store/orders", payload, format="json", HTTP_IDEMPOTENCY_KEY="k-2")

        self.assertEqual(retry.status_code, 201, retry.data)
        self.assertEqual(retry.data["status"], Order.AWAITING_PAYMENT)
        self.assertIn("payment", retry.data)
        self.assertEqual(Order.objects.count(), 2)

    def test_a_broken_sweep_does_not_break_checkout(self):
        with mock.patch("api.payments.expire_unpaid_orders", side_effect=RuntimeError("boom")):
            response = self.checkout_online()
        self.assertEqual(response.status_code, 201, response.data)

    def test_idempotent_replay_reuses_the_razorpay_order(self):
        payload = self.checkout_payload(self.product, 1, payment_method="online")
        first = self.client.post("/api/store/orders", payload, format="json", HTTP_IDEMPOTENCY_KEY="k-1")
        second = self.client.post("/api/store/orders", payload, format="json", HTTP_IDEMPOTENCY_KEY="k-1")

        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(
            first.data["payment"]["razorpay_order_id"], second.data["payment"]["razorpay_order_id"]
        )
        self.assertEqual(len(self.gateway.orders), 1)

    def test_payment_route_reopens_the_same_razorpay_order(self):
        order = self.place_online()
        response = self.client.post(f"/api/store/orders/{order.tracking_token}/payment")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["razorpay_order_id"], order.razorpay_order_id)
        self.assertEqual(len(self.gateway.orders), 1)

    def test_payment_route_refuses_a_cash_order(self):
        order = self.place_order(self.product, 1)
        response = self.client.post(f"/api/store/orders/{order.tracking_token}/payment")
        self.assertEqual(response.status_code, 409)


class VerifyTests(PaymentTestBase):
    def test_a_verified_payment_places_the_order(self):
        order = self.place_online()
        pid = self.gateway.pay(order.razorpay_order_id)

        response = self.verify(order, pid)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], Order.PLACED)
        self.assertEqual(response.data["payment_status"], "paid")
        order.refresh_from_db()
        self.assertEqual(order.razorpay_payment_id, pid)
        self.assertIsNotNone(order.paid_at)
        self.assertEqual(order.amount_collected, order.grand_total)
        self.assertIsNone(order.collected_by)

    def test_a_bad_signature_changes_nothing(self):
        order = self.place_online()
        pid = self.gateway.pay(order.razorpay_order_id)

        response = self.verify(order, pid, signature="0" * 64)

        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.AWAITING_PAYMENT)
        self.assertIsNone(order.paid_at)

    def test_a_signature_for_another_razorpay_order_is_refused(self):
        order = self.place_online()
        other = self.gateway.create_order(amount_paise=1, receipt="x", notes={})
        pid = self.gateway.pay(other["id"])

        response = self.verify(order, pid, order_id=other["id"])

        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.AWAITING_PAYMENT)

    def test_a_short_payment_is_refused(self):
        order = self.place_online()
        pid = self.gateway.pay(order.razorpay_order_id, amount=100)

        response = self.verify(order, pid)

        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.AWAITING_PAYMENT)

    def test_a_failed_payment_is_refused(self):
        order = self.place_online()
        pid = self.gateway.pay(order.razorpay_order_id, status="failed")

        self.assertEqual(self.verify(order, pid).status_code, 400)

    def test_an_authorised_payment_is_captured(self):
        order = self.place_online()
        pid = self.gateway.pay(order.razorpay_order_id, status="authorized")

        response = self.verify(order, pid)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.gateway.captures, [pid])
        self.assertEqual(response.data["status"], Order.PLACED)

    def test_verify_is_idempotent(self):
        order = self.place_online()
        pid = self.gateway.pay(order.razorpay_order_id)
        self.verify(order, pid)
        order.refresh_from_db()
        first_paid_at = order.paid_at

        again = self.verify(order, pid)

        self.assertEqual(again.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.paid_at, first_paid_at)
        self.assertEqual(order.status, Order.PLACED)

    def test_a_second_payment_is_refunded_not_attached(self):
        order = self.paid_order()
        first = order.razorpay_payment_id
        second = self.gateway.pay(order.razorpay_order_id)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.verify(order, second)

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.razorpay_payment_id, first)
        self.assertEqual([r["payment_id"] for r in self.gateway.refunds], [second])

    def test_gateway_down_during_verify_is_502_and_retryable(self):
        order = self.place_online()
        pid = self.gateway.pay(order.razorpay_order_id)
        self.gateway.fail.add("fetch_payment")

        self.assertEqual(self.verify(order, pid).status_code, 502)

        self.gateway.fail.clear()
        self.assertEqual(self.verify(order, pid).status_code, 200)


class AwaitingOrdersStayOffTheBoardTests(PaymentTestBase):
    def test_unpaid_orders_are_not_on_the_board(self):
        unpaid = self.place_online()
        paid = self.paid_order()
        self.as_admin()

        ids = [o["id"] for o in self.client.get("/api/orders").data]

        self.assertIn(paid.pk, ids)
        self.assertNotIn(unpaid.pk, ids)

    def test_asking_for_them_by_status_shows_them(self):
        unpaid = self.place_online()
        self.as_admin()

        response = self.client.get("/api/orders", {"status": Order.AWAITING_PAYMENT})

        self.assertEqual([o["id"] for o in response.data], [unpaid.pk])

    def test_staff_cannot_move_an_unpaid_order_forward(self):
        order = self.place_online()
        self.as_admin()

        response = self.client.patch(
            f"/api/orders/{order.pk}/status", {"status": Order.PACKING}, format="json"
        )

        self.assertEqual(response.status_code, 409)


class ExpiryTests(PaymentTestBase):
    def backdate(self, order: Order, minutes: int):
        Order.objects.filter(pk=order.pk).update(
            created_at=timezone.now() - timedelta(minutes=minutes)
        )

    def test_an_abandoned_payment_is_cancelled_and_restocked(self):
        order = self.place_online(3)
        self.backdate(order, settings.PAYMENT_WINDOW_MINUTES + 1)

        self.assertEqual(expire_unpaid_orders(), 1)

        order.refresh_from_db()
        self.assertEqual(order.status, Order.CANCELLED)
        self.assertEqual(order.cancellation_reason, "Payment not completed")
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 10)

    def test_an_order_inside_the_window_is_left_alone(self):
        order = self.place_online()
        self.assertEqual(expire_unpaid_orders(), 0)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.AWAITING_PAYMENT)

    def test_a_paid_order_whose_verify_never_arrived_is_confirmed_not_cancelled(self):
        order = self.place_online()
        pid = self.gateway.pay(order.razorpay_order_id)
        self.backdate(order, settings.PAYMENT_WINDOW_MINUTES + 1)

        self.assertEqual(expire_unpaid_orders(), 0)

        order.refresh_from_db()
        self.assertEqual(order.status, Order.PLACED)
        self.assertEqual(order.razorpay_payment_id, pid)

    def test_gateway_down_during_sweep_keeps_the_order(self):
        order = self.place_online()
        self.backdate(order, settings.PAYMENT_WINDOW_MINUTES + 1)
        self.gateway.fail.add("fetch_order_payments")

        self.assertEqual(expire_unpaid_orders(), 0)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.AWAITING_PAYMENT)

    def test_tracking_an_expired_order_shows_it_cancelled(self):
        order = self.place_online()
        self.backdate(order, settings.PAYMENT_WINDOW_MINUTES + 1)

        response = self.client.get(f"/api/store/orders/{order.tracking_token}")

        self.assertEqual(response.data["status"], Order.CANCELLED)
        self.assertEqual(response.data["payment_status"], "unpaid")

    def test_money_arriving_after_expiry_is_refunded(self):
        order = self.place_online()
        self.backdate(order, settings.PAYMENT_WINDOW_MINUTES + 1)
        # Expire before Razorpay knows of any payment...
        expire_unpaid_orders()
        # ...then the customer's late payment lands.
        pid = self.gateway.pay(order.razorpay_order_id)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.verify(order, pid)

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.CANCELLED)
        self.assertEqual(order.razorpay_payment_id, pid)
        self.assertIsNotNone(order.refunded_at)
        self.assertEqual(self.gateway.refunds[0]["payment_id"], pid)


class RefundTests(PaymentTestBase):
    def test_cancelling_a_paid_order_refunds_it(self):
        order = self.paid_order()
        self.as_admin()

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                f"/api/orders/{order.pk}/status",
                {"status": Order.CANCELLED, "reason": "Out of stock"},
                format="json",
            )

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertIsNotNone(order.refunded_at)
        self.assertEqual(order.payment_status, "refunded")
        self.assertEqual(
            self.gateway.refunds, [{"id": order.razorpay_refund_id, "payment_id": order.razorpay_payment_id, "amount": int(order.grand_total * 100)}]
        )

    def test_customer_cancelling_an_unpaid_order_refunds_nothing(self):
        order = self.place_online()

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f"/api/store/orders/{order.tracking_token}/cancel", {}, format="json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.gateway.refunds, [])

    def test_a_failed_refund_is_recorded_and_can_be_retried(self):
        order = self.paid_order()
        self.gateway.fail.add("refund_payment")
        self.as_admin()

        with self.captureOnCommitCallbacks(execute=True):
            self.client.patch(
                f"/api/orders/{order.pk}/status", {"status": Order.CANCELLED}, format="json"
            )

        order.refresh_from_db()
        self.assertEqual(order.status, Order.CANCELLED)
        self.assertIsNone(order.refunded_at)
        self.assertTrue(order.refund_error)
        self.assertEqual(order.payment_status, "refund_pending")

        self.gateway.fail.clear()
        response = self.client.post(f"/api/orders/{order.pk}/refund", {}, format="json")

        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNotNone(response.data["refunded_at"])
        self.assertIsNone(response.data["refund_error"])

    def test_refund_is_idempotent(self):
        order = self.paid_order()
        self.as_admin()
        self.client.post(f"/api/orders/{order.pk}/refund", {}, format="json")
        self.client.post(f"/api/orders/{order.pk}/refund", {}, format="json")
        self.assertEqual(len(self.gateway.refunds), 1)

    def test_refunding_a_cash_order_is_409(self):
        order = self.place_order(self.product, 1)
        self.as_admin()
        response = self.client.post(f"/api/orders/{order.pk}/refund", {}, format="json")
        self.assertEqual(response.status_code, 409)

    def test_riders_cannot_refund(self):
        order = self.paid_order()
        self.as_rider(self.make_rider())
        response = self.client.post(f"/api/orders/{order.pk}/refund", {}, format="json")
        self.assertEqual(response.status_code, 403)


class DeliveryOfAPaidOrderTests(PaymentTestBase):
    def dispatched(self):
        order = self.paid_order()
        rider = self.make_rider()
        order.delivery_boy = rider
        order.save(update_fields=["delivery_boy"])
        self.advance(order, Order.PACKING, Order.READY, Order.DISPATCHED)
        return order, rider

    def test_delivering_does_not_restamp_the_payment(self):
        order, rider = self.dispatched()
        paid_at = order.paid_at
        self.as_rider(rider)

        response = self.client.patch(
            f"/api/orders/{order.pk}/status", {"status": Order.DELIVERED}, format="json"
        )

        self.assertEqual(response.status_code, 200, response.data)
        order.refresh_from_db()
        self.assertEqual(order.paid_at, paid_at)
        self.assertIsNone(order.collected_by)

    def test_a_rider_cannot_record_cash_on_a_paid_order(self):
        order, rider = self.dispatched()
        self.as_rider(rider)

        response = self.client.patch(
            f"/api/orders/{order.pk}/status",
            {"status": Order.DELIVERED, "amount_collected": "10.00"},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.DISPATCHED)

    def test_online_payments_are_not_in_the_till(self):
        order, rider = self.dispatched()
        self.as_rider(rider)
        self.client.patch(f"/api/orders/{order.pk}/status", {"status": Order.DELIVERED}, format="json")
        self.as_admin()

        response = self.client.get("/api/analytics/cash")

        self.assertEqual(response.data["orders"], 0)
        self.assertMoney(response.data["expected"], "0.00")


class WebhookTests(PaymentTestBase):
    URL = "/api/payments/razorpay/webhook"

    def post_event(self, event: dict, signature: str | None = None):
        body = json.dumps(event).encode()
        sig = signature or hmac.new(
            settings.RAZORPAY_WEBHOOK_SECRET.encode(), body, hashlib.sha256
        ).hexdigest()
        return self.client.generic(
            "POST", self.URL, body, content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE=sig,
        )

    def captured_event(self, payment_id: str) -> dict:
        return {
            "event": "payment.captured",
            "payload": {"payment": {"entity": self.gateway.payments[payment_id]}},
        }

    def test_a_signed_capture_places_the_order(self):
        order = self.place_online()
        pid = self.gateway.pay(order.razorpay_order_id)

        response = self.post_event(self.captured_event(pid))

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.PLACED)
        self.assertEqual(order.razorpay_payment_id, pid)

    def test_a_bad_signature_is_400_and_changes_nothing(self):
        order = self.place_online()
        pid = self.gateway.pay(order.razorpay_order_id)

        response = self.post_event(self.captured_event(pid), signature="f" * 64)

        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.AWAITING_PAYMENT)

    def test_unknown_events_and_orders_are_acknowledged(self):
        self.assertEqual(self.post_event({"event": "refund.created"}).status_code, 200)
        other = self.gateway.create_order(amount_paise=100, receipt="x", notes={})
        pid = self.gateway.pay(other["id"])
        self.assertEqual(self.post_event(self.captured_event(pid)).status_code, 200)

    def test_a_mismatched_amount_is_acknowledged_but_not_applied(self):
        order = self.place_online()
        pid = self.gateway.pay(order.razorpay_order_id, amount=1)

        response = self.post_event(self.captured_event(pid))

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.AWAITING_PAYMENT)

    @override_settings(RAZORPAY_WEBHOOK_SECRET="")
    def test_no_secret_is_503(self):
        response = self.client.generic("POST", self.URL, b"{}", content_type="application/json")
        self.assertEqual(response.status_code, 503)


class AnalyticsIgnoreAbandonedPaymentsTests(PaymentTestBase):
    def test_unpaid_and_abandoned_orders_are_not_sales(self):
        self.place_online()  # waiting
        abandoned = self.place_online()
        Order.objects.filter(pk=abandoned.pk).update(
            created_at=timezone.now() - timedelta(minutes=settings.PAYMENT_WINDOW_MINUTES + 1)
        )
        expire_unpaid_orders()
        paid = self.paid_order()

        self.assertEqual(list(Order.objects.sales().values_list("pk", flat=True)), [paid.pk])


class SignatureTests(APITestBase):
    def test_payment_signature(self):
        good = sign("order_1", "pay_1")
        self.assertTrue(razorpay.payment_signature_valid(
            razorpay_order_id="order_1", razorpay_payment_id="pay_1", signature=good
        ))
        self.assertFalse(razorpay.payment_signature_valid(
            razorpay_order_id="order_1", razorpay_payment_id="pay_2", signature=good
        ))
        self.assertFalse(razorpay.payment_signature_valid(
            razorpay_order_id="order_1", razorpay_payment_id="pay_1", signature=""
        ))

    def test_to_paise_refuses_fractions(self):
        self.assertEqual(razorpay.to_paise(Decimal("249.50")), 24950)
        with self.assertRaises(ValueError):
            razorpay.to_paise(Decimal("1.005"))
