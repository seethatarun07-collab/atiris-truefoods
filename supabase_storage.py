import json
import os
import uuid
from collections import Counter

from dotenv import load_dotenv
from supabase import create_client

# Load connection settings from the project's .env file.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY")

if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
    raise RuntimeError(
        "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set in .env"
    )

# The service-role key is used only by this backend module.
client = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)

_order_record_ids = {}
_event_rows = []


def _get_rows(table_name):
    """Read every row, including tables with more than 1,000 records."""
    rows = []
    start = 0
    page_size = 1000

    while True:
        response = (
            client.table(table_name)
            .select("*")
            .range(start, start + page_size - 1)
            .execute()
        )
        batch = response.data or []
        rows.extend(batch)

        if len(batch) < page_size:
            break

        start += page_size

    return rows


def _as_dict(value):
    return value if isinstance(value, dict) else {}


def _fingerprint(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def load_snapshot():
    """Load Supabase data into the structure expected by app.py."""
    global _order_record_ids, _event_rows

    db = {
        "seq": 0,
        "users": {},
        "bookings": [],
        "enquiries": [],
        "affiliates": {},
        "staff": {},
        "orders": [],
        "events": [],
    }

    # Customers become the app's users dictionary.
    for row in _get_rows("customers"):
        email = row.get("email")
        data = _as_dict(row.get("data"))
        if email and data:
            db["users"][email] = data

    for row in _get_rows("bookings"):
        data = _as_dict(row.get("data")).copy()
        if row.get("id"):
            data.setdefault("id", row["id"])
            db["bookings"].append(data)

    for row in _get_rows("enquiries"):
        data = _as_dict(row.get("data")).copy()
        if row.get("id"):
            data.setdefault("id", row["id"])
            db["enquiries"].append(data)

    for row in _get_rows("affiliates"):
        code = row.get("code")
        data = _as_dict(row.get("data"))
        if code and data:
            db["affiliates"][code] = data

    # The special truefoods_admin account is deliberately not included
    # in db["staff"]; app.py reads it directly from Supabase.
    for row in _get_rows("staff"):
        username = row.get("username")
        data = _as_dict(row.get("data"))
        if username and username != "truefoods_admin" and data:
            db["staff"][username] = data

    _order_record_ids = {}
    for row in _get_rows("orders"):
        data = _as_dict(row.get("data")).copy()
        record_id = row.get("record_id")
        if data:
            order_id = data.get("id") or row.get("order_id")
            if order_id:
                data.setdefault("id", order_id)
                _order_record_ids[order_id] = record_id
            db["orders"].append(data)

    _event_rows = []
    for row in _get_rows("events"):
        data = _as_dict(row.get("data")).copy()
        if data:
            db["events"].append(data)
            _event_rows.append((row.get("record_id"), data))

    # Application settings are stored as key/value rows.
    settings = {
        row.get("key"): row.get("value")
        for row in _get_rows("app_settings")
        if row.get("key")
    }

    if isinstance(settings.get("seq"), int):
        db["seq"] = settings["seq"]

    if isinstance(settings.get("serviceability"), dict):
        db["serviceability"] = settings["serviceability"]

    # If no catalogue has been saved in Supabase, app.py's default remains.
    if isinstance(settings.get("catalog"), dict):
        db["catalog"] = settings["catalog"]

    if isinstance(settings.get("truefoods_coupons"), dict):
        db["coupons"] = settings["truefoods_coupons"]

    # OTP and password-reset state must survive Vercel instance changes.
    for key in ("pending_registrations", "password_resets"):
        if isinstance(settings.get(key), dict):
            db[key] = settings[key]

    return db


def migrate_local_snapshot():
    """
    Import missing local backup records into Supabase.
    Existing primary-key records are kept unchanged.
    Run this explicitly once before enabling Supabase mode.
    """
    backup_path = os.path.join(BASE_DIR, "data", "db.json")

    if not os.path.exists(backup_path):
        raise FileNotFoundError("Local backup data/db.json was not found.")

    with open(backup_path, encoding="utf-8") as file:
        local = json.load(file)

    # These tables have primary keys. ignore_duplicates prevents
    # a local record from replacing a record already in Supabase.
    simple_tables = [
        ("customers", "email", local.get("users", {})),
        ("bookings", "id", local.get("bookings", [])),
        ("enquiries", "id", local.get("enquiries", [])),
        ("affiliates", "code", local.get("affiliates", {})),
    ]

    for table_name, key_name, records in simple_tables:
        if isinstance(records, dict):
            items = records.items()
        elif isinstance(records, list):
            items = [
                (record.get(key_name), record)
                for record in records
                if isinstance(record, dict)
            ]
        else:
            continue

        for key, data in items:
            if key and isinstance(data, dict):
                client.table(table_name).upsert(
                    {key_name: key, "data": data},
                    on_conflict=key_name,
                    ignore_duplicates=True,
                ).execute()

    # Import local staff, but never touch truefoods_admin.
    for username, data in local.get("staff", {}).items():
        if username and username != "truefoods_admin" and isinstance(data, dict):
            client.table("staff").upsert(
                {"username": username, "data": data},
                on_conflict="username",
                ignore_duplicates=True,
            ).execute()

    # Import orders without relying on order_id being unique.
    existing_orders = _get_rows("orders")
    existing_order_ids = {
        _as_dict(row.get("data")).get("id")
        for row in existing_orders
    }

    for data in local.get("orders", []):
        if not isinstance(data, dict):
            continue
        order_id = data.get("id")
        if order_id and order_id not in existing_order_ids:
            client.table("orders").insert({
                "order_id": order_id,
                "data": data,
            }).execute()
            existing_order_ids.add(order_id)

    # Events have no unique natural key. Compare their full data.
    existing_events = _get_rows("events")
    event_counts = Counter(
        _fingerprint(_as_dict(row.get("data")))
        for row in existing_events
    )

    for data in local.get("events", []):
        if not isinstance(data, dict):
            continue
        key = _fingerprint(data)
        if event_counts[key]:
            event_counts[key] -= 1
        else:
            client.table("events").insert({
                "event_id": str(uuid.uuid4()),
                "data": data,
            }).execute()

    # Add local settings only when the setting does not already exist.
    existing_settings = {
        row.get("key")
        for row in _get_rows("app_settings")
    }

    local_settings = {
        "seq": local.get("seq", 0),
        "serviceability": local.get("serviceability"),
        "catalog": local.get("catalog"),
    }

    for key, value in local_settings.items():
        if key not in existing_settings and value is not None:
            client.table("app_settings").upsert(
                {"key": key, "value": value},
                on_conflict="key",
                ignore_duplicates=True,
            ).execute()

    print("Local backup migration completed.")
    print("Existing Supabase records were preserved.")


def _sync_keyed_table(table_name, key_name, current, previous):
    """Synchronize a dictionary of records using its primary key."""
    current = current if isinstance(current, dict) else {}
    previous = previous if isinstance(previous, dict) else {}

    for key, data in current.items():
        if not key or not isinstance(data, dict):
            continue

        if key not in previous or previous[key] != data:
            client.table(table_name).upsert(
                {key_name: key, "data": data},
                on_conflict=key_name,
            ).execute()

    for key in previous:
        if key not in current and key != "truefoods_admin":
            client.table(table_name).delete().eq(key_name, key).execute()


def _sync_list_table(table_name, current, previous):
    """Synchronize list records that have a text id primary key."""
    current_by_id = {
        item.get("id"): item
        for item in current
        if isinstance(item, dict) and item.get("id")
    }
    previous_by_id = {
        item.get("id"): item
        for item in previous
        if isinstance(item, dict) and item.get("id")
    }

    for record_id, data in current_by_id.items():
        if record_id not in previous_by_id or previous_by_id[record_id] != data:
            client.table(table_name).upsert(
                {"id": record_id, "data": data},
                on_conflict="id",
            ).execute()

    for record_id in previous_by_id:
        if record_id not in current_by_id:
            client.table(table_name).delete().eq("id", record_id).execute()


def sync_snapshot(db, previous):
    """Save changes from app.py to the corresponding Supabase tables."""
    global _order_record_ids, _event_rows

    previous = previous or {}

    _sync_keyed_table(
        "customers", "email",
        db.get("users", {}), previous.get("users", {})
    )
    _sync_list_table(
        "bookings", db.get("bookings", []), previous.get("bookings", [])
    )
    _sync_list_table(
        "enquiries", db.get("enquiries", []), previous.get("enquiries", [])
    )
    _sync_keyed_table(
        "affiliates", "code",
        db.get("affiliates", {}), previous.get("affiliates", {})
    )
    _sync_keyed_table(
        "staff", "username",
        db.get("staff", {}), previous.get("staff", {})
    )

    # Orders use record_id for updates because order_id is not unique.
    current_orders = {
        item.get("id"): item
        for item in db.get("orders", [])
        if isinstance(item, dict) and item.get("id")
    }
    previous_orders = {
        item.get("id"): item
        for item in previous.get("orders", [])
        if isinstance(item, dict) and item.get("id")
    }

    for order_id, data in current_orders.items():
        record_id = _order_record_ids.get(order_id)

        if record_id is None:
            response = client.table("orders").insert({
                "order_id": order_id,
                "data": data,
            }).execute()
            inserted = response.data or []
            if inserted and inserted[0].get("record_id") is not None:
                _order_record_ids[order_id] = inserted[0]["record_id"]

        elif previous_orders.get(order_id) != data:
            client.table("orders").update({
                "data": data,
                "order_id": order_id,
            }).eq("record_id", record_id).execute()

    for order_id in previous_orders:
        if order_id not in current_orders:
            record_id = _order_record_ids.pop(order_id, None)
            if record_id is not None:
                client.table("orders").delete().eq(
                    "record_id", record_id
                ).execute()

    # Events are append-only in the app. Use a multiset comparison so
    # repeated identical events are still counted correctly.
    old_counts = Counter(
        _fingerprint(item)
        for item in previous.get("events", [])
        if isinstance(item, dict)
    )
    new_counts = Counter(
        _fingerprint(item)
        for item in db.get("events", [])
        if isinstance(item, dict)
    )

    for item in db.get("events", []):
        if not isinstance(item, dict):
            continue

        key = _fingerprint(item)
        if old_counts[key]:
            old_counts[key] -= 1
        else:
            client.table("events").insert({
                "event_id": str(uuid.uuid4()),
                "data": item,
            }).execute()

    # Persist application settings only when their values change.
    old_settings = {
        "seq": previous.get("seq"),
        "serviceability": previous.get("serviceability"),
        "catalog": previous.get("catalog"),
        "truefoods_coupons": previous.get("coupons", {}),
        "pending_registrations": previous.get("pending_registrations", {}),
        "password_resets": previous.get("password_resets", {}),
    }
    new_settings = {
        "seq": db.get("seq"),
        "serviceability": db.get("serviceability"),
        "catalog": db.get("catalog"),
        "truefoods_coupons": db.get("coupons", {}),
        "pending_registrations": db.get("pending_registrations", {}),
        "password_resets": db.get("password_resets", {}),
    }

    for key, value in new_settings.items():
        if value is not None and old_settings.get(key) != value:
            client.table("app_settings").upsert(
                {"key": key, "value": value},
                on_conflict="key",
            ).execute()