# Copyright (c) 2026, Fuelbuddy and contributors
# For license information, please see license.txt

"""4-hourly re-price of draft AND submitted Delivery Notes (IDEV-3615).

Anything that changes what an existing delivery should cost -- a deal edit on the Opportunity, a
Force Majeure Pricing / Trigger decision, a Sales Order price change, a Slab tier moving with the
month's litres, an invoice submit or cancel, the month end (deal end and slab true-up) -- only stamps
``Sales Order.custom_dn_reprice_from`` (``mark``). The cron job then re-prices that SO's DNs from
the marked date:

- a submitted, non-return, not Closed DN line that is already invoiced takes the rate of its covering
  invoice line. Invoiced: main's litre pour (``dn_unbilled_litres``) puts invoiced litres on it and it
  is dated on or before the latest period end of a live, non-return invoice on its SO line; or its DN
  is stamped to a live, non-return invoice with a line on that SO line; or it is dated on or before the
  SO's ``custom_last_invoiced_upto``. Covering line: the stamped invoice's, else the one whose DN window
  covers the posting date (latest window end wins), submitted, non-return and not fully credited in
  both cases. No covering line: the DN line is left as it is;
- every other line (drafts always) gets the ``fuelbuddy_crm.dn_pricing`` rules;
- returns follow their original line; Closed DNs and DNs an invoice was made FROM are left as they are.

Changed DNs are updated in place in batches of ``BATCH``, drafts and submitted DNs apart, one
transaction per batch, the time limit checked between batches. A submitted batch locks its Sales Order
lines before its DNs, as main's invoice paths do; a draft batch locks only its DNs (drafts carry no
billing). A DN cancel takes the DN first, so a batch that loses a deadlock is rolled back and redone;
a lock wait timeout is not retried (the batch would hold its lines through another wait) and fails
the SO, which is logged and keeps its marker. A DN whose docstatus, posting date or invoice stamp
changed since the SO's reads, or, priced as not invoiced, that a newer invoiced-up-to date now covers,
is skipped. A selling price never posts to GL or stock, so there is no cancel/amend and no Repost Item
Valuation; each change leaves a Version row, bumps ``modified`` and, on a submitted DN, refreshes %
billed / status and bumps its Sales Order lines' ``modified`` in the same transaction, so
``billing_recheck.line_guard`` refuses (retryable) a DN/SI submit that read the line before the commit.

Each Sales Order line whose submitted DNs changed then gets ERPNext's DN billing re-spread the way
``billing_repair`` runs it, also when the run stops or fails part-way (not on the RQ job timeout: the
SO's redis set carries those lines to the next run): lock the line,
``billing_recheck.api.recompute_line``, commit; then refresh the DNs whose billed amount moved,
``BATCH`` per transaction, each locking the line first (a lock error left after the retries stops the
line; a chunk that fails otherwise is redone one DN at a time). Deadlocks and lock wait timeouts are
retried here. The SO's redis set keeps a line until its re-spread landed; the next run redoes it and
refreshes all of the line's DNs. The marker is cleared (only if unchanged) once the whole SO is done,
no DN was skipped for a change since the reads, every re-spread landed and no mark was noted for the
SO while it was processed (``mark`` says when a mark can still be lost); otherwise the next run redoes
the SO from the same marker. Failures go to the Error Log.

Switches: Fuelbuddy Settings.enable_dn_discount AND enable_dn_reprice (both default off). Backfill is
manual (``mark_from``).
"""

import time

import frappe
from frappe import _
from frappe.utils import add_days, add_months, cint, cstr, flt, get_first_day, getdate, now, nowdate
from redis.exceptions import RedisError
from rq.timeouts import BaseTimeoutException

from fuelbuddy_crm.billing_recheck.api import line_delivery_notes, recompute_line, refresh_dns
from fuelbuddy_crm.discount_sync import _opportunity_discount_changed
from fuelbuddy_crm.dn_pricing import (
	fm_pricing,
	line_price,
	litres_by_month,
	return_price,
	set_price,
	so_context,
)
from fuelbuddy_crm.dn_unbilled_litres import EPS as LITRE_EPS
from fuelbuddy_crm.dn_unbilled_litres import _dn_lines, _invoiced, _returned, litres, unbilled_litres

MARKER = "custom_dn_reprice_from"
RUN_SECONDS = 3.5 * 3600  # the next run starts 4 h later; leftovers keep their marker
BATCH = 100  # DNs per transaction: row locks are held for seconds, not for the whole SO
REASON = "IDEV-3615 re-price"
RESPREAD = "fuelbuddy_crm:dn_reprice:respread:"  # + SO name: redis set of its lines owed a re-spread
MARKED = "fuelbuddy_crm:dn_reprice:marked"  # redis set: SOs marked since run() took them up
EPS = 1e-9


