"""Getting back into an account without the old password.

Two ways a code is issued — an Admin reads one out, or one is texted — and one
way it is redeemed. Most of what is asserted here is what the API refuses: who
may issue a code, how many guesses one survives, that it works once, that it
signs every old session out, and that only a texted code counts as proving the
customer holds the SIM. See `api/password_reset.py`.
"""

from datetime import timedelta

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from api.models import AuditLog, Customer, CustomerPasswordReset
from api.security import CUSTOMER_TOKEN, create_access_token, verify_password
from api.tests.base import CUSTOMER_PASSWORD, CUSTOMER_PHONE, APITestBase

LOGIN = "/api/auth/customer/login"
ME = "/api/auth/customer/me"
PASSWORD = "/api/auth/customer/password"
FORGOT = "/api/auth/customer/password/forgot"
RESET = "/api/auth/customer/password/reset"
CUSTOMERS = "/api/customers"
CONFIG = "/api/store/config"

NEW_PASSWORD = "fresh-loaf-of-bread-3"
WRONG_ANSWER = "That code is wrong or has expired. Ask for a new one."


def issue_url(customer: Customer) -> str:
    return f"/api/customers/{customer.pk}/password-reset"


def texted_code(logs) -> str:
    """The code, out of the console SMS backend's log line — as in
    `test_phone_verification.sent_code`, and awkward for the same reason."""
    message = logs.output[0]
    return next(part for part in message.replace(",", " ").split() if part.isdigit())


class ResetTestBase(APITestBase):
    def setUp(self):
        super().setUp()
        self.customer = self.make_customer()

    def issue(self, customer: Customer | None = None) -> str:
        """Have an Admin issue a code, and come back anonymous holding it."""
        self.as_admin()
        response = self.client.post(issue_url(customer or self.customer))
        self.assertEqual(response.status_code, 201, response.data)
        self.as_anonymous()
        return response.data["code"]

    def redeem(self, code: str, phone: str = CUSTOMER_PHONE, password: str = NEW_PASSWORD):
        return self.client.post(
            RESET, {"phone": phone, "code": code, "new_password": password}, format="json"
        )

    def wrong(self, code: str) -> str:
        """A code that is certainly not `code`, of the same length."""
        return str((int(code) + 1) % 10 ** len(code)).zfill(len(code))


