# Copyright (c) 2026, Talib Sheikh and contributors
# For license information, please see license.txt

from __future__ import annotations

import re
import time
import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from xml.sax.saxutils import escape as xml_escape

import frappe
import requests
import xmltodict
from frappe import _
from frappe.utils import cint, flt, now_datetime, nowdate

from banking_api.banking_api.finacle_xfer_service import (
    MAX_FINACLE_ENTRIES,
    to_decimal,
)

ELIGIBLE_PAYMENT_STATUSES = ("Pending", "Due", "Failed")
ACCOUNT_NUMBER_PATTERN = re.compile(r"^\d{10,18}$")
SOL_ID_PATTERN = re.compile(r"^\d{4}$")
PRODUCT_GL_PATTERN = re.compile(r"^\d{11}$")
GL_ACCOUNT_PATTERN = re.compile(r"^\d{15}$")


def _validate_account_number(account_number, label):
    acct = str(account_number or "").strip()
    if not acct:
        frappe.throw(_("{0} account number is empty.").format(label))
    if not ACCOUNT_NUMBER_PATTERN.fullmatch(acct):
        frappe.throw(
            _("{0} account number '{1}' is invalid. Expected 10-18 numeric digits.").format(
                label, acct
            )
        )
    return acct


def get_active_commission_gl_mappings():
    """
    Read active GL mappings from Commission Settings commission_gls child table.

    Returns exactly one active TDS mapping and one active Payable GL mapping.
    Mobile Deduction mappings are read but excluded from the returned dict;
    their existence does not cause an error.

    Raises ValidationError if:
    - No active TDS mapping exists
    - More than one active TDS mapping exists
    - No active Payable GL mapping exists
    - More than one active Payable GL mapping exists
    - An required mapping has an empty account number
    - An account number is invalid per Finacle rules
    """
    from decimal import Decimal

    settings = frappe.get_single("Commission Settings")
    gls_rows = settings.get("commission_gls") or []

    # Collect active mappings by gl_type
    active_by_type = {}
    for row in gls_rows:
        gl_type = (row.gl_type or "").strip()
        is_active = cint(row.is_active) if row.is_active else 0
        acct = (row.account_number or "").strip()

        if not gl_type:
            continue
        if is_active != 1:
            continue
        if not acct:
            frappe.throw(
                _("{0} account number is empty in active Commission GL mapping.").format(gl_type))

        if not ACCOUNT_NUMBER_PATTERN.fullmatch(acct):
            frappe.throw(
                _("{0} account number '{1}' is invalid. Expected 10-18 numeric digits.").format(
                    gl_type, acct
                )
            )

        active_by_type[gl_type] = {
            "account_number": acct,
            "particular": (row.gl_particular or gl_type + " GL").strip(),
        }

    # Validate exactly one active TDS
    tds_mappings = {k: v for k, v in active_by_type.items()
                    if k.upper() == "TDS"}
    if len(tds_mappings) != 1:
        frappe.throw(
            _(
                "Exactly one active TDS Commission GL mapping is required. "
                "Found {0}.").format(len(tds_mappings))
        )

    # Validate exactly one active Payable GL
    payable_mappings = {k: v for k, v in active_by_type.items(
    ) if k.upper() == "PAYABLE GL" or k.upper() == "PAYABLE"}
    if len(payable_mappings) != 1:
        frappe.throw(
            _(
                "Exactly one active Payable GL Commission GL mapping is required. "
                "Found {0}.").format(len(payable_mappings))
        )

    return {
        "TDS": active_by_type["TDS"],
        "Payable GL": active_by_type[
            [k for k in active_by_type if k.upper() != "TDS"][0]
        ],
    }


def fetch_linked_commission_payments(cr_doc, validate_eligibility=True):
    """
    Fetch Commission Payment records using BOTH exact filters:
    - commission_request_reference == cr_doc.name
    - commission_creation_date == cr_doc.commission_date
    """
    if not cr_doc.commission_date:
        frappe.throw(
            _("Commission Date is required on Commission Request {0}.").format(cr_doc.name))

    payment_names = frappe.get_all(
        "Commission Payment",
        filters={
            "commission_request_reference": cr_doc.name,
            "commission_creation_date": cr_doc.commission_date,
            "docstatus": ("<", 2),
        },
        fields=["name"],
        order_by="sol_id asc, name asc",
        pluck="name",
    )

    if not payment_names:
        frappe.throw(
            _(
                "No Commission Payment records found for Commission Request {0} "
                "with Commission Creation Date {1}.").format(cr_doc.name, cr_doc.commission_date)
        )

    payments = [frappe.get_doc("Commission Payment", name)
                for name in payment_names]

    if validate_eligibility:
        ELIGIBLE_PAYMENT_STATUSES = ("Pending", "Due", "Failed")
        for cp in payments:
            if cp.payment_status not in ELIGIBLE_PAYMENT_STATUSES:
                frappe.throw(
                    _(
                        "Commission Payment {0} has status '{1}' and is not eligible for SJE execution."
                    ).format(cp.name, cp.payment_status)
                )

    return payments


