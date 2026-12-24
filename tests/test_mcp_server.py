# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Exercise the scoped MCP interface through JSON-RPC and the CLI pipes."""

import io
import json
import os
import pathlib
import subprocess
import sys
from unittest import mock

import pytest

import src
from src import config
from src import delta_store
from src import mcp_server
from src import recall

_CLI = pathlib.Path(__file__).resolve().parents[1] / "bin" / "token-saver"
_SESSION = "review-42"
_PATCH = (
    "diff --git a/api.py b/api.py\n"
    "--- a/api.py\n"
    "+++ b/api.py\n"
    "@@ -1,2 +1,2 @@\n"
    " def send():\n"
    "-    return 0\n"
    "+    return validate()\n"
)
_SOURCE = "def send():\n    return validate()\n"
_META = {"path": "api.py", "symbols": {"send": [[1, 2]]}}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("TOKEN_SAVER_"):
            monkeypatch.delenv(key)
    for name in ("HOME", "USERPROFILE", "APPDATA"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("TOKEN_SAVER_DB_DIR", str(tmp_path / "data"))
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".token-saver.json").write_text("{}", encoding="utf-8")
    config.reload()
    yield
    config.reload()


def _save(text, session=_SESSION, **kwargs):
    saved = recall.retain(text, "Short preview", session=session, **kwargs)
    assert saved.context_id is not None
    return saved.context_id


def _request(identifier, method, **params):
    return {
        "jsonrpc": "2.0",
        "id": identifier,
        "method": method,
        "params": params,
    }


def _call(identifier, name="show_context", **arguments):
    return _request(identifier, "tools/call", name=name, arguments=arguments)


def _wire(*requests):
    return b"".join(
        (json.dumps(item, ensure_ascii=False) + "\n").encode("utf-8")
        for item in requests
    )


_INIT = _request(
    1,
    "initialize",
    protocolVersion="2025-06-18",
    capabilities={},
    clientInfo={"name": "local-test", "version": "1"},
)
_READY = {"jsonrpc": "2.0", "method": "notifications/initialized"}
_HANDSHAKE = _wire(_INIT, _READY)


def _serve(frames, session=_SESSION):
    output = io.BytesIO()
    mcp_server.serve(session, io.BytesIO(frames), output)
    return [json.loads(row) for row in output.getvalue().splitlines()]


def _cli(frames, *args):
    return subprocess.run(  # noqa: S603 — invoke only the repository CLI.
        [sys.executable, str(_CLI), "mcp", *args],
        input=frames,
        capture_output=True,
        timeout=15,
        check=False,
    )


def _text(response):
    result = response["result"]
    assert result["isError"] is False
    (block,) = result["content"]
    assert block["type"] == "text"
    return block["text"]


def test_handshake_gates_tools_and_advertises_only_scoped_reads():
    replies = _serve(
        _wire(
            _request(0, "tools/list"),
            _INIT,
            _request(2, "tools/list"),
            _READY,
            _request("list", "tools/list"),
            _request(4, "resources/read"),
        )
    )
    assert [r["id"] for r in replies] == [0, 1, 2, "list", 4]
    assert all(r["jsonrpc"] == "2.0" for r in replies)
    assert replies[0]["error"]["code"] == -32002
    assert replies[2]["error"]["code"] == -32002
    init = replies[1]["result"]
    assert init["protocolVersion"] == "2025-06-18"
    assert init["serverInfo"] == {
        "name": "token-saver",
        "version": src.__version__,
    }
    assert set(init["capabilities"]) == {"tools"}
    tools = {t["name"]: t for t in replies[3]["result"]["tools"]}
    assert set(tools) == {"show_context", "explain_changes"}
    assert tools["show_context"]["inputSchema"]["required"] == ["context_id"]
    assert set(tools["explain_changes"]["inputSchema"]["required"]) == {
        "diff_id",
        "diagnostics_id",
    }
    for tool in tools.values():
        assert tool["annotations"]["readOnlyHint"]
        assert not tool["annotations"]["openWorldHint"]
        assert not tool["inputSchema"]["additionalProperties"]
    assert replies[4]["error"]["code"] == -32601


