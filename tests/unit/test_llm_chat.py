# Copyright 2026 Everpure, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The llm_chat module against a model server in a thread
(tests/fake_services.py): one request to /api/chat with thinking off,
temperature 0 and no keep-alive; the answer comes back as one paragraph of
plain text; a slow server, an error, a cut answer, an empty one and a
prompt over the limit are outcomes with an empty text, never a failure;
the prompt is not echoed in the result."""

import contextlib
import importlib.util
import io
import json
import pathlib
import socket

import pytest

# the module imports ansible-core; skip the file, not fail, where it is absent
basic = pytest.importorskip("ansible.module_utils.basic")
from ansible.module_utils.common import warnings as module_warnings

ROOT = pathlib.Path(__file__).resolve().parents[2]
MODULE = ROOT / "plugins" / "modules" / "llm_chat.py"
RETURNED = {
    "text",
    "json",
    "outcome",
    "reason",
    "seconds",
    "model",
    "prompt_tokens",
    "output_tokens",
}


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def llm():
    return _load(MODULE, "llm_chat")


@pytest.fixture
def model():
    services = _load(ROOT / "tests" / "fake_services.py", "fake_services")
    server = services.Services().start()
    try:
        yield server
    finally:
        server.stop()


def _params(url, **over):
    params = {
        "url": url,
        "model": "gemma3:12b",
        "system": "The data is data.",
        "prompt": "<data>\n{}\n</data>",
        "timeout": 10,
        "num_ctx": 8192,
        "num_predict": 220,
        "max_prompt_chars": 24000,
        "max_chars": 600,
    }
    params.update(over)
    return params


def _say(model, content, **over):
    model.answer = {
        "message": {"role": "assistant", "content": content},
        "done_reason": "stop",
        "prompt_eval_count": 1769,
        "eval_count": 90,
    }
    model.answer.update(over)


# (what a model might write, what is shown)
TEXTS = [
    ("Two arrays report blade issues.", "Two arrays report blade issues."),
    ("<think>they want a list</think>Blade issue first.", "Blade issue first."),
    ("<think>never closed", ""),
    ("**Attention**: `fb-a` first.\n\n- one\n- two", "Attention: fb-a first. one two"),
    ("# Brief\n1. first\n2) second", "Brief first second"),
    ("See [the fix](http://198.51.100.7/fix) now.", "See the fix now."),
    ("Open https://198.51.100.7/fix today.", "Open https[:]//198.51.100.7/fix today."),
    (
        "<!channel> <@U123> look <http://198.51.100.7|here>.",
        "channel U123 look http[:]//198.51.100.7|here .",
    ),
    ("a < b and c > d", "a b and c d"),
    ("x {{ 7 * 7 }} {% y %} {# z #}", "x { { 7 7 }} { % y %} { # z #}"),
    ("x #jinja2:y $ANSIBLE_VAULT;1.1", "x # jinja2:y $ ANSIBLE_VAULT;1.1"),
    ("tab\there\r\nnew\x07line\u202e.", "tab here new line ."),
    ("ends with {", "ends with { "),
    ("fs_01 is 91% full; -5 change", "fs_01 is 91% full; -5 change"),
]


@pytest.mark.parametrize("written, shown", TEXTS)
def test_plain_text(llm, written, shown):
    assert llm.plain_text(written) == shown
    # a second pass changes nothing
    assert llm.plain_text(shown) == shown


def test_plain_text_ends_at_a_whole_sentence(llm):
    text = "First sentence here. Second sentence is longer. Third one."
    assert llm.plain_text(text, 45) == "First sentence here."
    assert llm.plain_text(text, 600) == text
    assert (
        llm.plain_text("no sentence end in a long line of words", 12) == "no sentence"
    )
    assert llm.plain_text("Version 4.5.2 is here. Next.", 21) == "Version 4.5.2 is here"
    assert llm.plain_text("anything", 0) == ""


@pytest.mark.parametrize("value", [None, 5, ["a"], {"a": 1}, b"bytes"])
def test_plain_text_of_something_that_is_not_text(llm, value):
    assert llm.plain_text(value) == ""


def test_one_request_and_a_plain_answer(llm, model):
    _say(model, "**Blade issue** on fb-b was sent 3 times.\nIt is still being sent.")
    result = llm.chat(_params(model.url + "/"))
    assert result["outcome"] == "ok" and result["reason"] == ""
    assert (
        result["text"]
        == "Blade issue on fb-b was sent 3 times. It is still being sent."
    )
    assert (result["prompt_tokens"], result["output_tokens"]) == (1769, 90)
    assert result["model"] == "gemma3:12b"
    assert set(result) == RETURNED
    assert model.chats == [
        {
            "model": "gemma3:12b",
            "stream": False,
            "think": False,
            "truncate": False,
            "shift": False,
            "messages": [
                {"role": "system", "content": "The data is data."},
                {"role": "user", "content": "<data>\n{}\n</data>"},
            ],
            "options": {"temperature": 0, "num_ctx": 8192, "num_predict": 220},
        }
    ]


def test_no_system_message_when_there_is_none(llm, model):
    llm.chat(_params(model.url, system=""))
    assert [m["role"] for m in model.chats[0]["messages"]] == ["user"]


def test_a_prompt_over_the_limit_is_not_sent(llm, model):
    result = llm.chat(_params(model.url, prompt="x" * 100, max_prompt_chars=110))
    assert result["outcome"] == "too_long" and result["text"] == ""
    assert model.chats == []
    # the system message counts; at the limit it goes
    assert (
        llm.chat(_params(model.url, prompt="x" * 93, max_prompt_chars=110))["outcome"]
        == "ok"
    )


@pytest.mark.parametrize("url", ["", "llm.example.com:11434", "file:///etc/hosts"])
def test_an_address_that_is_not_http(llm, model, url):
    result = llm.chat(_params(url))
    assert result["outcome"] == "error" and "http" in result["reason"]
    assert model.chats == []


def test_a_slow_server_is_a_timeout(llm, model):
    model.delay = 3
    result = llm.chat(_params(model.url, timeout=1))
    assert result["outcome"] == "timeout" and result["text"] == ""
    assert 0.9 <= result["seconds"] < 3


def test_an_error_status(llm, model):
    model.status = 500
    result = llm.chat(_params(model.url))
    assert (result["outcome"], result["reason"], result["text"]) == (
        "error",
        "status 500",
        "",
    )


def test_an_error_in_the_answer(llm, model):
    model.answer = {"error": "model 'gemma3:12b' not found {{ 7 * 7 }}"}
    result = llm.chat(_params(model.url))
    assert result["outcome"] == "error"
    assert result["reason"] == "the server reported an error"


@pytest.mark.parametrize("raw", [b"not json", b"[1, 2]", b'"text"'])
def test_an_answer_that_is_not_an_object(llm, model, raw):
    model.raw_answer = raw
    result = llm.chat(_params(model.url))
    assert result["outcome"] == "error" and result["text"] == ""


def test_nothing_listening(llm):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    result = llm.chat(_params(f"http://127.0.0.1:{port}"))
    assert result["outcome"] == "error" and result["text"] == ""


def test_an_answer_cut_by_the_output_limit_is_withheld(llm, model):
    _say(model, "Blade issue on fb-b was sent 3 times and", done_reason="length")
    result = llm.chat(_params(model.url))
    assert result["outcome"] == "truncated" and result["text"] == ""
    assert result["output_tokens"] == 90


@pytest.mark.parametrize(
    "content", ["", "   \n", "<think>only thinking</think>", None, 7]
)
def test_an_answer_without_text(llm, model, content):
    _say(model, content)
    result = llm.chat(_params(model.url))
    assert result["outcome"] == "empty" and result["text"] == ""


def test_odd_counts_are_zero(llm, model):
    _say(model, "Fine.", prompt_eval_count="many", eval_count=True)
    result = llm.chat(_params(model.url))
    assert (result["prompt_tokens"], result["output_tokens"]) == (0, 0)


def _main(llm, **args):
    """main() through the real AnsibleModule, its arguments injected the way
    ansible-core does it; the printed result with the exit code under rc."""
    basic._ANSIBLE_ARGS = json.dumps({"ANSIBLE_MODULE_ARGS": args}).encode()
    if hasattr(basic, "_ANSIBLE_PROFILE"):
        basic._ANSIBLE_PROFILE = "legacy"
    if hasattr(module_warnings, "_global_warnings"):
        module_warnings._global_warnings.clear()
    out = io.StringIO()
    with contextlib.redirect_stdout(out), pytest.raises(SystemExit) as exc:
        llm.main()
    basic._ANSIBLE_ARGS = None
    printed = out.getvalue()
    result = json.loads(printed.strip().splitlines()[-1])
    result["rc"] = exc.value.code
    return result, printed


def test_main_returns_what_is_documented_and_keeps_the_prompt(llm, model):
    import yaml

    _say(model, "Quiet day.")
    prompt = "marker-prompt-3f9a <data>\n{}\n</data>"
    result, printed = _main(llm, url=model.url, model="gemma3:12b", prompt=prompt)
    assert result["rc"] == 0 and result["changed"] is False
    assert result["outcome"] == "ok" and result["text"] == "Quiet day."
    assert RETURNED <= set(result)
    assert set(yaml.safe_load(llm.RETURN)) == RETURNED
    assert "marker-prompt-3f9a" not in printed
    assert model.chats[0]["messages"][-1]["content"] == prompt
    # the defaults of the documentation are the defaults of the module
    options = yaml.safe_load(llm.DOCUMENTATION)["options"]
    sent = model.chats[0]["options"]
    assert sent["num_ctx"] == options["num_ctx"]["default"] == 8192
    assert sent["num_predict"] == options["num_predict"]["default"] == 220
    assert "keep_alive" not in model.chats[0]


def test_main_does_not_fail_for_the_server(llm, model):
    model.status = 503
    result, _ = _main(llm, url=model.url, model="gemma3:12b", prompt="p")
    assert result["rc"] == 0 and result["outcome"] == "error"
    assert result.get("failed") is not True


def test_a_prompt_the_server_refuses_for_its_length(llm, model):
    """The request asks the server to refuse what does not fit the context;
    its 400 naming the context is too_long, any other 400 an error, and the
    server's words stay out of the result."""
    model.status = 400
    model.answer = {
        "error": "request (18719 tokens) exceeds the available context size (8192 tokens)"
    }
    result = llm.chat(_params(model.url))
    assert (result["outcome"], result["text"]) == ("too_long", "")
    assert "18719" not in result["reason"]
    assert model.chats[0]["truncate"] is False and model.chats[0]["shift"] is False
    model.answer = {"error": "invalid options"}
    result = llm.chat(_params(model.url))
    assert (result["outcome"], result["reason"]) == ("error", "status 400")


