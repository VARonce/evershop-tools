"""
shopify_api.py

Order lookups through Shopify's Admin API instead of driving the admin UI in
a browser. Same questions the scrapers answered (does this order exist, is it
fulfilled/cancelled, what are its line items), roughly a hundred times faster
and with no Chrome session to keep alive.

Credentials live in shopify_api_credentials.json (gitignored), one entry per
store: handle + client_id + client_secret from that store's custom app. The
client-credentials grant returns a 24h token, so tokens are fetched per run
and never stored.

TWO LIMITS WORTH KNOWING BEFORE TRUSTING A "not found":

1. **The 60-day window.** Without the `read_all_orders` scope, the Admin API
   only returns orders from the last 60 days -- older ones come back as an
   empty list, exactly like an order that never existed. Measured 2026-09-11:
   both configured stores' oldest visible order was dated exactly 60 days
   back. `read_all_orders` is togglable on a custom app's Admin API scopes;
   until it is on, `lookup_order` reports OUTSIDE_WINDOW rather than pretending
   the order is gone.
2. **Only configured stores are searched.** The pipeline covers four stores;
   any store without an entry in the credentials file is simply not consulted,
   which again is not the same as "not found".

`lookup_order` therefore returns one of three things, and callers must keep
them distinct -- conflating any of them with "absent from Shopify" is how you
get a sheet full of confidently wrong notes.
"""

import datetime as dt
import json
from pathlib import Path

import requests

ROOT = Path(__file__).parent
CREDENTIALS_PATH = ROOT / "shopify_api_credentials.json"
API_VERSION = "2025-07"

# Shopify's order-access window for apps lacking `read_all_orders`.
ORDER_WINDOW_DAYS = 60

FOUND = "found"
NOT_FOUND = "not_found"            # searched every configured store, genuinely absent
OUTSIDE_WINDOW = "outside_window"  # too old for the API to return; says nothing either way


def load_stores(path=CREDENTIALS_PATH):
    if not Path(path).exists():
        raise SystemExit(
            f"{path} not found. Create it with one entry per store:\n"
            '  {"stores": {"<Store Name>": {"handle": "...", "client_id": "...", '
            '"client_secret": "..."}}}'
        )
    return json.loads(Path(path).read_text(encoding="utf-8"))["stores"]


def get_token(store):
    """App-specific access token via the client-credentials grant (24h life)."""
    shop = f"{store['handle']}.myshopify.com"
    r = requests.post(
        f"https://{shop}/admin/oauth/access_token",
        json={"client_id": store["client_id"], "client_secret": store["client_secret"],
              "grant_type": "client_credentials"},
        timeout=30,
    )
    r.raise_for_status()
    return shop, r.json()["access_token"]


class ShopifyStores:
    """Authenticated handles for every configured store."""

    def __init__(self, stores=None):
        self.stores = stores if stores is not None else load_stores()
        self.sessions = {}
        self.floors = {}   # store name -> lowest order number the API can see

    def connect(self):
        for name, cfg in self.stores.items():
            shop, token = get_token(cfg)
            headers = {"X-Shopify-Access-Token": token}
            self.sessions[name] = (shop, headers)
            floor = self._oldest_visible_number(shop, headers)
            self.floors[name] = floor
            print(f"  authenticated: {name} ({shop})  oldest visible order: "
                  f"{('#%d' % floor) if floor else 'unknown'}")
        return self

    @staticmethod
    def _oldest_visible_number(shop, headers):
        """The lowest order number the API will return for this store.

        This is the real edge of the 60-day window, and it is a far better test
        than the date the issue was raised in chat: an order placed in June can
        easily be discussed in September, and judging by the chat date labels
        such an order "absent" when the API simply cannot see it. Below this
        number the API's silence means nothing.
        """
        try:
            r = requests.get(
                f"https://{shop}/admin/api/{API_VERSION}/orders.json",
                params={"status": "any", "limit": 1, "order": "id asc", "fields": "name"},
                headers=headers, timeout=30,
            )
            r.raise_for_status()
            orders = r.json().get("orders", [])
            return order_number(orders[0]["name"]) if orders else None
        except Exception:
            return None

    def lookup_order(self, order_name, reported_on=None):
        """Find an order by its name across every configured store.

        Returns (status, store_name, order_dict). `reported_on` (a date) is
        used only to tell OUTSIDE_WINDOW apart from NOT_FOUND when nothing
        matches -- pass it whenever the caller knows roughly when the order
        was raised.
        """
        name = f"#{str(order_name).lstrip('#')}"
        for store_name, (shop, headers) in self.sessions.items():
            r = requests.get(
                f"https://{shop}/admin/api/{API_VERSION}/orders.json",
                params={"name": name, "status": "any",
                        "fields": "id,name,cancelled_at,financial_status,"
                                  "fulfillment_status,created_at,line_items,fulfillments,refunds"},
                headers=headers, timeout=30,
            )
            r.raise_for_status()
            orders = r.json().get("orders", [])
            for o in orders:
                if o.get("name") == name:
                    return FOUND, store_name, o
        # Nothing matched. Decide whether that is meaningful or just blindness.
        n = order_number(name)
        if n is not None:
            floors = [f for f in self.floors.values() if f]
            # Below any configured store's floor, at least one store that could
            # plausibly have held this order is invisible to us -- so silence
            # proves nothing. Prefer "could not look" over "is not there".
            if floors and n < max(floors):
                return OUTSIDE_WINDOW, None, None
        elif reported_on and reported_on < dt.date.today() - dt.timedelta(days=ORDER_WINDOW_DAYS):
            # Non-numeric order name (e.g. Miyora's "#MY3817269") -- fall back
            # to the chat date, which is weak but better than nothing.
            return OUTSIDE_WINDOW, None, None
        return NOT_FOUND, None, None


