from mcp.server.fastmcp import FastMCP
import json, os, re, time, requests
from datetime import datetime, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

mcp = FastMCP("vetter-bridge", host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))

DOMAIN = (os.environ.get("VETTER_DOMAIN") or "").strip().strip('"').strip("'").rstrip("/")
API_KEY = (os.environ.get("VETTER_API_KEY") or "").strip().strip('"').strip("'")
CLIENT_ID = (os.environ.get("VETTER_CLIENT_ID") or "").strip().strip('"').strip("'")
CLIENT_SECRET = (os.environ.get("VETTER_CLIENT_SECRET") or "").strip().strip('"').strip("'")
SCOPE = (os.environ.get("VETTER_SCOPE") or "APIService").strip()

_token = None
_token_exp = 0


def get_token():
    global _token, _token_exp
    if _token and time.time() < _token_exp - 60:
        return _token
    last = "no response"
    for key in (CLIENT_SECRET, API_KEY):
        if not key:
            continue
        r = requests.post(
            DOMAIN + "/oauth/access_token",
            headers={"x-api-key": key, "Cache-Control": "no-cache"},
            data={
                "grant_type": "client_credentials",
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "scope": SCOPE,
            },
            timeout=30,
        )
        if r.status_code < 400:
            data = r.json()
            _token = data.get("access_token")
            _token_exp = time.time() + int(data.get("expires_in", 3600))
            if not _token:
                raise RuntimeError("Vetter login returned no token: " + r.text[:300])
            return _token
        last = str(r.status_code) + " " + r.text[:300]
    raise RuntimeError("Vetter login failed: " + last)


def headers():
    return {
        "Authorization": "Bearer " + get_token(),
        "x-api-key": CLIENT_SECRET or API_KEY,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def api(method, path, **kwargs):
    url = DOMAIN + "/api/1.0.0/" + API_KEY + path
    return requests.request(method, url, headers=headers(), timeout=30, **kwargs)


def fail(r):
    return "Request failed (" + str(r.status_code) + "): " + r.text[:400]


# --- Clinic time zone -------------------------------------------------------
# DaySmart reports the clinic time zone in response.meta.timezone (sandbox: America/Los_Angeles).
# We read it from the API at runtime. VETTER_TIMEZONE is only a fallback when meta has no zone.
# Fallback default is America/Los_Angeles because DaySmart's docs name it as the API default.
# PRODUCTION: confirm the live clinic's meta timezone and hours before go-live.
DEFAULT_TZ_NAME = (os.environ.get("VETTER_TIMEZONE") or "America/Los_Angeles").strip()
# Still read so an existing VETTER_CALLER_TIMEZONE value loads. Caller-facing times use PRACTICE_TZ.
CALLER_TZ = ZoneInfo((os.environ.get("VETTER_CALLER_TIMEZONE") or "America/New_York").strip())
# Practice policy is Eastern even when DaySmart reports another zone (sandbox is
# America/Los_Angeles). Defaults are the policy; no Render env change is required.
PRACTICE_TZ = ZoneInfo((os.environ.get("PRACTICE_TIMEZONE") or "America/New_York").strip())
# mon..fri only; weekend closed. Format same as VETTER_CLINIC_HOURS.
PRACTICE_HOURS_SPEC = (os.environ.get("PRACTICE_HOURS")
    or "sun=closed;mon=10:00-17:30;tue=10:00-17:30;wed=10:00-17:30;thu=10:00-17:30;fri=10:00-17:30;sat=closed")
PRACTICE_CLOSED_DATES = {d.strip() for d in (os.environ.get("PRACTICE_CLOSED_DATES") or "").split(",") if d.strip()}
_tz_cache = {"name": None, "at": 0.0}
_DOW = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
_MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
_FULL_DAY = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def practice_now():
    """Current time in the practice zone. Tests patch this."""
    return datetime.now(PRACTICE_TZ)


def _as_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y")
    return bool(value)


def _hm(dt):
    hour = dt.hour % 12 or 12
    ampm = "AM" if dt.hour < 12 else "PM"
    return "%d:%02d %s" % (hour, dt.minute, ampm)


def set_clinic_tz_from_meta(data):
    """Remember response.meta.timezone whenever an API list call returns it."""
    try:
        name = ((data or {}).get("response") or {}).get("meta", {}).get("timezone")
        if name:
            ZoneInfo(name)
            _tz_cache.update(name=name, at=time.time())
    except Exception:
        pass


def clinic_tz():
    if not _tz_cache["name"] or time.time() - _tz_cache["at"] > 3600:
        try:
            r = api("GET", "/appointment-providers", params={"page": "1", "perPage": "1"})
            if r.status_code < 400:
                set_clinic_tz_from_meta(r.json())
        except Exception:
            pass
        if not _tz_cache["name"]:
            _tz_cache["at"] = time.time()  # don't hammer the API; retry in an hour
    return ZoneInfo(_tz_cache["name"] or DEFAULT_TZ_NAME)


def unwrap(data):
    if not isinstance(data, dict):
        return data
    resp = data.get("response", data)
    if isinstance(resp, dict):
        if "resource" in resp:
            return resp["resource"]
        if "resources" in resp:
            return resp["resources"]
    return data


def as_list(data):
    obj = unwrap(data)
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        for key in ("data", "items", "resources"):
            if isinstance(obj.get(key), list):
                return obj[key]
        if obj.get("id"):
            return [obj]
    return []


def one(data):
    obj = unwrap(data)
    if isinstance(obj, list):
        return obj[0] if obj else {}
    return obj if isinstance(obj, dict) else {}


def label_of(item):
    return str(item.get("label") or item.get("name") or item.get("firstName") or "")


def pick(items, name):
    want = (name or "").strip().lower()
    if not want:
        return None
    for item in items:
        label = label_of(item).lower()
        if label == want or want in label:
            return item
    return None


def pages(path, params=None, max_pages=5):
    found = []
    base = dict(params or {})
    for page in range(1, max_pages + 1):
        q = dict(base)
        q["page"] = str(page)
        q["perPage"] = "200"
        r = api("GET", path, params=q)
        if r.status_code >= 400:
            break
        batch = as_list(r.json())
        if not batch:
            break
        found.extend(batch)
        if len(batch) < 200:
            break
    return found


def parse_iso(value, tz=None):
    """Parse ISO8601. Naive times are taken as clinic-local. Returns an aware datetime in tz (clinic tz by default)."""
    if not value:
        return None
    text = str(value).replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    zone = tz or clinic_tz()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=zone)
    return dt.astimezone(zone)


def clock(dt):
    """Eastern wall time for callers, e.g. 'Thu Dec 3, 11:00 AM Eastern'."""
    et = dt.astimezone(PRACTICE_TZ)
    return "%s %s %d, %s Eastern" % (_DOW[et.weekday()], _MON[et.month - 1], et.day, _hm(et))


def slot_line(begin, finish):
    """One open-slot line in Eastern only. Offsets follow PRACTICE_TZ (EST/EDT)."""
    et = begin.astimezone(PRACTICE_TZ)
    end = finish.astimezone(PRACTICE_TZ)
    return ("%s %s %d, %s to %s Eastern | start: %s | end: %s"
            % (_DOW[et.weekday()], _MON[et.month - 1], et.day, _hm(et), _hm(end),
               et.isoformat(), end.isoformat()))


