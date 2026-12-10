"""
merge_unfulfilled_sheet.py [Tab Name ...]

Refreshes the "Raw Unfulfilled" Google Sheet from live Shopify data.

MERGE, NEVER OVERWRITE. Two things in that sheet cannot be reconstructed from
Shopify and are destroyed by a clear-and-rewrite:

  * the VA's own columns (Supplier .. Supplier Informed) -- supplier research,
    tracking numbers, exact supplier messages;
  * "Date Added", which is how long an order has been sitting on the list.

Both are carried across per order, and a row is never dropped: an order that
has since been fulfilled or cancelled stays where it is and says so in its
Checkin columns, rather than vanishing and taking its research with it.

Two source shapes feed this, with different reach:

  API stores (window_api_<handle>.json)  -- Clarendale, Lark & Clover.
      Authoritative ONLY at or above `floor`, the oldest order the 60-day
      window exposes. Below it the API is blind, so those rows keep whatever
      the last browser scrape left and get BLANK Checkin columns. A blank
      there means "not checked", which is true; writing "not found" would
      not be.

  Browser stores (unfulfilled_browser_<slug>.json) -- Miyora, Lume Haven.
      A full-history scrape of the store's own unfulfilled filter, so it has
      no window and no floor. It proves an absent row is no longer
      unfulfilled, but not whether it was fulfilled or cancelled -- hence the
      deliberately non-committal "no longer in Shopify's unfulfilled list".

A blank from Shopify never clears a non-blank cell. The browser scrape reads
the Orders *index* table, which has no email, no per-item product name and no
shipping address, while earlier runs enriched those columns from order detail
pages; and the API's "Product Name (unfulfilled item)" is empty once an order
is fully fulfilled. In both cases the emptiness means "this source has nothing
to say here", not "this field is now empty", so it is never written over
existing content.

Date Reported / Date Updated come from the supplier order files (orders.json,
wiio_orders_categorized.json) when present, for the ~20% of orders that were
ever raised with a supplier.
"""
import json
import re
import sys
from datetime import date, datetime
from pathlib import Path

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

from checkin_status import note_to_checkin_status
from payment_status import payment_status
from shopify_api import order_number

ROOT = Path(__file__).parent
TOKEN = str(ROOT / "token_sheets.json")
from config import SHEET_ID

HEADER = [
    "Date Added", "Order", "Date", "Customer", "Email", "Channel", "Total",
    "Payment Status", "Fulfillment Status", "Items",
    "Product Name (unfulfilled item)", "Shipping Address", "Delivery Method",
    "Tags", "Order URL",
    # --- the VA's columns; never written from Shopify, only carried across ---
    "Supplier", "Order Status", "Supplier Order Link", "Latest Tracking Number",
    "Note", "Latest Supplier Message (exact)", "Email Sent to Cx",
    "Supplier Informed",
    # --- added 2026-09-12 ---
    "Date Reported", "Date Updated", "Checkin Status", "Checkin Notes",
    "Checked On",
    # --- added 2026-09-23: the portal's "Answered" button ---------------
    # Answered means the agent has replied to this customer. It is triage
    # state, NOT a fulfilment verdict: an answered order stays in the data
    # and keeps being re-checked, because answering the buyer does not ship
    # the parcel. The portal hides it from the "Still unfulfilled" queue so
    # the same order is not picked up twice, and offers its own filter.
    "Answered", "Answered On",
]
N = len(HEADER)
MANUAL = slice(15, 23)      # Supplier .. Supplier Informed
# Carried across a merge exactly like the VA columns: these are the agent's
# own record of having replied, and a Shopify refresh must never clear it.
ANSWERED = slice(28, 30)
SHOPIFY_COLS = slice(1, 15)  # Order .. Order URL (Date Added handled apart)

STORES = {
    "Clarendale":    {"handle": "9diuiu-es", "source": "api"},
    "Lark & Clover": {"handle": "jzkmeu-sn", "source": "api"},
    "Miyora":        {"handle": "nzgznv-eu", "source": "browser", "slug": "miyora"},
    "Lume Haven":    {"handle": "wwp0gv-yu", "source": "browser", "slug": "lumehaven"},
}

TODAY = date.today().strftime("%d/%m/%Y")
TODAY_ISO = date.today().strftime("%Y-%m-%d")

STILL = "Still unfulfilled in Shopify"
FULFILLED = "Now fulfilled in Shopify -- may be resolved, please verify"
CANCELLED = "Cancelled in Shopify"
GONE = "No longer in Shopify's unfulfilled list -- fulfilled or cancelled, please verify"


# ---------------------------------------------------------------- helpers

def pad(row):
    return list(row) + [""] * (N - len(row))


