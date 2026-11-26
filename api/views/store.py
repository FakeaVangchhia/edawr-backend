"""The storefront: catalogue, basket pricing, checkout and tracking.

Everything in this module is reachable without a token **except placing an
order**, which `CheckoutView` gates on a customer token — see its docstring.
The rest being public is what makes the module boundary a security control. `products.py` inherits `AdminAPIView` and is
admin-only; nothing here does, and nothing here may return a serializer that
carries staff-only data. That is why the catalogue uses
`StoreProductSerializer` rather than the `ProductSerializer` the admin console
gets — cost price, supplier and shelf location are not the customer's business,
and keeping them out is a property of the class rather than of somebody
remembering to exclude a field.

Order tracking is public too, and that needs justifying. A customer here has no
account, so there is nothing to authenticate them *with*. Instead the order
carries a 190-bit `tracking_token` handed back once at checkout: possession of
the token is the credential. The endpoint is keyed on that token and never on
the order id, so there is no sequence to walk.
"""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.db.models import Count, F, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from api import payments, sms
from api.checkout import BasketUnavailable, cancel_order, place_order, quote
from api.exceptions import PaymentGatewayError
from api.models import (
    Category,
    Customer,
    Order,
    OrderItem,
    Product,
    Promo,
    StoreSettings,
    Suggestion,
)
from api.paging import read_page
from api.permissions import IsCustomer
from api.pricing import cod_fee_for, default_tier, delivery_tiers, money, resolve_tier
from api.serializers import (
    BasketQuoteSerializer,
    CancelOrderSerializer,
    CheckoutSerializer,
    CustomerLocationReportSerializer,
    OrderTrackingSerializer,
    PaymentStartSerializer,
    PaymentVerifySerializer,
    StoreCategorySerializer,
    StoreConfigSerializer,
    StoreProductSerializer,
    StorePromoSerializer,
    SuggestionCreateSerializer,
    TrackedRiderLocationSerializer,
)
from api import location as location_service

TRACKED_ORDERS = Order.objects.with_details()


class StoreConfigView(APIView):
    """GET /api/store/config — the promise, the tiers and the fees, from one source.

    The storefront renders "delivery in 15 minutes", "free delivery over ₹199",
    a fee line in the cart and the two options in the speed picker. Hardcoding
    any of those in React means they go stale the day someone edits the
    environment, and the customer is then quoted one number and charged another.
    """

    @extend_schema(responses=StoreConfigSerializer)
    def get(self, request):
        fallback = default_tier()
        store = StoreSettings.load()
        return Response(
            StoreConfigSerializer(
                {
                    "store_name": settings.STORE_NAME,
                    "store_city": settings.STORE_CITY,
                    "delivery_tiers": [
                        {
                            "key": tier.key,
                            "label": tier.label,
                            "fee": tier.fee,
                            "promise_minutes": tier.promise_minutes,
                        }
                        for tier in delivery_tiers()
                    ],
                    "free_delivery_above": money(settings.FREE_DELIVERY_ABOVE),
                    "handling_fee": money(settings.HANDLING_FEE),
                    "min_order_value": money(settings.MIN_ORDER_VALUE),
                    # The flat pair: the default tier's numbers, for callers
                    # that only want "what does this store promise?".
                    "promise_minutes": fallback.promise_minutes,
                    "delivery_fee": fallback.fee,
                    # Answered here so the storefront can say "we open at 07:00"
                    # on the cart, rather than accepting a basket, collecting an
                    # address, and only then refusing it. `closed_reason` is the
                    # same string the checkout endpoint would refuse with,
                    # produced by the same method — two implementations of
                    # "are we open?" is how a shop shows one message and enforces
                    # another.
                    "is_open": store.is_open(),
                    "closed_reason": store.closed_reason(),
                    "opens_at": store.opens_at,
                    "closes_at": store.closes_at,
                    "delivery_radius_km": store.delivery_radius_km,
                    "store_latitude": store.store_latitude,
                    "store_longitude": store.store_longitude,
                    "online_payments": settings.ONLINE_PAYMENTS_ENABLED,
                    # What choosing cash adds, so the payment step can say
                    # "+₹10" beside the option before the customer picks it.
                    # Zero whenever online payment is off: cash is then the
                    # only way to pay and carries no surcharge.
                    "cod_fee": cod_fee_for(Order.COD),
                    # Whether "Forgot password?" can text a code, so the reset
                    # screen says "we will text you" or "ask at the shop" up
                    # front instead of letting the customer find the 503.
                    "password_reset_by_sms": sms.can_send(),
                }
            ).data
        )


