# Copyright 2026 Everpure, Inc.
# SPDX-License-Identifier: Apache-2.0
"""playbooks/telemetry_check.yml run with ansible-playbook (skipped when it
is not on the PATH) against an array in a thread (tests/fake_services.py).
The array's target test answers 200 with one result per test, each with its
own success flag: the verdict is healthy only when the status is 200 and no
result says it failed, a result without the flag counts by the status, and
the token stays out of the output."""

import importlib.util
import json
import os
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
PLAYBOOK = ROOT / "playbooks" / "telemetry_check.yml"
ANSIBLE_PLAYBOOK = shutil.which("ansible-playbook")
TOKEN = "unit-test-array-token-not-a-real-one"
TCP = {
    "component_name": "CH1.FB9",
    "test_type": "tcp_connectivity",
    "destination": "prom.example.com:9090",
    "result_details": "Successfully verified network connectivity to the target.",
    "success": True,
}
DELIVERY = {
    "component_name": "CH1.FB9",
    "test_type": "otlp_metric_delivery_test",
    "destination": "prom.example.com:9090/api/v1/otlp/v1/metrics",
    "result_details": "The test metric was successfully delivered to the target.",
    "success": True,
}
REFUSED = dict(
    DELIVERY, success=False, result_details="The target answered 404 to the metric."
)

pytestmark = pytest.mark.skipif(
    ANSIBLE_PLAYBOOK is None, reason="ansible-playbook is not on PATH"
)


@pytest.fixture
def array():
    spec = importlib.util.spec_from_file_location(
        "fake_services", ROOT / "tests" / "fake_services.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    server = module.Services().start()
    server.array_token = TOKEN
    try:
        yield server
    finally:
        server.stop()


def _run(tmp_path, array):
    """Run the check once; return (rc, output, the telemetry_check record)."""
    alert_log = tmp_path / "alerts.log"
    inventory = tmp_path / "inventory.json"
    inventory.write_text(
        json.dumps(
            {
                "all": {
                    "vars": {
                        "ansible_connection": "local",
                        "ansible_python_interpreter": "{{ ansible_playbook_python }}",
                    },
                    "hosts": {
                        "localhost": {},
                        "fb-a": {"fb_url": array.url, "api_token": TOKEN},
                    },
                }
            }
        )
    )
    extra = tmp_path / "extra_vars.json"
    extra.write_text(
        json.dumps(
            {
                "target_array": "fb-a",
                "alert": "FlashBladeTelemetrySilent",
                "policy": "device_space_metrics",
                "telemetry_target_name": "eda-prom",
                "prometheus_url": "",
                "alert_log": str(alert_log),
            }
        )
    )
    env = dict(os.environ)
    env.pop("ANSIBLE_CONFIG", None)
    env.update(
        {
            "ANSIBLE_LOCALHOST_WARNING": "False",
            "ANSIBLE_NOCOLOR": "1",
            "ANSIBLE_FORCE_COLOR": "0",
            "ANSIBLE_VERBOSITY": "1",
            "PYTHONWARNINGS": "ignore",
        }
    )
    proc = subprocess.run(
        [ANSIBLE_PLAYBOOK, "-i", str(inventory), "-e", f"@{extra}", str(PLAYBOOK)],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    records = []
    if alert_log.exists():
        records = [json.loads(line) for line in alert_log.read_text().splitlines()]
    return proc.returncode, proc.stdout + proc.stderr, records


@pytest.mark.parametrize(
    "status, body, verdict",
    [
        (200, {"items": [TCP, DELIVERY]}, "healthy"),
        (200, {"items": [TCP, REFUSED]}, "pipeline"),
        # a result without the flag counts by the status
        (200, {"items": [{"component_name": "CH1.FB8"}]}, "healthy"),
        (200, {"items": []}, "healthy"),
        # an array that answers 400 without a body, receiver or not
        (400, None, "pipeline"),
    ],
    ids=["all passed", "one failed", "no flag", "no results", "refused"],
)
def test_verdict_reads_each_result_of_the_arrays_test(
    tmp_path, array, status, body, verdict
):
    array.array_test_status = status
    array.array_test_body = body
    rc, output, records = _run(tmp_path, array)
    assert rc == 0, output
    assert TOKEN not in output
    assert len(records) == 1
    record = records[0]
    assert record["kind"] == "telemetry_check"
    assert record["verdict"] == verdict
    assert record["test_status"] == status
    assert record["target_found"] is True and record["target_enabled"] is True
    assert record["array_reachable"] is True
    assert ("POST", "/api/logout") in array.array_requests


def test_a_failed_result_is_named_in_the_outcome(tmp_path, array):
    array.array_test_body = {"items": [TCP, REFUSED]}
    rc, output, records = _run(tmp_path, array)
    assert rc == 0, output
    outcome = records[0]["outcome"]
    assert "both ends answer but the array could not deliver" in outcome
    assert "test 200" in outcome
    assert "failed: otlp_metric_delivery_test" in outcome
    assert "The target answered 404 to the metric." in outcome
    assert "tcp_connectivity" not in outcome
    assert "verdict pipeline ::" in output
