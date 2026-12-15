"""DOKAN - Dual View Digital Management System for Local Shops (Smart Pasal)."""

import json
import os
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from typing import Any

from flask import (
    Flask,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from db import get_db, init_db
from security import generate_reset_code, hash_code, hash_pin, send_sms, sms_is_configured, verify_pin
from translations import TRANSLATIONS

app = Flask(__name__)
app.secret_key = "dokan-smart-pasal-buildathon-secret-key"
app.config["SPARROW_SMS_TOKEN"] = os.environ.get("SPARROW_SMS_TOKEN", "")
app.config["SPARROW_SMS_SENDER"] = os.environ.get("SPARROW_SMS_SENDER", "")

init_db()


# ---------------------------------------------------------------------------
# Helpers & Decorators
# ---------------------------------------------------------------------------

def clean_mobile(raw: str) -> str:
    """Normalize Nepali mobile numbers to digits only."""
    return re.sub(r"\D", "", (raw or "").strip())


def current_lang() -> str:
    return session.get("lang", "en")


def seller_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if session.get("role") != "seller" or not session.get("shop_id"):
            flash("Please log in as a Seller (Pasale) first.", "warning")
            return redirect(url_for("login", role="seller"))
        return fn(*args, **kwargs)

    return wrapper


def customer_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if session.get("role") != "customer" or not session.get("customer_id"):
            flash("Please enter your Mobile Number and select your Shop.", "warning")
            return redirect(url_for("login", role="customer"))
        return fn(*args, **kwargs)

    return wrapper


def compute_customer_summary(conn, shop_id: int, customer_id: int) -> dict[str, Any]:
    """Return aggregate udharo & order stats strictly for one customer in one shop."""
    row = conn.execute(
        """
        SELECT
            COALESCE(SUM(total), 0) AS total_taken,
            COALESCE(SUM(paid), 0) AS total_paid,
            COALESCE(SUM(remaining), 0) AS remaining_baki
        FROM udharo_txns
        WHERE shop_id = ? AND customer_id = ?
        """,
        (shop_id, customer_id),
    ).fetchone()
    order_count = conn.execute(
        "SELECT COUNT(*) FROM orders WHERE shop_id = ? AND customer_id = ?",
        (shop_id, customer_id),
    ).fetchone()[0]
    pending_payments = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM payments WHERE shop_id = ? AND customer_id = ? AND status = 'pending'",
        (shop_id, customer_id),
    ).fetchone()[0]
    return {
        "total_taken": round(float(row["total_taken"]), 2),
        "total_paid": round(float(row["total_paid"]), 2),
        "remaining_baki": round(float(row["remaining_baki"]), 2),
        "total_orders": int(order_count),
        "pending_payment_amt": round(float(pending_payments), 2),
    }


def apply_payment_to_udharo(conn, shop_id: int, customer_id: int, amount: float) -> float:
    """Apply a received payment FIFO across unpaid/partial udharo transactions."""
    remaining_to_apply = float(amount)
    txns = conn.execute(
        """
        SELECT txn_id, total, paid, remaining
        FROM udharo_txns
        WHERE shop_id = ? AND customer_id = ? AND remaining > 0
        ORDER BY txn_date ASC, txn_id ASC
        """,
        (shop_id, customer_id),
    ).fetchall()

    for txn in txns:
        if remaining_to_apply <= 0:
            break
        txn_rem = float(txn["remaining"])
        applied = min(txn_rem, remaining_to_apply)
        new_paid = round(float(txn["paid"]) + applied, 2)
        new_rem = round(txn_rem - applied, 2)
        new_status = "paid" if new_rem <= 0 else "partial"
        conn.execute(
            "UPDATE udharo_txns SET paid = ?, remaining = ?, status = ? WHERE txn_id = ?",
            (new_paid, new_rem, new_status, txn["txn_id"]),
        )
        remaining_to_apply = round(remaining_to_apply - applied, 2)

    return remaining_to_apply


def generate_next_order_id(conn) -> str:
    """Generate sequential human-friendly Order ID like ORD-004."""
    rows = conn.execute("SELECT order_id FROM orders").fetchall()
    max_num = 0
    for r in rows:
        m = re.search(r"(\d+)$", r["order_id"])
        if m:
            max_num = max(max_num, int(m.group(1)))
    return f"ORD-{max_num + 1:03d}"


