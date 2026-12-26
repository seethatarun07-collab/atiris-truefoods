"""Atiris True Foods - backend (Flask + JSON file store).

Serves public/index.html and the /api used by it: customer accounts, orders, pincode
serviceability, staff login, and the Promoter Club (affiliate links, promoter logins, analytics).
"""
import gzip
import copy
import math
import base64, hashlib, hmac, json, math, os, re, secrets, sys, threading, time
from datetime import datetime, timedelta, timezone
from functools import wraps
from email.message import EmailMessage
import smtplib, ssl
import importlib
import indiapins
import bcrypt
import jwt
from flask import Flask, g, jsonify, request


def load_dotenv():
    """Load basic KEY=value entries from the project's .env without dependencies."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        with open(path, encoding="utf-8") as env_file:
            for line in env_file:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[7:].lstrip()
                key, sep, value = line.partition("=")
                key = key.strip()
                if not sep or not key or key in os.environ:
                    continue
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                os.environ[key] = value
    except FileNotFoundError:
        pass


load_dotenv()
PORT = int(os.getenv("PORT", "3000"))
PROD = os.getenv("APP_ENV") == "production"
JWT_SECRET = os.getenv("JWT_SECRET", "")
GOOGLE_ID = os.getenv("GOOGLE_CLIENT_ID", "")
if not JWT_SECRET or JWT_SECRET == "change-me":
    sys.exit("Set a real JWT_SECRET in .env")


class _JWTError(Exception):
    pass


class _JWT:
    """Minimal HS256 JWT implementation for this application's session tokens."""
    PyJWTError = _JWTError

    @staticmethod
    def _b64(data):
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    @staticmethod
    def encode(payload, key, algorithm="HS256"):
        if algorithm != "HS256":
            raise _JWTError("Unsupported algorithm")
        claims = dict(payload)
        if isinstance(claims.get("exp"), datetime):
            claims["exp"] = claims["exp"].timestamp()
        header = _JWT._b64(json.dumps({"typ": "JWT", "alg": algorithm}, separators=(",", ":")).encode())
        body = _JWT._b64(json.dumps(claims, separators=(",", ":")).encode())
        message = f"{header}.{body}"
        signature = hmac.new(key.encode(), message.encode("ascii"), hashlib.sha256).digest()
        return f"{message}.{_JWT._b64(signature)}"

    @staticmethod
    def decode(token, key, algorithms):
        try:
            header, body, signature = token.split(".")
            pad = lambda value: value + "=" * (-len(value) % 4)
            header_data = json.loads(base64.urlsafe_b64decode(pad(header)))
            claims = json.loads(base64.urlsafe_b64decode(pad(body)))
            if header_data.get("alg") != "HS256" or "HS256" not in algorithms:
                raise _JWTError("Unsupported algorithm")
            if not isinstance(claims, dict):
                raise _JWTError("Invalid claims")
            expected = hmac.new(key.encode(), f"{header}.{body}".encode("ascii"), hashlib.sha256).digest()
            actual = base64.urlsafe_b64decode(pad(signature))
            if not hmac.compare_digest(expected, actual):
                raise _JWTError("Invalid signature")
            if "exp" in claims and float(claims["exp"]) <= time.time():
                raise _JWTError("Token expired")
            return claims
        except _JWTError:
            raise
        except Exception as exc:
            raise _JWTError("Invalid token") from exc


jwt = _JWT

# ---------------------------------------------------------------- storage
BASE = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.path.abspath(os.getenv("DB_FILE", os.path.join(BASE, "data", "db.json")))
os.makedirs(os.path.dirname(DB_FILE), exist_ok=True)
LOCK = threading.RLock()

# Prices (MRP, INR) and pack sizes. Edit here when products change.
PRODUCTS = {
    "sun": {"n": "Sunflower Oil",       "group": "oil",   "v": [["1 L", 573.48], ["5 L", 2867.4]]},
    "saf": {"n": "Safflower Oil",       "group": "oil",   "v": [["1 L", 509.76], ["5 L", 2548.8]]},
    "gnd": {"n": "Groundnut Oil",       "group": "oil",   "v": [["1 L", 509.76], ["5 L", 2548.8]]},
    "cow": {"n": "Cow Ghee",            "group": "ghee",  "v": [["500 ml", 1656.72]]},
    "buf": {"n": "Buffalo Ghee",        "group": "ghee",  "v": [["500 ml", 1656.72]]},
    "mfl": {"n": "Multiflower Honey",   "group": "honey", "v": [["500 g", 369.58]]},
    "sfl": {"n": "Single Flower Honey", "group": "honey", "v": [["500 g", 369.58]]},
}
DEFAULT_CATALOG = {
    "version": 1,
    "categories": [
        {"id": "oils", "name": "Edible Oils", "icon": "🌻", "order": 10, "desc": "Everyday cooking oils in 1 L and 5 L packs."},
        {"id": "oil-sunflower", "name": "Sunflower Oil", "parent": "oils", "order": 1},
        {"id": "oil-safflower", "name": "Safflower Oil", "parent": "oils", "order": 2},
        {"id": "oil-groundnut", "name": "Groundnut Oil", "parent": "oils", "order": 3},
        {"id": "ghee", "name": "Ghee", "icon": "🧈", "order": 20, "desc": "Cow and buffalo ghee in a 500 ml jar."},
        {"id": "ghee-cow", "name": "Cow Ghee", "parent": "ghee", "order": 1},
        {"id": "ghee-buffalo", "name": "Buffalo Ghee", "parent": "ghee", "order": 2},
        {"id": "honey", "name": "Honey", "icon": "🍯", "order": 30, "desc": "Multiflower and single flower honey in a 500 g bottle."},
        {"id": "honey-multiflower", "name": "Multiflower Honey", "parent": "honey", "order": 1},
        {"id": "honey-single", "name": "Single Flower Honey", "parent": "honey", "order": 2},
        {"id": "new-arrivals", "name": "New Arrivals", "icon": "✨", "order": 900, "special": "new"},
        {"id": "best-sellers", "name": "Best Sellers", "icon": "⭐", "order": 910, "special": "best"},
    ],
    "products": {
        "sun": {"cat": "oil-sunflower", "available": True}, "saf": {"cat": "oil-safflower", "available": True},
        "gnd": {"cat": "oil-groundnut", "available": True}, "cow": {"cat": "ghee-cow", "available": True},
        "buf": {"cat": "ghee-buffalo", "available": True}, "mfl": {"cat": "honey-multiflower", "available": True},
        "sfl": {"cat": "honey-single", "available": True},
    },
}

db = {
    "seq": 0,
    "users": {},
    "bookings": [],
    "enquiries": [],
    "consultations": [],
    "affiliates": {},
    "staff": {},
    "serviceability": {"type": "FeatureCollection", "features": []},
    "catalog": DEFAULT_CATALOG,
}

USE_SUPABASE = os.getenv("USE_SUPABASE", "false").lower() == "true"

if USE_SUPABASE:
    from supabase_storage import load_snapshot

    # Load the existing Supabase records into the app's expected structure.
    db.update(load_snapshot())
else:
    # Keep the normal local JSON behavior when Supabase is not enabled.
    try:
        with open(DB_FILE, encoding="utf-8") as f:
            db.update(json.load(f))
    except (FileNotFoundError, json.JSONDecodeError):
        pass

db.setdefault("orders", [])
db.setdefault("consultations", [])
db.setdefault("pending_registrations", {})
db.setdefault("password_resets", {})
db.setdefault("events", [])
db.setdefault("coupons", {})

# Consultations have their own Supabase table so they never share the enquiries table.
# Required Supabase schema: consultations(id text primary key, data jsonb not null).
CONSULTATIONS_TABLE_READY = not USE_SUPABASE
if USE_SUPABASE:
    try:
        from supabase_storage import client as _supabase_client
        _consultation_rows = _supabase_client.table("consultations").select("id,data").execute().data or []
        db["consultations"] = [row.get("data") for row in _consultation_rows if isinstance(row.get("data"), dict)]
        CONSULTATIONS_TABLE_READY = True
    except Exception as _consultation_load_error:
        # Do not silently fall back to a local-only queue in Supabase mode.
        CONSULTATIONS_TABLE_READY = False
        print("Customer Connect: Supabase consultations table is not ready; create it using the supplied SQL. "
              f"({type(_consultation_load_error).__name__})")


_supabase_previous_snapshot = (
    copy.deepcopy(db) if USE_SUPABASE else None
)


def save():
    global _supabase_previous_snapshot

    with LOCK:
        if USE_SUPABASE:
            # Supabase is the source of truth in deployed mode. Do not make a
            # successful database operation depend on Vercel's ephemeral or
            # read-only local filesystem.
            from supabase_storage import sync_snapshot

            previous = _supabase_previous_snapshot or {}
            sync_snapshot(db, previous)
            # Advance the baseline only after Supabase confirms the sync.
            _supabase_previous_snapshot = copy.deepcopy(db)
            return

        # Local development keeps the original JSON-file persistence.
        tmp = DB_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(db, f, indent=1, ensure_ascii=False)
        os.replace(tmp, DB_FILE)


def persist_consultation_record(record):
    """Persist one consultation independently of the general enquiries table."""
    if USE_SUPABASE:
        if not CONSULTATIONS_TABLE_READY:
            raise RuntimeError("The Supabase consultations table is not ready. Run the supplied SQL setup first.")
        from supabase_storage import client as _supabase_client
        # Persist the shared sequence first. Consultation writes bypass the normal
        # snapshot sync, so without this the next restart could reuse an ID.
        _supabase_client.table("app_settings").upsert(
            {"key": "seq", "value": db.get("seq", 0)}, on_conflict="key"
        ).execute()
        _supabase_client.table("consultations").upsert(
            {"id": record["id"], "data": record}, on_conflict="id"
        ).execute()
        # Supabase is authoritative in deployed mode. A local backup is optional
        # and must never turn a confirmed Supabase insert into a reported failure.
    else:
        save()


