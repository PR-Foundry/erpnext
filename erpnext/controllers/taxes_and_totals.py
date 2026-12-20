# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import json

import frappe
from frappe import _, scrub
from frappe.model.document import Document, bulk_insert
from frappe.query_builder import functions
from frappe.utils import cint, flt, get_link_to_form, round_based_on_smallest_currency_fraction, rounded

import erpnext
from erpnext.accounts.doctype.journal_entry.journal_entry import get_exchange_rate
from erpnext.accounts.doctype.pricing_rule.pricing_rule import apply_pricing_rule_margin
from erpnext.accounts.doctype.pricing_rule.utils import get_applied_pricing_rules
from erpnext.accounts.doctype.shipping_rule.shipping_rule import remove_shipping_charges
from erpnext.buying.doctype.buying_settings.buying_settings import (
	get_billed_qty,
	get_billed_stock_qty,
)
from erpnext.controllers.accounts_controller import (
	validate_conversion_rate,
	validate_inclusive_tax,
	validate_taxes_and_charges,
)
from erpnext.deprecation_dumpster import deprecated
from erpnext.manufacturing.doctype.blanket_order.blanket_order_pricing import get_effective_base_rate
from erpnext.stock.get_item_details import (
	NOT_APPLICABLE_TAX,
	_get_item_tax_map,
	_get_item_tax_template,
	get_item_tax_template,
)
from erpnext.utilities.regional import temporary_flag


