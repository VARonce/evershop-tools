"""
fetch_window_api.py [Store Name ...]

Pulls EVERY order the Admin API window exposes (status=any) for each store in
shopify_api_credentials.json, to window_api_<handle>.json.

Why every order and not just the unfulfilled ones: refreshing the Raw
Unfulfilled sheet has to answer two questions, not one -- "what is unfulfilled
now" and "what happened to the rows already in the sheet". The second needs
orders that are no longer unfulfilled, including cancelled and archived ones
that `status=open` deliberately hides. One bulk walk answers both and costs a
few seconds; the alternative was ~440 single-order lookups.

Both quirks documented in fetch_unfulfilled_api.py apply here too -- most
importantly the 60-day window, so `floor` is recorded and anything below it is
simply not knowable from this file.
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


def fetch_all(shop, headers):
    url = f"https://{shop}/admin/api/{API_VERSION}/orders.json"
    params = {"status": "any", "limit": 250, "fields": FIELDS}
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
        print(f"  fetching {name} (full window)...")
        orders = fetch_all(shop, headers)
        handle = stores.stores[name]["handle"]
        nums = [n for n in (order_number(o["name"]) for o in orders) if n]
        path = ROOT / f"window_api_{handle}.json"
        path.write_text(json.dumps({
            "store": name, "handle": handle,
            "floor": min(nums) if nums else stores.floors.get(name),
            "orders": orders,
        }, indent=2, ensure_ascii=False), encoding="utf-8")
        dates = sorted(o.get("created_at", "")[:10] for o in orders if o.get("created_at"))
        print(f"  {name}: {len(orders)} orders  (#{min(nums)}..#{max(nums)})  "
              f"{dates[0]}..{dates[-1]}  -> {path.name}\n")


if __name__ == "__main__":
    main()