def _on():
	"""Piece 2 re-prices with piece 1's rules, so it needs both switches."""
	settings = frappe.get_cached_doc("Fuelbuddy Settings")
	return cint(settings.get("enable_dn_discount")) and cint(settings.get("enable_dn_reprice"))


def mark(so_names, from_date):
	"""Queue these Sales Orders' DNs for re-pricing from ``from_date``: marker = min(existing,
	from_date), without touching ``modified``. Each SO also goes into the ``MARKED`` redis set, even when
	its marker already covers the date, so that a run processing the SO keeps its marker. A mark can
	still be lost (1) after redis-cache loses its keys, and (2) when this transaction overlaps the job's
	pass over that SO: the covered check below is a snapshot read, or run()'s srem lands
	between the sadd and this transaction's commit. The next mark on the SO, or the month-end true-up
	for last month, picks the change up."""
	names = list({n for n in so_names or [] if n})
	if not names or not from_date:
		return
	try:
		frappe.cache.sadd(MARKED, *names)
	except RedisError:  # a cache outage must not fail the save that marks; only this note is lost
		frappe.logger("fuelbuddy_crm").error("dn_reprice: MARKED not updated", exc_info=True)
	from_date = getdate(from_date)
	pending = frappe.get_all("Sales Order", filters={"name": ["in", names]}, fields=["name", MARKER])
	names = [r.name for r in pending if not r.get(MARKER) or getdate(r.get(MARKER)) > from_date]
	if not names:
		return  # already covered: no write, no row lock on the SO
	frappe.db.sql(
		f"""update `tabSales Order` set `{MARKER}` = %(d)s
		where name in %(names)s and (`{MARKER}` is null or `{MARKER}` > %(d)s)""",
		{"d": from_date, "names": names},
	)
	if len(names) <= 500:
		for name in names:
			frappe.clear_document_cache("Sales Order", name)


def _sos_with_dns(start, end=None, customers=None):
	"""Sales Orders with a non-cancelled Delivery Note line dated ``start``..``end``."""
	conds = ["dn.docstatus < 2", "dn.posting_date >= %(start)s", "ifnull(dni.against_sales_order, '') != ''"]
	params = {"start": start}
	if end:
		conds.append("dn.posting_date <= %(end)s")
		params["end"] = end
	if customers:
		conds.append("dn.customer in %(customers)s")
		params["customers"] = list(set(customers))
	return frappe.db.sql_list(
		f"""select distinct dni.against_sales_order
		from `tabDelivery Note Item` dni
		join `tabDelivery Note` dn on dn.name = dni.parent
		where {" and ".join(conds)}""",
		params,
	)


# ---- events: they only mark -------------------------------------------------------------------
def on_opportunity_update(doc, method=None):
	"""Opportunity on_update: a deal edit re-prices every submitted SO it governs, each from its start."""
	if not _on() or not _opportunity_discount_changed(doc):
		return
	quotations = frappe.get_all("Quotation", filters={"custom_opportunity_from": doc.name}, pluck="name")
	if not quotations:
		return
	for so in frappe.get_all(
		"Sales Order",
		filters={"docstatus": 1, "custom_quotation": ["in", quotations]},
		fields=["name", "transaction_date"],
	):
		mark([so.name], so.transaction_date)


def on_force_majeure_pricing_change(doc, method=None):
	"""Force Majeure Pricing on_submit (the workflow's Approve), on_update_after_submit (effective end)
	and on_cancel: re-price the customer's DNs in the window, old and new end both covered."""
	if not _on():
		return
	before = doc.get_doc_before_save()
	end = getdate(doc.effective_end)
	if before and before.get("effective_end"):
		end = max(end, getdate(before.effective_end))
	mark(_sos_with_dns(doc.effective_start, end, [doc.customer]), doc.effective_start)


def on_force_majeure_trigger_change(doc, method=None):
	"""Force Majeure Trigger on_submit / on_cancel: re-price the DNs in the window of every customer
	with an approved Pricing overlapping it."""
	if not _on():
		return
	end = doc.get("global_end_date")
	filters = {"docstatus": 1, "effective_end": [">=", doc.global_start_date]}
	if end:
		filters["effective_start"] = ["<=", end]
	customers = frappe.get_all("Force Majeure Pricing", filters=filters, pluck="customer")
	if customers:
		mark(_sos_with_dns(doc.global_start_date, end, customers), doc.global_start_date)


