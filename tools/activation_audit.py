#!/usr/bin/env python3
# Copyright 2026 Everpure, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Audit the FlashBlade activations on an Ansible Automation Platform EDA
controller against the extra vars they should carry, and recreate the
drifted ones.

    export AAP_TOKEN=...
    python tools/activation_audit.py --url https://aap.example.com --vars vars/local-site.yml
    python tools/activation_audit.py --url ... --vars ... --recreate

In a platform job the built-in "Red Hat Ansible Automation Platform"
credential type injects the token as AAP_TOKEN, the gateway as AAP_HOSTNAME
and the TLS setting as AAP_VALIDATE_CERTS (CONTROLLER_HOST and
CONTROLLER_VERIFY_SSL as well); --url and --insecure default to those, so a
job template or schedule on the platform runs this tool with no address on
its command line.

An activation keeps the extra vars it was created with. aap/seed.yml renders
them from the site vars file laid over vars/example.yml, minus the keys the
attached credentials inject (purefb_arrays and config_arrays from the fleet
credential, orchestrator_url from the orchestrator credential when it is
attached) and the keys only the brief's job template reads, plus
aap_organization. This tool renders the same thing from the
same files and compares it with the activation of every platform rulebook
("FlashBlade rulebook - <file stem>", read by its full name; the controller's
list is never asked for): keys that differ, are missing or are extra, values
that are still example placeholders (example.com, the documentation IP ranges,
REPLACE_AT_), activations that are disabled or not running, and names with
no activation at all. It also compares the credentials: an activation carries
the ones its rulebook uses in the decision environment (CREDENTIAL_NEEDS, the
marks the seed attaches by) and no other of the seed's, because the rule
engine decrypts every injected value before it starts and a start has a
time budget. The exit
status is 1 when anything is wrong, so a schedule can run it. With
--recreate each activation whose vars differ from the expected ones, or
that carries a credential its rulebook does not use, is
deleted and created again with those vars and the same project, rulebook,
decision environment, policies and enabled flag, and its credentials less
the unused ones (--enable
creates it enabled whatever flag the old one carried); a placeholder-only,
disabled or stopped activation is reported, not recreated,
and nothing is recreated while the expected vars themselves carry a
placeholder. Every delete and create is printed as it happens, old id and
new id, because the Rule Audit rows stay under the old id. The token comes
from the environment only and is never printed. Python 3.9+, standard
library plus PyYAML.
"""

import argparse
import http.client
import json
import os
import pathlib
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
PREFIX = "FlashBlade rulebook - "
INJECTED = ("purefb_arrays", "config_arrays")
# Keys of the vars file that only a job template's playbook reads
# (aap/seed.yml: brief_keys). No rulebook uses them and the seed gives
# them to no activation.
JOB_ONLY = (
    "brief_hours",
    "brief_still_minutes",
    "brief_groups_shown",
    "brief_post_when_empty",
    "brief_model_labels",
    "brief_labels",
    "llm_enabled",
    "llm_url",
    "llm_model",
    "llm_timeout_s",
    "llm_num_ctx",
    "llm_num_predict",
    "llm_max_prompt_chars",
)
ORCHESTRATOR_CREDENTIAL = "Orchestrator"
# The credentials the seed makes for an activation, by the lead of their
# names, and the marks in a rulebook's text that call for each (None: every
# rulebook, for its run_job_template actions). aap/seed.yml attaches by the
# same marks.
CREDENTIAL_NEEDS = (
    ("Platform user", None),
    ("FlashBlade fleet", ("purefb_arrays", "config_arrays")),
    ("FlashBlade object store", ("purefb_object_audit",)),
    ("Orchestrator service account", ("orchestrator_url",)),
)
PLACEHOLDER_MARKS = (
    "example.com",
    "192.0.2.",
    "198.51.100.",
    "203.0.113.",
    "REPLACE_AT_",
    "changeme",
)
ENV_TOKEN = "AAP_TOKEN"
# the gateway and the TLS setting as the platform's own credential type
# injects them into a job (the first set wins)
ENV_URL = ("AAP_HOSTNAME", "CONTROLLER_HOST")
ENV_VERIFY = ("AAP_VALIDATE_CERTS", "CONTROLLER_VERIFY_SSL")
TIMEOUT_SECONDS = 60
# the gateway answers 500, 502, 503, 504 and also 403 while the platform is
# busy, for minutes at a time; a read is retried for this long before the
# audit gives up (a write is retried on those answers too, a dropped
# connection only on a read, whose repeat is harmless)
REQUEST_RETRIES = 24
RETRY_SLEEP_SECONDS = 5
TRANSIENT_STATUS = (403, 500, 502, 503, 504)
# The activations listing takes about ten seconds whatever the page size and,
# timed out at the gateway, gets the EDA API ejected for every reader for a
# while; a read filtered by name answers in about a second. The name filter is
# a case-insensitive substring match and the only filter the API applies, so
# the exact match is made here. One page holds every activation of one name.
NAME_PAGE_SIZE = 200
RULEBOOK_DIR = ROOT / "extensions" / "eda" / "rulebooks" / "platform"
DELETE_WAIT_SECONDS = 120
NAME_WAIT_SECONDS = 300
NAME_TAKEN = "activation with this name already exists"
BODY_UNREADABLE = "(body unreadable)"


class AuditError(Exception):
    """The platform could not be read or written as asked."""


def env_url():
    """The gateway from the environment, without an /api/... path the
    credential's host may carry; empty when unset."""
    for name in ENV_URL:
        value = os.environ.get(name, "").strip()
        if value:
            return re.sub(r"/api/.*$", "", value.rstrip("/"))
    return ""