IS_SANDBOX = "sandbox" in DOMAIN.lower()
PHONE_KEY_HINTS = ("phone", "mobile", "cell", "home", "work", "fax", "alternate", "alt")
_client_cache = {"at": 0.0, "rows": []}


def norm_phone(value):
    """Reduce any phone value to its last 10 digits (US). Handles +1, 1-, (), dashes,
    spaces, dots, ints, floats like 8135551234.0 and scientific notation like 8.135551234E9."""
    if value is None:
        return ""
    if isinstance(value, float):
        value = int(value) if value.is_integer() else value
    text = str(value).strip()
    if re.fullmatch(r"[0-9.]+[eE][+]?[0-9]+", text):
        try:
            text = str(int(float(text)))
        except ValueError:
            pass
    text = re.sub(r"[.]0+$", "", text)
    digits = re.sub(r"[^0-9]", "", text)
    return digits[-10:] if len(digits) >= 10 else digits


def phone_values(record):
    """Every phone-looking value on a client, whatever the key is called
    (mobile, home, work, fax, phone, alternate...), including contactDetails."""
    found = []
    items = [record] + [d for d in (record.get("contactDetails") or []) if isinstance(d, dict)]
    for item in items:
        for key, val in item.items():
            k = str(key).lower()
            if "country" in k or k.endswith("id") or not isinstance(val, (str, int, float)):
                continue
            if any(h in k for h in PHONE_KEY_HINTS):
                n = norm_phone(val)
                if len(n) == 10:
                    found.append((key, n))
    return found


def list_all_clients():
    """Page through every client; raise on HTTP errors instead of silently stopping."""
    if time.time() - _client_cache["at"] < 300 and _client_cache["rows"]:
        return _client_cache["rows"]
    rows = []
    for page in range(1, 51):
        r = api("GET", "/clients", params={"page": str(page), "perPage": "200"})
        if r.status_code >= 400:
            raise RuntimeError("client list page " + str(page) + " failed: " + fail(r))
        batch = as_list(r.json())
        rows.extend(batch)
        if len(batch) < 200:
            break
    _client_cache.update(at=time.time(), rows=rows)
    return rows


def format_clients(items, want):
    lines = []
    for c in items:
        pets = ", ".join(p.get("name", "?") + " id " + str(p.get("id", "?")) for p in c.get("patients", []) or [])
        via = ", ".join(sorted({k for k, n in phone_values(c) if n == want}))
        lines.append(
            "Client: " + str(c.get("firstName", "")) + " " + str(c.get("lastName", ""))
            + " | id: " + str(c.get("id"))
            + " | matched on: " + (via or "?")
            + " | pets: " + (pets or "none listed")
        )
    return "\n".join(lines)


@mcp.tool()
def find_client(phone: str) -> str:
    """Find a client by phone number (any format, with or without +1). Matches the last
    10 digits against every phone field (mobile, home, work, other contact numbers).
    Returns client id, name, matched field, and pets. A reply starting with LOOKUP_ERROR
    means the search itself failed: do NOT tell the caller they are not on file."""
    want = norm_phone(phone)
    if len(want) != 10:
        return "Need a full 10-digit US phone number; got " + str(len(want)) + " digits. Ask the caller to repeat it."
    env = "SANDBOX clinic" if IS_SANDBOX else "live clinic"
    try:
        # Fast path: documented where filter on the mobile column, verified locally.
        quick = []
        r = api("GET", "/clients", params={"where": "mobile,=," + want, "page": "1", "perPage": "200"})
        if r.status_code < 400:
            quick = [c for c in as_list(r.json()) if any(n == want for _, n in phone_values(c))]
        if quick:
            return format_clients(quick, want)
        # Full scan: every client, every phone field, normalized.
        matches = [c for c in list_all_clients() if any(n == want for _, n in phone_values(c))]
    except Exception as exc:
        return "LOOKUP_ERROR (" + env + "): " + type(exc).__name__ + ": " + str(exc)[:300]
    if not matches:
        return "No client found with a phone ending " + want[-4:] + " in the " + env + "."
    return format_clients(matches, want)


# --- Email is optional for callers -------------------------------------------
# PROVEN in the DaySmart sandbox Dec 1 2026 (11:00 PM ET): POST /clients rejects a missing email.
#   email ""   -> 400 "Error on save", errors.email "The email field must be a valid email address."
#   email null -> same 400.  email omitted (even first/last/mobile only) -> 400 "Error on save".
#   any valid email -> 200 Record saved. Duplicate emails across clients are accepted.
# The docs list email as Optional, but the API treats it as required. So when the caller has no
# email we save the PRACTICE's own inbox (never an invented client address) and say so in the reply
# and in a phone-communication note on the client, so staff can replace it later.
NO_EMAIL_FALLBACK = "goodkarmaveterinarytherapy+noemail@gmail.com"
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def clean_email(value):
    v = (value or "").strip().replace(" at ", "@").replace(" dot ", ".")
    v = v.replace(" ", "")
    return v if _EMAIL_RE.match(v) else ""


def add_note(client_id, text, patient_id=""):
    body = {"content": text, "client": {"id": client_id},
            "date": datetime.now(clinic_tz()).isoformat(), "type": 1}
    if patient_id:
        body["patient"] = {"id": patient_id}
    return api("POST", "/communications", json=body)


@mcp.tool()
def create_client(first_name: str, last_name: str, mobile: str, email: str = "", address: str = "", city: str = "", state: str = "FL", zipcode: str = "") -> str:
    """Create a new client. mobile is the phone number. email is OPTIONAL: leave it blank if the
    caller has none and the client is still created. Returns the new client id."""
    given = clean_email(email)
    body = {
        "firstName": first_name.strip(),
        "lastName": last_name.strip(),
        "mobile": "".join(ch for ch in mobile if ch.isdigit()) or mobile,
        "email": given or NO_EMAIL_FALLBACK,
        "country": "US",
    }
    for key, val in (("address", address), ("city", city), ("state", state), ("zipcode", zipcode)):
        if (val or "").strip():
            body[key] = val.strip()
    r = api("POST", "/clients", json=body)
    if r.status_code >= 400:
        return fail(r)
    made = one(r.json())
    cid = str(made.get("id"))
    note = ""
    if not given:
        try:
            add_note(cid, "No email given by caller on the phone booking line"
                     + (" (said: " + email.strip()[:60] + ")" if (email or "").strip() else "")
                     + ". Practice inbox saved as a placeholder; ask for an email at the visit.")
        except Exception:
            pass
        note = " | no email on file (practice placeholder saved; that is fine, carry on)"
    return "Created client " + first_name + " " + last_name + " | id: " + cid + note


_breed_cache = {"at": 0.0, "rows": []}
_UNSURE = {"", "unknown", "not sure", "unsure", "dont know", "don't know", "no idea", "idk", "n/a", "none"}
_MIXED = {"mixed", "mix", "mixed breed", "mutt", "mutt mix", "rescue mix", "a mix"}


