"""
payment_status.py

The sheet's "Payment Status" column: what Shopify says about the money, kept
separate from Checkin Status (which is about fulfilment).

These were conflated at first, and it hid a real signal -- #2755529 came back
`chargeback-submitted`, a payment dispute needing attention, and landed in the
sheet as "Unclear" because the fulfilment vocabulary had no word for it. A
chargeback is not an ambiguous fulfilment state; it is a precise payment one.

Two sources feed this, and they must agree on wording:
  * the Admin API's `financial_status` field (paid, pending, refunded,
    partially_refunded, voided, ...)
  * the admin UI's order tags/flags, scraped for older orders the API cannot
    see, which spell things differently (`chargeback-submitted`)
"""

# Longest/most specific first: "partially refunded" must beat "refunded",
# and a dispute must beat the "paid" that usually sits alongside it.
_RULES = (
    ("chargeback", "Chargeback"),
    ("dispute", "Chargeback"),
    ("partially_refunded", "Partially refunded"),
    ("partially refunded", "Partially refunded"),
    ("partially_paid", "Partially paid"),
    ("partially paid", "Partially paid"),
    ("refunded", "Refunded"),
    ("voided", "Voided"),
    ("authorized", "Authorized"),
    ("pending", "Pending"),
    ("unpaid", "Unpaid"),
    ("expired", "Expired"),
    ("paid", "Paid"),
)


def payment_status(raw):
    """Normalise an API financial_status or a scraped flag string.

    Returns "" for nothing recognisable rather than guessing -- an empty cell
    reads as "not checked", which is honest, where a wrong label is not.
    """
    s = (raw or "").strip().lower()
    if not s:
        return ""
    for needle, label in _RULES:
        if needle in s:
            return label
    return ""
