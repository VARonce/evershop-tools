"""
write_unfulfilled_to_sheet.py <store_handle> <tab_name> <input_json>

Writes an extracted unfulfilled-orders JSON file into a named tab on the
user's "Raw Unfulfilled" Google Sheet, creating the tab if needed.
"""

import json
import os
import re
import sys
from pathlib import Path

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
CREDENTIALS_FILE = str(Path(__file__).parent / "credentials.json")
TOKEN_FILE = str(Path(__file__).parent / "token_sheets.json")
from config import SHEET_ID as SPREADSHEET_ID

HEADER = [
    "Order", "Date", "Customer", "Channel", "Total", "Payment Status",
    "Fulfillment Status", "Items", "Delivery Method", "Tags", "Order URL",
]


def get_sheets_service():
    creds = None
    if os.path.exists(TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_FILE, SCOPES)
            creds = flow.run_local_server(port=0)
        with open(TOKEN_FILE, "w") as f:
            f.write(creds.to_json())
    return build("sheets", "v4", credentials=creds)


def order_url(store_handle, gid):
    m = re.search(r"/Order/(\d+)", gid)
    if not m:
        return ""
    return f"https://admin.shopify.com/store/{store_handle}/orders/{m.group(1)}"


def main():
    store_handle = sys.argv[1]
    tab_name = sys.argv[2]
    in_path = sys.argv[3] if len(sys.argv) > 3 else "unfulfilled_orders_raw.json"

    with open(in_path, encoding="utf-8") as f:
        records = json.load(f)
    print(f"{len(records)} unfulfilled orders loaded from {in_path}")

    rows = []
    for r in records:
        rows.append([
            r["order_number"], r["date"], r["customer"], r["channel"],
            r["total"], r["payment_status"], r["fulfillment_status"],
            r["items"], r["delivery_method"], r["tags"], order_url(store_handle, r["gid"]),
        ])

    service = get_sheets_service()

    meta = service.spreadsheets().get(spreadsheetId=SPREADSHEET_ID).execute()
    existing_titles = [s["properties"]["title"] for s in meta["sheets"]]
    if tab_name not in existing_titles:
        print(f"Creating tab '{tab_name}'...")
        service.spreadsheets().batchUpdate(
            spreadsheetId=SPREADSHEET_ID,
            body={"requests": [{"addSheet": {"properties": {"title": tab_name}}}]},
        ).execute()
    else:
        print(f"Tab '{tab_name}' already exists, clearing it...")
        service.spreadsheets().values().clear(
            spreadsheetId=SPREADSHEET_ID, range=tab_name,
        ).execute()

    all_data = [HEADER] + rows
    service.spreadsheets().values().update(
        spreadsheetId=SPREADSHEET_ID,
        range=f"{tab_name}!A1",
        valueInputOption="RAW",
        body={"values": all_data},
    ).execute()

    print(f"Wrote {len(rows)} rows + header to tab '{tab_name}'.")


if __name__ == "__main__":
    main()
