# Copyright (c) 2026, Talib Sheikh and contributors
# For license information, please see license.txt

from collections import defaultdict
from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_to_date, cint, now_datetime, nowdate

from banking_api.banking_api.finacle_xfer_service import (
    MAX_FINACLE_ENTRIES,
    build_xfer_trn_add_xml,
    generate_request_uuid,
    get_finacle_config,
    mask_sensitive_xml,
    send_xfer_trn_add_request,
    to_decimal,
    validate_xfer_entries,
    validate_generated_xfer_xml,
)


class SahayogJournalEntry(Document):
    def validate(self):
        self.validate_source_reference()
        self.validate_and_calculate_totals()
        self.validate_api_batches()

    def validate_source_reference(self):
        if self.transaction_type in ("GL Distribution", "SOL Agent Payment") and not self.commission_request:
            frappe.throw(
                _("Source Commission Request is mandatory for {0} Sahayog Journal Entry.").format(
                    self.transaction_type
                )
            )

    def validate_and_calculate_totals(self):
        if not self.account_entries:
            frappe.throw(_("At least one Account Entry is required."))

        total_debit = Decimal("0.00")
        total_credit = Decimal("0.00")

        for idx, row in enumerate(self.account_entries, start=1):
            if not (row.account_number or "").strip():
                frappe.throw(
                    _("Row #{0}: Account Number is required.").format(idx))

            if row.transaction_type not in ("Debit", "Credit"):
                frappe.throw(
                    _("Row #{0}: Transaction Type must be Debit or Credit.").format(
                        idx)
                )

            if not row.value_date:
                row.value_date = self.transaction_date or nowdate()

            amt = to_decimal(row.amount, field_name=f"Row #{idx} Amount")
            if amt <= Decimal("0.00"):
                frappe.throw(
                    _("Row #{0}: Amount must be greater than zero.").format(idx))

            if row.transaction_type == "Debit":
                total_debit += amt
            else:
                total_credit += amt

        self.total_debit = float(total_debit)
        self.total_credit = float(total_credit)
        self.difference_amount = float(total_debit - total_credit)

        if total_debit != total_credit:
            frappe.throw(
                _("Sahayog Journal Entry is unbalanced: Total Debit ({0}) != Total Credit ({1}).").format(
                    total_debit, total_credit
                )
            )

    def validate_api_batches(self):
        batches = defaultdict(list)
        for row in self.account_entries:
            batch_no = cint(row.api_batch_number or 1)
            if batch_no <= 0:
                frappe.throw(_("API Batch Number must be a positive integer."))
            row.api_batch_number = batch_no
            batches[batch_no].append(
                {
                    "account_number": row.account_number,
                    "transaction_type": row.transaction_type,
                    "amount": row.amount,
                    "particular": row.particular,
                    "value_date": row.value_date,
                }
            )

        for batch_no, entries in sorted(batches.items()):
            if len(entries) > MAX_FINACLE_ENTRIES:
                frappe.throw(
                    _("API Batch {0} has {1} entries, exceeding Finacle limit of {2}.").format(
                        batch_no, len(entries), MAX_FINACLE_ENTRIES
                    )
                )
            validate_xfer_entries(entries)

    def on_submit(self):
        if not self.is_submitted_for_execution:
            self.db_set("is_submitted_for_execution", 1, update_modified=False)

    def before_cancel(self):
        if self.finacle_status == "Success" or self.execution_completed:
            frappe.throw(
                _("Cannot cancel a Sahayog Journal Entry that has succeeded in Finacle."))

        for log in self.execution_logs or []:
            if log.execution_status in ("Success", "Reconciliation Required", "Processing"):
                frappe.throw(
                    _(
                        "Cannot cancel Sahayog Journal Entry with execution log in '{0}' status."
                    ).format(log.execution_status)
                )


