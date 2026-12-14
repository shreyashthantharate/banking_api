
import frappe
from tqdm import tqdm


def execute():
    """
    Update Commission Payment.sol_id using the first matching
    Commission record based on agent_code.

    Logic:
    1. Fetch Commission records ordered by creation date.
    2. Build a unique agent_code -> sol_id mapping.
    3. Fetch all Commission Payment records.
    4. Match agent_code and update sol_id.
    5. Display progress using tqdm.
    """

    frappe.logger().info("Starting Commission Payment SOL ID update")

    # ---------------------------------------------------------
    # STEP 1: Fetch Commission records
    # ---------------------------------------------------------

    commission_records = frappe.db.sql("""
        SELECT
            agent_code,
            sol_id
        FROM
            `tabCommission`
        WHERE
            IFNULL(agent_code, '') != ''
            AND IFNULL(sol_id, '') != ''
        ORDER BY
            creation ASC,
            name ASC
    """, as_dict=True)

    # ---------------------------------------------------------
    # STEP 2: Create unique agent_code -> sol_id mapping
    # ---------------------------------------------------------

    agent_sol_map = {}

    for record in commission_records:
        agent_code = record.agent_code

        # Keep the first matching Commission record
        if agent_code not in agent_sol_map:
            agent_sol_map[agent_code] = record.sol_id

    print(f"\nUnique Agent Codes Found: {len(agent_sol_map)}")

    # ---------------------------------------------------------
    # STEP 3: Fetch Commission Payment records
    # ---------------------------------------------------------

    payment_records = frappe.get_all(
        "Commission Payment",
        fields=["name", "agent_code", "sol_id"]
    )

    print(f"Total Commission Payment Records: {len(payment_records)}")

    # ---------------------------------------------------------
    # STEP 4: Update Commission Payment SOL ID
    # ---------------------------------------------------------

    updated_count = 0
    skipped_count = 0
    unmatched_count = 0

    batch_size = 500

    for index, payment in enumerate(
        tqdm(payment_records, desc="Updating SOL IDs", unit="records"),
        start=1
    ):

        agent_code = payment.agent_code

        if not agent_code or agent_code not in agent_sol_map:
            unmatched_count += 1
            continue

        sol_id = agent_sol_map[agent_code]

        # Avoid unnecessary database updates
        if payment.sol_id == sol_id:
            skipped_count += 1
            continue

        frappe.db.set_value(
            "Commission Payment",
            payment.name,
            "sol_id",
            sol_id,
            update_modified=False
        )

        updated_count += 1

        # Commit after every 500 records
        if index % batch_size == 0:
            frappe.db.commit()

    # Final commit
    frappe.db.commit()

    # ---------------------------------------------------------
    # STEP 5: Summary
    # ---------------------------------------------------------

    print("\n" + "=" * 55)
    print("COMMISSION PAYMENT SOL ID UPDATE SUMMARY")
    print("=" * 55)

    print(f"Unique Agent Codes       : {len(agent_sol_map)}")
    print(f"Total Payment Records    : {len(payment_records)}")
    print(f"Successfully Updated     : {updated_count}")
    print(f"Already Correct          : {skipped_count}")
    print(f"No Matching Agent Code  : {unmatched_count}")

    print("=" * 55)

    frappe.logger().info(
        f"""
        Commission Payment SOL ID Update Completed

        Unique Agent Codes: {len(agent_sol_map)}
        Total Records: {len(payment_records)}
        Updated: {updated_count}
        Already Correct: {skipped_count}
        Unmatched: {unmatched_count}
        """
    )
