"""Atiris True Foods - backend (Flask + JSON file store).

Serves public/index.html and the /api used by it: customer accounts, orders, pincode
serviceability, staff login, and the Promoter Club (affiliate links, promoter logins, analytics).
"""
import copy
import math
import base64, hashlib, hmac, json, math, os, re, secrets, sys, threading, time
from datetime import datetime, timedelta, timezone
from functools import wraps
import importlib
import bcrypt
import indiapins
import jwt
from flask import Flask, g, jsonify, request
from dotenv import load_dotenv
load_dotenv()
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
    "affiliates": {},
    "staff": {},
    "serviceability": {"type": "FeatureCollection", "features": []},
    "catalog": DEFAULT_CATALOG,
    "coupons": {},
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
db.setdefault("events", [])
_supabase_previous_snapshot = (
    copy.deepcopy(db) if USE_SUPABASE else None
)


db.setdefault("service_pins", ["500-509"])

def save():
    global _supabase_previous_snapshot

    with LOCK:
        # Preserve the existing local JSON backup behavior.
        tmp = DB_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(db, f, indent=1, ensure_ascii=False)
        os.replace(tmp, DB_FILE)

        # Sync only when explicitly enabled for this test app.
        if USE_SUPABASE:
            from supabase_storage import sync_snapshot

            previous = _supabase_previous_snapshot or {}
            sync_snapshot(db, previous)

            # Advance the baseline only after a successful sync.
            _supabase_previous_snapshot = copy.deepcopy(db)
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


def effective_serviceability():
    # GeoJSON is the primary service-area source; stored zones are the fallback.
    if _serviceability_fallback.get("features"):
        return _serviceability_fallback
    stored = db.get("serviceability")
    if isinstance(stored, dict) and stored.get("features"):
        return stored
    return {"type": "FeatureCollection", "features": []}


def check_service(lat, lng):
    data = effective_serviceability()
    zones = [f for f in data.get("features", []) if (f.get("properties") or {}).get("active") is not False]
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


# Read-only service-area fallback. Never write this file's data to Supabase.
_serviceability_fallback = {"type": "FeatureCollection", "features": []}
_serviceability_file = os.path.join(BASE, "atiris_true_foods_serviceability.geojson")
try:
    with open(_serviceability_file, encoding="utf-8") as _f:
        _local_geojson = json.load(_f)
    _geojson_error = valid_geojson(_local_geojson)
    if not _geojson_error and _local_geojson.get("features"):
        _serviceability_fallback = _local_geojson
        print(f"Read-only serviceability fallback loaded: {len(_local_geojson['features'])} feature(s)")
    else:
        print(f"WARNING: GeoJSON fallback not loaded: {_geojson_error or 'no features'}")
except (OSError, json.JSONDecodeError) as _exc:
    print(f"WARNING: Could not load GeoJSON fallback: {_exc}")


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
    resp.set_cookie(name, tok, httponly=True, samesite=("None" if PROD else "Lax"), secure=PROD, max_age=7 * 86400, path="/")
    return resp


def read_tok(name):
    try: return jwt.decode(request.cookies.get(name, ""), JWT_SECRET, algorithms=["HS256"])
    except jwt.PyJWTError: return None


def pub(email, u):
    return {"email": email, "name": u["name"], "phone": u.get("phone", ""), "picture": u.get("picture", ""),
            "coupon": u["coupon"], "addr": u.get("addr")}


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
        r.headers["Access-Control-Allow-Credentials"] = "true"
        r.headers["Vary"] = "Origin"

    return r



@app.get("/config.js")
def config_js():
    return app.response_class(f"window.ATIRIS_GOOGLE_CLIENT_ID={json.dumps(GOOGLE_ID)};", mimetype="application/javascript")


def hash_pw(pw): return bcrypt.hashpw(str(pw).encode()[:72], bcrypt.gensalt()).decode()
def check_pw(pw, h):
    try: return bcrypt.checkpw(str(pw).encode()[:72], h.encode())
    except Exception: return False

def new_user(name, phone, **extra):
    return {"name": name, "phone": phone, "created": now(), "coupon": {"code": "WELCOME500", "used": False}, **extra}


def log_enq(typ, **d):
    db["seq"] += 1
    db["enquiries"].insert(0, {"id": f"E{db['seq']}", "t": now(), "type": typ, **d})