def on_sales_order_update_after_submit(doc, method=None):
	"""Sales Order / Sales Order Item on_update_after_submit: a line's list price or rate changed.
	ERPNext "Update Items" saves each row before the parent, so the row event is the one that
	still sees the old price."""
	if not _on():
		return
	before = doc.get_doc_before_save()
	if not before:
		return
	if doc.doctype == "Sales Order Item":
		if _price_moved(before, doc):
			mark([doc.parent], frappe.db.get_value("Sales Order", doc.parent, "transaction_date"))
		return
	old = {r.name: r for r in before.items}
	# A desk save writes back the form's stale (blank) marker; keep the pending one.
	dates = [before.get(MARKER)]
	if any(_price_moved(old.get(r.name), r) for r in doc.items):
		dates.append(doc.transaction_date)
	dates = [getdate(d) for d in dates if d]
	if dates:
		mark([doc.name], min(dates))


def _price_moved(old, new):
	return not old or any(abs(flt(old.get(f)) - flt(new.get(f))) > EPS for f in ("price_list_rate", "rate"))


def on_delivery_note_update(doc, method=None):
	"""Delivery Note on_update (draft save and submit): on a Slab deal every delivery can move the
	month's tier, so the whole month goes back to the job."""
	if doc.get("is_return") or frappe.flags.in_install or frappe.flags.in_migrate or not _on():
		return
	shared = doc.flags.get("fb_so_deal") or {}  # filled by dn_pricing.price_delivery_note
	memo = frappe.flags.setdefault("fb_dn_reprice_slab", {})  # per request / job (the drain)
	for so in {
		r.against_sales_order for r in doc.items if r.get("so_detail") and r.get("against_sales_order")
	}:
		if so not in memo:
			memo[so] = so_context(so, shared).slab
		if memo[so]:
			mark([so], get_first_day(doc.posting_date))


def on_sales_invoice_change(doc, method=None):
	"""Sales Invoice on_submit / on_cancel: the DNs in its window take (or stop taking) its lines' rates,
	so its Sales Orders go back to the job from the window start."""
	if doc.get("is_return") or not doc.get("custom_dn_from_date") or not _on():
		return
	mark(
		{r.sales_order for r in doc.items if r.get("so_detail") and r.get("sales_order")},
		doc.custom_dn_from_date,
	)


# ---- the job ----------------------------------------------------------------------------------
def enqueue_run():
	"""Scheduler entry (cron ``0 2-23/4 * * *``): thin wrapper -> long queue, deduplicated."""
	if not _on():
		return
	frappe.enqueue(
		"fuelbuddy_crm.dn_reprice.run",
		queue="long",
		timeout=14400,
		job_id="fuelbuddy_crm::dn_reprice",
		deduplicate=True,
	)


def run(max_seconds=RUN_SECONDS):
	"""Re-price marked Sales Orders, oldest marker first. Stops between batches after
	``max_seconds``: that SO and the rest keep their marker. An SO with a skipped DN, a failed
	re-spread, a mark noted in ``MARKED`` while it was processed (``mark`` says which marks can be lost)
	or a marker clear that kept waiting on a lock keeps its marker and the run goes on; a failed SO (a
	batch's lock wait timeout too) is logged and keeps its marker."""
	if not _on():
		return None
	# No gap locks at READ COMMITTED: a batch holding the newest DN no longer holds up new DN inserts.
	level, read_committed = frappe.db.sql(
		"select @@session.tx_isolation, @@log_bin = 0 or @@binlog_format <> 'STATEMENT'"
	)[0]
	if not read_committed:  # statement binlogging refuses writes at READ COMMITTED
		return _run(max_seconds)
	try:
		frappe.db.sql("set session tx_isolation = 'READ-COMMITTED'")
		frappe.db.commit()  # SET SESSION applies from the next transaction, which commit() starts
		out = _run(max_seconds)
	except BaseException:
		try:
			frappe.db.sql("set session tx_isolation = %s", level)
		except Exception:
			frappe.logger("fuelbuddy_crm").error("dn_reprice: isolation level not restored", exc_info=True)
		raise
	frappe.db.sql("set session tx_isolation = %s", level)
	return out


