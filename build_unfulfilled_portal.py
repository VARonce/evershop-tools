"""
build_unfulfilled_portal.py [--out PATH]

Builds the unfulfilled agent review portal from the Raw Unfulfilled
sheet: one page holding every column for all ~2,200 orders, plus a proposed
message to the supplier and a proposed email to the customer that can each be
copied with one click.

Both drafts are composed from THAT ORDER'S OWN DATA -- its Shopify state,
supplier, tracking and the last thing the supplier actually said -- and follow
the phrasing the VAs already use with WIIO and CJ, taken from the real After
Sale threads ("Please help confirm the correct address", "Tracking stuck in
transit since <date>. Please check.").

Nothing here is sent anywhere. It is a review surface: read the order, copy the
draft, send it yourself.
"""
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

ROOT = Path(__file__).parent
from config import SHEET_ID, AGENT_NAME, PAGE_PASSWORD
TABS = ["Clarendale", "Lark & Clover", "Miyora", "Lume Haven"]

# Each store's own storefront, resolved from its myshopify redirect. Parcel
# Panel serves the customer-facing tracking page at /apps/parcelpanel?nums=…
# on the store's own domain -- that is the page the customer already sees, so
# the email should point there rather than at a courier site or 17track.
STOREFRONT = {
    "Clarendale": "https://clarendale.co",
    "Lark & Clover": "https://larkandclover.com",
    "Miyora": "https://miyora.jp",
    "Lume Haven": "https://lumehaven.co",
}


PHT = timezone(timedelta(hours=8))

# The files each pipeline stage leaves behind, and the label the tool shows.
# Their modification time is the honest answer to "how old is this really".
SOURCES = {
    "Shopify": "window_api_9diuiu-es.json",
    "WIIO after sale": "portal/wiio_aftersale.json",
    "WIIO tracking": "portal/wiio_tracking.json",
    "CJ": "portal/cj_api_orders.json",
    "Tracking (Parcel Panel)": "portal/lastmile.json",
}


def source_ages():
    out = {}
    now = datetime.now(timezone.utc)
    for label, rel in SOURCES.items():
        f = ROOT / rel
        if not f.exists():
            out[label] = {"when": "never run", "age_hours": None}
            continue
        when = datetime.fromtimestamp(f.stat().st_mtime, timezone.utc)
        out[label] = {
            "when": when.astimezone(PHT).strftime("%d %b %Y %H:%M") + " PHT",
            "age_hours": round((now - when).total_seconds() / 3600, 1),
        }
    return out


def tracking_link(store, number, real_url=""):
    """The link a customer follows, preferring the one Parcel Panel issued.

    `real_url` is the tokenised `tracking_link` from Parcel Panel's own API:
    the exact URL the store's tracking page hands the buyer. The constructed
    `/apps/parcelpanel?nums=` form below is a guess at the storefront's routing
    and stays only as a fallback for the two stores with no Parcel Panel key.
    """
    if real_url:
        return real_url
    base = STOREFRONT.get(store)
    return f"{base}/apps/parcelpanel?nums={number}" if base and number else ""
OUT = ROOT / "cf-pages" / "unfulfilled" / "index.html"

# Values written by fill_blanks_explicit.py -- real statements, but not content
# a draft should quote back at a supplier or a customer.
PLACEHOLDER = re.compile(
    r"^(No |Not |WIIO after-sale record on file)", re.I)


def real(v):
    v = (v or "").strip()
    return "" if not v or PLACEHOLDER.match(v) else v


# Two kinds of junk have been seen sitting in the Product Name column ahead of
# the real item: the admin page's status/tag line scraped as though it were a
# product ("CanceledRefundedUnfulfilledArchived"), and a bare price cell
# ("£17.99 GBP"). Both reached customer_draft() and produced "I'd much rather
# get you the CanceledRefundedUnfulfilledArchived"; the second even smuggled the
# word "Refunded" past a reader's eye and into the no-refund check. Naming the
# item wrongly to a buyer is worse than not naming it, so a segment that is only
# status words or only money is not a product name.
STATUS_WORDS = (r"Canceled|Cancelled|Refunded|Partially refunded|Unfulfilled|"
                r"Fulfilled|Partially fulfilled|Archived|Paid|Unpaid|Pending|"
                r"Payment pending|Partially paid|Expired|Voided|Authorized|"
                r"Overdue|Chargeback lost|Disputed|Removed|Scheduled|On hold|"
                r"Refund pending")
