# Copyright 2026 Everpure, Inc.
# SPDX-License-Identifier: Apache-2.0
"""tools/activation_restart.py waits for the EDA API, reads each expected
activation by its full name and starts, one at a time, only the enabled
ones that stay down, by disabling and enabling them. The fake controller
is the audit test's, with the status call and the disable and enable
endpoints added."""

import importlib.util
import pathlib
import threading
from http.server import ThreadingHTTPServer

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "activation_restart.py"
AUDIT_TEST = pathlib.Path(__file__).with_name("test_activation_audit.py")
PREFIX = "FlashBlade rulebook - "


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fake = _load("activation_audit_fake", AUDIT_TEST)


@pytest.fixture(scope="module")
def restart():
    return _load("activation_restart", TOOL)


class Handler(fake.Handler):
    def do_GET(self):
        store = self.server.store
        if self.path == "/api/eda/v1/status/":
            store.calls.append(("GET", self.path))
            if store.status_down:
                # the API is still coming up behind the gateway
                store.status_down -= 1
                return self._send(503, {"detail": "starting"})
            return self._send(200, {"status": "ok"})
        for a in store.activations:
            if self.path == f"/api/eda/v1/activations/{a['id']}/":
                # the API, just up, still shows the state from before the reboot
                stale = store.stale_running.get(a["id"])
                if stale:
                    store.stale_running[a["id"]] = stale - 1
                    store.calls.append(("GET", self.path))
                    return self._send(200, dict(a, status="running"))
                # a start under way, or the worker's own retry of a failed
                # one, reaches running after so many reads
                left = store.reads_to_running.get(a["id"])
                if left is not None:
                    if left <= 1:
                        a["status"] = "running"
                        del store.reads_to_running[a["id"]]
                    else:
                        store.reads_to_running[a["id"]] = left - 1
        return super().do_GET()

    def do_POST(self):
        store = self.server.store
        action = self.path.rstrip("/").split("/")[-1]
        if action in ("disable", "enable", "restart"):
            store.calls.append(("POST", self.path))
            aid = int(self.path.split("/")[-3])
            for a in store.activations:
                if a["id"] != aid:
                    continue
                if action == "disable":
                    a["is_enabled"] = False
                    a["status"] = "stopped"
                elif action == "enable":
                    if store.enable_refused.get(aid):
                        # the stop is still under way
                        store.enable_refused[aid] -= 1
                        return self._send(409, {"detail": "not enabled"})
                    a["is_enabled"] = True
                    if store.start_fails.get(aid):
                        store.start_fails[aid] -= 1
                        a["status"] = "failed"
                    elif aid in store.start_starting:
                        a["status"] = "starting"
                        store.reads_to_running[aid] = store.start_starting.pop(aid)
                    else:
                        a["status"] = "running"
                return self._send(204, {})
            return self._send(404, {"detail": "not found"})
        return super().do_POST()


class Store(fake.Store):
    def __init__(self):
        super().__init__()
        self.status_down = 0  # status calls answered 503 before the first 200
        self.start_fails = {}  # id -> starts that end failed before one runs
        self.start_starting = {}  # id -> reads a start stays "starting"
        self.reads_to_running = {}  # id -> reads until a start reaches running
        self.stale_running = {}  # id -> reads answered "running" from before a reboot
        self.enable_refused = {}  # id -> enables answered 409 before one is taken


@pytest.fixture
def store():
    store = Store()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    httpd.store = store
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    store.url = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield store
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=5)


@pytest.fixture
def rulebooks(tmp_path):
    """Four platform rulebooks: capacity, alerts and health have an
    activation in the tests, syslog never does."""
    d = tmp_path / "platform"
    d.mkdir()
    for stem in ("capacity", "alerts", "health", "syslog"):
        (d / f"{stem}.yml").write_text("")
    return d


def _activation(aid, stem, status, enabled=True, restarts=3):
    a = fake._activation(aid, PREFIX + stem, {"k": "v"}, enabled, status)
    a["restart_count"] = restarts
    return a


def _quick(monkeypatch, restart, grace=0):
    monkeypatch.setenv("AAP_TOKEN", "tok")
    monkeypatch.setattr(restart, "POLL_SECONDS", 0)
    monkeypatch.setattr(restart, "GAP_SECONDS", 0)
    monkeypatch.setattr(restart, "PASS_GAP_SECONDS", 0)
    # no time given to the worker's own retry unless a test is about it
    monkeypatch.setattr(restart, "GRACE_SECONDS", grace)


def _posts(store):
    return [path for method, path in store.calls if method == "POST"]


def _start(aid):
    return [
        f"/api/eda/v1/activations/{aid}/disable/",
        f"/api/eda/v1/activations/{aid}/enable/",
    ]


def _status_reads(store):
    return sum(1 for m, p in store.calls if m == "GET" and p == "/api/eda/v1/status/")