def add_notification(
    conn,
    recipient_role: str,
    recipient_id: int,
    shop_id: int,
    notification_key: str,
    title: str,
    message: str,
    target_url: str,
) -> None:
    conn.execute(
        """
        INSERT OR IGNORE INTO notifications
            (recipient_role, recipient_id, shop_id, notification_key, title, message, target_url, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            recipient_role,
            recipient_id,
            shop_id,
            notification_key,
            title,
            message,
            target_url,
            datetime.now().strftime("%Y-%m-%d %H:%M"),
        ),
    )


def sync_notifications(conn, role: str, recipient_id: int, shop_id: int) -> None:
    """Create notifications for active access requests, overdue udharo, and empty stock."""
    lang = TRANSLATIONS.get(current_lang(), TRANSLATIONS["en"])
    active_keys: dict[str, set[str]] = {
        "access-request:": set(),
        "udharo-due:": set(),
    }

    if role == "seller":
        requests = conn.execute(
            "SELECT request_id, name, mobile FROM registration_requests WHERE shop_id = ? AND status = 'pending'",
            (shop_id,),
        ).fetchall()
        for req in requests:
            key = f"access-request:{req['request_id']}"
            active_keys["access-request:"].add(key)
            add_notification(
                conn,
                role,
                recipient_id,
                shop_id,
                key,
                lang["notification_access_request"],
                f"{req['name']} ({req['mobile']}) requested access to your shop.",
                url_for("seller_dashboard", tab="udharo"),
            )

        due_rows = conn.execute(
            """
            SELECT u.txn_id, u.customer_id, u.remaining, u.due_date, c.name
            FROM udharo_txns u
            JOIN customers c ON c.customer_id = u.customer_id
            WHERE u.shop_id = ? AND u.remaining > 0 AND u.due_date <= ?
            """,
            (shop_id, date.today().isoformat()),
        ).fetchall()
        for txn in due_rows:
            key = f"udharo-due:{txn['txn_id']}"
            active_keys["udharo-due:"].add(key)
            add_notification(
                conn,
                role,
                recipient_id,
                shop_id,
                key,
                lang["notification_due_udharo"],
                f"{txn['name']} has Rs {txn['remaining']:.0f} due (due date: {txn['due_date']}).",
                url_for("seller_dashboard", tab="udharo"),
            )

        active_keys["out-of-stock:"] = set()
        products = conn.execute(
            "SELECT product_id, name FROM products WHERE shop_id = ? AND stock <= 0 AND is_available = 1",
            (shop_id,),
        ).fetchall()
        for product in products:
            key = f"out-of-stock:{product['product_id']}"
            active_keys["out-of-stock:"].add(key)
            add_notification(
                conn,
                role,
                recipient_id,
                shop_id,
                key,
                lang["notification_out_of_stock"],
                f"{product['name']} is out of stock.",
                url_for("seller_dashboard", tab="stock"),
            )
    else:
        due_rows = conn.execute(
            """
            SELECT txn_id, remaining, due_date, description
            FROM udharo_txns
            WHERE shop_id = ? AND customer_id = ? AND remaining > 0 AND due_date <= ?
            """,
            (shop_id, recipient_id, date.today().isoformat()),
        ).fetchall()
        for txn in due_rows:
            key = f"udharo-due:{txn['txn_id']}"
            active_keys["udharo-due:"].add(key)
            add_notification(
                conn,
                role,
                recipient_id,
                shop_id,
                key,
                lang["notification_due_udharo"],
                f"{txn['description']}: Rs {txn['remaining']:.0f} due (due date: {txn['due_date']}).",
                url_for("customer_dashboard", shop_code=session.get("shop_code")),
            )

    for prefix, keys in active_keys.items():
        existing = conn.execute(
            """
            SELECT notification_id, notification_key FROM notifications
            WHERE recipient_role = ? AND recipient_id = ? AND shop_id = ?
                AND notification_key LIKE ?
            """,
            (role, recipient_id, shop_id, f"{prefix}%"),
        ).fetchall()
        stale_ids = [
            row["notification_id"]
            for row in existing
            if row["notification_key"] not in keys
        ]
        if stale_ids:
            placeholders = ",".join("?" for _ in stale_ids)
            conn.execute(
                f"DELETE FROM notifications WHERE notification_id IN ({placeholders})",
                stale_ids,
            )


@app.context_processor
def inject_globals():
    """Inject language helper and cart count across templates."""
    lang = current_lang()
    cart = session.get("cart", {})
    cart_count = sum(int(q) for q in cart.values()) if isinstance(cart, dict) else 0
    notification_unread_count = 0
    role = session.get("role")
    recipient_id = session.get("user_id") if role == "seller" else session.get("customer_id")
    if role in ("seller", "customer") and recipient_id:
        conn = get_db()
        try:
            notification_unread_count = conn.execute(
                """
                SELECT COUNT(*) FROM notifications
                WHERE recipient_role = ? AND recipient_id = ? AND shop_id = ? AND read_at IS NULL
                """,
                (role, recipient_id, session.get("shop_id")),
            ).fetchone()[0]
        finally:
            conn.close()
    return {
        "lang": lang,
        "t": TRANSLATIONS.get(lang, TRANSLATIONS["en"]),
        "cart_count": cart_count,
        "notification_unread_count": notification_unread_count,
        "today_iso": date.today().isoformat(),
    }


@app.route("/set-lang/<lang_code>")
def set_lang(lang_code: str):
    if lang_code in ("en", "ne"):
        session["lang"] = lang_code
    return redirect(request.referrer or url_for("login"))


@app.route("/notifications", methods=["GET", "POST"])
def notification_center():
    role = session.get("role")
    recipient_id = session.get("user_id") if role == "seller" else session.get("customer_id")
    if role not in ("seller", "customer") or not recipient_id:
        flash("Please log in to view your notifications.", "warning")
        return redirect(url_for("login", role=role if role in ("seller", "customer") else "seller"))

    shop_id = session["shop_id"]
    conn = get_db()
    try:
        sync_notifications(conn, role, recipient_id, shop_id)
        conn.commit()

        if request.method == "POST":
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
            if request.form.get("mark_all") == "1":
                conn.execute(
                    """
                    UPDATE notifications SET read_at = ?
                    WHERE recipient_role = ? AND recipient_id = ? AND shop_id = ? AND read_at IS NULL
                    """,
                    (now_str, role, recipient_id, shop_id),
                )
            else:
                notification_id = request.form.get("notification_id", type=int)
                if notification_id:
                    conn.execute(
                        """
                        UPDATE notifications SET read_at = ?
                        WHERE notification_id = ? AND recipient_role = ? AND recipient_id = ?
                            AND shop_id = ? AND read_at IS NULL
                        """,
                        (now_str, notification_id, role, recipient_id, shop_id),
                    )
            conn.commit()
            return redirect(url_for("notification_center"))

        notifications = conn.execute(
            """
            SELECT * FROM notifications
            WHERE recipient_role = ? AND recipient_id = ? AND shop_id = ?
            ORDER BY notification_id DESC LIMIT 100
            """,
            (role, recipient_id, shop_id),
        ).fetchall()
        unread_count = sum(1 for notification in notifications if notification["read_at"] is None)
        return render_template(
            "notifications.html",
            notifications=notifications,
            unread_count=unread_count,
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Login & Live Preview Landing Page
# ---------------------------------------------------------------------------

@app.route("/")
@app.route("/login", methods=["GET", "POST"])
def login():
    conn = get_db()
    try:
        shops = conn.execute("SELECT * FROM shops ORDER BY shop_id ASC").fetchall()
        primary_shop = shops[0] if shops else None

        # Live preview data shown directly on the Login Page!
        preview_products = []
        preview_stats = {"shops": len(shops), "products": 0, "customers": 0, "orders": 0}
        preview_seller = {"sales_today": 0.0, "expenses_today": 0.0, "profit_today": 0.0, "total_baki": 0.0}
        preview_customer = {"name": "Ramila Gurung", "taken": 2000.0, "paid": 1200.0, "baki": 800.0}

        if primary_shop:
            sid = primary_shop["shop_id"]
            preview_products = conn.execute(
                "SELECT * FROM products WHERE shop_id = ? AND stock > 0 AND is_available = 1 ORDER BY product_id ASC LIMIT 6",
                (sid,),
            ).fetchall()
            preview_stats["products"] = conn.execute("SELECT COUNT(*) FROM products WHERE is_available = 1 AND stock > 0").fetchone()[0]
            preview_stats["customers"] = conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
            preview_stats["orders"] = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]

            today_s = date.today().isoformat()
            cash_s = conn.execute(
                "SELECT COALESCE(SUM(amount), 0), COALESCE(SUM(cost_amount), 0) FROM cash_sales WHERE shop_id = ? AND sale_date = ?",
                (sid, today_s),
            ).fetchone()
            udharo_today = conn.execute(
                "SELECT COALESCE(SUM(total), 0) FROM udharo_txns WHERE shop_id = ? AND txn_date = ?",
                (sid, today_s),
            ).fetchone()[0]
            exp_today = conn.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM expenses WHERE shop_id = ? AND expense_date = ?",
                (sid, today_s),
            ).fetchone()[0]
            total_baki = conn.execute(
                "SELECT COALESCE(SUM(remaining), 0) FROM udharo_txns WHERE shop_id = ?",
                (sid,),
            ).fetchone()[0]

            preview_seller = {
                "sales_today": round(float(cash_s[0]) + float(udharo_today), 2),
                "expenses_today": round(float(exp_today), 2),
                "profit_today": round((float(cash_s[0]) - float(cash_s[1])) + (float(udharo_today) * 0.14) - float(exp_today), 2),
                "total_baki": round(float(total_baki), 2),
            }
            sample_cust = conn.execute("SELECT * FROM customers WHERE shop_id = ? ORDER BY customer_id ASC LIMIT 1", (sid,)).fetchone()
            if sample_cust:
                cs = compute_customer_summary(conn, sid, sample_cust["customer_id"])
                preview_customer = {
                    "name": sample_cust["name"],
                    "taken": cs["total_taken"],
                    "paid": cs["total_paid"],
                    "baki": cs["remaining_baki"],
                }

        unregistered_shop = None
        entered_name = ""
        entered_mobile = ""

        if request.method == "POST":
            role = request.form.get("role", "customer")
            name = (request.form.get("name") or "").strip()
            mobile = clean_mobile(request.form.get("mobile") or "")
            if role not in ("seller", "customer"):
                flash("Please select Seller or Customer.", "danger")
                return redirect(url_for("login"))

            if not name or len(mobile) < 7:
                flash("Please enter a valid Name and Mobile Number.", "danger")
                return redirect(url_for("login", role=role))

            if role == "seller":
                pin = (request.form.get("seller_pin") or request.form.get("pin") or "").strip()
                user = conn.execute(
                    "SELECT * FROM users WHERE role = 'seller' AND mobile = ?",
                    (mobile,),
                ).fetchone()
                if not user:
                    flash("Seller mobile number not found. Try Demo Seller (9841000001 / PIN 1234) or register a new shop.", "danger")
                    return redirect(url_for("login", role="seller"))
                if not pin or not verify_pin(pin, user["pin"]):
                    flash("Incorrect Seller PIN. Default demo PIN is 1234.", "danger")
                    return redirect(url_for("login", role="seller"))
                if not user["pin"].startswith("pbkdf2_sha256$"):
                    conn.execute(
                        "UPDATE users SET pin = ? WHERE user_id = ?",
                        (hash_pin(pin), user["user_id"]),
                    )
                    conn.commit()

                shop = conn.execute("SELECT * FROM shops WHERE shop_id = ?", (user["shop_id"],)).fetchone()
                lang = current_lang()
                session.clear()
                session["lang"] = lang
                session["role"] = "seller"
                session["user_id"] = user["user_id"]
                session["user_name"] = user["name"]
                session["mobile"] = user["mobile"]
                session["shop_id"] = shop["shop_id"]
                session["shop_code"] = shop["shop_code"]
                session["shop_name"] = shop["shop_name"]
                flash(f"Namaste {user['name']}! Welcome to {shop['shop_name']} Seller Dashboard.", "success")
                return redirect(url_for("seller_dashboard"))

            # Customer Role Entry
            shop_id = request.form.get("shop_id", type=int)
            shop = conn.execute("SELECT * FROM shops WHERE shop_id = ?", (shop_id,)).fetchone() if shop_id else primary_shop
            if not shop:
                flash("Please select a valid shop.", "danger")
                return redirect(url_for("login", role="customer"))

            customer = conn.execute(
                "SELECT * FROM customers WHERE shop_id = ? AND mobile = ?",
                (shop["shop_id"], mobile),
            ).fetchone()
            if customer:
                pin = (request.form.get("pin") or "").strip()
                if not customer["pin_hash"]:
                    flash("Set your customer PIN using the SMS recovery option before logging in.", "warning")
                    return redirect(url_for("password_reset", role="customer", shop_id=shop["shop_id"]))
                if not pin or not verify_pin(pin, customer["pin_hash"]):
                    flash("Incorrect customer PIN. Use Forgot PIN if you need to reset it.", "danger")
                    return redirect(url_for("login", role="customer"))
                lang = current_lang()
                session.clear()
                session["lang"] = lang
                session["role"] = "customer"
                session["customer_id"] = customer["customer_id"]
                session["user_name"] = customer["name"]
                session["mobile"] = customer["mobile"]
                session["shop_id"] = shop["shop_id"]
                session["shop_code"] = shop["shop_code"]
                session["shop_name"] = shop["shop_name"]
                session["cart"] = {}
                approved_request = conn.execute(
                    """
                    SELECT request_id FROM registration_requests
                    WHERE shop_id = ? AND mobile = ? AND status = 'approved'
                        AND customer_notified = 0
                    ORDER BY request_id DESC LIMIT 1
                    """,
                    (shop["shop_id"], mobile),
                ).fetchone()
                if approved_request:
                    conn.execute(
                        "UPDATE registration_requests SET customer_notified = 1 WHERE request_id = ?",
                        (approved_request["request_id"],),
                    )
                    conn.commit()
                    flash(
                        TRANSLATIONS.get(current_lang(), TRANSLATIONS["en"])[
                            "access_approved_notice"
                        ],
                        "success",
                    )
                flash(f"Namaste {customer['name']}! Showing your hisab at {shop['shop_name']}.", "success")
                return redirect(url_for("customer_dashboard", shop_code=shop["shop_code"]))

            # Customer NOT registered -> show friendly block + Request to Register option
            unregistered_shop = shop
            entered_name = name
            entered_mobile = mobile
            flash(
                f"You're not registered at {shop['shop_name']} yet. Submit a request below and the shopkeeper can approve it.",
                "info",
            )

        selected_role = request.args.get("role", "seller" if unregistered_shop is None else "customer")
        if unregistered_shop:
            selected_role = "customer"

        return render_template(
            "login.html",
            shops=shops,
            primary_shop=primary_shop,
            selected_role=selected_role,
            preview_products=preview_products,
            preview_stats=preview_stats,
            preview_seller=preview_seller,
            preview_customer=preview_customer,
            unregistered_shop=unregistered_shop,
            entered_name=entered_name,
            entered_mobile=entered_mobile,
        )
    finally:
        conn.close()


@app.route("/register-shop", methods=["POST"])
def register_shop():
    """Allow a new shopkeeper to register their own pasal on the spot."""
    shop_name = (request.form.get("shop_name") or "").strip()
    owner_name = (request.form.get("owner_name") or "").strip()
    mobile = clean_mobile(request.form.get("mobile") or "")
    pin = (request.form.get("pin") or "1234").strip()
    address = (request.form.get("address") or "").strip()

    if not shop_name or not owner_name or len(mobile) < 7:
        flash("Shop Name, Owner Name, and valid Mobile Number are required.", "danger")
        return redirect(url_for("login", role="seller"))

    slug_base = re.sub(r"[^a-z0-9]+", "", shop_name.lower())[:14] or "pasal"
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

    conn = get_db()
    try:
        existing_seller = conn.execute("SELECT 1 FROM users WHERE role = 'seller' AND mobile = ?", (mobile,)).fetchone()
        if existing_seller:
            flash("A seller account with this mobile already exists. Please log in.", "warning")
            return redirect(url_for("login", role="seller"))

        shop_code = slug_base
        suffix = 1
        while conn.execute("SELECT 1 FROM shops WHERE shop_code = ?", (shop_code,)).fetchone():
            suffix += 1
            shop_code = f"{slug_base}{suffix}"

        cur = conn.execute(
            """
            INSERT INTO shops (shop_code, shop_name, owner_name, phone, address, delivery_charge, esewa_id, khalti_id, created_at)
            VALUES (?, ?, ?, ?, ?, 50, ?, ?, ?)
            """,
            (shop_code, shop_name, owner_name, mobile, address, mobile, mobile, now_str),
        )
        shop_id = cur.lastrowid
        conn.execute(
            "INSERT INTO users (name, mobile, pin, role, shop_id, created_at) VALUES (?, ?, ?, 'seller', ?, ?)",
            (owner_name, mobile, hash_pin(pin or "1234"), shop_id, now_str),
        )
        conn.commit()

        flash(
            f"'{shop_name}' is registered. Sign in as Seller to open your dashboard. "
            f"Customer link: /shop/{shop_code}/",
            "success",
        )
        return redirect(url_for("login", role="seller"))
    finally:
        conn.close()


@app.route("/request-register", methods=["POST"])
def request_register():
    """Unregistered customer sends a 'Request to Register' to the shop owner."""
    shop_id = request.form.get("shop_id", type=int)
    name = (request.form.get("name") or "").strip()
    mobile = clean_mobile(request.form.get("mobile") or "")
    pin = (request.form.get("pin") or "").strip()
    address = (request.form.get("address") or "").strip()
    note = (request.form.get("note") or "").strip()

    if not shop_id or not name or len(mobile) < 7 or not re.fullmatch(r"\d{4,12}", pin):
        flash("Please provide your Name, Mobile Number, and a 4–12 digit customer PIN.", "danger")
        return redirect(url_for("login", role="customer"))
    conn = get_db()
    try:
        shop = conn.execute("SELECT 1 FROM shops WHERE shop_id = ?", (shop_id,)).fetchone()
        if not shop:
            flash("Please select a valid shop.", "danger")
            return redirect(url_for("login", role="customer"))
        registered = conn.execute(
            "SELECT 1 FROM customers WHERE shop_id = ? AND mobile = ?",
            (shop_id, mobile),
        ).fetchone()
        if registered:
            flash("This mobile number is already registered. Please log in or use Forgot PIN.", "info")
            return redirect(url_for("login", role="customer"))
        already = conn.execute(
            "SELECT 1 FROM registration_requests WHERE shop_id = ? AND mobile = ? AND status = 'pending'",
            (shop_id, mobile),
        ).fetchone()
        if already:
            flash("Your registration request is already pending with the shopkeeper.", "info")
        else:
            conn.execute(
                """
                INSERT INTO registration_requests (shop_id, name, mobile, address, note, status, created_at, pin_hash)
                VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    shop_id,
                    name,
                    mobile,
                    address,
                    note,
                    datetime.now().strftime("%Y-%m-%d %H:%M"),
                    hash_pin(pin),
                ),
            )
            conn.commit()
            flash("Request to Register sent! Pasale Dai/Didi will approve it shortly.", "success")
        return redirect(url_for("login", role="customer"))
    finally:
        conn.close()