@app.post("/api/auth/register")
@limit(10, 3600)
def register():
    b = body(); email = clean(b.get("email"), 120).lower(); name = clean(b.get("name"), 80)
    pw = str(b.get("password") or b.get("pw") or ""); phone = norm_ph(b.get("phone")) if b.get("phone") else ""
    if not name or not ok_email(email): return jsonify(error="Enter your name and a valid email."), 400
    if len(pw) < 6: return jsonify(error="Password must be at least 6 characters."), 400
    if b.get("phone") and not phone: return jsonify(error="Enter a valid 10-digit mobile number."), 400
    with LOCK:
        if email in db["users"]: return jsonify(error="An account with this email already exists. Please sign in."), 409
        db["users"][email] = new_user(name, phone, hash=hash_pw(pw))
        log_enq("Account created", name=name, email=email, phone=phone, msg="₹500 welcome coupon issued"); save()
    return set_sess(jsonify(user=pub(email, db["users"][email]), isNew=True), "tf_sess", {"email": email})


@app.post("/api/auth/login")
@limit(10, 900)
def login():
    b = body(); email = clean(b.get("email"), 120).lower(); u = db["users"].get(email)
    if not u or not u.get("hash") or not check_pw(b.get("password") or b.get("pw") or "", u["hash"]):
        return jsonify(error="Incorrect email or password."), 401
    return set_sess(jsonify(user=pub(email, u)), "tf_sess", {"email": email})


@app.post("/api/auth/google")
@limit(20, 3600)
def google_login():
    if not GOOGLE_ID: return jsonify(error="Google sign-in is not configured."), 501
    try:
        import importlib
        id_token = importlib.import_module("google.oauth2.id_token")
        greq = importlib.import_module("google.auth.transport.requests")
        p = id_token.verify_oauth2_token(str(body().get("credential") or ""), greq.Request(), GOOGLE_ID)
        if not p.get("email") or not p.get("email_verified"):
            return jsonify(error="Google email is not verified."), 401
    except Exception:
        return jsonify(error="Google sign-in failed. Please try again."), 401
    email, is_new = p["email"].lower(), False
    with LOCK:
        if email not in db["users"]:
            db["users"][email] = new_user(p.get("name") or email, "", picture=p.get("picture", ""), google=True); is_new = True
            log_enq("Account created (Google)", name=p.get("name"), email=email, msg="₹500 welcome coupon issued"); save()
    u = db["users"][email]
    return set_sess(jsonify(isNew=is_new, user={"email": email, "name": u["name"], "picture": u.get("picture", ""),
                                               "couponUsed": u["coupon"]["used"]}), "tf_sess", {"email": email})


@app.post("/api/auth/logout")
def logout():
    r = jsonify(ok=True); r.delete_cookie("tf_sess"); return r


@app.get("/api/auth/me")
@user_auth
def me(): return jsonify(user=pub(g.email, g.user))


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
def serviceability(): return jsonify(effective_serviceability())


@app.post("/api/truefoods/serviceability/check")
def sv_check():
    b = body()
    try:
        lat, lng = float(b.get("lat")), float(b.get("lng"))
    except (TypeError, ValueError):
        return jsonify(error="Invalid delivery coordinates."), 400

    if not (
        math.isfinite(lat)
        and math.isfinite(lng)
        and -90 <= lat <= 90
        and -180 <= lng <= 180
    ):
        return jsonify(error="Invalid delivery coordinates."), 400

    return jsonify(check_service(lat, lng))


@app.get("/api/truefoods/affiliates/<code>")
def resolve_aff(code):
    code = code.upper(); a = db["affiliates"].get(code)
    if not a: return jsonify(error="Unknown affiliate link."), 404
    with LOCK: a["opens"] = a.get("opens", 0) + 1; save()
    return jsonify(code=code, label=a["label"], percent=a["percent"])