def env_insecure():
    """True when the environment says not to verify the certificate."""
    for name in ENV_VERIFY:
        value = os.environ.get(name, "").strip().lower()
        if value:
            return value in ("false", "0", "no", "off")
    return False


# ---------------------------------------------------------------- the maths
def expected_extra_vars(example, site, organization, orchestrator_attached):
    """What the seed renders: the site file over the example, minus the
    credential-injected keys and the keys only a job template reads, plus
    aap_organization."""
    merged = dict(example or {})
    merged.update(site or {})
    for key in INJECTED + JOB_ONLY:
        merged.pop(key, None)
    if orchestrator_attached:
        merged.pop("orchestrator_url", None)
    merged["aap_organization"] = organization
    return merged


def needed_credentials(rulebook_text):
    """The leads of the credential names an activation of this rulebook
    uses in the decision environment."""
    return [
        lead
        for lead, marks in CREDENTIAL_NEEDS
        if marks is None or any(mark in rulebook_text for mark in marks)
    ]


def unused_credentials(detail, rulebook_text):
    """The attached credentials of the seed's kinds that the rulebook does
    not use; a credential of another kind is the site's own and is left."""
    needed = tuple(needed_credentials(rulebook_text))
    known = tuple(lead for lead, _ in CREDENTIAL_NEEDS)
    return [
        c
        for c in detail.get("eda_credentials", [])
        if isinstance(c, dict)
        and str(c.get("name", "")).startswith(known)
        and not str(c.get("name", "")).startswith(needed)
    ]


def without_unused_credentials(detail, rulebook_text):
    """The activation's detail with the unused credentials taken off."""
    drop = {c.get("id") for c in unused_credentials(detail, rulebook_text)}
    trimmed = dict(detail)
    trimmed["eda_credentials"] = [
        c
        for c in detail.get("eda_credentials", [])
        if not (isinstance(c, dict) and c.get("id") in drop)
    ]
    return trimmed


def credential_problems(detail, rulebook_text):
    """What is wrong with the activation's credentials, as text lines."""
    return [
        f"carries credential {c.get('name')!r}, which its rulebook does not use"
        for c in unused_credentials(detail, rulebook_text)
    ]


def placeholders(variables, allow=()):
    """(key, value) pairs whose value is still an example placeholder. The
    orchestrator URL only counts while the orchestrator route is on."""
    found = []
    enabled = bool(variables.get("orchestrator_enabled", False))
    for key, value in sorted(variables.items()):
        if key in allow:
            continue
        if key == "orchestrator_url" and not enabled:
            continue
        text = json.dumps(value, default=str) if not isinstance(value, str) else value
        if any(mark in text for mark in PLACEHOLDER_MARKS):
            found.append((key, value))
    return found


def diff_vars(expected, live):
    """Keys the live activation lacks, has extra, or carries another value for."""
    missing = sorted(k for k in expected if k not in live)
    extra = sorted(k for k in live if k not in expected)
    changed = {
        k: (expected[k], live[k])
        for k in sorted(expected)
        if k in live and live[k] != expected[k]
    }
    return {"missing": missing, "extra": extra, "changed": changed}


