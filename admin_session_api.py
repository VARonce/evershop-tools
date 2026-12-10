"""
admin_session_api.py

Order lookups through the Shopify admin's *own* persisted-GraphQL endpoint,
driven by the Chrome session that is already logged in.

Why this exists, given shopify_api.py already talks to the Admin API:
the official API is limited to the last 60 days without `read_all_orders`, and
only reaches stores we hold credentials for. Two of the four stores
have no credentials at all. Everything it cannot see was falling through to
browser scraping, measured at ~18 minutes per order -- 42 hours for the
backlog. This path has neither limit: orders from May 2026 and Miyora orders
both resolve, at ~0.9s per store-lookup.

It is the same request the orders page itself issues, with the same session
cookies, returning the same JSON the page then renders -- this reads that JSON
instead of screen-scraping the rendered result, which is strictly less work for
Shopify than the browser scraper it replaces.

FRAGILITY -- read before relying on it:
the URL embeds a persisted-query hash tied to an admin release. It is captured
at runtime by watching the admin make its own call, never hardcoded, and a run
aborts loudly if that capture fails rather than silently reporting every order
as missing. Treat this as the fallback for what the documented API cannot
reach, not as the primary path: prefer shopify_api.py wherever it can answer,
because it is documented and stable. Getting `read_all_orders` granted plus
credentials for Miyora and Lume Haven would retire this module entirely.
"""

import json
import time
import urllib.parse
from pathlib import Path

# Last hash observed working, so a run whose live capture fails (a warm tab
# that never re-issues the query) still has something to try instead of
# aborting. Never a substitute for capture -- just a better failure mode.
HASH_CACHE = Path(__file__).parent / "admin_query_hash.json"


def _save_cached_hash(h):
    try:
        HASH_CACHE.write_text(json.dumps({"OrderListData": h, "seen": time.strftime("%Y-%m-%d %H:%M")}),
                              encoding="utf-8")
    except Exception:
        pass


def _load_cached_hash():
    try:
        return json.loads(HASH_CACHE.read_text(encoding="utf-8")).get("OrderListData")
    except Exception:
        return None

WARMUP_URL = "https://admin.shopify.com/store/{handle}/orders?query={query}"

# Fulfillment states Shopify can report, mapped to the same note vocabulary the
# other two paths emit so checkin_status.note_to_checkin_status stays valid
# whichever path filled a row.
UNFULFILLED_STATES = {"UNFULFILLED", "PARTIALLY_FULFILLED", "SCHEDULED", "IN_PROGRESS", "ON_HOLD"}


def order_to_note(node):
    """Same wording as shopify_api.order_to_note / the scraper's flags_to_note."""
    if node.get("cancelledAt"):
        return "Cancelled in Shopify"
    ful = (node.get("ful") or node.get("displayFulfillmentStatus") or "").upper()
    if ful == "FULFILLED":
        return "Now fulfilled in Shopify -- may be resolved, please verify"
    if ful in UNFULFILLED_STATES:
        return "Still unfulfilled in Shopify"
    # e.g. FULFILLMENT_NOT_REQUIRED or RESTOCKED on a non-cancelled order --
    # real states, but they do not answer "is this still outstanding", so say so
    # rather than forcing them into a bucket.
    fin = (node.get("fin") or node.get("displayFinancialStatus") or "")
    return f"Unclear status in Shopify (fulfillment: {ful or 'unknown'}, payment: {fin or 'unknown'})"


