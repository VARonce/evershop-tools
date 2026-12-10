"""
checkin_status.py

One definition of the Shopify check-in note -> short status mapping, shared
by every writer of the Unfulfilled sheet so they can never disagree on wording.

Deliberately dependency-free, so importing it never drags in the Google API
client.
"""


def note_to_checkin_status(note):
    """Short form of check_shopify_status.py's note -- what Shopify itself
    currently says about the order.

    Deliberately does NOT overwrite the "Status" column, which reflects the
    supplier-side workflow state parsed from the chat; an order can be
    fulfilled in Shopify while its CJ/WIIO issue is still open. Derived from
    the note text rather than a separate field so rows checked by earlier
    runs get one too.
    """
    n = (note or "").lower()
    if not n:
        return ""
    # The full-history browser scrape can prove an order has left the store's
    # unfulfilled list without being able to say which way it went. That is a
    # real, useful answer and must not be rounded up to "Fulfilled" (which the
    # scrape never established) or down to "Unclear" (which it did).
    # Checked before the others because its note deliberately names neither
    # outcome, and must not be caught by a keyword meant for a precise one.
    if "no longer" in n:
        return "No longer unfulfilled"
    if "cancelled" in n:
        return "Cancelled"
    if "refunded in shopify" in n:
        return "Refunded"
    if "partially fulfilled" in n:
        return "Partially fulfilled"
    if "still unfulfilled" in n:
        return "Still unfulfilled"
    if "now fulfilled" in n and "partially refunded" in n:
        return "Fulfilled (part refunded)"
    if "now fulfilled" in n:
        return "Fulfilled"
    if "needs recheck" in n:
        return "Needs recheck"
    # The API checker can only search the stores it has credentials for, so
    # its miss is weaker than the browser's: "absent from the two stores we
    # could look in" is not "absent from Shopify". Keep them as separate
    # buckets rather than letting a partial search read as a full one.
    if "stores checked via api" in n:
        return "Not in checked stores"
    if "not found" in n:
        return "Not found"
    return "Unclear"