FLAGS_BLOB = re.compile(rf"^(?:\s*(?:{STATUS_WORDS}))+$", re.I)
MONEY_ONLY = re.compile(r"^[^\w]*[\d.,]+\s*[A-Z]{0,3}$")


def is_product_name(segment):
    s = (segment or "").strip()
    return bool(s) and not FLAGS_BLOB.match(s) and not MONEY_ONLY.match(s)


# The outcome tag the tool filters on. Four values, not three: an order that
# was cancelled is not "solved", and calling it so in a filter the team works
# from would hide 183 orders that still owe the customer something.
#
# REPLACED means the replacement actually went out. A replacement that has been
# agreed but not yet shipped stays UNFULFILLED, because that is what it still
# is to the buyer waiting on it.
REPLACEMENT_SIGNAL = re.compile(
    r"replacement|re-?ship|re-?send|resent|shipped again|send .{0,12}new one", re.I)

RESOLVED_CHECKINS = ("Fulfilled", "No longer unfulfilled")


def replacement_agreed(o):
    blob = " ".join(str(o.get(k) or "") for k in
                    ("order_status", "case_type", "case_result", "last_msg", "our_ask"))
    return bool(REPLACEMENT_SIGNAL.search(blob))


def outcome_tag(o):
    checkin = (o.get("checkin") or "").strip()
    if checkin == "Cancelled":
        return "CANCELLED"
    if checkin in RESOLVED_CHECKINS:
        return "REPLACED" if replacement_agreed(o) else "SOLVED"
    return "UNFULFILLED"


def first_product(name):
    n = real(name)
    if not n:
        return "your item"
    for seg in n.split(";"):
        head = seg.split(" - ")[0].strip()
        if is_product_name(head):
            return head
    return "your item"


# What the supplier's last message was actually asking for, and what a reply
# to it should say. Ordered most specific first -- "we have cancelled this
# order" must not be read as the generic "ok".
#
# These patterns come from the real After Sale threads, not invented: 122 of
# the 696 messages are some form of "Order has been cancelled", and the next
# biggest groups are a request to confirm a substitute and a request to go back
# to the customer.
SUPPLIER_INTENTS = [
    ("cancelled", (r"\bcancel", ),
     "Thanks for confirming {num} is cancelled. I'll refund the customer today. "
     "Please make sure nothing ships against this order."),
    ("out_of_stock", (r"out of stock", r"no stock", r"sold out"),
     "Thanks for letting us know {num} is out of stock. I'll go back to the customer "
     "with the options and confirm whether they want a substitute or a refund. "
     "Please hold the order until I come back to you."),
    ("confirm_with_customer", (r"after the customer replies", r"waiting for a response",
                               r"confirm if you can accept", r"similar (style|product)",
                               r"acceptable", r"please confirm whether"),
     "Understood. I'll check with the customer and come back to you as soon as I "
     "have their answer on {num}. Please keep the order on hold in the meantime."),
    ("need_address", (r"address", r"zip", r"post ?code", r"house number", r"street"),
     "Thanks, I'll confirm the address details with the customer and send them over "
     "for {num} as soon as I have them. Please hold the order until then."),
    ("will_fulfil", (r"fulfill", r"fulfil", r"will ship", r"ship (this|the) order",
                     r"ship .*asap"),
     "Thanks for picking {num} up. Could you send the tracking number once it ships? "
     "The customer is waiting on an update."),
    # "held" is the common form and is NOT a suffix of "hold" -- the first
    # pattern here missed 30-odd "we have held on the order" replies.
    ("on_hold", (r"\bheld\b", r"\bhold(ed|ing|s)?\b", r"on hold"),
     "Thanks for holding {num}. I'll confirm with the customer and let you know "
     "whether to ship or cancel."),
    ("shipped", (r"has been shipped", r"already shipped", r"in transit", r"tracking number is"),
     "Thanks. Tracking on {num} still isn't updating for the customer, could you check "
     "with the courier and confirm it's moving?"),
    # A QUESTION about cancelling is not a confirmation that it was cancelled.
    # "Do we need to cancel this one too?" was being answered with "thanks for
    # confirming it is cancelled", which is the wrong reply to send a supplier.
    ("asked_us", (r"\?\s*$", r"\?", r"\bdo we\b", r"\bshould we\b",
                  r"please advise", r"let us know"),
     "Thanks, let me check on {num} and come back to you with an answer shortly."),
]


