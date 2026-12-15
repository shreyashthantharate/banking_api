# Copyright (c) 2026, Talib Sheikh and Contributors
# See license.txt

from decimal import Decimal
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, nowdate

from banking_api.banking_api.doctype.commission_request.commission_sje_service import (
	execute_commission_request_workflow,
	fetch_linked_commission_payments,
	get_active_commission_gl_mappings,
	plan_stage1_entries,
	plan_stage2_batches,
	reconcile_sje_batch,
)
from banking_api.banking_api.doctype.sahayog_journal_entry.sahayog_journal_entry import (
	execute_sje_batches,
)
from banking_api.banking_api.finacle_xfer_service import (
	MAX_FINACLE_ENTRIES,
	build_xfer_trn_add_xml,
	parse_xfer_trn_add_response,
	validate_xfer_entries,
)


def _make_finacle_success_xml(trn_id="TRN123456", request_uuid="REQ001"):
	return f"""<?xml version="1.0" encoding="UTF-8"?>
<FIXML xmlns="http://www.finacle.com/fixml">
    <Header>
        <ResponseHeader>
            <RequestMessageKey><RequestUUID>{request_uuid}</RequestUUID></RequestMessageKey>
            <HostTransaction><Status>SUCCESS</Status><Id>HOST1</Id></HostTransaction>
            <UBUSTransaction><Id>UBUS1</Id></UBUSTransaction>
        </ResponseHeader>
    </Header>
    <Body>
        <XferTrnAddResponse>
            <XferTrnAddRs>
                <TrnIdentifier><TrnId>{trn_id}</TrnId></TrnIdentifier>
            </XferTrnAddRs>
        </XferTrnAddResponse>
    </Body>
</FIXML>"""


def _make_finacle_failure_xml(error_code="E101", error_desc="Insufficient Balance", host_status="FAILURE"):
	return f"""<?xml version="1.0" encoding="UTF-8"?>
<FIXML xmlns="http://www.finacle.com/fixml">
    <Header>
        <ResponseHeader>
            <HostTransaction><Status>{host_status}</Status></HostTransaction>
        </ResponseHeader>
    </Header>
    <Body>
        <Error>
            <FIBusinessException>
                <ErrorDetail>
                    <ErrorCode>{error_code}</ErrorCode>
                    <ErrorDesc>{error_desc}</ErrorDesc>
                </ErrorDetail>
            </FIBusinessException>
        </Error>
    </Body>
</FIXML>"""


