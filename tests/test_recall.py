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

"""Exercise context retrieval, disclosure boundaries and CLI contracts."""

import json
import os
import pathlib
import re
import subprocess
import sys
from unittest import mock

import pytest

from scripts import wrap
from src import config
from src import core
from src import delta_store
from src import engine
from src import recall
from src.processors import generic
from src.processors import search

_ROOT = pathlib.Path(__file__).resolve().parents[1]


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


def _run(*args, capture=""):
    # Text-mode subprocess pipes translate input on Windows. The CLI counts
    # and retrieves the exact UTF-8 capture, including mixed line endings.
    result = subprocess.run(  # noqa: S603 — exercise our CLI, never its labels.
        [sys.executable, str(_ROOT / "bin" / "token-saver"), *args],
        input=capture.encode("utf-8"),
        capture_output=True,
        timeout=15,
        check=False,
    )
    return subprocess.CompletedProcess(
        result.args,
        result.returncode,
        result.stdout.decode("utf-8"),
        result.stderr.decode("utf-8"),
    )


def test_recall_round_trips_mixed_line_endings():
    capture = "café\r\nnext\nlast\r\n"
    result = _run("compress", "cat notes", "--remember", capture=capture)
    assert result.returncode == 0, result.stderr
    assert result.stdout == capture
    context_id = result.stderr.split()[-1]
    assert _run("show", context_id, "--full").stdout == capture


def _hits():
    rows = [f"src/auth.py:{n}:    login(user{n})\n" for n in range(1, 200)]
    rows.append("src/auth.py:200:def login(user):\n")
    rows.append("src/other.py:121:login(another)\n")
    rows.append("src/private.py:14:password='synthetic-inert'\n")
    return "".join(rows)


