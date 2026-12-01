import os, re, json, base64, random, string, smtplib, requests, openpyxl, csv, io, threading, time
from email.mime.text import MIMEText
from datetime import datetime, timedelta
from flask import Flask, render_template, request, redirect, url_for, flash, session, Response
import psycopg2
from psycopg2.extras import RealDictCursor

app = Flask(__name__)
app.secret_key = "birmarket_patrul_saas_pro_key"
DB_URL = os.environ.get("DATABASE_URL")

class DBWrap:
    def __init__(self, conn): self.conn = conn
    def execute(self, sql, params=()):
        cur = self.conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(sql.replace("?", "%s"), params)
        return cur
    def cursor(self): return self
    def commit(self): self.conn.commit()
    def close(self): self.conn.close()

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
    conn.execute('CREATE TABLE IF NOT EXISTS stores_v2 (id SERIAL PRIMARY KEY, user_id INTEGER NOT NULL, name TEXT NOT NULL, bm_login TEXT NOT NULL, bm_password TEXT NOT NULL, merchant_uuid TEXT NOT NULL, bearer_token TEXT NOT NULL)')
    conn.execute('CREATE TABLE IF NOT EXISTS categories (id SERIAL PRIMARY KEY, sub_category TEXT UNIQUE NOT NULL, commission_pct REAL NOT NULL)')
    conn.execute('CREATE TABLE IF NOT EXISTS products_v2 (id SERIAL PRIMARY KEY, user_id INTEGER NOT NULL, store_id INTEGER NOT NULL, offer_id TEXT NOT NULL, product_url TEXT NOT NULL, name TEXT NOT NULL, sub_category TEXT, cost_price REAL DEFAULT 0.0, margin_val REAL DEFAULT 0.0, margin_type TEXT DEFAULT \'azn\', length_cm REAL DEFAULT 10.0, width_cm REAL DEFAULT 10.0, height_cm REAL DEFAULT 10.0, weight_kg REAL DEFAULT 0.5, current_price REAL DEFAULT 0.0, min_allowed_price REAL DEFAULT 0.0, competitor_price REAL DEFAULT 0.0, last_status TEXT DEFAULT \'Maya daxil edin\', active INTEGER DEFAULT 1)')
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

def calc_min_price(cost, margin_val, margin_type, comm_pct, l, w, h, kg):
    if cost <= 0: return 0.0
    profit = (cost * (margin_val / 100.0)) if margin_type == 'pct' else margin_val
    p = cost + profit + 0.15
    for _ in range(15):
        needed = cost + profit + max(p * (comm_pct / 100.0), 0.12) + (p * 0.015) + get_logistics_cost(p, l, w, h, kg)
        if abs(needed - p) < 0.005: return round(needed, 2)
        p = needed
    return round(p, 2)

def login_and_sync_birmarket(bm_login, bm_password):
    res = {"ok": False, "token": "", "uuid": "", "store_name": bm_login, "items": [], "msg": ""}
    s = requests.Session()
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36", "Accept": "application/json, text/plain, */*", "Content-Type": "application/json", "Origin": "https://umico.az", "Referer": "https://umico.az/"}
    try:
        r = s.post("https://umico.az", json={"username": bm_login, "password": bm_password}, headers=headers, timeout=15)
        if r.status_code not in (200, 201) or not r.text.strip():
            res["msg"] = f"Giriş rədd edildi (HTTP {r.status_code})"
            return res
        d = r.json()
        tok = d.get("access_token") or ""
        if not tok:
            res["msg"] = "Token alına bilmədi"
            return res
        res["token"] = f"Bearer {tok}"
        res["uuid"] = str(d.get("partner_ext_id") or "")
        auth_headers = {"Authorization": res["token"], "User-Agent": headers["User-Agent"], "Accept": "application/json, text/plain, */*", "Origin": "https://umico.az"}
        if res["uuid"]:
            try:
                rc = s.get(f"https://umico.az/api/companies/{res['uuid']}", headers=auth_headers, timeout=10)
                if rc.status_code == 200 and rc.text.strip():
                    cd = rc.json()
                    sn = cd.get("marketing_name") or cd.get("name")
                    if isinstance(sn, dict): sn = sn.get("az") or sn.get("name")
                    if sn: res["store_name"] = str(sn)
            except Exception: pass
        for page_num in range(1, 6):
            op_payload = {"method": "GET", "url": f"/merchant-offers?page={page_num}&per_page=100"}
            b64 = base64.b64encode(json.dumps(op_payload, separators=(',', ':')).encode()).decode()
            body = ''.join(random.choices(string.ascii_letters + string.digits, k=5)) + b64
            ro = s.post("https://umico.az/api/op", data=body.encode(), headers={**auth_headers, "Content-Type": "text/plain;charset=UTF-8"}, timeout=15)
            if ro.status_code == 200 and ro.text.strip():
                try:
                    od = ro.json()
                    rows = od if isinstance(od, list) else od.get("data") or od.get("items") or []
                    if not rows: break
                    for it in rows:
                        if isinstance(it, dict) and it.get("id"):
                            prod = it.get("product") or it
                            res["items"].append({
                                "offer_id": str(it.get("id")), "product_id": str(prod.get("id") or it.get("product_id") or ""),
                                "name": prod.get("name") or it.get("name") or "Məhsul", "sub_category": (prod.get("category") or {}).get("name") or "",
                                "price": float(it.get("retail_price") or 0), "l": float(prod.get("length") or 15),
                                "w": float(prod.get("width") or 15), "h": float(prod.get("height") or 15), "kg": float(prod.get("weight") or 0.5)
                            })
                except Exception: break
            else: break
        res["ok"] = True
    except Exception as e:
        res["msg"] = str(e)
    return res