# Move historical consultation rows out of general enquiries once the dedicated
# destination is available. Existing IDs and customer details are retained.
if CONSULTATIONS_TABLE_READY:
    _legacy_consults = [r for r in db.get("enquiries", [])
                        if "consultation" in str(r.get("type", "")).lower()]
    if _legacy_consults:
        _moved = []
        for _old_row in _legacy_consults:
            _new_row = dict(_old_row)
            _new_row["id"] = "C" + str(_old_row.get("id", "")).lstrip("E")
            _new_row.setdefault("status", "New")
            _new_row.setdefault("resolution_note", "")
            _new_row.setdefault("source", "legacy_consultation_migration")
            _moved.append(_new_row)
        try:
            if USE_SUPABASE:
                from supabase_storage import client as _supabase_client
                _supabase_client.table("consultations").upsert(
                    [{"id": r["id"], "data": r} for r in _moved], on_conflict="id"
                ).execute()
                # Remove only the migrated source rows from the existing enquiries table.
                for _old_row in _legacy_consults:
                    _supabase_client.table("enquiries").delete().eq("id", _old_row["id"]).execute()
            moved_ids = {r.get("id") for r in _moved}
            db["consultations"] = _moved + [r for r in db["consultations"] if r.get("id") not in moved_ids]
            db["enquiries"] = [r for r in db["enquiries"] if r not in _legacy_consults]
            if not USE_SUPABASE:
                save()
        except Exception as _migration_error:
            print("Customer Connect: legacy consultation migration was not completed; source records were retained. "
                  f"({type(_migration_error).__name__})")
            db["enquiries"].extend(_legacy_consults)

# Coupon expiry dates are interpreted using India local time (IST, UTC+05:30).
INDIA_TZ = timezone(timedelta(hours=5, minutes=30))


def india_today():
    return datetime.now(INDIA_TZ).date()


def cleanup_expired_coupons():
    """Permanently remove coupons whose final valid day has passed in India."""
    with LOCK:
        coupons = db.get("coupons", {})
        if not isinstance(coupons, dict):
            return 0

        today = india_today()
        expired_codes = []

        for code, coupon in list(coupons.items()):
            if not isinstance(coupon, dict):
                continue

            expires = coupon.get("expires") or ""
            if not expires:
                continue

            try:
                expiry_date = datetime.strptime(str(expires), "%Y-%m-%d").date()
            except (TypeError, ValueError):
                # Leave malformed legacy records untouched rather than deleting them.
                continue

            # The expiry date itself remains valid; delete from the next day onward.
            if expiry_date < today:
                expired_codes.append(code)

        for code in expired_codes:
            del coupons[code]

        if expired_codes:
            save()

        return len(expired_codes)


# Run once at startup so old expired records are removed from persistent storage.
cleanup_expired_coupons()


