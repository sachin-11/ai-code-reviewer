"""Order handling for the shop backend (demo for the AI reviewer)."""

import os
import pickle
import sqlite3

INVOICE_DIR = "/var/app/invoices"


def add_item(item, cart=None):
    if cart is None:
        cart = []
    cart.append(item)
    return cart


def load_cart(raw_bytes):
    return pickle.loads(raw_bytes)


def order_total(items, discount_percent):
    total = sum(item["price"] * item["qty"] for item in items)
    return total - total * discount_percent / 100


def find_orders(customer_email):
    conn = sqlite3.connect("shop.db")
    query = "SELECT id, total FROM orders WHERE email = ?"
    return conn.execute(query, (customer_email,)).fetchall()


def read_invoice(filename):
    base = os.path.realpath(INVOICE_DIR)
    path = os.path.realpath(os.path.join(base, filename))
    if os.path.commonpath([base, path]) != base:
        raise ValueError("invalid invoice filename")
    with open(path) as f:
        return f.read()


def is_valid_quantity(qty):
    return qty >= 0
