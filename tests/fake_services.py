# Copyright 2026 Everpure, Inc.
# SPDX-License-Identifier: Apache-2.0
"""One small HTTP server that plays three services for the unit tests: a
model server (POST /api/chat), a Slack webhook (POST /slack) and the
controller's job list (GET /api/controller/v2/jobs/). Every request is
recorded; what the model answers, how slowly and with which status are
attributes of the server, set by the test. A chat request that carries a
format is a question for a label: the answer is {"label": ...}, the label
of the first key of `labels` found in the question's data, else `label`,
or `label_raw` as it stands."""

import http.server
import json
import threading
import time
import urllib.parse

PAGE = 200


class Services(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        # the model
        self.answer = {
            "message": {"role": "assistant", "content": "All quiet."},
            "done_reason": "stop",
            "prompt_eval_count": 120,
            "eval_count": 9,
        }
        self.raw_answer = None
        self.status = 200
        self.delay = 0.0
        self.chats = []
        self.labels = {}
        self.label = "other"
        self.label_raw = None
        self.label_chats = []
        # Slack
        self.posts = []
        # the controller
        self.token = ""
        self.jobs = []
        self.jobs_status = 200
        self.job_queries = []

    def start(self):
        threading.Thread(target=self.serve_forever, daemon=True).start()
        return self

    def stop(self):
        self.shutdown()
        self.server_close()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, payload):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            # the client gave up waiting
            pass

    def do_POST(self):
        server = self.server
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        if self.path == "/api/chat" and isinstance(body, dict) and body.get("format"):
            server.label_chats.append(body)
            if server.delay:
                time.sleep(server.delay)
            if server.status != 200:
                self._send(server.status, server.answer)
                return
            data = body["messages"][-1]["content"].partition("<data>")[2]
            data = data.partition("</data>")[0]
            picked = next(
                (label for key, label in server.labels.items() if key in data),
                server.label,
            )
            content = server.label_raw
            if content is None:
                content = json.dumps({"label": picked})
            self._send(
                200,
                {
                    "message": {"role": "assistant", "content": content},
                    "done_reason": "stop",
                    "prompt_eval_count": 150,
                    "eval_count": 6,
                },
            )
        elif self.path == "/api/chat":
            server.chats.append(body)
            if server.delay:
                time.sleep(server.delay)
            if server.raw_answer is not None:
                self._send(server.status, server.raw_answer)
            else:
                self._send(server.status, server.answer)
        elif self.path == "/slack":
            server.posts.append(body)
            self._send(200, b"ok")
        else:
            self._send(404, {"detail": "not found"})

    def do_GET(self):
        server = self.server
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path != "/api/controller/v2/jobs/":
            self._send(404, {"detail": "not found"})
            return
        query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        server.job_queries.append(query)
        if self.headers.get("Authorization") != f"Bearer {server.token}":
            self._send(401, {"detail": "no"})
            return
        if server.jobs_status != 200:
            self._send(server.jobs_status, {"detail": "no"})
            return
        page = int(query.get("page", 1))
        rows = server.jobs[(page - 1) * PAGE : page * PAGE]
        self._send(200, {"count": len(server.jobs), "results": rows})