@app.route("/password-reset", methods=["GET"])
def password_reset():
    conn = get_db()
    try:
        shops = conn.execute("SELECT shop_id, shop_name FROM shops ORDER BY shop_id").fetchall()
    finally:
        conn.close()
    return render_template(
        "password_reset.html",
        shops=shops,
        reset_context=None,
        selected_role=request.args.get("role", "seller"),
        selected_shop_id=request.args.get("shop_id", type=int),
    )


@app.route("/password-reset/request", methods=["POST"])
def request_password_reset():
    role = request.form.get("role", "")
    mobile = clean_mobile(request.form.get("mobile") or "")
    shop_id = request.form.get("shop_id", type=int) if role == "customer" else None

    if role not in ("seller", "customer") or len(mobile) != 10:
        flash("Choose an account type and enter a valid 10-digit mobile number.", "danger")
        return redirect(url_for("password_reset"))
    if role == "customer" and not shop_id:
        flash("Please select the shop where you are registered.", "danger")
        return redirect(url_for("password_reset", role=role))
    if not sms_is_configured():
        flash("SMS recovery is not configured yet. Ask the administrator to configure Sparrow SMS.", "warning")
        return redirect(url_for("password_reset", role=role, shop_id=shop_id))

    conn = get_db()
    try:
        if role == "seller":
            account = conn.execute(
                "SELECT 1 FROM users WHERE role = 'seller' AND mobile = ?",
                (mobile,),
            ).fetchone()
        else:
            account = conn.execute(
                "SELECT 1 FROM customers WHERE shop_id = ? AND mobile = ?",
                (shop_id, mobile),
            ).fetchone()

        target_key = f"{role}:{shop_id or 0}:{mobile}"
        if account:
            now = datetime.now(timezone.utc)
            existing = conn.execute(
                "SELECT created_at FROM password_reset_codes WHERE target_key = ?",
                (target_key,),
            ).fetchone()
            can_resend = not existing or now - datetime.fromisoformat(existing["created_at"]) >= timedelta(seconds=60)
            if can_resend:
                code = generate_reset_code()
                if send_sms(mobile, f"DOKAN verification code: {code}. Valid for 10 minutes. Do not share it."):
                    salt = secrets.token_bytes(16)
                    now_text = now.isoformat(timespec="seconds")
                    expires_text = (now + timedelta(minutes=10)).isoformat(timespec="seconds")
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO password_reset_codes
                            (target_key, role, shop_id, mobile, code_hash, salt, created_at, expires_at, attempts)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
                        """,
                        (
                            target_key,
                            role,
                            shop_id,
                            mobile,
                            hash_code(code, salt),
                            salt.hex(),
                            now_text,
                            expires_text,
                        ),
                    )
                    conn.commit()
                    flash("If the account details match, a recovery code has been sent to that mobile number.", "info")
                else:
                    flash("If the account details match, recovery could not be completed. Contact the shop administrator.", "warning")
            else:
                flash("If the account details match, a recovery code has been sent to that mobile number.", "info")
        else:
            flash("If the account details match, a recovery code has been sent to that mobile number.", "info")

        shops = conn.execute("SELECT shop_id, shop_name FROM shops ORDER BY shop_id").fetchall()
        return render_template(
            "password_reset.html",
            shops=shops,
            reset_context={"role": role, "shop_id": shop_id, "mobile": mobile},
            selected_role=role,
            selected_shop_id=shop_id,
        )
    finally:
        conn.close()


@app.route("/password-reset/confirm", methods=["POST"])
def confirm_password_reset():
    role = request.form.get("role", "")
    mobile = clean_mobile(request.form.get("mobile") or "")
    shop_id = request.form.get("shop_id", type=int) if role == "customer" else None
    if role not in ("seller", "customer") or len(mobile) != 10 or (role == "customer" and not shop_id):
        flash("Request a new recovery code first.", "warning")
        return redirect(url_for("password_reset"))
    target_key = f"{role}:{shop_id or 0}:{mobile}"
    reset_context = {"role": role, "shop_id": shop_id, "mobile": mobile}

    pin = (request.form.get("pin") or "").strip()
    pin_confirm = (request.form.get("pin_confirm") or "").strip()
    if not re.fullmatch(r"\d{4,12}", pin):
        flash("Choose a PIN containing 4–12 digits.", "danger")
        return render_template("password_reset.html", reset_context=reset_context)
    if pin != pin_confirm:
        flash("The PINs do not match. Please try again.", "danger")
        return render_template("password_reset.html", reset_context=reset_context)

    conn = get_db()
    try:
        code_row = conn.execute(
            "SELECT * FROM password_reset_codes WHERE target_key = ?",
            (target_key,),
        ).fetchone()
        if not code_row:
            flash("That recovery code is no longer valid. Request a new one.", "warning")
            return render_template("password_reset.html", reset_context=reset_context)

        now = datetime.now(timezone.utc)
        if now >= datetime.fromisoformat(code_row["expires_at"]):
            conn.execute(
                "DELETE FROM password_reset_codes WHERE target_key = ?",
                (target_key,),
            )
            conn.commit()
            flash("That recovery code expired. Request a new one.", "warning")
            return render_template("password_reset.html", reset_context=reset_context)
        if code_row["attempts"] >= 5:
            flash("Too many incorrect codes. Request a new recovery code.", "danger")
            return render_template("password_reset.html", reset_context=reset_context)

        submitted_code = (request.form.get("code") or "").strip()
        if not re.fullmatch(r"\d{6}", submitted_code) or not secrets.compare_digest(
            hash_code(submitted_code, bytes.fromhex(code_row["salt"])),
            code_row["code_hash"],
        ):
            attempts = code_row["attempts"] + 1
            conn.execute(
                "UPDATE password_reset_codes SET attempts = ? WHERE target_key = ?",
                (attempts, target_key),
            )
            conn.commit()
            flash(
                "Incorrect recovery code. Request a new code if you reach the attempt limit.",
                "danger",
            )
            return render_template("password_reset.html", reset_context=reset_context)

        if role == "seller":
            updated = conn.execute(
                "UPDATE users SET pin = ? WHERE role = 'seller' AND mobile = ?",
                (hash_pin(pin), mobile),
            )
        else:
            updated = conn.execute(
                "UPDATE customers SET pin_hash = ? WHERE shop_id = ? AND mobile = ?",
                (hash_pin(pin), shop_id, mobile),
            )
        if updated.rowcount != 1:
            conn.rollback()
            flash("The account could not be updated. Request a new recovery code.", "danger")
            return render_template("password_reset.html", reset_context=reset_context)

        conn.execute(
            "DELETE FROM password_reset_codes WHERE target_key = ?",
            (target_key,),
        )
        conn.commit()
        flash("Your PIN was updated. You can now sign in with the new PIN.", "success")
        return redirect(url_for("login", role=role))
    finally:
        conn.close()


@app.route("/logout")
def logout():
    lang = session.get("lang", "en")
    session.clear()
    session["lang"] = lang
    flash("Logged out successfully.", "info")
    return redirect(url_for("login"))


# ---------------------------------------------------------------------------
# Seller View (/seller/ & /dashboard)
# ---------------------------------------------------------------------------

@app.route("/seller/")
@app.route("/dashboard")
@seller_required
def seller_dashboard():
    shop_id = session["shop_id"]
    today_s = date.today().isoformat()
    active_tab = request.args.get("tab", "overview")
    selected_date = request.args.get("date", today_s)

    conn = get_db()
    try:
        shop = conn.execute("SELECT * FROM shops WHERE shop_id = ?", (shop_id,)).fetchone()

        # 1. Khata Metrics for selected_date (defaults to today)
        cash_row = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS total, COALESCE(SUM(cost_amount), 0) AS cost FROM cash_sales WHERE shop_id = ? AND sale_date = ?",
            (shop_id, selected_date),
        ).fetchone()
        # Confirmed/Delivered non-udharo orders on selected_date
        order_sales_row = conn.execute(
            """
            SELECT COALESCE(SUM(total), 0) AS total
            FROM orders
            WHERE shop_id = ? AND substr(created_at, 1, 10) = ? AND status IN ('Confirmed', 'Out for Delivery', 'Delivered', 'Picked Up') AND payment_type != 'Pay Udharo'
            """,
            (shop_id, selected_date),
        ).fetchone()
        udharo_given_row = conn.execute(
            "SELECT COALESCE(SUM(total), 0) AS total FROM udharo_txns WHERE shop_id = ? AND txn_date = ?",
            (shop_id, selected_date),
        ).fetchone()
        expenses_row = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS total FROM expenses WHERE shop_id = ? AND expense_date = ?",
            (shop_id, selected_date),
        ).fetchone()

        cash_amt = float(cash_row["total"])
        cash_cost = float(cash_row["cost"])
        order_cash_amt = float(order_sales_row["total"])
        udharo_given_amt = float(udharo_given_row["total"])
        expense_amt = float(expenses_row["total"])

        total_sales_today = round(cash_amt + order_cash_amt + udharo_given_amt, 2)
        est_cost = cash_cost + (order_cash_amt * 0.85) + (udharo_given_amt * 0.85)
        profit_today = round(total_sales_today - est_cost - expense_amt, 2)

        # 7-Day chart data
        chart_days = []
        for offset in range(6, -1, -1):
            d = (date.today() - timedelta(days=offset)).isoformat()
            cs = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM cash_sales WHERE shop_id = ? AND sale_date = ?", (shop_id, d)).fetchone()[0]
            us = conn.execute("SELECT COALESCE(SUM(total), 0) FROM udharo_txns WHERE shop_id = ? AND txn_date = ?", (shop_id, d)).fetchone()[0]
            ex = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM expenses WHERE shop_id = ? AND expense_date = ?", (shop_id, d)).fetchone()[0]
            chart_days.append({
                "label": d[5:],
                "sales": round(float(cs) + float(us), 0),
                "expenses": round(float(ex), 0),
            })
        max_chart_val = max([100] + [max(d["sales"], d["expenses"]) for d in chart_days])

        # 2. Customers + Udharo aggregation
        customers_raw = conn.execute(
            """
            SELECT c.*,
                COALESCE(SUM(u.total), 0) AS total_taken,
                COALESCE(SUM(u.paid), 0) AS total_paid,
                COALESCE(SUM(u.remaining), 0) AS remaining_baki,
                MIN(CASE WHEN u.remaining > 0 THEN u.due_date ELSE NULL END) AS next_due_date,
                MAX(u.txn_date) AS last_txn_date
            FROM customers c
            LEFT JOIN udharo_txns u ON u.customer_id = c.customer_id
            WHERE c.shop_id = ?
            GROUP BY c.customer_id
            ORDER BY remaining_baki DESC, c.name ASC
            """,
            (shop_id,),
        ).fetchall()

        total_market_baki = round(sum(float(c["remaining_baki"]) for c in customers_raw), 2)

        udharo_history = conn.execute(
            """
            SELECT u.*, c.name AS customer_name, c.mobile AS customer_mobile
            FROM udharo_txns u
            JOIN customers c ON c.customer_id = u.customer_id
            WHERE u.shop_id = ?
            ORDER BY u.txn_date DESC, u.txn_id DESC
            """,
            (shop_id,),
        ).fetchall()

        # 3. Products & Low-Stock Alerts
        products = conn.execute(
            "SELECT * FROM products WHERE shop_id = ? ORDER BY (stock <= min_stock) DESC, product_id DESC",
            (shop_id,),
        ).fetchall()
        low_stock_items = [p for p in products if p["stock"] <= p["min_stock"]]
        out_of_stock_items = [
            p for p in products if p["stock"] <= 0 and p["is_available"]
        ]
        due_udharo = conn.execute(
            """
            SELECT u.*, c.name AS customer_name, c.mobile AS customer_mobile
            FROM udharo_txns u
            JOIN customers c ON c.customer_id = u.customer_id
            WHERE u.shop_id = ? AND u.remaining > 0 AND u.due_date <= ?
            ORDER BY u.due_date ASC, u.txn_id ASC
            """,
            (shop_id, today_s),
        ).fetchall()

        # 4. Orders
        orders_rows = conn.execute(
            """
            SELECT o.*, c.name AS customer_name, c.mobile AS customer_mobile
            FROM orders o
            JOIN customers c ON c.customer_id = o.customer_id
            WHERE o.shop_id = ?
            ORDER BY o.created_at DESC, o.order_id DESC
            """,
            (shop_id,),
        ).fetchall()
        orders = []
        for o in orders_rows:
            d = dict(o)
            d["items"] = json.loads(o["items_json"])
            orders.append(d)
        pending_orders_count = sum(1 for o in orders if o["status"] == "Pending")

        # 5. Payments
        payments = conn.execute(
            """
            SELECT p.*, c.name AS customer_name, c.mobile AS customer_mobile
            FROM payments p
            JOIN customers c ON c.customer_id = p.customer_id
            WHERE p.shop_id = ?
            ORDER BY (p.status = 'pending') DESC, p.payment_id DESC
            """,
            (shop_id,),
        ).fetchall()
        pending_payments_count = sum(1 for p in payments if p["status"] == "pending")

        # 6. Expenses & Cash Sales logs
        expenses = conn.execute(
            "SELECT * FROM expenses WHERE shop_id = ? ORDER BY expense_date DESC, expense_id DESC LIMIT 30",
            (shop_id,),
        ).fetchall()
        cash_sales = conn.execute(
            "SELECT * FROM cash_sales WHERE shop_id = ? ORDER BY sale_date DESC, sale_id DESC LIMIT 30",
            (shop_id,),
        ).fetchall()

        # 7. Registration Requests
        reg_requests = conn.execute(
            "SELECT * FROM registration_requests WHERE shop_id = ? ORDER BY (status = 'pending') DESC, request_id DESC",
            (shop_id,),
        ).fetchall()
        pending_requests_count = sum(1 for r in reg_requests if r["status"] == "pending")
        sync_notifications(conn, "seller", session["user_id"], shop_id)
        conn.commit()

        return render_template(
            "seller_dashboard.html",
            shop=shop,
            active_tab=active_tab,
            selected_date=selected_date,
            summary={
                "today_sales": total_sales_today,
                "today_expenses": round(expense_amt, 2),
                "today_profit": profit_today,
                "udharo_given": round(udharo_given_amt, 2),
                "total_market_baki": total_market_baki,
            },
            chart_days=chart_days,
            max_chart_val=max_chart_val,
            customers=customers_raw,
            udharo_history=udharo_history,
            products=products,
            low_stock_items=low_stock_items,
            out_of_stock_items=out_of_stock_items,
            due_udharo=due_udharo,
            orders=orders,
            payments=payments,
            expenses=expenses,
            cash_sales=cash_sales,
            reg_requests=reg_requests,
            badges={
                "orders": pending_orders_count,
                "payments": pending_payments_count,
                "low_stock": len(low_stock_items),
                "requests": pending_requests_count,
                "udharo_due": len(due_udharo),
            },
        )
    finally:
        conn.close()


# --- Seller Actions: Khata ---

@app.route("/seller/cash-sale", methods=["POST"])
@seller_required
def seller_add_cash_sale():
    shop_id = session["shop_id"]
    product_id = request.form.get("product_id", type=int)
    qty = request.form.get("qty", type=int) or 1
    description = (request.form.get("description") or "").strip()
    amount = request.form.get("amount", type=float) or 0.0
    sale_date = request.form.get("sale_date") or date.today().isoformat()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

    conn = get_db()
    try:
        cost_amount = 0.0
        if product_id:
            prod = conn.execute("SELECT * FROM products WHERE product_id = ? AND shop_id = ?", (product_id, shop_id)).fetchone()
            if prod:
                if prod["stock"] < qty:
                    flash(f"Only {prod['stock']} {prod['unit']} of {prod['name']} left in stock!", "danger")
                    return redirect(url_for("seller_dashboard", tab="khata"))
                amount = amount if amount > 0 else float(prod["price"]) * qty
                cost_amount = float(prod["cost_price"]) * qty
                description = description or f"{prod['name']} x {qty}"
                conn.execute("UPDATE products SET stock = stock - ? WHERE product_id = ?", (qty, product_id))

        if amount <= 0 or not description:
            flash("Please provide a description and positive sale amount.", "danger")
            return redirect(url_for("seller_dashboard", tab="khata"))

        conn.execute(
            "INSERT INTO cash_sales (shop_id, description, amount, cost_amount, sale_date, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (shop_id, description, amount, cost_amount, sale_date, now_str),
        )
        conn.commit()
        flash(f"Cash sale of Rs {amount:.0f} recorded in Khata!", "success")
    finally:
        conn.close()
    return redirect(url_for("seller_dashboard", tab="khata"))


@app.route("/seller/expense", methods=["POST"])
@seller_required
def seller_add_expense():
    shop_id = session["shop_id"]
    title = (request.form.get("title") or "").strip()
    category = (request.form.get("category") or "Shop Expense").strip()
    amount = request.form.get("amount", type=float) or 0.0
    expense_date = request.form.get("expense_date") or date.today().isoformat()

    if not title or amount <= 0:
        flash("Please enter expense title and positive amount.", "danger")
        return redirect(url_for("seller_dashboard", tab="khata"))

    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO expenses (shop_id, title, category, amount, expense_date, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (shop_id, title, category, amount, expense_date, datetime.now().strftime("%Y-%m-%d %H:%M")),
        )
        conn.commit()
        flash(f"Expense '{title}' (Rs {amount:.0f}) recorded.", "success")
    finally:
        conn.close()
    return redirect(url_for("seller_dashboard", tab="khata"))


# --- Seller Actions: Customers & Udharo ---

@app.route("/seller/customer/add", methods=["POST"])
@seller_required
def seller_add_customer():
    shop_id = session["shop_id"]
    name = (request.form.get("name") or "").strip()
    mobile = clean_mobile(request.form.get("mobile") or "")
    address = (request.form.get("address") or "").strip()
    credit_limit = request.form.get("credit_limit", type=int) or 5000

    if not name or len(mobile) < 7:
        flash("Valid Name and Mobile Number are required.", "danger")
        return redirect(url_for("seller_dashboard", tab="udharo"))

    conn = get_db()
    try:
        exists = conn.execute("SELECT 1 FROM customers WHERE shop_id = ? AND mobile = ?", (shop_id, mobile)).fetchone()
        if exists:
            flash("Customer with this mobile number is already registered.", "warning")
        else:
            conn.execute(
                "INSERT INTO customers (shop_id, name, mobile, address, credit_limit, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (shop_id, name, mobile, address, credit_limit, datetime.now().strftime("%Y-%m-%d %H:%M")),
            )
            conn.commit()
            flash(f"Customer '{name}' ({mobile}) registered! They can now log into Customer View.", "success")
    finally:
        conn.close()
    return redirect(url_for("seller_dashboard", tab="udharo"))


@app.route("/seller/request/<int:request_id>/<action>", methods=["POST"])
@seller_required
def seller_handle_reg_request(request_id: int, action: str):
    shop_id = session["shop_id"]
    conn = get_db()
    try:
        req = conn.execute(
            "SELECT * FROM registration_requests WHERE request_id = ? AND shop_id = ?",
            (request_id, shop_id),
        ).fetchone()
        if not req:
            flash("Request not found.", "danger")
            return redirect(url_for("seller_dashboard", tab="udharo"))

        if action == "approve":
            exists = conn.execute(
                "SELECT 1 FROM customers WHERE shop_id = ? AND mobile = ?",
                (shop_id, req["mobile"]),
            ).fetchone()
            if not exists:
                conn.execute(
                    "INSERT INTO customers (shop_id, name, mobile, address, credit_limit, created_at, pin_hash) VALUES (?, ?, ?, ?, 5000, ?, ?)",
                    (
                        shop_id,
                        req["name"],
                        req["mobile"],
                        req["address"],
                        datetime.now().strftime("%Y-%m-%d %H:%M"),
                        req["pin_hash"],
                    ),
                )
            conn.execute("UPDATE registration_requests SET status = 'approved' WHERE request_id = ?", (request_id,))
            customer = conn.execute(
                "SELECT customer_id FROM customers WHERE shop_id = ? AND mobile = ?",
                (shop_id, req["mobile"]),
            ).fetchone()
            if customer:
                add_notification(
                    conn,
                    "customer",
                    customer["customer_id"],
                    shop_id,
                    f"access-approved:{request_id}",
                    TRANSLATIONS.get(current_lang(), TRANSLATIONS["en"])[
                        "notification_access_approved"
                    ],
                    TRANSLATIONS.get(current_lang(), TRANSLATIONS["en"])[
                        "access_approved_notice"
                    ],
                    url_for("customer_dashboard", shop_code=session["shop_code"]),
                )
            conn.commit()
            flash(f"Approved '{req['name']}'! Customer can now enter Customer View.", "success")
        elif action == "reject":
            conn.execute("UPDATE registration_requests SET status = 'rejected' WHERE request_id = ?", (request_id,))
            conn.commit()
            flash(f"Rejected registration request from {req['name']}.", "info")
    finally:
        conn.close()
    return redirect(url_for("seller_dashboard", tab="udharo"))


@app.route("/seller/udharo/add", methods=["POST"])
@seller_required
def seller_add_udharo():
    shop_id = session["shop_id"]
    customer_id = request.form.get("customer_id", type=int)
    product_id = request.form.get("product_id", type=int)
    qty = request.form.get("qty", type=int) or 1
    description = (request.form.get("description") or "").strip()
    total = request.form.get("total", type=float) or 0.0
    due_date = request.form.get("due_date") or (date.today() + timedelta(days=7)).isoformat()
    txn_date = date.today().isoformat()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

    conn = get_db()
    try:
        cust = conn.execute("SELECT * FROM customers WHERE customer_id = ? AND shop_id = ?", (customer_id, shop_id)).fetchone()
        if not cust:
            flash("Please select a valid customer.", "danger")
            return redirect(url_for("seller_dashboard", tab="udharo"))

        if product_id:
            prod = conn.execute("SELECT * FROM products WHERE product_id = ? AND shop_id = ?", (product_id, shop_id)).fetchone()
            if prod:
                if prod["stock"] < qty:
                    flash(f"Insufficient stock for {prod['name']} ({prod['stock']} left).", "danger")
                    return redirect(url_for("seller_dashboard", tab="udharo"))
                total = total if total > 0 else float(prod["price"]) * qty
                description = description or f"{prod['name']} x {qty}"
                conn.execute("UPDATE products SET stock = stock - ? WHERE product_id = ?", (qty, product_id))

        if total <= 0 or not description:
            flash("Please provide item description and positive udharo amount.", "danger")
            return redirect(url_for("seller_dashboard", tab="udharo"))

        conn.execute(
            """
            INSERT INTO udharo_txns (shop_id, customer_id, order_id, description, total, paid, remaining, txn_date, due_date, status, created_at)
            VALUES (?, ?, NULL, ?, ?, 0, ?, ?, ?, 'unpaid', ?)
            """,
            (shop_id, customer_id, description, total, total, txn_date, due_date, now_str),
        )
        conn.commit()
        flash(f"Udharo of Rs {total:.0f} added for {cust['name']}.", "success")
    finally:
        conn.close()
    return redirect(url_for("seller_dashboard", tab="udharo"))


@app.route("/seller/udharo/pay", methods=["POST"])
@seller_required
def seller_record_udharo_payment():
    shop_id = session["shop_id"]
    customer_id = request.form.get("customer_id", type=int)
    amount = request.form.get("amount", type=float) or 0.0
    method = (request.form.get("method") or "Cash").strip()
    mark_cleared = request.form.get("mark_cleared") == "1"

    conn = get_db()
    try:
        cust = conn.execute("SELECT * FROM customers WHERE customer_id = ? AND shop_id = ?", (customer_id, shop_id)).fetchone()
        if not cust:
            flash("Customer not found.", "danger")
            return redirect(url_for("seller_dashboard", tab="udharo"))

        summary = compute_customer_summary(conn, shop_id, customer_id)
        if mark_cleared:
            amount = summary["remaining_baki"]

        if amount <= 0:
            flash("No remaining baki to clear or invalid amount.", "warning")
            return redirect(url_for("seller_dashboard", tab="udharo"))

        pay_amt = min(amount, summary["remaining_baki"]) if summary["remaining_baki"] > 0 else amount
        apply_payment_to_udharo(conn, shop_id, customer_id, pay_amt)
        conn.execute(
            """
            INSERT INTO payments (shop_id, customer_id, order_id, amount, method, reference, note, status, created_at)
            VALUES (?, ?, NULL, ?, ?, 'COUNTER-CASH', 'Recorded directly by Seller', 'approved', ?)
            """,
            (shop_id, customer_id, pay_amt, method, datetime.now().strftime("%Y-%m-%d %H:%M")),
        )
        conn.commit()
        flash(f"Recorded Rs {pay_amt:.0f} payment from {cust['name']}!", "success")
    finally:
        conn.close()
    return redirect(url_for("seller_dashboard", tab="udharo"))


# --- Seller Actions: Stock & Products ---

@app.route("/seller/product/add", methods=["POST"])
@seller_required
def seller_add_product():
    shop_id = session["shop_id"]
    name = (request.form.get("name") or "").strip()
    category = (request.form.get("category") or "General").strip()
    unit = (request.form.get("unit") or "pcs").strip()
    price = request.form.get("price", type=float) or 0.0
    cost_price = request.form.get("cost_price", type=float) or round(price * 0.85, 2)
    stock = request.form.get("stock", type=int) or 0
    min_stock = request.form.get("min_stock", type=int) or 5
    image = (request.form.get("image") or "grocery.svg").strip()

    if not name or price <= 0:
        flash("Product name and positive price are required.", "danger")
        return redirect(url_for("seller_dashboard", tab="stock"))

    conn = get_db()
    try:
        conn.execute(
            """
            INSERT INTO products (shop_id, name, category, unit, price, cost_price, stock, min_stock, is_available, image)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (shop_id, name, category, unit, price, cost_price, max(0, stock), max(0, min_stock), image),
        )
        conn.commit()
        flash(f"Added product '{name}' to inventory.", "success")
    finally:
        conn.close()
    return redirect(url_for("seller_dashboard", tab="stock"))


