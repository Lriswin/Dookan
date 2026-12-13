"""Modular AI Chatbot Blueprint for DOKAN (ChatGPT-style memory + Live DB + Web Search)."""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any

from dotenv import load_dotenv
load_dotenv()

from flask import Blueprint, jsonify, request, session

from db import get_db

try:
    from google import genai
    from google.genai import types
except ImportError:
    genai = None
    types = None

chatbot_bp = Blueprint("chatbot", __name__)

DOKAN_APP_GUIDE = """
DOKAN Website Services & Navigation:
- Login (/login): Two-sided system — Sellers log in with Mobile + PIN (or register a new shop at /register-shop); Customers log in with Mobile + Shop selection (or send a 'Request to Register' if new).
- Seller View (/seller/):
  1. Overview & Khata: Record walk-in cash sales & daily expenses; view 7-day chart & daily profit.
  2. Udharo (Credit): Register customers, approve/reject Registration Requests, add Udharo items, record payments (FIFO clears oldest baki first).
  3. Stock & Products: Add/edit/delete items, toggle ON/OFF visibility, restock (+qty), and track low-stock alerts (stock <= min_stock).
  4. Orders: Confirm Pending orders (deducts stock & creates Udharo if 'Pay Udharo'), update delivery status, or Reject.
  5. Payments: Approve or Reject customer eSewa/Khalti claims.
- Customer View (/shop/<shop_code>/):
  1. My Hisab: View total taken, paid, remaining baki, order tracking, and submit eSewa/Khalti payments.
  2. Available Products: Search/filter in-stock items and Add to Cart.
  3. Cart & Checkout: Choose Home Delivery or Pickup from Shop, and Cash on Delivery, Pay Udharo, or Pay Now Online.
  4. Printable Receipt (/receipt/order/<order_id>): Printable bill for any order.
"""


