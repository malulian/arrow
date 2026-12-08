# Copyright (c) 2026, osher and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.utils import today, now_datetime, time_diff_in_hours, get_time, fmt_money


class WorkReport(Document):
	def autoname(self):
		"""Naming handled by Frappe expression (WR-YYYY-#####)"""
		pass

	def before_save(self):
		"""Set report_number after name is assigned"""
		if self.is_new() and self.name:
			self.report_number = self.name
	
	def validate(self):
		"""Validate work report"""
		self.calculate_total_hours()
		self.calculate_part_line_totals()
		self.validate_parts_availability()
		self.check_duplicate_parts()
	
	def get_currency(self):
		"""Currency of the money figures printed on this report.

		Read from System Settings (the site currency) instead of hardcoding a
		symbol: the same template runs on sites whose currency is not ILS, and a
		hardcoded symbol on a USD site under-states every part price.
		"""
		return (
			frappe.db.get_single_value("System Settings", "currency")
			or frappe.db.get_default("currency")
			or "USD"
		)

	def money(self, amount, currency=None):
		"""Format an amount with the site currency symbol, e.g. '$ 3,300.00'."""
		return fmt_money(amount or 0, currency=currency or self.get_currency())

	def calculate_part_line_totals(self):
		"""Calculate line_total for each part used"""
		if not self.parts_used:
			return
		for part in self.parts_used:
			unit_price = part.unit_price or 0
			qty = part.quantity_used or 0
			part.line_total = round(unit_price * qty, 2)
	
	def calculate_total_hours(self):
		"""Calculate total hours from start and end time"""
		if self.start_time and self.end_time:
			start = get_time(self.start_time)
			end = get_time(self.end_time)
			
			# Calculate difference in minutes
			start_minutes = start.hour * 60 + start.minute
			end_minutes = end.hour * 60 + end.minute
			
			# Handle overnight work
			if end_minutes < start_minutes:
				end_minutes += 24 * 60
			
			diff_minutes = end_minutes - start_minutes
			self.total_hours = round(diff_minutes / 60, 2)
			
			# Set HH:MM display format
			hours = diff_minutes // 60
			minutes = diff_minutes % 60
			self.total_hours_display = f"{hours:02d}:{minutes:02d}"
	
	def check_duplicate_parts(self):
		"""Check if parts were already reported by another technician for same aircraft/time"""
		if not self.parts_used:
			return
		
		# Skip if user already confirmed
		if self.duplicate_parts_confirmed:
			return
		
		# Find overlapping work reports for same aircraft on same date
		overlapping_reports = frappe.get_all(
			'Work Report',
			filters={
				'work_date': self.work_date,
				'aircraft': self.aircraft,
				'name': ['!=', self.name or ''],
				'docstatus': ['<', 2]  # Not cancelled
			},
			fields=['name', 'technician', 'start_time', 'end_time']
		)
		
		if not overlapping_reports:
			return
		
		# Check if times overlap
		my_start = get_time(self.start_time)
		my_end = get_time(self.end_time)
		my_start_mins = my_start.hour * 60 + my_start.minute
		my_end_mins = my_end.hour * 60 + my_end.minute
		if my_end_mins < my_start_mins:
			my_end_mins += 24 * 60
		
		duplicate_parts = []
		
		for report in overlapping_reports:
			# Check time overlap
			other_start = get_time(report.start_time)
			other_end = get_time(report.end_time)
			other_start_mins = other_start.hour * 60 + other_start.minute
			other_end_mins = other_end.hour * 60 + other_end.minute
			if other_end_mins < other_start_mins:
				other_end_mins += 24 * 60
			
			# Check if times overlap
			if not (my_end_mins <= other_start_mins or my_start_mins >= other_end_mins):
				# Times overlap - check for duplicate parts
				other_parts = frappe.get_all(
					'Work Report Part',
					filters={'parent': report.name},
					fields=['part', 'part_number', 'quantity_used']
				)
				
				for my_part in self.parts_used:
					for other_part in other_parts:
						if my_part.part == other_part.part:
							technician_name = frappe.db.get_value('User', report.technician, 'full_name') or report.technician
							duplicate_parts.append({
								'part': my_part.part_number or my_part.part,
								'other_report': report.name,
								'other_technician': technician_name
							})
		
		if duplicate_parts:
			# Store duplicate info for client-side confirmation
			self._duplicate_parts_warning = duplicate_parts
	
	def validate_parts_availability(self):
		"""Check if requested parts are available in inventory"""
		if not self.parts_used:
			return
		
		insufficient = []
		for part in self.parts_used:
			if part.part:
				available = frappe.db.get_value('Inventory Item', part.part, 'quantity') or 0
				if part.quantity_used > available:
					item_name = frappe.db.get_value('Inventory Item', part.part, 'item_name')
					insufficient.append(f"{item_name}: requested {part.quantity_used}, available {available}")
		
		if insufficient:
			frappe.throw(
				f"Insufficient inventory for the following parts:\n" + "\n".join(insufficient),
				title="Insufficient Inventory"
			)
	
	def on_submit(self):
		"""Actions on submit"""
		self.deduct_parts_from_inventory()
		if self._monthly_report_mode():
			# Monthly consolidated mode: skip per-report emails; one xlsx
			# per aircraft is emailed by the monthly scheduler instead.
			return
		self.send_parts_notification()
		self.send_work_report_notification()

	@staticmethod
	def _monthly_report_mode():
		"""True when ARROW MX Settings.monthly_report_mode is ON (default OFF)."""
		try:
			return bool(frappe.db.get_single_value("ARROW MX Settings", "monthly_report_mode"))
		except Exception:
			return False
	
	def deduct_parts_from_inventory(self):
		"""Deduct used parts from inventory"""
		if not self.parts_used:
			return
		
		for part in self.parts_used:
			if part.part and part.quantity_used > 0:
				# Check if already deducted (prevent duplicate deduction)
				existing_transaction = frappe.db.exists(
					'Inventory Transaction',
					{
						'reference_doctype': 'Work Report',
						'reference_name': self.name,
						'inventory_item': part.part,
						'transaction_type': 'Withdraw'
					}
				)
				
				if existing_transaction:
					# Already deducted, skip
					continue
				
				# Deduct from Inventory Item
				inv_item = frappe.get_doc('Inventory Item', part.part)
				inv_item.quantity = (inv_item.quantity or 0) - part.quantity_used
				inv_item.last_withdrawal_date = today()
				inv_item.save(ignore_permissions=True)
				
				# Create transaction record
				frappe.get_doc({
					'doctype': 'Inventory Transaction',
					'inventory_item': part.part,
					'transaction_type': 'Withdraw',
					'quantity': part.quantity_used,
					'reference_doctype': 'Work Report',
					'reference_name': self.name,
					'notes': f'Used in Work Report {self.name} on aircraft {self.aircraft}'
				}).insert(ignore_permissions=True)
	
	def send_parts_notification(self):
		"""Send email notification when parts are used"""
		if not self.parts_used or len(self.parts_used) == 0:
			return
		
		# Get notification recipient - use Administrator email
		try:
			recipient = frappe.db.get_value('User', 'Administrator', 'email')
			if not recipient:
				# Fallback to first System Manager
				system_managers = frappe.get_all('Has Role', 
					filters={'role': 'System Manager', 'parenttype': 'User'},
					fields=['parent'],
					limit=1
				)
				if system_managers:
					recipient = frappe.db.get_value('User', system_managers[0].parent, 'email')
			
			if not recipient:
				# No recipient found, skip notification
				return
		except Exception:
			# If error, skip notification silently
			return
		
		# Build parts table
		parts_html = ""
		unpriced = []
		for part in self.parts_used:
			unit_price = part.unit_price or 0
			qty = part.quantity_used or 0
			line_total = part.line_total or (unit_price * qty)
			if not unit_price:
				unpriced.append(part.part_number or part.part or "N/A")
			parts_html += f"""
			<tr>
				<td>{part.part_number or 'N/A'}</td>
				<td>{qty}</td>
				<td>{self.money(unit_price)}</td>
				<td>{self.money(line_total)}</td>
			</tr>
			"""

		# Only ask accounting to update prices when something is actually unpriced:
		# the old unconditional line nagged on every single report, including the
		# ones whose parts were already priced from inventory.
		price_note = ""
		if unpriced:
			price_note = (
				"<p><b>Parts still without a price:</b> "
				+ ", ".join(unpriced)
				+ ".<br>Please update part prices for accounting "
				+ "(Price Manager can correct them on the submitted report).</p>"
			)

		subject = f"Work Report {self.name} - Parts Used on {self.aircraft}"
		message = f"""
		<h3>Work Report with Parts Used</h3>
		<p>A work report has been submitted with parts usage:</p>
		<table border="1" cellpadding="5" style="border-collapse: collapse;">
			<tr><td><b>Report Number:</b></td><td>{self.name}</td></tr>
			<tr><td><b>Aircraft:</b></td><td>{self.aircraft}</td></tr>
			<tr><td><b>Technician:</b></td><td>{self.technician}</td></tr>
			<tr><td><b>Work Date:</b></td><td>{self.work_date}</td></tr>
			<tr><td><b>Total Hours:</b></td><td>{self.total_hours}</td></tr>
		</table>
		
		<h4>Parts Used:</h4>
		<table border="1" cellpadding="5" style="border-collapse: collapse;">
			<tr><th>Part Number</th><th>Quantity</th><th>Unit Price</th><th>Line Total</th></tr>
			{parts_html}
		</table>
		
		{price_note}
		<p><a href="{frappe.utils.get_url_to_form('Work Report', self.name)}">Click here to view report</a></p>
		"""
		
		try:
			frappe.sendmail(
				recipients=[recipient],
				subject=subject,
				message=message,
				reference_doctype='Work Report',
				reference_name=self.name
			)
		except Exception as e:
			frappe.log_error(f"Failed to send parts notification: {str(e)}", "Work Report Email")

	def send_work_report_notification(self):
		"""Send email notification with PDF when a new work report is submitted"""
		# Get recipients from ARROW MX Settings
		try:
			settings = frappe.get_doc("ARROW MX Settings")
			recipients = []
			if settings.work_report_recipients:
				for recipient in settings.work_report_recipients:
					if recipient.email:
						recipients.append(recipient.email)
			
			if not recipients:
				# Fallback: no recipients configured, skip notification
				return
		except Exception:
			# Settings not created yet, skip notification
			return
		
		# Get technician full name
		technician_name = frappe.db.get_value('User', self.technician, 'full_name') or self.technician

		# Currency of every money figure below (email + PDF) — site currency, never hardcoded
		currency = self.get_currency()
		
		# Build parts list HTML (with prices)
		parts_html = ""
		grand_total = 0
		if self.parts_used and len(self.parts_used) > 0:
			parts_html += """
			<table border="1" cellpadding="5" style="border-collapse: collapse; width: 100%; margin-top: 5px;" dir="rtl">
				<tr style="background: #f0f0f0;"><th>מספר חלק</th><th>כמות</th><th>מחיר יחידה</th><th>סה\"כ</th></tr>
			"""
			for part in self.parts_used:
				part_number = part.part_number or 'N/A'
				quantity = part.quantity_used or 0
				unit_price = part.unit_price or 0
				line_total = part.line_total or (unit_price * quantity)
				grand_total += line_total
				parts_html += f"<tr><td>{part_number}</td><td>{quantity}</td><td>{self.money(unit_price, currency)}</td><td>{self.money(line_total, currency)}</td></tr>"
			parts_html += f'<tr style="font-weight: bold; background: #e8f5e9;"><td colspan="3">סה"כ חלקים: ({currency})</td><td>{self.money(grand_total, currency)}</td></tr>'
			parts_html += "</table>"
		else:
			parts_html = "<p>לא נצרכו חלקים</p>"
		
		# Build email message in Hebrew
		message = f"""
		<div dir="rtl" style="font-family: Arial, sans-serif;">
			<p>שלום,</p>
			
			<p>התקבל דיווח עבודה חדש מספר: <strong>{self.name}</strong> על מטוס: <strong>{self.aircraft}</strong></p>
			
			<p>טכנאי: <strong>{technician_name}</strong></p>
			
			<p>כמות שעות עבודה: <strong>{self.total_hours_display or self.total_hours}</strong></p>
			
			<p>חלקים שנצרכו:</p>
			{parts_html}
			
			<p><strong>סה"כ עלות חלקים: {self.money(grand_total, currency)} ({currency})</strong></p>
			
			<p>מצורף דוח העבודה ב-PDF.</p>
			
			<p><a href="{frappe.utils.get_url_to_form('Work Report', self.name)}">לחץ כאן לצפייה בדוח</a></p>
			
			<p>בברכה,</p>
			<p>Arrow Aviation MX System</p>
		</div>
		"""
		
		# Generate PDF
		pdf_content = None
		try:
			from frappe.utils.pdf import get_pdf
			
			# Build PDF HTML
			work_types = []
			if self.oxygen_fill:
				work_types.append("מילוי חמצן (Oxygen Fill)")
			if self.nitrogen_fill:
				work_types.append("מילוי חנקן (Nitrogen Fill)")
			if self.tks_fill:
				work_types.append("מילוי TKS")
			if self.hydraulic_oil_fill:
				work_types.append("מילוי שמן הידראולי (Hydraulic Oil)")
			if self.gpu_usage:
				work_types.append(f"GPU ({self.gpu_hours or 0} hours)")
			if self.wi_di:
				work_types.append("WI/DI")
			
			work_types_html = "<br>".join(work_types) if work_types else "לא צוין"
			
			parts_pdf_html = ""
			pdf_grand_total = 0
			if self.parts_used and len(self.parts_used) > 0:
				parts_pdf_html = """
				<table border="1" cellpadding="5" style="border-collapse: collapse; width: 100%;">
					<tr style="background: #f5f5f5;"><th>מספר חלק</th><th>כמות</th><th>מחיר יחידה</th><th>סה"כ</th></tr>
				"""
				for part in self.parts_used:
					p_unit_price = part.unit_price or 0
					p_qty = part.quantity_used or 0
					p_line_total = part.line_total or (p_unit_price * p_qty)
					pdf_grand_total += p_line_total
					parts_pdf_html += f"<tr><td>{part.part_number or 'N/A'}</td><td>{p_qty}</td><td>{self.money(p_unit_price, currency)}</td><td>{self.money(p_line_total, currency)}</td></tr>"
				parts_pdf_html += f'<tr style="font-weight: bold; background: #e8f5e9;"><td colspan="3">סה"כ חלקים: ({currency})</td><td>{self.money(pdf_grand_total, currency)}</td></tr>'
				parts_pdf_html += "</table>"
			else:
				parts_pdf_html = "<p>לא נצרכו חלקים</p>"
			
			pdf_html = f"""
			<!DOCTYPE html>
			<html dir="rtl">
			<head>
				<style>
					body {{ font-family: Arial, sans-serif; margin: 40px; }}
					h1 {{ color: #333; border-bottom: 2px solid #333; padding-bottom: 10px; text-align: center; }}
					.info-table {{ width: 100%; margin: 20px 0; }}
					.info-table td {{ padding: 8px; border-bottom: 1px solid #ddd; }}
					.label {{ font-weight: bold; width: 30%; }}
					.section {{ margin: 20px 0; }}
					.section-title {{ font-weight: bold; font-size: 14px; margin-bottom: 10px; border-bottom: 1px solid #333; }}
					.signature-box {{ border: 1px solid #333; padding: 10px; min-height: 80px; margin-top: 10px; }}
				</style>
			</head>
			<body>
				<h1>דוח עבודה</h1>
				
				<table class="info-table">
					<tr><td class="label">מספר דוח:</td><td>{self.name}</td></tr>
					<tr><td class="label">תאריך עבודה:</td><td>{self.work_date}</td></tr>
					<tr><td class="label">מטוס:</td><td>{self.aircraft}</td></tr>
					<tr><td class="label">טכנאי:</td><td>{technician_name}</td></tr>
					<tr><td class="label">שעת התחלה:</td><td>{self.start_time}</td></tr>
					<tr><td class="label">שעת סיום:</td><td>{self.end_time}</td></tr>
					<tr><td class="label">סה"כ שעות:</td><td>{self.total_hours_display or self.total_hours}</td></tr>
				</table>
				
				<div class="section">
					<div class="section-title">עבודה שבוצעה</div>
					{work_types_html}
				</div>
				
				<div class="section">
					<div class="section-title">חלקים שנצרכו</div>
					{parts_pdf_html}
				</div>
				
				<div class="section">
					<div class="section-title">הערות</div>
					{self.notes or 'אין הערות'}
				</div>
				
				<div class="section">
					<div class="section-title">חתימת טכנאי</div>
					<div class="signature-box">
						{f'<img src="{self.signature}" style="max-height: 60px;">' if self.signature else 'לא נחתם'}
					</div>
				</div>
			</body>
			</html>
			"""
			
			pdf_content = get_pdf(pdf_html)
		except Exception as e:
			frappe.log_error(f"Failed to generate PDF for {self.name}: {str(e)}", "Work Report PDF Error")
		
		# Send email
		subject = f"דוח עבודה חדש: {self.name} - {self.aircraft}"
		
		try:
			attachments = []
			if pdf_content:
				attachments.append({
					'fname': f"Work_Report_{self.name}.pdf",
					'fcontent': pdf_content
				})
			
			frappe.sendmail(
				recipients=recipients,
				subject=subject,
				message=message,
				attachments=attachments,
				reference_doctype='Work Report',
				reference_name=self.name
			)
		except Exception as e:
			frappe.log_error(f"Failed to send work report notification for {self.name}: {str(e)}", "Work Report Email Error")


