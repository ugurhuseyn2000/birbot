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
from bs4 import BeautifulSoup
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
    # Mağazalar cədvəli
    c.execute('''CREATE TABLE IF NOT EXISTS stores (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        merchant_uuid TEXT NOT NULL,
        bearer_token TEXT NOT NULL
    )''')
    # Kateqoriya komissiyaları cədvəli
    c.execute('''CREATE TABLE IF NOT EXISTS categories (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sub_category TEXT UNIQUE NOT NULL,
        commission_pct REAL NOT NULL
    )''')
    # Məhsullar cədvəli
    c.execute('''CREATE TABLE IF NOT EXISTS products (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        store_id INTEGER NOT NULL,
        offer_id TEXT NOT NULL,
        product_url TEXT NOT NULL,
        name TEXT NOT NULL,
        sub_category TEXT,
        cost_price REAL NOT NULL,
        min_profit REAL DEFAULT 0.0,
        length_cm REAL DEFAULT 10.0,
        width_cm REAL DEFAULT 10.0,
        height_cm REAL DEFAULT 10.0,
        weight_kg REAL DEFAULT 0.5,
        current_price REAL DEFAULT 0.0,
        min_allowed_price REAL DEFAULT 0.0,
        competitor_price REAL DEFAULT 0.0,
        last_status TEXT DEFAULT 'Gözləyir',
        active INTEGER DEFAULT 1,
        FOREIGN KEY(store_id) REFERENCES stores(id)
    )''')
    conn.commit()
    conn.close()

init_db()

# 1. Logistika Sinfinin Tapılması (1 Oktyabr 2026 qaydası)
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

# 2. Bütün Xərclər Nəzərə Alınmaqla Minimum Qırmızı Xətt (Alt Limit) Hesablanması
def calculate_min_allowed_price(cost_price, min_profit, comm_pct, l_cm, w_cm, h_cm, weight_kg):
    # Iterativ üsulla dəqiq satış qiymətini tapırıq ki, bütün komissiyalar çıxılandan sonra maya + mənfəət qalsın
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

# 3. Birmarket Səhifəsindən Rəqib Qiymətlərinin Çəkilməsi
def fetch_competitors_from_url(url, own_store_names):
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    try:
        resp = requests.get(url, headers=headers, timeout=12)
        if resp.status_code != 200:
            return []
        html = resp.text
        # Next.js / SSR JSON datasından satıcı qiymətlərini axtarırıq
        prices = []
        # HTML içindəki təklif qiymətlərini regex ilə çıxarırıq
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

# 4. Birmarket Satıcı Kabinetində Qiymətin Yenilənməsi (/api/op Base64)
def update_birmarket_price(bearer_token, offer_id, new_price):
    clean_offer_id = offer_id.split("_")[-1] if "_" in offer_id else offer_id
    payload_obj = {
        "method": "PATCH",
        "url": f"/merchant-offers/{clean_offer_id}",
        "data": {"retail_price": round(float(new_price), 2)}
    }
    json_str = json.dumps(payload_obj, separators=(',', ':'))
    b64_str = base64.b64encode(json_str.encode('utf-8')).decode('utf-8')
    prefix = ''.join(random.choices(string.ascii_letters + string.digits, k=5))
    final_body = f"{prefix}{b64_str}"

    token_val = bearer_token if bearer_token.startswith("Bearer ") else f"Bearer {bearer_token}"
    headers = {
        "Authorization": token_val,
        "Content-Type": "text/plain;charset=UTF-8",
        "Origin": "https://umico.az",
        "Referer": "https://umico.az/account/products/my",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    }
    try:
        r = requests.post("https://umico.az/api/op", data=final_body.encode('utf-8'), headers=headers, timeout=10)
        return r.status_code == 200, f"HTTP {r.status_code}"
    except Exception as e:
        return False, str(e)

