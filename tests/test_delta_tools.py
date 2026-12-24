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

"""Fresh, changed and repeated diagnostics from non-Python toolchains."""

import dataclasses
import json
from unittest import mock

import pytest

from src import config
from src import core
from src import delta
from src import diagnostics
from src import engine
from src import recall

_JEST = """FAIL  tests/auth.test.js
  ● authenticate \u203a rejects requests

    Error: expired
      at login (auth.js:5:7)

Test Suites: 1 failed, 1 total
Tests:       1 failed, 2 passed, 3 total
Time:        1.0 s
"""

# The wrapper concatenates stdout and stderr. The report can precede failures.
_VITEST = """ Test Files  1 failed (1)
      Tests  1 failed | 2 passed (3)
   Duration  100ms

 FAIL  src/auth.test.ts > rejects requests
AssertionError: expired
 \u276f src/auth.test.ts:12:8
⎯⎯⎯⎯⎯⎯ [1/1] ⎯
"""

_ESLINT = """
/projects/équipe/app.ts
  12:7  error  'expired' is not defined  no-undef

✖ 1 problem (1 error, 0 warnings)
"""

_TSC = """src/auth.ts(4,5): error TS2345: Argument of type 'expired'
  is not assignable to parameter of type 'string'.
"""

_TERRAFORM = """
  # local_file.auth will be updated in-place
  ~ resource "local_file" "auth" {
      ~ content = "valid" -> "expired"
    }

Plan: 0 to add, 1 to change, 0 to destroy.
"""

_TF_ERROR = """╷
│ Error: Invalid value
│
│   on main.tf line 4, in module "app":
│   4:     expires = "expired"
│ Unsupported date.
╵
"""

_DIFF = """diff --git a/auth.py b/auth.py
index 420abcd..410abcd 100644
--- a/auth.py
+++ b/auth.py
@@ -5,2 +5,2 @@ def validate():
     check()
-    return "valid"
+    return "expired"
"""