def _is_question(msg):
    """The supplier is asking us something rather than telling us something."""
    return "?" in msg or bool(re.search(r"\b(do we|should we|please advise|please confirm whether)\b", msg))


def we_asked_for_hold(o):
    """Did the hold come from us, or from the supplier's own problem?

    It changes the reply completely. If we asked them to hold, the right
    message closes our own loop ("that was our request, here's the decision").
    If they held it because something was wrong at their end, the right message
    asks them what they need.
    """
    ask = (o.get("our_ask") or "").lower()
    return bool(re.search(r"\b(hold|wait|pause|don'?t ship|do not ship)\b", ask))


def reply_to_supplier(o):
    """A reply to the supplier's own last message, in the context of the thread.

    The earlier drafts read only the last line, which is how "we have held on
    the order" turned into a generic chase for tracking, the hold was our own
    request two messages earlier.
    """
    msg = real(o["last_msg"]).lower()
    ctype = (o.get("case_type") or "").strip()
    num = o["order"]

    # An on-hold order is answered from WHY it is on hold, not from the word.
    if msg and re.search(r"\b(held|hold(ed|ing|s)?)\b", msg) and not _is_question(msg):
        if we_asked_for_hold(o):
            return (f"Thanks for holding {num}, which was at our request. I'm waiting on "
                    f"the customer now and will confirm whether to ship or cancel as soon "
                    f"as they reply.")
        if ctype == "Out Of Stock":
            return (f"Thanks for holding {num}. As it's out of stock, could you confirm "
                    f"whether a restock date is realistic, or whether we should cancel and "
                    f"refund? I'll put the options to the customer either way.")
        return (f"Thanks for holding {num}. Could you confirm what you need from us to "
                f"release it? If it can't ship, tell me and I'll cancel and refund the "
                f"customer.")

    if not msg:
        return None
    for name, patterns, template in SUPPLIER_INTENTS:
        if not any(re.search(p, msg) for p in patterns):
            continue
        if name in ("cancelled", "shipped", "on_hold", "will_fulfil") and _is_question(msg):
            continue
        return template.format(num=num)
    return None


def supplier_draft(o):
    """What to send CJ / WIIO about this order, in the VAs' own register."""
    # PayPal still processing the payment: the order must not be fulfilled yet,
    # so there is nothing to chase the supplier for (Portal Feedback, #2780586).
    if (o.get("payment") or "").strip().lower() == "pending":
        return (f"No message to the supplier yet. The payment for {o['order']} is still "
                f"processing in PayPal, so wait until it is successful before this "
                f"order is fulfilled.")
    answer = reply_to_supplier(o)
    if answer:
        return answer

    num, when = o["order"], real(o["date"])
    track = real(o["tracking"])
    ful = o["fulfillment"]
    status = o["order_status"]

    # An open case says what the order is actually stuck on even when the
    # supplier has not written back yet, chasing for tracking on an order
    # WIIO has already flagged out of stock reads as not listening.
    by_case = {
        "Out Of Stock": (f"{num} is flagged out of stock on your side. Is a restock "
                         f"realistic, and by when? If not, confirm and we'll cancel and "
                         f"refund the customer."),
        "Cancel order": (f"Please confirm {num} is cancelled and that nothing will ship, "
                         f"so I can refund the customer."),
        "Confirm Order Information": (f"We're confirming the delivery details with the "
                                      f"customer for {num} and I'll send them across as "
                                      f"soon as they reply. Please hold until then."),
        "Send the wrong product": (f"The wrong item was sent on {num}. Please confirm "
                                   f"whether you'll ship a replacement or refund, and by "
                                   f"when, so I can tell the customer."),
        "No tracking information": (f"{num} still has no tracking information. Could you "
                                    f"check with the courier and confirm it's moving? The "
                                    f"customer is asking."),
    }
    cased = by_case.get((o.get("case_type") or "").strip())
    if cased:
        return cased

    if "Trash" in status:
        return (f"Order {num} is sitting in Trash on your side and has not been "
                f"processed. The customer has paid and is waiting. Please recreate "
                f"or release it and confirm the shipping date. Thanks.")
    if o["checkin"] == "Cancelled":
        return (f"Order {num} shows as cancelled on Shopify. Please confirm it will "
                f"not be shipped and that nothing further is charged. Thanks.")
    if track and ful in ("Partially fulfilled", "Fulfilled"):
        return (f"Tracking {track} for order {num} has not updated. Please check with "
                f"the courier and let us know the current status. The customer is "
                f"asking about the order. Thanks.")
    if not track:
        placed = f" placed on {when}" if when else ""
        return (f"Order {num}{placed} still has no tracking number. Could you please "
                f"let us know why and ship it as soon as possible? The customer is "
                f"asking about the order. Thanks.")
    return (f"Please confirm the current status of order {num} (tracking {track}). "
            f"The customer is waiting on an update. Thanks.")