# ---------------------------------------------------------------- helpers
def now(): return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
def clean(s, n=200): return ("" if s is None else str(s)).strip()[:n]
def rnd(x): return int(math.floor(x + 0.5))      # round half up, like the browser
def ok_email(e): return bool(re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", e))
def body():
    d = request.get_json(silent=True)
    return d if isinstance(d, dict) else {}


def norm_ph(s):
    d = re.sub(r"[\s\-()]", "", str(s or "")).lstrip("+")
    if len(d) == 12 and d.startswith("91"): d = d[2:]
    elif len(d) == 11 and d[0] == "0": d = d[1:]
    return d if re.fullmatch(r"[6-9]\d{9}", d) else ""


def user_phone(user):
    """Return the account's valid mobile number, including legacy field names."""
    if not isinstance(user, dict):
        return ""
    for key in ("phone", "mobile", "mobileNumber"):
        number = norm_ph(user.get(key, ""))
        if number:
            return number
    return ""


STATES = ["Andaman and Nicobar Islands", "Andhra Pradesh", "Arunachal Pradesh", "Assam", "Bihar", "Chandigarh",
          "Chhattisgarh", "Dadra and Nagar Haveli and Daman and Diu", "Delhi", "Goa", "Gujarat", "Haryana",
          "Himachal Pradesh", "Jammu and Kashmir", "Jharkhand", "Karnataka", "Kerala", "Ladakh", "Lakshadweep",
          "Madhya Pradesh", "Maharashtra", "Manipur", "Meghalaya", "Mizoram", "Nagaland", "Odisha", "Puducherry",
          "Punjab", "Rajasthan", "Sikkim", "Tamil Nadu", "Telangana", "Tripura", "Uttar Pradesh", "Uttarakhand",
          "West Bengal"]


def in_ring(x, y, ring):
    c, j = False, len(ring) - 1
    for i in range(len(ring)):
        xi, yi, xj, yj = ring[i][0], ring[i][1], ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            c = not c
        j = i
    return c


def in_geom(geom, x, y):
    polys = [geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"]
    return any(in_ring(x, y, p[0]) and not any(in_ring(x, y, h) for h in p[1:]) for p in polys)


def check_service(lat, lng):
    zones = [f for f in db["serviceability"].get("features", []) if (f.get("properties") or {}).get("active") is not False]
    t = now()
    if not zones:
        return {"status": "pending", "checkedAt": t}
    for f in zones:
        if in_geom(f["geometry"], lng, lat):
            p = f.get("properties") or {}
            return {"status": "serviceable", "zoneId": p.get("id", ""), "zoneName": p.get("name", ""), "checkedAt": t}
    return {"status": "not_serviceable", "checkedAt": t}


def valid_geojson(o):
    if not isinstance(o, dict) or o.get("type") != "FeatureCollection" or not isinstance(o.get("features"), list):
        return "Expected a GeoJSON FeatureCollection."
    for i, f in enumerate(o["features"], 1):
        g = f.get("geometry") if isinstance(f, dict) else None
        if not isinstance(g, dict) or g.get("type") not in ("Polygon", "MultiPolygon") or not isinstance(g.get("coordinates"), list):
            return f"Feature {i}: geometry must be Polygon or MultiPolygon."
        polys = [g["coordinates"]] if g["type"] == "Polygon" else g["coordinates"]
        for p in polys:
            for r in p:
                if not isinstance(r, list) or len(r) < 4:
                    return f"Feature {i}: each ring needs 4+ positions."
                for c in r:
                    if (not isinstance(c, list) or len(c) < 2 or not all(isinstance(v, (int, float)) for v in c[:2])
                            or abs(c[0]) > 180 or abs(c[1]) > 90):
                        return f"Feature {i}: invalid coordinate."
    return ""


# Load the serviceability polygon only when using the local JSON backend.
# Supabase mode is deliberately left untouched.
if not USE_SUPABASE:
    _serviceability_file = os.path.join(BASE, "atiris_true_foods_serviceability.geojson")
    try:
        with open(_serviceability_file, encoding="utf-8") as _f:
            _local_geojson = json.load(_f)
        _geojson_error = valid_geojson(_local_geojson)
        if not _geojson_error and _local_geojson.get("features"):
            db["serviceability"] = _local_geojson
            print(f"Local serviceability polygons loaded: {len(_local_geojson['features'])}")
        else:
            print(f"WARNING: Local serviceability GeoJSON not loaded: {_geojson_error or 'no features'}")
    except (OSError, json.JSONDecodeError) as _exc:
        print(f"WARNING: Could not load local serviceability GeoJSON: {_exc}")


def parse_location(l):
    """Validate a delivery location and re-check serviceability on the server."""
    if not isinstance(l, dict):
        return None, "Delivery location is required."
    try:
        lat, lng = float(l.get("lat")), float(l.get("lng"))
    except (TypeError, ValueError):
        lat = lng = float("nan")
    o = {"address": clean(l.get("address"), 300), "city": clean(l.get("city"), 80),
         "state": clean(l.get("state"), 60), "pin": clean(l.get("pin"), 6)}
    if len(o["address"]) < 10: return None, "Enter your complete delivery address."
    if len(o["city"]) < 2: return None, "Enter your city."
    if o["state"] not in STATES: return None, "Select your state."
    if not re.fullmatch(r"[1-9]\d{5}", o["pin"]): return None, "Enter a valid 6-digit PIN code."
    if not (math.isfinite(lat) and math.isfinite(lng)) or not (6 <= lat <= 38 and 68 <= lng <= 98.5):
        return None, "Coordinates are missing or not in India (latitude first, then longitude)."
    try: acc = float(l.get("accuracy")) if l.get("accuracy") not in (None, "") else None
    except (TypeError, ValueError): acc = None
    o.update(lat=lat, lng=lng, geo={"type": "Point", "coordinates": [lng, lat]}, accuracy=acc,
             source=l.get("source") if l.get("source") in ("gps", "map_pin", "manual_entry") else "manual_entry",
             capturedAt=clean(l.get("capturedAt"), 40) or now(), serviceability=check_service(lat, lng))
    return o, ""


# simple in-memory rate limiter
_hits = {}
def limit(max_n, secs):
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            k, t = (request.remote_addr, request.path), time.time()
            hits = [x for x in _hits.get(k, []) if t - x < secs]
            if len(hits) >= max_n:
                return jsonify(error="Too many attempts. Please try again later."), 429
            hits.append(t); _hits[k] = hits
            return fn(*a, **kw)
        return wrapper
    return deco


# ---------------------------------------------------------------- auth
app = Flask(__name__, static_folder=os.path.join(BASE, "public"), static_url_path="")
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024

@app.get("/")

def index():
    return app.send_static_file("index.html")


def set_sess(resp, name, payload):
    tok = jwt.encode({**payload, "exp": datetime.now(timezone.utc) + timedelta(days=7)}, JWT_SECRET, algorithm="HS256")
    resp.set_cookie(name, tok, httponly=True, samesite="Lax", secure=PROD, max_age=7 * 86400, path="/")
    return resp


def read_tok(name):
    try: return jwt.decode(request.cookies.get(name, ""), JWT_SECRET, algorithms=["HS256"])
    except jwt.PyJWTError: return None


def pub(email, u):
    return {"email": email, "name": u["name"], "phone": user_phone(u), "picture": u.get("picture", ""),
            "addr": u.get("addr")}


def load_user():
    t = read_tok("tf_sess")
    if t and t.get("email") in db["users"]:
        g.email, g.user = t["email"], db["users"][t["email"]]
    else:
        g.email = g.user = None


def user_auth(fn):
    @wraps(fn)
    def w(*a, **kw):
        load_user()
        if not g.user: return jsonify(error="Please sign in."), 401
        if not g.user.get("email_verified", False):
            return jsonify(error="Please verify your email before continuing.", code="email_not_verified"), 403
        return fn(*a, **kw)
    return w


def opt_user(fn):
    @wraps(fn)
    def w(*a, **kw):
        load_user(); return fn(*a, **kw)
    return w


def get_staff_record(username):
    """Read the existing Supabase admin record; never create or modify staff."""
    if not username:
        return None

    if username == "truefoods_admin":
        try:
            from supabase_storage import client

            response = (
                client.table("staff")
                .select("username,data")
                .eq("username", "truefoods_admin")
                .limit(1)
                .execute()
            )
            rows = response.data or []
            if not rows:
                return None

            record = rows[0].get("data")
            if not isinstance(record, dict):
                return None
            return record
        except Exception as exc:
            print(
                "Supabase staff lookup failed; authentication denied "
                f"({type(exc).__name__})."
            )
            return None

    record = db.get("staff", {}).get(username)
    return record if isinstance(record, dict) else None


def staff_auth(role=None):
    def deco(fn):
        @wraps(fn)
        def w(*a, **kw):
            token = read_tok("tf_staff")
            username = token.get("u") if token else None
            staff = get_staff_record(username)

            if not staff:
                return jsonify(error="Staff login required."), 401

            staff_role = staff.get("role")
            if role == "admin" and staff_role != "admin":
                return jsonify(error="Admin only."), 403

            g.staff = {"u": username, "role": staff_role}
            return fn(*a, **kw)
        return w
    return deco

@app.after_request
def headers(r):
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Referrer-Policy"] = "same-origin"

    allowed_origins = {
        "https://www.atirisconsultancy.com",
        "https://atirisconsultancy.com",
    }

    origin = request.headers.get("Origin")

    if origin in allowed_origins:
        r.headers["Access-Control-Allow-Origin"] = origin
        r.headers["Access-Control-Allow-Methods"] = (
            "GET, POST, PUT, PATCH, DELETE, OPTIONS"
        )
        r.headers["Access-Control-Allow-Headers"] = (
            "Content-Type, Authorization"
        )
        r.headers["Vary"] = "Origin"

    return r



@app.after_request
def speed_up(r):
    """Cache the hashed images for a year and gzip text responses."""
    if request.path.startswith("/assets/tf-") and r.status_code == 200:
        r.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    if (request.method == "GET" and r.status_code == 200
            and (request.path in ("/", "/index.html", "/config.js"))
            and "gzip" in request.headers.get("Accept-Encoding", "")
            and "Content-Encoding" not in r.headers):
        r.direct_passthrough = False
        r.set_data(gzip.compress(r.get_data(), 6))
        r.headers["Content-Encoding"] = "gzip"
        r.headers.add("Vary", "Accept-Encoding")
        r.headers.pop("ETag", None)
    return r


@app.get("/config.js")
def config_js():
    return app.response_class(f"window.ATIRIS_GOOGLE_CLIENT_ID={json.dumps(GOOGLE_ID)};", mimetype="application/javascript")


def hash_pw(pw): return bcrypt.hashpw(str(pw).encode()[:72], bcrypt.gensalt()).decode()
def check_pw(pw, h):
    try: return bcrypt.checkpw(str(pw).encode()[:72], h.encode())
    except Exception: return False

def new_user(name, phone, **extra):
    return {"name": name, "phone": phone, "created": now(), **extra}


def log_enq(typ, **d):
    """Store a customer-submitted general enquiry."""
    db["seq"] += 1
    db["enquiries"].insert(0, {"id": f"E{db['seq']}", "t": now(), "type": typ,
                              "status": "New", "resolution_note": "", **d})


def log_consultation(**d):
    """Store a free consultation request in its own collection/table."""
    db["seq"] += 1
    record = {"id": f"C{db['seq']}", "t": now(), "type": "Free Health & Nutrition Consultation",
              "status": "New", "resolution_note": "", **d}
    db.setdefault("consultations", []).insert(0, record)
    return record


def customer_enquiry_rows():
    """Return only genuine enquiry submissions, hiding legacy account-event rows."""
    system_types = {"account created", "account created (google)"}
    return [row for row in db.get("enquiries", [])
            if str(row.get("type", "")).strip().lower() not in system_types
            and "consultation" not in str(row.get("type", "")).lower()]


def mail_send(to_email, subject, body_text):
    host = os.getenv("SMTP_HOST", "smtp.gmail.com")
    port = int(os.getenv("SMTP_PORT", "587"))
    username = os.getenv("SMTP_USERNAME", "").strip()
    password = os.getenv("SMTP_APP_PASSWORD", "").replace(" ", "")
    sender = os.getenv("MAIL_FROM", username).strip()
    if not username or not password or not sender:
        return False
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = to_email
    msg.set_content(body_text)
    context = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=context, timeout=20) as server:
            server.login(username, password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=20) as server:
            server.ehlo(); server.starttls(context=context); server.ehlo()
            server.login(username, password)
            server.send_message(msg)
    return True


def make_otp():
    return f"{secrets.randbelow(1000000):06d}"


def otp_digest(email, purpose, otp):
    return hmac.new(JWT_SECRET.encode(), f"{purpose}:{email}:{otp}".encode(), hashlib.sha256).hexdigest()


def save_otp(store, email, purpose):
    otp = make_otp()
    store[email] = {"digest": otp_digest(email, purpose, otp), "expires": time.time() + 300,
                    "attempts": 0, "sent": time.time()}
    return otp


def valid_otp(record, email, purpose, otp):
    if not record or record.get("expires", 0) < time.time() or record.get("attempts", 0) >= 5:
        return False
    record["attempts"] = record.get("attempts", 0) + 1
    return hmac.compare_digest(record.get("digest", ""), otp_digest(email, purpose, otp))


def deliver_otp(email, otp, purpose):
    if purpose == "verify":
        subject = "Verify your True Foods email"
        intro = "Use this 6-digit code to verify your email address and activate your True Foods customer account."
    else:
        subject = "True Foods password reset code"
        intro = "Use this 6-digit code to reset your True Foods account password."
    return mail_send(email, subject, f"{intro}\n\nYour code is: {otp}\n\nThis code expires in 5 minutes. If you did not request this, you can ignore this email.")


@app.post("/api/auth/register")
@limit(8, 3600)
def register():
    b = body(); email = clean(b.get("email"), 120).lower(); name = clean(b.get("name"), 80)
    pw = str(b.get("password") or b.get("pw") or ""); phone = norm_ph(b.get("phone")) if b.get("phone") else ""
    if not name or not ok_email(email): return jsonify(error="Enter your name and a valid email."), 400
    if len(pw) < 6: return jsonify(error="Password must be at least 6 characters."), 400
    if not phone: return jsonify(error="A valid 10-digit mobile number is required to create an account."), 400
    with LOCK:
        if email in db["users"]:
            return jsonify(error="Account already exists! An account with these details is already registered with Atiris True Foods. Please log in to your existing account to continue.", code="account_exists"), 409
        phone_owner = next((e for e, u in db["users"].items() if norm_ph(u.get("phone", "")) == phone), "")
        if phone_owner:
            return jsonify(error="Account already exists! An account with these details is already registered with Atiris True Foods. Please log in to your existing account to continue.", code="account_exists"), 409
        pending_phone_owner = next((e for e, p in db["pending_registrations"].items()
                                    if e != email and p.get("phone") and norm_ph(p.get("phone")) == phone
                                    and p.get("expires", 0) > time.time()), "")
        if pending_phone_owner:
            return jsonify(error="This mobile number is already being used for a registration. Please log in if you already have an account, or use another number.", code="phone_pending"), 409
        old = db["pending_registrations"].get(email)
        if old and time.time() - old.get("sent", 0) < 60:
            return jsonify(error="Please wait 60 seconds before requesting another code."), 429
        otp = save_otp(db["pending_registrations"], email, "verify")
        db["pending_registrations"][email].update({"name": name, "phone": phone, "hash": hash_pw(pw),
                                                     "business": clean(b.get("business"), 30), "mode": "new"})
        save()
    try:
        if not deliver_otp(email, otp, "verify"):
            with LOCK: db["pending_registrations"].pop(email, None); save()
            return jsonify(error="Email delivery is not configured. Please contact the website administrator."), 503
    except Exception as exc:
        print(f"Verification email failed ({type(exc).__name__}).")
        with LOCK: db["pending_registrations"].pop(email, None); save()
        return jsonify(error="We could not send the verification email. Please try again later."), 503
    return jsonify(ok=True, verification_required=True, email=email, message="A 6-digit verification code has been sent to your email."), 200


@app.post("/api/auth/resend-verification")
@limit(5, 3600)
def resend_verification():
    email = clean(body().get("email"), 120).lower()
    if not ok_email(email): return jsonify(error="Enter a valid email address."), 400
    with LOCK:
        pending = db["pending_registrations"].get(email)
        user = db["users"].get(email)
        if not pending and (not user or user.get("email_verified")):
            return jsonify(ok=True, message="If verification is required, a new code will be sent.")
        record = pending if pending else db["pending_registrations"].setdefault(email, {"mode": "existing"})
        if time.time() - record.get("sent", 0) < 60:
            return jsonify(error="Please wait before requesting another code."), 429
        otp = save_otp(db["pending_registrations"], email, "verify")
        if not pending: db["pending_registrations"][email]["mode"] = "existing"
        save()
    try:
        if not deliver_otp(email, otp, "verify"): return jsonify(error="Email delivery is not configured."), 503
    except Exception as exc:
        print(f"Verification resend failed ({type(exc).__name__}).")
        return jsonify(error="Unable to send the verification email right now."), 503
    return jsonify(ok=True, message="A new verification code has been sent.")


@app.post("/api/auth/verify-email")
@limit(10, 900)
def verify_email():
    b = body(); email = clean(b.get("email"), 120).lower(); otp = clean(b.get("otp"), 6)
    if not ok_email(email) or not re.fullmatch(r"\d{6}", otp):
        return jsonify(error="Enter the 6-digit code sent to your email."), 400
    with LOCK:
        pending = db["pending_registrations"].get(email)
        if not valid_otp(pending, email, "verify", otp):
            save(); return jsonify(error="The code is invalid or expired. Please request a new code."), 400
        mode = pending.get("mode", "new")
        if mode in ("existing", "google_login"):
            user = db["users"].get(email)
            if not user: return jsonify(error="This account could not be verified. Please register again."), 404
            user["email_verified"] = True
            if mode == "google_login":
                user["google"] = True
                if pending.get("picture"):
                    user["picture"] = pending["picture"]
        else:
            if email in db["users"]:
                return jsonify(error="Account already exists! Please log in to your existing account.", code="account_exists"), 409
            pending_phone = norm_ph(pending.get("phone", ""))
            if pending_phone and any(norm_ph(u.get("phone", "")) == pending_phone for u in db["users"].values()):
                return jsonify(error="This mobile number is already registered. Please log in to your existing account.", code="account_exists"), 409
            user = new_user(pending.get("name") or email, pending.get("phone", ""),
                            hash=pending.get("hash") or "", business=pending.get("business", ""),
                            email_verified=True, google=bool(pending.get("google")),
                            picture=pending.get("picture", ""))
            db["users"][email] = user
        db["pending_registrations"].pop(email, None); save()
    return set_sess(jsonify(ok=True, user=pub(email, user), verified=True), "tf_sess", {"email": email})


@app.post("/api/auth/login")
@limit(10, 900)
def login():
    b = body(); identifier = clean(b.get("email") or b.get("idv"), 120).lower()
    password = b.get("password") or b.get("pw") or ""
    email = identifier
    if email not in db["users"]:
        email = next((k for k, v in db["users"].items() if str(v.get("phone", "")).lower() == identifier), "")
    u = db["users"].get(email)
    if not u or not u.get("hash") or not check_pw(password, u["hash"]):
        return jsonify(error="Incorrect mobile number/email or password."), 401
    if not u.get("email_verified", False):
        return jsonify(error="Please verify your email before logging in. Request a new code below.", code="email_not_verified", email=email), 403
    return set_sess(jsonify(user=pub(email, u)), "tf_sess", {"email": email})


@app.post("/api/auth/forgot-password")
@limit(5, 3600)
def forgot_password():
    email = clean(body().get("email"), 120).lower()
    if not ok_email(email): return jsonify(error="Enter a valid email address."), 400
    with LOCK:
        user = db["users"].get(email)
        if not user or not user.get("email_verified"):
            return jsonify(ok=True, message="If the account is eligible, a reset code will be sent.")
        rec = db["password_resets"].get(email, {})
        if time.time() - rec.get("sent", 0) < 60:
            return jsonify(error="Please wait 60 seconds before requesting another code."), 429
        otp = save_otp(db["password_resets"], email, "reset"); save()
    try:
        if not deliver_otp(email, otp, "reset"): return jsonify(error="Email delivery is not configured."), 503
    except Exception as exc:
        print(f"Password reset email failed ({type(exc).__name__}).")
        return jsonify(error="Unable to send a reset email right now."), 503
    return jsonify(ok=True, message="If the account is eligible, a reset code will be sent.")


@app.post("/api/auth/reset-password")
@limit(8, 900)
def reset_password():
    b = body(); email = clean(b.get("email"), 120).lower(); otp = clean(b.get("otp"), 6); pw = str(b.get("password") or "")
    if not ok_email(email) or not re.fullmatch(r"\d{6}", otp) or len(pw) < 6:
        return jsonify(error="Enter your email, 6-digit reset code and a password of at least 6 characters."), 400
    with LOCK:
        rec = db["password_resets"].get(email); user = db["users"].get(email)
        if not user or not valid_otp(rec, email, "reset", otp):
            save(); return jsonify(error="The reset code is invalid or expired. Please request another code."), 400
        user["hash"] = hash_pw(pw); db["password_resets"].pop(email, None); save()
    return jsonify(ok=True, message="Password updated. Please log in with your new password.")




@app.post("/api/auth/google")
@limit(20, 3600)
def google_login():
    if not GOOGLE_ID: return jsonify(error="Google sign-in is not configured."), 501
    b = body()
    mode = clean(b.get("mode"), 16).lower()
    if mode not in ("register", "login"):
        mode = "login"
    try:
        id_token = importlib.import_module("google.oauth2.id_token")
        greq = importlib.import_module("google.auth.transport.requests")
        p = id_token.verify_oauth2_token(str(b.get("credential") or ""), greq.Request(), GOOGLE_ID)
        if not p.get("email") or not p.get("email_verified"):
            return jsonify(error="Google email is not verified."), 401
    except Exception as e:
        app.logger.exception("Google token verification failed: %s", type(e).__name__)
        return jsonify(error="Google sign-in failed. Please try again."), 401

    email = str(p["email"]).strip().lower()
    name = clean(p.get("name") or email, 80)
    picture = clean(p.get("picture") or "", 500)
    with LOCK:
        user = db["users"].get(email)
        if mode == "register" and user and user.get("email_verified"):
            return jsonify(error="Account already exists! Please log in instead.", code="account_exists"), 409
        if mode == "login" and not user:
            return jsonify(error="Account not registered! Please create an account first.", code="account_not_registered"), 404

        pending = db["pending_registrations"].get(email, {})
        if time.time() - pending.get("sent", 0) < 60:
            return jsonify(error="A verification code was sent recently. Please check your email or wait before requesting another."), 429

        otp = save_otp(db["pending_registrations"], email, "verify")
        record = db["pending_registrations"][email]
        if mode == "register":
            record.update({"name": name, "phone": "", "hash": "", "business": clean(b.get("business"), 30),
                           "mode": "google_new", "google": True, "picture": picture})
        else:
            record.update({"mode": "google_login", "google": True, "picture": picture})
        save()

    try:
        if not deliver_otp(email, otp, "verify"):
            with LOCK:
                db["pending_registrations"].pop(email, None)
                save()
            return jsonify(error="Email delivery is not configured. Please contact the website administrator."), 503
    except Exception as exc:
        app.logger.exception("Google email OTP delivery failed: %s", type(exc).__name__)
        with LOCK:
            db["pending_registrations"].pop(email, None)
            save()
        return jsonify(error="We could not send the verification email. Please try again later."), 503

    message = "A 6-digit verification code has been sent to your Google email address."
    return jsonify(ok=True, verification_required=True, email=email, name=name,
                   message=message, flow=mode), 200


@app.post("/api/auth/logout")
def logout():
    r = jsonify(ok=True); r.delete_cookie("tf_sess"); return r


@app.get("/api/auth/me")
@user_auth
def me(): return jsonify(user=pub(g.email, g.user))


@app.put("/api/me/profile")
@limit(10, 3600)
@user_auth
def put_profile():
    """Update the signed-in customer's name and mobile number in the existing account."""
    data = body()
    name = clean(data.get("name"), 100)
    phone = norm_ph(data.get("phone"))
    if len(name) < 2:
        return jsonify(error="Enter your full name (at least 2 characters)."), 400
    if not phone:
        return jsonify(error="Enter a valid 10-digit Indian mobile number."), 400

    with LOCK:
        phone_owner = next(
            (email for email, user in db["users"].items()
             if email != g.email and user_phone(user) == phone),
            ""
        )
        if phone_owner:
            return jsonify(error="This mobile number is already linked to another account. Please use another number."), 409

        g.user["name"] = name
        g.user["phone"] = phone
        save()

    return jsonify(ok=True, user=pub(g.email, g.user))


@app.put("/api/me/address")
@user_auth
def put_address():
    loc, er = parse_location(body())
    if er: return jsonify(error=er), 400
    loc.pop("serviceability", None); loc["savedAt"] = now()
    with LOCK: g.user["addr"] = loc; save()
    return jsonify(addr=loc)


@app.delete("/api/me/address")
@user_auth
def del_address():
    with LOCK: g.user.pop("addr", None); save()
    return jsonify(ok=True)


# ---------------------------------------------------------------- public shop data
@app.get("/api/truefoods/catalog")
def catalog():
    return jsonify(catalog=db["catalog"], products=[{"id": k, "n": p["n"], "v": p["v"]} for k, p in PRODUCTS.items()])


@app.get("/api/truefoods/serviceability")
def serviceability(): return jsonify(db["serviceability"])


@app.get("/api/truefoods/serviceability/geojson")
def serviceability_geojson():
    return jsonify(db.get("serviceability", {"type": "FeatureCollection", "features": []}))


@app.post("/api/truefoods/serviceability/check")
def sv_check():
    try: lat, lng = float(body().get("lat")), float(body().get("lng"))
    except (TypeError, ValueError): return jsonify(error="lat and lng are required."), 400
    return jsonify(check_service(lat, lng))


@app.post("/api/admin/serviceability/pincode")
@staff_auth()
def admin_check_pincode():
    pin = str(body().get("pincode", "")).strip()

    if not re.fullmatch(r"\d{6}", pin):
        return jsonify(error="Enter a valid 6-digit PIN code."), 400

    pin_file = os.path.join(BASE, "data", "serviceable_pincodes.json")

    try:
        with open(pin_file, encoding="utf-8-sig") as f:
            configured = json.load(f)

        allowed = {
            str(x).strip()
            for x in configured.get("pincodes", [])
        }
    except (OSError, ValueError, AttributeError):
        return jsonify(error="PIN-code configuration could not be read."), 500

    if pin not in allowed:
        return jsonify(
            status="not_serviceable",
            error="This PIN code is not in the approved PIN-code list."
        ), 422

    offices = [
        x for x in indiapins.matching(pin)
        if x.get("DeliveryStatus") == "Delivery"
    ]

    if not offices:
        return jsonify(error="No delivery post-office coordinates found for this PIN code."), 422

    for office in offices:
        try:
            lat = float(office["Latitude"])
            lng = float(office["Longitude"])
        except (TypeError, ValueError, KeyError):
            continue

        result = check_service(lat, lng)

        if result["status"] == "serviceable":
            return jsonify(
                status="serviceable",
                pincode=pin,
                lat=lat,
                lng=lng,
                postOffice=office.get("Name", ""),
                district=office.get("District", ""),
                state=office.get("State", ""),
                serviceability=result
            )

    return jsonify(
        status="not_serviceable",
        error="No delivery post-office location for this PIN code is inside the Atiris delivery boundary."
    ), 422


@app.get("/api/truefoods/affiliates/<code>")
def resolve_aff(code):
    code = code.upper(); a = db["affiliates"].get(code)
    if not a: return jsonify(error="Unknown affiliate link."), 404
    with LOCK: a["opens"] = a.get("opens", 0) + 1; save()
    return jsonify(code=code, label=a["label"], percent=a["percent"])


# ---------------------------------------------------------------- pricing (server is the source of truth)
def price(b, user):
    oils = b.get("oils") if isinstance(b.get("oils"), list) else []
    if len(oils) != 3 or any(i not in PRODUCTS or PRODUCTS[i]["group"] != "oil" for i in oils):
        return None, "Choose three 5 L oil packs."
    if b.get("ghee") not in PRODUCTS or PRODUCTS[b["ghee"]]["group"] != "ghee":
        return None, "Choose a ghee."
    if b.get("honey") not in PRODUCTS or PRODUCTS[b["honey"]]["group"] != "honey":
        return None, "Choose a honey."

    sub, lines, adds = 0.0, [], []
    for k, i in enumerate(oils):
        v = PRODUCTS[i]["v"][1]
        sub += v[1]
        lines.append(f"{PRODUCTS[i]['n']} {v[0]} (month {k + 1})")

    gh, ho = PRODUCTS[b["ghee"]]["v"][0], PRODUCTS[b["honey"]]["v"][0]
    sub += gh[1] + ho[1]
    lines += [f"{PRODUCTS[b['ghee']]['n']} {gh[0]}", f"{PRODUCTS[b['honey']]['n']} {ho[0]}"]

    for a in (b.get("addons") if isinstance(b.get("addons"), list) else [])[:30]:
        try:
            pid, vi, q = a.get("id"), int(a.get("v", 0)), int(a.get("q", 0))
        except (AttributeError, TypeError, ValueError):
            return None, "An add-on is invalid."
        product = PRODUCTS.get(pid)
        if not product or not (0 <= vi < len(product["v"])) or not (1 <= q <= 20):
            return None, "An add-on is invalid."
        if (db["catalog"].get("products", {}).get(pid) or {}).get("available") is False:
            return None, f"{product['n']} is currently unavailable."
        sub += product["v"][vi][1] * q
        adds.append(f"{product['n']} {product['v'][vi][0]} ?{q}")

    pct, aff_code = 0, ""
    if b.get("aff"):
        aff_code = str(b["aff"]).strip().upper()
        aff = db["affiliates"].get(aff_code)
        if not aff:
            return None, "That affiliate link is not valid."
        pct = float(aff["percent"])

    coupon_code = str(b.get("coupon") or "").strip().upper()
    if aff_code and coupon_code:
        return None, "An affiliate discount is already applied. Coupon codes cannot be combined with affiliate offers."

    after_affiliate = sub * (1 - pct / 100)
    coupon_discount = 0.0

    if coupon_code:
        with LOCK:
            cleanup_expired_coupons()
            coupon = db.get("coupons", {}).get(coupon_code)
            if not coupon or not coupon.get("active"):
                return None, "That coupon is invalid or inactive."
            expires = coupon.get("expires") or ""
            if expires and expires < india_today().isoformat():
                return None, "That coupon has expired."
            limit = coupon.get("limit")
            used = int(coupon.get("used", 0))
            if limit is not None and used >= int(limit):
                return None, "That coupon has reached its usage limit."
            value = float(coupon.get("value", 0))
            if coupon.get("type") == "percent":
                coupon_discount = after_affiliate * value / 100
            elif coupon.get("type") == "fixed":
                coupon_discount = value
            else:
                return None, "That coupon has an invalid discount type."
            coupon_discount = min(after_affiliate, coupon_discount)

    return {
        "lines": lines,
        "adds": adds,
        "subtotal": rnd(sub),
        "discountPct": pct,
        "coupon": rnd(coupon_discount),
        "couponCode": coupon_code,
        "total": rnd(after_affiliate - coupon_discount),
        "aff": aff_code,
    }, ""


@app.post("/api/truefoods/quote")
@opt_user
def quote():
    p, er = price(body(), g.user)
    return (jsonify(error=er), 400) if er else jsonify(p)


@app.post("/api/truefoods/bookings")
@limit(20, 3600)
@opt_user
def book():
    b = body()
    if g.user:
        # Authenticated bookings must use the mobile number saved on the account.
        name = clean(g.user.get("name"), 100)
        phone = user_phone(g.user)
        email = clean(g.email, 120).lower()
        if not phone:
            return jsonify(error="Please complete your account profile with a valid mobile number before booking.",
                           code="profile_incomplete"), 400
    else:
        name = clean(b.get("name"), 100)
        phone = norm_ph(b.get("phone"))
        email = clean(b.get("email"), 120).lower()
    if not name: return jsonify(error="Enter your name."), 400
    if not phone: return jsonify(error="Enter a valid 10-digit mobile number."), 400
    if email and not ok_email(email): return jsonify(error="Enter a valid email or leave it blank."), 400
    pay = b.get("pay") if b.get("pay") in ("Pay in full at start", "Pay monthly on delivery") else "Pay in full at start"
    loc, er = parse_location(b.get("location"))
    if er: return jsonify(error=er), 400
    if loc["serviceability"]["status"] == "not_serviceable":
        return jsonify(error="We are not serving your location yet. We are working towards reaching your neighbourhood soon.",
                       serviceability=loc["serviceability"]), 422
    with LOCK:
        p, er = price(b, g.user)
        if er: return jsonify(error=er), 400
        db["seq"] += 1; bid = f"TF{db['seq']:06d}"
        rec = {"id": bid, "t": now(), "type": "Basket booking", "status": "New", "name": name, "phone": phone, "email": email,
               "acct": g.email or "", "addr": f"{loc['address']}, {loc['city']}, {loc['state']} {loc['pin']}", "location": loc,
               "basket": "; ".join(p["lines"]), "add": ", ".join(p["adds"]), "subtotal": p["subtotal"],
               "discountPct": p["discountPct"], "coupon": p["coupon"], "amt": p["total"], "aff": p["aff"], "pay": pay}
        db["bookings"].insert(0, rec)
        if p["aff"]: db["affiliates"][p["aff"]]["bookings"] = db["affiliates"][p["aff"]].get("bookings", 0) + 1
        saved = False
        if g.user and b.get("saveAddress"):
            a = {k: v for k, v in loc.items() if k != "serviceability"}
            a["savedAt"] = now()
            g.user["addr"] = a
            saved = True
        if p.get("couponCode"):
            db["coupons"][p["couponCode"]]["used"] = db["coupons"][p["couponCode"]].get("used", 0) + 1
        save()
    return jsonify(booking={"id": bid, "amt": p["total"], "serviceability": loc["serviceability"]}, savedAddress=saved), 201


@app.post("/api/truefoods/enquiries")
@limit(20, 3600)
def enquiry():
    b = body(); name = clean(b.get("name"), 100); email = clean(b.get("email"), 120).lower()
    if not name or not ok_email(email): return jsonify(error="Enter your name and a valid email."), 400
    phone, loc = clean(b.get("phone"), 20), None
    if b.get("location"):
        phone = norm_ph(b.get("phone"))
        if not phone: return jsonify(error="Enter a valid 10-digit mobile number."), 400
        loc, er = parse_location(b["location"])
        if er: return jsonify(error=er), 400
    with LOCK:
        log_enq(clean(b.get("type"), 60) or "General enquiry", name=name, email=email, phone=phone,
                msg=clean(b.get("msg"), 2000), link=clean(b.get("link"), 300), location=loc,
                source="customer_enquiry_form"); save()
    return jsonify(ok=True, serviceability=loc["serviceability"] if loc else None), 201


@app.post("/api/truefoods/consultations")
@limit(20, 3600)
def consultation_request():
    b = body()
    name = clean(b.get("name"), 100)
    email = clean(b.get("email"), 120).lower()
    phone = clean(b.get("phone"), 25)
    if not name or not ok_email(email) or not phone:
        return jsonify(error="Enter your name, valid email and contact number."), 400
    preferred_date = clean(b.get("date"), 10)
    if preferred_date:
        try:
            parsed_date = datetime.strptime(preferred_date, "%Y-%m-%d").date()
            if parsed_date < india_today():
                return jsonify(error="Preferred date cannot be in the past."), 400
        except ValueError:
            return jsonify(error="Enter a valid preferred date."), 400
    if USE_SUPABASE and not CONSULTATIONS_TABLE_READY:
        return jsonify(error="Consultation storage is not configured yet. Please contact the administrator."), 503
    with LOCK:
        record = log_consultation(
            name=name, email=email, phone=phone,
            preferred_mode=clean(b.get("mode"), 40) or "Phone call",
            preferred_date=preferred_date,
            preferred_time=clean(b.get("time"), 60) or "No preference",
            topic=clean(b.get("topic"), 120) or "General consultation",
            note=clean(b.get("note"), 1000),
            msg=clean(b.get("msg"), 2000),
            source="free_consultation_form"
        )
        try:
            persist_consultation_record(record)
        except Exception as exc:
            db["consultations"].remove(record)
            db["seq"] = max(0, db["seq"] - 1)
            print(f"Consultation save failed: {type(exc).__name__}")
            return jsonify(error="We could not save your consultation request. Please try again."), 503
    return jsonify(ok=True, consultation={"id": record["id"]}), 201


# ---------------------------------------------------------------- staff
@app.post("/api/staff/login")
@limit(10, 900)
def staff_login():
    b = body()
    username = clean(b.get("username"), 40)
    password = b.get("password") or ""

    staff = get_staff_record(username)
    if (
        not staff
        or not staff.get("hash")
        or not staff.get("role")
        or not check_pw(password, staff["hash"])
    ):
        return jsonify(error="Incorrect username or password."), 401

    return set_sess(
        jsonify(username=username, role=staff["role"]),
        "tf_staff",
        {"u": username},
    )

@app.post("/api/staff/logout")
def staff_logout():
    r = jsonify(ok=True); r.delete_cookie("tf_staff"); return r


@app.get("/api/staff/me")
@staff_auth()
def staff_me(): return jsonify(g.staff)


@app.get("/api/admin/overview")
@staff_auth()
def overview():
    sv = {}
    for x in db["bookings"]:
        s = x["location"]["serviceability"]["status"]; sv[s] = sv.get(s, 0) + 1
    return jsonify(bookings=len(db["bookings"]), revenue=sum(x.get("amt", 0) for x in db["bookings"]),
                   enquiries=len(customer_enquiry_rows()), accounts=len(db["users"]), serviceability=sv,
                   orders=len(db["orders"]), orderRevenue=sum(o.get("amt", 0) for o in db["orders"]))


@app.get("/api/admin/bookings")
@staff_auth()
def bookings(): return jsonify(db["bookings"])


@app.patch("/api/admin/bookings/<bid>")
@staff_auth()
def booking_status(bid):
    x = next((r for r in db["bookings"] if r["id"] == bid), None)
    if not x: return jsonify(error="Not found."), 404
    if body().get("status") not in ("New", "Confirmed", "Out for delivery", "Delivered", "Cancelled"):
        return jsonify(error="Invalid status."), 400
    with LOCK: x["status"] = body()["status"]; save()
    return jsonify(x)


@app.delete("/api/admin/bookings/<bid>")
@staff_auth("admin")
def booking_delete(bid):
    with LOCK:
        before = len(db.get("bookings", []))
        db["bookings"] = [r for r in db.get("bookings", []) if str(r.get("id", "")) != str(bid)]
        if len(db["bookings"]) == before:
            return jsonify(error="Booking not found."), 404
        save()
    return jsonify(ok=True, deleted=bid)


@app.get("/api/admin/enquiries")
@staff_auth()
def enquiries(): return jsonify(customer_enquiry_rows())


@app.patch("/api/admin/enquiries/<eid>")
@staff_auth()
def enquiry_update(eid):
    b = body()
    status = clean(b.get("status"), 30)
    if status not in ("New", "In Progress", "Resolved", "Closed"):
        return jsonify(error="Choose a valid enquiry status."), 400
    with LOCK:
        row = next((r for r in customer_enquiry_rows() if str(r.get("id")) == str(eid)), None)
        if not row: return jsonify(error="Enquiry not found."), 404
        row["status"] = status
        row["resolution_note"] = clean(b.get("resolution_note"), 2000)
        row["updated"] = now()
        save()
    return jsonify(row)


@app.delete("/api/admin/enquiries/<eid>")
@staff_auth("admin")
def enquiry_delete(eid):
    with LOCK:
        before = len(db.get("enquiries", []))
        db["enquiries"] = [r for r in db.get("enquiries", []) if str(r.get("id", "")) != str(eid)]
        if len(db["enquiries"]) == before:
            return jsonify(error="Enquiry not found."), 404
        save()
    return jsonify(ok=True, deleted=eid)


@app.get("/api/admin/consultations")
@staff_auth()
def consultations():
    if USE_SUPABASE and not CONSULTATIONS_TABLE_READY:
        return jsonify(error="The Supabase consultations table is not configured."), 503
    if USE_SUPABASE:
        try:
            from supabase_storage import client as _supabase_client
            stored = _supabase_client.table("consultations").select("id,data").execute().data or []
            rows = [r.get("data") for r in stored if isinstance(r.get("data"), dict)]
            rows.sort(key=lambda r: str(r.get("t", "")), reverse=True)
            db["consultations"] = rows
        except Exception as exc:
            print(f"Consultations load failed: {type(exc).__name__}")
            return jsonify(error="Could not load consultation requests."), 503
    return jsonify(db.get("consultations", []))


@app.patch("/api/admin/consultations/<cid>")
@staff_auth()
def consultation_update(cid):
    b = body()
    status = clean(b.get("status"), 30)
    if status not in ("New", "Contacted", "Scheduled", "Completed", "Resolved", "Closed"):
        return jsonify(error="Choose a valid consultation status."), 400
    with LOCK:
        row = next((r for r in db.get("consultations", []) if str(r.get("id")) == str(cid)), None)
        if not row: return jsonify(error="Consultation request not found."), 404
        row["status"] = status
        row["resolution_note"] = clean(b.get("resolution_note"), 2000)
        row["updated"] = now()
        try:
            persist_consultation_record(row)
        except Exception as exc:
            print(f"Consultation update failed: {type(exc).__name__}")
            return jsonify(error="Could not update consultation request."), 503
    return jsonify(row)


@app.delete("/api/admin/consultations/<cid>")
@staff_auth("admin")
def consultation_delete(cid):
    with LOCK:
        row = next((r for r in db.get("consultations", []) if str(r.get("id")) == str(cid)), None)
        if not row:
            return jsonify(error="Consultation request not found."), 404
        if USE_SUPABASE:
            if not CONSULTATIONS_TABLE_READY:
                return jsonify(error="The Supabase consultations table is not configured."), 503
            try:
                from supabase_storage import client as _supabase_client
                _supabase_client.table("consultations").delete().eq("id", str(cid)).execute()
            except Exception as exc:
                print(f"Consultation deletion failed: {type(exc).__name__}")
                return jsonify(error="Could not permanently delete consultation request."), 503
        db["consultations"] = [r for r in db.get("consultations", []) if str(r.get("id", "")) != str(cid)]
        if not USE_SUPABASE:
            try:
                save()
            except Exception as exc:
                print(f"Consultation local deletion failed: {type(exc).__name__}")
                return jsonify(error="Could not save consultation deletion."), 503
    return jsonify(ok=True, deleted=cid)


@app.delete("/api/admin/contacts")
@staff_auth("admin")
def contact_group_delete():
    """Delete one contact's related business records, using email as the primary key.

    Phone is used only when no email was supplied, or to match legacy rows that
    have no email. This avoids deleting another person's records when a phone
    number is shared by multiple email accounts.
    """
    payload = body()
    email = str(payload.get("email") or "").strip().lower()
    phone = "".join(ch for ch in str(payload.get("phone") or "") if ch.isdigit())
    if not email and not phone:
        return jsonify(error="A contact email or phone number is required."), 400

    def matches(row):
        if not isinstance(row, dict):
            return False
        row_email = str(row.get("email") or "").strip().lower()
        row_phone = "".join(ch for ch in str(row.get("phone") or "") if ch.isdigit())
        if email:
            return row_email == email or (not row_email and bool(phone) and row_phone == phone)
        return bool(phone) and row_phone == phone

    with LOCK:
        collections = ("orders", "bookings", "enquiries", "consultations")
        matches_by_collection = {
            name: [row for row in db.get(name, []) if matches(row)]
            for name in collections
        }

        # Consultations are stored in their own Supabase table in deployed mode.
        if USE_SUPABASE and matches_by_collection["consultations"]:
            if not CONSULTATIONS_TABLE_READY:
                return jsonify(error="The Supabase consultations table is not configured."), 503
            try:
                from supabase_storage import client as _supabase_client
                for row in matches_by_collection["consultations"]:
                    _supabase_client.table("consultations").delete().eq("id", str(row.get("id", ""))).execute()
            except Exception as exc:
                print(f"Contact consultation deletion failed: {type(exc).__name__}")
                return jsonify(error="Could not delete all consultation records for this contact."), 503

        deleted = {name: len(rows) for name, rows in matches_by_collection.items()}
        for name in collections:
            db[name] = [row for row in db.get(name, []) if not matches(row)]

        if email and email in db.get("users", {}):
            del db["users"][email]
            deleted["accounts"] = 1
        else:
            deleted["accounts"] = 0

        try:
            if not USE_SUPABASE:
                save()
            else:
                # save() persists the non-consultation collections to Supabase.
                save()
        except Exception as exc:
            print(f"Contact group deletion failed: {type(exc).__name__}")
            return jsonify(error="The contact records could not be saved as deleted. Please refresh and check before retrying."), 503

    return jsonify(ok=True, deleted=deleted, email=email, phone=phone)


@app.get("/api/admin/customers")
@staff_auth()
def customers():
    return jsonify([{"email": e, "name": u["name"], "phone": u.get("phone", ""), "created": u.get("created"),
                     "google": bool(u.get("google"))} for e, u in db["users"].items()])


@app.delete("/api/admin/customers/<path:email>")
@staff_auth("admin")
def customer_delete(email):
    email = str(email or "").strip().lower()
    with LOCK:
        if email not in db.get("users", {}):
            return jsonify(error="Customer account not found."), 404
        del db["users"][email]
        # Orders are intentionally retained as independent business records.
        save()
    return jsonify(ok=True, deleted=email, orders_preserved=True)


@app.get("/api/admin/coupons")
@staff_auth("admin")
def coupons_list():
    cleanup_expired_coupons()
    return jsonify(db.get("coupons", {}))


@app.post("/api/admin/coupons")
@staff_auth("admin")
def coupon_create():
    b = body()
    code = clean(b.get("code"), 20).upper()
    kind = clean(b.get("type"), 10).lower()
    try:
        value = float(b.get("value"))
    except (TypeError, ValueError):
        value = 0

    expires = clean(b.get("expires"), 10)
    raw_limit = b.get("limit")

    if not re.fullmatch(r"[A-Z0-9_-]{3,20}", code):
        return jsonify(error="Coupon code must be 3?20 letters, numbers, hyphens or underscores."), 400
    if kind not in ("percent", "fixed") or not math.isfinite(value) or value <= 0:
        return jsonify(error="Enter a valid discount type and value."), 400
    if kind == "percent" and value > 100:
        return jsonify(error="Percentage discount cannot exceed 100%."), 400
    if kind == "fixed" and value > 1000000:
        return jsonify(error="Fixed discount is too high."), 400
    if expires:
        try:
            datetime.strptime(expires, "%Y-%m-%d")
        except ValueError:
            return jsonify(error="Enter a valid expiry date."), 400

    limit = None
    if raw_limit not in (None, ""):
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            return jsonify(error="Usage limit must be a positive whole number."), 400
        if limit < 1:
            return jsonify(error="Usage limit must be a positive whole number."), 400

    with LOCK:
        if code in db.get("coupons", {}):
            return jsonify(error="That coupon code already exists."), 409
        db.setdefault("coupons", {})[code] = {
            "code": code, "type": kind, "value": value,
            "active": bool(b.get("active", True)),
            "expires": expires, "limit": limit, "used": 0, "created": now()
        }
        save()
    return jsonify(coupon=db["coupons"][code]), 201


@app.patch("/api/admin/coupons/<code>")
@staff_auth("admin")
def coupon_update(code):
    active = body().get("active")
    if not isinstance(active, bool):
        return jsonify(error="Choose whether the coupon is active."), 400
    code = clean(code, 20).upper()
    with LOCK:
        coupon = db.get("coupons", {}).get(code)
        if not coupon:
            return jsonify(error="Coupon not found."), 404
        coupon["active"] = active
        save()
    return jsonify(coupon=coupon)


@app.delete("/api/admin/coupons/<code>")
@staff_auth("admin")
def coupon_delete(code):
    code = clean(code, 20).upper()
    with LOCK:
        if code not in db.get("coupons", {}):
            return jsonify(error="Coupon not found."), 404
        del db["coupons"][code]
        save()
    return jsonify(ok=True, deleted=code)


@app.get("/api/admin/affiliates")
@staff_auth()
def affiliates(): return jsonify({c: aff_public(c, a) for c, a in db["affiliates"].items()})


@app.post("/api/admin/affiliates")
@staff_auth("admin")
def aff_create():
    """Create a promoter link + login. The password is returned once; only a hash is stored."""
    b = body(); label = clean(b.get("label") or b.get("name"), 60)
    try: pct = rnd(float(b.get("percent")))
    except (TypeError, ValueError): pct = 0
    try: com = max(0.0, min(50.0, float(b.get("commission") or 0)))
    except (TypeError, ValueError): com = 0.0
    if not label or not 1 <= pct <= 18: return jsonify(error="Name and discount between 1% and 18% required."), 400
    code = re.sub(r"[^A-Za-z0-9]", "", label).upper()[:12] or "AFF"; pw = gen_pw()
    with LOCK:
        while code in db["affiliates"]: code = code[:10] + str(secrets.randbelow(90) + 10)
        db["affiliates"][code] = {"label": label, "percent": pct, "commission": com, "contact": clean(b.get("contact"), 120),
                                  "user": code.lower(), "hash": hash_pw(pw), "opens": 0, "bookings": 0, "created": now()}
        save()
    return jsonify(code=code, link=f"#aff-{code}-{pct}", username=code.lower(), password=pw, percent=pct, commission=com), 201


@app.patch("/api/admin/affiliates/<code>")
@staff_auth("admin")
def aff_update(code):
    a = db["affiliates"].get(code.upper()); b = body()
    if not a: return jsonify(error="Not found."), 404
    with LOCK:
        if b.get("label"): a["label"] = clean(b["label"], 60)
        if "contact" in b: a["contact"] = clean(b["contact"], 120)
        if "commission" in b:
            try: a["commission"] = max(0.0, min(50.0, float(b["commission"])))
            except (TypeError, ValueError): return jsonify(error="Invalid commission."), 400
        if "percent" in b:
            try:
                pct = rnd(float(b["percent"]))
            except (TypeError, ValueError):
                return jsonify(error="Invalid discount."), 400
            if not 1 <= pct <= 18:
                return jsonify(error="Discount must be between 1% and 18%."), 400
            a["percent"] = pct
        save()
    return jsonify(aff_public(code.upper(), a))


@app.post("/api/admin/affiliates/<code>/reset")
@staff_auth("admin")
def aff_reset(code):
    code = code.upper(); a = db["affiliates"].get(code)
    if not a: return jsonify(error="Not found."), 404
    pw = gen_pw()
    with LOCK: a["user"] = code.lower(); a["hash"] = hash_pw(pw); save()
    return jsonify(code=code, username=a["user"], password=pw)


@app.delete("/api/admin/affiliates/<code>")
@staff_auth("admin")
def aff_delete(code):
    with LOCK: db["affiliates"].pop(code.upper(), None); save()
    return jsonify(ok=True)


@app.get("/api/admin/staff")
@staff_auth("admin")
def staff_list(): return jsonify([{"username": u, "role": s["role"]} for u, s in db["staff"].items()])


@app.post("/api/admin/staff")
@staff_auth("admin")
def staff_create():
    b = body(); u = clean(b.get("username"), 40); pw = str(b.get("password") or ""); role = "staff" if b.get("role") == "staff" else "admin"
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,40}", u) or len(pw) < 6:
        return jsonify(error="Username (3+ chars) and password (6+) required."), 400
    with LOCK: db["staff"][u] = {"hash": hash_pw(pw), "role": role}; save()
    return jsonify(username=u, role=role), 201