@frappe.whitelist()
def check_duplicate_parts_api(work_date, aircraft, start_time, end_time, parts, current_name=None):
	"""Check for duplicate parts before saving - returns warning if found"""
	import json
	
	if isinstance(parts, str):
		parts = json.loads(parts)
	
	if not parts:
		return {'has_duplicates': False}
	
	# Find overlapping work reports for same aircraft on same date
	filters = {
		'work_date': work_date,
		'aircraft': aircraft,
		'docstatus': ['<', 2]
	}
	if current_name:
		filters['name'] = ['!=', current_name]
	
	overlapping_reports = frappe.get_all(
		'Work Report',
		filters=filters,
		fields=['name', 'technician', 'start_time', 'end_time']
	)
	
	if not overlapping_reports:
		return {'has_duplicates': False}
	
	# Parse times
	my_start = get_time(start_time)
	my_end = get_time(end_time)
	my_start_mins = my_start.hour * 60 + my_start.minute
	my_end_mins = my_end.hour * 60 + my_end.minute
	if my_end_mins < my_start_mins:
		my_end_mins += 24 * 60
	
	duplicate_parts = []
	
	for report in overlapping_reports:
		other_start = get_time(report.start_time)
		other_end = get_time(report.end_time)
		other_start_mins = other_start.hour * 60 + other_start.minute
		other_end_mins = other_end.hour * 60 + other_end.minute
		if other_end_mins < other_start_mins:
			other_end_mins += 24 * 60
		
		# Check if times overlap
		if not (my_end_mins <= other_start_mins or my_start_mins >= other_end_mins):
			other_parts = frappe.get_all(
				'Work Report Part',
				filters={'parent': report.name},
				fields=['part', 'part_number']
			)
			
			for my_part in parts:
				part_name = my_part.get('part')
				if part_name:
					for other_part in other_parts:
						if part_name == other_part.part:
							technician_name = frappe.db.get_value('User', report.technician, 'full_name') or report.technician
							duplicate_parts.append({
								'part': other_part.part_number or part_name,
								'other_report': report.name,
								'other_technician': technician_name
							})
	
	if duplicate_parts:
		return {
			'has_duplicates': True,
			'duplicates': duplicate_parts
		}
	
	return {'has_duplicates': False}


