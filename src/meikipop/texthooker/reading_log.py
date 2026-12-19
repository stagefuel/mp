# meikipop/texthooker/reading_log.py
"""Sends each new line to a reading-log server over HTTP, tagged with the program it was read in, so reading is
tracked without a texthooker page open.

- lines go to a small on-disk queue first, so nothing is lost while the server can't be reached (laptop off the
  network, server restarting); the queue is sent in order once it can be reached again
- every line carries a random id, so a batch that is sent twice is only counted once
- the server API: POST <url>/api/ingest {"lines": [{id, ts, text, app_key, app_name}]}, optional Bearer token
"""
import json
import logging
import os
import threading
import time
import urllib.request
import uuid

from meikipop.config.config import config
from meikipop.gui.foreground import ForegroundWatcher
from meikipop.utils.paths import paths

logger = logging.getLogger(__name__)

SEND_EVERY = 2.0  # seconds
BATCH = 500
MAX_QUEUED = 200_000  # lines kept while the server is unreachable (~a few weeks of reading)
MAX_BACKOFF = 120


class ReadingLog:
    def __init__(self):
        self._lock = threading.Lock()
        self._queue = []
        self._path = os.path.join(paths.data_dir, 'reading-log-queue.jsonl')
        self._load()
        self._watcher = None
        if ForegroundWatcher.supported():
            self._watcher = ForegroundWatcher()
            self._watcher.start()
        self._wake = threading.Event()
        self._stop = threading.Event()
        threading.Thread(target=self._sender, daemon=True, name="ReadingLogSender").start()

    @property
    def enabled(self):
        return config.reading_log_enabled and bool(config.reading_log_url.strip())

    def _load(self):
        try:
            with open(self._path, encoding='utf-8') as f:
                self._queue = [json.loads(line) for line in f if line.strip()]
            if self._queue:
                logger.info(f"Reading log: {len(self._queue)} unsent lines from last time")
        except FileNotFoundError:
            pass
        except Exception:
            logger.exception("Reading log: queue file unreadable, starting empty")
            self._queue = []

    def _save(self):
        tmp = self._path + '.tmp'
        os.makedirs(os.path.dirname(self._path), exist_ok=True)
        with open(tmp, 'w', encoding='utf-8') as f:
            for item in self._queue:
                f.write(json.dumps(item, ensure_ascii=False) + '\n')
        os.replace(tmp, self._path)

    def add(self, text: str):
        if not self.enabled:
            return
        app = self._watcher.app if self._watcher else None
        item = {'id': uuid.uuid4().hex, 'ts': time.time(), 'text': text,
                'app_key': app.key if app else 'unknown', 'app_name': app.name if app else ''}
        with self._lock:
            self._queue.append(item)
            if len(self._queue) > MAX_QUEUED:
                del self._queue[:len(self._queue) - MAX_QUEUED]
            try:
                self._save()
            except Exception:
                logger.debug("Reading log: couldn't write queue file", exc_info=True)
        self._wake.set()

    def _post(self, items):
        url = config.reading_log_url.strip().rstrip('/') + '/api/ingest'
        headers = {'Content-Type': 'application/json'}
        if config.reading_log_token.strip():
            headers['Authorization'] = 'Bearer ' + config.reading_log_token.strip()
        req = urllib.request.Request(url, data=json.dumps({'lines': items}, ensure_ascii=False).encode('utf-8'),
                                     headers=headers, method='POST')
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read()

    def _sender(self):
        backoff = SEND_EVERY
        while not self._stop.is_set():
            self._wake.wait(backoff)
            self._wake.clear()
            if not self.enabled:
                backoff = SEND_EVERY
                continue
            with self._lock:
                batch = self._queue[:BATCH]
            if not batch:
                backoff = SEND_EVERY
                continue
            try:
                self._post(batch)
            except Exception as e:
                if backoff == SEND_EVERY:
                    logger.warning(f"Reading log: can't reach the server ({e}); keeping {len(self._queue)} lines queued")
                backoff = min(MAX_BACKOFF, backoff * 2)
                continue
            with self._lock:
                sent = {i['id'] for i in batch}
                self._queue = [i for i in self._queue if i['id'] not in sent]
                try:
                    self._save()
                except Exception:
                    logger.debug("Reading log: couldn't write queue file", exc_info=True)
            if backoff != SEND_EVERY:
                logger.info("Reading log: server reachable again, queue sent")
            backoff = SEND_EVERY if len(self._queue) < BATCH else 0.2

    def stop(self):
        self._stop.set()
        self._wake.set()
        if self._watcher:
            self._watcher.stop()
