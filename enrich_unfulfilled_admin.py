"""
enrich_unfulfilled_admin.py [Tab Name ...] [--limit N]

Fills the cells merge_unfulfilled_sheet.py had to leave blank.

The Admin API cannot see past 60 days without `read_all_orders`, which leaves
~560 older rows on the Raw Unfulfilled sheet with no Checkin columns and, on
Clarendale, no email/channel/delivery method either -- the old scrape never
captured them. This script closes that gap through the admin's own
OrderListData query (admin_session_api.py), which has no window and reaches
all four stores.

The trick is the query's skip flags. admin_session_api.search() sends
skipCustomer/skipShippingAddress = True because all it needed was a status;
sending them False makes the same request return the customer, the shipping
address, the channel (`attribution.displayName`), tags, delivery method,
totals and item count -- everything the sheet's Shopify block wants.

NOT product names. The OrderListData node carries no lineItems at all (checked
both settings of skipAutoSelectUnfulfilledDetails), so "Product Name
(unfulfilled item)" is left alone here and still needs the per-order page that
fill_missing_products.py drives.

Safe to stop and re-run. It targets rows that are still missing something,
writes each chunk back as it goes, and never touches the VA's own columns.
"""
import json
import re
import sys
import time
import urllib.parse
from datetime import date

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from playwright.sync_api import sync_playwright

from admin_session_api import AdminSession, order_to_note
from cdp_session import CdpSession
from checkin_status import note_to_checkin_status
from merge_unfulfilled_sheet import ROOT, SHEET_ID, STORES, N
from payment_status import payment_status

TODAY = date.today().strftime("%d/%m/%Y")
CHUNK = 25          # rows per write-back; also the resume granularity
NEEDS = (25, 4, 5)  # Checkin Status, Email, Channel -- any blank means "try this row"
DATE = 2
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def sheets():
    creds = Credentials.from_authorized_user_file(
        str(ROOT / "token_sheets.json"), ["https://www.googleapis.com/auth/spreadsheets"])
    return build("sheets", "v4", credentials=creds)


def lookup(page, admin, handle, order_name):
    """The admin's own orders search, with the detail flags turned ON."""
    variables = {
        "batchingV2Enabled": False, "ordersFirst": 50, "ordersLast": None,
        "before": None, "after": None, "query": str(order_name).lstrip("#"),
        "sortKey": "PROCESSED_AT", "reverse": True,
        "skipPurchasingEntity": False, "skipBusinessEntity": True,
        "skipCustomer": False, "skipFulfillmentDetails": False,
        "skipShippingAddress": False, "skipAutoSelectUnfulfilledDetails": False,
        "savedViewId": None,
    }
    url = (f"https://admin.shopify.com/api/operations/{admin.hash}/OrderListData/shopify/{handle}"
           f"?operationName=OrderListData&variables={urllib.parse.quote(json.dumps(variables))}")
    res = page.evaluate("""async ([u, tok]) => {
        const r = await fetch(u, {credentials: 'include', headers: {
            'accept': 'application/json', 'content-type': 'application/json', 'x-csrf-token': tok}});
        if (!r.ok) return {error: r.status};
        const j = await r.json();
        return {edges: (((j.data || {}).ordersList || {}).edges || []).map(e => e.node)};
    }""", [url, admin.csrf])
    if res.get("error"):
        raise RuntimeError(f"OrderListData HTTP {res['error']}")
    target = f"#{str(order_name).lstrip('#')}"
    for node in res.get("edges", []):
        if node.get("name") == target:
            return node
    return None


def apply_node(row, node):
    """Write what the admin told us into the Shopify columns, in place.

    Only ever fills or corrects Shopify's own columns (indexes 2..14); the VA
    columns and Date Added are not touched. A field the admin did not return
    leaves the existing cell alone rather than blanking it.
    """
    def put(i, value):
        if value:
            row[i] = value

    cust = node.get("customer") or {}
    addr = node.get("shippingAddress") or {}
    money = ((node.get("currentTotalPriceSet") or {}).get("shopMoney") or {})
    attribution = node.get("attribution") or {}

    put(2, (node.get("createdAt") or "")[:10])
    put(3, " ".join(x for x in [cust.get("firstName"), cust.get("lastName")] if x).strip()
        or " ".join(x for x in [addr.get("firstName"), addr.get("lastName")] if x).strip())
    put(4, node.get("email") or cust.get("email") or "")
    put(5, attribution.get("displayName") or "")
    put(6, f"{money.get('amount','')} {money.get('currencyCode','')}".strip())
    put(7, payment_status(node.get("displayFinancialStatus")))
    ful = (node.get("displayFulfillmentStatus") or "").upper()
    put(8, "Cancelled" if node.get("cancelledAt") else
        {"UNFULFILLED": "Unfulfilled", "PARTIALLY_FULFILLED": "Partially fulfilled",
         "FULFILLED": "Fulfilled"}.get(ful, ful.replace("_", " ").title()))
    qty = node.get("currentSubtotalLineItemsQuantity")
    if qty is not None:
        put(9, f"{qty} item" + ("s" if qty != 1 else ""))
    put(11, ", ".join(x for x in [addr.get("city"),
                                  addr.get("provinceCode"),
                                  addr.get("countryCodeV2")] if x))
    methods = node.get("deliveryMethodsSortedByFulfillmentPriority") or []
    put(12, "; ".join(methods))
    tags = node.get("tags") or []
    put(13, ", ".join(tags))

    note = order_to_note(node)
    row[25] = note_to_checkin_status(note)
    row[26] = note
    row[27] = TODAY
    return row