@frappe.whitelist()
def generate_work_report_pdf(report_name):
	"""Generate PDF for work report"""
	report = frappe.get_doc('Work Report', report_name)
	
	# Build work types HTML
	work_types = []
	if report.oxygen_fill:
		work_types.append("מילוי חמצן (Oxygen Fill)")
	if report.nitrogen_fill:
		work_types.append("מילוי חנקן (Nitrogen Fill)")
	if report.tks_fill:
		work_types.append("מילוי TKS")
	if report.hydraulic_oil_fill:
		work_types.append("מילוי שמן הידראולי (Hydraulic Oil)")
	if report.gpu_usage:
		work_types.append(f"GPU ({report.gpu_hours or 0} hours)")
	if report.wi_di:
		work_types.append("WI/DI")
	
	work_types_html = "<br>".join(work_types) if work_types else "None specified"
	
	# Build parts table
	parts_html = ""
	if report.parts_used:
		parts_html = """
		<table border="1" cellpadding="5" style="border-collapse: collapse; width: 100%;">
			<tr style="background: #f5f5f5;"><th>Part Number</th><th>Quantity</th></tr>
		"""
		for part in report.parts_used:
			parts_html += f"<tr><td>{part.part_number or 'N/A'}</td><td>{part.quantity_used}</td></tr>"
		parts_html += "</table>"
	else:
		parts_html = "<p>No parts used</p>"
	
	# Get technician full name
	technician_name = frappe.db.get_value('User', report.technician, 'full_name') or report.technician
	
	html = f"""
	<!DOCTYPE html>
	<html>
	<head>
		<style>
			body {{ font-family: Arial, sans-serif; margin: 40px; }}
			h1 {{ color: #333; border-bottom: 2px solid #333; padding-bottom: 10px; text-align: center; }}
			.info-table {{ width: 100%; margin: 20px 0; }}
			.info-table td {{ padding: 8px; border-bottom: 1px solid #ddd; }}
			.label {{ font-weight: bold; width: 30%; }}
			.section {{ margin: 20px 0; }}
			.section-title {{ font-weight: bold; font-size: 14px; margin-bottom: 10px; border-bottom: 1px solid #333; }}
			.signature-box {{ border: 1px solid #333; padding: 10px; min-height: 80px; margin-top: 10px; }}
		</style>
	</head>
	<body>
		<h1>WORK REPORT</h1>
		
		<table class="info-table">
			<tr><td class="label">Report Number:</td><td>{report.name}</td></tr>
			<tr><td class="label">Work Date:</td><td>{report.work_date}</td></tr>
			<tr><td class="label">Aircraft:</td><td>{report.aircraft}</td></tr>
			<tr><td class="label">Technician:</td><td>{technician_name}</td></tr>
			<tr><td class="label">Start Time:</td><td>{report.start_time}</td></tr>
			<tr><td class="label">End Time:</td><td>{report.end_time}</td></tr>
			<tr><td class="label">Total Hours:</td><td>{report.total_hours}</td></tr>
		</table>
		
		<div class="section">
			<div class="section-title">Work Performed</div>
			{work_types_html}
		</div>
		
		<div class="section">
			<div class="section-title">Parts Used</div>
			{parts_html}
		</div>
		
		<div class="section">
			<div class="section-title">Notes</div>
			{report.notes or 'None'}
		</div>
		
		<div class="section">
			<div class="section-title">Technician Signature</div>
			<div class="signature-box">
				{f'<img src="{report.signature}" style="max-height: 60px;">' if report.signature else 'Not signed'}
			</div>
		</div>
	</body>
	</html>
	"""
	
	# Generate PDF
	from frappe.utils.pdf import get_pdf
	pdf_content = get_pdf(html)
	
	# Save to files
	file_name = f"Work_Report_{report.name}.pdf"
	file_doc = frappe.get_doc({
		'doctype': 'File',
		'file_name': file_name,
		'content': pdf_content,
		'attached_to_doctype': 'Work Report',
		'attached_to_name': report.name,
		'is_private': 0
	})
	file_doc.save(ignore_permissions=True)
	
	return {
		'success': True,
		'file_url': file_doc.file_url,
		'message': 'Work Report PDF generated successfully'
	}