# ---------------------------------------------------------------- pricing (server is the source of truth)
def price(b, user):
    oils = b.get("oils") if isinstance(b.get("oils"), list) else []
    if len(oils) != 3 or any(i not in PRODUCTS or PRODUCTS[i]["group"] != "oil" for i in oils): return None, "Choose three 5 L oil packs."
    if b.get("ghee") not in PRODUCTS or PRODUCTS[b["ghee"]]["group"] != "ghee": return None, "Choose a ghee."
    if b.get("honey") not in PRODUCTS or PRODUCTS[b["honey"]]["group"] != "honey": return None, "Choose a honey."
    sub, lines, adds = 0.0, [], []
    for k, i in enumerate(oils):
        v = PRODUCTS[i]["v"][1]; sub += v[1]; lines.append(f"{PRODUCTS[i]['n']} {v[0]} (month {k + 1})")
    gh, ho = PRODUCTS[b["ghee"]]["v"][0], PRODUCTS[b["honey"]]["v"][0]
    sub += gh[1] + ho[1]; lines += [f"{PRODUCTS[b['ghee']]['n']} {gh[0]}", f"{PRODUCTS[b['honey']]['n']} {ho[0]}"]
    for a in (b.get("addons") if isinstance(b.get("addons"), list) else [])[:30]:
        try: pid, vi, q = a.get("id"), int(a.get("v", 0)), int(a.get("q", 0))
        except (AttributeError, TypeError, ValueError): return None, "An add-on is invalid."
        p = PRODUCTS.get(pid)
        if not p or not (0 <= vi < len(p["v"])) or not (1 <= q <= 20): return None, "An add-on is invalid."
        if (db["catalog"].get("products", {}).get(pid) or {}).get("available") is False:
            return None, f"{p['n']} is currently unavailable."
        sub += p["v"][vi][1] * q; adds.append(f"{p['n']} {p['v'][vi][0]} ×{q}")
    pct, code = 0, ""
    if b.get("aff"):
        code = str(b["aff"]).upper(); aff = db["affiliates"].get(code)
        if not aff: return None, "That affiliate link is not valid."
        pct = aff["percent"]
    after, coupon = sub * (1 - pct / 100), 0.0
    if b.get("coupon"):
        if not user: return None, "Sign in to use your welcome coupon."
        if user["coupon"]["used"]: return None, "Your welcome coupon was already used."
        coupon = min(500, after)
    return {"lines": lines, "adds": adds, "subtotal": rnd(sub), "discountPct": pct, "coupon": rnd(coupon),
            "total": rnd(after - coupon), "aff": code}, ""


@app.post("/api/truefoods/quote")
@opt_user
def quote():
    p, er = price(body(), g.user)
    return (jsonify(error=er), 400) if er else jsonify(p)


@app.post("/api/truefoods/bookings")
@limit(20, 3600)
@opt_user
def book():
    b = body(); name = clean(b.get("name"), 100); phone = norm_ph(b.get("phone")); email = clean(b.get("email"), 120).lower()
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
        if g.user:
            if p["coupon"]: g.user["coupon"]["used"] = True
            if b.get("saveAddress"):
                a = {k: v for k, v in loc.items() if k != "serviceability"}; a["savedAt"] = now(); g.user["addr"] = a; saved = True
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
                msg=clean(b.get("msg"), 2000), link=clean(b.get("link"), 300), location=loc); save()
    return jsonify(ok=True, serviceability=loc["serviceability"] if loc else None), 201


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
@staff_auth("admin")
def overview():
    sv = {}
    for x in db["bookings"]:
        s = x["location"]["serviceability"]["status"]; sv[s] = sv.get(s, 0) + 1
    return jsonify(bookings=len(db["bookings"]), revenue=sum(x.get("amt", 0) for x in db["bookings"]),
                   enquiries=len(db["enquiries"]), accounts=len(db["users"]), serviceability=sv,
                   orders=len(db["orders"]), orderRevenue=sum(o.get("amt", 0) for o in db["orders"]))


@app.get("/api/admin/bookings")
@staff_auth("admin")
def bookings(): return jsonify(db["bookings"])


@app.patch("/api/admin/bookings/<bid>")
@staff_auth("admin")
def booking_status(bid):
    x = next((r for r in db["bookings"] if r["id"] == bid), None)
    if not x: return jsonify(error="Not found."), 404
    if body().get("status") not in ("New", "Confirmed", "Out for delivery", "Delivered", "Cancelled"):
        return jsonify(error="Invalid status."), 400
    with LOCK: x["status"] = body()["status"]; save()
    return jsonify(x)


@app.get("/api/admin/enquiries")
@staff_auth("admin")
def enquiries(): return jsonify(db["enquiries"])


@app.get("/api/admin/customers")
@staff_auth("admin")
def customers():
    return jsonify([{"email": e, "name": u["name"], "phone": u.get("phone", ""), "created": u.get("created"),
                     "couponUsed": u["coupon"]["used"], "google": bool(u.get("google"))} for e, u in db["users"].items()])