def chat_dates():
    """order name -> (date_reported, date_updated) from either supplier chat.

    An order can appear in both chats (split across CJ and WIIO); the later
    date_updated wins, since the sheet's question is "when did anything last
    happen on this order", not "which supplier said it".
    """
    out = {}

    def dmy(s):
        try:
            d, m, y = str(s).split("/")
            return datetime(int(y), int(m), int(d))
        except Exception:
            return None

    for path, key in ((ROOT / "orders.json", None),
                      (ROOT / "wiio_orders_categorized.json", "orders")):
        if not path.exists():
            continue
        blob = json.loads(path.read_text(encoding="utf-8"))
        rows = blob[key] if key else blob
        for o in rows:
            name = (o.get("order") or "").strip()
            if not name:
                continue
            rep, upd = o.get("date_reported", ""), o.get("date_updated", "")
            prev = out.get(name)
            if prev is None:
                out[name] = [rep, upd]
                continue
            # keep the earliest report and the latest update across chats
            if dmy(rep) and (not dmy(prev[0]) or dmy(rep) < dmy(prev[0])):
                prev[0] = rep
            if dmy(upd) and (not dmy(prev[1]) or dmy(upd) > dmy(prev[1])):
                prev[1] = upd
    return out


def unshift_clarendale(row):
    """Repair rows the old Clarendale scrape wrote one column to the left.

    That store's Orders table rendered no Channel value, so every field from
    Total onwards landed one place early ('$54.99' sitting under "Channel"),
    and the shipping city ended up under "Tags". Detected by shape rather
    than by store, so a correctly-written row is never "repaired".

    The test is where the payment word sits, not whether some cell looks like
    money: a shifted row has "Paid"/"Refunded" under "Total" and a fulfilment
    word under "Payment Status". Matching on money text missed 14 rows whose
    total was a multi-currency string ("Original currency amount: EUR227.00
    EUR227.00 $259.23") and left them shifted while their neighbours moved.
    """
    if not (payment_status(row[6]) and not payment_status(row[7])):
        return row
    row = list(row)
    row[6], row[7], row[8], row[9] = row[5], row[6], row[7], row[8]
    row[5] = ""                     # Channel was never captured
    row[11] = row[11] or row[13]    # Tags column actually held the address
    row[13] = ""
    return row


# ------------------------------------------------------- Shopify -> columns

def api_row_fields(o, handle):
    """Columns B..O for one Admin API order."""
    cust = o.get("customer") or {}
    name = " ".join(x for x in [cust.get("first_name"), cust.get("last_name")] if x).strip()
    ship = o.get("shipping_address") or {}
    addr = ", ".join(x for x in [ship.get("city"), ship.get("province_code") or ship.get("province"),
                                 ship.get("country_code")] if x)
    items = o.get("line_items") or []
    unfulfilled_names, seen = [], set()
    for li in items:
        # "Product Name (unfulfilled item)": only what is actually outstanding.
        if (li.get("fulfillment_status") or "") in ("", None):
            n = (li.get("name") or "").strip()
            if n and n not in seen:
                seen.add(n)
                unfulfilled_names.append(n)
    qty = sum(int(li.get("quantity") or 0) for li in items)
    ful = o.get("fulfillment_status") or ""
    ship_lines = o.get("shipping_lines") or []
    created = (o.get("created_at") or "")[:10]
    return [
        o.get("name", ""),
        created,
        name or (o.get("email") or ""),
        o.get("email", "") or (cust.get("email") or ""),
        o.get("source_name", ""),
        f"{o.get('total_price','')} {o.get('currency','')}".strip(),
        payment_status(o.get("financial_status")),
        {"": "Unfulfilled", "partial": "Partially fulfilled",
         "fulfilled": "Fulfilled", "restocked": "Restocked"}.get(ful, ful or "Unfulfilled"),
        f"{qty} item" + ("s" if qty != 1 else ""),
        "; ".join(unfulfilled_names),
        addr,
        (ship_lines[0].get("title") if ship_lines else "") or "",
        o.get("tags", ""),
        f"https://admin.shopify.com/store/{handle}/orders/{o.get('id','')}",
    ]


def api_note(o):
    if o.get("cancelled_at"):
        return CANCELLED
    ful = o.get("fulfillment_status") or ""
    if ful == "fulfilled":
        return FULFILLED
    return STILL


def browser_row_fields(r, handle):
    """Columns B..O for one scraped Polaris row (14 cells, see COLUMNS in
    extract_unfulfilled_orders.py)."""
    m = re.search(r"/Order/(\d+)", r.get("gid", ""))
    return [
        r.get("order_number", ""), r.get("date", ""), r.get("customer", ""),
        "", r.get("channel", ""), r.get("total", ""),
        payment_status(r.get("payment_status")) or r.get("payment_status", ""),
        r.get("fulfillment_status", ""), r.get("items", ""),
        "", "", r.get("delivery_method", ""), r.get("tags", ""),
        f"https://admin.shopify.com/store/{handle}/orders/{m.group(1)}" if m else "",
    ]