@app.route("/seller/product/<int:product_id>/edit", methods=["POST"])
@seller_required
def seller_edit_product(product_id: int):
    shop_id = session["shop_id"]
    name = (request.form.get("name") or "").strip()
    category = (request.form.get("category") or "General").strip()
    unit = (request.form.get("unit") or "pcs").strip()
    price = request.form.get("price", type=float) or 0.0
    cost_price = request.form.get("cost_price", type=float) or 0.0
    stock = request.form.get("stock", type=int)
    min_stock = request.form.get("min_stock", type=int) or 5

    conn = get_db()
    try:
        conn.execute(
            """
            UPDATE products
            SET name = ?, category = ?, unit = ?, price = ?, cost_price = ?, stock = ?, min_stock = ?
            WHERE product_id = ? AND shop_id = ?
            """,
            (name, category, unit, price, cost_price, max(0, stock or 0), max(0, min_stock), product_id, shop_id),
        )
        conn.commit()
        flash(f"Updated '{name}'.", "success")
    finally:
        conn.close()
    return redirect(url_for("seller_dashboard", tab="stock"))


@app.route("/seller/product/<int:product_id>/toggle", methods=["POST"])
@seller_required
def seller_toggle_product(product_id: int):
    shop_id = session["shop_id"]
    conn = get_db()
    try:
        prod = conn.execute("SELECT is_available, name FROM products WHERE product_id = ? AND shop_id = ?", (product_id, shop_id)).fetchone()
        if prod:
            new_val = 0 if prod["is_available"] else 1
            conn.execute("UPDATE products SET is_available = ? WHERE product_id = ?", (new_val, product_id))
            conn.commit()
            state = "ON (Visible to Customers)" if new_val else "OFF (Hidden)"
            flash(f"'{prod['name']}' switched {state}.", "info")
    finally:
        conn.close()
    return redirect(url_for("seller_dashboard", tab="stock"))