# How far back "most ordered" looks.
#
# A window rather than all time, because a product that sold well last winter is
# not what the shop is selling now, and an all-time ranking calcifies: whatever
# led on day one keeps leading, which is a recommendation that stops responding
# to the store. Thirty days matches the console's analytics default, so the
# storefront's idea of popular and the manager's are the same idea.
POPULAR_WINDOW_DAYS = 30


def _sold_since(window_days: int = POPULAR_WINDOW_DAYS):
    """`{category_name_lowercased: units sold}` over the window.

    Grouped through `product__category`, matching
    `analytics.CategoryShareView` — `OrderItem` snapshots the product's name and
    price but not its category, so this reads the category a product sits in
    *today*. Moving a product between categories moves its history with it, which is
    the intended reading of "how is Dairy doing".

    Lower-cased keys for the same reason the tile lookup uses them: "Dairy" and
    "dairy" are one category to a shopper, and `Product.category` is free text
    that has been typed both ways.
    """
    since = timezone.now() - timedelta(days=window_days)

    rows = (
        OrderItem.objects.filter(order__created_at__gte=since)
        .exclude(order__status__in=(Order.CANCELLED, Order.FAILED, Order.AWAITING_PAYMENT))
        .values(category=F("product__category"))
        .annotate(units=Coalesce(Sum("quantity"), 0))
    )

    sold: dict[str, int] = {}
    for row in rows:
        name = (row["category"] or "").strip().lower()
        if name:
            sold[name] = sold.get(name, 0) + row["units"]
    return sold


def _by_popularity(products):
    """Order a product queryset by units actually sold, most first.

    **Counted from `OrderItem.quantity`, over orders that became sales.**
    Cancelled and failed orders are excluded for the same reason
    `api/views/analytics.py::counted_orders` excludes them: neither is demand the
    store met, and a run of refused deliveries would otherwise promote the very
    product people keep sending back.

    Products with no sales in the window are not dropped — they sort last, on
    the default ordering. A shop open for a week would otherwise have an almost
    empty "most ordered", and a new product would be invisible until somebody
    bought one, which nobody could, because it was invisible.

    One aggregate, deliberately. `Sum` over the `order_items` join is correct
    precisely because it is the only annotation here — a product with six sales
    produces six joined rows and summing all six is the number wanted. Adding a
    second aggregate over a different relation to the same query is where that
    stops being true and both come back multiplied.
    """
    since = timezone.now() - timedelta(days=POPULAR_WINDOW_DAYS)

    sold = Sum(
        "order_items__quantity",
        filter=Q(order_items__order__created_at__gte=since)
        & ~Q(
            order_items__order__status__in=(
                Order.CANCELLED, Order.FAILED, Order.AWAITING_PAYMENT
            )
        ),
    )

    return (
        products.annotate(
            units_sold=Coalesce(sold, 0),
            # A *boolean*, not the stock level. Ordering by `-stock` — which is
            # what the default ordering below does, and what this did first —
            # sorts by how many units are on the shelf, so the best-stocked
            # product wins and popularity never gets a say. What is wanted here
            # is only "can they buy it at all", as a tiebreak-free first key.
            is_available=Q(stock__gt=0),
        )
        # In stock first regardless of popularity: the most-ordered thing in the
        # shop is no use at the top of the page if nobody can buy it today.
        .order_by("-is_available", "-units_sold", "price", "id")
    )


