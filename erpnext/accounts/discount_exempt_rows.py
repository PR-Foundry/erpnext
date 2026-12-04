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
  ``DiscountNotMovableError`` (a subclass per ``reason``). A point-of-sale invoice,
  already paid at the till, is spread as upstream and, once its submit has committed,
  logged once under ``DEPOSIT_UNDER_CREDIT_LOG`` with the amount the deposits account
  is short and the Journal Entry that corrects it (a till that knows the company's mode
  refuses such a discount before payment, so this is the residual). With discount
  accounting on, the GL credits the deposit row in full and nothing is logged;
- takes no line discount of its own, in every mode except ``SHARE``: a Desk or Shop save
  is refused (``DepositLineDiscountError``); a paid till sale is booked and logged
  (``DEPOSIT_LINE_DISCOUNT_LOG``);
- does not count towards a Transaction Pricing Rule's minimum quantity or amount.

How an order discount treats exempt rows is a per-company choice (PR-Foundry/framework#395),
read through a second hook, since VAT rules for deposits differ per client:

        erpnext_discount_exempt_mode = ["my_app.module.discount_mode"]

The function receives a Company name and returns one of ``MODES``. With no answer, the
mode is ``SAME_TAX`` (the framework#394 behaviour):

- ``SAME_TAX``: the exempt rows' share moves only onto rows with the same tax treatment;
  where it cannot, a save is refused and a paid till sale is spread as upstream and logged.
- ``MOVE_VAT``: as ``SAME_TAX``, and a share that has no same-tax row to go to moves onto
  the other rows of any tax rate, weighted so the grand total stays upstream's. Net total
  and VAT move between rates; only for a client whose accountant agrees. Only for a
  Grand Total discount on a selling document (``cross_rate_allowed``); otherwise as
  ``SAME_TAX``. With only rows of one rate left to carry the share, the taxes' total can
  miss the grand total by one smallest unit (a cent of net moves gross by 0.01 or 0.02),
  which goes to Round Off as any rounding difference does.
- ``SHARE``: exempt rows take their upstream share of an order discount (they still get no
  Pricing Rule). Nothing is refused or logged.
- ``REFUSE``: a save carrying an order discount and an exempt row is refused. A paid till
  sale cannot be refused, so it is booked as ``SAME_TAX`` and logged once
  (``REFUSED_DISCOUNT_TAKEN_LOG`` when nothing is short).

A return (``is_return`` with ``return_against``) of an invoice with no registered exempt row
is left exactly to upstream. A credit note for a deposit invoice with a discount, traced row
by row, reverses it as booked whatever the mode is now and is never refused
(``return_mirror``): its discount is the original's scaled to the share returned (exactly
``-D`` on a full return), each row taking its original row's share pro rata to the quantity
returned. One with an untraced row exempts the rows whose original took no share and moves as
``MOVE_VAT``; where even that cannot keep the deposits whole, a save is refused and a till
return booked and logged, as a sale is. A discount typed onto a credit note for a deposit
invoice that carried none is refused (``ReturnDiscountError``).

With no hook registered, or no exempt row on the document, nothing changes.
"""

from typing import NamedTuple

import frappe
from frappe import _
from frappe.utils import flt
from frappe.utils.caching import request_cache

HOOK = "erpnext_discount_exempt_items"
MODE_HOOK = "erpnext_discount_exempt_mode"

# PR-Foundry/framework#395: how an order discount treats exempt rows, per company.
SAME_TAX = "same_tax"
MOVE_VAT = "move_vat"
SHARE = "share"
REFUSE = "refuse"
MODES = (SAME_TAX, MOVE_VAT, SHARE, REFUSE)

# Why a plan refuses an order discount (``DiscountPlan.refusal``).
NO_SAME_TAX = "no_same_tax"
LARGER = "larger"
BY_SETTING = "setting"

# The Error Log a paid till sale writes when its deposit share could not move: the
# morning check and an accountant search for this title.
DEPOSIT_UNDER_CREDIT_LOG = "Deposit under-credited by an order discount"
# framework#395: a paid till sale whose deposit line itself was discounted, and one that
# carried an order discount the company refuses (a stale till), each logged once.
DEPOSIT_LINE_DISCOUNT_LOG = "Deposit line discounted on a till sale"
REFUSED_DISCOUNT_TAKEN_LOG = "Order discount taken although the company refuses them"

SELLING_DOCTYPES = ("Quotation", "Sales Order", "Delivery Note", "Sales Invoice", "POS Invoice")
# Where ERPNext applies a tax row's Deduct sign (get_tax_amount_if_for_valuation_or_deduction).
BUYING_DOCTYPES = ("Purchase Order", "Purchase Invoice", "Purchase Receipt", "Supplier Quotation")


class DiscountNotMovableError(frappe.ValidationError):
	"""An order discount that cannot be kept off the exempt rows without changing a total.

	``reason`` names why (``NO_SAME_TAX``, ``LARGER``, ``BY_SETTING``), so callers decide on
	the code rather than on the (translatable) message.
	"""

	reason: str | None = None


class NoSameTaxError(DiscountNotMovableError):
	reason = NO_SAME_TAX


class DiscountTooLargeError(DiscountNotMovableError):
	reason = LARGER


class DiscountRefusedBySettingError(DiscountNotMovableError):
	reason = BY_SETTING


REFUSAL_ERRORS = {
	NO_SAME_TAX: NoSameTaxError,
	LARGER: DiscountTooLargeError,
	BY_SETTING: DiscountRefusedBySettingError,
}


class DepositLineDiscountError(frappe.ValidationError):
	"""A discount on an exempt (deposit) row itself, which the company's mode does not allow."""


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


def is_traced_return(doc) -> bool:
	return bool(doc.get("is_return") and doc.get("return_against") and RETURN_SOURCE.get(doc.doctype))


def order_discount_exemptions(doc, items) -> tuple[set[int], str]:
	"""``(id() of the exempt rows, mode)`` for spreading ``doc``'s order discount (framework#395).

	A return whose rows cannot all be traced (see ``return_mirror``) exempts the rows whose
	original took no share and is planned as ``MOVE_VAT`` whatever the mode now says (a
	return copies its original's composition, so the move reproduces the original
	allocation). Otherwise, under ``SHARE`` nothing is exempt from the order discount.
	"""
	mode = discount_mode(doc.get("company"))
	mirrored = _mirrored_return_rows(doc, items)
	if mirrored is not None:
		return mirrored, MOVE_VAT
	if mode == SHARE:
		return set(), mode
	codes = exempt_item_codes(item.item_code for item in items)
	return {id(item) for item in items if item.item_code in codes}, mode


class ReturnDiscountError(frappe.ValidationError):
	"""A discount typed onto a credit note whose deposit invoice carried none."""


class ReturnMirror(NamedTuple):
	"""How a traced credit note gives back its invoice's discount (framework#395 I1, N1, S1).

	``targets`` is each row's net share of it, in cents, keyed by ``id()`` of the row.
	``discount`` is what is left of the original's discount (``remaining``), or 0 for a
	note that adds no share; unless the note is ``final`` (it completes every row that
	carried a share) the controller settles it on the gross the rows actually give back,
	never beyond ``remaining`` and never above 0.
	"""

	discount: float
	targets: dict
	final: bool = False
	remaining: float = 0.0


def return_original(doc) -> frappe._dict | None:
	"""The original of a traced return, with whether it carries a registered exempt row.

	None when ``doc`` is not a return this module can trace. Request-cached per original.
	"""
	if not is_traced_return(doc):
		return None
	return _return_original(doc.doctype, doc.return_against)


@request_cache
def _return_original(doctype: str, name: str) -> frappe._dict | None:
	_field, child_doctype = RETURN_SOURCE[doctype]
	original = frappe.db.get_value(doctype, name, ["discount_amount", "apply_discount_on"], as_dict=True)
	if not original:
		return None
	rows = frappe.get_all(
		child_doctype,
		filters={"parent": name, "parenttype": doctype},
		fields=["name", "item_code", "qty", "distributed_discount_amount", "item_tax_rate", "net_amount"],
	)
	original.rows = {row.name: row for row in rows}
	original.has_exempt_row = bool(exempt_item_codes(row.item_code for row in rows))
	return original


def return_mirror(doc, items, factor_of, precision: int) -> ReturnMirror | None:
	"""The mirror for a credit note traced to an invoice with a deposit and a discount.

	framework#395 N1, R1-R3, re-review 3 S1-S5. Only then: every other return is left
	exactly to upstream.

	- **Each row on its own, cumulatively, in net** (S1). A row's target is
	  ``flt(its original share x its cumulative returned qty / its original qty)`` less
	  what earlier submitted notes (and earlier rows of this note on the same original
	  row) gave back. A fully returned row lands exactly on its original share, whatever
	  the split and whatever the other rows' tax rates. There is no cross-row remainder.
	- **The note's discount follows from its rows.** A note that adds no share (a deposit
	  alone, say) carries exactly 0 (S2). The note that completes every share-bearing row
	  (``final``) takes what is left, ``-D`` less the earlier notes, so the notes sum to
	  exactly ``-D``. Every other note is settled by the controller on the gross its rows
	  actually give back (``_settle_return_discount``), so nothing reaches Round Off;
	  until then it carries the gross of its rows' targets, held within what is left: that
	  lets ERPNext place the rows' targets (it places row shares through a nonzero
	  discount) without upstream's cap judging the whole remainder (release review I1).
	  The cents tax rounding leaves
	  between the notes' own totals and the original's therefore land on the final note
	  (at most two per earlier note): the rows win, the total stays exact. No gross
	  fraction ``D x F`` is needed, so none can drift a cent (S2).
	- **Known residual, accepted** (re-review 4): that final-note Round Off, and a row a
	  cent short when a discount of a few cents runs out early (below). Against upstream
	  on the same basket and split it is equal or better in distribution (the same
	  maximum, a lower mean), and far better than what upstream really does with an
	  amount discount: every credit note copies the whole ``-D``.
	- **Never beyond what is left, never positive.** ``remaining`` is
	  ``-D - (the earlier notes' discounts)``. With nothing left (an earlier note, say
	  one made before this code, already took the whole discount, S5) the note takes
	  none, and its rows none either: ERPNext places row shares only through a nonzero
	  discount. With a discount of a few cents, tax rounding can make a note's rows give
	  back more than is left: the note is held at what is left (the cent reaches Round
	  Off), and a later note finds nothing left, so a row can end a cent off its share.
	- **Only traced rows carry discount** (R3): a row not linked to an original row takes
	  none. With no traced row at all, there is nothing to mirror (None: the caller plans
	  the copied discount, and refuses or logs where it cannot be placed).
	- **Net-based taxes only** (R2): with a tax row whose basis is not "On Net Total" (a
	  compounding levy) a row's gross factor is unknown, so None (the exemption plan).
	- **Submitted notes only.** A draft's figures are recomputed when it is submitted.
	  Saving or submitting locks the original (S4), so two notes submitted together do
	  not both read themselves as the first.
	"""
	original = return_original(doc)
	if not original or not original.has_exempt_row or not flt(original.discount_amount):
		return None
	field, child_doctype = RETURN_SOURCE[doc.doctype]
	linked = [item for item in items if item.get(field) in original.rows]
	if not linked:
		return None
	factors = {row.name: factor_of(row) for row in original.rows.values()}
	if any(factor is None for factor in factors.values()):
		return None

	earlier = earlier_returns(doc, field, child_doctype)
	zero = {id(item): 0.0 for item in items}

	def share_at(source, qty):
		return flt(source.distributed_discount_amount) * qty / flt(source.qty) if flt(source.qty) else 0.0

	cumulative_qty = dict(earlier.qty)
	for item in linked:
		name = item.get(field)
		cumulative_qty[name] = cumulative_qty.get(name, 0.0) + flt(item.qty)
	if not any(flt(row.distributed_discount_amount) for row in original.rows.values()):
		return None
	final = all(
		abs(flt(cumulative_qty.get(row.name, 0.0))) >= abs(flt(row.qty))
		for row in original.rows.values()
		if flt(row.distributed_discount_amount)
	)
	remaining = flt(-flt(original.discount_amount) - earlier.discount, precision)
	if remaining >= 0:
		return ReturnMirror(0.0, zero, final, remaining)

	# Each row: its cumulative share (rounded once) less what earlier notes, and earlier
	# rows of this note on the same original row, already gave back.
	targets = dict(zero)
	running_qty = dict(earlier.qty)
	running_share = dict(earlier.share)
	for item in linked:
		name = item.get(field)
		running_qty[name] = running_qty.get(name, 0.0) + flt(item.qty)
		cumulative = flt(share_at(original.rows[name], running_qty[name]), precision)
		targets[id(item)] = flt(cumulative - running_share.get(name, 0.0), precision)
		running_share[name] = running_share.get(name, 0.0) + targets[id(item)]
	if not any(targets.values()):
		# S2: a note that adds no share (a deposit alone, say) gives back exactly 0. The
		# final note still takes what is left, so the notes sum to exactly -D (its rows
		# then carry none of it: the cent reaches Round Off).
		return ReturnMirror(remaining if final else 0.0, zero, final, remaining)
	if final:
		return ReturnMirror(remaining, targets, final, remaining)
	# A note that is not final carries, until it is settled, the gross its rows' targets
	# take off: its own share, never the whole of what is left. Upstream's check that a
	# discount "cannot exceed the total before such discount" judges this figure, so the
	# whole remainder refused every return worth less than it, a cheap item returned from
	# a discounted invoice (framework#395 release review I1). The rows land on their
	# targets whatever the figure (``_mirror_weights``).
	share = flt(sum(targets[id(item)] * factors[item.get(field)] for item in linked), precision)
	return ReturnMirror(min(max(share or remaining, remaining), 0.0), targets, final, remaining)


def earlier_returns(doc, field: str, child_doctype: str) -> frappe._dict:
	"""What the submitted credit notes against ``doc``'s original already gave back:
	``discount`` (their sum), and per original row ``qty`` and ``share``.

	A save or submit first locks the original's row (S4), as pos refunds do (pos#1061).
	"""
	if doc.get("_action") in ("save", "submit"):
		frappe.db.get_value(doc.doctype, doc.return_against, "name", for_update=True)
	notes = frappe.get_all(
		doc.doctype,
		filters={
			"return_against": doc.return_against,
			"is_return": 1,
			"docstatus": 1,
			"name": ["!=", doc.name or ""],
		},
		fields=["name", "discount_amount"],
	)
	earlier = frappe._dict(discount=0.0, qty={}, share={})
	if not notes:
		return earlier
	earlier.discount = sum(flt(note.discount_amount) for note in notes)
	for row in frappe.get_all(
		child_doctype,
		filters={"parent": ["in", [note.name for note in notes]], "parenttype": doc.doctype},
		fields=[field, "qty", "distributed_discount_amount"],
	):
		source = row.get(field)
		earlier.qty[source] = earlier.qty.get(source, 0.0) + flt(row.qty)
		earlier.share[source] = earlier.share.get(source, 0.0) + flt(row.distributed_discount_amount)
	return earlier


def cross_rate_allowed(doc) -> bool:
	"""Whether ``MOVE_VAT`` may move a share across tax rates on ``doc`` (framework#395 C2, C3).

	The move keeps the gross reduction equal to upstream's. That is the discount itself
	only when the discount is taken off the Grand Total; on a Net Total discount the rows'
	discount would no longer add up to it, and the GL would not balance. And mode 2 is a
	choice about VAT on sales: a buying document always moves within one tax treatment.
	"""
	return (
		doc.doctype in SELLING_DOCTYPES and (doc.get("apply_discount_on") or "Grand Total") == "Grand Total"
	)


def deposits_credited_in_full(doc) -> bool:
	"""Whether the GL credits each row its undiscounted amount (discount accounting).

	The same condition ``TaxService.get_amount_and_base_amount`` books on: with discount
	accounting on, an order discount and an additional discount account, each income row
	is credited ``net + distributed`` and the whole discount is debited to the discount
	account, so a deposit row that carried a share is not short (framework#395 C1).
	"""
	return bool(
		_discount_accounting(doc) and doc.get("discount_amount") and doc.get("additional_discount_account")
	)


def line_discount_credited_in_full(doc, item) -> bool:
	"""Whether the GL credits ``item``'s own line discount back to its income account.

	The same condition ``SalesInvoiceGLComposer`` books an item discount on
	(``_append_item_discount_gl_entries``): with discount accounting on, a row with a line
	discount and a discount account has its income account credited the discount and the
	discount account debited, so a deposit row's line discount leaves the deposits account
	whole (framework#395 re-review R1).
	"""
	return bool(
		_discount_accounting(doc) and flt(item.get("discount_amount")) and item.get("discount_account")
	)


def _discount_accounting(doc) -> bool:
	"""Selling Settings' discount accounting, as the invoice caches it."""
	enabled = getattr(doc, "enable_discount_accounting", None)
	if enabled is None:
		enabled = frappe.get_single_value("Selling Settings", "enable_discount_accounting")
	return bool(enabled)


def deposit_under_credit_message(doc, exempt_rows, items, reason: str) -> str:
	"""What an accountant needs to correct a till sale whose deposits carried a discount share.

	The amount is given in the document's currency and, when it differs, the company's (a
	Journal Entry posts in company currency). The accounts are named: the deposit rows'
	income account is credited too little; what was credited instead is the additional
	discount account when discount accounting is on, else the products' income account,
	where ERPNext books a spread order discount. A credit note works the other way round
	(framework#395 L1).
	"""
	from frappe.utils import fmt_money

	import erpnext

	short = sum(flt(row.distributed_discount_amount) for row in exempt_rows)
	company_currency = erpnext.get_company_currency(doc.company)
	base_short = flt(abs(short) * flt(doc.get("conversion_rate") or 1), doc.precision("base_net_total"))
	amount = fmt_money(abs(short), currency=doc.currency)
	base_amount = fmt_money(base_short, currency=company_currency)
	if doc.currency != company_currency:
		amount = f"{amount} ({base_amount} in {company_currency})"

	exempt_ids = {id(row) for row in exempt_rows}
	deposit_accounts = ", ".join(sorted({row.income_account for row in exempt_rows if row.income_account}))
	deposit_accounts = deposit_accounts or _("the deposits account")
	# Without discount accounting ERPNext books a spread order discount inside each row's
	# income line; with it, nothing is short and no log is written (deposits_credited_in_full).
	product_accounts = ", ".join(
		sorted({row.income_account for row in items if id(row) not in exempt_ids and row.income_account})
	)
	other = (
		_("the products' income account {0}").format(product_accounts)
		if product_accounts
		else _("the account the products' income was booked to")
	)

	head = f"{doc.doctype} {doc.name} (company {doc.company}, {doc.get('posting_date')}): "
	booked = _(
		"The order discount of {0} was booked as upstream ERPNext does, so the deposit lines carry part of it."
	).format(fmt_money(doc.discount_amount, currency=doc.currency))
	if short < 0:
		# A credit note: its deposit rows took a (negative) share, so the deposits account
		# is debited less than the deposits it gives back.
		state = _(
			"the deposits account is over-stated by {0}: this credit note debits it less than the deposits it returns."
		).format(amount)
		todo = _("post a Journal Entry debiting {0} {1} and crediting {2} {1}").format(
			deposit_accounts, base_amount, other
		)
	else:
		state = _("the deposits account is under-credited by {0}.").format(amount)
		todo = _("post a Journal Entry crediting {0} {1} and debiting {2} {1}").format(
			deposit_accounts, base_amount, other
		)
	return (
		f"{head}{state} {reason} {booked}\n\n"
		+ _(
			"What to do: {0}. To stop it recurring, give the deposit item the same tax as the products, or choose another Order discount on deposits on the Company."
		).format(todo)
		+ " PR-Foundry/framework#394, #395."
	)


def log_deposit_under_credit(
	doctype: str, name: str, message: str, title: str = DEPOSIT_UNDER_CREDIT_LOG
) -> None:
	"""Write a till sale's deposit log, once per document and title (framework#395 L2).

	Runs after the submit commits. A submit undone later by a savepoint rollback leaves
	nothing booked, and a pos retry of a sale already logged finds the log: neither writes.
	The existing-log check is check-then-insert: two workers committing the same document
	at once could both write. pos books a sale once (its idempotent ledger), so the worst
	case is a duplicate log, never a wrong figure.
	"""
	if frappe.db.get_value(doctype, name, "docstatus") != 1:
		return
	if frappe.get_all(
		"Error Log",
		filters={
			"method": title,
			"reference_doctype": doctype,
			"reference_name": name,
		},
		limit=1,
		pluck="name",
	):
		return
	frappe.log_error(
		title=title,
		message=message,
		reference_doctype=doctype,
		reference_name=name,
	)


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
	# A Quotation's alternative rows are not part of its total (upstream's filter_rows), so
	# they do not count towards the minimum either (second-model review 4).
	kept = [item for item in items if item.item_code not in codes and not item.get("is_alternative")]
	return sum(flt(item.qty) for item in kept), sum(flt(item.amount) for item in kept)


def discount_mode(company: str | None) -> str:
	"""The company's order-discount mode for exempt rows (framework#395); ``SAME_TAX`` by default.

	An answer outside ``MODES`` falls back to ``SAME_TAX``, the mode that never under-credits
	silently on Desk.
	"""
	return _discount_mode(company or "")


@request_cache
def _discount_mode(company: str) -> str:
	for path in frappe.get_hooks(MODE_HOOK):
		mode = frappe.get_attr(path)(company)
		if mode:
			return mode if mode in MODES else SAME_TAX
	return SAME_TAX


def tax_treatment(taxes, rate_for, doctype: str | None = None) -> tuple[tuple, float | None]:
	"""A row's tax treatment: ``(key, gross factor)`` (framework#394, #395).

	``key`` is the rate each net-based tax row applies to the row; rows with equal keys are
	taxed alike, so a discount can move between them without changing any tax. ``Actual``
	and ``On Item Quantity`` rows are left out: neither depends on a row's net.

	``factor`` is what one unit of the row's net adds to the grand total (1 + its rates),
	used to move a share across tax rates without changing the grand total. None when a
	net-based tax row is not ``On Net Total`` (a compounding row makes the factor depend
	on other rows), so no move across rates is attempted.

	``rate_for(tax)`` returns the rate the tax row applies to this row. As ERPNext's
	``get_tax_amount_if_for_valuation_or_deduction``: a ``Valuation`` row adds nothing to
	the total, so it is left out; ``Deduct`` subtracts only on a buying ``doctype``.
	"""
	from erpnext.stock.get_item_details import NOT_APPLICABLE_TAX

	key = []
	factor = 1.0
	linear = True
	for tax in taxes or []:
		if tax.get("charge_type") in ("Actual", "On Item Quantity") or tax.get("category") == "Valuation":
			continue
		rate = rate_for(tax)
		key.append((tax.get("idx"), rate))
		if tax.get("charge_type") != "On Net Total":
			linear = False
			continue
		if rate != NOT_APPLICABLE_TAX:
			sign = -1 if doctype in BUYING_DOCTYPES and tax.get("add_deduct_tax") == "Deduct" else 1
			factor += sign * flt(rate) / 100
	return tuple(key), (factor if linear else None)


class DiscountRow(NamedTuple):
	key: tuple
	net: float
	exempt: bool
	factor: float | None


class DiscountPlan(NamedTuple):
	"""How an order discount is spread: per-row ``weights`` on upstream's share (None:
	upstream as is) and the ``refusal`` reason, if the mode refuses this discount.

	When ``refusal`` is set and refusing is impossible (a paid till sale), ``weights`` is
	the booking to use instead.
	"""

	weights: list[float] | None
	refusal: str | None


def plan_discount(
	rows: list[DiscountRow], discount: float, total: float, mode: str, *, cross_rate: bool = True
) -> DiscountPlan:
	"""Spread an order discount ``discount`` over ``rows`` without the exempt ones (pure).

	PR-Foundry fork patch (framework#394, #395). Upstream gives row i the share
	``discount * net_i / total``; the plan returns a multiplier per row on that share.
	Within a tax treatment the exempt rows' share moves onto the treatment's other rows,
	so each treatment's discounted net, every tax and the grand total stay upstream's.
	Under ``MOVE_VAT`` a share with nowhere to go in its own treatment moves onto every
	other row, weighted by gross so the grand total stays upstream's. Used by
	``calculate_taxes_and_totals`` and by a till's pre-check, so both decide alike.

	``cross_rate`` False keeps ``MOVE_VAT`` to the same-tax move (framework#395 C2/C3): the
	cross-rate move keeps the gross reduction, which is the discount only for a Grand Total
	discount on a selling document.
	"""
	if not discount or not total or not any(row.exempt for row in rows) or mode == SHARE:
		return DiscountPlan(None, None)
	same_tax = _plan(rows, discount, total, allow_cross_rate=mode == MOVE_VAT and cross_rate)
	if mode == REFUSE:
		return DiscountPlan(same_tax.weights, BY_SETTING)
	return same_tax


def _plan(rows, discount, total, allow_cross_rate) -> DiscountPlan:
	groups = {}
	for i, row in enumerate(rows):
		groups.setdefault(row.key, []).append(i)

	weights = [1.0] * len(rows)
	orphans = []
	for members in groups.values():
		exempt = [i for i in members if rows[i].exempt]
		if not exempt:
			continue
		carriers = [i for i in members if not rows[i].exempt]
		group_net = sum(flt(rows[i].net) for i in members)
		carried_net = sum(flt(rows[i].net) for i in carriers)
		group_discount = flt(discount) * group_net / total
		for i in exempt:
			weights[i] = 0.0
		if carried_net and carried_net * group_net >= 0 and abs(group_discount) <= abs(carried_net):
			for i in carriers:
				weights[i] = group_net / carried_net
			continue
		if not allow_cross_rate:
			reason = NO_SAME_TAX if not carriers and len(groups) > 1 else LARGER
			return DiscountPlan(None, reason)
		orphans.extend(exempt)

	if orphans:
		carriers = [i for i, row in enumerate(rows) if not row.exempt]
		if not carriers:
			return DiscountPlan(None, LARGER)
		if any(rows[i].factor is None for i in orphans + carriers):
			return DiscountPlan(None, NO_SAME_TAX)
		moved = sum(flt(rows[i].net) * rows[i].factor for i in orphans)
		carried = sum(flt(rows[i].net) * rows[i].factor for i in carriers)
		if not carried:
			return DiscountPlan(None, LARGER)
		# The same multiplier on every carrier keeps the gross reduction, so the grand
		# total, exactly upstream's: sum(net_c * f_c) * delta == sum(net_o * f_o).
		delta = moved / carried
		for i in carriers:
			weights[i] += delta
			if weights[i] < 0 or abs(flt(discount) * weights[i] / total) > 1:
				return DiscountPlan(None, LARGER)
	return DiscountPlan(weights, None)