@app.route("/seller/product/<int:product_id>/restock", methods=["POST"])
@seller_required
def seller_restock_product(product_id: int):
    shop_id = session["shop_id"]
    add_qty = request.form.get("add_qty", type=int) or 10
    conn = get_db()
    try:
        conn.execute(
            "UPDATE products SET stock = stock + ?, is_available = 1 WHERE product_id = ? AND shop_id = ?",
            (max(1, add_qty), product_id, shop_id),
        )
        conn.commit()
        flash(f"Added +{max(1, add_qty)} units to stock!", "success")
    finally:
        conn.close()
    return redirect(url_for("seller_dashboard", tab="stock"))


@app.route("/seller/product/<int:product_id>/delete", methods=["POST"])
@seller_required
def seller_delete_product(product_id: int):
    shop_id = session["shop_id"]
    conn = get_db()
    try:
        conn.execute("DELETE FROM products WHERE product_id = ? AND shop_id = ?", (product_id, shop_id))
        conn.commit()
        flash("Product removed from inventory.", "info")
    finally:
        conn.close()
    return redirect(url_for("seller_dashboard", tab="stock"))


# --- Seller Actions: Orders ---

@app.route("/seller/order/<order_id>/status", methods=["POST"])
@seller_required
def seller_update_order_status(order_id: str):
    shop_id = session["shop_id"]
    new_status = (request.form.get("status") or "").strip()
    allowed = {"Confirmed", "Out for Delivery", "Delivered", "Picked Up", "Rejected"}
    if new_status not in allowed:
        flash("Invalid order status.", "danger")
        return redirect(url_for("seller_dashboard", tab="orders"))

    conn = get_db()
    try:
        order = conn.execute(
            "SELECT * FROM orders WHERE order_id = ? AND shop_id = ?",
            (order_id, shop_id),
        ).fetchone()
        if not order:
            flash("Order not found.", "danger")
            return redirect(url_for("seller_dashboard", tab="orders"))

        old_status = order["status"]
        items = json.loads(order["items_json"])

        # Rule 3: On Confirm from Pending -> automatically reduce stock & add Udharo if 'Pay Udharo'
        if old_status == "Pending" and new_status == "Confirmed":
            for item in items:
                prod = conn.execute(
                    "SELECT stock, name FROM products WHERE product_id = ? AND shop_id = ?",
                    (item["product_id"], shop_id),
                ).fetchone()
                if prod and prod["stock"] < int(item["qty"]):
                    flash(f"Cannot confirm {order_id}: '{prod['name']}' only has {prod['stock']} left!", "danger")
                    return redirect(url_for("seller_dashboard", tab="orders"))

            for item in items:
                conn.execute(
                    "UPDATE products SET stock = MAX(0, stock - ?) WHERE product_id = ? AND shop_id = ?",
                    (int(item["qty"]), item["product_id"], shop_id),
                )

            if order["payment_type"] == "Pay Udharo":
                already_udharo = conn.execute(
                    "SELECT 1 FROM udharo_txns WHERE order_id = ? AND shop_id = ?",
                    (order_id, shop_id),
                ).fetchone()
                if not already_udharo:
                    item_summary = ", ".join(f"{i['name']} x{i['qty']}" for i in items)
                    desc = f"Order {order_id}: {item_summary}"
                    if order["delivery_charge"] > 0:
                        desc += f" (+ Delivery Rs {int(order['delivery_charge'])})"
                    conn.execute(
                        """
                        INSERT INTO udharo_txns (shop_id, customer_id, order_id, description, total, paid, remaining, txn_date, due_date, status, created_at)
                        VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, 'unpaid', ?)
                        """,
                        (
                            shop_id,
                            order["customer_id"],
                            order_id,
                            desc,
                            order["total"],
                            order["total"],
                            date.today().isoformat(),
                            (date.today() + timedelta(days=7)).isoformat(),
                            datetime.now().strftime("%Y-%m-%d %H:%M"),
                        ),
                    )
                conn.execute("UPDATE orders SET payment_status = 'udharo' WHERE order_id = ?", (order_id,))

        if new_status in ("Delivered", "Picked Up") and order["payment_type"] == "Cash on Delivery":
            conn.execute("UPDATE orders SET payment_status = 'paid' WHERE order_id = ?", (order_id,))

        conn.execute("UPDATE orders SET status = ? WHERE order_id = ?", (new_status, order_id))
        conn.commit()
        flash(f"Order {order_id} updated to '{new_status}'. Stock & Udharo synced!", "success")
    finally:
        conn.close()
    return redirect(url_for("seller_dashboard", tab="orders"))