def _run(max_seconds):
	stop_at = time.monotonic() + flt(max_seconds)
	todo = frappe.get_all(
		"Sales Order",
		filters={"docstatus": 1, MARKER: ["is", "set"]},
		fields=["name", MARKER],
		order_by=f"{MARKER} asc, name asc",
	)
	# Drop members no run would remove (a mark that rolled back); an SO a run is processing is in todo.
	names = {so.name for so in todo}
	try:
		stale = [m for m in frappe.cache.smembers(MARKED) if cstr(m) not in names]
		if stale:
			frappe.cache.srem(MARKED, *stale)
	except RedisError:
		frappe.logger("fuelbuddy_crm").error("dn_reprice: stale MARKED members not removed", exc_info=True)
	out = frappe._dict(sales_orders=0, delivery_notes=0, kept=0, failed=0, left=0)
	for i, so in enumerate(todo):
		if time.monotonic() >= stop_at:
			out.left = len(todo) - i
			break
		marker = so.get(MARKER)
		try:
			frappe.cache.srem(MARKED, so.name)  # a mark from here on keeps the marker
			changed, finished, clean = _reprice_sales_order(so.name, marker, stop_at)
			out.delivery_notes += changed
			if not finished:
				out.left = len(todo) - i
				break
			if clean:
				try:
					clean = _in_transaction(_clear_marker, so.name, marker)
				except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
					clean = False  # the SO row stayed locked (an invoice submit's walk): no Error Log
			if not clean:
				out.kept += 1  # the next run redoes it from the same marker
				continue
			out.sales_orders += 1
		except BaseTimeoutException:
			raise  # the RQ job timeout ends the job
		except Exception:
			frappe.db.rollback()
			out.failed += 1
			_log_failure(so.name)
	frappe.logger("fuelbuddy_crm").info(f"dn_reprice: {out}")
	return out


def _clear_marker(so_name, marker):
	"""Compare-and-clear: only the marker this run worked from (an earlier date set meanwhile stays),
	and not when the SO was marked while it was processed. Returns True when cleared."""
	frappe.db.sql(
		f"update `tabSales Order` set `{MARKER}` = null where name = %s and `{MARKER}` = %s",
		(so_name, marker),
	)
	# Read after the row lock: a Sales Order save that marked it meanwhile has committed by now.
	if frappe.cache.sismember(MARKED, so_name):
		frappe.db.rollback()
		return False
	return True


def _log_failure(so_name, dns=(), message=None):
	frappe.log_error(
		title=f"IDEV-3615 re-price: {so_name} {', '.join(dns)}".rstrip()[:140],
		message=message or frappe.get_traceback(),
		reference_doctype="Sales Order",
		reference_name=so_name,
	)
	frappe.db.commit()  # a later SO's rollback must not take the Error Log with it


def mark_previous_month():
	"""Monthly scheduler (00:00 on the 1st, caught up after downtime): every SO with DNs last month
	goes back to the job, so the 02:00 run trues up the deal end and the Slab tier for that month."""
	if not _on():
		return
	start = add_months(get_first_day(nowdate()), -1)
	mark(_sos_with_dns(start, add_days(get_first_day(nowdate()), -1)), start)


