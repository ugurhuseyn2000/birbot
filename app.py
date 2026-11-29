import os, re, json, base64, random, string, sqlite3, smtplib, requests, openpyxl, csv, io
from email.mime.text import MIMEText
from datetime import datetime, timedelta
from flask import Flask, render_template, request, redirect, url_for, flash, session
import psycopg2
from psycopg2.extras import RealDictCursor

app = Flask(__name__)
app.secret_key = "birmarket_patrul_saas_key"
DB_URL = os.environ.get("DATABASE_URL")

class DBWrap:
    def __init__(self, conn):
        self.conn = conn
    def execute(self, sql, params=()):
        cur = self.conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(sql.replace("?", "%s"), params)
        return cur
    def cursor(self):
        return self
    def commit(self):
        self.conn.commit()
    def close(self):
        self.conn.close()

def get_db():
    return DBWrap(psycopg2.connect(DB_URL))

def init_db():
    conn = get_db()
    conn.execute('CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)')
    conn.execute("INSERT INTO settings (key, value) VALUES ('site_name', 'Birmarket Qiymət Patrulu') ON CONFLICT (key) DO NOTHING")
    conn.execute("INSERT INTO settings (key, value) VALUES ('admin_email', '') ON CONFLICT (key) DO NOTHING")
    conn.execute("INSERT INTO settings (key, value) VALUES ('smtp_pass', '') ON CONFLICT (key) DO NOTHING")
    conn.execute('CREATE TABLE IF NOT EXISTS users (id SERIAL PRIMARY KEY, username TEXT UNIQUE NOT NULL, password TEXT NOT NULL, role TEXT DEFAULT \'client\', whatsapp TEXT DEFAULT \'\', is_active INTEGER DEFAULT 1, expires_at TEXT, notified_2d INTEGER DEFAULT 0)')
    conn.execute("INSERT INTO users (username, password, role, is_active, expires_at) VALUES ('admin', 'admin123', 'admin', 1, '2099-12-31') ON CONFLICT (username) DO NOTHING")
    conn.execute('CREATE TABLE IF NOT EXISTS stores (id SERIAL PRIMARY KEY, user_id INTEGER NOT NULL, name TEXT NOT NULL, merchant_uuid TEXT NOT NULL, bearer_token TEXT NOT NULL)')
    conn.execute('CREATE TABLE IF NOT EXISTS categories (id SERIAL PRIMARY KEY, sub_category TEXT UNIQUE NOT NULL, commission_pct REAL NOT NULL)')
    conn.execute('CREATE TABLE IF NOT EXISTS products (id SERIAL PRIMARY KEY, user_id INTEGER NOT NULL, store_id INTEGER NOT NULL, offer_id TEXT NOT NULL, product_url TEXT NOT NULL, name TEXT NOT NULL, sub_category TEXT, cost_price REAL NOT NULL, min_profit REAL DEFAULT 0.0, length_cm REAL DEFAULT 10.0, width_cm REAL DEFAULT 10.0, height_cm REAL DEFAULT 10.0, weight_kg REAL DEFAULT 0.5, current_price REAL DEFAULT 0.0, min_allowed_price REAL DEFAULT 0.0, competitor_price REAL DEFAULT 0.0, last_status TEXT DEFAULT \'Gözləyir\', active INTEGER DEFAULT 1)')
    conn.commit()
    conn.close()

init_db()
def get_setting(key, default=""):
    conn = get_db()
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    conn.close()
    return row['value'] if row else default

def get_logistics_cost(price, l_cm, w_cm, h_cm, weight_kg):
    if price <= 10.0: return 0.0
    l_m, w_m, h_m = l_cm / 100.0, w_cm / 100.0, h_cm / 100.0
    vol, side = l_m * w_m * h_m, max(l_m, w_m, h_m)
    if weight_kg > 60.0 or vol > 0.46: cls = "EXTRA"
    elif weight_kg > 30.0 or vol > 0.12 or side > 1.2: cls = "OVERSIZED"
    elif weight_kg > 1.0 or vol > 0.0038 or side > 0.35: cls = "STANDARD"
    else: cls = "PACKAGE"
    rates = {"PACKAGE": 1.0, "STANDARD": 2.0, "OVERSIZED": 7.0, "EXTRA": 12.0} if price <= 50.0 else {"PACKAGE": 2.0, "STANDARD": 5.0, "OVERSIZED": 11.0, "EXTRA": 15.0}
    return rates[cls]