# --- Seller Actions: Payment Approval ---

@app.route("/seller/payment/<int:payment_id>/<action>", methods=["POST"])
@seller_required
def seller_handle_payment(payment_id: int, action: str):
    shop_id = session["shop_id"]
    reject_reason = (request.form.get("reject_reason") or "Payment not found in wallet/bank statement").strip()

    conn = get_db()
    try:
        pay = conn.execute(
            "SELECT * FROM payments WHERE payment_id = ? AND shop_id = ?",
            (payment_id, shop_id),
        ).fetchone()
        if not pay or pay["status"] != "pending":
            flash("Pending payment request not found.", "warning")
            return redirect(url_for("seller_dashboard", tab="payments"))

        if action == "approve":
            conn.execute("UPDATE payments SET status = 'approved' WHERE payment_id = ?", (payment_id,))
            if pay["order_id"]:
                conn.execute("UPDATE orders SET payment_status = 'paid' WHERE order_id = ?", (pay["order_id"],))
            # Apply against customer's unpaid udharo automatically
            apply_payment_to_udharo(conn, shop_id, pay["customer_id"], float(pay["amount"]))
            conn.commit()
            flash(f"Payment #{payment_id} (Rs {pay['amount']:.0f}) Approved! Customer's Baki reduced.", "success")
        elif action == "reject":
            conn.execute(
                "UPDATE payments SET status = 'rejected', reject_reason = ? WHERE payment_id = ?",
                (reject_reason, payment_id),
            )
            if pay["order_id"]:
                conn.execute("UPDATE orders SET payment_status = 'unpaid' WHERE order_id = ?", (pay["order_id"],))
            conn.commit()
            flash(f"Payment #{payment_id} marked as Rejected.", "info")
    finally:
        conn.close()
    return redirect(url_for("seller_dashboard", tab="payments"))


