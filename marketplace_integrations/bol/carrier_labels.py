# Track & trace from carrier labels (ADR-019). The Shipping Integrations app emits a shipping event for every
# label it makes or voids. These handlers fill in or clear the bol Track & Trace of the bol Delivery Notes the
# event names; the shipment flow (shipments.py) then gets the code to bol.
#
# Registered in hooks.py under shipping_event_handlers: without that app nothing calls them. The event is a
# plain dict (schema 1, its public contract), so nothing here imports from that app. An exception asks the
# app's outbox to deliver the event again later.

import frappe
from frappe import _

from marketplace_integrations.bol import shipments

DOCTYPE = "Delivery Note"
SCHEMA = 1
# The shipping app's carrier name -> bol's transporter code (one of mappers/shipment.TRANSPORTER_CODES).
CARRIER_TRANSPORTERS = {"postnl": "TNT"}


def on_label_created(event: dict):
	"""A label was made for one parcel. bol takes one code per shipment: the first parcel's code is kept."""
	code = _code(event)
	if not code:
		return
	carrier = event.get("carrier")
	transporter = CARRIER_TRANSPORTERS.get(carrier)
	for dn in _delivery_notes(event):
		current = (dn.bol_track_and_trace or "").strip()
		if current == code:
			continue  # delivered again, or filled in by hand already
		if current:
			# Another parcel's code, or one typed by hand: never overwritten.
			dn.add_comment(
				"Comment",
				_(
					"Track & trace {0} of Shipment {1} not used: bol Track & Trace is already {2}, and bol takes one code per shipment. Change it by hand if {0} should be the one."
				).format(code, event.get("shipment"), current),
			)
			continue
		if not transporter:
			dn.add_comment(
				"Comment",
				_(
					"Shipment {0} has a {1} label with track & trace {2}, but there's no bol transporter for {1}. Fill in bol Transporter and bol Track & Trace by hand."
				).format(event.get("shipment"), carrier, code),
			)
			continue
		values = {"bol_track_and_trace": code}
		if dn.bol_transporter_code != transporter:
			values["bol_transporter_code"] = transporter
		dn.db_set(values)
		dn.add_comment(
			"Comment",
			_("bol Track & Trace {0} filled in from the carrier label of Shipment {1}.").format(
				code, event.get("shipment")
			),
		)
		# Pending: on_shipment_success sends the code once bol has the shipment. Failed or Unknown: the next
		# attempt POSTs it with the shipment. Confirmed: it's added to bol's transport now (after commit).
		if dn.bol_shipment_status == shipments.CONFIRMED:
			shipments.enqueue_transport(dn.name)


def on_label_voided(event: dict):
	"""A parcel's label was voided: its code is taken off the Delivery Note, so the next label can fill it in."""
	code = _code(event)
	if not code:
		return
	for dn in _delivery_notes(event):
		if (dn.bol_track_and_trace or "").strip() != code:
			continue
		dn.db_set("bol_track_and_trace", None)
		if dn.bol_shipment_status == shipments.CONFIRMED:
			message = _(
				"The label with track & trace {0} (Shipment {1}) was voided and the code taken off this Delivery Note. bol may already have it: if the parcel ships with another label, correct the code in the bol seller dashboard."
			)
		else:
			message = _("Track & trace {0} cleared: its label (Shipment {1}) was voided.")
		dn.add_comment("Comment", message.format(code, event.get("shipment")))


def _code(event: dict) -> str | None:
	"""The event's tracking number when this feature acts on it, else None."""
	settings = shipments._settings()
	if not (shipments.shipments_on(settings) and settings.track_and_trace_from_labels):
		return None
	if event.get("schema") != SCHEMA:
		# A new schema may rename fields: retried (and alerted on when Dead) until this code supports it.
		raise ValueError(f"Unsupported shipping event schema {event.get('schema')!r}; expected {SCHEMA}")
	if event.get("is_return"):
		return None  # a return's references are the original's Delivery Notes
	return (event.get("tracking_number") or "").strip() or None


def _delivery_notes(event: dict):
	"""The submitted Delivery Notes of the event whose items you ship yourself for a bol order, locked."""
	for name in (event.get("references") or {}).get("delivery_notes") or []:
		if not frappe.db.exists(DOCTYPE, name):
			continue
		# Locked like confirm_shipment does, so a running confirmation sees the code or runs after it.
		dn = frappe.get_doc(DOCTYPE, name, for_update=True)
		if dn.docstatus != 1 or dn.is_return or not dn.bol_order_id:
			continue
		# A bol label (Verzenden via bol, labels.py) carries its own code, as do items bol ships.
		if dn.bol_shipping_label_id or not shipments.ships_itself(shipments.shipment_lines(dn)):
			continue
		yield dn
