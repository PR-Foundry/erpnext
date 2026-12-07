"""PR-Foundry fork patch (framework#394): exempt rows get no Pricing Rule and no share of
an order discount; every total, tax and rounding stays exactly upstream's.

Self-contained fixtures in the site's default company. Each test runs inside a savepoint
with ``frappe.db.commit`` suppressed, so the tearDown rollback removes every row; the
Error Log rows (frappe's autocommitting log database) are deleted explicitly. Each test
names the mutation it fails against.

"Upstream" in these tests is the same document computed with no row exempt: the hook
returns nothing, so ERPNext runs its own spread untouched.
"""

import json
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, flt, fmt_money, now, nowdate

from erpnext.accounts.discount_exempt_rows import (
	DEPOSIT_LINE_DISCOUNT_LOG,
	DEPOSIT_UNDER_CREDIT_LOG,
	HOOK,
	MODE_HOOK,
	MODES,
	MOVE_VAT,
	NO_SAME_TAX,
	REFUSE,
	REFUSED_DISCOUNT_TAKEN_LOG,
	SAME_TAX,
	SHARE,
	DepositLineDiscountError,
	DiscountNotMovableError,
	DiscountRow,
	ReturnDiscountError,
	cross_rate_allowed,
	deposit_under_credit_message,
	discount_mode,
	log_deposit_under_credit,
	plan_discount,
	tax_treatment,
)

SAVEPOINT = "erpnext_394_exempt_rows"
PRODUCT_RATE = 45
DEPOSIT_RATE = 7
PROVIDER = "erpnext.controllers.tests.test_discount_exempt_rows.exempt_items"
NOT_MOVABLE_LOG = DEPOSIT_UNDER_CREDIT_LOG

MODE_PROVIDER = "erpnext.controllers.tests.test_discount_exempt_rows.company_mode"

_exempt = set()  # read by the provider below
_mode = {}  # company -> mode, read by the mode provider below (framework#395)


def exempt_items(item_codes):
	return [code for code in item_codes if code in _exempt]


def company_mode(company):
	return _mode.get(company)


def _clear_request_cache():
	cache = getattr(frappe.local, "request_cache", None)
	if cache is not None:
		cache.clear()


class ExemptRowsTestCase(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		self.started = now()
		self.addCleanup(self._drop_logs)
		commit_patcher = patch("frappe.db.commit")
		commit_patcher.start()
		self.addCleanup(commit_patcher.stop)
		frappe.db.savepoint(SAVEPOINT)
		self.addCleanup(frappe.db.rollback, save_point=SAVEPOINT)
		self.addCleanup(_exempt.clear)
		self.addCleanup(_mode.clear)
		self.addCleanup(_clear_request_cache)
		self.addCleanup(self._drop_pending_logs)

		self.company = frappe.defaults.get_global_default("company") or frappe.db.get_value("Company", {})
		self.currency = frappe.db.get_value("Company", self.company, "default_currency")
		# The oldest list: never a transient one another suite creates and deletes mid-run.
		self.price_list = frappe.db.get_value(
			"Price List",
			{"selling": 1, "currency": self.currency, "enabled": 1},
			"name",
			order_by="creation asc",
		)
		self.assertTrue(self.price_list, f"needs an enabled selling price list in {self.currency}")
		self.group = frappe.db.get_value("Item Group", {"is_group": 0}, "name")
		self.tag = frappe.generate_hash(length=6)
		self.tax_account = self._tax_account()
		self.zero_template = self._tax_template("0", 0)
		self.five_template = self._tax_template("5", 5)
		self.product = self._item(f"_Test 394 Yoghurt {self.tag}", PRODUCT_RATE)
		self.other = self._item(f"_Test 394 Bread {self.tag}", PRODUCT_RATE)
		self.deposit = self._item(f"_Test 394 Jar Deposit {self.tag}", DEPOSIT_RATE)
		self.customer = (
			frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": f"_Test 394 Customer {self.tag}",
					"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name"),
					"territory": frappe.db.get_value("Territory", {"is_group": 0}, "name"),
				}
			)
			.insert(ignore_permissions=True)
			.name
		)

		real_get_hooks = frappe.get_hooks

		def get_hooks(hook=None, *args, **kwargs):
			if hook == HOOK:
				return [PROVIDER]
			if hook == MODE_HOOK:
				return [MODE_PROVIDER]
			return real_get_hooks(hook, *args, **kwargs)

		hooks_patcher = patch("frappe.get_hooks", side_effect=get_hooks)
		hooks_patcher.start()
		self.addCleanup(hooks_patcher.stop)

	# -- fixtures -----------------------------------------------------------------

	def _drop_logs(self):
		for name in frappe.get_all(
			"Error Log", {"method": NOT_MOVABLE_LOG, "creation": [">=", self.started]}, pluck="name"
		):
			frappe.delete_doc("Error Log", name, force=True, ignore_permissions=True)

	@staticmethod
	def _pending_logs() -> list:
		"""The under-credit logs registered to run after the commit (framework#395 L2)."""
		return [
			f
			for f in frappe.db.after_commit._functions
			if getattr(f, "func", None) is log_deposit_under_credit
		]

	@classmethod
	def _pending_titles(cls) -> list:
		return [f.args[3] if len(f.args) > 3 else DEPOSIT_UNDER_CREDIT_LOG for f in cls._pending_logs()]

	@staticmethod
	def _absorbed(doc) -> float:
		"""What ERPNext pinned onto the grand total beyond the taxes' own total
		(``grand_total_diff``): the amount that reaches Round Off."""
		return flt(flt(doc.grand_total) - flt(doc.taxes[-1].total), 2) if doc.get("taxes") else 0.0

	def _assert_nothing_absorbed(self, doc, upstream=None, allow_unit=False):
		"""framework#395 I2. With a Grand Total discount and exclusive tax, ERPNext pins the
		grand total to upstream's whatever the rows say, so "the grand total is upstream's"
		cannot fail; this can. Nothing beyond upstream's own rounding difference may be
		absorbed: 0 with no upstream to compare, else upstream's own (inclusive tax's
		back-out can leave a cent upstream as well)."""
		expected = self._absorbed(upstream) if upstream is not None else 0.0
		message = f"absorbed {self._absorbed(doc)}, upstream {expected}"
		if allow_unit:
			# The cross-rate move leaves only 15% rows to carry the share: their gross moves
			# by 0.01 or 0.02 per cent of net, so about one grand total in seven cannot be
			# met exactly and a cent is absorbed. A wrong weighting moves tenths.
			self.assertLessEqual(abs(flt(self._absorbed(doc) - expected, 2)), 0.01, message)
		else:
			self.assertEqual(self._absorbed(doc), expected, message)

	def _drop_pending_logs(self):
		for f in self._pending_logs():
			frappe.db.after_commit._functions.remove(f)

	def _set_mode(self, mode):
		_mode[self.company] = mode
		_clear_request_cache()

	def _tax_account(self) -> str:
		parent = frappe.db.get_value(
			"Account", {"company": self.company, "account_type": "Tax", "is_group": 1}, "name"
		) or frappe.db.get_value(
			"Account", {"company": self.company, "root_type": "Liability", "is_group": 1}, "name"
		)
		return (
			frappe.get_doc(
				{
					"doctype": "Account",
					"account_name": f"_Test 394 VAT {self.tag}",
					"parent_account": parent,
					"company": self.company,
					"account_type": "Tax",
					"is_group": 0,
				}
			)
			.insert(ignore_permissions=True)
			.name
		)

	def _tax_template(self, label: str, rate: float) -> str:
		return (
			frappe.get_doc(
				{
					"doctype": "Item Tax Template",
					"title": f"_Test 394 VAT {label} {self.tag}",
					"company": self.company,
					"taxes": [{"tax_type": self.tax_account, "tax_rate": rate}],
				}
			)
			.insert(ignore_permissions=True)
			.name
		)

	def _item(self, code: str, rate: float, tax_template: str | None = None) -> str:
		frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": code,
				"item_group": self.group,
				"stock_uom": "Nos",
				"is_stock_item": 0,
				"is_sales_item": 1,
				"taxes": [{"item_tax_template": tax_template}] if tax_template else [],
			}
		).insert(ignore_permissions=True)
		frappe.get_doc(
			{
				"doctype": "Item Price",
				"item_code": code,
				"price_list": self.price_list,
				"price_list_rate": rate,
			}
		).insert(ignore_permissions=True)
		return code

	def _taxed_item(self, label: str, rate: float, tax_template: str) -> str:
		return self._item(f"_Test 394 {label} {self.tag}", rate, tax_template)

	def _tax_rows(self, inclusive: bool = False):
		return [
			{
				"charge_type": "On Net Total",
				"account_head": self.tax_account,
				"description": "VAT",
				"rate": 15,
				"included_in_print_rate": int(inclusive),
			}
		]

	def _doc(self, doctype, lines, **values):
		dated = (
			{"transaction_date": nowdate(), "delivery_date": add_days(nowdate(), 1)}
			if doctype == "Sales Order"
			else {"posting_date": nowdate(), "due_date": nowdate()}
		)
		return frappe.get_doc(
			{
				"doctype": doctype,
				"customer": self.customer,
				"company": self.company,
				"currency": self.currency,
				"selling_price_list": self.price_list,
				**dated,
				"items": [{"item_code": code, "qty": qty} for code, qty in lines],
				**values,
			}
		)

	def _order(self, lines, **values):
		return self._doc("Sales Order", lines, **values).insert(ignore_permissions=True)

	def _row(self, doc, item_code):
		return next(row for row in doc.items if row.item_code == item_code)

	def _figures(self, doc) -> dict:
		return {
			"grand_total": flt(doc.grand_total),
			"rounded_total": flt(doc.rounded_total),
			"net_total": flt(doc.net_total),
			"total_taxes_and_charges": flt(doc.total_taxes_and_charges),
			"taxes": [flt(t.tax_amount_after_discount_amount) for t in doc.get("taxes")],
			"rounding_adjustment": flt(doc.rounding_adjustment),
		}

	def _undiscounted_net(self, doc, row) -> float:
		"""The row's net with no discount: its amount, less the VAT in it when the tax
		is included in the price (``net_amount`` is always tax-exclusive)."""
		inclusive = [t for t in doc.get("taxes") if t.included_in_print_rate]
		if not inclusive:
			return flt(row.amount)
		precision = row.precision("net_amount")
		# Upstream a8c429d6dd carries the rounding between rows with the same taxes, in
		# row order, so a row's net is the cumulative rounded net of its group less what
		# the group's earlier rows already hold (framework#403).
		carried = {}
		for item in doc.items:
			rates = json.loads(item.item_tax_rate or "{}")
			rate = sum(flt(rates.get(t.account_head, t.rate)) for t in inclusive)
			unrounded = item.amount / (1 + rate / 100)
			total = carried.setdefault(tuple(sorted(rates.items())), frappe._dict(unrounded=0, rounded=0))
			total.unrounded += unrounded
			net = flt(flt(total.unrounded, precision) - total.rounded, precision)
			total.rounded += net
			if item is row:
				return net
		return flt(row.amount / (1 + rate / 100), precision)

	def _upstream_and_exempt(self, lines, **values):
		"""The same order computed with no exempt row, then with the deposit exempt."""
		_exempt.clear()
		_clear_request_cache()
		upstream = self._doc("Sales Order", lines, **values)
		upstream.insert(ignore_permissions=True)
		_exempt.add(self.deposit)
		_clear_request_cache()
		return upstream, self._order(lines, **values)


class TestPricingRules(ExemptRowsTestCase):
	def _pricing_rule(self, **values):
		return frappe.get_doc(
			{
				"doctype": "Pricing Rule",
				"title": f"_Test 394 {frappe.generate_hash(length=6)}",
				"apply_on": "Item Code",
				"items": [{"item_code": self.product}, {"item_code": self.deposit}],
				"selling": 1,
				"company": self.company,
				"rate_or_discount": "Discount Percentage",
				"discount_percentage": 10,
				"price_or_product_discount": "Price",
				**values,
			}
		).insert(ignore_permissions=True)

	def test_a_pricing_rule_leaves_an_exempt_row_at_its_price(self):
		"""Mutation: drop the is_exempt_item check in get_pricing_rule_for_item (the
		deposit row is discounted to 6.30)."""
		_exempt.add(self.deposit)
		self._pricing_rule()

		doc = self._order([(self.product, 2), (self.deposit, 2)])

		deposit = self._row(doc, self.deposit)
		self.assertEqual(flt(deposit.rate), DEPOSIT_RATE)
		self.assertFalse(deposit.pricing_rules)
		self.assertEqual(flt(deposit.discount_percentage), 0)
		product = self._row(doc, self.product)
		self.assertEqual(flt(product.rate), PRODUCT_RATE * 0.9)  # every other row as upstream
		self.assertTrue(product.pricing_rules)
		self.assertEqual(flt(doc.grand_total), 2 * PRODUCT_RATE * 0.9 + 2 * DEPOSIT_RATE)

	def test_without_an_exempt_row_a_pricing_rule_applies_as_upstream(self):
		"""Mutation: exempt every row once the hook is registered."""
		self._pricing_rule()

		doc = self._order([(self.product, 2), (self.deposit, 2)])

		self.assertEqual(flt(self._row(doc, self.deposit).rate), DEPOSIT_RATE * 0.9)
		self.assertEqual(flt(self._row(doc, self.product).rate), PRODUCT_RATE * 0.9)

	def test_a_deposit_does_not_lift_an_order_over_a_transaction_rule_minimum(self):
		"""Mutation: measure the rule's minimum on the whole order (90 of products plus
		14 of deposits passes a 100 minimum the products alone do not reach)."""
		_exempt.add(self.deposit)
		frappe.get_doc(
			{
				"doctype": "Pricing Rule",
				"title": f"_Test 394 min {self.tag}",
				"apply_on": "Transaction",
				"selling": 1,
				"company": self.company,
				"price_or_product_discount": "Price",
				"rate_or_discount": "Discount Percentage",
				"discount_percentage": 10,
				"min_amt": 100,
			}
		).insert(ignore_permissions=True)

		short = self._order([(self.product, 2), (self.deposit, 2)])
		over = self._order([(self.product, 3), (self.deposit, 3)])

		self.assertEqual(flt(short.additional_discount_percentage), 0)
		self.assertEqual(flt(short.grand_total), 2 * PRODUCT_RATE + 2 * DEPOSIT_RATE)
		self.assertEqual(flt(over.additional_discount_percentage), 10)


