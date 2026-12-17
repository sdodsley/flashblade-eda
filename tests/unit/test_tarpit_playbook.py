# Copyright 2026 Everpure, Inc.
# SPDX-License-Identifier: Apache-2.0
"""playbooks/tarpit.yml run with ansible-playbook (skipped when it is not on
the PATH, or when the collection under ./collections is not this tree's:
make collection) against an array in a thread (tests/fake_services.py). A
file system matching a glob in contain_exclude_file_systems is never
tarpitted: the apply reads it, writes nothing and records it as left alone.
A lift is not refused for it, and the token stays out of the output."""

import importlib.util
import json
import os
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
PLAYBOOK = ROOT / "playbooks" / "tarpit.yml"
INSTALLED = ROOT / "collections" / "ansible_collections" / "sdodsley" / "flashblade_eda"
SHIPPED = ["plugins/modules/purefb_qos.py"]
ANSIBLE_PLAYBOOK = shutil.which("ansible-playbook")
TOKEN = "unit-test-array-token-not-a-real-one"
SHARE = "share-0a1b2c3d-manila"


def _current():
    """The collection the playbook resolves is this tree's."""
    return all(
        (INSTALLED / rel).exists()
        and (INSTALLED / rel).read_bytes() == (ROOT / rel).read_bytes()
        for rel in SHIPPED
    )


pytestmark = [
    pytest.mark.skipif(
        ANSIBLE_PLAYBOOK is None, reason="ansible-playbook is not on PATH"
    ),
    pytest.mark.skipif(
        not _current(), reason="./collections does not hold this tree: make collection"
    ),
]


@pytest.fixture
def array():
    spec = importlib.util.spec_from_file_location(
        "fake_services", ROOT / "tests" / "fake_services.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    server = module.Services().start()
    server.array_token = TOKEN
    server.array_file_systems = {SHARE: {"name": SHARE, "qos_policy": {"name": None}}}
    try:
        yield server
    finally:
        server.stop()


def _run(tmp_path, array, action, exclude):
    """Run the playbook once; return (rc, output, the tarpit records)."""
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
                "file_system": SHARE,
                "action": action,
                "tarpit_ops_per_sec": 100,
                "contain_exclude_file_systems": exclude,
                "reason": "60% of the array for 3 polls",
                "alert_log": str(alert_log),
            }
        )
    )
    env = dict(os.environ)
    env.pop("ANSIBLE_CONFIG", None)
    env.update(
        {
            "ANSIBLE_COLLECTIONS_PATH": f"{ROOT / 'collections'}:{pathlib.Path.home() / '.ansible' / 'collections'}",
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
    "globs",
    [["share-*-manila"], ["eda-*", "share-*-manila"], [SHARE]],
    ids=["glob", "second glob", "exact name"],
)
def test_an_excluded_file_system_is_read_and_left_alone(tmp_path, array, globs):
    rc, output, records = _run(tmp_path, array, "apply", globs)
    assert rc == 0, output
    assert TOKEN not in output
    assert len(records) == 1
    record = records[0]
    assert record["kind"] == "tarpit" and record["file_system"] == SHARE
    assert record["outcome"] == "left alone: excluded by contain_exclude_file_systems"
    assert record["changed"] is False and record["severity"] == "info"
    # the read, its login and logout, the versions list; nothing else
    assert {method for method, _ in array.array_requests} <= {"GET", "POST"}
    assert {path for method, path in array.array_requests if method == "POST"} == {
        "/api/login",
        "/api/logout",
    }
    assert [
        path
        for method, path in array.array_requests
        if method == "GET" and not path.endswith("/api_version")
    ] == ["/api/2.30/file-systems"]


def test_a_lift_is_not_refused_for_an_excluded_file_system(tmp_path, array):
    rc, output, records = _run(tmp_path, array, "lift", ["share-*-manila"])
    assert rc == 0, output
    assert records[0]["outcome"] == "not tarpitted"
    assert records[0]["changed"] is False
