import os, re, hashlib, hmac, json, base64, random, string, smtplib, requests, openpyxl, csv, io, threading, time, gc
from email.mime.text import MIMEText
from urllib.parse import quote, urlparse
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, flash, session, abort, make_response, jsonify
from werkzeug.security import generate_password_hash, check_password_hash
from cryptography.fernet import Fernet, InvalidToken
import psycopg2
from psycopg2.extras import RealDictCursor

app = Flask(__name__)
app.config.update(PERMANENT_SESSION_LIFETIME=timedelta(days=30), SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER")))
DB_URL = os.environ.get("DATABASE_URL")

_pool = None
def _get_pool():
    """Bağlantı hovuzu: hər sorğuda yeni DB bağlantısı (TLS əl sıxma) açılmır."""
    global _pool
    if _pool is None:
        try:
            from psycopg2.pool import ThreadedConnectionPool
            _pool = ThreadedConnectionPool(2, 10, DB_URL)
        except Exception:
            _pool = False
    return _pool or None

class DBWrap:
    def __init__(self, conn, pooled=False):
        self.conn = conn
        self._pooled = pooled
    def execute(self, sql, params=()):
        cur = self.conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(sql.replace("?", "%s"), params)
        return cur
    def cursor(self):
        return self
    def commit(self):
        self.conn.commit()
    def rollback(self):
        self.conn.rollback()
    def close(self):
        if self._pooled:
            self._pooled = False
            p = _get_pool()
            try:
                if not self.conn.closed:
                    self.conn.rollback()
                    self.conn.cursor().execute("RESET ALL")
                    self.conn.commit()
                p.putconn(self.conn)
                return
            except Exception:
                try:
                    p.putconn(self.conn, close=True)
                except Exception:
                    pass
                return
        self.conn.close()

def get_db():
    p = _get_pool()
    if p:
        try:
            return DBWrap(p.getconn(), pooled=True)
        except Exception:
            pass  # hovuz doludursa adi bağlantı
    return DBWrap(psycopg2.connect(DB_URL))

# Birmarket şifrələri ENCRYPT_KEY ilə şifrəli saxlanılır (açar bazada yox, serverin mühitindədir)
ENCRYPT_KEY = os.environ.get("ENCRYPT_KEY")
cipher = Fernet(base64.urlsafe_b64encode(hashlib.sha256(ENCRYPT_KEY.encode()).digest())) if ENCRYPT_KEY else None

def enc(text):
    return "enc:" + cipher.encrypt(text.encode()).decode() if cipher and not text.startswith("enc:") else text

def dec(text):
    if not text.startswith("enc:"):
        return text
    try:
        return cipher.decrypt(text[4:].encode()).decode() if cipher else ""
    except InvalidToken:
        return ""

def password_ok(stored, given):
    if stored.startswith(("scrypt:", "pbkdf2:")):
        return check_password_hash(stored, given)
    return hmac.compare_digest(stored.encode(), given.encode())

def _has_column(conn, table, col):
    return conn.execute("SELECT 1 FROM information_schema.columns WHERE table_name=? AND column_name=?", (table, col)).fetchone() is not None

def _has_index(conn, name):
    return conn.execute("SELECT 1 FROM pg_indexes WHERE indexname=?", (name,)).fetchone() is not None

def init_db():
    """Sxem miqrasiyası: idempotent. Köhnə və yeni instansiya eyni anda işləyəndə kilid toqquşmasın deyə
    ALTER/INDEX yalnız lazım olanda icra olunur və lock_timeout qoyulur."""
    conn = get_db()
    try:
        conn.execute("SET lock_timeout = '3s'")
    except Exception:
        pass
    conn.execute('CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)')
    conn.execute('CREATE TABLE IF NOT EXISTS device_tokens (token TEXT PRIMARY KEY, user_id INTEGER, updated_at TEXT)')
    conn.execute("INSERT INTO settings (key, value) VALUES ('site_name', 'Birmarket Qiymət Patrulu') ON CONFLICT (key) DO NOTHING")
    conn.execute("INSERT INTO settings (key, value) VALUES ('admin_email', '') ON CONFLICT (key) DO NOTHING")
    conn.execute("INSERT INTO settings (key, value) VALUES ('smtp_pass', '') ON CONFLICT (key) DO NOTHING")
    conn.execute('CREATE TABLE IF NOT EXISTS users (id SERIAL PRIMARY KEY, username TEXT UNIQUE NOT NULL, password TEXT NOT NULL, role TEXT DEFAULT \'client\', whatsapp TEXT DEFAULT \'\', is_active INTEGER DEFAULT 1, expires_at TEXT, notified_2d INTEGER DEFAULT 0)')
    admin_pw = os.environ.get("ADMIN_PASSWORD")
    if admin_pw:
        conn.execute("INSERT INTO users (username, password, role, is_active, expires_at) VALUES ('admin', ?, 'admin', 1, '2099-12-31') ON CONFLICT (username) DO UPDATE SET password=EXCLUDED.password", (generate_password_hash(admin_pw),))
    conn.execute('CREATE TABLE IF NOT EXISTS stores_v2 (id SERIAL PRIMARY KEY, user_id INTEGER NOT NULL, name TEXT NOT NULL, bm_login TEXT NOT NULL, bm_password TEXT NOT NULL, merchant_uuid TEXT NOT NULL, bearer_token TEXT NOT NULL)')
    conn.execute('CREATE TABLE IF NOT EXISTS categories (id SERIAL PRIMARY KEY, sub_category TEXT UNIQUE NOT NULL, commission_pct REAL NOT NULL)')
    conn.execute('CREATE TABLE IF NOT EXISTS products_v2 (id SERIAL PRIMARY KEY, user_id INTEGER NOT NULL, store_id INTEGER NOT NULL, offer_id TEXT NOT NULL, product_url TEXT NOT NULL, name TEXT NOT NULL, sub_category TEXT, cost_price REAL DEFAULT 0.0, margin_val REAL DEFAULT 0.0, margin_type TEXT DEFAULT \'azn\', length_cm REAL DEFAULT 10.0, width_cm REAL DEFAULT 10.0, height_cm REAL DEFAULT 10.0, weight_kg REAL DEFAULT 0.5, current_price REAL DEFAULT 0.0, min_allowed_price REAL DEFAULT 0.0, competitor_price REAL DEFAULT 0.0, last_status TEXT DEFAULT \'Maya daxil edin\', active INTEGER DEFAULT 1)')
    if not _has_column(conn, "products_v2", "max_months"):
        conn.execute("ALTER TABLE products_v2 ADD COLUMN IF NOT EXISTS max_months INTEGER DEFAULT 0")
    if not _has_column(conn, "products_v2", "barcode"):
        conn.execute("ALTER TABLE products_v2 ADD COLUMN IF NOT EXISTS barcode TEXT DEFAULT ''")
    if not _has_column(conn, "products_v2", "qty"):
        conn.execute("ALTER TABLE products_v2 ADD COLUMN IF NOT EXISTS qty REAL DEFAULT NULL")
    conn.execute("CREATE TABLE IF NOT EXISTS product_costs (user_id INTEGER NOT NULL, merchant_uuid TEXT NOT NULL, offer_id TEXT NOT NULL, cost_price REAL DEFAULT 0.0, margin_val REAL DEFAULT 0.0, margin_type TEXT DEFAULT 'azn', PRIMARY KEY (user_id, merchant_uuid, offer_id))")
    conn.execute("ALTER TABLE product_costs ADD COLUMN IF NOT EXISTS barcode TEXT DEFAULT ''")
    conn.execute("CREATE TABLE IF NOT EXISTS barcode_costs (user_id INTEGER NOT NULL, barcode TEXT NOT NULL, cost REAL NOT NULL, PRIMARY KEY (user_id, barcode))")
    conn.execute("CREATE TABLE IF NOT EXISTS product_barcodes (user_id INTEGER NOT NULL, product_code TEXT NOT NULL, barcode TEXT NOT NULL, PRIMARY KEY (user_id, barcode))")
    conn.execute("CREATE TABLE IF NOT EXISTS price_history (id SERIAL PRIMARY KEY, product_id INTEGER NOT NULL, price REAL, competitor REAL, at TIMESTAMP DEFAULT NOW())")
    conn.execute("CREATE TABLE IF NOT EXISTS activity_log (id SERIAL PRIMARY KEY, at TIMESTAMP DEFAULT NOW(), kind TEXT NOT NULL, client_id INTEGER, client_name TEXT DEFAULT '', days INTEGER DEFAULT 0, message TEXT DEFAULT '', ok INTEGER DEFAULT 1)")
    conn.execute("CREATE INDEX IF NOT EXISTS al_at ON activity_log(at)")
    conn.execute("CREATE TABLE IF NOT EXISTS product_backup (user_id INTEGER NOT NULL, merchant_uuid TEXT NOT NULL, offer_id TEXT NOT NULL, data TEXT NOT NULL, saved_at TIMESTAMP DEFAULT NOW(), PRIMARY KEY (user_id, merchant_uuid, offer_id))")
    if not _has_index(conn, "ph_prod"):
        conn.execute("CREATE INDEX IF NOT EXISTS ph_prod ON price_history(product_id, at)")
    for idx, ddl in [
        ("ph_at", "CREATE INDEX IF NOT EXISTS ph_at ON price_history(at)"),
        ("prod_store", "CREATE INDEX IF NOT EXISTS prod_store ON products_v2(store_id, active)"),
        ("prod_user", "CREATE INDEX IF NOT EXISTS prod_user ON products_v2(user_id, active)"),
        ("st_user", "CREATE INDEX IF NOT EXISTS st_user ON stores_v2(user_id)"),
    ]:
        if not _has_index(conn, idx):
            conn.execute(ddl)
    if not _has_column(conn, "stores_v2", "approved"):
        conn.execute("ALTER TABLE stores_v2 ADD COLUMN IF NOT EXISTS approved INTEGER DEFAULT 1")
    if not _has_column(conn, "stores_v2", "expires_at"):
        conn.execute("ALTER TABLE stores_v2 ADD COLUMN IF NOT EXISTS expires_at TEXT")
    if cipher:
        for st in conn.execute("SELECT s.id, s.bm_password FROM stores_v2 s WHERE EXISTS (SELECT 1 FROM products_v2 p WHERE p.store_id = s.id)").fetchall():
            if not st['bm_password'].startswith("enc:"):
                conn.execute("UPDATE stores_v2 SET bm_password=? WHERE id=?", (enc(st['bm_password']), st['id']))
    conn.commit()
    conn.close()

def init_db_safe():
    for attempt in range(6):
        try:
            init_db()
            return
        except Exception as e:
            print(f"init_db cəhdi {attempt + 1} alınmadı:", e)
            time.sleep(4)

init_db_safe()

_barcode_ok = False
_bc_tables_ok = False
def _barcode_cost_count(uid):
    """Bazada bu istifadəçinin neçə barkod-maya cütü var (diaqnostika üçün)."""
    try:
        c = get_db()
        n = c.execute("SELECT COUNT(*) AS n FROM barcode_costs WHERE user_id=?", (uid,)).fetchone()["n"]
        c.close()
        return n
    except Exception:
        return "—"

def ensure_barcode_tables():
    """barcode_costs və product_barcodes cədvəllərinin mövcud olmasını təmin edir (init_db yarımçıq qalsa belə)."""
    global _bc_tables_ok
    if _bc_tables_ok:
        return
    c = get_db()
    try:
        c.execute("SET lock_timeout = '30s'")
        c.execute("CREATE TABLE IF NOT EXISTS barcode_costs (user_id INTEGER NOT NULL, barcode TEXT NOT NULL, cost REAL NOT NULL, PRIMARY KEY (user_id, barcode))")
        c.execute("CREATE TABLE IF NOT EXISTS product_barcodes (user_id INTEGER NOT NULL, product_code TEXT NOT NULL, barcode TEXT NOT NULL, PRIMARY KEY (user_id, barcode))")
        c.commit()
        _bc_tables_ok = True
    finally:
        c.close()

def ensure_barcode_col():
    """products_v2.barcode sütunu: arxa plan sorğuları kilidə görə init_db-nin 3s limitində uğursuz olur, ona görə burada 30s gözlənilir."""
    global _barcode_ok
    if _barcode_ok:
        return
    c = get_db()
    try:
        c.execute("SET lock_timeout = '30s'")
        c.execute("ALTER TABLE products_v2 ADD COLUMN IF NOT EXISTS barcode TEXT DEFAULT ''")
        c.commit()
        _barcode_ok = True
    finally:
        c.close()

def current_user():
    if 'user_id' not in session:
        return None
    conn = get_db()
    u = conn.execute("SELECT * FROM users WHERE id=? AND is_active=1", (session['user_id'],)).fetchone()
    conn.close()
    return u

def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not current_user():
            return redirect(url_for('index'))
        return f(*args, **kwargs)
    return wrapper

def admin_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        u = current_user()
        if not u or u['role'] != 'admin':
            return redirect(url_for('index'))
        return f(*args, **kwargs)
    return wrapper

def get_setting(key, default=""):
    conn = get_db()
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    conn.close()
    return row['value'] if row else default

CLASSES = ["PACKAGE", "STANDARD", "OVERSIZED", "EXTRA"]

# Excel-də "Logistika" vərəqi yüklənməyibsə istifadə olunan tariflər (01.10.2026)
DEFAULT_LOGISTICS = {
    # sinfə keçmək üçün aşılmalı hədlər: çəki (kq), həcm (m³), maks. tərəf (m)
    "limits": {"STANDARD": [1, 0.0038, 0.35], "OVERSIZED": [30, 0.12, 1.2], "EXTRA": [60, 0.46, None]},
    # [məbləğ bundan çoxdursa, PACKAGE, STANDARD, OVERSIZED, EXTRA]
    "rates": [[0, 0, 0, 0, 0], [10, 1, 2, 7, 12], [50, 2, 5, 11, 15]]
}

def load_secret_key():
    conn = get_db()
    conn.execute("INSERT INTO settings (key, value) VALUES ('secret_key', ?) ON CONFLICT (key) DO NOTHING", (base64.b64encode(os.urandom(32)).decode(),))
    conn.commit()
    conn.close()
    return get_setting("secret_key")

app.secret_key = os.environ.get("SECRET_KEY") or load_secret_key()

def load_logistics():
    raw = get_setting("logistics")
    return json.loads(raw) if raw else DEFAULT_LOGISTICS

def get_logistics_cost(price, l_cm, w_cm, h_cm, weight_kg, logistics):
    l_m, w_m, h_m = l_cm / 100.0, w_cm / 100.0, h_cm / 100.0
    measured = (weight_kg, l_m * w_m * h_m, max(l_m, w_m, h_m))
    cls = 0
    for i, name in enumerate(CLASSES[1:], start=1):
        if any(limit is not None and v > limit for v, limit in zip(measured, logistics["limits"][name])):
            cls = i
    cost = 0.0
    for row in sorted(logistics["rates"]):
        if price > row[0]:
            cost = row[cls + 1]
    return cost

_AZ_FOLD = str.maketrans({"ə": "e", "ı": "i", "ö": "o", "ü": "u", "ş": "s", "ç": "c", "ğ": "g"})

def cat_key(s):
    """Kateqoriya adını müqayisə üçün normallaşdırır (böyük-kiçik hərf, boşluq, durğu işarəsi və Azərbaycan hərfləri fərq etmir)."""
    return re.sub(r'[\W_]+', ' ', str(s or '').lower().translate(_AZ_FOLD)).strip()

# Xüsusi qaydalar: alt kateqoriya adında bütün sözlər varsa, bu faiz götürülür (cədvəldən əvvəl)
CATEGORY_RULES = [
    (("usaq", "bez"), 4.0),  # Uşaq bezləri / bezi
]

def rule_pct(sub):
    k = cat_key(sub)
    for words, pct in CATEGORY_RULES:
        if all(w in k for w in words):
            return pct
    return None

def lookup_rate(rates, sub, default):
    """rates: {cat_key: faiz}. Əvvəl qaydalar, sonra cədvəl, yoxdursa default."""
    rp = rule_pct(sub)
    if rp is not None:
        return rp
    return rates.get(cat_key(sub), default)

def tariff_match(conn, sub):
    """Tarif cədvəlində kateqoriyanı axtarır: əvvəl dəqiq (normallaşdırılmış) ad, sonra ən yaxın ad (0.85+ oxşarlıq)."""
    import difflib
    rows = conn.execute("SELECT sub_category, commission_pct FROM categories").fetchall()
    k = cat_key(sub)
    for r in rows:
        if cat_key(r['sub_category']) == k:
            return r['commission_pct'], r['sub_category'], "dəqiq"
    keys = {cat_key(r['sub_category']): r for r in rows}
    best = difflib.get_close_matches(k, list(keys), n=1, cutoff=0.85)
    if best:
        r = keys[best[0]]
        return r['commission_pct'], r['sub_category'], "yaxın"
    return None, None, None

def comm_pct_for(conn, sub, default=15.0):
    """Alt kateqoriyanın komissiya faizi: qaydalar, dəqiq ad, yaxın ad. Tapılmasa default və log (səssiz 15% yox)."""
    rp = rule_pct(sub)
    if rp is not None:
        return rp
    pct, _, _ = tariff_match(conn, sub)
    if pct is not None:
        return pct
    app.logger.warning("Komissiya tarifdə tapılmadı, default %s%% istifadə olunur: %r", default, sub)
    return default

def calc_min_price(cost, margin_val, margin_type, comm_pct, l, w, h, kg, logistics=None, months=0, pay=None):
    if cost <= 0:
        return 0.0
    logistics = logistics or load_logistics()
    pay_pct = payment_pct(months, pay)
    profit = (cost * (margin_val / 100.0)) if margin_type == 'pct' else margin_val
    p = cost + profit + 0.15
    for _ in range(15):
        needed = cost + profit + max(p * (comm_pct / 100.0), 0.12) + (p * (pay_pct / 100.0)) + get_logistics_cost(p, l, w, h, kg, logistics)
        if abs(needed - p) < 0.005:
            return round(needed, 2)
        p = needed
    return round(p, 2)

PAYMENT_PAGE = "https://edu.business.umico.az/api/v2/pages/750452742?body-format=atlas_doc_format"
DEFAULT_PAYMENT = {"acquiring": 1.5, "credit": 1.5, "installments": {"3": 1.5, "6": 4.0, "9": 5.0, "12": 6.0, "18": 8.2, "24": 10.2}}

def load_payment():
    raw = get_setting("payment")
    return json.loads(raw) if raw else DEFAULT_PAYMENT

def payment_pct(months=0, pay=None):
    """Alıcının ödəniş üsulu əvvəlcədən bilinmədiyi üçün mümkün ən böyük faiz götürülür."""
    pay = pay or load_payment()
    options = [pay["acquiring"], pay["credit"]]
    if months:
        options += [v for m, v in pay["installments"].items() if int(m) <= months]
    return max(options)

def node_text(node):
    return node.get("text", "") + "".join(node_text(c) for c in node.get("content", []))

def parse_payment_page(doc):
    """Səhifə dəyişib tanınmaz olubsa xəta verir ki, köhnə faizlər qalsın."""
    pct = lambda t: float(re.search(r"(\d+(?:[.,]\d+)?)\s*%", t).group(1).replace(",", "."))
    acquiring, installments, credit, section = [], {}, None, ""
    for node in doc["content"]:
        if node["type"] == "heading":
            section = node_text(node).lower()
        elif node["type"] == "table":
            for row in node["content"][1:]:
                cells = [node_text(c).strip() for c in row["content"]]
                if "ekvayrinq" in section:
                    acquiring.append(pct(cells[1]))
                elif "taksit" in section:
                    installments[str(int(cells[0]))] = pct(cells[1])
        elif node["type"] == "paragraph" and "kredit" in section and "%" in node_text(node):
            credit = pct(node_text(node))
    values = acquiring + list(installments.values()) + [credit]
    if not acquiring or not installments or credit is None or any(not 0 <= v < 30 for v in values):
        raise ValueError("Ödəniş komissiyası səhifəsinin formatı dəyişib")
    return {"acquiring": max(acquiring), "credit": credit, "installments": installments}

def save_upload_meta(key, value):
    c = get_db()
    set_setting(c, key, value)
    c.commit()
    c.close()

def set_setting(conn, key, value):
    conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value", (key, value))

def recalc_min_prices(rates=None, logistics=None):
    conn = get_db()
    if rates is None:
        rates = {cat_key(c['sub_category']): c['commission_pct'] for c in conn.execute("SELECT * FROM categories").fetchall()}
    logistics = logistics or load_logistics()
    pay = load_payment()
    for p in conn.execute("SELECT * FROM products_v2 WHERE cost_price > 0").fetchall():
        min_p = calc_min_price(p['cost_price'], p['margin_val'], p['margin_type'], lookup_rate(rates, p['sub_category'], 15.0), p['length_cm'], p['width_cm'], p['height_cm'], p['weight_kg'], logistics, p['max_months'], pay)
        conn.execute("UPDATE products_v2 SET min_allowed_price=? WHERE id=?", (min_p, p['id']))
    conn.commit()
    conn.close()

LOGISTICS_PAGE = "https://edu.business.umico.az/api/v2/pages/751763457?body-format=atlas_doc_format"

def parse_logistics_page(doc, limits):
    """Tarif cədvəlini oxuyur. Sinif hədləri mətn şəklində olduğu üçün mövcud qalır."""
    for node in doc["content"]:
        if node["type"] != "table":
            continue
        rows = [[node_text(c).strip() for c in r["content"]] for r in node["content"]]
        if [c.upper() for c in rows[0][1:]] != CLASSES:
            continue
        rates = []
        for cells in rows[1:]:
            low = re.search(r"\d+", cells[0].replace(" ", ""))
            values = [float(c.replace("₼", "").replace(",", ".").strip()) for c in cells[1:]]
            if not low or len(values) != 4 or any(not 0 <= v < 200 for v in values):
                raise ValueError("Logistika cədvəlinin formatı dəyişib")
            rates.append([float(low.group())] + values)
        if rates:
            return {"limits": limits, "rates": rates}
    raise ValueError("Logistika cədvəli tapılmadı")

def save_settings_values(values):
    conn = get_db()
    for k, v in values.items():
        set_setting(conn, k, v)
    conn.commit()
    conn.close()

def sync_tariffs():
    """Gündə bir dəfə səhifələri yoxlayır; yalnız versiya dəyişəndə yeniləyir."""
    now = datetime.now()
    last = get_setting("tariffs_checked_at")
    if last and now - datetime.fromisoformat(last) < timedelta(hours=24):
        return
    save_settings_values({"tariffs_checked_at": now.isoformat(timespec="seconds")})
    sources = [
        ("Ödəniş komissiyası", PAYMENT_PAGE, "payment", parse_payment_page),
        ("Logistika", LOGISTICS_PAGE, "logistics", lambda doc: parse_logistics_page(doc, load_logistics()["limits"]))
    ]
    report = []
    for title, url, key, parser in sources:
        try:
            page = requests.get(url, timeout=15, headers={"Accept": "application/json"}).json()
            version = str(page["version"]["number"])
            if version == get_setting(key + "_version"):
                report.append(f"{title}: dəyişiklik yoxdur")
                continue
            data = parser(json.loads(page["body"]["atlas_doc_format"]["value"]))
            save_settings_values({key: json.dumps(data), key + "_version": version})
            recalc_min_prices()
            report.append(f"{title}: yeniləndi")
        except Exception as e:
            report.append(f"{title}: oxunmadı, köhnə qalır ({e})")
    save_settings_values({"tariff_status": f"{now:%d.%m.%Y %H:%M} — " + "; ".join(report)})

def umico_reason(r, secret):
    """Birmarket-in rədd səbəbi (varsa); şifrə heç vaxt göstərilmir."""
    try:
        body = r.json()
        reason = body.get("message") or body.get("error") or body.get("errors") or body.get("detail")
    except Exception:
        return ""
    if not reason:
        return ""
    text = reason if isinstance(reason, str) else json.dumps(reason, ensure_ascii=False)
    return ": " + (text.replace(secret, "***") if secret else text)[:150]

def login_and_sync_birmarket(bm_login, bm_password):
    res = {"ok": False, "token": "", "uuid": "", "store_name": bm_login, "name_ok": False, "items": [], "msg": ""}
    s = requests.Session()
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Origin": "https://business.umico.az",
        "Referer": "https://business.umico.az/"
    }
    try:
        sign_in_headers = {**headers, "Authorization": "Bearer null", "Accept-Language": "az", "Content-Language": "az", "Referer": "https://business.umico.az/sign-in"}
        for attempt in range(4):
            r = s.post("https://bbu.umico.az/api/v1/auth/sign-in", json={"username": bm_login, "password": bm_password}, headers=sign_in_headers, timeout=15)
            if r.status_code not in (429, 503) or attempt == 3:
                break
            # müvəqqəti limit: qısa gözləyib yenidən cəhd (Retry-After varsa ona görə, yoxdursa artan fasilə)
            try:
                wait = float(r.headers.get("Retry-After", ""))
            except ValueError:
                wait = 2.5 * (attempt + 1)
            time.sleep(min(max(wait, 1.5), 8))
        if r.status_code not in (200, 201):
            res["msg"] = f"Giriş rədd edildi (HTTP {r.status_code}){umico_reason(r, bm_password)}"
            return res
        if not r.text.strip():
            res["msg"] = "Server boş cavab qaytardı"
            return res
        d = r.json()
        inner = d.get("data") if isinstance(d.get("data"), dict) else d
        tok = inner.get("access_token") or inner.get("token") or inner.get("accessToken") or ""
        if not tok:
            # yalnız sahə adları göstərilir, dəyərlər yox
            res["msg"] = f"Token alına bilmədi. Cavab sahələri: {', '.join(d.keys())} / {', '.join(inner.keys())}"
            return res
        # business.umico.az tokeni "Bearer" sözü olmadan qəbul edir
        res["token"] = tok.replace("Bearer ", "", 1)
        # mağaza ID-si siyahı cavabının meta hissəsindən götürülür
        first = umico_get(s, res["token"], "/products", {"per_page": 1, "page": 1})
        res["uuid"] = str((first.get("meta") or {}).get("partner_ext_id") or "")
        if not res["uuid"]:
            res["msg"] = "Mağaza ID-si tapılmadı"
            return res
        try:
            info = umico_get(s, res["token"], "/partners/info", {})
            node = info.get("data") or info
            node = node.get("attributes") or node
            sname = node.get("marketing_name") or node.get("name") or res["store_name"]
            if isinstance(sname, dict):
                sname = sname.get("az") or sname.get("name") or res["store_name"]
            res["store_name"] = str(sname)
            res["name_ok"] = True
        except Exception:
            pass  # ad alınmadı: res["store_name"] login olaraq qalır, name_ok=False olduğu üçün DB-dəki ad saxlanır
        page, total_pages = 1, 1
        while page <= total_pages and page <= 100:
            od = get_products_page(s, res["token"], res["uuid"], page)
            res["items"].extend(parse_products(od, res["uuid"]))
            total_pages = int((od.get("meta") or {}).get("total_pages") or 1)
            page += 1
        res["ok"] = True
    except Exception as e:
        res["msg"] = str(e)
    return res

def get_products_page(s, token, uuid, page):
    return umico_get(s, token, "/products", {
        "q[s]": "updated_at desc",
        "q[status_in]": "active,out_of_stock,ready_to_publish",
        "q[product_offers_active_eq]": True,
        "q[product_offers_deleted_eq]": False,
        "q[product_offers_merchant_uuid_eq]": uuid,
        "per_page": 20,
        "page": page,
        "include_fields": "id,categories,product_offers,name_az,name_ru,retail_price,l_length,l_width,l_height,l_brutto_weight"
    })

def find_offer(s, token, uuid, offer_id):
    page, total_pages = 1, 1
    while page <= total_pages and page <= 100:
        od = get_products_page(s, token, uuid, page)
        for row in od.get("data") or []:
            for o in (row.get("attributes") or {}).get("product_offers") or []:
                if str(o.get("id")) == str(offer_id) and o.get("merchant_uuid") == uuid and not o.get("deleted"):
                    return o
        total_pages = int((od.get("meta") or {}).get("total_pages") or 1)
        page += 1
    return None

def num(v):
    return f"{float(v):.2f}".rstrip("0").rstrip(".")

BAD_TOKEN_UNTIL = {}  # token -> vaxt: 401/403 alan token 15 dəqiqə ərzində yenidən sorğulanmır (yavaşlığın qarşısı)

def umico_get(s, token, path, query):
    now = time.time()
    if BAD_TOKEN_UNTIL.get(token, 0) > now:
        raise RuntimeError(f"{path} sorğusu HTTP 401 (token köhnəlib, yenilənməsi gözlənilir)")
    raw = json.dumps({"prefix": "bbu/v1", "path": path, "query": query}, separators=(',', ':'))
    pad = lambda: ''.join(random.choices(string.ascii_letters + string.digits, k=3))
    t = pad() + base64.b64encode(raw.encode()).decode() + pad()
    r = s.get("https://business.umico.az/api/q", params={"t": t}, timeout=20, headers={
        "Authorization": token,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "*/*",
        "Accept-Language": "az",
        "Content-Language": "az",
        "Content-Type": "application/json",
        "Referer": "https://business.umico.az/account/products/my"
    })
    if r.status_code in (401, 403):
        BAD_TOKEN_UNTIL[token] = now + 900
    if r.status_code != 200:
        raise RuntimeError(f"{path} sorğusu HTTP {r.status_code}")
    BAD_TOKEN_UNTIL.pop(token, None)
    return r.json()

def parse_products(od, uuid):
    items = []
    for row in od.get("data") or []:
        a = row.get("attributes") or {}
        offer = next((o for o in a.get("product_offers") or [] if o.get("merchant_uuid") == uuid and not o.get("deleted")), None)
        if not offer:
            continue
        cats = a.get("categories") or [{}]
        items.append({
            "offer_id": str(offer["id"]),
            "product_id": str(a.get("id") or ""),
            "name": a.get("name_az") or a.get("name_ru") or "Məhsul",
            "sub_category": cats[0].get("name_az") or cats[0].get("name") or "",
            "cat_names": [c.get("name_az") or c.get("name") or "" for c in cats if (c.get("name_az") or c.get("name"))],
            "price": float(offer.get("retail_price") or 0),
            "months": int(offer.get("max_installment_months") or 0) if offer.get("installment_enabled") else 0,
            # ölçülər millimetrlə gəlir, bazada santimetrlə saxlanılır
            "l": float(a.get("l_length") or 150) / 10,
            "w": float(a.get("l_width") or 150) / 10,
            "h": float(a.get("l_height") or 150) / 10,
            "kg": float(a.get("l_brutto_weight") or 0.5),
            "barcode": str(a.get("gtin") or "")
        })
    return items

def split_js_args(text):
    """JS arqument siyahısını icra etmədən üst səviyyəli vergüllərə görə bölür."""
    parts, depth, start, quote, i = [], 0, 0, None, 0
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = None
        elif c in "\"'":
            quote = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == "," and depth == 0:
            parts.append(text[start:i])
            start = i + 1
        i += 1
    parts.append(text[start:])
    return parts

def parse_offers_dom(html):
    """Səhifənin HTML-indəki 'Digər satıcıların qiymətləri' siyahısından təklifləri oxuyur."""
    out, count = [], re.search(r'"offerCount":\s*(\d+)', html) or re.search(r'itemprop="offerCount"[^>]*content="(\d+)"', html)
    items = re.findall(r'<li[^>]*data-info="item-other-seller-list"[^>]*data-id="([0-9a-fA-F-]{36})"(.*?)</li>', html, re.S)
    for oid, block in items:
        pm = re.search(r'data-info="item-desc-price-new"[^>]*>\s*([\d.,]+)', block)
        sm = re.search(r'sellers-item-seller"[^>]*>\s*(?:<[^>]+>\s*)*([^<]+?)\s*<', block)
        if pm:
            out.append({"offer_id": oid, "price": float(pm.group(1).replace(",", ".")), "supplier_id": "", "seller": sm.group(1) if sm else ""})
    if not out or (count and int(count.group(1)) != len(out)):
        return []
    return out

def nuxt_payload(html):
    m = re.search(r'<script[^>]*id="__NUXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except ValueError:
        return None


def nuxt_resolve_all(arr):
    """Nuxt (devalue) düz massivini açır: hər dəyər indeksdir, massivin başında 'ShallowReactive' kimi etiket ola bilər."""
    memo = {}
    def res(i, depth=0):
        if depth > 200:
            return None
        if isinstance(i, bool) or not isinstance(i, int):
            return i
        if i < 0:
            return None
        if i in memo:
            return memo[i]
        memo[i] = None  # dövrə qarşı
        v = arr[i] if i < len(arr) else None
        if isinstance(v, dict):
            out = {k: res(x, depth + 1) for k, x in v.items()}
        elif isinstance(v, list):
            if v and isinstance(v[0], str) and v[0] in ("ShallowReactive", "Reactive", "Ref", "ShallowRef"):
                out = res(v[1], depth + 1) if len(v) > 1 else None
            elif v and isinstance(v[0], str) and v[0] in ("Set",):
                out = [res(x, depth + 1) for x in v[1:]]
            else:
                out = [res(x, depth + 1) for x in v]
        else:
            out = v
        memo[i] = out
        return out
    return res

def parse_nuxt_offers(html):
    arr = nuxt_payload(html)
    if not isinstance(arr, list):
        return []
    res = nuxt_resolve_all(arr)
    found = {}
    # hər massiv elementini yoxla: uuid, retail_price, supplier_id olan obyektləri tap
    for idx in range(len(arr)):
        raw = arr[idx]
        if not isinstance(raw, dict):
            continue
        if not all(k in raw for k in ("uuid", "retail_price", "supplier_id")):
            continue
        d = res(idx)
        price = d.get("retail_price")
        supplier = d.get("supplier_id")
        oid = d.get("uuid")
        if isinstance(price, (int, float)) and price and supplier and oid:
            seller = d.get("seller")
            sname = seller.get("name") if isinstance(seller, dict) else ""
            found[str(oid)] = {"offer_id": str(oid), "price": float(price), "supplier_id": str(supplier), "seller": sname or ""}
    return list(found.values())

def parse_offers(html):
    nux = parse_nuxt_offers(html)
    tot = re.search(r'"offerCount":\s*(\d+)', html)
    if nux and (tot is None or int(tot.group(1)) == len(nux)):
        return nux  # Birmarket indi satıcıları __NUXT_DATA__ JSON-unda göndərir
    """Məhsul səhifəsindəki bütün satıcı təkliflərini qaytarır; natamam oxunsa boş siyahı."""
    m = re.search(r'window\.__UMICO__=\(function\(([^)]*)\)\{(.*?)</script>', html, re.S)
    if not m:
        return []
    names, rest = m.group(1).split(","), m.group(2)
    cut = rest.rfind("}(")
    if cut < 0:
        return []
    body = rest[:cut]
    args = rest[cut + 2:].rstrip().rstrip(";").rstrip()
    if not args.endswith("))"):
        return []
    env = dict(zip(names, split_js_args(args[:-2])))

    def value(tok):
        tok = env.get(tok, tok).strip()
        try:
            return json.loads(tok)
        except ValueError:
            try:
                return float(tok)
            except ValueError:
                return None

    val = r'("(?:[^"\\]|\\.)*"|[\w$.]+)'
    pattern = (r'\{uuid:' + val + r',installment_enabled:(?:(?!\{uuid:).){0,800}?retail_price:' + val +
               r',supplier_id:' + val + r',seller:\{(?:(?!\{uuid:).){0,800}?allow_qty:')
    offers = {}
    for o in re.finditer(pattern, body, re.S):
        price, supplier = value(o.group(2)), value(o.group(3))
        if price and supplier:
            offers[o.group(1)] = {"price": float(price), "supplier_id": str(supplier), "offer_id": o.group(1)}
    total = re.search(r'"offerCount":\s*(\d+)', html)
    if not offers and (total is None or int(total.group(1)) == 1):
        d = re.search(r'default_offer=\{uuid:' + val + r',(?:(?!\{uuid:).){0,800}?retail_price:' + val + r',supplier_id:' + val, body, re.S)
        if d and value(d.group(2)) and value(d.group(3)):
            oid = str(value(d.group(1)) or d.group(1)).strip('"')
            offers[oid] = {"price": float(value(d.group(2))), "supplier_id": str(value(d.group(3))), "offer_id": oid}
    if total and int(total.group(1)) != len(offers):
        return []
    if offers:
        return list(offers.values())
    return parse_offers_dom(html)

def parse_competitors(url, own_uuids, my_uuid, my_offer=""):
    info = {"own_price": 0.0, "competitors": []}
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
               "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8", "Accept-Language": "az,en;q=0.9"}
    try:
        resp = None
        for attempt in range(3):
            resp = requests.get(url, headers=headers, timeout=15)
            if resp.status_code not in (429, 500, 502, 503, 504):
                break
            time.sleep(1.5 * (attempt + 1))
        if resp.status_code != 200:
            info["error"] = f"Məhsul səhifəsi açılmadı (HTTP {resp.status_code})"
            return info
        html = resp.content.decode("utf-8", errors="replace")
        offers = parse_offers(html)
        mine_ids = {my_offer} if my_offer else set()
        is_mine = lambda o: o.get("offer_id") in mine_ids or (o["supplier_id"] and o["supplier_id"] == my_uuid)
        info["competitors"] = sorted({o["price"] for o in offers if not is_mine(o) and o["supplier_id"] not in own_uuids})
        mine = [o["price"] for o in offers if is_mine(o)]
        if not offers:
            count = re.search(r'"offerCount":\s*(\d+)', html)
            title = re.search(r"<title>(.*?)</title>", html, re.S)
            info["error"] = (f"Satıcılar oxunmadı ({len(html) // 1024} KB, data: {'var' if '__UMICO__' in html else 'yox'}, "
                             f"satıcı sayı: {count.group(1) if count else '?'}, default: {'var' if 'default_offer=' in html else 'yox'}, "
                             f"other-list: {'var' if 'item-other-seller-list' in html else 'yox'}, "
                             f"başlıq: {title.group(1).strip()[:30] if title else '?'})")
        elif not mine:
            info["error"] = f"Satıcı siyahısında mağazanız yoxdur ({len(offers)} satıcı)"
        else:
            info["own_price"] = min(mine)
    except Exception as e:
        info["error"] = f"Səhifə xətası: {type(e).__name__}"
    return info

OLD_PRICE_MARKUP = 1.20  # üstü xətli qiymət endirimli qiymətdən bu qədər çox olur

def update_price_api(token, uuid, offer_id, new_price):
    token = token.replace("Bearer ", "", 1)
    try:
        if float(new_price) <= 0:
            return False, "Qiymət sıfır ola bilməz"
        s = requests.Session()
        # stok və köhnə qiymət dəyişməsin deyə göndərməzdən əvvəl təzə oxunur
        o = find_offer(s, token, uuid, offer_id)
        if not o or o.get("qty") is None or not o.get("sku"):
            return False, "Təklif tapılmadı"
        body = {"retail_price": num(new_price), "qty": num(o["qty"]), "sku": o["sku"], "deleted": False,
                "old_price": num(round(float(new_price) + OLD_PRICE_MARKUP, 2))}
        raw = json.dumps({"method": "put", "path": f"/product_offers/{o['id']}", "prefix": "bbu/v1", "query": {}, "body": body}, separators=(',', ':'))
        pad = lambda: ''.join(random.choices(string.ascii_letters + string.digits, k=3))
        r = s.post("https://business.umico.az/api/op", data=(pad() + base64.b64encode(raw.encode()).decode() + pad()).encode(), timeout=20, headers={
            "Authorization": token,
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Content-Type": "text/plain;charset=UTF-8",
            "Accept-Language": "az",
            "Origin": "https://business.umico.az",
            "Referer": "https://business.umico.az/account/products/my"
        })
        return r.status_code in (200, 201, 204), f"HTTP {r.status_code}"
    except Exception as e:
        return False, str(e)

def update_offer_api(token, uuid, offer_id, delta=None, qty=None):
    """Təklifin qalığını Birmarketdə dəyişir (qiymət, sku olduğu kimi qalır). Qaytarır: (ok, msg, yeni_qalıq)."""
    token = token.replace("Bearer ", "", 1)
    try:
        s = requests.Session()
        o = find_offer(s, token, uuid, offer_id)
        if not o or not o.get("sku") or o.get("retail_price") is None or o.get("qty") is None:
            return False, "Təklif tapılmadı", None
        cur = float(o["qty"])
        new = float(qty) if qty is not None else max(0.0, cur + float(delta or 0))
        body = {"retail_price": num(o["retail_price"]), "qty": num(new), "sku": o["sku"], "deleted": False}
        if o.get("old_price") is not None:
            body["old_price"] = num(o["old_price"])
        raw = json.dumps({"method": "put", "path": f"/product_offers/{o['id']}", "prefix": "bbu/v1", "query": {}, "body": body}, separators=(',', ':'))
        pad = lambda: ''.join(random.choices(string.ascii_letters + string.digits, k=3))
        r = s.post("https://business.umico.az/api/op", data=(pad() + base64.b64encode(raw.encode()).decode() + pad()).encode(), timeout=20, headers={
            "Authorization": token,
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Content-Type": "text/plain;charset=UTF-8",
            "Accept-Language": "az",
            "Origin": "https://business.umico.az",
            "Referer": "https://business.umico.az/account/products/my"
        })
        ok = r.status_code in (200, 201, 204)
        return ok, f"HTTP {r.status_code}", new
    except Exception as e:
        return False, str(e), None

def send_daily_digest():
    """Hər gün Bakı vaxtı 09:00-da admin_email-ə qısa icmal göndərir (SMTP quraşdırılıbsa)."""
    ae, sp, sn = get_setting("admin_email"), get_setting("smtp_pass"), get_setting("site_name", "Birmarket Qiymət Patrulu")
    if not (ae and sp):
        return False
    conn = get_db()
    admin = conn.execute("SELECT * FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()
    low = conn.execute("SELECT name, qty FROM products_v2 WHERE qty IS NOT NULL AND qty > 0 AND qty < 5 AND active=1 ORDER BY qty LIMIT 20").fetchall() if admin else []
    changes = conn.execute("SELECT COUNT(*) AS n FROM price_history WHERE at >= NOW() - INTERVAL '1 day'").fetchone()['n'] if admin else 0
    conn.close()
    if not admin:
        return False
    d = dash_data(dict(admin))
    k = d["kpi"]
    lines = [
        f"{sn} — gündəlik icmal ({datetime.now().strftime('%d.%m.%Y')})",
        "",
        f"Son 30 gün sifariş: {k['sales']['v']}, gəlir: {k['revenue']['v']:.2f} ₼, ləğv: {k['cancelled']['v']}",
        f"Son 24 saatda qiymət dəyişikliyi: {changes}",
        "",
        "Az qalan məhsullar (5-dən az):",
    ] + ([f"  • {r['name'][:60]} — {int(r['qty'])} ədəd" for r in low] or ["  yoxdur"])
    try:
        msg = MIMEText("\n".join(lines), _charset="utf-8")
        msg["Subject"], msg["From"], msg["To"] = f"{sn}: gündəlik icmal", ae, ae
        with smtplib.SMTP_SSL('smtp.gmail.com', 465, timeout=15) as smtp:
            smtp.login(ae, sp)
            smtp.send_message(msg)
        return True
    except Exception as e:
        print("Gündəlik icmal göndərilmədi:", e)
        return False

def check_subs():
    conn = get_db()
    today = datetime.now().date()
    ae, sp, sn = get_setting("admin_email"), get_setting("smtp_pass"), get_setting("site_name")
    for u in conn.execute("SELECT * FROM users WHERE role='client' AND is_active=1").fetchall():
        if not u['expires_at']:
            continue
        days = (datetime.strptime(u['expires_at'], "%Y-%m-%d").date() - today).days
        if days < 0:
            conn.execute("UPDATE users SET is_active=0 WHERE id=?", (u['id'],))
        elif days <= 2 and u['notified_2d'] == 0:
            if ae and sp:
                try:
                    msg = MIMEText(f"'{u['username']}' müştərisinin {sn} abunəliyinə {days} gün qalıb ({u['expires_at']}).")
                    msg['Subject'], msg['From'], msg['To'] = f"Abunəlik: {u['username']}", ae, ae
                    with smtplib.SMTP_SSL('smtp.gmail.com', 465, timeout=10) as s:
                        s.login(ae, sp)
                        s.send_message(msg)
                    conn.execute("UPDATE users SET notified_2d=1 WHERE id=?", (u['id'],))
                except Exception as e:
                    print("Bildiriş göndərilmədi:", e)
    conn.commit()
    conn.close()
SUPPORT_PHONE = os.environ.get("SUPPORT_PHONE", "+994512407070")
PAYMENT_LINK = os.environ.get("PAYMENT_LINK", "https://cb.birbank.business/pay/465430e5979c4cb9adfbc8e56230f971")
REGISTERED_MSG = "Sorğunuz qeydə alındı. Abunəliyi ödədikdən sonra admin ödənişi təsdiqləyəcək; təsdiqdən sonra həmin Birmarket giriş məlumatları ilə yenidən daxil olun."
BIRMARKET_NOTIF_URL = os.environ.get("BIRMARKET_NOTIF_URL", "")  # Birmarket satıcı kabinetində bildirişlər səhifəsinin linki
BLOCKED_MSG = f"Hesabınız Baş ofis tərəfindən bloklandı. {SUPPORT_PHONE} WhatsApp nömrəsinə mağaza logininizi yazmağınız xahiş olunur."
EXPIRED_MSG = "Abunəliyinizin müddəti bitib. Abunəliyi yeniləmək üçün ödəniş edin, ödənişdən sonra admin təsdiqləyəcək və həmin giriş məlumatları ilə yenidən daxil ola biləcəksiniz."

def today_str():
    return datetime.now().strftime("%Y-%m-%d")

def inactive_message(u):
    if not u.get('expires_at'):
        return REGISTERED_MSG
    return EXPIRED_MSG if u['expires_at'] < today_str() else BLOCKED_MSG

BM_LOGIN = re.compile(r"^\+?(\d{9,15})-\d+$")
login_attempts = {}  # IP -> son cəhdlərin vaxtı

SEC_SENT = {}  # (ip, səbəb) -> son göndərilmə vaxtı

def log_event(kind, message="", client_id=None, days=0, ok=1):
    """Admin tarixçəsi: giriş/çıxış, ödəniş, bloklama, xəta. Xəta olsa belə əsas axını pozmur."""
    try:
        conn = get_db()
        cname = ""
        if client_id:
            r = conn.execute("SELECT username FROM users WHERE id=?", (client_id,)).fetchone()
            cname = r['username'] if r else ""
        conn.execute("INSERT INTO activity_log (kind, client_id, client_name, days, message, ok) VALUES (?, ?, ?, ?, ?, ?)",
                     (kind, client_id, cname, int(days or 0), str(message)[:500], 1 if ok else 0))
        conn.commit()
        conn.close()
    except Exception as e:
        print("Log yazılmadı:", e)

def security_alert(reason):
    """Şübhəli fəaliyyət: admin Telegram-a dərhal bildiriş (eyni IP+səbəb üçün 30 dəqiqədə bir dəfə)."""
    try:
        ip = request.headers.get("CF-Connecting-IP") or client_ip()
        key = (ip, reason)
        now = time.time()
        if now - SEC_SENT.get(key, 0) < 1800:
            return
        SEC_SENT[key] = now
        country = request.headers.get("CF-IPCountry") or "naməlum"
        text = (f"🚨 Təhlükəsizlik xəbərdarlığı\n\nSəbəb: {reason}\nIP: {ip}\nÖlkə: {country}\n"
                f"Yol: {request.path}\nUA: {(request.headers.get('User-Agent') or '')[:120]}\n"
                f"Vaxt: {datetime.utcnow().strftime('%d.%m.%Y %H:%M')} UTC")
        threading.Thread(target=tg_notify_admins, args=(text,), daemon=True).start()
    except Exception as e:
        print("security_alert xətası:", e)

def too_many_attempts():
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[-1].strip()
    recent = [t for t in login_attempts.get(ip, []) if time.time() - t < 600]
    login_attempts[ip] = recent + [time.time()]
    blocked = len(recent) >= 8
    if blocked:
        security_alert("çoxlu uğursuz giriş cəhdi")
    return blocked

def find_store_owner(conn, bm_login, uuid):
    return conn.execute("SELECT s.id AS store_id, u.id AS user_id, u.role, u.is_active, u.expires_at FROM stores_v2 s JOIN users u ON u.id = s.user_id WHERE s.bm_login=? OR s.merchant_uuid=? ORDER BY (u.role='admin') DESC, s.id LIMIT 1", (bm_login, uuid)).fetchone()

def notify_admin_new_request(bm_login, store_name):
    """Yeni mağaza sorğusu gələndə admin_email-ə dərhal e-poçt göndərir (SMTP quraşdırılıbsa)."""
    ae, sp, sn = get_setting("admin_email"), get_setting("smtp_pass"), get_setting("site_name", "Birmarket Qiymət Patrulu")
    if not (ae and sp):
        return
    try:
        msg = MIMEText(f"Yeni mağaza sorğusu\n\nMağaza: {store_name}\nBirmarket login: {bm_login}\n\nAdmin panelində 'Təsdiq et +30g' düyməsi ilə aktivləşdirin.", _charset="utf-8")
        msg["Subject"], msg["From"], msg["To"] = f"{sn}: yeni sorğu — {store_name}", ae, ae
        with smtplib.SMTP_SSL('smtp.gmail.com', 465, timeout=15) as smtp:
            smtp.login(ae, sp)
            smtp.send_message(msg)
    except Exception as e:
        print("Sorğu bildirişi göndərilmədi:", e)

PENDING_PING = {}  # bm_login -> son bildiriş vaxtı (spam olmasın)

def birmarket_login(bm_login, bm_password):
    """Müştəri girişi: şifrəni Birmarket yoxlayır. (user_id, mesaj) qaytarır."""
    res = login_and_sync_birmarket(bm_login, bm_password)
    if not res["ok"]:
        raw = str(res.get("msg") or "")
        print("Birmarket giriş xətası:", raw[:300])
        if "429" in raw or "rate" in raw.lower():
            return None, "Birmarket hazırda çox sorğu qəbul edir. Bir neçə dəqiqə sonra yenidən cəhd edin."
        return None, f"Birmarket girişi alınmadı: {raw}"
    conn = get_db()
    try:
        owner = find_store_owner(conn, bm_login, res["uuid"])
        if owner and owner['role'] == 'admin':
            return None, "Bu mağaza admin hesabına bağlıdır, admin ünvanından daxil olun."
        if owner:
            uid, sid, active = owner['user_id'], owner['store_id'], owner['is_active']
            conn.execute("UPDATE stores_v2 SET bm_login=?, bm_password=?, bearer_token=?, name=COALESCE(?, name) WHERE id=?", (bm_login, enc(bm_password), res["token"], (res["store_name"] if res.get("name_ok") else None), sid))
        else:
            # yeni müştəri ödəniş edib admin aktivləşdirənə qədər deaktiv qalır
            phone = BM_LOGIN.match(bm_login).group(1)
            random_pw = base64.urlsafe_b64encode(os.urandom(18)).decode()
            uid = conn.execute("INSERT INTO users (username, password, role, whatsapp, is_active, expires_at) VALUES (?, ?, 'client', ?, 0, NULL) RETURNING id",
                (bm_login, random_pw, phone)).fetchone()['id']
            sid = conn.execute("INSERT INTO stores_v2 (user_id, name, bm_login, bm_password, merchant_uuid, bearer_token) VALUES (?, ?, ?, ?, ?, ?) RETURNING id",
                (uid, res["store_name"], bm_login, enc(bm_password), res["uuid"], res["token"])).fetchone()['id']
            active = 0
        save_synced_items(conn, uid, sid, res["items"])
        conn.commit()
    finally:
        conn.close()
    if not active:
        if owner:
            # artıq qeydiyyatda olan, hələ təsdiqlənməmiş müştəri yenidən daxil olmağa çalışır
            now = time.time()
            if now - PENDING_PING.get(bm_login, 0) > 1800:
                PENDING_PING[bm_login] = now
                tg_msg = f"🔁 Təsdiq gözləyən müştəri yenidən daxil olmağa çalışır\n\nMağaza: {res['store_name']}\nLogin: {bm_login}\n\nÖdənişi yoxlayıb təsdiqləyin."
                threading.Thread(target=tg_notify_admins, args=(tg_msg, [[("👥 Müştərilər", "cls")]]), daemon=True).start()
        if not owner:
            threading.Thread(target=notify_admin_new_request, args=(bm_login, res["store_name"]), daemon=True).start()
            tg_msg = f"🆕 Yeni müştəri qeydiyyatı\n\nMağaza: {res['store_name']}\nLogin: {bm_login}\nTelefon: {phone}\n\nÖdəniş olunandan sonra təsdiqləyin."
            threading.Thread(target=tg_notify_admins, args=(tg_msg, [[("👥 Müştərilər", "cls")]]), daemon=True).start()
        return None, inactive_message(owner or {})
    return uid, ""

@app.route('/login', methods=['POST'])
def login():
    name, pwd = request.form['username'].strip(), request.form['password'].strip()
    is_admin_dom = "birbotadmin" in request.host.lower()
    if too_many_attempts():
        flash("Çox sayda cəhd edildi, 10 dəqiqə sonra yoxlayın.")
        return redirect(url_for('index'))
    conn = get_db()
    u = conn.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone()
    conn.close()
    if u and not password_ok(u['password'], pwd):
        u = None
    if not u and not is_admin_dom and BM_LOGIN.match(name):
        uid, message = birmarket_login(name, pwd)
        if uid:
            session.clear()
            session['user_id'] = uid
            session.permanent = True
            log_event('giriş', f"{name} daxil oldu", uid)
        else:
            log_event('giriş xətası', f"{name}: {message}", ok=0)
            flash(message)
    elif not u:
        log_event('giriş xətası', f"{name}: yanlış login və ya şifrə", ok=0)
        flash("Login və ya şifrə yanlışdır!")
    elif is_admin_dom and u['role'] != 'admin':
        flash("Bu ünvan yalnız Admin üçündür!")
    elif not is_admin_dom and u['role'] == 'admin':
        flash("Admin girişi üçün birbotadmin.patrul.llc istifadə edin!")
    elif u['is_active'] == 0:
        flash(inactive_message(u))
    else:
        session.clear()
        session['user_id'] = u['id']
        session.permanent = True
        log_event('giriş', f"{name} daxil oldu", u['id'])
    return redirect(url_for('index'))

@app.context_processor
def domain_flags():
    return {"is_users_domain": "birbotadmin" not in request.host.lower(), "support_phone": SUPPORT_PHONE,
            "support_link": "https://wa.me/" + re.sub(r"\D", "", SUPPORT_PHONE), "pay_link": PAYMENT_LINK, "bm_notif": BIRMARKET_NOTIF_URL}

def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = base64.urlsafe_b64encode(os.urandom(24)).decode()
    return session["_csrf"]

@app.context_processor
def csrf_ctx():
    nav_user = None
    if session.get("user_id"):
        try:
            conn = get_db()
            row = conn.execute("SELECT id, username, role FROM users WHERE id=?", (session["user_id"],)).fetchone()
            if row:
                st = conn.execute("SELECT name FROM stores_v2 WHERE user_id=? ORDER BY id LIMIT 1", (row["id"],)).fetchone()
                if row["role"] == "admin":
                    display = row["username"]
                else:
                    display = (st["name"] if st and st["name"] else row["username"])
                nav_user = {"id": row["id"], "username": row["username"], "role": row["role"], "display": display}
            conn.close()
        except Exception:
            nav_user = None
    admin_tokens = []
    if nav_user and nav_user.get("role") == "admin":
        try:
            gh = dec(get_setting("github_token_enc", "") or "")
            if os.environ.get("TELEGRAM_BOT_TOKEN", ""):
                admin_tokens.append({"name": "Admin Telegram bot tokeni", "value": os.environ.get("TELEGRAM_BOT_TOKEN", "")})
            if gh:
                admin_tokens.append({"name": "GitHub tokeni (Düzəlt)", "value": gh})
            conn = get_db()
            try:
                for r in conn.execute("SELECT username, tg_token FROM users WHERE role='client' AND tg_token<>'' ORDER BY id").fetchall():
                    v = dec(r["tg_token"]) or ""
                    if v:
                        admin_tokens.append({"name": f"Telegram bot: {r['username']}", "value": v})
            finally:
                conn.close()
        except Exception:
            pass
    return {"csrf_token": csrf_token, "nav_user": nav_user, "admin_tokens": admin_tokens}

BAD_AGENTS = re.compile(r"(curl|wget|httrack|scrapy|python-requests|python-urllib|aiohttp|libwww|nikto|sqlmap|masscan|nmap|zgrab|headlesschrome|phantomjs|selenium|puppeteer|playwright|webcopier|teleport|offline explorer|sitesucker|webzip|website extractor)", re.I)
_hits = {}

def client_ip():
    return (request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0] or "?").strip()

# internet skanerləri (PHP/ehtiyat fayl/konfiq axtaranlar): saytda belə yol yoxdur — səssiz 404, xəbərdarlıq və limit sayılmır
SCANNER_PATHS = re.compile(r"(\.(php\d?|phtml|bak|old|orig|save|sql|zip|tar|gz|7z|rar|asp|aspx|jsp|cgi|env|git|svn|ini|log|swp)(/|$))|(/(wp-|wordpress|phpmyadmin|cgi-bin|\.git|\.env|\.aws|\.ssh|\.svn|xmlrpc|vendor/|actuator|boaform|HNAP1|autodiscover))", re.I)

@app.before_request
def shield():
    """Skreyper/botlar, həddindən çox sorğu və CSRF-dən qoruma."""
    if request.path.startswith("/static") or request.path == "/healthz":
        return None
    if SCANNER_PATHS.search(request.path):
        return "", 404
    if BAD_AGENTS.search(request.headers.get("User-Agent", "")):
        security_alert("şübhəli bot / skreyper (User-Agent)")
        return "Qadağandır", 403
    ip, now = client_ip(), time.time()
    arr = [t for t in _hits.get(ip, []) if now - t < 60]
    arr.append(now)
    _hits[ip] = arr
    if len(_hits) > 5000:
        for k in [k for k, v in _hits.items() if not v or now - v[-1] > 60]:
            _hits.pop(k, None)
    if len(arr) > 240:
        security_alert("dəqiqədə 240-dan çox sorğu (DDoS / skreyper ehtimalı)")
        return "Çox sorğu. Bir az gözləyin.", 429
    if request.method == "POST" and not request.path.startswith("/telegram/"):
        tok = request.form.get("_csrf") or request.headers.get("X-CSRF", "")
        if not tok or not hmac.compare_digest(tok, session.get("_csrf", "")):
            if request.headers.get("X-Requested-With") == "fetch":
                # fetch sorğusu yönləndirməni izləyib HTML alırdı — aydın JSON xəta qaytarırıq
                return jsonify({"ok": False, "msg": "Səhifə köhnəlib. Səhifəni yeniləyib yenidən cəhd edin."}), 400
            flash("Səhifə köhnəlib, yenidən cəhd edin.")
            return redirect(url_for("index"))

@app.before_request
def block_foreign_posts():
    origin = request.headers.get("Origin")
    if request.method == "POST" and origin and urlparse(origin).netloc.lower() != request.host.lower():
        security_alert("başqa saytdan POST sorğusu (CSRF cəhdi ehtimalı)")
        return "Qadağandır", 403

@app.after_request
def security_headers(resp):
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Permissions-Policy"] = "camera=(self), microphone=(), geolocation=(), payment=()"
    resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    resp.headers["Content-Security-Policy"] = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: https://strgimgr.umico.az; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'; object-src 'none'")
    if request.is_secure or os.environ.get("RENDER"):
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    return resp

def whatsapp_link(client, site_name):
    phone = re.sub(r"\D", "", client.get('whatsapp') or "")
    if phone.startswith("0"):
        phone = "994" + phone.lstrip("0")
    if not phone:
        return ""
    text = f"Salam! {site_name} abunəliyinizin vaxtı {client['expires_at']} tarixində bitir. Botun işləməsi üçün ödənişi etməyinizi xahiş edirik."
    return f"https://wa.me/{phone}?text={quote(text)}"

@app.route('/logout')
def logout():
    uid = session.get('user_id')
    if uid:
        log_event('çıxış', 'Sistemdən çıxdı', uid)
    session.clear()
    return redirect(url_for('index'))

@app.route('/healthz')
def healthz():
    return 'ok', 200, {'Content-Type': 'text/plain', 'Cache-Control': 'no-store'}

# Sayt səhifələri: hər menyu bəndi ayrı URL-dədir (landing.html-dən ayrılıb templates/site/ altında)
SITE_PAGES = {
    "xususiyyetler": "site/xususiyyet.html",
    "panel": "site/panel.html",
    "nece-isleyir": "site/nece.html",
    "xidmetler": "site/xidmetler.html",
    "xidmet/bot": "site/xidmet_bot.html",
    "xidmet/panel": "site/xidmet_panel.html",
    "xidmet/qeydiyyat": "site/xidmet_qeydiyyat.html",
    "xidmet/anbar": "site/xidmet_anbar.html",
    "paylasimlar": "site/paylasimlar.html",
    "haqqimizda": "site/haqqimizda.html",
    "elaqe": "site/elaqe.html",
    "suallar": "site/suallar.html",
}
def _site_view(tpl):
    def view():
        return render_template(tpl, site_name=get_setting("site_name", "Birmarket Qiymət Patrulu"))
    return view
for _slug, _tpl in SITE_PAGES.items():
    app.add_url_rule('/' + _slug, endpoint='site_' + _slug.replace('/', '_'), view_func=_site_view(_tpl))

# Saytın əlaqə formu: mesaj admin-in Telegram-ına gedir (public, IP üzrə limitlidir)
_contact_hits = {}
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
@app.route('/contact', methods=['POST'])
def site_contact():
    ip, now = client_ip(), time.time()
    recent = [t for t in _contact_hits.get(ip, []) if now - t < 600]
    if len(recent) >= 5:
        return jsonify({"ok": False, "msg": "Çox müraciət göndərilib. Bir neçə dəqiqə sonra yenidən cəhd edin."}), 429
    name = (request.form.get('name') or '').strip()[:80]
    email = (request.form.get('email') or '').strip()[:120]
    phone = (request.form.get('phone') or '').strip()[:30]
    message = (request.form.get('message') or '').strip()[:1000]
    if not name or not message or not _EMAIL_RE.match(email):
        return jsonify({"ok": False, "msg": "Ad, e-poçt və mesaj düzgün doldurulmalıdır."}), 400
    _contact_hits[ip] = recent + [now]
    text = f"📩 Saytdan yeni müraciət\n\nAd: {name}\nE-poçt: {email}\nTelefon: {phone or '—'}\n\n{message}"
    threading.Thread(target=tg_notify_admins, args=(text,), daemon=True).start()
    return jsonify({"ok": True, "msg": "Müraciətiniz uğurla göndərildi"})

@app.route('/')
def index():
    sn = get_setting("site_name", "Birmarket Qiymət Patrulu")
    is_admin_dom = "birbotadmin" in request.host.lower()
    if 'user_id' not in session:
        if not is_admin_dom:
            return render_template("landing.html", site_name=sn)
        return render_template("index.html", user=None, site_name=sn, is_admin_domain=is_admin_dom)
    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE id=?", (session['user_id'],)).fetchone()
    if not user or user['is_active'] == 0:
        session.clear()
        if user:
            flash(inactive_message(user))
        if not is_admin_dom:
            return render_template("landing.html", site_name=sn)
        return render_template("index.html", user=None, site_name=sn, is_admin_domain=is_admin_dom)
    stores = conn.execute("SELECT * FROM stores_v2 WHERE user_id=?", (user['id'],)).fetchall()
    ensure_manual_col()
    products = conn.execute("SELECT p.*, s.name as store_name FROM products_v2 p JOIN stores_v2 s ON p.store_id = s.id WHERE p.user_id=? ORDER BY p.id DESC", (user['id'],)).fetchall()
    clients = conn.execute("SELECT * FROM users WHERE role='client'").fetchall() if user['role'] == 'admin' else []
    cat_count = conn.execute("SELECT COUNT(*) as cnt FROM categories").fetchone()['cnt']
    soon_date = (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%d")
    store_requests = conn.execute("SELECT s.id, s.name, s.bm_login, s.approved, s.expires_at, u.username, u.whatsapp FROM stores_v2 s JOIN users u ON u.id = s.user_id WHERE u.role='client' AND (s.approved=0 OR s.expires_at <= ?)", (soon_date,)).fetchall() if user['role'] == 'admin' else []
    conn.close()
    for r in store_requests:
        r['wa_link'] = whatsapp_link(r, sn) if r['approved'] else ""
    soon = (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%d")
    expiring = [c for c in clients if c['expires_at'] and c['expires_at'] <= soon]
    # eyni müştəri həm mağaza, həm müştəri sətri ilə təkrar görünməsin (aktiv müştəri üçün müştəri sətri kifayətdir)
    active_expiring = {c['username'] for c in expiring if c['is_active']}
    store_requests = [r for r in store_requests if not (r['approved'] and r['username'] in active_expiring)]
    for c in clients:
        c['wa_link'] = whatsapp_link(c, sn)
    days_left = None
    if user['role'] == 'client' and user['expires_at']:
        days_left = (datetime.strptime(user['expires_at'], "%Y-%m-%d").date() - datetime.now().date()).days
    sc = {"ok": 0, "limit": 0, "nocost": 0, "err": 0, "wait": 0}
    for p in products:
        if p.get('off_sale') or (p['qty'] or 0) <= 0:
            continue  # qalıq 0 / satışdan çıxarılıb — gizlənir, sayğaclara düşmür
        stt = p['last_status'] or ''
        if not (p['cost_price'] or 0) > 0:
            # maya real olaraq yazılmayıb — status-a yox, bazadakı dəyərə görə sayılır
            sc["nocost"] += 1
        elif stt == '1-ci yerdədir':
            sc["ok"] += 1
        elif stt == 'Alt limitdədir':
            sc["limit"] += 1
        elif stt == 'Xəta' or stt == 'Oxunmadı':
            sc["err"] += 1
        else:
            sc["wait"] += 1  # rəqib tapılmadı, mağaza siyahıda yoxdur və s. — xəta deyil
    client_logs = {}
    if user['role'] == 'admin':
        lc = get_db()
        for r in lc.execute("SELECT * FROM activity_log WHERE client_id IS NOT NULL ORDER BY at DESC LIMIT 5000").fetchall():
            lst = client_logs.setdefault(r['client_id'], [])
            if len(lst) < 30:
                lst.append(r)
        lc.close()
    return render_template("index.html", status_counts=sc, store_requests=store_requests, today=datetime.now().strftime("%Y-%m-%d"), days_left=days_left, loop_status=get_setting("loop_status", "hələ başlamayıb"), auto_on=os.environ.get("AUTO_RUN", "1") != "0", expiring=expiring, user=user, stores=stores, products=products, clients=clients, client_logs=client_logs, cat_count=cat_count, cat_up=get_setting("cat_upload_at", ""), cat_up_n=get_setting("cat_upload_n", ""), c1_up=get_setting("c1_upload_at", ""), c1_db_n=_barcode_cost_count(session["user_id"]), c1_up_n=get_setting("c1_upload_n", ""), c1_msg=get_setting("c1_msg", ""), site_name=sn, admin_email=get_setting("admin_email"), has_smtp=bool(get_setting("smtp_pass")), tariff_status=get_setting("tariff_status", "hələ yoxlanmayıb"), is_admin_domain=is_admin_dom)

# Sifarişlər yalnız oxunur və bazada saxlanılmır (alıcı məlumatları toplanmır)
NEW_ORDER_STATES = ["PARTNER_CONFIRMATION", "CLARIFICATION_WITH_CUSTOMER", "CUSTOMER_CLARIFICATION_OBTAINED"]
PACKING_STATES = ["ON_PACKING"]
PICKUP_STATES = ["READY_FOR_PICKUP"]
TRANSIT_STATES = ["ON_THE_WAY_TO_DC", "STORAGE_AT_DC", "ON_DELIVERY"]
PUDO_STATES = ["ON_PUDO"]
RETURN_STATES = ["RETURNING"]
ORDER_VIEWS = {"new": ("Yeni", NEW_ORDER_STATES), "packing": ("Qablaşdırmada", PACKING_STATES), "pickup": ("Təhvilə", PICKUP_STATES),
    "transit": ("Yolda", TRANSIT_STATES), "pudo": ("PUDO", PUDO_STATES),
    "delivered": ("Çatdırılıb", ["DELIVERED"]), "cust": ("Müştəri imtina", ["CANCELLED_BY_CUSTOMER"]), "mine": ("Satıcı imtina", ["CANCELLED_BY_MARKETPLACE"]),
    "returning": ("Qaytarılır", RETURN_STATES),
    "refusal": ("Çatdırılma imtina", ["CUSTOMER_REFUSAL"]), "logcancel": ("Logistika ləğvi", ["CANCELLED_BY_LOGISTICS"])}
ALL_ORDER_STATES = NEW_ORDER_STATES + PACKING_STATES + PICKUP_STATES + TRANSIT_STATES + PUDO_STATES + RETURN_STATES + \
    ["DELIVERED", "CANCELLED_BY_MARKETPLACE", "CANCELLED_BY_CUSTOMER", "CUSTOMER_REFUSAL", "CANCELLED_BY_LOGISTICS"]

def baku_time(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return (parsed + timedelta(hours=4)).strftime("%d.%m %H:%M")
    except ValueError:
        return ""

def order_kind(code):
    """Sifarişin növü: çatdırılıb, müştəri ləğvi, satıcı ləğvi, imtina, yeni, davam edən."""
    if code == "DELIVERED":
        return "delivered", "Çatdırılıb"
    if code == "CANCELLED_BY_CUSTOMER":
        return "cust", "Müştəri ləğv etdi"
    if code == "CANCELLED_BY_MARKETPLACE":
        return "mine", "Satıcı ləğv etdi"
    if "REFUS" in code:
        return "refused", "İmtina"
    if code in NEW_ORDER_STATES:
        return "new", ""
    return "ok", ""

def parse_order(o, store_name, sid=0):
    state = o.get("state") or {}
    code = state.get("code") or ""
    kind, label = order_kind(code)
    ship = o.get("shipping") or {}
    return {
        "id": o.get("id"), "sid": sid, "code": code,
        "cancel_reason": (o.get("cancel_reason") or {}).get("name") or "" if isinstance(o.get("cancel_reason"), dict) else str(o.get("cancel_reason") or ""),
        "package_id": o.get("package_id") or "",
        "ship_code": (ship.get("method") or {}).get("code") or "",
        "supplier": (o.get("supplier") or {}).get("name") or "",
        "pudo_name": (ship.get("sorting_pudo_point") or {}).get("name") or "",
        "pudo_addr": ", ".join(str(v) for v in (ship.get("address") or {}).values() if isinstance(v, str) and v),
        "customer": (o.get("customer") or {}).get("name") or "",
        "ship_method": (ship.get("method") or {}).get("name") or "",
        "pickup": f"{baku_time(o.get('pickup_to'))} · {o.get('pickup_eta_range') or ''}" if o.get("pickup_to") else "",
        "assembled": baku_time(o.get("assembled_at")) if o.get("assembled_at") else "",
        "to_logistics": baku_time(o.get("given_to_logistics_at")) if o.get("given_to_logistics_at") else "",
        "paid": (o.get("payment_state") or {}).get("name") or "",
        "legal": (o.get("supplier") or {}).get("legal_name") or "",
        "note": o.get("note") or "",
        "store": store_name,
        "number": o.get("number"),
        "created": str(o.get("created_at") or ""),
        "date": baku_time(o.get("created_at")),
        "state": state.get("name") or code,
        "label": label or state.get("name") or code,
        "kind": kind,
        "is_new": code in NEW_ORDER_STATES,
        "cancelled": kind in ("cust", "mine", "refused"),
        "deadline": baku_time(o.get("respond_to") if code in NEW_ORDER_STATES else o.get("assemble_to")) if code in NEW_ORDER_STATES + ["ON_PACKING"] else "",
        "total": o.get("total_amount"),
        "payment": (o.get("payment_method") or {}).get("name") or "",
        "items": [{"name": i.get("product_name") or "", "qty": i.get("quantity"), "price": i.get("price"), "mpn": i.get("mpn") or "", "brand": i.get("brand") or "", "sku": i.get("sku") or "", "offer_id": str(i.get("offer_id") or ""), "img": i.get("image_url") or ""} for i in o.get("line_items") or []]
    }

_ttl_cache = {}
def ttl_get(key, ttl, fn, ok=lambda v: True):
    """Nəticəni ttl saniyə yaddaşda saxlayır; ok() true olanda keşlənir. Birmarket cavabını gözləməmək üçün."""
    now = time.time()
    hit = _ttl_cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    val = fn()
    if ok(val):
        _ttl_cache[key] = (now, val)
    return val

def fetch_orders(st, states, page, per_page=20):
    """Keşli: eyni sifariş səhifəsi 60 saniyə ərzində yenidən Birmarketdən çəkilmir."""
    key = ("orders", st['id'], tuple(states), page, per_page)
    return ttl_get(key, 60, lambda: _fetch_orders_raw(st, states, page, per_page), ok=lambda v: v[2] == "")

def _fetch_orders_raw(st, states, page, per_page=20):
    """Bir mağazanın sifarişləri: (siyahı, səhifə sayı, xəta)."""
    url = f"https://umico.az/mp-order/api/v1/partners/{quote(st['merchant_uuid'], safe='')}/orders"
    params = [("order_state[]", x) for x in states] + [("page", page), ("per_page", per_page), ("order_direction", "desc"), ("include_line_items", "true")]
    token = st['bearer_token'].replace("Bearer ", "", 1)
    try:
        for auth in (token, "Bearer " + token):
            r = requests.get(url, params=params, timeout=20, headers={
                "Authorization": auth, "Accept": "application/json", "Accept-Language": "az", "Content-Language": "az",
                "Origin": "https://business.umico.az", "Referer": "https://business.umico.az/",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            })
            if r.status_code not in (401, 403):
                break
        if r.status_code != 200:
            return [], 1, f"Sifarişlər açılmadı (HTTP {r.status_code})"
        body = r.json()
        pages = int((body.get("meta") or {}).get("total_pages") or 1)
        return [parse_order(o, st['name'], st['id']) for o in body.get("data") or []], pages, ""
    except Exception as e:
        return [], 1, f"Sifariş xətası: {type(e).__name__}"

def get_store_or_404(sid):
    user = current_user()
    conn = get_db()
    st = conn.execute("SELECT * FROM stores_v2 WHERE id=? AND user_id=?", (sid, user['id'])).fetchone()
    conn.close()
    if not st or not store_active(st, datetime.now().strftime("%Y-%m-%d")):
        abort(404)
    return st

def find_order(st, oid):
    for p in (1, 2, 3):
        rows, pages, _ = fetch_orders(st, ALL_ORDER_STATES, p)
        for o in rows:
            if o["id"] == oid:
                return o
        if p >= pages:
            break
    return None

def pickup_orders(st):
    out, p = [], 1
    while p <= 5:
        rows, pages, _ = fetch_orders(st, PICKUP_STATES, p)
        out += rows
        if p >= pages:
            break
        p += 1
    return out

_PDF_FONTS = []
def pdf_fonts():
    if not _PDF_FONTS:
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        d = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
        pdfmetrics.registerFont(TTFont("F", os.path.join(d, "FreeSans.ttf")))
        pdfmetrics.registerFont(TTFont("FB", os.path.join(d, "FreeSansBold.ttf")))
        _PDF_FONTS.append(1)

def pdf_response(buf, name):
    resp = make_response(buf.getvalue())
    resp.headers["Content-Type"] = "application/pdf"
    resp.headers["Content-Disposition"] = f'inline; filename="{name}"'
    return resp

def make_labels_pdf(orders):
    from io import BytesIO
    from reportlab.pdfgen import canvas
    from reportlab.graphics.barcode import code128
    from reportlab.lib import colors
    pdf_fonts()
    buf = BytesIO()
    mm = 2.835
    W, H = 100 * mm, 70 * mm
    c = canvas.Canvas(buf, pagesize=(W, H))
    m = 4 * mm
    for o in orders:
        code = "00" + str(o["number"]) + "-01"
        c.setLineWidth(.8); c.setStrokeColor(colors.black)
        c.rect(m, m, W - 2 * m, H - 2 * m)
        x0, x1 = m, W - m
        rows = [H - m - 9 * mm, H - m - 15 * mm, H - m - 20 * mm, H - m - 34 * mm, H - m - 42 * mm, H - m - 47 * mm, H - m - 51 * mm]
        for y in rows[:-1]:
            c.line(x0, y, x1, y)
        c.setFillColor(colors.HexColor("#e6007e")); c.setFont("FB", 10); c.drawString(x0 + 5, H - m - 7 * mm, "birmarket")
        c.setFillColor(colors.black)
        c.setFont("F", 7)
        c.drawString(x0 + 5, rows[0] - 10, "NonDG"); c.drawRightString(x1 - 5, rows[0] - 10, o.get("ship_code") or "")
        c.setFont("FB", 7); c.drawCentredString(W / 2, rows[1] - 9, (o.get("supplier") or o["store"])[:40])
        c.setFont("FB", 15); c.drawCentredString(W / 2, rows[2] - 17, code)
        c.setFont("F", 9); c.drawCentredString(W / 2, rows[3] - 10, (o.get("pudo_name") or "")[:40])
        c.setFont("F", 5.5); c.drawCentredString(W / 2, rows[4] - 7, (o.get("pudo_addr") or "")[:110])
        c.setFont("F", 6); c.drawString(x0 + 5, rows[5] - 8, o["date"][:5].replace(".", ".") + "." + "")
        c.drawRightString(x1 - 5, rows[5] - 8, str(o["total"]) + " ₼")
        bc = code128.Code128(code, barHeight=11 * mm, barWidth=1.15, quiet=False)
        bc.drawOn(c, x0 + (x1 - x0 - bc.width) / 2, m + 3)
        c.showPage()
    c.save()
    return buf

def make_act_pdf(orders, store_name=None, legal=None):
    from io import BytesIO
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    from reportlab.platypus import Paragraph, Table, TableStyle
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib import colors
    pdf_fonts()
    buf = BytesIO()
    W, H = A4
    c = canvas.Canvas(buf, pagesize=A4)
    sty = ParagraphStyle("p", fontName="F", fontSize=10, leading=12)
    now = datetime.utcnow() + timedelta(hours=4)
    for o in orders:
        c.setFont("F", 14); c.drawCentredString(W / 2, H - 60, "Təhvil-təslim aktı")
        c.setFont("FB", 14); c.drawCentredString(W / 2, H - 78, f"sifariş olunan məhsulun {o['number']}")
        c.setFont("F", 10); c.drawRightString(W - 50, H - 110, now.strftime("%d.%m.%Y"))
        rows = [["№", "Qutu", "Məhsulun adı", "Qiymət, ₼", "Miqdarı, əd", "Yekun qiymət, ₼"]]
        for n, i in enumerate(o["items"], 1):
            q = int(i["qty"] or 0); p = float(i["price"] or 0)
            name = i["name"] + (f"<br/>Model: {i['mpn']}" if i.get("mpn") else "")
            rows.append([n, "00" + str(o["number"]) + "-01", Paragraph(name, sty), f"{p:g}", q, f"{p * q:.2f}".rstrip("0").rstrip(".")])
        t = Table(rows, colWidths=[24, 95, 185, 55, 55, 70])
        t.setStyle(TableStyle([("FONT", (0, 0), (-1, -1), "F", 10), ("FONT", (0, 0), (-1, 0), "FB", 9), ("LINEBELOW", (0, 0), (-1, 0), .6, colors.black),
                               ("VALIGN", (0, 0), (-1, -1), "TOP"), ("ALIGN", (3, 0), (-1, -1), "RIGHT")]))
        tw, th = t.wrapOn(c, W - 100, H)
        y = H - 130 - th
        t.drawOn(c, 50, y)
        y -= 50
        c.setFont("F", 10); c.drawString(50, y, "Satıcı"); c.drawString(330, y, "Kuryer"); c.drawString(330, y - 13, "Birmarket")
        y -= 40
        lp = Paragraph(o.get("legal") or o["store"], sty); lw, lh = lp.wrapOn(c, 240, 60); lp.drawOn(c, 50, y - lh + 10)
        y -= 50
        c.line(50, y, 250, y); c.drawString(52, y - 12, "(hüquqi adı)")
        y -= 45
        c.line(50, y, 130, y); c.drawString(135, y, "/"); c.line(145, y, 290, y)
        c.drawString(60, y - 12, "(imza)"); c.drawString(160, y - 12, "(Məsul şəxsin SAA)")
        c.line(330, y + 15, 410, y + 15); c.drawString(415, y + 15, "/"); c.line(425, y + 15, 545, y + 15)
        c.drawString(340, y + 3, "(imza)"); c.drawString(440, y + 3, "(Kuryerin SAA)")
        c.showPage()
    c.save()
    return buf

@app.route('/orders/<int:sid>/<oid>/act.pdf')
@login_required
def order_act(sid, oid):
    st = get_store_or_404(sid)
    o = find_order(st, oid)
    if not o:
        abort(404)
    return pdf_response(make_act_pdf([o]), f"acceptance_certificate_{o['number']}.pdf")

def put_order_state(st, oid, state):
    """Sifariş statusunu dəyişir: (ok, mesaj)."""
    url = f"https://umico.az/mp-order/api/v1/partners/{quote(st['merchant_uuid'], safe='')}/orders/{quote(oid, safe='')}/state"
    token = st['bearer_token'].replace("Bearer ", "", 1)
    try:
        for auth in (token, "Bearer " + token):
            r = requests.put(url, json={"state": state}, timeout=25, headers={
                "Authorization": auth, "Accept": "application/json", "Content-Type": "application/json", "Accept-Language": "az",
                "Origin": "https://business.umico.az", "Referer": "https://business.umico.az/",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"})
            if r.status_code not in (401, 403):
                break
        if r.status_code in (200, 201, 204):
            # sifariş siyahısı keşdən çıxarılır ki, status dərhal yenilənsin (köhnə "Yeni" qalmasın)
            for k in list(_ttl_cache.keys()):
                if not (isinstance(k, tuple) and k and k[0] == 'wh'):
                    _ttl_cache.pop(k, None)
            return True, "Əməliyyat yerinə yetirildi"
        return False, f"Birmarket qəbul etmədi (HTTP {r.status_code})"
    except Exception as e:
        return False, f"Xəta: {type(e).__name__}"

def order_api(st, method, path, **kw):
    """Birmarket mp-order sorğusu (partner yolu ilə)."""
    url = f"https://umico.az/mp-order/api/v1/partners/{quote(st['merchant_uuid'], safe='')}/{path}"
    token = st['bearer_token'].replace("Bearer ", "", 1)
    for auth in (token, "Bearer " + token):
        r = requests.request(method, url, timeout=25, headers={
            "Authorization": auth, "Accept": "application/json", "Accept-Language": "az",
            "Origin": "https://business.umico.az", "Referer": "https://business.umico.az/",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}, **kw)
        if r.status_code not in (401, 403):
            break
    return r

_wh_cache = {}

def _wh_label(w):
    parts = []
    for k in ("name", "title", "address", "full_address", "description", "city"):
        v = w.get(k)
        if isinstance(v, dict):
            v = ", ".join(str(x) for x in v.values() if isinstance(x, str) and x)
        if isinstance(v, str) and v and v not in parts:
            parts.append(v)
    return " · ".join(parts)[:140] or str(w.get("id"))

def get_warehouses(st):
    """Mağazanın anbarları: ([{id,label}], xəta)."""
    c = _wh_cache.get(st['id'])
    if c and time.time() - c[0] < 600:
        return c[1], ""
    tried = []
    for call in (lambda: order_api_merchant(st, "warehouses", "partner"), lambda: order_api(st, "GET", "warehouses"), lambda: order_api_merchant(st, "warehouses"),
                 lambda: order_api(st, "GET", "pickup-points"), lambda: order_api(st, "GET", "warehouses?per_page=100")):
        try:
            r = call()
        except Exception as e:
            tried.append(type(e).__name__)
            continue
        tried.append(str(r.status_code))
        if r.status_code != 200:
            continue
        try:
            body = r.json()
        except ValueError:
            continue
        data = body.get("data", body) if isinstance(body, dict) else body
        if isinstance(data, dict):
            data = next((v for v in data.values() if isinstance(v, list)), [])
        items = [{"id": w["id"], "label": _wh_label(w)} for w in data or [] if isinstance(w, dict) and w.get("id") and w.get("state", "ACTIVE") == "ACTIVE"]
        if items:
            _wh_cache[st['id']] = (time.time(), items)
            return items, ""
    return [], "Anbar siyahısı oxunmadı (" + ", ".join(tried) + ")"

def store_default_warehouse(sid):
    return get_setting(f"wh_{sid}", "")

def auto_warehouse(st):
    """Avtomatik qəbul üçün anbar: əvvəl saxlanılan standart, yoxsa 'Heydər Əliyev ... Xırdalan' anbarı."""
    wid = store_default_warehouse(st['id'])
    if wid:
        return wid
    items, _ = get_warehouses(st)
    for w in items:
        lab = (w.get("label") or "").lower()
        if "heyd" in lab and "xirdalan" in lab:
            return w["id"]
    return ""

def auto_process_order(st, oid, wid):
    """Sifarişi qəbul et → anbar → qutu → qablaşdırmanı yekunlaşdır → Təhvilə hazırdır."""
    ok, _ = put_order_state(st, oid, "ON_PACKING")
    if not ok:
        return False
    r = order_api(st, "POST", f"orders/{oid}/shipments", json={"warehouse_id": wid})
    if r.status_code not in (200, 201, 204):
        return False
    items, number = raw_line_items(st, oid)
    shid = first_shipment_id(st, oid)
    if not items or not number or not shid:
        return False
    now = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.000Z")
    items = [dict(i, insertedToBoxAt=now) for i in items]
    body = [{"number": "00" + number + "-01", "line_items": items, "type": "UNSPECIFIED"}]
    r = order_api(st, "POST", f"orders/{oid}/shipments/{shid}/boxes", json=body)
    if r.status_code not in (200, 201, 204):
        return False
    ok, _ = put_order_state(st, oid, "READY_FOR_PICKUP")
    return ok

def auto_accept_store(st):
    """5 dəqiqədən çox qəbul edilməmiş yeni sifarişləri avtomatik işləyir."""
    wid = auto_warehouse(st)
    if not wid:
        set_loop_status(f"{st['name']}: avto qəbul üçün standart anbar seçilməyib (Mağazalar bölməsində seçin)")
        return 0
    rows, _, err = fetch_orders(st, ["PARTNER_CONFIRMATION"], 1, per_page=50)
    if err:
        return 0
    cutoff = datetime.utcnow() - timedelta(minutes=5)
    done = 0
    for o in rows:
        if o["code"] != "PARTNER_CONFIRMATION":
            continue
        try:
            created = datetime.fromisoformat(str(o["created"]).replace("Z", "+00:00"))
        except ValueError:
            continue
        if created.tzinfo is not None:
            created = created.replace(tzinfo=None) - created.utcoffset()
        if created > cutoff:
            continue
        if auto_process_order(st, o["id"], wid):
            done += 1
    return done

def bm_get(st, url):
    token = st['bearer_token'].replace("Bearer ", "", 1)
    headers = {"Authorization": token, "Accept": "application/json", "Accept-Language": "az",
               "Origin": "https://business.umico.az", "Referer": "https://business.umico.az/",
               "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}
    r = requests.get(url, timeout=15, headers=headers)
    if r.status_code in (401, 403):
        r = requests.get(url, timeout=15, headers={**headers, "Authorization": "Bearer " + token})
    return r

def _store_paused(d):
    """Birmarket-də limit 0 = limit yoxdur (panel: 'Limit yoxdur'). Yalnız limit > 0 olanda və sayı limiti keçəndə deaktiv sayılır."""
    lim = d.get("limit")
    if not lim:
        return False
    return (d.get("count") or 0) >= lim

def snapshot_limits(st):
    """Gündəlik limit + Birmarket reytinqi (bir dəfə çəkilir, bazada saxlanır)."""
    out = {"at": (datetime.utcnow() + timedelta(hours=4)).strftime("%d.%m %H:%M"), "ts": time.time()}
    try:
        r = bm_get(st, f"https://umico.az/mp-order/api/v1/partners/{quote(st['merchant_uuid'], safe='')}/daily-limits")
        if r.status_code == 200:
            d = (r.json() or {}).get("data") or {}
            out.update(count=d.get("success_orders_count", 0), limit=d.get("success_orders_daily_limit", 0))
        else:
            out["limit_error"] = f"Limit alınmadı (HTTP {r.status_code})"
    except Exception as e:
        out["limit_error"] = f"Limit alınmadı ({type(e).__name__})"
    token = st['bearer_token'].replace("Bearer ", "", 1)
    try:
        try:
            data = umico_get(requests.Session(), token, "/partners/info", {})
        except RuntimeError:
            data = umico_get(requests.Session(), "Bearer " + token, "/partners/info", {})
        at = (data.get("data") or {}).get("attributes") or {}
        out.update(rating=at.get("rating_dwh"), sla_zone=at.get("sla_zone"), limit_zone=at.get("limit_zone"),
                   active=at.get("active"), reason=at.get("deactivate_reason"))
    except Exception as e:
        out["rating_error"] = f"Reytinq alınmadı ({str(e)[:90]})"
    # limit 0 də real limitdir (gün ərzində sifariş qəbul olunmur): yalnız limit məlum olanda yoxlanır
    out["paused"] = _store_paused(out)
    return out

def refresh_limits(only_missing=False):
    conn = get_db()
    today = datetime.now().strftime("%Y-%m-%d")
    stores = conn.execute("SELECT s.* FROM stores_v2 s WHERE EXISTS (SELECT 1 FROM products_v2 p WHERE p.store_id = s.id)").fetchall()
    for st in stores:
        if not st['bearer_token'] or not store_active(st, today):
            continue
        key = f"limit_{st['id']}"
        if only_missing:
            # yalnız boş və ya xətalı (saatda bir dəfə) məlumatlar yenidən çəkilir
            try:
                old = json.loads(get_setting(key, "") or "{}")
            except ValueError:
                old = {}
            has_error = "limit_error" in old or "rating_error" in old
            fresh = time.time() - old.get("ts", 0) < 3600
            if old and (not has_error or fresh):
                continue
        set_setting(conn, key, json.dumps(snapshot_limits(st)))
        conn.commit()
    conn.close()

def store_limits(sid):
    raw = get_setting(f"limit_{sid}", "")
    try:
        d = json.loads(raw) if raw else {}
    except ValueError:
        d = {}
    # 'paused' köhnə snapshot-dan yox, hər oxunuşda cari məlumatdan hesablanır
    d["paused"] = _store_paused(d)
    return d

app.jinja_env.globals['store_limit'] = store_limits

def rating_zone(r):
    """Birmarket reytinq zonaları (business panelindəki 'Uğurlu sifariş faizi' şkalası)."""
    try:
        v = float(r)
    except (TypeError, ValueError):
        return ("var(--muted)", "-")
    if v >= 94.5:
        return ("var(--green)", "Yaşıl")
    if v >= 92.5:
        return ("var(--amber)", "Sarı")
    if v >= 89:
        return ("var(--orange)", "Narıncı")
    return ("var(--red)", "Qırmızı")

app.jinja_env.globals['rating_zone'] = rating_zone

@app.route('/store/<int:sid>/warehouses')
@login_required
def store_warehouses(sid):
    st = get_store_or_404(sid)
    items, err = ttl_get(('wh', sid), 600, lambda: get_warehouses(st), ok=lambda v: bool(v[0]))
    return jsonify({"items": items, "default": store_default_warehouse(sid), "error": err})

@app.route('/store/<int:sid>/warehouse', methods=['POST'])
@login_required
def store_set_warehouse(sid):
    st = get_store_or_404(sid)
    wid = request.form.get("warehouse_id", "")
    items, _ = get_warehouses(st)
    if wid and wid not in [w["id"] for w in items]:
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify({"ok": False, "msg": "Belə anbar tapılmadı."})
        flash("Belə anbar tapılmadı.")
        return redirect(url_for("index") + "#stores")
    conn = get_db()
    set_setting(conn, f"wh_{sid}", wid)
    conn.commit()
    conn.close()
    msg = "Standart anbar yadda saxlanıldı." if wid else "Standart anbar sıfırlandı: sifarişin öz anbarı seçiləcək."
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify({"ok": True, "msg": msg})
    flash(msg)
    return redirect(url_for("index") + "#stores")

def default_warehouse(st, oid):
    """Sifarişin anbar id-si: əvvəl sifarişdən, sonra anbar siyahısından."""
    saved = store_default_warehouse(st['id'])
    if saved:
        return saved
    wid_re = re.compile(r'"warehouse_id"\s*:\s*"([0-9a-f-]{36})"')
    try:
        for path in (f"orders/{oid}", "warehouses"):
            r = order_api(st, "GET", path)
            if r.status_code == 200:
                m = wid_re.search(r.text)
                if m:
                    return m.group(1)
                body = r.json()
                data = body.get("data", body) if isinstance(body, dict) else body
                if isinstance(data, list):
                    for w in data:
                        if isinstance(w, dict) and w.get("id"):
                            return w["id"]
    except Exception:
        pass
    return None

def _shipment_msg(st, oid, r):
    """Qutu yaratma cavabına görə mesaj. 409 — qutu artıq var ola bilər: yoxlanılır, səbəb göstərilir."""
    if r.status_code in (200, 201, 204):
        return "Təsdiqləndi, qutu yaradıldı"
    if r.status_code == 409:
        try:
            g = order_api(st, "GET", f"orders/{oid}/shipments")
            body = g.json() if g.status_code == 200 else None
            data = body.get("data", body) if isinstance(body, dict) else body
            if data:
                return "Təsdiqləndi, qutu artıq yaradılıb"
        except Exception:
            pass
        return f"Təsdiqləndi, qutu yaradılmadı (HTTP 409: {(r.text or '')[:120]})"
    return f"Təsdiqləndi, qutu yaradılmadı (HTTP {r.status_code})"

@app.route('/orders/<int:sid>/<oid>/confirm', methods=['POST'])
@login_required
def order_confirm(sid, oid):
    st = get_store_or_404(sid)
    ok, msg = put_order_state(st, oid, "ON_PACKING")
    if ok:
        wid = request.form.get("warehouse_id") or default_warehouse(st, oid)
        if wid:
            try:
                r = order_api(st, "POST", f"orders/{oid}/shipments", json={"warehouse_id": wid})
                msg = _shipment_msg(st, oid, r)
            except Exception:
                msg = "Təsdiqləndi, qutu yaradılmadı"
        else:
            msg = "Təsdiqləndi, anbar tapılmadı: qutunu kabinetdə yaradın"
    return redirect(url_for('order_card', sid=sid, oid=oid, msg=msg, ok=1 if ok else 0))

def order_history(st, oid):
    """Sifariş status tarixçəsi: [(vaxt, status)]."""
    try:
        r = order_api_merchant(st, f"orders/{quote(oid, safe='')}/history")
        if r.status_code != 200:
            return []
        body = r.json()
        items = body.get("data", body) if isinstance(body, dict) else body
        if isinstance(items, dict):
            items = next((v for v in items.values() if isinstance(v, list)), [])
        out = []
        for it in items or []:
            if not isinstance(it, dict):
                continue
            when = next((it[k] for k in ("created_at", "changed_at", "updated_at", "date", "time", "timestamp", "at") if it.get(k)), "")
            name = ""
            for k in ("state", "status", "name", "title", "to_state"):
                v = it.get(k)
                if isinstance(v, dict):
                    name = v.get("name") or v.get("code") or ""
                elif isinstance(v, str):
                    name = v
                if name:
                    break
            out.append((baku_time(when) if when else "", name))
        out.sort(key=lambda x: x[0], reverse=True)
        return out
    except Exception:
        return []

def order_api_merchant(st, path, scope="merchant"):
    url = f"https://umico.az/mp-order/api/v1/{scope}/{path}"
    token = st['bearer_token'].replace("Bearer ", "", 1)
    for auth in (token, "Bearer " + token):
        r = requests.get(url, timeout=20, headers={"Authorization": auth, "Accept": "application/json", "Accept-Language": "az",
                         "Origin": "https://business.umico.az", "Referer": "https://business.umico.az/"})
        if r.status_code not in (401, 403):
            break
    return r

def first_shipment_id(st, oid):
    r = order_api(st, "GET", f"orders/{oid}/shipments")
    if r.status_code != 200:
        return None
    body = r.json()
    data = body.get("data", body) if isinstance(body, dict) else body
    if isinstance(data, dict):
        data = data.get("shipments") or [data]
    for sh in data or []:
        if isinstance(sh, dict) and sh.get("id"):
            return sh["id"]
    return None

def raw_line_items(st, oid):
    r = order_api(st, "GET", f"orders/{oid}")
    if r.status_code == 200:
        body = r.json()
        data = body.get("data", body) if isinstance(body, dict) else {}
        if isinstance(data, dict) and data.get("line_items"):
            return data["line_items"], str(data.get("number") or "")
    return None, ""

@app.route('/orders/<int:sid>/<oid>/cancel', methods=['POST'])
@login_required
def order_cancel(sid, oid):
    """Satıcı tərəfindən sifarişin ləğvi (Birmarket-ə status göndərilir)."""
    st = get_store_or_404(sid)
    ok, msg = put_order_state(st, oid, "CANCELLED_BY_MARKETPLACE")
    return redirect(url_for('order_card', sid=sid, oid=oid, msg="Sifariş ləğv edildi" if ok else msg, ok=1 if ok else 0))

@app.route('/orders/<int:sid>/<oid>/finish', methods=['POST'])
@login_required
def order_finish(sid, oid):
    """Qablaşdırmanı yekunlaşdır: qutuya məhsulları yaz + READY_FOR_PICKUP."""
    st = get_store_or_404(sid)
    try:
        items, number = raw_line_items(st, oid)
        shid = first_shipment_id(st, oid)
        if not items or not number or not shid:
            return redirect(url_for('order_card', sid=sid, oid=oid, ok=0, msg="Qutu məlumatı tapılmadı, kabinetdə yekunlaşdırın"))
        now = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.000Z")
        items = [dict(i, insertedToBoxAt=now) for i in items]
        body = [{"number": "00" + number + "-01", "line_items": items, "type": "UNSPECIFIED"}]
        r = order_api(st, "POST", f"orders/{oid}/shipments/{shid}/boxes", json=body)
        if r.status_code not in (200, 201, 204):
            return redirect(url_for('order_card', sid=sid, oid=oid, ok=0, msg=f"Qutu yazılmadı (HTTP {r.status_code})"))
        ok, msg = put_order_state(st, oid, "READY_FOR_PICKUP")
        return redirect(url_for('order_card', sid=sid, oid=oid, ok=1 if ok else 0, msg="Təhvilə hazırdır" if ok else msg))
    except Exception as e:
        return redirect(url_for('order_card', sid=sid, oid=oid, ok=0, msg=f"Xəta: {type(e).__name__}"))

@app.route('/orders/<int:sid>/<oid>')
@login_required
def order_card(sid, oid):
    st = get_store_or_404(sid)
    o = find_order(st, oid)
    if not o:
        abort(404)
    whs, wh_err = get_warehouses(st) if o["is_new"] else ([], "")
    conn = get_db()
    rows = conn.execute("SELECT offer_id, name, product_url FROM products_v2 WHERE store_id=? AND user_id=?", (sid, session['user_id'])).fetchall()
    conn.close()
    item_links = {r['offer_id']: r['product_url'] for r in rows}
    name_links = {str(r['name'] or '').strip().lower(): r['product_url'] for r in rows}
    for it in o["items"]:  # əvvəl offer_id, tapılmasa eyni mağazada eyni ad
        it["link"] = item_links.get(it.get("offer_id")) or name_links.get(str(it.get("name") or "").strip().lower(), "")
    return render_template("order.html", o=o, whs=whs, wh_default=store_default_warehouse(sid), history=order_history(st, oid), item_links=item_links, site_name=get_setting("site_name", "Birmarket Qiymət Patrulu"))

def birmarket_label(st, o):
    """Birmarketin öz etiket PDF-i: (bytes, mənbə)."""
    base = f"https://umico.az/mp-order/api/v1/partners/{quote(st['merchant_uuid'], safe='')}"
    oid = o["id"]
    token = st['bearer_token'].replace("Bearer ", "", 1)
    ua = {"Accept": "application/pdf, application/json, */*", "Accept-Language": "az", "Origin": "https://business.umico.az", "Referer": "https://business.umico.az/",
          "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}

    def call(method, url):
        for auth in (token, "Bearer " + token):
            try:
                r = requests.request(method, url, timeout=25, headers=dict(ua, Authorization=auth))
            except Exception:
                return None
            if r.status_code not in (401, 403):
                return r
        return r

    def ids_in(x):
        out = []
        if isinstance(x, dict):
            for k, v in x.items():
                if k == "shipments" and isinstance(v, list):
                    out += [i.get("id") for i in v if isinstance(i, dict) and i.get("id")]
                else:
                    out += ids_in(v)
        elif isinstance(x, list):
            for v in x:
                out += ids_in(v)
        return out

    uuid_re = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
    skip = {oid, st['merchant_uuid']}
    sids = []
    for u in (f"{base}/orders/{oid}/shipments", f"{base}/orders/{oid}"):
        r = call("GET", u)
        if r is not None and r.status_code == 200:
            sids += [x for x in uuid_re.findall(r.text) if x not in skip]
    if o.get("package_id"):
        sids.append(o["package_id"])
    for sid in list(dict.fromkeys(sids))[:10]:
        url = f"{base}/orders/{oid}/shipments/{sid}/labels"
        r = call("GET", url)
        if r is not None and r.status_code == 200 and r.content[:4] == b"%PDF":
            return r.content, "shipments/labels"
    return None, ""

@app.route('/orders/<int:sid>/<oid>/label.pdf')
@login_required
def order_label(sid, oid):
    st = get_store_or_404(sid)
    o = find_order(st, oid)
    if not o:
        abort(404)
    data, src = birmarket_label(st, o)
    if data:
        resp = make_response(data)
        resp.headers["Content-Type"] = "application/pdf"
        resp.headers["Content-Disposition"] = f'inline; filename="etiket-{o["number"]}.pdf"'
        resp.headers["X-Label-Source"] = src
        return resp
    resp = pdf_response(make_labels_pdf([o]), f"etiket-{o['number']}.pdf")
    resp.headers["X-Label-Source"] = "own"
    return resp

@app.route('/orders/<int:sid>/labels.pdf')
@login_required
def orders_labels(sid):
    st = get_store_or_404(sid)
    rows = pickup_orders(st)
    if not rows:
        abort(404)
    return pdf_response(make_labels_pdf(rows), "etiketler.pdf")

@app.route('/orders/<int:sid>/labels-all.pdf')
@login_required
def orders_labels_all(sid):
    """Mağazanın bütün təhvil-veriləcək sifarişlərinin Birmarket etiketləri bir PDF-də (toplu çap üçün)."""
    from io import BytesIO
    from pypdf import PdfReader, PdfWriter
    from concurrent.futures import ThreadPoolExecutor
    st = get_store_or_404(sid)
    rows = pickup_orders(st)
    if not rows:
        abort(404)
    def get_label(o):
        data, _ = birmarket_label(st, o)
        return data or make_labels_pdf([o]).getvalue()
    with ThreadPoolExecutor(max_workers=3) as pool:
        parts = list(pool.map(get_label, rows))
    writer = PdfWriter()
    for part in parts:
        for page in PdfReader(BytesIO(part)).pages:
            writer.add_page(page)
    out = BytesIO()
    writer.write(out)
    return pdf_response(out, "etiketler-hamisi.pdf")

@app.route('/orders/<int:sid>/act.pdf')
@login_required
def orders_act(sid):
    st = get_store_or_404(sid)
    rows = pickup_orders(st)
    if not rows:
        abort(404)
    return pdf_response(make_act_pdf(rows, st['name'], rows[0]["legal"]), "tehvil-teslim-akti.pdf")

def active_stores_for(user):
    conn = get_db()
    stores = conn.execute("SELECT * FROM stores_v2 WHERE user_id=?", (user['id'],)).fetchall()
    conn.close()
    today = datetime.now().strftime("%Y-%m-%d")
    if user['role'] == 'client' and user['expires_at'] and user['expires_at'] < today:
        return []
    return [st for st in stores if store_active(st, today)]

_cnt_cache, _recent_cache = {}, {}

def fetch_order_total(st, states):
    """Bu statusdakı sifarişlərin ümumi sayı (meta.total_entries; yoxdursa total_pages). (say, xəta)."""
    url = f"https://umico.az/mp-order/api/v1/partners/{quote(st['merchant_uuid'], safe='')}/orders"
    params = [("order_state[]", x) for x in states] + [("page", 1), ("per_page", 1), ("order_direction", "desc")]
    token = st['bearer_token'].replace("Bearer ", "", 1)
    try:
        for auth in (token, "Bearer " + token):
            r = requests.get(url, params=params, timeout=20, headers={
                "Authorization": auth, "Accept": "application/json", "Accept-Language": "az", "Content-Language": "az",
                "Origin": "https://business.umico.az", "Referer": "https://business.umico.az/",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            })
            if r.status_code not in (401, 403):
                break
        if r.status_code != 200:
            return None, f"Sifarişlər açılmadı (HTTP {r.status_code})"
        meta = (r.json() or {}).get("meta") or {}
        total = meta.get("total_entries")
        if total is None:
            total = meta.get("total_pages") or 0
        return int(total), ""
    except Exception as e:
        return None, f"Sifariş xətası: {type(e).__name__}"

def count_new(st):
    """Mağazanın işlənməmiş yeni sifariş sayı (20 san keş)."""
    c = _cnt_cache.get(st['id'])
    if c and time.time() - c[0] < 20:
        return c[1]
    n, err = fetch_order_total(st, NEW_ORDER_STATES)
    if n is not None:
        _cnt_cache[st['id']] = (time.time(), n)
    return n if n is not None else (c[1] if c else 0)

@app.route('/orders/count')
@login_required
def orders_count():
    stores = active_stores_for(current_user())
    if not stores:
        return jsonify({"new": 0})
    with ThreadPoolExecutor(max_workers=min(len(stores), 3)) as pool:
        counts = list(pool.map(count_new, stores))
    return jsonify({"new": sum(counts), "stores": {str(st['id']): n for st, n in zip(stores, counts)}})

@app.route('/orders/recent')
@login_required
def orders_recent():
    user = current_user()
    c = _recent_cache.get(user['id'])
    if c and time.time() - c[0] < 30:
        return jsonify(c[1])
    stores = active_stores_for(user)
    rows = []
    if stores:
        with ThreadPoolExecutor(max_workers=min(len(stores), 3)) as pool:
            for r, _, _ in pool.map(lambda st: fetch_orders(st, ALL_ORDER_STATES, 1, per_page=6), stores):
                rows += r
    rows.sort(key=lambda o: o["created"], reverse=True)
    out = [{"sid": o["sid"], "oid": o["id"], "number": o["number"], "store": o["store"], "date": o["date"], "total": o["total"], "state": o["state"], "kind": o["kind"],
            "cls": "wait" if o["is_new"] else "bad" if o["cancelled"] else "ok",
            "items": ", ".join(i["name"] for i in o["items"])[:80], "url": url_for("order_card", sid=o["sid"], oid=o["id"])} for o in rows[:6]]
    _recent_cache[user["id"]] = (time.time(), out)
    return jsonify(out)

_dash_cache = {}

def all_orders(st, max_pages=12, days=75):
    """Mağazanın son günlər üzrə bütün sifarişləri (səhifə-səhifə)."""
    out, cutoff = [], (datetime.utcnow() - timedelta(days=days)).strftime("%Y-%m-%dT")
    for p in range(1, max_pages + 1):
        rows, pages, err = fetch_orders(st, ALL_ORDER_STATES, p)
        out += rows
        if err or p >= pages or (rows and rows[-1]["created"][:11] < cutoff):
            break
    return out

def profit_calc(user, orders):
    """Maya və kateqoriya komissiyası çıxılmaqla xalis gəlir (yalnız mayası daxil edilmiş məhsullar)."""
    conn = get_db()
    pr = {p['offer_id']: p for p in conn.execute("SELECT offer_id, cost_price, sub_category FROM products_v2 WHERE user_id=?", (user['id'],)).fetchall()}
    comm = {cat_key(c['sub_category']): c['commission_pct'] for c in conn.execute("SELECT * FROM categories").fetchall()}
    conn.close()
    cost = fee = net = 0.0
    known = unknown = 0
    for o in orders:
        for i in o["items"]:
            p = pr.get(i["offer_id"])
            amt = float(i["price"] or 0) * int(i["qty"] or 0)
            if p and (p['cost_price'] or 0) > 0:
                c = float(p['cost_price']) * int(i["qty"] or 0)
                f = amt * float(lookup_rate(comm, p['sub_category'], 0) or 0) / 100
                cost += c; fee += f; net += amt - c - f
                known += 1
            else:
                unknown += 1
    return {"cost": round(cost, 2), "fee": round(fee, 2), "net": round(net, 2), "known": known, "unknown": unknown}

def user_orders(user, ttl=12):
    c = _dash_cache.get(user['id'])
    if c and time.time() - c[0] < ttl:
        return c[1]
    stores = active_stores_for(user)
    rows = []
    if stores:
        with ThreadPoolExecutor(max_workers=min(len(stores), 3)) as pool:
            for r in pool.map(all_orders, stores):
                rows += r
    rows.sort(key=lambda o: o["created"], reverse=True)
    _dash_cache[user['id']] = (time.time(), rows)
    return rows

def dash_data(user):
    rows = user_orders(user)
    now = datetime.utcnow() + timedelta(hours=4)
    def day(o):
        try:
            return (datetime.fromisoformat(o["created"].replace("Z", "+00:00")).replace(tzinfo=None) + timedelta(hours=4)).date()
        except ValueError:
            return None
    today = now.date()
    live = [o for o in rows if not o["cancelled"]]
    def span(lst, a, b):
        return [o for o in lst if day(o) and today - timedelta(days=b) < day(o) <= today - timedelta(days=a)]
    def delta(cur, prev):
        return round((cur - prev) * 100 / prev, 1) if prev else (100.0 if cur else 0.0)
    money = lambda lst: round(sum(float(o["total"] or 0) for o in lst), 2)
    sales_w, sales_p = span(live, 0, 7), span(live, 7, 14)
    canc_w, canc_p = span([o for o in rows if o["cancelled"]], 0, 7), span([o for o in rows if o["cancelled"]], 7, 14)
    last30 = span(live, 0, 30)
    kpi = {
        "sales": {"v": len(last30), "d": delta(len(sales_w), len(sales_p))},
        "revenue": {"v": money(last30), "d": delta(money(sales_w), money(sales_p))},
        "cancelled": {"v": len(span([o for o in rows if o["cancelled"]], 0, 30)), "d": delta(len(canc_w), len(canc_p))},
        # xalis gəlir yalnız çatdırılmış (DELIVERED) sifarişlərdən hesablanır
        "profit": profit_calc(user, [o for o in last30 if o["code"] == "DELIVERED"]),
    }
    chart = []
    for i in range(29, -1, -1):
        d = today - timedelta(days=i)
        lst = [o for o in live if day(o) == d]
        chart.append({"d": d.strftime("%d.%m"), "n": len(lst), "r": money(lst)})
    delivered = len([o for o in rows if o["code"] == "DELIVERED"])
    cancelled = len([o for o in rows if o["cancelled"]])
    rate = round(delivered * 100 / (delivered + cancelled), 1) if delivered + cancelled else 0
    pay = {}
    for o in live:
        pay[o["payment"] or "Digər"] = pay.get(o["payment"] or "Digər", 0) + 1
    tot = sum(pay.values()) or 1
    payments = [{"name": k, "pct": round(v * 100 / tot, 1)} for k, v in sorted(pay.items(), key=lambda x: -x[1])[:3]]
    prod = {}
    for o in live:
        for i in o["items"]:
            e = prod.setdefault(i["name"], {"name": i["name"], "img": i["img"], "earn": 0.0, "qty": 0})
            e["earn"] += float(i["price"] or 0) * int(i["qty"] or 0)
            e["qty"] += int(i["qty"] or 0)
    # 10-dan çox satılan məhsullar (say üzrə sıralanır)
    qtot = sum(e["qty"] for e in prod.values()) or 1
    top = [{"name": e["name"], "img": e["img"], "qty": e["qty"], "earn": round(e["earn"], 2), "pct": round(e["qty"] * 100 / qtot)} for e in sorted(prod.values(), key=lambda e: (-e["qty"], -e["earn"])) if e["qty"] > 10]
    recent = [{"number": o["number"], "store": o["store"], "date": o["date"], "total": o["total"], "state": o["state"], "kind": o["kind"], "code": o["code"],
               "is_new": bool(o["is_new"]), "cls": "wait" if o["is_new"] else "bad" if o["cancelled"] else "ok", "payment": o["payment"], "customer": o["customer"],
               "items": [{"name": i["name"], "img": i["img"]} for i in o["items"]], "url": url_for("order_card", sid=o["sid"], oid=o["id"])} for o in rows[:12]]
    conn = get_db()
    low = [dict(r) for r in conn.execute("SELECT p.name, p.qty, p.product_url, s.name AS store FROM products_v2 p JOIN stores_v2 s ON p.store_id = s.id WHERE p.user_id=? AND p.active=1 AND p.qty IS NOT NULL AND p.qty > 0 AND p.qty < 5 ORDER BY p.qty, p.name", (user['id'],)).fetchall()]
    conn.close()
    fun = [{"label": "Yeni", "n": len([o for o in rows if o["is_new"]])},
           {"label": "Qablaşdırma", "n": len([o for o in rows if o["state"] == "ON_PACKING"])},
           {"label": "Təhvilə hazır", "n": len([o for o in rows if o["state"] == "READY_FOR_PICKUP"])},
           {"label": "Yolda", "n": len([o for o in rows if o["state"] in ("ON_THE_WAY_TO_DC", "STORAGE_AT_DC", "ON_DELIVERY", "ON_PUDO")])},
           {"label": "Çatdırılıb", "n": len([o for o in rows if o["code"] == "DELIVERED"])},
           {"label": "Ləğv", "n": len([o for o in rows if o["cancelled"]])}]
    return {"funnel": fun, "low_stock": low, "kpi": kpi, "chart": chart, "rate": rate, "delivered": delivered, "revenue_all": money(live), "payments": payments, "top": top, "recent": recent,
            "stores": sorted({o["store"] for o in rows}), "total_orders": len(rows)}

@app.route('/api/dashboard')
@login_required
def api_dashboard():
    if request.args.get("fresh"):
        drop_user_cache(current_user()['id'])
    return jsonify(dash_data(current_user()))

def drop_user_cache(uid):
    for k in list(_dash_cache.keys()):
        if k == uid or (isinstance(k, tuple) and k[0] == uid):
            _dash_cache.pop(k, None)

PAY_ORDER_PAGES = 80

def orders_since(user, days_back, store_id=None):
    """Sifarişlər: son days_back gün (mağazalar üzrə paralel səhifələmə, 5 dəq keş)."""
    key = (user['id'], int(days_back) // 7, store_id)
    c = _dash_cache.get(key)
    if c and time.time() - c[0] < 300:
        return c[1]
    stores = [st for st in active_stores_for(user) if not store_id or st['id'] == store_id]
    cutoff = (datetime.utcnow() - timedelta(days=days_back)).strftime("%Y-%m-%dT")

    def one(st):
        out, page = [], 1
        with ThreadPoolExecutor(max_workers=3) as pool:
            while page <= PAY_ORDER_PAGES:
                batch = list(pool.map(lambda p: fetch_orders(st, ALL_ORDER_STATES, p), range(page, page + 6)))
                done = False
                for rows, pages, err in batch:
                    out += rows
                    if err or not rows or rows[-1]["created"][:11] < cutoff:
                        done = True
                if done or page + 6 > batch[0][1]:
                    break
                page += 6
        return out
    rows = []
    if stores:
        with ThreadPoolExecutor(max_workers=min(len(stores), 3)) as pool:
            for r in pool.map(one, stores):
                rows += r
    seen, uniq = set(), []
    for o in rows:
        if o["id"] not in seen:
            seen.add(o["id"])
            uniq.append(o)
    uniq.sort(key=lambda o: o["created"], reverse=True)
    _dash_cache[key] = (time.time(), uniq)
    return uniq

def _baku(o):
    try:
        return datetime.fromisoformat(o["created"].replace("Z", "+00:00")).replace(tzinfo=None) + timedelta(hours=4)
    except ValueError:
        return None

REPORT_STATUS_OPTS = [("ON_PACKING", "Qablaşdırmada"), ("READY_FOR_PICKUP", "Təhvilə hazır"),
    ("ON_THE_WAY_TO_DC", "Anbara gedir"), ("STORAGE_AT_DC", "Anbarda"), ("ON_DELIVERY", "Çatdırılmada"), ("ON_PUDO", "PUDO-da"),
    ("RETURNING", "Qaytarılır"), ("DELIVERED", "Çatdırılıb"), ("CUSTOMER_REFUSAL", "Çatdırılma imtina"),
    ("CANCELLED_BY_CUSTOMER", "Müştəri imtina"), ("CANCELLED_BY_MARKETPLACE", "Satıcı imtina"), ("CANCELLED_BY_LOGISTICS", "Logistika ləğvi")]

def _order_matches(o, q, codes):
    """Sifariş nömrəsi, məhsul adı/brendi/SKU/MPN/kodu və ya barkod (codes) üzrə uyğunluq."""
    ql = q.lower()
    if ql in str(o.get("number") or "").lower():
        return True
    for i in o["items"]:
        if any(ql in str(i.get(k) or "").lower() for k in ("name", "brand", "sku", "mpn", "offer_id")):
            return True
        if str(i.get("sku") or "") == q or str(i.get("mpn") or "") == q or (codes and str(i.get("offer_id") or "") in codes):
            return True
    return False

def report_data(user, start, end, store_id=None, group="auto"):
    from datetime import date
    n = (end - start).days + 1
    pstart, pend = start - timedelta(days=n), start - timedelta(days=1)
    days_back = (datetime.utcnow() + timedelta(hours=4)).date() - pstart
    rows = orders_since(user, days_back.days + 1, store_id)
    st_f = (request.args.get("status") or "").strip()
    q_f = (request.args.get("q") or "").strip()
    if st_f:
        rows = [o for o in rows if o["code"] == st_f]
    if q_f:
        _c = get_db()
        codes = {r["product_code"] for r in _c.execute("SELECT product_code FROM product_barcodes WHERE user_id=? AND barcode=?", (user['id'], q_f)).fetchall()}
        _c.close()
        rows = [o for o in rows if _order_matches(o, q_f, codes)]
    def inr(o, a, b):
        d = _baku(o)
        return d is not None and a <= d.date() <= b
    cur = [o for o in rows if inr(o, start, end)]
    prev = [o for o in rows if inr(o, pstart, pend)]
    money = lambda lst: round(sum(float(o["total"] or 0) for o in lst), 2)
    live = [o for o in cur if not o["cancelled"]]
    plive = [o for o in prev if not o["cancelled"]]
    canc = [o for o in cur if o["cancelled"]]
    delivered = [o for o in cur if o["code"] == "DELIVERED"]
    delta = lambda a, b: round((a - b) * 100 / b, 1) if b else (100.0 if a else 0.0)
    qty = sum(int(i["qty"] or 0) for o in live for i in o["items"])
    pf = profit_calc(user, live)
    kpi = {"orders": len(cur), "live": len(live), "revenue": money(live), "avg": round(money(live) / len(live), 2) if live else 0,
           "cancelled": len(canc), "cancel_rate": round(len(canc) * 100 / len(cur), 1) if cur else 0, "delivered": len(delivered),
           "delivered_revenue": money(delivered), "qty": qty, "cost": pf["cost"], "fee": pf["fee"], "net": pf["net"], "net_known": pf["known"], "net_unknown": pf["unknown"],
           "d_orders": delta(len(live), len(plive)), "d_revenue": delta(money(live), money(plive)), "d_cancel": delta(len(canc), len([o for o in prev if o["cancelled"]]))}
    if group == "auto":
        group = "day" if n <= 62 else "month" if n <= 800 else "year"
    def bucket(d):
        if group == "week":
            m = d - timedelta(days=d.weekday())
            return m.isoformat(), m.strftime("%d.%m")
        if group == "month":
            return d.strftime("%Y-%m"), d.strftime("%m.%Y")
        if group == "year":
            return d.strftime("%Y"), d.strftime("%Y")
        return d.isoformat(), d.strftime("%d.%m")
    series = {}
    d = start
    while d <= end:
        k, lbl = bucket(d)
        series.setdefault(k, {"k": k, "label": lbl, "orders": 0, "revenue": 0.0, "cancelled": 0})
        d += timedelta(days=1)
    for o in cur:
        k, lbl = bucket(_baku(o).date())
        e = series.setdefault(k, {"k": k, "label": lbl, "orders": 0, "revenue": 0.0, "cancelled": 0})
        if o["cancelled"]:
            e["cancelled"] += 1
        else:
            e["orders"] += 1
            e["revenue"] = round(e["revenue"] + float(o["total"] or 0), 2)
    def breakdown(keyf, lst=None, with_cancel=False):
        agg = {}
        for o in (cur if lst is None else lst):
            k = keyf(o) or "—"
            e = agg.setdefault(k, {"name": k, "orders": 0, "revenue": 0.0, "cancelled": 0})
            if o["cancelled"]:
                e["cancelled"] += 1
            else:
                e["orders"] += 1
                e["revenue"] = round(e["revenue"] + float(o["total"] or 0), 2)
        return sorted(agg.values(), key=lambda e: (-e["revenue"], -e["orders"], -e["cancelled"]))
    status = {}
    for o in cur:
        if o["state"] in NEW_ORDER_STATES:
            continue  # hesabatda "yeni sifariş" bölməsi yoxdur
        e = status.setdefault(o["state"] or "—", {"name": o["state"] or "—", "orders": 0, "revenue": 0.0})
        e["orders"] += 1
        e["revenue"] = round(e["revenue"] + float(o["total"] or 0), 2)
    prod = {}
    for o in live:
        for i in o["items"]:
            e = prod.setdefault(i["name"], {"name": i["name"], "img": i["img"], "qty": 0, "revenue": 0.0, "orders": 0})
            e["qty"] += int(i["qty"] or 0)
            e["revenue"] = round(e["revenue"] + float(i["price"] or 0) * int(i["qty"] or 0), 2)
            e["orders"] += 1
    reasons = {}
    for o in canc:
        reasons[o["cancel_reason"] or "Səbəb göstərilməyib"] = reasons.get(o["cancel_reason"] or "Səbəb göstərilməyib", 0) + 1
    weekday = [{"name": nm, "orders": 0, "revenue": 0.0} for nm in ("B.e.", "Ç.a.", "Çərş.", "C.a.", "Cümə", "Şənbə", "Bazar")]
    hours = [{"name": f"{h:02d}", "orders": 0} for h in range(24)]
    for o in live:
        dt = _baku(o)
        weekday[dt.weekday()]["orders"] += 1
        weekday[dt.weekday()]["revenue"] = round(weekday[dt.weekday()]["revenue"] + float(o["total"] or 0), 2)
        hours[dt.hour]["orders"] += 1
    table = [{"number": o["number"], "store": o["store"], "date": o["date"], "state": o["state"], "kind": o["kind"], "cls": "wait" if o["is_new"] else "bad" if o["cancelled"] else "ok",
              "payment": o["payment"], "ship": o["ship_method"], "total": o["total"], "qty": sum(int(i["qty"] or 0) for i in o["items"]),
              "items": "; ".join(i["name"] for i in o["items"])[:120], "reason": o["cancel_reason"],
              "url": url_for("order_card", sid=o["sid"], oid=o["id"])} for o in cur]
    return {"from": start.isoformat(), "to": end.isoformat(), "days": n, "group": group, "kpi": kpi, "series": list(sorted(series.values(), key=lambda e: e["k"])),
            "status": sorted(status.values(), key=lambda e: -e["orders"]), "payment": breakdown(lambda o: o["payment"], live), "ship": breakdown(lambda o: o["ship_method"], live),
            "store": breakdown(lambda o: o["store"]), "products": sorted(prod.values(), key=lambda e: -e["revenue"])[:20],
            "reasons": sorted(({"name": k, "orders": v} for k, v in reasons.items()), key=lambda e: -e["orders"]),
            "weekday": weekday, "hours": hours, "table": table[:1000], "total_rows": len(table)}

def parse_report_args():
    today = (datetime.utcnow() + timedelta(hours=4)).date()
    try:
        end = datetime.strptime(request.args.get("to", ""), "%Y-%m-%d").date()
        start = datetime.strptime(request.args.get("from", ""), "%Y-%m-%d").date()
    except ValueError:
        end, start = today, today - timedelta(days=29)
    end = min(end, today)
    if start > end:
        start = end
    start = max(start, end - timedelta(days=1100))
    sid = request.args.get("store", type=int)
    grp = request.args.get("group", "auto")
    return start, end, sid, grp if grp in ("auto", "day", "week", "month", "year") else "auto"

@app.route('/reports')
@login_required
def reports_page():
    conn = get_db()
    stores = conn.execute("SELECT id, name FROM stores_v2 WHERE user_id=?", (current_user()['id'],)).fetchall()
    conn.close()
    return render_template("reports.html", stores=stores, status_opts=REPORT_STATUS_OPTS, site_name=get_setting("site_name", "Birmarket Qiymət Patrulu"))

@app.route('/api/report')
@login_required
def api_report():
    start, end, sid, grp = parse_report_args()
    user = current_user()
    if request.args.get("fresh"):
        drop_user_cache(user['id'])
    if sid:
        get_store_or_404(sid)
    return jsonify(report_data(user, start, end, sid, grp))

@app.route('/export/report.xlsx')
@login_required
def export_report():
    start, end, sid, grp = parse_report_args()
    user = current_user()
    if sid:
        get_store_or_404(sid)
    d = report_data(user, start, end, sid, grp)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Xülasə"
    k = d["kpi"]
    for row in (["Dövr", f"{d['from']} — {d['to']}"], ["Sifariş sayı (hamısı)", k["orders"]], ["Uğurlu sifariş", k["live"]], ["Gəlir ₼", k["revenue"]], ["Orta çek ₼", k["avg"]],
                ["Ləğv olunan", k["cancelled"]], ["Ləğv faizi %", k["cancel_rate"]], ["Çatdırılan", k["delivered"]], ["Çatdırılanın gəliri ₼", k["delivered_revenue"]],
                ["Satılan məhsul sayı", k["qty"]], ["Maya (məlum olanlar) ₼", k["cost"]], ["Komissiya ₼", k["fee"]], ["Xalis gəlir ₼ (gəlir − maya − komissiya, logistika daxil deyil)", k["net"]]):
        ws.append(row)
    def sheet(name, head, rows):
        w = wb.create_sheet(name)
        w.append(head)
        for r in rows:
            w.append(r)
    sheet("Dövr üzrə", ["Dövr", "Sifariş", "Gəlir ₼", "Ləğv"], [[e["label"], e["orders"], e["revenue"], e["cancelled"]] for e in d["series"]])
    sheet("Status", ["Status", "Sifariş", "Məbləğ ₼"], [[e["name"], e["orders"], e["revenue"]] for e in d["status"]])
    sheet("Ödəniş növü", ["Ödəniş", "Sifariş", "Gəlir ₼"], [[e["name"], e["orders"], e["revenue"]] for e in d["payment"]])
    sheet("Çatdırılma", ["Çatdırılma", "Sifariş", "Gəlir ₼"], [[e["name"], e["orders"], e["revenue"]] for e in d["ship"]])
    sheet("Mağaza", ["Mağaza", "Sifariş", "Gəlir ₼", "Ləğv"], [[e["name"], e["orders"], e["revenue"], e["cancelled"]] for e in d["store"]])
    sheet("Məhsullar", ["Məhsul", "Say", "Gəlir ₼", "Sifariş"], [[e["name"], e["qty"], e["revenue"], e["orders"]] for e in d["products"]])
    sheet("Ləğv səbəbləri", ["Səbəb", "Say"], [[e["name"], e["orders"]] for e in d["reasons"]])
    sheet("Həftənin günü", ["Gün", "Sifariş", "Gəlir ₼"], [[e["name"], e["orders"], e["revenue"]] for e in d["weekday"]])
    sheet("Saat üzrə", ["Saat", "Sifariş"], [[e["name"], e["orders"]] for e in d["hours"]])
    sheet("Sifarişlər", ["Sifariş", "Mağaza", "Tarix", "Status", "Ödəniş", "Çatdırılma", "Məbləğ ₼", "Say", "Məhsullar", "Ləğv səbəbi"],
          [[str(r["number"]), r["store"], r["date"], r["state"], r["payment"], r["ship"], float(r["total"] or 0), r["qty"], r["items"], r["reason"]] for r in d["table"]])
    buf = io.BytesIO()
    wb.save(buf)
    resp = make_response(buf.getvalue())
    resp.headers["Content-Type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    resp.headers["Content-Disposition"] = f'attachment; filename="hesabat-{d["from"]}_{d["to"]}.xlsx"'
    return resp

@app.route('/analytics')
@login_required
def analytics_page():
    conn = get_db()
    prods = conn.execute("SELECT p.id, p.name, p.product_url, s.name AS store FROM products_v2 p JOIN stores_v2 s ON p.store_id=s.id WHERE p.user_id=? ORDER BY p.name", (current_user()['id'],)).fetchall()
    conn.close()
    items = [{"id": p["id"], "name": p["name"] or "", "store": p["store"] or "", "code": product_id_from_url(p["product_url"]) or ""} for p in prods]
    return render_template("analytics.html", items=items, active="analytics", site_name=get_setting("site_name", "Birmarket Qiymət Patrulu"))

_sup_table_ok = False
def ensure_supplier_table():
    global _sup_table_ok
    if _sup_table_ok:
        return
    c = get_db()
    c.execute("CREATE TABLE IF NOT EXISTS supplier_items (id SERIAL PRIMARY KEY, user_id INTEGER NOT NULL, supplier TEXT NOT NULL, product_name TEXT NOT NULL, barcode TEXT DEFAULT '', price REAL NOT NULL, created_at TEXT)")
    c.execute("ALTER TABLE supplier_items ADD COLUMN IF NOT EXISTS bought_on TEXT DEFAULT ''")
    c.execute("ALTER TABLE supplier_items ADD COLUMN IF NOT EXISTS doc_no TEXT DEFAULT ''")
    c.execute("CREATE TABLE IF NOT EXISTS onec_items (user_id INTEGER NOT NULL, barcode TEXT NOT NULL, product_name TEXT DEFAULT '', unit_cost REAL, PRIMARY KEY (user_id, barcode))")
    c.commit()
    c.close()
    _sup_table_ok = True

def _sup_norm(v):
    return str(v or '').lower().replace('ı', 'i').replace('ə', 'e').replace('ş', 's').replace('ö', 'o').replace('ü', 'u').replace('ğ', 'g').replace('ç', 'c').strip()

def _sup_date(v):
    """Tarixi YYYY-MM-DD formatına salır (DD.MM.YYYY, DD/MM/YYYY və ya Excel tarixi)."""
    if v is None or v == '':
        return ''
    if hasattr(v, 'strftime'):
        return v.strftime('%Y-%m-%d')
    s = str(v).strip()
    m = re.match(r'(\d{1,2})[./-](\d{1,2})[./-](\d{4})', s)
    if m:
        return f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"
    m = re.match(r'(\d{4})-(\d{2})-(\d{2})', s)
    if m:
        return s[:10]
    return s[:20]

def _supplier_card(uid, barcode, name):
    """Məhsul kartı: şəkil, ad və satış qiyməti (mağazadakı cari qiymət)."""
    card = {"title": name, "image": None, "sale": None}
    if not barcode:
        return card
    conn = get_db()
    p = conn.execute("SELECT name, current_price, product_url FROM products_v2 WHERE user_id=? AND barcode=? ORDER BY id LIMIT 1", (uid, barcode)).fetchone()
    code = None
    if p:
        card["title"] = p['name'] or name
        card["sale"] = float(p['current_price'] or 0) or None
        code = product_id_from_url(p['product_url'])
    if not code:
        b = conn.execute("SELECT product_code FROM product_barcodes WHERE user_id=? AND barcode=? LIMIT 1", (uid, barcode)).fetchone()
        code = b['product_code'] if b else None
    stores = conn.execute("SELECT * FROM stores_v2 WHERE user_id=? AND approved=1 AND bearer_token<>''", (uid,)).fetchall()
    conn.close()
    if code and stores:
        try:
            attr = find_product_row(stores[0]['bearer_token'].replace("Bearer ", "", 1), code)
        except Exception:
            attr = None
        if attr:
            card["title"] = attr.get("name_az") or attr.get("name_ru") or name
            for im in attr.get("new_images") or []:
                u = ((im.get("small") or im.get("medium") or im.get("big") or {}).get("url"))
                if u:
                    card["image"] = u
                    break
            if not card["image"]:
                ph = attr.get("photos") or {}
                card["image"] = ph.get("img_url_thumbnail") or ph.get("img_url_standard")
    return card

@app.route('/suppliers')
@login_required
def suppliers_page():
    """Tədarükçülər: məhsulu barkodla və ya adla axtar, kimdən neçəyə alındığını gör."""
    ensure_supplier_table()
    uid = session['user_id']
    conn = get_db()
    suppliers = [r['supplier'] for r in conn.execute("SELECT DISTINCT supplier FROM supplier_items WHERE user_id=? ORDER BY supplier", (uid,)).fetchall()]
    conn.close()
    return render_template("suppliers.html", site_name=get_setting("site_name", "Birmarket Qiymət Patrulu"),
                           suppliers=suppliers, active="suppliers")

@app.route('/suppliers/search')
@login_required
def suppliers_search():
    ensure_supplier_table()
    q = (request.args.get('q') or '').strip()[:120]
    if len(q) < 2:
        return jsonify({"items": []})
    conn = get_db()
    rows = conn.execute("SELECT barcode, product_name, MAX(bought_on) AS last FROM supplier_items WHERE user_id=? AND (barcode ILIKE ? OR product_name ILIKE ?) GROUP BY barcode, product_name ORDER BY product_name LIMIT 30",
                        (session['user_id'], '%' + q + '%', '%' + q + '%')).fetchall()
    items = [{"barcode": r['barcode'] or '', "name": r['product_name'], "last": r['last'] or ''} for r in rows]
    seen = {i['barcode'] for i in items if i['barcode']}
    # 1) mağazadakı məhsullar — adı mağazadakı kimi gəlir
    seen_names = set()
    for r in conn.execute("SELECT barcode, name FROM products_v2 WHERE user_id=? AND (barcode ILIKE ? OR name ILIKE ?) ORDER BY name LIMIT 30",
                          (session['user_id'], '%' + q + '%', '%' + q + '%')).fetchall():
        if r['barcode']:
            if r['barcode'] in seen:
                continue
            seen.add(r['barcode'])
        else:
            # barkodu olmayan mağaza məhsulu — adına görə bir dəfə göstərilir
            if r['name'] in seen_names:
                continue
            seen_names.add(r['name'])
        items.append({"barcode": r['barcode'] or '', "name": r['name'], "last": ""})
    # 2) mağazada yoxdursa — 1C Excel-dəki ad
    onec = conn.execute("SELECT barcode, product_name FROM onec_items WHERE user_id=? AND (barcode ILIKE ? OR product_name ILIKE ?) ORDER BY product_name LIMIT 30",
                        (session['user_id'], '%' + q + '%', '%' + q + '%')).fetchall()
    for r in onec:
        if r['barcode'] and r['barcode'] not in seen:
            seen.add(r['barcode'])
            items.append({"barcode": r['barcode'], "name": r['product_name'] or r['barcode'], "last": ""})
    # köhnə 1C yükləmələri (ad yox idi, yalnız barkod və maya) — məhsul adı mağazadan götürülür
    for r in conn.execute("SELECT barcode FROM barcode_costs WHERE user_id=? AND barcode ILIKE ? LIMIT 30", (session['user_id'], '%' + q + '%')).fetchall():
        b = r['barcode']
        if b in seen:
            continue
        seen.add(b)
        p = conn.execute("SELECT name FROM products_v2 WHERE user_id=? AND barcode=? LIMIT 1", (session['user_id'], b)).fetchone()
        items.append({"barcode": b, "name": (p['name'] if p else b), "last": ""})
    conn.close()
    return jsonify({"items": items})

@app.route('/suppliers/product')
@login_required
def suppliers_product():
    ensure_supplier_table()
    uid = session['user_id']
    barcode = (request.args.get('barcode') or '').strip()[:32]
    name = (request.args.get('name') or '').strip()[:200]
    code = (request.args.get('code') or '').strip()[:20]
    conn = get_db()
    # Birmarket kodu verilibsə (Birmarket axtarış nəticəsi) — onun barkodlarını mağaza məlumatından tap
    code_bcs = set()
    if code and not barcode:
        for r in conn.execute("SELECT barcode FROM product_barcodes WHERE user_id=? AND product_code=?", (uid, code)).fetchall():
            if r['barcode']:
                code_bcs.add(r['barcode'])
        for r in conn.execute("SELECT barcode, product_url FROM products_v2 WHERE user_id=? AND barcode<>'' AND product_url LIKE ?", (uid, '%/product/' + code + '%')).fetchall():
            if r['barcode'] and product_id_from_url(r['product_url']) == code:
                code_bcs.add(r['barcode'])
    resolved = barcode or (sorted(code_bcs)[0] if code_bcs else '')
    # uyğunluq: barkod varsa yalnız barkodla; yoxdursa (barkodsuz məhsul) ad üzrə, böyük-kiçik hərf fərqi olmadan
    bcs = [barcode] if barcode else sorted(code_bcs)
    conds, params = [], [uid]
    if bcs:
        conds.append("barcode IN (%s)" % ','.join('?' for _ in bcs))
        params += bcs
    if name and not barcode:
        conds.append("LOWER(TRIM(product_name))=?")
        params.append(name.lower().strip())
    rows = []
    if conds:
        rows = conn.execute("SELECT id, bought_on, supplier, price FROM supplier_items WHERE user_id=? AND (%s) ORDER BY bought_on DESC, id DESC" % ' OR '.join(conds), params).fetchall()
    out = [{"id": r['id'], "date": r['bought_on'] or '', "supplier": r['supplier'], "price": float(r['price'])} for r in rows]
    if not out and bcs:
        for bc_ in bcs:
            o = conn.execute("SELECT unit_cost FROM onec_items WHERE user_id=? AND barcode=?", (uid, bc_)).fetchone()
            cost = o['unit_cost'] if o else None
            if cost is None:
                bc = conn.execute("SELECT cost FROM barcode_costs WHERE user_id=? AND barcode=?", (uid, bc_)).fetchone()
                cost = bc['cost'] if bc else None
            if cost is not None:
                out = [{"id": None, "date": "", "supplier": "1C faylı", "price": float(cost)}]
                break
    conn.close()
    card = _supplier_card(uid, resolved, name)
    card["barcode"] = resolved
    return jsonify({"card": card, "rows": out})

@app.route('/suppliers/add', methods=['POST'])
@login_required
def suppliers_add():
    ensure_supplier_table()
    supplier = (request.form.get('supplier') or '').strip()[:120]
    name = (request.form.get('product_name') or '').strip()[:200]
    barcode = (request.form.get('barcode') or '').strip()[:32]
    bought = _sup_date(request.form.get('bought_on')) or datetime.now().strftime('%Y-%m-%d')
    try:
        price = float(str(request.form.get('price') or '0').replace(',', '.'))
    except ValueError:
        price = 0
    fetch = request.headers.get('X-Requested-With') == 'fetch'
    if not supplier or not name or price <= 0:
        msg = "Tədarükçü, məhsul adı və alış qiyməti (0-dan böyük) yazın."
        if fetch:
            return jsonify({"ok": False, "msg": msg})
        flash(msg)
        return redirect(url_for('suppliers_page'))
    conn = get_db()
    conn.execute("INSERT INTO supplier_items (user_id, supplier, product_name, barcode, price, bought_on, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (session['user_id'], supplier, name, barcode, price, bought, datetime.now().strftime("%Y-%m-%d %H:%M")))
    conn.commit()
    conn.close()
    if fetch:
        return jsonify({"ok": True, "msg": "Alış əlavə olundu"})
    return redirect(url_for('suppliers_page'))

@app.route('/api/suppliers')
@login_required
def api_suppliers():
    ensure_supplier_table()
    conn = get_db()
    names = [r['supplier'] for r in conn.execute("SELECT DISTINCT supplier FROM supplier_items WHERE user_id=? ORDER BY supplier", (session['user_id'],)).fetchall()]
    conn.close()
    return jsonify({"ok": True, "items": names})

@app.route('/suppliers/import', methods=['POST'])
@login_required
def suppliers_import():
    """Excel (.xlsx) faylından alış tarixçəsi: tarix, tədarükçü, barkod, məhsul adı, qiymət."""
    import zipfile
    ensure_supplier_table()
    back = redirect(url_for('suppliers_page'))
    f = request.files.get('file')
    if not f or not f.filename.lower().endswith('.xlsx'):
        flash("Yalnız .xlsx faylı yükləyin.")
        return back
    raw = f.read()
    if len(raw) > 15_000_000:
        flash("Fayl çox böyükdür.")
        return back
    try:
        src = zipfile.ZipFile(io.BytesIO(raw))
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as out:
            for info in src.infolist():
                out.writestr(info.filename.replace('SharedStrings.xml', 'sharedStrings.xml'), src.read(info.filename))
        buf.seek(0)
        rows = list(openpyxl.load_workbook(buf, data_only=True, read_only=True).worksheets[0].iter_rows(values_only=True))
    except Exception as e:
        flash(f"Fayl oxunmadı ({type(e).__name__}: {str(e)[:160]})")
        return back
    KEYS = {'date': ('tarix', 'date'), 'supplier': ('tedarukcu', 'teminatc', 'satici', 'supplier', 'kimden'),
            'barcode': ('barkod', 'strixkod'), 'name': ('mehsul', 'mal', 'ad'), 'price': ('qiymet', 'alis', 'maya', 'price')}
    hdr, cols = None, {}
    for i, r in enumerate(rows[:30]):
        found = {}
        for j, c in enumerate(r):
            n = _sup_norm(c)
            if not n:
                continue
            for key, words in KEYS.items():
                if key not in found and any(w in n for w in words):
                    found[key] = j
        if 'supplier' in found and 'price' in found:
            hdr, cols = i, found
            break
    if hdr is None:
        flash("Faylda 'Tədarükçü' və 'Qiymət' sütunları tapılmadı. Başlıq sətirində bu sözlər olmalıdır.")
        return back
    def cell(r, k):
        j = cols.get(k)
        return r[j] if j is not None and j < len(r) else None
    uid = session['user_id']
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    added = 0
    conn = get_db()
    for r in rows[hdr + 1:]:
        sup = str(cell(r, 'supplier') or '').strip()[:120]
        try:
            price = float(str(cell(r, 'price') or 0).replace(',', '.'))
        except ValueError:
            continue
        bc = cell(r, 'barcode')
        bc = str(int(bc)) if isinstance(bc, float) else str(bc or '').strip()
        bc = bc[:32]
        name = str(cell(r, 'name') or '').strip()[:200]
        if not sup or price <= 0 or not (name or bc):
            continue
        conn.execute("INSERT INTO supplier_items (user_id, supplier, product_name, barcode, price, bought_on, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (uid, sup, name or bc, bc, price, _sup_date(cell(r, 'date')), now))
        added += 1
    conn.commit()
    conn.close()
    flash(f"{added} sətir yükləndi.")
    return back

@app.route('/suppliers/<int:sid>/delete', methods=['POST'])
@login_required
def suppliers_delete(sid):
    ensure_supplier_table()
    conn = get_db()
    conn.execute("DELETE FROM supplier_items WHERE user_id=? AND id=?", (session['user_id'], sid))
    conn.commit()
    conn.close()
    if request.headers.get('X-Requested-With') == 'fetch':
        return jsonify({"ok": True})
    return redirect(url_for('suppliers_page'))

@app.route('/market')
@login_required
def market_page():
    user = current_user()
    period = request.args.get('period', 'month')
    if period not in ('day', 'week', 'month'):
        period = 'month'
    days = {'day': 1, 'week': 7, 'month': 30}[period]
    store_id = request.args.get('store', type=int)
    today = (datetime.utcnow() + timedelta(hours=4)).date()
    start = today - timedelta(days=days - 1)
    rows = orders_since(user, 31, store_id)
    agg, tot = {}, {"qty": 0, "rev": 0.0, "orders": 0}
    for o in rows:
        if o.get("cancelled"):
            continue
        d = _baku(o)
        if d is None or not (start <= d.date() <= today):
            continue
        tot["orders"] += 1
        for i in o["items"]:
            q = int(i["qty"] or 0)
            pr = float(i["price"] or 0)
            key = i["offer_id"] or i["name"]
            a = agg.setdefault(key, {"name": i["name"], "img": i["img"], "qty": 0, "rev": 0.0, "pmin": None, "pmax": None, "stores": set()})
            a["qty"] += q
            a["rev"] += pr * q
            a["pmin"] = pr if a["pmin"] is None else min(a["pmin"], pr)
            a["pmax"] = pr if a["pmax"] is None else max(a["pmax"], pr)
            a["stores"].add(o.get("store") or "")
            tot["qty"] += q
            tot["rev"] += pr * q
    items = sorted(agg.values(), key=lambda a: (a["qty"], a["rev"]), reverse=True)[:20]
    for a in items:
        a["avg"] = round(a["rev"] / a["qty"], 2) if a["qty"] else 0
        a["rev"] = round(a["rev"], 2)
        a["stores"] = ", ".join(sorted(x for x in a["stores"] if x))
    tot["rev"] = round(tot["rev"], 2)
    conn = get_db()
    stores = conn.execute("SELECT id, name FROM stores_v2 WHERE user_id=?", (user['id'],)).fetchall()
    conn.close()
    return render_template("market.html", site_name=get_setting("site_name", "Birmarket Qiymət Patrulu"),
        items=items, tot=tot, period=period, store_id=store_id, stores=stores, start=start, today=today, active="market")

BM_NOTIF_API = "https://bbu.umico.az/api/v1/merchant-notifications?page=1&per_page=50"

def fetch_bm_notifications(st):
    """Birmarket satıcı bildirişləri: (siyahı, xəta)."""
    token = st['bearer_token'].replace("Bearer ", "", 1)
    headers = {"Authorization": token, "Accept": "application/json", "Accept-Language": "az",
               "Origin": "https://business.umico.az", "Referer": "https://business.umico.az/",
               "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}
    try:
        r = requests.get(BM_NOTIF_API, timeout=15, headers=headers)
        if r.status_code == 401 or r.status_code == 403:
            r = requests.get(BM_NOTIF_API, timeout=15, headers={**headers, "Authorization": "Bearer " + token})
        if r.status_code != 200:
            return [], f"HTTP {r.status_code}"
        data = r.json()
    except Exception as e:
        return [], str(e)[:120]
    def find_list(d, depth=0):
        """Cavabın içində ilk dict-lərdən ibarət siyahını tapır (struktur fərqli ola bilər)."""
        if isinstance(d, list) and d and all(isinstance(x, dict) for x in d):
            return d
        if depth < 3 and isinstance(d, dict):
            for v in d.values():
                found = find_list(v, depth + 1)
                if found:
                    return found
        return None
    items = find_list(data) or []
    if not items:
        raw = data.get("data") if isinstance(data, dict) else data
        if raw in ([], {}, None, ""):
            return [], ""  # oxunmamış bildiriş yoxdur
        keys = list(data.keys())[:8] if isinstance(data, dict) else type(data).__name__
        return [], f"Bildiriş formatı tanınmadı. Cavabın sahələri: {keys}"
    EVENTS = {"product_offer_disabled": "Məhsul deaktiv olundu", "product_offer_enabled": "Məhsul aktiv oldu"}
    REASONS = {"qty_zero": "stok sıfırdır"}
    out = []
    for n in items:
        if not isinstance(n, dict):
            continue
        ev = n.get("event_type") or ""
        reason = REASONS.get(n.get("reason") or "", n.get("reason") or "")
        pname = n.get("product_name") or ""
        text = " · ".join(x for x in [pname, reason] if x)
        out.append({
            "store": st['name'],
            "title": n.get("title") or n.get("subject") or EVENTS.get(ev) or ev or "Bildiriş",
            "text": n.get("text") or n.get("body") or n.get("message") or text,
            "date": baku_time(n.get("notification_created_at") or n.get("created_at") or n.get("date")),
            "read": bool(n.get("read") or n.get("is_read")),
        })
    return out, ""

@app.route('/notifications')
@login_required
def notifications_page():
    user = current_user()
    conn = get_db()
    stores = conn.execute("SELECT * FROM stores_v2 WHERE user_id=?", (user['id'],)).fetchall()
    conn.close()
    today = datetime.now().strftime("%Y-%m-%d")
    stores = [st for st in stores if store_active(st, today)]
    items, errors = [], []
    if stores:
        with ThreadPoolExecutor(max_workers=min(len(stores), 3)) as pool:
            for st, (found, error) in zip(stores, pool.map(fetch_bm_notifications, stores)):
                items.extend(found)
                if error:
                    errors.append(f"{st['name']}: {error}")
    items.sort(key=lambda n: n["date"] or "", reverse=True)
    return render_template("notifications.html", site_name=get_setting("site_name", "Birmarket Qiymət Patrulu"),
        items=items, errors=errors, active="notifications")

CHATS_API = "https://mp-chat.birmarket.az/api/v1/supplier/conversations?page=1&per_page=50"

def _first(d, *keys):
    for k in keys:
        v = d.get(k) if isinstance(d, dict) else None
        if isinstance(v, dict):
            v = v.get("name") or v.get("full_name") or v.get("title") or v.get("text") or v.get("body")
        if v not in (None, ""):
            return v
    return ""

def fetch_bm_chats(st):
    """Alıcılarla söhbətlər: (siyahı, xəta)."""
    token = st['bearer_token'].replace("Bearer ", "", 1)
    headers = {"Authorization": token, "Accept": "application/json", "Accept-Language": "az",
               "Origin": "https://business.umico.az", "Referer": "https://business.umico.az/",
               "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}
    try:
        r = requests.get(CHATS_API, timeout=15, headers=headers)
        if r.status_code in (401, 403):
            r = requests.get(CHATS_API, timeout=15, headers={**headers, "Authorization": "Bearer " + token})
        if r.status_code != 200:
            return [], f"HTTP {r.status_code}"
        data = r.json()
    except Exception as e:
        return [], str(e)[:120]
    def find_list(d, depth=0):
        if isinstance(d, list) and d and all(isinstance(x, dict) for x in d):
            return d
        if depth < 3 and isinstance(d, dict):
            for v in d.values():
                found = find_list(v, depth + 1)
                if found:
                    return found
        return None
    items = find_list(data) or []
    if not items:
        raw = data.get("data") if isinstance(data, dict) else data
        if raw in ([], {}, None, ""):
            return [], ""
        keys = list(data.keys())[:8] if isinstance(data, dict) else type(data).__name__
        return [], f"Söhbət formatı tanınmadı. Cavabın sahələri: {keys}"
    out = []
    for c in items:
        attr = c.get("attributes") if isinstance(c.get("attributes"), dict) else c
        last = attr.get("last_message") if isinstance(attr.get("last_message"), dict) else {}
        out.append({
            "sid": st['id'],
            "conv": str(c.get("id") or attr.get("id") or attr.get("conversation_id") or ""),
            "store": st['name'],
            "buyer": _first(attr, "buyer_name", "customer_name", "buyer", "customer", "user", "name") or "Alıcı",
            "text": _first(last, "text", "body", "message", "content") or _first(attr, "last_message_text", "last_message") or "",
            "date": baku_time(_first(last, "created_at", "sent_at") or attr.get("updated_at") or attr.get("last_message_at") or attr.get("created_at")),
            "unread": bool(attr.get("unread") or attr.get("is_unread") or (attr.get("unread_count") or 0)),
        })
    return out, ""

def fetch_bm_chats_healed(st):
    """Söhbət sorğusu 401/403 verəndə (token köhnəlib) mağaza saxlanmış şifrə ilə bir dəfə yenidən daxil olur.
    Yalnız istifadəçi söhbətləri açanda işləyir, fonda boş sorğu göndərmir."""
    items, err = fetch_bm_chats(st)
    if err and any(code in err for code in ("401", "403")):
        try:
            pwd = dec(st['bm_password'])
        except Exception:
            pwd = ""
        if pwd:
            res = login_and_sync_birmarket(st['bm_login'], pwd)
            if res["ok"]:
                conn = get_db()
                try:
                    conn.execute("UPDATE stores_v2 SET bearer_token=?, name=? WHERE id=?", (res["token"], res["store_name"] if res.get("name_ok") else st['name'], st['id']))
                    conn.commit()
                finally:
                    conn.close()
                st = {"id": st['id'], "name": res["store_name"] or st['name'], "bearer_token": res["token"]}
                items, err = fetch_bm_chats(st)
    return items, err

MP_CHAT = "https://mp-chat.birmarket.az/api/v1/supplier/conversations"

def chat_headers(token):
    return {"Authorization": "Bearer " + token, "Accept": "application/json", "Accept-Language": "az",
            "Origin": "https://business.umico.az", "Referer": "https://business.umico.az/",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}

def fetch_chat_messages(st, conv_id):
    token = st['bearer_token'].replace("Bearer ", "", 1)
    try:
        r = requests.get(f"{MP_CHAT}/{conv_id}/messages?limit=50", timeout=15, headers=chat_headers(token))
        if r.status_code != 200:
            return [], f"Mesajlar alınmadı (HTTP {r.status_code})"
        msgs = ((r.json() or {}).get("data") or {}).get("messages") or []
    except Exception as e:
        return [], f"Mesajlar alınmadı ({str(e)[:80]})"
    msgs.sort(key=lambda m: m.get("seq") or 0)
    return msgs, ""

def mark_chat_read(st, conv_id, seq):
    token = st['bearer_token'].replace("Bearer ", "", 1)
    requests.put(f"{MP_CHAT}/{conv_id}/read", json={"seq": seq}, timeout=10, headers=chat_headers(token))

@app.route('/chat/<int:sid>/<conv>')
@login_required
def chat_page(sid, conv):
    if not re.fullmatch(r'[0-9a-fA-F-]{36}', conv or ""):
        abort(404)
    user = current_user()
    conn = get_db()
    st = conn.execute("SELECT * FROM stores_v2 WHERE id=? AND user_id=?", (sid, user['id'])).fetchone()
    conn.close()
    if not st or not st['bearer_token']:
        abort(404)
    msgs, err = fetch_chat_messages(st, conv)
    if msgs and any(m.get("sender_type") == "CUSTOMER" for m in msgs):
        try:
            mark_chat_read(st, conv, max(m.get("seq") or 0 for m in msgs))
        except Exception:
            pass
    for m in msgs:
        m["mine"] = m.get("sender_type") == "SUPPLIER"
        m["time"] = baku_time(m.get("created_at"))
    return render_template("chat_view.html", site_name=get_setting("site_name", "Birmarket Qiymət Patrulu"),
        msgs=msgs, errors=[err] if err else [], store=st['name'], conv=conv, sid=sid, active="chats")

def send_chat_message(st, conv_id, text):
    import uuid
    token = st['bearer_token'].replace("Bearer ", "", 1)
    r = requests.post(f"{MP_CHAT}/{conv_id}/messages", json={"body": text, "client_msg_id": str(uuid.uuid4())},
                      timeout=15, headers=chat_headers(token))
    if r.status_code not in (200, 201):
        raise RuntimeError(f"HTTP {r.status_code}")

@app.route('/chat/<int:sid>/<conv>/send', methods=['POST'])
@login_required
def chat_send(sid, conv):
    if not re.fullmatch(r'[0-9a-fA-F-]{36}', conv or ""):
        abort(404)
    user = current_user()
    conn = get_db()
    st = conn.execute("SELECT * FROM stores_v2 WHERE id=? AND user_id=?", (sid, user['id'])).fetchone()
    conn.close()
    if not st or not st['bearer_token']:
        abort(404)
    text = (request.form.get('body') or '').strip()[:1000]
    if not text:
        flash("Mesaj boşdur.")
    else:
        try:
            send_chat_message(st, conv, text)
            flash("Mesaj göndərildi.")
        except Exception as e:
            flash(f"Göndərilmədi: {str(e)[:100]}")
    return redirect(url_for('chat_page', sid=sid, conv=conv))

@app.route('/chats')
@login_required
def chats_page():
    user = current_user()
    conn = get_db()
    stores = conn.execute("SELECT * FROM stores_v2 WHERE user_id=?", (user['id'],)).fetchall()
    conn.close()
    today = datetime.now().strftime("%Y-%m-%d")
    stores = [st for st in stores if store_active(st, today)]
    items, errors = [], []
    if stores:
        with ThreadPoolExecutor(max_workers=min(len(stores), 3)) as pool:
            for st, (found, error) in zip(stores, pool.map(fetch_bm_chats_healed, stores)):
                items.extend(found)
                if error:
                    errors.append(f"{st['name']}: {error}")
    items.sort(key=lambda c: (c["unread"], c["date"] or ""), reverse=True)
    return render_template("chats.html", site_name=get_setting("site_name", "Birmarket Qiymət Patrulu"),
        items=items, errors=errors, active="chats")

@app.route('/api/notifications')
@login_required
def api_notifications():
    user = current_user()
    conn = get_db()
    stores = conn.execute("SELECT * FROM stores_v2 WHERE user_id=?", (user['id'],)).fetchall()
    conn.close()
    today = datetime.now().strftime("%Y-%m-%d")
    stores = [st for st in stores if store_active(st, today)]
    items, errors = [], []
    if stores:
        with ThreadPoolExecutor(max_workers=min(len(stores), 3)) as pool:
            for st, (found, error) in zip(stores, pool.map(fetch_bm_notifications, stores)):
                items.extend(found)
                if error:
                    errors.append(f"{st['name']}: {error}")
    items.sort(key=lambda n: n["date"] or "", reverse=True)
    return jsonify({"items": items, "errors": errors})

@app.route('/api/chats')
@login_required
def api_chats():
    user = current_user()
    conn = get_db()
    stores = conn.execute("SELECT * FROM stores_v2 WHERE user_id=?", (user['id'],)).fetchall()
    conn.close()
    today = datetime.now().strftime("%Y-%m-%d")
    stores = [st for st in stores if store_active(st, today)]
    items, errors = [], []
    if stores:
        with ThreadPoolExecutor(max_workers=min(len(stores), 3)) as pool:
            for st, (found, error) in zip(stores, pool.map(fetch_bm_chats_healed, stores)):
                items.extend(found)
                if error:
                    errors.append(f"{st['name']}: {error}")
    items.sort(key=lambda c: (c["unread"], c["date"] or ""), reverse=True)
    return jsonify({"items": items, "errors": errors})

@app.route('/api/chat/<int:sid>/<conv>')
@login_required
def api_chat(sid, conv):
    if not re.fullmatch(r'[0-9a-fA-F-]{36}', conv or ""):
        abort(404)
    user = current_user()
    conn = get_db()
    st = conn.execute("SELECT * FROM stores_v2 WHERE id=? AND user_id=?", (sid, user['id'])).fetchone()
    conn.close()
    if not st or not st['bearer_token']:
        abort(404)
    msgs, err = fetch_chat_messages(st, conv)
    if msgs and any(m.get("sender_type") == "CUSTOMER" for m in msgs):
        try:
            mark_chat_read(st, conv, max(m.get("seq") or 0 for m in msgs))
        except Exception:
            pass
    out = []
    for m in msgs:
        out.append({
            "mine": m.get("sender_type") == "SUPPLIER",
            "body": m.get("body") or ("[" + (m.get("kind") or "mesaj") + "]"),
            "time": baku_time(m.get("created_at")),
        })
    return jsonify({"store": st['name'], "msgs": out, "errors": [err] if err else []})

@app.route('/api/chat/<int:sid>/<conv>/send', methods=['POST'])
@login_required
def api_chat_send(sid, conv):
    if not re.fullmatch(r'[0-9a-fA-F-]{36}', conv or ""):
        abort(404)
    user = current_user()
    conn = get_db()
    st = conn.execute("SELECT * FROM stores_v2 WHERE id=? AND user_id=?", (sid, user['id'])).fetchone()
    conn.close()
    if not st or not st['bearer_token']:
        abort(404)
    text = (request.form.get('body') or (request.get_json(silent=True) or {}).get('body') or '').strip()[:1000]
    if not text:
        return jsonify({"ok": False, "msg": "Mesaj boşdur."})
    try:
        send_chat_message(st, conv, text)
        return jsonify({"ok": True, "msg": "Mesaj göndərildi."})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Göndərilmədi: {str(e)[:100]}"})

@app.route('/api/products')
@login_required
def api_products():
    """Yerli məhsul siyahısı (qalıq, əl ilə qiymət, alt limit) — Android idarəetmə ekranı üçün."""
    ensure_manual_col()
    user = current_user()
    q = (request.args.get('q') or '').strip().lower()
    conn = get_db()
    rows = conn.execute("""SELECT p.id, p.name, p.qty, p.manual_price, p.min_allowed_price, p.current_price, p.offer_id, p.product_url,
        p.cost_price, p.margin_val, p.margin_type, s.name AS store
        FROM products_v2 p JOIN stores_v2 s ON s.id=p.store_id WHERE p.user_id=? ORDER BY p.name""", (user['id'],)).fetchall()
    bc_rows = conn.execute("SELECT product_code, barcode FROM product_barcodes WHERE user_id=? ORDER BY barcode", (user['id'],)).fetchall()
    conn.close()
    bc_map = {}
    for b in bc_rows:
        bc_map.setdefault(b['product_code'], []).append(b['barcode'])
    items = []
    for r in rows:
        name = r['name'] or ''
        if q and q not in name.lower() and q not in str(r['offer_id'] or '').lower():
            continue
        code = product_id_from_url(r['product_url']) or ''
        items.append({
            "id": r['id'], "name": name, "store": r['store'] or '',
            "qty": float(r['qty'] or 0), "manual_price": float(r['manual_price'] or 0),
            "min_price": float(r['min_allowed_price'] or 0),
            "price": float(r['current_price'] or 0),
            "cost": float(r['cost_price'] or 0), "margin": float(r['margin_val'] or 0),
            "margin_type": r['margin_type'] or "azn",
            "barcodes": bc_map.get(code, []),
        })
    return jsonify({"ok": True, "items": items[:300]})

@app.route('/api/product-edit', methods=['POST'])
@login_required
def api_product_edit():
    """Məhsul redaktəsi (Android): maya, marja və barkodlar. barcodes verilməyibsə barkodlara toxunulmur."""
    ensure_barcode_col()
    ensure_barcode_tables()
    uid = session['user_id']
    try:
        pid = int(request.form.get('id') or 0)
    except ValueError:
        return jsonify({"ok": False, "msg": "Məhsul tapılmadı"})
    conn = get_db()
    p = conn.execute("SELECT * FROM products_v2 WHERE id=? AND user_id=?", (pid, uid)).fetchone()
    if not p:
        conn.close()
        return jsonify({"ok": False, "msg": "Məhsul tapılmadı"})
    try:
        cost = float(request.form.get('cost_price') or 0)
        mval = float(request.form.get('margin_val') or 0)
    except ValueError:
        conn.close()
        return jsonify({"ok": False, "msg": "Rəqəm düzgün deyil"})
    mtype = request.form.get('margin_type', 'azn')
    if mtype not in ('azn', 'pct'):
        mtype = 'azn'
    cpct = comm_pct_for(conn, p['sub_category'])
    min_p = calc_min_price(cost, mval, mtype, cpct, p['length_cm'], p['width_cm'], p['height_cm'], p['weight_kg'], months=p['max_months'])
    conn.execute("UPDATE products_v2 SET cost_price=?, margin_val=?, margin_type=?, min_allowed_price=?, last_status=? WHERE id=?",
        (cost, mval, mtype, min_p, "Yoxlanılır" if cost > 0 else "Maya daxil edin", pid))
    code = product_id_from_url(p['product_url']) or ''
    if 'barcodes' in request.form and code:
        bcs = [b.strip()[:32] for b in re.split(r'[,;\s]+', request.form.get('barcodes', '')) if b.strip()][:20]
        conn.execute("DELETE FROM product_barcodes WHERE user_id=? AND product_code=?", (uid, code))
        for b in bcs:
            conn.execute("INSERT INTO product_barcodes (user_id, product_code, barcode) VALUES (?, ?, ?) ON CONFLICT (user_id, barcode) DO UPDATE SET product_code=EXCLUDED.product_code", (uid, code, b))
    conn.commit()
    barcodes = [r['barcode'] for r in conn.execute("SELECT barcode FROM product_barcodes WHERE user_id=? AND product_code=? ORDER BY barcode", (uid, code)).fetchall()] if code else []
    conn.close()
    return jsonify({"ok": True, "msg": "Yadda saxlanıldı", "min": round(min_p, 2), "cost": cost, "margin": mval, "margin_type": mtype, "barcodes": barcodes})

@app.route('/api/stores')
@login_required
def api_stores():
    user = current_user()
    today = (datetime.utcnow() + timedelta(hours=4)).strftime("%Y-%m-%d")
    conn = get_db()
    rows = conn.execute("SELECT id, name, approved, expires_at, bearer_token, bm_login FROM stores_v2 WHERE user_id=? ORDER BY id", (user['id'],)).fetchall()
    conn.close()
    items = []
    for r in rows:
        exp = str(r['expires_at'] or '')
        L = store_limits(r['id']) or {}
        paused = bool(L.get('paused'))
        rating = L.get('rating')
        if not r['approved']:
            status = 'wait'
        elif exp and exp < today:
            status = 'expired'
        elif paused:
            status = 'paused'
        else:
            status = 'active'
        items.append({
            "id": r['id'], "name": r['name'] or '', "approved": bool(r['approved']),
            "expires_at": exp, "active": bool(r['approved']) and (not exp or exp >= today),
            "has_token": bool(r['bearer_token']),
            "bm_login": r['bm_login'] or '', "status": status,
            "rating": rating, "rating_zone": rating_zone(rating)[1] if rating is not None else '',
            "count": L.get('count') or 0, "limit": L.get('limit') or 0,
            "paused": paused, "limit_error": L.get('limit_error') or '',
        })
    return jsonify({"ok": True, "items": items})

@app.route('/api/clients')
@admin_required
def api_clients():
    conn = get_db()
    rows = conn.execute("SELECT id, username, is_active, expires_at FROM users WHERE role='client' ORDER BY id").fetchall()
    conn.close()
    items = [{"id": r['id'], "username": r['username'] or '', "is_active": bool(r['is_active']),
              "expires_at": str(r['expires_at'] or '')} for r in rows]
    return jsonify({"ok": True, "items": items})

@app.route('/api/market')
@login_required
def api_market():
    user = current_user()
    period = request.args.get('period', 'month')
    if period not in ('day', 'week', 'month'):
        period = 'month'
    days = {'day': 1, 'week': 7, 'month': 30}[period]
    store_id = request.args.get('store', type=int)
    today = (datetime.utcnow() + timedelta(hours=4)).date()
    start = today - timedelta(days=days - 1)
    rows = orders_since(user, 31, store_id)
    agg, tot = {}, {"qty": 0, "rev": 0.0, "orders": 0}
    for o in rows:
        if o.get("cancelled"):
            continue
        d = _baku(o)
        if d is None or not (start <= d.date() <= today):
            continue
        tot["orders"] += 1
        for i in o["items"]:
            q = int(i["qty"] or 0)
            pr = float(i["price"] or 0)
            key = i["offer_id"] or i["name"]
            a = agg.setdefault(key, {"name": i["name"], "qty": 0, "rev": 0.0, "pmin": None, "pmax": None, "stores": set()})
            a["qty"] += q
            a["rev"] += pr * q
            a["pmin"] = pr if a["pmin"] is None else min(a["pmin"], pr)
            a["pmax"] = pr if a["pmax"] is None else max(a["pmax"], pr)
            a["stores"].add(o.get("store") or "")
            tot["qty"] += q
            tot["rev"] += pr * q
    items = sorted(agg.values(), key=lambda a: (a["qty"], a["rev"]), reverse=True)[:20]
    out = []
    for a in items:
        out.append({"name": a["name"], "qty": a["qty"], "rev": round(a["rev"], 2),
                    "avg": round(a["rev"] / a["qty"], 2) if a["qty"] else 0,
                    "pmin": a["pmin"] or 0, "pmax": a["pmax"] or 0,
                    "stores": ", ".join(sorted(x for x in a["stores"] if x))})
    tot["rev"] = round(tot["rev"], 2)
    return jsonify({"ok": True, "period": period, "start": str(start), "today": str(today), "tot": tot, "items": out})

@app.route('/api/login', methods=['POST'])
def api_login():
    """Tətbiq üçün tək giriş: admin parolu → admin, Birmarket login+parolu → müştəri. Domen məhdudiyyəti yoxdur."""
    name = (request.form.get('username') or '').strip()
    pwd = (request.form.get('password') or '').strip()
    if too_many_attempts():
        return jsonify({"ok": False, "msg": "Çox sayda cəhd edildi, 10 dəqiqə sonra yoxlayın."}), 429
    conn = get_db()
    u = conn.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone()
    conn.close()
    if u and not password_ok(u['password'], pwd):
        u = None
    if u:
        if u['is_active'] == 0:
            return jsonify({"ok": False, "msg": inactive_message(u)})
        session.clear()
        session['user_id'] = u['id']
        session.permanent = True
        return jsonify({"ok": True, "role": u['role']})
    if BM_LOGIN.match(name):
        uid, message = birmarket_login(name, pwd)
        if uid:
            session.clear()
            session['user_id'] = uid
            session.permanent = True
            return jsonify({"ok": True, "role": "client"})
        return jsonify({"ok": False, "msg": message or "Login və ya şifrə yanlışdır!"})
    return jsonify({"ok": False, "msg": "Login və ya şifrə yanlışdır!"})

@app.route('/api/me')
@login_required
def api_me():
    u = current_user()
    exp = str(u['expires_at'] or '')
    days = None
    if u['role'] == 'client' and exp:
        try:
            days = (datetime.strptime(exp, "%Y-%m-%d").date() - datetime.now().date()).days
        except ValueError:
            days = None
    return jsonify({"ok": True, "username": u['username'], "role": u['role'], "expires_at": exp, "days_left": days})

@app.route('/api/settings')
@admin_required
def api_settings():
    return jsonify({"ok": True, "site_name": get_setting("site_name", "")})

@app.route('/api/price-history/<int:pid>')
@login_required
def api_price_history(pid):
    conn = get_db()
    own = conn.execute("SELECT id FROM products_v2 WHERE id=? AND user_id=?", (pid, current_user()['id'])).fetchone()
    if not own:
        conn.close()
        return jsonify({"points": []})
    rows = conn.execute("SELECT price, competitor, to_char(at, 'DD.MM HH24:MI') AS t FROM price_history WHERE product_id=? ORDER BY at DESC LIMIT 300", (pid,)).fetchall()
    conn.close()
    return jsonify({"points": [dict(r) for r in reversed(rows)]})

@app.route('/orders')
@login_required
def orders_page():
    user = current_user()
    conn = get_db()
    stores = conn.execute("SELECT * FROM stores_v2 WHERE user_id=?", (user['id'],)).fetchall()
    conn.close()
    today = datetime.now().strftime("%Y-%m-%d")
    stores = [st for st in stores if store_active(st, today)]
    if user['role'] == 'client' and user['expires_at'] and user['expires_at'] < today:
        stores = []
    req_view = request.args.get("view", "new")
    view = req_view if req_view in ORDER_VIEWS or req_view == "all" else "new"
    page = max(request.args.get("page", 1, type=int), 1)
    chosen = request.args.get("store", type=int)
    selected = [st for st in stores if not chosen or st['id'] == chosen]
    states = ORDER_VIEWS[view][1] if view in ORDER_VIEWS else ALL_ORDER_STATES
    rows, errors, pages = [], [], 1
    if selected:
        with ThreadPoolExecutor(max_workers=min(len(selected), 3)) as pool:
            for st, (found, total, error) in zip(selected, pool.map(lambda x: fetch_orders(x, states, page), selected)):
                rows.extend(found)
                pages = max(pages, total)
                if error:
                    errors.append(f"{st['name']}: {error}")
    rows.sort(key=lambda o: o["created"], reverse=True)
    return render_template("orders.html", site_name=get_setting("site_name", "Birmarket Qiymət Patrulu"),
        stores=stores, chosen=chosen, view=view, page=page, pages=pages, orders=rows, errors=errors)

def order_json(o):
    """Sifarişin Android üçün sadə JSON forması."""
    return {
        "sid": o["sid"], "oid": o["id"], "number": str(o.get("number") or ""), "store": o.get("store") or "",
        "date": o.get("date") or "", "total": str(o.get("total") or ""), "payment": o.get("payment") or "",
        "state": o.get("state") or "", "kind": o.get("kind") or "", "is_new": bool(o.get("is_new")),
        "cancelled": bool(o.get("cancelled")), "cancel_reason": o.get("cancel_reason") or "",
        "deadline": o.get("deadline") or "", "code": o.get("code") or "",
        "items": [{"name": i.get("name") or "", "qty": str(i.get("qty") or ""), "price": str(i.get("price") or ""),
                   "img": i.get("img") or "", "link": i.get("link") or ""} for i in (o.get("items") or [])],
    }

@app.route('/api/orders')
@login_required
def api_orders():
    user = current_user()
    conn = get_db()
    stores = conn.execute("SELECT * FROM stores_v2 WHERE user_id=?", (user['id'],)).fetchall()
    conn.close()
    today = datetime.now().strftime("%Y-%m-%d")
    stores = [st for st in stores if store_active(st, today)]
    if user['role'] == 'client' and user['expires_at'] and user['expires_at'] < today:
        stores = []
    req_view = request.args.get("view", "new")
    view = req_view if req_view in ORDER_VIEWS or req_view == "all" else "new"
    page = max(request.args.get("page", 1, type=int), 1)
    chosen = request.args.get("store", type=int)
    selected = [st for st in stores if not chosen or st['id'] == chosen]
    states = ORDER_VIEWS[view][1] if view in ORDER_VIEWS else ALL_ORDER_STATES
    rows, errors, pages = [], [], 1
    if selected:
        with ThreadPoolExecutor(max_workers=min(len(selected), 3)) as pool:
            for st, (found, total, error) in zip(selected, pool.map(lambda x: fetch_orders(x, states, page), selected)):
                rows.extend(found)
                pages = max(pages, total)
                if error:
                    errors.append(f"{st['name']}: {error}")
    rows.sort(key=lambda o: o["created"], reverse=True)
    return jsonify({
        "ok": True, "view": view, "page": page, "pages": pages,
        "stores": [{"id": st['id'], "name": st['name']} for st in stores],
        "orders": [order_json(o) for o in rows], "errors": errors,
        "labels_all_url": url_for('orders_labels_all', sid=chosen) if chosen else "",
        "store_act_url": url_for('orders_act', sid=chosen) if chosen else "",
    })

@app.route('/api/order/<int:sid>/<oid>')
@login_required
def api_order_detail(sid, oid):
    st = get_store_or_404(sid)
    o = find_order(st, oid)
    if not o:
        return jsonify({"ok": False, "msg": "Sifariş tapılmadı"}), 404
    whs, wh_err = get_warehouses(st) if o["is_new"] else ([], "")
    user = current_user()
    conn = get_db()
    rows = conn.execute("SELECT offer_id, name, product_url FROM products_v2 WHERE store_id=? AND user_id=?", (sid, user['id'])).fetchall()
    conn.close()
    item_links = {r['offer_id']: r['product_url'] for r in rows}
    name_links = {str(r['name'] or '').strip().lower(): r['product_url'] for r in rows}
    for it in o["items"]:
        it["link"] = item_links.get(it.get("offer_id")) or name_links.get(str(it.get("name") or "").strip().lower(), "")
    data = order_json(o)
    history = order_history(st, oid)
    info = {"ship_method": o.get("ship_method") or "", "paid": o.get("paid") or "", "deadline": o.get("deadline") or "",
            "assembled": o.get("assembled") or "", "pickup": o.get("pickup") or "", "to_logistics": o.get("to_logistics") or "",
            "note": o.get("note") or "", "customer": o.get("customer") or "", "pudo": o.get("pudo_name") or ""}
    return jsonify({
        "ok": True, "order": data, "info": info,
        "history": [{"when": str(w or ""), "name": str(n or "")} for w, n in history],
        "warehouses": [{"id": str(w.get("id")), "label": w.get("label") or ""} for w in whs],
        "default_warehouse": str(store_default_warehouse(sid) or ""), "wh_error": wh_err,
        "label_url": url_for('order_label', sid=sid, oid=oid), "act_url": url_for('order_act', sid=sid, oid=oid),
    })

@app.route('/save-settings', methods=['POST'])
@admin_required
def save_settings():
    conn = get_db()
    for k in ['site_name']:  # e-poçt və Gmail parolu forması silinib, onlar dəyişdirilmir
        conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value", (k, request.form.get(k, '').strip()))
    conn.commit()
    conn.close()
    recalc_min_prices()
    flash("Ayarlar yadda saxlanıldı!")
    return redirect(url_for('index'))

@app.route('/approve-store/<int:sid>', methods=['POST'])
@admin_required
def approve_store(sid):
    conn = get_db()
    exp = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")
    conn.execute("UPDATE stores_v2 SET approved=1, expires_at=? WHERE id=?", (exp, sid))
    conn.commit()
    conn.close()
    flash("Mağaza təsdiqləndi: +30 gün")
    return redirect(url_for('index'))

def store_active(st, today):
    return bool(st['approved']) and (not st['expires_at'] or st['expires_at'] >= today)

@app.route('/toggle-client/<int:cid>', methods=['POST'])
@admin_required
def toggle_client(cid):
    conn = get_db()
    u = conn.execute("SELECT is_active, expires_at FROM users WHERE id=? AND role='client'", (cid,)).fetchone()
    act = None
    if u:
        if u['is_active']:
            conn.execute("UPDATE users SET is_active=0 WHERE id=?", (cid,))
            flash("Müştəri bloklandı.")
            act = ("bloklama", "Müştəri bloklandı")
        elif not u['expires_at'] or u['expires_at'] < today_str():
            exp = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")
            conn.execute("UPDATE users SET is_active=1, expires_at=?, notified_2d=0 WHERE id=?", (exp, cid))
            flash(f"Müştəri aktivləşdirildi, abunəlik {exp} tarixinədək.")
            act = ("aktivləşdirmə", f"Aktivləşdirildi, bitmə {exp}")
        else:
            conn.execute("UPDATE users SET is_active=1 WHERE id=?", (cid,))
            flash("Müştəri aktivləşdirildi.")
            act = ("aktivləşdirmə", "Müştəri aktivləşdirildi")
        conn.commit()
    conn.close()
    if act:
        log_event(act[0], act[1], cid)
    return redirect(url_for('index') + f'#client-{cid}')

@app.route('/extend-client/<int:cid>', methods=['POST'])
@admin_required
def extend_client(cid):
    # ödəniş təsdiqi: müştəri + onun bütün mağazaları bir addımda 30 gün aktiv olur
    try:
        days = int(str(request.form.get('days') or '30').strip())
    except ValueError:
        days = 0
    if days < 1 or days > 3650:
        flash("Gün sayı 1 ilə 3650 arasında olmalıdır.")
        return redirect(url_for('index'))
    conn = get_db()
    # gün mövcud bitmə tarixinin üstünə əlavə olunur (qalan günlər itmir); bitibsə bugündən sayılır
    today_d = datetime.now().date()
    cur = conn.execute("SELECT expires_at FROM users WHERE id=? AND role='client'", (cid,)).fetchone()
    base = today_d
    try:
        cur_exp = datetime.strptime(str(cur['expires_at'])[:10], "%Y-%m-%d").date() if cur and cur['expires_at'] else None
        if cur_exp and cur_exp > today_d:
            base = cur_exp
    except ValueError:
        pass
    exp = (base + timedelta(days=days)).strftime("%Y-%m-%d")
    conn.execute("UPDATE users SET is_active=1, expires_at=?, notified_2d=0 WHERE id=? AND role='client'", (exp, cid))
    conn.execute("UPDATE stores_v2 SET approved=1, expires_at=? WHERE user_id=?", (exp, cid))
    conn.commit()
    conn.close()
    flash(f"Abunəlik +{days} gün əlavə olundu. Yeni bitmə: {exp}")
    log_event('ödəniş', f"Ödəniş təsdiqləndi, yeni bitmə {exp}", cid, days=days)
    return redirect(url_for('index') + f'#client-{cid}')

@app.route('/delete-client/<int:cid>', methods=['POST'])
@admin_required
def delete_client(cid):
    log_event('silmə', 'Müştəri və bütün məlumatları silindi', cid)
    conn = get_db()
    conn.execute("DELETE FROM products_v2 WHERE user_id=?", (cid,))
    conn.execute("DELETE FROM stores_v2 WHERE user_id=?", (cid,))
    conn.execute("DELETE FROM users WHERE id=? AND role='client'", (cid,))
    conn.commit()
    conn.close()
    return redirect(url_for('index'))
def pick_sub_category(conn, it):
    """Məhsulun Birmarket kateqoriyaları içində tarif cədvəlində OLAN birincisini seçir (komissiya düzgün tapılsın)."""
    names = it.get("cat_names") or [it.get("sub_category") or ""]
    for n in names:
        if rule_pct(n) is not None or tariff_match(conn, n)[0] is not None:
            return n
    app.logger.warning("Kateqoriya tarifdə tapılmadı (komissiya 15%% qalacaq): %r", names)
    return names[0]

def save_synced_items(conn, uid, sid, items, merchant_uuid=None):
    ensure_barcode_col()
    for it in items:
        it["sub_category"] = pick_sub_category(conn, it)
    if not merchant_uuid or merchant_uuid == "auto":
        srow = conn.execute("SELECT merchant_uuid FROM stores_v2 WHERE id=?", (sid,)).fetchone()
        merchant_uuid = srow["merchant_uuid"] if srow else None
    for it in items:
        ex = conn.execute("SELECT id FROM products_v2 WHERE store_id=? AND offer_id=?", (sid, it["offer_id"])).fetchone()
        purl = f"https://birmarket.az/product/{it['product_id']}" if it["product_id"] else "https://birmarket.az"
        kg = round(it["kg"] / 1000.0, 3) if it["kg"] > 50 else it["kg"]
        if ex:
            conn.execute("UPDATE products_v2 SET name=?, current_price=?, product_url=?, sub_category=?, length_cm=?, width_cm=?, height_cm=?, weight_kg=?, max_months=? WHERE id=?",
                (it["name"], it["price"], purl, it["sub_category"], it["l"], it["w"], it["h"], kg, it["months"], ex["id"]))
            if it.get("barcode"):
                conn.execute("UPDATE products_v2 SET barcode=? WHERE id=?", (it["barcode"], ex["id"]))
        else:
            saved = None
            if merchant_uuid:
                saved = conn.execute("SELECT cost_price, margin_val, margin_type, barcode FROM product_costs WHERE user_id=? AND merchant_uuid=? AND offer_id=?", (uid, merchant_uuid, it["offer_id"])).fetchone()
            cost, mval, mtype, bc = (saved["cost_price"], saved["margin_val"], saved["margin_type"], saved["barcode"] or "") if saved else (0.0, 0.0, "azn", "")
            bc = it.get("barcode") or bc
            conn.execute("INSERT INTO products_v2 (user_id, store_id, offer_id, product_url, name, sub_category, length_cm, width_cm, height_cm, weight_kg, current_price, max_months, cost_price, margin_val, margin_type, last_status, barcode) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (uid, sid, it["offer_id"], purl, it["name"], it["sub_category"], it["l"], it["w"], it["h"], kg, it["price"], it["months"], cost, mval, mtype, "Yoxlanılır" if cost > 0 else "Maya daxil edin", bc))
            if merchant_uuid:
                bk = conn.execute("SELECT data FROM product_backup WHERE user_id=? AND merchant_uuid=? AND offer_id=?", (uid, merchant_uuid, it["offer_id"])).fetchone()
                if bk:
                    d = json.loads(bk["data"])
                    conn.execute("UPDATE products_v2 SET qty=?, off_sale=?, manual_price=?, barcode=CASE WHEN barcode IS NULL OR barcode='' THEN ? ELSE barcode END WHERE store_id=? AND offer_id=?",
                        (d.get("qty") or 0, d.get("off_sale") or 0, d.get("manual_price"), d.get("barcode") or "", sid, it["offer_id"]))

@app.route('/add-store', methods=['POST'])
@login_required
def add_store():
    if 'user_id' not in session:
        return redirect(url_for('index'))
    lgn, pwd = request.form['bm_login'].strip(), request.form['bm_password'].strip()
    res = login_and_sync_birmarket(lgn, pwd)
    if not res["ok"]:
        flash(f"Xəta: {res['msg']}")
        return redirect(url_for('index'))
    sname = res["store_name"]
    if isinstance(sname, dict):
        sname = sname.get("az") or sname.get("name") or lgn
    approved = 1 if current_user()['role'] == 'admin' else 0
    conn = get_db()
    old = conn.execute("SELECT id, user_id FROM stores_v2 WHERE bm_login=? OR merchant_uuid=?", (lgn, str(res["uuid"]))).fetchone()
    if old:
        if old['user_id'] == session['user_id']:
            conn.execute("UPDATE stores_v2 SET bm_login=?, bm_password=?, bearer_token=?, name=? WHERE id=?", (lgn, enc(pwd), str(res["token"]), str(sname), old['id']))
            save_synced_items(conn, session['user_id'], old['id'], res["items"], str(res["uuid"]))
            conn.commit()
            conn.close()
            flash("Mağazanın parolu və məhsulları yeniləndi.")
            return redirect(url_for('index'))
        conn.close()
        flash("Bu mağaza artıq sistemdə var.")
        return redirect(url_for('index'))
    cur = conn.execute("INSERT INTO stores_v2 (user_id, name, bm_login, bm_password, merchant_uuid, bearer_token, approved) VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id",
        (session['user_id'], str(sname), lgn, enc(pwd), str(res["uuid"] or "auto"), str(res["token"]), approved))
    sid = cur.fetchone()['id']
    save_synced_items(conn, session['user_id'], sid, res["items"], str(res["uuid"] or "auto"))
    conn.commit()
    new_st = conn.execute("SELECT * FROM stores_v2 WHERE id=?", (sid,)).fetchone()
    conn.close()
    if approved and new_st:
        # limit və reytinq əlavə olunan kimi çəkilsin (5 dəqiqə gözləmədən)
        try:
            snap = snapshot_limits(new_st)
            c2 = get_db()
            set_setting(c2, f"limit_{sid}", json.dumps(snap))
            c2.commit()
            c2.close()
        except Exception:
            pass
    if approved:
        flash(f"Mağaza qoşuldu ({sname}) və {len(res['items'])} məhsul çəkildi!")
    else:
        flash(f"{sname} əlavə edildi ({len(res['items'])} məhsul). Abunəlik təsdiqlənəndən sonra aktivləşəcək.")
    return redirect(url_for('index'))

@app.route('/sync-store/<int:sid>', methods=['POST'])
@login_required
def sync_store(sid):
    conn = get_db()
    st = conn.execute("SELECT * FROM stores_v2 WHERE id=? AND user_id=?", (sid, session['user_id'])).fetchone()
    if st:
        res = login_and_sync_birmarket(st['bm_login'], dec(st['bm_password']))
        if res["ok"]:
            conn.execute("UPDATE stores_v2 SET bearer_token=?, name=COALESCE(?, name) WHERE id=?", (res["token"], (res["store_name"] if res.get("name_ok") else None), sid))
            save_synced_items(conn, st['user_id'], sid, res["items"])
            conn.commit()
            flash(f"Token yeniləndi və {len(res['items'])} məhsul sinxronlaşdırıldı!")
        else:
            flash(f"Yeniləmə xətası: {res['msg']}")
    conn.close()
    return redirect(url_for('index'))

@app.route('/delete-store/<int:sid>', methods=['POST'])
@login_required
def delete_store(sid):
    ensure_manual_col()
    ensure_barcode_col()
    conn = get_db()
    st = conn.execute("SELECT merchant_uuid FROM stores_v2 WHERE id=? AND user_id=?", (sid, session['user_id'])).fetchone()
    if st:
        # tam ehtiyat nüsxə: qalıq, satışdan çıxarılma, əl ilə qiymət, barkod — mağaza yenidən əlavə olunanda geri qayıdır
        for r in conn.execute("SELECT offer_id, qty, off_sale, manual_price, barcode FROM products_v2 WHERE store_id=? AND user_id=?", (sid, session['user_id'])).fetchall():
            conn.execute('''INSERT INTO product_backup (user_id, merchant_uuid, offer_id, data, saved_at) VALUES (?, ?, ?, ?, NOW())
                ON CONFLICT (user_id, merchant_uuid, offer_id) DO UPDATE SET data=EXCLUDED.data, saved_at=NOW()''',
                (session['user_id'], st['merchant_uuid'], r['offer_id'], json.dumps({"qty": r['qty'], "off_sale": r['off_sale'], "manual_price": r['manual_price'], "barcode": r['barcode']}, ensure_ascii=False)))
        # maya və marja mağaza silinəndə itməsin: yenidən əlavə olunanda bərpa olunur
        conn.execute("""INSERT INTO product_costs (user_id, merchant_uuid, offer_id, cost_price, margin_val, margin_type)
            SELECT user_id, ?, offer_id, cost_price, margin_val, margin_type FROM products_v2
            WHERE store_id=? AND user_id=? AND (cost_price > 0 OR margin_val > 0)
            ON CONFLICT (user_id, merchant_uuid, offer_id) DO UPDATE SET cost_price=EXCLUDED.cost_price, margin_val=EXCLUDED.margin_val, margin_type=EXCLUDED.margin_type""",
            (st['merchant_uuid'], sid, session['user_id']))
    conn.execute("DELETE FROM products_v2 WHERE store_id=? AND user_id=?", (sid, session['user_id']))
    conn.execute("DELETE FROM stores_v2 WHERE id=? AND user_id=?", (sid, session['user_id']))
    conn.commit()
    conn.close()
    return redirect(url_for('index'))

@app.route('/product-qty/<int:pid>', methods=['POST'])
@login_required
def product_qty(pid):
    """Qalığı dərhal yerli bazada yeniləyir, Birmarket-ə yazmanı arxa planda edir (səhifə gözləmir)."""
    data = request.get_json(silent=True) or {}
    conn = get_db()
    p = conn.execute("SELECT p.id, p.qty, p.offer_id, p.cost_price, p.last_status, s.merchant_uuid, s.bearer_token FROM products_v2 p JOIN stores_v2 s ON s.id=p.store_id WHERE p.id=? AND p.user_id=?", (pid, session['user_id'])).fetchone()
    conn.close()
    if not p or not p['bearer_token']:
        return jsonify({"ok": False, "msg": "Məhsul və ya mağaza tapılmadı"}), 404
    try:
        cur = float(p['qty'] or 0)
        if data.get("off"):
            new, delta, qty_abs = 0.0, None, 0.0
        elif "qty" in data:
            new = max(0.0, float(data["qty"])); delta, qty_abs = None, new
        else:
            d = float(data.get("delta") or 0)
            new = max(0.0, cur + d); delta, qty_abs = d, None
    except (TypeError, ValueError):
        return jsonify({"ok": False, "msg": "Yanlış say"}), 400
    ensure_manual_col()
    conn = get_db()
    # "Satışdan çıxar" bayrağı qoyur; qalığı artırmaq/yeni say vermək məhsulu yenidən satışa qaytarır
    conn.execute("UPDATE products_v2 SET qty=?, off_sale=? WHERE id=?", (new, 1 if data.get("off") else 0, pid))
    conn.commit(); conn.close()
    token, uuid, offer_id = p['bearer_token'], p['merchant_uuid'], p['offer_id']
    def _bg():
        ok, msg, _ = update_offer_api(token, uuid, offer_id, delta=delta, qty=(0 if data.get("off") else qty_abs))
        if not ok:
            app.logger.warning("qty yazılmadı pid=%s: %s", pid, msg)
    threading.Thread(target=_bg, daemon=True).start()
    shown = int(new) if float(new).is_integer() else new
    if new <= 0:
        status = "Satışdan çıxarılıb"
    else:
        status = p['last_status'] or ("Yoxlanılır" if (p['cost_price'] or 0) > 0 else "Maya daxil edin")
    return jsonify({"ok": True, "qty": shown, "status": status})

_manual_ok = False
def ensure_manual_col():
    """products_v2.manual_price: əl ilə yazılan satış qiyməti.
    products_v2.off_sale: məhsul satışdan çıxarılıbsa 1 (status-u maya əvəz edir).
    Sütunlar artıq varsa ALTER TABLE heç işlədilmir (cədvəl kilidlənəndə sorğu 500 verməsin)."""
    global _manual_ok
    if _manual_ok:
        return
    c = get_db()
    try:
        cols = {r['column_name'] for r in c.execute("SELECT column_name FROM information_schema.columns WHERE table_name='products_v2'").fetchall()}
        if {'manual_price', 'off_sale'} <= cols:
            _manual_ok = True
        else:
            c.execute("SET lock_timeout = '3s'")
            c.execute("ALTER TABLE products_v2 ADD COLUMN IF NOT EXISTS manual_price REAL DEFAULT 0")
            c.execute("ALTER TABLE products_v2 ADD COLUMN IF NOT EXISTS off_sale INTEGER DEFAULT 0")
            c.commit()
            _manual_ok = True
    except Exception as e:
        print(f"ensure_manual_col: {type(e).__name__}", flush=True)
    finally:
        c.close()

@app.route('/set-manual-price/<int:pid>', methods=['POST'])
@login_required
def set_manual_price(pid):
    ensure_manual_col()
    price = request.form.get('price', type=float) or 0
    ok, msg = False, "Məhsul tapılmadı"
    conn = get_db()
    try:
        p = conn.execute("SELECT min_allowed_price FROM products_v2 WHERE id=? AND user_id=?", (pid, session['user_id'])).fetchone()
        if p and price <= 0:
            conn.execute("UPDATE products_v2 SET manual_price=0 WHERE id=?", (pid,))
            conn.commit()
            ok, msg = True, "Əl ilə qiymət silindi, bot avtomatik işləyəcək"
        elif p and price > float(p['min_allowed_price'] or 0):
            conn.execute("UPDATE products_v2 SET manual_price=? WHERE id=?", (round(price, 2), pid))
            conn.commit()
            ok, msg = True, "Satış qiyməti yadda saxlanıldı"
        elif p:
            msg = "Qiymət alt limitdən yuxarı olmalıdır"
    finally:
        conn.close()
    if request.headers.get('X-Requested-With') == 'fetch':
        return jsonify({"ok": ok, "msg": msg})
    flash(msg)
    return redirect(url_for('index') + '#products')

@app.route('/update-product/<int:pid>', methods=['POST'])
@login_required
def update_product(pid):
    ensure_manual_col()
    conn = get_db()
    p = conn.execute("SELECT * FROM products_v2 WHERE id=? AND user_id=?", (pid, session['user_id'])).fetchone()
    min_p = None
    if p:
        def _num(v):
            # vergül və ya nöqtə ilə yazılmış rəqəm (məs. 1,9 və ya 1.9) — boş/səhv olsa 0
            import re as _re
            t = _re.sub(r"[^0-9,.\-]", "", str(v or ""))  # boşluq, NBSP və başqa simvollar silinir
            t = t.replace(",", ".")
            if t.count(".") > 1:
                t = t.replace(".", "", t.count(".") - 1)  # 1.234.5 → 1234.5 kimi səhv yazılışa qarşı
            try:
                return float(t) if t not in ("", "-", ".") else 0.0
            except ValueError:
                return 0.0
        cost = _num(request.form.get('cost_price'))
        mval = _num(request.form.get('margin_val'))
        mtype = request.form.get('margin_type', 'azn')
        cpct = comm_pct_for(conn, p['sub_category'])
        min_p = calc_min_price(cost, mval, mtype, cpct, p['length_cm'], p['width_cm'], p['height_cm'], p['weight_kg'], months=p['max_months'])
        conn.execute("UPDATE products_v2 SET cost_price=?, margin_val=?, margin_type=?, min_allowed_price=?, last_status=? WHERE id=?",
            (cost, mval, mtype, min_p, "Yoxlanılır" if cost > 0 else "Maya daxil edin", pid))
        conn.commit()
    conn.close()
    if request.headers.get('X-Requested-With') == 'fetch':
        if p and (p.get('off_sale') or (p.get('qty') or 0) <= 0):
            status = "Satışdan çıxarılıb"
        else:
            status = ("Yoxlanılır" if cost > 0 else "Maya daxil edin") if p else None
        return jsonify({"ok": bool(p), "status": status, "min": (round(min_p, 2) if p else None)})
    return redirect(url_for('index') + f"#prow{pid}")  # saxladıqdan sonra həmin məhsulun sətrində qalır

def parse_tariffs(filename, data):
    """'Alt kategoriya' və 'Tarif' sütunlarını başlığa görə oxuyur."""
    if filename.lower().endswith('.xlsx'):
        rows = list(openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True).worksheets[0].iter_rows(values_only=True))
    elif filename.lower().endswith('.csv'):
        text = data.decode("utf-8-sig", errors="replace")
        first = text.split("\n", 1)[0]
        rows = list(csv.reader(io.StringIO(text), delimiter=";" if ";" in first else ","))
    else:
        raise ValueError("Yalnız .xlsx və ya .csv faylı")
    header = [str(c or "").strip().lower() for c in rows[0]] if rows else []
    if "alt kategoriya" not in header or "tarif" not in header:
        raise ValueError("Faylda 'Alt kategoriya' və 'Tarif' sütunları olmalıdır")
    ci, ti = header.index("alt kategoriya"), header.index("tarif")
    result = {}
    for row in rows[1:]:
        if len(row) <= max(ci, ti) or not row[ci]:
            continue
        try:
            rate = float(str(row[ti]).replace('%', '').replace(',', '.').strip())
        except ValueError:
            continue
        if 0 <= rate < 100:
            result[str(row[ci]).strip()] = rate
    return result

def parse_logistics(filename, data):
    """İstəyə bağlı "Logistika" vərəqini oxuyur; yoxdursa None."""
    if not filename.lower().endswith('.xlsx'):
        return None
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    if "Logistika" not in wb.sheetnames:
        return None
    limits, rates = {}, []
    for row in wb["Logistika"].iter_rows(values_only=True):
        row = list(row) + [None] * 5
        if row[0] in CLASSES[1:]:
            limits[row[0]] = [float(x) if x not in (None, "") else None for x in row[1:4]]
        elif isinstance(row[0], (int, float)):
            if any(not isinstance(x, (int, float)) for x in row[1:5]):
                raise ValueError("Logistika vərəqində boş və ya səhv tarif var")
            rates.append([float(x) for x in row[:5]])
    if set(limits) != set(CLASSES[1:]) or not rates:
        raise ValueError("Logistika vərəqi natamamdır")
    return {"limits": limits, "rates": rates}

@app.route('/upload-tariffs', methods=['POST'])
@admin_required
def upload_tariffs():
    f = request.files.get('file')
    if not f:
        return redirect(url_for('index'))
    try:
        data = f.read()
        rates = parse_tariffs(f.filename, data)
        new_logistics = parse_logistics(f.filename, data)
        if not rates:
            raise ValueError("Faylda tarif tapılmadı, köhnə tariflər saxlanıldı")
        conn = get_db()
        try:
            # köhnə cədvəl yenisi ilə tam əvəz olunur (bir tranzaksiyada)
            conn.execute("DELETE FROM categories")
            values = list(rates.items())
            for i in range(0, len(values), 500):
                chunk = values[i:i + 500]
                conn.execute("INSERT INTO categories (sub_category, commission_pct) VALUES " + ",".join(["(?, ?)"] * len(chunk)),
                    [x for pair in chunk for x in pair])
            if new_logistics:
                conn.execute("INSERT INTO settings (key, value) VALUES ('logistics', ?) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value", (json.dumps(new_logistics),))
            conn.commit()
        finally:
            conn.close()
        recalc_min_prices()
        save_upload_meta("cat_upload_at", datetime.now().strftime("%d.%m.%Y %H:%M"))
        save_upload_meta("cat_upload_n", str(len(rates)))
        flash(f"{len(rates)} kateqoriya yükləndi, alt limitlər yenidən hesablandı!")
    except Exception as e:
        flash(f"Fayl xətası: {e}")
    return redirect(url_for('index'))

cycle_lock = threading.Lock()
bm_slots = threading.BoundedSemaphore(3)  # eyni anda ən çox 3 xarici sorğu (512 MB RAM üçün)
last_run = {}  # tapşırığın son işləmə vaxtı

def due(key, seconds):
    if time.time() - last_run.get(key, 0) < seconds:
        return False
    last_run[key] = time.time()
    return True

rejected_passwords = set()

def resync_stores():
    """Saatda bir: tokenlər, yeni məhsullar, ölçülər və taksit müddətləri yenilənir."""
    conn = get_db()
    stores = conn.execute("SELECT s.* FROM stores_v2 s JOIN users u ON u.id = s.user_id WHERE u.is_active=1 AND EXISTS (SELECT 1 FROM products_v2 p WHERE p.store_id = s.id)").fetchall()
    for st in stores:
        if (st['id'], st['bm_password']) in rejected_passwords:
            continue
        res = login_and_sync_birmarket(st['bm_login'], dec(st['bm_password']))
        if res["ok"]:
            conn.execute("UPDATE stores_v2 SET bearer_token=?, name=? WHERE id=?", (res["token"], res["store_name"] if res.get("name_ok") else st['name'], st['id']))
            conn.commit()  # token yazısı dərhal commit olunur (kilid qalmasın)
            save_synced_items(conn, st['user_id'], st['id'], res["items"])
        else:
            if "HTTP 429" in res['msg']:
                continue  # müvəqqəti Birmarket limiti: son uğurlu status saxlanılır, xəta yazılmır
            msg = f"Mağazaya giriş xətası: {res['msg']}"
            if "HTTP 400" in res['msg'] or "HTTP 401" in res['msg']:
                rejected_passwords.add((st['id'], st['bm_password']))
                msg = "Birmarket parolu qəbul edilmədi. Yeni parolla yenidən daxil olun."
            conn.execute("UPDATE products_v2 SET last_status=? WHERE store_id=?", (msg[:200], st['id']))
        conn.commit()
    conn.close()
    recalc_min_prices()

def process_product(conn, p, st, own, info=None):
    if info is None:
        info = parse_competitors(p['product_url'], own, st['merchant_uuid'], p['offer_id'])
    lcomp = info["competitors"][0] if info["competitors"] else 0.0
    cp = info["own_price"] or p['current_price']
    floor = p['min_allowed_price']
    note = "Oxunmadı"

    def save(price, status):
        # bu funksiya köhnə sətirlə işləyə bilər: istifadəçi maya yazdısa, "Maya daxil edin" yazılmasın
        if status == "Maya daxil edin":
            fresh = conn.execute("SELECT cost_price FROM products_v2 WHERE id=?", (p['id'],)).fetchone()
            if fresh and (fresh['cost_price'] or 0) > 0:
                status = "Yoxlanılır"
        conn.execute("UPDATE products_v2 SET current_price=?, competitor_price=?, last_status=? WHERE id=?", (price, lcomp, status, p['id']))

    # maya yazılmayıbsa yalnız rəqib qiyməti göstərilir, qiymətə toxunulmur
    if p['cost_price'] <= 0:
        save(cp, "Maya daxil edin")
        return 0
    if info.get("error") and not lcomp:
        # səhifə oxunmayıb: boş rəqib siyahısı "rəqib yoxdur" sayılmır, əvvəlki düzgün status və qiymət qalır
        return 0
    if floor <= 0:
        save(cp, "Yoxlanılır" if lcomp else note)  # maya var, alt limit hələ hesablanmayıb
        return 0
    # rəqib varsa (bizim təklif səhifədə görünməsə belə) qiymət rəqibin 0.01 aşağısına düşür, alt limitdən aşağı getmir.
    # rəqib çıxanda (stok bitib / mağazadan atılıb) qiymət dərhal yuxarı qalxır
    manual = float(p.get('manual_price') or 0)
    if manual > floor + 0.005:
        # əl ilə yazılan qiymət: rəqib ondan aşağıdırsa alt limitə qədər rəqibin altına, yoxsa əl ilə yazılan qiymətə qayıdır
        tp = max(round(lcomp - 0.01, 2), floor) if (lcomp and lcomp < manual) else round(manual, 2)
    elif lcomp:
        tp = max(round(lcomp - 0.01, 2), floor)
    elif info["own_price"] and not info.get("error"):
        # rəqib yoxdur (səhifə uğurla oxunub): yalnız alt limitə yaxın (alt limit + 1 ₼-dan aşağı) məhsullar
        # alt limitin 1 ₼ üstünə qaldırılır. Alt limitdən yuxarıda olanlara toxunulmur.
        # rəqib gələndə yuxarıdakı qayda işləyib 1 qəpik aşağı salır.
        if cp > round(floor + 1.0, 2) + 0.005:
            save(cp, "Rəqib yoxdur")
            return 0
        tp = round(floor + 1.0, 2)
    else:
        save(cp, note)
        return 0
    if abs(tp - cp) < 0.01:
        if lcomp:
            # bərabər qiymət (cp == lcomp) birinci yer sayılır; alt limitdə olanda isə "Alt limitdədir"
            save(cp, "Alt limitdədir" if cp <= floor + 0.005 else "1-ci yerdədir")
        else:
            save(cp, "Rəqib yoxdur")
        return 0
    ok, msg = update_price_api(st['bearer_token'], st['merchant_uuid'], p['offer_id'], tp)
    # token köhnəlibsə yenidən giriş (səhv şifrə ilə hesab bloklanmasın deyə 10 dəqiqədə bir)
    if not ok and "401" in msg and (st['id'], st['bm_password']) not in rejected_passwords and due(f"login-{st['id']}", 600):
        res = login_and_sync_birmarket(st['bm_login'], dec(st['bm_password']))
        if res["ok"]:
            st['bearer_token'] = res["token"]
            conn.execute("UPDATE stores_v2 SET bearer_token=? WHERE id=?", (res["token"], st['id']))
            conn.commit()  # commit olunmasa sətir kiliddə qalır və digər proseslər gözləyir
            ok, msg = update_price_api(res["token"], st['merchant_uuid'], p['offer_id'], tp)
    if ok:
        save(tp, ("Alt limitdədir" if tp <= floor + 0.005 else "1-ci yerdədir") if lcomp else "Rəqib yoxdur")
        conn.execute("INSERT INTO price_history (product_id, price, competitor) VALUES (?, ?, ?)", (p['id'], tp, lcomp))
        return 1
    save(cp, "Xəta")
    return 0

def refresh_stock(st, token, conn):
    """Mağazanın bütün təkliflərinin qalığını Birmarketdən oxuyub products_v2.qty-yə yazır."""
    token = token.replace("Bearer ", "", 1)
    page, total_pages = 1, 1
    qtys = {}
    while page <= total_pages and page <= 100:
        od = get_products_page(requests.Session(), token, st['merchant_uuid'], page)
        for row in od.get("data") or []:
            for o in (row.get("attributes") or {}).get("product_offers") or []:
                if o.get("merchant_uuid") == st['merchant_uuid'] and not o.get("deleted") and o.get("qty") is not None:
                    qtys[str(o.get("id"))] = float(o["qty"])
        total_pages = int((od.get("meta") or {}).get("total_pages") or 1)
        page += 1
    for oid, q in qtys.items():
        conn.execute("UPDATE products_v2 SET qty=? WHERE store_id=? AND offer_id=?", (q, st['id'], oid))
    return len(qtys)

def add_new_products(st, conn):
    """Birmarketdə yeni çıxan təklifləri tapır və bazaya əlavə edir (mövcudlara toxunmur)."""
    token = st['bearer_token'].replace("Bearer ", "", 1)
    s = requests.Session()
    existing = {str(r['offer_id']) for r in conn.execute("SELECT offer_id FROM products_v2 WHERE store_id=?", (st['id'],)).fetchall()}
    items, page, total = [], 1, 1
    while page <= total and page <= 100:
        od = get_products_page(s, token, st['merchant_uuid'], page)
        items.extend(parse_products(od, st['merchant_uuid']))
        total = int((od.get("meta") or {}).get("total_pages") or 1)
        page += 1
    new = [it for it in items if str(it["offer_id"]) not in existing]
    if new:
        save_synced_items(conn, st['user_id'], st['id'], new)
    return len(new)

PRODUCT_SEARCH_FIELDS = "id,categories,manufacturer,product_offers,gtin,mpn,image_urls,photos,new_images,name_az,name_ru,raw_title,status,moderation_status,merchant_uuid,old_price,retail_price,qty,state,card_type,l_length,l_width,l_height,l_brutto_weight"

def product_id_from_url(url):
    m = re.search(r'/product/(\d+)', url or "")
    return m.group(1) if m else None

def catalog_query(token, text, per_page=10):
    """Birmarket kataloqunda axtarış: status filtrsiz (bitmiş məhsullar da gəlsin); rədd olunsa köhnə filtrlə."""
    base = {"page": 1, "per_page": per_page, "include_fields": PRODUCT_SEARCH_FIELDS, "q[full_text]": text}
    try:
        return umico_get(requests.Session(), token, "/products", base)
    except RuntimeError:
        base["q[status_in]"] = "active,ready_to_publish,out_of_stock"
        return umico_get(requests.Session(), token, "/products", base)

def find_product_row(token, pid):
    """Məhsulu ID ilə axtarır (Birmarket axtarışı ilə eyni sorğu)."""
    od = catalog_query(token, str(pid), 10)
    for row in od.get("data") or []:
        attr = row.get("attributes") or {}
        if str(attr.get("id") or row.get("id")) == str(pid):
            return attr
    return None

def store_sku_prefix(st):
    """Mağazanın artikul prefiksi (məs. 13046) — öz təkliflərinin sku-sundan."""
    od = get_products_page(requests.Session(), st['bearer_token'].replace("Bearer ", "", 1), st['merchant_uuid'], 1)
    for row in od.get("data") or []:
        for o in (row.get("attributes") or {}).get("product_offers") or []:
            if o.get("merchant_uuid") == st['merchant_uuid'] and o.get("sku"):
                return str(o["sku"]).split("_", 1)[0]
    return None

def create_offer(dst, pid, src_offer, attr, prefix):
    """Birmarket-də dst mağazası üçün yeni təklif yaradır (qiymət və say mənbə təklifindən)."""
    token = dst['bearer_token'].replace("Bearer ", "", 1)
    retail = src_offer.get("retail_price")
    old = round(float(retail) + OLD_PRICE_MARKUP, 2)  # üstü xətli qiymət: endirimli + 1.20 ₼
    body = {"method": "post", "path": "/product_offers", "prefix": "bbu/v1", "query": {}, "body": {"product_offer": {
        "old_price": num(old), "retail_price": num(retail), "qty": num(src_offer.get("qty") or 0),
        "sku": f"{prefix}_{random.randint(10000000, 99999999)}", "merchant_uuid": dst['merchant_uuid'],
        "supplier_id": dst['merchant_uuid'], "availability": "+", "product_id": str(pid),
        "gtin": attr.get("gtin") or "", "mpn": attr.get("mpn") or "", "processing_method": "batch", "deleted": False}}}
    raw = json.dumps(body, separators=(',', ':'))
    pad = lambda: ''.join(random.choices(string.ascii_letters + string.digits, k=3))
    r = requests.post("https://business.umico.az/api/op", data=(pad() + base64.b64encode(raw.encode()).decode() + pad()).encode(), timeout=20, headers={
        "Authorization": token,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Content-Type": "text/plain;charset=UTF-8",
        "Accept-Language": "az",
        "Origin": "https://business.umico.az",
        "Referer": "https://business.umico.az/account/products/my/new"})
    if r.status_code not in (200, 201):
        raise RuntimeError(f"məhsul yaradılmadı HTTP {r.status_code}")
    return str(((r.json() or {}).get("data") or {}).get("id") or "")

def refresh_store_token(st):
    """Mağazanın tokenini saxlanmış parolla yenidən alır və bazaya yazır. Alınmasa None qaytarır."""
    if (st['id'], st['bm_password']) in rejected_passwords:
        return None
    res = login_and_sync_birmarket(st['bm_login'], dec(st['bm_password']))
    if not res["ok"]:
        return None
    c = get_db()
    try:
        c.execute("UPDATE stores_v2 SET bearer_token=? WHERE id=?", (res["token"], st['id']))
        c.commit()
    finally:
        c.close()
    return res["token"]

def copy_source_products(src, dst, conn, limit=10):
    """Mənbə mağazadakı (Patrul) məhsulların dst mağazada olmayanlarını yaradır. Dövrdə ən çox `limit` ədəd."""
    if src['id'] == dst['id'] or not src['bearer_token'] or not dst['bearer_token']:
        return 0
    src_token = src['bearer_token'].replace("Bearer ", "", 1)
    dst_token = dst['bearer_token'].replace("Bearer ", "", 1)
    have = set()
    for r in conn.execute("SELECT product_url FROM products_v2 WHERE store_id=?", (dst['id'],)).fetchall():
        pid = product_id_from_url(r['product_url'])
        if pid:
            have.add(pid)
    # mənbədə yazılan maya və marja eyni koddakı məhsula (dst) keçir
    src_by_pid = {}
    for r in conn.execute("SELECT * FROM products_v2 WHERE store_id=? AND active=1", (src['id'],)).fetchall():
        pid = product_id_from_url(r['product_url'])
        if pid:
            src_by_pid[pid] = r
    cpcts = {cat_key(c['sub_category']): c['commission_pct'] for c in conn.execute("SELECT * FROM categories").fetchall()}
    for r in conn.execute("SELECT * FROM products_v2 WHERE store_id=?", (dst['id'],)).fetchall():
        s_row = src_by_pid.get(product_id_from_url(r['product_url']))
        if not s_row or not (s_row['cost_price'] or 0) > 0:
            continue  # mənbədə maya boşdursa, mövcud məhsula toxunulmur
        same = abs((r['cost_price'] or 0) - s_row['cost_price']) < 0.005 and (r['margin_val'] or 0) == (s_row['margin_val'] or 0) and (r['margin_type'] or '') == (s_row['margin_type'] or '')
        if same:
            continue
        min_p = calc_min_price(s_row['cost_price'], s_row['margin_val'], s_row['margin_type'], lookup_rate(cpcts, r['sub_category'], 15.0),
            r['length_cm'], r['width_cm'], r['height_cm'], r['weight_kg'], months=r['max_months'])
        conn.execute("UPDATE products_v2 SET cost_price=?, margin_val=?, margin_type=?, min_allowed_price=?, last_status=? WHERE id=?",
            (s_row['cost_price'], s_row['margin_val'], s_row['margin_type'], min_p, "Yoxlanılır", r['id']))
    prefix = None
    made = 0
    for r in conn.execute("SELECT product_url FROM products_v2 WHERE store_id=? AND active=1", (src['id'],)).fetchall():
        pid = product_id_from_url(r['product_url'])
        if not pid or pid in have:
            continue
        attr = find_product_row(src_token, pid)
        if not attr:
            continue
        src_offer = next((o for o in attr.get("product_offers") or [] if o.get("merchant_uuid") == src['merchant_uuid'] and not o.get("deleted")), None)
        if not src_offer:
            continue
        dattr = find_product_row(dst_token, pid)
        if dattr and any(o.get("merchant_uuid") == dst['merchant_uuid'] and not o.get("deleted") for o in dattr.get("product_offers") or []):
            continue  # təklif artıq var, növbəti sinxronda bazaya düşəcək
        if prefix is None:
            prefix = store_sku_prefix(dst)
            if not prefix:
                raise RuntimeError("mağazanın artikul prefiksi tapılmadı")
        create_offer(dst, pid, src_offer, attr, prefix)
        made += 1
        if made >= limit:
            break
    return made

def _sheet_outline_levels(data):
    """Sətirlərin qrup səviyyəsini (outlineLevel) sheet XML-dən oxuyur — tam workbook yükləmədən."""
    import zipfile
    levels = {}
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = [n for n in z.namelist() if re.match(r'xl/worksheets/sheet\d+\.xml$', n, re.I)]
            if not names:
                return levels
            name = 'xl/worksheets/sheet1.xml' if 'xl/worksheets/sheet1.xml' in names else sorted(names)[0]
            xml = z.read(name)
    except Exception:
        return levels
    for m in re.finditer(rb'<row\b[^>]*>', xml):
        tag = m.group(0)
        r = re.search(rb'\br="(\d+)"', tag)
        l = re.search(rb'outlineLevel="(\d+)"', tag)
        if r and l:
            levels[int(r.group(1))] = int(l.group(1))
    return levels

def _parse_movement_rows(rows, levels):
    """1C "Mallın hərəkət cədvəli (geniş)": tədarükçü → məhsul → "Mallın alınması" sənədi. Alış sətirlərinin siyahısını qaytarır."""
    def num(v):
        try:
            return float(str(v).replace(',', '.')) if v not in (None, '') else 0.0
        except (ValueError, TypeError):
            return 0.0
    def cellv(row, j):
        return row[j] if j < len(row) else None
    date_re = re.compile(r'(\d{2})\.(\d{2})\.(\d{4})')
    stack = []  # (səviyyə, ad, barkod)
    recs = []
    catalog = {}  # barkod -> məhsul adı (alış olmasa da)
    stock = {}    # barkod -> [son qalıq miqdar, son qalıq dəyər] (maya üçün ehtiyat mənbə)
    for idx, row in enumerate(rows):
        r = idx + 1
        name = str(cellv(row, 0) or '').replace('\n', ' ').strip()
        nn = _sup_norm(name)
        # "Malların alınması" (1C-də "Mallın" yox, "Malların" yazılır)
        if nn.startswith('mall') and 'alinmasi' in nn and 'qaytar' not in nn:
            if len(stack) < 2:
                continue
            _, product, barcode = stack[-1]
            supplier = stack[-2][1]
            if not supplier:
                continue
            qty = num(cellv(row, 6))
            total = num(cellv(row, 7))
            dm = date_re.search(name)
            if qty <= 0 or total <= 0 or not dm:
                continue
            nm = re.search(r'alınması\s+(\d+)', name) or re.search(r'(\d{6,})', name)
            recs.append({"supplier": supplier, "product": product, "barcode": barcode, "qty": qty, "total": total,
                         "date": f"{dm.group(3)}-{dm.group(2)}-{dm.group(1)}", "doc": nm.group(1) if nm else ''})
            continue
        # çek (satış), mallın silinməsi və s. sətirlər struktur deyil
        if not name and not levels.get(r):
            continue
        if date_re.search(name) or nn.startswith('cek') or nn.startswith('mall'):
            continue
        lvl = levels.get(r, 0)
        bc = str(cellv(row, 1) or '').strip()
        if bc.endswith('.0'):
            bc = bc[:-2]
        if bc and name:
            catalog.setdefault(bc, name)
            sq, sv = num(cellv(row, 10)), num(cellv(row, 11))
            if sq > 0 and sv > 0:
                t = stock.setdefault(bc, [0.0, 0.0])
                t[0] += sq
                t[1] += sv
        while stack and stack[-1][0] >= lvl:
            stack.pop()
        stack.append((lvl, name, bc))
    return recs, catalog, stock

def _save_movements(recs, catalog, stock, back):
    """Alış sətirlərini tədarükçü tarixçəsinə, barkod maya dəyərinə və adlara yazır."""
    ensure_supplier_table()
    ensure_barcode_tables()
    uid = session['user_id']
    per_bc = {}
    for x in recs:
        if x["barcode"].isdigit():
            t = per_bc.setdefault(x["barcode"], {"qty": 0.0, "total": 0.0, "name": x["product"]})
            t["qty"] += x["qty"]
            t["total"] += x["total"]
    conn = get_db()
    conn.execute("DELETE FROM supplier_items WHERE user_id=? AND doc_no<>''", (uid,))
    now = datetime.now().isoformat(timespec='seconds')
    for x in recs:
        conn.execute("INSERT INTO supplier_items (user_id, supplier, product_name, barcode, price, created_at, bought_on, doc_no) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (uid, x["supplier"], x["product"], x["barcode"], round(x["total"] / x["qty"], 2), now, x["date"], x["doc"]))
    for bc, name in catalog.items():
        # bütün barkodlu məhsullar axtarışda olsun; maya yalnız alışı olanlarda dəyişir
        conn.execute("INSERT INTO onec_items (user_id, barcode, product_name, unit_cost) VALUES (?, ?, ?, NULL) ON CONFLICT (user_id, barcode) DO UPDATE SET product_name=EXCLUDED.product_name",
                     (uid, bc, name))
    # alışı olmayan, lakin qalığı olan məhsullar: maya = son qalıq dəyəri ÷ son qalıq miqdarı
    for bc, (sq, sv) in stock.items():
        if bc.isdigit() and bc not in per_bc:
            per_bc[bc] = {"qty": sq, "total": sv, "name": catalog.get(bc, bc)}
    for bc, t in per_bc.items():
        unit = round(t["total"] / t["qty"], 2)
        conn.execute("INSERT INTO barcode_costs (user_id, barcode, cost) VALUES (?, ?, ?) ON CONFLICT (user_id, barcode) DO UPDATE SET cost=EXCLUDED.cost", (uid, bc, unit))
        conn.execute("UPDATE onec_items SET unit_cost=? WHERE user_id=? AND barcode=?", (unit, uid, bc))
    conn.commit()
    conn.close()
    save_upload_meta("c1_upload_at", datetime.now().strftime("%d.%m.%Y %H:%M"))
    save_upload_meta("c1_upload_n", str(len(per_bc)))
    sups = len({x["supplier"] for x in recs})
    flash(f"1C hərəkət faylı: {len(recs)} alış sətri, {sups} tədarükçü, {len(catalog)} barkodlu məhsul yükləndi ({len(per_bc)} məhsulun maya dəyəri alışdan hesablandı).")
    return back


def _bg_1c_import(raw, filename, uid):
    """Böyük Excel-i arxa fonda emal edir (Cloudflare 100 saniyə limiti üçün). Nəticəni c1_msg-ə yazır."""
    msgs = []
    try:
        with app.test_request_context('/import-1c-costs', method='POST',
                                      data={'file': (io.BytesIO(raw), filename)}, content_type='multipart/form-data'):
            session['user_id'] = uid
            _import_1c_costs()
            msgs = [m for _, m in session.get('_flashes', [])]
    except Exception as e:
        msgs = [f"1C yükləmə xətası: {type(e).__name__}: {str(e)[:200]}"]
    try:
        save_upload_meta("c1_msg", (" ".join(msgs) or "Tamamlandı") + f" ({datetime.now().strftime('%d.%m.%Y %H:%M')})")
    except Exception:
        pass

@app.route('/import-1c-costs', methods=['POST'])
@login_required
def import_1c_costs():
    f = request.files.get('file')
    if not f or not f.filename.lower().endswith('.xlsx'):
        flash("Yalnız .xlsx faylı yükləyin.")
        return redirect(url_for('index') + "#products")
    raw = f.read()
    if len(raw) > 15_000_000:
        flash("Fayl çox böyükdür.")
        return redirect(url_for('index') + "#products")
    save_upload_meta("c1_msg", "Arxa fonda yüklənir… bir neçə dəqiqə sonra səhifəni yeniləyin")
    threading.Thread(target=_bg_1c_import, args=(raw, f.filename, session['user_id']), daemon=True).start()
    flash("Fayl qəbul edildi, arxa fonda yüklənir. 1–3 dəqiqə sonra səhifəni yeniləyin, nəticə Ayarlarda görünəcək.")
    return redirect(url_for('index') + "#settings")

def _import_1c_costs():
    """1C "Malların anbarlardakı qalığı" xlsx faylından barkod üzrə vahid maya (F ÷ E) yeniləyir."""
    import openpyxl, zipfile
    back = redirect(url_for('index') + "#products")
    ensure_barcode_tables()
    f = request.files.get('file')
    if not f or not f.filename.lower().endswith('.xlsx'):
        flash("Yalnız .xlsx faylı yükləyin.")
        return back
    raw = f.read()
    if len(raw) > 15_000_000:
        flash("Fayl çox böyükdür.")
        return back
    try:
        src = zipfile.ZipFile(io.BytesIO(raw))
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as out:
            for info in src.infolist():  # 1C "SharedStrings.xml" yazır, openpyxl "sharedStrings.xml" gözləyir
                out.writestr(info.filename.replace('SharedStrings.xml', 'sharedStrings.xml'), src.read(info.filename))
        fixed_bytes = buf.getvalue()
        buf.seek(0)
        wb = openpyxl.load_workbook(buf, data_only=True, read_only=True)
        rows = list(wb.worksheets[0].iter_rows(values_only=True))
    except Exception as e:
        flash(f"Fayl oxunmadı ({type(e).__name__}: {str(e)[:160]})")
        return back
    norm = lambda v: str(v or '').lower().replace('ı', 'i').replace('ə', 'e').replace('ş', 's').strip()
    hdr = next((i for i, r in enumerate(rows[:30]) if any('strixkod' in norm(c) for c in r)), None)
    if hdr is None:
        try:
            recs, catalog, stock = _parse_movement_rows(rows, _sheet_outline_levels(fixed_bytes))
        except Exception:
            recs, catalog, stock = [], {}, {}
        if recs or catalog:
            return _save_movements(recs, catalog, stock, back)
        flash("Faylda Ştrixkod sütunu tapılmadı, bu hərəkət cədvəli də tanınmadı.")
        return back
    bc_i = next(j for j, c in enumerate(rows[hdr]) if 'strixkod' in norm(c))
    val_i = None
    for i in range(hdr, min(hdr + 3, len(rows))):
        for j, c in enumerate(rows[i]):
            if val_i is None and 'maya' in norm(c):
                val_i = j
    if val_i is None:
        flash("Maya dəyərinə görə sütunu tapılmadı.")
        return back
    # "Maya dəyərinə görə" sütunu bütün qalığın cəmidir — 1 ədədin maya dəyəri = cəm ÷ anbar sayı
    qty_i = None
    for i in range(hdr, min(hdr + 3, len(rows))):
        for j, c in enumerate(rows[i]):
            if qty_i is None and ('anbar' in norm(c) or 'miqdar' in norm(c)):
                qty_i = j
    name_i = next((j for j, c in enumerate(rows[hdr]) if norm(c) == 'mal'), None)
    names = {}
    unit = {}
    for r in rows[hdr + 1:]:
        bc = r[bc_i] if bc_i < len(r) else None
        if bc is None:
            continue
        if isinstance(bc, float):
            bc = str(int(bc))
        bc = str(bc).strip()
        if bc.isdigit() and name_i is not None and name_i < len(r) and r[name_i]:
            names[bc] = str(r[name_i]).strip()[:200]
        try:
            total = float(str(r[val_i] or 0).replace(',', '.')) if val_i < len(r) else 0.0
            qty = float(str(r[qty_i] or 0).replace(',', '.')) if (qty_i is not None and qty_i < len(r)) else 0.0
        except (ValueError, TypeError):
            continue
        if bc.isdigit() and total > 0 and qty > 0:
            unit[bc] = round(total / qty, 2)
    if not unit:
        flash("Faylda maya dəyəri olan (müsbət) barkod tapılmadı. Fayl düzgün 1C hesabatıdır?")
        return back
    ensure_supplier_table()
    conn = get_db()
    conn.execute("DELETE FROM onec_items WHERE user_id=?", (session['user_id'],))
    for bc in set(names) | set(unit):
        conn.execute("INSERT INTO onec_items (user_id, barcode, product_name, unit_cost) VALUES (?, ?, ?, ?) ON CONFLICT (user_id, barcode) DO UPDATE SET product_name=EXCLUDED.product_name, unit_cost=EXCLUDED.unit_cost",
                     (session['user_id'], bc, names.get(bc, ''), unit.get(bc)))
    for bc, cost in unit.items():
        conn.execute("INSERT INTO barcode_costs (user_id, barcode, cost) VALUES (?, ?, ?) ON CONFLICT (user_id, barcode) DO UPDATE SET cost=EXCLUDED.cost",
                     (session['user_id'], bc, cost))
    conn.commit()
    conn.close()
    save_upload_meta("c1_upload_at", datetime.now().strftime("%d.%m.%Y %H:%M"))
    save_upload_meta("c1_upload_n", str(len(unit)))
    flash(f"1C faylı: {len(unit)} barkod və maya dəyəri saxlanıldı. Məhsula barkod yazanda maya avtomatik gələcək. Heç bir məhsul dəyişdirilmədi.")
    return back

def _cost_for_barcode(conn, uid, b):
    """Barkodun maya dəyəri: əvvəl 1C siyahısından, yoxdursa eyni barkodlu başqa mağazadakı məhsulun mayası."""
    row = conn.execute("SELECT cost FROM barcode_costs WHERE user_id=? AND barcode=?", (uid, b)).fetchone()
    if row and float(row['cost'] or 0) > 0:
        return float(row['cost'])
    row = conn.execute("SELECT cost_price FROM products_v2 WHERE user_id=? AND barcode=? AND cost_price>0 ORDER BY id LIMIT 1", (uid, b)).fetchone()
    if row:
        return float(row['cost_price'])
    return None

@app.route('/barcode-cost')
@login_required
def barcode_cost():
    """Barkoda görə 1C maya dəyəri (skan olunan kod üçün dərhal forma doldurulsun)."""
    b = request.args.get('b', '').strip()[:32]
    if not b:
        return jsonify({"cost": None})
    ensure_barcode_tables()
    conn = get_db()
    cost = _cost_for_barcode(conn, session['user_id'], b)
    conn.close()
    return jsonify({"cost": cost})

@app.route('/product-barcodes', methods=['GET', 'POST'])
@login_required
def product_barcodes():
    """Məhsul kodunun barkodları. GET: siyahı. POST: barkodları saxla və 1C maya siyahısından mayanı (yalnız 0 olanlara) yaz."""
    uid = session['user_id']
    if request.method == 'GET':
        code = re.sub(r'\D', '', request.args.get('code', ''))
        conn = get_db()
        rows = conn.execute("SELECT barcode FROM product_barcodes WHERE user_id=? AND product_code=? ORDER BY barcode", (uid, code)).fetchall()
        conn.close()
        return jsonify({"barcodes": [r['barcode'] for r in rows]})
    code = re.sub(r'\D', '', request.form.get('code', ''))
    bcs = [b.strip()[:32] for b in request.form.getlist('barcode') if b.strip()][:20]
    if not code:
        flash("Məhsul kodu tapılmadı.")
        return redirect(url_for('index') + "#products")
    ensure_barcode_col()
    ensure_barcode_tables()
    conn = get_db()
    conn.execute("DELETE FROM product_barcodes WHERE user_id=? AND product_code=?", (uid, code))
    for b in bcs:
        conn.execute("INSERT INTO product_barcodes (user_id, product_code, barcode) VALUES (?, ?, ?) ON CONFLICT (user_id, barcode) DO UPDATE SET product_code=EXCLUDED.product_code", (uid, code, b))
    cost = None
    for b in bcs:
        cost = _cost_for_barcode(conn, uid, b)
        if cost:
            break
    like = '%/product/' + code
    first = bcs[0] if bcs else ''
    conn.execute("UPDATE products_v2 SET barcode=? WHERE user_id=? AND product_url LIKE ?", (first, uid, like))
    updated = 0
    if cost and cost > 0:
        cur = conn.execute("UPDATE products_v2 SET cost_price=?, last_status='Yoxlanılır' WHERE user_id=? AND product_url LIKE ? AND cost_price=0", (cost, uid, like))
        updated = cur.rowcount
    conn.commit()
    conn.close()
    # ağır yazma (product_costs) arxa planda gedir — cavab dərhal qaytarılır
    def _bg_costs(uid=uid, first=first, like=like):
        try:
            c2 = get_db()
            c2.execute("""INSERT INTO product_costs (user_id, merchant_uuid, offer_id, cost_price, margin_val, margin_type, barcode)
                SELECT p.user_id, s.merchant_uuid, p.offer_id, p.cost_price, p.margin_val, p.margin_type, ?
                FROM products_v2 p JOIN stores_v2 s ON s.id=p.store_id
                WHERE p.user_id=? AND p.product_url LIKE ?
                ON CONFLICT (user_id, merchant_uuid, offer_id) DO UPDATE SET barcode=EXCLUDED.barcode""", (first, uid, like))
            c2.commit(); c2.close()
        except Exception as e:
            app.logger.warning("barcode bg costs: %s", e)
    threading.Thread(target=_bg_costs, daemon=True).start()
    msg = f"Barkodlar saxlanıldı ({len(bcs)} ədəd)."
    if cost:
        msg += f" 1C-dən maya {cost} ₼ tapıldı, {updated} sətirdə (maya 0 olanlara) yazıldı."
    else:
        msg += " Bu barkodlar üçün 1C faylında maya tapılmadı."
    if request.headers.get('X-Requested-With') == 'fetch':
        return jsonify({"ok": True, "msg": msg, "count": len(bcs)})
    flash(msg)
    return redirect(url_for('index') + "#products")

@app.route('/product-identify', methods=['POST'])
@login_required
def product_identify():
    """Şəkildən məhsul adını pulsuz Gemini API ilə oxuyur (GEMINI_API_KEY mühit dəyişəni lazımdır)."""
    key = (os.environ.get("GEMINI_API_KEY") or "").strip().strip('"').strip("'")
    if not key or any(ord(c) > 127 or c.isspace() for c in key):
        return jsonify({"ok": False, "msg": "AI açarı təyin olunmayıb və ya səhvdir (GEMINI_API_KEY)"})
    f = request.files.get('photo')
    if not f:
        return jsonify({"ok": False, "msg": "Şəkil göndərilmədi"})
    data = f.read()
    if not data or len(data) > 10_000_000:
        return jsonify({"ok": False, "msg": "Şəkil boşdur və ya 10 MB-dan böyükdür"})
    mime = f.mimetype if f.mimetype in ("image/jpeg", "image/png", "image/webp") else "image/jpeg"
    models = [m for m in [os.environ.get("GEMINI_MODEL", "").strip(), "gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-2.5-flash"] if m]
    prompt = ("Bu şəklində məhsulun qablaşdırması var. Məhsulun Birmarket-də axtarılacaq qısa adını yaz: "
              "brend + məhsul növü + variant (məs. 'Şüyüd çayı Köp üçün'). Adı şəkildəki dildə yaz. "
              "Yalnız JSON qaytar: {\"name\": \"...\"}. Məhsul tanınmırsa: {\"name\": \"\"}.")
    body = {"contents": [{"parts": [{"text": prompt},
                                    {"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode()}}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0}}
    r = None
    for model in models:
        try:
            r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                              headers={"x-goog-api-key": key, "Content-Type": "application/json"}, json=body, timeout=30)
        except Exception as e:
            return jsonify({"ok": False, "msg": f"AI əlaqəsi xətası ({type(e).__name__})"})
        if r.status_code not in (404, 429, 503):  # 404: model yoxdur, 429: limit, 503: müvəqqəti yüklənmə → növbətinə keç
            break
    if r.status_code != 200:
        return jsonify({"ok": False, "msg": f"AI xətası HTTP {r.status_code} ({model})"})
    try:
        text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
        name = str(json.loads(text).get("name") or "").strip()[:120]
    except Exception:
        return jsonify({"ok": False, "msg": "AI cavabı oxunmadı"})
    if not name:
        return jsonify({"ok": False, "msg": "Məhsul tanınmadı, adı əl ilə yazın"})
    return jsonify({"ok": True, "name": name})

def _stock_price(a):
    """(qiymət, stok). stok: True = satışda, False = stokda yoxdur (təklif miqdarı açıq 0),
    None = stok məlumatı gəlmir. Qiymət də gəlməsə (None, None)."""
    priced = [o for o in (a.get("product_offers") or []) if not o.get("deleted") and float(o.get("retail_price") or 0) > 0]
    if priced:
        live = [float(o["retail_price"]) for o in priced if o.get("qty") is None or float(o.get("qty") or 0) > 0]
        if live:
            return min(live), True
        if all(o.get("qty") is not None for o in priced):
            return None, False
        return min(float(o["retail_price"]) for o in priced), None
    if float(a.get("retail_price") or 0) > 0:
        return float(a["retail_price"]), None
    return None, None

@app.route('/product-search')
@login_required
def product_search():
    """Adla / mətnlə Birmarket məhsul axtarışı (bir neçə nəticə, hər biri şəkil və kodla)."""
    q = (request.args.get('q') or '').strip()[:120]
    if len(q) < 2:
        return jsonify({"ok": False, "msg": "Ən azı 2 hərf yazın"})
    conn = get_db()
    stores = conn.execute("SELECT * FROM stores_v2 WHERE user_id=? AND approved=1 AND bearer_token<>''", (session['user_id'],)).fetchall()
    conn.close()
    if not stores:
        return jsonify({"ok": False, "msg": "Aktiv mağaza yoxdur"})
    token = stores[0]['bearer_token'].replace("Bearer ", "", 1)
    import re as _re
    def _norm(t):
        return (t or "").lower().replace("ı", "i").replace("ə", "e")
    toks = [t for t in _re.split(r"[^\w]+", _norm(q)) if len(t) >= 2]
    # sorğu uzundursa Birmarket heç nə tapmır: tam ad → ilk 2 söz → yalnız brend ilə cəhd et
    variants = []
    _w = [x for x in q.split() if len(x) >= 2]
    _cands = [q, " ".join(q.split()[:2]), " ".join(q.split()[-2:])]
    if len(_w) >= 2:
        # brend + hər söz (məs. "Dalin spring", "Dalin freshness") — tam ad tapılmırsa
        _cands += [f"{_w[0]} {x}" for x in _w[1:]]
    _cands.append(q.split()[0] if q.split() else "")
    for v in _cands:
        v = v.strip()
        if len(v) >= 2 and v not in variants and len(variants) < 6:
            variants.append(v)
    od = {"data": []}
    last_err = None
    # bir mağazanın tokeni kataloq axtarışına icazə vermirsə (məs. 401) digər aktiv mağazaların tokeni ilə cəhd edilir
    for st_row in stores:
        tk = st_row['bearer_token'].replace("Bearer ", "", 1)
        failed = False
        for v in variants:
            try:
                od = catalog_query(tk, v, 10)
            except Exception as e:
                last_err = str(e) if isinstance(e, RuntimeError) else type(e).__name__
                failed = True
                break
            if od.get("data"):
                token = tk
                break
        if od.get("data") or not failed:
            break
    if not od.get("data") and failed and last_err:
        return jsonify({"ok": False, "msg": f"Axtarış xətası: {last_err}"})
    if not od.get("data"):
        # biznes API boşdursa: Birmarket satış saytının axtarış səhifəsindən məhsul kodlarını götür
        found = []
        for v in variants:
            try:
                h = requests.get(f"https://birmarket.az/search/{quote(v)}", timeout=20, headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                    "Accept-Language": "az"}).text
            except Exception:
                continue
            for pid in re.findall(r'/product/(\d{4,10})', h):
                if pid not in found:
                    found.append(pid)
            if found:
                break
        rows = []
        for pid in found[:8]:
            try:
                attr = find_product_row(token, pid)
            except Exception:
                attr = None
            if attr:
                rows.append({"attributes": attr})
        od = {"data": rows}
    scored = []
    for row in od.get("data") or []:
        a = row.get("attributes") or {}
        pid = str(a.get("id") or row.get("id") or "")
        if not pid:
            continue
        name_full = _norm(f"{a.get('name_az') or ''} {a.get('name_ru') or ''}")
        score = sum(1 for t in toks if t in name_full)
        scored.append((score, row, pid))
    scored.sort(key=lambda x: -x[0])
    top = scored[:8]
    def _pub(pid):
        # Birmarket məhsul səhifəsi — satıcılar və qiymətlər (mövcud rəqib oxuyan funksiya ilə)
        info = parse_competitors(f"https://birmarket.az/product/{pid}", set(), "", "")
        prices = info.get("competitors") or []
        if prices:
            return min(prices), True
        if info.get("error") and "oxunmadı" in info["error"]:
            return None, None
        if info.get("error") and "açılmadı" in info["error"]:
            return None, None
        return None, False
    with ThreadPoolExecutor(max_workers=4) as pool:
        pub = dict(zip([pid for _, _, pid in top], pool.map(_pub, [pid for _, _, pid in top])))
    items = []
    for score, row, pid in top:
        a = row.get("attributes") or {}
        img = None
        for im in a.get("new_images") or []:
            u = ((im.get("small") or im.get("medium") or im.get("big") or {}).get("url"))
            if u:
                img = u
                break
        if not img:
            img = (a.get("photos") or {}).get("img_url_thumbnail")
        sp, stock = pub.get(pid, (None, None))
        items.append({"id": pid, "name": a.get("name_az") or a.get("name_ru") or "", "image": img, "price": sp, "in_stock": stock})
    return jsonify({"ok": bool(items), "items": items, "msg": "" if items else "Heç nə tapılmadı"})

def db_stores_with_code(uid, code):
    """Bu istifadəçinin hansı mağazalarında (store_id) bu məhsul kodu var — API-dən asılı olmayaraq bazadan."""
    c = get_db()
    rows = c.execute("SELECT DISTINCT store_id FROM products_v2 WHERE user_id=? AND product_url LIKE ?", (uid, '%/product/' + code)).fetchall()
    c.close()
    return {r['store_id'] for r in rows}

@app.route('/product-lookup')
@login_required
def product_lookup():
    """Kodla Birmarket məhsulunu tapır (əlavə etməzdən əvvəl kartı göstərmək üçün)."""
    code = re.sub(r'\D', '', request.args.get('code', ''))
    if not code:
        return jsonify({"ok": False, "msg": "Məhsul kodunu yazın"})
    conn = get_db()
    stores = conn.execute("SELECT * FROM stores_v2 WHERE user_id=? AND approved=1 AND bearer_token<>''", (session['user_id'],)).fetchall()
    conn.close()
    if not stores:
        return jsonify({"ok": False, "msg": "Aktiv mağaza yoxdur"})
    token = stores[0]['bearer_token'].replace("Bearer ", "", 1)
    try:
        attr = find_product_row(token, code)
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Birmarket xətası ({type(e).__name__})"})
    if not attr:
        return jsonify({"ok": False, "msg": f"{code} kodlu məhsul tapılmadı"})
    have = {o.get("merchant_uuid") for o in attr.get("product_offers") or [] if not o.get("deleted")}
    db_has = db_stores_with_code(session['user_id'], code)
    img = None
    for im in attr.get("new_images") or []:
        u = ((im.get("small") or im.get("medium") or im.get("big") or {}).get("url"))
        if u:
            img = u
            break
    if not img:
        ph = attr.get("photos") or {}
        img = ph.get("img_url_thumbnail") or ph.get("img_url_standard") or ph.get("img_url_zoom")
    if not img:
        img = next((u for u in attr.get("image_urls") or [] if isinstance(u, str) and u), None)
    cats = attr.get("categories") or [{}]
    dims = {"l": float(attr.get("l_length") or 150) / 10, "w": float(attr.get("l_width") or 150) / 10,
            "h": float(attr.get("l_height") or 150) / 10, "kg": float(attr.get("l_brutto_weight") or 0.5)}
    return jsonify({"ok": True, "id": code, "name": attr.get("name_az") or attr.get("name_ru") or "", "image": img,
                    "sub": cats[0].get("name_az") or cats[0].get("name") or "", "dims": dims,
                    "url": f"https://birmarket.az/product/{code}", "barcode": str(attr.get("gtin") or ""),
                    "stores": [{"id": st['id'], "name": st['name'], "has": (st['merchant_uuid'] in have) or (st['id'] in db_has)} for st in stores]})

@app.route('/min-price')
@login_required
def min_price_calc():
    """Forma üçün alt limit: maya, marja, kateqoriya və ölçülərə görə."""
    try:
        cost = float(request.args.get('cost', 0) or 0)
        mval = float(request.args.get('margin', 0) or 0)
        mtype = request.args.get('mtype') if request.args.get('mtype') in ('azn', 'pct') else 'azn'
        l, w, h, kg = (float(request.args.get(k, d) or d) for k, d in (('l', 15), ('w', 15), ('h', 15), ('kg', 0.5)))
    except ValueError:
        return jsonify({"min": None})
    if cost <= 0:
        return jsonify({"min": None})
    sub = request.args.get('sub', '')
    conn = get_db()
    cpct = comm_pct_for(conn, sub)
    conn.close()
    return jsonify({"min": calc_min_price(cost, mval, mtype, cpct, l, w, h, kg, load_logistics(), 0, load_payment())})

def _add_resp(ok, msg):
    """Fetch sorğusuna JSON, adi formaya flash + yönləndirmə."""
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify({"ok": bool(ok), "msg": msg})
    flash(msg)
    return redirect(url_for('index') + "#products")

@app.route('/add-product-by-code', methods=['POST'])
@login_required
def add_product_by_code():
    """Birmarket-də mövcud məhsulu kodu ilə seçilmiş mağazalara təklif kimi əlavə edir (say və satış qiyməti formadan)."""
    code = re.sub(r'\D', '', request.form.get('code', ''))
    try:
        qty = float(request.form.get('qty') or 0)
        price = float(str(request.form.get('price') or '0').replace(',', '.'))
        bcs = [b.strip()[:32] for b in request.form.getlist('barcode') if b.strip()][:20]
        barcode = bcs[0] if bcs else ''
        cost = float(str(request.form.get('cost') or '0').replace(',', '.'))
        if bcs:
            ensure_barcode_tables()
            cdb = get_db()
            if cost <= 0:
                for b in bcs:
                    row = cdb.execute("SELECT cost FROM barcode_costs WHERE user_id=? AND barcode=?", (session['user_id'], b)).fetchone()
                    if row:
                        cost = float(row['cost'])
                        break
            for b in bcs:
                cdb.execute("INSERT INTO product_barcodes (user_id, product_code, barcode) VALUES (?, ?, ?) ON CONFLICT (user_id, barcode) DO UPDATE SET product_code=EXCLUDED.product_code",
                            (session['user_id'], code, b))
            cdb.commit()
            cdb.close()
        margin = float(str(request.form.get('margin') or '0').replace(',', '.'))
    except ValueError:
        return _add_resp(False, "Say və qiymət rəqəm olmalıdır.")
    sids = [int(x) for x in request.form.getlist('store_ids') if x.isdigit()]
    if not code or price <= 0 or qty < 0 or not sids:
        return _add_resp(False, "Məhsul kodu, satış qiyməti (0-dan böyük) və ən azı bir mağaza seçilməlidir.")
    conn = get_db()
    stores = conn.execute("SELECT * FROM stores_v2 WHERE user_id=?", (session['user_id'],)).fetchall()
    conn.close()
    targets = [st for st in stores if st['id'] in sids and st['approved'] and st['bearer_token']]
    if not targets:
        return _add_resp(False, "Seçilmiş mağazalar aktiv deyil.")
    done, skipped = [], []
    attr = None
    for dst in targets:
        token = dst['bearer_token'].replace("Bearer ", "", 1)
        try:
            if attr is None:
                attr = find_product_row(token, code)
                if not attr:
                    return _add_resp(False, f"Birmarket-də {code} kodlu məhsul tapılmadı.")
            if dst['id'] in db_stores_with_code(session['user_id'], code) or any(o.get("merchant_uuid") == dst['merchant_uuid'] and not o.get("deleted") for o in attr.get("product_offers") or []):
                skipped.append(f"{dst['name']} (artıq var)")
                continue
            prefix = store_sku_prefix(dst)
            if not prefix:
                raise RuntimeError("artikul prefiksi tapılmadı")
            new_oid = create_offer(dst, code, {"retail_price": price, "qty": qty}, attr, prefix)
            if new_oid and (cost > 0 or margin > 0 or barcode):
                # maya və marja: sinxronizasiya sətir yaradanda bu dəyərləri götürəcək
                mtype = request.form.get('margin_type') if request.form.get('margin_type') in ('azn', 'pct') else 'azn'
                c2 = get_db()
                c2.execute("""INSERT INTO product_costs (user_id, merchant_uuid, offer_id, cost_price, margin_val, margin_type, barcode)
                    VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (user_id, merchant_uuid, offer_id) DO UPDATE SET
                    cost_price=EXCLUDED.cost_price, margin_val=EXCLUDED.margin_val, margin_type=EXCLUDED.margin_type, barcode=EXCLUDED.barcode""",
                    (session['user_id'], dst['merchant_uuid'], new_oid, cost, margin, mtype, barcode))
                c2.commit()
                c2.close()
            done.append(dst['name'])
        except RuntimeError as e:
            skipped.append(f"{dst['name']} ({e})")
        except Exception as e:
            app.logger.exception("add_product_by_code")
            skipped.append(f"{dst['name']} ({type(e).__name__}: {str(e)[:120]})")
    msg = ""
    if done:
        msg += f"{code} kodlu məhsul əlavə olundu: {', '.join(done)} (say {qty:g}, qiymət {price:.2f} ₼). "
    if skipped:
        msg += "Əlavə edilmədi: " + "; ".join(skipped) + "."
    return _add_resp(bool(done), msg.strip() or "Heç bir dəyişiklik olmadı.")

def token_expiry(token):
    """JWT tokenin bitmə vaxtı (unix saniyə). JWT deyilsə None."""
    try:
        part = token.replace("Bearer ", "", 1).split(".")[1]
        part += "=" * (-len(part) % 4)
        exp = json.loads(base64.urlsafe_b64decode(part)).get("exp")
        return float(exp) if exp else None
    except Exception:
        return None

def heal_store_tokens():
    """Tokenin bitməsinə 3 saat qalanda (və ya JWT deyilsə 401 gələndə) mağaza yenidən daxil olur."""
    today = datetime.now().strftime("%Y-%m-%d")
    conn = get_db()
    try:
        stores = conn.execute("SELECT s.* FROM stores_v2 s JOIN users u ON u.id = s.user_id WHERE u.is_active=1 AND EXISTS (SELECT 1 FROM products_v2 p WHERE p.store_id = s.id)").fetchall()
        for st in stores:
            if not st['bearer_token'] or not store_active(st, today):
                continue
            exp = token_expiry(st['bearer_token'])
            _, _, oerr = fetch_orders(st, PICKUP_STATES, 1, per_page=1)  # sifariş API-si
            _, cerr = fetch_bm_chats(st)  # söhbət API-si (mp-chat) ayrıca yoxlanır
            bad = any(code in f"{oerr or ''} {cerr or ''}" for code in ("401", "403"))
            expiring = bool(exp) and exp - time.time() <= 3 * 3600
            if not bad and not expiring:
                continue
            pwd = dec(st['bm_password'])
            if not pwd:
                set_loop_status(f"{st['name']}: saxlanmış şifrə açılmadı (ENCRYPT_KEY dəyişib ola bilər). Mağazanı yenidən daxil edin.")
                continue
            res = login_and_sync_birmarket(st['bm_login'], pwd)
            if res["ok"]:
                conn.execute("UPDATE stores_v2 SET bearer_token=?, name=? WHERE id=?", (res["token"], res["store_name"] if res.get("name_ok") else st['name'], st['id']))
                conn.commit()
                set_loop_status(f"{st['name']}: token avtomatik yeniləndi")
            else:
                set_loop_status(f"{st['name']}: avtomatik giriş alınmadı: {res.get('msg', '')[:120]}")
    finally:
        conn.close()

def token_task():
    """Hər 2 saatda bir yoxlayır (token tez-tez bitmir)."""
    heal_store_tokens()

def prune_history():
    """90 gündən köhnə qiymət tarixçəsini silir (cədvəl sonsuz böyüməsin)."""
    conn = get_db()
    try:
        conn.execute("DELETE FROM price_history WHERE at < NOW() - INTERVAL '90 days'")
        conn.commit()
    finally:
        conn.close()

def run_cycle(only_user=None):
    ensure_manual_col()
    if not cycle_lock.acquire(blocking=False):
        return 0
    upd = 0
    try:
        errors = []
        tasks = [("abunəlik", 3600, check_subs), ("tarif", 600, sync_tariffs), ("mağaza yeniləmə", 3 * 3600, resync_stores)]
        bak_hour = (datetime.utcnow() + timedelta(hours=4)).hour
        if bak_hour == 9:
            tasks.append(("gündəlik icmal", 20 * 3600, send_daily_digest))
        if bak_hour == 5:
            tasks.append(("limit yeniləmə", 20 * 3600, refresh_limits))
        tasks.append(("limit ilk", 300, lambda: refresh_limits(only_missing=True)))
        tasks.append(("limit canlı", 600, lambda: refresh_limits(only_missing=False)))  # hər 10 dəqiqədə: limit doluraq deaktiv olsun
        tasks.append(("tarix təmizlənməsi", 24 * 3600, prune_history))
        tasks.append(("token yoxlama", 7200, token_task))
        tasks.append(("rədd siyahısı sıfırlanır", 3600, lambda: rejected_passwords.clear()))  # müvəqqəti xətalar üçün yenidən cəhd
        for title, every, task in tasks:
            if due(title, every):
                set_loop_status(f"{title} yoxlanır")
                try:
                    task()
                except Exception as e:
                    errors.append(f"{title}: {e}")
        checked = 0
        conn = get_db()
        try:
            today = datetime.now().strftime("%Y-%m-%d")
            # admin hesabının mağazaları (Mağazalar bölməsindəkilər) bizim sayılır, rəqib deyil
            admin_uuids = [r['merchant_uuid'] for r in conn.execute("SELECT s.merchant_uuid FROM stores_v2 s JOIN users u ON u.id = s.user_id WHERE u.role='admin' AND s.merchant_uuid<>''").fetchall()]
            users = conn.execute("SELECT * FROM users WHERE is_active=1 AND (role='admin' OR expires_at IS NULL OR expires_at >= ?)", (today,)).fetchall()
            for u in users:
                if only_user and u['id'] != only_user:
                    continue
                stores = conn.execute("SELECT * FROM stores_v2 s WHERE user_id=? AND EXISTS (SELECT 1 FROM products_v2 p WHERE p.store_id = s.id)", (u['id'],)).fetchall()
                for st in stores:
                    if st['bearer_token'] and store_active(st, today) and due(f"newprod-{st['id']}", 120):
                        try:
                            try:
                                add_new_products(st, conn)
                                conn.commit()
                            except Exception as e:
                                conn.rollback()
                                if "401" not in str(e) or not due(f"relogin-new-{st['id']}", 600):
                                    raise
                                tok = refresh_store_token(st)
                                if not tok:
                                    raise
                                st['bearer_token'] = tok
                                add_new_products(st, conn)
                                conn.commit()
                        except Exception as e:
                            conn.rollback()
                            errors.append(f"yeni məhsul {st['id']}: {type(e).__name__} {str(e)[:80]}")
                    if st['bearer_token'] and store_active(st, today) and due(f"copy-{st['id']}", 120):
                        src = next((x for x in stores if 'patrul' in (x['name'] or '').lower()), None)
                        if src is not None and src['id'] != st['id']:
                            try:
                                copy_source_products(src, st, conn)
                                conn.commit()
                            except Exception as e:
                                conn.rollback()
                                if "401" in str(e) and due(f"relogin-copy-{st['id']}", 600):
                                    # köhnə token: hər iki mağazanı saxlanmış parolla yenidən daxil edib bir dəfə təkrar cəhd
                                    for x in (src, st):
                                        tok = refresh_store_token(x)
                                        if tok:
                                            x['bearer_token'] = tok
                                    try:
                                        copy_source_products(src, st, conn)
                                        conn.commit()
                                        e = None
                                    except Exception as e2:
                                        conn.rollback()
                                        e = e2
                                if e is not None:
                                    if "timed out" in str(e).lower() or "timeout" in str(e).lower():
                                        # Birmarket gec cavab verir: müvəqqəti haldır, xəta kimi göndərilmir, 2 dəqiqədən sonra yenidən cəhd olunur
                                        set_loop_status(f"məhsul kopyalama {st['id']}: Birmarket cavab gecikir, sonra yenidən cəhd ediləcək")
                                    else:
                                        errors.append(f"məhsul kopyalama {st['id']}: {str(e)[:80]}")
                    if st['bearer_token'] and store_active(st, today) and not store_limits(st['id']).get('paused') and due(f"auto-{st['id']}", 60):
                        try:
                            auto_accept_store(st)
                        except Exception as e:
                            errors.append(f"avto qəbul {st['id']}: {type(e).__name__}")
                    if st['bearer_token'] and due(f"stock-{st['id']}", 60):
                        try:
                            try:
                                refresh_stock(st, st['bearer_token'], conn)
                                conn.commit()
                            except Exception as e:
                                conn.rollback()
                                if "401" not in str(e) or not due(f"relogin-stock-{st['id']}", 600):
                                    raise
                                tok = refresh_store_token(st)
                                if not tok:
                                    raise
                                st['bearer_token'] = tok
                                refresh_stock(st, tok, conn)
                                conn.commit()
                        except Exception as e:
                            conn.rollback()
                            errors.append(f"qalıq {st['id']}: {type(e).__name__} {str(e)[:80]}")
                # eyni hesabdakı mağazalar bir-birinə rəqib sayılmır
                own = [s['merchant_uuid'] for s in stores] + admin_uuids
                # limit keçilib deaktiv olmuş mağazanın məhsulları saytda görünmür: oxunmur, "Xəta" yox, ayrıca status
                paused_sids = [s['id'] for s in stores if store_limits(s['id']).get('paused')]
                for ps in paused_sids:
                    conn.execute("UPDATE products_v2 SET last_status=? WHERE store_id=?", ("Limit keçilib: deaktiv", ps))
                conn.commit()
                smap = {s['id']: s for s in stores if store_active(s, today) and s['id'] not in paused_sids}
                todo = [p for p in conn.execute("SELECT * FROM products_v2 WHERE user_id=? AND active=1 AND COALESCE(qty, 0) > 0 AND COALESCE(off_sale, 0) = 0 ORDER BY (cost_price > 0) DESC, id", (u['id'],)).fetchall() if p['store_id'] in smap]  # qalıq 0 / satışdan çıxarılmış məhsullar yoxlanmır
                # səhifələr paralel oxunur (DB yazışı yalnız ardıcıl olaraq edilir)
                def fetch(p):
                    try:
                        with bm_slots:
                            return p['id'], parse_competitors(p['product_url'], own, smap[p['store_id']]['merchant_uuid'], p['offer_id'])
                    except Exception as e:
                        return p['id'], {"own_price": 0.0, "competitors": [], "error": f"Səhifə xətası: {type(e).__name__}"}
                pages = {}
                # məhsullar 40-lıq batch-lərlə oxunur, hər batch-dən sonra yaddaş təmizlənir
                for i in range(0, len(todo), 40):
                    with ThreadPoolExecutor(max_workers=3) as pool:
                        for pid, info in pool.map(fetch, todo[i:i + 40]):
                            pages[pid] = info
                    gc.collect()
                for p in todo:
                    checked += 1
                    set_loop_status(f"məhsul yoxlanır: {p['name'][:40]}")
                    try:
                        upd += process_product(conn, p, smap[p['store_id']], own, pages.get(p['id']))
                        conn.commit()
                    except Exception as e:
                        conn.rollback()
                        errors.append(f"məhsul {p['id']}: {e}")
                pages.clear()
                gc.collect()
        finally:
            conn.close()
        set_loop_status(f"dövr bitdi: {checked} məhsul yoxlandı, {upd} qiymət dəyişdi" + (f". Xəta: {'; '.join(errors)[:300]}" if errors else ""))
        if errors:
            tg_alert_errors(errors)
    finally:
        cycle_lock.release()
    return upd

def set_loop_status(text):
    now = datetime.utcnow() + timedelta(hours=4)  # Bakı vaxtı
    try:
        save_settings_values({"loop_status": f"{now:%d.%m %H:%M:%S} — {text}", "loop_heartbeat": str(time.time())})
    except Exception as e:
        print("Status yazılmadı:", e)

_LOOP_ERR_T = [0.0]

def auto_loop():
    interval = max(int(os.environ.get("RUN_INTERVAL", 20)), 15)
    while True:
        try:
            run_cycle()
        except Exception as e:
            set_loop_status(f"dövr xətası: {e}"[:300])
            if time.time() - _LOOP_ERR_T[0] > 300:  # eyni xəta hər 10 saniyədə loga düşməsin
                _LOOP_ERR_T[0] = time.time()
                log_event('xəta', f"Qiymət dövrü xətası: {e}"[:300], ok=0)
        try:
            save_settings_values({"loop_heartbeat": str(time.time())})
        except Exception:
            pass
        time.sleep(interval)

AUTO_THREAD = {"t": None}

def watchdog_loop():
    """Hər bir neçə dəqiqədə botu yoxlayır: dövr dayanıbsa yenidən işə salır, xəta varsa Telegram-a yazır."""
    last = {"text": ""}
    while True:
        time.sleep(int(os.environ.get("WATCHDOG_EVERY", 600)))
        try:
            problems = []
            hb = float(get_setting("loop_heartbeat", "0") or 0)
            if hb and time.time() - hb > 1800:
                t = AUTO_THREAD.get("t")
                if t is None or not t.is_alive():
                    AUTO_THREAD["t"] = threading.Thread(target=auto_loop, daemon=True)
                    AUTO_THREAD["t"].start()
                    problems.append("Bot dövrü dayanmışdı, avtomatik yenidən işə salındı.")
                else:
                    problems.append("Bot 30 dəqiqədir yeni addım yazmır. Proses işləyir, amma donmuş ola bilər.")
            st = get_setting("loop_status", "") or ""
            body = st.split(" — ", 1)[-1]  # vaxt damğası olmadan, eyni xəta təkrar göndərilməsin
            low = body.lower()
            if any(k in low for k in ("xəta", "alınmadı", "açılmadı", "qəbul edilmədi")):
                problems.append("Problem: " + body[:250])
            text = "\n".join(problems)
            if text and text != last["text"]:
                for cid in tg_admin_ids():
                    tg_send(cid, "⚠️ Bot nəzarəti:\n" + text)
            last["text"] = text
        except Exception as e:
            print("Watchdog xətası:", e)

def _bg_cycle(only_user):
    try:
        run_cycle(only_user)
    except Exception as e:
        set_loop_status(f"əl ilə yoxlama xətası: {e}"[:300])

@app.route('/run-bot')
def run_bot():
    key = os.environ.get("CRON_KEY")
    is_cron = bool(key) and request.args.get('key') == key
    me = current_user()
    if not is_cron and not me:
        return redirect(url_for('index'))
    only_user = None if is_cron or me['role'] == 'admin' else me['id']
    # yoxlama arxa planda gedir ki, səhifə donmasın; nəticə paneldə 'dövr statusu'nda görünür
    threading.Thread(target=_bg_cycle, args=(only_user,), daemon=True).start()
    if request.args.get('cron') == '1':
        return {"status": "started"}
    flash("Yoxlama arxa planda başladı. Nəticə panelin dövr statusunda görünəcək.")
    return redirect(url_for('index'))

loop_started = threading.Event()

def start_auto_loop():
    if os.environ.get("AUTO_RUN", "1") != "0" and not loop_started.is_set():
        loop_started.set()
        AUTO_THREAD["t"] = threading.Thread(target=auto_loop, daemon=True)
        AUTO_THREAD["t"].start()
        if os.environ.get("WATCHDOG", "1") != "0":
            threading.Thread(target=watchdog_loop, daemon=True).start()

@app.before_request
def ensure_auto_loop():
    start_auto_loop()

# ---------- Telegram bot (webhook, yalnız icazəli ID-lər, düymələrlə) ----------
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG_OWNER = os.environ.get("TELEGRAM_OWNER", "admin")  # bot hansı hesabın mağazalarında işləyir
TG_STATE = {}   # tg_id -> gözlənilən əməliyyat (maya və ya marja dəyəri)
TG_PAGE = 8     # bir səhifədə məhsul sayı

def tg_admin_ids():
    return {x.strip() for x in os.environ.get("TELEGRAM_ADMIN_IDS", "").split(",") if x.strip()}

def tg_secret():
    return hashlib.sha256(("tg-" + TG_TOKEN).encode()).hexdigest()[:40]

def tg_api(method, **payload):
    if not TG_TOKEN:
        return None
    try:
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", json=payload, timeout=15)
        return r.json()
    except Exception as e:
        print("Telegram xətası:", e)
        return None

# Sol-aşağı "Menyu" düyməsindəki komandalar: (komanda, görünən ad, düymənin callback-i)
TG_MENU_CMDS = [
    ("yeni_sifarisler", "Yeni sifarişlər", "ov:new"),
    ("qablasdirma", "Qablaşdırmada", "ov:packing"),
    ("tehvile_hazir", "Təhvilə hazır", "ov:pickup"),
    ("sohbetler", "Söhbətlər", "chats"),
    ("bildirisler", "Bildirişlər", "notif"),
    ("bazar", "Bazar araşdırması", "mk:month"),
    ("analitika", "Analitika", "an:month"),
    ("magazalar", "Mağazalar və məhsullar", "stores"),
    ("magaza_veziyyeti", "Mağaza vəziyyəti", "sst"),
    ("bot_statusu", "Bot statusu", "bs"),
    ("dovru_baslat", "Dövrü başlat", "rn"),
    ("mehsul_axtar", "Məhsul axtar", "sr"),
    ("mehsul_elave", "Məhsul əlavə et", "pa"),
    ("c1_maya", "1C maya nəticəsi", "c1"),
    ("c1_fayl", "1C faylı yüklə", "c1f"),
    ("magaza_elave", "Mağaza əlavə et", "sa"),
    ("magaza_tesdiqle", "Mağaza təsdiqlə", "sap"),
    ("magaza_sil", "Mağaza sil", "sd"),
    ("tarif_yukle", "Tarif yüklə", "tf"),
    ("sayt_ayarlari", "Sayt ayarları", "ss"),
    ("musteriler", "Müştərilər", "cls"),
    ("tedarukculer", "Tədarükçülər", "sup"),
    ("hesab", "Hesab", "acc"),
]
TG_COMMANDS = {c: data for c, _, data in TG_MENU_CMDS}

def tg_setup_menu():
    # Chatın sol-aşağı "Menyu" düyməsində bütün funksiyalar komanda kimi görünür
    cmds = [{"command": "start", "description": "Əsas menyu"}]
    cmds += [{"command": c, "description": n} for c, n, _ in TG_MENU_CMDS]
    tg_api("setMyCommands", commands=cmds)
    tg_api("setChatMenuButton", menu_button={"type": "commands"})

def tg_kb(rows):
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}

def tg_show(chat_id, text, rows=None, mid=None):
    payload = {"chat_id": chat_id, "text": text[:3900], "disable_web_page_preview": True}
    if rows:
        payload["reply_markup"] = tg_kb(rows)
    if mid:
        tg_api("editMessageText", message_id=mid, **payload)
    else:
        tg_api("sendMessage", **payload)

def tg_send(chat_id, text, rows=None):
    tg_show(chat_id, text, rows)

def tg_owner_id(conn):
    row = conn.execute("SELECT id FROM users WHERE username=?", (TG_OWNER,)).fetchone()
    return row['id'] if row else None

def tg_update_price_fields(conn, uid, pid, cost=None, mval=None, mtype=None):
    p = conn.execute("SELECT * FROM products_v2 WHERE id=? AND user_id=?", (pid, uid)).fetchone()
    if not p:
        return None, "Məhsul tapılmadı"
    cost = p['cost_price'] if cost is None else cost
    mval = p['margin_val'] if mval is None else mval
    mtype = p['margin_type'] if mtype is None else mtype
    cpct = comm_pct_for(conn, p['sub_category'])
    min_p = calc_min_price(cost, mval, mtype, cpct, p['length_cm'], p['width_cm'], p['height_cm'], p['weight_kg'],
                           load_logistics(), p['max_months'], load_payment())
    conn.execute("UPDATE products_v2 SET cost_price=?, margin_val=?, margin_type=?, min_allowed_price=?, last_status=? WHERE id=?",
                 (cost, mval, mtype, min_p, "Yoxlanılır" if cost > 0 else "Maya daxil edin", pid))
    conn.commit()
    return min_p, None

def tg_num(v):
    return float(str(v).replace(",", "."))

def tg_bot_status(chat_id, mid=None):
    st = get_setting("loop_status", "") or "məlumat yoxdur"
    hb = float(get_setting("loop_heartbeat", "0") or 0)
    age = f"{int((time.time() - hb) // 60)} dəqiqə əvvəl" if hb else "məlum deyil"
    t = AUTO_THREAD.get("t")
    alive = "işləyir" if (t is not None and t.is_alive()) else "DAYANIB"
    text = f"🤖 Bot statusu\nDövr thread-i: {alive}\nSon addım: {age}\nSon status: {st[:500]}"
    return tg_show(chat_id, text, [[("🔄 Dövrü başlat", "rn"), ("🏠 Menyu", "menu")]], mid)

def tg_menu(chat_id, mid=None):
    tg_show(chat_id, "Əsas menyu:", [
        [("🆕 Yeni sifarişlər", "ov:new")],
        [("📦 Qablaşdırmada", "ov:packing"), ("🚚 Təhvilə hazır", "ov:pickup")],
        [("💬 Söhbətlər", "chats"), ("🔔 Bildirişlər", "notif")],
        [("📊 Bazar araşdırması", "mk:month"), ("📈 Analitika", "an:month")],
        [("🏬 Mağazalar və məhsullar", "stores"), ("🏪 Mağaza vəziyyəti", "sst")],
        [("🤖 Bot statusu", "bs"), ("🔄 Dövrü başlat", "rn")],
        [("🔍 Məhsul axtar", "sr"), ("➕ Məhsul əlavə et", "pa")],
        [("🧾 1C maya nəticəsi", "c1"), ("📤 1C faylı yüklə", "c1f")],
        [("🏪 Mağaza əlavə et", "sa"), ("✅ Mağaza təsdiqlə", "sap")],
        [("🗑 Mağaza sil", "sd"), ("📋 Tarif yüklə", "tf")],
        [("⚙️ Sayt ayarları", "ss"), ("👥 Müştərilər", "cls")],
        [("🚚 Tədarükçülər", "sup")],
        [("⚙️ Hesab", "acc")],
    ], mid)

def tg_stores(conn, uid, chat_id, mid=None):
    rows = conn.execute("SELECT id, name FROM stores_v2 WHERE user_id=? ORDER BY id", (uid,)).fetchall()
    if not rows:
        return tg_show(chat_id, "Mağaza yoxdur", [[("🏠 Menyu", "menu")]], mid)
    kb = [[(r['name'][:40], f"st:{r['id']}:0")] for r in rows]
    kb.append([("🏠 Menyu", "menu")])
    tg_show(chat_id, "Mağazanı seçin:", kb, mid)

def tg_products(conn, uid, chat_id, mid, sid, page):
    st = conn.execute("SELECT name FROM stores_v2 WHERE id=? AND user_id=?", (sid, uid)).fetchone()
    if not st:
        return tg_show(chat_id, "Mağaza tapılmadı", [[("⬅️ Mağazalar", "stores")]], mid)
    total = conn.execute("SELECT COUNT(*) AS n FROM products_v2 WHERE user_id=? AND store_id=?", (uid, sid)).fetchone()['n']
    rows = conn.execute("SELECT id, name, cost_price FROM products_v2 WHERE user_id=? AND store_id=? ORDER BY id LIMIT ? OFFSET ?",
                        (uid, sid, TG_PAGE, page * TG_PAGE)).fetchall()
    kb = [[("🔁 Sinxronlaşdır", f"sy:{sid}"), ("📑 Hesabat (Excel)", f"rep:{sid}")]]
    kb += [[(f"{r['name'][:36]} | maya {r['cost_price']}", f"pr:{r['id']}")] for r in rows]
    nav = []
    if page > 0:
        nav.append(("◀️ Əvvəlki", f"st:{sid}:{page - 1}"))
    if (page + 1) * TG_PAGE < total:
        nav.append(("Növbəti ▶️", f"st:{sid}:{page + 1}"))
    if nav:
        kb.append(nav)
    kb.append([("⬅️ Mağazalar", "stores"), ("🏠 Menyu", "menu")])
    text = f"{st['name']} — {total} məhsul (səhifə {page + 1})" if total else f"{st['name']} — məhsul yoxdur"
    tg_show(chat_id, text, kb, mid)

def tg_product(conn, uid, chat_id, mid, pid):
    r = conn.execute("SELECT * FROM products_v2 WHERE id=? AND user_id=?", (pid, uid)).fetchone()
    if not r:
        return tg_show(chat_id, "Məhsul tapılmadı", [[("⬅️ Mağazalar", "stores")]], mid)
    text = (f"{r['name']}\n\nKod: {r['offer_id']}\nCari qiymət: {r['current_price']}\nRəqib: {r['competitor_price']}\n"
            f"Maya: {r['cost_price']}\nMarja: {r['margin_val']} {'₼' if r['margin_type'] == 'azn' else '%'}\n"
            f"Minimum qiymət: {r['min_allowed_price']}\nStatus: {r['last_status']}")
    kb = [[("💰 Maya yaz", f"cost:{pid}"), ("📈 Marja yaz", f"mar:{pid}")],
          [("📦 Qalıq yaz", f"pq:{pid}")],
          [("⬅️ Məhsullar", f"st:{r['store_id']}:0"), ("🏠 Menyu", "menu")]]
    tg_show(chat_id, text, kb, mid)

def tg_text_input(conn, uid, chat_id, tg_id, text):
    st = TG_STATE.get(tg_id)
    if not st:
        return False
    if st["act"] == "ext_days":
        TG_STATE.pop(tg_id, None)
        try:
            days = int(text.strip())
        except ValueError:
            days = 0
        if not (1 <= days <= 3650):
            tg_send(chat_id, "❌ Gün sayı 1 ilə 3650 arasında olmalıdır", [[("👥 Müştərilər", "cls"), ("🏠 Menyu", "menu")]])
            return True
        cid_ = st["cid"]
        r = tg_web_call(lambda: extend_client(cid_), f"/extend-client/{cid_}", uid, "POST", form={"days": str(days)})
        tg_send(chat_id, f"✅ Abunəlik +{days} gün uzadıldı" if r.status_code < 400 else f"❌ Xəta (HTTP {r.status_code})", [[("👥 Müştərilər", "cls"), ("🏠 Menyu", "menu")]])
        return True
    if st["act"] == "reply":
        TG_STATE.pop(tg_id, None)
        stx = conn.execute("SELECT * FROM stores_v2 WHERE id=? AND user_id=?", (st["sid"], uid)).fetchone()
        try:
            send_chat_message(stx, st["conv"], text[:1000])
            tg_send(chat_id, "✅ Göndərildi")
        except Exception as e:
            tg_send(chat_id, f"❌ Göndərilmədi: {str(e)[:100]}")
        tg_chat_view(conn, uid, chat_id, None, st["sid"], st["conv"])
        return True
    if st["act"] == "supq":
        TG_STATE.pop(tg_id, None)
        q = text.strip()[:120]
        def _sq():
            try:
                r = tg_web_call(suppliers_search, "/suppliers/search", uid, query={"q": q})
                items = (r.get_json() or {}).get("items") or []
                if not items:
                    return tg_send(chat_id, f"'{q}' üzrə tədarükçü məhsulu tapılmadı", [[("🏠 Menyu", "menu")]])
                TG_LAST.setdefault("sup", {})[tg_id] = items[:8]
                kb = [[(f"{str(it.get('name') or it.get('barcode'))[:34]} | {it.get('price') or ''}", f"spi:{i}")] for i, it in enumerate(items[:8])]
                kb.append([("🏠 Menyu", "menu")])
                tg_send(chat_id, "Nəticələr, birini seçin:", kb)
            except Exception as e:
                tg_send(chat_id, f"Axtarış xətası: {str(e)[:150]}", [[("🏠 Menyu", "menu")]])
        threading.Thread(target=_sq, daemon=True).start()
        return True
    if st["act"] == "qty_set":
        TG_STATE.pop(tg_id, None)
        try:
            qv = int(float(text.strip().replace(",", ".")))
        except ValueError:
            return tg_send(chat_id, "Rəqəm yazın") or True
        r = tg_web_call(lambda: product_qty(st["pid"]), f"/product-qty/{st['pid']}", uid, "POST", json_body={"qty": qv})
        tg_send(chat_id, "✅ Qalıq yeniləndi" if r.status_code < 400 else f"❌ Xəta (HTTP {r.status_code})", [[("🏠 Menyu", "menu")]])
        return True
    if st["act"] == "sa_login":
        TG_STATE[tg_id] = {"act": "sa_pass", "login": text.strip()}
        tg_show(chat_id, "Birmarket parolunu yazın. Mesaj dərhal silinəcək:", [[("❌ Ləğv et", "menu")]])
        return True
    if st["act"] == "sa_pass":
        TG_STATE.pop(tg_id, None)
        tg_delete_msg(chat_id, TG_LAST["msg_id"].get(tg_id))
        tg_send(chat_id, "Mağaza qoşulur, bir az çəkə bilər...")
        lg, pw = st["login"], text.strip()
        def _sa():
            try:
                r = tg_web_call(add_store, "/add-store", uid, "POST", form={"bm_login": lg, "bm_password": pw})
                tg_send(chat_id, tg_flash_text(r), [[("🏠 Menyu", "menu")]])
            except Exception as e:
                tg_send(chat_id, f"Mağaza əlavə olunmadı: {str(e)[:200]}", [[("🏠 Menyu", "menu")]])
        threading.Thread(target=_sa, daemon=True).start()
        return True
    if st["act"] == "setting":
        TG_STATE.pop(tg_id, None)
        if st["key"] == "smtp_pass":
            tg_delete_msg(chat_id, TG_LAST["msg_id"].get(tg_id))
        cur = {k: (get_setting(k, "") or "") for k in ("site_name", "admin_email")}
        form = {"site_name": cur["site_name"], "admin_email": cur["admin_email"]}
        if st["key"] in ("site_name", "admin_email"):
            form[st["key"]] = text.strip()
        else:
            form["smtp_pass"] = text.strip()
        try:
            r = tg_web_call(save_settings, "/save-settings", uid, "POST", form=form)
            tg_send(chat_id, tg_flash_text(r), [[("🏠 Menyu", "menu")]])
        except Exception as e:
            tg_send(chat_id, f"Ayar yadda saxlanmadı: {str(e)[:200]}", [[("🏠 Menyu", "menu")]])
        return True
    if st["act"] == "add":
        return tg_add_step(conn, uid, chat_id, tg_id, st, text) or True
    if st["act"] == "search":
        TG_STATE.pop(tg_id, None)
        q = text.strip()[:80]
        like = f"%{q}%"
        rows = conn.execute("""SELECT id, name, cost_price, current_price, last_status FROM products_v2
            WHERE user_id=? AND (name ILIKE ? OR offer_id=? OR barcode=?) ORDER BY id DESC LIMIT 8""",
            (uid, like, q, q)).fetchall()
        if not rows:
            # yerli bazada yoxdursa Birmarket-də axtar (webdəki kimi)
            def _bm():
                try:
                    r = tg_web_call(product_search, "/product-search", uid, query={"q": q})
                    items = (r.get_json() or {}).get("items") or []
                    if not items:
                        return tg_send(chat_id, f"'{q}' Birmarket-də də tapılmadı", [[("🏠 Menyu", "menu")]])
                    kb = [[(f"{it['id']} | {str(it['name'])[:30]}", f"pac:{it['id']}")] for it in items[:8]]
                    kb.append([("🏠 Menyu", "menu")])
                    tg_send(chat_id, "Birmarket-də tapıldı, birini seçin:", kb)
                except Exception as e:
                    tg_send(chat_id, f"Axtarış xətası: {str(e)[:150]}", [[("🏠 Menyu", "menu")]])
            threading.Thread(target=_bm, daemon=True).start()
            return True
        kb = [[(f"{r['name'][:34]} | maya {r['cost_price']}", f"pr:{r['id']}")] for r in rows]
        kb.append([("🏠 Menyu", "menu")])
        tg_show(chat_id, f"Nəticələr ({len(rows)}):", kb)
        return True
    if st["act"] in ("cost", "margin"):
        try:
            value = tg_num(text)
        except ValueError:
            tg_send(chat_id, "Yalnız rəqəm yazın (məs. 12.50). Ləğv etmək üçün menyudan çıxın.")
            return True
        if value < 0:
            tg_send(chat_id, "Mənfi dəyər olmaz.")
            return True
        TG_STATE.pop(tg_id, None)
    else:
        return True
    if st["act"] == "cost":
        _, err = tg_update_price_fields(conn, uid, st["pid"], cost=value)
    else:
        _, err = tg_update_price_fields(conn, uid, st["pid"], mval=value, mtype=st["mtype"])
    if err:
        tg_send(chat_id, err)
        return True
    tg_send(chat_id, "✅ Yadda saxlanıldı")
    tg_product(conn, uid, chat_id, None, st["pid"])
    return True

def tg_active_stores(conn, uid):
    today = datetime.now().strftime("%Y-%m-%d")
    return [st for st in conn.execute("SELECT * FROM stores_v2 WHERE user_id=? ORDER BY id", (uid,)).fetchall() if store_active(st, today)]

def tg_orders_list(conn, uid, chat_id, mid, view):
    label, states = ORDER_VIEWS[view]
    stores = tg_active_stores(conn, uid)
    rows, errors = [], []
    if stores:
        with ThreadPoolExecutor(max_workers=min(len(stores), 3)) as pool:
            for st, (found, _, err) in zip(stores, pool.map(lambda x: fetch_orders(x, states, 1, per_page=15), stores)):
                rows.extend(found)
                if err:
                    errors.append(f"{st['name']}: {err}")
    rows.sort(key=lambda o: o["created"], reverse=True)
    kb = [[(f"{o['store'][:12]} #{o['number']} · {o['total'] or '-'} ₼ · {o['label'][:14]}", f"od:{o['sid']}:{o['id']}")] for o in rows[:15]]
    kb.append([("🔄 Yenilə", f"ov:{view}"), ("🏠 Menyu", "menu")])
    text = f"{label} sifarişlər: {len(rows)}" if rows else f"{label} sifariş yoxdur"
    if errors:
        text += "\n" + "\n".join(errors)
    tg_show(chat_id, text, kb, mid)

def tg_order_detail(conn, uid, chat_id, mid, sid, oid):
    st = conn.execute("SELECT * FROM stores_v2 WHERE id=? AND user_id=?", (sid, uid)).fetchone()
    if not st:
        return tg_show(chat_id, "Mağaza tapılmadı", [[("🏠 Menyu", "menu")]], mid)
    o = find_order(st, oid)
    if not o:
        return tg_show(chat_id, "Sifariş tapılmadı (status artıq dəyişib ola bilər)", [[("🏠 Menyu", "menu")]], mid)
    lines = [f"Sifariş #{o['number']} · {o['store']}", f"Status: {o['label']}", f"Tarix: {o['date']}",
             f"Məbləğ: {o['total'] or '-'} ₼", f"Alıcı: {o['customer'] or '-'}"]
    if o["deadline"]:
        lines.append(f"Son tarix: {o['deadline']}")
    for it in o["items"][:8]:
        lines.append(f"• {it['name'][:40]} × {it['qty']} ({it['price']} ₼)")
    kb = []
    if o["is_new"]:
        kb.append([("✅ Təsdiq et", f"oc:{sid}:{oid}")])
    if o["is_new"] or o.get("code") == "ON_PACKING":
        kb.append([("❌ Sifarişi ləğv et", f"ox:{sid}:{oid}")])
    kb.append([("📄 Akt (PDF)", f"oa:{sid}:{oid}"), ("🏷 Etiket (PDF)", f"ol:{sid}:{oid}")])
    if o.get("code") == "ON_PACKING":
        kb.append([("✅ Qablaşdırma bitdi", f"of:{sid}:{oid}")])
    kb.append([("⬅️ Siyahı", "ov:new"), ("🏠 Menyu", "menu")])
    tg_show(chat_id, "\n".join(lines), kb, mid)

def tg_order_cancel_ask(conn, uid, chat_id, mid, sid, oid):
    kb = [[("✅ Bəli, ləğv et", f"oxy:{sid}:{oid}")], [("⬅️ Geri", f"od:{sid}:{oid}")]]
    tg_show(chat_id, "Bu sifariş ləğv olunacaq. Əminsiniz?", kb, mid)

def tg_order_cancel_do(conn, uid, chat_id, mid, sid, oid):
    st = conn.execute("SELECT * FROM stores_v2 WHERE id=? AND user_id=?", (sid, uid)).fetchone()
    if not st:
        return tg_show(chat_id, "Mağaza tapılmadı", [[("🏠 Menyu", "menu")]], mid)
    ok, msg = put_order_state(st, oid, "CANCELLED_BY_MARKETPLACE")
    tg_send(chat_id, ("✅ Sifariş ləğv edildi" if ok else "❌ " + msg))
    tg_order_detail(conn, uid, chat_id, None, sid, oid)

def tg_order_confirm(conn, uid, chat_id, mid, sid, oid):
    st = conn.execute("SELECT * FROM stores_v2 WHERE id=? AND user_id=?", (sid, uid)).fetchone()
    if not st:
        return tg_show(chat_id, "Mağaza tapılmadı", [[("🏠 Menyu", "menu")]], mid)
    ok, msg = put_order_state(st, oid, "ON_PACKING")
    if ok:
        wid = default_warehouse(st, oid)
        if wid:
            try:
                r = order_api(st, "POST", f"orders/{oid}/shipments", json={"warehouse_id": wid})
                msg = _shipment_msg(st, oid, r)
            except Exception:
                msg = "Təsdiqləndi, qutu yaradılmadı"
        else:
            msg = "Təsdiqləndi, anbar tapılmadı: qutunu kabinetdə yaradın"
    tg_send(chat_id, ("✅ " if ok else "❌ ") + msg)
    tg_order_detail(conn, uid, chat_id, None, sid, oid)

def tg_notifications(conn, uid, chat_id, mid=None):
    stores = tg_active_stores(conn, uid)
    items, errors = [], []
    if stores:
        with ThreadPoolExecutor(max_workers=min(len(stores), 3)) as pool:
            for st, (found, err) in zip(stores, pool.map(fetch_bm_notifications, stores)):
                items.extend(found)
                if err:
                    errors.append(f"{st['name']}: {err}")
    items.sort(key=lambda n: n["date"] or "", reverse=True)
    unread = sum(1 for n in items if not n["read"])
    lines = [f"{'🔴' if not n['read'] else '⚪'} {n['date']} · {n['store']}\n{n['title']}: {n['text']}" for n in items[:12]]
    text = f"Bildirişlər (oxunmamış: {unread})\n\n" + ("\n\n".join(lines) if lines else "Bildiriş yoxdur")
    if errors:
        text += "\n\n" + "\n".join(errors)
    tg_show(chat_id, text, [[("🔄 Yenilə", "notif")], [("🏠 Menyu", "menu")]], mid)

TG_PERIOD = {"day": ("Bugün", 1), "week": ("Həftə", 7), "month": ("Ay", 30)}

def tg_owner(conn, uid):
    return conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()

def tg_period_rows(conn, uid, period):
    days = TG_PERIOD[period][1]
    today = (datetime.utcnow() + timedelta(hours=4)).date()
    start = today - timedelta(days=days - 1)
    out = []
    for o in orders_since(tg_owner(conn, uid), 31):
        if o.get("cancelled"):
            continue
        d = _baku(o)
        if d is not None and start <= d.date() <= today:
            out.append(o)
    return out

def tg_period_kb(prefix, cur):
    return [[(("• " if k == cur else "") + v[0], f"{prefix}:{k}") for k, v in TG_PERIOD.items()]]

def tg_market(conn, uid, chat_id, mid, period):
    agg, tot = {}, {"qty": 0, "rev": 0.0, "orders": 0}
    for o in tg_period_rows(conn, uid, period):
        tot["orders"] += 1
        for i in o["items"]:
            q = int(i["qty"] or 0)
            pr = float(i["price"] or 0)
            key = i["offer_id"] or i["name"]
            a = agg.setdefault(key, {"name": i["name"], "qty": 0, "rev": 0.0})
            a["qty"] += q
            a["rev"] += pr * q
            tot["qty"] += q
            tot["rev"] += pr * q
    items = sorted(agg.values(), key=lambda a: (a["qty"], a["rev"]), reverse=True)[:10]
    lines = [f"{i + 1}. {a['name'][:40]} — {a['qty']} əd · {a['rev']:.2f} ₼" for i, a in enumerate(items)]
    text = (f"Bazar araşdırması — ən çox satılanlar ({TG_PERIOD[period][0]})\n(yalnız sizin mağazalarınız)\n"
            f"Sifariş: {tot['orders']} · Məhsul: {tot['qty']} · Gəlir: {tot['rev']:.2f} ₼\n\n" + ("\n".join(lines) if lines else "Bu dövrdə satış yoxdur"))
    tg_show(chat_id, text, tg_period_kb("mk", period) + [[("🏠 Menyu", "menu")]], mid)

def tg_summary(conn, uid, chat_id, mid, period):
    rows = tg_period_rows(conn, uid, period)
    k = profit_calc(tg_owner(conn, uid), rows) or {}
    qty = sum(int(i["qty"] or 0) for o in rows for i in o["items"])
    rev = sum(float(i["price"] or 0) * int(i["qty"] or 0) for o in rows for i in o["items"])
    text = (f"Analitika ({TG_PERIOD[period][0]})\nSifariş: {len(rows)}\nSatılan məhsul: {qty}\nGəlir: {rev:.2f} ₼\n"
            f"Maya (məlum olanlar): {k.get('cost', 0)} ₼\nKomissiya: {k.get('fee', 0)} ₼\n"
            f"Xalis gəlir: {k.get('net', 0)} ₼\n(logistika daxil deyil)")
    tg_show(chat_id, text, tg_period_kb("an", period) + [[("🏠 Menyu", "menu")]], mid)

def tg_store_status(conn, uid, chat_id, mid=None):
    lines = []
    for st in tg_active_stores(conn, uid):
        L = store_limits(st['id'])
        if not L:
            lines.append(f"{st['name']}: məlumat yoxdur (hər 10 dəqiqədə yenilənir)")
            continue
        pause = " · ⛔ Deaktiv" if L.get("paused") else ""
        lines.append(f"{st['name']}{pause}\nLimit: {L.get('count', '-')} / {L.get('limit', '-')}\n"
                     f"Reytinq: {L.get('rating', '-')}% · {rating_zone(L.get('rating'))[1]}")
    tg_show(chat_id, "\n\n".join(lines) or "Mağaza yoxdur", [[("🏠 Menyu", "menu")]], mid)

def tg_account(conn, uid, chat_id, mid=None):
    u = tg_owner(conn, uid)
    text = (f"Hesab: {u['username']}\nRol: {u['role']}\nBitmə tarixi: {u['expires_at'] or '-'}\n"
            f"Tarif: {get_setting('tariff_status', 'məlumat yoxdur')}")
    tg_show(chat_id, text, [[("🏠 Menyu", "menu")]], mid)

def tg_chats(conn, uid, chat_id, mid=None):
    stores = tg_active_stores(conn, uid)
    items, errors = [], []
    if stores:
        with ThreadPoolExecutor(max_workers=min(len(stores), 3)) as pool:
            for st, (found, err) in zip(stores, pool.map(fetch_bm_chats, stores)):
                items.extend(found)
                if err:
                    errors.append(f"{st['name']}: {err}")
    items.sort(key=lambda c: (c["unread"], c["date"] or ""), reverse=True)
    kb = [[(f"{'🔴 ' if c['unread'] else ''}{str(c['buyer'] or 'Alıcı')[:18]} · {str(c['text'] or '')[:22]}", f"ch:{c['sid']}:{c['conv']}")] for c in items[:15]]
    kb.append([("🔄 Yenilə", "chats"), ("🏠 Menyu", "menu")])
    text = f"Söhbətlər: {len(items)}" if items else "Söhbət yoxdur"
    if errors:
        text += "\n" + "\n".join(errors)
    tg_show(chat_id, text, kb, mid)

def tg_chat_view(conn, uid, chat_id, mid, sid, conv):
    st = conn.execute("SELECT * FROM stores_v2 WHERE id=? AND user_id=?", (sid, uid)).fetchone()
    if not st:
        return tg_show(chat_id, "Mağaza tapılmadı", [[("🏠 Menyu", "menu")]], mid)
    msgs, err = fetch_chat_messages(st, conv)
    if msgs and any(m.get("sender_type") == "CUSTOMER" for m in msgs):
        try:
            mark_chat_read(st, conv, max(m.get("seq") or 0 for m in msgs))
        except Exception:
            pass
    lines = [f"{'Siz' if m.get('sender_type') == 'SUPPLIER' else 'Alıcı'}: {m.get('body') or ''}" for m in msgs[-10:]]
    text = "\n".join(lines) or (err or "Mesaj yoxdur")
    tg_show(chat_id, text, [[("✍️ Cavab yaz", f"cr:{sid}:{conv}")], [("⬅️ Söhbətlər", "chats"), ("🏠 Menyu", "menu")]], mid)

def tg_callback(cq):
    tg_api("answerCallbackQuery", callback_query_id=cq["id"])
    chat_id = cq["message"]["chat"]["id"]
    mid = cq["message"]["message_id"]
    tg_id = str(cq["from"]["id"])
    if tg_id not in tg_admin_ids():
        return tg_send(chat_id, "İcazə yoxdur")
    TG_STATE.pop(tg_id, None)
    data = cq.get("data", "")
    parts = data.split(":")
    if parts[0] == "fix" and len(parts) > 1:
        return tg_fix_request(chat_id, parts[1])
    conn = get_db()
    try:
        uid = tg_owner_id(conn)
        if uid is None:
            return tg_send(chat_id, "Hesab tapılmadı")
        if data == "menu":
            return tg_menu(chat_id, mid)
        if data == "stores":
            return tg_stores(conn, uid, chat_id, mid)
        if parts[0] == "st":
            return tg_products(conn, uid, chat_id, mid, int(parts[1]), int(parts[2]))
        if parts[0] == "pr":
            return tg_product(conn, uid, chat_id, mid, int(parts[1]))
        if parts[0] == "ov" and parts[1] in ORDER_VIEWS:
            return tg_orders_list(conn, uid, chat_id, mid, parts[1])
        if parts[0] == "od":
            return tg_order_detail(conn, uid, chat_id, mid, int(parts[1]), parts[2])
        if parts[0] == "oc":
            return tg_order_confirm(conn, uid, chat_id, mid, int(parts[1]), parts[2])
        if parts[0] == "ox":
            return tg_order_cancel_ask(conn, uid, chat_id, mid, int(parts[1]), parts[2])
        if parts[0] == "oxy":
            return tg_order_cancel_do(conn, uid, chat_id, mid, int(parts[1]), parts[2])
        if data == "notif":
            return tg_notifications(conn, uid, chat_id, mid)
        if data == "chats":
            return tg_chats(conn, uid, chat_id, mid)
        if parts[0] == "ch":
            return tg_chat_view(conn, uid, chat_id, mid, int(parts[1]), parts[2])
        if parts[0] == "cr":
            TG_STATE[tg_id] = {"act": "reply", "sid": int(parts[1]), "conv": parts[2]}
            return tg_show(chat_id, "Cavab mətnini yazın:", [[("❌ Ləğv et", f"ch:{parts[1]}:{parts[2]}")]], mid)
        if parts[0] == "mk" and parts[1] in TG_PERIOD:
            return tg_market(conn, uid, chat_id, mid, parts[1])
        if parts[0] == "an" and parts[1] in TG_PERIOD:
            return tg_summary(conn, uid, chat_id, mid, parts[1])
        if data == "sst":
            return tg_store_status(conn, uid, chat_id, mid)
        if data == "acc":
            return tg_account(conn, uid, chat_id, mid)
        if data == "bs":
            return tg_bot_status(chat_id, mid)
        if data == "rn":
            threading.Thread(target=_bg_cycle, args=(None,), daemon=True).start()
            return tg_show(chat_id, "Dövr arxa planda başladı. Nəticəni 🤖 Bot statusunda görəcəksiniz.", [[("🏠 Menyu", "menu")]], mid)
        if data == "c1":
            msg = get_setting("c1_msg", "") or "Hələ 1C yükləməsi olmayıb"
            return tg_show(chat_id, "🧾 1C maya faylı, son nəticə:\n" + msg[:800], [[("🏠 Menyu", "menu")]], mid)
        if data == "pa":
            TG_STATE[tg_id] = {"act": "add", "step": "code", "d": {}}
            return tg_show(chat_id, "Birmarket məhsul kodunu yazın. Bir neçə kod varsa boşluqla yazın (məs. 3156546 3156532). Eyni maya, qiymət və barkod hamısına tətbiq olunacaq:", [[("❌ Ləğv et", "menu")]], mid)
        if parts[0] in ("oa", "ol", "of") and len(parts) == 3:
            sid_, oid_ = int(parts[1]), parts[2]
            stx = conn.execute("SELECT * FROM stores_v2 WHERE id=? AND user_id=?", (sid_, uid)).fetchone()
            if not stx:
                return tg_send(chat_id, "Mağaza tapılmadı")
            if parts[0] == "of":
                r = tg_web_call(lambda: order_finish(sid_, oid_), f"/orders/{sid_}/{oid_}/finish", uid, "POST")
                return tg_send(chat_id, "✅ Qablaşdırma yekunlaşdırıldı" if r.status_code < 400 else f"❌ Xəta (HTTP {r.status_code})")
            if parts[0] == "oa":
                r = tg_web_call(lambda: order_act(sid_, oid_), f"/orders/{sid_}/{oid_}/act.pdf", uid)
                return tg_send_file(chat_id, r.get_data(), f"akt_{oid_}.pdf", "Akt")
            r = tg_web_call(lambda: order_label(sid_, oid_), f"/orders/{sid_}/{oid_}/label.pdf", uid)
            return tg_send_file(chat_id, r.get_data(), f"etiket_{oid_}.pdf", "Etiket")
        if parts[0] == "sy":
            sid_ = int(parts[1])
            tg_send(chat_id, "🔁 Mağaza sinxronlaşdırılır...")
            def _sy():
                try:
                    r = tg_web_call(lambda: sync_store(sid_), f"/sync-store/{sid_}", uid, "POST")
                    tg_send(chat_id, "✅ Sinxronlaşdırma bitdi" if r.status_code < 400 else f"❌ Sinxronlaşdırma xətası (HTTP {r.status_code})")
                except Exception as e:
                    tg_send(chat_id, f"Sinxronlaşdırma xətası: {str(e)[:150]}")
            threading.Thread(target=_sy, daemon=True).start()
            return
        if parts[0] == "rep":
            def _rep():
                try:
                    r = tg_web_call(export_report, "/export/report.xlsx", uid)
                    tg_send_file(chat_id, r.get_data(), "hesabat.xlsx", "Hesabat")
                except Exception as e:
                    tg_send(chat_id, f"Hesabat xətası: {str(e)[:150]}")
            threading.Thread(target=_rep, daemon=True).start()
            return
        if data == "cls":
            conn2 = get_db()
            try:
                rows = conn2.execute("SELECT id, username, is_active, expires_at FROM users WHERE role='client' ORDER BY id DESC LIMIT 15").fetchall()
            finally:
                conn2.close()
            if not rows:
                return tg_show(chat_id, "Müştəri yoxdur", [[("🏠 Menyu", "menu")]], mid)
            kb = [[(f"{'🟢' if r['is_active'] else '🔴'} {r['username']} ({r['expires_at'] or '-'})", f"cl:{r['id']}")] for r in rows]
            kb.append([("🏠 Menyu", "menu")])
            return tg_show(chat_id, "Müştərilər:", kb, mid)
        if parts[0] == "cl":
            cid_ = int(parts[1])
            tg_show(chat_id, "Müştəri əməliyyatı:", [
                [("⏯ Aktiv/deaktiv", f"ct:{cid_}"), ("➕ Gün sayı ilə uzat", f"ce:{cid_}")],
                [("🗑 Müştərini sil", f"cd:{cid_}")],
                [("⬅️ Müştərilər", "cls"), ("🏠 Menyu", "menu")]], mid)
            return
        if parts[0] == "ce":
            cid_ = int(parts[1])
            TG_STATE[tg_id] = {"act": "ext_days", "cid": cid_}
            return tg_show(chat_id, "Neçə gün uzadılsın? (1-3650, məs. 30) yazın:", [[("❌ Ləğv et", f"cl:{cid_}")]], mid)
        if parts[0] == "ct":
            cid_ = int(parts[1])
            r = tg_web_call(lambda: toggle_client(cid_), f"/toggle-client/{cid_}", uid, "POST")
            return tg_send(chat_id, "✅ Yerinə yetirildi" if r.status_code < 400 else f"❌ Xəta (HTTP {r.status_code})", [[("👥 Müştərilər", "cls"), ("🏠 Menyu", "menu")]])
        if parts[0] == "pq":
            TG_STATE[tg_id] = {"act": "qty_set", "pid": int(parts[1])}
            return tg_show(chat_id, "Yeni qalıq miqdarını yazın (məs. 500):", [[("❌ Ləğv et", f"pr:{parts[1]}")]], mid)
        if data == "sa":
            TG_STATE[tg_id] = {"act": "sa_login"}
            return tg_show(chat_id, "Birmarket login (e-poçt və ya istifadəçi adı) yazın:", [[("❌ Ləğv et", "menu")]], mid)
        if data == "sd":
            return tg_store_list(conn, uid, chat_id, "sdc", mid)
        if parts[0] == "sdc":
            sid_ = int(parts[1])
            return tg_show(chat_id, "Mağaza silinəcək və bütün məlumatları itəcək. Əminsiniz?", [[("✅ Bəli, sil", f"sdy:{sid_}")], [("🏠 Menyu", "menu")]], mid)
        if parts[0] == "sdy":
            sid_ = int(parts[1])
            r = tg_web_call(lambda: delete_store(sid_), f"/delete-store/{sid_}", uid, "POST")
            return tg_send(chat_id, tg_flash_text(r), [[("🏠 Menyu", "menu")]])
        if data == "sap":
            return tg_store_list(conn, uid, chat_id, "sapy", mid, only_unapproved=True)
        if parts[0] == "sapy":
            sid_ = int(parts[1])
            r = tg_web_call(lambda: approve_store(sid_), f"/approve-store/{sid_}", uid, "POST")
            return tg_send(chat_id, tg_flash_text(r), [[("🏠 Menyu", "menu")]])
        if data == "tf":
            TG_STATE[tg_id] = {"act": "tariff"}
            return tg_show(chat_id, "Tarif Excel faylını (.xlsx) çata göndərin:", [[("❌ Ləğv et", "menu")]], mid)
        if data == "ss":
            kb = [[("🏷 Sayt adı", "ssk:site_name")], [("📧 Admin e-poçtu", "ssk:admin_email")], [("🔑 SMTP parolu", "ssk:smtp_pass")], [("🏠 Menyu", "menu")]]
            return tg_show(chat_id, f"Sayt ayarları:\nSayt adı: {get_setting('site_name','') or '-'}\nAdmin e-poçtu: {get_setting('admin_email','') or '-'}\nSMTP parolu: {'təyin olunub' if get_setting('smtp_pass','') else 'yoxdur'}", kb, mid)
        if parts[0] == "ssk":
            TG_STATE[tg_id] = {"act": "setting", "key": parts[1]}
            return tg_show(chat_id, f"Yeni dəyəri yazın ({parts[1]}):", [[("❌ Ləğv et", "menu")]], mid)
        if parts[0] == "cd":
            cid_ = int(parts[1])
            return tg_show(chat_id, "Müştəri silinəcək. Əminsiniz?", [[("✅ Bəli, sil", f"cdy:{cid_}")], [("⬅️ Geri", f"cl:{cid_}")]], mid)
        if parts[0] == "cdy":
            cid_ = int(parts[1])
            r = tg_web_call(lambda: delete_client(cid_), f"/delete-client/{cid_}", uid, "POST")
            return tg_send(chat_id, tg_flash_text(r), [[("👥 Müştərilər", "cls"), ("🏠 Menyu", "menu")]])
        if parts[0] == "pac":
            TG_STATE[tg_id] = {"act": "add", "step": "qty", "d": {"codes": [parts[1]], "code": parts[1]}}
            return tg_show(chat_id, f"{parts[1]} seçildi. Anbar qalığını yazın (məs. 1000):", [[("❌ Ləğv et", "menu")]], mid)
        if data == "c1f":
            TG_STATE[tg_id] = {"act": "c1file"}
            return tg_show(chat_id, "1C Excel faylını (.xlsx) bu çata göndərin:", [[("❌ Ləğv et", "menu")]], mid)
        if data == "sup":
            TG_STATE[tg_id] = {"act": "supq"}
            return tg_show(chat_id, "Məhsulun adını və ya barkodunu yazın (tədarükçü qiymətləri üçün):", [[("❌ Ləğv et", "menu")]], mid)
        if parts[0] == "spi":
            items = TG_LAST.setdefault("sup", {}).get(tg_id) or []
            idx = int(parts[1])
            if idx >= len(items):
                return tg_show(chat_id, "Siyahı köhnəlib, yenidən axtarın", [[("🏠 Menyu", "menu")]], mid)
            it = items[idx]
            try:
                r = tg_web_call(suppliers_product, "/suppliers/product", uid, query={"barcode": it.get("barcode") or "", "name": it.get("name") or ""})
                j = r.get_json() or {}
            except Exception as e:
                return tg_send(chat_id, f"Xəta: {str(e)[:150]}")
            card = j.get("card") or {}
            rows = j.get("rows") or []
            lines = [f"🚚 {card.get('name') or it.get('name') or '-'}", f"Barkod: {it.get('barcode') or '-'}", ""]
            if not rows:
                lines.append("Tədarükçü qeydi yoxdur")
            for rw in rows[:15]:
                lines.append(f"• {rw.get('supplier') or '-'} — {rw.get('price')} ₼ ({rw.get('date') or '-'})")
            return tg_show(chat_id, "\n".join(lines)[:3900], [[("🔎 Yeni axtarış", "sup"), ("🏠 Menyu", "menu")]], mid)
        if data == "sr":
            TG_STATE[tg_id] = {"act": "search"}
            return tg_show(chat_id, "Məhsulun adını, kodunu və ya barkodunu yazın, ya da Telegram-a şəkil göndərin:", [[("❌ Ləğv et", "menu")]], mid)
        if parts[0] == "cost":
            TG_STATE[tg_id] = {"act": "cost", "pid": int(parts[1])}
            return tg_show(chat_id, "Maya qiymətini yazın (məs. 12.50):", [[("❌ Ləğv et", f"pr:{parts[1]}")]], mid)
        if parts[0] == "mar":
            return tg_show(chat_id, "Marja növünü seçin:",
                           [[("₼ manat", f"mt:{parts[1]}:azn"), ("% faiz", f"mt:{parts[1]}:pct")],
                            [("❌ Ləğv et", f"pr:{parts[1]}")]], mid)
        if parts[0] == "mt":
            TG_STATE[tg_id] = {"act": "margin", "pid": int(parts[1]), "mtype": parts[2]}
            return tg_show(chat_id, "Marja dəyərini yazın (məs. 2.5):", [[("❌ Ləğv et", f"pr:{parts[1]}")]], mid)
        return tg_menu(chat_id, mid)
    finally:
        conn.close()

def tg_c1_upload(chat_id, doc):
    name = doc.get("file_name") or "1c.xlsx"
    if not name.lower().endswith(".xlsx"):
        return tg_send(chat_id, "Yalnız .xlsx faylı qəbul olunur")
    try:
        info = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getFile", params={"file_id": doc["file_id"]}, timeout=20).json()
        path = info["result"]["file_path"]
        raw = requests.get(f"https://api.telegram.org/file/bot{TG_TOKEN}/{path}", timeout=120).content
    except Exception as e:
        return tg_send(chat_id, f"Fayl Telegram-dan alınmadı: {str(e)[:150]}")
    conn = get_db()
    try:
        uid = tg_owner_id(conn)
    finally:
        conn.close()
    if uid is None:
        return tg_send(chat_id, "Hesab tapılmadı")
    threading.Thread(target=_bg_1c_import, args=(raw, name, uid), daemon=True).start()
    tg_send(chat_id, "1C faylı arxa planda yüklənir. Nəticəni '🧾 1C maya nəticəsi' düyməsində görəcəksiniz.")

def tg_tariff_upload(chat_id, doc):
    name = doc.get("file_name") or "tarif.xlsx"
    try:
        info = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getFile", params={"file_id": doc["file_id"]}, timeout=20).json()
        raw = requests.get(f"https://api.telegram.org/file/bot{TG_TOKEN}/{info['result']['file_path']}", timeout=120).content
    except Exception as e:
        return tg_send(chat_id, f"Fayl alınmadı: {str(e)[:150]}")
    conn = get_db()
    try:
        uid = tg_owner_id(conn)
    finally:
        conn.close()
    def _run():
        try:
            with app.test_request_context('/upload-tariffs', method='POST', data={'file': (io.BytesIO(raw), name)}, content_type='multipart/form-data'):
                session['user_id'] = uid
                upload_tariffs()
                msgs = [m for _, m in (session.get('_flashes') or [])]
                session.pop('_flashes', None)
            tg_send(chat_id, "📋 Tarif yükləmə: " + (" | ".join(msgs) or "tamamlandı"), [[("🏠 Menyu", "menu")]])
        except Exception as e:
            tg_send(chat_id, f"Tarif xətası: {str(e)[:200]}")
    threading.Thread(target=_run, daemon=True).start()

def tg_add_run(chat_id, uid, d):
    conn = get_db()
    try:
        sids = [str(r['id']) for r in conn.execute("SELECT id FROM stores_v2 WHERE user_id=? AND approved=1 AND bearer_token<>''", (uid,)).fetchall()]
    finally:
        conn.close()
    if not sids:
        return tg_send(chat_id, "Aktiv mağaza yoxdur")
    from werkzeug.datastructures import MultiDict
    report = []
    for code in d.get("codes") or [d["code"]]:
        pairs = [("code", code), ("qty", d["qty"]), ("price", d["price"]), ("cost", d["cost"]), ("margin", d["margin"]), ("margin_type", "azn")]
        pairs += [("store_ids", x) for x in sids]
        if d.get("barcode"):
            pairs.append(("barcode", d["barcode"]))
        try:
            with app.test_request_context("/add-product-by-code", method="POST", data=MultiDict(pairs)):
                session["user_id"] = uid
                add_product_by_code()
                msgs = [m for _, m in (session.get("_flashes") or [])]
                session.pop("_flashes", None)
            report.append(f"{code}: " + (" | ".join(msgs) if msgs else "tamamlandı"))
        except Exception as e:
            report.append(f"{code}: xəta — {str(e)[:150]}")
    tg_send(chat_id, "➕ Məhsul əlavə etmə nəticəsi:\n" + "\n".join(report), [[("🏠 Menyu", "menu")]])

def tg_add_step(conn, uid, chat_id, tg_id, st, text):
    step, d = st["step"], st["d"]
    prompts = {"qty": "Anbar qalığını yazın (məs. 1000):", "price": "Satış qiymətini yazın (məs. 12.50):",
               "cost": "Maya qiymətini yazın (məs. 8.20). Bilmirsinizsə - yazın:",
               "margin": "Marja (₼) yazın (məs. 0.1). Standart üçün - yazın:",
               "barcode": "Barkodu yazın. Yoxdursa - yazın:"}
    order = ["code", "qty", "price", "cost", "margin", "barcode"]
    val = text.strip()
    if step == "code":
        codes = [c for c in re.split(r"[\s,;]+", val) if c]
        if not codes or not all(c.isdigit() for c in codes):
            return tg_send(chat_id, "Kodlar yalnız rəqəmlərdən ibarət olmalıdır. Yenidən yazın:")
        d["codes"] = codes
        d["code"] = codes[0]
    elif step in ("qty", "price"):
        try:
            num = float(val.replace(",", "."))
        except ValueError:
            return tg_send(chat_id, "Rəqəm yazın:")
        d[step] = num
    elif step == "cost":
        d["cost"] = 0.0 if val == "-" else (float(val.replace(",", ".")) if val.replace(",", ".").replace(".", "", 1).isdigit() else None)
        if d["cost"] is None:
            return tg_send(chat_id, "Rəqəm yazın və ya - yazın:")
    elif step == "margin":
        d["margin"] = 0.1 if val == "-" else (float(val.replace(",", ".")) if val.replace(",", ".").replace(".", "", 1).isdigit() else None)
        if d["margin"] is None:
            return tg_send(chat_id, "Rəqəm yazın və ya - yazın:")
    elif step == "barcode":
        d["barcode"] = "" if val == "-" else re.sub(r"\D", "", val)[:32]
    nxt = order.index(step) + 1
    if nxt < len(order):
        st["step"] = order[nxt]
        return tg_show(chat_id, prompts[order[nxt]], [[("❌ Ləğv et", "menu")]])
    TG_STATE.pop(tg_id, None)
    tg_send(chat_id, "Məhsul əlavə olunur, bir az çəkə bilər...")
    threading.Thread(target=tg_add_run, args=(chat_id, uid, dict(d)), daemon=True).start()

TG_LAST = {"flash": [], "msg_id": {}}

def tg_web_call(fn, path, uid, method="GET", json_body=None, query=None, form=None):
    """Mövcud web route-unu Telegram-dan çağırır (eyni məntiq, təkrar kod yoxdur). Flash mesajları TG_LAST-a düşür."""
    with app.test_request_context(path, method=method, json=json_body, data=form, query_string=query or {}):
        session["user_id"] = uid
        resp = fn()
        TG_LAST["flash"] = [m for _, m in (session.get("_flashes") or [])]
        session.pop("_flashes", None)
        return resp

def tg_delete_msg(chat_id, mid):
    try:
        requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/deleteMessage", json={"chat_id": chat_id, "message_id": mid}, timeout=15)
    except Exception as e:
        print("deleteMessage xətası:", e)

def tg_flash_text(r):
    m = " | ".join(TG_LAST.get("flash") or [])
    ok = r.status_code < 400
    return ("✅ " if ok else "❌ ") + (m or ("Tamamlandı" if ok else f"HTTP {r.status_code}"))

def tg_store_list(conn, uid, chat_id, prefix, mid=None, only_unapproved=False):
    q = "SELECT id, name, approved FROM stores_v2 WHERE user_id=? " + ("AND approved=0 " if only_unapproved else "") + "ORDER BY id"
    rows = conn.execute(q, (uid,)).fetchall()
    if not rows:
        return tg_show(chat_id, "Mağaza yoxdur", [[("🏠 Menyu", "menu")]], mid)
    kb = [[(f"{r['name'][:36]}", f"{prefix}:{r['id']}")] for r in rows]
    kb.append([("🏠 Menyu", "menu")])
    tg_show(chat_id, "Mağazanı seçin:", kb, mid)

def tg_send_file(chat_id, data, filename, caption=""):
    try:
        requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendDocument",
                      data={"chat_id": chat_id, "caption": caption[:900]},
                      files={"document": (filename, data, "application/pdf" if filename.endswith(".pdf") else "application/octet-stream")},
                      timeout=120)
    except Exception as e:
        print("sendDocument xətası:", e)

def decode_barcode(raw):
    """Şəkildəki barkodu oxuyur (OpenCV). Tapılmasa və ya kitabxana yoxdursa boş string qaytarır."""
    try:
        import cv2
        import numpy as np
        img = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return ""
        det = cv2.barcode_BarcodeDetector()
        _, decoded, _, _ = det.detectAndDecode(img)
        codes = [d for d in (decoded or []) if d]
        return codes[0] if codes else ""
    except Exception as e:
        print("Barkod oxunmadı:", e)
        return ""

def tg_barcode_search(chat_id, uid, code):
    conn = get_db()
    try:
        rows = conn.execute("SELECT id, name FROM products_v2 WHERE user_id=? AND barcode=? LIMIT 5", (uid, code)).fetchall()
    finally:
        conn.close()
    kb = [[(f"📦 {r['name'][:34]}", f"pr:{r['id']}")] for r in rows]
    try:
        with app.test_request_context('/product-search', query_string={'q': code}):
            session['user_id'] = uid
            items = (product_search().get_json() or {}).get('items') or []
    except Exception as e:
        items = []
        print("Barkod axtarış xətası:", e)
    kb += [[(f"➕ {it['id']} | {str(it['name'])[:30]}", f"pac:{it['id']}")] for it in items[:6]]
    if not kb:
        return tg_send(chat_id, f"{code} barkodu üzrə məhsul tapılmadı", [[("🏠 Menyu", "menu")]])
    kb.append([("🏠 Menyu", "menu")])
    tg_send(chat_id, f"Barkod: {code}. Nəticələr:", kb)

def tg_photo_search(chat_id, file_id):
    tg_send(chat_id, "Şəkil tanınır...")
    try:
        info = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getFile", params={"file_id": file_id}, timeout=20).json()
        raw = requests.get(f"https://api.telegram.org/file/bot{TG_TOKEN}/{info['result']['file_path']}", timeout=60).content
    except Exception as e:
        return tg_send(chat_id, f"Şəkil Telegram-dan alınmadı: {str(e)[:150]}")
    conn = get_db()
    try:
        uid = tg_owner_id(conn)
    finally:
        conn.close()
    if uid is None:
        return tg_send(chat_id, "Hesab tapılmadı")
    def _run():
        code = decode_barcode(raw)
        if code:
            return tg_barcode_search(chat_id, uid, code)
        try:
            with app.test_request_context('/product-identify', method='POST',
                                          data={'photo': (io.BytesIO(raw), 'photo.jpg')}, content_type='multipart/form-data'):
                session['user_id'] = uid
                j = product_identify().get_json()
            if not j.get('ok') or not j.get('name'):
                return tg_send(chat_id, "Şəkil tanınmadı: " + str(j.get('msg') or 'ad tapılmadı'), [[("🏠 Menyu", "menu")]])
            name = j['name']
            tg_send(chat_id, f"AI tanıdı: {name}. Birmarket-də axtarılır...")
            with app.test_request_context('/product-search', query_string={'q': name}):
                session['user_id'] = uid
                j2 = product_search().get_json()
            items = j2.get('items') or []
            if not items:
                return tg_send(chat_id, "Birmarket-də tapılmadı: " + str(j2.get('msg') or ''), [[("🏠 Menyu", "menu")]])
            kb = [[(f"{it['id']} | {str(it['name'])[:30]}", f"pac:{it['id']}")] for it in items[:8]]
            kb.append([("🏠 Menyu", "menu")])
            tg_send(chat_id, "Nəticələr. Birini seçsəniz əlavə etmə başlayacaq:", kb)
        except Exception as e:
            tg_send(chat_id, f"Xəta: {str(e)[:200]}")
    threading.Thread(target=_run, daemon=True).start()

def tg_handle(msg):
    chat_id = msg["chat"]["id"]
    tg_id = str(msg.get("from", {}).get("id", ""))
    text = (msg.get("text") or "").strip()
    TG_LAST["msg_id"][tg_id] = msg.get("message_id")
    if msg.get("photo") and tg_id in tg_admin_ids():
        return tg_photo_search(chat_id, msg["photo"][-1]["file_id"])
    if msg.get("document") and tg_id in tg_admin_ids():
        st = TG_STATE.get(tg_id) or {}
        if st.get("act") == "c1file":
            TG_STATE.pop(tg_id, None)
            return tg_c1_upload(chat_id, msg["document"])
        if st.get("act") == "tariff":
            TG_STATE.pop(tg_id, None)
            return tg_tariff_upload(chat_id, msg["document"])
        return tg_send(chat_id, "Fayl göndərmək üçün əvvəl menyudan '📤 1C faylı yüklə' seçin")
    if not text:
        return
    if text.split()[0].split("@")[0].lower() == "/id":
        return tg_send(chat_id, f"Sizin Telegram ID: {tg_id}")
    if tg_id not in tg_admin_ids():
        return tg_send(chat_id, f"İcazə yoxdur. Bu ID-ni TELEGRAM_ADMIN_IDS-ə əlavə edin: {tg_id}")
    if text.startswith("/"):
        TG_STATE.pop(tg_id, None)
        cmd = text.split()[0][1:].split("@")[0].lower()
        if cmd in TG_COMMANDS:
            fake_cq = {"id": "cmd", "from": {"id": tg_id},
                       "message": {"chat": {"id": chat_id}, "message_id": None},
                       "data": TG_COMMANDS[cmd]}
            return tg_callback(fake_cq)
        return tg_menu(chat_id)
    conn = get_db()
    try:
        uid = tg_owner_id(conn)
        if uid is None:
            return tg_send(chat_id, f"'{TG_OWNER}' istifadəçisi tapılmadı")
        if not tg_text_input(conn, uid, chat_id, tg_id, text):
            tg_menu(chat_id)
    finally:
        conn.close()

@app.route('/telegram/<secret>', methods=['POST'])
def telegram_webhook(secret):
    if not TG_TOKEN or not hmac.compare_digest(secret, tg_secret()):
        abort(404)
    update = request.get_json(silent=True) or {}
    try:
        if update.get("callback_query"):
            tg_callback(update["callback_query"])
        elif update.get("message"):
            tg_handle(update["message"])
    except Exception as e:
        print("Telegram xəta:", e)
        src = update.get("callback_query") or update.get("message") or {}
        chat = (src.get("message") or src).get("chat", {}).get("id")
        if chat:
            tg_send(chat, f"Xəta: {str(e)[:200]}")
    return "ok"

@app.route('/telegram/set-webhook')
@admin_required
def telegram_set_webhook():
    if not TG_TOKEN:
        return jsonify({"ok": False, "error": "TELEGRAM_BOT_TOKEN təyin olunmayıb"}), 400
    url = request.host_url.rstrip('/').replace('http://', 'https://') + f"/telegram/{tg_secret()}"
    tg_api("deleteWebhook", drop_pending_updates=False)  # köhnə quruluşu (yalnız mesajlar) təmizləmək üçün
    tg_setup_menu()
    return jsonify(tg_api("setWebhook", url=url, allowed_updates=["message", "callback_query"]) or {"ok": False})


TG_ERR_SENT = {}

# ---------- Telefon bildirişləri (Firebase Cloud Messaging, HTTP v1) ----------
FIREBASE_SA = os.environ.get("FIREBASE_SA_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "firebase-sa.json"))

def fcm_send(tokens, title, body):
    """Tokenlərə bildiriş göndərir. Açar faylı yoxdursa heç nə etmir, xəta olsa yalnız log yazılır."""
    if not tokens or not os.path.exists(FIREBASE_SA):
        return
    try:
        from google.oauth2 import service_account
        from google.auth.transport.requests import Request as GARequest
        creds = service_account.Credentials.from_service_account_file(
            FIREBASE_SA, scopes=["https://www.googleapis.com/auth/firebase.messaging"])
        creds.refresh(GARequest())
        url = f"https://fcm.googleapis.com/v1/projects/{creds.project_id}/messages:send"
        for tok in tokens:
            payload = {"message": {"token": tok,
                                   "notification": {"title": title[:100], "body": body[:300]},
                                   "android": {"priority": "high"}}}
            r = requests.post(url, json=payload, headers={"Authorization": f"Bearer {creds.token}"}, timeout=15)
            if r.status_code == 404 or "UNREGISTERED" in r.text:
                conn = get_db()
                conn.execute("DELETE FROM device_tokens WHERE token=?", (tok,))
                conn.commit()
                conn.close()
    except Exception as e:
        print("FCM xətası:", e)

def fcm_notify_admins(title, body):
    """Bütün admin hesablarının telefonlarına bildiriş göndərir (arxa planda)."""
    conn = get_db()
    rows = conn.execute("SELECT dt.token FROM device_tokens dt JOIN users u ON u.id = dt.user_id WHERE u.role='admin'").fetchall()
    conn.close()
    toks = [r['token'] for r in rows]
    if toks:
        threading.Thread(target=fcm_send, args=(toks, title, body), daemon=True).start()

@app.route('/api/device-token', methods=['POST'])
def device_token_save():
    """Android tətbiqi FCM tokenini göndərir. Giriş (session) tələb olunur."""
    u = current_user()
    if not u:
        return jsonify(ok=False, msg="Giriş tələb olunur"), 401
    data = request.get_json(silent=True) or {}
    tok = (data.get('token') or request.form.get('token') or '').strip()
    if not tok or len(tok) > 300:
        return jsonify(ok=False, msg="Token yanlışdır"), 400
    conn = get_db()
    conn.execute(
        "INSERT INTO device_tokens (token, user_id, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT (token) DO UPDATE SET user_id = EXCLUDED.user_id, updated_at = EXCLUDED.updated_at",
        (tok, u['id'], datetime.now().strftime("%Y-%m-%d %H:%M")))
    conn.commit()
    conn.close()
    return jsonify(ok=True)

def tg_alert_errors(errs):
    """Xəta mesajları admin Telegram-a gedir. Eyni xəta 1 saatda bir dəfədən çox göndərilmir."""
    now = time.time()
    fresh = []
    for e in errs:
        key = re.sub(r"\d+", "#", str(e))[:120]
        if now - TG_ERR_SENT.get(key, 0) > 3600:
            TG_ERR_SENT[key] = now
            fresh.append(str(e))
    if fresh:
        text = "⚠️ Xəta:\n" + "\n".join(f"• {x[:200]}" for x in fresh[:15])
        fid = os.urandom(4).hex()
        try:
            save_settings_values({f"fix_{fid}": text[:1500]})
            rows = [[("🛠 Düzəlt", f"fix:{fid}")]]
        except Exception as e:
            print("Xəta mətni saxlanmadı:", e)
            rows = None
        tg_notify_admins(text, rows)
        try:
            fcm_notify_admins("BirBot xəbərdarlığı", text[:200])
        except Exception as e:
            print("FCM hook xətası:", e)

def get_github_token():
    """GitHub tokeni: əvvəl serverin env dəyişəni, yoxdursa admin panelində saxlanmış (şifrəli) token."""
    return os.environ.get("GITHUB_TOKEN", "") or dec(get_setting("github_token_enc", "") or "")

@app.route('/github-token', methods=['POST'])
@admin_required
def github_token_save():
    tok = request.form.get('github_token', '').strip()
    if tok:
        save_settings_values({"github_token_enc": enc(tok)})
        flash("GitHub tokeni saxlanıldı")
    return redirect(url_for('index') + '#settings')

def tg_fix_request(chat_id, fid):
    """'Düzəlt' düyməsi: xəta mətni GitHub-da issue kimi açılır. Kod burada dəyişmir."""
    token = get_github_token()
    repo = os.environ.get("GITHUB_REPO", "ugurhuseyn2000/birbot")
    text = get_setting(f"fix_{fid}", "")
    if not text:
        return tg_send(chat_id, "Bu xəta artıq göndərilib və ya tapılmadı.")
    if not token:
        return tg_send(chat_id, "GitHub tokeni təyin olunmayıb (admin panel → Ayarlar), tapşırıq göndərilmədi.")
    try:
        r = requests.post(f"https://api.github.com/repos/{repo}/issues",
                          headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                          json={"title": "[bot-fix] Telegram xəta bildirişi", "body": text + "\n\n(Telegram 'Düzəlt' düyməsi ilə yaradılıb)"},
                          timeout=15)
    except Exception as e:
        return tg_send(chat_id, f"Tapşırıq göndərilmədi: {str(e)[:100]}")
    if r.status_code in (200, 201):
        save_settings_values({f"fix_{fid}": ""})
        return tg_send(chat_id, f"✅ Düzəliş tapşırığı yaradıldı (#{r.json().get('number')}). Baxıb düzəldəcəyəm.")
    return tg_send(chat_id, f"Tapşırıq göndərilmədi (GitHub HTTP {r.status_code}).")

def ensure_client_tg_cols():
    """Müştərinin öz Telegram botu üçün sütunlar (token şifrələnmiş saxlanılır)."""
    c = get_db()
    try:
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS tg_token TEXT DEFAULT ''")
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS tg_chat_id TEXT DEFAULT ''")
        c.commit()
    finally:
        c.close()

def tg_call_token(token, method, **payload):
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=15)
        return r.json()
    except Exception as e:
        print("Müştəri Telegram xətası:", str(e)[:120])
        return None

CLIENT_ORDERS_SEEN = {}  # store id -> görülmüş sifariş id-ləri

ORDER_HEAL_AT = {}  # store id -> son yenidən giriş cəhdi (30 dəqiqədən tez-tez login olmasın)

def order_watch_once(first_run):
    """Yeni sifariş bildirişi: admin mağazaları üçün admin Telegram + telefon (FCM),
    müştəri mağazaları üçün müştərinin öz botu."""
    conn = get_db()
    try:
        rows = conn.execute("""SELECT s.id, s.name, s.merchant_uuid, s.bearer_token, s.bm_login, s.bm_password, u.role,
                COALESCE(u.tg_token,'') AS tg_token, COALESCE(u.tg_chat_id,'') AS tg_chat_id
            FROM stores_v2 s JOIN users u ON u.id = s.user_id
            WHERE s.approved=1 AND s.bearer_token<>'' AND (u.role='admin' OR (u.role='client' AND u.is_active=1))
            AND EXISTS (SELECT 1 FROM products_v2 p WHERE p.store_id = s.id)""").fetchall()
        stores = [dict(r) for r in rows]
    finally:
        conn.close()
    for st in stores:
        is_admin = st["role"] == "admin"
        tok = ""
        if not is_admin:
            tok = dec(st["tg_token"]) or ""
            if not tok or not st["tg_chat_id"]:
                continue
        orders, _, err = fetch_orders(st, NEW_ORDER_STATES, 1, per_page=50)
        if err and any(code in str(err) for code in ("401", "403")) and st.get("bm_password") \
                and time.time() - ORDER_HEAL_AT.get(st["id"], 0) > 1800:
            # token köhnəlib: saxlanmış şifrə ilə bir dəfə yenidən daxil olub təkrar çəkirik
            ORDER_HEAL_AT[st["id"]] = time.time()
            try:
                res = login_and_sync_birmarket(st["bm_login"], dec(st["bm_password"]))
            except Exception:
                res = {"ok": False}
            if res.get("ok"):
                c2 = get_db()
                try:
                    c2.execute("UPDATE stores_v2 SET bearer_token=? WHERE id=?", (res["token"], st["id"]))
                    c2.commit()
                finally:
                    c2.close()
                st["bearer_token"] = res["token"]
                orders, _, err = fetch_orders(st, NEW_ORDER_STATES, 1, per_page=50)
        if err:
            tg_alert_errors([f"{st['name']}: yeni sifarişlər alınmadı ({str(err)[:80]})"])
            continue
        known = st["id"] in CLIENT_ORDERS_SEEN  # mağaza ilk dəfə görünürsə köhnə sifarişlər bildiriş yaratmır
        seen = CLIENT_ORDERS_SEEN.setdefault(st["id"], set())
        new = [o for o in orders if str(o["id"]) not in seen]
        seen.update(str(o["id"]) for o in orders)
        if first_run or not known:
            continue
        for o in new[:10]:
            names = ", ".join(i.get("name", "") for i in (o.get("items") or []))[:200]
            text = f"🛍 Yeni sifariş — {st['name']}\n#{o.get('number')}\n{names}\nMəbləğ: {o.get('total')}"
            if is_admin:
                tg_notify_admins(text, [[("🆕 Yeni sifarişlər", "ov:new")]])
                try:
                    fcm_notify_admins("Yeni sifariş", f"{st['name']} · #{o.get('number')} · {o.get('total')}")
                except Exception as e:
                    print("FCM sifariş bildirişi xətası:", e)
            else:
                tg_call_token(tok, "sendMessage", chat_id=st["tg_chat_id"], text=text)

@app.route('/client-telegram', methods=['POST'])
@admin_required
def client_telegram():
    cid = request.form.get('cid', type=int)
    tok = request.form.get('tg_token', '').strip()
    chat = request.form.get('tg_chat_id', '').strip()
    ensure_client_tg_cols()
    conn = get_db()
    try:
        if cid and tok:
            conn.execute("UPDATE users SET tg_token=? WHERE id=? AND role='client'", (enc(tok), cid))
        if cid and chat:
            conn.execute("UPDATE users SET tg_chat_id=? WHERE id=? AND role='client'", (chat, cid))
        conn.commit()
    finally:
        conn.close()
    flash("Müştərinin Telegram məlumatları saxlanıldı")
    return redirect(url_for('index') + '#clients')

def tg_notify_admins(text, rows=None):
    for cid in tg_admin_ids():
        try:
            tg_send(cid, text, rows)
        except Exception as e:
            print("Telegram bildiriş xətası:", e)

CHAT_SEEN = {}  # (sid, conv) -> son görülən mesajın açarı
CHAT_WATCH_EVERY = int(os.environ.get("CHAT_WATCH_EVERY", "120"))

def chat_watch_once(first_run):
    conn = get_db()
    try:
        stores = [dict(r) for r in conn.execute(
            "SELECT s.id, s.name, s.bearer_token, s.bm_login, s.bm_password FROM stores_v2 s WHERE s.approved=1 AND s.bearer_token<>'' AND EXISTS (SELECT 1 FROM products_v2 p WHERE p.store_id = s.id)").fetchall()]
    finally:
        conn.close()
    for st in stores:
        items, err = fetch_bm_chats_healed(st)
        if err:
            tg_alert_errors([f"{st['name']}: söhbətlər alınmadı ({str(err)[:80]})"])
            continue
        for it in items:
            key = f"{it['date']}|{it['text'][:80]}"
            k = (st["id"], it["conv"])
            prev = CHAT_SEEN.get(k)
            CHAT_SEEN[k] = key
            if first_run or prev == key or not it["unread"]:
                continue
            tg_notify_admins(f"💬 Yeni mesaj — {it['store']}\nAlıcı: {it['buyer']}\n\n{it['text'][:500]}",
                             [[("💬 Söhbətlərə bax", "chats")]])

def gh_fix_watch_once():
    """GitHub-da bağlanan [bot-fix] tapşırıqlarını yoxlayır və hər biri üçün Telegram-a 'Düzəldildi' yazır (bir dəfə)."""
    tok = get_github_token()
    repo = os.environ.get("GITHUB_REPO", "ugurhuseyn2000/birbot")
    if not tok:
        return
    r = requests.get(f"https://api.github.com/repos/{repo}/issues",
                     params={"state": "closed", "per_page": 30},
                     headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"}, timeout=15)
    if r.status_code != 200:
        return
    for it in r.json():
        title = str(it.get("title") or "")
        if "pull_request" in it or not title.startswith("[bot-fix]"):
            continue
        n = it["number"]
        key = f"fix_done_{n}"
        if get_setting(key, ""):
            continue
        save_settings_values({key: "1"})
        tg_notify_admins(f"✅ Düzəldildi (#{n}). Əvvəlki xəta bağlandı.")

def gh_fix_watch_loop():
    while True:
        try:
            gh_fix_watch_once()
        except Exception as e:
            print("GitHub izləmə xətası:", e)
        time.sleep(300)

def chat_watch_loop():
    first = True
    while True:
        try:
            chat_watch_once(first)
        except Exception as e:
            print("Chat izləmə xətası:", e)
        try:
            order_watch_once(first)
        except Exception as e:
            print("Sifariş izləmə xətası:", e)
        first = False
        time.sleep(CHAT_WATCH_EVERY)

if __name__ == '__main__':
    start_auto_loop()
    threading.Thread(target=ensure_client_tg_cols, daemon=True).start()
    if TG_TOKEN:
        threading.Thread(target=tg_setup_menu, daemon=True).start()
        if os.environ.get("CHAT_WATCH", "1") != "0":
            threading.Thread(target=chat_watch_loop, daemon=True).start()
        threading.Thread(target=gh_fix_watch_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)), threaded=True)