HTML_PAGE = """
<!DOCTYPE html>
<html lang="az">
<head>
    <meta charset="UTF-8">
    <title>Birbot PRO — Multi-Mağaza Qiymət Robotu</title>
    <style>
        body { font-family: 'Segoe UI', Arial, sans-serif; background: #0b1120; color: #e2e8f0; margin: 0; padding: 20px; }
        .container { max-width: 1250px; margin: auto; }
        h1 { color: #38bdf8; margin-bottom: 5px; }
        .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; margin-bottom: 20px; }
        .card { background: #1e293b; padding: 20px; border-radius: 12px; border: 1px solid #334155; margin-bottom: 20px; }
        h3 { margin-top: 0; color: #f8fafc; border-bottom: 1px solid #334155; padding-bottom: 10px; }
        input, select { padding: 9px 12px; margin: 4px; border-radius: 6px; border: 1px solid #475569; background: #0f172a; color: #fff; font-size: 13px; }
        button { padding: 10px 16px; border: none; border-radius: 6px; background: #22c55e; color: #fff; cursor: pointer; font-weight: bold; font-size: 13px; }
        button:hover { background: #16a34a; }
        .btn-blue { background: #0284c7; }
        .btn-blue:hover { background: #0369a1; }
        .btn-red { background: #dc2626; padding: 5px 10px; font-size: 12px; }
        table { width: 100%; border-collapse: collapse; margin-top: 10px; font-size: 13px; }
        th, td { padding: 10px; text-align: left; border-bottom: 1px solid #334155; }
        th { color: #94a3b8; background: #0f172a; }
        .badge { padding: 4px 8px; border-radius: 4px; font-size: 11px; font-weight: bold; }
        .bg-green { background: #14532d; color: #4ade80; }
        .bg-yellow { background: #713f12; color: #facc15; }
        .alert { background: #0369a1; color: white; padding: 10px 15px; border-radius: 8px; margin-bottom: 15px; }
    </style>
</head>
<body>
<div class="container">
    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:15px;">
        <div>
            <h1>⚡ Birbot PRO — Avtomatik Qiymət Tənzimləyici</h1>
            <small style="color:#94a3b8;">Çox-Mağaza • Top-3 Strategiyası • Avtomatik Komissiya (min 0.12₼) + 1.5% + Logistika</small>
        </div>
        <a href="/run-bot"><button class="btn-blue" style="font-size:15px; padding:12px 20px;">🚀 İndi Bütün Qiymətləri Tənzimlə</button></a>
    </div>

    {% with messages = get_flashed_messages() %}
      {% if messages %}
        {% for msg in messages %}
          <div class="alert">{{ msg }}</div>
        {% endfor %}
      {% endif %}
    {% endwith %}

    <div class="grid">
        <!-- Mağaza Əlavə Et -->
        <div class="card">
            <h3>🏪 1. Mağaza Qoş (Limitsiz Mağaza)</h3>
            <form method="POST" action="/add-store">
                <input type="text" name="name" placeholder="Mağaza adı (Birmarket-də görünən)" required style="width:92%;">
                <input type="text" name="merchant_uuid" placeholder="Merchant UUID (məs: 07e8817f-...)" required style="width:92%;">
                <input type="text" name="bearer_token" placeholder="Authorization Bearer Token" required style="width:92%;">
                <button type="submit" style="margin-top:8px;">+ Mağazanı Əlavə Et</button>
            </form>
            <table>
                <tr><th>Mağaza</th><th>UUID</th><th>Əməliyyat</th></tr>
                {% for s in stores %}
                <tr>
                    <td><b>{{ s['name'] }}</b></td>
                    <td><small>{{ s['merchant_uuid'][:14] }}...</small></td>
                    <td><a href="/delete-store/{{ s['id'] }}"><button class="btn-red">Sil</button></a></td>
                </tr>
                {% endfor %}
            </table>
        </div>

        <!-- Komissiya Excel/CSV Yüklə -->
        <div class="card">
            <h3>📊 2. Komissiya Tariflərini Yüklə (Excel .xlsx / .csv)</h3>
            <p style="font-size:12px; color:#94a3b8;">Hər ay yenilənən Birmarket kateqoriya cədvəlini bura yükləyin. Yüklənmiş kateqoriya sayı: <b>{{ cat_count }}</b></p>
