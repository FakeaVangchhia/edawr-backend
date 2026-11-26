"""Setting a new password without knowing the old one.

Until this existed the sign-in page said "ask at the shop and we will sort it
out", and the shop had nothing to sort it out with: no console screen, no
Django admin, and a change-password endpoint that needs the current password.
The only reset was a hand-written UPDATE against the production database.

TWO WAYS IN, ONE WAY OUT
------------------------
    staff   An Admin presses "Reset password" on the console's Customers page
            (`POST /api/customers/<id>/password-reset`) and reads the code to the
            customer, at the counter or over the phone. Works today; needs no
            provider. Admin role only — see the view for why not Managers.
    sms     The customer taps "Forgot password?" and the code is texted to the
            account's own number (`POST /api/auth/customer/password/forgot`).
            Built, and off until `SMS_BACKEND` names a provider — see api/sms.py.

Both are redeemed the same way, `POST /api/auth/customer/password/reset` with
the phone number, the code and the new password, which answers with a session.

WHAT REDEEMING DOES
-------------------
- Sets the password and **bumps `token_version`**, so every device signed in
  under the old password is signed out. A reset happens precisely when the old
  credential is no longer trusted; a session minted under it must not outlive
  that.
- Deletes the code. It works once.
- **For an SMS code only, stamps `phone_verified_at`.** Receiving a text at the
  number is exactly what `PhoneVerifyView` proves, so asking the customer to do
  it twice would be ceremony. A staff code proves only that somebody convinced
  the shop, and a verified number unlocks unclaimed orders carrying it (see
  `views/customer.py::visible_orders`) — so a staff code never verifies.

WHAT A WRONG GUESS COSTS
------------------------
One attempt off the code, and at `PASSWORD_RESET_MAX_ATTEMPTS` the code is gone
and the customer needs a new one. **The increment must commit even though the
request fails**, which is why `redeem` decides inside its transaction and raises
only after leaving it: an exception inside `atomic()` would roll the counter
back and make every guess free.

WHAT THIS MODULE NEVER DOES
---------------------------
It never stores a code, only `fingerprint()` of it. It never tells a caller
whether a number has an account: an unknown number, a wrong code, an expired one
and a used-up one are all `InvalidResetCode`, and `request_by_sms` returns the
same nothing for a number it texted and a number it did not.

It *does* hand a code back to its caller on exactly one path,
`issue_by_staff`, because there the caller is an Admin who has to read it out.
The SMS path keeps `api/sms.py`'s promise: the code goes to the phone and
nowhere else.
"""

from __future__ import annotations

import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from api import sms
from api.models import AdminUser, Customer, CustomerPasswordReset
from api.security import hash_password

logger = logging.getLogger(__name__)

# Its own salt, so a reset fingerprint can never be confused with the OTP
# challenge's (`edawr.otp.code`) even though both are HMACs under SECRET_KEY.
_CODE_SALT = "edawr.password_reset.code"


class InvalidResetCode(Exception):
    """Wrong, expired, used up, or for no such account — deliberately one kind.

    Telling them apart would tell a stranger which numbers have accounts and
    which half of a guess to keep, and the customer's next step is the same for
    all four: ask for a new code.
    """


def generate_code() -> str:
    """Digits from the CSPRNG, zero-padded. See `otp.generate_code` for why not `random`."""
    digits = settings.PASSWORD_RESET_CODE_DIGITS
    return str(secrets.randbelow(10**digits)).zfill(digits)


def normalise_code(raw: str) -> str:
    """Digits only.

    The console shows `1234 5678` so it can be read aloud in two breaths, and
    people type what they heard — with the space, a dash, or neither.
    """
    return "".join(ch for ch in (raw or "") if ch.isdigit())


def fingerprint(customer_id: int, code: str) -> str:
    """What is stored instead of the code.

    An HMAC under the server's secret rather than a plain hash: eight digits is
    a hundred million hashes, which is a minute of offline work against a leaked
    table. Bound to the customer id so one code issued to two customers stores
    two different values.
    """
    return salted_hmac(_CODE_SALT, f"{customer_id}:{code}", algorithm="sha256").hexdigest()


def _store(
    customer: Customer,
    code: str,
    *,
    channel: str,
    ttl: timedelta,
    issued_by: AdminUser | None = None,
) -> CustomerPasswordReset:
    """Replace whatever code this customer had with this one, attempts reset."""
    now = timezone.now()
    reset, _ = CustomerPasswordReset.objects.update_or_create(
        customer=customer,
        defaults={
            "code_hash": fingerprint(customer.pk, code),
            "channel": channel,
            "issued_by": issued_by,
            "attempts": 0,
            "created_at": now,
            "expires_at": now + ttl,
        },
    )
    return reset


def issue_by_staff(
    customer: Customer, admin: AdminUser
) -> tuple[str, CustomerPasswordReset]:
    """A code for an Admin to read out. Replaces any code already outstanding.

    Returns the code, which is the one place this module does: the Admin has to
    say it. The view shows it once and sends `Cache-Control: no-store`.

    **Issuing does not sign the customer out.** Only redeeming does. Otherwise
    anyone who talked the shop into pressing the button could log the real
    owner out of their phone without ever learning the code.
    """
    code = generate_code()
    reset = _store(
        customer,
        code,
        channel=CustomerPasswordReset.STAFF,
        issued_by=admin,
        ttl=timedelta(minutes=settings.PASSWORD_RESET_STAFF_TTL_MINUTES),
    )
    return code, reset