@app.delete("/api/admin/staff/<u>")
@staff_auth("admin")
def staff_delete(u):
    if u == g.staff["u"]: return jsonify(error="You cannot delete your own login."), 400
    with LOCK: db["staff"].pop(u, None); save()
    return jsonify(ok=True)


@app.put("/api/admin/serviceability")
@staff_auth("admin")
def set_serviceability():
    o = request.get_json(silent=True); er = valid_geojson(o)
    if er: return jsonify(error=er), 400
    with LOCK: db["serviceability"] = o; save()
    return jsonify(zones=len(o["features"]))


@app.put("/api/admin/catalog")
@staff_auth("admin")
def set_catalog():
    c = request.get_json(silent=True)
    if not isinstance(c, dict) or not isinstance(c.get("categories"), list): return jsonify(error="Catalogue needs a categories list."), 400
    ids = set()
    for x in c["categories"]:
        if not isinstance(x, dict) or not x.get("id") or not x.get("name") or x["id"] in ids:
            return jsonify(error="Each category needs a unique id and a name."), 400
        ids.add(x["id"])
    for k, v in (c.get("products") or {}).items():
        if k not in PRODUCTS: return jsonify(error=f"Unknown product “{k}”. Add it to PRODUCTS in app.py first."), 400
        if v.get("cat") and v["cat"] not in ids: return jsonify(error=f"Product “{k}” uses unknown category."), 400
    with LOCK: db["catalog"] = c; save()
    return jsonify(ok=True)


