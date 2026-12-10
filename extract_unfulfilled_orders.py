"""
extract_unfulfilled_orders.py <store_handle> <output_json>

Connects Playwright to the already-running, already-authenticated Chrome
instance (localhost:9222) and extracts ALL unfulfilled orders from the
given Shopify store by paginating the Orders index table filtered to
fulfillment_status:"unfulfilled".
"""

import json
import sys
from playwright.sync_api import sync_playwright

COLUMNS = [
    "gid", "order_number", "flags", "date", "customer", "fulfill_by",
    "channel", "total", "payment_status", "fulfillment_status", "items",
    "delivery_status", "delivery_method", "tags",
]


def parse_row(cells):
    values = [c.inner_text().strip() for c in cells]
    if len(values) != 14:
        return None
    gid = values[0].replace("Select ", "").strip()
    return dict(zip(COLUMNS, [gid] + values[1:]))


def main():
    store_handle = sys.argv[1]
    out_path = sys.argv[2] if len(sys.argv) > 2 else "unfulfilled_orders_raw.json"
    orders_url = f'https://admin.shopify.com/store/{store_handle}/orders?query=fulfillment_status%3A%22unfulfilled%22'

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp("http://localhost:9222")
        context = browser.contexts[0]
        page = None
        for pg in context.pages:
            if "admin.shopify.com" in pg.url:
                page = pg
                break
        if page is None:
            page = context.new_page()

        page.goto(orders_url, wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(2500)
        print("url:", page.url)
        print("title:", page.title())

        all_orders = []
        seen = set()
        page_num = 1
        consecutive_empty = 0
        while True:
            for _ in range(20):
                rows = page.query_selector_all("[role=row]")
                data_rows = [r for r in rows if len(r.query_selector_all("[role=cell]")) == 14]
                if data_rows:
                    break
                page.wait_for_timeout(500)

            new_this_page = 0
            for row in data_rows:
                cells = row.query_selector_all("[role=cell]")
                record = parse_row(cells)
                if not record or record["gid"] in seen:
                    continue
                seen.add(record["gid"])
                all_orders.append(record)
                new_this_page += 1
            print(f"page {page_num}: +{new_this_page} rows (total {len(all_orders)})")

            next_btn = page.query_selector('button[aria-label="Next"]')
            next_was_disabled = not next_btn or next_btn.is_disabled()
            if new_this_page == 0:
                consecutive_empty += 1
                if next_was_disabled or consecutive_empty >= 5:
                    print("no new rows and next disabled/exhausted -> done")
                    break
            else:
                consecutive_empty = 0
                if next_was_disabled:
                    print("Next button missing/disabled -> done")
                    break
            prev_first_gid = data_rows[0].query_selector_all("[role=cell]")[0].inner_text().strip() if data_rows else None
            next_btn.click()
            for _ in range(20):
                page.wait_for_timeout(500)
                rows2 = page.query_selector_all("[role=row]")
                dr2 = [r for r in rows2 if len(r.query_selector_all("[role=cell]")) == 14]
                if dr2:
                    first_gid = dr2[0].query_selector_all("[role=cell]")[0].inner_text().strip()
                    if first_gid != prev_first_gid:
                        break
            page.wait_for_timeout(800)
            page_num += 1
            if page_num > 40:
                print("safety cap reached (40 pages)")
                break

        print(f"TOTAL unfulfilled orders extracted: {len(all_orders)}")
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(all_orders, f, indent=2, ensure_ascii=False)
        print(f"Saved {out_path}")


if __name__ == "__main__":
    main()