def test_stdio_returns_only_json_frames_for_both_tools(tmp_path):
    label = "echo synthetic > marker.txt"
    source = _save(_SOURCE, source=_META, command=label)
    frames = _HANDSHAKE + _wire(
        _call(2, context_id=source, symbol="send"),
        _call(
            3,
            "explain_changes",
            diff_id=_save(_PATCH),
            diagnostics_id=_save("api.py:2: NameError\n"),
            previous=_save("else.py:3: ValueError\n"),
            sources=[source],
        ),
        _call(4, "run_command", command=label),
        _call(5, context_id=source, command=label),
        _request(6, "ping"),
    )
    result = _cli(frames, "--session", _SESSION)
    assert result.returncode == 0, result.stderr
    assert not result.stderr
    replies = [json.loads(row) for row in result.stdout.splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3, 4, 5, 6]
    assert _text(replies[1]) == _SOURCE
    assert "NEW api.py:2 in send | +    return validate()" in _text(replies[2])
    assert replies[3]["error"]["code"] == -32602
    assert replies[4]["error"]["code"] == -32602
    assert replies[5]["result"] == {}
    assert b"synthetic" not in result.stdout
    assert not (tmp_path / "marker.txt").exists()


def test_stdio_requires_an_explicit_scope_and_accepts_environment(monkeypatch):
    frames = _HANDSHAKE + _wire(_call(2, context_id=_save("café"), full=True))
    missing = _cli(frames)
    assert missing.returncode == 2
    assert not missing.stdout
    with pytest.raises(ValueError, match="session"):
        _serve(frames, "  ")
    monkeypatch.setenv("TOKEN_SAVER_SESSION", _SESSION)
    result = _cli(frames)
    assert result.returncode == 0, result.stderr
    assert _text(json.loads(result.stdout.splitlines()[-1])) == "café"


def test_show_context_uses_saved_evidence_only_and_masks_it(tmp_path):
    first = "a.py:12:1:résultat\r\n"
    text = first + "a.py:13:next\nb.py:12:other\nAPI_KEY=synthetic-inert\n"
    context = _save(text)
    (tmp_path / "a.py").write_text("disk only", encoding="utf-8")
    event = '{"message":"échec","trace_id":"tr-1"}\n'
    logs = _save(event + '{"trace_id":"tr-10"}\n')
    noise = _save("routine\n" * 50 + "HTTP 502 trace_id=tr-2\n")
    replies = _serve(
        _HANDSHAKE
        + _wire(
            _call(2, context_id=context),
            _call(3, context_id=context, full=True),
            _call(4, context_id=context, file="a.py", lines="12:12"),
            _call(5, context_id=context, lines="2:3"),
            _call(6, context_id=logs, trace="tr-1"),
            _call(7, context_id=noise, full=True, budget=20),
        )
    )
    assert _text(replies[1]) == "Short preview"
    assert _text(replies[2]) == text.replace("synthetic-inert", "***")
    assert _text(replies[3]) == first
    assert _text(replies[4]) == "a.py:13:next\nb.py:12:other\n"
    assert _text(replies[5]) == event
    assert "HTTP 502 trace_id=tr-2" in _text(replies[6])
    assert _text(replies[6]).count("routine") < 50


def test_sessions_and_directories_restrict_even_exact_ids(
    tmp_path, monkeypatch
):
    context = _save("private capture")
    frames = _HANDSHAKE + _wire(
        _call(2, context_id=context, full=True),
        _call(3, context_id=_save("unscoped", session=""), full=True),
    )
    other = tmp_path / "elsewhere"
    other.mkdir()
    with monkeypatch.context() as scoped:
        scoped.chdir(other)
        foreign = _serve(frames)
    for replies in (foreign, _serve(frames, "another")):
        for response in replies[1:]:
            assert response["result"]["isError"]
        assert "private capture" not in str(replies)
        assert "unscoped" not in str(replies)
    local = _serve(frames)
    assert _text(local[1]) == "private capture"
    assert local[2]["result"]["isError"]