class AdminSession:
    """A Playwright page on admin.shopify.com, plus the bits needed to replay
    the orders query it issues."""

    def __init__(self, page):
        self.page = page
        self.hash = None
        self.csrf = None

    def warm_up(self, handle, probe_query="1", timeout_s=45, attempts=3):
        """Load a real orders search and capture the persisted-query hash and
        CSRF token from the admin's own request.

        Retries with a *different* search term each time. The admin will not
        re-issue OrderListData for a search it has already cached, so repeating
        the same probe can capture nothing on a warm tab and look exactly like
        a broken endpoint -- which is how a mid-run recovery failed on
        2026-09-11 after the first attempt had primed the cache.
        """
        for attempt in range(1, attempts + 1):
            captured = {}

            def on_req(r):
                if "/OrderListData/" in r.url and "hash" not in captured:
                    captured["hash"] = r.url.split("/api/operations/")[1].split("/")[0]
                    tok = r.headers.get("x-csrf-token")
                    if tok:
                        captured["csrf"] = tok

            # a query this attempt has not used before, so the admin must ask again
            probe = f"{probe_query}" if attempt == 1 else f"{int(time.time() * 1000) % 10_000_000}"
            self.page.on("request", on_req)
            try:
                self.page.goto(WARMUP_URL.format(handle=handle, query=probe),
                               wait_until="domcontentloaded", timeout=60000)
                deadline = time.time() + timeout_s
                while time.time() < deadline:
                    self.page.wait_for_timeout(1000)
                    if "hash" in captured and "csrf" in captured:
                        break
            except Exception as e:
                print(f"  [warm-up attempt {attempt} navigation failed: {str(e)[:70]}]", flush=True)
            finally:
                try:
                    self.page.remove_listener("request", on_req)
                except Exception:
                    pass

            if captured.get("hash"):
                self.hash = captured["hash"]
                self.csrf = captured.get("csrf", "")
                _save_cached_hash(self.hash)
                return self
            print(f"  [warm-up attempt {attempt}/{attempts} captured nothing; retrying "
                  f"with a fresh search term]", flush=True)

        # Last resort: a hash that worked before. Still verified against a live
        # request below by the caller's first lookup -- and if Shopify has moved
        # on, that surfaces as an HTTP error, not as silent "not found" rows.
        cached = _load_cached_hash()
        if cached:
            print(f"  [falling back to the last known-good hash {cached[:16]}...]", flush=True)
            self.hash = cached
            self.csrf = self._csrf_from_page()
            return self

        raise SystemExit(
            "Could not capture the admin's OrderListData query hash.\n"
            "That hash changes with Shopify admin releases and is deliberately not\n"
            "hardcoded -- without it every lookup would wrongly report 'not found'.\n"
            "Check that the CDP Chrome is logged into the Shopify admin, then retry."
        )

    def _csrf_from_page(self):
        try:
            return self.page.evaluate(
                """() => {
                    const m = document.querySelector('meta[name="csrf-token"]');
                    return m ? m.content : '';
                }"""
            ) or ""
        except Exception:
            return ""

    def search(self, handle, query):
        """Replay the orders search for one store. Returns a list of nodes."""
        variables = {
            "batchingV2Enabled": False, "ordersFirst": 50, "ordersLast": None,
            "before": None, "after": None, "query": str(query),
            "sortKey": "PROCESSED_AT", "reverse": True,
            "skipPurchasingEntity": False, "skipBusinessEntity": True,
            "skipCustomer": True, "skipFulfillmentDetails": False,
            "skipShippingAddress": True, "skipAutoSelectUnfulfilledDetails": True,
            "savedViewId": None,
        }
        url = (f"https://admin.shopify.com/api/operations/{self.hash}/OrderListData/shopify/{handle}"
               f"?operationName=OrderListData&variables={urllib.parse.quote(json.dumps(variables))}")
        res = self.page.evaluate("""async ([u, tok]) => {
            const r = await fetch(u, {credentials: 'include', headers: {
                'accept': 'application/json', 'content-type': 'application/json', 'x-csrf-token': tok}});
            if (!r.ok) return {error: r.status};
            const j = await r.json();
            const edges = (((j.data || {}).ordersList || {}).edges) || [];
            return {orders: edges.map(e => ({
                name: e.node.name, cancelledAt: e.node.cancelledAt,
                ful: e.node.displayFulfillmentStatus, fin: e.node.displayFinancialStatus,
                created: e.node.createdAt,
                items: ((((e.node.lineItems || {}).edges) || []).map(li => (li.node || {}).title).filter(Boolean)),
            }))};
        }""", [url, self.csrf])
        if res.get("error"):
            raise RuntimeError(f"OrderListData HTTP {res['error']} for {handle}")
        return res.get("orders", [])

    def find(self, order_name, stores):
        """First store containing this exact order name. -> (store, node) or (None, None)."""
        target = f"#{str(order_name).lstrip('#')}"
        for store_name, handle in stores.items():
            for node in self.search(handle, str(order_name).lstrip("#")):
                if node.get("name") == target:
                    return store_name, node
        return None, None
