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

from erpnext.accounts.discount_exempt_rows import DEPOSIT_UNDER_CREDIT_LOG, HOOK, DiscountNotMovableError

SAVEPOINT = "erpnext_394_exempt_rows"
PRODUCT_RATE = 45
DEPOSIT_RATE = 7
PROVIDER = "erpnext.controllers.tests.test_discount_exempt_rows.exempt_items"
NOT_MOVABLE_LOG = DEPOSIT_UNDER_CREDIT_LOG

_exempt = set()  # read by the provider below


def exempt_items(item_codes):
	return [code for code in item_codes if code in _exempt]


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
		self.addCleanup(_clear_request_cache)

		self.company = frappe.defaults.get_global_default("company") or frappe.db.get_value("Company", {})
		self.currency = frappe.db.get_value("Company", self.company, "default_currency")
		self.price_list = frappe.db.get_value(
			"Price List", {"selling": 1, "currency": self.currency, "enabled": 1}, "name"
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

	def _undiscounted_net(self, doc, row) -> float:
		"""The row's net with no discount: its amount, less the VAT in it when the tax
		is included in the price (``net_amount`` is always tax-exclusive)."""
		inclusive = [t for t in doc.get("taxes") if t.included_in_print_rate]
		if not inclusive:
			return flt(row.amount)
		rates = json.loads(row.item_tax_rate or "{}")
		rate = sum(flt(rates.get(t.account_head, t.rate)) for t in inclusive)
		return flt(row.amount / (1 + rate / 100), row.precision("net_amount"))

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
		without the amount; log on save as well as submit (twice per sale); log on every
		recalculation of one submit."""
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
		self.assertEqual(self._logs(), [], "a save does not log")
		doc._action = "submit"
		doc.calculate_taxes_and_totals()
		doc.calculate_taxes_and_totals()

		self.assertEqual(flt(doc.grand_total), flt(upstream.grand_total))
		self.assertEqual(flt(doc.grand_total), 12)
		logs = self._logs()
		self.assertEqual(len(logs), 1)
		short = flt(self._row(doc, self.deposit).distributed_discount_amount)
		self.assertTrue(short, "the deposit carries a share")
		error = frappe.get_doc("Error Log", logs[0]).error
		self.assertIn(f"under-credited by {fmt_money(short, currency=doc.currency)}", error)
		self.assertIn(self.company, error)
		self.assertIn("What to do", error)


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

	def test_a_credit_note_for_deposits_only_is_refused(self):
		"""Mutation: spread the copied discount onto the deposit rows (upstream: the whole
		order's discount lands on the returned jars)."""
		_exempt.add(self.deposit)
		si = self._invoice([(self.product, 2), (self.deposit, 2)], discount_amount=9)

		credit = self._return_of(si, keep={self.deposit})
		with self.assertRaises(frappe.ValidationError) as refused:
			credit.insert(ignore_permissions=True)
		self.assertIn("larger than the products", str(refused.exception))
