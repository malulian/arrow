# Copyright (c) 2026, osher and contributors
# For license information, please see license.txt

"""Regression tests for Work Report parts withdrawal.

The bug these lock down (found live on arrow.airbit.biz, 06/12/2026):
WR-2026-02232 listed the same inventory item on two lines (1 + 2 units) and
withdrew only 1, because the "already deducted?" guard keyed on
(report, inventory item) and ran BEFORE the rows were summed. A second guard
checked availability row by row, so two lines could each pass while their
total exceeded stock.

Every record created here is prefixed WRTEST and is removed before and after
each test, so the suite is safe to run against the live dev site.
"""

import unittest

import frappe
from frappe.exceptions import ValidationError

from arrow.arrow_aviation_mx.doctype.work_report.work_report import (
	fix_inventory_for_submitted_reports,
)


class TestWorkReportPartDeduction(unittest.TestCase):
	PREFIX = 'WRTEST'
	AIRCRAFT = '4X-CUZ'

	def setUp(self):
		frappe.set_user('Administrator')
		# The withdraw path msgprints a low-stock warning; it must never abort a
		# submit, and a test run must not drown in server messages.
		frappe.clear_messages()
		self._cleanup()

	def tearDown(self):
		self._cleanup()

	# --------------------------------------------------------------- fixtures
	def _cleanup(self):
		items = frappe.get_all(
			'Inventory Item',
			filters={'part_number': ['like', f'%{self.PREFIX}%']},
			pluck='name',
		)
		for name in items:
			parents = frappe.get_all(
				'Work Report Part',
				filters={'part': name},
				pluck='parent',
			)
			for parent in set(parents):
				if frappe.db.exists('Work Report', parent):
					doc = frappe.get_doc('Work Report', parent)
					if doc.docstatus == 1:
						doc.cancel()
					frappe.delete_doc('Work Report', parent, force=True, ignore_permissions=True)
			for txn in frappe.get_all(
				'Inventory Transaction',
				filters={'inventory_item': name},
				pluck='name',
			):
				frappe.delete_doc('Inventory Transaction', txn, force=True, ignore_permissions=True)
			frappe.delete_doc('Inventory Item', name, force=True, ignore_permissions=True)
		frappe.db.commit()

	def _item(self, suffix, quantity):
		return frappe.get_doc({
			'doctype': 'Inventory Item',
			'item_name': f'Deduction test item {suffix}',
			'part_number': f'{self.PREFIX}-{suffix}',
			'quantity': quantity,
			'unit': 'EA',
		}).insert(ignore_permissions=True)

	def _report(self, rows, submit=False):
		"""rows: list of (inventory item name, printed P/N, quantity_used)."""
		doc = frappe.get_doc({
			'doctype': 'Work Report',
			'work_date': frappe.utils.today(),
			'aircraft': self.AIRCRAFT,
			'technician': 'Administrator',
			'start_time': '08:00:00',
			'end_time': '10:00:00',
			'parts_used': [
				{'part': item, 'part_number': pn, 'quantity_used': qty}
				for item, pn, qty in rows
			],
		})
		doc.insert(ignore_permissions=True)
		if submit:
			doc.submit()
		return doc

	def _quantity(self, item):
		return float(frappe.db.get_value('Inventory Item', item, 'quantity'))

	def _withdrawals(self, report_name, item):
		return frappe.get_all(
			'Inventory Transaction',
			filters={
				'reference_doctype': 'Work Report',
				'reference_name': report_name,
				'inventory_item': item,
				'transaction_type': 'Withdraw',
			},
			pluck='quantity',
			order_by='creation asc',
		)

	def _one_withdraw(self, report_name, item, qty):
		frappe.get_doc({
			'doctype': 'Inventory Transaction',
			'inventory_item': item,
			'transaction_type': 'Withdraw',
			'quantity': qty,
			'reference_doctype': 'Work Report',
			'reference_name': report_name,
			'notes': 'seeded partial withdrawal (test)',
		}).insert(ignore_permissions=True)
		frappe.db.commit()

	# ------------------------------------------------------------------ tests
	def test_01_same_part_on_two_lines_withdraws_the_sum(self):
		item = self._item('dup', 10)
		report = self._report(
			[(item.name, item.part_number, 1), (item.name, item.part_number, 2)],
			submit=True,
		)
		self.assertEqual(self._quantity(item.name), 7.0)
		self.assertEqual(self._withdrawals(report.name, item.name), [3.0])

	def test_02_rerun_does_not_withdraw_twice(self):
		item = self._item('idem', 10)
		report = self._report(
			[(item.name, item.part_number, 1), (item.name, item.part_number, 2)],
			submit=True,
		)
		doc = frappe.get_doc('Work Report', report.name)
		doc.deduct_parts_from_inventory()
		frappe.db.commit()
		self.assertEqual(self._quantity(item.name), 7.0)
		self.assertEqual(self._withdrawals(report.name, item.name), [3.0])

	def test_03_two_lines_over_stock_are_rejected_by_their_sum(self):
		item = self._item('over', 2)
		with self.assertRaises(ValidationError):
			self._report(
				[(item.name, item.part_number, 2), (item.name, item.part_number, 2)],
				submit=True,
			)
		self.assertEqual(self._quantity(item.name), 2.0)
		self.assertEqual(
			frappe.db.count('Inventory Transaction', {'inventory_item': item.name}), 0
		)

	def test_04_distinct_items_one_row_each_still_withdraw(self):
		first = self._item('solo-a', 5)
		second = self._item('solo-b', 5)
		self._report(
			[(first.name, first.part_number, 3), (second.name, second.part_number, 1)],
			submit=True,
		)
		self.assertEqual(self._quantity(first.name), 2.0)
		self.assertEqual(self._quantity(second.name), 4.0)

	def test_05_submitted_report_re_save_is_not_a_false_shortage(self):
		item = self._item('resave', 3)
		report = self._report(
			[(item.name, item.part_number, 1), (item.name, item.part_number, 2)],
			submit=True,
		)
		# Stock is now 0 and the report still asks for 3: re-saving must not
		# re-check the already-withdrawn units against the depleted stock.
		self.assertEqual(self._quantity(item.name), 0.0)
		doc = frappe.get_doc('Work Report', report.name)
		doc.save(ignore_permissions=True)
		self.assertEqual(self._withdrawals(report.name, item.name), [3.0])

	def test_06_fix_script_pays_only_the_shortfall(self):
		# Reproduce the live state of WR-2026-02232: report lists 1 + 2 units,
		# the old code withdrew 1.
		item = self._item('fix', 10)
		report = self._report(
			[(item.name, item.part_number, 1), (item.name, item.part_number, 2)],
			submit=True,
		)
		for txn in frappe.get_all(
			'Inventory Transaction',
			filters={'reference_name': report.name},
			pluck='name',
		):
			frappe.delete_doc('Inventory Transaction', txn, force=True, ignore_permissions=True)
		frappe.db.set_value('Inventory Item', item.name, 'quantity', 9.0)
		self._one_withdraw(report.name, item.name, 1.0)
		self.assertEqual(self._quantity(item.name), 9.0)

		result = fix_inventory_for_submitted_reports(report_name=report.name)

		self.assertTrue(result['success'], result.get('errors'))
		self.assertEqual(result['parts_deducted'], 1)
		self.assertEqual(self._quantity(item.name), 7.0)
		self.assertEqual(self._withdrawals(report.name, item.name), [1.0, 2.0])

		# Second run is a no-op - the gap is already closed.
		again = fix_inventory_for_submitted_reports(report_name=report.name)
		self.assertEqual(again['parts_deducted'], 0)
		self.assertEqual(self._quantity(item.name), 7.0)
		self.assertEqual(self._withdrawals(report.name, item.name), [1.0, 2.0])

	def test_07_fix_script_on_unknown_report(self):
		result = fix_inventory_for_submitted_reports(report_name='WR-1999-99999')
		self.assertFalse(result['success'])
		self.assertIn('not found', result['message'])
