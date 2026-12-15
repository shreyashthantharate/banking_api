// Copyright (c) 2026, Talib Sheikh and contributors
// For license information, please see license.txt

// frappe.ui.form.on("Commission Request", {
// 	refresh(frm) {

// 	},
// });


frappe.ui.form.on("Commission Request", {
    refresh(frm) {
        set_user_descriptions(frm);
        render_sje_controls(frm);
    },

    maker_user_id(frm) {
        set_user_descriptions(frm);
    },

    checker_user_id(frm) {
        set_user_descriptions(frm);
    }
});

function render_sje_controls(frm) {
    if (frm.is_new()) return;

    const status = frm.doc.execution_status;
    if (status) {
        const colorMap = {
            "Completed": "green",
            "Processing": "blue",
            "Pending": "orange",
            "Partially Completed": "orange",
            "Failed": "red",
            "Reconciliation Required": "red",
        };
        if (colorMap[status]) {
            frm.dashboard.set_headline_alert(
                __("SJE Execution Status: {0}", [status]),
                colorMap[status]
            );
        }
    }

    const canExecute =
        frappe.user_roles.includes("System Manager") ||
        frappe.user_roles.includes("Commission Request Checker") ||
        frappe.user_roles.includes("Commission Admin User");

    if (
        canExecute &&
        frm.doc.workflow_state === "Approved" &&
        frm.doc.docstatus === 1 &&
        ["Not Started", "Pending", "Failed", "Partially Completed"].includes(status)
    ) {
        frm.add_custom_button(__("Retry / Execute SJE"), () => {
            frappe.confirm(
                __("Execute or resume Finacle Sahayog Journal Entry processing for {0}?", [frm.doc.name]),
                () => {
                    frappe.call({
                        method: "banking_api.banking_api.doctype.commission_request.commission_sje_service.retry_commission_request_sje",
                        args: { commission_request_name: frm.doc.name },
                        freeze: true,
                        freeze_message: __("Processing Sahayog Journal Entries..."),
                        callback(r) {
                            const data = r.message || {};
                            frappe.msgprint({
                                title: __("SJE Execution Result"),
                                message: data.message || __("Processing completed."),
                                indicator: data.status === "SUCCESS" ? "green" : "orange",
                            });
                            frm.reload_doc();
                        },
                    });
                }
            );
        }).addClass("btn-primary");
    }
}

function set_user_descriptions(frm) {

    // Maker User Description
    if (frm.doc.maker_user_id) {

        frappe.db.get_value(
            "User",
            {
                username: frm.doc.maker_user_id
            },
            "full_name"
        ).then(r => {

            let full_name = r.message?.full_name;

            if (full_name) {
                frm.set_df_property(
                    "maker_user_id",
                    "description",
                    full_name
                );
            }
        });
    }

    // Checker User Description
    if (frm.doc.checker_user_id) {

        frappe.db.get_value(
            "User",
            {
                username: frm.doc.checker_user_id
            },
            "full_name"
        ).then(r => {

            let full_name = r.message?.full_name;

            if (full_name) {
                frm.set_df_property(
                    "checker_user_id",
                    "description",
                    full_name
                );
            }
        });
    }
}