def live_vars(detail):
    """The activation's extra vars as a mapping (empty when absent)."""
    live = yaml.safe_load(detail.get("extra_var") or "") or {}
    return live if isinstance(live, dict) else None


def has_drift(detail, expected):
    """True when the activation's vars differ from the expected ones."""
    live = live_vars(detail)
    if live is None:
        return True
    diff = diff_vars(expected, live)
    return bool(diff["missing"] or diff["extra"] or diff["changed"])


def _short(value):
    text = json.dumps(value, default=str) if not isinstance(value, str) else value
    return text if len(text) <= 60 else text[:57] + "..."


def audit_activation(detail, expected, allow=()):
    """One activation's problems as text lines; an empty list is a clean one."""
    live = live_vars(detail)
    if live is None:
        return ["extra vars are not a mapping"]
    problems = []
    diff = diff_vars(expected, live)
    for key in diff["missing"]:
        problems.append(f"missing {key} (expected {_short(expected[key])})")
    for key in diff["extra"]:
        problems.append(f"extra {key}")
    for key, (want, got) in diff["changed"].items():
        problems.append(f"{key} is {_short(got)}, expected {_short(want)}")
    for key, value in placeholders(live, allow):
        problems.append(f"placeholder {key}={_short(value)}")
    if not detail.get("is_enabled", True):
        problems.append("disabled")
    status = detail.get("status")
    if status and status != "running":
        problems.append(f"status {status}")
    return problems


# ------------------------------------------------------------ the platform
class Client:
    def __init__(self, url, token, insecure=False):
        self.base = url.rstrip("/")
        self.token = token
        self.context = ssl.create_default_context()
        if insecure:
            self.context.check_hostname = False
            self.context.verify_mode = ssl.CERT_NONE

    def request(self, method, path, body=None, retries=None):
        retries = REQUEST_RETRIES if retries is None else retries
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={
                "Authorization": "Bearer " + self.token,
                "Content-Type": "application/json",
            },
        )
        for attempt in range(retries):
            try:
                with urllib.request.urlopen(
                    request, context=self.context, timeout=TIMEOUT_SECONDS
                ) as response:
                    raw = response.read()
                    status = response.status
            except urllib.error.HTTPError as exc:
                if exc.code in TRANSIENT_STATUS and attempt + 1 < retries:
                    time.sleep(RETRY_SLEEP_SECONDS)
                    continue
                try:
                    detail = exc.read()[:300].decode(errors="replace")
                except (OSError, http.client.HTTPException):
                    detail = BODY_UNREADABLE
                raise AuditError(f"{method} {path}: HTTP {exc.code} {detail}") from None
            except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
                if method == "GET" and attempt + 1 < retries:
                    time.sleep(RETRY_SLEEP_SECONDS)
                    continue
                raise AuditError(f"{method} {path}: {exc}") from None
            if not raw:
                return status, None
            try:
                return status, json.loads(raw)
            except ValueError:
                raise AuditError(
                    f"{method} {path}: HTTP {status} with a body that is not JSON: "
                    f"{raw[:100]!r}"
                ) from None
        raise AuditError(f"{method} {path}: gave up after {retries} attempts")

    def activations_named(self, name):
        """The activations whose name is exactly `name` (the controller's
        filter is a substring match, so `alerts` also answers `alerts copy`)."""
        query = urllib.parse.urlencode({"page_size": NAME_PAGE_SIZE, "name": name})
        return [
            a
            for a in self.list_all(f"/api/eda/v1/activations/?{query}")
            if a.get("name") == name
        ]

    def list_all(self, path):
        items = []
        while path:
            status, page = self.request("GET", path)
            if not isinstance(page, dict):
                raise AuditError(f"GET {path}: the answer is not an object")
            items.extend(page.get("results", []))
            nxt = page.get("next")
            if nxt and nxt.startswith("http"):
                nxt = nxt[nxt.index("/api/") :] if "/api/" in nxt else None
            path = nxt
        return items


def expected_activation_names(rulebook_dir):
    """One activation per platform rulebook file, named as the seed names it."""
    return sorted(PREFIX + p.stem for p in pathlib.Path(rulebook_dir).glob("*.yml"))


def _ref(detail, key):
    value = detail.get(key)
    return value.get("id") if isinstance(value, dict) else detail.get(key + "_id")


