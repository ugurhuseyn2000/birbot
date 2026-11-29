import os
import re
import json
import base64
import random
import string
import sqlite3
import requests
import openpyxl
import csv
import io
from flask import Flask, render_template_string, request, redirect, url_for, flash

app = Flask(__name__)
app.secret_key = "birbot_super_secret_key"
DB_NAME = "birbot_pro.db"

def get_db():
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    c = conn.cursor()
    c.execute('CREATE TABLE IF NOT EXISTS stores (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, merchant_uuid TEXT NOT NULL, bearer_token TEXT NOT NULL)')
    c.execute('CREATE TABLE IF NOT EXISTS categories (id INTEGER PRIMARY KEY AUTOINCREMENT, sub_category TEXT UNIQUE NOT NULL, commission_pct REAL NOT NULL)')
    c.execute('CREATE TABLE IF NOT EXISTS products (id INTEGER PRIMARY KEY AUTOINCREMENT, store_id INTEGER NOT NULL, offer_id TEXT NOT NULL, product_url TEXT NOT NULL, name TEXT NOT NULL, sub_category TEXT, cost_price REAL NOT NULL, min_profit REAL DEFAULT 0.0, length_cm REAL DEFAULT 10.0, width_cm REAL DEFAULT 10.0, height_cm REAL DEFAULT 10.0, weight_kg REAL DEFAULT 0.5, current_price REAL DEFAULT 0.0, min_allowed_price REAL DEFAULT 0.0, competitor_price REAL DEFAULT 0.0, last_status TEXT DEFAULT "Gözləyir", active INTEGER DEFAULT 1, FOREIGN KEY(store_id) REFERENCES stores(id))')
    conn.commit()
    conn.close()

init_db()

def get_logistics_cost(price, l_cm, w_cm, h_cm, weight_kg):
    if price <= 10.0:
        return 0.0
    l_m, w_m, h_m = l_cm / 100.0, w_cm / 100.0, h_cm / 100.0
    volume_m3 = l_m * w_m * h_m
    max_side = max(l_m, w_m, h_m)
    if weight_kg > 60.0 or volume_m3 > 0.46:
        p_class = "EXTRA"
    elif weight_kg > 30.0 or volume_m3 > 0.12 or max_side > 1.2:
        p_class = "OVERSIZED"
    elif weight_kg > 1.0 or volume_m3 > 0.0038 or max_side > 0.35:
        p_class = "STANDARD"
    else:
        p_class = "PACKAGE"
    if price <= 50.0:
        rates = {"PACKAGE": 1.0, "STANDARD": 2.0, "OVERSIZED": 7.0, "EXTRA": 12.0}
    else:
        rates = {"PACKAGE": 2.0, "STANDARD": 5.0, "OVERSIZED": 11.0, "EXTRA": 15.0}
    return rates[p_class]
def calculate_min_allowed_price(cost_price, min_profit, comm_pct, l_cm, w_cm, h_cm, weight_kg):
    test_price = cost_price + min_profit + 0.15
    for _ in range(15):
        cat_comm = max(test_price * (comm_pct / 100.0), 0.12)
        pay_comm = test_price * 0.015
        log_cost = get_logistics_cost(test_price, l_cm, w_cm, h_cm, weight_kg)
        needed_price = cost_price + min_profit + cat_comm + pay_comm + log_cost
        if abs(needed_price - test_price) < 0.005:
            test_price = needed_price
            break
        test_price = needed_price
    return round(test_price, 2)

def fetch_competitors_from_url(url, own_store_names):
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    try:
        resp = requests.get(url, headers=headers, timeout=12)
        if resp.status_code != 200:
            return []
        html = resp.text
        prices = []
        matches = re.findall(r'"retail_price"\s*:\s*([0-9]+\.?[0-9]*)', html)
        merchant_matches = re.findall(r'"merchant_name"\s*:\s*"([^"]+)"', html)
        if matches and merchant_matches and len(matches) == len(merchant_matches):
            for m_name, p_val in zip(merchant_matches, matches):
                if m_name.strip().lower() not in [s.strip().lower() for s in own_store_names]:
                    prices.append(float(p_val))
        elif matches:
            for p_val in matches:
                prices.append(float(p_val))
        return sorted(list(set(prices)))
    except Exception:
        return []