# --------------------------------------------------------------------------
# Issuing, from the console
# --------------------------------------------------------------------------
class StaffIssueTests(ResetTestBase):
    def test_an_admin_gets_a_code_to_read_out(self):
        self.as_admin()
        response = self.client.post(issue_url(self.customer))

        self.assertEqual(response.status_code, 201)
        code = response.data["code"]
        self.assertEqual(len(code), 8)
        self.assertTrue(code.isdigit())
        self.assertEqual(response.data["expires_in"], 30 * 60)
        self.assertEqual(response.data["customer"]["id"], self.customer.pk)
        self.assertIsNotNone(response.data["customer"]["reset_pending_until"])
        # A live credential in a response body: nothing between here and the
        # console may keep a copy.
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_the_code_is_not_stored(self):
        code = self.issue()

        reset = CustomerPasswordReset.objects.get(customer=self.customer)
        self.assertNotIn(code, reset.code_hash)
        self.assertEqual(reset.channel, CustomerPasswordReset.STAFF)

    def test_it_is_audited_without_the_code(self):
        code = self.issue()

        entry = AuditLog.objects.get(entity="customer", entity_id=self.customer.pk)
        self.assertEqual(entry.action, AuditLog.UPDATE)
        self.assertEqual(entry.actor_kind, AuditLog.ADMIN)
        self.assertEqual(entry.changes, {"password_reset_code": ["none", "issued"]})
        self.assertNotIn(code, entry.summary)
        self.assertNotIn(code, str(entry.changes))

    def test_a_manager_may_not(self):
        """The decision most worth keeping from whoever answers the phone."""
        self.as_manager()
        response = self.client.post(issue_url(self.customer))

        self.assertEqual(response.status_code, 403)
        self.assertFalse(CustomerPasswordReset.objects.exists())

    def test_nobody_else_may_either(self):
        self.as_anonymous()
        self.assertEqual(self.client.post(issue_url(self.customer)).status_code, 401)

        self.as_customer(self.customer)
        self.assertEqual(self.client.post(issue_url(self.customer)).status_code, 403)

        self.as_rider()
        self.assertEqual(self.client.post(issue_url(self.customer)).status_code, 403)
        self.assertFalse(CustomerPasswordReset.objects.exists())

    def test_an_unknown_customer_is_404(self):
        self.as_admin()
        self.assertEqual(self.client.post("/api/customers/999999/password-reset").status_code, 404)

    def test_a_deactivated_account_is_409(self):
        self.customer.is_active = False
        self.customer.save(update_fields=["is_active"])

        self.as_admin()
        response = self.client.post(issue_url(self.customer))

        self.assertEqual(response.status_code, 409)
        self.assertFalse(CustomerPasswordReset.objects.exists())

    def test_issuing_does_not_sign_the_customer_out(self):
        """Only redeeming does — or anyone who talked the shop into pressing the
        button could log the real owner out without ever learning the code."""
        live = create_access_token(
            self.customer.phone, CUSTOMER_TOKEN, version=self.customer.token_version
        )
        self.issue()

        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {live}")
        self.assertEqual(self.client.get(ME).status_code, 200)

    def test_issuing_again_replaces_the_old_code(self):
        first = self.issue()
        second = self.issue()

        self.assertEqual(self.redeem(first).status_code, 400)
        self.assertEqual(self.redeem(second).status_code, 200)


class CustomerListTests(ResetTestBase):
    def test_an_admin_sees_accounts_with_their_order_history(self):
        self.place_order(self.make_product(), customer=self.customer)
        self.make_customer(phone="+919000000202", name="Somebody Else")

        self.as_admin()
        response = self.client.get(CUSTOMERS)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Total-Count"], "2")
        row = next(r for r in response.data if r["id"] == self.customer.pk)
        self.assertEqual(row["order_count"], 1)
        self.assertIsNotNone(row["last_order_at"])
        self.assertIsNone(row["reset_pending_until"])
        self.assertNotIn("password_hash", row)
        self.assertNotIn("token_version", row)

    def test_search_finds_a_number_however_it_is_typed(self):
        self.make_customer(phone="+919000000202", name="Somebody Else")
        self.as_admin()

        for query in ("90000 00101", "+91 9000000101", "0101", "customer one"):
            with self.subTest(query=query):
                response = self.client.get(CUSTOMERS, {"q": query})
                self.assertEqual([r["id"] for r in response.data], [self.customer.pk])

    def test_a_pending_code_shows_until_it_expires(self):
        self.issue()
        self.as_admin()
        row = self.client.get(CUSTOMERS).data[0]
        self.assertIsNotNone(row["reset_pending_until"])

        CustomerPasswordReset.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        row = self.client.get(CUSTOMERS).data[0]
        self.assertIsNone(row["reset_pending_until"])

    def test_a_manager_may_not_list_customers(self):
        self.as_manager()
        self.assertEqual(self.client.get(CUSTOMERS).status_code, 403)


