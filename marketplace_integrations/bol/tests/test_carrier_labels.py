# Track & trace from carrier labels (ADR-019): the Shipping Integrations app's label events, built here as plain
# dicts (its schema-1 contract), fill in the bol Track & Trace. bol is faked as in test_shipments.

from unittest.mock import patch

import frappe

from marketplace_integrations.bol import carrier_labels, shipments
from marketplace_integrations.bol.doctype.bol_settings import bol_settings
from marketplace_integrations.bol.mappers.shipment import TRANSPORTER_CODES
from marketplace_integrations.bol.tests.test_shipments import DN, ShipmentTestCase

CODE = "3SPOSTNL0000042"
SHIPMENT = "SHIP-TEST-0001"


class CarrierLabelTestCase(ShipmentTestCase):
	def setUp(self):
		super().setUp()
		self.settings.track_and_trace_from_labels = 1

	def _event(self, dn, type="label_created", code=CODE, carrier="postnl", **values) -> dict:
		names = [d if isinstance(d, str) else d.name for d in (dn if isinstance(dn, list) else [dn])]
		return {
			"schema": 1,
			"id": "SE-TEST-000001",
			"type": type,
			"occurred_at": "2026-12-03T10:00:00+01:00",
			"shipment": SHIPMENT,
			"is_return": False,
			"return_against": None,
			"parcel": "SP-TEST-0001",
			"carrier": carrier,
			"tracking_number": code,
			"tracking_url": f"https://jouw.postnl.nl/track-and-trace/{code}",
			"status": "PRE_ANNOUNCED",
			"references": {"delivery_notes": names, "si_reference": SHIPMENT},
			**values,
		}

	def _fields(self, dn) -> tuple:
		return frappe.db.get_value(DN, dn.name, ["bol_track_and_trace", "bol_transporter_code"])


class TestSubmit(CarrierLabelTestCase):
	def test_submits_without_a_code_when_labels_bring_it(self):
		dn = self._delivery_note(track_and_trace=None)

		self.assertEqual(self._state(dn), ("Pending", None))

	def test_still_required_without_the_setting(self):
		self.settings.track_and_trace_from_labels = 0
		dn = self._delivery_note(submit=False, track_and_trace=None)

		with self.assertRaisesRegex(frappe.ValidationError, "Track & Trace"):
			dn.submit()


class TestLabelCreated(CarrierLabelTestCase):
	def test_confirmed_shipment_gets_the_code_at_bol(self):
		dn = self._confirmed_dn(track_and_trace=None)
		dn.db_set("bol_transporter_code", "DHL")

		carrier_labels.on_label_created(self._event(dn))

		self.assertEqual(self._fields(dn), (CODE, "TNT"))
		self.assertIn(
			f"bol Track & Trace {CODE} filled in from the carrier label of Shipment {SHIPMENT}.",
			self._comments(dn),
		)
		self.transport_enqueued.assert_called_once_with(dn.name)
		shipments.update_transport(dn.name)
		self.assertEqual(self.bol.puts()[-1][1], {"transporterCode": "TNT", "trackAndTrace": CODE})

	def test_pending_shipment_sends_it_once_bol_has_the_shipment(self):
		dn = self._delivery_note(track_and_trace=None)
		shipments.confirm_shipment(dn.name)

		carrier_labels.on_label_created(self._event(dn))

		self.transport_enqueued.assert_not_called()
		self._finish()
		self.assertEqual(self._state(dn)[0], "Confirmed")
		self.transport_enqueued.assert_called_once_with(dn.name)

	def test_failed_shipment_posts_it_on_retry(self):
		dn = self._delivery_note(track_and_trace=None)
		dn.db_set("bol_shipment_status", shipments.FAILED)

		carrier_labels.on_label_created(self._event(dn))
		shipments.confirm_shipment(dn.name)

		self.assertEqual(self.bol.posts()[-1]["transport"], {"transporterCode": "TNT", "trackAndTrace": CODE})

	def test_delivered_twice_changes_it_once(self):
		dn = self._confirmed_dn(track_and_trace=None)
		event = self._event(dn)

		carrier_labels.on_label_created(event)
		carrier_labels.on_label_created(event)

		self.assertEqual(self._fields(dn)[0], CODE)
		self.assertEqual(len([c for c in self._comments(dn) if CODE in c]), 1)
		self.transport_enqueued.assert_called_once()

	def test_first_parcel_code_is_kept(self):
		dn = self._confirmed_dn(track_and_trace=None)

		carrier_labels.on_label_created(self._event(dn))
		carrier_labels.on_label_created(self._event(dn, code="3SPOSTNL0000043", parcel="SP-TEST-0002"))

		self.assertEqual(self._fields(dn)[0], CODE)
		self.assertIn("3SPOSTNL0000043 of Shipment", self._comments(dn)[-1])
		self.transport_enqueued.assert_called_once()

	def test_code_typed_by_hand_is_kept(self):
		dn = self._confirmed_dn()

		carrier_labels.on_label_created(self._event(dn))

		self.assertEqual(self._fields(dn)[0], "3SBOL0987654321")
		self.assertIn("bol Track & Trace is already 3SBOL0987654321", self._comments(dn)[-1])
		self.transport_enqueued.assert_not_called()

	def test_unknown_carrier_asks_for_a_hand(self):
		dn = self._confirmed_dn(track_and_trace=None)

		carrier_labels.on_label_created(self._event(dn, carrier="dhl"))

		self.assertEqual(self._fields(dn), (None, "TNT"))
		self.assertIn("no bol transporter for dhl", self._comments(dn)[-1])
		self.transport_enqueued.assert_not_called()

	def test_switched_off_does_nothing(self):
		dn = self._confirmed_dn(track_and_trace=None)
		for setting in ("track_and_trace_from_labels", "push_shipments"):
			with self.subTest(setting=setting), patch.dict(self.settings, {setting: 0}):
				carrier_labels.on_label_created(self._event(dn, schema=2))

				self.assertEqual(self._fields(dn)[0], None)
		self.transport_enqueued.assert_not_called()

	def test_newer_schema_is_retried(self):
		dn = self._confirmed_dn(track_and_trace=None)

		with self.assertRaisesRegex(ValueError, "schema 2"):
			carrier_labels.on_label_created(self._event(dn, schema=2))

	def test_left_alone(self):
		vvb = self._delivery_note(submit=False, track_and_trace=None)
		vvb.db_set({"bol_label_status": "Ready", "bol_shipping_label_id": "label-1"})
		vvb.reload()
		vvb.submit()
		bol_ships = self._delivery_note(self._sales_order(party="BOL"), submit=False, track_and_trace=None)
		bol_ships.db_set({"bol_label_status": "Ready", "bol_shipping_label_id": "label-2"})
		bol_ships.reload()
		bol_ships.submit()
		other = self._sales_order()
		frappe.db.set_value("Sales Order", other, "bol_order_id", None)
		not_bol = self._delivery_note(other, track_and_trace=None)
		draft = self._delivery_note(submit=False, track_and_trace=None)
		cases = [vvb, bol_ships, not_bol, draft]

		carrier_labels.on_label_created(self._event([*(dn.name for dn in cases), "MAT-DN-MISSING"]))
		carrier_labels.on_label_created(self._event(cases, is_return=True))

		for dn in cases:
			with self.subTest(dn=dn.name):
				self.assertFalse(self._fields(dn)[0])
		self.transport_enqueued.assert_not_called()