def compute_source_snapshot_hash(payments):
    """
    Compute a deterministic SHA-256 hash over source Commission Payments and group_wise_details.
    """
    from decimal import Decimal
    import hashlib
    import json
    from decimal import Decimal as D

    snapshot = []
    for cp in sorted(payments, key=lambda d: d.name):
        details = []
        for row in cp.get("group_wise_details") or []:
            details.append(
                {
                    "group_name": str(row.group_name or "").strip(),
                    "gross": str(D(str(row.group_wise_gross_commission_amount))),
                    "tds": str(D(str(row.group_wise_tds_amount))),
                    "deduction": str(D(str(row.group_wise_deduction_amount))),
                    "netpay": str(D(str(row.group_wise_netpay_amount))),
                    "security": str(D(str(row.group_wise_security_deposit_amount))),
                }
            )
        snapshot.append(
            {
                "name": cp.name,
                "sol_id": str(cp.sol_id or "").strip(),
                "agent_code": str(cp.agent_code or "").strip(),
                "operative": str(cp.agent_operative_account or "").strip(),
                "saving": str(cp.agent_saving_account or "").strip(),
                "details": details,
            }
        )

    payload = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _validate_sol_id(sol_id, payment_name):
    sol = str(sol_id or "").strip()
    if not SOL_ID_PATTERN.fullmatch(sol):
        frappe.throw(
            _("Commission Payment {0}: SOL ID '{1}' must be exactly 4 numeric digits.").format(
                payment_name, sol
            )
        )
    return sol


def _resolve_product_gl(group_name, payment_name):
    """Resolve unambiguous 11-digit product_gl from enabled Product records."""
    grp = str(group_name or "").strip()
    if not grp:
        frappe.throw(
            _("Commission Payment {0}: Group Name is missing in Group Wise Details.").format(
                payment_name
            )
        )

    products = frappe.get_all(
        "Product",
        filters={"group_name": grp, "enabled": 1},
        fields=["name", "product_code", "product_gl"],
    )
    if not products:
        frappe.throw(
            _("Commission Payment {0}: No enabled Product found for Group Name '{1}'.").format(
                payment_name, grp
            )
        )

    distinct_gls = {
        str(p.product_gl).strip()
        for p in products
        if (p.product_gl or "").strip()
    }

    if not distinct_gls:
        frappe.throw(
            _("Commission Payment {0}: Product GL is missing for Group Name '{1}'.").format(
                payment_name, grp
            )
        )

    if len(distinct_gls) > 1:
        frappe.throw(
            _("Commission Payment {0}: Ambiguous Product GL mapping for Group Name '{1}'. "
              "Found multiple values: {2}").format(payment_name, grp, ", ".join(sorted(distinct_gls)))
        )

    product_gl = next(iter(distinct_gls))
    if not PRODUCT_GL_PATTERN.fullmatch(product_gl):
        frappe.throw(
            _("Commission Payment {0}: Product GL '{1}' for Group Name '{2}' "
              "must be exactly 11 numeric digits.").format(payment_name, product_gl, grp)
        )
    return product_gl


def _validate_non_negative_decimal(value, label):
    dec = to_decimal(value, field_name=label)
    if dec < Decimal("0.00"):
        frappe.throw(_("{0} cannot be negative (got {1}).").format(label, dec))
    return dec