# --------------------------------------------------------------------------
# Redeeming
# --------------------------------------------------------------------------
class RedeemTests(ResetTestBase):
    def test_a_code_sets_the_password_and_signs_in(self):
        code = self.issue()
        response = self.redeem(code)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["customer"]["phone"], CUSTOMER_PHONE)
        # The token must carry the bumped version, or the customer is signed in
        # for exactly zero requests.
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access_token']}")
        self.assertEqual(self.client.get(ME).status_code, 200)

        self.customer.refresh_from_db()
        self.assertTrue(verify_password(NEW_PASSWORD, self.customer.password_hash))
        self.assertFalse(verify_password(CUSTOMER_PASSWORD, self.customer.password_hash))

    def test_the_new_password_is_the_one_that_signs_in(self):
        self.redeem(self.issue())

        stale = self.client.post(
            LOGIN, {"phone": CUSTOMER_PHONE, "password": CUSTOMER_PASSWORD}, format="json"
        )
        fresh = self.client.post(
            LOGIN, {"phone": CUSTOMER_PHONE, "password": NEW_PASSWORD}, format="json"
        )
        self.assertEqual(stale.status_code, 401)
        self.assertEqual(fresh.status_code, 200)

    def test_every_old_session_is_signed_out(self):
        old_device = create_access_token(
            self.customer.phone, CUSTOMER_TOKEN, version=self.customer.token_version
        )
        self.redeem(self.issue())

        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {old_device}")
        self.assertEqual(self.client.get(ME).status_code, 401)

    def test_a_code_works_once(self):
        code = self.issue()
        self.assertEqual(self.redeem(code).status_code, 200)

        again = self.redeem(code, password="another-loaf-of-bread-4")
        self.assertEqual(again.status_code, 400)
        self.assertFalse(CustomerPasswordReset.objects.exists())

    def test_the_code_may_be_typed_as_it_was_read_out(self):
        code = self.issue()
        spaced = f"{code[:4]} {code[4:]}"

        self.assertEqual(self.redeem(spaced).status_code, 200)

    def test_a_staff_code_does_not_verify_the_number(self):
        """A staff code proves somebody convinced the shop, not that they hold
        the SIM — and a verified number unlocks other people's guest orders."""
        response = self.redeem(self.issue())

        self.assertFalse(response.data["customer"]["phone_verified"])
        self.customer.refresh_from_db()
        self.assertIsNone(self.customer.phone_verified_at)

    def test_every_failure_reads_the_same(self):
        code = self.issue()
        self.make_customer(phone="+919000000202")

        unknown_number = self.redeem(code, phone="9000000303")
        someone_elses_number = self.redeem(code, phone="9000000202")
        wrong_code = self.redeem(self.wrong(code))

        for response in (unknown_number, someone_elses_number, wrong_code):
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.data["detail"], WRONG_ANSWER)

    def test_a_wrong_guess_is_counted_even_though_the_request_fails(self):
        """The counter must commit although the request is refused. Raising
        inside the transaction would roll it back and make every guess free."""
        code = self.issue()
        self.redeem(self.wrong(code))

        self.assertEqual(CustomerPasswordReset.objects.get().attempts, 1)

    @override_settings(PASSWORD_RESET_MAX_ATTEMPTS=3)
    def test_too_many_wrong_guesses_kill_the_code(self):
        code = self.issue()
        for _ in range(3):
            self.assertEqual(self.redeem(self.wrong(code)).status_code, 400)

        self.assertFalse(CustomerPasswordReset.objects.exists())
        self.assertEqual(self.redeem(code).status_code, 400)
        self.customer.refresh_from_db()
        self.assertTrue(verify_password(CUSTOMER_PASSWORD, self.customer.password_hash))

    def test_an_expired_code_is_refused_and_forgotten(self):
        code = self.issue()
        CustomerPasswordReset.objects.update(expires_at=timezone.now() - timedelta(seconds=1))

        self.assertEqual(self.redeem(code).status_code, 400)
        self.assertFalse(CustomerPasswordReset.objects.exists())

    def test_a_deactivated_account_cannot_redeem(self):
        code = self.issue()
        Customer.objects.filter(pk=self.customer.pk).update(is_active=False)

        self.assertEqual(self.redeem(code).status_code, 400)

    def test_a_weak_password_is_refused_without_spending_the_code(self):
        code = self.issue()

        weak = self.redeem(code, password="9000000101")
        self.assertEqual(weak.status_code, 400)
        reset = CustomerPasswordReset.objects.get()
        self.assertEqual(reset.attempts, 0)

        self.assertEqual(self.redeem(code).status_code, 200)

    def test_changing_the_password_normally_cancels_a_pending_code(self):
        code = self.issue()
        self.as_customer(self.customer)
        changed = self.client.post(
            PASSWORD,
            {"current_password": CUSTOMER_PASSWORD, "new_password": "changed-it-myself-5"},
            format="json",
        )
        self.assertEqual(changed.status_code, 200)
        self.as_anonymous()

        self.assertEqual(self.redeem(code).status_code, 400)