@pytest.fixture
def compressor(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKEN_SAVER_DB_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(
        config,
        "_config",
        dict(
            config._DEFAULTS,
            delta_enabled=True,
            user_processors_dir=str(tmp_path),
        ),
    )
    return engine.CompressionEngine()


@pytest.mark.parametrize(
    ("command", "output", "status", "family", "identifier"),
    [
        (
            "npx jest --runInBand",
            _JEST,
            1,
            "jest",
            "tests/auth.test.js > authenticate \u203a rejects requests",
        ),
        (
            "vitest run",
            _VITEST,
            1,
            "vitest",
            "src/auth.test.ts > rejects requests",
        ),
        (
            "eslint src",
            _ESLINT,
            1,
            "eslint",
            "/projects/équipe/app.ts:12:7:no-undef",
        ),
        ("npx tsc --noEmit", _TSC, 2, "tsc", "src/auth.ts:4:5:TS2345"),
        (
            "terraform plan -detailed-exitcode",
            _TERRAFORM,
            2,
            "terraform",
            "local_file.auth",
        ),
        ("tofu validate", _TF_ERROR, 1, "terraform", "main.tf:4"),
        ("git diff --cached", _DIFF, 0, "git", "auth.py"),
        ("git diff --exit-code", _DIFF, 1, "git", "auth.py"),
    ],
)
def test_retention_and_comparison(
    compressor, command, output, status, family, identifier
):
    def run(capture):
        ordinary = core.compress(
            command, capture, engine=compressor, exit_code=status
        )
        result = delta.apply(
            command,
            capture,
            ordinary,
            engine=compressor,
            exit_code=status,
            session_id="tools",
        )
        with delta.open_store() as store:
            record = store.latest(delta._scope(command, "tools", family))
            assert record is not None
            snapshot, actual = delta.restore(record[1])
        assert actual == status
        assert snapshot.diagnostics[0].identifier == identifier
        return snapshot, result.compressed

    first, initial = run(output)
    assert "expired" in initial
    assert "expired" in first.diagnostics[0].detail
    assert diagnostics.compare(first, first)[0].status == "UNCHANGED"
    changed, edited = run(output.replace("expired", "invalid"))
    assert "invalid" in edited
    assert diagnostics.compare(changed, first)[0].status == "CHANGED"
    assert changed.diagnostics[0].detail.strip() in edited


@pytest.mark.parametrize(
    ("command", "output", "status"),
    [
        ("jest", _JEST.replace("3 total", "4 total"), 1),
        ("jest --watch", _JEST, 1),
        ("npx vitest", _VITEST.replace("1 failed |", "2 failed |"), 1),
        ("vitest run", _VITEST, 0),
        ("vitest run", _VITEST.partition(" FAIL ")[0], 1),
        ("eslint", _ESLINT.replace("1 error", "2 errors"), 1),
        ("eslint", _ESLINT.replace("  no-undef", ""), 1),
        ("eslint --fix", _ESLINT, 1),
        ("eslint", _ESLINT, 2),
        ("tsc -w", _TSC, 1),
        ("tsc", _TSC, 0),
        ("tsc", _TSC + _TSC, 2),
        ("tsc", _TSC + "[token-saver] Output truncated at 120 chars", 2),
        ("terraform plan", _TERRAFORM, 2),
        ("terraform plan", _TERRAFORM.replace("1 to change", "2 to change"), 0),
        ("terraform plan", _TERRAFORM.replace("    }", ""), 0),
        ("terraform apply", _TERRAFORM, 0),
        ("terraform validate", _TF_ERROR.replace("╵", ""), 1),
        ("terraform validate", _TF_ERROR, 2),
        ("git diff", _DIFF, 1),
        ("git diff --exit-code", _DIFF, 0),
        ("git diff", _DIFF + _DIFF, 0),
        ("git diff", _DIFF.replace("+5,2", "+5,4"), 0),
        ("git status", _DIFF, 0),
        ("git status --porcelain -z", " M auth.py\x00", 0),
        ("git diff | cat", _DIFF, 0),
    ],
)
def test_ambiguous_reports_decline(compressor, command, output, status):
    assert compressor.diagnostics(command, output, exit_code=status) is None


@pytest.mark.parametrize(
    ("command", "output", "success"),
    [
        ("jest", _JEST, "Tests: 3 passed, 3 total\n"),
        ("npx vitest run", _VITEST, " Tests  3 passed (3)\n"),
        ("terraform plan", _TERRAFORM, "No changes. Infrastructure matches.\n"),
        (
            "terraform validate",
            _TF_ERROR,
            "Success! The configuration is valid.\n",
        ),
    ],
)
def test_absent_results_are_never_claimed_fixed(
    compressor, command, output, success
):
    previous = compressor.diagnostics(command, output)
    current = compressor.diagnostics(command, success, exit_code=0)
    assert previous is not None
    assert current is not None
    assert diagnostics.compare(current, previous)[0].status == "NOT OBSERVED"


def test_changed_file_keeps_its_patch_and_skips_identical_files(compressor):
    second = _DIFF.replace("auth.py", "auth v2.py")
    previous = compressor.diagnostics("git diff", _DIFF + second, exit_code=0)
    edited = second.replace("expired", "rejected")
    current = compressor.diagnostics("git diff", _DIFF + edited, exit_code=0)
    display = delta.render(current, exit_code=0, previous=previous)
    assert "UNCHANGED auth.py" in display
    assert "CHANGED auth v2.py" in display
    assert "expired" not in display
    assert edited in display


def test_repeated_patch_keeps_current_inventory_and_recovers_details(
    compressor,
):
    command = "git diff"
    additions = "".join(f"+new value {index}\n" for index in range(25))
    patch = _DIFF.replace("+5,2", "+5,28") + additions + "+API_KEY=example\n"
    capture = "warning: unexpected encoding\n" + patch

    def apply(output):
        ordinary = core.compress(
            command, output, engine=compressor, exit_code=0
        )
        return delta.apply(
            command,
            output,
            ordinary,
            engine=compressor,
            exit_code=0,
            session_id="test",
        ).compressed

    first = apply(capture)
    assert "example" not in first
    assert "new value 24" in first
    repeated = apply(capture)
    assert "UNCHANGED auth.py" in repeated
    assert "new value 24" not in repeated
    assert "warning: unexpected encoding" in repeated
    with delta.open_store() as store:
        _, retained = store.latest(delta._scope(command, "test", "git"))
        assert "new value 24" in retained["diagnostics"][0]["detail"]
        assert "example" not in json.dumps(retained)
    assert not apply("")
    assert "new value 24" in apply(capture)


@pytest.mark.parametrize("command", ["git diff", "tsc", "npx eslint src"])
def test_empty_success_resets_baseline_only_on_success(compressor, command):
    snapshot = compressor.diagnostics(command, "", exit_code=0)
    assert snapshot is not None
    assert not snapshot.diagnostics
    assert compressor.diagnostics(command, "", exit_code=1) is None


def test_only_detailed_plan_and_compiler_accept_status_two(compressor):
    snapshot = compressor.diagnostics(
        "git status --short", " M auth.py\n", exit_code=0
    )
    assert snapshot.diagnostics[0].identifier == "auth.py"
    payload = json.loads(json.dumps(dataclasses.asdict(snapshot)))
    with pytest.raises(ValueError, match="exit status"):
        delta.restore(dict(payload, schema=1, exit_code=2))


def _process(compressor, command, capture, status):
    ordinary = core.compress(
        command, capture, engine=compressor, exit_code=status
    )
    return delta.apply(
        command,
        capture,
        ordinary,
        engine=compressor,
        exit_code=status,
        session_id="integration",
    ).compressed


def test_clean_branch_status_resets_the_comparison(compressor):
    command = "git status --short --branch"
    clean = "## main...origin/main\n"
    dirty = clean + "?? new.txt\n"
    _process(compressor, command, dirty, 0)
    _process(compressor, command, clean, 0)
    with delta.open_store() as store:
        _, payload = store.latest(delta._scope(command, "integration", "git"))
    previous, _ = delta.restore(payload)
    assert previous.diagnostics == ()
    assert previous.context == clean
    current = compressor.diagnostics(command, dirty, exit_code=0)
    assert diagnostics.compare(current, previous)[0].status == "NEW"


@pytest.mark.parametrize("heading", ["⎯⎯ Unhandled Errors ⎯⎯\n", ""])
def test_failed_test_repeat_cannot_hide_new_errors_outside_test(
    compressor, heading
):
    command = "vitest run"
    _process(compressor, command, _VITEST, 1)
    failure = "Error: database not available\n    at openDb (/service.ts:2)\n"
    capture = _VITEST + "\n\n" + heading + failure + "API_KEY=synthetic\n"
    with mock.patch.object(delta, "open_store", side_effect=OSError):
        fallback = _process(compressor, command, capture, 1)
    for output in (fallback, _process(compressor, command, capture, 1)):
        assert "database not available" in output
        assert "openDb (/service.ts:2)" in output
        assert "synthetic" not in output


def test_terraform_heredoc_never_reaches_display_or_database(
    compressor, tmp_path
):
    command = "terraform plan"
    capture = _TERRAFORM.replace(
        'content = "valid" -> "expired"',
        "password = <<-EOT\n        synthetic-first\n"
        "        synthetic-second\n      EOT",
    )
    displayed = _process(compressor, command, capture, 0)
    assert "synthetic" not in displayed
    assert "Plan: 0 to add" in displayed
    with delta.open_store() as store:
        _, payload = store.latest(
            delta._scope(command, "integration", "terraform")
        )
    assert "synthetic" not in json.dumps(payload)
    assert payload["diagnostics"][0]["identifier"] == "local_file.auth"
    with mock.patch.object(delta, "open_store", side_effect=OSError):
        assert "synthetic" not in _process(compressor, command, capture, 0)
    assert (
        b"synthetic"
        not in (tmp_path / "data" / "delta" / "snapshots.sqlite3").read_bytes()
    )


def test_recall_persists_only_masked_search_assignments(compressor, tmp_path):
    capture = (
        'src/secret.py:API_KEY="synthetic-key"\n'
        'src/secret.yaml:12:token: "synthetic-token"\n'
        'a.py:17:token: Optional[str] = "synthetic-a" "synthetic-b"\n'
    )
    shown, _, _ = compressor.compress("rg token", capture)
    assert "synthetic" not in shown
    context_id = recall.remember(capture, shown)
    assert context_id
    assert recall.read(context_id, full=True) == shown + "\n"
    assert "src/secret.yaml:12:token:" in shown
    assert (
        b"synthetic"
        not in (tmp_path / "data" / "recall" / "snapshots.sqlite3").read_bytes()
    )
