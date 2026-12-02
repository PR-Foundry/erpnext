"""Rows an app takes out of ERPNext's discounting: no Pricing Rules, no share of an order discount.

PR-Foundry fork patch (PR-Foundry/framework#394). Upstream applies a document's Pricing
Rules and its order discount (``discount_amount`` / ``additional_discount_percentage``)
to every row, with no way to exclude one. A returnable container deposit is a liability
the customer gets back in full, not revenue: a coupon or Pricing Rule that reduced the
deposit row under-credited the deposit account while the later refund paid the full
amount.

An app registers the items it needs exempt in its ``hooks.py``:

        erpnext_discount_exempt_items = ["my_app.module.exempt_items"]

The function receives a list of item codes and returns those among them that are
exempt (any iterable). A row whose item is exempt:

- gets no Pricing Rule (``get_pricing_rule_for_item`` treats it as if the document set
  ``ignore_pricing_rule``, for that row only), and
- takes no share when an order discount (``discount_amount``, or the amount
  ``additional_discount_percentage`` gives) is spread across rows: the other rows carry
  it. The discount amount itself is computed exactly as upstream, so no total changes;
  only where it lands. If the other rows cannot carry it without going below zero,
  it is spread as upstream.

Every other row is priced exactly as upstream. With no hook registered, or no exempt
row on the document, nothing changes.
"""

import frappe

HOOK = "erpnext_discount_exempt_items"


def exempt_item_codes(item_codes) -> set[str]:
	"""The item codes among ``item_codes`` that a registered app exempts."""
	codes = sorted({code for code in item_codes if code})
	if not codes:
		return set()
	exempt = set()
	for path in frappe.get_hooks(HOOK):
		exempt.update(frappe.get_attr(path)(list(codes)) or ())
	return exempt.intersection(codes)


def is_exempt_item(item_code) -> bool:
	return bool(item_code) and item_code in exempt_item_codes([item_code])
