"""Pricing arithmetic — the part where a bug costs real money."""

from decimal import Decimal

from django.test import SimpleTestCase, override_settings

from api.models import Order
from api.pricing import (
    CASH,
    ONLINE,
    cod_fee_for,
    compute_charges,
    default_tier,
    delivery_tiers,
    free_delivery_shortfall,
    money,
    resolve_tier,
)


class MoneyTests(SimpleTestCase):
    def test_quantises_to_two_places(self):
        self.assertEqual(money(Decimal("1.005")), Decimal("1.01"))
        self.assertEqual(money(Decimal("1.004")), Decimal("1.00"))

    def test_rounds_half_up_not_half_even(self):
        """Python's default rounding would give 0.12 here, and a customer
        checking the bill by hand would get 0.13."""
        self.assertEqual(money(Decimal("0.125")), Decimal("0.13"))
        self.assertEqual(money(Decimal("0.135")), Decimal("0.14"))

    def test_float_input_does_not_inherit_binary_error(self):
        """Decimal(0.1) is 0.1000000000000000055511151231257827."""
        self.assertEqual(money(0.1), Decimal("0.10"))
        self.assertEqual(money(2.675), Decimal("2.68"))

    def test_string_and_int_input(self):
        self.assertEqual(money("62"), Decimal("62.00"))
        self.assertEqual(money(62), Decimal("62.00"))


TIER_SETTINGS = dict(
    DELIVERY_FEE_INSTANT="15.00",
    DELIVERY_PROMISE_MINUTES_INSTANT=15,
    DEFAULT_DELIVERY_TYPE="instant",
    FREE_DELIVERY_ABOVE="199.00",
    HANDLING_FEE="5.00",
    # These tests are about delivery and handling. The cash fee would add ten
    # rupees to every figure below without testing anything new, so it is
    # zeroed here and has `CashFeeTests` to itself.
    COD_FEE="0.00",
)


@override_settings(**TIER_SETTINGS)
class ChargeTests(SimpleTestCase):
    def test_small_basket_pays_delivery_and_handling(self):
        charges = compute_charges(Decimal("100.00"), "instant")
        self.assertEqual(charges.delivery_fee, Decimal("15.00"))
        self.assertEqual(charges.handling_fee, Decimal("5.00"))
        self.assertEqual(charges.grand_total, Decimal("120.00"))

    def test_the_withdrawn_saver_tier_pays_the_one_delivery_charge(self):
        """An old client still asking for `slow` is quoted and charged the real
        fee, never the ₹5 the Saver tier used to cost."""
        charges = compute_charges(Decimal("100.00"), "slow")
        self.assertEqual(charges.delivery_fee, Decimal("15.00"))
        self.assertEqual(charges.grand_total, Decimal("120.00"))

    def test_delivery_is_free_at_the_threshold_exactly(self):
        """Boundary: 'above 199' is implemented as >= 199, and the storefront
        promises free delivery *at* that number."""
        charges = compute_charges(Decimal("199.00"), "instant")
        self.assertEqual(charges.delivery_fee, Decimal("0.00"))
        self.assertEqual(charges.grand_total, Decimal("204.00"))

    def test_the_threshold_frees_delivery_whatever_was_asked_for(self):
        for key in ("instant", "slow"):
            with self.subTest(delivery_type=key):
                charges = compute_charges(Decimal("250.00"), key)
                self.assertEqual(charges.delivery_fee, Decimal("0.00"))
                self.assertEqual(charges.grand_total, Decimal("255.00"))

    def test_one_paisa_below_the_threshold_still_pays(self):
        self.assertEqual(
            compute_charges(Decimal("198.99"), "instant").delivery_fee,
            Decimal("15.00"),
        )
        self.assertEqual(
            compute_charges(Decimal("198.99"), "slow").delivery_fee,
            Decimal("15.00"),
        )

    def test_empty_basket_is_free(self):
        charges = compute_charges(Decimal("0.00"), "instant")
        self.assertEqual(charges.grand_total, Decimal("0.00"))
        self.assertEqual(charges.handling_fee, Decimal("0.00"))

    def test_totals_do_not_drift_over_many_lines(self):
        """The float version of this sum is 143.00000000000003."""
        items = sum([Decimal("62.10"), Decimal("35.30"), Decimal("45.60")], Decimal("0"))
        charges = compute_charges(items, "instant")
        self.assertEqual(charges.items_total, Decimal("143.00"))
        self.assertEqual(charges.grand_total, Decimal("163.00"))

    def test_shortfall_counts_down_to_free_delivery(self):
        self.assertEqual(free_delivery_shortfall(Decimal("150.00")), Decimal("49.00"))
        self.assertEqual(free_delivery_shortfall(Decimal("199.00")), Decimal("0.00"))
        self.assertEqual(free_delivery_shortfall(Decimal("250.00")), Decimal("0.00"))