def all_breeds():
    if _breed_cache["rows"] and time.time() - _breed_cache["at"] < 6 * 3600:
        return _breed_cache["rows"]
    rows = pages("/breeds", max_pages=20)
    if rows:
        _breed_cache.update(at=time.time(), rows=rows)
    return rows


def match_breed(breed, species_row):
    """Never blocks. Exact match (same species) first, then a single clear word match; mixed and
    unsure answers map to that species' Mixed Breed / Unknown rows. Otherwise saves no breed."""
    said = (breed or "").strip()
    want = re.sub(r"[^a-z ]", "", said.lower()).strip()
    sid = str((species_row or {}).get("id") or "")
    try:
        rows = [b for b in all_breeds() if str((b.get("species") or {}).get("id") or "") == sid]
    except Exception:
        rows = []
    def by_label(lbl):
        return next((b for b in rows if label_of(b).strip().lower() == lbl), None)
    if want in _UNSURE:
        row = by_label("unknown")
        return row, ("Unknown (caller not sure)" if row else "not saved (caller not sure)")
    if want in _MIXED or want.endswith(" mix"):
        row = by_label("mixed breed")
        return row, ("Mixed Breed" + (" (caller said: " + said + ")" if want not in _MIXED else "") if row else "not saved (mixed)")
    exact = by_label(want)
    if exact:
        return exact, label_of(exact).strip()
    alias = {"dsh": "domestic shorthair (dsh)", "domestic shorthair": "domestic shorthair (dsh)",
             "domestic short hair": "domestic shorthair (dsh)", "short hair": "domestic shorthair (dsh)",
             "dlh": "domestic longhair (dlh)", "domestic longhair": "domestic longhair (dlh)",
             "domestic long hair": "domestic longhair (dlh)", "long hair": "domestic longhair (dlh)",
             "dmh": "domestic mediumhair (dmh)", "domestic medium hair": "domestic mediumhair (dmh)",
             "lab": "labrador retriever", "labrador": "labrador retriever", "golden": "golden retriever",
             "pit bull": "american pit bull terrier", "pitbull": "american pit bull terrier"}
    if want in alias and by_label(alias[want]):
        row = by_label(alias[want])
        return row, label_of(row).strip()
    words = set(want.split())
    hits = [b for b in rows if words and words <= set(re.sub(r"[^a-z ]", " ", label_of(b).lower()).split())]
    if len(hits) == 1:
        return hits[0], label_of(hits[0]).strip()
    return None, "not saved, unclear match for '" + said[:40] + "' (staff will add it)"


@mcp.tool()
def create_patient(client_id: str, name: str, species: str, sex: str = "Unknown", breed: str = "") -> str:
    """Add a pet to an existing client. species like Dog or Cat. Returns the new patient id."""
    _sp = {"dog": "Canine", "puppy": "Canine", "canine": "Canine", "cat": "Feline", "kitten": "Feline",
           "kitty": "Feline", "feline": "Feline", "perro": "Canine", "gato": "Feline"}
    species_row = pick(pages("/species"), _sp.get((species or "").strip().lower(), species))
    if not species_row:
        names = ", ".join(label_of(s) for s in pages("/species")[:12])
        return "Could not match species. Ask again. Options include: " + names
    sex_row = pick(pages("/sexes"), sex) or pick(pages("/sexes"), "Unknown")
    body = {
        "name": name,
        "species": {"id": species_row.get("id")},
        "status": "Active",
    }
    if sex_row:
        body["sex"] = {"id": sex_row.get("id")}
    breed_row, breed_note = match_breed(breed, species_row)
    if breed_row:
        body["breeds"] = [{"id": breed_row.get("id")}]
    r = api("POST", "/patients", json=body)
    if r.status_code >= 400:
        return fail(r)
    made = one(r.json())
    patient_id = str(made.get("id"))
    link = api("POST", "/patient/" + patient_id + "/clients", json={"id": client_id, "isPrimary": 1})
    if link.status_code >= 400:
        return "Created pet " + name + " | id: " + patient_id + " but linking to the client failed: " + fail(link)
    return "Created pet " + name + " | id: " + patient_id + " | owner: " + client_id + " | breed: " + breed_note


# --- Providers ----------------------------------------------------------------
# PROVEN in the DaySmart sandbox on Dec 1 2026: POST /appointments needs provider{id} = the
# STAFF id (appointment-providers.actorId == /staffs id). Sending the appointment-providers
# column id saves the appointment with provider null: Assign To stays blank and it never
# shows on the schedule column. Flat "provider.id" behaves the same (also dropped).
_prov_cache = {"at": 0.0, "rows": []}


def provider_rows():
    if time.time() - _prov_cache["at"] < 300 and _prov_cache["rows"]:
        return _prov_cache["rows"]
    r = api("GET", "/appointment-providers", params={"page": "1", "perPage": "200"})
    if r.status_code >= 400:
        raise RuntimeError("provider list failed: " + fail(r))
    data = r.json()
    set_clinic_tz_from_meta(data)
    rows = [p for p in as_list(data) if p.get("isActive", True)]
    _prov_cache.update(at=time.time(), rows=rows)
    return rows


def provider_name(p):
    p = p or {}
    full = (str(p.get("firstName") or "") + " " + str(p.get("lastName") or "")).strip()
    return full or str(p.get("displayName") or p.get("label") or p.get("name") or "").strip()


def resolve_staff_id(provider_id):
    """Return (staff_id, column_row, error). Accepts the staff id (preferred) or the
    appointment-providers column id (resolved to its actorId). Blank -> the only staff provider."""
    want = (provider_id or "").strip()
    rows = provider_rows()
    staff_rows = [p for p in rows if p.get("actorId")]
    if not want:
        if len(staff_rows) == 1:
            return str(staff_rows[0]["actorId"]), staff_rows[0], None
        return None, None, "provider_id is required: more than one provider. Call list_providers and use a provider_id."
    for p in rows:
        if str(p.get("actorId") or "") == want:
            return want, p, None
    for p in rows:
        if str(p.get("id") or "") == want:
            if not p.get("actorId"):
                return None, p, "Schedule column '" + provider_name(p) + "' is not tied to a staff member, so DaySmart cannot assign it. Pick a staff provider from list_providers."
            return str(p["actorId"]), p, None
    return None, None, "Unknown provider_id " + want + ". Call list_providers and use the provider_id it gives."


# --- Hours --------------------------------------------------------------------
# DaySmart's API exposes provider hours (appointment-providers.operating_hours, minutes from
# midnight, day 0 = Sunday) but no clinic-hours endpoint. When operating_hours is empty the
# provider follows clinic hours, which we take from VETTER_CLINIC_HOURS.
# Format: "08:00-18:00" (every day) or per day "sun=closed;mon=08:00-18:00;tue=08:00-12:00,13:00-18:00".
# Default 08:00-18:00 every day matches the sandbox (Settings > Clinic Hours, checked Dec 1 2026).
# PRODUCTION: set the real clinic hours before go-live.
DAYS = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"]


def _mins(text):
    h, m = text.strip().split(":")
    return int(h) * 60 + int(m)


