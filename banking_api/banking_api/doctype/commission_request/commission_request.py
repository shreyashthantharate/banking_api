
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

        # Get logged-in user ID
        logged_in_user = frappe.session.user

        # Trim email domain
        trimmed_user_id = logged_in_user.split("@")[0]

        # Fetch User full name using username field
        user_full_name = frappe.db.get_value(
            "User",
            {"username": trimmed_user_id},
            "full_name",
        )

        if not user_full_name:
            frappe.throw(
                "User not found with username: {0}".format(trimmed_user_id)
            )

        # =========================================
        # PENDING: Maker User + Payment Reference
        # =========================================
        if self.workflow_state == "Pending":

            if not self.commission_date:
                frappe.throw("Commission Date is required.")

            # Set Maker User ID
            frappe.db.set_value(
                "Commission Request",
                self.name,
                "maker_user_id",
                trimmed_user_id,
            )

            self.maker_user_id = trimmed_user_id

            # Set Maker field Description (runtime metadata only)
            self.meta.get_field(
                "maker_user_id"
            ).description = user_full_name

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
                "Maker User ID: {0} ({1}). "
                "Commission Request Reference set for {2} Commission Payment(s)."
                .format(
                    trimmed_user_id,
                    user_full_name,
                    len(payment_docs),
                )
            )

        # =========================================
        # APPROVED: Checker User + Enqueue SJE Workflow
        # =========================================
        elif self.workflow_state == "Approved":

            # Set Checker User ID
            frappe.db.set_value(
                "Commission Request",
                self.name,
                "checker_user_id",
                trimmed_user_id,
            )

            self.checker_user_id = trimmed_user_id

            # Set Checker field Description (runtime metadata only)
            self.meta.get_field(
                "checker_user_id"
            ).description = user_full_name

            if not self.commission_date:
                frappe.throw("Commission Date is required.")

            # Verify linked Commission Payments using BOTH exact filters
            payment_docs = frappe.get_all(
                "Commission Payment",
                filters={
                    "commission_request_reference": self.name,
                    "commission_creation_date": self.commission_date,
                    "docstatus": ("<", 2),
                },
                fields=["name"],
            )

            if not payment_docs:
                frappe.throw(
                    "No Commission Payment found linked with Commission Request {0} "
                    "and Commission Date {1}.".format(
                        self.name,
                        self.commission_date,
                    )
                )

            frappe.db.set_value(
                "Commission Request",
                self.name,
                "execution_status",
                "Pending",
            )
            self.execution_status = "Pending"

            frappe.enqueue(
                "banking_api.banking_api.doctype.commission_request.commission_sje_service.execute_commission_request_workflow",
                queue="long",
                timeout=3600,
                enqueue_after_commit=True,
                job_id=f"cr_sje::{self.name}",
                commission_request_name=self.name,
            )

            frappe.msgprint(
                "Checker User ID: {0} ({1}). "
                "Sahayog Journal Entry execution queued for {2} Commission Payment(s)."
                .format(
                    trimmed_user_id,
                    user_full_name,
                    len(payment_docs),
                )
            )
