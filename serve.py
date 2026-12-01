#!/usr/bin/env python3
"""Serve the site locally with correct MIME types for SVG assets.

On Windows, Python's mimetypes module can map .svg to "image/svg", which makes
browsers treat the files as downloads instead of images. This wrapper restores
the standards-compliant "image/svg+xml" type. GitHub Pages already serves SVG
correctly; this is only a local preview helper.
"""

import http.server
import mimetypes
import os
from functools import partial

PORT = int(os.environ.get("PORT", "8000"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

mimetypes.add_type("image/svg+xml", ".svg")


class Handler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".svg": "image/svg+xml",
    }


if __name__ == "__main__":
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", PORT), partial(Handler, directory=BASE_DIR)
    )
    print(f"Serving http://127.0.0.1:{PORT}/ (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
