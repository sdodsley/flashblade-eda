#!/usr/bin/env python3
# Copyright 2026 Everpure, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Bring back the FlashBlade activations that are not running, one at a
time, once the EDA controller answers again.

    export AAP_TOKEN=...
    python tools/activation_restart.py --url https://aap.example.com [--wait-minutes 15]
    python tools/activation_restart.py --url https://aap.example.com --reset

A host reboot brings a containerized platform back on its own, and the
activation worker starts again the activations the shutdown ended, trying
each a few times; one it has given up on is marked failed and left there.
This tool waits for the EDA API (/api/eda/v1/status/) for up to
--wait-minutes, then reads the activation of every platform rulebook by
its full name ("FlashBlade rulebook - <file stem>", never the listing),
leaves the disabled and the running ones alone, and waits for one the
platform is still bringing up: a start under way, and a failed one for as
long as the worker may still retry it (GRACE_SECONDS). Only an activation
that stays down is started from here, by disabling it and enabling it
again, waiting for it to run before the next, up to three times each.

Disable and enable, not the restart endpoint: the EDA server stops
retrying an activation after five failed starts, and nothing clears the
count it keeps for that but enabling a disabled activation. A start that
succeeds does not, the restart endpoint does not, and a host reboot adds
one for every activation, so the count grows until one failed start
leaves an activation failed. --reset disables and enables every enabled
activation, one at a time, whatever its status, which clears the count
after a reboot; each one starts again and acts on what is open at its
start.