class TestOrderDiscountSpread(ExemptRowsTestCase):
	def test_a_fixed_order_discount_is_spread_over_the_other_rows_only(self):
		"""Mutations: give exempt rows their upstream weight (the deposit takes 9 x 14/104);
		give carriers weight 1 (the products carry less than 9)."""
		_exempt.add(self.deposit)

		doc = self._order(
			[(self.product, 1), (self.other, 1), (self.deposit, 2)],
			apply_discount_on="Grand Total",
			discount_amount=9,
		)

		deposit = self._row(doc, self.deposit)
		self.assertEqual(flt(deposit.net_amount), 2 * DEPOSIT_RATE)
		self.assertEqual(flt(deposit.distributed_discount_amount), 0)
		self.assertEqual(
			flt(self._row(doc, self.product).net_amount) + flt(self._row(doc, self.other).net_amount),
			2 * PRODUCT_RATE - 9,
		)
		self.assertEqual(flt(doc.grand_total), 2 * PRODUCT_RATE + 2 * DEPOSIT_RATE - 9)

	def test_a_percentage_order_discount_is_carried_by_the_other_rows(self):
		"""Mutation: give exempt rows their upstream weight. The amount stays upstream's
		(10% of the whole 104 = 10.40), so a till or cart that computed it agrees."""
		upstream, doc = self._upstream_and_exempt(
			[(self.product, 1), (self.other, 1), (self.deposit, 2)],
			apply_discount_on="Net Total",
			additional_discount_percentage=10,
		)

		self.assertEqual(flt(doc.discount_amount), 10.4)
		self.assertEqual(flt(self._row(doc, self.deposit).net_amount), 2 * DEPOSIT_RATE)
		self.assertEqual(self._figures(doc), self._figures(upstream))

	def test_without_an_exempt_row_an_order_discount_is_spread_as_upstream(self):
		"""Mutation: weight rows whenever the hook is registered."""
		doc = self._order(
			[(self.product, 1), (self.deposit, 2)],
			apply_discount_on="Net Total",
			additional_discount_percentage=10,
		)

		total = PRODUCT_RATE + 2 * DEPOSIT_RATE
		self.assertEqual(flt(doc.discount_amount), flt(total * 0.1, 2))
		self.assertEqual(flt(self._row(doc, self.deposit).net_amount), flt(2 * DEPOSIT_RATE * 0.9, 2))
		self.assertEqual(flt(doc.grand_total), flt(total * 0.9, 2))


class TestTaxPreserved(ExemptRowsTestCase):
	"""N1: moving the discount keeps the grand total, every tax and the rounding upstream's."""

	def _assert_moved_exactly(self, upstream, doc):
		deposit = self._row(doc, self.deposit)
		self.assertEqual(flt(deposit.distributed_discount_amount), 0)
		self.assertEqual(flt(deposit.net_amount), self._undiscounted_net(doc, deposit))
		self.assertEqual(self._figures(doc), self._figures(upstream))

	def test_inclusive_exempt_rows_match_upstream_across_quantities(self):
		"""framework#403: under a Grand Total discount with tax included, upstream spreads
		on the unrounded nets; the weights that keep the discount off the deposit are
		planned on the same amounts, or a cent lands on the wrong row and a figure drifts
		from upstream's. Seeded sweep of quantities and discounts against upstream.
		Mutation: plan the weights on the rounded nets (3 of the 260 cases drift)."""
		import random

		rng = random.Random(7)
		taxes = self._tax_rows(inclusive=True)
		drifted = []
		for _ in range(260):
			lines = [
				(self.product, rng.randint(1, 9)),
				(self.other, rng.randint(1, 9)),
				(self.deposit, rng.randint(1, 6)),
			]
			discount = flt(rng.uniform(0.01, 40), 2)
			upstream, doc = self._upstream_and_exempt(
				lines, taxes=taxes, apply_discount_on="Grand Total", discount_amount=discount
			)
			if self._figures(doc) != self._figures(upstream):
				drifted.append((lines, discount))
		self.assertEqual(drifted, [])

	def test_uniformly_taxed_deposits_under_exclusive_tax(self):
		"""Mutation: scale the base by the net share instead of moving within a tax group."""
		for discount in ({"discount_amount": 9}, {"additional_discount_percentage": 10}):
			for on in ("Grand Total", "Net Total"):
				with self.subTest(on=on, **discount):
					upstream, doc = self._upstream_and_exempt(
						[(self.product, 2), (self.deposit, 2)],
						taxes=self._tax_rows(),
						apply_discount_on=on,
						**discount,
					)
					self._assert_moved_exactly(upstream, doc)

	def test_uniformly_taxed_deposits_under_inclusive_tax(self):
		"""Mutation: as above, under tax included in the price."""
		for discount in ({"discount_amount": 9}, {"additional_discount_percentage": 10}):
			with self.subTest(**discount):
				upstream, doc = self._upstream_and_exempt(
					[(self.product, 2), (self.deposit, 2)],
					taxes=self._tax_rows(inclusive=True),
					apply_discount_on="Grand Total",
					**discount,
				)
				self._assert_moved_exactly(upstream, doc)

	def test_untaxed_deposits_move_only_onto_untaxed_products(self):
		"""Mutation: move across tax groups (the 15% products take the 0% deposits'
		share, so VAT and, under inclusive tax, the grand total change)."""
		self.deposit = self._taxed_item("Jar Deposit 0", DEPOSIT_RATE, self.zero_template)
		untaxed = self._taxed_item("Water 0", PRODUCT_RATE, self.zero_template)
		for inclusive in (False, True):
			with self.subTest(inclusive=inclusive):
				upstream, doc = self._upstream_and_exempt(
					[(self.product, 2), (untaxed, 1), (self.deposit, 2)],
					taxes=self._tax_rows(inclusive),
					apply_discount_on="Grand Total",
					discount_amount=9,
				)
				self._assert_moved_exactly(upstream, doc)

	def test_deposits_taxed_at_a_rate_no_product_has_are_refused(self):
		"""Mutation: move the share across tax groups anyway (VAT and the grand total
		change silently); or spread it as upstream (the deposit takes a share)."""
		self.deposit = self._taxed_item("Jar Deposit 5", DEPOSIT_RATE, self.five_template)
		_exempt.add(self.deposit)
		for inclusive in (False, True):
			with self.subTest(inclusive=inclusive):
				with self.assertRaises(frappe.ValidationError) as refused:
					self._order(
						[(self.product, 2), (self.deposit, 2)],
						taxes=self._tax_rows(inclusive),
						apply_discount_on="Grand Total",
						discount_amount=9,
					)
				self.assertIn("same tax", str(refused.exception))

	def test_deposits_taxed_at_a_different_rate_move_onto_products_at_that_rate(self):
		"""Mutation: move across tax groups."""
		self.deposit = self._taxed_item("Jar Deposit 5", DEPOSIT_RATE, self.five_template)
		five = self._taxed_item("Honey 5", PRODUCT_RATE, self.five_template)
		upstream, doc = self._upstream_and_exempt(
			[(self.product, 2), (five, 1), (self.deposit, 2)],
			taxes=self._tax_rows(),
			apply_discount_on="Grand Total",
			additional_discount_percentage=10,
		)
		self._assert_moved_exactly(upstream, doc)

	def test_rounding_on(self):
		"""Mutation: scale by the net share (the rounded total moves with the grand total)."""
		odd = self._item(f"_Test 394 Odd {self.tag}", 13.33)
		for inclusive in (False, True):
			with self.subTest(inclusive=inclusive):
				upstream, doc = self._upstream_and_exempt(
					[(odd, 3), (self.product, 1), (self.deposit, 2)],
					taxes=self._tax_rows(inclusive),
					apply_discount_on="Grand Total",
					additional_discount_percentage=7,
					disable_rounded_total=0,
				)
				self.assertTrue(flt(upstream.rounded_total), "rounding is on")
				self._assert_moved_exactly(upstream, doc)


class TestPerQuantityTax(ExemptRowsTestCase):
	def test_a_per_quantity_tax_does_not_split_the_tax_groups(self):
		"""Mutation: key the groups on "On Item Quantity" taxes too (the deposit, charged a
		different per-unit levy, lands alone in its group and the discount is refused,
		though moving it changes no tax)."""
		levy_free = self._tax_template("levy 0", 0)
		self.deposit = self._taxed_item("Jar Deposit levy 0", DEPOSIT_RATE, levy_free)
		upstream, doc = self._upstream_and_exempt(
			[(self.product, 2), (self.deposit, 2)],
			taxes=[
				{
					"charge_type": "On Item Quantity",
					"account_head": self.tax_account,
					"description": "Levy",
					"rate": 1,
				}
			],
			apply_discount_on="Grand Total",
			discount_amount=9,
		)
		self.assertEqual(flt(self._row(doc, self.deposit).distributed_discount_amount), 0)
		self.assertEqual(flt(doc.grand_total), flt(upstream.grand_total))


class TestNotMovable(ExemptRowsTestCase):
	"""N3: when the other rows cannot carry the discount it is refused, never silently
	put on the deposit; on a paid till sale, where refusing is impossible, it is logged."""

	def _logs(self):
		return frappe.get_all(
			"Error Log", {"method": NOT_MOVABLE_LOG, "creation": [">=", self.started]}, pluck="name"
		)

	def test_a_desk_discount_larger_than_the_products_is_refused(self):
		"""Mutation: spread it as upstream instead (the deposit silently carries it)."""
		_exempt.add(self.deposit)
		cheap = self._item(f"_Test 394 Cheap {self.tag}", 10)

		with self.assertRaises(DiscountNotMovableError) as refused:
			self._order(
				[(cheap, 1), (self.deposit, 2)],
				apply_discount_on="Grand Total",
				discount_amount=12,
			)
		self.assertIn("larger than the products", str(refused.exception))

	def test_a_paid_pos_discount_larger_than_the_products_is_spread_as_upstream_and_logged(self):
		"""Mutations: refuse it (a paid till sale strands); spread it without a log; log
		on save as well as submit; register a log on every recalculation of one submit;
		write the log during the submit instead of after the commit (framework#395 L2)."""
		_exempt.add(self.deposit)
		cheap = self._item(f"_Test 394 Cheap {self.tag}", 10)
		lines = [(cheap, 1), (self.deposit, 2)]
		values = {"apply_discount_on": "Grand Total", "additional_discount_percentage": 50}

		upstream = self._doc("Sales Invoice", lines, is_pos=1, **values)
		_exempt.clear()
		_clear_request_cache()
		upstream.run_method("set_missing_values")
		upstream.calculate_taxes_and_totals()
		_exempt.add(self.deposit)
		_clear_request_cache()

		doc = self._doc("Sales Invoice", lines, is_pos=1, **values)
		doc.run_method("set_missing_values")
		doc._action = "save"
		doc.calculate_taxes_and_totals()  # D = 12 of a 24 basket; the product is 10
		self.assertEqual(self._pending_logs(), [], "a save does not log")
		doc._action = "submit"
		doc.calculate_taxes_and_totals()
		doc.calculate_taxes_and_totals()

		self.assertEqual(flt(doc.grand_total), flt(upstream.grand_total))
		self.assertEqual(flt(doc.grand_total), 12)
		pending = self._pending_logs()
		self.assertEqual(len(pending), 1, "one log per submit, registered for after the commit")
		self.assertEqual(self._logs(), [], "nothing is written before the commit")
		short = flt(self._row(doc, self.deposit).distributed_discount_amount)
		self.assertTrue(short, "the deposit carries a share")
		error = pending[0].args[2]
		self.assertIn(f"under-credited by {fmt_money(short, currency=doc.currency)}", error)
		self.assertIn(self.company, error)
		self.assertIn("What to do", error)


class TestUnderCreditLog(ExemptRowsTestCase):
	"""framework#395 L1 (what the log tells an accountant) and L2 (written once, only for a
	booked document)."""

	def _logs(self):
		return frappe.get_all(
			"Error Log", {"method": NOT_MOVABLE_LOG, "creation": [">=", self.started]}, pluck="name"
		)

	def _pos_doc(self, lines, **values):
		doc = self._doc("Sales Invoice", lines, is_pos=1, apply_discount_on="Grand Total", **values)
		doc.run_method("set_missing_values")
		doc._action = "submit"
		doc.calculate_taxes_and_totals()
		return doc

	def _vat_free_basket(self):
		"""A 0% deposit beside only 15% products: the share cannot move under SAME_TAX."""
		self.deposit = self._taxed_item("Jar Deposit 0", DEPOSIT_RATE, self.zero_template)
		_exempt.add(self.deposit)
		return [(self.product, 2), (self.deposit, 2)]

	def test_the_log_is_written_after_the_commit_for_a_booked_document_once(self):
		"""Mutations: drop the docstatus check (a sale undone after the submit is logged);
		drop the existing-log check (a pos retry logs the sale twice)."""
		si = self._doc("Sales Invoice", [(self.product, 1)])
		si.insert(ignore_permissions=True)

		log_deposit_under_credit(si.doctype, si.name, "test message")
		self.assertEqual(self._logs(), [], "a draft is not a booked sale")

		si.submit()
		log_deposit_under_credit(si.doctype, si.name, "test message")
		log_deposit_under_credit(si.doctype, si.name, "test message")  # a retry
		self.assertEqual(len(self._logs()), 1)

	def test_a_rolled_back_submit_writes_no_log(self):
		"""Mutation: write the log during the submit (it survives the rollback, since the
		Error Log is not in the sale's transaction)."""
		doc = self._pos_doc(self._vat_free_basket(), discount_amount=9, taxes=self._tax_rows())
		self.assertEqual(len(self._pending_logs()), 1)

		frappe.db.after_commit.reset()  # what a rollback of the request does

		self.assertEqual(self._pending_logs(), [])
		self.assertEqual(self._logs(), [])
		self.assertTrue(flt(self._row(doc, self.deposit).distributed_discount_amount))

	def test_the_message_names_the_accounts_and_the_company_currency(self):
		"""Mutations: name no account; give only the document-currency amount on a
		foreign-currency sale."""
		doc = self._pos_doc(self._vat_free_basket(), discount_amount=9, taxes=self._tax_rows())
		deposit = self._row(doc, self.deposit)
		product = self._row(doc, self.product)
		exempt = [deposit]
		self.assertTrue(deposit.income_account and product.income_account)

		message = deposit_under_credit_message(doc, exempt, doc.items, "Reason.")
		short = flt(deposit.distributed_discount_amount)
		self.assertIn(
			f"crediting {deposit.income_account} {fmt_money(short, currency=doc.currency)}", message
		)
		self.assertIn(f"debiting the products' income account {product.income_account}", message)

		foreign = next(c for c in ("USD", "EUR", "GBP", "ZAR", "NZD") if c != self.currency)
		doc.currency, doc.conversion_rate = foreign, 2
		message = deposit_under_credit_message(doc, exempt, doc.items, "Reason.")
		base = fmt_money(flt(short * 2, 2), currency=self.currency)
		self.assertIn(f"({base} in {self.currency})", message)
		self.assertIn(f"crediting {deposit.income_account} {base}", message)

	def test_with_discount_accounting_the_deposits_are_not_short_and_nothing_is_logged(self):
		"""framework#395 C1. With discount accounting on and an additional discount account,
		the GL credits each row net + its share and debits the whole discount to that
		account, so the deposit row is credited in full: no under-credit log, no Journal
		Entry advice. Mutation: drop the deposits_credited_in_full check (the log tells the
		accountant to over-credit the deposits account)."""
		from erpnext.accounts.services.taxes import TaxService

		lines = self._vat_free_basket()
		doc = self._doc(
			"Sales Invoice",
			lines,
			is_pos=1,
			apply_discount_on="Grand Total",
			discount_amount=9,
			taxes=self._tax_rows(),
			additional_discount_account=self.tax_account,
		)
		doc._enable_discount_accounting = 1  # Selling Settings' flag, as the invoice caches it
		doc.run_method("set_missing_values")
		doc._action = "submit"
		doc.calculate_taxes_and_totals()

		deposit = self._row(doc, self.deposit)
		self.assertTrue(flt(deposit.distributed_discount_amount), "the deposit carries a share")
		credited, _base = TaxService(doc).get_amount_and_base_amount(deposit, 1)
		self.assertEqual(flt(credited, 2), flt(deposit.net_amount + deposit.distributed_discount_amount, 2))
		self.assertEqual(self._pending_logs(), [])

	def test_a_credit_note_reads_the_other_way_round(self):
		"""Mutation: word a return like a sale ("under-credited by -R 1.40 ... crediting")."""
		doc = self._pos_doc(self._vat_free_basket(), discount_amount=9, taxes=self._tax_rows())
		deposit = self._row(doc, self.deposit)
		deposit.distributed_discount_amount = -flt(deposit.distributed_discount_amount)

		message = deposit_under_credit_message(doc, [deposit], doc.items, "Reason.")

		self.assertIn("over-stated by", message)
		self.assertIn(f"debiting {deposit.income_account}", message)
		self.assertNotIn("under-credited", message)