class TestCommissionRequestSJEWorkflow(FrappeTestCase):
	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		self.test_date = nowdate()
		self._created_docs = []
		self._orig_settings = self._backup_commission_settings()
		self._setup_commission_settings()
		self._ensure_test_products()

	def tearDown(self):
		self._restore_commission_settings()
		for doctype, name in reversed(self._created_docs):
			if frappe.db.exists(doctype, name):
				try:
					doc = frappe.get_doc(doctype, name)
					if doc.docstatus == 1:
						frappe.db.set_value(doctype, name, "docstatus", 2)
					frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
				except Exception:
					pass
		frappe.db.commit()
		super().tearDown()

	def _backup_commission_settings(self):
		s = frappe.get_single("Commission Settings")
		return {
			"enable_commission_payment": s.enable_commission_payment,
			"finacle_api_url": s.finacle_api_url,
			"debit_account_number": s.debit_account_number,
			"sje_max_retry_count": getattr(s, "sje_max_retry_count", 10),
			"sje_retry_delay_minutes": getattr(s, "sje_retry_delay_minutes", 30),
			"commission_gls": [
				{
					"gl_type": r.gl_type,
					"account_number": r.account_number,
					"gl_particular": r.gl_particular,
					"is_active": r.is_active,
				}
				for r in (s.commission_gls or [])
			],
		}

	def _restore_commission_settings(self):
		s = frappe.get_single("Commission Settings")
		s.enable_commission_payment = self._orig_settings["enable_commission_payment"]
		s.finacle_api_url = self._orig_settings["finacle_api_url"]
		s.debit_account_number = self._orig_settings["debit_account_number"]
		s.sje_max_retry_count = self._orig_settings["sje_max_retry_count"]
		s.sje_retry_delay_minutes = self._orig_settings["sje_retry_delay_minutes"]
		s.set("commission_gls", self._orig_settings["commission_gls"])
		s.save(ignore_permissions=True)
		frappe.db.commit()

	def _setup_commission_settings(self):
		s = frappe.get_single("Commission Settings")
		s.enable_commission_payment = 1
		s.finacle_api_url = "https://mock-finacle.local/FISERVLET/fihttp"
		s.debit_account_number = "000100000000001"
		s.sje_max_retry_count = 3
		s.sje_retry_delay_minutes = 30
		s.set(
			"commission_gls",
			[
				{"gl_type": "TDS", "account_number": "100000000000001", "gl_particular": "TDS GL", "is_active": 1},
				{"gl_type": "Mobile Deduction", "account_number": "100000000000002", "gl_particular": "Mob Ded GL", "is_active": 1},
				{"gl_type": "Payable GL", "account_number": "100000000000003", "gl_particular": "Payable GL", "is_active": 1},
			],
		)
		s.save(ignore_permissions=True)
		frappe.db.commit()

	def _ensure_test_products(self):
		self._upsert_product("TPROD_FD", "FD", "01750010003")
		self._upsert_product("TPROD_RD", "RD", "01750010003")

	def _upsert_product(self, code, group_name, product_gl, enabled=1):
		if frappe.db.exists("Product", code):
			frappe.db.set_value(
				"Product",
				code,
				{"group_name": group_name, "product_gl": product_gl, "enabled": enabled},
			)
		else:
			doc = frappe.get_doc(
				{
					"doctype": "Product",
					"product_code": code,
					"product_name": f"Test {code}",
					"group_name": group_name,
					"product_gl": product_gl,
					"enabled": enabled,
				}
			)
			doc.insert(ignore_permissions=True)
			self._created_docs.append(("Product", doc.name))

	def _create_commission_request(self, commission_date=None, workflow_state="Approved", docstatus=1):
		cr = frappe.get_doc(
			{
				"doctype": "Commission Request",
				"commission_date": commission_date or self.test_date,
			}
		)
		cr.insert(ignore_permissions=True)
		if workflow_state != "Draft" or docstatus != 0:
			frappe.db.set_value(
				"Commission Request",
				cr.name,
				{"docstatus": docstatus, "workflow_state": workflow_state},
			)
			cr.reload()
		self._created_docs.append(("Commission Request", cr.name))
		return cr

	def _create_commission_payment(
		self,
		cr_name,
		sol_id="1001",
		agent_code="AG001",
		creation_date=None,
		gross=1000,
		tds=50,
		deduction=20,
		netpay=830,
		security=100,
		group_name="FD",
		operative_acct="200000000000001",
		saving_acct="200000000000002",
		payment_status="Due",
		extra_rows=None,
	):
		rows = [
			{
				"group_name": group_name,
				"group_wise_gross_commission_amount": gross,
				"group_wise_tds_amount": tds,
				"group_wise_deduction_amount": deduction,
				"group_wise_netpay_amount": netpay,
				"group_wise_security_deposit_amount": security,
				"group_wise_final_netpay_amount": netpay,
			}
		]
		if extra_rows:
			rows.extend(extra_rows)

		cp = frappe.get_doc(
			{
				"doctype": "Commission Payment",
				"payment_type": "Normal",
				"due_date": creation_date or self.test_date,
				"payment_year": 2026,
				"agent_code": agent_code,
				"agent_operative_account": operative_acct,
				"agent_saving_account": saving_acct,
				"sol_id": sol_id,
				"commission_request_reference": cr_name,
				"commission_creation_date": creation_date or self.test_date,
				"payment_status": payment_status,
				"gross_commission": sum(r["group_wise_gross_commission_amount"] for r in rows),
				"tds_amount": sum(r["group_wise_tds_amount"] for r in rows),
				"deduction_amount": sum(r["group_wise_deduction_amount"] for r in rows),
				"netpay_amount": sum(r["group_wise_netpay_amount"] for r in rows),
				"security_deposit_amount": sum(r["group_wise_security_deposit_amount"] for r in rows),
				"group_wise_details": rows,
			}
		)
		cp.insert(ignore_permissions=True)
		self._created_docs.append(("Commission Payment", cp.name))
		return cp

	# ================= 1. SELECTION & APPROVAL =================
	def test_exact_commission_payment_selection_filters(self):
		cr1 = self._create_commission_request(commission_date=self.test_date)
		cr2 = self._create_commission_request(commission_date=self.test_date)

		cp_match = self._create_commission_payment(cr1.name, agent_code="AG_MATCH", creation_date=self.test_date)
		self._create_commission_payment(cr2.name, agent_code="AG_OTHER_CR", creation_date=self.test_date)
		self._create_commission_payment(cr1.name, agent_code="AG_OTHER_DT", creation_date=add_days(self.test_date, -1))

		selected = fetch_linked_commission_payments(cr1)
		self.assertEqual([p.name for p in selected], [cp_match.name])

	def test_no_matching_payments_throws_error(self):
		cr = self._create_commission_request(commission_date=self.test_date)
		with self.assertRaises(frappe.ValidationError):
			fetch_linked_commission_payments(cr)

	def test_unapproved_commission_request_cannot_execute(self):
		cr = self._create_commission_request(workflow_state="Pending", docstatus=0)
		self._create_commission_payment(cr.name)
		with self.assertRaises(frappe.ValidationError):
			execute_commission_request_workflow(cr.name)

	# ================= 2. STAGE 1 PRODUCT GL & SETTINGS =================
	def test_stage1_product_gl_construction_and_aggregation(self):
		cr = self._create_commission_request()
		cp1 = self._create_commission_payment(cr.name, sol_id="1001", agent_code="AG1", group_name="FD", gross=1000, tds=50, deduction=20, netpay=830, security=100)
		cp2 = self._create_commission_payment(cr.name, sol_id="1001", agent_code="AG2", group_name="FD", gross=500, tds=25, deduction=10, netpay=415, security=50)
		cp3 = self._create_commission_payment(cr.name, sol_id="1002", agent_code="AG3", group_name="RD", gross=300, tds=15, deduction=5, netpay=250, security=30)

		gl_map = get_active_commission_gl_mappings()
		plan = plan_stage1_entries([cp1, cp2, cp3], gl_map, self.test_date)

		# Multiple SOLs combined into 1 batch
		self.assertEqual(plan["batch_count"], 1)
		debits = [e for e in plan["entries"] if e["transaction_type"] == "Debit"]
		credits = [e for e in plan["entries"] if e["transaction_type"] == "Credit"]

		# 1001+01750010003 aggregated to 1500.00, 1002+01750010003 = 300.00
		debit_by_acct = {d["account_number"]: d["amount"] for d in debits}
		self.assertEqual(debit_by_acct, {"100101750010003": 1500.0, "100201750010003": 300.0})

		credit_by_cat = {c["account_category"]: c["amount"] for c in credits}
		self.assertEqual(credit_by_cat["TDS GL"], 90.0)
		self.assertEqual(credit_by_cat["Mobile Deduction GL"], 35.0)
		# Payable GL = NetPay (1495) + Security (180) = 1675
		self.assertEqual(credit_by_cat["Payable GL"], 1675.0)

	def test_invalid_sol_and_product_gl_rejected(self):
		cr = self._create_commission_request()
		gl_map = get_active_commission_gl_mappings()

		cp_bad_sol = self._create_commission_payment(cr.name, sol_id="10A", agent_code="AG_BSOL")
		with self.assertRaises(frappe.ValidationError):
			plan_stage1_entries([cp_bad_sol], gl_map, self.test_date)

		cp_missing_grp = self._create_commission_payment(cr.name, sol_id="1001", agent_code="AG_MGRP", group_name="MIS")
		with self.assertRaises(frappe.ValidationError):
			plan_stage1_entries([cp_missing_grp], gl_map, self.test_date)

	def test_ambiguous_product_gl_rejected(self):
		self._upsert_product("TPROD_FD_CONFLICT", "FD", "01750019999")
		cr = self._create_commission_request()
		cp = self._create_commission_payment(cr.name, sol_id="1001", group_name="FD")
		gl_map = get_active_commission_gl_mappings()
		with self.assertRaises(frappe.ValidationError):
			plan_stage1_entries([cp], gl_map, self.test_date)

	def test_missing_and_duplicate_commission_settings_gl_rejected(self):
		s = frappe.get_single("Commission Settings")
		s.set("commission_gls", [
			{"gl_type": "TDS", "account_number": "100000000000001", "is_active": 1},
			{"gl_type": "TDS", "account_number": "100000000000009", "is_active": 1},
			{"gl_type": "Mobile Deduction", "account_number": "100000000000002", "is_active": 1},
			{"gl_type": "Payable GL", "account_number": "100000000000003", "is_active": 1},
		])
		s.save(ignore_permissions=True)
		with self.assertRaises(frappe.ValidationError):
			get_active_commission_gl_mappings()

		s.reload()
		s.set("commission_gls", [
			{"gl_type": "TDS", "account_number": "100000000000001", "is_active": 1},
		])
		s.save(ignore_permissions=True)
		with self.assertRaises(frappe.ValidationError):
			get_active_commission_gl_mappings()

	def test_stage1_reconciliation_mismatch_prevents_execution(self):
		cr = self._create_commission_request()
		cp = self._create_commission_payment(cr.name, gross=1000, tds=50, deduction=20, netpay=800, security=100)  # sum=970 != 1000
		gl_map = get_active_commission_gl_mappings()
		with self.assertRaises(frappe.ValidationError):
			plan_stage1_entries([cp], gl_map, self.test_date)

	# ================= 3. STAGE 1 & STAGE 2 BATCHING (2000-ENTRY LIMIT) =================
	def test_stage1_2000_entry_limit_and_balanced_splitting(self):
		# Create 2005 synthetic unique-SOL payments in memory to verify 2,000-entry splitting
		gl_map = get_active_commission_gl_mappings()
		payments = []
		for i in range(1, 2006):
			sol = f"{1000 + i:04d}"
			payments.append(
				frappe._dict(
					name=f"CP-SYNTH-{i}",
					sol_id=sol,
					agent_code=f"AG{i}",
					agent_operative_account=f"20000000000{i:04d}",
					agent_saving_account=f"30000000000{i:04d}",
					group_wise_details=[
						frappe._dict(
							group_name="FD",
							group_wise_gross_commission_amount=100.33,
							group_wise_tds_amount=5.01,
							group_wise_deduction_amount=2.02,
							group_wise_netpay_amount=83.30,
							group_wise_security_deposit_amount=10.00,
						)
					],
				)
			)

		plan = plan_stage1_entries(payments, gl_map, self.test_date)
		self.assertEqual(plan["batch_count"], 2)

		by_batch = {}
		for e in plan["entries"]:
			by_batch.setdefault(e["api_batch_number"], []).append(e)

		for b_no, b_entries in by_batch.items():
			self.assertLessEqual(len(b_entries), MAX_FINACLE_ENTRIES)
			res = validate_xfer_entries(b_entries)
			self.assertEqual(res["total_debit"], res["total_credit"])

		total_tds = sum(Decimal(str(e["amount"])) for e in plan["entries"] if e["account_category"] == "TDS GL")
		self.assertEqual(total_tds, Decimal("5.01") * 2005)

	def test_stage2_10_sol_grouping_and_oversized_split(self):
		gl_map = get_active_commission_gl_mappings()
		payments = [
			frappe._dict(
				name="CP-1", sol_id="1001", agent_code="A1",
				agent_operative_account="200000000000001", agent_saving_account="300000000000001",
				group_wise_details=[frappe._dict(group_name="FD", group_wise_netpay_amount=500, group_wise_security_deposit_amount=50)],
			),
			frappe._dict(
				name="CP-2", sol_id="1010", agent_code="A2",
				agent_operative_account="200000000000002", agent_saving_account="300000000000002",
				group_wise_details=[frappe._dict(group_name="FD", group_wise_netpay_amount=300, group_wise_security_deposit_amount=30)],
			),
			frappe._dict(
				name="CP-3", sol_id="1235", agent_code="A3",
				agent_operative_account="200000000000003", agent_saving_account="300000000000003",
				group_wise_details=[frappe._dict(group_name="FD", group_wise_netpay_amount=200, group_wise_security_deposit_amount=20)],
			),
		]

		plans = plan_stage2_batches(payments, gl_map, self.test_date)
		# Only 2 non-empty 10-SOL buckets: 1001-1010 and 1231-1240
		self.assertEqual(len(plans), 2)
		self.assertEqual((plans[0]["sol_from"], plans[0]["sol_to"]), ("1001", "1010"))
		self.assertEqual((plans[1]["sol_from"], plans[1]["sol_to"]), ("1231", "1240"))

		for p in plans:
			res = validate_xfer_entries(p["entries"])
			self.assertEqual(res["total_debit"], res["total_credit"])

	# ================= 4. END-TO-END MOCKED FINACLE EXECUTION =================
	@patch("banking_api.banking_api.finacle_xfer_service.requests.post")
	def test_end_to_end_stage1_and_stage2_success(self, mock_post):
		cr = self._create_commission_request()
		cp1 = self._create_commission_payment(cr.name, sol_id="1001", agent_code="AG1")
		cp2 = self._create_commission_payment(cr.name, sol_id="1015", agent_code="AG2")

		def fake_post(url, data=None, headers=None, verify=None, timeout=None):
			resp = MagicMock()
			resp.status_code = 200
			resp.text = _make_finacle_success_xml(trn_id=f"FIN{mock_post.call_count:04d}")
			return resp

		mock_post.side_effect = fake_post

		result = execute_commission_request_workflow(cr.name)
		self.assertEqual(result["status"], "SUCCESS")

		cr.reload()
		self.assertEqual(cr.execution_status, "Completed")
		# 1 Stage 1 SJE + 2 Stage 2 SJEs (1001-1010 and 1011-1020)
		self.assertEqual(len(cr.sje_details), 3)
		for row in cr.sje_details:
			self.assertEqual(row.execution_status, "Success")
			self.assertTrue(row.finacle_transaction_id)
			self._created_docs.append(("Sahayog Journal Entry", row.sahayog_journal_entry))

		cp1.reload()
		cp2.reload()
		self.assertEqual(cp1.payment_status, "Paid")
		self.assertEqual(cp2.payment_status, "Paid")
		self.assertTrue(cp1.gl_distribution_sje)
		self.assertTrue(cp1.agent_payment_sje)
		self.assertTrue(cp1.gl_distribution_transaction_id)
		self.assertTrue(cp1.transaction_id)

		# Re-triggering completed request must NOT send any more Finacle calls
		prev_calls = mock_post.call_count
		res2 = execute_commission_request_workflow(cr.name)
		self.assertEqual(res2["status"], "SUCCESS")
		self.assertEqual(mock_post.call_count, prev_calls)

	@patch("banking_api.banking_api.finacle_xfer_service.requests.post")
	def test_stage1_failure_blocks_stage2_and_preserves_due_status(self, mock_post):
		cr = self._create_commission_request()
		cp = self._create_commission_payment(cr.name, sol_id="1001")

		resp = MagicMock()
		resp.status_code = 200
		resp.text = _make_finacle_failure_xml()
		mock_post.return_value = resp

		res = execute_commission_request_workflow(cr.name)
		self.assertEqual(res["status"], "FAILED")
		self.assertEqual(res["stage"], "GL Distribution")

		cr.reload()
		self.assertEqual(cr.execution_status, "Failed")
		# Only Stage 1 SJE created; Stage 2 never started
		self.assertEqual(len(cr.sje_details), 1)
		self.assertEqual(cr.sje_details[0].transaction_stage, "GL Distribution")
		self._created_docs.append(("Sahayog Journal Entry", cr.sje_details[0].sahayog_journal_entry))

		cp.reload()
		self.assertEqual(cp.payment_status, "Due")

	@patch("banking_api.banking_api.finacle_xfer_service.requests.post")
	def test_timeout_triggers_reconciliation_and_blocks_blind_retry(self, mock_post):
		from requests.exceptions import ReadTimeout

		cr = self._create_commission_request()
		self._create_commission_payment(cr.name, sol_id="1001")

		mock_post.side_effect = ReadTimeout("Simulated Finacle timeout")
		res = execute_commission_request_workflow(cr.name)
		self.assertEqual(res["status"], "RECONCILIATION_REQUIRED")

		cr.reload()
		self.assertEqual(cr.execution_status, "Reconciliation Required")
		sje_name = cr.sje_details[0].sahayog_journal_entry
		self._created_docs.append(("Sahayog Journal Entry", sje_name))

		# Blind retry must NOT make another HTTP call
		mock_post.reset_mock()
		mock_post.side_effect = None
		res_retry = execute_sje_batches(sje_name, respect_retry_delay=False)
		self.assertEqual(res_retry["status"], "RECONCILIATION_REQUIRED")
		self.assertEqual(mock_post.call_count, 0)

		# Manual reconciliation marks it Success
		rec = reconcile_sje_batch(sje_name, 1, "Success", finacle_transaction_id="MAN999", remarks="Verified in Finacle")
		self.assertEqual(rec["sje_status"], "Success")

	def test_finacle_response_parser_edge_cases(self):
		# HTTP 200 with FAILURE host status is NOT success
		p1 = parse_xfer_trn_add_response(_make_finacle_failure_xml(host_status="FAILURE"), http_status_code=200)
		self.assertFalse(p1["success"])
		self.assertEqual(p1["outcome"], "FAILED")

		# HTTP 200 with SUCCESS but missing TrnId -> Reconciliation Required
		no_trn = _make_finacle_success_xml(trn_id="")
		p2 = parse_xfer_trn_add_response(no_trn, http_status_code=200)
		self.assertFalse(p2["success"])
		self.assertEqual(p2["outcome"], "RECONCILIATION_REQUIRED")

		# Invalid XML -> Reconciliation Required
		p3 = parse_xfer_trn_add_response("<bad><xml", http_status_code=200)
		self.assertFalse(p3["success"])
		self.assertEqual(p3["outcome"], "RECONCILIATION_REQUIRED")

	def test_fixml_builder_supports_multi_leg_entries(self):
		entries = [
			{"account_number": "100101750010003", "transaction_type": "Debit", "amount": 500, "particular": "P1", "value_date": self.test_date},
			{"account_number": "100201750010004", "transaction_type": "Debit", "amount": 500, "particular": "P2", "value_date": self.test_date},
			{"account_number": "100000000000003", "transaction_type": "Credit", "amount": 1000, "particular": "P3", "value_date": self.test_date},
		]
		xml = build_xfer_trn_add_xml(entries, request_uuid="UUID12345")
		self.assertIn("<RequestUUID>UUID12345</RequestUUID>", xml)
		self.assertEqual(xml.count("<PartTrnRec>"), 3)
