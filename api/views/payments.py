"""The payment provider calling us.

One route, and it is the only one in the API authenticated by a signature
rather than a token: Razorpay signs each webhook body with the webhook secret,
and `razorpay.webhook_signature_valid` checks it over the raw bytes before
anything is parsed.

**Why have a webhook at all, when the browser already reports the payment?**
Because the browser is the least reliable party on the path. A customer on
Aizawl mobile data whose card is charged and whose tab then dies never sends
the verify call, and without this their order would sit `Awaiting payment`
until the sweep — which does ask Razorpay before cancelling, so the money is
never lost, but the groceries wait fifteen minutes for no reason.

Answers:
- 200 for anything verified, including events and orders it does not know —
  Razorpay retries every non-2xx for a day.
- 400 for a bad signature. Nothing is applied.
- 502 when confirming needed Razorpay and Razorpay failed, so it retries.
- 503 when no webhook secret is configured.
"""

from __future__ import annotations

import json
import logging

from django.conf import settings
from drf_spectacular.utils import extend_schema
from rest_framework import status as http
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from api import payments, razorpay
from api.serializers import SuccessSerializer

logger = logging.getLogger(__name__)


class RazorpayWebhookView(APIView):
    """POST /api/payments/razorpay/webhook (public, signature-verified)."""

    # No identity: the signature is the authentication, and running the JWT
    # classes on Razorpay's request would only waste a header parse.
    authentication_classes: list = []
    permission_classes: list = []
    # Razorpay sends from a handful of IPs, often in bursts after an outage;
    # the default anonymous limit could drop real payments. The signature is
    # what keeps strangers out, not a rate limit.
    throttle_classes: list = []

    @extend_schema(request=None, responses=SuccessSerializer)
    def post(self, request):
        if not settings.RAZORPAY_WEBHOOK_SECRET:
            return Response(
                {"detail": "Webhook secret is not configured."},
                status=http.HTTP_503_SERVICE_UNAVAILABLE,
            )

        # Read before anything touches `request.data`: the signature is over
        # these exact bytes.
        body = request.body
        signature = request.headers.get("X-Razorpay-Signature", "")
        if not razorpay.webhook_signature_valid(body, signature):
            logger.warning("razorpay webhook signature rejected")
            return Response(
                {"detail": "Invalid signature."}, status=http.HTTP_400_BAD_REQUEST
            )

        try:
            event = json.loads(body)
        except ValueError:
            return Response({"detail": "Invalid JSON."}, status=http.HTTP_400_BAD_REQUEST)

        try:
            outcome = payments.handle_webhook(event)
        except ValidationError as exc:
            # A signed payment that does not match its order (wrong amount, not
            # completed). Retrying will not change that; log it and stop.
            logger.error(
                "razorpay webhook not applied",
                extra={"event": event.get("event"), "detail": str(exc.detail)},
            )
            outcome = "rejected"

        logger.info(
            "razorpay webhook handled",
            extra={"event": event.get("event"), "outcome": outcome},
        )
        return Response({"success": True})
