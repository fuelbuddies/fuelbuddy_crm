# Copyright (c) 2026, Fuelbuddy and contributors
# For license information, please see license.txt

"""Stock Entry.custom_purchase_receipt, a Link to the GRN's Purchase Receipt (IDEV-3685).

The FuelBuddy app sets it on the Stock Entry that books a depot GRN's meter difference. The column
goes in the way add_app_op_key adds its own: alone, ALGORITHM=INSTANT, under a capped metadata-lock
wait, so a long transaction on the table (a repost) cannot queue every Stock Entry query behind the
ALTER; past the cap the ALTER fails having changed nothing. The Custom Field is then registered without
Frappe's table sync. No index: only Frappe's link check reads it, when a Purchase Receipt is cancelled
or deleted. Every step checks first, so after a failure bench migrate finishes what is left.
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_field, create_custom_fields

from fuelbuddy_crm.op_key import OP_KEY_FIELD

LOCK_WAIT_SECONDS = 5
DOCTYPE = "Stock Entry"
TABLE = f"tab{DOCTYPE}"

FIELD = {
	"fieldname": "custom_purchase_receipt",
	"fieldtype": "Link",
	"label": "Purchase Receipt",
	"options": "Purchase Receipt",
	"insert_after": OP_KEY_FIELD,
	"no_copy": 1,
	"read_only": 1,
	"print_hide": 1,
	"description": "Set by the FuelBuddy app on the Stock Entry that books a GRN's meter difference "
	"(IDEV-3685).",
}


def execute():
	if frappe.db.db_type != "mariadb":
		create_custom_fields({DOCTYPE: [FIELD]}, ignore_validate=True)
		return

	if not _has_column():
		previous = frappe.db.sql("select @@session.lock_wait_timeout")[0][0]
		frappe.db.sql("set session lock_wait_timeout = %s", LOCK_WAIT_SECONDS)
		try:
			_add_column()
		finally:
			frappe.db.sql("set session lock_wait_timeout = %s", previous)

	_register_field()


def _add_column():
	statement = (
		f"alter table `{TABLE}` add column if not exists `{FIELD['fieldname']}` "
		f"varchar({frappe.db.VARCHAR_LEN}), algorithm=instant"
	)
	try:
		frappe.db.sql_ddl(statement)
	except Exception:
		print(
			f"add_se_purchase_receipt_link: {statement!r} failed and changed nothing (lock wait capped at "
			f"{LOCK_WAIT_SECONDS}s). The patch is safe to re-run: run bench migrate again."
		)
		raise
	finally:
		frappe.cache.hdel("table_columns", TABLE)


def _has_column():
	return bool(
		frappe.db.sql(
			"""select 1 from information_schema.columns
			where table_schema = database() and table_name = %s and column_name = %s""",
			(TABLE, FIELD["fieldname"]),
		)
	)


def _register_field():
	# With in_create_custom_fields set, Custom Field.on_update skips frappe.db.updatedb (see add_app_op_key).
	previous = frappe.flags.in_create_custom_fields
	frappe.flags.in_create_custom_fields = True
	try:
		# A no-op where the Custom Field is already there (a re-run).
		create_custom_field(DOCTYPE, {**FIELD, "owner": "Administrator"}, ignore_validate=True)
	finally:
		frappe.flags.in_create_custom_fields = previous
	frappe.clear_cache(doctype=DOCTYPE)