class TestReturns(ExemptRowsTestCase):
	"""N4: a credit note mirrors its original invoice's allocation, before or after the patch."""

	def _invoice(self, lines, **values):
		si = self._doc("Sales Invoice", lines, apply_discount_on="Grand Total", **values)
		si.insert(ignore_permissions=True)
		si.submit()
		return si

	def _return_of(self, si, keep=None):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

		_clear_request_cache()
		credit = make_sales_return(si.name)
		if keep:
			credit.items = [row for row in credit.items if row.item_code in keep]
		return credit

	def test_a_credit_note_for_an_invoice_booked_before_the_patch_mirrors_it(self):
		"""Mutation: decide a return row's exemption by the hook (the credit note gives the
		deposit 14.00 back and the products the whole discount: the liability ends 1.21
		short for that invoice)."""
		si = self._invoice([(self.product, 2), (self.deposit, 2)], discount_amount=9)  # no exempt row
		original = flt(self._row(si, self.deposit).distributed_discount_amount)
		self.assertTrue(original, "booked without the patch, the deposit took a share")

		_exempt.add(self.deposit)
		credit = self._return_of(si)
		credit.insert(ignore_permissions=True)

		self.assertEqual(flt(self._row(credit, self.deposit).distributed_discount_amount), -original)
		self.assertEqual(flt(credit.grand_total), -flt(si.grand_total))

	def test_a_credit_note_for_an_invoice_booked_with_the_patch_mirrors_it(self):
		"""Mutation: as above; the original's deposit took nothing, so neither does the return."""
		_exempt.add(self.deposit)
		si = self._invoice([(self.product, 2), (self.deposit, 2)], discount_amount=9)
		self.assertEqual(flt(self._row(si, self.deposit).distributed_discount_amount), 0)

		credit = self._return_of(si)
		credit.insert(ignore_permissions=True)

		self.assertEqual(flt(self._row(credit, self.deposit).distributed_discount_amount), 0)
		self.assertEqual(flt(self._row(credit, self.deposit).net_amount), -2 * DEPOSIT_RATE)
		self.assertEqual(flt(credit.grand_total), -flt(si.grand_total))

	def test_a_credit_note_for_deposits_only_gives_the_deposits_back_in_full(self):
		"""framework#395 I1 (it was refused under #394): a traced return reverses its
		original's booked per-row discount and is never refused. The returned jars took no
		share of the sale's discount, so the credit note carries none. Mutation: keep the
		copied discount (upstream: the whole order's discount lands on the returned jars)."""
		_exempt.add(self.deposit)
		si = self._invoice([(self.product, 2), (self.deposit, 2)], discount_amount=9)

		credit = self._return_of(si, keep={self.deposit})
		credit.insert(ignore_permissions=True)

		self.assertEqual(flt(credit.discount_amount), 0)
		self.assertEqual(flt(self._row(credit, self.deposit).net_amount), -2 * DEPOSIT_RATE)
		self.assertEqual(flt(credit.grand_total), -2 * DEPOSIT_RATE)

	def test_a_partial_credit_note_reverses_its_rows_share_pro_rata(self):
		"""framework#395 I1. Half the products back: they reverse half their booked share,
		the deposits none. Mutation: plan the return afresh (the copied whole discount lands
		on the returned half)."""
		_exempt.add(self.deposit)
		si = self._invoice([(self.product, 2), (self.deposit, 2)], discount_amount=9)
		original = flt(self._row(si, self.product).distributed_discount_amount)

		credit = self._return_of(si)
		for row in credit.items:
			row.qty = -1
		credit.insert(ignore_permissions=True)

		self.assertEqual(flt(self._row(credit, self.product).distributed_discount_amount), -original / 2)
		self.assertEqual(flt(self._row(credit, self.deposit).distributed_discount_amount), 0)
		self.assertEqual(flt(credit.discount_amount), -original / 2)


class TestModes(ExemptRowsTestCase):
	"""framework#395: the company's "Order discount on deposits" mode, per (exclusive,
	inclusive tax) x (deposit taxed like the products, VAT-free deposit) x (Desk, till).

	Desk is a Sales Order insert (the Shop's order is one too); the till is a point-of-sale
	invoice at submit, which can never be refused because the money is taken.
	"""

	def _deposit(self, vat_free: bool) -> str:
		if vat_free:
			return self._taxed_item(
				f"Jar Deposit 0 {frappe.generate_hash(length=4)}", DEPOSIT_RATE, self.zero_template
			)
		return self._item(f"_Test 394 Jar Deposit {frappe.generate_hash(length=6)}", DEPOSIT_RATE)

	def _till(self, lines, exempt: bool, **values):
		if not exempt:
			_exempt.clear()
		_clear_request_cache()
		doc = self._doc("Sales Invoice", lines, is_pos=1, **values)
		doc.run_method("set_missing_values")
		doc._action = "submit"
		doc.calculate_taxes_and_totals()
		return doc

	def _case(self, mode, inclusive, vat_free):
		"""(upstream Sales Order, upstream till sale, lines, values) for one case."""
		self.deposit = self._deposit(vat_free)
		lines = [(self.product, 2), (self.other, 1), (self.deposit, 2)]
		values = {
			"taxes": self._tax_rows(inclusive),
			"apply_discount_on": "Grand Total",
			"discount_amount": 9,
		}
		self._set_mode(mode)
		_exempt.clear()
		_clear_request_cache()
		upstream = self._order(lines, **values)
		upstream_till = self._till(lines, exempt=False, **values)
		self._drop_pending_logs()
		_exempt.add(self.deposit)
		_clear_request_cache()
		return upstream, upstream_till, lines, values

	def _share(self, doc) -> float:
		return flt(self._row(doc, self.deposit).distributed_discount_amount)

	def _cases(self):
		for inclusive in (False, True):
			for vat_free in (False, True):
				yield inclusive, vat_free

	def test_same_tax_only(self):
		"""Mode 1 (default). Mutations: move across rates in this mode (a VAT-free deposit's
		share lands on 15% products); stop refusing on Desk; refuse the till sale."""
		for inclusive, vat_free in self._cases():
			with self.subTest(inclusive=inclusive, vat_free=vat_free):
				upstream, upstream_till, lines, values = self._case(SAME_TAX, inclusive, vat_free)
				if vat_free:
					with self.assertRaises(DiscountNotMovableError) as refused:
						self._order(lines, **values)
					self.assertEqual(refused.exception.reason, NO_SAME_TAX)
					till = self._till(lines, exempt=True, **values)
					self.assertEqual(self._figures(till), self._figures(upstream_till))
					self.assertTrue(self._share(till), "booked as upstream, the deposit carries a share")
					self.assertEqual(len(self._pending_logs()), 1)
				else:
					desk = self._order(lines, **values)
					self.assertEqual(self._share(desk), 0)
					self.assertEqual(self._figures(desk), self._figures(upstream))
					till = self._till(lines, exempt=True, **values)
					self.assertEqual(self._share(till), 0)
					self.assertEqual(flt(till.grand_total), flt(upstream_till.grand_total))
					self.assertEqual(self._pending_logs(), [])
				self._drop_pending_logs()

	def test_move_vat_between_rates(self):
		"""Mode 2. Mutations: refuse the VAT-free case as mode 1 does; move by net instead of
		by gross (the grand total moves off upstream's under exclusive tax); leave the share
		on the deposit."""
		for inclusive, vat_free in self._cases():
			with self.subTest(inclusive=inclusive, vat_free=vat_free):
				upstream, upstream_till, lines, values = self._case(MOVE_VAT, inclusive, vat_free)
				desk = self._order(lines, **values)
				till = self._till(lines, exempt=True, **values)
				for doc, before in ((desk, upstream), (till, upstream_till)):
					self.assertEqual(self._share(doc), 0)
					deposit = self._row(doc, self.deposit)
					self.assertEqual(flt(deposit.net_amount), self._undiscounted_net(doc, deposit))
					self.assertEqual(flt(doc.grand_total), flt(before.grand_total))
					self.assertEqual(flt(doc.rounded_total), flt(before.rounded_total))
					self._assert_nothing_absorbed(doc, before)
				if vat_free:
					# The 0% deposit's share went onto 15% products: VAT moved between rates.
					self.assertNotEqual(
						flt(desk.total_taxes_and_charges), flt(upstream.total_taxes_and_charges)
					)
				else:
					self.assertEqual(self._figures(desk), self._figures(upstream))
				self.assertEqual(self._pending_logs(), [])

	def test_deposits_share_the_discount(self):
		"""Mode 3, upstream ERPNext. Mutations: keep exempting deposits from the order
		discount in this mode; refuse or log."""
		for inclusive, vat_free in self._cases():
			with self.subTest(inclusive=inclusive, vat_free=vat_free):
				upstream, upstream_till, lines, values = self._case(SHARE, inclusive, vat_free)
				desk = self._order(lines, **values)
				till = self._till(lines, exempt=True, **values)
				self.assertEqual(self._figures(desk), self._figures(upstream))
				self.assertEqual(self._share(desk), self._share(upstream))
				self.assertTrue(self._share(desk), "the deposit takes its share")
				self.assertEqual(self._figures(till), self._figures(upstream_till))
				self.assertEqual(self._pending_logs(), [])

	def test_a_pricing_rule_still_skips_the_deposit_when_deposits_share(self):
		"""Mode 3 changes the order discount only. Mutation: stop the Pricing Rule exemption
		outside SAME_TAX."""
		self._set_mode(SHARE)
		_exempt.add(self.deposit)
		frappe.get_doc(
			{
				"doctype": "Pricing Rule",
				"title": f"_Test 394 share {self.tag}",
				"apply_on": "Item Code",
				"items": [{"item_code": self.product}, {"item_code": self.deposit}],
				"selling": 1,
				"company": self.company,
				"rate_or_discount": "Discount Percentage",
				"discount_percentage": 10,
				"price_or_product_discount": "Price",
			}
		).insert(ignore_permissions=True)

		doc = self._order([(self.product, 2), (self.deposit, 2)])

		self.assertEqual(flt(self._row(doc, self.deposit).rate), DEPOSIT_RATE)
		self.assertEqual(flt(self._row(doc, self.product).rate), PRODUCT_RATE * 0.9)

	def test_refuse_order_discounts_with_deposits(self):
		"""Mode 4. Mutations: let Desk save a discount it could move; refuse the till sale;
		book the till sale upstream although the move is possible."""
		for inclusive, vat_free in self._cases():
			with self.subTest(inclusive=inclusive, vat_free=vat_free):
				_upstream, upstream_till, lines, values = self._case(REFUSE, inclusive, vat_free)
				with self.assertRaises(DiscountNotMovableError) as refused:
					self._order(lines, **values)
				self.assertEqual(refused.exception.reason, "setting")
				self.assertIn("does not allow an order discount", str(refused.exception))
				till = self._till(lines, exempt=True, **values)
				self.assertEqual(flt(till.grand_total), flt(upstream_till.grand_total))
				if vat_free:  # booked as mode 1 would: upstream, logged
					self.assertTrue(self._share(till))
					self.assertEqual(len(self._pending_logs()), 1)
				else:  # booked as the same-tax move: nothing short, the refusal is logged (M1)
					self.assertEqual(self._share(till), 0)
					self.assertEqual(self._pending_titles(), [REFUSED_DISCOUNT_TAKEN_LOG])
				self._drop_pending_logs()

	def test_a_document_without_a_discount_or_a_deposit_is_untouched_in_every_mode(self):
		"""Mutation: refuse in REFUSE mode whenever a deposit is present (no discount at all)."""
		_exempt.add(self.deposit)
		for mode in MODES:
			with self.subTest(mode=mode):
				self._set_mode(mode)
				plain = self._order([(self.product, 2), (self.deposit, 2)])
				self.assertEqual(flt(plain.grand_total), 2 * PRODUCT_RATE + 2 * DEPOSIT_RATE)
				discounted = self._order(
					[(self.product, 2)], apply_discount_on="Grand Total", discount_amount=9
				)
				self.assertEqual(flt(discounted.grand_total), 2 * PRODUCT_RATE - 9)

	def test_an_unknown_or_missing_mode_is_same_tax(self):
		"""Mutation: fall back to SHARE (a VAT-free deposit would be discounted silently)."""
		self.assertEqual(discount_mode(self.company), SAME_TAX)
		self._set_mode("something else")
		self.assertEqual(discount_mode(self.company), SAME_TAX)
		self._set_mode(REFUSE)
		self.assertEqual(discount_mode(self.company), REFUSE)


class TestMoveVatPlan(ExemptRowsTestCase):
	"""framework#395 mode 2 at its edges."""

	def test_rounding_keeps_the_grand_total(self):
		"""Mutation: weight carriers by net (the grand total moves by the VAT on the moved share)."""
		self._set_mode(MOVE_VAT)
		self.deposit = self._taxed_item("Jar Deposit 0", DEPOSIT_RATE, self.zero_template)
		odd = self._item(f"_Test 394 Odd {self.tag}", 13.33)
		for inclusive in (False, True):
			for discount in ({"additional_discount_percentage": 7}, {"discount_amount": 9.99}):
				with self.subTest(inclusive=inclusive, **discount):
					upstream, doc = self._upstream_and_exempt(
						[(odd, 3), (self.product, 1), (self.deposit, 3)],
						taxes=self._tax_rows(inclusive),
						apply_discount_on="Grand Total",
						disable_rounded_total=0,
						**discount,
					)
					self.assertEqual(flt(self._row(doc, self.deposit).distributed_discount_amount), 0)
					self.assertEqual(flt(doc.grand_total), flt(upstream.grand_total))
					self.assertEqual(flt(doc.rounded_total), flt(upstream.rounded_total))
					self._assert_nothing_absorbed(doc, upstream, allow_unit=True)

	def test_a_discount_larger_than_the_products_is_refused(self):
		"""Mutation: skip the per-carrier check (a product row goes below zero)."""
		self._set_mode(MOVE_VAT)
		self.deposit = self._taxed_item("Jar Deposit 0", DEPOSIT_RATE, self.zero_template)
		_exempt.add(self.deposit)
		cheap = self._item(f"_Test 394 Cheap {self.tag}", 10)
		with self.assertRaises(DiscountNotMovableError) as refused:
			self._order(
				[(cheap, 1), (self.deposit, 3)],
				taxes=self._tax_rows(),
				apply_discount_on="Grand Total",
				discount_amount=14,
			)
		self.assertIn("larger than the products", str(refused.exception))

	def test_a_compounding_tax_is_not_moved_across_rates(self):
		"""Mutation: ignore a non-"On Net Total" row in the gross factor (the move would
		silently change the grand total)."""
		self._set_mode(MOVE_VAT)
		self.deposit = self._taxed_item("Jar Deposit 0", DEPOSIT_RATE, self.zero_template)
		_exempt.add(self.deposit)
		taxes = [
			*self._tax_rows(),
			{
				"charge_type": "On Previous Row Total",
				"row_id": 1,
				"account_head": self.tax_account,
				"description": "Levy",
				"rate": 1,
			},
		]
		with self.assertRaises(DiscountNotMovableError) as refused:
			self._order(
				[(self.product, 2), (self.deposit, 2)],
				taxes=taxes,
				apply_discount_on="Grand Total",
				discount_amount=9,
			)
		self.assertIn("same tax", str(refused.exception))

	def test_the_plan_keeps_the_gross_reduction(self):
		"""The pure plan the till's pre-check calls. Mutation: delta from net instead of gross."""
		rows = [
			DiscountRow(((1, 15.0),), 90.0, False, 1.15),
			DiscountRow(((1, 0.0),), 20.0, False, 1.0),
			DiscountRow(((1, 0.0),), 14.0, True, 1.0),
			DiscountRow(((1, 5.0),), 7.0, True, 1.05),
		]
		total = 90 * 1.15 + 20 + 14 + 7 * 1.05
		plan = plan_discount(rows, 9.0, total, MOVE_VAT)
		self.assertIsNone(plan.refusal)
		gross = sum(9.0 * row.net * w / total * row.factor for row, w in zip(rows, plan.weights, strict=True))
		self.assertAlmostEqual(gross, 9.0, places=9)
		self.assertEqual(plan.weights[2], 0)
		self.assertEqual(plan.weights[3], 0)
		self.assertEqual(plan_discount(rows, 9.0, total, SAME_TAX).refusal, "no_same_tax")
		self.assertIsNone(plan_discount(rows, 9.0, total, SHARE).weights)
		self.assertEqual(plan_discount(rows, 9.0, total, REFUSE).refusal, "setting")


