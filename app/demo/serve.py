"""
Serve an exported demo locally, to click through it before publishing.

    python -m app.demo.serve            # serves site/ at http://localhost:8000
    python -m app.demo.serve site --port 8080

The same as ``python -m http.server -d site``, except that it always serves
JavaScript as text/javascript. Some Windows installs map .js to text/plain in
the registry, which http.server picks up, and browsers refuse to run an ES
module served that way -- the page would stay empty. (webservice.py has the
same fix for the live frontend.)
"""

import argparse
import functools
import http.server
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TYPES = {
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".css": "text/css",
    ".html": "text/html",
}


class Handler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map, **TYPES}

    def end_headers(self):
        # Always fetch the newest export while testing.
        self.send_header("Cache-Control", "no-store")
        super().end_headers()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Serve the exported demo locally.")
    parser.add_argument("site", nargs="?", default=os.path.join(ROOT, "site"),
                        help="the exported folder (default: site/)")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)
    if not os.path.exists(os.path.join(args.site, "demo.json")):
        print(f"{args.site} is not an exported demo; run "
              f"python -m app.demo.export first", file=sys.stderr)
        return 1
    handler = functools.partial(Handler, directory=args.site)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", args.port), handler)
    print(f"Serving {os.path.abspath(args.site)} at http://localhost:{args.port}/  "
          f"(Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
