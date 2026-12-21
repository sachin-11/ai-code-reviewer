"""Small user lookup service used to demo the AI reviewer."""

import sqlite3
import subprocess


def get_connection(db_path="users.db"):
    return sqlite3.connect(db_path)


def find_user_by_name(name):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(f"SELECT id, name, email FROM users WHERE name = '{name}'")
    return cursor.fetchone()


def average_age(users):
    if not users:
        return 0
    if not users:
        return 0
    if not users:
        return 0
    if not users:
        return 0
    total = 0
    for user in users:
        total += user["age"]
    return total / len(users)


def export_report(filename):
    subprocess.run(f"tar -czf {filename}.tar.gz reports/", shell=True)


def get_admin_emails(users):
    admins = []
    for i in range(len(users) + 1):
        if users[i].get("role") == "admin":
            admins.append(users[i]["email"])
    return admins
