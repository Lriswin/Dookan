# DOKAN — Dual View Digital Management System for Local Shops

A 2-sided Flask + SQLite web application (**Seller View** + **Customer View** on one shared database) built for Nepali Kirana / local pasals.

## Quick Start
Double-click `run.bat` or run:
```powershell
E:\DOKAN\.venv\Scripts\python.exe E:\DOKAN\app.py
```
Then open **http://127.0.0.1:5000/**

## Demo Credentials (Pre-Seeded)
- **Seller (Ram Kirana & Daily Pasal):** Mobile `9841000001` | PIN `1234`
- **Customer (Ramila Gurung):** Mobile `9841234567` | Shop `ramshop` | PIN `1234`
- **Unregistered Customer Test:** Any other mobile like `9809998877`; submit a shop-access request and wait for seller approval.

Customers set a 4–12 digit PIN when requesting access. After seller approval, they sign in with their mobile number, selected shop, and PIN. Older customer accounts without a PIN can use **Forgot PIN** to set one.

Seller and Customer use the role tabs on the login page and see separate dashboards. New shop registration returns to Seller login. The bell in either dashboard opens a notification center with unread counts and per-notification or bulk mark-as-read controls. It includes access-request and approval events, due/overdue udharo, and the Seller's out-of-stock alerts.

## SMS PIN Recovery

PIN recovery sends a one-time code through Sparrow SMS. Create a Sparrow SMS account and configure its API token and approved sender identity in the environment before starting the app:

```powershell
$env:SPARROW_SMS_TOKEN = "your-api-token"
$env:SPARROW_SMS_SENDER = "your-approved-sender"
python app.py
```

Restart the app after setting the variables. Recovery codes expire after 10 minutes, are single-use, and allow at most five verification attempts. Without both environment variables, password recovery stays disabled and the app explains that SMS is not configured. Never commit the API token.
