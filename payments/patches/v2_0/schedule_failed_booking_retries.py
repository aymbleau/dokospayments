# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""Schedule a booking retry for the paid sessions whose booking failed before retries existed.

Until now, a failed booking scheduled nothing, so these sessions have no ``next_poll_at`` and
``retry_failed_bookings`` would never pick them up. Sessions whose issue is still inside the retry
window are made due now. Older ones are left as they are, for an operator, and listed in the output.
"""

import frappe
from frappe.utils import add_to_date, now_datetime

from payments.reconcile import BOOKING_RETRY_DAYS, sessions_awaiting_booking_query


def execute():
	now = now_datetime()
	cutoff = add_to_date(now, days=-BOOKING_RETRY_DAYS)

	log, issue, query = sessions_awaiting_booking_query()
	rows = (
		query.select(log.name, issue.creation)
		.where(log.next_poll_at.isnull())
		.orderby(log.name)
		.run(as_dict=True)
	)

	# A session can have several open issues of the same type; its oldest one decides.
	opened = {}
	for row in rows:
		if row.name not in opened or row.creation < opened[row.name]:
			opened[row.name] = row.creation

	scheduled, too_old = [], []
	for name, creation in opened.items():
		if creation < cutoff:
			too_old.append(name)
			continue
		frappe.db.set_value(
			"Payment Session Log",
			name,
			{"next_poll_at": now, "poll_attempts": 0},
			update_modified=False,
		)
		scheduled.append(name)

	if scheduled:
		print(f"Booking retry scheduled for {len(scheduled)} paid session(s): {', '.join(scheduled)}")
	if too_old:
		print(
			f"Not retried, booking failed more than {BOOKING_RETRY_DAYS} days ago "
			f"(book by hand, then resolve the issue): {', '.join(too_old)}"
		)

	return scheduled, too_old