# ------------------------------------------------------------------ merge

def merge_tab(svc, tab, cfg, dates):
    handle = cfg["handle"]
    existing = svc.spreadsheets().values().get(
        spreadsheetId=SHEET_ID, range=f"'{tab}'!A1:AB").execute().get("values", [])
    rows = [pad(r) for r in existing[1:]]
    by_order = {}
    for r in rows:
        key = (r[1] or "").strip()
        if key:
            by_order[key] = r

    fresh, notes, floor = {}, {}, None

    if cfg["source"] == "api":
        blob = json.loads((ROOT / f"window_api_{handle}.json").read_text(encoding="utf-8"))
        floor = blob["floor"]
        for o in blob["orders"]:
            fresh[o["name"]] = api_row_fields(o, handle)
            notes[o["name"]] = api_note(o)
        # Only unfulfilled orders are new additions; the rest of the window is
        # here purely to say what happened to rows already on the list.
        additions = [o["name"] for o in blob["orders"]
                     if not o.get("cancelled_at")
                     and (o.get("fulfillment_status") or "") in ("", "partial")]
    else:
        # Miyora and Lume Haven have no API credentials, so their rows come from
        # a browser scrape that only runs on the Mac. In GitHub Actions that file
        # is absent: leave the tab exactly as it is rather than failing the run,
        # so the API stores still refresh. The rows keep their last-known values
        # until the Mac next scrapes.
        scrape_path = ROOT / f"unfulfilled_browser_{cfg['slug']}.json"
        if not scrape_path.exists():
            print(f"{tab}: no {scrape_path.name} -- browser scrape has not run "
                  f"on this machine; leaving the tab untouched.")
            return {"refreshed": 0, "added": 0, "resolved": 0, "unverifiable": 0}
        scraped = json.loads(scrape_path.read_text(encoding="utf-8"))
        for r in scraped:
            fresh[r["order_number"]] = browser_row_fields(r, handle)
            notes[r["order_number"]] = STILL
        additions = list(fresh)

    out, stats = [], {"refreshed": 0, "added": 0, "resolved": 0, "unverifiable": 0}

    for name in list(by_order) + [n for n in additions if n not in by_order]:
        old = by_order.get(name)
        row = pad(old) if old else [""] * N
        if old is None:
            row[0] = TODAY_ISO
            stats["added"] += 1

        if name in fresh:
            row[SHOPIFY_COLS] = [new or cur for new, cur in
                                 zip(fresh[name], row[SHOPIFY_COLS])]
            note = notes[name]
            if note is not STILL:
                stats["resolved"] += 1
            else:
                stats["refreshed"] += 1
        elif cfg["source"] == "browser":
            note = GONE
            stats["resolved"] += 1
        else:
            num = order_number(name)
            if floor and num and num < floor:
                # Below the API window: repair the legacy shift, say nothing else.
                row = unshift_clarendale(row)
                note = ""
                stats["unverifiable"] += 1
            else:
                note = GONE
                stats["resolved"] += 1

        rep, upd = dates.get(name, ("", ""))
        row[23], row[24] = rep, upd
        row[25] = note_to_checkin_status(note)
        row[26] = note
        row[27] = TODAY if note else ""
        if old is not None:
            row[MANUAL] = pad(old)[MANUAL]
        out.append(row)

    def sort_key(r):
        n = order_number(r[1])
        return (0, -n) if n is not None else (1, r[1])

    out.sort(key=sort_key)

    svc.spreadsheets().values().clear(spreadsheetId=SHEET_ID, range=f"'{tab}'!A1:AB").execute()
    svc.spreadsheets().values().update(
        spreadsheetId=SHEET_ID, range=f"'{tab}'!A1",
        valueInputOption="RAW", body={"values": [HEADER] + out}).execute()

    print(f"{tab}: {len(existing)-1} -> {len(out)} rows  "
          f"(+{stats['added']} new, {stats['refreshed']} still unfulfilled, "
          f"{stats['resolved']} resolved, {stats['unverifiable']} outside API window)")
    return stats


def main():
    wanted = sys.argv[1:]
    creds = Credentials.from_authorized_user_file(
        TOKEN, ["https://www.googleapis.com/auth/spreadsheets"])
    svc = build("sheets", "v4", credentials=creds)
    dates = chat_dates()
    print(f"supplier-chat dates available for {len(dates)} orders\n")
    for tab, cfg in STORES.items():
        if wanted and tab not in wanted:
            continue
        merge_tab(svc, tab, cfg, dates)


if __name__ == "__main__":
    main()
