// Copyright (c) 2026, Talib Sheikh and contributors
// For license information, please see license.txt

// frappe.ui.form.on("Commission Request", {
// 	refresh(frm) {

// 	},
// });


frappe.ui.form.on("Commission Request", {
    refresh(frm) {
        set_user_descriptions(frm);
    },

    maker_user_id(frm) {
        set_user_descriptions(frm);
    },

    checker_user_id(frm) {
        set_user_descriptions(frm);
    }
});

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
