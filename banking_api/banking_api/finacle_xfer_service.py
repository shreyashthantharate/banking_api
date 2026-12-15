# Copyright (c) 2026, Talib Sheikh and contributors
# For license information, please see license.txt

from requests.packages.urllib3.exceptions import InsecureRequestWarning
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
from frappe.utils import cint
# from requests.exceptions import ConnectionError, ReadTimeout, RequestException, Timeout
from requests.exceptions import (
    ConnectTimeout,
    ConnectionError,
    ReadTimeout,
    RequestException,
    Timeout,
)

import xml.etree.ElementTree as ET

MAX_FINACLE_ENTRIES = 2000
DEFAULT_CURRENCY = "INR"


def to_decimal(value, field_name="Amount"):
    """Convert a numeric value to a 2-decimal-place Decimal, rejecting NaN/Inf."""
    if value is None or value == "":
        return Decimal("0.00")
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError):
        frappe.throw(
            _("{} has an invalid numeric value: {}".format(field_name, value)))

    if not dec.is_finite():
        frappe.throw(
            _("{} must be a finite number, got: {}".format(field_name, value)))

    return dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


# Disable SSL warnings
requests.packages.urllib3.disable_warnings(InsecureRequestWarning)


def generate_request_uuid():
    """Generate a unique RequestUUID for a Finacle API attempt."""
    return uuid.uuid4().hex[:20].upper()


# def mask_sensitive_xml(xml_text):
#     """Mask sensitive credentials inside XML payloads before persisting logs."""
#     if not xml_text:
#         return ""
#     masked = re.sub(r"(<Password>)(.*?)(</Password>)",
#                     r"***", xml_text, flags=re.DOTALL)
#     masked = re.sub(r"(<UserId>)(.+?)(</UserId>)",
#                     r"***", masked, flags=re.DOTALL)
#     return masked


def mask_sensitive_xml(xml_text):
    """Mask sensitive credentials inside XML payloads before persisting logs."""
    if not xml_text:
        return ""

    masked = re.sub(
        r"(<Password>)(.*?)(</Password>)",
        r"\1***\3",
        xml_text,
        flags=re.DOTALL,
    )

    masked = re.sub(
        r"(<UserId>)(.*?)(</UserId>)",
        r"\1***\3",
        masked,
        flags=re.DOTALL,
    )

    return masked


def get_finacle_config(require_enabled=True):
    """Load and validate Finacle configuration from Commission Settings."""
    settings = frappe.get_single("Commission Settings")

    if require_enabled and not cint(getattr(settings, "enable_commission_payment", 0)):
        frappe.throw(
            _("Commission payment is disabled in Commission Settings."))

    finacle_url = (getattr(settings, "finacle_api_url", None) or "").strip()
    if not finacle_url:
        frappe.throw(_("Finacle API URL is mandatory in Commission Settings."))

    return {
        "settings": settings,
        "finacle_api_url": finacle_url,
        "connection_timeout": cint(getattr(settings, "connection_timeout", None) or 10),
        "read_timeout": cint(getattr(settings, "read_timeout", None) or 30),
        "ssl_verify": bool(cint(getattr(settings, "ssl_verify", 0))),
        "max_retry_count": cint(getattr(settings, "sje_max_retry_count", None) or 10),
        "retry_delay_minutes": cint(getattr(settings, "sje_retry_delay_minutes", None) or 30),
    }