@app.get("/api/admin/affiliates")
@staff_auth("admin")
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


# ---------------------------------------------------------------- pincode serviceability (used by the booking form)
def pin_ok(pin):
    pin = str(pin or "").strip()
    if not re.fullmatch(r"[1-9]\d{5}", pin): return False
    p3 = int(pin[:3])
    for rule in db["service_pins"]:
        rule = str(rule).strip()
        if re.fullmatch(r"\d{6}", rule):
            if pin == rule: return True
        elif re.fullmatch(r"\d{3}(-\d{3})?", rule):
            a, _, z = rule.partition("-")
            if int(a) <= p3 <= int(z or a): return True
    return False


@app.get("/api/serviceability")
def serviceability_pin():
    pin = clean(request.args.get("pincode"), 6)
    return jsonify(pincode=pin, serviceable=pin_ok(pin))


@app.get("/api/admin/service-pins")
@staff_auth("admin")
def get_pins(): return jsonify(pins=db["service_pins"])


@app.put("/api/admin/service-pins")
@staff_auth("admin")
def set_pins():
    pins = body().get("pins")
    if not isinstance(pins, list) or not all(re.fullmatch(r"\d{6}|\d{3}(-\d{3})?", str(p).strip()) for p in pins):
        return jsonify(error="Use 6-digit PINs, 3-digit prefixes (500) or prefix ranges (500-509)."), 400
    with LOCK: db["service_pins"] = [str(p).strip() for p in pins]; save()
    return jsonify(pins=db["service_pins"])

@app.post("/api/admin/serviceability/pincode")
@staff_auth()
def admin_check_pincode():
    pin = str(body().get("pincode", "")).strip()
    if not re.fullmatch(r"[1-9]\d{5}", pin):
        return jsonify(error="Enter a valid 6-digit PIN code."), 400

    if not pin_ok(pin):
        return jsonify(status="not_serviceable",
                       error="This PIN code is not in the approved PIN-code list."), 422

    offices = [
        x for x in indiapins.matching(pin)
        if x.get("DeliveryStatus") == "Delivery"
    ]

    for office in offices:
        try:
            lat = float(office["Latitude"])
            lng = float(office["Longitude"])
        except (TypeError, ValueError, KeyError):
            continue

        if not math.isfinite(lat) or not math.isfinite(lng):
            continue

        result = check_service(lat, lng)
        if result.get("status") == "serviceable":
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

# ---------------------------------------------------------------- customer registration (mirror of the front-end form)
@app.post("/api/users/register")
@limit(10, 3600)
def users_register():
    b = body(); email = clean(b.get("email"), 120).lower(); name = clean(b.get("name"), 80)
    pw = str(b.get("password") or ""); phone = norm_ph(b.get("phone")) if b.get("phone") else ""
    if not name or not ok_email(email) or len(pw) < 6: return jsonify(error="Name, valid email and a 6+ character password are required."), 400
    with LOCK:
        if email in db["users"]: return jsonify(ok=True, existing=True)
        db["users"][email] = new_user(name, phone, hash=hash_pw(pw), business=clean(b.get("business"), 30))
        log_enq("Account created", name=name, email=email, phone=phone, msg="₹500 welcome coupon issued"); save()
    return jsonify(ok=True), 201


# ---------------------------------------------------------------- orders (basket bookings from the website)
STAGES = ("Booked", "Team call", "Delivery scheduled", "Delivered")