def orchestrator_attached(detail):
    return any(
        ORCHESTRATOR_CREDENTIAL.lower() in str(c.get("name", "")).lower()
        for c in detail.get("eda_credentials", [])
        if isinstance(c, dict)
    )


def recreate(client, detail, extra_var_text, say, wait_seconds=360, enabled=None):
    """Delete the activation and create it again with new extra vars and the
    same everything else (the enabled flag too, unless `enabled` says
    otherwise), saying what happens as it happens; returns the new
    activation's id and status."""
    old_id = detail["id"]
    name = detail["name"]
    body = {
        "name": name,
        "description": detail.get("description") or "",
        "project_id": _ref(detail, "project"),
        "rulebook_id": _ref(detail, "rulebook"),
        "decision_environment_id": _ref(detail, "decision_environment"),
        "organization_id": _ref(detail, "organization"),
        "extra_var": extra_var_text,
        "eda_credentials": [
            c["id"] for c in detail.get("eda_credentials", []) if isinstance(c, dict)
        ],
        "restart_policy": detail.get("restart_policy") or "on-failure",
        "log_level": detail.get("log_level") or "error",
        "is_enabled": (
            bool(detail.get("is_enabled", True)) if enabled is None else bool(enabled)
        ),
    }
    missing = [
        k
        for k in (
            "project_id",
            "rulebook_id",
            "decision_environment_id",
            "organization_id",
        )
        if not body[k]
    ]
    if missing:
        raise AuditError(f"{name}: cannot recreate, the detail lacks {missing}")
    say(f"deleting {name} (id {old_id}); its Rule Audit rows stay under that id")
    client.request("POST", f"/api/eda/v1/activations/{old_id}/disable/", {})
    time.sleep(5)
    delete_note = ""
    try:
        client.request("DELETE", f"/api/eda/v1/activations/{old_id}/")
    except AuditError as exc:
        # a delete the gateway answered with a 5xx may have been carried out, and
        # its retry is then refused (404, or 409 while deleting): the id decides
        delete_note = f" (the delete was answered {str(exc)[-100:]})"
        say(f"the delete of {name} was answered {str(exc)[-100:]}; watching the id")
    # the old id's detail decides whether the delete went through (404 once
    # it has); while the gateway cannot be read the wait lasts the
    # name-release window, so a busy platform does not leave the activation
    # deleted and not recreated
    started = time.monotonic()
    read_error = None
    gone = False
    while time.monotonic() - started < (
        NAME_WAIT_SECONDS if read_error else DELETE_WAIT_SECONDS
    ):
        time.sleep(5)
        try:
            client.request("GET", f"/api/eda/v1/activations/{old_id}/")
        except AuditError as exc:
            if re.search(r": HTTP 404 ", str(exc)):
                gone = True
                break
            read_error = exc
            say(
                f"could not read {name} (id {old_id}) after the delete ({exc}); trying again"
            )
            continue
        read_error = None
    if not gone:
        if read_error is not None:
            raise AuditError(
                f"{name}: id {old_id} could not be read for "
                f"{NAME_WAIT_SECONDS} s after the delete ({read_error})"
                f"{delete_note}; check whether it is gone, then run "
                "aap/seed.yml to create it again"
            )
        raise AuditError(
            f"{name}: id {old_id} still present {DELETE_WAIT_SECONDS} s after the delete{delete_note}; not recreating"
        )
    expected = yaml.safe_load(extra_var_text) or {}
    status = created = None
    last_error = ""
    deadline = time.monotonic() + NAME_WAIT_SECONDS
    while True:
        try:
            status, created = client.request("POST", "/api/eda/v1/activations/", body)
            if isinstance(created, dict) and created.get("id") is not None:
                break
            last_error = f"POST answered {status} with no activation in the body"
            created = None
        except AuditError as exc:
            last_error = str(exc)
        # The create did not come back whole. Either the controller still holds
        # the name after the delete, or it carried the create out and the
        # gateway lost the answer (a 5xx, a timeout, an empty body, then
        # "already exists" on the retry): look the name up before deciding.
        found = None
        try:
            same_name = [
                a for a in client.activations_named(name) if a.get("id") != old_id
            ]
            if same_name:
                status, found = client.request(
                    "GET", f"/api/eda/v1/activations/{same_name[0]['id']}/"
                )
        except AuditError as exc:
            say(
                f"could not look {name} up after the failed create ({exc}); trying again"
            )
        if isinstance(found, dict) and found.get("id") is not None:
            if has_drift(found, expected):
                raise AuditError(
                    f"{name}: deleted (was id {old_id}) and an activation of that "
                    f"name appeared as id {found['id']} with other extra vars; "
                    "not touching it"
                )
            say(
                f"the create of {name} had gone through as id {found['id']} "
                "although the gateway answered an error; keeping it"
            )
            created = found
            break
        name_held = NAME_TAKEN in last_error
        refused = (
            re.match(r"POST \S+: HTTP 4\d\d ", last_error)
            and not name_held
            and BODY_UNREADABLE not in last_error
        )
        if refused:
            # the controller refused the body; no amount of waiting changes that
            raise AuditError(
                f"{name}: deleted (was id {old_id}) and the controller refused the "
                f"create: {last_error}; fix the cause, then run aap/seed.yml to "
                "create it again"
            )
        if time.monotonic() >= deadline:
            raise AuditError(
                f"{name}: deleted (was id {old_id}) but no create went through in "
                f"{NAME_WAIT_SECONDS} s (last answer: {last_error}); "
                "run aap/seed.yml to create it again"
            )
        if name_held:
            say(f"the controller still holds the name {name}; waiting")
        else:
            say(f"the create of {name} failed ({last_error[-100:]}); trying again")
        time.sleep(5)
    if not isinstance(created, dict) or "id" not in created:
        raise AuditError(
            f"{name}: deleted (was id {old_id}) but the create answered {status} "
            f"{str(created)[:200]}; run aap/seed.yml to create it again"
        )
    new_id = created["id"]
    say(f"created {name} as id {new_id}")
    state = created.get("status")
    if not body["is_enabled"]:
        # a disabled activation does not start; nothing to wait for
        return new_id, state
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        time.sleep(10)
        try:
            status, current = client.request(
                "GET", f"/api/eda/v1/activations/{new_id}/"
            )
        except AuditError as exc:
            say(f"could not read {name} (id {new_id}) ({exc}); still waiting")
            continue
        state = current.get("status") if isinstance(current, dict) else state
        if state == "running":
            break
    return new_id, state