class StoreProductListView(APIView):
    """GET /api/store/products — the sellable catalogue.

    Filtering and paging happen in SQL rather than in the browser: returning
    every product for React to filter is fine for ten rows and indefensible for
    a real catalogue, because it ships the whole inventory on first paint.
    """

    @extend_schema(
        parameters=[
            OpenApiParameter("q", str, description="Search name, brand, category, description."),
            OpenApiParameter("category", str, description="Exact category name (case-insensitive)."),
            OpenApiParameter(
                "sort",
                str,
                description=(
                    "`popular` orders by units actually sold in the last "
                    f"{POPULAR_WINDOW_DAYS} days. Anything else is the default: "
                    "in stock first, then cheapest."
                ),
            ),
            OpenApiParameter("limit", int, description=f"Max rows (default {settings.STORE_PAGE_SIZE})."),
            OpenApiParameter("offset", int, description="Rows to skip."),
        ],
        responses=StoreProductSerializer(many=True),
    )
    def get(self, request):
        products = Product.objects.filter(status=Product.ACTIVE)

        category = (request.query_params.get("category") or "").strip()
        if category and category.lower() != "all":
            products = products.filter(category__iexact=category)

        search = (request.query_params.get("q") or "").strip()
        if search:
            products = products.filter(
                Q(name__icontains=search)
                | Q(brand__icontains=search)
                | Q(category__icontains=search)
                | Q(description__icontains=search)
            )

        if (request.query_params.get("sort") or "").strip().lower() == "popular":
            products = _by_popularity(products)
        else:
            # In-stock items first, then cheapest, so the top of a category is
            # always something the customer can actually buy.
            products = products.order_by("-stock", "price", "id")

        limit, offset = read_page(request)
        return Response(
            StoreProductSerializer(products[offset : offset + limit], many=True).data
        )


class StoreProductDetailView(APIView):
    """GET /api/store/products/{id} — one product, for its own page.

    The catalogue list already carries every field this returns, but a product
    page reached by a shared link or a reload has no list to read from, and
    fetching the whole catalogue to find one row is the sort of thing that works
    at seed scale and falls over at a real one.

    It answers with `StoreProductSerializer`, the same narrow shape as the list.
    The admin's `/api/products/{id}` looks like an easier route to the same data
    and is not: it carries cost price, supplier and shelf location, and it is
    admin-only for exactly that reason.

    An inactive product is a 404 rather than a 200 with a flag. It is not for
    sale, so there is no page for it — and answering differently for "withdrawn"
    than for "never existed" tells a scraper which ids are real.
    """

    @extend_schema(responses=StoreProductSerializer)
    def get(self, request, product_id: int):
        product = (
            Product.objects.filter(status=Product.ACTIVE, pk=product_id).first()
        )
        if product is None:
            raise NotFound("We could not find that product.")
        return Response(StoreProductSerializer(product).data)


class StoreCategoryListView(APIView):
    """GET /api/store/categories — the tiles in the category rail.

    Built from the products that actually exist rather than from the Category
    table, so a category with nothing sellable in it never renders as an empty
    category. `Category` rows supply the tile image, matched by name — that
    name-based relationship is how this schema has always joined the two, since
    `Product.category` is free text rather than a foreign key.
    """

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "sort",
                str,
                description=(
                    "`popular` orders categories by units sold in the last "
                    f"{POPULAR_WINDOW_DAYS} days. Anything else keeps the "
                    "manager's own sort order."
                ),
            )
        ],
        responses=StoreCategorySerializer(many=True),
    )
    def get(self, request):
        counts = (
            Product.objects.filter(status=Product.ACTIVE)
            .exclude(category__isnull=True)
            .exclude(category__exact="")
            .values("category")
            .annotate(product_count=Count("id"))
        )

        # Lower-cased keys because "Dairy" and "dairy" are one category to a
        # shopper, and `Product.category` is free text typed both ways.
        meta = {
            category.name.strip().lower(): category
            for category in Category.objects.filter(status=Category.ACTIVE)
        }

        tiles = []
        for row in counts:
            name = (row["category"] or "").strip()
            record = meta.get(name.lower())
            tiles.append(
                {
                    "name": name,
                    "image_url": record.image_url if record else None,
                    "product_count": row["product_count"],
                    "_sort": (record.sort_order if record else 0, name.lower()),
                }
            )

        if (request.query_params.get("sort") or "").strip().lower() == "popular":
            # Busiest category first, with the manager's order as the tiebreak so a
            # store with no sales yet still gets the arrangement they chose
            # rather than something alphabetical pretending to be a ranking.
            sold = _sold_since()
            tiles.sort(key=lambda tile: (-sold.get(tile["name"].lower(), 0), tile["_sort"]))
        else:
            # The order the manager sorted them into. `sort_order` exists so the
            # shop front is a decision rather than an accident.
            tiles.sort(key=lambda tile: tile["_sort"])

        for tile in tiles:
            tile.pop("_sort")
        return Response(StoreCategorySerializer(tiles, many=True).data)