# ---------------------------------------------------------------------------
# Customer View (/customer/, /shop/<shop_code>/, /shop/<shop_code>/products)
# ---------------------------------------------------------------------------

@app.route("/customer/")
@app.route("/shop/<shop_code>/")
def customer_dashboard(shop_code: str | None = None):
    if session.get("role") != "customer" or not session.get("customer_id"):
        return redirect(url_for("login", role="customer"))

    shop_id = session["shop_id"]
    customer_id = session["customer_id"]

    conn = get_db()
    try:
        shop = conn.execute("SELECT * FROM shops WHERE shop_id = ?", (shop_id,)).fetchone()
        if shop_code and shop and shop["shop_code"] != shop_code:
            # Verify customer belongs to requested shop_code; if not, keep them scoped to their own shop (Rule 1)
            return redirect(url_for("customer_dashboard", shop_code=shop["shop_code"]))

        customer = conn.execute(
            "SELECT * FROM customers WHERE customer_id = ? AND shop_id = ?",
            (customer_id, shop_id),
        ).fetchone()
        if not customer:
            session.clear()
            return redirect(url_for("login", role="customer"))

        summary = compute_customer_summary(conn, shop_id, customer_id)

        udharos = conn.execute(
            """
            SELECT * FROM udharo_txns
            WHERE shop_id = ? AND customer_id = ?
            ORDER BY txn_date DESC, txn_id DESC
            """,
            (shop_id, customer_id),
        ).fetchall()
        due_udharo = [
            txn for txn in udharos
            if txn["remaining"] > 0 and txn["due_date"] <= date.today().isoformat()
        ]
        sync_notifications(conn, "customer", customer_id, shop_id)
        conn.commit()

        orders_rows = conn.execute(
            """
            SELECT * FROM orders
            WHERE shop_id = ? AND customer_id = ?
            ORDER BY created_at DESC, order_id DESC
            """,
            (shop_id, customer_id),
        ).fetchall()
        orders = []
        for o in orders_rows:
            d = dict(o)
            d["items"] = json.loads(o["items_json"])
            orders.append(d)

        payments = conn.execute(
            """
            SELECT * FROM payments
            WHERE shop_id = ? AND customer_id = ?
            ORDER BY payment_id DESC
            """,
            (shop_id, customer_id),
        ).fetchall()

        return render_template(
            "customer_dashboard.html",
            shop=shop,
            customer=customer,
            summary=summary,
            udharos=udharos,
            due_udharo=due_udharo,
            orders=orders,
            payments=payments,
        )
    finally:
        conn.close()


@app.route("/shop/<shop_code>/products")
@customer_required
def customer_products(shop_code: str):
    shop_id = session["shop_id"]
    q = (request.args.get("q") or "").strip()
    cat = (request.args.get("category") or "All").strip()

    conn = get_db()
    try:
        shop = conn.execute("SELECT * FROM shops WHERE shop_id = ?", (shop_id,)).fetchone()
        customer = conn.execute("SELECT * FROM customers WHERE customer_id = ?", (session["customer_id"],)).fetchone()
        summary = compute_customer_summary(conn, shop_id, session["customer_id"])

        cats_rows = conn.execute(
            "SELECT DISTINCT category FROM products WHERE shop_id = ? AND stock > 0 AND is_available = 1 ORDER BY category ASC",
            (shop_id,),
        ).fetchall()
        categories = ["All"] + [r["category"] for r in cats_rows]

        sql = "SELECT * FROM products WHERE shop_id = ? AND stock > 0 AND is_available = 1"
        params: list[Any] = [shop_id]
        if q:
            sql += " AND LOWER(name) LIKE ?"
            params.append(f"%{q.lower()}%")
        if cat and cat != "All":
            sql += " AND category = ?"
            params.append(cat)
        sql += " ORDER BY category ASC, name ASC"

        products = conn.execute(sql, params).fetchall()
        cart = session.get("cart", {})

        return render_template(
            "customer_products.html",
            shop=shop,
            customer=customer,
            summary=summary,
            products=products,
            categories=categories,
            selected_category=cat,
            search_query=q,
            cart=cart,
        )
    finally:
        conn.close()


@app.route("/customer/cart/add", methods=["POST"])
@customer_required
def customer_cart_add():
    shop_id = session["shop_id"]
    product_id = str(request.form.get("product_id", type=int) or "")
    qty = request.form.get("qty", type=int) or 1
    if not product_id or qty <= 0:
        return redirect(url_for("customer_products", shop_code=session["shop_code"]))

    conn = get_db()
    try:
        prod = conn.execute(
            "SELECT * FROM products WHERE product_id = ? AND shop_id = ? AND stock > 0 AND is_available = 1",
            (int(product_id), shop_id),
        ).fetchone()
        if not prod:
            flash("Product is currently unavailable.", "warning")
            return redirect(url_for("customer_products", shop_code=session["shop_code"]))

        cart = session.get("cart", {})
        new_qty = min(int(prod["stock"]), int(cart.get(product_id, 0)) + qty)
        cart[product_id] = new_qty
        session["cart"] = cart
        flash(f"Added {qty}x {prod['name']} to your cart!", "success")
    finally:
        conn.close()

    return redirect(request.referrer or url_for("customer_products", shop_code=session["shop_code"]))


