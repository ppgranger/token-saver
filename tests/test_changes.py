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

"""Check change evidence and file selections using stored, masked snapshots."""

import os
import pathlib
import subprocess
import sys

import pytest

from src import changes
from src import config
from src import recall

_CLI = pathlib.Path(__file__).resolve().parents[1] / "bin" / "token-saver"

_CLIENT = (
    "diff --git a/pkg/client.py b/pkg/client.py\n"
    "index 341e21d..533e344 100644\n"
    "--- a/pkg/client.py\n"
    "+++ b/pkg/client.py\n"
    "@@ -1,3 +1,3 @@\n"
    " class Client:\n"
    "     def send(self):\n"
    "-        return 0\n"
    "+        return validate()\n"
)
_NEW = (
    "diff --git a/pkg/check.py b/pkg/check.py\n"
    "new file mode 100644\n"
    "--- /dev/null\n"
    "+++ b/pkg/check.py\n"
    "@@ -0,0 +1,2 @@\n"
    "+def validate():\n"
    "+    raise ValueError('échec')\n"
)
_DELETED = (
    "diff --git a/obsolete.py b/obsolete.py\n"
    "deleted file mode 100644\n"
    "--- a/obsolete.py\n"
    "+++ /dev/null\n"
    "@@ -1,2 +0,0 @@\n"
    "-def obsolete():\n"
    "-    return 42\n"
)