class calculate_taxes_and_totals:
	def __init__(self, doc: Document):
		self.doc = doc
		frappe.flags.round_off_applicable_accounts = (
			get_round_off_applicable_accounts(self.doc.company, [], self.doc) or []
		)
		frappe.flags.round_row_wise_tax = frappe.get_single_value("Accounts Settings", "round_row_wise_tax")

		self._items = self.filter_rows() if self.doc.doctype == "Quotation" else self.doc.get("items")
		self.calculate()

	def filter_rows(self):
		"""Exclude rows, that do not fulfill the filter criteria, from totals computation."""
		items = list(filter(lambda item: not item.get("is_alternative"), self.doc.get("items")))
		return items

	def calculate(self, ignore_tax_template_validation=False):
		if not len(self.doc.items):
			return

		self.need_recomputation = False
		self.ignore_tax_template_validation = ignore_tax_template_validation

		self.calculate_discounted_totals()

		if not ignore_tax_template_validation and self.need_recomputation:
			return self.calculate(ignore_tax_template_validation=True)

		self.calculate_shipping_charges()

		if self.doc.doctype in ["Sales Invoice", "Purchase Invoice"]:
			self.calculate_total_advance()

		if self.doc.meta.get_field("other_charges_calculation"):
			self.set_item_wise_tax_breakup()

	def calculate_discounted_totals(self):
		self.discount_amount_applied = False
		self._calculate()
		# PR-Foundry fork patch (framework#395 M6): a deposit line takes no line discount.
		self._exempt_row_line_discounts()

		if self.doc.meta.get_field("discount_amount") and not self.has_mapped_discount:
			self.set_discount_amount()
			self.apply_discount_amount()

		# Update grand total as per cash and non trade discount
		if self.doc.apply_discount_on == "Grand Total" and self.doc.get("is_cash_or_non_trade_discount"):
			self.doc.grand_total -= self.doc.discount_amount
			self.doc.base_grand_total -= self.doc.base_discount_amount
			self.doc.rounding_adjustment = self.doc.base_rounding_adjustment = 0.0
			self.set_rounded_total()

	def _calculate(self):
		self.validate_conversion_rate()
		self.calculate_item_values()
		self.update_item_tax_map()
		self.initialize_taxes()
		self.determine_exclusive_rate()
		# rate bands of item tax templates apply to the rate without tax
		if self.validate_item_tax_template():
			self.update_item_tax_map()
			self.determine_exclusive_rate()
		self.apply_mapped_additional_discount()
		self.calculate_net_total()
		self.calculate_taxes()
		self.adjust_grand_total_for_inclusive_tax()
		self.calculate_totals()
		self.calculate_total_net_weight()

	def validate_item_tax_template(self):
		"""Return True if the template of a row was changed."""
		if self.ignore_tax_template_validation:
			return False

		if self.doc.get("is_return") and self.doc.get("return_against"):
			return False

		changed = False
		for item in self.doc.items:
			if item.item_code and item.get("item_tax_template"):
				item_doc = frappe.get_cached_doc("Item", item.item_code)
				ctx = frappe._dict(
					{
						"net_rate": item.net_rate or item.rate,
						"base_net_rate": item.base_net_rate or item.base_rate,
						"tax_category": self.doc.get("tax_category"),
						"posting_date": self.doc.get("posting_date"),
						"bill_date": self.doc.get("bill_date"),
						"transaction_date": self.doc.get("transaction_date"),
						"company": self.doc.get("company"),
					}
				)

				item_group = item_doc.item_group
				item_group_taxes = []

				while item_group:
					item_group_doc = frappe.get_cached_doc("Item Group", item_group)
					item_group_taxes += item_group_doc.taxes or []
					item_group = item_group_doc.parent_item_group

				item_taxes = item_doc.taxes or []

				if not item_group_taxes and (not item_taxes):
					# No validation if no taxes in item or item group
					continue

				taxes = _get_item_tax_template(ctx, item_taxes + item_group_taxes, for_validate=True)

				if taxes:
					if item.item_tax_template not in taxes:
						item.item_tax_template = get_item_tax_template(ctx, item_doc)
						changed = True
						frappe.msgprint(
							_(
								"Row {0}: Item Tax template for {1} updated as per validity and rate applied"
							).format(item.idx, frappe.bold(item.item_code))
						)

						# For correct tax_amount calculation re-computation is required
						if self.discount_amount_applied and self.doc.apply_discount_on == "Grand Total":
							self.need_recomputation = True

		self.validate_item_tax_templates_are_usable()
		return changed

	def validate_item_tax_templates_are_usable(self):
		if self.doc.get("_action") not in ("save", "submit") or self.doc.flags.is_consolidated:
			return

		for template in self.get_changed_item_tax_templates():
			disabled, company = frappe.get_cached_value(
				"Item Tax Template", template, ["disabled", "company"]
			)
			if disabled:
				frappe.throw(
					_("Item Tax Template {0} is disabled").format(
						get_link_to_form("Item Tax Template", template)
					),
					title=_("Disabled Item Tax Template"),
				)
			if company != self.doc.company:
				frappe.throw(
					_("Item Tax Template {0} does not belong to Company {1}").format(
						get_link_to_form("Item Tax Template", template), frappe.bold(self.doc.company)
					)
				)

	def get_changed_item_tax_templates(self) -> set:
		doc_before_save = self.doc.get_doc_before_save()
		saved_templates = (
			{item.name: item.item_tax_template for item in doc_before_save.items} if doc_before_save else {}
		)
		return {
			item.item_tax_template
			for item in self.doc.items
			if item.get("item_tax_template") and item.item_tax_template != saved_templates.get(item.name)
		}

	def update_item_tax_map(self):
		for item in self.doc.items:
			item.item_tax_rate = _get_item_tax_map(
				doc=self.doc,
				tax_template=item.item_tax_template,
				as_json=True,
			)

	def validate_conversion_rate(self):
		# validate conversion rate
		company_currency = erpnext.get_company_currency(self.doc.company)
		if not self.doc.currency or self.doc.currency == company_currency:
			self.doc.currency = company_currency
			self.doc.conversion_rate = 1.0
		else:
			validate_conversion_rate(
				self.doc.currency,
				self.doc.conversion_rate,
				self.doc.meta.get_translated_label("conversion_rate"),
				self.doc.company,
			)

		self.doc.conversion_rate = flt(self.doc.conversion_rate)

	def calculate_item_rate(self, item):
		# An item no rule applied to may still hold "[]", which must not override the rate typed in
		applied_rules = get_applied_pricing_rules(item.pricing_rules)
		has_pricing_rules = bool(applied_rules) and not self.doc.ignore_pricing_rule

		# pricing rules apply on the price list rate, as on the invoices and receipts made from this order
		base_rate = (
			flt(item.price_list_rate)
			if has_pricing_rules
			else get_effective_base_rate(item, item.price_list_rate)
		)
		if not base_rate:
			remove_margin(item)
			remove_discount(item)
			item.rate_with_margin = 0
			return

		if has_pricing_rules:
			remove_margin(item)

			for d in applied_rules:
				pricing_rule = frappe.get_cached_doc("Pricing Rule", d)
				apply_pricing_rule_margin(pricing_rule, item, self.doc)

		item.rate_with_margin = get_rate_with_margin(item, base_rate)
		if item.discount_percentage > 0:
			item.discount_amount = flt(
				item.rate_with_margin * item.discount_percentage / 100.0, item.precision("discount_amount")
			)

		calculated_rate = flt(item.rate_with_margin - item.discount_amount, item.precision("rate"))

		# if rate is 0 or pricing rules are applicable, calculated rate is preferred
		if has_pricing_rules or (not item.rate and not item.flags.keep_zero_rate):
			item.rate = calculated_rate
			return

		# discount and margin are correct, exit early
		if item.rate == calculated_rate:
			return

		# item rate does not match calculated rate. prefer item rate, reset margin / discount
		if item.rate > base_rate:
			item.margin_type = "Amount"
			item.margin_rate_or_amount = flt(item.rate - base_rate, item.precision("margin_rate_or_amount"))
			item.rate_with_margin = item.rate
			remove_discount(item)
			return

		item.rate_with_margin = base_rate
		item.discount_amount = flt(item.rate_with_margin - item.rate, item.precision("discount_amount"))
		item.discount_percentage = 0
		remove_margin(item)

	def calculate_item_values(self):
		if self.doc.flags.is_consolidated or self.discount_amount_applied:
			return

		do_not_round_fields = [
			"valuation_rate",
			"incoming_rate",
			"sales_incoming_rate",
			"conversion_factor",
		]
		for item in self.doc.items:
			self.doc.round_floats_in(item, do_not_round_fields=do_not_round_fields)
			item._mapped_discount_inclusive_amount = 0
			self.calculate_item_rate(item)

			item.net_rate = item.rate
			# A return row that moves nothing adjusts the rate. A fully rejected row moves its
			# rejected qty, so it bills what the original invoice billed.
			if (
				not (flt(item.qty) or flt(item.get("rejected_qty")))
				and self.doc.get("is_return")
				and self.doc.get("doctype") != "Purchase Receipt"
			):
				item.amount = flt(-1 * item.rate, item.precision("amount"))
			elif not item.qty and self.doc.get("is_debit_note"):
				item.amount = flt(item.rate, item.precision("amount"))
			else:
				item.amount = flt(item.rate * self.get_billed_qty(item), item.precision("amount"))
			item.net_amount = item.amount
			self._set_in_company_currency(
				item, ["price_list_rate", "rate_with_margin", "rate", "net_rate", "amount", "net_amount"]
			)
			item.item_tax_amount = 0.0

	def get_billed_qty(self, item):
		return get_billed_qty(self.doc, item)

	def get_billed_stock_qty(self, item):
		return get_billed_stock_qty(self.doc, item)

	@property
	def has_mapped_discount(self):
		return not self.doc.flags.is_consolidated and any(
			item.get("mapped_additional_discount_amount") for item in self._items
		)

	def apply_mapped_additional_discount(self):
		if self.discount_amount_applied or not self.has_mapped_discount:
			return

		if self.doc.get("is_cash_or_non_trade_discount"):
			frappe.throw(
				_(
					"The cash or non-trade discount cannot be combined with discounts carried from other documents."
				),
				title=_("Discounts Cannot Be Combined"),
			)

		for item in self._items:
			self.apply_mapped_discount_to_item(item)

		self.doc.apply_discount_on = "Net Total"
		self.doc.additional_discount_percentage = 0
		self.doc.discount_amount = flt(
			sum(flt(item.distributed_discount_amount) for item in self._items),
			self.doc.precision("discount_amount"),
		)
		self._set_in_company_currency(self.doc, ["discount_amount"])

	def apply_mapped_discount_to_item(self, item):
		item.distributed_discount_amount = flt(
			flt(item.mapped_additional_discount_amount) * self.get_billed_stock_qty(item),
			item.precision("distributed_discount_amount"),
		)
		if not item.distributed_discount_amount:
			return

		item.net_amount = flt(
			item.net_amount - item.distributed_discount_amount, item.precision("net_amount")
		)
		item.net_rate = flt(item.net_amount / self.get_billed_qty(item), item.precision("net_rate"))
		item._unrounded_net_amount = None
		self._set_in_company_currency(item, ["net_rate", "net_amount"])

	def _set_in_company_currency(self, doc, fields):
		"""set values in base currency"""
		for f in fields:
			val = flt(
				flt(doc.get(f), doc.precision(f)) * self.doc.conversion_rate, doc.precision("base_" + f)
			)
			doc.set("base_" + f, val)

	def initialize_taxes(self):
		self.reset_item_wise_tax_details()
		for tax in self.doc.get("taxes"):
			if not self.discount_amount_applied:
				validate_taxes_and_charges(tax)
				validate_inclusive_tax(tax, self.doc)

			tax_fields = [
				"net_amount",
				"total",
				"tax_amount_after_discount_amount",
				"tax_amount_for_current_item",
				"grand_total_for_current_item",
				"tax_fraction_for_current_item",
				"grand_total_fraction_for_current_item",
			]
			if tax.charge_type != "Actual" and not (
				self.discount_amount_applied and self.doc.apply_discount_on == "Grand Total"
			):
				tax_fields.append("tax_amount")

			for fieldname in tax_fields:
				tax.set(fieldname, 0.0)

			self.doc.round_floats_in(tax)

	def reset_item_wise_tax_details(self):
		# Setting flag for adding rows
		self.doc.update_item_wise_tax_details = True
		dont_recompute_taxes = [d for d in self.doc.get("taxes") if d.get("dont_recompute_tax")]

		# Identify taxes that shouldn't be recomputed
		item_wise_tax_details = []
		# retain tax_breakup for dont_recompute_taxes
		for row in self.doc.get("_item_wise_tax_details") or []:
			tax = row.get("tax")
			if tax in dont_recompute_taxes:
				item_wise_tax_details.append(row)

		self.doc._item_wise_tax_details = item_wise_tax_details
		self.doc.item_wise_tax_details = []

		for tax in self.doc.get("taxes"):
			if not tax.get("dont_recompute_tax"):
				tax._running_txn_tax_total = 0.0
				tax._running_base_tax_total = 0.0
				tax._running_txn_taxable_total = 0.0
				tax._running_base_taxable_total = 0.0

	def determine_exclusive_rate(self):
		if not any(cint(tax.included_in_print_rate) for tax in self.doc.get("taxes")):
			return

		net_totals = {}
		for item in self.doc.items:
			if not self.discount_amount_applied:
				item._unrounded_net_amount = None
			item_tax_map = self._load_item_tax_rate(item.item_tax_rate)
			total_tax_slope = 0
			total_tax_intercept = 0
			for i, tax in enumerate(self.doc.get("taxes")):
				(
					tax.tax_fraction_for_current_item,
					tax_intercept_per_qty,
				) = self.get_current_tax_fraction(tax, item_tax_map, item)
				tax.inclusive_amount_per_qty = tax_intercept_per_qty

				if i == 0:
					tax.grand_total_fraction_for_current_item = 1 + tax.tax_fraction_for_current_item
					tax.grand_total_amount_per_qty = tax_intercept_per_qty
				else:
					prev = self.doc.get("taxes")[i - 1]
					tax.grand_total_fraction_for_current_item = (
						prev.grand_total_fraction_for_current_item + tax.tax_fraction_for_current_item
					)
					tax.grand_total_amount_per_qty = prev.grand_total_amount_per_qty + tax_intercept_per_qty

				total_tax_slope += tax.tax_fraction_for_current_item
				total_tax_intercept += tax_intercept_per_qty * flt(item.qty)

			item._mapped_discount_inclusive_amount = (
				flt(item.get("mapped_additional_discount_amount"))
				* self.get_billed_stock_qty(item)
				* (1 + total_tax_slope)
			)

			if not self.discount_amount_applied and item.qty and (total_tax_slope or total_tax_intercept):
				amount = flt(item.amount) - total_tax_intercept

				item._unrounded_net_amount = amount / (1 + total_tax_slope)
				item.net_amount = flt(item._unrounded_net_amount, item.precision("net_amount"))
				if not frappe.flags.round_row_wise_tax and not (
					self.doc.doctype == "Quotation" and item.get("is_alternative")
				):
					# Carry rounding between items with the same taxes, without mixing tax groups.
					net_total = net_totals.setdefault(
						tuple(sorted(item_tax_map.items())), frappe._dict(unrounded=0, rounded=0)
					)
					net_total.unrounded += item._unrounded_net_amount
					item.net_amount = flt(
						flt(net_total.unrounded, item.precision("net_amount")) - net_total.rounded,
						item.precision("net_amount"),
					)
					net_total.rounded += item.net_amount

				item.net_rate = flt(item.net_amount / self.get_billed_qty(item), item.precision("net_rate"))
				item.discount_percentage = flt(
					item.discount_percentage, item.precision("discount_percentage")
				)

				self._set_in_company_currency(item, ["net_rate", "net_amount"])

	def _load_item_tax_rate(self, item_tax_rate):
		return frappe.parse_json(item_tax_rate) if item_tax_rate else {}

	def get_current_tax_fraction(self, tax, item_tax_map, item):
		"""
		tax = slope * net + intercept.
		Returns (slope, intercept_per_qty)
		"""
		tax_slope = 0
		tax_intercept = 0

		if cint(tax.included_in_print_rate):
			tax_rate = self._get_tax_rate(tax, item_tax_map)

			if tax_rate == NOT_APPLICABLE_TAX:
				return tax_slope, tax_intercept

			if tax.charge_type == "On Net Total":
				tax_slope = tax_rate / 100.0

			elif tax.charge_type == "On Previous Row Amount":
				row = self.doc.get("taxes")[cint(tax.row_id) - 1]
				tax_slope = (tax_rate / 100.0) * row.tax_fraction_for_current_item
				tax_intercept = (tax_rate / 100.0) * flt(getattr(row, "inclusive_amount_per_qty", 0))

			elif tax.charge_type == "On Previous Row Total":
				row = self.doc.get("taxes")[cint(tax.row_id) - 1]
				tax_slope = (tax_rate / 100.0) * row.grand_total_fraction_for_current_item
				tax_intercept = (tax_rate / 100.0) * flt(getattr(row, "grand_total_amount_per_qty", 0))

			elif tax.charge_type == "On Item Quantity":
				tax_intercept = flt(tax_rate)

			else:
				# Custom charge_type: the rate applies to a resolved (fixed) base,
				# e.g. a tax on MRP included in the printed price.
				qty = flt(item.qty) or 1
				base = self.get_item_taxable_base(item, tax)
				tax_intercept = (tax_rate / 100.0) * base / qty

		if getattr(tax, "add_deduct_tax", None) and tax.add_deduct_tax == "Deduct":
			tax_slope *= -1.0
			tax_intercept *= -1.0

		return tax_slope, tax_intercept

	def _get_tax_rate(self, tax, item_tax_map):
		if tax.account_head in item_tax_map:
			rate = item_tax_map[tax.account_head]
			if rate == NOT_APPLICABLE_TAX:
				return NOT_APPLICABLE_TAX
			return flt(rate, self.doc.precision("rate", tax))

		return tax.rate

	def calculate_net_total(self):
		self.doc.total_qty = (
			self.doc.total
		) = self.doc.base_total = self.doc.net_total = self.doc.base_net_total = 0.0

		for item in self._items:
			self.doc.total += item.amount
			self.doc.total_qty += item.qty
			self.doc.base_total += item.base_amount
			self.doc.net_total += item.net_amount
			self.doc.base_net_total += item.base_net_amount

		self.doc.round_floats_in(self.doc, ["total", "base_total", "net_total", "base_net_total"])

	def calculate_shipping_charges(self):
		if not hasattr(self.doc, "shipping_rule"):
			return

		if not self.doc.shipping_rule:
			if remove_shipping_charges(self.doc):
				self.calculate_discounted_totals()
			return

		# Do not apply shipping rule for POS
		if self.doc.get("is_pos"):
			return

		shipping_rule = frappe.get_doc("Shipping Rule", self.doc.shipping_rule)
		shipping_rule.apply(self.doc)
		self.calculate_discounted_totals()

	def calculate_taxes(self):
		# reset value from earlier calculations
		self.grand_total_diff = 0

		doc = self.doc
		if not doc.get("taxes"):
			return

		# maintain actual tax rate based on idx
		actual_tax_dict = dict(
			[
				[tax.idx, flt(tax.tax_amount, tax.precision("tax_amount"))]
				for tax in doc.taxes
				if tax.charge_type == "Actual"
			]
		)
		self.set_actual_tax_distribution()

		for n, item in enumerate(self._items):
			item_tax_map = self._load_item_tax_rate(item.item_tax_rate)
			for i, tax in enumerate(doc.taxes):
				# tax_amount represents the amount of tax for the current step
				current_net_amount, current_tax_amount = self.get_current_tax_and_net_amount(
					item, tax, item_tax_map
				)
				if frappe.flags.round_row_wise_tax:
					current_tax_amount = flt(current_tax_amount, tax.precision("tax_amount"))
					current_net_amount = flt(current_net_amount, tax.precision("net_amount"))

				# Adjust divisional loss to the last item
				if tax.charge_type == "Actual":
					actual_tax_dict[tax.idx] -= current_tax_amount
					if n == self._actual_tax_distribution[tax.idx].last_idx:
						current_tax_amount += actual_tax_dict[tax.idx]

				# accumulate tax amount into tax.tax_amount
				if tax.charge_type != "Actual" and not (
					self.discount_amount_applied and self.doc.apply_discount_on == "Grand Total"
				):
					tax.tax_amount += current_tax_amount
					tax.net_amount += current_net_amount

				# store tax_amount for current item as it will be used for
				# charge type = 'On Previous Row Amount'
				tax.tax_amount_for_current_item = current_tax_amount

				# set tax after discount
				tax.tax_amount_after_discount_amount += current_tax_amount

				current_tax_amount = self.get_tax_amount_if_for_valuation_or_deduction(
					current_tax_amount, tax
				)

				# note: grand_total_for_current_item contains the contribution of
				# item's amount, previously applied tax and the current tax on that item
				if i == 0:
					tax.grand_total_for_current_item = flt(item.net_amount + current_tax_amount)
				else:
					tax.grand_total_for_current_item = flt(
						doc.taxes[i - 1].grand_total_for_current_item + current_tax_amount
					)

		discount_amount_applied = self.discount_amount_applied
		if doc.apply_discount_on == "Grand Total" and (
			discount_amount_applied or doc.discount_amount or doc.additional_discount_percentage
		):
			tax_amount_precision = doc.taxes[0].precision("tax_amount")

			for i, tax in enumerate(doc.taxes):
				if discount_amount_applied:
					tax.tax_amount_after_discount_amount = flt(
						tax.tax_amount_after_discount_amount, tax_amount_precision
					)

				self.set_cumulative_total(i, tax)

			if not discount_amount_applied:
				self.grand_total_for_distributing_discount = doc.taxes[-1].total
			else:
				self.grand_total_diff = flt(
					self.grand_total_for_distributing_discount - doc.discount_amount - doc.taxes[-1].total,
					doc.precision("grand_total"),
				)

		for i, tax in enumerate(doc.taxes):
			self.round_off_totals(tax)
			self._set_in_company_currency(
				tax, ["tax_amount", "tax_amount_after_discount_amount", "net_amount"]
			)

			self.round_off_base_values(tax)
			self.set_fixed_base_tax_amount(tax)
			self.set_cumulative_total(i, tax)

			self._set_in_company_currency(tax, ["total"])

		self.adjust_rounding_in_item_wise_tax_details()

	def set_actual_tax_distribution(self):
		# Actual taxes are split only over the items they apply to
		self._actual_tax_distribution = {}
		item_tax_maps = [self._load_item_tax_rate(item.item_tax_rate) for item in self._items]

		for tax in self.doc.taxes:
			if tax.charge_type != "Actual":
				continue

			net_total, last_idx = 0.0, None
			for n, item in enumerate(self._items):
				if self._get_tax_rate(tax, item_tax_maps[n]) != NOT_APPLICABLE_TAX:
					net_total += flt(item.net_amount)
					last_idx = n

			# no applicable item: keep the remainder on the last item as before
			if last_idx is None:
				last_idx = len(self._items) - 1

			self._actual_tax_distribution[tax.idx] = frappe._dict(net_total=net_total, last_idx=last_idx)

	def adjust_rounding_in_item_wise_tax_details(self):
		if ignore_item_wise_tax_details(self.doc):
			return

		if not self.doc.get("_item_wise_tax_details"):
			return

		invalid_rows = []

		# reset temporary attributes
		for tax in self.doc.taxes:
			tax._total_tax_breakup = 0
			tax._last_row_idx = None

		for idx, d in enumerate(self.doc._item_wise_tax_details):
			tax = d.get("tax")
			if not tax or (tax.get("charge_type") == "Actual" and d.rate == 0):
				continue

			tax._total_tax_breakup += d.amount or 0
			tax._last_row_idx = idx

		# Apply rounding difference to the last row
		for tax in self.doc.taxes:
			last_idx = tax._last_row_idx
			if last_idx is None:
				continue

			multiplier = -1 if tax.get("add_deduct_tax") == "Deduct" else 1
			expected_amount = tax.base_tax_amount_after_discount_amount * multiplier
			actual_breakup = tax._total_tax_breakup
			diff = flt(expected_amount - actual_breakup, 5)

			# TODO: fix rounding difference issues
			# Allow up to 1 for zero-precision currencies (e.g. JPY, KRW)
			if abs(diff) <= (1 if tax.precision("tax_amount") == 0 else 0.5):
				detail_row = self.doc._item_wise_tax_details[last_idx]
				detail_row["amount"] = flt(detail_row["amount"] + diff, 5)

			else:
				invalid_rows.append(f"Row {tax.idx} (Difference: {diff})")

		if self.doc.flags.ignore_validate:
			return

		if invalid_rows:
			message = (
				_("Item Wise Tax Details do not match with Taxes and Charges at the following rows:")
				+ "<br>"
				+ "<br>".join(invalid_rows)
			)

			frappe.throw(message)

	def get_tax_amount_if_for_valuation_or_deduction(self, tax_amount, tax):
		# if just for valuation, do not add the tax amount in total
		# if tax/charges is for deduction, multiply by -1
		if getattr(tax, "category", None):
			tax_amount = 0.0 if (tax.category == "Valuation") else tax_amount
			if self.doc.doctype in [
				"Purchase Order",
				"Purchase Invoice",
				"Purchase Receipt",
				"Supplier Quotation",
			]:
				tax_amount *= -1.0 if (tax.add_deduct_tax == "Deduct") else 1.0
		return tax_amount

	def set_cumulative_total(self, row_idx, tax):
		tax_amount = tax.tax_amount_after_discount_amount
		tax_amount = self.get_tax_amount_if_for_valuation_or_deduction(tax_amount, tax)

		if row_idx == 0:
			tax.total = flt(self.doc.net_total + tax_amount, tax.precision("total"))
		else:
			tax.total = flt(self.doc.get("taxes")[row_idx - 1].total + tax_amount, tax.precision("total"))

	def get_current_tax_and_net_amount(self, item, tax, item_tax_map):
		tax_rate = self._get_tax_rate(tax, item_tax_map)
		current_tax_amount = 0.0
		current_net_amount = 0.0

		if tax_rate == NOT_APPLICABLE_TAX:
			return current_net_amount, current_tax_amount

		if tax.charge_type == "Actual":
			current_net_amount = item.net_amount
			# distribute the tax amount proportionally to each item row
			actual = flt(tax.tax_amount, tax.precision("tax_amount"))
			distribution = self._actual_tax_distribution[tax.idx]
			if distribution.net_total:
				current_tax_amount = item.net_amount * actual / distribution.net_total
			elif item is self._items[distribution.last_idx]:
				# nothing to distribute over, allocate to the last applicable item
				current_tax_amount = actual

		elif tax.charge_type == "On Net Total":
			if tax.account_head in item_tax_map:
				current_net_amount = item.net_amount
			# Use unrounded net for inclusive taxes to avoid double rounding
			if cint(tax.included_in_print_rate) and item._unrounded_net_amount is not None:
				current_tax_amount = (tax_rate / 100.0) * item._unrounded_net_amount
			else:
				current_tax_amount = (tax_rate / 100.0) * item.net_amount
		elif tax.charge_type == "On Previous Row Amount":
			current_net_amount = self.doc.get("taxes")[cint(tax.row_id) - 1].tax_amount_for_current_item
			current_tax_amount = (tax_rate / 100.0) * current_net_amount
		elif tax.charge_type == "On Previous Row Total":
			current_net_amount = self.doc.get("taxes")[cint(tax.row_id) - 1].grand_total_for_current_item
			current_tax_amount = (tax_rate / 100.0) * current_net_amount
		elif tax.charge_type == "On Item Quantity":
			# don't sum current net amount due to the field being a currency field
			current_tax_amount = tax_rate * item.qty
		else:
			# Custom charge_type: rate applies to the resolver-provided base.
			base = self.get_item_taxable_base(item, tax)
			current_net_amount = base
			current_tax_amount = (tax_rate / 100.0) * base

		if not tax.get("dont_recompute_tax"):
			self.set_item_wise_tax(item, tax, tax_rate, current_tax_amount, current_net_amount)

		return current_net_amount, current_tax_amount

	def get_item_taxable_base(self, item, tax):
		"""Per-item base a custom charge_type's rate is applied to.

		Override the base (gross, MRP, net of other taxes, …) via the
		`erpnext_taxable_base_resolvers` hook

		Register a resolver in `hooks.py`, keyed by charge_type:

		        erpnext_taxable_base_resolvers = {"On Gross Amount": "my_app.taxes.gross_base"}

		It receives (calc, item, tax) — calc is this instance, calc.doc the parent —
		and returns the base (flt-coerced by the caller):

		        def gross_base(calc, item, tax):
		                return item.custom_field_mrp * item.qty

		A resolver may stamp transient attributes on `item`; it can be called more than once
		per item, so such stamping must be idempotent.
		"""
		resolvers = frappe.get_hooks("erpnext_taxable_base_resolvers") or {}
		path = resolvers.get(tax.charge_type)

		if path:
			method = path[-1] if isinstance(path, list | tuple) else path
			return flt(frappe.get_attr(method)(self, item, tax))

		# fallback
		return flt(item.net_amount)

	def set_item_wise_tax(self, item, tax, tax_rate, current_tax_amount, current_net_amount):
		# store tax breakup for each item
		multiplier = -1 if tax.get("add_deduct_tax") == "Deduct" else 1

		# Error diffusion: derive each item's base amount as a delta of the running cumulative total
		# so the sum always equals base_tax_amount_after_discount_amount.
		tax._running_txn_tax_total += current_tax_amount * multiplier
		new_base_tax_total = flt(
			flt(tax._running_txn_tax_total, tax.precision("tax_amount")) * self.doc.conversion_rate,
			tax.precision("base_tax_amount"),
		)
		item_wise_tax_amount = flt(
			new_base_tax_total - tax._running_base_tax_total, tax.precision("base_tax_amount")
		)
		tax._running_base_tax_total = new_base_tax_total

		if tax.charge_type != "On Item Quantity":
			tax._running_txn_taxable_total += current_net_amount * multiplier
			new_base_taxable_total = flt(
				flt(tax._running_txn_taxable_total, tax.precision("net_amount")) * self.doc.conversion_rate,
				tax.precision("base_net_amount"),
			)
			item_wise_taxable_amount = flt(
				new_base_taxable_total - tax._running_base_taxable_total, tax.precision("base_net_amount")
			)
			tax._running_base_taxable_total = new_base_taxable_total
		else:
			item_wise_taxable_amount = 0.0

		# maintaining a temp object with item and tax object because correct name will be available after insertion.
		self.doc._item_wise_tax_details.append(
			frappe._dict(
				item=item,
				tax=tax,
				rate=tax_rate,
				amount=item_wise_tax_amount,
				taxable_amount=item_wise_taxable_amount,
			)
		)

	def round_off_totals(self, tax):
		if tax.account_head in frappe.flags.round_off_applicable_accounts:
			tax.tax_amount = rounded(tax.tax_amount)
			tax.tax_amount_after_discount_amount = rounded(tax.tax_amount_after_discount_amount)

		tax.tax_amount = flt(tax.tax_amount, tax.precision("tax_amount"))
		tax.net_amount = flt(tax.net_amount, tax.precision("net_amount"))
		tax.tax_amount_after_discount_amount = flt(
			tax.tax_amount_after_discount_amount, tax.precision("tax_amount")
		)

	def round_off_base_values(self, tax):
		# Round off to nearest integer based on regional settings
		if tax.account_head in frappe.flags.round_off_applicable_accounts:
			tax.base_tax_amount = rounded(tax.base_tax_amount)
			tax.base_tax_amount_after_discount_amount = rounded(tax.base_tax_amount_after_discount_amount)

	def set_fixed_base_tax_amount(self, tax):
		# keep the withholding entry's base amount; the ledger round off absorbs the conversion gap
		base_amount = tax.get("_fixed_base_tax_amount")
		if base_amount is not None:
			tax.base_tax_amount = tax.base_tax_amount_after_discount_amount = flt(
				base_amount, tax.precision("base_tax_amount")
			)

	@deprecated(
		f"{__name__}.calculate_taxes_and_totals.manipulate_grand_total_for_inclusive_tax",
		"unknown",
		"v16",
		"No known instructions.",
	)
	def manipulate_grand_total_for_inclusive_tax(self):
		# for backward compatablility - if in case used by an external application
		return self.adjust_grand_total_for_inclusive_tax()

	def adjust_grand_total_for_inclusive_tax(self):
		# a net total discount also lowers the tax, so the inclusive total has nothing to match
		if self.discount_amount_applied and self.doc.apply_discount_on == "Net Total":
			return

		# if any inclusive taxes and diff
		if self.doc.get("taxes") and any(cint(t.included_in_print_rate) for t in self.doc.get("taxes")):
			last_tax = self.doc.get("taxes")[-1]
			non_inclusive_tax_amount = sum(
				self.get_tax_amount_if_for_valuation_or_deduction(d.tax_amount_after_discount_amount, d)
				for d in self.doc.get("taxes")
				if not d.included_in_print_rate
			)

			diff = (
				self.doc.total + non_inclusive_tax_amount - flt(last_tax.total, last_tax.precision("total"))
			)
			diff -= sum(flt(item.get("_mapped_discount_inclusive_amount")) for item in self._items)

			# If discount amount applied, deduct the discount amount
			# because self.doc.total is always without discount, but last_tax.total is after discount
			if self.discount_amount_applied and self.doc.discount_amount:
				diff -= flt(self.doc.discount_amount)

			diff = flt(diff, self.doc.precision("rounding_adjustment"))

			if diff and abs(diff) <= (5.0 / 10 ** last_tax.precision("tax_amount")):
				self.grand_total_diff = diff
			else:
				self.grand_total_diff = 0

			# Apply rounding adjustment to grand_total_for_distributing_discount
			# to prevent precision errors during discount distribution
			if hasattr(self, "grand_total_for_distributing_discount") and not self.discount_amount_applied:
				self.grand_total_for_distributing_discount += self.grand_total_diff

	def calculate_totals(self):
		grand_total_diff = self.grand_total_diff

		if self.doc.get("taxes"):
			self.doc.grand_total = flt(self.doc.get("taxes")[-1].total) + grand_total_diff
		else:
			self.doc.grand_total = flt(self.doc.net_total)

		if self.doc.get("taxes"):
			self.doc.total_taxes_and_charges = flt(
				self.doc.grand_total - self.doc.net_total - grand_total_diff,
				self.doc.precision("total_taxes_and_charges"),
			)
		else:
			self.doc.total_taxes_and_charges = 0.0

		self._set_in_company_currency(self.doc, ["total_taxes_and_charges"])

		if self.doc.doctype in [
			"Quotation",
			"Sales Order",
			"Delivery Note",
			"Sales Invoice",
			"POS Invoice",
		]:
			self.doc.base_grand_total = (
				flt(self.doc.grand_total * self.doc.conversion_rate, self.doc.precision("base_grand_total"))
				if self.doc.total_taxes_and_charges
				else self.doc.base_net_total
			)
		else:
			self.doc.taxes_and_charges_added = self.doc.taxes_and_charges_deducted = 0.0
			for tax in self.doc.get("taxes"):
				if tax.category in ["Valuation and Total", "Total"]:
					if tax.add_deduct_tax == "Add":
						self.doc.taxes_and_charges_added += flt(tax.tax_amount_after_discount_amount)
					else:
						self.doc.taxes_and_charges_deducted += flt(tax.tax_amount_after_discount_amount)

			self.doc.round_floats_in(self.doc, ["taxes_and_charges_added", "taxes_and_charges_deducted"])

			self.doc.base_grand_total = (
				flt(self.doc.grand_total * self.doc.conversion_rate)
				if (self.doc.taxes_and_charges_added or self.doc.taxes_and_charges_deducted)
				else self.doc.base_net_total
			)

			self._set_in_company_currency(self.doc, ["taxes_and_charges_added", "taxes_and_charges_deducted"])

		self.doc.round_floats_in(self.doc, ["grand_total", "base_grand_total"])

		self.set_rounded_total()

	def calculate_total_net_weight(self):
		if self.doc.meta.get_field("total_net_weight"):
			self.doc.total_net_weight = 0.0
			for d in self._items:
				if d.total_weight:
					self.doc.total_net_weight += d.total_weight

	def set_rounded_total(self):
		if self.doc.flags.is_consolidated and self.doc.get("rounding_adjustment"):
			return

		if self.doc.meta.get_field("rounded_total"):
			if self.doc.is_rounded_total_disabled():
				self.doc.rounded_total = 0
				self.doc.rounding_adjustment = 0

			else:
				self.doc.rounded_total = round_based_on_smallest_currency_fraction(
					self.doc.grand_total, self.doc.currency, self.doc.precision("rounded_total")
				)

				# rounding adjustment should always be the difference between grand and rounded total
				self.doc.rounding_adjustment = flt(
					self.doc.rounded_total - self.doc.grand_total, self.doc.precision("rounding_adjustment")
				)

			self._set_in_company_currency(self.doc, ["rounding_adjustment", "rounded_total"])

			if self.doc.rounding_adjustment:
				# Keep the converted payable/receivable consistent with payments and returns.
				self.doc.base_rounding_adjustment = flt(
					self.doc.base_rounded_total - self.doc.base_grand_total,
					self.doc.precision("base_rounding_adjustment"),
				)
			elif self.doc.rounded_total:
				# converting the rounded total on its own can differ from the row-wise base total by a
				# currency fraction; derive it from the base totals the ledger is posted with
				self.doc.base_rounded_total = flt(
					self.doc.base_grand_total + self.doc.base_rounding_adjustment,
					self.doc.precision("base_rounded_total"),
				)

	def set_discount_amount(self):
		if self.doc.additional_discount_percentage:
			self.doc.discount_amount = flt(
				flt(self.doc.get(scrub(self.doc.apply_discount_on)))
				* self.doc.additional_discount_percentage
				/ 100,
				self.doc.precision("discount_amount"),
			)

		# PR-Foundry fork patch (framework#395 N1, N3): a credit note traced to a deposit
		# invoice gives back its original's discount, scaled to what is returned, before the
		# check below judges it (a deposits-only credit note then carries none).
		self._mirror = self._return_mirror()
		if self._mirror is not None:
			self.doc.additional_discount_percentage = 0
			self.doc.discount_amount = self._mirror.discount
			if not flt(self._mirror.discount):
				# With no discount upstream never re-spreads, so the rows would keep the
				# shares the return mapping copied, and later notes would count them as given
				# back (framework#395 re-review 4, T2).
				for item in self._items:
					item.distributed_discount_amount = 0

		discount_amount = self.doc.discount_amount or 0
		grand_total = self.doc.grand_total

		if self.doc.get("is_return") and self.doc.get("return_against"):
			doctype = frappe.qb.DocType(self.doc.doctype)

			result = (
				frappe.qb.from_(doctype)
				.select(functions.Sum(doctype.discount_amount).as_("total_return_discount"))
				.where(
					(doctype.return_against == self.doc.return_against)
					& (doctype.is_return == 1)
					& (doctype.docstatus == 1)
				)
			).run(as_dict=True)

			total_return_discount = abs(result[0].get("total_return_discount") or 0)
			discount_amount += total_return_discount

		# validate that discount amount cannot exceed the total before discount
		# only during save (i.e. when `_action` is set)
		if self.doc.get("_action") and (
			(grand_total >= 0 and discount_amount > grand_total)
			or (grand_total < 0 and discount_amount < grand_total)  # returns
		):
			frappe.throw(
				_(
					"Additional Discount Amount ({discount_amount}) cannot exceed "
					"the total before such discount ({total_before_discount})"
				).format(
					discount_amount=self.doc.get_formatted("discount_amount"),
					total_before_discount=self.doc.get_formatted("grand_total"),
				),
				title=_("Invalid Discount Amount"),
			)

	def apply_discount_amount(self):
		self.clear_distributed_discount()
		if self.doc.discount_amount:
			if not self.doc.apply_discount_on:
				frappe.throw(_("Please select Apply Discount On"))

			self.doc.base_discount_amount = flt(
				self.doc.discount_amount * self.doc.conversion_rate,
				self.doc.precision("base_discount_amount"),
			)

			if self.doc.apply_discount_on == "Grand Total" and self.doc.get("is_cash_or_non_trade_discount"):
				self.discount_amount_applied = True
				return

			total_for_discount_amount = self.get_total_for_discount_amount()
			# PR-Foundry fork patch (framework#394): per-row weights that keep the
			# discount off exempt rows (deposits). None: no exempt row, upstream as is.
			self._unmovable_on_pos = None
			net_totals = {}
			use_unrounded_net = (
				self.doc.apply_discount_on == "Grand Total"
				and not frappe.flags.round_row_wise_tax
				and any(cint(tax.included_in_print_rate) for tax in self.doc.get("taxes"))
				# framework#403: a mirrored credit note must give back each row's exact
				# booked share (return_mirror), which upstream's unrounded carry would
				# move by a cent; it spreads on the rows' rounded nets, as before the sync.
				and getattr(self, "_mirror", None) is None
			)
			# framework#403: weights are planned on the amounts the loop below spreads over.
			self._discount_on_unrounded = use_unrounded_net
			weights = self.discount_row_weights(total_for_discount_amount)

			if total_for_discount_amount:

				def carry_key(item):
					return (
						tuple(sorted(self._load_item_tax_rate(item.item_tax_rate).items()))
						if use_unrounded_net
						else None
					)

				# framework#403: an exempt row keeps its net untouched, but it stays in its
				# tax group's rounding carry at the net it already holds, counted before any
				# row is spread, so the group totals what upstream's carry makes it and a
				# carrying row, never the exempt one, takes the cent, wherever the exempt
				# row sits in the list.
				for item in self._items if weights is not None else ():
					if not weights[id(item)]:
						net_total = net_totals.setdefault(
							carry_key(item), frappe._dict(unrounded=0, rounded=0)
						)
						net_total.unrounded += self._discount_base(item)
						net_total.rounded += item.net_amount

				# calculate item amount after Discount Amount
				for item in self._items:
					weight = 1 if weights is None else weights[id(item)]
					if not weight:
						item.distributed_discount_amount = 0
						if not use_unrounded_net:
							item._unrounded_net_amount = None
						continue
					net_total = net_totals.setdefault(carry_key(item), frappe._dict(unrounded=0, rounded=0))
					net_amount = self._discount_base(item)
					adjusted_net_amount = (
						net_amount
						- flt(self.doc.discount_amount) * net_amount * weight / total_for_discount_amount
					)
					item._unrounded_net_amount = adjusted_net_amount if use_unrounded_net else None
					net_total.unrounded += adjusted_net_amount
					distributed_amount = item.net_amount - flt(
						adjusted_net_amount, item.precision("net_amount")
					)
					item.net_amount = flt(adjusted_net_amount, item.precision("net_amount"))
					item.distributed_discount_amount = flt(
						distributed_amount, item.precision("distributed_discount_amount")
					)
					net_total.rounded += item.net_amount

					# discount amount rounding adjustment
					if rounding_difference := flt(
						net_total.unrounded - net_total.rounded, self.doc.precision("net_total")
					):
						item.net_amount = flt(
							item.net_amount + rounding_difference, item.precision("net_amount")
						)
						# net_amount went up by rounding_difference, so its discount share goes down
						item.distributed_discount_amount = flt(
							distributed_amount - rounding_difference,
							item.precision("distributed_discount_amount"),
						)
						net_total.rounded += rounding_difference

					billed_qty = self.get_billed_qty(item)
					item.net_rate = (
						flt(item.net_amount / billed_qty, item.precision("net_rate")) if billed_qty else 0
					)

					self._set_in_company_currency(item, ["net_rate", "net_amount"])

				self.discount_amount_applied = True
				self._calculate()
				# PR-Foundry fork patch (framework#395 S1): a credit note's discount follows
				# the gross its mirrored rows give back.
				self._settle_return_discount()
				# PR-Foundry fork patch (framework#394): a paid till sale whose deposit
				# share could not move; now that the spread is booked, report what the
				# deposits account is short.
				if self._unmovable_on_pos:
					self._log_deposit_under_credit(*self._unmovable_on_pos)
		else:
			self.doc.base_discount_amount = 0

	def _discount_base(self, item) -> float:
		"""The amount upstream's order-discount spread takes row ``item``'s share of.

		Under a Grand Total discount with tax included in the price this is the row's
		unrounded net (upstream a8c429d6dd), otherwise its net. The fork's weights are
		planned on the same amounts, or a sub-cent difference between the two bases can
		move a whole cent onto the wrong row (framework#403).
		"""
		if getattr(self, "_discount_on_unrounded", False) and item._unrounded_net_amount is not None:
			return item._unrounded_net_amount
		return item.net_amount

	def discount_row_weights(self, total_for_discount_amount):
		"""Per-row multipliers on upstream's share of an order discount (framework#394, #395).

		PR-Foundry fork patch. A return traced row by row to its original reverses the
		original's booked per-row shares (``_mirror_weights``). Otherwise the company's mode
		(``discount_exempt_rows.discount_mode``) decides what happens to the exempt rows'
		share; ``plan_discount`` computes it, the same function a till's pre-check calls.
		Returns None when no row is exempt (or the mode lets them share the discount):
		upstream as is.

		The cross-rate move of ``MOVE_VAT`` keeps the gross reduction, which equals the
		discount only for a Grand Total discount on a selling document; elsewhere the mode
		moves within one tax treatment only (framework#395 C2, C3).

		Where the mode refuses the discount, see ``_discount_not_movable``.
		"""
		from erpnext.accounts.discount_exempt_rows import (
			DiscountRow,
			cross_rate_allowed,
			is_traced_return,
			order_discount_exemptions,
			plan_discount,
			return_original,
		)

		if not total_for_discount_amount:
			return None
		if is_traced_return(self.doc):
			original = return_original(self.doc)
			if not original or not original.has_exempt_row:
				return None  # a selling return of an invoice with no deposit: upstream (N1)
		mirror = getattr(self, "_mirror", None)
		if mirror is not None:
			return self._mirror_weights(mirror, total_for_discount_amount)
		exempt, mode = order_discount_exemptions(self.doc, self._items)
		if not exempt:
			return None

		rows = []
		for item in self._items:
			key, factor = self._tax_treatment(item)
			rows.append(DiscountRow(key, flt(self._discount_base(item)), id(item) in exempt, factor))
		plan = plan_discount(
			rows,
			flt(self.doc.discount_amount),
			total_for_discount_amount,
			mode,
			cross_rate=cross_rate_allowed(self.doc),
		)
		weights = (
			None
			if plan.weights is None
			else {id(item): weight for item, weight in zip(self._items, plan.weights, strict=True)}
		)
		if plan.refusal:
			return self._discount_not_movable(plan.refusal, exempt, weights)
		return weights

	def _return_mirror(self):
		"""The mirror of a credit note for a deposit invoice (``discount_exempt_rows.return_mirror``).

		None for every other return (upstream as is) and for a document that is not a return.
		A discount typed onto a credit note whose deposit invoice carried none is refused on
		a save (framework#395 N6): it would land on the deposits returned.
		"""
		from erpnext.accounts.discount_exempt_rows import (
			ReturnDiscountError,
			return_mirror,
			return_original,
		)

		original = return_original(self.doc)
		if not original or not original.has_exempt_row:
			return None
		if not flt(original.discount_amount):
			if self.doc.flags.is_consolidated and self.doc.get("is_pos"):
				# A consolidated POS credit note (POSInvoice.create_return_sales_invoice) is
				# made against the consolidated invoice, which carries no discount: the merge
				# folds each POS invoice's discount into its rows. The note's discount is the
				# POS sale's, not one typed onto a credit note (second-model review 3).
				pass
			elif flt(self.doc.discount_amount) and self.doc.get("is_pos"):
				self._log_return_discount_on_till()
			elif flt(self.doc.discount_amount) and self.doc.get("_action"):
				frappe.throw(
					_(
						"{0} had no discount, so its credit note cannot carry one: a discount here would come off the container deposits returned. Remove the discount."
					).format(self.doc.return_against),
					exc=ReturnDiscountError,
					title=_("Discount not applied"),
				)
			return None
		grand_total_basis = self.doc.apply_discount_on != "Net Total" and self.doc.get("taxes")
		return return_mirror(
			self.doc,
			self._items,
			(lambda row: self._tax_treatment(row)[1]) if grand_total_basis else (lambda row: 1.0),
			self.doc.precision("discount_amount"),
		)

	def _log_return_discount_on_till(self):
		"""A till credit note for an undiscounted deposit invoice carries a discount: a till
		return is never refused, so it books as upstream and is logged once, after the
		submit commits (framework#395 R5)."""
		from functools import partial

		from frappe.utils import fmt_money

		from erpnext.accounts.discount_exempt_rows import log_deposit_under_credit

		if self.doc.get("_action") != "submit" or self.doc.flags.get("deposit_under_credit_logged"):
			return
		self.doc.flags.deposit_under_credit_logged = True
		text = _(
			"{0} {1} (company {2}): a till credit note for {3}, which had no discount, carried a discount of {4}. It was booked as upstream ERPNext does, so the container deposits returned may carry part of it. What to do: check the deposits account against the deposits this credit note returned. PR-Foundry/framework#395."
		).format(
			self.doc.doctype,
			self.doc.name,
			self.doc.company,
			self.doc.return_against,
			fmt_money(self.doc.discount_amount, currency=self.doc.currency),
		)
		frappe.db.after_commit.add(partial(log_deposit_under_credit, self.doc.doctype, self.doc.name, text))

	def _settle_return_discount(self):
		"""Settle a mirrored credit note's discount on what its rows give back (framework#395 S1).

		The rows carry their own cumulative shares (``return_mirror``). Unless the note is
		the final one, its discount becomes what those rows take off, so ERPNext pins
		nothing to Round Off: under a Grand Total discount with taxes, the gross (the grand
		total before the discount less the taxes' total after it); under a Net Total
		discount, or with no taxes, the sum of the rows' shares, which is also what
		discount accounting books (re-review 4, T1). Never beyond what is left of the
		original's discount, never above 0. The final note keeps ``-D`` less the earlier
		notes, so the notes sum to exactly ``-D``; the cents tax rounding leaves between
		the notes' own totals and the original's land there, a known residual accepted
		against upstream (see ``return_mirror``). The rows' nets are already discounted,
		so recalculating keeps them.
		"""
		mirror = getattr(self, "_mirror", None)
		if mirror is None or mirror.final or not flt(self.doc.discount_amount):
			return
		precision = self.doc.precision("discount_amount")
		if self.doc.apply_discount_on == "Grand Total" and self.doc.get("taxes"):
			given = flt(self.grand_total_for_distributing_discount - self.doc.taxes[-1].total, precision)
		else:
			given = flt(sum(flt(item.distributed_discount_amount) for item in self._items), precision)
		# What the rows gave, held within what is left of the original's discount.
		settled = min(max(given, mirror.remaining), 0.0)
		if settled == flt(self.doc.discount_amount):
			return
		self.doc.discount_amount = settled
		self.doc.base_discount_amount = flt(
			settled * self.doc.conversion_rate, self.doc.precision("base_discount_amount")
		)
		if not settled:
			# Nothing given back (tax included in the price can back out more than a
			# share of a few cents): an undiscounted note, its rows undiscounted too, and
			# the next note gives the share back (framework#395 re-review 5, U2).
			self.discount_amount_applied = False
			for item in self._items:
				item.distributed_discount_amount = 0
		self._calculate()

	def _mirror_weights(self, mirror, total_for_discount_amount):
		"""Weights that give each credit-note row exactly its mirrored target (framework#395 I1)."""
		discount = flt(self.doc.discount_amount)
		if not discount:
			return {id(item): 0 for item in self._items}
		return {
			id(item): (
				mirror.targets[id(item)]
				* total_for_discount_amount
				/ (discount * flt(self._discount_base(item)))
				if flt(self._discount_base(item))
				else 0
			)
			for item in self._items
		}

	def _tax_treatment(self, item) -> tuple:
		"""``(key, gross factor)`` of ``item``'s taxes (framework#394, #395)."""
		from erpnext.accounts.discount_exempt_rows import tax_treatment

		item_tax_map = self._load_item_tax_rate(item.item_tax_rate)
		return tax_treatment(
			self.doc.get("taxes"), lambda tax: self._get_tax_rate(tax, item_tax_map), self.doc.doctype
		)

	def _discount_not_movable(self, reason, exempt, weights):
		"""Refuse the discount, or, where a refusal is impossible, book ``weights``.

		PR-Foundry fork patch (framework#394, #395). A refusal is impossible for a
		point-of-sale invoice (``is_pos``): the till has already taken the money, and
		refusing the booking strands a paid sale. There it is booked with ``weights`` (the
		same-tax move, or upstream's spread when even that is impossible) and, after the
		submit commits, an Error Log states what the deposits account is short (or, in
		``REFUSE`` mode, that a refused discount was taken). A till that knows the company's
		mode refuses before payment, so this is the residual. A return is never refused:
		its discount was the original's. Only a recalculation the document is stored with
		refuses (``_recalculation_is_booked``: a save or submit, or Update Items on a
		submitted order); a mapping or preview books ``weights`` and the save then refuses.
		"""
		from erpnext.accounts.discount_exempt_rows import BY_SETTING, NO_SAME_TAX, REFUSAL_ERRORS

		if reason == BY_SETTING:
			message = _(
				"This company does not allow an order discount on a document with container deposits. Remove the discount, or change Order discount on deposits on the Company."
			)
		elif reason == NO_SAME_TAX:
			message = _(
				"This discount cannot be kept off the deposit lines: no product on this document has the same tax as they do."
			)
		else:
			message = _("This discount is larger than the products it applies to.")

		if self.doc.get("is_pos"):
			self._unmovable_on_pos = (message, exempt, reason)
			return weights
		if self._recalculation_is_booked():
			frappe.throw(message, exc=REFUSAL_ERRORS[reason], title=_("Discount not applied"))
		return weights

	def _recalculation_is_booked(self) -> bool:
		"""Whether this recalculation is what the document will be stored with (framework#395).

		A save or submit (``_action``, as upstream's own discount check), or any
		recalculation of a submitted document: Desk's Update Items reloads a submitted order
		(no ``_action``), recalculates it, then saves it after submit, and that save does
		not recalculate (release review C1). A mapping or a preview of a draft is neither:
		it books nothing, and its own save refuses later.
		"""
		return bool(self.doc.get("_action")) or self.doc.docstatus == 1

	def _log_deposit_under_credit(self, message, exempt, reason):
		"""One Error Log per booked till sale the deposit rule could not keep whole.

		Decided at submit (a save logs nothing, and a submit that recalculates more than
		once registers one log); written after the commit, so a submit that fails later
		and is rolled back, or retried, writes nothing for it (framework#395 L2).

		- The deposit rows carry a share and the GL credits them net of it: the deposits
		  account is short, so the log says by how much and how to correct it.
		- With discount accounting, the GL credits the deposit rows in full and debits the
		  whole discount to the discount account: nothing is short, and no advice is given
		  (framework#395 C1).
		- In ``REFUSE`` mode a paid sale with an order discount is logged either way: the
		  discount was taken although the company refuses them (a stale till).
		"""
		from functools import partial

		from frappe.utils import fmt_money

		from erpnext.accounts.discount_exempt_rows import (
			BY_SETTING,
			REFUSED_DISCOUNT_TAKEN_LOG,
			deposit_under_credit_message,
			deposits_credited_in_full,
			log_deposit_under_credit,
		)

		if self.doc.get("_action") != "submit" or self.doc.flags.get("deposit_under_credit_logged"):
			return
		rows = [item for item in self._items if id(item) in exempt]
		short = flt(sum(flt(item.distributed_discount_amount) for item in rows))
		if short and not deposits_credited_in_full(self.doc):
			log = (None, deposit_under_credit_message(self.doc, rows, self._items, message))
		elif reason == BY_SETTING:
			log = (
				REFUSED_DISCOUNT_TAKEN_LOG,
				_(
					"{0} {1} (company {2}): a paid till sale carried an order discount of {3} although the Company's Order discount on deposits refuses order discounts beside container deposits. It was booked, and the deposits account is not short. Check that the till has its store settings up to date."
				).format(
					self.doc.doctype,
					self.doc.name,
					self.doc.company,
					fmt_money(self.doc.discount_amount, currency=self.doc.currency),
				),
			)
		else:
			return
		self.doc.flags.deposit_under_credit_logged = True
		title, text = log
		args = (self.doc.doctype, self.doc.name, text) + ((title,) if title else ())
		frappe.db.after_commit.add(partial(log_deposit_under_credit, *args))

	def _exempt_row_line_discounts(self):
		"""A deposit line takes no line discount of its own unless deposits share discounts.

		PR-Foundry fork patch (framework#395 M6). A line discount on a deposit row
		under-credits the deposits account exactly as an order discount share does, so
		every mode except ``SHARE`` keeps it off: a Desk or Shop save is refused; a paid
		till sale (``is_pos``) is booked and logged once, after the submit commits. Returns
		copy their original and are left alone, and so is a consolidated invoice.
		"""
		from functools import partial

		from frappe.utils import fmt_money

		from erpnext.accounts.discount_exempt_rows import (
			DEPOSIT_LINE_DISCOUNT_LOG,
			SELLING_DOCTYPES,
			SHARE,
			DepositLineDiscountError,
			discount_mode,
			exempt_item_codes,
			line_discount_credited_in_full,
			log_deposit_under_credit,
		)

		doc = self.doc
		# A consolidated invoice (POS closing) only sums POS invoices that were checked and
		# logged at their own submit; its rows keep their discount fields, so checking it
		# again would log the same Journal Entry twice (second-model review 1).
		# Only a point-of-sale one, and only by the server-set flag the POS Invoice Merge Log
		# and POSInvoice.create_return_sales_invoice raise: the ``is_consolidated`` field is
		# one any client can set (re-review R2; upstream 2a8c73991c, framework#403).
		consolidated = doc.flags.is_consolidated and doc.get("is_pos")
		if doc.doctype not in SELLING_DOCTYPES or doc.get("is_return") or consolidated:
			return
		discounted = [
			item
			for item in self._items
			if flt(item.get("discount_percentage")) or flt(item.get("discount_amount"))
		]
		if not discounted:
			return
		codes = exempt_item_codes(item.item_code for item in discounted)
		rows = [item for item in discounted if item.item_code in codes]
		if not rows or discount_mode(doc.get("company")) == SHARE:
			return
		names = ", ".join(sorted({item.item_code for item in rows}))
		if doc.get("is_pos"):
			if doc.get("_action") != "submit" or doc.flags.get("deposit_line_discount_logged"):
				return
			# Discount accounting credits a row's line discount back: not short (R1).
			rows = [item for item in rows if not line_discount_credited_in_full(doc, item)]
			if not rows:
				return
			names = ", ".join(sorted({item.item_code for item in rows}))
			doc.flags.deposit_line_discount_logged = True
			import erpnext

			# What the deposits' income lines were credited short: their net (VAT included in
			# the price is not income), and the Journal Entry in the company's currency, as
			# deposit_under_credit_message gives it (second-model review 2).
			short = flt(sum(self._line_discount_net(item) for item in rows), doc.precision("net_total"))
			company_currency = erpnext.get_company_currency(doc.company)
			base_amount = fmt_money(
				flt(short * flt(doc.get("conversion_rate") or 1), doc.precision("base_net_total")),
				currency=company_currency,
			)
			amount = fmt_money(short, currency=doc.currency)
			if doc.currency != company_currency:
				amount = f"{amount} ({base_amount} in {company_currency})"
			text = _(
				"{0} {1} (company {2}): the deposit line {3} was discounted on a paid till sale, so the deposits account is under-credited by {4}. What to do: post a Journal Entry crediting the deposits account {5} and debiting the account the products' income was booked to. PR-Foundry/framework#395."
			).format(doc.doctype, doc.name, doc.company, names, amount, base_amount)
			frappe.db.after_commit.add(
				partial(log_deposit_under_credit, doc.doctype, doc.name, text, DEPOSIT_LINE_DISCOUNT_LOG)
			)
			return
		if self._recalculation_is_booked():
			frappe.throw(
				_("A container deposit line can't take a discount: remove the discount from {0}.").format(
					names
				),
				exc=DepositLineDiscountError,
				title=_("Discount not applied"),
			)

	def _line_discount_net(self, item) -> float:
		"""The net a row's own line discount took off its income line (second-model review 2).

		The rate before the discount is the price list rate, else the rate plus the per-unit
		discount (a till row may carry no price list rate) (framework#395 N5). With tax
		included in the price, ERPNext's net is linear in the row's amount
		(``determine_exclusive_rate``: ``(amount - intercept) / (1 + slope)``), so the net
		before the discount is the row's unrounded net plus the gross discount over
		``1 + slope``, rounded as ERPNext rounds a row's net.
		"""
		gross = (
			(flt(item.price_list_rate) or flt(item.rate) + flt(item.discount_amount)) - flt(item.rate)
		) * flt(item.qty)
		unrounded = item.get("_unrounded_net_amount")
		if unrounded is None:
			return gross  # no tax included in the price: the net is the amount
		taxes = self.doc.get("taxes")
		item_tax_map = self._load_item_tax_rate(item.item_tax_rate)
		slope = 0
		for i, tax in enumerate(taxes):
			# As determine_exclusive_rate: a later row's fraction reads the earlier rows'.
			fraction, _intercept = self.get_current_tax_fraction(tax, item_tax_map, item)
			tax.tax_fraction_for_current_item = fraction
			tax.grand_total_fraction_for_current_item = (
				1 if i == 0 else taxes[i - 1].grand_total_fraction_for_current_item
			) + fraction
			slope += fraction
		before = flt(unrounded + gross / (1 + slope), item.precision("net_amount"))
		return before - flt(item.net_amount)

	def clear_distributed_discount(self):
		for item in self._items:
			item.distributed_discount_amount = 0

	def get_total_for_discount_amount(self):
		doc = self.doc
		if doc.apply_discount_on == "Net Total" or not doc.get("taxes"):
			return self.doc.net_total

		total_actual_tax = 0
		actual_taxes_dict = {}

		def update_actual_tax_dict(tax, tax_amount):
			nonlocal total_actual_tax

			if tax.get("add_deduct_tax") == "Deduct":
				tax_amount *= -1

			if tax.get("category") != "Valuation":
				total_actual_tax += tax_amount

			actual_taxes_dict[int(tax.idx)] = {
				"tax_amount": tax_amount,
				"cumulative_tax_amount": total_actual_tax,
			}

		for tax in doc.taxes:
			if tax.charge_type in ["Actual", "On Item Quantity"]:
				update_actual_tax_dict(tax, tax.tax_amount)
				continue

			# record every row: a Previous Row Total row can refer to any row whose
			# running total holds an actual charge
			base_row = None
			if tax.charge_type in ["On Previous Row Amount", "On Previous Row Total"]:
				base_row = actual_taxes_dict.get(cint(tax.row_id))

			if not base_row:
				update_actual_tax_dict(tax, 0)
				continue

			base_tax_amount = (
				base_row["tax_amount"]
				if tax.charge_type == "On Previous Row Amount"
				else base_row["cumulative_tax_amount"]
			)
			update_actual_tax_dict(tax, base_tax_amount * tax.rate / 100)

		return getattr(self, "grand_total_for_distributing_discount", doc.grand_total) - total_actual_tax

	def calculate_total_advance(self):
		if not self.doc.docstatus.is_cancelled():
			total_allocated_amount = sum(
				flt(adv.allocated_amount, adv.precision("allocated_amount"))
				for adv in self.doc.get("advances")
			)

			self.doc.total_advance = flt(total_allocated_amount, self.doc.precision("total_advance"))

			grand_total = self.doc.rounded_total or self.doc.grand_total

			if self.doc.party_account_currency == self.doc.currency:
				invoice_total = flt(
					grand_total - flt(self.doc.write_off_amount), self.doc.precision("grand_total")
				)
			else:
				base_write_off_amount = flt(
					flt(self.doc.write_off_amount) * self.doc.conversion_rate,
					self.doc.precision("base_write_off_amount"),
				)
				invoice_total = (
					flt(grand_total * self.doc.conversion_rate, self.doc.precision("base_grand_total"))
					- base_write_off_amount
				)

			if invoice_total > 0 and self.doc.total_advance > invoice_total:
				frappe.throw(
					_("Advance amount cannot be greater than {0} {1}").format(
						self.doc.party_account_currency, invoice_total
					)
				)

			if self.doc.get("write_off_outstanding_amount_automatically"):
				self.doc.write_off_amount = 0

			self.calculate_outstanding_amount()
			self.calculate_write_off_amount()

	def is_internal_invoice(self):
		"""
		Checks if its an internal transfer invoice
		and decides if to calculate any out standing amount or not
		"""

		if self.doc.doctype in ("Sales Invoice", "Purchase Invoice") and self.doc.is_internal_transfer():
			return True

		return False

	def calculate_outstanding_amount(self):
		# NOTE:
		# write_off_amount is only for POS Invoice
		# total_advance is only for non POS Invoice
		if self.doc.doctype == "Sales Invoice":
			self.calculate_paid_amount()

		if (
			self.doc.is_return
			and self.doc.return_against
			and not self.doc.update_outstanding_for_self
			and not self.doc.get("is_pos")
			or self.is_internal_invoice()
		):
			# Do not calculate the outstanding amount for a return invoice if 'update_outstanding_for_self' is not enabled.
			self.doc.outstanding_amount = 0
			return

		self.doc.round_floats_in(self.doc, ["grand_total", "total_advance", "write_off_amount"])
		self._set_in_company_currency(self.doc, ["write_off_amount"])

		if self.doc.doctype in ["Sales Invoice", "Purchase Invoice"]:
			grand_total = self.doc.rounded_total or self.doc.grand_total
			base_grand_total = self.doc.base_rounded_total or self.doc.base_grand_total

			if self.doc.party_account_currency == self.doc.currency:
				total_amount_to_pay = flt(
					grand_total - self.doc.total_advance - flt(self.doc.write_off_amount),
					self.doc.precision("grand_total"),
				)
			else:
				total_amount_to_pay = flt(
					flt(base_grand_total, self.doc.precision("base_grand_total"))
					- self.doc.total_advance
					- flt(self.doc.base_write_off_amount),
					self.doc.precision("base_grand_total"),
				)

			if (
				self.doc.doctype == "Sales Invoice"
				and self.doc.get("is_pos")
				and self.doc.get("is_return")
				and not self.doc.flags.is_consolidated
			):
				self.set_total_amount_to_default_mop()
				self.calculate_paid_amount()

			self.doc.round_floats_in(self.doc, ["paid_amount"])
			change_amount = 0

			if self.doc.doctype == "Sales Invoice" and not self.doc.get("is_return"):
				self.calculate_change_amount()
				change_amount = (
					self.doc.change_amount
					if self.doc.party_account_currency == self.doc.currency
					else self.doc.base_change_amount
				)

			paid_amount = (
				self.doc.paid_amount
				if self.doc.party_account_currency == self.doc.currency
				else self.doc.base_paid_amount
			)

			self.doc.outstanding_amount = flt(
				total_amount_to_pay - flt(paid_amount) + flt(change_amount),
				self.doc.precision("outstanding_amount"),
			)

			if (
				self.doc.doctype == "Sales Invoice"
				and self.doc.get("is_pos")
				and self.doc.get("pos_profile")
				and self.doc.flags.is_consolidated
			):
				write_off_limit = flt(
					frappe.db.get_value("POS Profile", self.doc.pos_profile, "write_off_limit")
				)
				if write_off_limit and abs(self.doc.outstanding_amount) <= write_off_limit:
					self.doc.write_off_outstanding_amount_automatically = 1

	def calculate_paid_amount(self):
		paid_amount = base_paid_amount = 0.0

		if self.doc.is_pos:
			for payment in self.doc.get("payments"):
				payment.amount = flt(payment.amount)
				payment.base_amount = payment.amount * flt(self.doc.conversion_rate)
				paid_amount += payment.amount
				base_paid_amount += payment.base_amount
		elif not self.doc.is_return:
			self.doc.set("payments", [])

		if self.doc.redeem_loyalty_points and self.doc.loyalty_amount:
			base_paid_amount += self.doc.loyalty_amount
			paid_amount += self.doc.loyalty_amount / flt(self.doc.conversion_rate)

		self.doc.paid_amount = flt(paid_amount, self.doc.precision("paid_amount"))
		self.doc.base_paid_amount = flt(base_paid_amount, self.doc.precision("base_paid_amount"))

	def calculate_change_amount(self):
		if self.doc.flags.keep_change_amount and any(d.type == "Cash" for d in self.doc.payments):
			return

		self.doc.change_amount = 0.0
		self.doc.base_change_amount = 0.0
		grand_total = self.doc.rounded_total or self.doc.grand_total
		base_grand_total = self.doc.base_rounded_total or self.doc.base_grand_total

		if (
			self.doc.doctype == "Sales Invoice"
			and self.doc.paid_amount > grand_total
			and not self.doc.is_return
			and any(d.type == "Cash" for d in self.doc.payments)
		):
			self.doc.change_amount = flt(
				self.doc.paid_amount - grand_total, self.doc.precision("change_amount")
			)

			self.doc.base_change_amount = flt(
				self.doc.base_paid_amount - base_grand_total, self.doc.precision("base_change_amount")
			)

	def calculate_write_off_amount(self):
		if self.doc.get("write_off_outstanding_amount_automatically"):
			self.doc.write_off_amount = flt(
				self.doc.outstanding_amount, self.doc.precision("write_off_amount")
			)
			self.doc.base_write_off_amount = flt(
				self.doc.write_off_amount * self.doc.conversion_rate,
				self.doc.precision("base_write_off_amount"),
			)

			self.calculate_outstanding_amount()

	def set_item_wise_tax_breakup(self):
		self.doc.other_charges_calculation = get_itemised_tax_breakup_html(self.doc)

	def set_total_amount_to_default_mop(self):
		# payment rows are in invoice currency; total_advance is in party account currency
		total_advance = self.doc.total_advance
		if self.doc.party_account_currency != self.doc.currency:
			total_advance = total_advance / flt(self.doc.conversion_rate)

		total_amount_to_pay = flt(
			(self.doc.rounded_total or self.doc.grand_total) - total_advance - flt(self.doc.write_off_amount),
			self.doc.precision("grand_total"),
		)
		total_paid_amount = sum(flt(payment.amount) for payment in self.doc.get("payments"))

		# both are negative on a return, so a positive gap means the payments refund more than the total
		pending_amount = flt(total_amount_to_pay - total_paid_amount, self.doc.precision("grand_total"))

		if pending_amount > 0:
			paid_rows = [payment for payment in self.doc.get("payments") if payment.amount]
			if self.doc.return_against and len(paid_rows) == 1:
				# refund through the only mode the invoice was paid with, as the desk form does
				paid_rows[0].amount = total_amount_to_pay
				return

			default_mode_of_payment = frappe.db.get_value(
				"POS Payment Method",
				{"parent": self.doc.pos_profile, "default": 1},
				["mode_of_payment"],
				as_dict=1,
			)

			if default_mode_of_payment:
				self.doc.payments = []
				self.doc.append(
					"payments",
					{
						"mode_of_payment": default_mode_of_payment.mode_of_payment,
						"amount": total_amount_to_pay,
						"default": 1,
					},
				)