def validate_xfer_entries(entries):
    """
    Validate a list of transaction leg dicts before constructing or sending FIXML.

    Each entry must contain:
    - account_number (str)
    - transaction_type ('Debit' / 'D' / 'Credit' / 'C')
    - amount (Decimal / numeric > 0)
    """
    if not entries:
        frappe.throw(_("Cannot send an empty transaction to Finacle."))

    if len(entries) > MAX_FINACLE_ENTRIES:
        frappe.throw(
            _("Finacle batch exceeds the maximum limit of {0} entries (got {1}).").format(
                MAX_FINACLE_ENTRIES, len(entries)
            )
        )

    total_debit = Decimal("0.00")
    total_credit = Decimal("0.00")
    debit_count = 0
    credit_count = 0

    for idx, entry in enumerate(entries, start=1):
        acct = str(entry.get("account_number") or "").strip()
        if not acct:
            frappe.throw(
                _("Entry #{0} is missing Account Number.").format(idx))

        raw_type = str(entry.get("transaction_type") or "").strip().upper()
        if raw_type in ("DEBIT", "D"):
            flg = "D"
        elif raw_type in ("CREDIT", "C"):
            flg = "C"
        else:
            frappe.throw(
                _("Entry #{0} has invalid Transaction Type: {1}").format(
                    idx, entry.get("transaction_type")
                )
            )

        amt = to_decimal(entry.get("amount"),
                         field_name=f"Entry #{idx} Amount")
        if amt <= Decimal("0.00"):
            frappe.throw(
                _("Entry #{0} (Account {1}) must have a positive amount, got {2}.").format(
                    idx, acct, amt
                )
            )

        if flg == "D":
            total_debit += amt
            debit_count += 1
        else:
            total_credit += amt
            credit_count += 1

    if debit_count == 0 or credit_count == 0:
        frappe.throw(
            _("Finacle transaction must contain both Debit and Credit entries."))

    if total_debit != total_credit:
        frappe.throw(
            _("Unbalanced Finacle transaction: Total Debit ({0}) != Total Credit ({1})").format(
                total_debit, total_credit
            )
        )

    return {
        "total_debit": total_debit,
        "total_credit": total_credit,
        "entry_count": len(entries),
    }


def validate_generated_xfer_xml(xml_payload, expected_entries):
    """
    Validate the actual XML that will be sent to Finacle.
    Checks:
    - XML is valid.
    - Every expected entry is present.
    - Debit and credit totals in XML are equal.
    """

    try:
        root = ET.fromstring(xml_payload)
    except ET.ParseError as exc:
        frappe.throw(
            _("Generated Finacle XML is invalid: {0}").format(str(exc))
        )

    ns = {"f": "http://www.finacle.com/fixml"}

    part_transactions = root.findall(
        ".//f:XferTrnDetail/f:PartTrnRec",
        ns
    )

    expected_count = len(expected_entries)
    actual_count = len(part_transactions)

    if actual_count != expected_count:
        frappe.throw(
            _(
                "Finacle XML entry count mismatch. "
                "Expected {0} entries but XML contains {1}."
            ).format(expected_count, actual_count)
        )

    xml_debit = Decimal("0.00")
    xml_credit = Decimal("0.00")

    for idx, part in enumerate(part_transactions, start=1):

        flag_node = part.find("f:CreditDebitFlg", ns)
        amount_node = part.find("f:TrnAmt/f:amountValue", ns)

        if flag_node is None or amount_node is None:
            frappe.throw(
                _("Finacle XML entry #{0} is missing Debit/Credit flag or amount.")
                .format(idx)
            )

        flag = (flag_node.text or "").strip().upper()
        amount = to_decimal(
            amount_node.text,
            field_name=f"XML Entry #{idx} Amount"
        )

        if amount <= Decimal("0.00"):
            frappe.throw(
                _("Finacle XML entry #{0} has an invalid amount.")
                .format(idx)
            )

        if flag == "D":
            xml_debit += amount
        elif flag == "C":
            xml_credit += amount
        else:
            frappe.throw(
                _("Finacle XML entry #{0} has invalid flag: {1}")
                .format(idx, flag)
            )

    if xml_debit == Decimal("0.00") or xml_credit == Decimal("0.00"):
        frappe.throw(
            _("Generated XML must contain both Debit and Credit entries."))

    if xml_debit != xml_credit:
        frappe.throw(
            _(
                "Generated Finacle XML is unbalanced. "
                "Debit: {0}, Credit: {1}."
            ).format(xml_debit, xml_credit)
        )

    return {
        "entry_count": actual_count,
        "total_debit": xml_debit,
        "total_credit": xml_credit,
    }


def _format_value_date(value_date=None):
    """Format value date as Finacle FIXML timestamp YYYY-MM-DDTHH:MM:SS.000."""
    if not value_date:
        return datetime.now().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
    if isinstance(value_date, datetime):
        return value_date.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
    date_str = str(value_date).strip()
    if "T" in date_str:
        return date_str
    return f"{date_str}T00:00:00.000"