def fetch_all_orders(stores):
    all_orders = []
    for st in stores:
        if not st['merchant_uuid'] or st['merchant_uuid'] == 'auto': continue
        url = f"https://umico.az{st['merchant_uuid']}/orders?page=1&per_page=25&order_direction=desc&include_line_items=true"
        try:
            r = requests.get(url, headers={"Authorization": st['bearer_token'], "User-Agent": "Mozilla/5.0"}, timeout=10)
            if r.status_code == 200 and r.text.strip():
                for o in r.json().get("data", []):
                    items = o.get("line_items") or []
                    first = items[0] if items else {}
                    cust = o.get("customer") or {}
                    all_orders.append({
                        "store_id": st['id'], "store_name": st['name'], "id": o.get("id"), "number": o.get("number"),
                        "created_at": (o.get("created_at") or "")[:16].replace("T", " "),
                        "image": first.get("image_url", ""), "item_name": first.get("product_name", "Məhsul"),
                        "sku": first.get("sku", ""), "qty": sum(x.get("quantity", 1) for x in items),
                        "total": o.get("total_amount", 0), "pay_method": (o.get("payment_method") or {}).get("name", ""),
                        "pay_state": (o.get("payment_state") or {}).get("name", ""),
                        "customer": f"{cust.get('name', '')} {cust.get('surname', '')}".strip(),
                        "shipping": ((o.get("shipping") or {}).get("method") or {}).get("name", ""),
                        "state_code": (o.get("state") or {}).get("code", ""), "state_name": (o.get("state") or {}).get("name", "")
                    })
        except Exception: pass
    all_orders.sort(key=lambda x: str(x.get("created_at", "")), reverse=True)
    return all_orders

def parse_competitors(url, own_names, target_store=""):
    info = {"own_price": 0.0, "competitors": []}
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36", "Accept-Language": "az,en;q=0.9"}
    try:
        resp = requests.get(url, headers=headers, timeout=15)
        if resp.status_code != 200: return info
        html = resp.text
        nd = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
        raw = nd.group(1) if nd else html
        comps = []
        for m_obj in re.finditer(r'"retail_price"\s*:\s*([0-9.]+)|"price"\s*:\s*([0-9.]+)', raw):
            p_val = float(m_obj.group(1) or m_obj.group(2))
            if p_val <= 0.1: continue
            snip = raw[max(0, m_obj.start()-300):min(len(raw), m_obj.end()+300)]
            mn = re.search(r'"merchant_name"\s*:\s*"([^"]+)"|"merchant"\s*:\s*\{\s*"[^"]*"\s*:\s*[^,]+,\s*"name"\s*:\s*"([^"]+)"', snip)
            m_name = (mn.group(1) or mn.group(2)).strip() if mn else ""
            if m_name:
                if target_store and m_name.lower() == target_store.strip().lower(): info["own_price"] = p_val
                elif m_name.lower() not in [s.strip().lower() for s in own_names]: comps.append(p_val)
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
    is_admin_dom = "birbotadmin" in request.host.lower()
    if not u: flash("Login və ya şifrə yanlışdır!")
    elif is_admin_dom and u['role'] != 'admin': flash("Bu ünvan yalnız Admin üçündür!")
    elif not is_admin_dom and u['role'] == 'admin': flash("Admin girişi üçün birbotadmin.patrul.llc istifadə edin!")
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
    stores = conn.execute("SELECT * FROM stores_v2 WHERE user_id=?", (user['id'],)).fetchall()
    products = conn.execute("SELECT p.*, s.name as store_name FROM products_v2 p JOIN stores_v2 s ON p.store_id = s.id WHERE p.user_id=? ORDER BY p.id DESC", (user['id'],)).fetchall()
    clients = conn.execute("SELECT * FROM users WHERE role='client'").fetchall() if user['role'] == 'admin' else []
    cat_count = conn.execute("SELECT COUNT(*) as cnt FROM categories").fetchone()['cnt']
    conn.close()
    orders = fetch_all_orders(stores)
    return render_template("index.html", user=user, stores=stores, products=products, orders=orders, clients=clients, cat_count=cat_count, site_name=sn, admin_email=get_setting("admin_email"), smtp_pass=get_setting("smtp_pass"))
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