def _allocate_credits_for_chunk(chunk_debit_sum, total_tds, remaining_tds, remaining_payable, is_last_chunk):
    """
    Deterministically allocate TDS and Payable GL credits
    for a Stage 1 debit chunk so that tds + payable == chunk_debit_sum.
    Mobile Deduction is excluded from SJE logic.
    """
    if is_last_chunk:
        return remaining_tds, remaining_payable

    if total_tds > Decimal("0.00") and chunk_debit_sum > Decimal("0.00"):
        tds_alloc = (total_tds * chunk_debit_sum / max(total_tds + remaining_payable, Decimal("1"))).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    else:
        tds_alloc = Decimal("0.00")

    tds_alloc = min(tds_alloc, remaining_tds, chunk_debit_sum)
    pay_alloc = chunk_debit_sum - tds_alloc

    # Ensure pay_alloc never exceeds remaining_payable
    if pay_alloc > remaining_payable:
        excess = pay_alloc - remaining_payable
        pay_alloc = remaining_payable
        tds_alloc += min(excess, remaining_tds - tds_alloc)

    return tds_alloc, pay_alloc


def _build_15digit_gl_account(sol_id, product_gl):
    """Construct 15-digit Finacle GL account number: SOL_ID + product_gl."""
    acct = f"{sol_id}{product_gl}"
    if not GL_ACCOUNT_PATTERN.fullmatch(acct):
        frappe.throw(
            _("Generated Product GL account '{0}' is not a valid 15-digit numeric account.").format(
                acct)
        )
    return acct


def plan_stage1_entries(payments, gl_mappings, value_date):
    """
    Validate and build Stage 1 Product GL Distribution entries grouped into
    <= 2,000-entry balanced API batches, combining SOLs wherever possible.
    Mobile Deduction is excluded from the SJE transaction - handled outside.
    """
    from collections import defaultdict

    debit_agg = defaultdict(lambda: Decimal("0.00"))
    total_gross = Decimal("0.00")
    total_tds = Decimal("0.00")
    total_netpay = Decimal("0.00")
    total_security = Decimal("0.00")
    sol_ids = set()

    for cp in payments:
        sol = _validate_sol_id(cp.sol_id, cp.name)
        sol_ids.add(sol)

        details = cp.get("group_wise_details") or []
        if not details:
            frappe.throw(
                _("Commission Payment {0} has no Group Wise Details rows.").format(
                    cp.name)
            )

        for idx, row in enumerate(details, start=1):
            product_gl = _resolve_product_gl(row.group_name, cp.name)
            gl_account = _build_15digit_gl_account(sol, product_gl)

            gross = _validate_non_negative_decimal(
                row.group_wise_gross_commission_amount,
                f"{cp.name} Row #{idx} Gross Commission",
            )
            tds = _validate_non_negative_decimal(
                row.group_wise_tds_amount, f"{cp.name} Row #{idx} TDS"
            )
            # Mobile Deduction excluded - skip group_wise_deduction_amount
            _ = row.group_wise_deduction_amount
            netpay = _validate_non_negative_decimal(
                row.group_wise_netpay_amount, f"{cp.name} Row #{idx} Net Pay"
            )
            sec = _validate_non_negative_decimal(
                row.group_wise_security_deposit_amount,
                f"{cp.name} Row #{idx} Security Deposit",
            )

            if gross > Decimal("0.00"):
                debit_agg[(sol, row.group_name, product_gl,
                           gl_account)] += gross

            total_gross += gross
            total_tds += tds
            total_netpay += netpay
            total_security += sec

    total_payable = total_netpay + total_security
    total_credits = total_tds + total_payable

    if total_gross <= Decimal("0.00"):
        frappe.throw(
            _("Stage 1 Total Gross Commission must be greater than zero."))

    # Stage 1 reconciliation: Total Product GL Debit = TDS Credit + Payable GL Credit
    # Mobile Deduction is excluded entirely from this equation.
    if total_gross != total_credits:
        frappe.throw(
            _("Stage 1 reconciliation mismatch: Total Product GL Debit ({0}) != "
              "TDS ({1}) + Payable GL ({2}) = ({3}).").format(
                total_gross, total_tds, total_payable, total_credits)
        )

    # Build sorted, aggregated debit entries
    debit_items = []
    for (sol, grp, pgl, acct), amt in sorted(debit_agg.items(), key=lambda x: x[0][3]):
        if amt > Decimal("0.00"):
            debit_items.append(
                {
                    "account_number": acct,
                    "account_name": f"Product GL - {grp} ({sol})",
                    "account_category": "Product GL",
                    "transaction_type": "Debit",
                    # "amount": float(amt),
                    "amount": amt,
                    "sol_id": sol,
                    "particular": f"Comm GL Dist {sol} {grp}",
                    "value_date": value_date,
                }
            )

    # Reserve capacity for 2 credit legs per API batch (TDS + Payable GL only)
    # Mobile Deduction excluded, so max 2 credit legs instead of 3
    credit_leg_count = sum(
        1 for v in (total_tds, total_payable) if v > Decimal("0.00")
    )
    max_debits_per_batch = MAX_FINACLE_ENTRIES - credit_leg_count

    if max_debits_per_batch <= 0:
        frappe.throw(
            _("Stage 1: Even with only 2 credit legs, no debit capacity remains. "
              "Reduce entries or check configuration.")
        )

    chunks = [
        debit_items[i: i + max_debits_per_batch]
        for i in range(0, len(debit_items), max_debits_per_batch)
    ]

    remaining_tds = total_tds
    remaining_pay = total_payable
    all_entries = []

    for batch_idx, chunk in enumerate(chunks, start=1):
        is_last = batch_idx == len(chunks)
        chunk_debit_sum = sum((d["amount"] for d in chunk), Decimal("0.00"))

        tds_amt, pay_amt = _allocate_credits_for_chunk(
            chunk_debit_sum=chunk_debit_sum,
            total_tds=total_tds,
            remaining_tds=remaining_tds,
            remaining_payable=remaining_pay,
            is_last_chunk=is_last,
        )
        remaining_tds -= tds_amt
        remaining_pay -= pay_amt

        for d in chunk:
            entry = dict(d)
            # entry["amount"] = float(d["amount"])
            entry["api_batch_number"] = batch_idx
            all_entries.append(entry)

        credit_specs = [
            ("TDS", "TDS GL", tds_amt),
            ("Payable GL", "Payable GL", pay_amt),
        ]
        for gl_key, category, amt in credit_specs:
            if amt > Decimal("0.00"):
                all_entries.append(
                    {
                        "account_number": gl_mappings[gl_key]["account_number"],
                        "account_name": gl_key,
                        "account_category": category,
                        "transaction_type": "Credit",
                        # "amount": float(amt),
                        "amount": amt,
                        "particular": gl_mappings[gl_key]["particular"],
                        "value_date": value_date,
                        "api_batch_number": batch_idx,
                    }
                )

    sorted_sols = sorted(sol_ids)
    # Convert Decimal amounts to float only after all financial
    # calculations and batch allocations are completed.
    for entry in all_entries:
        entry["amount"] = float(entry["amount"])
    return {
        "entries": all_entries,
        "sol_from": sorted_sols[0] if sorted_sols else "",
        "sol_to": sorted_sols[-1] if sorted_sols else "",
        "batch_count": len(chunks),
        "total_debit": float(total_gross),
        "total_credit": float(total_credits),
    }