It makes at least two passes, ninety seconds apart: the first reads after
the API comes up can show an activation as running from before the
reboot, which the worker marks failed seconds later; a pass that finds
nothing to do ends the run. A reset is one pass when every activation
runs after it; what does not is tended by the passes that follow. An
activation the tool disabled and could not enable again is enabled by the
next pass, and named at the end if it is still disabled. Nothing but
these names is touched. The exit status is 1 when the API never answered or an
activation does not run at the end, so a oneshot unit's ExecMainStatus
tells the result; a rulebook file whose activation is missing is reported
and left to the audit. The gateway, the token and the TLS setting come
from the same flags and environment as tools/activation_audit.py
(AAP_HOSTNAME, AAP_TOKEN, AAP_VALIDATE_CERTS); the token is never printed.
Python 3.9+, standard library plus PyYAML (through the audit module).
"""

import argparse
import os
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import activation_audit as audit  # noqa: E402

API_STATUS = "/api/eda/v1/status/"
POLL_SECONDS = 10  # between reads while waiting for the API or for a start
START_WAIT_SECONDS = 300  # for one activation to reach running
GRACE_SECONDS = 120  # a failed activation is the worker's to retry this long
STOP_WAIT_SECONDS = 120  # for a disabled activation to stop, then to enable
STARTS = 3  # starts of one activation from here before giving up
GAP_SECONDS = 10  # after a start, before the next activation
PASSES = 4  # passes over the names before giving up
PASS_GAP_SECONDS = 90  # between two passes
# statuses that end by themselves: the start is under way or being undone
IN_FLIGHT = ("starting", "pending", "stopping", "workers offline")
# statuses in which the EDA server refuses to enable an activation
BUSY = ("starting", "stopping", "deleting", "running", "unresponsive")


class Stranded(audit.AuditError):
    """The activation was disabled from here and could not be enabled again."""


def wait_for_api(client, minutes, say):
    """True once the EDA API answers its status call with 200; False when
    the minutes run out first."""
    started = time.monotonic()
    deadline = started + minutes * 60
    last = "no answer"
    while True:
        try:
            status, _ = client.request("GET", API_STATUS, retries=1)
            if status == 200:
                say(f"the EDA API answered after {int(time.monotonic() - started)} s")
                return True
            last = f"HTTP {status}"
        except audit.AuditError as exc:
            last = str(exc)
        if time.monotonic() >= deadline:
            say(
                f"activation_restart: the EDA API did not answer within "
                f"{minutes:g} minute(s): {last}"
            )
            return False
        time.sleep(POLL_SECONDS)


def read(client, aid):
    status, detail = client.request("GET", f"/api/eda/v1/activations/{aid}/")
    if not isinstance(detail, dict):
        raise audit.AuditError(
            f"GET /api/eda/v1/activations/{aid}/: the answer is not an object"
        )
    return detail


def wait_running(client, aid):
    """Read the activation until it runs; until it has stayed out of a
    start for GRACE_SECONDS, which is the worker having given it up; or
    until START_WAIT_SECONDS have passed. The last detail read."""
    deadline = time.monotonic() + START_WAIT_SECONDS
    down_since = None
    while True:
        detail = read(client, aid)
        status = detail.get("status")
        now = time.monotonic()
        if status == "running":
            return detail
        if status in IN_FLIGHT:
            down_since = None
        else:
            if down_since is None:
                down_since = now
            if now - down_since >= GRACE_SECONDS:
                return detail
        if now >= deadline:
            return detail
        time.sleep(POLL_SECONDS)


def start(client, aid):
    """Disable the activation, wait for it to stop, enable it: the one way
    to start it that also clears the server's count of failed starts.
    Stranded when the enable is refused to the end: the activation is then
    disabled by this tool, and the next pass enables it."""
    client.request("POST", f"/api/eda/v1/activations/{aid}/disable/", body={})
    deadline = time.monotonic() + STOP_WAIT_SECONDS
    while True:
        detail = read(client, aid)
        if not detail.get("is_enabled") and detail.get("status") not in BUSY:
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(POLL_SECONDS)
    deadline = time.monotonic() + STOP_WAIT_SECONDS
    while True:
        try:
            client.request("POST", f"/api/eda/v1/activations/{aid}/enable/", body={})
            return
        except audit.AuditError as exc:
            # the server refuses while the stop is still under way
            if time.monotonic() >= deadline:
                raise Stranded(
                    f"disabled from here and not enabled again: {exc}"
                ) from None
        time.sleep(POLL_SECONDS)


def tend(client, aid, name, say, reset=False, ours=False):
    """Bring one activation to running if it is enabled and not there yet,
    or, with `reset`, start it again whatever its status; the final detail
    and the number of starts issued from here. A disabled activation is
    left alone unless an earlier pass of this run disabled it (`ours`)."""
    detail = read(client, aid)
    label = f"{name} (id {aid})"
    if not detail.get("is_enabled") and not ours:
        say(f"{label}: disabled, left alone")
        return detail, 0
    if not reset and not ours:
        if detail.get("status") == "running":
            say(f"{label}: running")
            return detail, 0
        say(f"{label}: {detail.get('status')}, waiting for it")
        detail = wait_running(client, aid)
        if detail.get("status") == "running":
            say(f"{label}: running, started by the platform")
            return detail, 0
    starts = 0
    while starts < STARTS and (detail.get("status") != "running" or not starts):
        starts += 1
        say(
            f"{label}: {detail.get('status')}, disable and enable, start {starts} of {STARTS}"
        )
        start(client, aid)
        time.sleep(POLL_SECONDS)
        detail = wait_running(client, aid)
    if detail.get("status") == "running":
        say(f"{label}: running after {starts} start(s)")
    else:
        say(f"{label}: still {detail.get('status')} after {starts} start(s)")
    return detail, starts


def run_pass(client, names, say, exhausted, stranded, reset=False):
    """One pass over the names: the activations that should run and do not
    at its end, and the number started from here. An activation that used
    its starts in an earlier pass (`exhausted`) is read and reported, not
    started again; one an earlier pass left disabled (`stranded`) is
    enabled."""
    wrong = 0
    started = 0
    for name in names:
        try:
            found = client.activations_named(name)
        except audit.AuditError as exc:
            say(f"{name}: {exc}")
            wrong += 1
            continue
        if not found:
            say(f"{name}: not on the controller")
            continue
        for summary in sorted(found, key=lambda a: a["id"]):
            aid = summary["id"]
            try:
                if aid in exhausted:
                    detail = read(client, aid)
                    starts = 0
                    if detail.get("is_enabled") and detail.get("status") != "running":
                        say(
                            f"{name} (id {aid}): still {detail.get('status')}; gave up earlier"
                        )
                else:
                    detail, starts = tend(
                        client, aid, name, say, reset, aid in stranded
                    )
                    stranded.discard(aid)
                    if starts >= STARTS and detail.get("status") != "running":
                        exhausted.add(aid)
            except Stranded as exc:
                stranded.add(aid)
                say(f"{name} (id {aid}): {exc}")
                wrong += 1
                continue
            except audit.AuditError as exc:
                say(f"{name} (id {aid}): {exc}")
                wrong += 1
                continue
            if starts:
                started += 1
                time.sleep(GAP_SECONDS)
            if detail.get("is_enabled") and detail.get("status") != "running":
                wrong += 1
    return wrong, started


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="activation_restart",
        description="Start, one at a time, every FlashBlade activation that is "
        "enabled and stays down, once the EDA API answers.",
    )
    parser.add_argument(
        "--url",
        default="",
        help="the platform gateway, e.g. https://aap.example.com (default: "
        f"{audit.ENV_URL[0]} or {audit.ENV_URL[1]} in the environment)",
    )
    parser.add_argument(
        "--rulebooks",
        default=str(audit.RULEBOOK_DIR),
        metavar="DIR",
        help="the platform rulebook directory whose files name the activations "
        "(default extensions/eda/rulebooks/platform)",
    )
    parser.add_argument(
        "--wait-minutes",
        type=float,
        default=15,
        metavar="N",
        help="how long to wait for the EDA API to answer (default 15)",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="disable and enable every enabled activation, one at a time, "
        "whatever its status: clears the server's count of failed starts",
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="do not verify the TLS certificate (default: AAP_VALIDATE_CERTS or "
        "CONTROLLER_VERIFY_SSL false in the environment)",
    )
    args = parser.parse_args(argv)

    token = os.environ.get(audit.ENV_TOKEN, "")
    if not token:
        parser.error(f"set {audit.ENV_TOKEN} in the environment")
    url = args.url or audit.env_url()
    if not url:
        parser.error(f"give --url or set {audit.ENV_URL[0]} in the environment")
    names = audit.expected_activation_names(args.rulebooks)
    if not names:
        parser.error(f"no platform rulebook under {args.rulebooks}")

    def say(text):
        print(text, flush=True)

    client = audit.Client(url, token, insecure=args.insecure or audit.env_insecure())
    if not wait_for_api(client, args.wait_minutes, say):
        return 1

    # the first reads after the API comes up can show the state from before
    # the reboot, so at least two passes, until one has nothing to do; a
    # reset starts each activation once, in the first pass, and the passes
    # after it only tend what does not run
    exhausted = set()
    stranded = set()
    started = 0
    number = 0
    for number in range(1, PASSES + 1):
        wrong, now = run_pass(
            client, names, say, exhausted, stranded, args.reset and number == 1
        )
        started += now
        say(f"pass {number}: {now} started, {wrong} not running")
        if not wrong and (args.reset or (number > 1 and not now)):
            break
        if number < PASSES:
            time.sleep(PASS_GAP_SECONDS)
    for aid in sorted(stranded):
        say(f"activation id {aid} is disabled by this run: enable it by hand")
    say(
        f"activation_restart: {len(names)} name(s), {started} started, "
        f"{wrong} not running, {number} pass(es)"
    )
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