@frappe.whitelist()
def send_report_email(report_name, recipient_email):
	"""Send work report PDF to specified email"""
	result = generate_work_report_pdf(report_name)
	
	if not result.get('success'):
		return {'success': False, 'message': 'Failed to generate PDF'}
	
	report = frappe.get_doc('Work Report', report_name)
	
	subject = f"Work Report {report_name} - {report.aircraft} - {report.work_date}"
	message = f"""
	<p>Please find attached the work report for:</p>
	<ul>
		<li><strong>Aircraft:</strong> {report.aircraft}</li>
		<li><strong>Date:</strong> {report.work_date}</li>
		<li><strong>Technician:</strong> {report.technician}</li>
		<li><strong>Total Hours:</strong> {report.total_hours}</li>
	</ul>
	"""
	
	try:
		file_doc = frappe.get_doc('File', {'file_url': result['file_url']})
		frappe.sendmail(
			recipients=[recipient_email],
			subject=subject,
			message=message,
			attachments=[{
				'fname': f"Work_Report_{report_name}.pdf",
				'fcontent': file_doc.get_content()
			}],
			reference_doctype='Work Report',
			reference_name=report_name
		)
		return {'success': True, 'message': f'Report sent to {recipient_email}'}
	except Exception as e:
		frappe.log_error(str(e), "Send Work Report Email")
		return {'success': False, 'message': str(e)}