def _group_into_sol_batches(sol_ids, batch_size=10):
    """Group sorted SOL IDs into consecutive batches."""
    batches = []
    for i in range(0, len(sol_ids), batch_size):
        batch_sols = sol_ids[i: i + batch_size]
        batch_from = batch_sols[0]
        batch_to = batch_sols[-1]
        batches.append((batch_from, batch_to, batch_sols))
    return batches


def plan_stage2_batches(payments, gl_mappings, value_date):
    """
    Plan Stage 2 Agent Payment batches.

    Groups Commission Payments by SOL into consecutive batches of 10 SOLs.
    For each batch:
    - Creates one Payable GL Debit entry (Total Net Pay + Total Security Deposit)
    - Creates Agent Operative Credits (Net Pay) and Agent Saving Credits (Security Deposit)
    - Splits oversized batches to remain within 2,000-entry API limit
    - Returns list of batch plans, each with entries, sol_from, sol_to, logical_batch_number

    Mobile Deduction is excluded from Stage 2 calculations.
    """
    from collections import defaultdict

    # Group unique SOL IDs into consecutive batches of 10
    sol_ids = sorted(
        set(str(cp.sol_id or "").strip() for cp in payments if cp.sol_id),
        key=lambda x: int(x),
    )

    # Group into consecutive 10-SOL batches
    batches = _group_into_sol_batches(sol_ids, batch_size=10)
    if not batches:
        return []

    all_batch_plans = []

    for batch_idx, (batch_from, batch_to, batch_sols) in enumerate(batches, start=1):
        batch_payments = [cp for cp in payments if cp.sol_id in batch_sols]

        # Calculate totals for this batch
        total_netpay = Decimal("0.00")
        total_security = Decimal("0.00")

        for cp in batch_payments:
            details = cp.get("group_wise_details") or []
            for row in details:
                total_netpay += _validate_non_negative_decimal(
                    row.group_wise_netpay_amount, f"{cp.name} Net Pay"
                )
                total_security += _validate_non_negative_decimal(
                    row.group_wise_security_deposit_amount, f"{cp.name} Security Deposit"
                )

        # Payable GL Debit = Total Net Pay + Total Security Deposit
        payable_gl_debit = total_netpay + total_security

        # Build the debit entry for Payable GL
        debit_entry = {
            "account_number": gl_mappings["Payable GL"]["account_number"],
            "account_name": "Payable GL",
            "account_category": "Payable GL",
            "transaction_type": "Debit",
            "amount": float(payable_gl_debit),
            "sol_from": sol_from,
            "sol_to": sol_to,
            "particular": f"Agent Payment Dist {sol_from}-{sol_to}",
            "value_date": value_date,
        }

        # Build credit entries for each payment in the batch
        # Credit 1: Agent Operative Account (net pay)
        # Credit 2: Agent Saving Account (security deposit)
        credit_entries = []

        for cp in batch_payments:
            details = cp.get("group_wise_details") or []
            for row in details:
                netpay = _validate_non_negative_decimal(
                    row.group_wise_netpay_amount, f"{cp.name} Net Pay"
                )
                security = _validate_non_negative_decimal(
                    row.group_wise_security_deposit_amount, f"{cp.name} Security Deposit"
                )

                # Credit 1: Agent Operative Account
                if netpay > Decimal("0.00"):
                    operative_acct = str(
                        cp.agent_operative_account or "").strip()
                    credit_entries.append(
                        {
                            "account_number": operative_acct,
                            "account_name": cp.agent_operative_account or "Agent Operative",
                            "account_category": "Agent Operative",
                            "transaction_type": "Credit",
                            "amount": float(netpay),
                            "sol_id": cp.sol_id,
                            "particular": f"Agent Operative {cp.agent_code or ''}",
                            "value_date": value_date,
                        }
                    )

                # Credit 2: Agent Saving Account
                if security > Decimal("0.00"):
                    saving_acct = str(cp.agent_saving_account or "").strip()
                    credit_entries.append(
                        {
                            "account_number": saving_acct,
                            "account_name": cp.agent_saving_account or "Agent Saving",
                            "account_category": "Agent Saving",
                            "transaction_type": "Credit",
                            "amount": float(security),
                            "sol_id": cp.sol_id,
                            "particular": f"Agent Saving {cp.agent_code or ''}",
                            "value_date": value_date,
                        }
                    )

        # Combine all entries: 1 debit + N credits
        all_entries = [debit_entry] + credit_entries
        entry_count = len(all_entries)

        # Check against 2000-entry limit
        if entry_count <= MAX_FINACLE_ENTRIES:
            # Validate batch balances
            from banking_api.banking_api.finacle_xfer_service import validate_xfer_entries

            res = validate_xfer_entries(all_entries)
            if res["total_debit"] != res["total_credit"]:
                frappe.throw(
                    _("Stage 2 batch {0} is unbalanced: Debit ({1}) != Credit ({2})").format(
                        batch_idx, res["total_debit"], res["total_credit"]
                    )
                )

            all_batch_plans.append(
                {
                    "entries": all_entries,
                    "sol_from": sol_from,
                    "sol_to": sol_to,
                    "logical_batch_number": batch_idx,
                }
            )
        else:
            # Need to split the batch into sub-batches.
            # Divide payments into sub-groups, each sub-batch balances independently.
            max_payments_per_sub = min(
                999, (MAX_FINACLE_ENTRIES - 1) // 2
            )

            if max_payments_per_sub <= 0:
                frappe.throw(
                    _("Stage 2: Finacle entry limit too small for any payment.")
                )

            # Split payments into sub-groups
            sub_payment_groups = []
            remaining_payments = list(batch_payments)

            while remaining_payments:
                sub_group = remaining_payments[:max_payments_per_sub]
                remaining_payments = remaining_payments[max_payments_per_sub:]
                sub_payment_groups.append(sub_group)

            for sub_idx, sub_payments in enumerate(sub_payment_groups, start=1):
                # Calculate totals for this sub-group
                sub_total_netpay = Decimal("0.00")
                sub_total_security = Decimal("0.00")

                for cp in sub_payments:
                    details = cp.get("group_wise_details") or []
                    for row in details:
                        sub_total_netpay += _validate_non_negative_decimal(
                            row.group_wise_netpay_amount, f"{cp.name} Net Pay"
                        )
                        sub_total_security += _validate_non_negative_decimal(
                            row.group_wise_security_deposit_amount, f"{cp.name} Security Deposit"
                        )

                sub_payable_gl_debit = sub_total_netpay + sub_total_security

                # Build debit entry for this sub-batch
                sub_debit_entry = {
                    "account_number": gl_mappings["Payable GL"]["account_number"],
                    "account_name": "Payable GL",
                    "account_category": "Payable GL",
                    "transaction_type": "Debit",
                    "amount": float(sub_payable_gl_debit),
                    "sol_from": sol_from,
                    "sol_to": sol_to,
                    "particular": f"Agent Payment Dist {sol_from}-{sub_idx}of{len(sub_payment_groups)}-{sol_to}",
                    "value_date": value_date,
                }

                # Build credit entries for this sub-group
                sub_credit_entries = []

                for cp in sub_payments:
                    details = cp.get("group_wise_details") or []
                    for row in details:
                        netpay = _validate_non_negative_decimal(
                            row.group_wise_netpay_amount, f"{cp.name} Net Pay"
                        )
                        security = _validate_non_negative_decimal(
                            row.group_wise_security_deposit_amount, f"{cp.name} Security Deposit"
                        )

                        # Credit 1: Agent Operative Account
                        if netpay > Decimal("0.00"):
                            operative_acct = str(
                                cp.agent_operative_account or "").strip()
                            sub_credit_entries.append(
                                {
                                    "account_number": operative_acct,
                                    "account_name": cp.agent_operative_account or "Agent Operative",
                                    "account_category": "Agent Operative",
                                    "transaction_type": "Credit",
                                    "amount": float(netpay),
                                    "sol_id": cp.sol_id,
                                    "particular": f"Agent Operative {cp.agent_code or ''}",
                                    "value_date": value_date,
                                }
                            )

                        # Credit 2: Agent Saving Account
                        if security > Decimal("0.00"):
                            saving_acct = str(
                                cp.agent_saving_account or "").strip()
                            sub_credit_entries.append(
                                {
                                    "account_number": saving_acct,
                                    "account_name": cp.agent_saving_account or "Agent Saving",
                                    "account_category": "Agent Saving",
                                    "transaction_type": "Credit",
                                    "amount": float(security),
                                    "sol_id": cp.sol_id,
                                    "particular": f"Agent Saving {cp.agent_code or ''}",
                                    "value_date": value_date,
                                }
                            )

                # Combine: 1 debit + N credits
                sub_all_entries = [sub_debit_entry] + sub_credit_entries

                # Validate this sub-batch balances
                from banking_api.banking_api.finacle_xfer_service import validate_xfer_entries

                res = validate_xfer_entries(sub_all_entries)
                if res["total_debit"] != res["total_credit"]:
                    frappe.throw(
                        _("Stage 2 sub-batch {0} is unbalanced: Debit ({1}) != Credit ({2})").format(
                            sub_idx, res["total_debit"], res["total_credit"]
                        )
                    )

                all_batch_plans.append(
                    {
                        "entries": sub_all_entries,
                        "sol_from": sol_from,
                        "sol_to": sol_to,
                        "logical_batch_number": batch_idx,
                    }
                )

    return all_batch_plans