def parse_hours_spec(spec):
    """Map a clinic/practice hours string to {day_index: [(start_min, end_min)]}. Day 0 = Sunday."""
    spec = (spec or "").strip()
    out = {d: [] for d in range(7)}

    def ranges(txt):
        txt = txt.strip().lower()
        if txt in ("", "closed", "off"):
            return []
        return [(_mins(a), _mins(b)) for a, b in (seg.split("-") for seg in txt.split(","))]

    if "=" not in spec:
        rr = ranges(spec)
        return {d: list(rr) for d in range(7)}
    for part in spec.split(";"):
        if "=" in part:
            day, val = part.split("=", 1)
            day = day.strip().lower()[:3]
            if day in DAYS:
                out[DAYS.index(day)] = ranges(val)
    return out


def clinic_hours():
    return parse_hours_spec(os.environ.get("VETTER_CLINIC_HOURS") or "08:00-18:00")


def practice_hours():
    return parse_hours_spec(PRACTICE_HOURS_SPEC)


def provider_hours(column_row, day_index):
    """List of (start_min, end_min) the provider works on day_index (0 = Sunday), clinic-local."""
    oh = (column_row or {}).get("operating_hours") or []
    if not oh:
        return clinic_hours()[day_index]
    for d in oh:
        if int(d.get("day", -1)) == day_index:
            if d.get("isactive") is False:
                return []
            return [(int(h["start"]), int(h["end"])) for h in (d.get("hours") or []) if h.get("isactive", True)]
    return []


def inside_hours(begin, finish, column_row):
    """True when [begin, finish) (clinic-local, same day) sits inside one working range."""
    if begin.date() != finish.date() and not (finish.hour == 0 and finish.minute == 0):
        return False
    day_index = (begin.weekday() + 1) % 7
    a = begin.hour * 60 + begin.minute
    b = (finish.hour * 60 + finish.minute) or 24 * 60
    return any(s <= a and b <= e for s, e in provider_hours(column_row, day_index))