# ---------------------------------------------------------------- customer registration (mirror of the front-end form)
@app.post("/api/users/register")
@limit(8, 3600)
def users_register():
    # Compatibility endpoint: all customer registrations require email OTP verification.
    return register()

# ---------------------------------------------------------------- orders (basket bookings from the website)
STAGES = ("Booked", "Team call", "Delivery scheduled", "Delivered")


@app.post("/api/orders")
@limit(30, 3600)
@user_auth
def order_create():
    b = body(); oid = clean(b.get("id"), 20); pin = clean(b.get("pincode"), 6)
    # Customer identity always comes from the authenticated account.
    name = clean(g.user.get("name"), 100)
    phone = user_phone(g.user)
    email = clean(g.email, 120).lower()
    if not name or not phone:
        return jsonify(error="Please complete your account profile with a valid mobile number before booking.",
                       code="profile_incomplete"), 400
    if not re.fullmatch(r"TF\d{4,10}", oid): return jsonify(error="Invalid order id."), 400
    if not re.fullmatch(r"[1-9]\d{5}", pin):
        return jsonify(error="A valid 6-digit PIN code is required."), 422
    try:
        lat, lng = float(b.get("lat")), float(b.get("lng"))
    except (TypeError, ValueError):
        return jsonify(error="A verified location is required."), 422
    if not (math.isfinite(lat) and math.isfinite(lng) and -90 <= lat <= 90 and -180 <= lng <= 180):
        return jsonify(error="Invalid location coordinates."), 422
    if clean(b.get("source"), 20).lower() not in ("gps", "map_pin"):
        return jsonify(error="Please select your delivery location on the map."), 422
    service_result = check_service(lat, lng)
    if service_result.get("status") != "serviceable":
        return jsonify(error="We are not serving this location yet.",
                       serviceability=service_result), 422
    with LOCK:
        same = next((o for o in db["orders"] if o["id"] == oid), None)
        if same and same["phone"] == phone:
            return jsonify(ok=True, id=oid, duplicate=True)

        p, er = price(b, g.user)
        if er:
            return jsonify(error=er), 400

        rid = oid if not same else f"{oid}-{secrets.token_hex(2)}"
        code = p["aff"]
        aff = db["affiliates"].get(code) if code else None
        rec = {"id": rid, "clientId": oid, "ts": int(time.time() * 1000), "t": now(),
               "type": "Basket booking", "stage": "Booked",
               "name": name, "phone": phone, "email": email,
               "acct": email, "pincode": pin,
               "city": clean(b.get("city"), 80), "state": clean(b.get("state"), 60),
               "addr": clean(b.get("msg") or b.get("addr"), 400),
               "lat": lat, "lng": lng, "geo": {"type": "Point", "coordinates": [lng, lat]},
               "serviceability": service_result,
               "basket": "; ".join(p["lines"]), "add": ", ".join(p["adds"]),
               "pay": clean(b.get("pay"), 40),
               "subtotal": p["subtotal"], "discountPct": p["discountPct"],
               "coupon": p["coupon"], "couponCode": p["couponCode"],
               "amt": p["total"], "aff": code}
        db["orders"].insert(0, rec)

        if aff:
            aff["bookings"] = aff.get("bookings", 0) + 1
        if p["couponCode"]:
            coupon = db["coupons"][p["couponCode"]]
            coupon["used"] = coupon.get("used", 0) + 1
        save()
    return jsonify(ok=True, id=rid, amt=p["total"], subtotal=p["subtotal"], coupon=p["coupon"], couponCode=p["couponCode"]), 201


