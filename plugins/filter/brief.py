# Copyright 2026 Everpure, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The filters of playbooks/brief.yml: the window's notifications, counted.

Every number the brief shows comes from here. Notifications that say the
same thing about the same array at the same severity are one group: a
subject that opens with a count ("4 x request without session", "7 x request
without session") is compared without it, so the two are one group told
twice; a number anywhere else (an alert code, an object's name) is part of
what is said. A group carries its latest subject, its count, the first and
the last time it was sent and whether it was sent within `still_minutes` of
the window's end. Groups are ordered by severity, then the ones still being
sent, then by count.

    brief_window_start  the window's start, from its end and its hours
    brief_job_records   controller notify jobs as alert-log records
    brief_groups        the totals and the groups of a window
    brief_lines         the brief's own lines, as plain text
    brief_label_schema  the JSON schema that holds an answer to the labels
    brief_label_text    the labels and what belongs under each, as one line
    brief_label_items   one question's data per group shown
    brief_labelled      the groups with the labels that are in the list

Subjects are text from outside: each is shown as one line of plain text,
with control characters gone, a space after each template delimiter and a
length limit, and `brief_label_items` leaves nothing in a line that closes
the block the caller wraps it in.
"""

DOCUMENTATION = r"""
name: brief_groups
short_description: Group and count the notifications of a window.
description:
  - Takes a list of records with C(time) (ISO 8601, UTC), C(severity),
    C(array) and C(subject) and returns C(total), C(by_severity),
    C(group_count), C(skipped), C(start), C(end), C(hours) and C(groups),
    each group with C(array), C(severity), C(subject), C(count), C(first),
    C(last) and C(still_sent).
  - Only records later than C(end) minus C(hours) and no later than C(end)
    count. A record without a subject or a readable time is counted in
    C(skipped).
positional: end, hours, still_minutes
options:
  _input:
    description: The records.
    type: list
    elements: dict
    required: true
  end:
    description: The window's end, ISO 8601 UTC.
    type: str
    required: true
  hours:
    description: The window's length.
    type: int
    default: 24
  still_minutes:
    description: A group last sent this close to the end is still being sent.
    type: int
    default: 120
"""

EXAMPLES = r"""
counted: "{{ records | sdodsley.flashblade_eda.brief_groups(brief_end, 24, 120) }}"
"""

RETURN = r"""
_value:
  description: The totals and the groups.
  type: dict
"""

import datetime
import json
import re
import unicodedata

STAMP = "%Y-%m-%dT%H:%M:%SZ"
MINUTE = "%Y-%m-%dT%H:%MZ"
LEADING_COUNT = re.compile(r"^\d+(?=\s)")
DELIMITER_BRACE = re.compile(r"\{(?=[{%#])")
HEADER_HASH = re.compile(r"#(?=jinja2)")
VAULT = re.compile(r"\$(?=ANSIBLE_VAULT)")
CLOSING_TAG = re.compile(r"<(?=\s*/)")
RANK = {"critical": 0, "warning": 1, "info": 2}
SUBJECT_CHARS = 160
NOT_READ = ("Cc", "Cf", "Cs", "Co", "Zl", "Zp")
LABEL_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,23}$")


def _when(value):
    """The time of an ISO 8601 UTC stamp to the second, or None."""
    try:
        return datetime.datetime.strptime(str(value)[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None


def _end(value, name):
    when = _when(value)
    if when is None:
        raise ValueError(f"{name}: not an ISO 8601 time: {value!r}")
    return when


def _text(value, limit=SUBJECT_CHARS):
    """One line of plain text, at most `limit` characters."""
    text = "".join(
        " " if unicodedata.category(char) in NOT_READ else char for char in str(value)
    )
    text = DELIMITER_BRACE.sub("{ ", text)
    text = HEADER_HASH.sub("# ", text)
    text = VAULT.sub("$ ", text)
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[: limit - 3].rstrip() + "..."
    return text


def brief_window_start(end, hours=24):
    start = _end(end, "brief_window_start") - datetime.timedelta(hours=int(hours))
    return start.strftime(STAMP)


def brief_job_records(jobs):
    """Controller jobs of the notify template as alert-log records: the time
    is the job's finish, the rest travels in its extra variables."""
    records = []
    for job in jobs or []:
        if not isinstance(job, dict):
            continue
        extra = job.get("extra_vars")
        if isinstance(extra, str):
            try:
                extra = json.loads(extra or "{}")
            except ValueError:
                extra = {}
        if not isinstance(extra, dict):
            extra = {}
        records.append(
            {
                "time": str(job.get("finished") or ""),
                "kind": "notify",
                "severity": str(extra.get("severity") or "warning"),
                "array": str(extra.get("target_array") or ""),
                "subject": str(extra.get("subject") or ""),
            }
        )
    return records


def brief_groups(records, end, hours=24, still_minutes=120):
    window_end = _end(end, "brief_groups")
    window_start = window_end - datetime.timedelta(hours=int(hours))
    still = datetime.timedelta(minutes=int(still_minutes))
    rows = []
    skipped = 0
    for record in records or []:
        if not isinstance(record, dict):
            skipped += 1
            continue
        subject = _text(record.get("subject") or "")
        when = _when(record.get("time"))
        if not subject or when is None:
            skipped += 1
            continue
        if window_start < when <= window_end:
            rows.append((when, record, subject))
    groups = {}
    by_severity = {}
    for when, record, subject in sorted(rows, key=lambda row: row[0]):
        severity = _text(record.get("severity") or "warning", 20)
        array = _text(record.get("array") or "", 80)
        by_severity[severity] = by_severity.get(severity, 0) + 1
        key = (array, severity, LEADING_COUNT.sub("N", subject))
        group = groups.setdefault(
            key, {"array": array, "severity": severity, "count": 0, "first": when}
        )
        group["count"] += 1
        group["subject"] = subject
        group["last"] = when
    out = list(groups.values())
    for group in out:
        group["still_sent"] = window_end - group["last"] <= still
    out.sort(
        key=lambda g: (
            RANK.get(g["severity"], 3),
            not g["still_sent"],
            -g["count"],
            g["array"],
            g["subject"],
        )
    )
    for group in out:
        group["first"] = group["first"].strftime(MINUTE)
        group["last"] = group["last"].strftime(MINUTE)
    return {
        "total": len(rows),
        "by_severity": by_severity,
        "group_count": len(out),
        "groups": out,
        "skipped": skipped,
        "start": window_start.strftime(MINUTE),
        "end": window_end.strftime(MINUTE),
        "hours": int(hours),
    }


def _severities(by_severity):
    order = sorted(by_severity, key=lambda name: (RANK.get(name, 3), name))
    return ", ".join(f"{by_severity[name]} {name}" for name in order)


def brief_lines(counted, shown=8):
    """The brief as lines of plain text: a headline with the totals, one
    line per group for the first `shown` groups, with its label when it
    has one, and a count of the rest."""
    total = counted["total"]
    head = f"last {counted['hours']} h to {counted['end']}: "
    if not total:
        return [head + "no notifications"]
    noun = "notification" if total == 1 else "notifications"
    groups = counted["groups"]
    kinds = "1 group" if len(groups) == 1 else f"{len(groups)} groups"
    lines = [f"{head}{total} {noun} ({_severities(counted['by_severity'])}) in {kinds}"]
    for group in groups[: max(int(shown), 0)]:
        where = (
            f" ({group['array']})"
            if group["array"] and group["array"] not in group["subject"]
            else ""
        )
        if group["count"] == 1:
            times = f"at {group['last']}"
        else:
            times = f"{group['first']} to {group['last']}"
        state = "still being sent" if group["still_sent"] else "stopped"
        if group.get("label"):
            state += f"; label: {group['label']}"
        lines.append(
            f"{group['count']} x [{group['severity']}] {group['subject']}{where}, {times}, {state}"
        )
    rest = len(groups) - max(int(shown), 0)
    if rest > 0:
        lines.append(f"and {rest} more " + ("group" if rest == 1 else "groups"))
    return lines


def _label_names(labels):
    """The names of the site's labels: two or more short lower-case words."""
    names = [str(name) for name in labels] if isinstance(labels, (dict, list)) else []
    bad = [name for name in names if not LABEL_NAME.match(name)]
    if bad or len(names) < 2 or len(set(names)) != len(names):
        raise ValueError(
            "brief_labels: two or more different names of lower-case letters, digits,"
            f" - and _ (24 at most) are needed; got {names}"
        )
    return names


def brief_label_schema(labels):
    """The JSON schema of an answer that is one of the labels."""
    return {
        "type": "object",
        "properties": {"label": {"type": "string", "enum": _label_names(labels)}},
        "required": ["label"],
    }


def brief_label_text(labels):
    """The labels as one line, each with what the site says belongs under it."""
    parts = []
    for name in _label_names(labels):
        about = _text(labels[name] or "", 120) if isinstance(labels, dict) else ""
        parts.append(f"{name} ({about})" if about else name)
    return ", ".join(parts)


def brief_label_items(counted, limit=8):
    """One item per group shown: its place among the groups and its severity
    and subject as one JSON line. A "<" that would start a closing tag gets
    a space, so no subject ends the block the caller wraps the line in."""
    items = []
    for index, group in enumerate(counted["groups"][: max(int(limit), 0)]):
        line = json.dumps(
            {"severity": group["severity"], "subject": group["subject"]},
            ensure_ascii=False,
        )
        items.append({"index": index, "data": CLOSING_TAG.sub("< ", line)})
    return items


def brief_labelled(counted, found, labels):
    """The groups with a label where the answer for that group went well
    and is one of the labels; `labels` in the result says how many were
    asked for and given and how the asking went (ok, not_asked, or the
    first thing that went wrong)."""
    names = set(_label_names(labels))
    groups = [dict(group) for group in counted["groups"]]
    asked = given = 0
    wrong = ""
    for entry in found or []:
        if not isinstance(entry, dict):
            continue
        asked += 1
        outcome = str(entry.get("outcome") or "error")
        if outcome != "ok":
            wrong = wrong or outcome
            continue
        label = entry.get("label")
        try:
            index = int(entry.get("index"))
        except (TypeError, ValueError):
            index = -1
        if (
            not isinstance(label, str)
            or label not in names
            or not 0 <= index < len(groups)
        ):
            wrong = wrong or "invalid"
            continue
        groups[index]["label"] = label
        given += 1
    out = dict(counted)
    out["groups"] = groups
    out["labels"] = {
        "asked": asked,
        "given": given,
        "outcome": wrong or ("ok" if asked else "not_asked"),
    }
    return out


class FilterModule:
    def filters(self):
        return {
            "brief_window_start": brief_window_start,
            "brief_job_records": brief_job_records,
            "brief_groups": brief_groups,
            "brief_lines": brief_lines,
            "brief_label_schema": brief_label_schema,
            "brief_label_text": brief_label_text,
            "brief_label_items": brief_label_items,
            "brief_labelled": brief_labelled,
        }