# Words and phrasings that would tell a customer their order is drop-shipped.
# Checked against every generated customer email at build time: a draft that
# trips this is a bug that would otherwise go out to a real buyer, and a
# reviewer skimming 98 tickets will not reliably catch it by eye.
BANNED_FROM_CUSTOMER = [
    "supplier", "freight forwarder", "dropship", "drop-ship",
    "sumai", "wiio", "shipping partner", "fulfilment partner",
    "fulfillment partner", "vendor", "arrived in your country",
    "local tracking number", "overseas", "post office", "customs",
    # The supplier's deadline is a destruction date. The customer gets the DATE,
    # framed as how long we will hold the parcel to reship it -- never the word:
    # it reads as a threat, and it says the parcel is in somebody else's depot.
    "destroy", "destroyed", "destruction",
]
# "warehouse" on its own is NOT a tell -- a shop has a warehouse, and the SOP's
# own returned-parcel emails say "returned to our warehouse". What gives the
# game away is WHOSE warehouse: "overseas warehouse" is the supplier's, and
# "overseas" above already catches it.


# A refund is never OFFERED to the customer. The reply's job is to carry the
# solution -- a redelivery, a replacement, a reserved restock, a close
# alternative -- and to persuade them to take it. Refunding is a decision the
# team makes when the solution has failed, not a menu option handed over at
# first contact; offering it turns a recoverable order into a lost one.
NEVER_OFFER_TO_CUSTOMER = ["refund", "money back", "cancel your order"]


def customer_leaks(text):
    """(rule, offending words) for anything a customer email must not contain."""
    low = (text or "").lower()
    found = []
    hits = [w for w in BANNED_FROM_CUSTOMER if w in low]
    if hits:
        found.append(("it would tell the buyer the order is drop-shipped", hits))
    hits = [w for w in NEVER_OFFER_TO_CUSTOMER if w in low]
    if hits:
        found.append(("a refund must never be offered -- the reply carries the "
                      "solution and persuades the customer to take it", hits))
    return found