def calc_min_price(cost, profit, comm_pct, l, w, h, kg):
    p = cost + profit + 0.15
    for _ in range(15):
        needed = cost + profit + max(p * (comm_pct / 100.0), 0.12) + (p * 0.015) + get_logistics_cost(p, l, w, h, kg)
        if abs(needed - p) < 0.005: return round(needed, 2)
        p = needed
    return round(p, 2)

def fetch_store_info(token):
    t = token if token.startswith("Bearer ") else f"Bearer {token}"
    try:
        r = requests.get("https://umico.az", headers={"Authorization": t, "User-Agent": "Mozilla/5.0"}, timeout=10)
        if r.status_code == 200:
            d = r.json()
            return d.get("name") or d.get("company_name") or "", str(d.get("uuid") or d.get("id") or "")
    except Exception: pass
    return "", ""
def parse_product(url, own_names, target_store=""):
    info = {"name": "Məhsul", "sub_category": "", "l": 15.0, "w": 15.0, "h": 15.0, "weight": 0.5, "own_price": 0.0, "offer_id": "", "competitors": []}
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36", "Accept-Language": "az,en;q=0.9"}
    try:
        resp = requests.get(url, headers=headers, timeout=15)
        if resp.status_code != 200: return info
        html = resp.text
        tm = re.search(r'<h1[^>]*>([^<]+)</h1>', html) or re.search(r'<title>([^<|✅]+)', html)
        if tm: info["name"] = tm.group(1).strip()
        nd = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
        raw_text = nd.group(1) if nd else html
        for pat in [r'"category"[^}]*?"name"\s*:\s*"([^"]+)"', r'"category_name"\s*:\s*"([^"]+)"']:
            cm = re.search(pat, raw_text)
            if cm: info["sub_category"] = cm.group(1).strip(); break
        for key, field in [(r'"length"\s*:\s*([0-9.]+)', "l"), (r'"width"\s*:\s*([0-9.]+)', "w"), (r'"height"\s*:\s*([0-9.]+)', "h"), (r'"weight"\s*:\s*([0-9.]+)', "weight")]:
            m = re.search(key, raw_text)
            if m and float(m.group(1)) > 0:
                v = float(m.group(1))
                info[field] = round(v / 1000.0, 3) if (field == "weight" and v > 50) else v
        comps = []
        for m_obj in re.finditer(r'"retail_price"\s*:\s*([0-9.]+)|"price"\s*:\s*([0-9.]+)', raw_text):
            p_val = float(m_obj.group(1) or m_obj.group(2))
            if p_val <= 0.1: continue
            snippet = raw_text[max(0, m_obj.start()-300):min(len(raw_text), m_obj.end()+300)]
            m_name_m = re.search(r'"merchant_name"\s*:\s*"([^"]+)"|"merchant"\s*:\s*\{\s*"[^"]*"\s*:\s*[^,]+,\s*"name"\s*:\s*"([^"]+)"', snippet)
            oid_m = re.search(r'"offer_id"\s*:\s*(\d+)|"id"\s*:\s*(\d{6,})', snippet)
            m_name = (m_name_m.group(1) or m_name_m.group(2)).strip() if m_name_m else ""
            oid = (oid_m.group(1) or oid_m.group(2)) if oid_m else ""
            if m_name:
                if target_store and m_name.lower() == target_store.strip().lower():
                    info["own_price"] = p_val
                    if oid: info["offer_id"] = str(oid)
                elif m_name.lower() not in [s.strip().lower() for s in own_names]:
                    comps.append(p_val)
        info["competitors"] = sorted(list(set(comps)))
    except Exception: pass
    return info