def build_xfer_trn_add_xml(
    entries,
    request_uuid,
    currency=DEFAULT_CURRENCY,
    message_datetime=None,
    bank_id="01",
    channel_id="COR",
):
    """Construct a multi-leg Finacle XferTrnAdd FIXML request after validating entries."""
    validate_xfer_entries(entries)

    if not request_uuid:
        frappe.throw(_("Request UUID is required to build Finacle XML."))

    msg_dt = message_datetime or datetime.now().strftime(
        "%Y-%m-%dT%H:%M:%S.%f")[:-3]
    curr = xml_escape(str(currency or DEFAULT_CURRENCY).strip())
    req_uuid_escaped = xml_escape(str(request_uuid).strip())

    part_blocks = []
    for entry in entries:
        acct = xml_escape(str(entry["account_number"]).strip())
        raw_type = str(entry["transaction_type"]).strip().upper()
        flg = "D" if raw_type in ("DEBIT", "D") else "C"
        amt = to_decimal(entry["amount"])
        particular = xml_escape(
            str(entry.get("particular") or "Commission Transaction").strip())
        val_dt = xml_escape(_format_value_date(entry.get("value_date")))

        part_blocks.append(
            f"""                    <PartTrnRec>
                        <AcctId>
                            <AcctId>{acct}</AcctId>
                        </AcctId>
                        <CreditDebitFlg>{flg}</CreditDebitFlg>
                        <TrnAmt>
                            <amountValue>{amt:.2f}</amountValue>
                            <currencyCode>{curr}</currencyCode>
                        </TrnAmt>
                        <TrnParticulars>{particular}</TrnParticulars>
                        <ValueDt>{val_dt}</ValueDt>
                    </PartTrnRec>"""
        )

    all_parts_xml = "".join(part_blocks)

    return f"""<?xml version="1.0" encoding="UTF-8"?>
    <FIXML xsi:schemaLocation="http://www.finacle.com/fixml XferTrnAdd.xsd" xmlns="http://www.finacle.com/fixml" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
        <Header>
            <RequestHeader>
                <MessageKey>
                    <RequestUUID>{req_uuid_escaped}</RequestUUID>
                    <ServiceRequestId>XferTrnAdd</ServiceRequestId>
                    <ServiceRequestVersion>10.2</ServiceRequestVersion>
                    <ChannelId>{xml_escape(channel_id)}</ChannelId>
                </MessageKey>
                <RequestMessageInfo>
                    <BankId>{xml_escape(bank_id)}</BankId>
                    <MessageDateTime>{xml_escape(msg_dt)}</MessageDateTime>
                </RequestMessageInfo>
                <Security>
                    <Token>
                        <PasswordToken>
                            <UserId></UserId>
                            <Password></Password>
                        </PasswordToken>
                    </Token>
                </Security>
            </RequestHeader>
        </Header>
        <Body>
            <XferTrnAddRequest>
                <XferTrnAddRq>
                    <XferTrnHdr>
                        <TrnType>T</TrnType>
                        <TrnSubType>CI</TrnSubType>
                    </XferTrnHdr>
                    <XferTrnDetail>
    {all_parts_xml}
                    </XferTrnDetail>
                </XferTrnAddRq>
            </XferTrnAddRequest>
        </Body>
    </FIXML>"""


def _extract_error_details(error_node):
    """Extract ErrorCode and ErrorDesc from FISystemException or FIBusinessException."""
    if not isinstance(error_node, dict):
        return "", ""

    for exc_key in ("FIBusinessException", "FISystemException"):
        exc = error_node.get(exc_key)
        if not isinstance(exc, dict):
            continue
        details = exc.get("ErrorDetail")
        if isinstance(details, list) and details:
            first = details[0] or {}
            return (
                str(first.get("ErrorCode") or "").strip(),
                str(first.get("ErrorDesc") or "").strip(),
            )
        if isinstance(details, dict):
            return (
                str(details.get("ErrorCode") or "").strip(),
                str(details.get("ErrorDesc") or "").strip(),
            )

    return "", ""


