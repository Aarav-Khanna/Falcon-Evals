"""Local web viewer. Read-only, and bound to this machine."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .results import curve_chart, load_run, read_events

PAGE = Path(__file__).parent / "viewer.html"


def make_server(runs: Path, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_) -> None:
            pass

        def send(self, body: bytes, kind: str = "application/json", code: int = 200) -> None:
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            # Refuse other host names, so a web page can't reach this through DNS rebinding.
            if (self.headers.get("Host") or "").rsplit(":", 1)[0] not in ("localhost", "127.0.0.1"):
                return self.send(b"{}", code=403)
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            dirs = {d.name: d for d in runs.iterdir() if d.is_dir()} if runs.exists() else {}
            if url.path == "/":
                return self.send(PAGE.read_bytes(), "text/html; charset=utf-8")
            if url.path == "/api/runs":
                names = [{"id": n, "done": (dirs[n] / "done").exists()} for n in sorted(dirs, reverse=True)]
                return self.send(json.dumps(names).encode())
            run = dirs.get(q.get("run", ""))
            if run and url.path == "/api/run":
                return self.send(json.dumps(load_run(run)).encode())
            if run and url.path == "/api/chart":
                rows = [r for r in load_run(run)["models"] if r["effort"] and r["scored"] and r["cost"]]
                if len({r["effort"] for r in rows}) > 1:
                    return self.send(curve_chart(rows).encode(), "image/svg+xml")
            if run and url.path == "/api/scan" and (run / "scan.json").exists():
                return self.send((run / "scan.json").read_bytes())
            if run and url.path == "/api/sample":
                files = {f.stem: f for f in (run / "live").glob("*.jsonl")}
                if (f := files.get(q.get("file", ""))) and q.get("offset", "0").isdigit():
                    events, offset = read_events(f, int(q.get("offset", "0")))
                    return self.send(json.dumps({"events": events, "offset": offset}).encode())
            self.send(b"{}", code=404)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)