# --------------------------------------------------------------------------
# "Forgot password?" by SMS
# --------------------------------------------------------------------------
@override_settings(SMS_BACKEND="disabled")
class ForgotWithoutProviderTests(ResetTestBase):
    """The state of every deployment today."""

    def test_it_is_503_with_directions_to_the_shop(self):
        response = self.client.post(FORGOT, {"phone": CUSTOMER_PHONE}, format="json")

        self.assertEqual(response.status_code, 503)
        self.assertIn("Ask at the shop", response.data["detail"])
        self.assertFalse(CustomerPasswordReset.objects.exists())

    def test_the_503_is_the_same_for_a_number_with_no_account(self):
        known = self.client.post(FORGOT, {"phone": CUSTOMER_PHONE}, format="json")
        unknown = self.client.post(FORGOT, {"phone": "9000000303"}, format="json")

        self.assertEqual(known.status_code, unknown.status_code)
        self.assertEqual(known.data, unknown.data)

    def test_the_store_config_says_so(self):
        self.assertFalse(self.client.get(CONFIG).data["password_reset_by_sms"])


@override_settings(SMS_BACKEND="console")
class ForgotBySmsTests(ResetTestBase):
    def setUp(self):
        super().setUp()
        cache.clear()

    def forgot(self, phone: str = CUSTOMER_PHONE):
        return self.client.post(FORGOT, {"phone": phone}, format="json")

    def test_a_code_is_texted_and_not_returned(self):
        with self.assertLogs("api.sms", level="WARNING") as logs:
            response = self.forgot()

        self.assertEqual(response.status_code, 202)
        code = texted_code(logs)
        self.assertNotIn(code, str(response.data))
        self.assertEqual(CustomerPasswordReset.objects.get().channel, CustomerPasswordReset.SMS)

    def test_an_unknown_number_gets_the_same_answer_and_no_text(self):
        with self.assertNoLogs("api.sms", level="WARNING"):
            unknown = self.forgot("9000000303")
        with self.assertLogs("api.sms", level="WARNING"):
            known = self.forgot()

        self.assertEqual(unknown.status_code, known.status_code)
        self.assertEqual(unknown.data, known.data)

    def test_a_texted_code_resets_and_verifies_the_number(self):
        """Receiving the text is exactly what phone verification proves."""
        with self.assertLogs("api.sms", level="WARNING") as logs:
            self.forgot()
        response = self.redeem(texted_code(logs))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["customer"]["phone_verified"])

    def test_an_anonymous_request_cannot_replace_a_code_the_shop_gave(self):
        staff_code = self.issue()

        with self.assertNoLogs("api.sms", level="WARNING"):
            response = self.forgot()

        self.assertEqual(response.status_code, 202)
        self.assertEqual(self.redeem(staff_code).status_code, 200)

    @override_settings(PASSWORD_RESET_SMS_PER_HOUR=2)
    def test_texts_per_account_are_capped(self):
        with self.assertLogs("api.sms", level="WARNING") as logs:
            for _ in range(2):
                self.forgot()
        self.assertEqual(len(logs.output), 2)

        with self.assertNoLogs("api.sms", level="WARNING"):
            response = self.forgot()
        self.assertEqual(response.status_code, 202)

    def test_the_store_config_says_so(self):
        self.assertTrue(self.client.get(CONFIG).data["password_reset_by_sms"])