def remove_discount(item):
	item.discount_percentage = 0.0
	item.discount_amount = 0.0


def remove_margin(item):
	item.margin_type = None
	item.margin_rate_or_amount = 0.0


def get_rate_with_margin(item, base_rate=None):
	if base_rate is None:
		base_rate = item.price_list_rate

	if not item.margin_type:
		return base_rate

	if item.margin_type == "Percentage":
		return flt(
			base_rate * (1 + (item.margin_rate_or_amount / 100.0)),
			item.precision("rate_with_margin"),
		)

	return flt(base_rate + item.margin_rate_or_amount, item.precision("rate_with_margin"))


def get_itemised_tax_breakup_html(doc):
	if not doc.taxes:
		return

	# get headers
	tax_accounts = []
	for tax in doc.taxes:
		if getattr(tax, "category", None) and tax.category == "Valuation":
			continue
		if tax.description not in tax_accounts:
			tax_accounts.append(tax.description)

	with temporary_flag("company", doc.company):
		headers = get_itemised_tax_breakup_header(doc.doctype + " Item", tax_accounts)
		itemised_tax_data = get_itemised_tax_breakup_data(doc)
		get_rounded_tax_amount(itemised_tax_data, doc.precision("tax_amount", "taxes"))
		update_itemised_tax_data(doc)

	return frappe.render_template(
		"templates/includes/itemised_tax_breakup.html",
		dict(
			headers=headers,
			itemised_tax_data=itemised_tax_data,
			tax_accounts=tax_accounts,
			doc=doc,
		),
	)