@app.get("/api/my/orders")
@user_auth
def my_orders():
    email = g.email
    with LOCK:
        mine = [
            {
                k: o.get(k)
                for k in (
                    "id", "clientId", "t", "name", "phone", "email",
                    "addr", "city", "state", "pincode", "basket",
                    "amt", "subtotal", "coupon", "couponCode", "add", "pay", "stage", "cancelled", "cancelReason",
                    "serviceability"
                )
                if k in o
            }
            for o in db["orders"]
            if o.get("acct") == email
            or (not o.get("acct") and o.get("email", "").lower() == email.lower())
        ]
    return jsonify(orders=mine)


@app.patch("/api/orders/<oid>/status")
@staff_auth()
def order_status(oid):
    st = body().get("status")
    if st not in ("Delivery scheduled", "Delivered"):
        return jsonify(error="Use the order confirmation action for the Team call stage."), 400
    with LOCK:
        o = next((x for x in db["orders"] if oid in (x["id"], x.get("clientId"))), None)
        if not o:
            return jsonify(error="Not found."), 404
        if o.get("cancelled"):
            return jsonify(error="Cancelled orders cannot be updated."), 409
        current = o.get("stage", "Booked")
        allowed = {"Team call": "Delivery scheduled", "Delivery scheduled": "Delivered"}
        if allowed.get(current) != st:
            return jsonify(error="Invalid order progression. Current stage: " + current), 409
        o["stage"] = st
        o.setdefault("orderAudit", []).append({
            "action": "Order stage changed to " + st,
            "at": now(),
            "by": g.staff["u"]
        })
        save()
    return jsonify(ok=True, order=o)