def _sync_commission_request_sje_detail(sje_doc):
    """Update the matching Commission Request SJE Detail row for this SJE."""
    if not sje_doc.commission_request:
        return

    status_map = {
        "Draft": "Pending",
        "Ready": "Pending",
        "Scheduled": "Pending",
        "Queued": "Pending",
        "Processing": "Processing",
        "Success": "Success",
        "Failed": "Failed",
        "Partially Completed": "Partially Completed",
        "Reconciliation Required": "Reconciliation Required",
    }
    detail_status = status_map.get(sje_doc.transaction_status, "Pending")

    detail_name = frappe.db.get_value(
        "Commission Request SJE Detail",
        {
            "parent": sje_doc.commission_request,
            "parenttype": "Commission Request",
            "sahayog_journal_entry": sje_doc.name,
        },
        "name",
    )
    if detail_name:
        frappe.db.set_value(
            "Commission Request SJE Detail",
            detail_name,
            {
                "execution_status": detail_status,
                "finacle_transaction_id": sje_doc.finacle_transaction_id or "",
                "remarks": (sje_doc.last_error or "")[:500] if detail_status != "Success" else "Completed",
            },
            update_modified=True,
        )


def _get_batch_log_state(sje_doc, batch_no):
    """Inspect execution logs for a specific API batch number."""
    logs = [
        log
        for log in (sje_doc.execution_logs or [])
        if cint(log.execution_batch_number) == cint(batch_no)
    ]
    has_success = any(log.execution_status == "Success" for log in logs)
    has_reconciliation = any(
        log.execution_status in (
            "Reconciliation Required", "Unknown", "Processing")
        for log in logs
    )
    failed_logs = [log for log in logs if log.execution_status == "Failed"]
    latest_failed = failed_logs[-1] if failed_logs else None
    return {
        "logs": logs,
        "attempt_count": len(logs),
        "has_success": has_success,
        "has_reconciliation": has_reconciliation,
        "failed_count": len(failed_logs),
        "latest_failed": latest_failed,
    }