def customer_draft(o):
    """A reply the agent can send the buyer.

    Governed by the customer-email rules (see
    BANNED_FROM_CUSTOMER / NEVER_OFFER_TO_CUSTOMER above):

    * never hint that fulfilment is outsourced;
    * **never offer a refund** -- carry the actual solution (redelivery,
      replacement, a reserved restock, the closest in-stock alternative) and
      persuade the customer to take it. A refund is what the team decides when
      the solution fails, not a menu option at first contact;
    * positive scripting without false hope: lead with what IS happening and
      what I am doing, and never invent a ship date, delivery window or
      restock date;
    * one ask per message; no dashes.

    `customer_leaks()` runs over every generated draft at build time and fails
    the build, because a reviewer skimming thousands of drafts will not catch a
    leak by eye.
    """
    name = real(o["customer"]).split(" ")[0] or "there"
    num, product = o["order"], first_product(o["product"])
    track = real(o["tracking"])
    ctype = (o.get("case_type") or "").strip()
    last = real(o["last_msg"]).lower()
    offered_substitute = bool(re.search(r"similar (style|product)|acceptable|as shown in the picture", last))

    # A resolved order still owes the customer a message: they were last told
    # it was delayed and have heard nothing since. These come FIRST, ahead of
    # every problem branch, because the problem is over and a draft apologising
    # for a delay that has ended reads as though nobody looked.
    #
    # The tracking rule holds here exactly as everywhere else: only a last-mile
    # number is ever quoted, and when there isn't one the message promises the
    # tracking rather than inventing it.
    tag = outcome_tag(o)
    if tag in ("SOLVED", "REPLACED"):
        lm = real(o.get("lastmile"))
        carrier = real(o.get("lastmile_carrier"))
        via = f" with {carrier}" if carrier else ""
        link = o.get("track_link") or tracking_link(o["store"], lm)
        if lm:
            follow = (f"Your tracking number is {lm}{via}."
                      + (f"\n\nYou can follow it here: {link}" if link else ""))
        else:
            follow = ("Your tracking is activating now and I'll send it over the "
                      "moment it's live, so you won't need to chase it.")
        if tag == "REPLACED":
            return (f"Hi {name},\n\nGood news on order {num}. Your replacement "
                    f"{product} is on its way to you, and there's nothing you need "
                    f"to send back.\n\n{follow}\n\nThank you for bearing with me "
                    f"while I got this sorted, and sorry again for the trouble."
                    f"\n\nBest regards")
        return (f"Hi {name},\n\nGood news on order {num}. Your {product} is on its "
                f"way.\n\n{follow}\n\nThank you for your patience while this one "
                f"got moving. If anything at all looks off when it arrives, reply "
                f"here and I'll take care of it.\n\nBest regards")

    if o["checkin"] == "Cancelled":
        return (f"Hi {name},\n\nThanks for your patience with order {num}. I've had to "
                f"stop this one before it shipped, and I'd much rather get you the "
                f"{product} than leave you empty handed.\n\nI can put a fresh order "
                f"through for you right away. Just reply to confirm and I'll get it "
                f"moving today.\n\nBest regards")

    if offered_substitute:
        return (f"Hi {name},\n\nThanks for waiting on order {num}. The {product} isn't "
                f"available in that exact style, but we have a very close alternative "
                f"that I think you'll actually prefer. Same fit and finish, and it's "
                f"ready to go out today.\n\nShall I send you a photo so you can see it "
                f"for yourself? Say the word and it's on its way.\n\nBest regards")

    # The team's own wording from the Portal Feedback tab (#2780551), plus the
    # "offer other colors or alternative if available" ask (#2776577). The old
    # "reserved one from the next batch" promised stock the supplier had already
    # cancelled, and was marked Inaccurate seven times.
    if ctype == "Out Of Stock":
        return (f"Dear Customer,\n\nI hope you’re doing well.\n\nThank you for your "
                f"patience regarding order {num} for the {product}.\n\nWe’d like to "
                f"provide you with an important update. Unfortunately, the item you "
                f"ordered is currently out of stock.\n\nWe understand how disappointing "
                f"it can be when an item you selected is unavailable. As an alternative, "
                f"we’d be happy to offer you 120% store credit based on the value of "
                f"the unavailable item, which you can use toward another purchase from "
                f"our store. If this item is available in another color, or there is a "
                f"similar alternative you’d prefer, we’d also be happy to arrange "
                f"that for you.\n\nPlease let us know if you would like us to arrange "
                f"the 120% store credit, and we’ll be happy to assist you promptly."
                f"\n\nThank you for your understanding and patience. We look forward to "
                f"hearing from you.\n\nWarm regards,\n{AGENT_NAME}\nCustomer Service Specialist")

    if ctype in ("Send the wrong product", "Item has arrived at destination country "
                                            "but unsuccessful delivery"):
        return (f"Hi {name},\n\nThanks for flagging this on order {num}. I'm putting it "
                f"right: I've arranged a replacement {product} to go out to you, and "
                f"you don't need to send anything back.\n\nI'll send your tracking as "
                f"soon as it's moving. Sorry for the trouble, and thank you for "
                f"bearing with me.\n\nBest regards")

    if ctype == "Confirm Order Information":
        return (f"Hi {name},\n\nThanks for your order {num}. I want to make sure it "
                f"reaches you first time.\n\nCould you confirm your full delivery "
                f"address, including street number, apartment or unit, and postcode? As "
                f"soon as I have it, your order goes straight out.\n\nBest regards")

    # ONLY a last-mile number ever goes to a customer: the first leg returns
    # nothing on the carrier the buyer will actually try.
    quote = real(o.get("lastmile"))
    carrier = real(o.get("lastmile_carrier"))
    via = f" with {carrier}" if carrier else ""
    link = o.get("track_link") or tracking_link(o["store"], quote)
    where = f"\n\nYou can follow it here: {link}" if link else ""
    if quote:
        return (f"Hi {name},\n\nGood news, your {product} is on its way. Your tracking "
                f"number is {quote}{via}.{where}\n\nTracking can take a little while to "
                f"show its first scan, and updates sometimes pause in transit. I'm "
                f"keeping an eye on it from this end and will let you know the moment "
                f"anything changes.\n\nThanks again for your order.\n\nBest regards")

    if track:
        return (f"Hi {name},\n\nGood news, your {product} is on its way.\n\nYour "
                f"tracking number is still activating, which usually takes a day or so "
                f"to appear. I'm watching for it and will send it straight over the "
                f"moment it's live, so you don't need to chase it.\n\nThanks again for "
                f"your order.\n\nBest regards")

    return (f"Hi {name},\n\nThanks for your patience with order {num}. It hasn't gone "
            f"out yet, and I've picked it up personally to get it moving.\n\nI'll send "
            f"your tracking the moment it's on its way, so you won't need to chase it. "
            f"Thank you for bearing with me on this one.\n\nBest regards")


