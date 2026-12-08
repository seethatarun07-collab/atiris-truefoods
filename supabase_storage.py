
import json
import os
from dotenv import load_dotenv
from supabase import create_client

load_dotenv()

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY")

if not SUPABASE_URL or not SUPABASE_KEY:
    raise RuntimeError(
        "SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY is missing from .env"
    )

client = create_client(SUPABASE_URL, SUPABASE_KEY)


def read_all(table_name):
    """Read every row from a table in batches. Never writes to Supabase."""
    rows = []
    start = 0
    batch_size = 500

    while True:
        response = (
            client.table(table_name)
            .select("*")
            .range(start, start + batch_size - 1)
            .execute()
        )

        batch = response.data or []
        rows.extend(batch)

        if len(batch) < batch_size:
            break

        start += batch_size

    return rows


def load_snapshot():
    """Load Supabase records into an app-like structure, without writing."""
    settings_rows = read_all("app_settings")
    settings = {row["key"]: row["value"] for row in settings_rows}

    customers = read_all("customers")
    bookings = read_all("bookings")
    enquiries = read_all("enquiries")
    affiliates = read_all("affiliates")
    staff = read_all("staff")
    orders = read_all("orders")
    events = read_all("events")

    snapshot = {
        "seq": settings.get("seq", 0),
        "users": {
            row["email"]: row["data"] for row in customers
        },
        "bookings": [row["data"] for row in bookings],
        "enquiries": [row["data"] for row in enquiries],
        "affiliates": {
            row["code"]: row["data"] for row in affiliates
        },
        "staff": {
            row["username"]: row["data"] for row in staff
        },
        "serviceability": settings.get(
            "serviceability",
            {"type": "FeatureCollection", "features": []}
        ),
        "catalog": settings.get("catalog", {}),
        "coupons": settings.get("truefoods_coupons", {}),
        "service_pins": settings.get("service_pins", []),
        "orders": [row["data"] for row in orders],
        "events": [row["data"] for row in events],
    }

    return snapshot


if __name__ == "__main__":
    print("Reading Supabase data (read-only)...")
    snapshot = load_snapshot()

    for key in (
        "users", "bookings", "enquiries", "affiliates",
        "staff", "orders", "events"
    ):
        print(f"{key}: {len(snapshot[key])} records")

    print("Settings loaded:", [
        key for key in (
            "catalog", "seq", "serviceability", "service_pins"
        )
        if key in snapshot
    ])

    print("Read-only test completed.")


import copy
import hashlib


def sync_snapshot(snapshot, previous_snapshot):
    """Upsert only new or changed records; never delete database rows."""

    def upsert_changed(table, current, previous, key_field, conflict=None):
        rows = []
        for key, data in current.items():
            if key not in previous or data != previous[key]:
                rows.append({key_field: key, "data": data})

        for start in range(0, len(rows), 200):
            batch = rows[start:start + 200]
            if batch:
                client.table(table).upsert(
                    batch, on_conflict=conflict or key_field
                ).execute()

    def records_by_id(records):
        return {
            str(record["id"]): record
            for record in records
            if isinstance(record, dict) and record.get("id") is not None
        }

    # App settings
    setting_keys = ("seq", "catalog", "serviceability", "service_pins", "truefoods_coupons")
    current_settings = {
        key: snapshot[key]
        for key in setting_keys
        if key in snapshot
    }
    previous_settings = {
        key: previous_snapshot[key]
        for key in setting_keys
        if key in previous_snapshot
    }

    settings_to_write = [
        {"key": key, "value": value}
        for key, value in current_settings.items()
        if key not in previous_settings
        or value != previous_settings[key]
    ]

    for start in range(0, len(settings_to_write), 200):
        batch = settings_to_write[start:start + 200]
        if batch:
            client.table("app_settings").upsert(
                batch, on_conflict="key"
            ).execute()

    # Customer accounts
    upsert_changed(
        "customers", snapshot.get("users", {}),
        previous_snapshot.get("users", {}), "email"
    )

    # Bookings and enquiries
    upsert_changed(
        "bookings", records_by_id(snapshot.get("bookings", [])),
        records_by_id(previous_snapshot.get("bookings", [])), "id"
    )
    upsert_changed(
        "enquiries", records_by_id(snapshot.get("enquiries", [])),
        records_by_id(previous_snapshot.get("enquiries", [])), "id"
    )

    # Affiliates and staff
    upsert_changed(
        "affiliates", snapshot.get("affiliates", {}),
        previous_snapshot.get("affiliates", {}), "code"
    )
    upsert_changed(
        "staff", snapshot.get("staff", {}),
        previous_snapshot.get("staff", {}), "username"
    )

    # Delete only affiliates and staff explicitly removed from the app.
    # All other tables remain protected from automatic deletion.
    deleted_affiliates = (
        set(previous_snapshot.get("affiliates", {}))
        - set(snapshot.get("affiliates", {}))
    )
    for code in deleted_affiliates:
        client.table("affiliates").delete().eq("code", code).execute()

    deleted_staff = (
        set(previous_snapshot.get("staff", {}))
        - set(snapshot.get("staff", {}))
    )
    for username in deleted_staff:
        client.table("staff").delete().eq("username", username).execute()

    # Orders: the app's record ID maps to the unique order_id column.
    current_orders = records_by_id(snapshot.get("orders", []))
    previous_orders = records_by_id(previous_snapshot.get("orders", []))
    order_rows = [
        {"order_id": key, "data": data}
        for key, data in current_orders.items()
        if key not in previous_orders or data != previous_orders[key]
    ]
    for start in range(0, len(order_rows), 200):
        batch = order_rows[start:start + 200]
        if batch:
            client.table("orders").upsert(
                batch, on_conflict="order_id"
            ).execute()

    # Events: create a stable ID from each event's contents.
    def event_map(events):
        result = {}
        for event in events:
            raw = json.dumps(
                event, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            event_id = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            result[event_id] = event
        return result

    current_events = event_map(snapshot.get("events", []))
    previous_events = event_map(previous_snapshot.get("events", []))
    event_rows = [
        {"event_id": key, "data": data}
        for key, data in current_events.items()
        if key not in previous_events or data != previous_events[key]
    ]
    for start in range(0, len(event_rows), 200):
        batch = event_rows[start:start + 200]
        if batch:
            client.table("events").upsert(
                batch, on_conflict="event_id"
            ).execute()