@frappe.whitelist()
def retry_commission_request_sje(commission_request_name):
    """Manually retry failed SJE batches for an approved Commission Request."""
    frappe.only_for(
        ("System Manager", "Commission Request Checker", "Commission Admin User"))
    return execute_commission_request_workflow(commission_request_name, respect_retry_delay=False)


def execute_commission_request_workflow(commission_request_name, respect_retry_delay=True):
    """
    End-to-end Stage 1 -> Stage 2 Sahayog Journal Entry workflow for an approved Commission Request.
    """
    from collections import defaultdict
    from decimal import Decimal, ROUND_HALF_UP

    lock_key = f"cr_sje_exec::{commission_request_name}"
    try:
        if frappe.cache().get_value(lock_key):
            return {
                "status": "LOCKED",
                "message": _("Execution already in progress for Commission Request {0}.").format(
                    commission_request_name
                ),
            }
        frappe.cache().set_value(
            lock_key, frappe.session.user or "Administrator", expires_in_sec=600)
    except Exception:
        pass

    try:
        cr_doc = frappe.get_doc("Commission Request", commission_request_name)

        if cr_doc.workflow_state != "Approved" or cr_doc.docstatus != 1:
            frappe.throw(
                _("Commission Request {0} must be Approved by Checker before executing Finacle transactions.").format(
                    commission_request_name
                )
            )

        if cr_doc.execution_status == "Completed":
            return {
                "status": "SUCCESS",
                "message": _("Commission Request {0} is already Completed.").format(commission_request_name),
            }

        frappe.db.set_value(
            "Commission Request",
            commission_request_name,
            {"execution_status": "Processing", "execution_error": ""},
        )
        frappe.db.commit()

        # Fetch linked payments (do not require ELIGIBLE_PAYMENT_STATUSES if already resuming)
        existing_stage1 = frappe.get_all(
            "Sahayog Journal Entry",
            filters={
                "commission_request": commission_request_name,
                "transaction_type": "GL Distribution",
                "docstatus": ("<", 2),
            },
            fields=["name"],
        )
        existing_stage2 = frappe.get_all(
            "Sahayog Journal Entry",
            filters={
                "commission_request": commission_request_name,
                "transaction_type": "SOL Agent Payment",
                "docstatus": ("<", 2),
            },
            fields=["name"],
        )
        is_fresh_run = not existing_stage1 and not existing_stage2

        # Get linked payments using both exact filters
        from banking_api.banking_api.doctype.commission_request.commission_sje_service import (
            fetch_linked_commission_payments,
            compute_source_snapshot_hash,
        )

        payments = fetch_linked_commission_payments(
            cr_doc, validate_eligibility=is_fresh_run)
        current_hash = compute_source_snapshot_hash(payments)

        if cr_doc.source_snapshot_hash and cr_doc.source_snapshot_hash != current_hash:
            frappe.throw(
                _(
                    "Source Commission Payment data has changed since execution started for {0}. "
                    "Halting to prevent financial inconsistency."
                ).format(cr_doc.name)
            )

        if not cr_doc.source_snapshot_hash:
            frappe.db.set_value(
                "Commission Request", commission_request_name, "source_snapshot_hash", current_hash)
            frappe.db.commit()

        from banking_api.banking_api.doctype.commission_request.commission_sje_service import (
            get_active_commission_gl_mappings,
        )
        gl_mappings = get_active_commission_gl_mappings()
        value_date = cr_doc.commission_date or nowdate()

        # ================= STAGE 1 =================
        if not existing_stage1:
            from banking_api.banking_api.doctype.commission_request.commission_sje_service import plan_stage1_entries
            stage1_plan = plan_stage1_entries(
                payments, gl_mappings, value_date)
            sje1 = frappe.get_doc(
                {
                    "doctype": "Sahayog Journal Entry",
                    "naming_series": "SJE-.YYYY.-.#####",
                    "transaction_date": cr_doc.commission_date or nowdate(),
                    "transaction_type": "GL Distribution",
                    "transaction_purpose": f"Stage 1 GL Distribution for {cr_doc.name}",
                    "transaction_status": "Ready",
                    "execution_mode": "Immediate",
                    "source_doctype": "Commission Request",
                    "source_document": cr_doc.name,
                    "commission_request": cr_doc.name,
                    "logical_batch_number": 1,
                    "sol_from": stage1_plan["sol_from"],
                    "sol_to": stage1_plan["sol_to"],
                    "source_snapshot_hash": current_hash,
                    "currency": "INR",
                    "finacle_status": "Not Initiated",
                    "account_entries": stage1_plan["entries"],
                }
            )
            sje1.insert(ignore_permissions=True)
            sje1.submit()

        stage1_trn_ids = []
        for row in existing_stage1 + [{"name": sje1.name}]:
            from banking_api.banking_api.doctype.sahayog_journal_entry.sahayog_journal_entry import execute_sje_batches
            res = execute_sje_batches(
                row["name"], respect_retry_delay=respect_retry_delay)
            if res.get("status") != "SUCCESS":
                final_cr_status = (
                    "Reconciliation Required"
                    if res.get("status") == "RECONCILIATION_REQUIRED"
                    else "Failed"
                )
                frappe.db.set_value(
                    "Commission Request",
                    commission_request_name,
                    {"execution_status": final_cr_status,
                        "execution_error": res.get("message", "")},
                )
                frappe.db.commit()
                return {
                    "status": res.get("status"),
                    "stage": "GL Distribution",
                    "sje_name": row["name"],
                    "message": res.get("message"),
                }
            if res.get("transaction_id"):
                stage1_trn_ids.append(res["transaction_id"])

        # Re-verify source snapshot before Stage 2
        payments_stage2 = fetch_linked_commission_payments(
            cr_doc, validate_eligibility=False)
        if compute_source_snapshot_hash(payments_stage2) != current_hash:
            frappe.throw(
                _("Source Commission Payment data changed between Stage 1 and Stage 2 for {0}").format(
                    commission_request_name)
            )

        # ================= STAGE 2 =================
        if not existing_stage2:
            from banking_api.banking_api.doctype.commission_request.commission_sje_service import plan_stage2_batches
            stage2_plans = plan_stage2_batches(
                payments_stage2, gl_mappings, value_date)
            if not stage2_plans:
                frappe.throw(
                    _("No payable Stage 2 Agent Payment entries generated for {0}.").format(cr_doc.name))

            created_stage2 = []
            for plan in stage2_plans:
                sje2 = frappe.get_doc(
                    {
                        "doctype": "Sahayog Journal Entry",
                        "naming_series": "SJE-.YYYY.-.#####",
                        "transaction_date": cr_doc.commission_date or nowdate(),
                        "transaction_type": "SOL Agent Payment",
                        "transaction_purpose": f"Stage 2 Agent Payment Batch {plan['logical_batch_number']} (SOL {plan['sol_from']}-{plan['sol_to']}) for {cr_doc.name}",
                        "transaction_status": "Ready",
                        "execution_mode": "Immediate",
                        "source_doctype": "Commission Request",
                        "source_document": cr_doc.name,
                        "commission_request": cr_doc.name,
                        "logical_batch_number": plan["logical_batch_number"],
                        "sol_from": plan["sol_from"],
                        "sol_to": plan["sol_to"],
                        "source_snapshot_hash": current_hash,
                        "currency": "INR",
                        "finacle_status": "Not Initiated",
                        "account_entries": plan["entries"],
                    }
                )
                sje2.insert(ignore_permissions=True)
                sje2.submit()
                created_stage2.append({"name": sje2.name})

            existing_stage2 = created_stage2

        any_success = False
        any_reconciliation = False
        any_failed = False
        last_error_msg = ""

        for row in existing_stage2:
            from banking_api.banking_api.doctype.sahayog_journal_entry.sahayog_journal_entry import execute_sje_batches
            res = execute_sje_batches(
                row["name"], respect_retry_delay=respect_retry_delay)
            if res.get("status") == "SUCCESS":
                any_success = True
                sje2_doc = frappe.get_doc("Sahayog Journal Entry", row["name"])
                # Update Commission Payment status
                for cp_name in payments_stage2:
                    if cp_name in dict.fromkeys([cp.name for cp in payments_stage2]):
                        cp_doc = frappe.get_doc("Commission Payment", cp_name)
                        cp_doc.payment_status = "Paid"
                        cp_doc.transaction_id = res.get("transaction_id", "")
                        cp_doc.paid_on = now_datetime()
                        cp_doc.save(ignore_permissions=True)
                        frappe.db.commit()

        if any_reconciliation:
            cr_status = "Reconciliation Required"
        elif any_failed and any_success:
            cr_status = "Partially Completed"
        elif any_failed:
            cr_status = "Failed"
        else:
            cr_status = "Completed"

        frappe.db.set_value(
            "Commission Request",
            commission_request_name,
            {
                "execution_status": cr_status,
                "execution_error": "" if cr_status == "Completed" else last_error_msg,
            },
        )
        frappe.db.commit()

        return {
            "status": "SUCCESS" if cr_status == "Completed" else cr_status.upper().replace(" ", "_"),
            "execution_status": cr_status,
            "message": last_error_msg or _("All Stage 1 and Stage 2 Finacle transactions completed."),
        }

    except Exception as exc:
        frappe.db.rollback()
        frappe.log_error(
            title=f"Commission Request SJE Error - {commission_request_name}",
            message=frappe.get_traceback(),
        )
        try:
            frappe.db.set_value(
                "Commission Request",
                commission_request_name,
                {"execution_status": "Failed", "execution_error": str(exc)},
            )
            frappe.db.commit()
        except Exception:
            frappe.db.rollback()
        raise
    finally:
        try:
            frappe.cache().delete_value(lock_key)
        except Exception:
            pass