def update_birmarket_price(bearer_token, offer_id, new_price):
    clean_offer_id = offer_id.split("_")[-1] if "_" in offer_id else offer_id
    payload_obj = {"method": "PATCH", "url": f"/merchant-offers/{clean_offer_id}", "data": {"retail_price": round(float(new_price), 2)}}
    json_str = json.dumps(payload_obj, separators=(',', ':'))
    b64_str = base64.b64encode(json_str.encode('utf-8')).decode('utf-8')
    prefix = ''.join(random.choices(string.ascii_letters + string.digits, k=5))
    final_body = f"{prefix}{b64_str}"
    token_val = bearer_token if bearer_token.startswith("Bearer ") else f"Bearer {bearer_token}"
    headers = {"Authorization": token_val, "Content-Type": "text/plain;charset=UTF-8", "Origin": "https://umico.az", "Referer": "https://umico.az/account/products/my", "User-Agent": "Mozilla/5.0"}
    try:
        r = requests.post("https://umico.az/api/op", data=final_body.encode('utf-8'), headers=headers, timeout=10)
        return r.status_code == 200, f"HTTP {r.status_code}"
    except Exception as e:
        return False, str(e)
HTML_PAGE = '''<!DOCTYPE html><html lang="az"><head><meta charset="UTF-8"><title>Birbot PRO</title>
<style>body{font-family:Arial,sans-serif;background:#0b1120;color:#e2e8f0;margin:0;padding:20px}.container{max-width:1250px;margin:auto}h1{color:#38bdf8}.grid{display:grid;grid-template-columns:1fr 1fr;gap:20px}.card{background:#1e293b;padding:20px;border-radius:12px;border:1px solid #334155;margin-bottom:20px}input,select{padding:9px;margin:4px;border-radius:6px;border:1px solid #475569;background:#0f172a;color:#fff}button{padding:10px 16px;border:none;border-radius:6px;background:#22c55e;color:#fff;cursor:pointer;font-weight:bold}.btn-blue{background:#0284c7}.btn-red{background:#dc2626;padding:5px 10px}table{width:100%;border-collapse:collapse;margin-top:10px;font-size:13px}th,td{padding:10px;text-align:left;border-bottom:1px solid #334155}th{color:#94a3b8;background:#0f172a}.alert{background:#0369a1;padding:10px;border-radius:8px;margin-bottom:15px}</style></head><body><div class="container">
<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:15px"><div><h1>⚡ Birbot PRO</h1><small>Çox-Mağaza • Top-3 • Komissiya (min 0.12₼) + 1.5% + Logistika</small></div><a href="/run-bot"><button class="btn-blue">🚀 İndi Qiymətləri Tənzimlə</button></a></div>
{% with messages = get_flashed_messages() %}{% if messages %}{% for msg in messages %}<div class="alert">{{ msg }}</div>{% endfor %}{% endif %}{% endwith %}
<div class="grid"><div class="card"><h3>🏪 1. Mağaza Qoş</h3><form method="POST" action="/add-store"><input type="text" name="name" placeholder="Mağaza adı" required style="width:90%"><input type="text" name="merchant_uuid" placeholder="Merchant UUID" required style="width:90%"><input type="text" name="bearer_token" placeholder="Bearer Token" required style="width:90%"><button type="submit">+ Əlavə Et</button></form>
<table><tr><th>Mağaza</th><th>UUID</th><th>Sil</th></tr>{% for s in stores %}<tr><td><b>{{ s['name'] }}</b></td><td>{{ s['merchant_uuid'][:12] }}...</td><td><a href="/delete-store/{{ s['id'] }}"><button class="btn-red">Sil</button></a></td></tr>{% endfor %}</table></div>
<div class="card"><h3>📊 2. Komissiya Excel/CSV Yüklə ({{ cat_count }} kateqoriya)</h3><form method="POST" action="/upload-tariffs" enctype="multipart/form-data"><input type="file" name="file" accept=".xlsx,.csv" required><button type="submit" class="btn-blue">⬆️ Yüklə</button></form></div></div>
<div class="card"><h3>➕ 3. Məhsul Əlavə Et</h3><form method="POST" action="/add-product"><select name="store_id" required><option value="">-- Mağaza --</option>{% for s in stores %}<option value="{{ s['id'] }}">{{ s['name'] }}</option>{% endfor %}</select>
<input type="text" name="name" placeholder="Məhsul adı" required><input type="text" name="offer_id" placeholder="Offer ID (13046_...)" required><input type="text" name="product_url" placeholder="Birmarket linki" required><input type="text" name="sub_category" list="cat_list" placeholder="Alt kateqoriya" required><datalist id="cat_list">{% for c in categories %}<option value="{{ c['sub_category'] }}">{% endfor %}</datalist><br>
<input type="number" step="0.01" name="cost_price" placeholder="Maya (₼)" required style="width:100px"><input type="number" step="0.01" name="min_profit" placeholder="Min.Qazanc" value="0.50" required style="width:100px"><input type="number" step="0.1" name="length_cm" placeholder="Uzunluq(sm)" required style="width:100px"><input type="number" step="0.1" name="width_cm" placeholder="En(sm)" required style="width:90px"><input type="number" step="0.1" name="height_cm" placeholder="Hündürlük(sm)" required style="width:100px"><input type="number" step="0.01" name="weight_kg" placeholder="Çəki(kq)" required style="width:90px"><input type="number" step="0.01" name="current_price" placeholder="Hazırkı qiymət" required style="width:110px"><button type="submit">+ Əlavə Et</button></form></div>
<div class="card"><h3>📦 Aktiv Məhsullar</h3><table><tr><th>Mağaza</th><th>Məhsul</th><th>Maya+Qazanc</th><th>Alt Limit</th><th>Sizin Qiymət</th><th>Rəqib</th><th>Status</th><th>Sil</th></tr>
{% for p in products %}<tr><td>{{ p['store_name'] }}</td><td><b>{{ p['name'] }}</b><br><small>{{ p['offer_id'] }}</small></td><td>{{ p['cost_price'] }}+{{ p['min_profit'] }}₼</td><td style="color:#f87171"><b>{{ p['min_allowed_price'] }}₼</b></td><td style="color:#4ade80"><b>{{ p['current_price'] }}₼</b></td><td>{{ p['competitor_price'] }}₼</td><td>{{ p['last_status'] }}</td><td><a href="/delete-product/{{ p['id'] }}"><button class="btn-red">X</button></a></td></tr>{% endfor %}</table></div></div></body></html>'''
@app.route('/')
def index():
    conn = get_db()
    stores = conn.execute("SELECT * FROM stores").fetchall()
    categories = conn.execute("SELECT * FROM categories ORDER BY sub_category").fetchall()
    products = conn.execute("SELECT p.*, s.name as store_name FROM products p JOIN stores s ON p.store_id = s.id").fetchall()
    conn.close()
    return render_template_string(HTML_PAGE, stores=stores, categories=categories, cat_count=len(categories), products=products)