class BasketQuoteView(APIView):
    """POST /api/store/quote — what this basket would cost.

    Exists so the cart drawer and the final bill are produced by one
    implementation. The obvious alternative — adding up line totals in
    TypeScript — is a second pricing engine that drifts from this one the first
    time a fee changes, and the customer notices at the worst possible moment.

    Takes no locks and writes nothing: quoting is a read.
    """

    throttle_scope = "tracking"

    @extend_schema(request=CheckoutSerializer, responses=BasketQuoteSerializer)
    def post(self, request):
        # `request.data` is whatever the parser produced, and a top-level JSON
        # array parses to a list. Calling .get() on that raises AttributeError,
        # which api/exceptions.py deliberately does not handle -- so a one-line
        # body shape mistake became an unhandled 500 on a public, unauthenticated
        # endpoint. No legitimate client sends that shape; say so as a 400.
        if not isinstance(request.data, dict):
            raise ValidationError("Expected a JSON object with an `items` array.")

        items = request.data.get("items")
        requested_tier = request.data.get("delivery_type")
        # Optional, and cash when omitted — the same default checkout applies,
        # so a client that never sends it is quoted the total it will be
        # charged. The checkout's payment step sends it, because cash carries
        # its own fee and the bill on the confirm screen must include it.
        requested_method = request.data.get("payment_method")

        # An empty cart is a normal state, not an error — the drawer opens
        # before anything is in it. Answer with a zeroed bill rather than a 400
        # the UI would have to special-case. It still names a tier, so the
        # picker has something to render before the first item goes in.
        if not isinstance(items, list) or not items:
            method = Order.ONLINE if requested_method == Order.ONLINE else Order.COD
            return Response(self._empty_quote(resolve_tier(requested_tier), method))

        # Reuse the checkout serializer's item rules (quantity caps, duplicate
        # merging) and its tier validation, without requiring the customer
        # details, which they have not typed yet at the point the cart drawer
        # opens.
        payload = {
            "items": items,
            # Placeholders that satisfy the required customer fields; none
            # of them are read by the pricing path.
            "customer_name": "quote",
            "customer_phone": "+919000000000",
            "customer_address": "quote placeholder address",
        }
        if requested_tier is not None:
            payload["delivery_type"] = requested_tier
        # Through the serializer, so an unknown method is the same 400 checkout
        # would give rather than a quietly cash-priced bill.
        if requested_method is not None:
            payload["payment_method"] = requested_method

        item_serializer = CheckoutSerializer(data=payload)
        item_serializer.is_valid(raise_exception=True)
        validated = item_serializer.validated_data

        basket, charges = quote(
            validated["items"],
            validated.get("delivery_type"),
            validated.get("payment_method"),
        )
        return Response(
            BasketQuoteSerializer.build(
                basket.items_total,
                charges,
                basket.unavailable,
                basket.tier,
                basket.lines,
                payment_method=basket.payment_method,
            )
        )

    @staticmethod
    def _empty_quote(tier, payment_method: str) -> dict:
        zero = money(0)
        return {
            "items_total": zero,
            "delivery_fee": zero,
            "handling_fee": zero,
            "cod_fee": zero,
            "grand_total": zero,
            "payment_method": payment_method,
            "free_delivery_shortfall": money(settings.FREE_DELIVERY_ABOVE),
            "meets_minimum": False,
            "unavailable": [],
            "lines": [],
            "delivery_type": tier.key,
            "promised_minutes": tier.promise_minutes,
        }