def test_starts_only_the_enabled_activations_that_stay_down(
    restart, store, rulebooks, capsys, monkeypatch
):
    _quick(monkeypatch, restart)
    store.status_down = 2
    store.activations = [
        _activation(1, "capacity", "running"),
        _activation(2, "alerts", "failed"),
        _activation(3, "health", "failed", enabled=False),
    ]
    code = restart.main(["--url", store.url, "--rulebooks", str(rulebooks)])
    out = capsys.readouterr().out
    assert code == 0
    assert _status_reads(store) == 3
    # disable then enable, which clears the server's count of failed starts;
    # the restart endpoint, which does not, is never used
    assert _posts(store) == _start(2)
    assert "FlashBlade rulebook - alerts (id 2): running after 1 start(s)" in out
    assert "FlashBlade rulebook - capacity (id 1): running" in out
    assert "FlashBlade rulebook - health (id 3): disabled, left alone" in out
    assert "FlashBlade rulebook - syslog: not on the controller" in out
    assert "activation_restart: 4 name(s), 1 started, 0 not running" in out
    # every read of the activations carries a name; the listing is never asked for
    lists = [p for m, p in store.calls if m == "GET" and "activations/?" in p]
    assert lists and all("name=" in p for p in lists)
    # the one the site disabled is still disabled
    assert store.activations[2]["is_enabled"] is False


def test_a_failed_start_is_tried_three_times_then_given_up(
    restart, store, rulebooks, capsys, monkeypatch
):
    _quick(monkeypatch, restart)
    store.activations = [_activation(2, "alerts", "failed")]
    store.start_fails = {2: 2}
    assert restart.main(["--url", store.url, "--rulebooks", str(rulebooks)]) == 0
    assert _posts(store) == _start(2) * 3
    assert "running after 3 start(s)" in capsys.readouterr().out

    store.calls.clear()
    store.activations = [_activation(2, "alerts", "failed")]
    store.start_fails = {2: 9}
    assert restart.main(["--url", store.url, "--rulebooks", str(rulebooks)]) == 1
    out = capsys.readouterr().out
    assert _posts(store) == _start(2) * 3
    assert "FlashBlade rulebook - alerts (id 2): still failed after 3 start(s)" in out
    assert "1 started, 1 not running" in out
    # given up on, but left enabled
    assert store.activations[0]["is_enabled"] is True


def test_a_start_under_way_is_waited_for_not_started_again(
    restart, store, rulebooks, capsys, monkeypatch
):
    _quick(monkeypatch, restart)
    store.activations = [_activation(2, "alerts", "starting")]
    store.reads_to_running = {2: 3}
    assert restart.main(["--url", store.url, "--rulebooks", str(rulebooks)]) == 0
    out = capsys.readouterr().out
    assert _posts(store) == []
    assert "FlashBlade rulebook - alerts (id 2): starting, waiting for it" in out
    assert (
        "FlashBlade rulebook - alerts (id 2): running, started by the platform" in out
    )
    assert "0 started, 0 not running" in out


def test_a_failed_activation_the_worker_still_retries_is_left_to_it(
    restart, store, rulebooks, capsys, monkeypatch
):
    """Between two of the worker's own tries an activation reads failed;
    starting it from here then would end the worker's try and cost the
    activation another start."""
    _quick(monkeypatch, restart, grace=60)
    store.activations = [_activation(2, "alerts", "failed")]
    store.reads_to_running = {2: 4}
    assert restart.main(["--url", store.url, "--rulebooks", str(rulebooks)]) == 0
    out = capsys.readouterr().out
    assert _posts(store) == []
    assert "FlashBlade rulebook - alerts (id 2): failed, waiting for it" in out
    assert (
        "FlashBlade rulebook - alerts (id 2): running, started by the platform" in out
    )


def test_a_start_is_given_time_to_run(restart, store, rulebooks, capsys, monkeypatch):
    _quick(monkeypatch, restart)
    store.activations = [_activation(2, "alerts", "failed")]
    store.start_starting = {2: 3}
    assert restart.main(["--url", store.url, "--rulebooks", str(rulebooks)]) == 0
    assert _posts(store) == _start(2)
    assert "running after 1 start(s)" in capsys.readouterr().out


def test_gives_up_when_the_api_never_answers(
    restart, store, rulebooks, capsys, monkeypatch
):
    _quick(monkeypatch, restart)
    store.status_down = 100
    store.activations = [_activation(2, "alerts", "failed")]
    code = restart.main(
        ["--url", store.url, "--rulebooks", str(rulebooks), "--wait-minutes", "0"]
    )
    out = capsys.readouterr().out
    assert code == 1
    assert "the EDA API did not answer within 0 minute(s)" in out
    assert not [p for m, p in store.calls if "activations" in p]


