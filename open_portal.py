"""
open_portal.py [--port N] [--no-browser]

Serves the built portal (cf-pages/unfulfilled/) on 127.0.0.1 -- this computer
only -- and opens it in the browser. Ctrl+C stops it. It has to be served
rather than double-clicked: the page loads data.json with fetch(), which
browsers block on file:// pages.
"""
import functools
import http.server
import sys
import webbrowser
from pathlib import Path

DIR = Path(__file__).parent / "cf-pages" / "unfulfilled"
PORT = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8770

if not (DIR / "index.html").exists() or not (DIR / "data.json").exists():
    sys.exit(f"No built portal in {DIR}. Run build_unfulfilled_portal.py first.")
handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(DIR))
handler.log_message = lambda *a: None
server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), handler)
url = f"http://127.0.0.1:{PORT}/"
print(f"Unfulfilled portal: {url}  (Ctrl+C to stop)")
if "--no-browser" not in sys.argv:
    webbrowser.open(url)
try:
    server.serve_forever()
except KeyboardInterrupt:
    pass
