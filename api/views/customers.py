"""Customer accounts, as the shop sees them — Admin role only.

Not to be confused with `customer.py`, which is a signed-in customer's view of
their *own* account. This module is the console's Customers page: find an
account, and issue a password-reset code for it.

WHY ADMIN AND NOT MANAGER
-------------------------
Issuing a reset code hands somebody a way into a customer's account on the
strength of a conversation. The person most likely to be talked into it is
whoever is on shift when a plausible stranger rings and says "I've forgotten my
password, it's 98123 45678". So it sits with the role that already decides who
runs the store (`/api/admins`) and reads the record of what they did
(`/api/audit`), and every code issued lands in that record.

The list is behind the same guard. Its only job is to find the account to
reset, and a searchable directory of every customer's name and number is not
something a Manager needs to run a shift.

WHAT THE CONSOLE SHOWS BEFORE THE BUTTON
----------------------------------------
Order count and last order date are on every row so the Admin can check a
caller against something only the real customer would know ("when did you last
order, and what was in it?") before issuing a code. The API cannot make anyone
ask; it can make the answer one glance away.
"""

from __future__ import annotations

from django.db.models import Count, F, Max, Q
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.response import Response

from api import audit, password_reset
from api.models import AuditLog, Customer
from api.paging import read_page
from api.permissions import OwnerAdminAPIView
from api.serializers import StaffCustomerSerializer, StaffPasswordResetResponseSerializer


def _customers():
    """Every account, with what the Customers page shows beside it.

    One query for the page: the counts are aggregates rather than a lookup per
    row, and `password_reset` is a one-to-one, so its join cannot multiply the
    order count.
    """
    return Customer.objects.annotate(
        order_count=Count("orders"),
        last_order_at=Max("orders__created_at"),
        reset_expires_at=F("password_reset__expires_at"),
    )


class CustomerListView(OwnerAdminAPIView):
    """GET /api/customers?q=&limit=&offset= — newest accounts first."""

    @extend_schema(
        parameters=[OpenApiParameter("q", str, description="Name, or any part of the number")],
        responses=StaffCustomerSerializer(many=True),
    )
    def get(self, request):
        rows = _customers().order_by("-created_at", "-id")

        query = (request.query_params.get("q") or "").strip()
        if query:
            match = Q(name__icontains=query)
            # Numbers are stored as `+91XXXXXXXXXX`; searching on the digits
            # alone lets "98123 45678", "+91 98123-45678" and "45678" all find
            # the same row.
            digits = "".join(ch for ch in query if ch.isdigit())
            if digits:
                match |= Q(phone__contains=digits)
            rows = rows.filter(match)

        total = rows.count()
        limit, offset = read_page(request, default=50, maximum=200)
        data = StaffCustomerSerializer(rows[offset : offset + limit], many=True).data
        response = Response(data)
        response["X-Total-Count"] = str(total)
        return response


class CustomerPasswordResetIssueView(OwnerAdminAPIView):
    """POST /api/customers/<id>/password-reset — a one-time code to read out.

    **201 with the code in the body**, the one response in this API that
    carries a live credential, because the Admin has to say it to the customer.
    `Cache-Control: no-store` keeps it out of any cache between here and the
    console. Pressing again replaces the code; the old one stops working.

    Issuing changes nothing else about the account. The customer stays signed
    in on every device until the code is *redeemed* — see
    `password_reset.issue_by_staff` for why.

    409 for a deactivated account: the code could never be redeemed, and
    issuing it anyway would tell the Admin the reset worked.
    """

    @extend_schema(request=None, responses={201: StaffPasswordResetResponseSerializer})
    def post(self, request, customer_id: int):
        customer = _customers().filter(pk=customer_id).first()
        if customer is None:
            raise NotFound("Customer not found.")
        if not customer.is_active:
            return Response(
                {"detail": "This account is deactivated, so a reset code could not be used."},
                status=status.HTTP_409_CONFLICT,
            )

        code, reset = password_reset.issue_by_staff(customer, request.user)

        # The marker is named `password_reset_code`, never `code` or anything
        # holding the digits: record *that* a code was issued, and by whom (the
        # actor columns), never what it was.
        audit.record(
            request,
            AuditLog.UPDATE,
            "customer",
            customer.pk,
            f"Issued a password reset code for {customer.name or customer.phone}",
            {"password_reset_code": ["none", "issued"]},
        )

        # Re-annotate so the row the console redraws shows the pending code.
        customer.reset_expires_at = reset.expires_at
        response = Response(
            {
                "code": code,
                "expires_at": reset.expires_at,
                "expires_in": int((reset.expires_at - reset.created_at).total_seconds()),
                "customer": StaffCustomerSerializer(customer).data,
            },
            status=status.HTTP_201_CREATED,
        )
        response["Cache-Control"] = "no-store"
        return response