@frappe.whitelist()
def fix_inventory_for_submitted_reports(submit_drafts=False):
	"""Fix inventory deduction for all submitted work reports that are missing inventory transactions
	
	Args:
		submit_drafts: If True, will also submit draft reports with parts and deduct inventory
	"""
	
	# Get reports based on parameter
	if submit_drafts:
		# Get all draft reports (0) and submitted reports (1)
		all_reports = frappe.get_all(
			'Work Report',
			filters={'docstatus': ['in', [0, 1]]},
			fields=['name', 'aircraft', 'work_date', 'docstatus']
		)
	else:
		# Get only submitted work reports
		all_reports = frappe.get_all(
			'Work Report',
			filters={'docstatus': 1},  # 1 = Submitted
			fields=['name', 'aircraft', 'work_date', 'docstatus']
		)
	
	reports_fixed = 0
	reports_submitted = 0
	parts_deducted = 0
	errors = []
	
	for report_data in all_reports:
		try:
			report = frappe.get_doc('Work Report', report_data.name)
			
			if not report.parts_used:
				continue
			
			# If report is draft and submit_drafts is True, submit it first
			if report.docstatus == 0 and submit_drafts:
				try:
					report.submit()
					reports_submitted += 1
					# The on_submit hook will handle inventory deduction
					# Skip to next report since deduction is done
					reports_fixed += 1
					continue
				except Exception as e:
					error_msg = f"Error submitting draft report {report.name}: {str(e)}"
					errors.append(error_msg)
					frappe.log_error(error_msg, "Submit Draft Report")
					continue
			
			# Only process submitted reports for fixing inventory
			if report.docstatus != 1:
				continue
			
			report_has_missing_deductions = False
			
			for part in report.parts_used:
				if not part.part or part.quantity_used <= 0:
					continue
				
				# Check if this part was already deducted
				existing_transaction = frappe.db.exists(
					'Inventory Transaction',
					{
						'reference_doctype': 'Work Report',
						'reference_name': report.name,
						'inventory_item': part.part,
						'transaction_type': 'Withdraw'
					}
				)
				
				if existing_transaction:
					# Already deducted
					continue
				
				# This part needs to be deducted
				report_has_missing_deductions = True
				
				# Get inventory item
				inv_item = frappe.get_doc('Inventory Item', part.part)
				
				# Deduct from inventory
				inv_item.quantity = (inv_item.quantity or 0) - part.quantity_used
				inv_item.last_withdrawal_date = today()
				inv_item.save(ignore_permissions=True)
				
				# Create transaction record
				frappe.get_doc({
					'doctype': 'Inventory Transaction',
					'inventory_item': part.part,
					'transaction_type': 'Withdraw',
					'quantity': part.quantity_used,
					'reference_doctype': 'Work Report',
				'reference_name': report.name,
				'notes': f'Used in Work Report {report.name} on aircraft {report.aircraft} (Fixed by script)'
			}).insert(ignore_permissions=True)
			
			parts_deducted += 1
		
			if report_has_missing_deductions:
				reports_fixed += 1
				
		except Exception as e:
			error_msg = f"Error processing report {report_data.name}: {str(e)}"
			errors.append(error_msg)
			frappe.log_error(error_msg, "Fix Inventory Deduction")
	
	# Commit changes
	frappe.db.commit()
	
	return {
		'success': True,
		'reports_fixed': reports_fixed,
		'reports_submitted': reports_submitted,
		'parts_deducted': parts_deducted,
		'total_reports_checked': len(all_reports),
		'errors': errors
	}


