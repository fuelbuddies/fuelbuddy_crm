# Copyright (c) 2026, Fuelbuddy and contributors
# For license information, please see license.txt

"""Deal discount on Delivery Notes (IDEV-3615).

Each Delivery Note line on a Sales Order carries the price its monthly invoice will bill for it:
the Force Majeure rate on a Force Majeure day (same resolver and precedence as the invoice), else
the deal off the SO line's CURRENT list price, priced by the invoice engine itself
(``auto_invoicing._apply_quotation_discount``) with the month end as the invoice date, else the SO
line's own pricing. A Slab deal takes its tier from the SO line's month-to-date litres; the
re-price job later moves the whole month to the final tier. Returns copy the original delivery's
price. A DN's selling price never reaches GL or stock (DN submit posts COGS vs Inventory at
valuation), so pricing a DN moves no ledger.

Switch: Fuelbuddy Settings.enable_dn_discount (default off). Lines without a Sales Order line are
never touched.
"""

from types import SimpleNamespace

import frappe
from frappe.utils import cint, flt, get_first_day, get_last_day

from fuelbuddy_crm.auto_invoicing import _apply_quotation_discount, _discount_source, _src_get
from fuelbuddy_crm.force_majeure import fm_rate, fm_resolver, force_line

PRICE_FIELDS = ("price_list_rate", "rate", "discount_percentage")


def price_delivery_note(doc, method=None):
	"""Delivery Note ``before_validate``, on insert and draft re-save only: submit (the drain) keeps
	the punch price. ERPNext's validate runs next and recomputes totals, VAT and the item tax fields
	from the new rates (AccountsController.validate -> calculate_taxes_and_totals)."""
	if frappe.flags.in_install or frappe.flags.in_migrate:
		return
	if not (doc.is_new() or doc.get("_action") == "save"):
		return
	if not cint(frappe.get_cached_doc("Fuelbuddy Settings").get("enable_dn_discount")):
		return
	ctxs = doc.flags.fb_so_deal = {}  # per save; the re-price job's Delivery Note hook reuses it
	month = get_first_day(doc.posting_date)
	for row in doc.items:
		if not (row.get("so_detail") and row.get("against_sales_order") and flt(row.qty)):
			continue
		if doc.get("is_return") or flt(row.qty) < 0:
			price = return_price(row, doc.get("return_against"))
		else:
			ctx = so_context(row.against_sales_order, ctxs)
			qty = row.qty
			if ctx.slab:
				done = litres_by_month(ctx, month, doc.posting_date, row.so_detail, doc.name)
				mine = sum(
					flt(r.qty) for r in doc.items if r.get("so_detail") == row.so_detail and flt(r.qty) > 0
				)
				qty = done.get((row.so_detail, month), 0) + mine
			price = line_price(ctx, row.so_detail, row.item_code, doc.posting_date, qty)
		if price:
			set_price(row, price)


def so_context(so_name, cache=None):
	"""What pricing needs from one Sales Order, loaded once: its lines, the deal source (resolved
	exactly as the invoice resolves it) and the customer's Force Majeure resolver."""
	if cache is not None and so_name in cache:
		return cache[so_name]
	so = frappe.get_doc("Sales Order", so_name)
	src = _discount_source(so)
	ctx = frappe._dict(
		so=so,
		src=src,
		slab=(_src_get(src, "custom_discount_method") or "").strip() == "Slab Discount",
		lines={r.name: r for r in so.items},
		resolve=fm_resolver(so.customer),
	)
	if cache is not None:
		cache[so_name] = ctx
	return ctx


def fm_pricing(ctx, item_code, on):
	"""``(pricing name, rate)`` when Force Majeure prices ``item_code`` on ``on``, else None: the
	per-delivery decision ``auto_invoicing._split_lines`` makes."""
	pricing = ctx.resolve(on) if ctx.resolve else None
	rate = fm_rate(pricing, item_code) if pricing else None
	return (pricing.name, rate) if rate else None


def line_price(ctx, so_detail, item_code, on, qty):
	"""The price the invoice engine bills one delivery on ``so_detail`` dated ``on`` at, with
	``qty`` as the slab basis; None for an unknown SO line."""
	sol = ctx.lines.get(so_detail)
	if not sol:
		return None
	line = frappe._dict(
		price_list_rate=flt(sol.price_list_rate) or flt(sol.rate),
		rate=flt(sol.rate),
		discount_percentage=flt(sol.discount_percentage),
		qty=flt(qty),
	)
	fm = fm_pricing(ctx, item_code, on)
	if fm:
		force_line(line, fm[1], fm[0])
		return line
	keep = frappe._dict(line)
	# Month end is the monthly invoice date: the deal end is judged as the invoice judges it.
	invoice = SimpleNamespace(items=[line], posting_date=get_last_day(on))  # a _dict's .items is the method
	_apply_quotation_discount(invoice, ctx.so, ctx.src)
	# A deal above list price would refuse the punch (negative grand total); the invoice flags it.
	return keep if flt(line.rate) < 0 else line


def return_price(row, return_against):
	"""A return credits exactly what the original delivery line charged."""
	if row.get("dn_detail"):
		price = frappe.db.get_value("Delivery Note Item", row.dn_detail, PRICE_FIELDS, as_dict=True)
		if price:
			return price
	if return_against:
		return frappe.db.get_value(
			"Delivery Note Item",
			{"parent": return_against, "so_detail": row.get("so_detail")},
			PRICE_FIELDS,
			as_dict=True,
		)
	return None


def litres_by_month(ctx, start, end=None, so_detail=None, exclude_dn=None):
	"""``{(so_detail, month start): litres}`` on this Sales Order's lines from non-cancelled,
	non-return DNs dated ``start``..``end``. Force Majeure days are left out: the invoice keeps
	their litres out of the slab too."""
	conds = [
		"dni.against_sales_order = %(so)s",
		"dn.docstatus < 2",
		"dn.is_return = 0",
		"dn.posting_date >= %(start)s",
	]
	params = {"so": ctx.so.name, "start": start}
	if end:
		conds.append("dn.posting_date <= %(end)s")
		params["end"] = end
	if so_detail:
		conds.append("dni.so_detail = %(so_detail)s")
		params["so_detail"] = so_detail
	if exclude_dn:
		conds.append("dn.name != %(exclude_dn)s")
		params["exclude_dn"] = exclude_dn
	rows = frappe.db.sql(
		f"""select dni.so_detail, dni.item_code, dn.posting_date, sum(dni.qty) as qty
		from `tabDelivery Note Item` dni
		join `tabDelivery Note` dn on dn.name = dni.parent
		where {" and ".join(conds)}
		group by dni.so_detail, dni.item_code, dn.posting_date""",
		params,
		as_dict=True,
	)
	out = {}
	for r in rows:
		if not fm_pricing(ctx, r.item_code, r.posting_date):
			key = (r.so_detail, get_first_day(r.posting_date))
			out[key] = out.get(key, 0) + flt(r.qty)
	return out


def set_price(row, price):
	"""Write a price onto a DN line. The margin is cleared: a stored margin overrides a typed rate."""
	row.price_list_rate = flt(price.price_list_rate)
	row.rate = flt(price.rate)
	row.discount_percentage = flt(price.discount_percentage)
	row.discount_amount = row.price_list_rate - row.rate if row.price_list_rate else 0
	row.margin_type = ""
	row.margin_rate_or_amount = 0
