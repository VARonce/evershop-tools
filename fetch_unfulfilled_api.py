"""
fetch_unfulfilled_api.py [Store Name ...]

Pulls every currently open + unfulfilled order from each store configured in
shopify_api_credentials.json via the Admin API, and dumps one JSON file per
store to unfulfilled_api_<handle>.json.

Replaces the browser scrape (extract_unfulfilled_orders.py) for stores that
have API credentials -- seconds instead of many minutes, and with fields the
Polaris table never exposed: email, shipping address, real line-item names,
and an absolute order date rather than "Today at 4:37 pm".

TWO API QUIRKS THIS SCRIPT EXISTS TO WORK AROUND -- both silently undercount,
which is the failure mode that matters here:

1. `fulfillment_status=unfulfilled` on the LIST endpoint drops rows. Measured
   2026-09-12 on Clarendale: the filtered listing walked its cursor to
   completion at 467 orders, while an unfiltered walk of the same window
   returned 494 unfulfilled ones. So we list everything open and filter in
   Python -- `fulfillment_status` of None (nothing shipped) or "partial"
   (some shipped), which is what the admin UI's "Unfulfilled" filter means.

2. `orders/count.json` does NOT apply the 60-day window but `orders.json`
   DOES. Clarendale reports 899 open orders and hands back 516. The count is
   therefore useless as a completeness check, and the gap is not data loss --
   it is the window. Anything below `floor` is invisible, so this file is a
   complete picture of RECENT unfulfilled orders and says nothing whatever
   about older ones. Callers must merge, never overwrite.
"""
import json
import sys
from pathlib import Path

import requests

from shopify_api import API_VERSION, ShopifyStores, order_number

ROOT = Path(__file__).parent

FIELDS = ("id,name,created_at,processed_at,email,customer,shipping_address,"
          "source_name,total_price,currency,financial_status,fulfillment_status,"
          "line_items,tags,cancelled_at,closed_at,shipping_lines")

# What the admin UI calls "Unfulfilled": nothing shipped, or only some shipped.
UNFULFILLED = (None, "", "partial")


def fetch_open(shop, headers):
    """Every open order the API window exposes, following the Link cursor."""
    url = f"https://{shop}/admin/api/{API_VERSION}/orders.json"
    params = {"status": "open", "limit": 250, "fields": FIELDS}
    out = []
    while True:
        r = requests.get(url, params=params, headers=headers, timeout=60)
        r.raise_for_status()
        batch = r.json().get("orders", [])
        out.extend(batch)
        print(f"    +{len(batch)} (total {len(out)})")
        nxt = None
        for part in r.headers.get("Link", "").split(","):
            if 'rel="next"' in part:
                nxt = part[part.find("<") + 1:part.find(">")]
        if not nxt:
            return out
        url, params = nxt, None


def main():
    wanted = sys.argv[1:]
    stores = ShopifyStores().connect()
    for name, (shop, headers) in stores.sessions.items():
        if wanted and name not in wanted:
            continue
        print(f"  fetching {name}...")
        every = fetch_open(shop, headers)
        orders = [o for o in every if o.get("fulfillment_status") in UNFULFILLED]
        handle = stores.stores[name]["handle"]
        path = ROOT / f"unfulfilled_api_{handle}.json"
        path.write_text(json.dumps({
            "store": name,
            "handle": handle,
            "floor": stores.floors.get(name),
            "open_seen": len(every),
            "orders": orders,
        }, indent=2, ensure_ascii=False), encoding="utf-8")
        nums = [n for n in (order_number(o["name"]) for o in orders) if n]
        dates = sorted(o.get("created_at", "")[:10] for o in orders if o.get("created_at"))
        print(f"  {name}: {len(orders)} unfulfilled of {len(every)} open  "
              f"(#{min(nums)}..#{max(nums)})  {dates[0]}..{dates[-1]}  -> {path.name}\n")


if __name__ == "__main__":
    main()