@frappe.whitelist()
def update_part_prices(work_report, prices):
	"""Correct part prices on a Work Report from the report form.

	`prices` is a JSON list of {"row": <Work Report Part name>, "unit_price": <number>}.

	Why a row-level API instead of an editable grid cell on a submitted report:
	the parts table itself is not `allow_on_submit`, so Frappe keeps the grid
	read-only after submission; flipping the table to allow-on-submit would also
	enable adding/removing part rows on a submitted report, and those rows are
	never deducted from inventory. This keeps the change to the price and the
	line total, and records a Comment so accounting can audit who set what.
	"""
	roles = set(frappe.get_roles())
	if not (roles & {"Price Manager", "System Manager"}):
		frappe.throw("Only a Price Manager can update part prices.", frappe.PermissionError)

	doc = frappe.get_doc("Work Report", work_report)
	if doc.docstatus == 2:
		frappe.throw(f"Work Report {doc.name} is cancelled - prices cannot be changed.")

	if isinstance(prices, str):
		prices = frappe.parse_json(prices)
	prices = prices or []

	rows = {row.name: row for row in doc.parts_used}
	updated = []
	for entry in prices:
		entry = entry or {}
		row = rows.get(entry.get("row"))
		if not row:
			continue
		try:
			unit_price = round(float(entry.get("unit_price") or 0), 2)
		except (TypeError, ValueError):
			frappe.throw(f"Invalid price for {row.part_number or row.part}: {entry.get('unit_price')!r}")
		if unit_price < 0:
			frappe.throw(f"Price for {row.part_number or row.part} cannot be negative.")

		qty = float(row.quantity_used or 0)
		line_total = round(unit_price * qty, 2)
		old_price = float(row.unit_price or 0)
		if unit_price == old_price and line_total == float(row.line_total or 0):
			continue

		# Direct child-row write: the field is allow_on_submit, but the parent
		# save path would re-run the whole document (and its stock guards) for a
		# price correction.
		frappe.db.set_value(
			"Work Report Part",
			row.name,
			{"unit_price": unit_price, "line_total": line_total},
		)
		updated.append({
			"row": row.name,
			"part_number": row.part_number or row.part,
			"from": old_price,
			"to": unit_price,
			"line_total": line_total,
		})

	if updated:
		summary = "; ".join(
			f"{u['part_number']}: {u['from']:.2f} -> {u['to']:.2f}" for u in updated
		)
		doc.add_comment("Comment", text=f"Part prices updated: {summary}")

	return {"success": True, "updated": updated, "currency": doc.get_currency()}