def test_a_second_pass_catches_the_state_from_before_the_reboot(
    restart, store, rulebooks, capsys, monkeypatch
):
    _quick(monkeypatch, restart)
    store.activations = [_activation(2, "alerts", "failed")]
    store.stale_running = {2: 1}
    assert restart.main(["--url", store.url, "--rulebooks", str(rulebooks)]) == 0
    out = capsys.readouterr().out
    assert "pass 1: 0 started, 0 not running" in out
    assert "pass 2: 1 started, 0 not running" in out
    assert _posts(store) == _start(2)
    assert "3 pass(es)" in out


def test_an_activation_that_used_its_starts_is_not_started_again(
    restart, store, rulebooks, capsys, monkeypatch
):
    _quick(monkeypatch, restart)
    store.activations = [_activation(2, "alerts", "failed")]
    store.start_fails = {2: 9}
    assert restart.main(["--url", store.url, "--rulebooks", str(rulebooks)]) == 1
    out = capsys.readouterr().out
    assert _posts(store) == _start(2) * 3
    assert "gave up earlier" in out and "4 pass(es)" in out


def test_reset_starts_every_enabled_activation_once(
    restart, store, rulebooks, capsys, monkeypatch
):
    _quick(monkeypatch, restart)
    store.activations = [
        _activation(1, "capacity", "running"),
        _activation(2, "alerts", "failed"),
        _activation(3, "health", "running", enabled=False),
    ]
    code = restart.main(["--url", store.url, "--rulebooks", str(rulebooks), "--reset"])
    out = capsys.readouterr().out
    assert code == 0
    # alerts sorts before capacity; the disabled one is not touched
    assert _posts(store) == _start(2) + _start(1)
    assert (
        "FlashBlade rulebook - capacity (id 1): running, disable and enable, start 1 of 3"
        in out
    )
    assert "FlashBlade rulebook - health (id 3): disabled, left alone" in out
    assert "activation_restart: 4 name(s), 2 started, 0 not running, 1 pass(es)" in out


def test_reset_tends_what_does_not_run_after_it_without_resetting_again(
    restart, store, rulebooks, capsys, monkeypatch
):
    _quick(monkeypatch, restart)
    monkeypatch.setattr(restart, "STOP_WAIT_SECONDS", 0)
    store.activations = [
        _activation(1, "capacity", "running"),
        _activation(2, "alerts", "running"),
    ]
    store.enable_refused = {2: 1}
    code = restart.main(["--url", store.url, "--rulebooks", str(rulebooks), "--reset"])
    out = capsys.readouterr().out
    assert code == 0
    # capacity is started once, by the reset; the second pass leaves it alone
    # and enables alerts, which the first left disabled
    assert _posts(store).count("/api/eda/v1/activations/1/disable/") == 1
    assert _posts(store).count("/api/eda/v1/activations/1/enable/") == 1
    assert "pass 1: 1 started, 1 not running" in out
    assert "pass 2: 1 started, 0 not running" in out
    assert all(a["is_enabled"] and a["status"] == "running" for a in store.activations)


def test_an_enable_refused_while_the_stop_is_under_way_is_asked_again(
    restart, store, rulebooks, capsys, monkeypatch
):
    _quick(monkeypatch, restart)
    store.activations = [_activation(2, "alerts", "failed")]
    store.enable_refused = {2: 2}
    assert restart.main(["--url", store.url, "--rulebooks", str(rulebooks)]) == 0
    enable = "/api/eda/v1/activations/2/enable/"
    assert _posts(store) == [
        "/api/eda/v1/activations/2/disable/",
        enable,
        enable,
        enable,
    ]
    assert "running after 1 start(s)" in capsys.readouterr().out


def test_an_activation_left_disabled_from_here_is_enabled_by_the_next_pass(
    restart, store, rulebooks, capsys, monkeypatch
):
    """The tool never leaves behind, as if it were the site's choice, an
    activation it disabled itself."""
    _quick(monkeypatch, restart)
    monkeypatch.setattr(restart, "STOP_WAIT_SECONDS", 0)
    store.activations = [_activation(2, "alerts", "failed")]
    store.enable_refused = {2: 1}
    assert restart.main(["--url", store.url, "--rulebooks", str(rulebooks)]) == 0
    out = capsys.readouterr().out
    assert (
        "FlashBlade rulebook - alerts (id 2): disabled from here and not enabled again"
        in out
    )
    assert "pass 1: 0 started, 1 not running" in out
    assert "FlashBlade rulebook - alerts (id 2): running after 1 start(s)" in out
    assert "disabled, left alone" not in out
    assert store.activations[0]["is_enabled"] is True

    store.calls.clear()
    store.activations = [_activation(2, "alerts", "failed")]
    store.enable_refused = {2: 99}
    assert restart.main(["--url", store.url, "--rulebooks", str(rulebooks)]) == 1
    out = capsys.readouterr().out
    assert "activation id 2 is disabled by this run: enable it by hand" in out
    assert "1 not running, 4 pass(es)" in out
