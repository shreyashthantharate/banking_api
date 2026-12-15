app_name = "banking_api"
app_title = "Banking Api"
app_publisher = "Talib Sheikh"
app_description = "Banking API"
app_email = "talibsheikh16@gmail.com"
app_license = "mit"

# Fixtures
# ------------------
fixtures = [
    {
        "dt": "Email Template",
        "filters": [["name", "=", "Finacle EDR Sync Summary"]],
    }
]

# Apps
# ------------------

# required_apps = []

# Each item in the list will be shown as an app in the apps page
# add_to_apps_screen = [
# 	{
# 		"name": "banking_api",
# 		"logo": "/assets/banking_api/logo.png",
# 		"title": "Banking Api",
# 		"route": "/banking_api",
# 		"has_permission": "banking_api.api.permission.has_app_permission"
# 	}
# ]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/banking_api/css/banking_api.css"
# app_include_js = "/assets/banking_api/js/banking_api.js"

# include js, css files in header of web template
# web_include_css = "/assets/banking_api/css/banking_api.css"
# web_include_js = "/assets/banking_api/js/banking_api.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "banking_api/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
# doctype_js = {"doctype" : "public/js/doctype.js"}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "banking_api/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "banking_api.utils.jinja_methods",
# 	"filters": "banking_api.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "banking_api.install.before_install"
# after_install = "banking_api.install.after_install"

# Uninstallation
# ------------

# before_uninstall = "banking_api.uninstall.before_uninstall"
# after_uninstall = "banking_api.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "banking_api.utils.before_app_install"
# after_app_install = "banking_api.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "banking_api.utils.before_app_uninstall"
# after_app_uninstall = "banking_api.utils.after_app_uninstall"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "banking_api.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# DocType Class
# ---------------
# Override standard doctype classes

# override_doctype_class = {
# 	"ToDo": "custom_app.overrides.CustomToDo"
# }

# Document Events
# ---------------
# Hook on document methods and events

# doc_events = {
# 	"*": {
# 		"on_update": "method",
# 		"on_cancel": "method",
# 		"on_trash": "method"
# 	}
# }

doc_events = {
    "Share Application": {
        "after_insert": "banking_api.www.share_tracker.publish_share_tracker_update",
        "on_update": "banking_api.www.share_tracker.publish_share_tracker_update",
        "on_trash": "banking_api.www.share_tracker.publish_share_tracker_update"
    }
}

# Scheduled Tasks
# ---------------

# scheduler_events = {
# 	"all": [
# 		"banking_api.tasks.all"
# 	],
# 	"daily": [
# 		"banking_api.tasks.daily"
# 	],
# 	"hourly": [
# 		"banking_api.tasks.hourly"
# 	],
# 	"weekly": [
# 		"banking_api.tasks.weekly"
# 	],
# 	"monthly": [
# 		"banking_api.tasks.monthly"
# 	],
# }

scheduler_events = {
    # run share application sync and database integration hourly sync
    "hourly": [
        "banking_api.banking_api.doctype.share_application_settings.share_application_settings.run_share_application_sync_manual",
        "banking_api.banking_api.doctype.database_integration.database_integration.execute_hourly_sync",
        "banking_api.banking_api.doctype.commission_request.commission_sje_service.process_due_sje_retries"
    ],
    "daily": [
        "banking_api.banking_api.doctype.database_integration.database_integration.execute_daily_sync",
        "banking_api.banking_api.doctype.commission.commission.mark_due_deferred_commissions"
    ],

    "cron": {
        # Daily Commission auto-fetch at
        # "0 2 * * *": [
        #     "banking_api.banking_api.doctype.commission.commission.fetch_and_create_commission"
        # ],

        # "30 2 * * *": [
        #     "banking_api.banking_api.doctype.commission.commission.calculate_commission_for_all"
        # ],

        # sync employees to finacle every night at 2 AM
        # "0 2 * * *": [
        #     "banking_api.finacle_sync.sync_employees_to_finacle"
        # ],

        # run share application sync and payment
        "0 11,14,17 * * 1-6": [
            "banking_api.banking_api.doctype.share_application_settings.share_application_settings.run_bulk_share_application_payment"
        ],

        # retry share application payment
        "0 10,16 * * 1-6": [
            "banking_api.banking_api.doctype.share_application_settings.share_application_settings.retry_share_application_payment"
        ],

        # "41 12 * * *": [
        #     "banking_api.banking_api.doctype.commission.commission.delete_commissions_by_date"
        # ],

        # "45 12 * * *": [
        #     "banking_api.banking_api.doctype.commission.commission.fetch_and_create_commission"
        # ],


        # "55 12 * * *": [
        #     "banking_api.banking_api.doctype.commission.commission.calculate_commission_for_all"
        # ]


    }
}

# Testing
# -------

# before_tests = "banking_api.install.before_tests"

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "banking_api.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "banking_api.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
# before_request = ["banking_api.utils.before_request"]
# after_request = ["banking_api.utils.after_request"]

# Job Events
# ----------
# before_job = ["banking_api.utils.before_job"]
# after_job = ["banking_api.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"banking_api.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
# ignore_translatable_strings_from = []