def build_chat_context(conn, role: str, shop_id: int | None, customer_id: int | None) -> dict[str, Any]:
    """Build live multi-shop & role-safe SQLite context for the AI assistant."""
    alerts: list[str] = []

    # Broad directory of ALL shops on the website (public store info)
    all_shops = conn.execute(
        "SELECT shop_id, shop_name, shop_code, owner_name, phone, address, delivery_charge FROM shops ORDER BY shop_id ASC"
    ).fetchall()
    shops_directory = "\n".join(
        f"- {s['shop_name']} (code: {s['shop_code']}, owner: {s['owner_name']}, phone: {s['phone']}, address: {s['address']}, delivery: Rs {s['delivery_charge']})"
        for s in all_shops
    )

    if role == "seller" and shop_id:
        shop = conn.execute("SELECT shop_name, shop_code FROM shops WHERE shop_id = ?", (shop_id,)).fetchone()
        products = conn.execute(
            "SELECT name, category, unit, price, stock, min_stock, is_available FROM products WHERE shop_id = ? ORDER BY stock ASC",
            (shop_id,),
        ).fetchall()
        pending_orders = conn.execute(
            "SELECT COUNT(*) FROM orders WHERE shop_id = ? AND status = 'Pending'", (shop_id,)
        ).fetchone()[0]
        pending_payments = conn.execute(
            "SELECT COUNT(*) FROM payments WHERE shop_id = ? AND status = 'pending'", (shop_id,)
        ).fetchone()[0]

        low_stock = [p for p in products if p["stock"] <= p["min_stock"]]
        out_of_stock = [p for p in products if p["stock"] == 0]
        if out_of_stock:
            alerts.append("Out of stock: " + ", ".join(p["name"] for p in out_of_stock))
        if low_stock:
            alerts.append("Low stock: " + ", ".join(f"{p['name']} ({p['stock']} {p['unit']})" for p in low_stock))

        stock_lines = [
            f"- {p['name']} [{p['category']}]: Rs {p['price']}/{p['unit']}, stock={p['stock']} (min={p['min_stock']}), visible={'YES' if p['is_available'] else 'NO'}"
            for p in products
        ]
        context_text = (
            f"All Shops on DOKAN:\n{shops_directory}\n\n"
            f"Current User: SELLER for '{shop['shop_name']}' (code: {shop['shop_code']})\n"
            f"Pending Orders: {pending_orders} | Pending Payment Approvals: {pending_payments}\n"
            f"Shop Inventory:\n" + ("\n".join(stock_lines) if stock_lines else "No products yet.")
        )
        return {"context_text": context_text, "alerts": alerts, "products": products}

    if role == "customer" and shop_id and customer_id:
        shop = conn.execute("SELECT shop_name, delivery_charge FROM shops WHERE shop_id = ?", (shop_id,)).fetchone()
        products = conn.execute(
            "SELECT name, category, unit, price, stock, min_stock, is_available FROM products WHERE shop_id = ? ORDER BY name ASC",
            (shop_id,),
        ).fetchall()
        hisab = conn.execute(
            """
            SELECT COALESCE(SUM(total), 0) AS taken,
                   COALESCE(SUM(paid), 0) AS paid,
                   COALESCE(SUM(remaining), 0) AS baki
            FROM udharo_txns WHERE shop_id = ? AND customer_id = ?
            """,
            (shop_id, customer_id),
        ).fetchone()

        limited = [p for p in products if p["is_available"] == 1 and 0 < p["stock"] <= p["min_stock"]]
        if limited:
            alerts.append("Limited stock: " + ", ".join(f"{p['name']} (only {p['stock']} left)" for p in limited))

        stock_lines = [
            f"- {p['name']} [{p['category']}]: Rs {p['price']}/{p['unit']} -> "
            + (f"In Stock ({p['stock']} {p['unit']} left)" if p["is_available"] == 1 and p["stock"] > 0 else "Out of Stock")
            for p in products
        ]
        context_text = (
            f"All Shops on DOKAN:\n{shops_directory}\n\n"
            f"Current User: CUSTOMER at '{shop['shop_name']}' (Delivery Charge: Rs {shop['delivery_charge']})\n"
            f"Customer Hisab: Taken Rs {hisab['taken']:.0f}, Paid Rs {hisab['paid']:.0f}, Remaining Baki Rs {hisab['baki']:.0f}\n"
            f"Shop Products:\n" + ("\n".join(stock_lines) if stock_lines else "No products listed.")
        )
        return {"context_text": context_text, "alerts": alerts, "products": products}

    # Guest / Public visitor (can ask about any shop on DOKAN or general questions)
    sample_products = conn.execute(
        """
        SELECT s.shop_name, p.name, p.price, p.unit, p.stock
        FROM products p JOIN shops s ON s.shop_id = p.shop_id
        WHERE p.is_available = 1 AND p.stock > 0
        LIMIT 20
        """
    ).fetchall()
    stock_lines = [
        f"- [{p['shop_name']}] {p['name']}: Rs {p['price']}/{p['unit']} ({p['stock']} in stock)"
        for p in sample_products
    ]
    return {
        "context_text": f"All Shops on DOKAN:\n{shops_directory}\n\nSample In-Stock Products:\n" + "\n".join(stock_lines),
        "alerts": [],
        "products": sample_products,
    }


def fallback_reply(user_msg: str, role: str, ctx: dict[str, Any]) -> str:
    """Offline SQL-backed reply if GEMINI_API_KEY is missing or unreachable."""
    q = user_msg.lower()
    products = ctx["products"]
    matches = [p for p in products if any(w in p["name"].lower() for w in q.split() if len(w) > 2)]
    if matches:
        return "Live stock status:\n" + "\n".join(
            f"- {p['name']}: Rs {p['price']:.0f}/{p['unit']} ({p['stock']} available)" for p in matches[:5]
        )
    if any(w in q for w in ("low", "alert", "stock", "available", "product")):
        if role == "seller":
            return "\n".join(ctx["alerts"]) if ctx["alerts"] else "All products are well-stocked!"
        return "In-stock items:\n" + "\n".join(
            f"- {p['name']} (Rs {p['price']:.0f}, {p['stock']} left)" for p in products if p["stock"] > 0
        )[:800]
    return (
        "Set GEMINI_API_KEY for full ChatGPT-style answers and web search! "
        "Offline mode can still check live product stock (try: 'Is rice in stock?')."
    )


