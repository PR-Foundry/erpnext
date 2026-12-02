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
  ``ignore_pricing_rule``, for that row only);
- takes no share of an order discount. ``calculate_taxes_and_totals`` moves the exempt
  rows' share onto the other rows with the same tax treatment, so each group's
  discounted net, every tax, the grand total and the rounding stay upstream's. (The
  per-row rounding loop may place a half-cent in a different group than upstream does,
  which can move a tax total by 0.01 at a half-cent boundary; the grand total stays
  upstream's and the cent goes to Round Off.) Where the move is impossible (no other
  row with that tax, or a discount larger than those rows), the save is refused with
  ``DiscountNotMovableError``. A point-of-sale invoice, already paid at the till, is
  spread as upstream and, at submit, logged under ``DEPOSIT_UNDER_CREDIT_LOG`` with the
  amount the deposits account is short;
- does not count towards a Transaction Pricing Rule's minimum quantity or amount.

A return (``is_return`` with ``return_against``) mirrors its original: a row is exempt
exactly when the original row it returns took no share of the original's discount, so
a credit note for an invoice booked before this patch reverses that invoice's own
allocation.

With no hook registered, or no exempt row on the document, nothing changes.
"""

import frappe
from frappe.utils import flt
from frappe.utils.caching import request_cache

HOOK = "erpnext_discount_exempt_items"

# The Error Log a paid till sale writes when its deposit share could not move: the
# morning check and an accountant search for this title.
DEPOSIT_UNDER_CREDIT_LOG = "Deposit under-credited by an order discount"


class DiscountNotMovableError(frappe.ValidationError):
	"""An order discount that cannot be kept off the exempt rows without changing a total."""


# The return row's link to the row it returns, per returnable doctype.
RETURN_SOURCE = {
	"Sales Invoice": ("sales_invoice_item", "Sales Invoice Item"),
	"POS Invoice": ("pos_invoice_item", "POS Invoice Item"),
	"Delivery Note": ("dn_detail", "Delivery Note Item"),
}


def exempt_item_codes(item_codes) -> set[str]:
	"""The item codes among ``item_codes`` that a registered app exempts."""
	return set(_exempt_item_codes(tuple(sorted({code for code in item_codes if code}))))


@request_cache
def _exempt_item_codes(codes: tuple) -> frozenset:
	# One call per distinct set of codes per request: every Pricing Rule evaluation
	# and every discounted document asks, and a provider may query.
	if not codes:
		return frozenset()
	exempt = set()
	for path in frappe.get_hooks(HOOK):
		exempt.update(frappe.get_attr(path)(list(codes)) or ())
	return frozenset(exempt.intersection(codes))


def is_exempt_item(item_code) -> bool:
	return bool(item_code) and item_code in exempt_item_codes([item_code])


def exempt_rows(doc, items) -> set[int]:
	"""``id()`` of the rows of ``items`` that take no share of ``doc``'s order discount."""
	mirrored = _mirrored_return_rows(doc, items)
	if mirrored is not None:
		return mirrored
	codes = exempt_item_codes(item.item_code for item in items)
	return {id(item) for item in items if item.item_code in codes}


def _mirrored_return_rows(doc, items) -> set[int] | None:
	"""For a return: the rows whose original took no share of the original's discount.

	None when ``doc`` is not a return against a document this module can trace.
	Rows not linked to an original row fall back to the hook.
	"""
	link = RETURN_SOURCE.get(doc.doctype)
	if not (doc.get("is_return") and doc.get("return_against") and link):
		return None
	field, child_doctype = link
	source_names = [item.get(field) for item in items if item.get(field)]
	if not source_names:
		return None
	source_discounted = bool(flt(frappe.db.get_value(doc.doctype, doc.return_against, "discount_amount")))
	took_no_share = (
		set(
			frappe.get_all(
				child_doctype,
				filters={"name": ["in", source_names], "distributed_discount_amount": 0},
				pluck="name",
			)
		)
		if source_discounted
		else set()
	)
	unlinked = [item for item in items if not item.get(field)]
	hook_codes = exempt_item_codes(item.item_code for item in unlinked)
	return {
		id(item)
		for item in items
		if (item.get(field) in took_no_share) or (not item.get(field) and item.item_code in hook_codes)
	}


def non_exempt_qty_and_total(doc) -> tuple[float, float]:
	"""``(total_qty, total)`` of ``doc`` without its exempt rows, for Transaction Pricing Rules.

	A deposit is not a purchase: it must not lift an order over a rule's minimum.
	"""
	items = doc.get("items") or []
	codes = exempt_item_codes(item.item_code for item in items)
	if not codes:
		return doc.total_qty, doc.total
	kept = [item for item in items if item.item_code not in codes]
	return sum(flt(item.qty) for item in kept), sum(flt(item.amount) for item in kept)