class TestReturnsUnderModes(ExemptRowsTestCase):
	"""A credit note mirrors the allocation its invoice was booked with, whatever the mode."""

	def _invoice(self, lines, **values):
		si = self._doc("Sales Invoice", lines, apply_discount_on="Grand Total", **values)
		si.insert(ignore_permissions=True)
		si.submit()
		return si

	def _credit(self, si):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

		_clear_request_cache()
		credit = make_sales_return(si.name)
		credit.insert(ignore_permissions=True)
		return credit

	def test_refuse_mode_never_refuses_a_credit_note(self):
		"""Mutation: apply REFUSE to returns (the credit note for a discounted sale booked
		before the company switched modes could never be made)."""
		_exempt.add(self.deposit)
		si = self._invoice([(self.product, 2), (self.deposit, 2)], discount_amount=9)
		self._set_mode(REFUSE)

		credit = self._credit(si)

		self.assertEqual(flt(credit.grand_total), -flt(si.grand_total))
		self.assertEqual(flt(self._row(credit, self.deposit).distributed_discount_amount), 0)

	def test_a_credit_note_under_move_vat_mirrors_the_cross_rate_move(self):
		"""Mutation: move a return as SAME_TAX in MOVE_VAT mode (the VAT-free deposit's
		return has nowhere to go, so the credit note is refused)."""
		self._set_mode(MOVE_VAT)
		self.deposit = self._taxed_item("Jar Deposit 0", DEPOSIT_RATE, self.zero_template)
		_exempt.add(self.deposit)
		si = self._invoice([(self.product, 2), (self.deposit, 2)], taxes=self._tax_rows(), discount_amount=9)
		self.assertEqual(flt(self._row(si, self.deposit).distributed_discount_amount), 0)

		credit = self._credit(si)

		self.assertEqual(flt(credit.grand_total), -flt(si.grand_total))
		self.assertEqual(flt(self._row(credit, self.deposit).distributed_discount_amount), 0)

	def test_a_credit_note_under_share_mirrors_the_shared_discount(self):
		"""Mutation: apply SHARE's "nothing exempt" to a return of a same-tax-only invoice
		(the deposit's refund would be reduced by a discount it never carried)."""
		_exempt.add(self.deposit)
		si = self._invoice([(self.product, 2), (self.deposit, 2)], discount_amount=9)
		self._set_mode(SHARE)

		credit = self._credit(si)

		self.assertEqual(flt(self._row(credit, self.deposit).distributed_discount_amount), 0)
		self.assertEqual(flt(credit.grand_total), -flt(si.grand_total))


class TestRoundOne(ExemptRowsTestCase):
	"""framework#395 fix round 1: C2, C3, I1, I2, M1 (refuse mode), M6 (deposit line discounts)."""

	def _vat_free_deposit(self):
		self.deposit = self._taxed_item("Jar Deposit 0", DEPOSIT_RATE, self.zero_template)
		_exempt.add(self.deposit)
		_clear_request_cache()

	def test_mode_2_on_a_net_total_discount_moves_within_one_rate_only(self):
		"""C2. The cross-rate move keeps the gross reduction, which is the discount only
		on a Grand Total discount. Mutation: let Net Total move across rates (the rows'
		discount no longer adds up to it: Round Off, or Debit and Credit not equal)."""
		self._set_mode(MOVE_VAT)
		self._vat_free_deposit()
		with self.assertRaises(DiscountNotMovableError) as refused:
			self._order(
				[(self.product, 2), (self.deposit, 2)],
				taxes=self._tax_rows(),
				apply_discount_on="Net Total",
				discount_amount=9,
			)
		self.assertEqual(refused.exception.reason, NO_SAME_TAX)
		moved = self._order(
			[(self.product, 2), (self.deposit, 2)],
			taxes=self._tax_rows(),
			apply_discount_on="Grand Total",
			discount_amount=9,
		)
		self.assertEqual(flt(self._row(moved, self.deposit).distributed_discount_amount), 0)

	def test_the_cross_rate_move_is_for_grand_total_discounts_on_selling_documents(self):
		"""C2, C3. Mutation: allow it on a buying document or a Net Total discount."""
		for doctype, on, allowed in (
			("Sales Invoice", "Grand Total", True),
			("Sales Order", None, True),
			("Sales Invoice", "Net Total", False),
			("Purchase Invoice", "Grand Total", False),
			("Purchase Order", "Grand Total", False),
		):
			with self.subTest(doctype=doctype, on=on):
				doc = frappe.new_doc(doctype)
				doc.apply_discount_on = on
				self.assertEqual(cross_rate_allowed(doc), allowed)

	def test_tax_treatment_leaves_valuation_out_and_deducts_only_on_buying(self):
		"""C3, as get_tax_amount_if_for_valuation_or_deduction. Mutations: count a Valuation
		row in the gross factor; apply Deduct on a selling document."""
		taxes = [
			frappe._dict(idx=1, charge_type="On Net Total", rate=15, category="Total", add_deduct_tax="Add"),
			frappe._dict(
				idx=2, charge_type="On Net Total", rate=5, category="Valuation", add_deduct_tax="Add"
			),
			frappe._dict(
				idx=3, charge_type="On Net Total", rate=2, category="Total", add_deduct_tax="Deduct"
			),
		]
		key, selling = tax_treatment(taxes, lambda tax: tax.rate, "Sales Invoice")
		self.assertEqual(key, ((1, 15), (3, 2)))
		self.assertAlmostEqual(selling, 1.17, places=9)
		_key, buying = tax_treatment(taxes, lambda tax: tax.rate, "Purchase Invoice")
		self.assertAlmostEqual(buying, 1.13, places=9)

	def test_a_mode_2_invoice_returned_after_the_company_switches_mode_mirrors_it(self):
		"""I1. Booked in mode 2 (the 0% deposit's share moved onto 15% products); the
		Company then switches mode; the credit note reverses the booked per-row shares and
		is never refused. Mutation: plan the return in the current mode (same tax only finds
		no carrier for the deposit and refuses the credit note)."""
		self._set_mode(MOVE_VAT)
		self._vat_free_deposit()
		si = self._doc(
			"Sales Invoice",
			[(self.product, 2), (self.deposit, 2)],
			apply_discount_on="Grand Total",
			discount_amount=9,
			taxes=self._tax_rows(),
		)
		si.insert(ignore_permissions=True)
		si.submit()
		self.assertEqual(flt(self._row(si, self.deposit).distributed_discount_amount), 0)
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

		for mode in (SAME_TAX, REFUSE, SHARE):
			with self.subTest(mode=mode):
				self._set_mode(mode)
				credit = make_sales_return(si.name)
				credit.insert(ignore_permissions=True)
				self.assertEqual(flt(self._row(credit, self.deposit).distributed_discount_amount), 0)
				self.assertEqual(
					flt(self._row(credit, self.product).distributed_discount_amount),
					-flt(self._row(si, self.product).distributed_discount_amount),
				)
				self.assertEqual(flt(credit.grand_total), -flt(si.grand_total))
				frappe.delete_doc("Sales Invoice", credit.name, force=True, ignore_permissions=True)

	def _submitted(self, lines, inclusive):
		si = self._doc(
			"Sales Invoice",
			lines,
			apply_discount_on="Grand Total",
			discount_amount=9,
			taxes=self._tax_rows(inclusive),
		)
		si.insert(ignore_permissions=True)
		si.submit()
		return si

	def _round_off(self, si) -> float:
		account = frappe.get_cached_value("Company", self.company, "round_off_account")
		return flt(
			sum(
				flt(row.debit) - flt(row.credit)
				for row in frappe.get_all(
					"GL Entry",
					filters={"voucher_no": si.name, "account": account, "is_cancelled": 0},
					fields=["debit", "credit"],
				)
			),
			2,
		)

	def test_a_mode_2_invoice_posts_no_round_off_of_its_own(self):
		"""I2. Submitted in mode 2 under exclusive and inclusive tax, against the same
		invoice with no deposit exempt (upstream): the move absorbs nothing into the grand
		total and posts nothing to Round Off beyond upstream's own rounding. Under
		exclusive tax both are 0. Mutation: move by net, not gross (the grand total is
		still pinned, so only these checks catch it)."""
		self._set_mode(MOVE_VAT)
		self.deposit = self._taxed_item("Jar Deposit 0", DEPOSIT_RATE, self.zero_template)
		lines = [(self.product, 2), (self.other, 1), (self.deposit, 2)]
		for inclusive in (False, True):
			with self.subTest(inclusive=inclusive):
				_exempt.clear()
				_clear_request_cache()
				upstream = self._submitted(lines, inclusive)
				_exempt.add(self.deposit)
				_clear_request_cache()
				si = self._submitted(lines, inclusive)

				self.assertEqual(flt(self._row(si, self.deposit).distributed_discount_amount), 0)
				self.assertEqual(flt(si.grand_total), flt(upstream.grand_total))
				self._assert_nothing_absorbed(si, upstream)
				self.assertEqual(self._round_off(si), self._round_off(upstream))
				if not inclusive:
					self._assert_nothing_absorbed(si)
					self.assertEqual(self._round_off(si), 0)

	def test_refuse_mode_logs_a_discount_a_stale_till_took(self):
		"""M1. Refuse mode, a deposit taxed like the products (movable): a paid till sale
		books with the same-tax move, nothing is short, and one log says the refused
		discount was taken. Mutation: log only when the deposits are short (silent)."""
		self._set_mode(REFUSE)
		_exempt.add(self.deposit)
		doc = self._doc(
			"Sales Invoice",
			[(self.product, 2), (self.deposit, 2)],
			is_pos=1,
			apply_discount_on="Grand Total",
			discount_amount=9,
			taxes=self._tax_rows(),
		)
		doc.run_method("set_missing_values")
		doc._action = "submit"
		doc.calculate_taxes_and_totals()

		self.assertEqual(flt(self._row(doc, self.deposit).distributed_discount_amount), 0)
		self.assertEqual(self._pending_titles(), [REFUSED_DISCOUNT_TAKEN_LOG])

	def _discounted_deposit(self, **values):
		doc = self._doc("Sales Order", [(self.product, 1), (self.deposit, 2)], **values)
		self._row(doc, self.deposit).discount_percentage = 10
		return doc

	def test_a_deposit_line_takes_no_line_discount_on_desk(self):
		"""M6. Mutations: drop the check (the deposits account is short by the discount);
		apply it in share mode too."""
		_exempt.add(self.deposit)
		for mode in (SAME_TAX, MOVE_VAT, REFUSE):
			with self.subTest(mode=mode):
				self._set_mode(mode)
				with self.assertRaises(DepositLineDiscountError):
					self._discounted_deposit().insert(ignore_permissions=True)
		self._set_mode(SHARE)
		shared = self._discounted_deposit().insert(ignore_permissions=True)
		self.assertEqual(flt(self._row(shared, self.deposit).rate), DEPOSIT_RATE * 0.9)
		product = self._doc("Sales Order", [(self.product, 1), (self.deposit, 2)])
		self._row(product, self.product).discount_percentage = 10
		self._set_mode(SAME_TAX)
		product.insert(ignore_permissions=True)  # a product line keeps its discount

	def test_a_deposit_line_discount_on_a_paid_till_sale_is_logged(self):
		"""M6. A paid till sale cannot be refused: booked and logged once. Mutation: refuse
		it (a paid sale strands)."""
		_exempt.add(self.deposit)
		doc = self._doc("Sales Invoice", [(self.product, 1), (self.deposit, 2)], is_pos=1)
		self._row(doc, self.deposit).discount_percentage = 10
		doc.run_method("set_missing_values")
		self._row(doc, self.deposit).discount_percentage = 10
		doc._action = "submit"
		doc.calculate_taxes_and_totals()
		doc.calculate_taxes_and_totals()
		self.assertEqual(self._pending_titles(), [DEPOSIT_LINE_DISCOUNT_LOG])