def main():
    out = Path(sys.argv[sys.argv.index("--out") + 1]) if "--out" in sys.argv else OUT
    creds = Credentials.from_authorized_user_file(
        str(ROOT / "token_sheets.json"), ["https://www.googleapis.com/auth/spreadsheets"])
    svc = build("sheets", "v4", credentials=creds)

    # The supplier thread, not just its last line. WIIO's After Sale record
    # carries what WE asked (ProblemDescription), what THEY answered
    # (WiioFeedback) and WIIO's own categorisation (QuestionType) -- which is
    # what tells you whether a hold was our request or their stock problem.
    # CJ's own record, straight from their Open API -- works even while the CJ
    # web login is frozen, and carries the DP… code a VA pastes into CJ search.
    # Full shipping addresses. The sheet only ever carried "city, state,
    # country" -- enough to eyeball, useless to paste into a courier form or a
    # supplier message, which is what the agent actually needs.
    full_addr = {}
    for handle in ("9diuiu-es", "jzkmeu-sn"):
        wp = ROOT / f"window_api_{handle}.json"
        if not wp.exists():
            continue
        for order in json.loads(wp.read_text(encoding="utf-8"))["orders"]:
            a = order.get("shipping_address") or {}
            if not a.get("address1"):
                continue
            parts = [a.get("name"), a.get("address1"), a.get("address2"),
                     " ".join(x for x in [a.get("city"), a.get("province"), a.get("zip")] if x),
                     a.get("country"), a.get("phone")]
            full_addr[order["name"]] = ", ".join(x.strip() for x in parts if x and x.strip())

    # Last-mile numbers from 17track. The customer email must quote the local
    # carrier's number -- the supplier's YT…/SF…/LP… returns nothing on USPS or
    # Canada Post, which is the number the customer will actually try.
    lm_path = ROOT / "portal" / "lastmile.json"
    lastmile = json.loads(lm_path.read_text(encoding="utf-8")) if lm_path.exists() else {}

    cj_path = ROOT / "portal" / "cj_api_orders.json"
    cj_api = json.loads(cj_path.read_text(encoding="utf-8")) if cj_path.exists() else {}

    asl_path = ROOT / "portal" / "wiio_aftersale.json"
    aftersale = json.loads(asl_path.read_text(encoding="utf-8")) if asl_path.exists() else {}

    orders, header = [], None
    for tab in TABS:
        grid = svc.spreadsheets().values().get(
            spreadsheetId=SHEET_ID, range=f"'{tab}'!A1:AD").execute().get("values", [])
        header = grid[0]
        for r in grid[1:]:
            row = list(r) + [""] * (30 - len(r))
            o = {
                "store": tab, "added": row[0], "order": row[1], "date": row[2],
                "customer": row[3], "email": row[4], "channel": row[5], "total": row[6],
                "payment": row[7], "fulfillment": row[8], "items": row[9],
                "product": row[10], "address": row[11], "delivery": row[12],
                "tags": row[13], "url": row[14], "supplier": row[15],
                "order_status": row[16], "link": row[17], "tracking": row[18],
                "note": row[19], "last_msg": row[20], "emailed": row[21],
                "informed": row[22], "reported": row[23], "updated": row[24],
                "checkin": row[25], "checkin_note": row[26], "checked": row[27],
                "answered": row[28], "answered_on": row[29],
            }
            lm = lastmile.get(row[1]) or {}
            o["lastmile"] = (lm.get("lastmile") or "").strip()
            o["lastmile_carrier"] = (lm.get("carrier") or "").strip()
            o["full_address"] = full_addr.get(row[1], "")
            cj = cj_api.get(row[1]) or {}
            o["cj_code"] = (cj.get("cjOrderId") or "").strip()
            o["cj_status"] = (cj.get("orderStatus") or "").strip()
            o["cj_tracking"] = (cj.get("trackNumber") or "").strip()
            o["cj_tracking_url"] = (cj.get("trackingUrl") or "").strip()

            case = aftersale.get(row[1]) or {}
            o["our_ask"] = (case.get("ProblemDescription") or "").strip()
            o["case_type"] = (case.get("QuestionType") or "").strip()
            o["case_result"] = (case.get("ProcessResult") or "").strip()
            # Supplier messages are signed; the customer emails are not, because
            # those go out under the store's own name from Re:amaze.
            o["track_link"] = tracking_link(
                tab, real(o.get("lastmile")) or real(o.get("tracking")),
                (lm.get("track_url") or "").strip())
            o["ship_status"] = (lm.get("status_label") or "").strip()
            o["delivered_on"] = (lm.get("delivered_on") or "").strip()
            o["to_supplier"] = supplier_draft(o).rstrip() + "\n\n-" + AGENT_NAME
            o["tag"] = outcome_tag(o)
            o["to_customer"] = customer_draft(o)
            orders.append(o)

    # Fail the build rather than publish a draft that would tell a buyer the
    # order is drop-shipped, or offer them a refund. A reviewer skimming ~4,000
    # generated drafts will not catch either by eye.
    leaks = []
    for o in orders:
        for rule, words in customer_leaks(o["to_customer"]):
            leaks.append((o["order"], rule, words))
    if leaks:
        shown = "\n".join(f"  {n}: {r} -> {w}" for n, r, w in leaks[:12])
        raise SystemExit(
            f"{len(leaks)} customer drafts break the rules and were NOT published:\n"
            f"{shown}\n\nFix customer_draft(); see feedback-customer-email-tone.")
    print(f"{len(orders)} customer drafts pass the leak + no-refund checks")

    orders.sort(key=lambda o: (o["checkin"] != "Still unfulfilled", o["store"],
                               -(int(re.sub(r"\D", "", o["order"]) or 0))))

    # Data lives in its own file so the page's Refresh button can pull the
    # latest without a rebuild -- and so the shell stays a few KB instead of
    # carrying ~3.7 MB of orders inline.
    out.parent.mkdir(parents=True, exist_ok=True)
    data_path = out.parent / "data.json"
    # Always stamped in Philippine time, whoever built it. This runs both on
    # the Mac (already PHT) and on a GitHub runner (UTC), and an unlabelled
    # "16:35" from a runner reads as 8 hours in the past to the team without
    # anything on the page saying so. PH has no DST, so a fixed offset is
    # correct all year.
    built_at = datetime.now(timezone.utc).astimezone(PHT)
    data_path.write_text(json.dumps(
        {"built": built_at.strftime("%d %b %Y %H:%M") + " PHT",
         "built_iso": built_at.isoformat(),
         # How fresh each upstream actually is. The build time alone hides a
         # stale source: the WIIO after-sale export sat seven days old behind
         # freshly built pages, and nothing on the page could have told you.
         "sources": source_ages(),
         "header": header, "orders": orders},
        ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    html = (ROOT / "portal_template.html").read_text(encoding="utf-8").replace("__PAGE_PASSWORD__", PAGE_PASSWORD)
    out.write_text(html, encoding="utf-8")
    print(f"{len(orders)} orders -> {data_path} "
          f"({data_path.stat().st_size/1024:.0f} KB) + {out.name} "
          f"({out.stat().st_size/1024:.0f} KB)")


if __name__ == "__main__":
    main()