@override_settings(**{**TIER_SETTINGS, "COD_FEE": "10.00"}, ONLINE_PAYMENTS_ENABLED=True)
class CashFeeTests(SimpleTestCase):
    """Choosing cash costs `COD_FEE`, on its own line, only when UPI is offered."""

    def test_spellings_match_the_model(self):
        """pricing.py repeats the two payment words rather than importing the
        model; if either side is renamed the fee silently stops applying."""
        self.assertEqual(CASH, Order.COD)
        self.assertEqual(ONLINE, Order.ONLINE)

    def test_cash_adds_the_fee_as_its_own_line(self):
        charges = compute_charges(Decimal("100.00"), "instant", CASH)
        self.assertEqual(charges.cod_fee, Decimal("10.00"))
        self.assertEqual(charges.delivery_fee, Decimal("15.00"))
        self.assertEqual(charges.handling_fee, Decimal("5.00"))
        self.assertEqual(charges.grand_total, Decimal("130.00"))

    def test_online_pays_no_cash_fee(self):
        charges = compute_charges(Decimal("100.00"), "instant", ONLINE)
        self.assertEqual(charges.cod_fee, Decimal("0.00"))
        self.assertEqual(charges.grand_total, Decimal("120.00"))

    def test_no_method_is_priced_as_cash(self):
        """Checkout defaults an omitted method to cash, so the quote must too —
        or an older client is shown one total and charged another."""
        self.assertEqual(
            compute_charges(Decimal("100.00"), "instant").grand_total,
            compute_charges(Decimal("100.00"), "instant", CASH).grand_total,
        )

    def test_free_delivery_does_not_waive_the_cash_fee(self):
        """It is the price of a way of paying, not of the trip."""
        charges = compute_charges(Decimal("250.00"), "instant", CASH)
        self.assertEqual(charges.delivery_fee, Decimal("0.00"))
        self.assertEqual(charges.cod_fee, Decimal("10.00"))
        self.assertEqual(charges.grand_total, Decimal("265.00"))

    def test_an_empty_basket_pays_no_cash_fee_either(self):
        charges = compute_charges(Decimal("0.00"), "instant", CASH)
        self.assertEqual(charges.cod_fee, Decimal("0.00"))
        self.assertEqual(charges.grand_total, Decimal("0.00"))

    @override_settings(ONLINE_PAYMENTS_ENABLED=False)
    def test_no_surcharge_when_cash_is_the_only_way_to_pay(self):
        """Without Razorpay keys there is nothing cheaper to choose, so a fee
        on cash would just be a price rise."""
        self.assertEqual(cod_fee_for(CASH), Decimal("0.00"))
        charges = compute_charges(Decimal("100.00"), "instant", CASH)
        self.assertEqual(charges.cod_fee, Decimal("0.00"))
        self.assertEqual(charges.grand_total, Decimal("120.00"))

    @override_settings(COD_FEE="7.125")
    def test_the_fee_is_quantised_half_up(self):
        self.assertEqual(cod_fee_for(CASH), Decimal("7.13"))

    def test_the_fee_is_a_money_column_on_the_order(self):
        """`as_dict` splats into `Order.objects.create`, so the key must match."""
        self.assertIn("cod_fee", compute_charges(Decimal("100.00"), "instant", CASH).as_dict())
        self.assertIn("cod_fee", {field.name for field in Order._meta.get_fields()})


@override_settings(**TIER_SETTINGS)
class DeliveryTierTests(SimpleTestCase):
    def test_only_one_tier_is_offered(self):
        """The Saver tier was withdrawn; the clients hide the speed picker
        because this list has one entry."""
        keys = [tier.key for tier in delivery_tiers()]
        self.assertEqual(keys, ["instant"])

    def test_the_tier_carries_its_fee_and_window(self):
        (tier,) = delivery_tiers()
        self.assertEqual(tier.promise_minutes, 15)
        self.assertEqual(tier.fee, Decimal("15.00"))

    def test_no_tier_named_resolves_to_the_default(self):
        self.assertEqual(resolve_tier(None).key, "instant")
        self.assertEqual(resolve_tier("").key, "instant")

    def test_unknown_tier_resolves_upward_not_downward(self):
        """The fallback must never be the cheap, slow tier: quietly giving
        someone a 45-minute delivery they think is 15 is the expensive
        mistake."""
        self.assertEqual(resolve_tier("banana").key, "instant")
        self.assertEqual(compute_charges(Decimal("100.00"), "banana").delivery_fee,
                         Decimal("15.00"))

    @override_settings(DEFAULT_DELIVERY_TYPE="slow")
    def test_a_default_naming_the_withdrawn_tier_falls_back(self):
        """An environment that still says `slow` must not resurrect the ₹5 fee."""
        self.assertEqual(default_tier().key, "instant")
        self.assertEqual(compute_charges(Decimal("100.00")).delivery_fee, Decimal("15.00"))

    @override_settings(DEFAULT_DELIVERY_TYPE="nonsense")
    def test_a_misconfigured_default_falls_back_to_the_fastest_tier(self):
        """A typo in the environment must not take the store down, and erring
        fast is the safe direction."""
        self.assertEqual(default_tier().key, "instant")
