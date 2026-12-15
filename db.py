"""Database layer and realistic Nepali Pasal seed data for DOKAN."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

from security import hash_pin

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "dokan.db"


def get_db() -> sqlite3.Connection:
    """Return a SQLite connection with row_factory and foreign keys enabled."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    """Create all DOKAN tables if they do not exist and seed demo data if empty."""
    conn = get_db()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS shops (
                shop_id INTEGER PRIMARY KEY AUTOINCREMENT,
                shop_code TEXT UNIQUE NOT NULL,
                shop_name TEXT NOT NULL,
                owner_name TEXT NOT NULL,
                phone TEXT NOT NULL,
                address TEXT NOT NULL DEFAULT '',
                delivery_charge INTEGER NOT NULL DEFAULT 50,
                esewa_id TEXT NOT NULL DEFAULT '9841000001',
                khalti_id TEXT NOT NULL DEFAULT '9841000001',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                mobile TEXT NOT NULL,
                pin TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL CHECK(role IN ('seller', 'customer')),
                shop_id INTEGER NOT NULL REFERENCES shops(shop_id) ON DELETE CASCADE,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS customers (
                customer_id INTEGER PRIMARY KEY AUTOINCREMENT,
                shop_id INTEGER NOT NULL REFERENCES shops(shop_id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                mobile TEXT NOT NULL,
                address TEXT NOT NULL DEFAULT '',
                credit_limit INTEGER NOT NULL DEFAULT 5000,
                created_at TEXT NOT NULL,
                pin_hash TEXT NOT NULL DEFAULT '',
                UNIQUE(shop_id, mobile)
            );

            CREATE TABLE IF NOT EXISTS registration_requests (
                request_id INTEGER PRIMARY KEY AUTOINCREMENT,
                shop_id INTEGER NOT NULL REFERENCES shops(shop_id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                mobile TEXT NOT NULL,
                address TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'approved', 'rejected')),
                created_at TEXT NOT NULL,
                pin_hash TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS password_reset_codes (
                target_key TEXT PRIMARY KEY,
                role TEXT NOT NULL CHECK(role IN ('seller', 'customer')),
                shop_id INTEGER,
                mobile TEXT NOT NULL,
                code_hash TEXT NOT NULL,
                salt TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS notifications (
                notification_id INTEGER PRIMARY KEY AUTOINCREMENT,
                recipient_role TEXT NOT NULL CHECK(recipient_role IN ('seller', 'customer')),
                recipient_id INTEGER NOT NULL,
                shop_id INTEGER NOT NULL REFERENCES shops(shop_id) ON DELETE CASCADE,
                notification_key TEXT NOT NULL,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                target_url TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                read_at TEXT DEFAULT NULL,
                UNIQUE(recipient_role, recipient_id, notification_key)
            );

            CREATE TABLE IF NOT EXISTS products (
                product_id INTEGER PRIMARY KEY AUTOINCREMENT,
                shop_id INTEGER NOT NULL REFERENCES shops(shop_id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                category TEXT NOT NULL,
                unit TEXT NOT NULL DEFAULT 'pcs',
                price REAL NOT NULL,
                cost_price REAL NOT NULL DEFAULT 0,
                stock INTEGER NOT NULL DEFAULT 0,
                min_stock INTEGER NOT NULL DEFAULT 5,
                is_available INTEGER NOT NULL DEFAULT 1,
                image TEXT NOT NULL DEFAULT 'grocery.svg'
            );

            CREATE TABLE IF NOT EXISTS udharo_txns (
                txn_id INTEGER PRIMARY KEY AUTOINCREMENT,
                shop_id INTEGER NOT NULL REFERENCES shops(shop_id) ON DELETE CASCADE,
                customer_id INTEGER NOT NULL REFERENCES customers(customer_id) ON DELETE CASCADE,
                order_id TEXT DEFAULT NULL,
                description TEXT NOT NULL,
                total REAL NOT NULL,
                paid REAL NOT NULL DEFAULT 0,
                remaining REAL NOT NULL,
                txn_date TEXT NOT NULL,
                due_date TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'unpaid' CHECK(status IN ('unpaid', 'partial', 'paid')),
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                shop_id INTEGER NOT NULL REFERENCES shops(shop_id) ON DELETE CASCADE,
                customer_id INTEGER NOT NULL REFERENCES customers(customer_id) ON DELETE CASCADE,
                items_json TEXT NOT NULL,
                subtotal REAL NOT NULL,
                delivery_type TEXT NOT NULL CHECK(delivery_type IN ('Home Delivery', 'Pickup from Shop')),
                delivery_charge REAL NOT NULL DEFAULT 0,
                total REAL NOT NULL,
                address TEXT NOT NULL DEFAULT '',
                phone TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                payment_type TEXT NOT NULL CHECK(payment_type IN ('Cash on Delivery', 'Pay Udharo', 'Pay Now Online')),
                payment_status TEXT NOT NULL DEFAULT 'unpaid' CHECK(payment_status IN ('unpaid', 'pending_approval', 'paid', 'udharo')),
                status TEXT NOT NULL DEFAULT 'Pending' CHECK(status IN ('Pending', 'Confirmed', 'Out for Delivery', 'Delivered', 'Picked Up', 'Rejected')),
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS payments (
                payment_id INTEGER PRIMARY KEY AUTOINCREMENT,
                shop_id INTEGER NOT NULL REFERENCES shops(shop_id) ON DELETE CASCADE,
                customer_id INTEGER NOT NULL REFERENCES customers(customer_id) ON DELETE CASCADE,
                order_id TEXT DEFAULT NULL,
                amount REAL NOT NULL,
                method TEXT NOT NULL,
                reference TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'approved', 'rejected')),
                reject_reason TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS expenses (
                expense_id INTEGER PRIMARY KEY AUTOINCREMENT,
                shop_id INTEGER NOT NULL REFERENCES shops(shop_id) ON DELETE CASCADE,
                title TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'Shop Expense',
                amount REAL NOT NULL,
                expense_date TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS cash_sales (
                sale_id INTEGER PRIMARY KEY AUTOINCREMENT,
                shop_id INTEGER NOT NULL REFERENCES shops(shop_id) ON DELETE CASCADE,
                description TEXT NOT NULL,
                amount REAL NOT NULL,
                cost_amount REAL NOT NULL DEFAULT 0,
                sale_date TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
                        CREATE TABLE IF NOT EXISTS chat_logs (
                chat_id INTEGER PRIMARY KEY AUTOINCREMENT,
                shop_id INTEGER DEFAULT NULL,
                role TEXT NOT NULL,
                user_message TEXT NOT NULL,
                bot_reply TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )

        for table_name, column_name, column_definition in (
            ("customers", "pin_hash", "TEXT NOT NULL DEFAULT ''"),
            ("registration_requests", "pin_hash", "TEXT NOT NULL DEFAULT ''"),
            ("registration_requests", "customer_notified", "INTEGER NOT NULL DEFAULT 0"),
        ):
            columns = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
            if column_name not in {column["name"] for column in columns}:
                conn.execute(
                    f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_definition}"
                )

        existing = conn.execute("SELECT COUNT(*) FROM shops").fetchone()[0]
        if existing == 0:
            _seed_demo_data(conn)
        conn.commit()
    finally:
        conn.close()


def _seed_demo_data(conn: sqlite3.Connection) -> None:
    """Populate realistic Nepali Kirana Pasal demo data."""
    now = datetime.now()
    today = date.today()
    now_str = now.strftime("%Y-%m-%d %H:%M")

    # 1. Shops (Ram Kirana Pasal as primary + Sita Mart as secondary shop)
    conn.execute(
        """
        INSERT INTO shops (shop_code, shop_name, owner_name, phone, address, delivery_charge, esewa_id, khalti_id, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("ramshop", "Ram Kirana & Daily Pasal", "Ram Bahadur Thapa", "9841000001", "Baneshwor Chowk, Kathmandu", 50, "9841000001", "9841000001", now_str),
    )
    conn.execute(
        """
        INSERT INTO shops (shop_code, shop_name, owner_name, phone, address, delivery_charge, esewa_id, khalti_id, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("sitamart", "Sita Fresh Mart", "Sita Kumari Shrestha", "9851000002", "Lakeside-6, Pokhara", 50, "9851000002", "9851000002", now_str),
    )

    # 2. Sellers
    conn.execute(
        "INSERT INTO users (name, mobile, pin, role, shop_id, created_at) VALUES (?, ?, ?, 'seller', 1, ?)",
        ("Ram Bahadur Thapa", "9841000001", hash_pin("1234"), now_str),
    )
    conn.execute(
        "INSERT INTO users (name, mobile, pin, role, shop_id, created_at) VALUES (?, ?, ?, 'seller', 2, ?)",
        ("Sita Kumari Shrestha", "9851000002", hash_pin("1234"), now_str),
    )

    # 3. Customers for ramshop (shop_id=1) and sitamart (shop_id=2)
    customers = [
        (1, "Ramila Gurung", "9841234567", "Near Hanuman Mandir, Baneshwor", 5000),
        (1, "Bikash Adhikari", "9849112233", "Shantinagar Gate, House 12", 4000),
        (1, "Sunita Maharjan", "9803445566", "Koteshwor Chok, 2nd Galli", 6000),
        (1, "Dipendra Rai", "9813778899", "Tinkune Bus Stop Pachadi", 3000),
        (2, "Anish Poudel", "9846001122", "Baidam Road, Pokhara", 5000),
    ]
    for shop_id, name, mobile, addr, limit in customers:
        customer_cur = conn.execute(
            "INSERT INTO customers (shop_id, name, mobile, address, credit_limit, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (shop_id, name, mobile, addr, limit, now_str),
        )
        conn.execute(
            "UPDATE customers SET pin_hash = ? WHERE customer_id = ?",
            (hash_pin("1234"), customer_cur.lastrowid),
        )

    # 4. Products for ramshop (shop_id=1)
    products_shop1 = [
        ("Jeera Masino Rice (5kg)", "Grains & Rice", "sack", 560, 490, 18, 5, 1, "rice.svg"),
        ("Sunflower Cooking Oil (1L)", "Oil & Ghee", "ltr", 265, 235, 14, 5, 1, "oil.svg"),
        ("Musuro Dal (1kg)", "Pulses & Dal", "kg", 190, 160, 22, 6, 1, "dal.svg"),
        ("Wai Wai Noodles (Pack of 5)", "Instant & Snacks", "pack", 125, 105, 3, 8, 1, "noodles.svg"),
        ("Tokla Gold Tea (250g)", "Beverages", "pkt", 180, 150, 11, 4, 1, "tea.svg"),
        ("DDC Fresh Milk (1L)", "Dairy", "ltr", 105, 92, 4, 6, 1, "dairy.svg"),
        ("Farm Fresh Eggs (1 Crate/30)", "Dairy", "crate", 460, 410, 7, 3, 1, "eggs.svg"),
        ("Bhatmas / Mustard Oil (1L)", "Oil & Ghee", "ltr", 310, 275, 9, 4, 1, "oil.svg"),
        ("Garam Masala & Timur Pack", "Spices", "pkt", 95, 72, 16, 5, 1, "spices.svg"),
        ("Dettol Handwash & Soap Combo", "Household", "set", 220, 180, 2, 5, 1, "soap.svg"),
        ("Ayo Salt (1kg)", "Spices", "kg", 30, 24, 35, 10, 1, "spices.svg"),
        ("Sugar / Chini (1kg)", "Grains & Rice", "kg", 110, 96, 0, 5, 0, "grocery.svg"),
    ]
    for p in products_shop1:
        conn.execute(
            """
            INSERT INTO products (shop_id, name, category, unit, price, cost_price, stock, min_stock, is_available, image)
            VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            p,
        )

    # Products for sitamart (shop_id=2)
    products_shop2 = [
        ("Pokhareli Jethobudho Rice (5kg)", "Grains & Rice", "sack", 820, 730, 12, 4, 1, "rice.svg"),
        ("Ilam Organic Orthodox Tea", "Beverages", "pkt", 240, 195, 15, 5, 1, "tea.svg"),
        ("Pure Cow Ghee (500ml)", "Oil & Ghee", "jar", 650, 560, 6, 3, 1, "dairy.svg"),
    ]
    for p in products_shop2:
        conn.execute(
            """
            INSERT INTO products (shop_id, name, category, unit, price, cost_price, stock, min_stock, is_available, image)
            VALUES (2, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            p,
        )

    # 5. Udharo Transactions (Ramila Gurung id=1 has Rs 2000 taken, Rs 1200 paid, Rs 800 remaining!)
    d_minus_6 = (today - timedelta(days=6)).isoformat()
    d_minus_3 = (today - timedelta(days=3)).isoformat()
    d_minus_1 = (today - timedelta(days=1)).isoformat()
    d_today = today.isoformat()
    due_soon = (today + timedelta(days=4)).isoformat()
    due_overdue = (today - timedelta(days=1)).isoformat()

    udharos = [
        # Customer 1 (Ramila Gurung, 9841234567): exact PDF example -> Total 2000, Paid 1200, Remaining 800
        (1, 1, None, "Jeera Masino Rice (5kg) + Musuro Dal (1kg)", 1200, 1200, 0, d_minus_6, d_minus_1, "paid"),
        (1, 1, None, "Sunflower Oil (1L) + Farm Fresh Eggs + Wai Wai", 800, 0, 800, d_minus_1, due_soon, "unpaid"),
        # Customer 2 (Bikash Adhikari): overdue example
        (1, 2, None, "Rice (5kg) + Mustard Oil (1L) + Tea", 1050, 450, 600, d_minus_6, due_overdue, "partial"),
        # Customer 3 (Sunita Maharjan): fully paid green example
        (1, 3, None, "DDC Milk + Wai Wai + Garam Masala", 420, 420, 0, d_minus_3, d_today, "paid"),
        # Customer 4 (Dipendra Rai): unpaid
        (1, 4, None, "Dettol Combo + Rice + Sugar", 1350, 0, 1350, d_today, due_soon, "unpaid"),
    ]
    for u in udharos:
        conn.execute(
            """
            INSERT INTO udharo_txns (shop_id, customer_id, order_id, description, total, paid, remaining, txn_date, due_date, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (*u, now_str),
        )

    # 6. Orders (ORD-001 pending, ORD-002 delivered, ORD-003 confirmed)
    ord1_items = json.dumps([
        {"product_id": 1, "name": "Jeera Masino Rice (5kg)", "qty": 1, "price": 560, "cost_price": 490},
        {"product_id": 2, "name": "Sunflower Cooking Oil (1L)", "qty": 1, "price": 265, "cost_price": 235},
    ])
    ord2_items = json.dumps([
        {"product_id": 5, "name": "Tokla Gold Tea (250g)", "qty": 2, "price": 180, "cost_price": 150},
        {"product_id": 4, "name": "Wai Wai Noodles (Pack of 5)", "qty": 1, "price": 125, "cost_price": 105},
    ])
    ord3_items = json.dumps([
        {"product_id": 7, "name": "Farm Fresh Eggs (1 Crate/30)", "qty": 1, "price": 460, "cost_price": 410},
    ])

    conn.execute(
        """
        INSERT INTO orders (order_id, shop_id, customer_id, items_json, subtotal, delivery_type, delivery_charge, total, address, phone, note, payment_type, payment_status, status, created_at)
        VALUES (?, 1, 1, ?, 825, 'Home Delivery', 50, 875, 'Near Hanuman Mandir, Baneshwor', '9841234567', 'Gate ma aayera call garnu', 'Pay Udharo', 'unpaid', 'Pending', ?)
        """,
        ("ORD-001", ord1_items, now_str),
    )
    conn.execute(
        """
        INSERT INTO orders (order_id, shop_id, customer_id, items_json, subtotal, delivery_type, delivery_charge, total, address, phone, note, payment_type, payment_status, status, created_at)
        VALUES (?, 1, 1, ?, 485, 'Pickup from Shop', 0, 485, 'Pickup from Shop', '9841234567', 'Bihana 8 baje linchu', 'Cash on Delivery', 'paid', 'Picked Up', ?)
        """,
        ("ORD-002", ord2_items, (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M")),
    )
    conn.execute(
        """
        INSERT INTO orders (order_id, shop_id, customer_id, items_json, subtotal, delivery_type, delivery_charge, total, address, phone, note, payment_type, payment_status, status, created_at)
        VALUES (?, 1, 2, ?, 460, 'Home Delivery', 50, 510, 'Shantinagar Gate, House 12', '9849112233', 'Call before coming', 'Pay Now Online', 'pending_approval', 'Confirmed', ?)
        """,
        ("ORD-003", ord3_items, now_str),
    )

    # 7. Payment Requests (1 pending eSewa from Ramila, 1 pending from Bikash, 1 approved history)
    conn.execute(
        """
        INSERT INTO payments (shop_id, customer_id, order_id, amount, method, reference, note, status, created_at)
        VALUES (1, 1, NULL, 500, 'eSewa', 'ESW-884210', 'Udharo partial payment', 'pending', ?)
        """,
        (now_str,),
    )
    conn.execute(
        """
        INSERT INTO payments (shop_id, customer_id, order_id, amount, method, reference, note, status, created_at)
        VALUES (1, 2, 'ORD-003', 510, 'Khalti', 'KHL-441092', 'Payment for ORD-003', 'pending', ?)
        """,
        (now_str,),
    )
    conn.execute(
        """
        INSERT INTO payments (shop_id, customer_id, order_id, amount, method, reference, note, status, created_at)
        VALUES (1, 1, NULL, 1200, 'eSewa', 'ESW-772310', 'Previous rice udharo cleared', 'approved', ?)
        """,
        ((now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M"),),
    )

    # 8. Daily Expenses & Cash Sales (for rich Khata chart + today's summary)
    for day_offset, sale_amt, cost_amt, exp_amt, exp_title in [
        (6, 3850, 3200, 450, "Wholesale Auto Delivery Charge"),
        (5, 4200, 3510, 300, "Plastic Bags & Packaging"),
        (4, 3100, 2600, 600, "Electricity & Shop Maintenance"),
        (3, 5100, 4290, 250, "Tea & Staff Khaja"),
        (2, 4650, 3880, 400, "Tempo Saman Bhada"),
        (1, 5400, 4510, 350, "Internet & Phone Recharge"),
        (0, 2950, 2430, 450, "Morning Milk & Bread Wholesale Bhada"),
    ]:
        d_str = (today - timedelta(days=day_offset)).isoformat()
        conn.execute(
            "INSERT INTO cash_sales (shop_id, description, amount, cost_amount, sale_date, created_at) VALUES (1, ?, ?, ?, ?, ?)",
            (f"Counter Walk-in Sales ({d_str})", sale_amt, cost_amt, d_str, now_str),
        )
        conn.execute(
            "INSERT INTO expenses (shop_id, title, category, amount, expense_date, created_at) VALUES (1, ?, 'Operations', ?, ?, ?)",
            (exp_title, exp_amt, d_str, now_str),
        )

    # 9. One sample pending customer registration request for Seller to see immediately
    conn.execute(
        """
        INSERT INTO registration_requests (shop_id, name, mobile, address, note, status, created_at)
        VALUES (1, 'Prakash Karki', '9808123456', 'Old Baneshwor, Pipalbot', 'Naya customer, ghar najik ho', 'pending', ?)
        """,
        (now_str,),
    )
