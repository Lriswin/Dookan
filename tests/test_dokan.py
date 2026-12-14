"""End-to-end verification tests for DOKAN dual-view flows."""

import sys
import re
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import db
import app as dokan_app


def run_tests():
    # Use a temporary isolated SQLite file so seeded demo DB stays clean
    with tempfile.TemporaryDirectory() as tmpdir:
        db.DB_PATH = Path(tmpdir) / "test_dokan.db"
        db.init_db()
        dokan_app.app.config["TESTING"] = True

        # 1. Test Login page renders D logo + Live Preview
        client = dokan_app.app.test_client()
        resp = client.get("/")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "DOKAN" in html
        assert "dokan-logo.svg" in html
        assert "dk-pasal-smiles" in html
        assert "Live In-Stock Items" in html

        # 2. Test Customer login (Ramila: 9841234567) & verify isolation + exact PDF summary
        resp = client.post(
            "/login",
            data={"role": "customer", "name": "Ramila Gurung", "mobile": "9841234567", "shop_id": "1", "pin": "1234"},
            follow_redirects=True,
        )
        assert resp.status_code == 200
        chtml = resp.get_data(as_text=True)
        assert "Namaste, Ramila Gurung!" in chtml
        assert "Rs 800" in chtml
        assert "Bikash Adhikari" not in chtml  # Rule 1: Customer sees ONLY own data

        # 3. Test Available Products hides Sugar (stock=0, is_available=0)
        resp = client.get("/shop/ramshop/products")
        phtml = resp.get_data(as_text=True)
        assert "Jeera Masino Rice (5kg)" in phtml
        assert "Sugar / Chini" not in phtml

        # 4. Customer adds 2x Rice (Rs 560*2 = 1120) to cart & places Home Delivery (+50) Pay Udharo order
        client.post("/customer/cart/add", data={"product_id": "1", "qty": "2"})
        resp = client.post(
            "/customer/order/place",
            data={
                "delivery_type": "Home Delivery",
                "payment_type": "Pay Udharo",
                "address": "Baneshwor Chowk",
                "phone": "9841234567",
                "note": "Gate ma aayera call garnu",
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        ohtml = resp.get_data(as_text=True)
        assert "ORD-004" in ohtml
        assert "Rs 1170" in ohtml  # 1120 + 50 delivery

        # 5. Unregistered customer Request to Register
        c2 = dokan_app.app.test_client()
        resp = c2.post(
            "/login",
            data={"role": "customer", "name": "Nabin Tamang", "mobile": "9809998877", "shop_id": "1", "pin": "2468"},
        )
        request_html = resp.get_data(as_text=True)
        assert "Request Shop Access" in request_html
        assert 'formaction="/request-register"' in request_html
        assert "customerPinConfirmInput" not in request_html
        assert "note_owner_ph" not in request_html
        c2.post(
            "/request-register",
            data={
                "shop_id": "1",
                "name": "Nabin Tamang",
                "mobile": "9809998877",
                "pin": "2468",
            },
        )

        # 6. Seller logs in & confirms ORD-004 -> stock reduces (18 -> 16) & Ramila's Baki increases (800 -> 1970)
        seller = dokan_app.app.test_client()
        resp = seller.post(
            "/login",
            data={"role": "seller", "name": "Ram Bahadur Thapa", "mobile": "9841000001", "pin": "1234"},
            follow_redirects=True,
        )
        assert resp.status_code == 200
        assert "Ram Kirana" in resp.get_data(as_text=True)

        seller.post("/seller/order/ORD-004/status", data={"status": "Confirmed"}, follow_redirects=True)
        conn = db.get_db()
        rice_stock = conn.execute("SELECT stock FROM products WHERE product_id = 1").fetchone()[0]
        assert rice_stock == 16, f"Expected stock 16, got {rice_stock}"
        ramila_baki = dokan_app.compute_customer_summary(conn, 1, 1)["remaining_baki"]
        assert ramila_baki == 1970.0, f"Expected baki 1970.0, got {ramila_baki}"

        # 7. Seller approves Ramila's pending Rs 500 eSewa payment -> Baki drops 1970 -> 1470
        seller.post("/seller/payment/1/approve", follow_redirects=True)
        ramila_baki_after = dokan_app.compute_customer_summary(conn, 1, 1)["remaining_baki"]
        assert ramila_baki_after == 1470.0, f"Expected baki 1470.0, got {ramila_baki_after}"

        # 8. Seller rejects payment #2 with reason -> customer sees 'Payment not verified'
        seller.post("/seller/payment/2/reject", data={"reject_reason": "Fake Txn ID"}, follow_redirects=True)
        rej_pay = conn.execute("SELECT status, reject_reason FROM payments WHERE payment_id = 2").fetchone()
        assert rej_pay["status"] == "rejected"
        assert rej_pay["reject_reason"] == "Fake Txn ID"

        # 9. Seller approves Nabin's registration request -> Nabin can now log in!
        req_row = conn.execute("SELECT request_id FROM registration_requests WHERE mobile = '9809998877'").fetchone()
        seller.post(f"/seller/request/{req_row['request_id']}/approve", follow_redirects=True)
        conn.close()

        resp = c2.post(
            "/login",
            data={"role": "customer", "name": "Nabin Tamang", "mobile": "9809998877", "shop_id": "1", "pin": "2468"},
            follow_redirects=True,
        )
        assert "Namaste, Nabin Tamang!" in resp.get_data(as_text=True)

        # 10. Printable Receipt endpoint works
        resp = client.get("/receipt/order/ORD-004")
        assert resp.status_code == 200
        assert "BILL / RECEIPT: ORD-004" in resp.get_data(as_text=True)

        # 11–12. Customer and seller can reset PINs with one-time SMS codes
        dokan_app.app.config["SPARROW_SMS_TOKEN"] = "test-token"
        dokan_app.app.config["SPARROW_SMS_SENDER"] = "DOKAN"

        def verify_reset(role, mobile, new_pin, shop_id=None):
            reset_client = dokan_app.app.test_client()
            sent_messages = []

            def fake_send_sms(destination, message):
                sent_messages.append((destination, message))
                return True

            request_data = {"role": role, "mobile": mobile}
            if shop_id is not None:
                request_data["shop_id"] = str(shop_id)

            with patch.object(dokan_app, "send_sms", side_effect=fake_send_sms):
                response = reset_client.post("/password-reset/request", data=request_data)
                assert response.status_code == 200
                assert len(sent_messages) == 1
                assert sent_messages[0][0] == mobile
                code = re.search(r"\b\d{6}\b", sent_messages[0][1]).group(0)
                pin_data = {
                    "role": role,
                    "mobile": mobile,
                    "pin": new_pin,
                    "pin_confirm": new_pin,
                }
                if shop_id is not None:
                    pin_data["shop_id"] = str(shop_id)
                wrong_code = "000000" if code != "000000" else "000001"
                response = reset_client.post(
                    "/password-reset/confirm",
                    data={**pin_data, "code": wrong_code},
                    follow_redirects=True,
                )
                assert "Incorrect recovery code" in response.get_data(as_text=True)
                response = reset_client.post(
                    "/password-reset/confirm",
                    data={**pin_data, "code": code},
                    follow_redirects=True,
                )
                assert "Your PIN was updated" in response.get_data(as_text=True)

            login_data = {
                "role": role,
                "name": "Ramila Gurung" if role == "customer" else "Ram Bahadur Thapa",
                "mobile": mobile,
                "pin": new_pin,
            }
            if shop_id is not None:
                login_data["shop_id"] = str(shop_id)
            response = reset_client.post("/login", data=login_data, follow_redirects=True)
            assert response.status_code == 200
            if role == "customer":
                assert "Namaste, Ramila Gurung!" in response.get_data(as_text=True)
            else:
                assert "Ram Kirana" in response.get_data(as_text=True)

        verify_reset("customer", "9841234567", "6789", shop_id=1)
        verify_reset("seller", "9841000001", "4321")

    print("ALL 12 END-TO-END TESTS PASSED!")


if __name__ == "__main__":
    run_tests()