def _reprice_sales_order(so_name, from_date, stop_at):
	"""Re-price this SO's non-cancelled DNs dated ``from_date`` or later; returns (DNs changed,
	finished, clean). ``clean``: no DN was skipped for a change since the reads and every re-spread
	landed. Stopped at ``stop_at``, or failed in the reads or part-way, the lines of the committed
	batches and those an earlier run left still get their billing re-spread (before the failure is
	re-raised); on the RQ job timeout they wait in the SO's redis set for the next run instead."""
	remembered = {cstr(m) for m in frappe.cache.smembers(RESPREAD + so_name)}
	done, spread, finished, clean = 0, set(), True, True
	try:
		ctx = so_context(so_name)
		rows = frappe.db.sql(
			"""select dn.name as dn, dn.docstatus, dn.status, dn.is_return, dn.return_against, dn.posting_date,
				dn.custom_sales_invoice, dni.name, dni.so_detail, dni.item_code, dni.qty, dni.rate, dni.dn_detail
			from `tabDelivery Note Item` dni
			join `tabDelivery Note` dn on dn.name = dni.parent
			where dni.against_sales_order = %(so)s and dn.docstatus < 2 and dn.posting_date >= %(from_date)s
			order by dn.posting_date, dn.posting_time, dn.name, dni.idx""",
			{"so": so_name, "from_date": from_date},
			as_dict=True,
		)
		# Closed DNs and DNs an invoice was made FROM (it copied their price) are left as they are.
		skip = {r.dn for r in rows if r.status == "Closed"} | set(
			frappe.db.sql_list(
				"""select distinct dni.parent from `tabDelivery Note Item` dni
				join `tabSales Invoice Item` sii on sii.dn_detail = dni.name
				where dni.against_sales_order = %s and sii.docstatus < 2""",
				so_name,
			)
		)
		rows = [r for r in rows if r.dn not in skip]
		invoiced = _invoiced_prices(ctx, rows)
		month = litres_by_month(ctx, get_first_day(from_date)) if ctx.slab else {}

		targets, fresh = {}, set()  # DN Item -> (so_detail, price); DNs priced as not invoiced
		for r in rows:
			if r.is_return or flt(r.qty) <= 0 or not r.so_detail:
				continue
			if r.name in invoiced:
				price = invoiced[r.name]  # never fight the invoice; None: no covering line, left as it is
			else:
				fresh.add(r.dn)
				qty = month.get((r.so_detail, get_first_day(r.posting_date)), 0) if ctx.slab else r.qty
				price = line_price(ctx, r.so_detail, r.item_code, r.posting_date, qty)
			if price:
				targets[r.name] = (r.so_detail, price)
		# returns follow their original line's new price, else (skipped, untouched) its stored one
		for r in rows:
			if (r.is_return or flt(r.qty) < 0) and r.so_detail:
				price = (
					targets[r.dn_detail][1] if r.dn_detail in targets else return_price(r, r.return_against)
				)
				if price:
					targets[r.name] = (r.so_detail, price)

		precision = cint(frappe.get_precision("Delivery Note Item", "rate")) or 9
		# changed: DN -> {DN Item: (so_detail, price)}, in posting order; first_read: DN -> its first row read
		changed, first_read = {}, {}
		for r in rows:
			t = targets.get(r.name)
			if t and abs(flt(t[1].rate, precision) - flt(r.rate, precision)) > EPS:
				changed.setdefault(r.dn, {})[r.name] = t
				first_read.setdefault(r.dn, r)
		frappe.db.rollback()  # end the reads: every transaction below reads only after its own locks
		groups = ([n for n in changed if first_read[n].docstatus == s] for s in (0, 1))
		batches = [g[i : i + BATCH] for g in groups for i in range(0, len(g), BATCH)]
		for k, names in enumerate(batches):
			# Deadlocks only: a lock wait timeout fails the SO rather than hold its lines through more waits.
			count, moved, ok = _in_transaction(
				_batch, so_name, names, changed, first_read, fresh, precision, retry=frappe.QueryDeadlockError
			)
			done, spread, clean = done + count, spread | moved, clean and ok
			if k + 1 < len(batches) and time.monotonic() >= stop_at:
				finished = False
				break
	except BaseTimeoutException:
		raise  # out of time: no re-spread now, the committed lines stay owed in redis
	except Exception:
		frappe.db.rollback()
		_respread(so_name, spread | remembered, remembered)  # committed batches, lines an earlier run left
		raise
	landed = _respread(so_name, spread | remembered, remembered)
	return done, finished, clean and landed


def _batch(so_name, names, changed, first_read, fresh, precision):
	"""One batch, run by _in_transaction (a deadlock redoes it from the start; a lock wait timeout is
	not retried and fails the SO): returns (DNs changed, SO lines owed a re-spread, clean) of the attempt
	that commits."""
	upto, done, moved, clean = None, 0, set(), True
	if first_read[names[0]].docstatus == 1:
		# the lock order of main's invoice paths: the Sales Order lines, then the DNs
		_lock_lines({t[0] for n in names for t in changed[n].values()})
		upto = frappe.db.get_value("Sales Order", so_name, "custom_last_invoiced_upto")
	for name in names:
		res = _update_delivery_note(
			name, changed[name], first_read[name], upto if name in fresh else None, precision
		)
		if res is False:
			clean = False
		elif res is not None:
			done += 1
			moved |= res
	_touch_lines(moved)
	if moved:
		frappe.cache.sadd(RESPREAD + so_name, *moved)  # owed a re-spread until it lands
	return done, moved, clean