@frappe.whitelist()
def get_round_off_applicable_accounts(
	company: str, account_list: list | str, doc: str | dict | Document | None = None
):
	# required to set correct region
	with temporary_flag("company", company):
		return get_regional_round_off_accounts(company, account_list, doc)


@erpnext.allow_regional
def get_regional_round_off_accounts(company, account_list, doc=None):
	pass


@erpnext.allow_regional
def update_itemised_tax_data(doc):
	# Don't delete this method, used for localization
	pass


@erpnext.allow_regional
def get_itemised_tax_breakup_header(item_doctype, tax_accounts):
	return [_("Item"), _("Taxable Amount"), *tax_accounts]


@erpnext.allow_regional
def get_itemised_tax_breakup_data(doc):
	itemised_tax = get_itemised_tax(doc)
	itemised_tax_data = []
	for item_code, taxes in itemised_tax.items():
		taxable_amount = next(iter(taxes.values())).get("taxable_amount")
		itemised_tax_data.append(frappe._dict({"item": item_code, "taxable_amount": taxable_amount, **taxes}))

	return itemised_tax_data


def get_itemised_tax(doc, with_tax_account=False):
	itemised_tax = {}
	precision = doc.precision("tax_amount", "taxes")

	for row in doc.get("_item_wise_tax_details"):
		item = row.get("item")
		tax = row.get("tax")
		if not item or not tax:
			continue

		item_code = item.item_code or item.item_name
		if getattr(tax, "category", None) and tax.category == "Valuation":
			continue

		tax_info = itemised_tax.setdefault(item_code, frappe._dict()).setdefault(
			tax.description,
			frappe._dict(
				{
					"tax_amount": 0.0,
					"taxable_amount": 0.0,
					"tax_rate": row.rate,
				}
			),
		)

		tax_info.tax_amount += flt(row.amount, precision)
		conversion_rate = doc.conversion_rate or 1
		tax_info.taxable_amount += flt(row.taxable_amount / conversion_rate, precision)

		if with_tax_account:
			tax_info.tax_account = tax.account_head

	return itemised_tax