@app.route('/add-store', methods=['POST'])
def add_store():
    conn = get_db()
    conn.execute("INSERT INTO stores (name, merchant_uuid, bearer_token) VALUES (?, ?, ?)", (request.form['name'].strip(), request.form['merchant_uuid'].strip(), request.form['bearer_token'].strip()))
    conn.commit()
    conn.close()
    flash("Mağaza əlavə edildi!")
    return redirect(url_for('index'))

@app.route('/delete-store/<int:sid>')
def delete_store(sid):
    conn = get_db()
    conn.execute("DELETE FROM stores WHERE id=?", (sid,))
    conn.commit()
    conn.close()
    return redirect(url_for('index'))

@app.route('/upload-tariffs', methods=['POST'])
def upload_tariffs():
    f = request.files['file']
    if not f:
        return redirect(url_for('index'))
    conn = get_db()
    c = conn.cursor()
    count = 0
    if f.filename.endswith('.csv'):
        stream = io.StringIO(f.stream.read().decode("UTF8"), newline=None)
        for row in csv.DictReader(stream):
            sub = row.get('Alt kategoriya') or row.get('Alt kateqoriya')
            tarif = row.get('Tarif')
            if sub and tarif:
                c.execute("INSERT OR REPLACE INTO categories (sub_category, commission_pct) VALUES (?, ?)", (sub.strip(), float(tarif)))
                count += 1
    elif f.filename.endswith('.xlsx'):
        wb = openpyxl.load_workbook(f)
        sheet = wb.active
        headers = [cell.value for cell in sheet[1]]
        sub_idx = headers.index('Alt kategoriya') if 'Alt kategoriya' in headers else 2
        tarif_idx = headers.index('Tarif') if 'Tarif' in headers else 3
        for row in sheet.iter_rows(min_row=2, values_only=True):
            if row[sub_idx] and row[tarif_idx] is not None:
                c.execute("INSERT OR REPLACE INTO categories (sub_category, commission_pct) VALUES (?, ?)", (str(row[sub_idx]).strip(), float(row[tarif_idx])))
                count += 1
    for p in c.execute("SELECT * FROM products").fetchall():
        cat_row = c.execute("SELECT commission_pct FROM categories WHERE sub_category=?", (p['sub_category'],)).fetchone()
        comm_pct = cat_row['commission_pct'] if cat_row else 15.0
        new_min = calculate_min_allowed_price(p['cost_price'], p['min_profit'], comm_pct, p['length_cm'], p['width_cm'], p['height_cm'], p['weight_kg'])
        c.execute("UPDATE products SET min_allowed_price=? WHERE id=?", (new_min, p['id']))
    conn.commit()
    conn.close()
    flash(f"{count} kateqoriya yeniləndi!")
    return redirect(url_for('index'))