@app.route("/customer/cart/update", methods=["POST"])
@customer_required
def customer_cart_update():
    product_id = str(request.form.get("product_id", type=int) or "")
    qty = request.form.get("qty", type=int) or 0
    cart = session.get("cart", {})
    if product_id:
        if qty <= 0:
            cart.pop(product_id, None)
        else:
            cart[product_id] = qty
        session["cart"] = cart
    return redirect(url_for("customer_cart", shop_code=session["shop_code"]))


@app.route("/customer/cart")
@app.route("/shop/<shop_code>/cart")
@customer_required
def customer_cart(shop_code: str | None = None):
    shop_id = session["shop_id"]
    customer_id = session["customer_id"]
    cart = session.get("cart", {})

    conn = get_db()
    try:
        shop = conn.execute("SELECT * FROM shops WHERE shop_id = ?", (shop_id,)).fetchone()
        customer = conn.execute("SELECT * FROM customers WHERE customer_id = ?", (customer_id,)).fetchone()
        summary = compute_customer_summary(conn, shop_id, customer_id)

        cart_items = []
        subtotal = 0.0
        for pid_str, qty in list(cart.items()):
            prod = conn.execute(
                "SELECT * FROM products WHERE product_id = ? AND shop_id = ? AND stock > 0 AND is_available = 1",
                (int(pid_str), shop_id),
            ).fetchone()
            if prod:
                valid_qty = min(int(qty), int(prod["stock"]))
                line_total = round(float(prod["price"]) * valid_qty, 2)
                subtotal += line_total
                cart_items.append({"product": prod, "qty": valid_qty, "line_total": line_total})

        return render_template(
            "customer_cart.html",
            shop=shop,
            customer=customer,
            summary=summary,
            cart_items=cart_items,
            subtotal=round(subtotal, 2),
        )
    finally:
        conn.close()


@app.route("/customer/order/place", methods=["POST"])
@customer_required
def customer_place_order():
    shop_id = session["shop_id"]
    customer_id = session["customer_id"]
    cart = session.get("cart", {})

    if not cart:
        flash("Your cart is empty. Please add products first.", "warning")
        return redirect(url_for("customer_products", shop_code=session["shop_code"]))

    delivery_type = request.form.get("delivery_type", "Home Delivery")
    if delivery_type not in ("Home Delivery", "Pickup from Shop"):
        delivery_type = "Home Delivery"

    payment_type = request.form.get("payment_type", "Cash on Delivery")
    if payment_type not in ("Cash on Delivery", "Pay Udharo", "Pay Now Online"):
        payment_type = "Cash on Delivery"

    address = (request.form.get("address") or "").strip()
    phone = clean_mobile(request.form.get("phone") or session.get("mobile", ""))
    note = (request.form.get("note") or "").strip()
    online_method = (request.form.get("online_method") or "eSewa").strip()
    online_ref = (request.form.get("online_ref") or "").strip()

    if delivery_type == "Home Delivery" and not address:
        flash("Please enter your delivery address (ghar ko address / landmark).", "danger")
        return redirect(url_for("customer_cart"))

    conn = get_db()
    try:
        shop = conn.execute("SELECT * FROM shops WHERE shop_id = ?", (shop_id,)).fetchone()
        items = []
        subtotal = 0.0
        for pid_str, qty in cart.items():
            prod = conn.execute(
                "SELECT * FROM products WHERE product_id = ? AND shop_id = ? AND stock > 0 AND is_available = 1",
                (int(pid_str), shop_id),
            ).fetchone()
            if not prod:
                continue
            valid_qty = min(int(qty), int(prod["stock"]))
            if valid_qty <= 0:
                continue
            items.append({
                "product_id": prod["product_id"],
                "name": prod["name"],
                "qty": valid_qty,
                "price": float(prod["price"]),
                "cost_price": float(prod["cost_price"]),
            })
            subtotal += float(prod["price"]) * valid_qty

        if not items:
            flash("Selected items are out of stock.", "danger")
            return redirect(url_for("customer_products", shop_code=session["shop_code"]))

        delivery_charge = float(shop["delivery_charge"]) if delivery_type == "Home Delivery" else 0.0
        total = round(subtotal + delivery_charge, 2)
        order_id = generate_next_order_id(conn)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

        pay_status = "pending_approval" if payment_type == "Pay Now Online" else "unpaid"
        conn.execute(
            """
            INSERT INTO orders (order_id, shop_id, customer_id, items_json, subtotal, delivery_type, delivery_charge, total, address, phone, note, payment_type, payment_status, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Pending', ?)
            """,
            (
                order_id,
                shop_id,
                customer_id,
                json.dumps(items),
                round(subtotal, 2),
                delivery_type,
                delivery_charge,
                total,
                address if delivery_type == "Home Delivery" else "Pickup from Shop",
                phone,
                note,
                payment_type,
                pay_status,
                now_str,
            ),
        )

        if payment_type == "Pay Now Online":
            conn.execute(
                """
                INSERT INTO payments (shop_id, customer_id, order_id, amount, method, reference, note, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    shop_id,
                    customer_id,
                    order_id,
                    total,
                    online_method,
                    online_ref or f"TXN-{order_id}",
                    f"Online payment for {order_id}",
                    now_str,
                ),
            )

        conn.commit()
        session["cart"] = {}
        session["last_order_id"] = order_id
        flash(f"Order {order_id} placed! Pasale le confirm garcha.", "success")
        return redirect(url_for("customer_order_success", order_id=order_id))
    finally:
        conn.close()


@app.route("/customer/order/success/<order_id>")
@customer_required
def customer_order_success(order_id: str):
    conn = get_db()
    try:
        order = conn.execute(
            "SELECT * FROM orders WHERE order_id = ? AND shop_id = ? AND customer_id = ?",
            (order_id, session["shop_id"], session["customer_id"]),
        ).fetchone()
        shop = conn.execute("SELECT * FROM shops WHERE shop_id = ?", (session["shop_id"],)).fetchone()
        if not order:
            return redirect(url_for("customer_dashboard", shop_code=session["shop_code"]))
        order_dict = dict(order)
        order_dict["items"] = json.loads(order["items_json"])
        return render_template("order_success.html", order=order_dict, shop=shop)
    finally:
        conn.close()


@app.route("/customer/payment/submit", methods=["POST"])
@customer_required
def customer_submit_payment():
    shop_id = session["shop_id"]
    customer_id = session["customer_id"]
    amount = request.form.get("amount", type=float) or 0.0
    method = (request.form.get("method") or "eSewa").strip()
    reference = (request.form.get("reference") or "").strip()
    note = (request.form.get("note") or "Udharo payment").strip()

    if amount <= 0 or not reference:
        flash("Please enter a valid payment amount and Transaction ID / Reference.", "danger")
        return redirect(url_for("customer_dashboard", shop_code=session["shop_code"]))

    conn = get_db()
    try:
        conn.execute(
            """
            INSERT INTO payments (shop_id, customer_id, order_id, amount, method, reference, note, status, created_at)
            VALUES (?, ?, NULL, ?, ?, ?, ?, 'pending', ?)
            """,
            (shop_id, customer_id, round(amount, 2), method, reference, note, datetime.now().strftime("%Y-%m-%d %H:%M")),
        )
        conn.commit()
        flash(f"Payment request of Rs {amount:.0f} via {method} submitted! Seller will verify & approve shortly.", "success")
    finally:
        conn.close()
    return redirect(url_for("customer_dashboard", shop_code=session["shop_code"]))


# ---------------------------------------------------------------------------
# Printable Receipt / API for Live Preview
# ---------------------------------------------------------------------------

@app.route("/receipt/order/<order_id>")
def order_receipt(order_id: str):
    """Printable bill/receipt accessible to the order's Seller or Customer."""
    role = session.get("role")
    if not role:
        return redirect(url_for("login"))

    conn = get_db()
    try:
        order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not order:
            flash("Receipt not found.", "danger")
            return redirect(url_for("login"))

        if role == "seller" and order["shop_id"] != session.get("shop_id"):
            return redirect(url_for("seller_dashboard"))
        if role == "customer" and order["customer_id"] != session.get("customer_id"):
            return redirect(url_for("customer_dashboard"))

        shop = conn.execute("SELECT * FROM shops WHERE shop_id = ?", (order["shop_id"],)).fetchone()
        customer = conn.execute("SELECT * FROM customers WHERE customer_id = ?", (order["customer_id"],)).fetchone()
        order_dict = dict(order)
        order_dict["items"] = json.loads(order["items_json"])
        return render_template("receipt.html", order=order_dict, shop=shop, customer=customer)
    finally:
        conn.close()

from chatbot import chatbot_bp
app.register_blueprint(chatbot_bp)

if __name__ == "__main__":
    app.run(debug=True, host="127.0.0.1", port=5000)