def order_number(name):
    """Numeric part of an order name, or None if it isn't numeric.

    Not every store numbers orders plainly: Miyora uses names like
    "#MY3817269", which must not be coerced into a number and compared against
    another store's range.
    """
    raw = str(name).lstrip("#").strip()
    return int(raw) if raw.isdigit() else None


def order_to_note(order):
    """Same note vocabulary the browser scraper produced, so both paths feed
    checkin_status.note_to_checkin_status identically.

    Order-level fulfillment_status is not enough on its own. A multi-item order
    reads "fulfilled" once every item has shipped, even if one was refunded
    afterwards, and reads "partial" without saying which item is outstanding --
    so the line items are inspected directly. Checked against real orders:
    #2760212 is fulfilled + partially_refunded (two sizes of one product, one
    refunded), #2851531 is partial with only "Light Grey / XS" unshipped out of
    four items.
    """
    if order.get("cancelled_at"):
        return "Cancelled in Shopify"

    items = order.get("line_items") or []
    outstanding = [li for li in items if (li.get("fulfillable_quantity") or 0) > 0]
    refunded = _refunded_titles(order)
    ful = (order.get("fulfillment_status") or "").lower()

    if outstanding:
        which = "; ".join(item_label(li) for li in outstanding[:3])
        more = f" (+{len(outstanding) - 3} more)" if len(outstanding) > 3 else ""
        if ful == "partial" or (items and len(outstanding) < len(items)):
            return (f"Partially fulfilled in Shopify -- {len(outstanding)} of {len(items)} "
                    f"items still unshipped: {which}{more}")
        return "Still unfulfilled in Shopify"

    if ful == "fulfilled" or (items and not outstanding):
        if refunded:
            return ("Now fulfilled in Shopify, but partially refunded -- refunded: "
                    + "; ".join(refunded[:3]) + " -- please verify")
        return "Now fulfilled in Shopify -- may be resolved, please verify"
    if ful in ("", "restocked"):
        return "Still unfulfilled in Shopify"
    return f"Unclear status in Shopify (fulfillment_status: {ful})"


def item_label(li):
    """Product plus variant -- the variant is the whole point for CJ's issues,
    which are overwhelmingly about size and colour."""
    title = (li.get("title") or li.get("name") or "").strip()
    variant = (li.get("variant_title") or "").strip()
    return f"{title} ({variant})" if variant and variant.lower() != "default title" else title


def _refunded_titles(order):
    out = []
    for rf in order.get("refunds") or []:
        for rli in rf.get("refund_line_items") or []:
            li = rli.get("line_item") or {}
            label = item_label(li)
            if label and label not in out:
                out.append(label)
    return out


def line_item_names(order):
    """Line items as "Product (Variant)", with refunded ones marked.

    Previously this returned bare product titles, so an order with the same
    product in two sizes collapsed to one indistinguishable name and a refunded
    item looked identical to a kept one.
    """
    refunded = set(_refunded_titles(order))
    seen, out = set(), []
    for li in order.get("line_items", []):
        label = item_label(li)
        if not label or label in seen:
            continue
        seen.add(label)
        out.append(f"{label} [refunded]" if label in refunded else label)
    return out


def parse_dmy(s):
    try:
        d, m, y = str(s).split("/")
        return dt.date(int(y), int(m), int(d))
    except Exception:
        return None