@pytest.fixture(autouse=True)
def isolated_project(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("TOKEN_SAVER_"):
            monkeypatch.delenv(key)
    for name in ("HOME", "USERPROFILE", "APPDATA"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("TOKEN_SAVER_DB_DIR", str(tmp_path / "data"))
    project = tmp_path / "project"
    (project / "pkg").mkdir(parents=True)
    (project / ".token-saver.json").write_text("{}", encoding="utf-8")
    monkeypatch.chdir(project)
    config.reload()
    yield
    config.reload()


def _run(*args, capture=""):
    return subprocess.run(  # noqa: S603 — only our CLI, using fixed test data.
        [sys.executable, str(_CLI), *args],
        input=capture,
        capture_output=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )


def _remember(*args, capture=""):
    result = _run(*args, "--remember", capture=capture)
    assert result.returncode == 0, result.stderr
    assert "Context ID: " in result.stderr
    return result.stderr.split()[-1]


def _save(text, *, session=""):
    saved = recall.retain(text, "Short preview", session=session)
    assert saved.context_id is not None
    return saved.context_id


def test_cli_links_two_stored_sources_and_compares_prior_frames():
    client = pathlib.Path("pkg/client.py")
    check = pathlib.Path("pkg/check.py")
    client.write_text(
        "class Client:\n    def send(self):\n        return validate()\n",
        encoding="utf-8",
    )
    check.write_text(
        "def validate():\n    raise ValueError('échec')\n", encoding="utf-8"
    )
    first = _remember("outline", str(client.resolve()))
    second = _remember("outline", str(check))
    client.unlink()
    check.unlink()
    patch = _remember("compress", "git diff", capture=_CLIENT + _NEW)
    frame = f'  File "{client.resolve()}", line 3, in send\n'
    previous = _save(frame + "NameError: name 'validate' is not defined\n")
    diagnostic = _remember(
        "compress",
        "pytest",
        capture=(
            "Traceback (most recent call last):\n"
            + frame
            + "pkg/check.py:2: ValueError: échec\n"
            "pkg/check.py:2: ValueError: échec\n"
            "pkg/client.py:2: unchanged context\n"
        ),
    )
    result = _run(
        "changes",
        patch,
        diagnostic,
        "--source",
        first,
        "--source",
        second,
        "--previous",
        previous,
    )
    assert result.returncode == 0, result.stderr
    assert (
        "SEEN pkg/client.py:3 in Client.send | +        return validate()"
        in result.stdout
    )
    assert (
        "NEW pkg/check.py:2 in validate | +    raise ValueError('échec')"
        in result.stdout
    )
    assert result.stdout.count("pkg/check.py:2") == 1
    assert "pkg/client.py:2" not in result.stdout
    assert str(pathlib.Path.cwd()) not in result.stdout
    assert f"diff {patch}, diagnostics {diagnostic}" in result.stdout
    assert f"previous {previous}" in result.stdout
    assert f"sources {first}, {second}" in result.stdout
    assert result.stdout.count("blobs 341e21d..533e344") == 1
    assert "commit" not in result.stdout


def test_git_show_matches_pytest_frames_without_echoing_private_metadata():
    commit = "9ba650ee5d94726af2b168366c23cd0eedba3a71"
    capture = (
        f"commit {commit} (HEAD -> private-ref)\n"
        "Author: User <private@example.org>\n"
        "Date:   Thu Dec 24 11:14:00 2026 +0100\n\n"
        "    A private commit message\n\n" + _CLIENT
    )
    patch = _remember(
        "compress", "git show", "--budget", "100", capture=capture
    )
    # Read through the same text-mode pipes that sent the capture. Windows
    # translates LF to CRLF on input and back to LF on output.
    select = ("show", patch, "--file", "pkg/client.py")
    assert _run(*select).stdout == _CLIENT
    assert _run(*select, "--lines", "3:3").stdout == (
        "+        return validate()\n"
    )
    assert f"Git commit {commit}" in recall.read(patch)
    assert "private" not in recall.read(patch)
    diagnostic = _save(
        "========================= FAILURES =========================\n"
        "____________ TestClient.test_send[private-value] ____________\n"
        "tests/test_client.py:8: in test_send\n"
        "    client.send()\n"
        "pkg/client.py:3: in send\n"
        "    return validate()\n"
        "E   ValueError: private message\n"
    )
    result = _run("changes", patch, diagnostic)
    assert result.returncode == 0, result.stderr
    assert f"Git commit {commit}" in result.stdout
    assert "pkg/client.py:3 | +        return validate()" in result.stdout
    assert "test TestClient.test_send" in result.stdout
    assert "blobs 341e21d..533e344" in result.stdout
    assert "private" not in result.stdout
    assert "tests/test_client.py" not in result.stdout


@pytest.mark.parametrize(
    "prefix",
    [
        "abc1234 Oneline commit subject\n",
        "commit abc1234 private message\n",
        "commit abc1234\n\ncommit def5678\n",
        "commit invalid\n",
    ],
)
def test_ambiguous_or_unsupported_commit_prefix_is_rejected(prefix):
    with pytest.raises(ValueError, match="Expected patch and diagnostics"):
        changes.explain(_save(prefix + _CLIENT), _save("pkg/client.py:3"))


def test_ambiguous_indexes_and_metadata_in_code_are_not_provenance():
    raw = _CLIENT.replace("index ", "index 1111111..2222222 100644\nindex ")
    raw = raw.replace("return validate()", "print('commit fedcba9')")
    report = changes.explain(_save(raw), _save("pkg/client.py:3: failure"))
    assert "pkg/client.py:3 | +" in report
    assert "blobs " not in report
    assert "Git commit" not in report


def test_names_stay_with_their_frames_and_shared_frames_are_not_attributed():
    diagnostics = _save(
        "__________ test_one __________\n"
        "pkg/client.py:3: in send\n"
        "__________ test_two __________\n"
        "pkg/client.py:3: in send\n"
        "---------- Captured stdout call ----------\n"
        "pkg/check.py:1: message\n"
        '  File "pkg/check.py", line 2, in test_direct\n'
    )
    report = changes.explain(_save(_CLIENT + _NEW), diagnostics)
    assert "test_one" not in report
    assert "test_two" not in report
    assert "test test_direct" in report
    assert report.count("pkg/client.py:3") == 1
    assert report.count("blobs ") == 1


def test_reports_stop_at_100_matches_even_with_provenance():
    count = 101
    header = _CLIENT.split("@@", 1)[0]
    patch = _save(header + f"@@ -0,0 +1,{count} @@\n" + "+send()\n" * count)
    frames = "".join(f"pkg/client.py:{n}: error\n" for n in range(1, count + 1))
    report = changes.explain(patch, _save(frames))
    assert report.count("| +send()") == 100
    assert report.count("blobs 341e21d..533e344") == 1
    assert "pkg/client.py:101" not in report
    assert "[Stopped after 100 matches]" in report


def test_cli_identifies_stale_outline_and_rejects_ambiguous_sources():
    path = pathlib.Path("pkg/client.py")
    path.write_text(
        "class Old:\n    def send(self):\n        return 0\n", encoding="utf-8"
    )
    stale = _remember("outline", str(path))
    patch = _save(_CLIENT)
    diagnostic = _save("pkg/client.py:3: NameError\n")
    cmd = ("changes", patch, diagnostic, "--source", stale)
    report = _run(*cmd)
    assert report.returncode == 0, report.stderr
    assert "source mismatch" in report.stdout
    assert "return validate()" in report.stdout
    assert "Old.send" not in report.stdout
    ambiguous = _run(*cmd, "--source", stale)
    assert ambiguous.returncode == 2
    assert not ambiguous.stdout
    assert "Traceback" not in ambiguous.stderr


def test_outline_outside_project_cannot_be_used_as_local_source(tmp_path):
    path = tmp_path / "client.py"
    path.write_text("def external():\n    return 7\n", encoding="utf-8")
    external = _remember("outline", str(path))
    payload = recall.load(external)
    assert payload["source"]["path"] == ""
    with pytest.raises(ValueError, match="Ambiguous source"):
        changes.explain(
            _save(_CLIENT), _save("pkg/client.py:3"), sources=(external,)
        )


def test_only_added_lines_are_evidence_and_secrets_stay_masked(tmp_path):
    raw = _NEW.replace(
        "raise ValueError('échec')", 'API_KEY = "synthetic-inert"'
    )
    patch = _save(_CLIENT + raw + _DELETED)
    diagnostic = _save(
        "obsolete.py:2: removed\npkg/client.py:1: context\n"
        "./pkg/check.py:2: error message is private\n"
    )
    report = changes.explain(patch, diagnostic)
    assert 'pkg/check.py:2 | +    API_KEY = "***"' in report
    assert "obsolete.py" not in report
    assert "client.py" not in report
    assert "private" not in report
    assert "synthetic-inert" not in report
    db = (tmp_path / "data/recall/snapshots.sqlite3").read_bytes()
    assert b"synthetic-inert" not in db


def test_ambiguous_absolute_suffix_cannot_attribute_diagnostic_to_wrong_file():
    patch = _save(_NEW + _NEW.replace("pkg/check.py", "check.py"))
    diagnostics = _save("/work/pkg/check.py:2: failure\n")
    report = changes.explain(patch, diagnostics)
    assert "No diagnostic locations matched" in report
    assert "ValueError" not in report


def test_absolute_vendor_frame_cannot_match_by_basename_alone():
    patch = _save(_NEW.replace("pkg/check.py", "check.py"))
    frame = _save('File "/opt/vendor/check.py", line 2, in call\n')
    assert "No diagnostic locations matched" in changes.explain(patch, frame)


@pytest.mark.parametrize(
    ("name", "frame"),
    [
        ("mod.ts", "    at run (file:///workspace/pkg/mod.ts:2:5)"),
        ("main.rs", "  --> /workspace/pkg/main.rs:2:12"),
    ],
)
def test_compiler_and_module_frames_indicate_suffix_matching(name, frame):
    patch = _save(_NEW.replace("pkg/check.py", f"pkg/{name}"))
    report = changes.explain(patch, _save(frame))
    assert f"pkg/{name}:2" in report
    assert "matched by path suffix" in report
    assert "/workspace" not in report


def test_path_with_spaces_does_not_match_an_unrelated_basename():
    short = _NEW.replace("pkg/check.py", "check.py")
    long = _NEW.replace("pkg/check.py", "pkg/other check.py")
    diagnostics = _save("pkg/other check.py:2: failure\n")
    assert "No diagnostic locations matched" in changes.explain(
        _save(short), diagnostics
    )
    report = changes.explain(_save(short + long), diagnostics)
    assert "pkg/other check.py:2 | +" in report
    assert report.count(" | +") == 1


def test_windows_compiler_location_matches_exact_file_in_one_session():
    patch = _save(
        "diff --git a/pkg/check.ts b/pkg/check.ts\n"
        "--- a/pkg/check.ts\n"
        "+++ b/pkg/check.ts\n"
        "@@ -2 +2 @@\n"
        "-const id: number = 1;\n"
        "+const id: number = 'one';\n",
        session="test",
    )
    diagnostic = _save(
        r"C:\work\pkg\check.ts(2,7): error TS2322: "
        "Type 'string' is not assignable to type 'number'.",
        session="test",
    )
    report = changes.explain(patch, diagnostic, session="test")
    assert "pkg/check.ts:2 | +const id: number = 'one';" in report
    with pytest.raises(ValueError, match="Expected patch and diagnostics"):
        changes.explain(patch, diagnostic, session="someone-else")
    private = _save("pkg/check.ts:2: failure\n", session="other")
    with pytest.raises(ValueError, match="Missing previous run"):
        changes.explain(patch, diagnostic, previous=private, session="test")
    with pytest.raises(ValueError, match="Unavailable source"):
        changes.explain(patch, diagnostic, sources=(private,), session="test")


def test_changes_rejects_duplicate_patch_non_outline_and_invalid_input():
    diagnostic = _save("pkg/client.py:3: private details\n")
    with pytest.raises(ValueError, match="Duplicate patch path"):
        changes.explain(_save(_CLIENT + _CLIENT), diagnostic)
    with pytest.raises(ValueError, match="Expected an outline snapshot"):
        changes.explain(_save(_CLIENT), diagnostic, sources=(diagnostic,))
    result = _run("changes", diagnostic, diagnostic)
    assert result.returncode == 2
    assert not result.stdout
    assert "private details" not in result.stderr
    assert "Traceback" not in result.stderr


def test_file_selection_preserves_spaces_and_signed_coordinates_on_rename():
    rename = (
        "diff --git a/pkg/old name.py b/pkg/new name.py\n"
        "similarity index 75%\n"
        "rename from pkg/old name.py\n"
        "rename to pkg/new name.py\n"
        "--- a/pkg/old name.py\t\n"
        "+++ b/pkg/new name.py\t\n"
        "@@ -9,2 +9,3 @@ def example():\n"
        "     result = compute()\n"
        "-    return result\n"
        "+    check(result)\n"
        "+    return result.value\n"
        "@@ -31 +32 @@\n"
        "-old()\n"
        "+new()\n"
        "\\ No newline at end of file\n"
    )
    patch = _save(_CLIENT + rename + _NEW)
    old = "pkg/old name.py"
    new = "pkg/new name.py"
    assert recall.read(patch, filename=old) == rename
    assert recall.read(patch, filename=new) == rename
    assert recall.read(patch, filename=old, lines=(9, 10)) == (
        "     result = compute()\n-    return result\n"
    )
    assert recall.read(patch, filename=new, lines=(10, 11)) == (
        "+    check(result)\n+    return result.value\n"
    )
    assert recall.read(patch, filename=old, lines=(31, 31)) == "-old()\n"
    assert recall.read(patch, filename=new, lines=(32, 32)) == "+new()\n"
    assert recall.read(patch, filename=new, lines=(12, 31)) is None
    assert recall.read(patch, filename="name.py") is None
    diagnostics = _save(f"{old}:10: old frame\n{new}:11: new frame\n")
    report = changes.explain(patch, diagnostics)
    assert "pkg/new name.py:11 | +    return result.value" in report
    assert old not in report


def test_rename_without_edits_can_be_inspected_but_has_no_line_matches():
    raw = (
        "diff --git a/before.py b/after.py\n"
        "similarity index 100%\n"
        "rename from before.py\n"
        "rename to after.py\n"
    )
    patch = _save(raw)
    assert recall.read(patch, filename="before.py") == raw
    assert recall.read(patch, filename="after.py") == raw
    assert recall.read(patch, filename="after.py", lines=(1, 10)) is None
    report = changes.explain(patch, _save("after.py:2: failure"))
    assert "No diagnostic locations matched" in report


def test_added_deleted_and_modified_files_use_the_correct_side():
    patch = _save(_CLIENT + _NEW + _DELETED)
    assert recall.read(patch, filename="pkg/check.py", lines=(2, 2)) == (
        "+    raise ValueError('échec')\n"
    )
    assert recall.read(patch, filename="obsolete.py", lines=(2, 2)) == (
        "-    return 42\n"
    )
    assert recall.read(patch, filename="pkg/client.py", lines=(3, 3)) == (
        "+        return validate()\n"
    )
    assert recall.read(patch, lines=(1, 1)) == _CLIENT.splitlines(True)[0]
    assert recall.read(patch, filename="/dev/null") is None


def test_git_c_quoted_utf8_filename_round_trips_without_rewriting_patch():
    raw = (
        'diff --git "a/caf\\303\\251.py" "b/caf\\303\\251.py"\r\n'
        '--- "a/caf\\303\\251.py"\r\n'
        '+++ "b/caf\\303\\251.py"\r\n'
        "@@ -8 +8 @@\r\n"
        "-before()\r\n"
        "+after()\r\n"
    )
    patch = _save(raw)
    assert recall.read(patch, filename="café.py") == raw
    assert (
        recall.read(patch, filename="café.py", lines=(8, 8)) == "+after()\r\n"
    )
    assert "café.py:8 | +after()" in changes.explain(
        patch, _save("café.py:8: error")
    )


@pytest.mark.parametrize(
    "hunk",
    [
        "@@ -1 +1,2 @@\n-old\n+new\n",
        "@@ -1 +1 @@\n-old\n+new\n+extra\n",
        "@@ -2 +2 @@\n-old\n+new\n@@ -0,0 +3 @@\n+overlap\n",
        "@@ -2 +2 @@\n-old\n+new\n@@ -3 +0,0 @@\n-overlap\n",
        "@@ -0 +0 @@\n-old\n+new\n",
        "@@ -1 +1 @@\n-old\n+new\n@@ -1 +1 @@\n-other\n+conflict\n",
    ],
)
def test_malformed_hunk_rejects_entire_diff_but_preserves_full_capture(hunk):
    raw = _NEW + _CLIENT.split("@@", 1)[0] + hunk
    patch = _save(raw)
    assert recall.read(patch, full=True) == raw
    assert recall.read(patch, filename="pkg/check.py", lines=(1, 2)) is None
    with pytest.raises(ValueError, match="Expected patch and diagnostics"):
        changes.explain(patch, _save("pkg/check.py:2: failure"))