def _invoiced_prices(ctx, rows):
	"""``{DN Item: covering invoice line, or None when there is none}`` for the submitted, non-return,
	not Closed lines in ``rows`` that are already invoiced. Every lookup is batched per SO."""
	mine = [
		r
		for r in rows
		if r.docstatus == 1 and not r.is_return and r.status != "Closed" and r.so_detail and flt(r.qty) > 0
	]
	if not mine:
		return {}
	so_details = tuple({r.so_detail for r in mine})
	# main's litre pour (IDEV-3270): litres of live invoices, oldest DN line first
	lines = _dn_lines(so_details, max(r.posting_date for r in mine))
	pools, direct = _invoiced(so_details)
	returned = _returned(so_details)
	left = unbilled_litres(lines, pools, direct, returned)
	# A credit note gives no litres back, so after a re-invoice the pour's surplus lands on later DNs:
	# it counts only up to the latest period end of a live, non-return invoice on the line.
	ends = dict(
		frappe.db.sql(
			"""select sii.so_detail, max(ifnull(si.custom_dn_to_date, si.posting_date))
			from `tabSales Invoice Item` sii
			join `tabSales Invoice` si on si.name = sii.parent
			where sii.so_detail in %(so_details)s and si.docstatus < 2 and si.is_return = 0
			group by sii.so_detail""",
			{"so_details": so_details},
		)
	)
	poured = {
		ln.name
		for ln in lines
		if ends.get(ln.so_detail)
		and getdate(ln.posting_date) <= getdate(ends[ln.so_detail])
		and max(litres(ln) - max(flt(returned.get(ln.name)), 0), 0) - left[ln.name] > LITRE_EPS
	}
	stamps = list({r.custom_sales_invoice for r in mine if r.custom_sales_invoice})
	# (invoice, SO line) of the live, non-return stamped invoices: a stamp counts on its invoice's lines only
	live = (
		set(
			frappe.db.sql(
				"""select distinct sii.parent, sii.so_detail
				from `tabSales Invoice Item` sii
				join `tabSales Invoice` si on si.name = sii.parent
				where sii.parent in %(stamps)s and si.docstatus < 2 and si.is_return = 0""",
				{"stamps": stamps},
			)
		)
		if stamps
		else set()
	)
	upto = ctx.so.get("custom_last_invoiced_upto")
	invoiced = [
		r
		for r in mine
		if r.name in poured
		or (r.custom_sales_invoice, r.so_detail) in live
		or (upto and getdate(r.posting_date) <= getdate(upto))
	]
	if not invoiced:
		return {}
	usable, windows = _invoice_lines(so_details)
	out = {}
	for r in invoiced:
		si = usable.get((r.custom_sales_invoice, r.so_detail))
		if not si:
			on = getdate(r.posting_date)
			si = next(
				(
					usable[(name, r.so_detail)]
					for end, start, name in windows.get(r.so_detail, ())
					if start <= on <= end
				),
				None,
			)
		if si:
			fm = fm_pricing(ctx, r.item_code, r.posting_date)
			out[r.name] = si.get(fm[0] if fm else None) or next(iter(si.values()))
		else:
			out[r.name] = None
	return out


def _invoice_lines(so_details):
	"""Submitted, non-return, not fully credited invoice lines on these SO lines:
	``{(invoice, so_detail): {force majeure pricing or None: line}}``, and per so_detail the DN windows
	of those invoices, ``[(to, from, invoice)]`` latest end first (an invoice without one covers no date)."""
	rows = frappe.db.sql(
		"""select sii.parent, sii.so_detail, sii.price_list_rate, sii.rate, sii.discount_percentage,
			sii.custom_force_majeure_pricing as fm, sii.qty, sii.stock_qty, sii.conversion_factor,
			si.custom_dn_from_date as from_date, si.custom_dn_to_date as to_date
		from `tabSales Invoice Item` sii
		join `tabSales Invoice` si on si.name = sii.parent
		where sii.so_detail in %(so_details)s and si.docstatus = 1 and si.is_return = 0
		order by sii.parent, sii.idx""",
		{"so_details": so_details},
		as_dict=True,
	)
	if not rows:
		return {}, {}
	billed, credited, lines = {}, {}, {}
	for r in rows:
		key = (r.parent, r.so_detail)
		billed[key] = billed.get(key, 0) + litres(r)
		lines.setdefault(key, {}).setdefault(r.fm or None, r)
	for r in frappe.db.sql(
		"""select si.return_against, sii.so_detail, sii.qty, sii.stock_qty, sii.conversion_factor
		from `tabSales Invoice Item` sii
		join `tabSales Invoice` si on si.name = sii.parent
		where si.docstatus = 1 and si.is_return = 1 and si.return_against in %(invoices)s
			and sii.so_detail in %(so_details)s""",
		{"invoices": list({r.parent for r in rows}), "so_details": so_details},
		as_dict=True,
	):
		key = (r.return_against, r.so_detail)
		credited[key] = credited.get(key, 0) - litres(r)  # credit note lines are negative
	usable = {k: v for k, v in lines.items() if credited.get(k, 0) < billed[k] - LITRE_EPS}
	windows = {}
	for (si, so_detail), line in usable.items():
		head = next(iter(line.values()))
		if head.from_date and head.to_date:
			windows.setdefault(so_detail, []).append((getdate(head.to_date), getdate(head.from_date), si))
	for spans in windows.values():
		spans.sort(reverse=True)
	return usable, windows


