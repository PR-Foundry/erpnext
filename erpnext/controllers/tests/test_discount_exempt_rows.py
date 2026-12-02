"""PR-Foundry fork patch (framework#394): exempt rows get no Pricing Rule and no share of
an order discount; every other row is priced as upstream.

Self-contained fixtures in the site's default company. Each test runs inside a savepoint
with ``frappe.db.commit`` suppressed, so the tearDown rollback removes every row. Each
test names the mutation it fails against.
"""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, flt, nowdate

from erpnext.accounts.discount_exempt_rows import HOOK

SAVEPOINT = "erpnext_394_exempt_rows"
PRODUCT_RATE = 45
DEPOSIT_RATE = 7
PROVIDER = "erpnext.controllers.tests.test_discount_exempt_rows.exempt_items"

_exempt = set()  # read by the provider below


def exempt_items(item_codes):
	return [code for code in item_codes if code in _exempt]


class TestDiscountExemptRows(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		commit_patcher = patch("frappe.db.commit")
		commit_patcher.start()
		self.addCleanup(commit_patcher.stop)
		frappe.db.savepoint(SAVEPOINT)
		self.addCleanup(frappe.db.rollback, save_point=SAVEPOINT)
		self.addCleanup(_exempt.clear)

		self.company = frappe.defaults.get_global_default("company") or frappe.db.get_value("Company", {})
		self.currency = frappe.db.get_value("Company", self.company, "default_currency")
		self.price_list = frappe.db.get_value(
			"Price List", {"selling": 1, "currency": self.currency, "enabled": 1}, "name"
		)
		self.assertTrue(self.price_list, f"needs an enabled selling price list in {self.currency}")
		self.group = frappe.db.get_value("Item Group", {"is_group": 0}, "name")
		tag = frappe.generate_hash(length=6)
		self.product = self._item(f"_Test 394 Yoghurt {tag}", PRODUCT_RATE)
		self.other = self._item(f"_Test 394 Bread {tag}", PRODUCT_RATE)
		self.deposit = self._item(f"_Test 394 Jar Deposit {tag}", DEPOSIT_RATE)
		self.customer = (
			frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": f"_Test 394 Customer {tag}",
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

	def _item(self, code: str, rate: float) -> str:
		frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": code,
				"item_group": self.group,
				"stock_uom": "Nos",
				"is_stock_item": 0,
				"is_sales_item": 1,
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

	def _order(self, lines, **values):
		doc = frappe.get_doc(
			{
				"doctype": "Sales Order",
				"customer": self.customer,
				"company": self.company,
				"currency": self.currency,
				"selling_price_list": self.price_list,
				"transaction_date": nowdate(),
				"delivery_date": add_days(nowdate(), 1),
				"items": [{"item_code": code, "qty": qty} for code, qty in lines],
				**values,
			}
		)
		doc.insert(ignore_permissions=True)
		return doc

	def _row(self, doc, item_code):
		return next(row for row in doc.items if row.item_code == item_code)

	def _pricing_rule(self, **values):
		rule = frappe.get_doc(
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
		)
		rule.insert(ignore_permissions=True)
		return rule

	# -- Pricing Rules ------------------------------------------------------------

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

	# -- order discounts ------------------------------------------------------------

	def test_a_fixed_order_discount_is_spread_over_the_other_rows_only(self):
		"""Mutations: skip no row in apply_discount_amount (the deposit takes 9 x 14/104);
		skip the row but keep the full base (the products carry less than 9)."""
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
		"""Mutation: skip no row in apply_discount_amount. The amount stays upstream's
		(10% of the whole 104 = 10.40), so a till or cart that computed it agrees."""
		_exempt.add(self.deposit)

		doc = self._order(
			[(self.product, 1), (self.other, 1), (self.deposit, 2)],
			apply_discount_on="Net Total",
			additional_discount_percentage=10,
		)

		total = 2 * PRODUCT_RATE + 2 * DEPOSIT_RATE
		self.assertEqual(flt(doc.discount_amount), flt(total * 0.1, 2))
		self.assertEqual(flt(self._row(doc, self.deposit).net_amount), 2 * DEPOSIT_RATE)
		self.assertEqual(flt(doc.grand_total), flt(total * 0.9, 2))

	def test_a_discount_the_other_rows_cannot_carry_is_spread_as_upstream(self):
		"""Mutation: drop the fallback (the products go below zero: 90 - 95)."""
		_exempt.add(self.deposit)

		doc = self._order(
			[(self.product, 1), (self.other, 1), (self.deposit, 2)],
			apply_discount_on="Grand Total",
			discount_amount=95,
		)

		self.assertTrue(all(flt(row.net_amount) >= 0 for row in doc.items))
		self.assertLess(flt(self._row(doc, self.deposit).net_amount), 2 * DEPOSIT_RATE)
		self.assertEqual(flt(doc.grand_total), 2 * PRODUCT_RATE + 2 * DEPOSIT_RATE - 95)

	def test_without_an_exempt_row_an_order_discount_is_spread_as_upstream(self):
		"""Mutation: scale the base whenever the hook is registered."""
		doc = self._order(
			[(self.product, 1), (self.deposit, 2)],
			apply_discount_on="Net Total",
			additional_discount_percentage=10,
		)

		total = PRODUCT_RATE + 2 * DEPOSIT_RATE
		self.assertEqual(flt(doc.discount_amount), flt(total * 0.1, 2))
		self.assertEqual(flt(self._row(doc, self.deposit).net_amount), flt(2 * DEPOSIT_RATE * 0.9, 2))
		self.assertEqual(flt(doc.grand_total), flt(total * 0.9, 2))
