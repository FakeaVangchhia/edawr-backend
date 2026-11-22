"""Cancel online orders whose payment window closed, and give their stock back.

    uv run manage.py expire_payments

Not strictly necessary: checkout, the console's order board and the tracking
page all sweep lazily, so held stock is returned the next time anyone needs to
look at it. Schedule this (every five minutes is plenty) when the store is
quiet enough that nobody may check out for a while — otherwise an abandoned
payment can make the last unit of something look sold out on the storefront
until the next order arrives.

Every order it would cancel is first checked with Razorpay; one that was in
fact paid is confirmed instead. See `api.payments.expire_unpaid_orders`.
"""

from django.core.management.base import BaseCommand

from api.payments import expire_unpaid_orders


class Command(BaseCommand):
    help = "Cancel unpaid online orders past the payment window and restock them."

    def handle(self, *args, **options):
        count = expire_unpaid_orders()
        self.stdout.write(f"Expired {count} unpaid online order(s).")
