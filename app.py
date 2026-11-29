import os
import sqlite3
from flask import Flask, render_template_string, request, redirect, url_for

app = Flask(__name__)

def init_db():
    conn = sqlite3.connect('birbot.db')
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS products
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  name TEXT,
                  product_url TEXT,
                  min_price REAL,
                  max_price REAL,
                  current_price REAL,
                  competitor_price REAL,
                  active INTEGER DEFAULT 1)''')
    conn.commit()
    conn.close()

init_db()

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="az">
<head>
    <meta charset="UTF-8">
    <title>Birbot — Qiymət Tənzimləyici</title>
    <style>
        body { font-family: Arial, sans-serif; background: #0f172a; color: #f8fafc; margin: 0; padding: 20px; }
        .container { max-width: 1000px; margin: auto; }
        h1 { color: #38bdf8; }
        .card { background: #1e293b; padding: 20px; border-radius: 10px; margin-bottom: 20px; }
        input { padding: 10px; margin: 5px; border-radius: 5px; border: 1px solid #334155; background: #0f172a; color: white; }
        button { padding: 10px 15px; border: none; border-radius: 5px; background: #22c55e; color: white; cursor: pointer; font-weight: bold; }
        button:hover { background: #16a34a; }
        table { width: 100%; border-collapse: collapse; margin-top: 15px; }
        th, td { padding: 12px; text-align: left; border-bottom: 1px solid #334155; }
        th { color: #94a3b8; }
        .badge-active { background: #166534; color: #4ade80; padding: 4px 8px; border-radius: 4px; font-size: 12px; }
    </style>
</head>
<body>
<div class="container">
    <h1>⚡ Birbot — Avtomatik Qiymət İdarəetməsi</h1>
    
    <div class="card">
        <h3>Yeni Məhsul Əlavə Et</h3>
        <form method="POST" action="/add">
            <input type="text" name="name" placeholder="Məhsulun adı" required>
            <input type="text" name="product_url" placeholder="Birmarket məhsul ID / Link" required>
            <input type="number" step="0.01" name="min_price" placeholder="Alt limit (AZN)" required>
            <input type="number" step="0.01" name="max_price" placeholder="Üst limit (AZN)" required>
            <input type="number" step="0.01" name="current_price" placeholder="Hazırkı qiymət (AZN)" required>
            <button type="submit">+ Əlavə et</button>
        </form>
    </div>

    <div class="card">
        <div style="display:flex; justify-content:space-between; align-items:center;">
            <h3>İzlənilən Məhsullar</h3>
            <a href="/run-bot"><button style="background:#38bdf8; color:#0f172a;">🔄 Qiymətləri Yoxla</button></a>
        </div>
        <table>
            <tr>
                <th>Məhsul</th>
                <th>Alt Limit</th>
                <th>Üst Limit</th>
                <th>Sizin Qiymət</th>
                <th>Rəqib Qiyməti</th>
                <th>Status</th>
            </tr>
            {% for p in products %}
            <tr>
                <td>{{ p }}</td>
                <td>{{ p }} ₼</td>
                <td>{{ p }} ₼</td>
                <td><b>{{ p }} ₼</b></td>
                <td>{{ p }} ₼</td>
                <td><span class="badge-active">Aktiv</span></td>
            </tr>
            {% endfor %}
        </table>
    </div>
</div>
</body>
</html>
"""

@app.route('/')
def index():
    conn = sqlite3.connect('birbot.db')
    c = conn.cursor()
    c.execute("SELECT * FROM products")
    products = c.fetchall()
    conn.close()
    return render_template_string(HTML_TEMPLATE, products=products)

@app.route('/add', methods=['POST'])
def add_product():
    name = request.form['name']
    url = request.form['product_url']
    min_p = float(request.form['min_price'])
    max_p = float(request.form['max_price'])
    curr_p = float(request.form['current_price'])
    
    conn = sqlite3.connect('birbot.db')
    c = conn.cursor()
    c.execute("INSERT INTO products (name, product_url, min_price, max_price, current_price, competitor_price) VALUES (?, ?, ?, ?, ?, ?)",
              (name, url, min_p, max_p, curr_p, curr_p))
    conn.commit()
    conn.close()
    return redirect(url_for('index'))

@app.route('/run-bot')
def run_bot():
    conn = sqlite3.connect('birbot.db')
    c = conn.cursor()
    c.execute("SELECT * FROM products WHERE active=1")
    products = c.fetchall()
    
    for p in products:
        pid, name, url, min_p, max_p, curr_p, comp_p, active = p
        if comp_p < curr_p and (comp_p - 0.01) >= min_p:
            new_price = round(comp_p - 0.01, 2)
            c.execute("UPDATE products SET current_price=? WHERE id=?", (new_price, pid))
            
    conn.commit()
    conn.close()
    return redirect(url_for('index'))

if __name__ == '__main__':
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