class CheckoutView(APIView):
    """POST /api/store/orders — place an order. **Signed-in customers only.**

    The one endpoint in this module that needs a token. It used to be public,
    with guest checkout as the main path; the shop decided every order must
    belong to an account, so a request without a customer token is **401** —
    which is what sends both clients to their sign-in screen — and a staff
    token is **403**, the usual wrong-kind answer. Browsing, the basket and the
    quote stay public: what is gated is the purchase, not the shop window.

    The order is always linked to the caller (`Order.customer` from the token,
    never the body). `customer_phone` in the body is still the number the rider
    calls, and may differ from the account's — somebody ordering for their
    mother is ordinary — so it is not forced to match.

    Guest orders placed before this changed still exist with `customer` NULL,
    and everything that reads them (tracking by token, claiming at sign-up,
    `visible_orders` for a verified number) is unchanged.

    It writes rows and moves stock, so it keeps its `checkout` throttle, now
    keyed per account rather than per IP — a family behind one carrier NAT no
    longer shares a budget.

    **`Idempotency-Key` is read from the header, not the body.** The checkout
    body is the money boundary: it carries product ids and quantities and
    nothing else, and the server reads no price, fee or total from it. Adding a
    field there — even a harmless one — makes that rule something you have to
    check rather than something you can see. A header is also what every other
    payments API uses for this, so a client author already knows the convention.
    """

    throttle_scope = "checkout"
    permission_classes = [IsCustomer]

    # Long enough for a UUID with room to spare, short enough that the column
    # cannot be used as free storage. Anything longer is refused rather than
    # truncated: two keys that differ only past the cut would silently collide,
    # and the failure would be one customer receiving another's order.
    MAX_KEY_LENGTH = 64

    @extend_schema(
        request=CheckoutSerializer,
        responses={
            200: OrderTrackingSerializer,
            201: OrderTrackingSerializer,
            409: OrderTrackingSerializer,
        },
    )
    def post(self, request):
        serializer = CheckoutSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        key = request.headers.get("Idempotency-Key", "").strip()
        if len(key) > self.MAX_KEY_LENGTH:
            raise ValidationError(
                f"Idempotency-Key must be at most {self.MAX_KEY_LENGTH} characters."
            )

        # The account — read from the token and never from the body, which is
        # the same rule the rider endpoints follow. `IsCustomer` has already
        # refused anything that is not an active customer.
        customer = request.user

        # Give back stock held by abandoned online payments before this basket
        # is checked against it. There is no background worker, and checkout is
        # the moment the held units matter.
        payments.sweep_quietly()

        try:
            order, created = place_order(
                serializer.validated_data, key, customer=customer
            )
        except BasketUnavailable as exc:
            # 409, not 400: the request was well-formed and was valid when the
            # customer built the basket. What changed is the catalogue.
            return Response(
                {"detail": exc.detail, "unavailable": exc.unavailable},
                status=status.HTTP_409_CONFLICT,
            )

        # An online order needs a Razorpay order before the browser can pay.
        # Created here, after `place_order` committed, so no row lock is held
        # across the HTTP call. If Razorpay is unreachable the order is
        # cancelled at once — its stock goes back and the customer can choose
        # cash — rather than left holding stock for the whole window.
        payment = None
        if order.status == Order.AWAITING_PAYMENT:
            try:
                payment = payments.start(order)
            except PaymentGatewayError:
                cancel_order(order, "Payment could not be started")
                # This attempt did not happen as far as the customer is
                # concerned, so release its key: their retry with the same
                # basket must create a fresh order, not be handed this
                # cancelled one back as a successful replay.
                Order.objects.filter(pk=order.pk).update(idempotency_key=None)
                raise

        order = TRACKED_ORDERS.get(pk=order.pk)
        # 200 for a replay. The body is identical either way — same order, same
        # tracking token — so a client that ignores the distinction still works;
        # the status is there for the one that wants to know whether its retry
        # was the request that counted.
        body = OrderTrackingSerializer(order).data
        # `payment` is present exactly when the browser must now open Razorpay
        # Checkout; a cash order's body is unchanged.
        if payment is not None:
            body["payment"] = PaymentStartSerializer(payment).data
        return Response(
            body,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class StorePromoListView(APIView):
    """GET /api/store/promos — the banners on the home page, in rail order.

    Public because the home page is. `Promo.live()` decides what is showing —
    active, and inside its window — so the storefront never has to know a
    banner has dates, and `StorePromoSerializer` strips them along with the
    status. A list, not a page: three banners is a lot, and thirty would be a
    console problem rather than a paging one.
    """

    @extend_schema(responses=StorePromoSerializer(many=True))
    def get(self, request):
        return Response(StorePromoSerializer(Promo.live(), many=True).data)


class SuggestionCreateView(APIView):
    """POST /api/store/suggestions — an answer to the poll sticker.

    **Public, and it writes a row**, which makes it the second endpoint after
    checkout to do so without a token. The same defences apply: its own
    throttle scope, a body that is allow-listed down to one field, and a cap on
    that field. The account, if there is one, comes from the token — never from
    the body — exactly as checkout reads the customer.

    Answers 201 with the id and nothing else. There is nothing to show a
    customer about their own suggestion; the console reads them.
    """

    throttle_scope = "suggestions"

    @extend_schema(request=SuggestionCreateSerializer, responses={201: None})
    def post(self, request):
        serializer = SuggestionCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # `isinstance`, not truthiness: an admin's token also authenticates
        # here, and an admin trying the sticker is a guest as far as this
        # table is concerned.
        customer = request.user if isinstance(request.user, Customer) else None
        suggestion = Suggestion.objects.create(
            text=serializer.validated_data["text"], customer=customer
        )
        return Response({"id": suggestion.pk}, status=status.HTTP_201_CREATED)


def get_tracked_order(token: str) -> Order:
    """Resolve a tracking token, or 404.

    The same 404 for a token that never existed and one that is malformed: an
    endpoint that distinguishes them tells an attacker when a guess was closer.
    """
    order = TRACKED_ORDERS.filter(tracking_token=token).first()
    if order is None:
        raise NotFound("We could not find that order.")
    return order


class OrderTrackingView(APIView):
    """GET /api/store/orders/{token} — the customer's live view of one order.

    Polled by an open tracking page, hence its own generous throttle scope
    rather than the default anonymous limit.
    """

    throttle_scope = "tracking"

    @extend_schema(responses=OrderTrackingSerializer)
    def get(self, request, token: str):
        order = get_tracked_order(token)
        # A customer watching an abandoned payment should see it end when the
        # window does, not whenever the next checkout happens to sweep.
        if order.payment_expires_at and order.payment_expires_at <= timezone.now():
            payments.sweep_quietly()
            order = get_tracked_order(token)
        return Response(OrderTrackingSerializer(order).data)


class OrderPaymentView(APIView):
    """POST /api/store/orders/{token}/payment — open (or reopen) the payment window.

    Checkout already returns these options, so this is for the second try: the
    customer dismissed Razorpay Checkout, or reloaded, and the tracking page
    offers "Pay now" while the order is still `Awaiting payment`. It reuses the
    Razorpay order checkout created, so the amount cannot drift. 409 once the
    order is paid, cancelled or cash.
    """

    throttle_scope = "tracking"

    @extend_schema(request=None, responses=PaymentStartSerializer)
    def post(self, request, token: str):
        order = get_tracked_order(token)
        return Response(PaymentStartSerializer(payments.start(order)).data)


class OrderPaymentVerifyView(APIView):
    """POST /api/store/orders/{token}/payment/verify — "I paid", from the browser.

    The body is what Razorpay Checkout's success handler receives, verbatim.
    The signature is checked, then the payment is fetched from Razorpay and its
    amount compared with the order's server-computed total — see
    `payments.confirm`. Idempotent: a repeat answers 200 with the same order.
    """

    throttle_scope = "tracking"

    @extend_schema(request=PaymentVerifySerializer, responses=OrderTrackingSerializer)
    def post(self, request, token: str):
        order = get_tracked_order(token)
        payload = PaymentVerifySerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        payments.verify_from_browser(
            order,
            razorpay_order_id=data["razorpay_order_id"],
            razorpay_payment_id=data["razorpay_payment_id"],
            signature=data["razorpay_signature"],
        )
        return Response(OrderTrackingSerializer(get_tracked_order(token)).data)


class OrderCancelView(APIView):
    """POST /api/store/orders/{token}/cancel — the customer changes their mind.

    Allowed only while the goods are still in the store. Once a rider has
    collected the order, cancelling it here would put stock back that has
    physically left the building, so the state machine refuses and the customer
    is told to speak to the rider.
    """

    throttle_scope = "tracking"

    @extend_schema(request=CancelOrderSerializer, responses=OrderTrackingSerializer)
    def post(self, request, token: str):
        order = get_tracked_order(token)

        payload = CancelOrderSerializer(data=request.data)
        payload.is_valid(raise_exception=True)

        reason = payload.validated_data.get("reason") or "Cancelled by customer"
        cancelled = cancel_order(order, reason)

        return Response(OrderTrackingSerializer(TRACKED_ORDERS.get(pk=cancelled.pk)).data)


class TrackedRiderLocationView(APIView):
    """GET /api/store/orders/{token}/rider-location — where the rider is now.

    **The narrowest window in this API, and the one most worth keeping narrow.**
    It is deliberately a separate route rather than fields on
    `OrderTrackingSerializer`: that serializer's docstring promises "no rider
    identity, no distances", the two-serializer split exists so that publishing
    internal data takes a deliberate edit, and a live position is the most
    sensitive thing the store holds about a member of staff. Keeping it here
    means the whole boundary is one small file somebody can read in a minute.

    Answers `{"rider": null}` in every case where the answer is no — not
    dispatched yet, already delivered, no rider, never reported, reported too
    long ago. They are one situation to the page (nothing to draw) and
    distinguishing them would tell a token holder when a rider's phone went
    dark. See `location.rider_position_for_tracking` for the four gates.

    Its own route also means the page can poll this every few seconds while
    fetching the much larger order payload rarely — which on Aizawl mobile data
    is the difference between a live map and a page that stutters.
    """

    throttle_scope = "tracking"

    @extend_schema(responses=TrackedRiderLocationSerializer)
    def get(self, request, token: str):
        order = get_tracked_order(token)
        position = location_service.rider_position_for_tracking(order)
        if position is None:
            return Response({"rider": None})
        return Response({"rider": TrackedRiderLocationSerializer(position).data})


class CustomerLocationView(APIView):
    """POST /api/store/orders/{token}/location — the customer shares their position.

    **Possession of the tracking token is the whole credential**, which is the
    rule this endpoint already lives under: the same token is enough to read the
    order's name, phone number and address, so being able to attach a position
    to it grants nothing new. There is no account to require and no verification
    to demand — guest checkout is still the main path, and an endpoint that
    needed one would be useless to most customers.

    Opt-in at the page, and declining stays fully supported: everything about
    the delivery works exactly as it does today without this. It never touches
    `Order.customer_latitude` — that is the checkout position the radius check
    and dispatch were decided on, and a later fix taken from a moving car must
    not be able to rewrite where the bag is going.

    **409 once the order has ended.** A conflict with the order's state, the
    same distinction `advance_status` draws — and the point at which
    `advance_status` has already deleted any position that was there.
    """

    throttle_scope = "customer_location"

    @extend_schema(request=CustomerLocationReportSerializer, responses={204: None})
    def post(self, request, token: str):
        order = get_tracked_order(token)

        if order.status in Order.TERMINAL:
            return Response(
                {"detail": "This order has already been completed."},
                status=status.HTTP_409_CONFLICT,
            )

        payload = CustomerLocationReportSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data

        location_service.record_customer_position(
            order,
            latitude=data["latitude"],
            longitude=data["longitude"],
            accuracy_m=data.get("accuracy_m"),
        )
        # 204: the page already knows where it is, and echoing a position back
        # would only invite it to render the server's copy instead of its own.
        return Response(status=status.HTTP_204_NO_CONTENT)