def get_rounded_tax_amount(itemised_tax, precision):
	# Rounding based on tax_amount precision
	for taxes in itemised_tax:
		for row in taxes.values():
			if isinstance(row, dict) and isinstance(row["tax_amount"], float):
				row["tax_amount"] = flt(row["tax_amount"], precision)


@frappe.whitelist()
def get_rounding_tax_settings():
	return frappe.get_single_value("Accounts Settings", "round_row_wise_tax")


def ignore_item_wise_tax_details(doc):
	"""Ignore item wise tax details if the doctype does not have item_wise_tax_details field."""
	if not doc.meta.get_field("item_wise_tax_details"):
		return True

	return False


def process_item_wise_tax_details(doc):
	if ignore_item_wise_tax_details(doc):
		return

	if not (doc.get("update_item_wise_tax_details") and doc.get("_item_wise_tax_details")):
		return

	docs = []
	for row in doc.get("_item_wise_tax_details"):
		tax_details = doc.append(
			"item_wise_tax_details",
			{
				**row,
				"docstatus": doc.docstatus,
				"item_row": row.item.name,
				"tax_row": row.tax.name,
			},
		)
		tax_details.set_new_name()
		docs.append(tax_details)

	bulk_insert("Item Wise Tax Detail", docs)
	doc.update_item_wise_tax_details = False