class TestLabelVoided(CarrierLabelTestCase):
	def test_code_is_cleared_so_the_next_label_fills_it_in(self):
		dn = self._delivery_note(track_and_trace=None)
		carrier_labels.on_label_created(self._event(dn))

		carrier_labels.on_label_voided(self._event(dn, type="label_voided", reason="Damaged"))
		carrier_labels.on_label_created(self._event(dn, code="3SPOSTNL0000099"))

		self.assertEqual(self._fields(dn)[0], "3SPOSTNL0000099")
		self.assertIn(f"Track & trace {CODE} cleared", self._comments(dn)[-2])

	def test_confirmed_shipment_points_to_the_seller_dashboard(self):
		dn = self._confirmed_dn(track_and_trace=None)
		carrier_labels.on_label_created(self._event(dn))

		carrier_labels.on_label_voided(self._event(dn, type="label_voided"))

		self.assertEqual(self._fields(dn)[0], None)
		self.assertIn("bol seller dashboard", self._comments(dn)[-1])

	def test_other_code_is_left_alone(self):
		dn = self._confirmed_dn()

		carrier_labels.on_label_voided(self._event(dn, type="label_voided"))

		self.assertEqual(self._fields(dn)[0], "3SBOL0987654321")


class TestSettings(CarrierLabelTestCase):
	def test_needs_push_shipments(self):
		settings = frappe.get_doc("Bol Settings")
		settings.update({"track_and_trace_from_labels": 1, "push_shipments": 0})

		with self.assertRaisesRegex(frappe.ValidationError, "Push Shipments"):
			settings.validate_carrier_labels()

	def test_warns_without_the_shipping_app(self):
		settings = frappe.get_doc("Bol Settings")
		settings.update({"track_and_trace_from_labels": 1, "push_shipments": 1})

		for apps, warned in ((["frappe", bol_settings.SHIPPING_APP], False), (["frappe"], True)):
			with (
				self.subTest(apps=apps),
				patch.object(frappe, "get_installed_apps", return_value=apps),
				patch.object(frappe, "msgprint") as msgprint,
			):
				settings.validate_carrier_labels()

				self.assertEqual(msgprint.called, warned)

	def test_carriers_map_to_bol_transporters(self):
		self.assertLessEqual(set(carrier_labels.CARRIER_TRANSPORTERS.values()), set(TRANSPORTER_CODES))