def generate_ai_reply(user_msg: str, role: str, ctx: dict[str, Any], history: list[dict[str, str]]) -> str:
    """Generate a ChatGPT-like response using Gemini 2.5 Flash, memory, and Google Search."""
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if genai is None or not api_key:
        return fallback_reply(user_msg, role, ctx)

    system_prompt = (
        "You are DOKAN AI, a helpful, intelligent, ChatGPT-style bilingual assistant (English & Nepali/Roman Nepali).\n"
        "You can help with:\n"
        "1. Live DOKAN shop info, all registered shops, stock availability, orders, udharo, and website guidance.\n"
        "2. Broad general knowledge, web info (via Google Search when needed), grocery/cooking/pricing ideas, and Nepali local shop business advice.\n\n"
        "Rules:\n"
        "- For DOKAN prices, stock numbers, shop details, or customer hisab, ALWAYS use the exact live database context below (never invent numbers).\n"
        "- Never reveal private shop cost_price to customers or guests.\n"
        "- Format answers cleanly with short paragraphs or bullet points.\n\n"
        f"{ctx['context_text']}\n\n{DOKAN_APP_GUIDE}"
    )

    # Convert recent conversation history into Gemini Content objects
    contents = []
    for turn in history[-10:]:
        gem_role = "model" if turn["role"] == "assistant" else "user"
        contents.append(types.Content(role=gem_role, parts=[types.Part.from_text(text=turn["text"])]))
    contents.append(types.Content(role="user", parts=[types.Part.from_text(text=user_msg)]))

    client = genai.Client(api_key=api_key)

    # First try with live Google Search grounding enabled; fall back without search tool if needed
    for use_search in (True, False):
        try:
            config_kwargs: dict[str, Any] = {
                "system_instruction": system_prompt,
                "temperature": 0.5,
            }
            if use_search:
                config_kwargs["tools"] = [types.Tool(google_search=types.GoogleSearch())]

            response = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=contents,
                config=types.GenerateContentConfig(**config_kwargs),
            )
            text = (response.text or "").strip()
            if text:
                return text
        except Exception as e:
            print("GEMINI ERROR:", e)
            continue

    return fallback_reply(user_msg, role, ctx)


@chatbot_bp.route("/api/chat", methods=["POST"])
def api_chat():
    data = request.get_json(silent=True) or {}
    user_msg = (data.get("message") or "").strip()
    if not user_msg:
        return jsonify({"error": "Message is required."}), 400

    role = session.get("role", "guest")
    shop_id = session.get("shop_id")
    customer_id = session.get("customer_id")
    history: list[dict[str, str]] = session.get("chat_history", [])

    conn = get_db()
    try:
        ctx = build_chat_context(conn, role, shop_id, customer_id)
        reply = generate_ai_reply(user_msg, role, ctx, history)

        # Save conversation memory in session (last 10 turns)
        history.append({"role": "user", "text": user_msg})
        history.append({"role": "assistant", "text": reply})
        session["chat_history"] = history[-10:]

        conn.execute(
            "INSERT INTO chat_logs (shop_id, role, user_message, bot_reply, created_at) VALUES (?, ?, ?, ?, ?)",
            (shop_id, role, user_msg, reply, datetime.now().strftime("%Y-%m-%d %H:%M")),
        )
        conn.commit()
        return jsonify({"reply": reply, "alerts": ctx["alerts"]})
    finally:
        conn.close()


@chatbot_bp.route("/api/chat/reset", methods=["POST"])
def api_chat_reset():
    """Start a fresh conversation (like 'New Chat' in ChatGPT)."""
    session.pop("chat_history", None)
    return jsonify({"ok": True})


@chatbot_bp.route("/api/chat/alerts", methods=["GET"])
def api_chat_alerts():
    role = session.get("role", "guest")
    shop_id = session.get("shop_id")
    customer_id = session.get("customer_id")
    conn = get_db()
    try:
        ctx = build_chat_context(conn, role, shop_id, customer_id)
        return jsonify({"alerts": ctx["alerts"], "role": role})
    finally:
        conn.close()