def col(i):
    """0-based column index -> A1 letter(s)."""
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


class Browser:
    """The admin page, plus the ability to rebuild it when it dies.

    The shared Chrome is used by other jobs at the same time, and a page here
    goes dead ("Target page, context or browser has been closed") after as few
    as 17 lookups. Without recovery the run keeps iterating against a corpse
    and burns the whole round -- 17 rows filled, 548 "unresolved" that were
    never actually looked up. Rebuilding costs one warm-up; not rebuilding
    costs everything after the first failure.
    """

    def __init__(self, session, handle):
        self.session = session
        self.handle = None
        self.page = None
        self.admin = None
        self.rebuild(handle)

    def rebuild(self, handle):
        try:
            if self.page:
                self.page.close()
        except Exception:
            pass
        try:
            self.page = self.session.new_page()
        except Exception:
            self.session.recycle()
            self.page = self.session.new_page()
        self.admin = AdminSession(self.page).warm_up(handle)
        self.handle = handle

    def for_store(self, handle):
        if handle != self.handle:
            self.admin = AdminSession(self.page).warm_up(handle)
            self.handle = handle


def enrich_tab(svc, browser, tab, handle, limit):
    grid = svc.spreadsheets().values().get(
        spreadsheetId=SHEET_ID, range=f"'{tab}'!A1:AB").execute().get("values", [])
    rows = [list(r) + [""] * (N - len(r)) for r in grid[1:]]

    # Also pick up rows whose Date is still the scraped relative text
    # ("Sep 29 at 3:47 pm"). Miyora and Lume Haven have no Shopify API
    # credentials, so their rows never went through the API path that writes a
    # real date -- and a relative date is worse than useless once the year is
    # gone, since "Jan 11" could be either year.
    todo = [i for i, r in enumerate(rows)
            if any(not (r[c] or "").strip() for c in NEEDS)
            or not ISO_DATE.match((r[DATE] or "").strip())]
    if limit:
        todo = todo[:limit]
    print(f"{tab}: {len(rows)} rows, {len(todo)} needing detail")
    if not todo:
        return 0, 0

    filled = missed = 0
    pending = []
    dead = 0
    for n, i in enumerate(todo, 1):
        name = rows[i][1]
        try:
            node = lookup(browser.page, browser.admin, handle, name)
            dead = 0
        except Exception as e:
            # One rebuild, then retry this same row before giving up on it.
            print(f"  [{n}/{len(todo)}] {name} -> {str(e)[:60]}; rebuilding page")
            flush(svc, tab, rows, pending)
            pending = []
            try:
                browser.rebuild(handle)
                node = lookup(browser.page, browser.admin, handle, name)
                dead = 0
            except Exception as e2:
                dead += 1
                missed += 1
                print(f"      recovery failed ({str(e2)[:50]}); row left untouched")
                if dead >= 3:
                    # Chrome itself is gone; the supervisor restarts it and
                    # the next round resumes from the rows still unfilled.
                    print("      three failed recoveries -- stopping this round")
                    break
                continue
        if not node:
            # Nothing to say: a row we could not resolve keeps its cells and
            # its blank Checkin columns rather than gaining a false verdict.
            missed += 1
        else:
            apply_node(rows[i], node)
            pending.append(i)
            filled += 1
        if len(pending) >= CHUNK or n == len(todo):
            flush(svc, tab, rows, pending)
            print(f"  [{n}/{len(todo)}] wrote {len(pending)} rows "
                  f"(filled {filled}, unresolved {missed})", flush=True)
            pending = []
    return filled, missed


def flush(svc, tab, rows, idxs):
    if not idxs:
        return
    data = [{"range": f"'{tab}'!A{i + 2}:{col(N - 1)}{i + 2}", "values": [rows[i]]}
            for i in idxs]
    svc.spreadsheets().values().batchUpdate(
        spreadsheetId=SHEET_ID,
        body={"valueInputOption": "RAW", "data": data}).execute()


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    limit = 0
    for a in sys.argv[1:]:
        if a.startswith("--limit"):
            limit = int(a.split("=")[1]) if "=" in a else 0
    # A bare argument is a tab name. If none of them name a real store every
    # tab gets skipped and the run reports "filled 0 rows" as though there were
    # nothing left to do -- which is how a stray rounds count leaking in from
    # a batch runner kept the Checkin backfill quiet for weeks. Say so instead.
    unknown = [a for a in args if a not in STORES]
    if unknown:
        raise SystemExit(f"unknown tab name(s): {', '.join(unknown)}. "
                         f"Known tabs: {', '.join(STORES)}")
    svc = sheets()
    started = time.time()
    total_f = total_m = 0
    with sync_playwright() as p:
        session = CdpSession(p).connect()
        browser = None
        for tab, cfg in STORES.items():
            if args and tab not in args:
                continue
            if browser is None:
                browser = Browser(session, cfg["handle"])
            browser.for_store(cfg["handle"])
            f, m = enrich_tab(svc, browser, tab, cfg["handle"], limit)
            total_f += f
            total_m += m
        if browser and browser.page:
            browser.page.close()
    print(f"\nfilled {total_f} rows, {total_m} unresolved, "
          f"{(time.time()-started)/60:.1f} min")


if __name__ == "__main__":
    main()
