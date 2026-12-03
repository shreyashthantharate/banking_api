
# Copyright (c) 2026, Talib Sheikh and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class CommissionRequest(Document):

    def on_update(self):

        # Get previous document state
        previous_doc = self.get_doc_before_save()

        previous_state = (
            previous_doc.workflow_state if previous_doc else None
        )

        # Execute only when workflow state changes
        if previous_state == self.workflow_state:
            return

        # =========================================
        # PENDING: Maker User + Payment Reference
        # =========================================
        if self.workflow_state == "Pending":

            if not self.commission_date:
                frappe.throw("Commission Date is required.")

            logged_in_user = frappe.session.user

            # Set Maker User ID
            frappe.db.set_value(
                "Commission Request",
                self.name,
                "maker_user_id",
                logged_in_user,
            )

            self.maker_user_id = logged_in_user

            # Find matching Commission Payments
            payment_docs = frappe.get_all(
                "Commission Payment",
                filters={
                    "commission_creation_date": self.commission_date,
                    "docstatus": ("<", 2),
                },
                fields=["name"],
            )

            if not payment_docs:
                frappe.msgprint(
                    "No Commission Payment found with matching commission creation date."
                )
                return

            # Set Commission Request Reference
            for payment_doc in payment_docs:

                frappe.db.set_value(
                    "Commission Payment",
                    payment_doc.name,
                    "commission_request_reference",
                    self.name,
                )

            frappe.msgprint(
                "Maker User ID and Commission Request Reference updated "
                "for {0} Commission Payment(s)."
                .format(len(payment_docs))
            )

        # =========================================
        # APPROVED: Checker User + Payment Status
        # =========================================
        elif self.workflow_state == "Approved":

            logged_in_user = frappe.session.user

            # Set Checker User ID
            frappe.db.set_value(
                "Commission Request",
                self.name,
                "checker_user_id",
                logged_in_user,
            )

            self.checker_user_id = logged_in_user

            # Find Commission Payments linked with this request
            payment_docs = frappe.get_all(
                "Commission Payment",
                filters={
                    "commission_request_reference": self.name,
                    "docstatus": ("<", 2),
                },
                fields=["name", "payment_status"],
            )

            if not payment_docs:
                frappe.msgprint(
                    "No Commission Payment found linked with this Commission Request."
                )
                return

            updated_count = 0
            skipped_count = 0

            # Update only Due payments
            for payment_doc in payment_docs:

                # Skip Hold, Paid and all other statuses
                if payment_doc.payment_status != "Due":
                    skipped_count += 1
                    continue

                frappe.db.set_value(
                    "Commission Payment",
                    payment_doc.name,
                    "payment_status",
                    "Paid",
                )

                updated_count += 1

            frappe.msgprint(
                "Checker User ID updated successfully. "
                "{0} Commission Payment(s) marked as Paid. "
                "{1} record(s) skipped."
                .format(updated_count, skipped_count)
            )
