# Unfulfilled Orders

Keeps an unfulfilled-orders list for several Shopify stores current in a Google
Sheet, and turns it into an agent review portal you open on your own computer:
every order with its Shopify status, supplier, tracking, a proposed message to
the supplier and a proposed email to the customer.

## Setup

    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
    cp config.example.json config.json      # then fill it in

`config.json` holds your Google Sheet ID, the name that signs the drafts and
the portal password. You also need your own credentials, which are never
committed: `credentials.json` + `token_sheets.json` (Google OAuth, Sheets
scope) and `shopify_api_credentials.json` (Shopify Admin API).

## Pipeline

1. `fetch_unfulfilled_api.py`: unfulfilled orders from the Shopify Admin API.
2. `fetch_window_api.py`: every order in the API window, so rows already on the
   sheet can be re-checked (fulfilled, cancelled, archived).
3. `extract_unfulfilled_orders.py`: browser scrape for stores without an API
   key (signed-in Chrome over CDP, see `cdp_session.py`).
4. `merge_unfulfilled_sheet.py`: merges everything into the sheet without
   clearing the columns agents fill in.
5. `enrich_unfulfilled_admin.py`: Shopify check-in status per order through an
   admin session (`admin_session_api.py`).
6. `portal/stamp_checkboxes.py`: normalises the two checkbox columns.
7. `build_unfulfilled_portal.py`: builds the portal from the sheet into
   `cf-pages/unfulfilled/`.
8. `open_portal.py`: opens the portal in your browser (served on 127.0.0.1,
   reachable from this computer only).

`write_unfulfilled_to_sheet.py` is the original one-shot sheet writer.
Shared helpers: `shopify_api.py`, `checkin_status.py`, `payment_status.py`.