def update_price_api(token, offer_id, new_price):
    cid = offer_id.split("_")[-1] if "_" in offer_id else offer_id
    b64 = base64.b64encode(json.dumps({"method": "PATCH", "url": f"/merchant-offers/{cid}", "data": {"retail_price": round(float(new_price), 2)}}, separators=(',', ':')).encode()).decode()
    body = ''.join(random.choices(string.ascii_letters + string.digits, k=5)) + b64
    t = token if token.startswith("Bearer ") else f"Bearer {token}"
    try:
        r = requests.post("https://umico.az", data=body.encode(), headers={"Authorization": t, "Content-Type": "text/plain;charset=UTF-8", "Origin": "https://umico.az"}, timeout=10)
        return r.status_code == 200, f"HTTP {r.status_code}"
    except Exception as e: return False, str(e)
def check_subs():
    conn = get_db()
    today = datetime.now().date()
    ae, sp, sn = get_setting("admin_email"), get_setting("smtp_pass"), get_setting("site_name")
    for u in conn.execute("SELECT * FROM users WHERE role='client' AND is_active=1").fetchall():
        if not u['expires_at']: continue
        days = (datetime.strptime(u['expires_at'], "%Y-%m-%d").date() - today).days
        if days < 0: conn.execute("UPDATE users SET is_active=0 WHERE id=?", (u['id'],))
        elif days <= 2 and u['notified_2d'] == 0:
            if ae and sp:
                try:
                    msg = MIMEText(f"'{u['username']}' müştərisinin {sn} abunəliyinə {days} gün qalıb ({u['expires_at']}).")
                    msg['Subject'], msg['From'], msg['To'] = f"Abunəlik: {u['username']}", ae, ae
                    with smtplib.SMTP_SSL('://gmail.com', 465) as s: s.login(ae, sp); s.send_message(msg)
                except Exception: pass
            conn.execute("UPDATE users SET notified_2d=1 WHERE id=?", (u['id'],))
    conn.commit()
    conn.close()

@app.route('/login', methods=['POST'])
def login():
    conn = get_db()
    u = conn.execute("SELECT * FROM users WHERE username=? AND password=?", (request.form['username'].strip(), request.form['password'].strip())).fetchone()
    conn.close()
    if not u: flash("Login və ya şifrə yanlışdır!")
    elif u['is_active'] == 0: flash("Abunəliyiniz deaktiv edilib!")
    else: session['user_id'] = u['id']
    return redirect(url_for('index'))

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('index'))

@app.route('/')
def index():
    sn = get_setting("site_name", "Birmarket Qiymət Patrulu")
    if 'user_id' not in session: return render_template("index.html", user=None, site_name=sn)
    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE id=?", (session['user_id'],)).fetchone()
    if not user or user['is_active'] == 0:
        session.clear()
        return render_template("index.html", user=None, site_name=sn)
    stores = conn.execute("SELECT * FROM stores WHERE user_id=?", (user['id'],)).fetchall()
    products = conn.execute("SELECT p.*, s.name as store_name FROM products p JOIN stores s ON p.store_id = s.id WHERE p.user_id=?", (user['id'],)).fetchall()
    clients = conn.execute("SELECT * FROM users WHERE role='client'").fetchall() if user['role'] == 'admin' else []
    cat_count = conn.execute("SELECT COUNT(*) as cnt FROM categories").fetchone()['cnt']
    conn.close()
    return render_template("index.html", user=user, stores=stores, products=products, clients=clients, cat_count=cat_count, site_name=sn, admin_email=get_setting("admin_email"), smtp_pass=get_setting("smtp_pass"))

@app.route('/save-settings', methods=['POST'])
def save_settings():
    conn = get_db()
    for k in ['site_name', 'admin_email', 'smtp_pass']: conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value", (k, request.form.get(k, '').strip()))
    conn.commit(); conn.close()
    flash("Ayarlar yadda saxlanıldı!")
    return redirect(url_for('index'))

