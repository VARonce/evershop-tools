"""
stamp_checkboxes.py

Puts FALSE into "Email Sent to Cx" / "Supplier Informed" on any row that has
neither, so the two checkbox columns sort and filter consistently.

Newly merged rows arrive with those cells empty while every older row says
FALSE, and a blank among checkboxes reads as a third state that does not exist.

Bounded strictly by the grid it just read -- an earlier ad-hoc version of this
wrote past the end of the data and left 227 phantom rows on one tab and 899 on
another, each holding nothing but FALSE/FALSE.
"""
import sys
from pathlib import Path

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))
from merge_unfulfilled_sheet import SHEET_ID, STORES  # noqa: E402

EMAILED, INFORMED = 21, 22
# The portal's Answered button, added 2026-09-23. Same reasoning as the other
# two: an unticked box is FALSE, and a blank reads as a third state that does
# not exist. Its timestamp column says so in words rather than sitting empty.
ANSWERED, ANSWERED_ON = 28, 29
NOT_ANSWERED = "Not answered yet"


def main():
    creds = Credentials.from_authorized_user_file(
        str(ROOT / "token_sheets.json"), ["https://www.googleapis.com/auth/spreadsheets"])
    svc = build("sheets", "v4", credentials=creds)
    total = 0
    for tab in STORES:
        rows = svc.spreadsheets().values().get(
            spreadsheetId=SHEET_ID, range=f"'{tab}'!A1:AD").execute().get("values", [])[1:]
        data = []
        for i, r in enumerate(rows):            # never beyond len(rows)
            def g(j):
                return (r[j] if j < len(r) else "").strip()
            if not g(EMAILED) or not g(INFORMED):
                data.append({"range": f"'{tab}'!V{i+2}:W{i+2}",
                             "values": [[g(EMAILED) or "FALSE", g(INFORMED) or "FALSE"]]})
            if not g(ANSWERED) or not g(ANSWERED_ON):
                answered = g(ANSWERED) or "FALSE"
                when = g(ANSWERED_ON) or ("" if answered == "TRUE" else NOT_ANSWERED)
                data.append({"range": f"'{tab}'!AC{i+2}:AD{i+2}",
                             "values": [[answered, when or NOT_ANSWERED]]})
        if data:
            svc.spreadsheets().values().batchUpdate(
                spreadsheetId=SHEET_ID,
                body={"valueInputOption": "RAW", "data": data}).execute()
        print(f"{tab}: stamped {len(data)} rows")
        total += len(data)
    print("total:", total)


if __name__ == "__main__":
    main()