def save_synced_items(conn, uid, sid, items):
    for it in items:
        ex = conn.execute("SELECT id FROM products_v2 WHERE store_id=? AND offer_id=?", (sid, it["offer_id"])).fetchone()
        purl = f"https://birmarket.az{it['product_id']}" if it["product_id"] else "https://birmarket.az"
        kg = round(it["kg"] / 1000.0, 3) if it["kg"] > 50 else it["kg"]
        if not ex:
            conn.execute("INSERT INTO products_v2 (user_id, store_id, offer_id, product_url, name, sub_category, length_cm, width_cm, height_cm, weight_kg, current_price) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (uid, sid, it["offer_id"], purl, it["name"], it["sub_category"], it["l"], it["w"], it["h"], kg, it["price"]))

@app.route('/add-store', methods=['POST'])
def add_store():
    if 'user_id' not in session: return redirect(url_for('index'))
    lgn, pwd = request.form['bm_login'].strip(), request.form['bm_password'].strip()
    res = login_and_sync_birmarket(lgn, pwd)
    if not res["ok"]:
        flash(f"Xəta: {res['msg']}")
        return redirect(url_for('index'))
    conn = get_db()
    cur = conn.execute("INSERT INTO stores_v2 (user_id, name, bm_login, bm_password, merchant_uuid, bearer_token) VALUES (?, ?, ?, ?, ?, ?) RETURNING id",
        (session['user_id'], str(res["store_name"]), lgn, pwd, str(res["uuid"] or "auto"), str(res["token"])))
    sid = cur.fetchone()['id']
    save_synced_items(conn, session['user_id'], sid, res["items"])
    conn.commit(); conn.close()
    flash(f"Mağaza qoşuldu ({res['store_name']}) və {len(res['items'])} məhsul çəkildi!")
    return redirect(url_for('index'))

@app.route('/sync-store/<int:sid>')
def sync_store(sid):
    conn = get_db()
    st = conn.execute("SELECT * FROM stores_v2 WHERE id=?", (sid,)).fetchone()
    if st:
        res = login_and_sync_birmarket(st['bm_login'], st['bm_password'])
        if res["ok"]:
            conn.execute("UPDATE stores_v2 SET bearer_token=?, name=? WHERE id=?", (str(res["token"]), str(res["store_name"]), sid))
            save_synced_items(conn, st['user_id'], sid, res["items"])
            conn.commit()
            flash(f"Token yeniləndi və {len(res['items'])} məhsul sinxronlaşdırıldı!")
        else: flash(f"Yeniləmə xətası: {res['msg']}")
    conn.close()
    return redirect(url_for('index'))

@app.route('/delete-store/<int:sid>')
def delete_store(sid):
    conn = get_db(); conn.execute("DELETE FROM products_v2 WHERE store_id=?", (sid,)); conn.execute("DELETE FROM stores_v2 WHERE id=?", (sid,)); conn.commit(); conn.close()
    return redirect(url_for('index'))
@app.route('/order-label/<int:sid>/<oid>')
def order_label(sid, oid):
    conn = get_db()
    st = conn.execute("SELECT * FROM stores_v2 WHERE id=?", (sid,)).fetchone()
    conn.close()
    if not st: return "Mağaza tapılmadı", 404
    h = {"Authorization": st['bearer_token'], "User-Agent": "Mozilla/5.0"}
    rs = requests.get(f"https://umico.az{st['merchant_uuid']}/orders/{oid}/shipments", headers=h, timeout=10)
    if rs.status_code == 200 and rs.json().get("data"):
        sh_id = rs.json()["data"][0]["id"]
        rl = requests.get(f"https://umico.az{st['merchant_uuid']}/orders/{oid}/shipments/{sh_id}/labels", headers=h, timeout=15)
        if rl.status_code == 200:
            return Response(rl.content, mimetype="application/pdf", headers={"Content-Disposition": f"inline; filename=etiket_{oid[:8]}.pdf"})
    return "Etiket tapılmadı", 404

@app.route('/order-action/<int:sid>/<oid>/<act>')
def order_action(sid, oid, act):
    conn = get_db()
    st = conn.execute("SELECT * FROM stores_v2 WHERE id=?", (sid,)).fetchone()
    conn.close()
    if st:
        h = {"Authorization": st['bearer_token'], "Content-Type": "application/json", "Origin": "https://umico.az"}
        base = f"https://umico.az{st['merchant_uuid']}/orders/{oid}"
        if act == "confirm": requests.post(f"{base}/confirm", headers=h, timeout=10)
        elif act == "pack": requests.post(f"{base}/pack", headers=h, timeout=10)
        elif act == "cancel": requests.post(f"{base}/cancel", json={"reason_code": "OMS_NOT_AVAILABLE"}, headers=h, timeout=10)
        flash(f"Sifariş əməliyyatı icra olundu ({act})!")
    return redirect(url_for('index'))

@app.route('/update-product/<int:pid>', methods=['POST'])
def update_product(pid):
    conn = get_db()
    p = conn.execute("SELECT * FROM products_v2 WHERE id=?", (pid,)).fetchone()
    if p:
        cost = float(request.form.get('cost_price') or 0)
        mval = float(request.form.get('margin_val') or 0)
        mtype = request.form.get('margin_type', 'azn')
        crow = conn.execute("SELECT commission_pct FROM categories WHERE sub_category=?", (p['sub_category'],)).fetchone()
        cpct = crow['commission_pct'] if crow else 15.0
        min_p = calc_min_price(cost, mval, mtype, cpct, p['length_cm'], p['width_cm'], p['height_cm'], p['weight_kg'])
        conn.execute("UPDATE products_v2 SET cost_price=?, margin_val=?, margin_type=?, min_allowed_price=?, last_status=? WHERE id=?",
            (cost, mval, mtype, min_p, "Canlı izlənilir" if cost > 0 else "Maya daxil edin", pid))
        conn.commit()
    conn.close()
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

def execute_bot_cycle():
    try:
        check_subs(); conn = get_db()
        for u in conn.execute("SELECT * FROM users WHERE is_active=1").fetchall():
            uid = u['id']; ustores = conn.execute("SELECT * FROM stores_v2 WHERE user_id=?", (uid,)).fetchall()
            own = [s['name'] for s in ustores]; smap = {s['id']: s for s in ustores}
            for p in conn.execute("SELECT * FROM products_v2 WHERE user_id=? AND active=1 AND cost_price > 0", (uid,)).fetchall():
                st = smap.get(p['store_id'])
                if not st: continue
                info = parse_competitors(p['product_url'], own, st['name'])
                if not info["competitors"]: conn.execute("UPDATE products_v2 SET last_status=? WHERE id=?", ("Rəqib yoxdur", p['id'])); continue
                lcomp = info["competitors"][0]
                cp = info["own_price"] if info["own_price"] > 0 else p['current_price']
                tp = max(round(lcomp - 0.01, 2), p['min_allowed_price'])
                if abs(tp - cp) >= 0.01:
                    ok, msg = update_price_api(st['bearer_token'], p['offer_id'], tp)
                    if not ok and "401" in msg:
                        sync_r = login_and_sync_birmarket(st['bm_login'], st['bm_password'])
                        if sync_r["ok"]:
                            conn.execute("UPDATE stores_v2 SET bearer_token=? WHERE id=?", (sync_r["token"], st['id']))
                            ok, msg = update_price_api(sync_r["token"], p['offer_id'], tp)
                    if ok: conn.execute("UPDATE products_v2 SET current_price=?, competitor_price=?, last_status=? WHERE id=?", (tp, lcomp, f"Yeniləndi: {tp}₼", p['id']))
                    else: conn.execute("UPDATE products_v2 SET competitor_price=?, last_status=? WHERE id=?", (lcomp, f"Xəta: {msg}", p['id']))
                else: conn.execute("UPDATE products_v2 SET current_price=?, competitor_price=?, last_status=? WHERE id=?", (cp, lcomp, "1-ci yerdədir", p['id']))
        conn.commit(); conn.close()
    except Exception: pass

def live_worker():
    while True:
        execute_bot_cycle()
        time.sleep(18)

threading.Thread(target=live_worker, daemon=True).start()

@app.route('/run-bot')
def run_bot():
    execute_bot_cycle()
    return {"status": "live"}

if __name__ == '__main__':
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
