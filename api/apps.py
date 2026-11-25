"""App configuration and startup checks.

Every Django app has one of these. It is also the officially supported startup
hook: `ready()` runs once, after settings are loaded and the model registry is
populated.

`check_production_safety()` is the important part. Each item it refuses to boot
on is a setting whose *development* default is actively dangerous in production
— not a style preference. The rule for adding one: if shipping the default
would let a stranger read or forge something, or would lose or corrupt data
that cannot be reconstructed, it belongs here; if it would just be slow or
untidy, it does not.

(The second half of that rule is what admits the database check below. SQLite
exposes nothing to a stranger — it silently drops a lock and sells stock the
store does not have, which is a different kind of damage, not a lesser one.)
"""

import os
from pathlib import Path

from django.apps import AppConfig
from django.conf import settings


def check_production_safety() -> list[str]:
    """Refuse to boot outside development with insecure configuration.

    In development it returns warnings to print; anywhere else it raises,
    because every one of these is exploitable rather than merely untidy.
    """
    problems: list[str] = []

    if settings.JWT_SECRET == settings.INSECURE_DEFAULT_JWT_SECRET:
        problems.append(
            "JWT_SECRET is still the placeholder from .env.example, which is "
            "published in this repository — anyone who knows an admin email "
            "could forge an admin token. Generate one with:\n"
            '    uv run python -c "import secrets; print(secrets.token_urlsafe(48))"'
        )

    if not settings.IS_DEVELOPMENT:
        if "*" in settings.ALLOWED_HOSTS:
            problems.append(
                "ALLOWED_HOSTS is '*'. List your real hostnames instead, or the "
                "app will answer to any Host header sent to it."
            )

        if not settings.ALLOWED_HOSTS:
            problems.append("ALLOWED_HOSTS is empty. Set it to your API hostname.")

        # Checked against the environment rather than settings.SECRET_KEY,
        # because settings.py already substituted the derived fallback and the
        # resulting value is indistinguishable from a real one.
        if not os.environ.get("DJANGO_SECRET_KEY", "").strip():
            problems.append(
                "DJANGO_SECRET_KEY is unset, so it is being derived from "
                "JWT_SECRET. Set it to its own random value — one secret "
                "signing two different things means a leak in either is a leak "
                "in both."
            )

        if settings.DATABASES["default"]["ENGINE"].endswith("sqlite3"):
            problems.append(
                "DATABASE_URL still points at SQLite, which is the development "
                "default. Two things break, and neither is visible until it "
                "costs money:\n"
                "    - the select_for_update() in api/checkout.py is a no-op on "
                "SQLite, so two customers can buy the same last unit of stock;\n"
                "    - on a container host the file lives on a filesystem that "
                "is wiped on every deploy, taking the order history with it.\n"
                "  Point it at Postgres: DATABASE_URL=postgres://user:pass@host:5432/edawr"
            )

        if not settings.CACHE_URL:
            problems.append(
                "CACHE_URL is unset, so throttle counters live in per-process "
                "memory. With N workers every rate limit is silently N times "
                "looser, and the login limit is what makes a 4-digit rider PIN "
                "a credential. Point it at Redis: CACHE_URL=redis://host:6379/0"
            )

        if not settings.CORS_ALLOWED_ORIGINS:
            problems.append(
                "CORS_ORIGINS is empty, so the browser will block every request "
                "from your frontend. Set it to the storefront's origin."
            )

        if "*" in settings.CORS_ALLOWED_ORIGINS:
            problems.append(
                "CORS_ORIGINS contains '*'. Name the exact origins instead."
            )

        if settings.SMS_BACKEND == "console":
            problems.append(
                "SMS_BACKEND is 'console', which writes the verification code "
                "to the log instead of sending it. In production that is a "
                "working one-time code readable by anyone with a dashboard "
                "login — and the customer never receives anything, while the "
                "endpoint answers 200. Use 'disabled' until a real provider is "
                "configured; see 'Phone verification' in deployment.md."
            )

        # Exactly one half of the Razorpay key is a typo, not a choice: online
        # payment silently stays off and nobody notices until a customer asks
        # why they cannot pay by UPI.
        if bool(settings.RAZORPAY_KEY_ID) != bool(settings.RAZORPAY_KEY_SECRET):
            problems.append(
                "Only one of RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET is set, so "
                "online payment is switched off. Set both (Razorpay dashboard -> "
                "Account & Settings -> API Keys) or neither."
            )

        # A test-mode key on the live store is not a harmless misconfiguration,
        # it is free groceries: Razorpay's test mode accepts its published test
        # cards and the `success@razorpay` UPI id, `payments.confirm` sees a
        # genuinely captured payment for exactly the right amount, and the order
        # moves to Placed and is packed and delivered — with no money anywhere.
        # Only production is held to this; a staging deployment on test keys is
        # the right setup.
        if (
            settings.ENVIRONMENT.lower() == "production"
            and settings.RAZORPAY_KEY_ID.startswith("rzp_test_")
        ):
            problems.append(
                "RAZORPAY_KEY_ID is a test-mode key (rzp_test_...) with "
                "ENVIRONMENT=production. Test mode accepts Razorpay's published "
                "test cards and UPI ids, so anyone could place a 'paid' order "
                "that no money ever backs. Use the live key pair (rzp_live_...), "
                "or remove both keys to take cash only."
            )

        if settings.UPLOAD_BACKEND == "r2":
            missing = [
                name
                for name in (
                    "R2_ENDPOINT_URL",
                    "R2_BUCKET",
                    "R2_ACCESS_KEY_ID",
                    "R2_SECRET_ACCESS_KEY",
                    "R2_PUBLIC_BASE_URL",
                )
                if not getattr(settings, name)
            ]
            if missing:
                problems.append(
                    "UPLOAD_BACKEND=r2 but %s unset. Half-configured object "
                    "storage does not fail at boot on its own — it fails the "
                    "first time a manager adds a product image, as a 502 in "
                    "the console, which is a bad place to discover it.\n"
                    "  R2_PUBLIC_BASE_URL is the one to check twice: uploads "
                    "succeed without it and every image 404s, because an R2 "
                    "bucket is private until an r2.dev subdomain or a custom "
                    "domain is turned on. It is also what the clients need as "
                    "NEXT_PUBLIC_MEDIA_URL / EXPO_PUBLIC_MEDIA_URL."
                    % (", ".join(missing) + (" is" if len(missing) == 1 else " are"))
                )
        elif settings.UPLOAD_BACKEND == "local":
            if not settings.UPLOAD_DISK_PERSISTENT:
                problems.append(
                    "UPLOAD_BACKEND=local (the development default) with "
                    "UPLOAD_DISK_PERSISTENT unset. On a container host "
                    "MEDIA_ROOT is not a disk, and this is the one failure "
                    "here that destroys data while reporting success: the "
                    "upload returns 200, the row keeps its /uploads/<name>, "
                    "the console shows the picture — and the next deploy "
                    "discards the bytes. Nobody finds out until the storefront "
                    "is a grid of empty tiles the following morning, and the "
                    "only fix is to photograph the shelf again.\n"
                    "  Send them to object storage instead: UPLOAD_BACKEND=r2, "
                    "with the four R2 variables and R2_PUBLIC_BASE_URL.\n"
                    "  If MEDIA_ROOT really is a mounted volume that survives a "
                    "deploy (%s), say so with UPLOAD_DISK_PERSISTENT=true. "
                    "Verify either choice with `manage.py check_uploads`."
                    % settings.MEDIA_ROOT
                )
        else:
            problems.append(
                "UPLOAD_BACKEND=%s is not a backend api/storage.py knows. Use "
                "'r2' or 'local'." % settings.UPLOAD_BACKEND
            )

    if not problems:
        return []

    if settings.IS_DEVELOPMENT:
        return problems

    raise RuntimeError(
        "Refusing to start with ENVIRONMENT=%s and insecure configuration:\n  - %s"
        % (settings.ENVIRONMENT, "\n  - ".join(problems))
    )


