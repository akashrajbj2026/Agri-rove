import os, time, hmac, sqlite3, requests
from collections import defaultdict, deque
from flask import Flask, request, jsonify, send_from_directory
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

app = Flask(__name__, static_folder="static")
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)   # Render sits behind a proxy: use the real client IP/scheme
app.config["MAX_CONTENT_LENGTH"] = 4096          # reject big request bodies
DB = os.environ.get("DB_PATH", "agrirove.db")     # local SQLite file (only used when DATABASE_URL is empty)
DATABASE_URL = os.environ.get("DATABASE_URL", "") # Render Postgres URL; empty = use the local SQLite file
PG = DATABASE_URL.startswith("postgres")
ON_CLOUD = bool(os.environ.get("RENDER"))         # Render sets RENDER=true automatically
ROVER_KEY = os.environ.get("ROVER_KEY", "")       # secret; rover sends it as X-API-Key
if PG:
    import psycopg
    from psycopg.rows import dict_row

# ---------- validation + security ----------
LIM = {"moisture": (0, 100), "ph": (0, 14), "n": (0, 1500), "p": (0, 300), "k": (0, 1500), "acres": (0.1, 10000)}
class Bad(Exception): pass

def num(d, key):
    try: v = float(d[key])
    except (KeyError, TypeError, ValueError): raise Bad(f"{key} must be a number")
    lo, hi = LIM[key]
    if not (lo <= v <= hi): raise Bad(f"{key} must be between {lo} and {hi}")   # also rejects NaN/inf
    return v

def pick(d, key, opts):
    if d.get(key) not in opts: raise Bad(f"{key} must be one of {list(opts)}")
    return d[key]

def body():
    d = request.get_json(silent=True)
    if not isinstance(d, dict): raise Bad("JSON body required")
    return d

HITS = defaultdict(deque)
@app.before_request
def rate_limit():                                  # 60 requests / minute / IP
    if request.path == "/healthz": return          # Render's health check is not rate-limited
    q, now = HITS[request.remote_addr], time.time()
    while q and now - q[0] > 60: q.popleft()
    if len(q) >= 60: return jsonify(error="Too many requests"), 429
    q.append(now)

@app.errorhandler(Bad)
def _bad(e): return jsonify(error=str(e)), 400

@app.errorhandler(Exception)
def _err(e):
    if isinstance(e, HTTPException): return jsonify(error=e.description), e.code
    app.logger.exception(e); return jsonify(error="Server error"), 500   # no internals leaked

@app.after_request
def _headers(r):
    if ON_CLOUD: r.headers["Strict-Transport-Security"] = "max-age=31536000"   # browsers must use HTTPS
    r.headers.update({"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                                   "font-src https://fonts.gstatic.com; img-src 'self' blob: data:; "
                                   " script-src 'self' 'unsafe-inline'"})
    return r

def connect():
    if PG: return psycopg.connect(DATABASE_URL, row_factory=dict_row)
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row; return c

def run(sql, args=(), fetch=None):
    """Run one query on Postgres (Render) or SQLite (local). fetch = None | "one" | "all"."""
    c = connect()
    try:
        cur = c.execute(sql.replace("?", "%s") if PG else sql, args)
        out = cur.fetchone() if fetch == "one" else cur.fetchall() if fetch == "all" else None
        c.commit()
        return out
    finally:
        c.close()

ID = "SERIAL PRIMARY KEY" if PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
FL = "DOUBLE PRECISION" if PG else "REAL"
TS = "TEXT DEFAULT (to_char(now() AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS'))" if PG else "TEXT DEFAULT CURRENT_TIMESTAMP"
run(f"CREATE TABLE IF NOT EXISTS readings(id {ID}, ts {TS}, moisture {FL}, ph {FL}, label TEXT)")
run(f"CREATE TABLE IF NOT EXISTS soil_tests(id {ID}, ts {TS}, n {FL}, p {FL}, k {FL})")

# ---------- rover + manual data ----------
def save_reading(m, ph, label):
    run("INSERT INTO readings(moisture,ph,label) VALUES(?,?,?)", (m, ph, label))

@app.post("/api/readings")                          # rover endpoint (needs X-API-Key if ROVER_KEY is set)
def add_reading():
    if ON_CLOUD and not ROVER_KEY: return jsonify(error="ROVER_KEY is not set on the server"), 503   # never leave the public endpoint open
    if ROVER_KEY and not hmac.compare_digest(request.headers.get("X-API-Key", ""), ROVER_KEY):
        return jsonify(error="Unauthorized"), 401
    d = body(); save_reading(num(d, "moisture"), num(d, "ph"), "rover")
    return jsonify(ok=True)

