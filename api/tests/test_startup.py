"""Tests for `check_production_safety()` — the boot-time refusal.

This function is the last thing standing between a careless deploy and a
production service running on development defaults. It had no tests at all,
which is a strange place for a codebase this careful to leave uncovered: it is
the one function whose *failure to fail* is the whole problem, and nothing was
asserting that it fails.

Each test drives one branch by overriding the setting it guards and asserting
the message names it. They are string checks on purpose — the message is the
product here. Someone reads it at 2am with a broken deploy, and a `RuntimeError`
that says only "insecure configuration" would send them to the source.
"""

from __future__ import annotations

import contextlib
import warnings
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from api.apps import check_production_safety
from config.settings import default_environment

POSTGRES = {"default": {"ENGINE": "django.db.backends.postgresql", "NAME": "edawr"}}
SQLITE = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": "edawr.db"}}

# A configuration with nothing wrong with it. Each test below breaks exactly one
# thing, so a failure names the branch rather than the fixture.
SAFE = {
    "ENVIRONMENT": "production",
    "IS_DEVELOPMENT": False,
    "JWT_SECRET": "a-real-secret-that-is-not-the-placeholder",
    "ALLOWED_HOSTS": ["api.edawr.example"],
    "CORS_ALLOWED_ORIGINS": ["https://edawr.example"],
    "CACHE_URL": "redis://localhost:6379/0",
    "DATABASES": POSTGRES,
    # Uploads on object storage, fully configured — which is what production
    # runs. `settings.TESTING` pins UPLOAD_BACKEND to "local", so leaving this
    # out would make every test here carry the local-uploads problem and
    # `test_postgres_is_accepted` assert an empty list against a non-empty one.
    "UPLOAD_BACKEND": "r2",
    "R2_ENDPOINT_URL": "https://account.r2.cloudflarestorage.com",
    "R2_BUCKET": "edawr",
    "R2_ACCESS_KEY_ID": "key",
    "R2_SECRET_ACCESS_KEY": "secret",
    "R2_PUBLIC_BASE_URL": "https://pub-example.r2.dev",
    "UPLOAD_DISK_PERSISTENT": False,
    # No SMS provider, which is what production runs and is a safe state rather
    # than a broken one — the endpoints answer 503. `settings.TESTING` pins this
    # to "console" so the verification suite can read the code out of the log,
    # and leaving it out here would make every test in this file carry the
    # console-SMS problem.
    "SMS_BACKEND": "disabled",
    # Live-mode Razorpay keys, which is what a store taking UPI runs.
    # `settings.TESTING` sets a `rzp_test_` pair so the payment suite's code
    # paths are on, and a test-mode key is itself refused in production.
    "RAZORPAY_KEY_ID": "rzp_live_example",
    "RAZORPAY_KEY_SECRET": "live-secret",
}


@contextlib.contextmanager
def settings_of(**overrides):
    """`override_settings`, minus the DATABASES warning.

    Django warns that overriding DATABASES "can lead to unexpected behavior",
    because an already-open connection keeps the old configuration. That is a
    real hazard for a test that queries, and irrelevant here: these tests are
    `SimpleTestCase` and `check_production_safety()` only reads the engine name
    out of the dict — nothing connects.

    Silenced rather than tolerated because four spurious warnings per run is how
    a suite teaches people to skim its output.
    """
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore", message="Overriding setting DATABASES", category=UserWarning
        )
        with override_settings(**{**SAFE, **overrides}):
            yield


