"""An HTTP front for the engine, so that opensearch-py and every other HTTP client can talk to it."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .engine import Engine, NotSimulated


class Simulator:
    """OpenSearch in memory. `request()` answers in the process; `start()` also serves HTTP on 127.0.0.1.

        with Simulator() as sim:
            requests.put(sim.url + "/books/_doc/1?refresh=true", json={"title": "Dune"})
    """

    VERSIONS = ("2.18", "2.19", "3.10")      # the OpenSearch versions simulated; the newest is the default

    def __init__(self, port: int = 0, version: str = "3.10"):
        version = ".".join(str(version).split(".")[:2])
        if version not in self.VERSIONS:
            raise ValueError(f"OpenSearch {version} is not simulated: choose one of {', '.join(self.VERSIONS)}")
        self.version = version
        self.engine = Engine(version)
        self.calls: list = []
        self._port, self._server, self._thread = port, None, None
        self._lock = threading.Lock()

    def request(self, method: str, path: str, body=None) -> tuple:
        """(status, parsed JSON answer) for one request; `body` is a dict, a list of bulk lines or a string."""
        with self._lock:
            self.calls.append((method.upper(), path, body))
            return self.engine.request(method, path, body)

    @property
    def url(self) -> str:
        if self._server is None:
            raise RuntimeError("the simulator is not serving HTTP: call start() or use `with Simulator():`")
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def start(self) -> "Simulator":
        if self._server is not None:
            return self
        sim = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _serve(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode() if length else None
                try:
                    status, answer = sim.request(self.command, self.path, raw)
                except NotSimulated as e:
                    status, answer = 501, {"error": {"type": "not_simulated", "reason": str(e)}, "status": 501}
                data = b"" if answer is None or self.command == "HEAD" else json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=UTF-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = _serve

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", self._port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server, self._thread = None, None

    __enter__ = start

    def __exit__(self, *exc):
        self.stop()