@app.post("/api/manual-reading")                    # website form
def manual_reading():
    d = body(); save_reading(num(d, "moisture"), num(d, "ph"), "web")
    return jsonify(ok=True)

@app.get("/api/readings")
def list_readings():
    rows = run("SELECT * FROM readings ORDER BY id DESC LIMIT 20", fetch="all")
    return jsonify([dict(r) for r in rows])

@app.post("/api/soil-test")
def add_soil_test():
    d = body(); n, p, k = num(d, "n"), num(d, "p"), num(d, "k")
    run("INSERT INTO soil_tests(n,p,k) VALUES(?,?,?)", (n, p, k))
    return jsonify(ok=True)

@app.get("/api/soil-test")
def last_soil_test():
    r = run("SELECT * FROM soil_tests ORDER BY id DESC LIMIT 1", fetch="one")
    return jsonify(dict(r) if r else None)

# ---------- weather (built in) ----------
class Upstream(Exception): pass                     # weather service problem (message is safe to show)
CACHE = {}                                          # key -> (time, value): fewer calls = fewer rate-limit errors
HEADERS = {"User-Agent": "AgriRove/1.0 (college project)"}

def fetch_json(url, params):
    """GET with 3 tries. Open-Meteo rate-limits shared cloud IPs (HTTP 429), so wait and retry."""
    last = "no answer"
    for attempt in range(3):
        try:
            r = requests.get(url, params=params, headers=HEADERS, timeout=15)
            try: j = r.json()
            except ValueError: j = {}
            if r.status_code == 200 and not (isinstance(j, dict) and j.get("error")): return j
            last = (j.get("reason") if isinstance(j, dict) else None) or f"HTTP {r.status_code}"
        except requests.RequestException as e:
            last = type(e).__name__
        app.logger.warning("Open-Meteo attempt %d failed: %s (%s)", attempt + 1, last, url)
        time.sleep(1.5 * (attempt + 1))
    raise Upstream(last)

def cached(key, ttl, make):
    hit = CACHE.get(key)
    if hit and time.time() - hit[0] < ttl: return hit[1]
    val = make()
    if len(CACHE) > 500: CACHE.clear()
    CACHE[key] = (time.time(), val); return val

def geocode(place):
    def make():
        r = fetch_json("https://geocoding-api.open-meteo.com/v1/search", {"name": place, "count": 1})
        if not r.get("results"): return None
        x = r["results"][0]
        return x["latitude"], x["longitude"], f'{x["name"]}, {x.get("admin1", "")}'
    return cached(("geo", place.lower()), 86400, make)

def forecast(lat, lon):
    def make():
        r = fetch_json("https://api.open-meteo.com/v1/forecast", {
            "latitude": lat, "longitude": lon, "forecast_days": 10, "timezone": "auto",
            "daily": "precipitation_sum,precipitation_probability_max,et0_fao_evapotranspiration,temperature_2m_max,temperature_2m_mean"})
        try: r = r["daily"]
        except KeyError: raise Upstream("unexpected reply")
        return [dict(date=r["time"][i], rain=r["precipitation_sum"][i] or 0,
                     prob=r["precipitation_probability_max"][i] or 0,
                     et0=r["et0_fao_evapotranspiration"][i] or 0,
                     tmax=r["temperature_2m_max"][i], tmean=r["temperature_2m_mean"][i] or 0) for i in range(len(r["time"]))]
    return cached(("fc", round(lat, 2), round(lon, 2)), 1800, make)    # forecast reused for 30 min

# ---------- optional ML model (train with train_model.py) ----------
try:
    import joblib
    MODEL = joblib.load("crop_model.joblib") if os.path.exists("crop_model.joblib") else None   # only load a file you trained yourself
except Exception:
    MODEL = None

def ml_crops(area, sl, ph):
    """Random Forest top-5 using N/P/K levels (0-2), pH and the area's 10-day mean temperature."""
    if MODEL is None or not (2 <= len(area) <= 80): return None, None
    try:
        g = geocode(area)
        if not g: return None, None
        days = forecast(g[0], g[1]); t = sum(x["tmean"] for x in days) / len(days)
        pr = MODEL.predict_proba([[*sl, ph, t]])[0]
        top = sorted(range(len(pr)), key=lambda i: -pr[i])[:5]
        return [dict(crop=str(MODEL.classes_[i]).title(), prob=round(float(pr[i]) * 100)) for i in top], round(t, 1)
    except Exception:
        return None, None

# ---------- 1. irrigation advisory ----------
MM_TO_PCT = 0.7          # assumption: 1 mm water ~ 0.7 % soil moisture (tune after field calibration)
LOW, TARGET = 30, 45     # irrigate-below and refill-to moisture (%)