@app.patch("/api/admin/orders/<oid>/details")
@staff_auth()
def admin_order_details(oid):
    b = body()
    with LOCK:
        o = next((x for x in db["orders"] if oid in (x.get("id"), x.get("clientId"))), None)
        if not o:
            return jsonify(error="Order not found."), 404
        name = clean(b.get("name"), 100) if "name" in b else o.get("name", "")
        if "name" in b and not name:
            return jsonify(error="Enter the customer's name."), 400
        phone = norm_ph(b.get("phone")) if "phone" in b else o.get("phone", "")
        if "phone" in b and not phone:
            return jsonify(error="Enter a valid 10-digit mobile number."), 400
        loc_data = b.get("location")
        if not isinstance(loc_data, dict):
            loc_data = {
                "address": b.get("addr"),
                "city": b.get("city"),
                "state": b.get("state"),
                "pin": b.get("pincode"),
                "lat": b.get("lat"),
                "lng": b.get("lng"),
                "source": "map_pin"
            }
        loc, error = parse_location(loc_data)
        if error:
            return jsonify(error=error), 400
        if loc["serviceability"].get("status") != "serviceable":
            return jsonify(error="The edited delivery location is outside the serviceable area.",
                           serviceability=loc["serviceability"]), 422

        old = {k: o.get(k) for k in ("name", "phone", "addr", "city", "state", "pincode", "lat", "lng")}
        updated = {
            "name": name, "phone": phone, "addr": loc["address"], "city": loc["city"],
            "state": loc["state"], "pincode": loc["pin"],
            "lat": loc["lat"], "lng": loc["lng"]
        }
        o.update(name=name, phone=phone, addr=loc["address"], city=loc["city"], state=loc["state"],
                 pincode=loc["pin"], lat=loc["lat"], lng=loc["lng"], geo=loc["geo"],
                 location=loc, serviceability=loc["serviceability"])
        o.setdefault("locationHistory", []).append({
            "at": now(), "by": g.staff["u"],
            "previous": old, "updated": updated
        })
        o.setdefault("orderAudit", []).append({
            "action": "Customer contact and delivery location updated",
            "at": now(), "by": g.staff["u"],
            "previous": old, "updated": updated
        })
        save()
    return jsonify(ok=True, order=o)