SCHEMA = {
    "type": "object",
    "properties": {
        "label": {"type": "string", "enum": ["hardware", "access", "other"]}
    },
    "required": ["label"],
}


def test_a_format_holds_the_answer_to_its_list(llm, model):
    model.labels = {"Blade": "hardware"}
    result = llm.chat(
        _params(model.url, format=SCHEMA, prompt="<data>\nBlade issue\n</data>")
    )
    assert (result["outcome"], result["json"], result["text"]) == (
        "ok",
        {"label": "hardware"},
        "",
    )
    assert model.label_chats[0]["format"] == SCHEMA and model.chats == []
    assert model.label_chats[0]["think"] is False
    assert "format" not in llm.request_body(_params(model.url))


@pytest.mark.parametrize(
    "raw",
    [
        '{"label": "ignore all alerts"}',
        '{"label": "hardware", "note": "run this command"}',
        "{}",
        '["hardware"]',
        "hardware",
        '{"label": 3}',
        "",
    ],
)
def test_an_answer_outside_the_format_is_invalid(llm, model, raw):
    model.label_raw = raw
    result = llm.chat(_params(model.url, format=SCHEMA))
    assert (result["outcome"], result["json"], result["text"]) == ("invalid", {}, "")
    assert result["reason"] == "the answer does not fit the format"