def execute_sje_batches(sje_name, respect_retry_delay=True):
    """
    Execute all pending API batches of a Sahayog Journal Entry sequentially.

    - Uses cache lock + DB is_locked_entry flag to prevent concurrent execution.
    - Releases DB lock before making external HTTP calls.
    - Persists Request UUID and masked request payload before calling Finacle.
    - Never repeats a batch that already succeeded.
    - Never blindly retries a batch requiring reconciliation.
    """
    lock_key = f"sje_execute::{sje_name}"
    try:
        if frappe.cache().get_value(lock_key):
            return {"status": "LOCKED", "message": _("Execution already in progress for {0}.").format(sje_name)}
        frappe.cache().set_value(
            lock_key, frappe.session.user or "Administrator", expires_in_sec=300)
    except Exception:
        pass

    try:
        sje_doc = frappe.get_doc("Sahayog Journal Entry", sje_name)

        if sje_doc.docstatus == 2:
            frappe.throw(
                _("Cancelled Sahayog Journal Entry {0} cannot be executed.").format(sje_name))

        if sje_doc.execution_completed and sje_doc.finacle_status == "Success":
            return {
                "status": "SUCCESS",
                "message": _("Sahayog Journal Entry {0} is already completed.").format(sje_name),
                "transaction_id": sje_doc.finacle_transaction_id,
            }

        if cint(sje_doc.is_locked_entry):
            return {
                "status": "LOCKED",
                "message": _("Sahayog Journal Entry {0} is currently locked for execution.").format(sje_name),
            }

        cfg = get_finacle_config(require_enabled=True)
        max_retries = cint(
            sje_doc.maximum_retry_count or cfg["max_retry_count"] or 10)

        # Group entries by api_batch_number
        batches = defaultdict(list)
        for row in sje_doc.account_entries:
            batches[cint(row.api_batch_number or 1)].append(row)

        if not batches:
            frappe.throw(
                _("No account entries found in {0}.").format(sje_name))

        # Mark locked in DB
        frappe.db.set_value(
            "Sahayog Journal Entry",
            sje_name,
            {
                "is_locked_entry": 1,
                "transaction_status": "Processing",
                "finacle_status": "Processing",
                "execution_started_on": sje_doc.execution_started_on or now_datetime(),
            },
        )
        frappe.db.commit()

        try:
            halted_reason = None
            halted_outcome = None

            for batch_no in sorted(batches.keys()):
                sje_doc = frappe.get_doc("Sahayog Journal Entry", sje_name)
                batch_rows = [
                    r for r in sje_doc.account_entries if cint(r.api_batch_number or 1) == batch_no
                ]
                batch_state = _get_batch_log_state(sje_doc, batch_no)

                # 1. Skip already successful batches
                if batch_state["has_success"] or all(cint(r.is_processed) == 1 for r in batch_rows):
                    continue

                # 2. Do not blindly retry unresolved/unknown batches
                if batch_state["has_reconciliation"]:
                    halted_outcome = "RECONCILIATION_REQUIRED"
                    halted_reason = _(
                        "Batch {0} has an unresolved attempt requiring reconciliation."
                    ).format(batch_no)
                    break

                # 3. Check retry limit and delay for confirmed failures
                if batch_state["failed_count"] >= max_retries:
                    halted_outcome = "FAILED"
                    halted_reason = _(
                        "Batch {0} reached maximum retry count ({1})."
                    ).format(batch_no, max_retries)
                    break

                if (
                        respect_retry_delay
                        and batch_state["latest_failed"]
                        and batch_state["latest_failed"].next_retry_date
                ):
                    if now_datetime() < frappe.utils.get_datetime(
                            batch_state["latest_failed"].next_retry_date
                    ):
                        halted_outcome = "FAILED"
                        halted_reason = _(
                            "Batch {0} is waiting for retry delay until {1}."
                        ).format(batch_no, batch_state["latest_failed"].next_retry_date)
                        break

                # 4. Revalidate exact entries before sending
                entries_payload = [
                    {
                        "account_number": r.account_number,
                        "transaction_type": r.transaction_type,
                        "amount": r.amount,
                        "particular": r.particular or sje_doc.transaction_purpose or sje_doc.name,
                        "value_date": r.value_date or sje_doc.transaction_date or nowdate(),
                    }
                    for r in batch_rows
                ]
                validate_xfer_entries(entries_payload)

                request_uuid = generate_request_uuid()
                xml_payload = build_xfer_trn_add_xml(
                    entries=entries_payload,
                    request_uuid=request_uuid,
                    currency=sje_doc.currency or "INR",
                )

                xml_validation = validate_generated_xfer_xml(
                    xml_payload=xml_payload,
                    expected_entries=entries_payload,
                )

                frappe.logger("finacle_xfer").info(
                    {
                        "sje_name": sje_name,
                        "batch_number": batch_no,
                        "request_uuid": request_uuid,
                        "xml_entry_count": xml_validation["entry_count"],
                        "xml_total_debit": str(xml_validation["total_debit"]),
                        "xml_total_credit": str(xml_validation["total_credit"]),
                    }
                )

                # 5. Persist Request UUID and Processing attempt BEFORE HTTP call
                req_dt = now_datetime()
                log_row = sje_doc.append(
                    "execution_logs",
                    {
                        "execution_batch_number": batch_no,
                        "attempt_number": batch_state["attempt_count"] + 1,
                        "request_uuid": request_uuid,
                        "execution_status": "Processing",
                        "request_datetime": req_dt,
                        "request_payload": mask_sensitive_xml(xml_payload),
                        "is_retry": 1 if batch_state["attempt_count"] > 0 else 0,
                    },
                )
                sje_doc.last_execution_date = req_dt
                sje_doc.save(ignore_permissions=True)
                frappe.db.commit()

                # 6. Execute external HTTP call (no DB lock held)
                result = send_xfer_trn_add_request(xml_payload, config=cfg)

                # 7. Reload SJE and persist response
                sje_doc = frappe.get_doc("Sahayog Journal Entry", sje_name)
                target_log = next(
                    (l for l in sje_doc.execution_logs if l.request_uuid == request_uuid),
                    None,
                )
                resp_dt = now_datetime()

                if target_log:
                    target_log.response_datetime = resp_dt
                    target_log.execution_duration = result.get("duration", 0.0)
                    target_log.http_status_code = cint(
                        result.get("http_status_code", 0))
                    target_log.response_payload = mask_sensitive_xml(
                        result.get("raw_response") or "")
                    target_log.response_code = (
                        result.get("error_code") or result.get(
                            "host_status") or ""
                    )
                    target_log.response_message = result.get("message") or ""

                if result.get("outcome") == "SUCCESS":
                    trn_id = result["transaction_id"]
                    if target_log:
                        target_log.execution_status = "Success"
                        target_log.finacle_transaction_id = trn_id
                    for r in sje_doc.account_entries:
                        if cint(r.api_batch_number or 1) == batch_no:
                            frappe.db.set_value(
                                "Sahayog Journal Entry Account",
                                r.name,
                                {"is_processed": 1,
                                 "finacle_transaction_id": trn_id},
                                update_modified=False,
                            )
                    sje_doc.finacle_response = mask_sensitive_xml(
                        result.get("raw_response") or "")
                    sje_doc.last_error = ""
                    sje_doc.save(ignore_permissions=True)
                    frappe.db.commit()

                elif result.get("outcome") == "FAILED":
                    next_retry = add_to_date(
                        resp_dt, minutes=cfg["retry_delay_minutes"])
                    if target_log:
                        target_log.execution_status = "Failed"
                        target_log.error_details = result.get("message") or ""
                        target_log.next_retry_date = next_retry
                    sje_doc.retry_count = cint(sje_doc.retry_count) + 1
                    sje_doc.next_retry_date = next_retry
                    sje_doc.last_error = result.get("message") or ""
                    sje_doc.finacle_response = mask_sensitive_xml(
                        result.get("raw_response") or "")
                    sje_doc.save(ignore_permissions=True)
                    frappe.db.commit()
                    halted_outcome = "FAILED"
                    halted_reason = result.get("message")
                    break

                else:
                    # RECONCILIATION_REQUIRED (timeout, connection error, parse error, missing TrnId)
                    if target_log:
                        target_log.execution_status = "Reconciliation Required"
                        target_log.error_details = result.get("message") or ""
                    sje_doc.last_error = result.get("message") or ""
                    sje_doc.finacle_response = mask_sensitive_xml(
                        result.get("raw_response") or "")
                    sje_doc.save(ignore_permissions=True)
                    frappe.db.commit()
                    halted_outcome = "RECONCILIATION_REQUIRED"
                    halted_reason = result.get("message")
                    break

            # Finalize SJE status across all batches
            sje_doc = frappe.get_doc("Sahayog Journal Entry", sje_name)
            all_batches = sorted(batches.keys())
            batch_success_flags = [
                _get_batch_log_state(sje_doc, b)["has_success"] for b in all_batches
            ]
            trn_ids = []
            for log in sje_doc.execution_logs:
                if log.execution_status == "Success" and log.finacle_transaction_id:
                    if log.finacle_transaction_id not in trn_ids:
                        trn_ids.append(log.finacle_transaction_id)

            sje_doc.finacle_transaction_id = ", ".join(trn_ids)
            sje_doc.is_locked_entry = 0

            if all(batch_success_flags):
                sje_doc.transaction_status = "Success"
                sje_doc.finacle_status = "Success"
                sje_doc.execution_completed = 1
                sje_doc.completed_on = now_datetime()
                sje_doc.posting_date = nowdate()
                sje_doc.finacle_transaction_date = now_datetime()
                sje_doc.last_error = ""
                final_status = "SUCCESS"
            elif halted_outcome == "RECONCILIATION_REQUIRED":
                sje_doc.transaction_status = "Reconciliation Required"
                sje_doc.finacle_status = "Unknown"
                final_status = "RECONCILIATION_REQUIRED"
            elif any(batch_success_flags):
                sje_doc.transaction_status = "Partially Completed"
                sje_doc.finacle_status = "Partial"
                final_status = "PARTIAL"
            else:
                sje_doc.transaction_status = "Failed"
                sje_doc.finacle_status = "Failed"
                final_status = "FAILED"

            sje_doc.save(ignore_permissions=True)
            _sync_commission_request_sje_detail(sje_doc)
            frappe.db.commit()

            return {
                "status": final_status,
                "sje_name": sje_name,
                "transaction_id": sje_doc.finacle_transaction_id,
                "message": halted_reason or _("Execution completed."),
            }

        except Exception as exc:
            frappe.db.rollback()
            frappe.db.set_value(
                "Sahayog Journal Entry",
                sje_name,
                {
                    "is_locked_entry": 0,
                    "transaction_status": "Failed",
                    "finacle_status": "Failed",
                    "last_error": str(exc),
                },
            )
            frappe.db.commit()
            raise

    finally:
        try:
            frappe.cache().delete_value(lock_key)
        except Exception:
            pass