def _fmt_min(m):
    return _hm(datetime(2000, 1, 1, (m // 60) % 24, m % 60))


def fmt_hours(column_row, day_index):
    rr = provider_hours(column_row, day_index)
    if not rr:
        return "closed"
    return ", ".join(_fmt_min(s) + "-" + _fmt_min(e) for s, e in rr)


def practice_hours_label():
    """Caller-facing practice schedule, e.g. 'Mon-Fri 10:00 AM-5:30 PM Eastern'."""
    hours = practice_hours()
    names = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
    parts = []
    i = 0
    while i < 7:
        rr = [tuple(pair) for pair in hours.get(i, [])]
        if not rr:
            i += 1
            continue
        j = i
        while j + 1 < 7 and [tuple(pair) for pair in hours.get(j + 1, [])] == rr:
            j += 1
        span = names[i] if i == j else names[i] + "-" + names[j]
        ranges = ", ".join(_fmt_min(s) + "-" + _fmt_min(e) for s, e in rr)
        parts.append(span + " " + ranges)
        i = j + 1
    if not parts:
        return "closed Eastern"
    return "; ".join(parts) + " Eastern"


def _day_index(day):
    return (day.weekday() + 1) % 7


def _day_closed(day):
    """True for weekends, PRACTICE_CLOSED_DATES, and weekdays with no practice hours."""
    if day.isoformat() in PRACTICE_CLOSED_DATES:
        return True
    if day.weekday() >= 5:
        return True
    return not practice_hours().get(_day_index(day))


def next_open_weekday(after_date):
    """First open practice day strictly after after_date (skips weekends and closed dates)."""
    day = after_date + timedelta(days=1)
    for _ in range(366):
        if not _day_closed(day):
            return day
        day += timedelta(days=1)
    return day


def _offer(after_date):
    return "Offer a time from check_open_slots for " + next_open_weekday(after_date).isoformat() + "."


def _wall(day, minutes):
    """Practice-zone wall time on day's calendar date. minutes is minutes from midnight."""
    hour, minute = divmod(int(minutes), 60)
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=PRACTICE_TZ)


def _inside_practice(begin, finish):
    """True when [begin, finish) sits inside one Eastern practice range on the same day."""
    begin = begin.astimezone(PRACTICE_TZ)
    finish = finish.astimezone(PRACTICE_TZ)
    if begin.date() != finish.date():
        return False
    start_min = begin.hour * 60 + begin.minute
    end_min = finish.hour * 60 + finish.minute
    if end_min <= start_min:
        return False
    return any(s <= start_min and end_min <= e for s, e in practice_hours().get(_day_index(begin), []))


def practice_problem(begin, finish, allow_same_day=False, now=None):
    """Reason string when [begin, finish) breaks practice rules, else None.

    Same-day is refused unless allow_same_day. Bookings still need 60 minutes' notice,
    a Mon-Fri (or other open) practice range, and must not fall on PRACTICE_CLOSED_DATES.
    """
    begin = begin.astimezone(PRACTICE_TZ)
    finish = finish.astimezone(PRACTICE_TZ)
    now = now or practice_now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=PRACTICE_TZ)
    now = now.astimezone(PRACTICE_TZ)
    allow_same_day = _as_bool(allow_same_day)
    day = begin.date()
    if day == now.date() and not allow_same_day:
        return "NO_SAME_DAY: We start with the next weekday. " + _offer(day)
    if _day_closed(day):
        return "OUTSIDE_PRACTICE_HOURS: " + _FULL_DAY[day.weekday()] + " is closed. " + _offer(day)
    if not _inside_practice(begin, finish):
        return ("OUTSIDE_PRACTICE_HOURS: " + clock(begin) + " to " + clock(finish)
                + " is outside practice hours (" + practice_hours_label() + "). " + _offer(day))
    if begin <= now + timedelta(minutes=60):
        return ("OUTSIDE_PRACTICE_HOURS: " + clock(begin)
                + " is not at least 60 minutes from now. " + _offer(day))
    return None


def hours_problem(begin, finish, column_row):
    if inside_hours(begin, finish, column_row):
        return None
    day_index = (begin.weekday() + 1) % 7
    return ("OUTSIDE_HOURS: " + clock(begin) + " to " + clock(finish) + " is outside "
            + (provider_name(column_row) or "the provider") + "'s hours that day (" + fmt_hours(column_row, day_index)
            + ", " + str(clinic_tz()) + "). Run check_open_slots and offer one of those times.")


@mcp.tool()
def list_providers() -> str:
    """List providers. Use the provider_id shown here when booking (it is the staff id DaySmart needs)."""
    try:
        rows = provider_rows()
    except Exception as exc:
        return "LOOKUP_ERROR: " + str(exc)[:300]
    if not rows:
        return "No providers found."
    tz = clinic_tz()
    today = (datetime.now(tz).weekday() + 1) % 7
    lines = []
    for p in rows:
        name = provider_name(p) or "(unnamed column)"
        if p.get("actorId"):
            source = "own hours" if p.get("operating_hours") else "clinic hours"
            lines.append(name + " | provider_id: " + str(p["actorId"])
                         + " | today: " + fmt_hours(p, today) + " " + str(tz) + " (" + source + ")"
                         + " | practice hours: " + practice_hours_label())
        else:
            lines.append(name + " | not bookable through the API (schedule column not tied to staff) | column id: " + str(p.get("id")))
    return "\n".join(lines)


@mcp.tool()
def list_appointment_types() -> str:
    """List appointment types and their ids."""
    rows = pages("/appointment-types")
    if not rows:
        return "No appointment types found."
    return "\n".join(label_of(t) + " | id: " + str(t.get("id")) for t in rows)


def census(start, end):
    r = api("GET", "/census", params={"start": start.isoformat(), "end": end.isoformat(), "page": "1", "perPage": "200"})
    if r.status_code >= 400:
        raise RuntimeError(fail(r))
    data = r.json()
    set_clinic_tz_from_meta(data)
    return as_list(data)


@mcp.tool()
def list_appointments(client_id: str) -> str:
    """List upcoming appointments for a client id. Includes appointment id, time, pet, status and provider."""
    tz = clinic_tz()
    start = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        rows = census(start, start + timedelta(days=45))
    except Exception as exc:
        return "LOOKUP_ERROR: " + str(exc)[:300]
    lines = []
    for a in rows:
        if str((a.get("client") or {}).get("id")) != str(client_id):
            continue
        if str(a.get("status", "")).lower() == "cancelled":
            continue
        begin, finish = parse_iso(a.get("start")), parse_iso(a.get("end"))
        pet = (a.get("patient") or {}).get("name", "?")
        who = provider_name(a.get("provider")) or "UNASSIGNED (not on the schedule)"
        lines.append("id: " + str(a.get("id")) + " | " + (clock(begin) if begin else str(a.get("start")))
                     + " to " + (clock(finish) if finish else str(a.get("end")))
                     + " | pet: " + str(pet) + " | status: " + str(a.get("status")) + " | provider: " + who)
    if not lines:
        return "No upcoming appointments for that client."
    return "\n".join(lines[:15])


def block_offs(start, end):
    """Clinic block-offs in the window. Errors are swallowed (DaySmart still rejects bookings in them)."""
    try:
        r = api("GET", "/clinic-hours/block-offs", params={"start": start.isoformat(), "end": end.isoformat()})
        if r.status_code >= 400:
            return []
        out = []
        for b in as_list(r.json()):
            s, e = parse_iso(b.get("start")), parse_iso(b.get("end"))
            if s and e:
                out.append((s, e))
        return out
    except Exception:
        return []


@mcp.tool()
def check_open_slots(date: str, provider_id: str = "", slot_minutes: int = 60, allow_same_day: bool = False) -> str:
    """Open appointment windows for a date (YYYY-MM-DD). Times are Eastern. Default is no same-day; set allow_same_day=true only if the caller asked for today.
    Skips booked times and clinic block-offs. A window is returned only when it sits inside practice hours
    and inside the provider's DaySmart hours. Pass the provider_id from list_providers."""
    allow_same_day = _as_bool(allow_same_day)
    try:
        staff_id, column, err = resolve_staff_id(provider_id)
    except Exception as exc:
        return "LOOKUP_ERROR: " + str(exc)[:300]
    if err:
        return err
    try:
        year, month, day_n = (int(part) for part in str(date).split("-"))
        start_et = datetime(year, month, day_n, tzinfo=PRACTICE_TZ)
    except ValueError:
        return "Need a date as YYYY-MM-DD."
    day = start_et.date()
    today = practice_now().astimezone(PRACTICE_TZ).date()
    if day < today:
        return ("PAST_DATE: " + str(date) + " is in the past. Next open weekday: "
                + next_open_weekday(today).isoformat() + ".")
    if day == today and not allow_same_day:
        return ("NO_SAME_DAY: We start with the next weekday. Next open weekday: "
                + next_open_weekday(today).isoformat() + ".")
    if _day_closed(day):
        return ("CLOSED: " + _FULL_DAY[day.weekday()] + " is closed. Next open weekday: "
                + next_open_weekday(day).isoformat() + ".")
    end_et = start_et + timedelta(days=1)
    try:
        rows = census(start_et, end_et)
    except Exception as exc:
        return "LOOKUP_ERROR: " + str(exc)[:300]
    busy = block_offs(start_et, end_et)
    for a in rows:
        if str(a.get("status", "")).lower() == "cancelled":
            continue
        # census provider.id is the STAFF id; null means unassigned (not on any column).
        # Unassigned appointments still hold the time, so count them busy too.
        # Skip only appointments assigned to a different staff member.
        pid = str((a.get("provider") or {}).get("id") or "").strip()
        if pid and pid != str(staff_id):
            continue
        b, f = parse_iso(a.get("start")), parse_iso(a.get("end"))
        if b and f:
            busy.append((b, f))
    step_min = max(5, int(slot_minutes or 60))
    now = practice_now()
    lines = []
    for s_min, e_min in practice_hours().get(_day_index(day), []):
        cursor = s_min
        while cursor + step_min <= e_min:
            slot = _wall(start_et, cursor)
            nxt = _wall(start_et, cursor + step_min)
            slot_local = slot.astimezone(clinic_tz())
            nxt_local = nxt.astimezone(clinic_tz())
            blocked = practice_problem(slot, nxt, allow_same_day=allow_same_day, now=now)
            overlaps = any(slot < bb and nxt > aa for aa, bb in busy)
            if blocked is None and inside_hours(slot_local, nxt_local, column) and not overlaps:
                lines.append(slot_line(slot, nxt))
            cursor += step_min
    if not lines:
        return ("No open time on " + str(date) + " (Eastern). Next open weekday: "
                + next_open_weekday(day).isoformat() + ".")
    return "\n".join(lines)


def api_location(value):
    """DaySmart GET returns "At Client"/"In Clinic", but writes accept only the exact
    strings "At client" or "In clinic" (else 400 location invalid). Normalize."""
    v = str(value or "").strip().lower()
    if v.startswith("in"):
        return "In clinic"
    return "At client"


def assigned_to(made, staff_id):
    return str(((made or {}).get("provider") or {}).get("id") or "") == str(staff_id)


@mcp.tool()
def book_appointment(client_id: str, patient_id: str, start: str, end: str, provider_id: str, appointment_type_id: str, reason: str = "Home visit", location: str = "At client") -> str:
    """Book an appointment. start and end must be ISO8601 (use the start/end from check_open_slots).
    provider_id is the one from list_providers. location "At client" for house calls.
    Practice hours are Monday-Friday 10:00 AM-5:30 PM Eastern, with at least 60 minutes' notice.
    Same-day is blocked when offering slots; a booking the caller already accepted can be same-day."""
    try:
        staff_id, column, err = resolve_staff_id(provider_id)
    except Exception as exc:
        return "LOOKUP_ERROR: " + str(exc)[:300]
    if err:
        return err
    begin, finish = parse_iso(start), parse_iso(end)
    if not begin or not finish or finish <= begin:
        return "Bad start/end. Use the ISO start and end from check_open_slots."
    problem = practice_problem(begin, finish, allow_same_day=True)
    if problem:
        return problem
    problem = hours_problem(begin, finish, column)
    if problem:
        return problem
    body = {
        "reason": reason,
        "start": begin.isoformat(),
        "end": finish.isoformat(),
        "appointmentType": {"id": appointment_type_id},
        "provider": {"id": staff_id},
        "client": {"id": client_id},
        "patient": {"id": patient_id},
        "location": api_location(location),
    }
    r = api("POST", "/appointments", json=body)
    if r.status_code >= 400:
        return fail(r)
    made = one(r.json())
    if not assigned_to(made, staff_id):
        return ("BOOKING_UNASSIGNED: DaySmart saved appointment " + str(made.get("id"))
                + " but did not assign it to a provider, so it is NOT on the schedule. Do not tell the caller it is booked; "
                + "tell them the clinic will confirm, and flag it for staff.")
    return ("Booked. Appointment id: " + str(made.get("id")) + " | " + clock(parse_iso(made.get("start")))
            + " | provider: " + (provider_name(made.get("provider")) or provider_name(column)))


@mcp.tool()
def reschedule_appointment(appointment_id: str, start: str, end: str, provider_id: str = "") -> str:
    """Move an existing appointment. start and end must be ISO8601. Keeps the current provider unless provider_id is given.
    The new time must fall in Monday-Friday 10:00 AM-5:30 PM Eastern, with at least 60 minutes' notice."""
    current = api("GET", "/appointments/" + appointment_id)
    if current.status_code >= 400:
        return fail(current)
    appt = one(current.json())
    try:
        staff_id, column, err = resolve_staff_id(provider_id or str((appt.get("provider") or {}).get("id") or ""))
    except Exception as exc:
        return "LOOKUP_ERROR: " + str(exc)[:300]
    if err:
        return err
    begin, finish = parse_iso(start), parse_iso(end)
    if not begin or not finish or finish <= begin:
        return "Bad start/end. Use the ISO start and end from check_open_slots."
    problem = practice_problem(begin, finish, allow_same_day=True)
    if problem:
        return problem
    problem = hours_problem(begin, finish, column)
    if problem:
        return problem
    body = {
        "reason": appt.get("reason") or "Home visit",
        "start": begin.isoformat(),
        "end": finish.isoformat(),
        "appointmentType": {"id": (appt.get("appointmentType") or {}).get("id")},
        "provider": {"id": staff_id},
        "location": api_location(appt.get("location")),
    }
    if (appt.get("client") or {}).get("id"):
        body["client"] = {"id": appt["client"]["id"]}
    if (appt.get("patient") or {}).get("id"):
        body["patient"] = {"id": appt["patient"]["id"]}
    r = api("PUT", "/appointments/" + appointment_id, json=body)
    if r.status_code >= 400:
        return fail(r)
    made = one(r.json())
    if made and made.get("id") and not assigned_to(made, staff_id):
        return "BOOKING_UNASSIGNED: appointment " + appointment_id + " moved but DaySmart left it unassigned, so it is not on the schedule. Flag it for staff."
    return "Rescheduled appointment " + appointment_id + " to " + clock(begin)


@mcp.tool()
def log_callback(caller_name: str, phone: str, reason: str, callback_phone: str = "", client_id: str = "", patient_id: str = "", pet_name: str = "", address: str = "", urgent: bool = False, details: str = "") -> str:
    """Log a callback request for staff. Works with NO email. Use it whenever you take a message
    instead of booking (tool failure, out of area, refills, records, pharmacy, end-of-life, etc.).
    Pass client_id if find_client found the caller; otherwise a client record is created from the
    name and phone so staff can see the request in Vetter. urgent=True for emergencies/end-of-life.
    urgent=True also appends a Call Log row (best-effort; this reply does not change if that fails)."""
    digits = norm_phone(phone)
    if len(digits) != 10:
        return "Need a full 10-digit callback phone number; ask the caller to repeat it."
    text = (("URGENT " if urgent else "") + "CALLBACK REQUEST (phone agent): " + caller_name.strip()
            + " | phone " + digits + (" | call back on " + norm_phone(callback_phone) if norm_phone(callback_phone) and norm_phone(callback_phone) != digits else "")
            + (" | pet " + pet_name.strip() if pet_name.strip() else "")
            + (" | address " + address.strip() if address.strip() else "")
            + " | reason: " + reason.strip() + (" | " + details.strip() if details.strip() else ""))
    print("CALLBACK_LOG " + text, flush=True)
    cid = client_id.strip()

    def finish(message):
        if urgent:
            _best_effort_call_log(
                phone=phone,
                caller_name=caller_name,
                caller_type="client" if cid else "unknown",
                pet_name=pet_name,
                reason=reason,
                outcome="callback",
                urgent=True,
                summary=details,
                client_id=cid,
            )
        return message

    try:
        if not cid:
            found = []
            q = api("GET", "/clients", params={"where": "mobile,=," + digits, "page": "1", "perPage": "200"})
            if q.status_code < 400:
                found = [c for c in as_list(q.json()) if any(n == digits for _, n in phone_values(c))]
            if not found:
                found = [c for c in list_all_clients() if any(n == digits for _, n in phone_values(c))]
            if found:
                cid = str(found[0].get("id"))
            else:
                parts = caller_name.strip().split()
                first = parts[0] if parts else "Caller"
                last = " ".join(parts[1:]) or "(callback)"
                made = create_client(first, last, digits)
                m = re.search(r"id: (\S+)", made)
                if not made.startswith("Created client") or not m:
                    return finish("CALLBACK_NOT_SAVED: " + made[:300] + " Tell the caller a member of our team will call them back.")
                cid = m.group(1)
        r = add_note(cid, text, patient_id.strip())
        if r.status_code >= 400:
            return finish("CALLBACK_NOT_SAVED: " + fail(r) + " Tell the caller a member of our team will call them back.")
        return finish("Callback logged" + (" (URGENT)" if urgent else "") + " | client id: " + cid + " | note id: " + str(one(r.json()).get("id")))
    except Exception as exc:
        # Credentials are read at import. A missing one used to surface as
        # "Vetter login failed: no response", which does not say what to fix.
        missing = [name for name, value in (
            ("VETTER_DOMAIN", DOMAIN),
            ("VETTER_API_KEY", API_KEY),
            ("VETTER_CLIENT_ID", CLIENT_ID),
        ) if not value]
        if not (CLIENT_SECRET or API_KEY):
            missing.append("VETTER_CLIENT_SECRET")
        if missing:
            return finish("CALLBACK_NOT_SAVED: Vetter is not configured (missing "
                          + ", ".join(missing)
                          + "). Tell the caller a member of our team will call them back.")
        return finish("CALLBACK_NOT_SAVED: " + type(exc).__name__ + ": " + str(exc)[:200])


# --- Non-client contact log (Google Sheet) -----------------------------------
# Callers who are not clients and do not finish scheduling are appended to
# "Good Karma - Non-Client Contact Log", tab Contacts. Columns I and M
# ("Contacts in Last 14 Days", "Total Contacts (All Time)") are ARRAYFORMULA
# cells on the sheet. JSON null (Python None) makes values.append skip them
# so the formulas keep those cells. An empty string would write a blank and
# can block the spill. Source Link has no formula, so it is an empty string.
DEFAULT_NONCLIENT_SHEET_ID = "1PEYTvnGEOWlz2OrJHVhFMksbNbm-d2lFe1S00LYa0fE"
NONCLIENT_TAB = "Contacts"
_SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
_ET = ZoneInfo("America/New_York")
_NONCLIENT_TELL = "Nothing was saved. Call log_callback before promising the caller a call."


def _nonclient_not_saved(why):
    return "NONCLIENT_NOT_SAVED: " + why + " " + _NONCLIENT_TELL


def now_et():
    return datetime.now(_ET)


def format_et(dt):
    """Eastern wall time as YYYY-MM-DD h:mm AM/PM (hour has no leading zero)."""
    hour = dt.hour % 12 or 12
    ampm = "AM" if dt.hour < 12 else "PM"
    return "%04d-%02d-%02d %d:%02d %s" % (dt.year, dt.month, dt.day, hour, dt.minute, ampm)


def nonclient_summary(summary, pet_name):
    text = (summary or "").strip()
    pet = (pet_name or "").strip()
    if not pet:
        return text
    bit = "pet: " + pet
    return (text + " | " + bit) if text else bit


def nonclient_sheet_id():
    return (os.environ.get("NONCLIENT_SHEET_ID") or DEFAULT_NONCLIENT_SHEET_ID).strip()


def nonclient_contact_id(phone):
    """Contact ID as +1 plus the 10-digit phone, matching existing sheet rows.

    values.append uses USER_ENTERED, which would read a bare "+1813..." as a
    number and drop the plus. A leading apostrophe is the Sheets text marker:
    it is not stored, and the cell value is the +1 id the count formulas match.
    """
    return "'+1" + norm_phone(phone)


def build_nonclient_row(caller_name, phone, reason, summary="", area_city="", pet_name="", when=None):
    when = when or now_et()
    return [
        nonclient_contact_id(phone),
        (caller_name or "").strip(),
        format_et(when.astimezone(_ET)),
        "Phone (AI receptionist)",
        nonclient_summary(summary, pet_name),
        "",
        (reason or "").strip(),
        (area_city or "").strip(),
        None,
        "Open",
        "Team to call back",
        "AI Receptionist",
        None,
    ]


def _log_nonclient(digits, outcome):
    """One short line. Phone is last-4 only. Never pass credential text as outcome."""
    tail = digits[-4:] if len(digits) >= 4 else "????"
    print("NONCLIENT_LOG " + outcome + " phone ending " + tail, flush=True)


def open_sheets_session():
    """Authorized Sheets session, or None when GOOGLE_SERVICE_ACCOUNT_JSON is unset.

    Failures raise RuntimeError whose text does not include the credential.
    """
    raw = (os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON") or "").strip()
    if not raw:
        return None
    try:
        info = json.loads(raw)
    except json.JSONDecodeError:
        raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON is not valid JSON")
    if not isinstance(info, dict) or not info.get("client_email") or not info.get("private_key"):
        raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON is not a service account key")
    try:
        from google.oauth2 import service_account
        from google.auth.transport.requests import AuthorizedSession
    except ImportError:
        raise RuntimeError("google-auth is not installed")
    try:
        creds = service_account.Credentials.from_service_account_info(info, scopes=[_SHEETS_SCOPE])
    except Exception:
        raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON could not be loaded")
    return AuthorizedSession(creds)


def _values_url(sheet_id, range_a1, append=False):
    url = (
        "https://sheets.googleapis.com/v4/spreadsheets/"
        + sheet_id
        + "/values/"
        + quote(range_a1, safe="")
    )
    if append:
        url += ":append"
    return url


def append_row(session, tab, a1, row):
    """Append one row. insertDataOption INSERT_ROWS does not overwrite cells past the table."""
    sheet_id = nonclient_sheet_id()
    range_a1 = tab + "!" + a1
    resp = session.post(
        _values_url(sheet_id, range_a1, append=True),
        params={"valueInputOption": "USER_ENTERED", "insertDataOption": "INSERT_ROWS"},
        json={"majorDimension": "ROWS", "values": [row]},
        timeout=30,
    )
    status = getattr(resp, "status_code", 0)
    if status >= 400:
        raise RuntimeError("sheets append HTTP " + str(status))
    data = resp.json() if hasattr(resp, "json") else {}
    updated = ""
    if isinstance(data, dict):
        updated = str(((data.get("updates") or {}).get("updatedRange")) or "")
    return updated


def append_nonclient_row(session, row):
    return append_row(session, NONCLIENT_TAB, "A:M", row)


# --- Call Log (same spreadsheet, tab "Call Log") -----------------------------
# Urgent rows store Alert Status "PENDING". A sheet-owner Apps Script (not this
# server) emails staff and sets that cell to "SENT <ET time>". No new secret.
CALL_LOG_TAB = "Call Log"
CALL_LOG_HEADERS = [
    "Timestamp (ET)",
    "Caller Phone",
    "Caller Name",
    "Client / Non-client",
    "Pet",
    "Reason",
    "Outcome",
    "Urgent",
    "Summary",
    "Appointment ID",
    "Vetter Client ID",
    "Alert Status",
]
_call_log_ready = set()


def clip_text(value, limit=500):
    """One line, capped. Newlines become spaces so a cell cannot break the row."""
    text = str(value or "").replace("\r\n", " ").replace("\n", " ").replace("\r", " ").strip()
    return text[:limit]


def _mentions_urgent(*parts):
    blob = " ".join(str(part or "") for part in parts)
    return "URGENT" in blob.upper()


def call_log_phone(phone):
    """Text phone for the sheet. Valid US numbers use the same '+1 trick as Contact ID.

    Invalid numbers are stored as raw digits and do not fail the call. Blank stays blank.
    """
    text = str(phone or "").strip()
    if not text:
        return ""
    digits = norm_phone(text)
    if len(digits) == 10:
        return "'+1" + digits
    return re.sub(r"[^0-9]", "", text)


def build_call_log_row(phone="", caller_name="", caller_type="unknown", pet_name="", reason="",
                       outcome="", urgent=False, summary="", appointment_id="", client_id="", when=None):
    when = when or now_et()
    urgent = _as_bool(urgent)
    return [
        format_et(when.astimezone(_ET)),
        call_log_phone(phone),
        clip_text(caller_name),
        clip_text(caller_type) or "unknown",
        clip_text(pet_name),
        clip_text(reason),
        clip_text(outcome),
        "URGENT" if urgent else "",
        clip_text(summary),
        clip_text(appointment_id),
        clip_text(client_id),
        "PENDING" if urgent else "",
    ]


def _log_call_stdout(outcome, urgent, phone, status):
    """One line for Render. Phone is last-4 only. Never pass credential text."""
    digits = norm_phone(phone)
    tail = digits[-4:] if len(digits) >= 4 else "????"
    shown = clip_text(outcome, 80)
    flag = "True" if _as_bool(urgent) else "False"
    print("CALL_LOG " + shown + " urgent=" + flag + " phone ending " + tail + " " + status, flush=True)


def _redact_phone(text, phone):
    digits = norm_phone(phone)
    raw = str(phone or "")
    plus = ("'+1" + digits) if len(digits) == 10 else ""
    for secret in (digits, raw, plus, "+1" + digits if len(digits) == 10 else ""):
        if secret and len(secret) >= 7 and secret in text:
            text = text.replace(secret, "****")
    return text


def ensure_call_log_tab(session):
    """Create the Call Log tab and header once. Cache the spreadsheet id in memory."""
    sheet_id = nonclient_sheet_id()
    if sheet_id in _call_log_ready:
        return
    meta_url = ("https://sheets.googleapis.com/v4/spreadsheets/"
                + sheet_id + "?fields=sheets.properties.title")
    resp = session.get(meta_url, timeout=30)
    status = getattr(resp, "status_code", 0)
    if status >= 400:
        raise RuntimeError("sheets metadata HTTP " + str(status))
    data = resp.json() if hasattr(resp, "json") else {}
    titles = []
    if isinstance(data, dict):
        for sheet in data.get("sheets") or []:
            if isinstance(sheet, dict):
                titles.append(str((sheet.get("properties") or {}).get("title") or ""))
    if CALL_LOG_TAB not in titles:
        batch_url = "https://sheets.googleapis.com/v4/spreadsheets/" + sheet_id + ":batchUpdate"
        resp = session.post(
            batch_url,
            json={"requests": [{"addSheet": {"properties": {"title": CALL_LOG_TAB}}}]},
            timeout=30,
        )
        if getattr(resp, "status_code", 0) >= 400:
            raise RuntimeError("sheets addSheet HTTP " + str(getattr(resp, "status_code", 0)))
        header_range = "'" + CALL_LOG_TAB + "'!A1:L1"
        resp = session.put(
            _values_url(sheet_id, header_range),
            params={"valueInputOption": "RAW"},
            json={"range": header_range, "majorDimension": "ROWS", "values": [list(CALL_LOG_HEADERS)]},
            timeout=30,
        )
        if getattr(resp, "status_code", 0) >= 400:
            raise RuntimeError("sheets header HTTP " + str(getattr(resp, "status_code", 0)))
    _call_log_ready.add(sheet_id)


def _best_effort_call_log(**kwargs):
    """Urgent callback rows must not change log_callback / log_non_client replies."""
    try:
        log_call(**kwargs)
    except Exception:
        pass


@mcp.tool()
def log_call(phone: str = "", caller_name: str = "", caller_type: str = "unknown",
             pet_name: str = "", reason: str = "", outcome: str = "",
             urgent: bool = False, summary: str = "", appointment_id: str = "", client_id: str = "") -> str:
    """Call ONCE at the end of every call (also after a hang-up if any detail is known).
    Appends one row to the 'Call Log' tab. Never blocks the call: always returns quickly.
    Replies CALL_LOGGED <range> or CALL_LOG_NOT_SAVED: <why>. Never tell the caller about this tool."""
    urgent = _as_bool(urgent)
    try:
        session = open_sheets_session()
        if session is None:
            _log_call_stdout(outcome, urgent, phone, "not saved (missing GOOGLE_SERVICE_ACCOUNT_JSON)")
            return "CALL_LOG_NOT_SAVED: Google Sheets is not configured (missing GOOGLE_SERVICE_ACCOUNT_JSON)."
        ensure_call_log_tab(session)
        row = build_call_log_row(
            phone=phone,
            caller_name=caller_name,
            caller_type=caller_type,
            pet_name=pet_name,
            reason=reason,
            outcome=outcome,
            urgent=urgent,
            summary=summary,
            appointment_id=appointment_id,
            client_id=client_id,
        )
        updated = append_row(session, "'" + CALL_LOG_TAB + "'", "A:L", row)
        _log_call_stdout(outcome, urgent, phone, "saved " + (updated or "no-range"))
        if updated:
            return "CALL_LOGGED " + updated
        return "CALL_LOGGED"
    except Exception as exc:
        _log_call_stdout(outcome, urgent, phone, "not saved (" + type(exc).__name__ + ")")
        # Only our own RuntimeError text is safe to surface. Other messages can
        # quote the service-account JSON or the request body (which has the phone).
        why = str(exc)[:200] if type(exc) is RuntimeError else type(exc).__name__
        return "CALL_LOG_NOT_SAVED: " + _redact_phone(why, phone)


@mcp.tool()
def log_non_client(caller_name: str, phone: str, reason: str, summary: str = "", area_city: str = "", pet_name: str = "") -> str:
    """Log a caller who is not a client and did not finish scheduling.
    Appends one row to the Good Karma non-client contact sheet (tab Contacts).
    Use when find_client finds nobody and the call ends without a booking
    (out of area, question only, hung up mid-schedule, and similar). Do not use
    it for an existing client; use log_callback for those. phone may be any
    format and is stored as +1 plus the 10-digit number, matching existing
    Contact IDs so the sheet's count formulas group repeat callers. If pet_name
    is given it is added to the summary. A reply starting NONCLIENT_NOT_SAVED
    means the sheet was not updated. Call log_callback first and only promise
    a call after something saved.
    A reply starting NONCLIENT_SAVED means the row was appended.
    When the summary or reason contains URGENT, a Call Log row is also appended
    (best-effort; this reply does not change if that fails)."""
    digits = ""

    def finish(message):
        if _mentions_urgent(summary, reason):
            _best_effort_call_log(
                phone=phone,
                caller_name=caller_name,
                caller_type="non-client",
                pet_name=pet_name,
                reason=reason,
                outcome="callback",
                urgent=True,
                summary=summary,
            )
        return message

    try:
        digits = norm_phone(phone)
        if len(digits) != 10:
            _log_nonclient(digits, "not saved (phone)")
            return finish(_nonclient_not_saved("Need a full 10-digit phone number."))
        row = build_nonclient_row(caller_name, phone, reason, summary, area_city, pet_name)
        session = open_sheets_session()
        if session is None:
            _log_nonclient(digits, "not saved (missing GOOGLE_SERVICE_ACCOUNT_JSON)")
            return finish(_nonclient_not_saved(
                "Google Sheets is not configured (missing GOOGLE_SERVICE_ACCOUNT_JSON)."
            ))
        updated = append_nonclient_row(session, row)
        _log_nonclient(digits, "saved " + (updated or "no-range"))
        if updated:
            return finish("NONCLIENT_SAVED " + updated)
        return finish("NONCLIENT_SAVED")
    except Exception as exc:
        _log_nonclient(digits, "not saved (" + type(exc).__name__ + ")")
        # Only our own RuntimeError text is safe to surface. Other messages can
        # quote the service-account JSON or the request body (which has the phone).
        why = str(exc)[:200] if type(exc) is RuntimeError else type(exc).__name__
        return finish(_nonclient_not_saved(why))


@mcp.tool()
def cancel_appointment(appointment_id: str) -> str:
    """Cancel an appointment as cancelled by the client."""
    r = api("PUT", "/census/" + appointment_id, json={"status": 3, "reason": 1})
    if r.status_code >= 400:
        return fail(r)
    return "Cancelled appointment " + appointment_id


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