def parse_xfer_trn_add_response(response_text, http_status_code=200):
    """
    Parse and classify a Finacle XferTrnAdd XML response.

    Returns a dict with:
    - outcome: 'SUCCESS' | 'FAILED' | 'RECONCILIATION_REQUIRED'
    - success: bool
    - transaction_id: str
    - host_status: str
    - error_code: str
    - error_description: str
    - request_uuid: str
    - ubus_transaction_id: str
    - host_transaction_id: str
    - message: str
    """
    if not response_text or not str(response_text).strip():
        return {
            "outcome": "RECONCILIATION_REQUIRED" if http_status_code < 400 or http_status_code >= 500 else "FAILED",
            "success": False,
            "transaction_id": "",
            "host_status": "EMPTY",
            "error_code": "",
            "error_description": "",
            "request_uuid": "",
            "ubus_transaction_id": "",
            "host_transaction_id": "",
            "message": f"Empty response from Finacle (HTTP {http_status_code}).",
        }

    try:
        response_dict = xmltodict.parse(response_text)
    except Exception as exc:
        return {
            "outcome": "RECONCILIATION_REQUIRED",
            "success": False,
            "transaction_id": "",
            "host_status": "PARSE_ERROR",
            "error_code": "",
            "error_description": str(exc),
            "request_uuid": "",
            "ubus_transaction_id": "",
            "host_transaction_id": "",
            "message": f"Unable to parse Finacle XML response: {exc}",
        }

    fixml = response_dict.get("FIXML") or {}
    if not isinstance(fixml, dict) or not fixml:
        return {
            "outcome": "RECONCILIATION_REQUIRED",
            "success": False,
            "transaction_id": "",
            "host_status": "INVALID_FIXML",
            "error_code": "",
            "error_description": "",
            "request_uuid": "",
            "ubus_transaction_id": "",
            "host_transaction_id": "",
            "message": "Finacle response missing FIXML root element.",
        }

    header = fixml.get("Header") or {}
    response_header = header.get("ResponseHeader") or {}
    request_message_key = response_header.get("RequestMessageKey") or {}
    host_transaction = response_header.get("HostTransaction") or {}
    ubus_transaction = response_header.get("UBUSTransaction") or {}

    body = fixml.get("Body") or {}
    transfer_response = body.get("XferTrnAddResponse") or {}
    transfer_result = transfer_response.get("XferTrnAddRs") or {}
    trn_identifier = transfer_result.get("TrnIdentifier") or {}

    error = body.get("Error") or {}

    error_code, error_description = _extract_error_details(error)

    fi_system_exception = error.get("FISystemException") or {}

    error_detail = fi_system_exception.get("ErrorDetail") or {}

    host_status = str(host_transaction.get("Status") or "").strip().upper()
    transaction_id = str(trn_identifier.get("TrnId") or "").strip()
    request_uuid = str(request_message_key.get("RequestUUID") or "").strip()
    ubus_transaction_id = str(ubus_transaction.get("Id") or "").strip()
    host_transaction_id = str(host_transaction.get("Id") or "").strip()

    # Only HTTP 200 + host SUCCESS + non-empty TrnId is confirmed success.
    if http_status_code == 200 and host_status == "SUCCESS":
        if transaction_id:
            return {
                "outcome": "SUCCESS",
                "success": True,
                "transaction_id": transaction_id,
                "host_status": host_status,
                "error_code": "",
                "error_description": "",
                "request_uuid": request_uuid,
                "ubus_transaction_id": ubus_transaction_id,
                "host_transaction_id": host_transaction_id,
                "message": f"Finacle transaction succeeded. TrnId: {transaction_id}",
            }
        return {
            "outcome": "RECONCILIATION_REQUIRED",
            "success": False,
            "transaction_id": "",
            "host_status": host_status,
            "error_code": error_detail.get("ErrorCode", ""),
            "error_description": error_detail.get("ErrorDesc", ""),
            "request_uuid": request_uuid,
            "ubus_transaction_id": ubus_transaction_id,
            "host_transaction_id": host_transaction_id,
            "message": "Finacle returned SUCCESS status but did not include TrnId. Reconciliation required.",
        }

    parts = []
    if error_code:
        parts.append(f"ErrorCode: {error_code}")
    if error_description:
        parts.append(error_description)
    if host_status:
        parts.append(f"HostStatus: {host_status}")
    if http_status_code != 200:
        parts.append(f"HTTP: {http_status_code}")

    message = " | ".join(parts) or "Finacle did not return a success status."

    # Confirmed host failure (FAILURE / FAILED / ERROR) or 4xx rejection
    if host_status in ("FAILURE", "FAILED", "ERROR") or (400 <= http_status_code < 500):
        outcome = "FAILED"
    else:
        outcome = "RECONCILIATION_REQUIRED"

    return {
        "outcome": outcome,
        "success": False,
        "transaction_id": transaction_id,
        "host_status": host_status or "UNKNOWN",
        "error_code": error_detail.get("ErrorCode", ""),
        "error_description": error_detail.get("ErrorDesc", ""),
        "request_uuid": request_uuid,
        "ubus_transaction_id": ubus_transaction_id,
        "host_transaction_id": host_transaction_id,
        "message": message,
    }