class TestReturnsRoundTwo(ExemptRowsTestCase):
	"""framework#395 server re-review: N1 (exact, scoped mirror), N2 (untraced returns),
	N3 (deposits-only credit note and upstream's cap), N5 (line-discount log), N6."""

	def _invoice(self, lines, **values):
		si = self._doc("Sales Invoice", lines, apply_discount_on="Grand Total", **values)
		si.insert(ignore_permissions=True)
		si.submit()
		return si

	def _credit(self, si, keep=None, qty=None, unlink=()):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

		_clear_request_cache()
		credit = make_sales_return(si.name)
		if keep:
			credit.items = [row for row in credit.items if row.item_code in keep]
		for row in credit.items:
			if qty and row.item_code in qty:
				row.qty = qty[row.item_code]
			if row.item_code in unlink:
				row.sales_invoice_item = None
		return credit

	def test_a_full_credit_note_of_a_deposit_invoice_gives_back_exactly_its_discount(self):
		"""N1: 2 x 45 and 2 jars at 15%, a 5.02 discount. Rebuilding the discount from the
		rounded shares gives 5.03 and leaves a cent outstanding. Mutation: sum the shares'
		gross instead of scaling the original's discount."""
		_exempt.add(self.deposit)
		si = self._invoice(
			[(self.product, 2), (self.deposit, 2)], discount_amount=5.02, taxes=self._tax_rows()
		)
		self.assertEqual(flt(self._row(si, self.deposit).distributed_discount_amount), 0)

		credit = self._credit(si)
		credit.insert(ignore_permissions=True)

		self.assertEqual(flt(credit.discount_amount), -5.02)
		self.assertEqual(flt(credit.grand_total), -flt(si.grand_total))
		self.assertEqual(flt(self._row(credit, self.deposit).distributed_discount_amount), 0)
		self.assertEqual(
			flt(self._row(credit, self.product).distributed_discount_amount),
			-flt(self._row(si, self.product).distributed_discount_amount),
		)

	def test_a_return_of_an_invoice_without_deposits_is_upstream(self):
		"""N1: no registered exempt row, so the hook path never runs. The reviewer's case:
		2 x 45 at 15%, discount 5.02; the full credit note is -98.48 with discount -5.02.
		Mutation: mirror every traced return (the hook path runs on every company)."""
		si = self._invoice([(self.product, 2)], discount_amount=5.02, taxes=self._tax_rows())
		self.assertEqual(flt(si.grand_total), 98.48)

		credit = self._credit(si)
		with patch(
			"erpnext.accounts.discount_exempt_rows.return_mirror", side_effect=AssertionError("mirror ran")
		):
			credit.insert(ignore_permissions=True)

		self.assertEqual(flt(credit.grand_total), -98.48)
		self.assertEqual(flt(credit.discount_amount), -5.02)

	def test_a_partial_credit_note_of_a_deposit_invoice(self):
		"""N1: one product and one jar back. The discount is the original's scaled by the
		gross share returned; the jar takes none. Mutation: leave the copied whole discount."""
		_exempt.add(self.deposit)
		si = self._invoice(
			[(self.product, 2), (self.deposit, 2)], discount_amount=5.02, taxes=self._tax_rows()
		)
		original = flt(self._row(si, self.product).distributed_discount_amount)

		credit = self._credit(si, qty={self.product: -1, self.deposit: -1})
		credit.insert(ignore_permissions=True)

		self.assertEqual(flt(credit.discount_amount), flt(-5.02 / 2, 2))
		self.assertEqual(flt(self._row(credit, self.deposit).distributed_discount_amount), 0)
		self.assertEqual(flt(self._row(credit, self.deposit).net_amount), -DEPOSIT_RATE)
		self.assertEqual(
			flt(self._row(credit, self.product).distributed_discount_amount), flt(-original / 2, 2)
		)

	def test_a_deposits_only_credit_note_below_the_discount_is_not_capped_upstream(self):
		"""N3: a R100 product and one R7 jar, discount 9. The jar's credit note copies -9
		against -7, which upstream's cap refuses before the mirror. Mutation: apply the
		mirror after set_discount_amount's check."""
		_exempt.add(self.deposit)
		cheap = self._item(f"_Test 394 Hundred {self.tag}", 100)
		si = self._invoice([(cheap, 1), (self.deposit, 1)], discount_amount=9)

		credit = self._credit(si, keep={self.deposit})
		credit.insert(ignore_permissions=True)

		self.assertEqual(flt(credit.discount_amount), 0)
		self.assertEqual(flt(credit.grand_total), -DEPOSIT_RATE)

	def test_an_untraced_deposit_row_still_refunds_in_full_when_a_product_carries(self):
		"""N2: the jar row is not linked to its original; the product carries the copied
		discount, so 2 jars at R7 refund 14. Mutation: spread as upstream for a return."""
		_exempt.add(self.deposit)
		si = self._invoice([(self.product, 2), (self.deposit, 2)], discount_amount=9)

		credit = self._credit(si, unlink={self.deposit})
		credit.insert(ignore_permissions=True)

		deposit = self._row(credit, self.deposit)
		self.assertEqual(flt(deposit.distributed_discount_amount), 0)
		self.assertEqual(flt(deposit.net_amount), -2 * DEPOSIT_RATE)

	def test_an_untraced_deposits_only_return_is_refused_on_desk_and_logged_at_the_till(self):
		"""N2: untraced jars alone cannot keep the copied discount off: Desk refuses with
		the reason code; a till return books and logs. Mutation: never refuse a return
		(the jars refund 5 instead of 14, silently)."""
		_exempt.add(self.deposit)
		si = self._invoice([(self.product, 2), (self.deposit, 2)], discount_amount=9)

		credit = self._credit(si, keep={self.deposit}, unlink={self.deposit})
		with self.assertRaises(DiscountNotMovableError) as refused:
			credit.insert(ignore_permissions=True)
		self.assertEqual(refused.exception.reason, "larger")

		till = self._credit(si, keep={self.deposit}, unlink={self.deposit})
		till.is_pos = 1
		till._action = "submit"
		till.calculate_taxes_and_totals()
		self.assertEqual(self._pending_titles(), [DEPOSIT_UNDER_CREDIT_LOG])
		self.assertIn("over-stated", self._pending_logs()[0].args[2])

	def test_a_line_discount_log_states_the_discount_and_never_a_negative_figure(self):
		"""N5. With a price list rate, the log states the discount exactly (2 jars at 7 less
		0.70 each: 1.40). With an empty price list rate ERPNext's calculate_item_rate removes
		the row's discount first, so nothing is logged and no negative figure can be
		written. The fallback for an empty price list rate is therefore protective only:
		ERPNext never lets such a row reach the log. Mutation: drop the line-discount log
		(nothing registered)."""
		_exempt.add(self.deposit)
		doc = self._doc("Sales Invoice", [(self.product, 1), (self.deposit, 2)], is_pos=1)
		doc.run_method("set_missing_values")
		self._row(doc, self.deposit).discount_amount = 0.7
		self._row(doc, self.deposit).rate = DEPOSIT_RATE - 0.7
		doc._action = "submit"
		doc.calculate_taxes_and_totals()
		self.assertEqual(self._pending_titles(), [DEPOSIT_LINE_DISCOUNT_LOG])
		self.assertIn(
			f"under-credited by {fmt_money(1.4, currency=doc.currency)}", self._pending_logs()[0].args[2]
		)
		self._drop_pending_logs()

		bare = self._doc("Sales Invoice", [(self.product, 1), (self.deposit, 2)], is_pos=1)
		bare.run_method("set_missing_values")
		row = self._row(bare, self.deposit)
		row.price_list_rate = 0
		row.discount_amount = 0.7
		row.rate = DEPOSIT_RATE - 0.7
		bare._action = "submit"
		bare.calculate_taxes_and_totals()
		self.assertEqual(flt(row.discount_amount), 0, "ERPNext removes a discount with no price list rate")
		self.assertEqual(self._pending_titles(), [])

	def test_a_discount_typed_onto_a_credit_note_for_an_undiscounted_deposit_invoice_is_refused(self):
		"""N6. Mutation: zero it silently (or let it land on the jars)."""
		_exempt.add(self.deposit)
		si = self._invoice([(self.product, 2), (self.deposit, 2)])

		credit = self._credit(si)
		credit.discount_amount = -3
		with self.assertRaises(ReturnDiscountError):
			credit.insert(ignore_permissions=True)

	def test_a_partial_credit_notes_rows_each_take_their_own_half(self):
		"""N1, as re-ruled in re-review 3 (S1): two products and the jars, half of each
		product back. Each row takes its own half-share, rounded on its own; there is no
		cross-row remainder (a later note lands each row on its share), and the jars take
		none. Mutation: put a remainder on the largest row."""
		_exempt.add(self.deposit)
		for discount in (5.02, 7.31, 9.99):
			with self.subTest(discount=discount):
				si = self._invoice(
					[(self.product, 2), (self.other, 2), (self.deposit, 2)],
					discount_amount=discount,
					taxes=self._tax_rows(),
				)
				original = sum(flt(row.distributed_discount_amount) for row in si.items)
				credit = self._credit(si, qty={self.product: -1, self.other: -1, self.deposit: -1})
				credit.insert(ignore_permissions=True)

				self.assertTrue(original)
				for code in (self.product, self.other):
					self.assertEqual(
						flt(self._row(credit, code).distributed_discount_amount),
						flt(-flt(self._row(si, code).distributed_discount_amount) / 2, 2),
						code,
					)
				self.assertEqual(flt(self._row(credit, self.deposit).distributed_discount_amount), 0)
				frappe.delete_doc("Sales Invoice", credit.name, force=True, ignore_permissions=True)


class _ReturnNotes:
	"""Submitted invoices and credit notes made the way Desk makes them."""

	def _invoice(self, lines, **values):
		si = self._doc("Sales Invoice", lines, apply_discount_on="Grand Total", **values)
		si.insert(ignore_permissions=True)
		si.submit()
		return si

	def _credit(self, si, qty=None, unlink=(), keep=None):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

		_clear_request_cache()
		credit = make_sales_return(si.name)
		if keep:
			credit.items = [row for row in credit.items if row.item_code in keep]
		for row in credit.items:
			if qty and row.item_code in qty:
				row.qty = qty[row.item_code]
			if row.item_code in unlink:
				row.sales_invoice_item = None
		return credit

	def _returned_in(self, si, parts, portion):
		notes = []
		for _ in range(parts):
			credit = self._credit(si, qty={row.item_code: -portion for row in si.items})
			credit.insert(ignore_permissions=True)
			credit.submit()
			notes.append(credit)
		return notes

	def _assert_reverses(self, si, notes):
		self.assertEqual(flt(sum(flt(note.discount_amount) for note in notes), 2), -flt(si.discount_amount))
		self.assertEqual(flt(sum(flt(note.grand_total) for note in notes), 2), -flt(si.grand_total))
		for code in {row.item_code for row in si.items}:
			given_back = sum(flt(self._row(note, code).distributed_discount_amount) for note in notes)
			self.assertEqual(flt(given_back, 2), -flt(self._row(si, code).distributed_discount_amount))


class TestReturnsRoundThree(_ReturnNotes, ExemptRowsTestCase):
	"""framework#395 server re-review 2: R1 (cumulative credit notes), R2 (compounding
	taxes), R3 (unlinked rows), R4 (purchase returns), R5 (till credit-note discount)."""

	def test_two_half_credit_notes_give_back_exactly_the_discount(self):
		"""R1: D = 5.03 in two halves: each on its own rounds to 2.52 (5.04 in all).
		Mutation: drop the earlier notes from the cumulative sum."""
		_exempt.add(self.deposit)
		si = self._invoice(
			[(self.product, 2), (self.deposit, 2)], discount_amount=5.03, taxes=self._tax_rows()
		)
		self._assert_reverses(si, self._returned_in(si, 2, 1))

	def test_three_third_credit_notes_give_back_exactly_the_discount(self):
		"""R1: D = 5.02 in three thirds: each on its own rounds to 1.67 (5.01 in all)."""
		_exempt.add(self.deposit)
		si = self._invoice(
			[(self.product, 3), (self.deposit, 3)], discount_amount=5.02, taxes=self._tax_rows()
		)
		self._assert_reverses(si, self._returned_in(si, 3, 1))

	def test_two_discounted_rows_each_land_on_their_own_share(self):
		"""R1 per row: with two discounted products, the cents left over cannot all be put
		right on the largest row, so each row must subtract what earlier notes gave back.
		Mutation: forget the earlier notes' row shares."""
		_exempt.add(self.deposit)
		si = self._invoice(
			[(self.product, 2), (self.other, 2), (self.deposit, 2)],
			discount_amount=7.31,
			taxes=self._tax_rows(),
		)
		self._assert_reverses(si, self._returned_in(si, 2, 1))

	def test_a_cancelled_credit_note_does_not_count(self):
		"""R1. Mutation: count every earlier note, cancelled ones too."""
		_exempt.add(self.deposit)
		si = self._invoice(
			[(self.product, 2), (self.deposit, 2)], discount_amount=5.03, taxes=self._tax_rows()
		)
		first = self._returned_in(si, 1, 1)[0]
		first.cancel()

		again = self._credit(si, qty={self.product: -1, self.deposit: -1})
		again.insert(ignore_permissions=True)

		self.assertEqual(flt(again.discount_amount), flt(first.discount_amount))

	def test_a_compounding_tax_partial_return_uses_the_exemption_plan(self):
		"""R2, the reviewer's case: D = 9 on 90 at 15% and 20 at 0%, with a 1% levy on the
		VAT row and the jars; the 15% product alone comes back. A gross fraction is unknown,
		so the return takes round 1's plan, and the GL posts nothing to Round Off. Mutation:
		read a compounding row's factor as 1 (a net fraction: about 0.18 off)."""
		_exempt.add(self.deposit)
		vat = self._item(f"_Test 394 Ninety {self.tag}", 90)
		untaxed = self._taxed_item("Twenty 0", 20, self.zero_template)
		taxes = [
			*self._tax_rows(),
			{
				"charge_type": "On Previous Row Total",
				"row_id": 1,
				"account_head": self.tax_account,
				"description": "Levy",
				"rate": 1,
			},
		]
		si = self._invoice([(vat, 1), (untaxed, 1), (self.deposit, 2)], discount_amount=9, taxes=taxes)
		credit = self._credit(si, keep={vat})
		credit.insert(ignore_permissions=True)
		credit.submit()

		round_off = frappe.get_cached_value("Company", self.company, "round_off_account")
		posted = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": credit.name, "account": round_off, "is_cancelled": 0},
			fields=["debit", "credit"],
		)
		self.assertEqual(flt(sum(flt(row.debit) - flt(row.credit) for row in posted), 2), 0)

	def test_an_unlinked_row_takes_no_mirrored_share(self):
		"""R3: the second product's row is not linked to its original: it carries none, the
		traced rows carry theirs. Mutation: give an unlinked row a share (or skip the mirror)."""
		_exempt.add(self.deposit)
		si = self._invoice([(self.product, 2), (self.other, 2), (self.deposit, 2)], discount_amount=9)
		credit = self._credit(si, unlink={self.other})
		credit.insert(ignore_permissions=True)

		self.assertEqual(flt(self._row(credit, self.other).distributed_discount_amount), 0)
		self.assertEqual(flt(self._row(credit, self.deposit).distributed_discount_amount), 0)
		self.assertEqual(
			flt(self._row(credit, self.product).distributed_discount_amount),
			-flt(self._row(si, self.product).distributed_discount_amount),
		)

	def test_a_purchase_return_keeps_the_deposit_exemption(self):
		"""R4: a purchase return is not a traced selling return, so the hook still keeps
		its deposit row out of the discount. Mutation: exit early for every return."""
		_exempt.add(self.deposit)
		doc = frappe.new_doc("Purchase Invoice")
		doc.update(
			{
				"company": self.company,
				"currency": self.currency,
				"conversion_rate": 1,
				"is_return": 1,
				"return_against": f"_Test 394 PINV {self.tag}",
				"apply_discount_on": "Grand Total",
				"discount_amount": -9,
			}
		)
		for code, rate in ((self.product, PRODUCT_RATE), (self.deposit, DEPOSIT_RATE)):
			doc.append(
				"items",
				{"item_code": code, "qty": -2, "rate": rate, "price_list_rate": rate, "conversion_factor": 1},
			)
		doc.calculate_taxes_and_totals()

		self.assertEqual(flt(self._row(doc, self.deposit).distributed_discount_amount), 0)
		self.assertEqual(flt(self._row(doc, self.deposit).net_amount), -2 * DEPOSIT_RATE)

	def test_a_till_credit_note_with_a_typed_discount_is_logged(self):
		"""R5: the invoice had no discount; a till credit note carries one. A till return is
		never refused: it books and one log is registered. Mutation: book it silently."""
		_exempt.add(self.deposit)
		si = self._invoice([(self.product, 2), (self.deposit, 2)])
		credit = self._credit(si)
		credit.is_pos = 1
		credit.discount_amount = -3
		credit._action = "submit"
		credit.calculate_taxes_and_totals()

		self.assertEqual(self._pending_titles(), [DEPOSIT_UNDER_CREDIT_LOG])
		self.assertIn("had no discount", self._pending_logs()[0].args[2])