class ApiConfig(AppConfig):
    name = "api"
    verbose_name = "eDawr API"

    def ready(self) -> None:
        # Importing the module is what registers the OpenAPI security schemes
        # for the three authentication classes. Nothing else uses the name.
        from api import schema  # noqa: F401

        for warning in check_production_safety():
            print(f"\n  WARNING: {warning}\n")

        # Said, not refused. Without the webhook a customer who pays and closes
        # the tab before the browser's verify call lands is still confirmed —
        # by the expiry sweep, which asks Razorpay before cancelling anything —
        # but only when the window closes, so their order waits up to
        # PAYMENT_WINDOW_MINUTES before the store sees it. Worth a line in the
        # boot log of a live store; not worth refusing to take cash over.
        if (
            not settings.IS_DEVELOPMENT
            and settings.ONLINE_PAYMENTS_ENABLED
            and not settings.RAZORPAY_WEBHOOK_SECRET
        ):
            print(
                "\n  WARNING: online payment is on but RAZORPAY_WEBHOOK_SECRET is "
                "unset, so /api/payments/razorpay/webhook answers 503. Add the "
                "webhook in the Razorpay dashboard (see 'Online payment' in "
                "deployment.md) so a customer who closes the tab mid-payment is "
                "confirmed at once rather than when the payment window closes.\n"
            )

        # Best-effort, because `ready()` runs in every process that loads Django
        # — and not all of them can see the directory MEDIA_ROOT names. On
        # Render, UPLOAD_DIR points at the mounted disk, but the pre-deploy
        # instance that runs `migrate` and the cron job that runs
        # `prune_locations` mount no disk. Raising here would abort the deploy
        # in the first case and skip the nightly location prune in the second,
        # both over a directory neither process was ever going to write an image
        # into.
        #
        # Nothing depends on this having worked: `api/views/uploads.py` makes
        # the same directory itself before writing a file. This is the earlier,
        # cheaper attempt, so a misconfigured MEDIA_ROOT shows up in the boot log
        # rather than in a failed upload — and the warning is why it stays.
        try:
            Path(settings.MEDIA_ROOT).mkdir(parents=True, exist_ok=True)
        except OSError as exc:  # noqa: BLE001 — the reason is the message
            print(f"\n  WARNING: could not create MEDIA_ROOT {settings.MEDIA_ROOT}: {exc}\n")