@app.get("/api/irrigation")
def irrigation():
    place = request.args.get("place", "").strip()
    if not (2 <= len(place) <= 80): raise Bad("Enter a valid place name")
    try: g = geocode(place)
    except Upstream as e: return jsonify(error=f"Weather service unavailable ({e}). Try again in a minute."), 502
    if not g: return jsonify(error="Place not found"), 400
    lat, lon, name = g
    row = run("SELECT * FROM readings WHERE moisture IS NOT NULL ORDER BY id DESC LIMIT 1", fetch="one")
    if not row: return jsonify(error="No rover moisture reading yet"), 400
    m0 = row["moisture"]
    try: days = forecast(lat, lon)
    except Upstream as e: return jsonify(error=f"Weather service unavailable ({e}). Try again in a minute."), 502
    m, proj = m0, []
    for d in days:  # simple water balance: rain (if likely) adds, evapotranspiration removes
        eff_rain = d["rain"] if d["prob"] >= 50 else d["rain"] * d["prob"] / 100
        m = max(0, min(60, m + (eff_rain - d["et0"]) * MM_TO_PCT))
        proj.append(round(m, 1))
    rain48 = sum(d["rain"] for d in days[:2] if d["prob"] >= 60)
    first_low = next((i for i, v in enumerate(proj) if v < LOW), None)
    need_mm = round((TARGET - m0) / MM_TO_PCT, 1)
    if m0 < LOW and rain48 >= 5:
        dec, why = "WAIT", f"Soil is dry ({m0}%) but about {rain48:.0f} mm of rain is likely within 48 hours."
    elif m0 < LOW:
        dec, why = "IRRIGATE", f"Soil is dry ({m0}%, limit {LOW}%) and no meaningful rain is expected soon. Apply about {need_mm} mm."
    elif first_low is not None and first_low <= 1 and rain48 < 5:
        dec, why = "IRRIGATE", f"Moisture is {m0}% but is projected to fall below {LOW}% within 2 days with no rain."
    elif first_low is not None:
        dec, why = "NOT YET", f"Moisture {m0}% is fine now; projected to cross {LOW}% around {days[first_low]['date']}. Recheck then."
    else:
        dec, why = "NO", f"Moisture {m0}% stays above {LOW}% for the next 10 days (forecast rain included)."
    return jsonify(place=name, moisture=m0, reading_time=row["ts"], decision=dec, reason=why,
                   days=[dict(d, projected=p) for d, p in zip(days, proj)])

# ---------- 2. crop advisory ----------
def level(v, a, b): return 0 if v < a else (1 if v < b else 2)  # Low/Med/High (kg/ha, Indian ratings)

# name, pH range, seasons, N/P/K demand (0 low..2 high), water need (0..2)
CROPS = [
 ("Rice", 5.5, 7.0, ["Kharif", "Rabi"], (2, 1, 1), 2), ("Wheat", 6.0, 7.5, ["Rabi"], (2, 1, 1), 1),
 ("Maize", 5.8, 7.0, ["Kharif", "Rabi", "Zaid"], (2, 1, 1), 1), ("Ragi (finger millet)", 5.0, 7.5, ["Kharif"], (1, 0, 0), 0),
 ("Sorghum (jowar)", 5.5, 8.0, ["Kharif", "Rabi"], (1, 0, 0), 0), ("Groundnut", 6.0, 7.0, ["Kharif", "Rabi"], (0, 1, 1), 1),
 ("Green gram (moong)", 6.0, 7.5, ["Kharif", "Zaid"], (0, 1, 0), 0), ("Black gram (urad)", 6.0, 7.5, ["Kharif", "Rabi"], (0, 1, 0), 0),
 ("Chickpea", 6.0, 8.0, ["Rabi"], (0, 1, 0), 0), ("Cotton", 6.0, 8.0, ["Kharif"], (2, 1, 1), 1),
 ("Sugarcane", 6.0, 8.0, ["Kharif", "Rabi"], (2, 1, 2), 2), ("Tomato", 6.0, 7.0, ["Kharif", "Rabi", "Zaid"], (2, 2, 2), 1),
 ("Chilli", 6.0, 7.0, ["Kharif", "Rabi"], (2, 1, 1), 1), ("Brinjal", 5.5, 6.8, ["Kharif", "Rabi", "Zaid"], (2, 1, 1), 1),
 ("Onion", 6.0, 7.5, ["Rabi", "Kharif"], (1, 1, 1), 1), ("Turmeric", 5.5, 7.5, ["Kharif"], (1, 1, 2), 2),
 ("Cucumber / gourds", 6.0, 7.0, ["Zaid", "Kharif"], (1, 1, 1), 1), ("Mustard", 6.0, 7.5, ["Rabi"], (1, 1, 0), 0),
 ("Sunflower", 6.0, 7.5, ["Kharif", "Rabi", "Zaid"], (1, 1, 1), 0), ("Banana", 6.0, 7.5, ["Kharif", "Rabi", "Zaid"], (2, 1, 2), 2),
]
LV = ["low", "medium", "high"]