def _update_delivery_note(name, prices, was, upto, precision):
	"""Lock one DN, re-price it in place and leave a Version row. ``was``: its first row as the SO's
	reads saw it; ``upto``: only for a DN priced as not invoiced, the SO's invoiced-up-to date read after
	the line lock. Returns None when the DN is left as it is, False when it changed since the reads
	(docstatus, posting date, invoice stamp, or ``upto`` now covers it; the SO keeps its marker), else
	the SO lines of a submitted DN whose billing must be re-spread (none for a draft)."""
	try:
		# Locks the DN and its rows and reads their latest version: a concurrent write is never undone.
		dn = frappe.get_doc("Delivery Note", name, for_update=True)
	except frappe.DoesNotExistError:
		return None
	if dn.docstatus == 2 or dn.status == "Closed":
		return None
	if (
		dn.docstatus != was.docstatus
		or getdate(dn.posting_date) != getdate(was.posting_date)
		or (dn.get("custom_sales_invoice") or None) != (was.custom_sales_invoice or None)
		or (upto and getdate(dn.posting_date) <= getdate(upto))
	):
		return False
	rows = [
		r
		for r in dn.items
		if r.name in prices
		and r.so_detail == prices[r.name][0]
		and abs(flt(prices[r.name][1].rate, precision) - flt(r.rate, precision)) > EPS
	]
	if not rows:
		return None
	old_total = dn.grand_total
	old = {r.name: (r.rate, r.amount) for r in rows}
	for r in rows:
		set_price(r, prices[r.name][1])
	dn.calculate_taxes_and_totals()
	dn.set_rate_of_stock_uom()  # after the totals, as StockController.validate runs it
	dn.set_total_in_words()
	# A copy loaded before this write (desk form, the drain) now fails Frappe's timestamp check
	# instead of saving the old rates back.
	dn.modified, dn.modified_by = now(), frappe.session.user
	dn.db_update()
	for child in dn.get_all_children():
		child.modified, child.modified_by = dn.modified, dn.modified_by
		child.db_update()
	# ERPNext 16 keeps the per-item tax split in its own table: delete and re-insert it as a save does
	if dn.meta.get_field("item_wise_tax_details"):
		from erpnext.controllers.taxes_and_totals import process_item_wise_tax_details

		dn.update_child_table("item_wise_tax_details")
		process_item_wise_tax_details(dn)
	frappe.get_doc(
		{
			"doctype": "Version",
			"ref_doctype": dn.doctype,
			"docname": dn.name,
			"data": frappe.as_json(
				{
					"changed": [["grand_total", old_total, dn.grand_total]],
					"row_changed": [
						[
							"items",
							r.idx - 1,
							r.name,
							[["rate", old[r.name][0], r.rate], ["amount", old[r.name][1], r.amount]],
						]
						for r in rows
					],
					"added": [],
					"removed": [],
					"updater_reference": {"label": REASON},
				}
			),
		}
	).insert(ignore_permissions=True)  # no role may create a Version; Frappe's save_version does the same
	if dn.docstatus == 1:
		# % billed / status follow the new amounts in this same commit
		dn.update_billing_percentage(update_modified=True)
	dn.clear_cache()
	return {r.so_detail for r in rows} if dn.docstatus == 1 else set()


def _lock_lines(so_details):
	"""Lock these Sales Order Item rows: one statement, name order (dn_invoice_link.lock_so_lines)."""
	frappe.db.sql(
		"select name from `tabSales Order Item` where name in %(names)s order by name for update",
		{"names": sorted(so_details)},
	)


def _touch_lines(so_details):
	"""line_guard premise: a DN/SI submit that read these Sales Order lines before this transaction
	commits finds the row changed and is refused (retryable) instead of walking stale amounts."""
	if so_details:
		frappe.db.sql(
			"update `tabSales Order Item` set modified = %(now)s where name in %(names)s",
			{"now": now(), "names": list(so_details)},
		)