@app.post("/api/orders")
@opt_user
@limit(30, 3600)
def order_create():
    b = body(); oid = clean(b.get("id"), 20); name = clean(b.get("name"), 100); phone = norm_ph(b.get("phone")); pin = clean(b.get("pincode"), 6)
    if not re.fullmatch(r"TF\d{4,10}", oid): return jsonify(error="Invalid order id."), 400
    if not name or not phone: return jsonify(error="Name and a valid 10-digit mobile number are required."), 400
    if not re.fullmatch(r"[1-9]\d{5}", pin):
        return jsonify(error="A valid 6-digit PIN code is required."), 422
    try:
        lat, lng = float(b.get("lat")), float(b.get("lng"))
    except (TypeError, ValueError):
        return jsonify(error="A verified location is required."), 422
    if not (math.isfinite(lat) and math.isfinite(lng) and -90 <= lat <= 90 and -180 <= lng <= 180):
        return jsonify(error="Invalid location coordinates."), 422
    service_result = check_service(lat, lng)
    if service_result.get("status") != "serviceable":
        return jsonify(error="We are not serving this location yet.",
                       serviceability=service_result), 422
    try: amt = int(round(float(b.get("amt"))))
    except (TypeError, ValueError): return jsonify(error="Invalid amount."), 400
    if not 0 <= amt <= 1_000_000: return jsonify(error="Invalid amount."), 400
    code = clean(b.get("aff"), 20).upper()
    with LOCK:
        same = next((o for o in db["orders"] if o["id"] == oid), None)
        if same and same["phone"] == phone: return jsonify(ok=True, id=oid, duplicate=True)   # retry of the same order
        rid = oid if not same else f"{oid}-{secrets.token_hex(2)}"                           # id clash with another customer
        aff = db["affiliates"].get(code)
        rec = {"id": rid, "clientId": oid, "ts": int(time.time() * 1000), "t": now(), "type": "Basket booking", "stage": "Booked",
               "name": name, "phone": phone, "email": clean(b.get("email"), 120).lower(), "pincode": pin,
               "city": clean(b.get("city"), 80), "state": clean(b.get("state"), 60), "addr": clean(b.get("msg") or b.get("addr"), 400),
               "basket": clean(b.get("basket"), 800), "add": clean(b.get("add"), 400), "pay": clean(b.get("pay"), 40),
               "amt": amt, "aff": code if aff else "", "acct": g.email or ""}
        db["orders"].insert(0, rec)
        if aff: aff["bookings"] = aff.get("bookings", 0) + 1
        save()
    return jsonify(ok=True, id=rid), 201


@app.patch("/api/orders/<oid>/status")
@staff_auth()
def order_status(oid):
    st = body().get("status")
    if st not in ("Delivery scheduled", "Delivered"):
        return jsonify(error="Use the order confirmation action for the Team call stage."), 400
    with LOCK:
        o = next((x for x in db["orders"] if oid in (x.get("id"), x.get("clientId"))), None)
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



@app.get("/api/admin/orders")
@staff_auth("admin")
def admin_orders(): return jsonify(db["orders"])



@app.get("/api/my/orders")
@user_auth
def my_orders():
    email = g.email
    with LOCK:
        mine = [
            {k: o.get(k) for k in (
                "id", "clientId", "t", "name", "phone", "email",
                "addr", "city", "state", "pincode", "basket",
                "amt", "subtotal", "coupon", "couponCode", "add", "pay",
                "stage", "cancelled", "cancelReason", "serviceability"
            ) if k in o}
            for o in db["orders"]
            if o.get("acct") == email
            or (not o.get("acct") and (o.get("email") or "").lower() == email.lower())
        ]
    return jsonify(orders=mine)


@app.get("/api/admin/coupons")
@staff_auth("admin")
def coupons_list():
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
        return jsonify(error="Invalid coupon code."), 400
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


@app.get("/api/truefoods/serviceability/geojson")
def serviceability_geojson():
    return jsonify(db.get("serviceability", {
        "type": "FeatureCollection", "features": []
    }))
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
                "address": b.get("addr"), "city": b.get("city"),
                "state": b.get("state"), "pin": b.get("pincode"),
                "lat": b.get("lat"), "lng": b.get("lng"),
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
            "name": name, "phone": phone, "addr": loc["address"],
            "city": loc["city"], "state": loc["state"],
            "pincode": loc["pin"], "lat": loc["lat"], "lng": loc["lng"]
        }
        o.update(name=name, phone=phone, addr=loc["address"], city=loc["city"],
                 state=loc["state"], pincode=loc["pin"], lat=loc["lat"],
                 lng=loc["lng"], geo=loc["geo"], location=loc,
                 serviceability=loc["serviceability"])
        o.setdefault("locationHistory", []).append({
            "at": now(), "by": g.staff["u"], "previous": old, "updated": updated
        })
        o.setdefault("orderAudit", []).append({
            "action": "Customer contact and delivery location updated",
            "at": now(), "by": g.staff["u"], "previous": old, "updated": updated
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
    reason = clean(body().get("reason"), 300)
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
            "action": "Order cancelled", "reason": reason,
            "at": now(), "by": g.staff["u"]
        })
        save()
    return jsonify(ok=True, order=o)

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