def send_xfer_trn_add_request(xml_payload, config=None):
    """
    Send a prepared XferTrnAdd XML payload to Finacle and return structured result.

    Handles timeouts, connection errors, HTTP errors, and XML parsing safely.
    """
    cfg = config or get_finacle_config(require_enabled=True)
    start_ts = time.monotonic()

    try:
        response = requests.post(
            cfg["finacle_api_url"],
            data=xml_payload.encode("utf-8"),
            headers={"Content-Type": "application/xml"},
            verify=cfg["ssl_verify"],
            timeout=(cfg["connection_timeout"], cfg["read_timeout"]),
        )
    # except (Timeout, ReadTimeout) as exc:
    #     duration = round(time.monotonic() - start_ts, 4)
    #     return {
    #         "outcome": "RECONCILIATION_REQUIRED",
    #         "success": False,
    #         "http_status_code": 0,
    #         "raw_response": "",
    #         "transaction_id": "",
    #         "host_status": "CONNECT_TIMEOUT",
    #         "error_code": "CONNECT_TIMEOUT",
    #         "error_description": str(exc),
    #         "message": "Finacle API timeout occurred. Transaction status is unknown; reconciliation required.",
    #         "duration": duration,
    #     }
    # except ConnectionError as exc:
    #     duration = round(time.monotonic() - start_ts, 4)
    #     return {
    #         "outcome": "RECONCILIATION_REQUIRED",
    #         "success": False,
    #         "http_status_code": 0,
    #         "raw_response": "",
    #         "transaction_id": "",
    #         "host_status": "CONNECTION_ERROR",
    #         "error_code": "CONNECTION_ERROR",
    #         "error_description": str(exc),
    #         "message": "Unable to confirm Finacle API response due to connection error; reconciliation required.",
    #         "duration": duration,
    #     }
    # except RequestException as exc:
    #     duration = round(time.monotonic() - start_ts, 4)
    #     return {
    #         "outcome": "RECONCILIATION_REQUIRED",
    #         "success": False,
    #         "http_status_code": 0,
    #         "raw_response": "",
    #         "transaction_id": "",
    #         "host_status": "REQUEST_ERROR",
    #         "error_code": "REQUEST_ERROR",
    #         "error_description": str(exc),
    #         "message": f"Finacle HTTP request error: {exc}",
    #         "duration": duration,
    #     }
    except ConnectTimeout as exc:
        duration = round(time.monotonic() - start_ts, 4)

        frappe.logger("finacle_xfer").error(
            f"Finacle connection timeout: {exc}"
        )

        return {
            "outcome": "RECONCILIATION_REQUIRED",
            "success": False,
            "http_status_code": 0,
            "raw_response": "",
            "transaction_id": "",
            "host_status": "CONNECT_TIMEOUT",
            "error_code": "CONNECT_TIMEOUT",
            "error_description": str(exc),
            "exception_type": type(exc).__name__,
            "message": (
                "Unable to establish connection with Finacle within the "
                "configured connection timeout. Check network connectivity."
            ),
            "duration": duration,
        }

    except ReadTimeout as exc:
        duration = round(time.monotonic() - start_ts, 4)

        frappe.logger("finacle_xfer").error(
            f"Finacle read timeout. Request may have been processed: {exc}"
        )

        return {
            "outcome": "RECONCILIATION_REQUIRED",
            "success": False,
            "http_status_code": 0,
            "raw_response": "",
            "transaction_id": "",
            "host_status": "READ_TIMEOUT",
            "error_code": "READ_TIMEOUT",
            "error_description": str(exc),
            "exception_type": type(exc).__name__,
            "message": (
                "Finacle connection was established, but no response was "
                "received within the configured read timeout. Transaction "
                "may have been processed. Reconciliation required."
            ),
            "duration": duration,
        }

    except Timeout as exc:
        duration = round(time.monotonic() - start_ts, 4)

        return {
            "outcome": "RECONCILIATION_REQUIRED",
            "success": False,
            "http_status_code": 0,
            "raw_response": "",
            "transaction_id": "",
            "host_status": "TIMEOUT",
            "error_code": "TIMEOUT",
            "error_description": str(exc),
            "exception_type": type(exc).__name__,
            "message": f"Finacle API timeout: {exc}. Reconciliation required.",
            "duration": duration,
        }

    duration = round(time.monotonic() - start_ts, 4)
    raw_response = response.text or ""
    parsed = parse_xfer_trn_add_response(
        raw_response, http_status_code=response.status_code)
    parsed["http_status_code"] = response.status_code
    parsed["raw_response"] = raw_response
    parsed["duration"] = duration
    return parsed