# -------------------------------------------------------------------- main
def _line(entry):
    if not entry["problems"]:
        return f"{entry['name']}: ok ({entry['status']})"
    if entry["id"] is None:
        return f"{entry['name']}: " + "; ".join(entry["problems"])
    return f"{entry['name']} (id {entry['id']}): " + "; ".join(entry["problems"])


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="activation_audit",
        description="Compare every FlashBlade activation's extra vars and credentials "
        "with what the seed would give it; optionally recreate the drifted ones.",
    )
    parser.add_argument(
        "--url",
        default="",
        help="the platform gateway, e.g. https://aap.example.com (default: "
        "AAP_HOSTNAME or CONTROLLER_HOST in the environment)",
    )
    parser.add_argument(
        "--vars",
        required=True,
        metavar="FILE",
        help="the site vars file the seed uses (FBEDA_VARS)",
    )
    parser.add_argument(
        "--example",
        default=str(ROOT / "vars" / "example.yml"),
        metavar="FILE",
        help="the example vars file the site file is laid over (default vars/example.yml)",
    )
    parser.add_argument(
        "--organization",
        default="FlashBlade",
        help="aap_organization (default FlashBlade)",
    )
    parser.add_argument(
        "--rulebooks",
        default=str(RULEBOOK_DIR),
        metavar="DIR",
        help="the platform rulebook directory whose files name the expected "
        "activations (default extensions/eda/rulebooks/platform)",
    )
    parser.add_argument(
        "--allow",
        action="append",
        default=[],
        metavar="KEY",
        help="accept a placeholder value for this key (repeatable)",
    )
    parser.add_argument(
        "--recreate",
        action="store_true",
        help="delete and recreate every activation whose vars differ from the expected "
        "ones or that carries a credential its rulebook does not use",
    )
    parser.add_argument(
        "--enable",
        action="store_true",
        help="with --recreate, create the new activation enabled whatever flag the "
        "old one carried (after a sweep disabled it)",
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="do not verify the TLS certificate (default: AAP_VALIDATE_CERTS or "
        "CONTROLLER_VERIFY_SSL false in the environment)",
    )
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)

    token = os.environ.get(ENV_TOKEN, "")
    if not token:
        parser.error(f"set {ENV_TOKEN} in the environment")
    url = args.url or env_url()
    if not url:
        parser.error(f"give --url or set {ENV_URL[0]} in the environment")
    insecure = args.insecure or env_insecure()
    try:
        example = yaml.safe_load(pathlib.Path(args.example).read_text()) or {}
        site = yaml.safe_load(pathlib.Path(args.vars).read_text()) or {}
    except (OSError, yaml.YAMLError) as exc:
        parser.error(f"cannot read the vars files: {exc}")

    # progress goes to stdout as it happens, or to stderr when stdout is the JSON report
    def say(text):
        print(text, file=sys.stderr if args.json else sys.stdout)

    names = expected_activation_names(args.rulebooks)
    if not names:
        parser.error(f"no platform rulebook under {args.rulebooks}")

    client = Client(url, token, insecure=insecure)
    report = []
    try:
        activations = []
        for name in names:
            found = client.activations_named(name)
            if not found:
                entry = {
                    "name": name,
                    "id": None,
                    "status": None,
                    "problems": ["not on the controller"],
                    "drift": False,
                }
                report.append(entry)
                if not args.json:
                    say(_line(entry))
            activations.extend(found)
        for summary in sorted(activations, key=lambda a: (a["name"], a["id"])):
            status, detail = client.request(
                "GET", f"/api/eda/v1/activations/{summary['id']}/"
            )
            if not isinstance(detail, dict):
                raise AuditError(
                    f"GET /api/eda/v1/activations/{summary['id']}/: "
                    "the answer is not an object"
                )
            rulebook = pathlib.Path(args.rulebooks) / (
                detail["name"][len(PREFIX) :] + ".yml"
            )
            rulebook_text = rulebook.read_text() if rulebook.exists() else ""
            unused = unused_credentials(detail, rulebook_text)
            # the vars are judged against the credentials the activation
            # keeps: what an unused one injected is expected back in the vars
            kept = without_unused_credentials(detail, rulebook_text)
            attached = orchestrator_attached(kept)
            expected = expected_extra_vars(example, site, args.organization, attached)
            allow = list(args.allow)
            if "orchestrator_url" not in rulebook_text:
                # a rulebook that never reads the URL cannot act on a placeholder
                allow.append("orchestrator_url")
            problems = credential_problems(detail, rulebook_text) + audit_activation(
                detail, expected, allow
            )
            entry = {
                "name": detail["name"],
                "id": detail["id"],
                "status": detail.get("status"),
                "problems": problems,
                "drift": has_drift(detail, expected) or bool(unused),
            }
            detail = kept
            if entry["drift"] and args.recreate:
                stuck = placeholders(expected, args.allow)
                if stuck:
                    entry["problems"].append(
                        "expected vars still carry placeholder "
                        + ", ".join(k for k, _ in stuck)
                        + "; fix the site file before recreating"
                    )
                    entry["not_recreated"] = True
                else:
                    if not args.json:
                        say(_line(entry))
                    text = yaml.safe_dump(
                        expected, default_flow_style=False, sort_keys=False
                    )
                    new_id, state = recreate(
                        client, detail, text, say, enabled=True if args.enable else None
                    )
                    entry["recreated"] = {
                        "old_id": detail["id"],
                        "new_id": new_id,
                        "status": state,
                    }
                    report.append(entry)
                    continue
            report.append(entry)
            if not args.json:
                say(_line(entry))
    except AuditError as exc:
        # say what was done before the failure, so the old -> new ids survive it
        for entry in report:
            if entry.get("recreated"):
                r = entry["recreated"]
                print(
                    f"{entry['name']}: recreated as id {r['new_id']} ({r['status']}); was id {r['old_id']}",
                    file=sys.stderr,
                )
        print(f"activation_audit: {exc}", file=sys.stderr)
        return 1

    wrong = 0
    for entry in report:
        recreated = entry.get("recreated")
        if recreated:
            if recreated["status"] != "running":
                wrong += 1
            continue
        if entry["problems"]:
            wrong += 1
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        for entry in report:
            if entry.get("recreated"):
                r = entry["recreated"]
                print(
                    f"    {entry['name']}: recreated as id {r['new_id']} ({r['status']}); "
                    f"the old id {r['old_id']} keeps its Rule Audit rows"
                )
    print(
        f"activation_audit: {len(report)} activation(s), {wrong} wrong"
        + (", drifted ones recreated" if args.recreate else ""),
        file=sys.stderr,
    )
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