@app.route('/add-client', methods=['POST'])
def add_client():
    conn = get_db()
    exp = (datetime.now() + timedelta(days=int(request.form.get('days', 30)))).strftime("%Y-%m-%d")
    try:
        conn.execute("INSERT INTO users (username, password, role, whatsapp, is_active, expires_at) VALUES (?, ?, 'client', ?, 1, ?)", (request.form['username'].strip(), request.form['password'].strip(), request.form.get('whatsapp', '').strip(), exp))
        conn.commit(); flash("Müştəri yaradıldı!")
    except Exception: flash("Bu login mövcuddur!")
    conn.close()
    return redirect(url_for('index'))
@app.route('/toggle-client/<int:cid>')
def toggle_client(cid):
    conn = get_db()
    u = conn.execute("SELECT is_active FROM users WHERE id=?", (cid,)).fetchone()
    if u: conn.execute("UPDATE users SET is_active=? WHERE id=?", (0 if u['is_active'] else 1, cid)); conn.commit()
    conn.close()
    return redirect(url_for('index'))

@app.route('/extend-client/<int:cid>')
def extend_client(cid):
    conn = get_db()
    conn.execute("UPDATE users SET is_active=1, expires_at=?, notified_2d=0 WHERE id=?", ((datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d"), cid))
    conn.commit(); conn.close()
    flash("Abunəlik +30 gün uzadıldı!")
    return redirect(url_for('index'))

@app.route('/delete-client/<int:cid>')
def delete_client(cid):
    conn = get_db(); conn.execute("DELETE FROM users WHERE id=?", (cid,)); conn.commit(); conn.close()
    return redirect(url_for('index'))

@app.route('/add-store', methods=['POST'])
def add_store():
    if 'user_id' not in session: return redirect(url_for('index'))
    token = request.form['bearer_token'].strip()
    aname, auuid = fetch_store_info(token)
    name = request.form.get('name', '').strip() or aname or "Mağazam"
    uuid = request.form.get('merchant_uuid', '').strip() or auuid or "auto"
    conn = get_db()
    conn.execute("INSERT INTO stores (user_id, name, merchant_uuid, bearer_token) VALUES (?, ?, ?, ?)", (session['user_id'], name, uuid, token))
    conn.commit(); conn.close()
    flash(f"Mağaza qoşuldu: {name}")
    return redirect(url_for('index'))

@app.route('/delete-store/<int:sid>')
def delete_store(sid):
    conn = get_db(); conn.execute("DELETE FROM stores WHERE id=?", (sid,)); conn.commit(); conn.close()
    return redirect(url_for('index'))

@app.route('/upload-tariffs', methods=['POST'])
def upload_tariffs():
    f = request.files.get('file')
    if not f: return redirect(url_for('index'))
    conn = get_db(); count = 0
    try:
        if f.filename.endswith('.csv'):
            for row in csv.reader(io.StringIO(f.stream.read().decode("UTF8", errors="ignore"))):
                if len(row) >= 4:
                    try:
                        val = float(str(row[3]).replace('%', '').replace(',', '.').strip())
                        conn.execute("INSERT INTO categories (sub_category, commission_pct) VALUES (?, ?) ON CONFLICT (sub_category) DO UPDATE SET commission_pct=EXCLUDED.commission_pct", (str(row[2]).strip(), val))
                        count += 1
                    except Exception: pass
        elif f.filename.endswith('.xlsx'):
            wb = openpyxl.load_workbook(f, data_only=True)
            for row in wb.active.iter_rows(values_only=True):
                if row and len(row) >= 4 and row[2] and row[3] is not None:
                    try:
                        val = float(str(row[3]).replace('%', '').replace(',', '.').strip())
                        conn.execute("INSERT INTO categories (sub_category, commission_pct) VALUES (?, ?) ON CONFLICT (sub_category) DO UPDATE SET commission_pct=EXCLUDED.commission_pct", (str(row[2]).strip(), val))
                        count += 1
                    except Exception: pass
        conn.commit(); flash(f"{count} kateqoriya uğurla yükləndi!")
    except Exception as e: flash(f"Fayl xətası: {e}")
    conn.close()
    return redirect(url_for('index'))

@app.route('/add-product', methods=['POST'])
def add_product():
    if 'user_id' not in session: return redirect(url_for('index'))
    conn = get_db(); uid = session['user_id']; sid = int(request.form['store_id'])
    store = conn.execute("SELECT * FROM stores WHERE id=?", (sid,)).fetchone()
    own = [s['name'] for s in conn.execute("SELECT name FROM stores WHERE user_id=?", (uid,)).fetchall()]
    url = request.form['product_url'].strip()
    info = parse_product(url, own, store['name'] if store else "")
    oid = request.form.get('offer_id', '').strip() or info["offer_id"]
    crow = conn.execute("SELECT commission_pct FROM categories WHERE sub_category=?", (info["sub_category"],)).fetchone()
    cpct = crow['commission_pct'] if crow else 15.0
    cost, prof = float(request.form['cost_price']), float(request.form['min_profit'])
    min_p = calc_min_price(cost, prof, cpct, info["l"], info["w"], info["h"], info["weight"])
    conn.execute("INSERT INTO products (user_id, store_id, offer_id, product_url, name, sub_category, cost_price, min_profit, length_cm, width_cm, height_cm, weight_kg, current_price, min_allowed_price) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (uid, sid, oid, url, info["name"], info["sub_category"], cost, prof, info["l"], info["w"], info["h"], info["weight"], info["own_price"], min_p))
    conn.commit(); conn.close()
    flash(f"Məhsul əlavə edildi! Alt Limit: {min_p} ₼")
    return redirect(url_for('index'))

@app.route('/delete-product/<int:pid>')
def delete_product(pid):
    conn = get_db(); conn.execute("DELETE FROM products WHERE id=?", (pid,)); conn.commit(); conn.close()
    return redirect(url_for('index'))

@app.route('/run-bot')
def run_bot():
    check_subs(); conn = get_db(); upd = 0
    for u in conn.execute("SELECT * FROM users WHERE is_active=1").fetchall():
        uid = u['id']; ustores = conn.execute("SELECT * FROM stores WHERE user_id=?", (uid,)).fetchall()
        own = [s['name'] for s in ustores]; smap = {s['id']: s for s in ustores}
        for p in conn.execute("SELECT * FROM products WHERE user_id=? AND active=1", (uid,)).fetchall():
            st = smap.get(p['store_id'])
            if not st: continue
            info = parse_product(p['product_url'], own, st['name'])
            if not info["competitors"]: conn.execute("UPDATE products SET last_status=? WHERE id=?", ("Rəqib tapılmadı", p['id'])); continue
            lcomp = info["competitors"][0]
            cp = info["own_price"] if info["own_price"] > 0 else p['current_price']
            tp = max(round(lcomp - 0.01, 2), p['min_allowed_price'])
            if abs(tp - cp) >= 0.01:
                ok, msg = update_price_api(st['bearer_token'], p['offer_id'], tp)
                if ok: upd += 1; conn.execute("UPDATE products SET current_price=?, competitor_price=?, last_status=? WHERE id=?", (tp, lcomp, f"Yeniləndi: {tp}₼", p['id']))
                else: conn.execute("UPDATE products SET competitor_price=?, last_status=? WHERE id=?", (lcomp, f"Xəta: {msg}", p['id']))
            else: conn.execute("UPDATE products SET current_price=?, competitor_price=?, last_status=? WHERE id=?", (cp, lcomp, "1-ci yerdədir", p['id']))
    conn.commit(); conn.close()
    if request.args.get('cron') == '1': return {"status": "ok", "updated": upd}
    flash(f"Yoxlama bitdi! {upd} məhsul yeniləndi.")
    return redirect(url_for('index'))

if __name__ == '__main__':
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