def test_cli_recall_recovers_omitted_hits_and_masks_before_storage(tmp_path):
    capture = _hits()
    result = _run(
        "compress",
        "rg -n login",
        "--remember",
        "--format",
        "json",
        "--preserve",
        "def login",
        capture=capture,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["original_chars"] == len(capture)
    assert "def login" in report["output"]
    assert "user121" not in report["output"]
    context_id = report["context_id"]
    assert _run("show", context_id).stdout == report["output"]
    selected = _run(
        "show", context_id[:5], "--file", "src/auth.py", "--lines", "120:121"
    )
    assert selected.returncode == 0
    assert selected.stdout == (
        "src/auth.py:120:    login(user120)\n"
        "src/auth.py:121:    login(user121)\n"
    )
    assert "another" in _run("show", context_id, "--lines", "201:201").stdout
    assert _run("show", context_id, "--file", "auth.py").returncode == 1
    full = _run("show", context_id, "--full")
    assert full.stdout == capture.replace("synthetic-inert", "***")
    raw_db = (tmp_path / "data/recall/snapshots.sqlite3").read_bytes()
    assert b"synthetic-inert" not in raw_db
    assert b"rg -n login" not in raw_db
    assert not (tmp_path / "data/delta").exists()
    assert _run("recall", "clear").returncode == 0
    assert _run("show", context_id).returncode == 1


def test_outline_recall_reads_saved_source_without_execution(tmp_path):
    source = (
        "import pathlib\n"
        "pathlib.Path('marker').touch()\n"
        "class Client:\n"
        "    def run(self):\n"
        "        return '✓'\n"
        "TOKEN = 'synthetic-inert'\n"
    )
    path = tmp_path / "my code.py"
    path.write_text(source, encoding="utf-8", newline="\n")
    preview = _run("outline", str(path), "--remember")
    assert preview.returncode == 0, preview.stderr
    assert "Client.run" in preview.stdout
    assert "return" not in preview.stdout
    context_id = preview.stderr.split()[-1]
    block = _run("outline", str(path), "--symbol", "Client.run")
    assert block.stdout == "    def run(self):\n        return '✓'"
    selected = _run("outline", str(path), "--lines", "5:6")
    assert selected.stdout == "        return '✓'\nTOKEN = '***'\n"
    path.unlink()
    assert _run("show", context_id, "--lines", "5:6").stdout == selected.stdout
    assert _run("show", context_id, "--file", str(path)).returncode == 1
    assert not (tmp_path / "marker").exists()


@pytest.mark.parametrize(
    "source",
    [
        b"\xff",
        b"def invalid(synthetic-inert",
        pytest.param(b"x" * 1_048_577, id="oversize"),
    ],
)
def test_outline_rejects_bad_source_without_echoing_it(tmp_path, source):
    path = tmp_path / "bad.py"
    path.write_bytes(source)
    result = _run("outline", str(path), "--remember")
    assert result.returncode == 2
    assert not result.stdout
    assert "synthetic-inert" not in result.stderr
    assert not (tmp_path / "data/recall").exists()


def test_preservation_failure_keeps_output_and_omits_required_literals():
    result = _run(
        "compress",
        "cat notes",
        "--preserve",
        "missing-literal",
        "--preserve",
        "échec",
        capture="échec\n",
    )
    assert result.returncode == 1
    assert result.stdout == "échec\n"
    assert "must_preserve[0]:missing_in_input" in result.stderr
    assert "missing-literal" not in result.stderr
    assert "exceeds budget" not in result.stderr


def test_redaction_has_priority_over_preservation_and_recall(tmp_path):
    result = _run(
        "compress",
        "env",
        "--remember",
        "--preserve",
        "synthetic-inert",
        "--format",
        "json",
        capture="DATABASE_URL=synthetic-inert\n",
    )
    assert result.returncode == 1
    assert "synthetic-inert" not in result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["context_id"] is None
    assert report["violations"] == ["must_preserve[0]:missing_in_output"]
    assert not (tmp_path / "data/recall").exists()


def test_project_cannot_enable_storage_or_choose_retention(
    tmp_path, monkeypatch
):
    (tmp_path / ".token-saver.json").write_text(
        '{"recall_enabled": true, "recall_retention_hours": 168, '
        '"recall_max_runs": 1000}',
        encoding="utf-8",
    )
    assert config.get("recall_enabled") is False
    assert config.get("recall_retention_hours") == 24
    assert config.get("recall_max_runs") == 100
    monkeypatch.setenv("TOKEN_SAVER_RECALL_RETENTION_HOURS", "0")
    monkeypatch.setenv("TOKEN_SAVER_RECALL_MAX_RUNS", "1001")
    config.reload()
    assert config.get("recall_retention_hours") == 24
    assert config.get("recall_max_runs") == 100
    result = _run("compress", "rg login", capture=_hits())
    assert result.returncode == 0
    assert not (tmp_path / "data/recall").exists()


def test_recall_enforces_expiry_quota_and_independent_clear(monkeypatch):
    monkeypatch.setenv("TOKEN_SAVER_RECALL_RETENTION_HOURS", "1")
    monkeypatch.setenv("TOKEN_SAVER_RECALL_MAX_RUNS", "1")
    with delta_store.Store() as store:
        delta_id = store.save("delta", {"summary": "untouched"})
    with mock.patch.object(delta_store.time, "time", return_value=1000) as now:
        first = recall.remember("one", "1")
        second = recall.remember("two", "2")
        assert recall.read(first) is None
        assert recall.read(second, full=True) == "two"
        now.return_value += 3600
        assert recall.read(second) is None
    with delta_store.Store() as store:
        assert store.get(delta_id) == {"summary": "untouched"}


def test_recall_rejects_collision_and_malformed_payload():
    with mock.patch.object(delta_store.uuid, "uuid4") as generate:
        generate.return_value.hex = "a" * 32
        first = recall.remember("one", "1")
        generate.return_value.hex = "a" * 31 + "b"
        recall.remember("two", "2")
    with pytest.raises(ValueError, match="Ambiguous"):
        recall.read(first[:5])
    assert recall.read(first) == "1"
    with recall.open_store() as store:
        invalid = store.save("recall", {"schema": 1, "capture": []})
    with pytest.raises(ValueError, match="Invalid"):
        recall.read(invalid)
    assert _run("show", "../invalid").returncode == 2
    assert _run("show", first, "--full", "--lines", "1:2").returncode == 2


@pytest.mark.parametrize("value", ["-1:0", "0:1", "5:3", ":2", "7", "a:b"])
def test_ranges_are_positive_inclusive_and_ordered(value):
    with pytest.raises(ValueError, match="Expected"):
        recall.parse_range(value)


def test_windows_matching_and_multiline_masking():
    path = r"C:\my files\lib.py"
    capture = path + ":23:12:λ\r\n" + path + ":30:other\r\n"
    assert (
        recall.select_lines(capture, (23, 24), filename=path)
        == path + ":23:12:λ\r\n"
    )
    pem = (
        "-----BEGIN PRIVATE KEY-----\nsynthetic-inert\n"
        "-----END PRIVATE KEY-----\n"
    )
    context_id = recall.remember(pem, "key")
    assert recall.read(context_id, lines=(2, 2)) == "***\n"


def _wrap(monkeypatch, capsys, *args, capture=None):
    monkeypatch.setattr(sys, "argv", ["wrap.py", *args, "rg -n login"])
    with (
        mock.patch.object(
            wrap, "_run_command", return_value=(capture or _hits(), "", 0)
        ) as execute,
        mock.patch.object(core, "record_saving"),
        pytest.raises(SystemExit) as done,
    ):
        wrap.main()
    assert execute.call_count == 1
    assert done.value.code == 0
    return capsys.readouterr().out


def test_wrapper_reuses_only_live_output_in_the_same_session(
    monkeypatch, capsys
):
    monkeypatch.setenv("TOKEN_SAVER_RECALL_ENABLED", "true")
    monkeypatch.setenv("TOKEN_SAVER_SESSION", "fix-login")
    config.reload()
    capture = _hits().split("src/private.py")[0]
    original = _wrap(monkeypatch, capsys, capture=capture)
    match = re.search(r"Context ID: ([0-9a-f]{32})", original)
    assert match
    repeated = _wrap(monkeypatch, capsys, capture=capture)
    assert repeated.strip() == f"[Unchanged, token-saver show {match[1]}]"
    assert recall.read(match[1], full=True) == capture
    monkeypatch.setenv("TOKEN_SAVER_SESSION", "other")
    assert "Unchanged" not in _wrap(monkeypatch, capsys, capture=capture)


def test_wrapper_automatically_retains_only_when_enabled(monkeypatch, capsys):
    assert "Context ID" not in _wrap(monkeypatch, capsys)
    monkeypatch.setenv("TOKEN_SAVER_RECALL_ENABLED", "true")
    config.reload()
    assert "Context ID" not in _wrap(monkeypatch, capsys, "--dry-run")
    output = _wrap(monkeypatch, capsys)
    match = re.search(r"Context ID: ([0-9a-f]{32})", output)
    assert match
    assert "user121" in recall.read(match[1], full=True)
    assert "synthetic-inert" not in recall.read(match[1], full=True)
    with mock.patch.object(recall, "open_store", side_effect=OSError):
        fallback = _wrap(monkeypatch, capsys)
    assert "def login" in fallback
    assert "synthetic-inert" not in fallback
    assert "Context ID" not in fallback


def test_mismatch_never_replaces_protected_hits_with_generic_truncation():
    compressor = engine.CompressionEngine(
        [search.SearchProcessor(), generic.GenericProcessor()],
        settings={**config._DEFAULTS, "min_compression_ratio": 0.1},
    )
    capture = "noise\n" * 140 + "def login():\n" + "noise\n" * 140
    with mock.patch.object(
        search.SearchProcessor, "process", return_value=capture + "extra"
    ):
        assert compressor.compress("rg login", capture) == (
            capture,
            "search",
            False,
        )
    assert compressor.last_event["is_mismatch"]


@pytest.mark.parametrize(("status", "threshold"), [(1, 1), (0, 1024)])
def test_environment_masking_precedes_failure_and_threshold(
    tmp_path, status, threshold
):
    (tmp_path / ".token-saver.json").write_text(
        json.dumps({"min_input_length": threshold}), encoding="utf-8"
    )
    result = _run(
        "compress",
        "env",
        "--exit-code",
        str(status),
        "--remember",
        "--format",
        "json",
        capture="DEPLOY_KEY=synthetic-deploy\n",
    )
    report = json.loads(result.stdout)
    assert "synthetic-deploy" not in result.stdout + result.stderr
    assert "***" in report["output"]
    assert report["context_id"] is None
    assert not (tmp_path / "data/recall").exists()


def test_mask_failing_search_preserves_errors():
    capture = "src/auth.py:10:API_KEY=synthetic-key\nrg: Permission denied\n"
    for args in [(), ("--remember",)]:
        result = _run(
            "compress", "rg API_KEY", "--exit-code", "2", *args, capture=capture
        )
        assert "synthetic-key" not in result.stdout + result.stderr
        assert "Permission denied" in result.stdout
        if args and "Context ID" in result.stderr:
            full = _run("show", result.stderr.split()[-1], "--full")
            assert "synthetic-key" not in full.stdout
            assert "Permission denied" in full.stdout


def test_recall_uses_physical_source_lines(tmp_path):
    path = tmp_path / "unicode.py"
    path.write_text(
        'note = "x\u2028y"\ndef go():\n    return 7\n',
        encoding="utf-8",
        newline="\n",
    )
    result = _run("outline", str(path), "--remember")
    assert "L2-3 def go" in result.stdout
    key = result.stderr.split()[-1]
    expected = "def go():\n    return 7\n"
    assert _run("outline", str(path), "--lines", "2:3").stdout == expected
    assert _run("show", key, "--lines", "2:3").stdout == expected
    assert _run("show", key, "--symbol", "go").stdout == expected


def test_recall_declines_same_length_truncation(monkeypatch, capsys):
    capture = "".join(f"{n}:needle demo row {n}\n" for n in range(1, 151))
    monkeypatch.setenv("TOKEN_SAVER_RECALL_ENABLED", "true")
    monkeypatch.setenv("TOKEN_SAVER_MAX_OUTPUT_BYTES", "3325")
    config.reload()
    assert len(wrap._cap_output(capture)) == len(capture) == 3384
    monkeypatch.setattr(sys, "argv", ["wrap.py", "grep -n needle demo.py"])
    with (
        mock.patch.object(wrap, "_run_command", return_value=(capture, "", 0)),
        mock.patch.object(core, "record_saving"),
        pytest.raises(SystemExit) as done,
    ):
        wrap.main()
    assert done.value.code == 0
    assert "Context ID" not in capsys.readouterr().out


def _patch(index):
    path = f"src/api{index}.py"
    return (
        f"diff --git a/{path} b/{path}\n"
        "index 12345ab..bde3456 100644\n"
        f"--- a/{path}\n+++ b/{path}\n@@ -1,50 +1,50 @@\n"
        + "".join(f"-value{j} = {j}\n" for j in range(50))
        + "".join(f"+value{j} = {j + 1}\n" for j in range(50))
    )


def test_progressive_budget_including_one_retrieved_patch():
    capture = "".join(_patch(i) for i in range(24))
    result = _run(
        "compress",
        "git diff",
        "--budget",
        "600",
        "--remember",
        "--format",
        "json",
        capture=capture,
    )
    report = json.loads(result.stdout)
    assert report["budget"] == 600
    assert not report["budget_exceeded"]
    assert "src/api23.py +50 -50" in report["output"]
    assert "value49" not in report["output"]
    key = report["context_id"]
    assert _run("show", key).stdout == report["output"]
    patch = _run("show", key, "--file", "src/api0.py")
    assert patch.stdout == _patch(0)
    assert report["compressed_tokens"] + (len(patch.stdout) + 3) // 4 <= 600
    assert _run("show", key, "--full").stdout == capture


def test_budget_does_not_depend_on_an_unavailable_record(tmp_path, monkeypatch):
    denied = tmp_path / "unavailable"
    denied.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv("TOKEN_SAVER_DB_DIR", str(denied))
    result = _run(
        "compress",
        "git diff",
        "--remember",
        "--budget",
        "40",
        "--format",
        "json",
        capture=_patch(1),
    )
    report = json.loads(result.stdout)
    assert report["context_id"] is None
    assert "value" in report["output"]
    assert report["budget_exceeded"]


def test_stateless_budget_keeps_failures_and_rechecks_quality(tmp_path):
    data = "".join(f"normal record {i}\n" for i in range(45))
    data += "ERROR: rejected at path.py:38\nreference 44\n"
    result = _run(
        "compress",
        "cat notes",
        "--budget",
        "30",
        "--preserve",
        "reference 44",
        "--max-tokens",
        "10",
        "--format",
        "json",
        capture=data,
    )
    report = json.loads(result.stdout)
    assert result.returncode == 1
    assert report["violations"] == ["max_tokens"]
    assert "ERROR: rejected" in report["output"]
    assert "reference 44" in report["output"]
    assert report["compressed_tokens"] <= 30
    assert not (tmp_path / "data/recall").exists()
    failed = _run(
        "compress",
        "cat notes",
        "--budget",
        "2",
        "--exit-code",
        "1",
        "--format",
        "json",
        capture=data,
    )
    assert json.loads(failed.stdout)["budget_exceeded"]
    assert "ERROR: rejected" in failed.stdout


def test_session_memory_only_reuses_live_matching_success(tmp_path):
    def run(session="review", label="rg -n login", body=None, *args):
        return json.loads(
            _run(
                "compress",
                label,
                "--session",
                session,
                "--format",
                "json",
                *args,
                capture=body or _hits().split("src/private.py")[0],
            ).stdout
        )

    first = run()
    repeated = run()
    assert repeated["reused"]
    assert repeated["context_id"] == first["context_id"]
    assert first["context_id"] in repeated["output"]
    assert _run("show", first["context_id"]).stdout == first["output"]
    assert not run(session="other")["reused"]
    assert not run(label="grep login")["reused"]
    assert not run(body=_hits().replace("user199", "user000"))["reused"]
    assert not run()["reused"]
    assert not run("review", "rg -n login", None, "--exit-code", "1")["reused"]
    assert not run("review", "rg -n login", None, "--exit-code", "1")["reused"]
    assert _run("recall", "clear").returncode == 0
    assert not run()["reused"]
    assert (
        b"rg -n login"
        not in (tmp_path / "data/recall/snapshots.sqlite3").read_bytes()
    )


def test_retrieve_one_exact_trace():
    lines = (
        '{"severity":"ERROR","trace":"t42","message":"specific"}\n'
        '{"severity":"ERROR","trace":"t420","message":"other"}\n'
    )
    result = _run("compress", "stern api", "--remember", capture=lines)
    key = result.stderr.split()[-1]
    assert (
        _run("show", key, "--trace", "t42").stdout == lines.splitlines(True)[0]
    )
    assert _run("show", key, "--trace", "t").returncode == 1
    assert _run("show", key, "--trace", "t42", "--full").returncode == 2


@pytest.mark.parametrize(
    "incident",
    [
        "GET 502 https://api.example.invalid/profile",
        "502 Bad Gateway",
        "CRITICAL Database exhausted",
    ],
)
def test_tiny_budget_and_session_repeats_keep_incident_details(incident):
    failed = f"2026-03-20T14:30:01Z {incident}\n"
    noise = "2026-03-20T14:00:00Z INFO request accepted\n"
    for _ in range(2):
        result = _run(
            "compress",
            "gcloud run services logs read",
            "--exit-code",
            "0",
            "--budget",
            "10",
            "--session",
            "diagnosis",
            "--format",
            "json",
            capture=noise * 28 + failed + noise * 32,
        )
        report = json.loads(result.stdout)
        assert result.returncode == 0
        assert report["budget_exceeded"]
        assert not report["reused"]
        assert incident in report["output"]
        assert "2026-03-20T14:30:01Z" in report["output"]


@pytest.mark.parametrize(
    "command", ["docker logs --timestamps app", "kubectl logs --timestamps app"]
)
def test_timed_traceback_keeps_frames_and_source_after_masking(command):
    noise = "2026-03-20T14:00:00Z INFO request accepted\n"
    stack = [
        "ERROR HTTP 502 trace_id=unique",
        "Traceback (most recent call last):",
        '  File "/app/service.py", line 7, in handle',
        "    fetch_customer()",
        "ValueError: user missing",
    ]
    text = "".join(f"2026-03-20T14:30:01Z {line}\n" for line in stack)
    raw = noise * 40 + text + "API_TOKEN=synthetic-inert\n" + noise * 40
    result = _run(
        "compress", command, "--budget", "15", "--format", "json", capture=raw
    )
    report = json.loads(result.stdout)
    assert report["budget_exceeded"]
    assert text in report["output"]
    assert "synthetic-inert" not in result.stdout + result.stderr


@pytest.mark.parametrize("flags", [[], ["--remember"]])
def test_budget_never_detaches_patch_evidence_from_its_file(flags):
    changes = [
        ("src/handlers/long_orders_controller.py", "bad order"),
        ("x.py", "bad client"),
        ("src/handlers/long_stores_controller.py", "bad store"),
    ]
    chunks = []
    for path, error in changes:
        chunks.append(
            f"diff --git a/{path} b/{path}\n"
            f"--- a/{path}\n+++ b/{path}\n@@ -12 +12 @@\n"
            "-    return None\n"
            f"+    raise ValueError('{error}')\n"
        )
    result = _run(
        "compress",
        "git diff",
        "--budget",
        "45",
        "--format",
        "json",
        *flags,
        capture="".join(chunks),
    )
    report = json.loads(result.stdout)
    assert report["budget_exceeded"]
    remaining = report["output"]
    for path, error in changes:
        assert path in remaining
        assert error in remaining
        assert remaining.index(path) < remaining.index(error)
        remaining = remaining.split(error, 1)[1]