class TestReturnsRoundFour(_ReturnNotes, ExemptRowsTestCase):
	"""framework#395 server re-review 3: S1 (each row cumulative on its own), S2 (round the
	cumulative figure first), S3 (a row finished early), S4 (the original locked), S5 (a
	credit note made before this code)."""

	def _submitted(self, si, qty):
		credit = self._credit(si, qty=qty, keep=set(qty))
		credit.insert(ignore_permissions=True)
		credit.submit()
		return credit

	def _round_off(self, doc) -> float:
		account = frappe.get_cached_value("Company", self.company, "round_off_account")
		posted = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": doc.name, "account": account, "is_cancelled": 0},
			fields=["debit", "credit"],
		)
		return flt(sum(flt(row.debit) - flt(row.credit) for row in posted), 2)

	def test_mixed_rates_uneven_notes_land_every_row_on_its_share(self):
		"""S1, the reviewer's case: 60 at 5% and 59.94 at 0% with two jars, D = 45.80,
		returned as {4, 1, 1 jar} then {2, 5, 1 jar}. Each row lands exactly on its own
		share, the first note posts nothing to Round Off, and the notes sum to -D.
		Mutation: bring back the cross-row remainder (a gross fraction of a net total)."""
		self.deposit = self._taxed_item("Jar Deposit 0", DEPOSIT_RATE, self.zero_template)
		_exempt.add(self.deposit)
		five = self._taxed_item("Ten 5", 10, self.five_template)
		zero = self._taxed_item("Nine 0", 9.99, self.zero_template)
		si = self._invoice(
			[(five, 6), (zero, 6), (self.deposit, 2)], discount_amount=45.80, taxes=self._tax_rows()
		)
		first = self._submitted(si, {five: -4, zero: -1, self.deposit: -1})
		second = self._submitted(si, {five: -2, zero: -5, self.deposit: -1})

		self.assertEqual(self._round_off(first), 0)
		self.assertEqual(flt(flt(first.discount_amount) + flt(second.discount_amount), 2), -45.80)
		for code in (five, zero, self.deposit):
			given = flt(self._row(first, code).distributed_discount_amount) + flt(
				self._row(second, code).distributed_discount_amount
			)
			self.assertEqual(flt(given, 2), -flt(self._row(si, code).distributed_discount_amount), code)

	def test_a_deposit_only_note_in_between_carries_no_discount(self):
		"""S2, the reviewer's case: 2 x 10 at 15% and two jars, D = 4.63; one product and
		one jar back, then one jar alone, then the last product. The jar-only note adds no
		share, so it carries exactly 0 (not +0.01) and its jar is refunded at 7.
		Mutation: round D x F - earlier together."""
		_exempt.add(self.deposit)
		ten = self._item(f"_Test 394 Ten {self.tag}", 10)
		si = self._invoice([(ten, 2), (self.deposit, 2)], discount_amount=4.63, taxes=self._tax_rows())
		first = self._submitted(si, {ten: -1, self.deposit: -1})
		jar = self._submitted(si, {self.deposit: -1})
		last = self._submitted(si, {ten: -1})

		self.assertEqual(flt(jar.discount_amount), 0)
		self.assertEqual(flt(jar.grand_total), flt(-DEPOSIT_RATE * 1.15, 2))
		self.assertEqual(
			flt(flt(first.discount_amount) + flt(jar.discount_amount) + flt(last.discount_amount), 2), -4.63
		)
		self.assertEqual(self._round_off(first), 0)

	def test_a_row_finished_in_an_earlier_note_keeps_its_own_share(self):
		"""S3, one rate: the yoghurt comes back whole in the first note beside one bread,
		the rest of the bread later. Each row ends on its own share and the first note
		posts nothing to Round Off. Mutation: bring back the cross-row remainder."""
		_exempt.add(self.deposit)
		si = self._invoice(
			[(self.product, 2), (self.other, 3), (self.deposit, 2)],
			discount_amount=7.31,
			taxes=self._tax_rows(),
		)
		first = self._submitted(si, {self.product: -2, self.other: -1, self.deposit: -1})
		second = self._submitted(si, {self.other: -2, self.deposit: -1})

		self.assertEqual(
			flt(self._row(first, self.product).distributed_discount_amount),
			-flt(self._row(si, self.product).distributed_discount_amount),
		)
		self.assertEqual(self._round_off(first), 0)
		notes = [first, second]
		self.assertEqual(flt(sum(flt(note.discount_amount) for note in notes), 2), -7.31)
		for row in si.items:
			given = sum(
				flt(line.distributed_discount_amount)
				for note in notes
				for line in note.items
				if line.sales_invoice_item == row.name
			)
			self.assertEqual(flt(given, 2), -flt(row.distributed_discount_amount), row.item_code)

	def test_submitting_a_mirrored_note_locks_the_original(self):
		"""S4: as pos refunds do, the original's row is read FOR UPDATE before the earlier
		notes are counted. Mutation: drop the lock."""
		_exempt.add(self.deposit)
		si = self._invoice(
			[(self.product, 2), (self.deposit, 2)], discount_amount=5.03, taxes=self._tax_rows()
		)
		credit = self._credit(si, qty={self.product: -1, self.deposit: -1})
		with patch.object(frappe.db, "get_value", wraps=frappe.db.get_value) as get_value:
			credit.insert(ignore_permissions=True)
			credit.submit()
		locked = [
			c
			for c in get_value.call_args_list
			if c.args[:2] == ("Sales Invoice", si.name) and c.kwargs.get("for_update")
		]
		self.assertTrue(locked)

	def test_a_credit_note_from_before_this_code_then_a_new_partial_one(self):
		"""S5: an earlier credit note took the whole copied discount (upstream, before this
		code). The next partial note has nothing left to give back: it carries 0, never a
		positive discount, and the two sum to -D. Mutation: drop the "nothing left" check."""
		from erpnext.accounts import discount_exempt_rows

		_exempt.add(self.deposit)
		si = self._invoice([(self.product, 3), (self.deposit, 3)], discount_amount=9, taxes=self._tax_rows())
		with patch.object(discount_exempt_rows, "return_mirror", return_value=None):
			legacy = self._submitted(si, {self.product: -1, self.deposit: -1})
		self.assertEqual(flt(legacy.discount_amount), -9)

		later = self._submitted(si, {self.product: -1, self.deposit: -1})

		self.assertLessEqual(flt(later.discount_amount), 0)
		self.assertEqual(flt(flt(legacy.discount_amount) + flt(later.discount_amount), 2), -9)