def _within_hourly_cap(customer_id: int) -> bool:
    """Count one text against this account's hour, and say whether it fits.

    In the cache rather than on the row, because the row is replaced by every
    new code and a counter that resets on each send counts nothing. The cache
    is Redis in production (`check_production_safety` refuses to boot without
    `CACHE_URL`), so the count is shared by every worker.
    """
    key = f"password_reset_sms:{customer_id}"
    cache.add(key, 0, timeout=3600)
    try:
        count = cache.incr(key)
    except ValueError:
        # Expired between `add` and `incr`: this send opens a fresh hour.
        cache.set(key, 1, timeout=3600)
        count = 1
    return count <= settings.PASSWORD_RESET_SMS_PER_HOUR


def request_by_sms(phone: str) -> None:
    """Text a code to `phone` if it has an account and nothing forbids it.

    Returns nothing either way; the caller answers the same 202 for a number it
    texted and one it did not. Three reasons not to send, all silent:

    - no active account for the number;
    - **a live staff-issued code is outstanding.** An anonymous request must not
      be able to replace the code the shop just read to a customer — whoever
      types this number into "Forgot password?" next would otherwise cancel it;
    - the account has had `PASSWORD_RESET_SMS_PER_HOUR` texts this hour.

    Raises `sms.SmsNotConfigured` when there is no backend, and does so *before*
    looking the number up, so the 503 is identical for every number.
    """
    if not sms.can_send():
        raise sms.SmsNotConfigured(
            "SMS_BACKEND is 'disabled', so there is nowhere to send a reset code."
        )

    customer = Customer.objects.filter(phone=phone, is_active=True).first()
    if customer is None:
        return

    existing = CustomerPasswordReset.objects.filter(customer=customer).first()
    if (
        existing is not None
        and existing.channel == CustomerPasswordReset.STAFF
        and existing.is_live()
    ):
        return

    if not _within_hourly_cap(customer.pk):
        logger.info("password reset sms capped", extra={"customer_id": customer.pk})
        return

    code = generate_code()
    reset = _store(
        customer,
        code,
        channel=CustomerPasswordReset.SMS,
        ttl=timedelta(seconds=settings.OTP_TTL_SECONDS),
    )
    try:
        # The registered verification-code message, deliberately: one DLT
        # template to register rather than two, and its "expires in N minutes"
        # is OTP_TTL_SECONDS, which is the TTL just stored.
        sms.send_otp(customer.phone, code)
    except Exception:
        # A code nobody received must not sit there accepting guesses.
        reset.delete()
        raise


def redeem(phone: str, code: str, new_password: str) -> Customer:
    """Set `new_password` if `code` is this account's live reset code.

    Returns the customer with a fresh `token_version`, ready for a token.
    Raises `InvalidResetCode` for every kind of no.

    `new_password` is assumed already strength-checked by the serializer. It is
    hashed only once the code is right, so a stream of wrong guesses costs an
    HMAC each and not a PBKDF2 run each.
    """
    code = normalise_code(code)
    now = timezone.now()
    accepted_channel: str | None = None

    with transaction.atomic():
        customer = Customer.objects.filter(phone=phone, is_active=True).first()
        reset = None
        if customer is not None:
            # Locked so two guesses arriving together cannot both read
            # `attempts` before either writes it — which would hand a script
            # two tries for the price of one, at any parallelism it likes.
            reset = (
                CustomerPasswordReset.objects.select_for_update()
                .filter(customer=customer)
                .first()
            )

        if reset is not None and not reset.is_live(now):
            reset.delete()
        elif reset is not None and constant_time_compare(
            reset.code_hash, fingerprint(customer.pk, code)
        ):
            fields = ["password_hash", "token_version", "last_login_at"]
            customer.password_hash = hash_password(new_password)
            customer.token_version = F("token_version") + 1
            customer.last_login_at = now
            if reset.channel == CustomerPasswordReset.SMS and customer.phone_verified_at is None:
                customer.phone_verified_at = now
                fields.append("phone_verified_at")
            customer.save(update_fields=fields)
            accepted_channel = reset.channel
            reset.delete()
        elif reset is not None:
            reset.attempts += 1
            if reset.attempts >= settings.PASSWORD_RESET_MAX_ATTEMPTS:
                reset.delete()
            else:
                reset.save(update_fields=["attempts"])

    # Outside the block on purpose — see "What a wrong guess costs" above.
    if accepted_channel is None:
        raise InvalidResetCode

    # `F()` leaves the attribute as an expression; the token needs the number.
    customer.refresh_from_db()
    logger.info(
        "customer password reset",
        extra={"customer_id": customer.pk, "channel": accepted_channel},
    )
    return customer


def clear(customer: Customer) -> None:
    """Forget any outstanding code. Called when the password changes another way.

    A customer who changes their password knowing the current one has settled
    the question a pending code was asking; leaving it live would keep a second
    way into the account open for no one.
    """
    CustomerPasswordReset.objects.filter(customer=customer).delete()