def test_unknown_context_does_not_create_a_database(tmp_path):
    frames = _HANDSHAKE + _wire(_call(2, context_id="a" * 32))
    result = _cli(frames, "--session", _SESSION)
    assert result.returncode == 0, result.stderr
    response = json.loads(result.stdout.splitlines()[-1])
    assert response["result"]["isError"]
    assert not (tmp_path / "data/recall/snapshots.sqlite3").exists()


@pytest.mark.parametrize("limit", ["MAX_RUNS", "RETENTION_HOURS"])
def test_read_limits_hide_ineligible_snapshots_without_pruning(
    limit, monkeypatch
):
    with mock.patch.object(delta_store.time, "time", return_value=1000) as now:
        older = _save("older record")
        now.return_value += 3600
        recent = _save("recent record")
        frames = _HANDSHAKE + _wire(
            _call(2, context_id=older, full=True),
            _call(3, context_id=recent, full=True),
        )
        with monkeypatch.context() as scoped:
            scoped.setenv(f"TOKEN_SAVER_RECALL_{limit}", "1")
            config.reload()
            limited = _serve(frames)
        config.reload()
        assert limited[1]["result"]["isError"]
        assert _text(limited[2]) == "recent record"
        # A read must not delete a record under a narrower client's limits.
        assert _text(_serve(frames)[1]) == "older record"


@pytest.mark.parametrize(
    "role", ["diff_id", "diagnostics_id", "previous", "sources"]
)
def test_change_explanation_scopes_every_snapshot(role):
    def save(key, text, **kwargs):
        return _save(text, "elsewhere" if key == role else _SESSION, **kwargs)

    call = _call(
        2,
        "explain_changes",
        diff_id=save("diff_id", _PATCH),
        diagnostics_id=save("diagnostics_id", "api.py:2: NameError"),
        previous=save("previous", "api.py:2: NameError"),
        sources=[save("sources", _SOURCE, source=_META)],
    )
    response = _serve(_HANDSHAKE + _wire(call))[-1]
    assert response["result"]["isError"]
    assert "validate()" not in str(response)


def test_invalid_arguments_and_conflicting_filters_do_not_expose_data():
    context = _save("private capture")
    arguments = {"diff_id": context, "diagnostics_id": context}
    frames = _wire(
        _call(2),
        _call(3, context_id=context[:12]),
        _call(4, context_id=context, full=1),
        _call(5, context_id=context, budget=True),
        _call(6, context_id=context, budget=0),
        _call(7, context_id=context, session="override"),
        _call(8, "explain_changes", **arguments, sources=[context[:12]]),
        _call(9, "explain_changes", **arguments, sources=[context] * 17),
        _call(10, context_id=context, lines="3:1"),
        _call(11, context_id=context, full=True, trace="tr-1"),
        _call(12, context_id=context, file="missing.py"),
    )
    replies = _serve(_HANDSHAKE + frames)
    assert [r["id"] for r in replies] == list(range(1, 13))
    assert all(r["error"]["code"] == -32602 for r in replies[1:9])
    assert all(r["result"]["isError"] for r in replies[9:])
    assert "private capture" not in str(replies)
    assert "Short preview" not in str(replies)


def test_malformed_frames_are_bounded_and_do_not_desynchronize_stdio():
    frames = (
        _HANDSHAKE
        + b"\xff\n{bad-json\n"
        + b"[" * 2000
        + b"\n"
        + b"z" * 150_000
        + _wire(_request("discard", "ping"))
        + _wire([], _request(True, "ping"), _request(9, "ping"))
    )
    replies = _serve(frames)
    assert [r["error"]["code"] for r in replies[1:-1]] == [
        -32700,
        -32700,
        -32700,
        -32600,
        -32600,
        -32600,
    ]
    assert replies[-1] == {"jsonrpc": "2.0", "id": 9, "result": {}}