class TestReturnMirrorProperty(ExemptRowsTestCase):
	"""framework#395 re-review 3: the reviewer's simulation, ported to
	the real controller. A seeded sample of 2,000 baskets (one or two products at 15% or
	0%, two jar deposits, the original under same_tax or move_vat, the discount on Grand
	Total or, one case in four, Net Total, the tax exclusive or, one case in four,
	included in the price: re-review 4, T3), each returned as
	halves, thirds, 1+1+1, 1/3 + 2/3 or a random split. Each credit note is an unsaved
	Sales Invoice calculated by ``calculate_taxes_and_totals``; the original and the
	earlier notes are fed from memory, as the database would.

	Asserted per case: no note positive, no note beyond what is left, every row ends
	exactly on its original share, the notes sum to exactly -D (one case in six with a
	discount of a few cents), nothing reaches Round Off
	on any note but the final one (the note that completes every share-bearing row), and
	the final one absorbs, beyond what the original itself absorbed, at most two cents
	per earlier note: the cents tax rounding leaves between the per-note totals and the
	original (see ``return_mirror``). The rows win, the total stays exact, and those
	cents land on the final note. One exception, counted and limited to a discount of a
	few cents: the rows can give back all that is left before the last share is back
	(the note is held at what is left, any excess reaches Round Off), and the later rows
	then end a cent short."""

	CASES = 2000
	SEED = 395
	PRICES = (9.99, 10, 13.33, 45, 7.5)
	SPLITS = ("halves", "thirds", "ones", "third_two_thirds", "random")

	def _sales_invoice(self, rows, **values):
		doc = frappe.new_doc("Sales Invoice")
		doc.update(
			{
				"company": self.company,
				"customer": self.customer,
				"currency": self.currency,
				"conversion_rate": 1,
				"plc_conversion_rate": 1,
				"posting_date": nowdate(),
				"apply_discount_on": "Grand Total",
				"taxes": self._tax_rows(),
				**values,
			}
		)
		for row in rows:
			doc.append("items", {"conversion_factor": 1, "uom": "Nos", "stock_uom": "Nos", **row})
		doc.calculate_taxes_and_totals()
		return doc

	@staticmethod
	def _split(rng, qty, how):
		if how == "halves":
			parts = [qty // 2, qty - qty // 2]
		elif how == "thirds":
			parts = [qty // 3, qty // 3, qty - 2 * (qty // 3)]
		elif how == "ones":
			parts = [min(1, qty), min(1, max(qty - 1, 0)), max(qty - 2, 0)]
		elif how == "third_two_thirds":
			parts = [qty // 3, qty - qty // 3]
		else:
			parts, left = [], qty
			for _ in range(2):
				take = rng.randint(0, left)
				parts.append(take)
				left -= take
			parts.append(left)
		return parts

	def _case(self, rng, zero_rated, fixed=None):
		from erpnext.accounts import discount_exempt_rows

		mode = rng.choice((SAME_TAX, MOVE_VAT))
		self._set_mode(mode)
		on = "Net Total" if rng.random() < 0.25 else "Grand Total"
		taxes = self._tax_rows(inclusive=rng.random() < 0.25)
		zero_rate = json.dumps({self.tax_account: 0})
		lines = []
		for code, item_tax_rate in ((self.product, "{}"), (self.other, zero_rate if zero_rated else "{}")):
			if code == self.other and rng.random() < 0.3:
				continue
			qty, price = rng.randint(1, 6), rng.choice(self.PRICES)
			lines.append(
				{
					"item_code": code,
					"qty": qty,
					"rate": price,
					"price_list_rate": price,
					"item_tax_rate": item_tax_rate,
				}
			)
		lines.append(
			{
				"item_code": self.deposit,
				"qty": 2,
				"rate": DEPOSIT_RATE,
				"price_list_rate": DEPOSIT_RATE,
				"item_tax_rate": zero_rate,
			}
		)
		products = sum(line["qty"] * line["rate"] for line in lines[:-1])
		# One case in six a discount of a few cents: tax rounding can then make a note's
		# rows give back more than is left of it.
		top = 0.1 if rng.random() < 1 / 6 else 0.5 * products
		discount = flt(rng.uniform(0.01, top), 2)
		if fixed:
			# One case replayed exactly (a named test), the sample's draws left as they were.
			mode, on, discount = fixed["mode"], fixed["on"], fixed["discount"]
			self._set_mode(mode)
			taxes = self._tax_rows(inclusive=fixed["inclusive"])
			lines = [
				{
					"item_code": code,
					"qty": qty,
					"rate": price,
					"price_list_rate": price,
					"item_tax_rate": zero_rate if untaxed else "{}",
				}
				for code, qty, price, untaxed in fixed["lines"]
			] + [lines[-1]]
		original = self._sales_invoice(lines, discount_amount=discount, apply_discount_on=on, taxes=taxes)
		for i, row in enumerate(original.items):
			row.name = f"PROP-{i}"
		source = frappe._dict(
			discount_amount=flt(original.discount_amount),
			apply_discount_on=on,
			has_exempt_row=True,
			rows={
				row.name: frappe._dict(
					name=row.name,
					item_code=row.item_code,
					qty=row.qty,
					distributed_discount_amount=row.distributed_discount_amount,
					item_tax_rate=row.item_tax_rate,
					net_amount=row.net_amount,
				)
				for row in original.items
			},
		)

		how = fixed["how"] if fixed else rng.choice(self.SPLITS)
		splits = {row.name: self._split(rng, int(row.qty), how) for row in original.items}
		notes = [
			{name: parts[k] for name, parts in splits.items() if k < len(parts) and parts[k]}
			for k in range(3)
		]
		notes = [note for note in notes if note]

		earlier = frappe._dict(discount=0.0, qty={}, share={})
		outcome = []
		with (
			patch.object(discount_exempt_rows, "return_original", return_value=source),
			patch.object(
				discount_exempt_rows, "earlier_returns", create=True, side_effect=lambda *a: earlier
			),
		):
			for note in notes:
				remaining = flt(-discount - earlier.discount, 2)
				rows = []
				for row in original.items:
					if row.name in note:
						rows.append(
							{
								"item_code": row.item_code,
								"qty": -note[row.name],
								"rate": row.rate,
								"price_list_rate": row.price_list_rate,
								"item_tax_rate": row.item_tax_rate,
								"sales_invoice_item": row.name,
							}
						)
				credit = self._sales_invoice(
					rows,
					is_return=1,
					return_against="PROP-ORIGINAL",
					discount_amount=-discount,
					apply_discount_on=on,
					taxes=taxes,
				)
				outcome.append((credit, remaining))
				earlier = frappe._dict(
					discount=flt(earlier.discount + flt(credit.discount_amount), 2),
					qty=dict(earlier.qty),
					share=dict(earlier.share),
				)
				for row in credit.items:
					name = row.sales_invoice_item
					earlier.qty[name] = earlier.qty.get(name, 0.0) + flt(row.qty)
					earlier.share[name] = flt(
						earlier.share.get(name, 0.0) + flt(row.distributed_discount_amount), 2
					)
		return (
			original,
			outcome,
			earlier,
			f"{mode} {on} {'inclusive' if taxes[0]['included_in_print_rate'] else 'exclusive'} {how} D={discount} rows={[(r.item_code[-12:], r.qty, r.rate) for r in original.items]}",
		)

	def test_a_tax_included_note_settled_to_no_discount_shows_no_discounted_row(self):
		"""U2: tax included in the price, D = 0.01, returned in halves. The first note's
		back-out leaves its rows nothing to give back, so it settles to no discount; its
		rows then carry no share either (the next note gives the cent back). Mutation: keep
		the rows' shares when the settle reaches 0.

		framework#403: the sample's case 1074 (D = 0.04) no longer reaches this branch
		since the erpnext sync of 2026-12-07 took upstream's inclusive-net rounding carry
		(a8c429d6dd): its first note now gives back exactly half, -0.02
		(``test_inclusive_halves_give_back_exactly_half``). A cent cannot be split, so
		D = 0.01 is the case that still settles to nothing."""
		import random

		fixed = {
			"mode": MOVE_VAT,
			"on": "Grand Total",
			"inclusive": True,
			"discount": 0.01,
			"how": "halves",
			"lines": [(self.product, 6, 10, False), (self.other, 2, 45, False)],
		}
		original, outcome, earlier, _label = self._case(random.Random(0), zero_rated=False, fixed=fixed)
		first = outcome[0][0]

		self.assertEqual(flt(first.discount_amount), 0)
		self.assertEqual(
			[flt(row.distributed_discount_amount) for row in first.items], [0] * len(first.items)
		)
		self.assertEqual(earlier.discount, -0.01)
		for row in original.items:
			self.assertEqual(flt(earlier.share.get(row.name, 0.0), 2), -flt(row.distributed_discount_amount))
		# Undiscounted through and through: its rows' nets and totals are those of the same
		# rows with no discount at all. Mutation: zero the shares but keep the nets.
		from erpnext.accounts import discount_exempt_rows

		with patch.object(discount_exempt_rows, "return_mirror", return_value=None):
			plain = self._sales_invoice(
				[
					{
						"item_code": row.item_code,
						"qty": row.qty,
						"rate": row.rate,
						"price_list_rate": row.price_list_rate,
						"item_tax_rate": row.item_tax_rate,
					}
					for row in first.items
				],
				is_return=1,
				discount_amount=0,
				taxes=self._tax_rows(inclusive=True),
			)
		self.assertEqual(
			[flt(row.net_amount) for row in first.items], [flt(row.net_amount) for row in plain.items]
		)
		self.assertEqual(flt(first.grand_total), flt(plain.grand_total))

	def test_inclusive_halves_give_back_exactly_half(self):
		"""framework#403: with upstream's inclusive-net rounding carry the original takes
		exactly its discount off the grand total (164.00 -> 163.96), so a credit note for
		half of it gives back exactly half, -0.02, and the two notes sum to -D. Mutation:
		spread a mirrored note on the unrounded nets (its rows then miss their booked
		shares by a cent)."""
		import random

		fixed = {
			"mode": MOVE_VAT,
			"on": "Grand Total",
			"inclusive": True,
			"discount": 0.04,
			"how": "halves",
			"lines": [(self.product, 6, 10, False), (self.other, 2, 45, False)],
		}
		original, outcome, earlier, _label = self._case(random.Random(0), zero_rated=False, fixed=fixed)
		self.assertEqual(flt(original.grand_total), flt(sum(row.amount for row in original.items) - 0.04, 2))
		self.assertEqual([flt(note.discount_amount) for note, _ in outcome], [-0.02, -0.02])
		self.assertEqual(earlier.discount, -0.04)
		for row in original.items:
			self.assertEqual(flt(earlier.share.get(row.name, 0.0), 2), -flt(row.distributed_discount_amount))

	def test_two_thousand_seeded_credit_note_sets(self):
		import random

		rng = random.Random(self.SEED)
		failures, drift, exhausted, inclusive_round_off = [], {}, 0, {}
		for n in range(self.CASES):
			original, outcome, earlier, label = self._case(rng, zero_rated=n % 2 == 1)
			discount = flt(original.discount_amount)
			inclusive = bool(original.taxes[0].included_in_print_rate)
			original_gap = flt(
				discount - sum(flt(row.distributed_discount_amount) for row in original.items), 2
			)
			bearing = {row.name: row.qty for row in original.items if flt(row.distributed_discount_amount)}
			returned, final, early = {}, None, False
			problems = []
			for k, (credit, remaining) in enumerate(outcome):
				for row in credit.items:
					returned[row.sales_invoice_item] = returned.get(row.sales_invoice_item, 0) - flt(row.qty)
				if final is None and all(returned.get(name, 0) >= qty for name, qty in bearing.items()):
					final = k
				given = flt(credit.discount_amount)
				absorbed = self._absorbed(credit)
				if given > 0:
					problems.append(f"note {k} positive {given}")
				if given < remaining:
					problems.append(f"note {k} {given} beyond the {remaining} left")
				shares = flt(sum(flt(row.distributed_discount_amount) for row in credit.items), 2)
				if credit.apply_discount_on == "Net Total":
					# T1: discount accounting books the discount against the rows' shares; the
					# final note carries the original's own gap between the two, mirrored.
					expected = flt(shares - original_gap, 2) if k == final else shares
					if given != expected:
						problems.append(f"note {k} discount {given} != {expected} (its rows' {shares})")
				if not given and shares:
					# U2: a note with no discount shows no discounted row.
					problems.append(f"note {k} has no discount but its rows carry {shares}")
				if inclusive:
					# Tax included in the price: ERPNext's own back-out pins up to 0.05 per
					# document to Round Off (adjust_grand_total_for_inclusive_tax), with or
					# without a discount; the money invariants are checked as for any case.
					inclusive_round_off[absorbed] = inclusive_round_off.get(absorbed, 0) + 1
					# U1: the back-out difference before ERPNext's cap. Past 0.05 ERPNext
					# stops pinning and the absorbed figure reads 0 on a wrong grand total;
					# here it must be within the cap and be exactly what was absorbed.
					# Under Net Total the discount is a net figure, never pinned to total - D:
					# there only the 0.05 bound applies.
					if credit.apply_discount_on == "Grand Total":
						raw = flt(flt(credit.total) - flt(credit.taxes[-1].total) - given, 2)
						if abs(raw) > 0.05 or absorbed != raw:
							problems.append(f"note {k} back-out difference {raw}, absorbed {absorbed}")
					elif abs(absorbed) > 0.05:
						problems.append(f"note {k} absorbed {absorbed} with tax included in the price")
				elif k == final:
					# A credit note mirrors its original with the opposite sign. Each earlier
					# note rounds its tax twice (before and after the discount): at most a
					# cent each, gathered on the final note.
					beyond = flt(absorbed + self._absorbed(original), 2)
					drift[(k + 1, beyond)] = drift.get((k + 1, beyond), 0) + 1
					if abs(beyond) > 0.02 * k:
						problems.append(
							f"final note absorbed {absorbed}, the original {self._absorbed(original)}"
						)
				elif absorbed and given != remaining:
					problems.append(f"note {k} absorbed {absorbed}")
				if (
					final is None
					and not given
					and any(row.sales_invoice_item in bearing for row in credit.items)
				):
					# U2: a few-cent share the back-out left nothing of: the note gives none,
					# and a row it returned last then ends a cent short (the total stays -D).
					early = True
				if final is None and flt(given - remaining, 2) == 0:
					# The rows gave back all that was left before every share was back:
					# possible only for a discount of a few cents (see return_mirror).
					early = True
			if early:
				exhausted += 1
				if discount > 0.1:
					problems.append("the discount ran out before the last share came back")
			if earlier.discount != -discount:
				problems.append(f"total {earlier.discount} != -{discount}")
			refunded = flt(sum(flt(credit.grand_total) for credit, _left in outcome), 2)
			if (
				inclusive
				and original.apply_discount_on == "Grand Total"
				and refunded != -flt(original.grand_total)
			):
				# U1: under a Grand Total discount every pinned note's grand total is its
				# amounts less its discount, and the amounts split exactly, so the refunds
				# add up to what was paid, to the cent.
				problems.append(f"refunded {refunded}, paid {original.grand_total}")
			for row in original.items:
				off = abs(
					flt(flt(earlier.share.get(row.name, 0.0), 2) + flt(row.distributed_discount_amount), 2)
				)
				# Exact, or a cent at most where a few-cent discount ran out early.
				if off > (0.01 if early else 0):
					problems.append(
						f"{row.name} ends at {earlier.share.get(row.name)}, share {row.distributed_discount_amount}"
					)
			if problems:
				failures.append(f"{n} {label}: {'; '.join(problems)}")
		print(f"\n{self.CASES} cases, {len(failures)} failing; the discount ran out early in {exhausted}")
		print("tax included in the price, Round Off per note: count", sorted(inclusive_round_off.items()))
		print(
			"(notes to the final one, its Round Off beyond the original's own): count", sorted(drift.items())
		)
		self.assertEqual(failures[:20], [], f"{len(failures)} failing cases")


class TestReturnsRoundFive(_ReturnNotes, ExemptRowsTestCase):
	"""framework#395 server re-review 4: T1 (a Net Total discount), T2 (more than the
	discount already given back by notes made before this code)."""

	def _submitted(self, si, qty):
		credit = self._credit(si, qty=qty, keep=set(qty))
		credit.insert(ignore_permissions=True)
		credit.submit()
		return credit

	def test_a_net_total_discount_partial_return_in_two_notes(self):
		"""T1: a deposit invoice discounted on Net Total, returned in two notes. The first
		(not final) note is settled on its rows' shares, as discount accounting books it,
		without reading the Grand Total figure; each row ends on its share and the notes
		sum to -D. Mutation: settle every taxed note on the gross (Grand Total) figure."""
		_exempt.add(self.deposit)
		si = self._doc(
			"Sales Invoice",
			[(self.product, 2), (self.other, 3), (self.deposit, 2)],
			apply_discount_on="Net Total",
			discount_amount=7.31,
			taxes=self._tax_rows(),
			# The shared site may carry a transaction Pricing Rule, which would set its own
			# discount basis on the invoice.
			ignore_pricing_rule=1,
		)
		si.insert(ignore_permissions=True)
		si.submit()
		self.assertEqual(si.apply_discount_on, "Net Total")
		first = self._submitted(si, {self.product: -1, self.other: -2, self.deposit: -1})
		second = self._submitted(si, {self.product: -1, self.other: -1, self.deposit: -1})

		for note in (first, second):
			shares = sum(flt(row.distributed_discount_amount) for row in note.items)
			self.assertEqual(flt(note.discount_amount), flt(shares, 2), note.name)
		self.assertEqual(flt(flt(first.discount_amount) + flt(second.discount_amount), 2), -7.31)
		for row in si.items:
			given = sum(
				flt(line.distributed_discount_amount)
				for note in (first, second)
				for line in note.items
				if line.sales_invoice_item == row.name
			)
			self.assertEqual(flt(given, 2), -flt(row.distributed_discount_amount), row.item_code)

	def test_two_upstream_notes_then_a_new_one_gives_nothing_back(self):
		"""T2: two notes made before this code each copied the whole -9 (upstream's cap lets
		the second through), so +9 more than the discount is already given back. The next
		note carries no discount and no row share, and nothing reaches Round Off.
		Mutation: drop the "nothing left" guard (its rows then keep shares the clamp leaves
		to Round Off)."""
		from erpnext.accounts import discount_exempt_rows

		_exempt.add(self.deposit)
		si = self._invoice([(self.product, 3), (self.deposit, 3)], discount_amount=9, taxes=self._tax_rows())
		legacy = []
		with patch.object(discount_exempt_rows, "return_mirror", return_value=None):
			for _ in range(2):
				# Upstream copies only what is left; the second was typed back to -9.
				credit = self._credit(si, qty={self.product: -1, self.deposit: -1})
				credit.discount_amount = -9
				credit.insert(ignore_permissions=True)
				credit.submit()
				legacy.append(credit)
		self.assertEqual([flt(note.discount_amount) for note in legacy], [-9, -9])

		later = self._submitted(si, {self.product: -1, self.deposit: -1})

		self.assertEqual(flt(later.discount_amount), 0)
		self.assertEqual([flt(row.distributed_discount_amount) for row in later.items], [0, 0])
		self.assertEqual(self._absorbed(later), 0)


class TestUpdateItemsOnASubmittedOrder(ExemptRowsTestCase):
	"""framework#395 release review C1: Desk's Update Items on a submitted Sales Order
	recalculates the reloaded order (no ``_action``) and then saves it after submit, which
	does not recalculate. A refusal that waited for ``_action`` never came: the deposit row
	took a share of the order discount, silently, and the invoice made from the order
	copied it (the deposits account under-credited)."""

	def _submitted_order(self, lines, **values):
		so = self._order(lines, taxes=self._tax_rows(), apply_discount_on="Grand Total", **values)
		so.submit()
		return so

	def _update_items(self, so, changes=(), added=()):
		"""Update Items as Desk sends it: every kept row, with ``changes`` (item code -> fields)
		applied, plus ``added`` (item code, qty, rate) as new rows."""
		from erpnext.accounts.services.child_item_update import update_child_qty_rate

		rows = []
		for row in so.items:
			data = {
				"docname": row.name,
				"item_code": row.item_code,
				"qty": row.qty,
				"rate": row.rate,
				"uom": row.uom,
				"conversion_factor": row.conversion_factor,
				"delivery_date": row.delivery_date,
				"warehouse": row.warehouse,
			}
			data.update(dict(changes).get(row.item_code, {}))
			rows.append(data)
		for code, qty, rate in added:
			rows.append(
				{
					"item_code": code,
					"qty": qty,
					"rate": rate,
					"uom": "Nos",
					"conversion_factor": 1,
					"delivery_date": so.delivery_date,
					"warehouse": so.items[0].warehouse,
				}
			)
		_clear_request_cache()
		update_child_qty_rate("Sales Order", json.dumps(rows), so.name)
		return frappe.get_doc("Sales Order", so.name)

	def _vat_free_deposit(self) -> str:
		code = self._taxed_item(
			f"Jar Deposit 0 {frappe.generate_hash(length=4)}", DEPOSIT_RATE, self.zero_template
		)
		_exempt.add(code)
		return code

	def test_adding_a_vat_free_deposit_whose_share_cannot_move_is_refused(self):
		"""C1, same-tax mode: a VAT-free deposit joins 15% products under a Grand Total
		discount, so no product shares its tax: a fresh save refuses this (NO_SAME_TAX), and
		so must Update Items. Mutation: refuse only when ``_action`` is set."""
		self._set_mode(SAME_TAX)
		deposit = self._vat_free_deposit()
		so = self._submitted_order([(self.product, 2), (self.other, 1)], discount_amount=9)

		with self.assertRaises(DiscountNotMovableError) as refused:
			self._update_items(so, added=[(deposit, 2, DEPOSIT_RATE)])

		self.assertEqual(refused.exception.reason, NO_SAME_TAX)

	def test_refuse_mode_refuses_a_deposit_added_beside_an_order_discount(self):
		"""C1, refuse mode: an order discount gains a deposit. Mutation: refuse only when
		``_action`` is set."""
		self._set_mode(REFUSE)
		_exempt.add(self.deposit)
		so = self._submitted_order([(self.product, 2), (self.other, 1)], discount_amount=9)

		with self.assertRaises(DiscountNotMovableError) as refused:
			self._update_items(so, added=[(self.deposit, 2, DEPOSIT_RATE)])

		self.assertEqual(refused.exception.reason, "setting")

	def test_a_deposit_line_given_a_lower_rate_is_refused(self):
		"""C1 (M6 path): Update Items lowers a deposit row's rate below its price, a line
		discount on the deposit. Mutation: refuse the line discount only when ``_action``
		is set."""
		self._set_mode(SAME_TAX)
		_exempt.add(self.deposit)
		so = self._submitted_order([(self.product, 2), (self.deposit, 2)])

		with self.assertRaises(DepositLineDiscountError):
			self._update_items(so, changes={self.deposit: {"rate": DEPOSIT_RATE - 1}})

	def test_an_update_the_mode_can_keep_off_the_deposit_still_saves_with_no_share(self):
		"""The refusal is not over-reaching: a deposit taxed like the products moves its
		share onto them, so Update Items saves, the deposit row carries none and the grand
		total is what a fresh order with the same lines gives. Mutation: refuse every
		recalculation of a submitted order."""
		self._set_mode(SAME_TAX)
		_exempt.add(self.deposit)
		so = self._submitted_order([(self.product, 2), (self.deposit, 2)], discount_amount=9)

		updated = self._update_items(so, changes={self.product: {"qty": 3}})

		fresh = self._order(
			[(self.product, 3), (self.deposit, 2)],
			taxes=self._tax_rows(),
			apply_discount_on="Grand Total",
			discount_amount=9,
		)
		self.assertEqual(flt(self._row(updated, self.deposit).distributed_discount_amount), 0)
		self.assertEqual(flt(updated.grand_total), flt(fresh.grand_total))


class TestCheapPartialReturns(_ReturnNotes, ExemptRowsTestCase):
	"""framework#395 release review I1: the mirror gave a non-final credit note the whole
	remaining discount until it was settled, and upstream's "cannot exceed the total before
	such discount" check judged that figure in between. A partial return worth less than the
	discount (a cheap item) was refused on every save and submit."""

	def _basket(self, **discount):
		_exempt.add(self.deposit)
		self.cheap = self._item(f"_Test 394 Sweet {self.tag}", 5)
		return self._invoice(
			[(self.product, 4), (self.cheap, 1), (self.deposit, 2)], taxes=self._tax_rows(), **discount
		)

	def _assert_cheap_note(self, si, note):
		cheap = self._row(si, self.cheap)
		self.assertEqual(
			flt(self._row(note, self.cheap).distributed_discount_amount),
			-flt(cheap.distributed_discount_amount),
		)
		# Its own share of the discount, never the whole of it.
		self.assertLess(abs(flt(note.discount_amount)), abs(flt(note.grand_total)))
		self.assertEqual(self._absorbed(note), 0)

	def _assert_split_reverses(self, si, notes):
		"""The notes, each holding some of the rows, sum to exactly -D and the invoice's
		grand total, and every row gives back exactly its own share."""
		self.assertEqual(flt(sum(flt(note.discount_amount) for note in notes), 2), -flt(si.discount_amount))
		self.assertEqual(flt(sum(flt(note.grand_total) for note in notes), 2), -flt(si.grand_total))
		for row in si.items:
			given = sum(
				flt(line.distributed_discount_amount)
				for note in notes
				for line in note.items
				if line.sales_invoice_item == row.name
			)
			self.assertEqual(flt(given, 2), -flt(row.distributed_discount_amount), row.item_code)

	def test_a_cheap_item_returned_from_a_percentage_discounted_invoice(self):
		"""I1: 10% off; the R5 item comes back on its own. Mutation: give a non-final note
		the whole remaining discount before upstream's check."""
		si = self._basket(additional_discount_percentage=10)
		self.assertGreater(flt(si.discount_amount), 5.75)

		note = self._credit(si, qty={self.cheap: -1}, keep={self.cheap})
		note.insert(ignore_permissions=True)
		note.submit()

		self._assert_cheap_note(si, note)
		rest = self._credit(si, keep={self.product, self.deposit})
		rest.insert(ignore_permissions=True)
		rest.submit()
		self._assert_split_reverses(si, [note, rest])

	def test_a_cheap_item_returned_from_an_amount_discounted_invoice(self):
		"""I1 with an amount discount (upstream refuses this too: it copies the whole -D).
		Mutation: as above."""
		si = self._basket(discount_amount=20)

		note = self._credit(si, qty={self.cheap: -1}, keep={self.cheap})
		note.insert(ignore_permissions=True)
		note.submit()

		self._assert_cheap_note(si, note)
		rest = self._credit(si, keep={self.product, self.deposit})
		rest.insert(ignore_permissions=True)
		rest.submit()
		self._assert_split_reverses(si, [note, rest])


class TestTillLogsRoundSix(ExemptRowsTestCase):
	"""framework#394/#395 second-model review: 1 (a consolidated POS invoice re-logs the
	deposit line discount), 2 (the line-discount log in gross and document currency),
	3 (a consolidated POS return logs a discount its original "had not"), 4 (Quotation
	alternative rows counted towards a Transaction rule's minimum)."""

	def _till_sale(self, doctype="Sales Invoice", discount=10, **values):
		"""A paid till sale of one product and two jars, the jars' line discounted
		``discount`` percent, computed as its submit computes it."""
		doc = self._doc(doctype, [(self.product, 1), (self.deposit, 2)], is_pos=1, **values)
		doc.run_method("set_missing_values")
		self._row(doc, self.deposit).discount_percentage = discount
		doc._action = "submit"
		doc.calculate_taxes_and_totals()
		return doc

	def _line_log(self) -> str:
		logs = [f for f in self._pending_logs() if len(f.args) > 3 and f.args[3] == DEPOSIT_LINE_DISCOUNT_LOG]
		self.assertEqual(len(logs), 1, self._pending_titles())
		return logs[0].args[2]

	def test_is_consolidated_field_on_a_till_sale_does_not_skip_the_line_discount_log(self):
		"""framework#403: only the server-set ``flags.is_consolidated`` (the merge log,
		create_return_sales_invoice) marks a consolidated invoice, as upstream 2a8c73991c;
		the client-settable field on a point-of-sale invoice does not skip the log.
		Mutation: skip on the ``is_consolidated`` field."""
		_exempt.add(self.deposit)
		self._till_sale(is_consolidated=1)
		self.assertEqual(self._pending_titles(), [DEPOSIT_LINE_DISCOUNT_LOG])

	def test_a_consolidated_pos_invoice_does_not_log_the_line_discount_again(self):
		"""1: the POS Invoice logs the jars' line discount at its submit. POS closing merges
		it into a consolidated Sales Invoice (POSInvoiceMergeLog.merge_pos_invoice_into, the
		real mapping), which copies the row's discount fields; its submit must not log the
		same Journal Entry a second time. Mutation: drop the consolidated skip."""
		_exempt.add(self.deposit)
		cost_center = frappe.get_cached_value("Company", self.company, "cost_center")
		project = (
			frappe.get_doc({"doctype": "Project", "project_name": f"_Test 394 {self.tag}"})
			.insert(ignore_permissions=True)
			.name
		)
		pos = self._till_sale(
			"POS Invoice", cost_center=cost_center, project=project, posting_time="10:00:00"
		)
		self.assertEqual(self._pending_titles(), [DEPOSIT_LINE_DISCOUNT_LOG])

		merge = frappe.new_doc("POS Invoice Merge Log")
		merge.customer = self.customer
		merge.merge_invoices_based_on = "Customer"
		consolidated = merge.merge_pos_invoice_into(merge.get_new_sales_invoice(), [pos])
		consolidated.is_consolidated = 1
		self.assertTrue(flt(self._row(consolidated, self.deposit).discount_percentage))
		consolidated._action = "submit"
		consolidated.calculate_taxes_and_totals()

		self.assertEqual(self._pending_titles(), [DEPOSIT_LINE_DISCOUNT_LOG])
		self.assertEqual(self._pending_logs()[0].args[:2], ("POS Invoice", pos.name))

	def test_the_line_discount_log_states_the_net_under_credit_under_inclusive_tax(self):
		"""2: VAT included in the price. The jars' income line is credited their net; the
		under-credit is the net the discount took (what the same sale books undiscounted,
		less what it booked), not the gross discount, part of which was VAT. Mutation:
		state the gross discount."""
		_exempt.add(self.deposit)
		taxes = self._tax_rows(inclusive=True)
		full = self._till_sale(discount=0, taxes=taxes)
		self._drop_pending_logs()
		sale = self._till_sale(taxes=taxes)

		short = flt(
			flt(self._row(full, self.deposit).net_amount) - flt(self._row(sale, self.deposit).net_amount), 2
		)
		gross = flt(DEPOSIT_RATE * 2 * 0.1, 2)
		self.assertNotEqual(short, gross)
		text = self._line_log()
		self.assertIn(f"under-credited by {fmt_money(short, currency=sale.currency)}", text)
		self.assertIn(f"crediting the deposits account {fmt_money(short, currency=sale.currency)}", text)
		self.assertNotIn(fmt_money(gross, currency=sale.currency), text)

	def test_the_line_discount_log_gives_the_journal_entry_in_company_currency(self):
		"""2: a till sale in another currency. The Journal Entry posts in the company's
		currency, so the log gives that amount for it. Mutation: format the amount in the
		document's currency only."""
		_exempt.add(self.deposit)
		foreign = "USD" if self.currency != "USD" else "EUR"
		sale = self._doc("Sales Invoice", [(self.product, 1), (self.deposit, 2)], is_pos=1)
		sale.run_method("set_missing_values")
		sale.currency = foreign
		sale.conversion_rate = 18
		self._row(sale, self.deposit).discount_percentage = 10
		sale._action = "submit"
		sale.calculate_taxes_and_totals()

		base = fmt_money(flt(DEPOSIT_RATE * 2 * 0.1 * 18, 2), currency=self.currency)
		self.assertIn(f"crediting the deposits account {base}", self._line_log())

	def test_a_consolidated_pos_return_does_not_log_a_discount_its_original_had(self):
		"""3: POSInvoice.create_return_sales_invoice makes a consolidated credit note against
		the consolidated invoice, which carries no discount (the merge folds each POS
		invoice's discount into its rows), and copies the POS return's discount. That
		discount was the POS sale's, not one typed onto a credit note, so nothing is logged;
		the deposit row still takes no share of it. Mutation: drop the consolidated skip."""
		_exempt.add(self.deposit)
		original = self._doc("Sales Invoice", [(self.product, 2), (self.deposit, 2)])
		original.insert(ignore_permissions=True)
		original.submit()
		credit = self._doc(
			"Sales Invoice",
			[(self.product, -1), (self.deposit, -1)],
			is_pos=1,
			is_return=1,
			is_consolidated=1,
			return_against=original.name,
			apply_discount_on="Grand Total",
			discount_amount=-4.5,
		)
		credit.run_method("set_missing_values")
		for row in credit.items:
			row.sales_invoice_item = self._row(original, row.item_code).name
			# a consolidated note's rows come mapped with their amounts (calculate_item_values
			# leaves a consolidated document's rows as they are)
			row.amount = row.net_amount = row.base_amount = row.base_net_amount = flt(row.rate * row.qty)
			row.net_rate = row.base_net_rate = row.rate
		# the flag the merge log and create_return_sales_invoice raise; upstream 2a8c73991c
		# no longer trusts the client-settable field (framework#403)
		credit.flags.is_consolidated = True
		credit._action = "submit"
		credit.calculate_taxes_and_totals()

		self.assertEqual(self._pending_titles(), [])
		self.assertEqual(flt(self._row(credit, self.deposit).distributed_discount_amount), 0)

	def test_quotation_alternative_rows_do_not_count_towards_a_rule_minimum(self):
		"""4: an alternative row is not part of the quotation's total (upstream leaves it out
		of total and total_qty), so it must not lift the quotation over a Transaction rule's
		minimum once a deposit row is present. Mutation: count alternative rows."""
		_exempt.add(self.deposit)
		frappe.get_doc(
			{
				"doctype": "Pricing Rule",
				"title": f"_Test 394 alt {self.tag}",
				"apply_on": "Transaction",
				"selling": 1,
				"company": self.company,
				"price_or_product_discount": "Price",
				"rate_or_discount": "Discount Percentage",
				"discount_percentage": 10,
				"min_amt": 100,
			}
		).insert(ignore_permissions=True)
		quotation = frappe.get_doc(
			{
				"doctype": "Quotation",
				"quotation_to": "Customer",
				"party_name": self.customer,
				"company": self.company,
				"currency": self.currency,
				"selling_price_list": self.price_list,
				"transaction_date": nowdate(),
				"items": [
					{"item_code": self.product, "qty": 2},
					{"item_code": self.other, "qty": 2, "is_alternative": 1},
					{"item_code": self.deposit, "qty": 2},
				],
			}
		).insert(ignore_permissions=True)

		self.assertEqual(flt(quotation.total), 2 * PRODUCT_RATE + 2 * DEPOSIT_RATE)
		self.assertEqual(flt(quotation.additional_discount_percentage), 0)


class TestTillLogsRoundSeven(ExemptRowsTestCase):
	"""framework#395 re-review of round 6: R1 (item-level discount accounting credits a
	deposit row's line discount back) and R2 (only a consolidated POS document skips the
	deposit checks; ``is_consolidated`` alone is a field an API client can set)."""

	def test_with_item_discount_accounting_a_deposit_line_discount_is_not_logged(self):
		"""R1: discount accounting on and a discount account on the deposit row: the GL
		(gl_composer._append_item_discount_gl_entries) credits the row's income account its
		line discount back, so nothing is short and no Journal Entry is advised. Mutation:
		drop the per-row discount accounting check."""
		_exempt.add(self.deposit)
		doc = self._doc("Sales Invoice", [(self.product, 1), (self.deposit, 2)], is_pos=1)
		doc._enable_discount_accounting = 1  # Selling Settings' flag, as the invoice caches it
		doc.run_method("set_missing_values")
		deposit = self._row(doc, self.deposit)
		deposit.discount_percentage = 10
		deposit.discount_account = self.tax_account
		doc._action = "submit"
		doc.calculate_taxes_and_totals()

		self.assertTrue(flt(deposit.discount_amount), "the deposit row carries its line discount")
		self.assertEqual(self._pending_logs(), [])

	def test_without_a_discount_account_the_line_discount_is_still_logged(self):
		"""R1's limit: discount accounting on but no discount account on the row: ERPNext
		books no credit back, so the log stays. Mutation: skip on the setting alone."""
		_exempt.add(self.deposit)
		doc = self._doc("Sales Invoice", [(self.product, 1), (self.deposit, 2)], is_pos=1)
		doc._enable_discount_accounting = 1
		doc.run_method("set_missing_values")
		deposit = self._row(doc, self.deposit)
		deposit.discount_percentage = 10
		deposit.discount_account = None
		doc._action = "submit"
		doc.calculate_taxes_and_totals()

		self.assertEqual(self._pending_titles(), [DEPOSIT_LINE_DISCOUNT_LOG])

	def test_is_consolidated_on_a_desk_invoice_does_not_skip_the_line_discount_refusal(self):
		"""R2: a Desk (not point-of-sale) invoice with ``is_consolidated`` set is still
		refused a deposit line discount. Mutation: skip on ``is_consolidated`` alone."""
		_exempt.add(self.deposit)
		doc = self._doc("Sales Invoice", [(self.product, 1), (self.deposit, 2)], is_consolidated=1)
		doc.run_method("set_missing_values")
		deposit = self._row(doc, self.deposit)
		deposit.discount_percentage = 10
		deposit.discount_amount = flt(DEPOSIT_RATE * 0.1, 2)
		deposit.rate = DEPOSIT_RATE - deposit.discount_amount
		for row in doc.items:
			# a consolidated document's rows come with their amounts (calculate_item_values
			# leaves them as they are)
			row.amount = row.net_amount = row.base_amount = row.base_net_amount = flt(row.rate * row.qty)
			row.net_rate = row.base_net_rate = row.rate
		doc._action = "save"

		with self.assertRaises(DepositLineDiscountError):
			doc.calculate_taxes_and_totals()

	def test_is_consolidated_on_a_desk_credit_note_does_not_skip_the_typed_discount_refusal(self):
		"""R2: a Desk credit note with ``is_consolidated`` set, for an undiscounted deposit
		invoice, is still refused a typed discount (N6). Mutation: skip on
		``is_consolidated`` alone."""
		_exempt.add(self.deposit)
		original = self._doc("Sales Invoice", [(self.product, 2), (self.deposit, 2)])
		original.insert(ignore_permissions=True)
		original.submit()
		credit = self._doc(
			"Sales Invoice",
			[(self.product, -1), (self.deposit, -1)],
			is_return=1,
			is_consolidated=1,
			return_against=original.name,
			apply_discount_on="Grand Total",
			discount_amount=-4.5,
		)
		credit.run_method("set_missing_values")
		for row in credit.items:
			row.sales_invoice_item = self._row(original, row.item_code).name
			row.amount = row.net_amount = row.base_amount = row.base_net_amount = flt(row.rate * row.qty)
			row.net_rate = row.base_net_rate = row.rate
		credit._action = "save"

		with self.assertRaises(ReturnDiscountError):
			credit.calculate_taxes_and_totals()