def soil_levels(n, p, k): return level(n, 280, 560), level(p, 10, 25), level(k, 110, 280)

@app.post("/api/crops")
def crops():
    d = body()
    ph, season, water = num(d, "ph"), pick(d, "season", ("Kharif", "Rabi", "Zaid")), int(pick(d, "water", ("0", "1", "2", 0, 1, 2)))
    sl = soil_levels(num(d, "n"), num(d, "p"), num(d, "k"))
    out = []
    for name, lo, hi, seasons, need, wneed in CROPS:
        notes, score = [], 0
        gap = 0 if lo <= ph <= hi else min(abs(ph - lo), abs(ph - hi))
        score += 40 if gap == 0 else (20 if gap <= 0.5 else 0)
        if gap > 0.5: notes.append(f"pH {ph} outside ideal {lo}-{hi}")
        if season in seasons: score += 30
        else: notes.append(f"not a usual {season} crop")
        for nm, nd, have in zip("NPK", need, sl):
            if have >= nd: score += 10
            else: notes.append(f"add {nm} fertiliser/manure (soil {LV[have]}, crop needs {LV[nd]})")
        score += 10 if wneed <= water else 0
        if wneed > water: notes.append("needs more water than you have")
        out.append(dict(crop=name, score=round(score * 100 / 110), notes=notes))
    out.sort(key=lambda x: -x["score"])
    amend = []
    if ph < 5.5: amend.append("Soil is acidic: apply agricultural lime.")
    if ph > 8.0: amend.append("Soil is alkaline: apply gypsum / sulphur and organic matter.")
    ml, temp = ml_crops(str(d.get("area", "")).strip(), sl, ph)
    return jsonify(levels=dict(N=LV[sl[0]], P=LV[sl[1]], K=LV[sl[2]]), crops=out[:6], amendments=amend,
                   ml=ml, ml_temp=temp, ml_available=MODEL is not None)

# ---------- 3. farming method advisory ----------
@app.post("/api/method")
def method():
    d = body()
    size, src, budget = num(d, "acres"), pick(d, "water_source", ("rainfed", "borewell", "canal")), pick(d, "budget", ("low", "medium", "high"))
    tex, labour, ph = pick(d, "texture", ("sandy", "loam", "clay")), pick(d, "labour", ("low", "high")), num(d, "ph")
    sl = soil_levels(num(d, "n"), num(d, "p"), num(d, "k"))
    m = []
    if src in ("borewell", "canal") and budget != "low":
        m.append(("Drip irrigation + mulching", "Saves 30-50% water; fits row/vegetable crops."))
    elif src == "rainfed":
        m.append(("Rain-fed dryland farming", "Contour bunds, farm ponds, drought-tolerant crops (millets, pulses)."))
    else:
        m.append(("Furrow / basin irrigation with mulching", "Low cost; mulch to cut evaporation."))
    if budget == "low" or sum(sl) <= 2:
        m.append(("Organic / natural farming", "Compost, vermicompost, green manure; cheap and rebuilds low-fertility soil."))
    else:
        m.append(("Integrated nutrient management (INM)", "Mix chemical fertiliser with organic manure; apply only what the soil test shows is low."))
    if tex == "clay": m.append(("Raised beds / ridge-and-furrow", "Improves drainage and avoids waterlogging in heavy soil."))
    if tex == "sandy": m.append(("Heavy mulching + organic matter", "Sandy soil drains fast; add compost and irrigate in small frequent doses."))
    if size <= 1 and labour == "high": m.append(("Intercropping / multi-crop kitchen-farm", "Small plots earn more from mixed vegetables + pulses."))
    if size > 5 and labour == "low": m.append(("Mechanised sowing & row cropping", "Seed drill / power tiller to cut labour on larger land."))
    if d.get("rotation", "yes") == "yes": m.append(("Crop rotation with legumes", "Alternate cereal and pulse to restore nitrogen and break pest cycles."))
    if ph < 5.5 or ph > 8.0: m.append(("Soil reclamation first", "Correct pH (lime if acidic, gypsum/sulphur if alkaline) before intensive cropping."))
    return jsonify(methods=[dict(name=a, why=b) for a, b in m])

@app.get("/")
def home(): return send_from_directory("static", "index.html")

@app.get("/healthz")                                # Render pings this to know the app is alive
def healthz(): return "ok"

if __name__ == "__main__":
    # Local run only (on Render, gunicorn starts the app instead - see render.yaml). Never use debug in production.
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", 5000)), debug=False)