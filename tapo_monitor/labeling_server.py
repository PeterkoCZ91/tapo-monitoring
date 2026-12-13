"""HTTP handler and server for the labeling tool.

Split out of :mod:`tapo_monitor.labeling`, which re-exports everything.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .labeling_page import page, stats_page
from .labeling_stats import compute_stats
from .labeling_store import DEFAULT_BIND

log = logging.getLogger("tapo_monitor.labeling")




MAX_BODY = 1024 * 1024
REQUEST_TIMEOUT = 10.0
# The page is one document with inline script and style and loads only same-origin data.
_CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'")
_LOOPBACK_NAMES = ("localhost", "127.0.0.1", "::1")


def _split_host(value):
    """``host[:port]`` / ``[v6]:port`` -> (lowercase host, port string or None)."""
    value = (value or "").strip().lower()
    if value.startswith("["):
        host, _, rest = value[1:].partition("]")
        return host, rest[1:] if rest.startswith(":") else None
    host, sep, port = value.partition(":")
    return host, (port if sep else None)


def _is_ip(host):
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def make_server(session, port=0, bind=DEFAULT_BIND):
    """HTTP server for one :class:`LabelSession`. Stdlib only, threaded."""
    lang = session.lang
    bound = bind.lower().strip("[]")
    wildcard = _is_ip(bound) and ipaddress.ip_address(bound).is_unspecified

    class Handler(BaseHTTPRequestHandler):
        timeout = REQUEST_TIMEOUT

        def _host_ok(self, value):
            """Host (or Origin authority) must name this server: blocks DNS rebinding.

            Only the hostname counts, not the port, so ssh -L and port mappings work.
            Extra names come from ``TAPO_LABEL_ALLOWED_HOSTS`` (comma separated).
            """
            host, _port = _split_host(value)
            if not host:
                return False
            allowed = {h.strip().lower() for h in
                       os.environ.get("TAPO_LABEL_ALLOWED_HOSTS", "").split(",")}
            # A wildcard bind is reached by IP literal; a hostname there is a rebinding.
            return (host in _LOOPBACK_NAMES or host == bound or host in allowed
                    or (wildcard and _is_ip(host)))

        def _guard(self, post):
            if not self._host_ok(self.headers.get("Host")):
                self._json(403, {"error": "bad host"})
                return False
            if post:
                origin = self.headers.get("Origin")
                if origin is not None and not self._host_ok(
                        urllib.parse.urlsplit(origin).netloc):
                    self._json(403, {"error": "bad origin"})
                    return False
                ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if ctype != "application/json":
                    self._json(415, {"error": "application/json required"})
                    return False
            return True

        def _send(self, code, body, content_type):
            try:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Content-Security-Policy", _CSP)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                log.debug("client closed the connection before the reply")

        def _json(self, code, payload):
            self._send(code, json.dumps(payload).encode(), "application/json")

        def _html(self, text):
            self._send(200, text.encode(), "text/html; charset=utf-8")

        def do_GET(self):
            if not self._guard(post=False):
                return
            path = urllib.parse.urlsplit(self.path).path
            if path == "/":
                self._html(page(lang))
            elif path == "/api/next":
                self._json(200, session.state())
            elif path == "/stats":
                self._html(stats_page(compute_stats(session.dataset_dir,
                                                    night=session.night), lang))
            elif path == "/api/stats":
                self._json(200, compute_stats(session.dataset_dir, night=session.night))
            elif path == "/api/boxes":
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                rel = (query.get("path") or [""])[0]
                found = session.person_boxes(rel)
                self._json(200, {"person_boxes": found["boxes"] if found else [],
                                 "person_scores": found["scores"] if found else [],
                                 "w": found["w"] if found else None,
                                 "h": found["h"] if found else None,
                                 "available": found is not None})
            elif path.startswith("/image/"):
                self._image(urllib.parse.unquote(path[len("/image/"):]))
            else:
                self._json(404, {"error": "not found"})

        def _image(self, rel):
            full = session.image_path(rel)
            if full is None:
                self._json(404, {"error": "not found"})
                return
            try:
                with open(full, "rb") as f:
                    body = f.read()
            except OSError:
                self._json(404, {"error": "not found"})
                return
            self._send(200, body, "image/jpeg")

        def do_POST(self):
            if not self._guard(post=True):
                return
            path = urllib.parse.urlsplit(self.path).path
            try:
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = -1
                if length < 0:
                    self._json(400, {"error": "bad Content-Length"})
                    return
                if length > MAX_BODY:
                    self._json(413, {"error": "body too large"})
                    return
                payload = json.loads(self.rfile.read(length) or b"{}") if length else {}
                if not isinstance(payload, dict):
                    raise ValueError("payload must be an object")
                if path == "/api/label":
                    session.label(payload.get("path"), payload.get("label"),
                                  boxes=payload.get("boxes"))
                elif path == "/api/skip":
                    session.skip(payload.get("path"))
                elif path == "/api/undo":
                    session.undo()
                else:
                    self._json(404, {"error": "not found"})
                    return
            except (KeyError, ValueError, TypeError) as exc:
                self._json(400, {"error": type(exc).__name__})
                return
            except TimeoutError:
                self._json(408, {"error": "request timeout"})
                return
            except OSError as exc:
                log.warning("label write failed: %s", exc)
                self._json(500, {"error": "label not written"})
                return
            self._json(200, session.state())

        def log_message(self, fmt, *args):
            log.debug(fmt, *args)

    server = ThreadingHTTPServer((bind, port), Handler)
    server.daemon_threads = True
    return server


def serve(session, port, bind):
    """Serve until Ctrl-C. Returns the process exit code."""
    try:
        server = make_server(session, port=port, bind=bind)
    except OSError as exc:
        print(f"cannot bind {bind}:{port}: {exc}", file=sys.stderr)
        return 1
    print(f"Labeling {len(session.frames)} frames ({len(session.pending())} unlabeled); "
          f"open http://{bind}:{server.server_address[1]}/  (Ctrl-C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
