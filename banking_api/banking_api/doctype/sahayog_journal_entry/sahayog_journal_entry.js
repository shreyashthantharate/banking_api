// Copyright (c) 2026, Talib Sheikh and contributors
// For license information, please see license.txt

frappe.ui.form.on("Sahayog Journal Entry", {
	refresh(frm) {
		if (frm.is_new()) return;

		const canReconcile =
			frappe.user_roles.includes("System Manager") ||
			frappe.user_roles.includes("Commission Request Checker") ||
			frappe.user_roles.includes("Commission Admin User");

		if (canReconcile && frm.doc.transaction_status === "Reconciliation Required") {
			frm.add_custom_button(__("Reconcile Batch"), () => {
				frappe.prompt(
					[
						{
							fieldname: "batch_number",
							fieldtype: "Int",
							label: __("API Batch Number"),
							reqd: 1,
							default: 1,
						},
						{
							fieldname: "resolution_status",
							fieldtype: "Select",
							label: __("Verified Finacle Status"),
							options: "Success\nFailed",
							reqd: 1,
						},
						{
							fieldname: "finacle_transaction_id",
							fieldtype: "Data",
							label: __("Finacle Transaction ID"),
							depends_on: "eval:doc.resolution_status=='Success'",
						},
						{
							fieldname: "remarks",
							fieldtype: "Small Text",
							label: __("Reconciliation Remarks"),
							reqd: 1,
						},
					],
					(values) => {
						frappe.call({
							method: "banking_api.banking_api.doctype.commission_request.commission_sje_service.reconcile_sje_batch",
							args: {
								sje_name: frm.doc.name,
								batch_number: values.batch_number,
								resolution_status: values.resolution_status,
								finacle_transaction_id: values.finacle_transaction_id,
								remarks: values.remarks,
							},
							freeze: true,
							callback() {
								frm.reload_doc();
							},
						});
					},
					__("Reconcile Finacle Batch"),
					__("Confirm")
				);
			}).addClass("btn-warning");
		}
	},
});
