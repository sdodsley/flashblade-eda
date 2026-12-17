# Copyright 2026 Everpure, Inc.
# SPDX-License-Identifier: Apache-2.0
"""One small HTTP server that plays four services for the unit tests: a
model server (POST /api/chat), a Slack webhook (POST /slack), the
controller's job list (GET /api/controller/v2/jobs/) and an array's REST
API as far as tasks/fb_rest.yml, the telemetry target and a file system
read need it (GET /api/api_version, POST /api/login and /api/logout, GET
/api/<version>/telemetry-targets, /telemetry-targets/test and
/file-systems). Every
request is recorded; what the model answers, how slowly and with which
status, and what the array's target and its test answer, are attributes of
the server, set by the test. A chat request that carries a format is a
question for a label: the answer is {"label": ...}, the label of the first
key of `labels` found in the question's data, else `label`, or `label_raw`
as it stands."""

import http.server
import json
import re
import threading
import time
import urllib.parse

PAGE = 200
ARRAY_SESSION = "unit-test-array-session"
ARRAY_PATH = re.compile(
    r"^/api/(2\.\d+)/(telemetry-targets|telemetry-targets/test|file-systems)$"
)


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
        # the array: None for the target is "does not exist", None for the
        # test body an answer without one
        self.array_token = ""
        self.array_versions = ["2.21", "2.30"]
        self.array_target = {
            "name": "eda-prom",
            "endpoint": "prom.example.com:9090/api/v1/otlp/v1/metrics",
            "transport": "otlp-http-protobuf-without-tls",
            "enabled": True,
        }
        self.array_test_status = 200
        self.array_test_body = {"items": []}
        # file systems by name, as GET /file-systems?names= answers them
        self.array_file_systems = {}
        self.array_requests = []

    def start(self):
        threading.Thread(target=self.serve_forever, daemon=True).start()
        return self

    def stop(self):
        self.shutdown()
        self.server_close()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, payload, headers=None):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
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
        elif self.path == "/api/login":
            server.array_requests.append(("POST", self.path))
            if self.headers.get("api-token") == server.array_token:
                self._send(200, {"items": []}, {"x-auth-token": ARRAY_SESSION})
            else:
                self._send(400, {"errors": [{"message": "invalid credentials"}]})
        elif self.path == "/api/logout":
            server.array_requests.append(("POST", self.path))
            self._send(200, {"items": []})
        else:
            self._send(404, {"detail": "not found"})

    def _array_get(self, parsed):
        """The array's answers to a GET; False when the path is not one of its."""
        server = self.server
        if parsed.path == "/api/api_version":
            server.array_requests.append(("GET", parsed.path))
            self._send(200, {"versions": server.array_versions})
            return True
        match = ARRAY_PATH.match(parsed.path)
        if not match:
            return False
        server.array_requests.append(("GET", parsed.path))
        if self.headers.get("x-auth-token") != ARRAY_SESSION:
            self._send(401, {"errors": [{"message": "no session"}]})
        elif match.group(1) not in server.array_versions:
            self._send(404, {"errors": [{"message": "Unsupported REST version"}]})
        elif match.group(2) == "file-systems":
            name = urllib.parse.parse_qs(parsed.query).get("names", [""])[0]
            if name in server.array_file_systems:
                self._send(200, {"items": [server.array_file_systems[name]]})
            else:
                self._send(
                    400, {"errors": [{"message": "File system does not exist."}]}
                )
        elif match.group(2) == "telemetry-targets":
            if server.array_target is None:
                self._send(
                    400, {"errors": [{"message": "Telemetry target does not exist."}]}
                )
            else:
                self._send(200, {"items": [server.array_target]})
        elif server.array_test_body is None:
            self._send(server.array_test_status, b"")
        else:
            self._send(server.array_test_status, server.array_test_body)
        return True

    def do_GET(self):
        server = self.server
        parsed = urllib.parse.urlsplit(self.path)
        if self._array_get(parsed):
            return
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
