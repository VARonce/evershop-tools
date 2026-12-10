"""
cdp_session.py

Connecting to the shared Shopify-admin CDP session on localhost:9222, in a way
that survives a long run.

Both scrapers now open a fresh page per order (RECYCLE_EVERY = 1, see
fill_missing_products.py for why). The scripts used to do that by calling
connect_over_cdp() per order and taking a page off the result, dropping the
browser object without closing it. Measurement says that does not actually
leak sockets the way it looks like it should -- but it is still a new browser
connection per order for no reason, so: connect once, hand out pages off that
one connection.

The part that matters for a multi-hour run is recovery. Chrome being
restarted, or the connection dying mid-run (which happened on 2026-09-08,
taking a 23-order backfill down at order 22), is a recoverable event, not a
reason to throw away hours of scraping -- so connect() retries with backoff,
callers save progress before retrying, and recycle() exists as insurance.
See recycle() for what is and is not established about that failure.

Never grabs an existing tab -- this session is shared with other concurrent
jobs, and navigating a tab out from under one silently corrupts it.
"""

import time

CDP_URL = "http://localhost:9222"


class CdpSession:
    """One CDP connection, many short-lived pages."""

    def __init__(self, playwright, cdp_url=CDP_URL):
        self._p = playwright
        self._url = cdp_url
        self._browser = None
        self._context = None

    def connect(self, attempts=10, base_delay=5):
        """(Re)establish the connection, waiting for Chrome to come back.

        Retries rather than raising: the usual cause of a mid-run failure is
        Chrome being restarted, and it is generally back within a minute.
        """
        last_err = None
        for attempt in range(1, attempts + 1):
            try:
                self._browser = self._p.chromium.connect_over_cdp(self._url)
                contexts = self._browser.contexts
                self._context = contexts[0] if contexts else self._browser.new_context()
                return self
            except Exception as e:
                last_err = e
                delay = min(base_delay * attempt, 30)
                print(f"  [CDP connect failed ({attempt}/{attempts}): {e}; retrying in {delay}s]", flush=True)
                time.sleep(delay)
        raise SystemExit(
            f"Could not reach the Shopify admin CDP session at {self._url} after "
            f"{attempts} attempts. Is Chrome still running? Re-run 'Ensure Admin "
            f"Session' and start this task again -- progress so far has been saved.\n"
            f"Last error: {last_err}"
        )

    def new_page(self):
        """A fresh tab, reconnecting once if the connection has died."""
        try:
            return self._context.new_page()
        except Exception as e:
            print(f"  [lost the CDP connection ({e}); reconnecting]", flush=True)
            self.close()
            self.connect()
            return self._context.new_page()

    def recycle(self):
        """Tear the whole CDP connection down and build a new one.

        Insurance, not a fix for a known leak -- be clear about which, because
        the first version of this comment claimed the latter and was wrong.

        What actually happened on 2026-09-08: a 23-order run died at order 22
        with Chrome refusing connections outright (ECONNREFUSED :9222). The
        obvious suspect was connect_over_cdp() being called per order and the
        returned browser never being closed, and sampling seemed to confirm it
        (sockets 10 -> 12 -> 14 -> 16 against :9222). But a controlled test --
        8 page open/close cycles, 16 navigations, this class doing the
        connecting -- held flat at 20 sockets, and recycling changed nothing.
        The earlier growth was this process attaching to targets opened by
        other scrapers running against the same Chrome at the same time, not a
        leak of its own.

        So the ECONNREFUSED has no confirmed cause. Since these runs are hours
        long and a dead connection costs the whole run, dropping and rebuilding
        the connection periodically is kept as cheap insurance (about a second
        per recycle) against whatever the real cause was. If a future run dies
        the same way, this is NOT the thing that will have prevented it --
        start the investigation somewhere else.
        """
        self.close()
        self.connect()
        return self

    def close(self):
        try:
            if self._browser is not None:
                self._browser.close()
        except Exception:
            pass
        self._browser = None
        self._context = None

    def __enter__(self):
        return self.connect()

    def __exit__(self, *exc):
        self.close()
        return False


def close_page(page):
    """Closing a tab must never be what ends a run."""
    try:
        if page is not None:
            page.close()
    except Exception:
        pass