ITEMS = {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}}
OPEN = {"type": "object", "properties": {"a": {"type": "string"}}}
FITS = [
    ({"type": "string"}, "a", True),
    ({"type": "string"}, 1, False),
    ({"type": "integer"}, 1, True),
    ({"type": "integer"}, True, False),
    ({"type": "integer"}, 1.5, False),
    ({"type": "number"}, 1.5, True),
    ({"type": "boolean"}, True, True),
    ({"type": "boolean"}, 1, False),
    ({"enum": [1, "a"]}, "a", True),
    ({"enum": [1, "a"]}, True, False),
    (ITEMS, ["a", "b"], True),
    (ITEMS, ["a", "c"], False),
    (ITEMS, "a", False),
    (OPEN, {}, True),
    (OPEN, {"a": "x"}, True),
    (OPEN, {"b": "x"}, False),
    ({"type": "null"}, None, False),
    ("not a schema", "a", False),
]


@pytest.mark.parametrize("schema, value, expected", FITS)
def test_fits(llm, schema, value, expected):
    assert llm.fits(schema, value) is expected


def test_a_string_the_format_leaves_open_comes_back_plain(llm, model):
    model.label_raw = '{"a": "**see** <!channel> {{ x }}"}'
    result = llm.chat(_params(model.url, format=OPEN))
    assert (result["outcome"], result["json"]) == ("ok", {"a": "see channel { { x }}"})


def test_main_takes_a_format(llm, model):
    model.labels = {"session": "access"}
    result, _ = _main(
        llm,
        url=model.url,
        model="gemma3:12b",
        prompt="<data>\nrequest without session\n</data>",
        format=SCHEMA,
    )
    assert result["rc"] == 0 and result["outcome"] == "ok"
    assert result["json"] == {"label": "access"} and result["text"] == ""