class ProductionSafetyTests(SimpleTestCase):
    """Outside development, every one of these must refuse to boot."""

    def assertRefuses(self, expected: str, **overrides):
        """Assert the check raises, and that the message names the cause."""
        with settings_of(**overrides), self.env_secret_key():
            with self.assertRaises(RuntimeError) as caught:
                check_production_safety()
        self.assertIn(expected, str(caught.exception))

    def env_secret_key(self, value: str = "a-real-django-secret"):
        """DJANGO_SECRET_KEY is read from os.environ, not from settings.

        `settings.py` has already substituted its derived fallback by the time
        anything can read `settings.SECRET_KEY`, and the result is
        indistinguishable from a real value — which is why the check itself
        looks at the environment, and why the tests have to as well.
        """
        return patch.dict("os.environ", {"DJANGO_SECRET_KEY": value})

    # --- the branch this file was added for -------------------------------
    def test_sqlite_is_refused_in_production(self):
        """The database check: SQLite silently drops the stock lock.

        `select_for_update()` in api/checkout.py is a no-op on SQLite, so the
        guard against selling the last unit twice does not exist there. Nothing
        about that is visible at boot, which is exactly why it is checked here.
        """
        self.assertRefuses("SQLite", DATABASES=SQLITE)

    def test_postgres_is_accepted(self):
        with settings_of(), self.env_secret_key():
            self.assertEqual(check_production_safety(), [])

    # --- the branches that existed but were never covered ------------------
    def test_placeholder_jwt_secret_is_refused(self):
        from django.conf import settings

        self.assertRefuses(
            "JWT_SECRET", JWT_SECRET=settings.INSECURE_DEFAULT_JWT_SECRET
        )

    def test_wildcard_allowed_hosts_is_refused(self):
        self.assertRefuses("ALLOWED_HOSTS", ALLOWED_HOSTS=["*"])

    def test_empty_allowed_hosts_is_refused(self):
        self.assertRefuses("ALLOWED_HOSTS", ALLOWED_HOSTS=[])

    def test_missing_cache_url_is_refused(self):
        self.assertRefuses("CACHE_URL", CACHE_URL="")

    def test_wildcard_cors_is_refused(self):
        self.assertRefuses("CORS_ORIGINS", CORS_ALLOWED_ORIGINS=["*"])

    def test_empty_cors_is_refused(self):
        self.assertRefuses("CORS_ORIGINS", CORS_ALLOWED_ORIGINS=[])

    def test_missing_django_secret_key_is_refused(self):
        with settings_of(), self.env_secret_key(""):
            with self.assertRaises(RuntimeError) as caught:
                check_production_safety()
        self.assertIn("DJANGO_SECRET_KEY", str(caught.exception))

    # --- uploads: the branch where a silent success destroys data ----------
    def test_local_uploads_are_refused_in_production(self):
        """The default backend on a container host loses the images.

        This is the one check here whose failure mode is a *successful*
        request: the upload returns 200, the row keeps its /uploads/<name>,
        and the next deploy discards the bytes. It went unnoticed for a
        deploy's worth of product photos, which is why it refuses rather than
        warns.
        """
        self.assertRefuses(
            "UPLOAD_BACKEND=local", UPLOAD_BACKEND="local", UPLOAD_DISK_PERSISTENT=False
        )

    def test_local_uploads_are_allowed_on_a_declared_persistent_disk(self):
        """A mounted volume is a legitimate deployment, so this is opt-out.

        `render.yaml` still mounts one. The point of the check is that somebody
        has to state the directory survives a deploy, not that disks are
        forbidden.
        """
        with settings_of(
            UPLOAD_BACKEND="local", UPLOAD_DISK_PERSISTENT=True
        ), self.env_secret_key():
            self.assertEqual(check_production_safety(), [])

    def test_r2_without_public_base_url_is_refused(self):
        """Half-configured object storage: uploads land, browsers see nothing.

        An R2 bucket is private until an r2.dev subdomain or a custom domain is
        connected, and nothing on this side reads R2_PUBLIC_BASE_URL — so
        without this check the first symptom is a customer looking at empty
        tiles.
        """
        self.assertRefuses("R2_PUBLIC_BASE_URL", R2_PUBLIC_BASE_URL="")

    def test_r2_without_credentials_is_refused(self):
        self.assertRefuses("R2_SECRET_ACCESS_KEY", R2_SECRET_ACCESS_KEY="")

    def test_console_sms_is_refused_in_production(self):
        """A code in the log is not a code that was sent.

        The `console` backend writes a working one-time code to the application
        log — readable by anyone with a dashboard login — and answers 200 while
        the customer's phone stays silent. Both halves are bad in the same way:
        the failure is invisible from outside.
        """
        self.assertRefuses("SMS_BACKEND", SMS_BACKEND="console")

    # --- payments: a misconfiguration that gives the stock away ------------
    def test_razorpay_test_key_is_refused_in_production(self):
        """Test mode on the live store is free groceries.

        Razorpay's test mode accepts its published test cards and the
        `success@razorpay` UPI id, and `payments.confirm` then sees a real,
        captured, correctly sized payment — so the order is packed and
        delivered against money that does not exist.
        """
        self.assertRefuses(
            "test-mode key",
            RAZORPAY_KEY_ID="rzp_test_abc",
            RAZORPAY_KEY_SECRET="test-secret",
        )

    def test_razorpay_test_key_is_fine_on_staging(self):
        """Only production is held to live keys; staging should use test ones."""
        with settings_of(
            ENVIRONMENT="staging",
            RAZORPAY_KEY_ID="rzp_test_abc",
            RAZORPAY_KEY_SECRET="test-secret",
        ), self.env_secret_key():
            self.assertEqual(check_production_safety(), [])

    def test_cash_only_store_is_accepted(self):
        """No keys at all is a supported state: cash on delivery only."""
        with settings_of(RAZORPAY_KEY_ID="", RAZORPAY_KEY_SECRET=""), self.env_secret_key():
            self.assertEqual(check_production_safety(), [])

    def test_unknown_upload_backend_is_refused(self):
        self.assertRefuses("is not a backend", UPLOAD_BACKEND="s3")

    # --- development is the permissive case, deliberately ------------------
    def test_development_warns_instead_of_raising(self):
        """In development these are returned to be printed, not raised.

        A developer running `runserver` on SQLite with the placeholder secret is
        doing the intended thing; refusing to boot there would make the project
        impossible to clone and run, which is what the defaults exist for.
        """
        from django.conf import settings

        with settings_of(
            ENVIRONMENT="development",
            IS_DEVELOPMENT=True,
            JWT_SECRET=settings.INSECURE_DEFAULT_JWT_SECRET,
            ALLOWED_HOSTS=["*"],
            DATABASES=SQLITE,
            CACHE_URL="",
        ):
            problems = check_production_safety()

        self.assertTrue(problems)
        # Only the JWT placeholder is checked in development — the rest are
        # guarded by `if not IS_DEVELOPMENT`, and SQLite is the local default.
        self.assertEqual(len(problems), 1)
        self.assertIn("JWT_SECRET", problems[0])


