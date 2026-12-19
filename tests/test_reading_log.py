import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

from meikipop.config.config import config
from meikipop.texthooker import reading_log


class _Server(BaseHTTPRequestHandler):
    received = []
    up = True

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if not _Server.up:
            self.send_response(503)
            self.end_headers()
            return
        _Server.received.extend(body["lines"])
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


def _wait(cond, timeout=10):
    end = time.time() + timeout
    while time.time() < end and not cond():
        time.sleep(0.1)
    return cond()


def test_lines_are_queued_while_down_and_sent_once(monkeypatch):
    srv = HTTPServer(("127.0.0.1", 0), _Server)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(reading_log, "SEND_EVERY", 0.2)
    monkeypatch.setattr(reading_log.ForegroundWatcher, "supported", staticmethod(lambda: False))
    config.reading_log_enabled = True
    config.reading_log_url = f"http://127.0.0.1:{srv.server_port}"
    _Server.up = False
    log = reading_log.ReadingLog()
    try:
        log.add("一行目です。")
        time.sleep(0.5)
        assert len(log._queue) == 1  # kept while the server refuses
        _Server.up = True
        log._wake.set()
        assert _wait(lambda: not log._queue, 15)
        assert [l["text"] for l in _Server.received] == ["一行目です。"]
        assert _Server.received[0]["id"] and _Server.received[0]["app_key"] == "unknown"
    finally:
        log.stop()
        srv.shutdown()
        config.reading_log_enabled = False


def test_disabled_without_url():
    config.reading_log_enabled = True
    config.reading_log_url = ""
    log = reading_log.ReadingLog.__new__(reading_log.ReadingLog)
    assert not log.enabled
    config.reading_log_enabled = False