class init_landed_taxes_and_totals:
	def __init__(self, doc):
		self.doc = doc
		self.tax_field = "taxes" if self.doc.doctype == "Landed Cost Voucher" else "additional_costs"
		self.set_account_currency()
		self.set_exchange_rate()
		self.set_amounts_in_company_currency()

	def set_account_currency(self):
		company_currency = erpnext.get_company_currency(self.doc.company)
		for d in self.doc.get(self.tax_field):
			if not d.account_currency:
				account_currency = frappe.get_cached_value("Account", d.expense_account, "account_currency")
				d.account_currency = account_currency or company_currency

	def set_exchange_rate(self):
		company_currency = erpnext.get_company_currency(self.doc.company)
		for d in self.doc.get(self.tax_field):
			if d.account_currency == company_currency:
				d.exchange_rate = 1
			elif not d.exchange_rate:
				d.exchange_rate = get_exchange_rate(
					self.doc.posting_date,
					account=d.expense_account,
					account_currency=d.account_currency,
					company=self.doc.company,
				)

			if not d.exchange_rate:
				frappe.throw(_("Row {0}: Exchange Rate is mandatory").format(d.idx))

	def set_amounts_in_company_currency(self):
		for d in self.doc.get(self.tax_field):
			d.amount = flt(d.amount, d.precision("amount"))
			d.base_amount = flt(d.amount * flt(d.exchange_rate), d.precision("base_amount"))