class ThrottleIdentityTests(SimpleTestCase):
    """NUM_PROXIES must be set, or no rate limit in this project exists.

    DRF's `BaseThrottle.get_ident()` falls back to using the whole
    `X-Forwarded-For` header as the throttle key when `NUM_PROXIES` is None.
    That header is supplied by the caller, so an attacker varies it and gets a
    fresh bucket per request — defeating the login limit that is the only thing
    making a 4-digit rider PIN a credential.

    This asserts the setting rather than the behaviour because the behaviour
    lives in DRF; what this project can get wrong is dropping the key.
    """

    def test_num_proxies_is_configured(self):
        from django.conf import settings

        self.assertIsNotNone(
            settings.REST_FRAMEWORK.get("NUM_PROXIES"),
            "NUM_PROXIES is unset, so DRF keys every throttle on the raw "
            "X-Forwarded-For header and all four rate limits become "
            "decoration. See the comment beside it in config/settings.py.",
        )


class DefaultEnvironmentTests(SimpleTestCase):
    """ENVIRONMENT is the variable whose absence disabled every other check.

    Every branch above sits behind `if not settings.IS_DEVELOPMENT`. So a
    service where nobody set ENVIRONMENT did not merely skip one check — it
    skipped all of them, booted with DEBUG=True, served Django's traceback page
    to the public internet, and fell back to a SQLite file on a disk wiped by
    the next deploy. The checks were written for exactly that deploy and could
    not run on it.

    The fix is a default that differs by where the process is: a laptop stays
    in development, a Render service does not. These two assertions are the
    whole guarantee, so they are worth stating separately.
    """

    def test_laptop_defaults_to_development(self):
        self.assertEqual(default_environment(""), "development")

    def test_hosted_service_defaults_to_production(self):
        self.assertEqual(
            default_environment("edawr-api.onrender.com"),
            "production",
            "A service with RENDER_EXTERNAL_HOSTNAME set is a deploy, not a "
            "developer machine. Defaulting it to development turns off every "
            "check in check_production_safety().",
        )