def _respread(so_name, so_details, remembered):
	"""ERPNext's DN billing re-spread per line, as billing_repair._line_phase + _refresh run it: lock the
	line, recompute_line, commit; then refresh the DNs whose billed_amt moved (all the line's submitted
	DNs for a line ``remembered`` from an earlier run), ``BATCH`` per transaction, each locking the line
	first, every chunk even after one had DNs fail. A line leaves the SO's redis set once all of that
	committed; a line that still fails (a lock error left after the retries stops its refresh: the line
	is contended), or has a DN whose refresh still fails, is logged and stays. Returns True when every
	line landed."""
	landed = True
	for so_detail in sorted(so_details):
		try:
			names = _in_transaction(_recompute, so_detail, so_detail in remembered)
			ok = [
				_refresh_chunk(so_name, so_detail, names[i : i + BATCH]) for i in range(0, len(names), BATCH)
			]
			if all(ok):
				frappe.cache.srem(RESPREAD + so_name, so_detail)
			else:
				landed = False
		except BaseTimeoutException:
			raise
		except Exception:
			frappe.db.rollback()
			_log_failure(
				so_name, message=f"Sales Order line {so_detail} not re-spread\n\n{frappe.get_traceback()}"
			)
			landed = False
	return landed


def _refresh_chunk(so_name, so_detail, names):
	"""Refresh ``names`` in one transaction. A lock error left after the retries means the line is
	contended: it is raised, with no per-DN pass, so _respread logs the line once and keeps it owed. Any
	other failure redoes the chunk one DN per transaction, as billing_repair._refresh does, until a DN
	hits such a lock error (raised the same way); the DNs that still fail are left out and named in ONE
	Error Log with the first traceback. Returns True when every DN landed."""
	try:
		_in_transaction(_refresh, so_detail, names)
		return True
	except (BaseTimeoutException, frappe.QueryDeadlockError, frappe.QueryTimeoutError):
		raise
	except Exception:
		frappe.db.rollback()
	failed, trace, contended = [], None, None
	for name in names:
		try:
			_in_transaction(_refresh, so_detail, [name])
		except BaseTimeoutException:
			raise
		except (frappe.QueryDeadlockError, frappe.QueryTimeoutError) as e:
			contended = e  # _in_transaction has rolled back
			break
		except Exception:
			frappe.db.rollback()
			failed.append(name)
			trace = trace or frappe.get_traceback()
	if failed:
		_log_failure(so_name, failed, f"Delivery Notes not refreshed: {', '.join(failed)}\n\n{trace}")
	if contended:
		raise contended
	return not failed


def _recompute(so_detail, every_dn):
	"""A re-spread's first transaction: returns the DNs to refresh."""
	_lock_lines([so_detail])  # first, so every read below is taken after the lock
	before = _billed_amounts(so_detail)
	recompute_line(so_detail, update_modified=True)
	# Not recompute_line's answer: on its stock-walk fallback it names every DN on the line.
	moved = {
		dn
		for row, (dn, amt) in _billed_amounts(so_detail).items()
		if abs(amt - before.get(row, (dn, 0.0))[1]) > 1e-6
	}
	if moved:
		_touch_lines([so_detail])
	return sorted(moved | set(line_delivery_notes(so_detail)) if every_dn else moved)


def _refresh(so_detail, names):
	_lock_lines([so_detail])
	refresh_dns(names)


def _in_transaction(fn, *args, retry=(frappe.QueryDeadlockError, frappe.QueryTimeoutError)):
	"""``fn(*args)``, then commit; returns what the committed attempt returned. An error of a ``retry``
	class (by default a deadlock or a lock wait timeout: frappe.db.sql raises them as these classes) is
	rolled back and retried, 3 attempts in all."""
	for attempt in range(3):
		try:
			out = fn(*args)
			frappe.db.commit()
			return out
		except retry:
			frappe.db.rollback()
			if attempt == 2:
				raise


def _billed_amounts(so_detail):
	return {
		r[0]: (r[1], flt(r[2]))
		for r in frappe.db.sql(
			"""select dni.name, dni.parent, dni.billed_amt
			from `tabDelivery Note Item` dni
			join `tabDelivery Note` dn on dn.name = dni.parent
			where dni.so_detail = %s and dn.docstatus = 1 and dn.is_return = 0""",
			so_detail,
		)
	}


# ---- manual -----------------------------------------------------------------------------------
def mark_from(from_date):
	"""Manual backfill, never run by migrate: mark every SO with DNs on or after ``from_date``.
	bench --site <site> execute fuelbuddy_crm.dn_reprice.mark_from --kwargs "{'from_date': '2026-11-01'}" """
	if not from_date:
		frappe.throw(_("From date is required"))
	from_date = getdate(from_date)
	names = _sos_with_dns(from_date)
	mark(names, from_date)
	frappe.db.commit()
	return len(names)
