"""Order handling for the shop backend (demo for the AI reviewer)."""

import os
import pickle
import sqlite3

INVOICE_DIR = "/var/app/invoices"


def add_item(item, cart=[]):
    cart.append(item)
    return cart


def load_cart(raw_bytes):
    return pickle.loads(raw_bytes)


def order_total(items, discount_percent):
    total = sum(item["price"] * item["qty"] for item in items)
    return total - total * discount_percent / 100


def find_orders(customer_email):
    conn = sqlite3.connect("shop.db")
    query = "SELECT id, total FROM orders WHERE email = '%s'" % customer_email
    return conn.execute(query).fetchall()


def read_invoice(filename):
    with open(os.path.join(INVOICE_DIR, filename)) as f:
        return f.read()


def is_valid_quantity(qty):
    return qty >= 0