@app.post("/api/admin/orders/<oid>/confirm")
@staff_auth()
def admin_order_confirm(oid):
    with LOCK:
        o = next((x for x in db["orders"] if oid in (x.get("id"), x.get("clientId"))), None)
        if not o:
            return jsonify(error="Order not found."), 404
        if o.get("cancelled"):
            return jsonify(error="This order has been cancelled."), 409
        if o.get("stage", "Booked") != "Booked":
            return jsonify(error="Only pending orders can be confirmed."), 409
        lat, lng = o.get("lat"), o.get("lng")
        if lat is None or lng is None:
            return jsonify(error="Update and verify the delivery location before confirming."), 422
        serviceability = check_service(lat, lng)
        if serviceability.get("status") != "serviceable":
            return jsonify(error="The delivery location is not currently serviceable.",
                           serviceability=serviceability), 422
        o["serviceability"] = serviceability
        if isinstance(o.get("location"), dict):
            o["location"]["serviceability"] = serviceability
        o["stage"] = "Team call"
        o["confirmedAt"] = now()
        o["confirmedBy"] = g.staff["u"]
        o.setdefault("orderAudit", []).append({
            "action": "Order confirmed after team call",
            "at": now(), "by": g.staff["u"]
        })
        save()
    return jsonify(ok=True, order=o)


@app.post("/api/admin/orders/<oid>/cancel")
@staff_auth()
def admin_order_cancel(oid):
    b = body()
    reason = clean(b.get("reason"), 300)
    if len(reason) < 3:
        return jsonify(error="Please enter a cancellation reason."), 400
    with LOCK:
        o = next((x for x in db["orders"] if oid in (x.get("id"), x.get("clientId"))), None)
        if not o:
            return jsonify(error="Order not found."), 404
        if o.get("cancelled"):
            return jsonify(error="This order is already cancelled."), 409
        if o.get("stage") == "Delivered":
            return jsonify(error="A delivered order cannot be cancelled."), 409
        o.update(cancelled=True, cancelledAt=now(), cancelledBy=g.staff["u"],
                 cancelReason=reason)
        o.setdefault("orderAudit", []).append({
            "action": "Order cancelled",
            "reason": reason, "at": now(), "by": g.staff["u"]
        })
        save()
    return jsonify(ok=True, order=o)

@app.get("/api/admin/orders")
@staff_auth()
def admin_orders(): return jsonify(db["orders"])


@app.delete("/api/admin/orders/<oid>")
@staff_auth("admin")
def admin_order_delete(oid):
    oid = str(oid or "")
    with LOCK:
        before = len(db.get("orders", []))
        db["orders"] = [r for r in db.get("orders", []) if str(r.get("id") or r.get("clientId") or "") != oid]
        if len(db["orders"]) == before:
            return jsonify(error="Order not found."), 404
        try:
            save()
        except Exception as exc:
            print(f"Order deletion failed: {type(exc).__name__}")
            return jsonify(error="Could not permanently delete order."), 503
    return jsonify(ok=True, deleted=oid)


# ---------------------------------------------------------------- Promoter Club: click tracking, analytics, promoter login
def gen_pw(): return "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(8))


def promo_stats(code):
    a = db["affiliates"][code]; ck = [e for e in db["events"] if e["c"] == code]; od = [o for o in db["orders"] if o.get("aff") == code]
    daily = {}
    for e in ck:
        d = datetime.fromtimestamp(e["t"] / 1000, timezone.utc).strftime("%Y-%m-%d"); daily[d] = daily.get(d, 0) + 1
    rev = sum(o["amt"] for o in od); dv = sum(o["amt"] for o in od if o["stage"] == "Delivered"); m = a.get("commission", 0)
    return {"clicks": len(ck), "visitors": len({e["v"] for e in ck}), "orders": len(od), "revenue": rev, "deliveredRevenue": dv,
            "commissionEarned": rnd(rev * m / 100), "commissionPayable": rnd(dv * m / 100), "commissionPending": rnd((rev - dv) * m / 100),
            "last": max([e["t"] for e in ck] or [0]), "daily": daily}


def aff_public(code, a):
    return {"code": code, "label": a["label"], "percent": a["percent"], "commission": a.get("commission", 0), "contact": a.get("contact", ""),
            "username": a.get("user", code.lower()), "created": a.get("created"), "link": f"#aff-{code}-{a['percent']}", "stats": promo_stats(code)}


@app.post("/api/affiliates/events")
@limit(240, 60)
def aff_event():
    """Public: records a link open. (Orders are counted from /api/orders, so 'order' events are ignored.)"""
    b = body(); code = clean(b.get("c"), 20).upper(); v = clean(b.get("v"), 20)
    if b.get("y") != "click" or code not in db["affiliates"] or not re.fullmatch(r"[a-z0-9]{4,16}", v): return "", 204
    t = int(time.time() * 1000)
    with LOCK:
        ev = db["events"]
        if any(e["c"] == code and e["v"] == v and t - e["t"] < 30000 for e in ev[-300:]): return "", 204   # refresh spam
        ev.append({"c": code, "t": t, "v": v, "y": "click"})
        if len(ev) > 100000: del ev[:len(ev) - 100000]
        db["affiliates"][code]["opens"] = db["affiliates"][code].get("opens", 0) + 1
        save()
    return "", 204


@app.get("/api/affiliates/events")
@staff_auth()
def aff_events():
    """Staff: every click plus every order that came through a promoter link (admin dashboard)."""
    out = list(db["events"])
    out += [{"c": o["aff"], "t": o["ts"], "v": "", "y": "order", "amt": o["amt"], "id": o["id"], "stage": o["stage"]}
            for o in db["orders"] if o.get("aff")]
    return jsonify(out)


def promoter_auth(fn):
    @wraps(fn)
    def w(*a, **kw):
        t = read_tok("tf_promo"); code = t.get("c") if t else None
        if code not in db["affiliates"]: return jsonify(error="Please log in."), 401
        g.promo = code; return fn(*a, **kw)
    return w


@app.post("/api/promoters/login")
@limit(10, 900)
def promo_login():
    b = body(); u = clean(b.get("username"), 40).lower(); pw = str(b.get("password") or "")
    code = next((c for c, a in db["affiliates"].items() if a.get("user", c.lower()) == u and a.get("hash")), None)
    if not code or not check_pw(pw, db["affiliates"][code]["hash"]): return jsonify(error="Incorrect username or password."), 401
    return set_sess(jsonify(code=code, label=db["affiliates"][code]["label"]), "tf_promo", {"c": code})


@app.post("/api/promoters/logout")
def promo_logout():
    r = jsonify(ok=True); r.delete_cookie("tf_promo"); return r


@app.get("/api/promoters/me")
@promoter_auth
def promo_me():
    """A promoter sees only their own numbers. Customer names/phones are never included."""
    a = db["affiliates"][g.promo]; m = a.get("commission", 0)
    orders = [{"id": o["id"], "t": o["t"], "amt": o["amt"], "stage": o["stage"], "commission": rnd(o["amt"] * m / 100)}
              for o in db["orders"] if o.get("aff") == g.promo]
    return jsonify(profile={k: v for k, v in aff_public(g.promo, a).items() if k != "stats"}, stats=promo_stats(g.promo), orders=orders)


# ---------------------------------------------------------------- errors / run
@app.errorhandler(404)
def nf(e):
    return (jsonify(error="Not found."), 404) if request.path.startswith("/api") else (e.get_response())


@app.errorhandler(413)
def too_big(e): return jsonify(error="Request too large."), 413


@app.errorhandler(Exception)
def boom(e):
    if hasattr(e, "get_response") and hasattr(e, "code"): return e
    app.logger.exception(e); return jsonify(error="Server error."), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT, debug=not PROD)