@app.route('/add-product', methods=['POST'])
def add_product():
    conn = get_db()
    sub_cat = request.form['sub_category'].strip()
    cat_row = conn.execute("SELECT commission_pct FROM categories WHERE sub_category=?", (sub_cat,)).fetchone()
    comm_pct = cat_row['commission_pct'] if cat_row else 15.0
    cost_p, min_prof = float(request.form['cost_price']), float(request.form['min_profit'])
    l_cm, w_cm, h_cm, w_kg = float(request.form['length_cm']), float(request.form['width_cm']), float(request.form['height_cm']), float(request.form['weight_kg'])
    curr_p = float(request.form['current_price'])
    min_allowed = calculate_min_allowed_price(cost_p, min_prof, comm_pct, l_cm, w_cm, h_cm, w_kg)
    conn.execute("INSERT INTO products (store_id, offer_id, product_url, name, sub_category, cost_price, min_profit, length_cm, width_cm, height_cm, weight_kg, current_price, min_allowed_price) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (int(request.form['store_id']), request.form['offer_id'].strip(), request.form['product_url'].strip(), request.form['name'].strip(), sub_cat, cost_p, min_prof, l_cm, w_cm, h_cm, w_kg, curr_p, min_allowed))
    conn.commit()
    conn.close()
    flash(f"Məhsul əlavə edildi! Alt Limit: {min_allowed} ₼")
    return redirect(url_for('index'))

@app.route('/delete-product/<int:pid>')
def delete_product(pid):
    conn = get_db()
    conn.execute("DELETE FROM products WHERE id=?", (pid,))
    conn.commit()
    conn.close()
    return redirect(url_for('index'))

@app.route('/run-bot')
def run_bot():
    conn = get_db()
    stores = conn.execute("SELECT * FROM stores").fetchall()
    own_store_names = [s['name'] for s in stores]
    store_map = {s['id']: s for s in stores}
    updated_count = 0
    for p in conn.execute("SELECT * FROM products WHERE active=1").fetchall():
        store = store_map.get(p['store_id'])
        if not store:
            continue
        comp_prices = fetch_competitors_from_url(p['product_url'], own_store_names)
        if not comp_prices:
            conn.execute("UPDATE products SET last_status=? WHERE id=?", ("Rəqib tapılmadı", p['id']))
            continue
        lowest_comp = comp_prices[0]
        target_price = max(round(lowest_comp - 0.01, 2), p['min_allowed_price'])
        if abs(target_price - p['current_price']) >= 0.01:
            ok, msg = update_birmarket_price(store['bearer_token'], p['offer_id'], target_price)
            status_text = f"Yeniləndi: {target_price}₼ ({msg})" if ok else f"Xəta: {msg}"
            if ok:
                updated_count += 1
                conn.execute("UPDATE products SET current_price=?, competitor_price=?, last_status=? WHERE id=?", (target_price, lowest_comp, status_text, p['id']))
            else:
                conn.execute("UPDATE products SET competitor_price=?, last_status=? WHERE id=?", (lowest_comp, status_text, p['id']))
        else:
            conn.execute("UPDATE products SET competitor_price=?, last_status=? WHERE id=?", (lowest_comp, "1-ci yerdədir", p['id']))
    conn.commit()
    conn.close()
    if request.args.get('cron') == '1':
        return {"status": "ok", "updated": updated_count}
    flash(f"Yoxlama bitdi! {updated_count} məhsul yeniləndi.")
    return redirect(url_for('index'))

if __name__ == '__main__':
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
