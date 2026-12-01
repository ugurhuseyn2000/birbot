"""Birmarket order helpers.

The seller dashboard uses the same HTTP gateway as the existing product code:
GET requests are encoded through /api/q and mutations through /api/op.
"""
import base64
import json
import random
import string
import requests

BASE = "https://business.umico.az"


def _token(token):
    return token.replace("Bearer ", "", 1)


def _pad():
    return "".join(random.choices(string.ascii_letters + string.digits, k=3))


def _headers(token, referer="https://business.umico.az/account/orders"):
    return {
        "Authorization": _token(token),
        "User-Agent": "Mozilla/5.0",
        "Accept": "*/*",
        "Accept-Language": "az",
        "Content-Language": "az",
        "Content-Type": "application/json",
        "Referer": referer,
    }


def birmarket_get(session, token, path, query=None):
    raw = json.dumps({"prefix": "bbu/v1", "path": path,
                      "query": query or {}}, separators=(",", ":"))
    encoded = _pad() + base64.b64encode(raw.encode()).decode() + _pad()
    response = session.get(BASE + "/api/q", params={"t": encoded},
                           headers=_headers(token), timeout=25)
    if response.status_code != 200:
        raise RuntimeError(f"{path}: HTTP {response.status_code}")
    return response.json()


def birmarket_operation(session, token, method, path, body=None, query=None):
    raw = json.dumps({"method": method.lower(), "path": path,
                      "prefix": "bbu/v1", "query": query or {},
                      "body": body or {}}, separators=(",", ":"))
    encoded = (_pad() + base64.b64encode(raw.encode()).decode() + _pad()).encode()
    response = session.post(BASE + "/api/op", data=encoded,
                            headers={**_headers(token),
                                     "Content-Type": "text/plain;charset=UTF-8",
                                     "Origin": BASE}, timeout=25)
    if response.status_code not in (200, 201, 202, 204):
        detail = response.text[:200]
        raise RuntimeError(f"HTTP {response.status_code}: {detail}")
    return response.json() if response.text.strip() else {"status": "ok"}


def get_orders(token, page=1, per_page=50, state=None):
    """Returns the orders visible to the current seller token."""
    session = requests.Session()
    query = {"page": page, "per_page": per_page,
             "q[s]": "created_at desc"}
    if state:
        query["q[state_eq]"] = state
    return birmarket_get(session, token, "/orders", query)


def order_action(token, order_id, action, payload=None):
    """Run an action discovered by the seller UI for one order.

    Keeping the path/action explicit prevents accidental changes to unrelated
    resources. Supported actions can be extended when the browser request is
    supplied (confirm, assemble, cancel, hand-over, etc.).
    """
    allowed = {"confirm", "assemble", "cancel", "handover", "pack", "return"}
    if action not in allowed:
        raise ValueError("unsupported order action")
    session = requests.Session()
    return birmarket_operation(session, token, "post",
                                f"/orders/{order_id}/{action}", payload)
