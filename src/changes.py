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

"""Correlate stored diagnostics with changed lines and captured symbols."""

from __future__ import annotations

import dataclasses
import re

from src import patches
from src import recall

_COMMIT = re.compile(
    r"commit ([a-f0-9]{4,64})(?: \([^\r\n]*\))?\r?$", re.MULTILINE
)
_NEXT_HEADER = re.compile(r"^(?:diff|commit) ", re.MULTILINE)
_INDEX = re.compile(
    r"^index ([a-f0-9]{4,64}\.\.[a-f0-9]{4,64})(?: [0-7]{6})?\r?$",
    re.MULTILINE,
)
_PYTEST_TITLE = re.compile(
    r"_{2,} ((?:[A-Za-z_]\w{0,79}\.)?test\w{0,99})(?:\[.*\])? _{2,}"
)
_TEST_FRAME = re.compile(r"[,:] in (test\w{0,99})")
_LOCATION = re.compile(
    r'(?:File "(?P<python>[^"\r\n]+)", line (?P<line>\d{1,10})'
    r"|(?:^[ \t]*(?:(?:at|\u276f|FAIL|FAILED)[ \t]+)?|\()"
    r'(?![ \t])(?P<file>(?:[A-Za-z]:)?[^:\r\n()"]+\.[\w+-]+)'
    r"(?::|\()(?P<number>\d{1,10})(?=[:,)\s]|$))",
    re.MULTILINE,
)


def _path(path: str) -> str:
    """Compare displayed paths, never resolving them on disk."""
    return path.replace("\\", "/").removeprefix("./")


def _read_diff(text: str) -> tuple[list[patches.Patch], str]:
    """Skip a single git show preamble without echoing its author or message."""
    header = _COMMIT.match(text)
    if not header:
        return patches.parse(text), ""
    start = _NEXT_HEADER.search(text, header.end())
    if not start:
        return [], ""
    return patches.parse(text[start.start() :]), header[1]


def _locations(text: str) -> dict[tuple[str, int], str]:
    """Keep ordered locations and Python test names without parameters."""
    found: dict[tuple[str, int], str] = {}
    title = ""
    for raw in patches.physical_lines(text):
        line = raw.rstrip("\r\n")
        if line.startswith(("__", "==", "--", "Traceback ", "FAIL")):
            heading = _PYTEST_TITLE.fullmatch(line)
            title = heading[1] if heading else ""
        for match in _LOCATION.finditer(line):
            path = _path(match["python"] or match["file"])
            key = path, int(match["line"] or match["number"])
            frame = _TEST_FRAME.fullmatch(line, match.end())
            name = title or (frame[1] if frame else "")
            # One line can be exercised by several different failing tests.
            found[key] = name if found.get(key, name) == name else ""
    return found


@dataclasses.dataclass
class _Source:
    """Masked post-image and qualified symbols indexed for one known file."""

    lines: list[str]
    symbols: list[tuple[str, int, int]]

    def describe(self, number: int, added: str) -> str:
        """Identify the innermost matching scope only on agreeing content."""
        if number > len(self.lines) or self.lines[number - 1] != added:
            return " [source mismatch, check snapshot]"
        matches = []
        for name, first, last in self.symbols:
            if first <= number <= last:
                matches.append((last - first, name))
        return f" in {min(matches)[1]}" if matches else ""


def _source_map(
    ids: tuple[str, ...], session: str | None
) -> dict[str, _Source]:
    """Accept only explicit, unambiguous snapshots of named source files."""
    if len(ids) > 16:
        raise ValueError("Too many sources")
    result = {}
    for source_id in ids:
        payload = recall.load(source_id, session=session)
        if not payload:
            raise ValueError("Unavailable source")
        source = payload.get("source")
        if not isinstance(source, dict) or not isinstance(
            source.get("path"), str
        ):
            raise ValueError("Expected an outline snapshot")
        path = _path(source["path"])
        if not path or path in result:
            raise ValueError("Ambiguous source")
        lines = patches.physical_lines(payload["capture"])
        result[path] = _Source(
            [line.rstrip("\r\n") for line in lines],
            list(recall.symbols(payload)),
        )
    return result


def _correlate(
    files: list[patches.Patch],
    diagnostics: str,
    prior: str | None,
    sources: dict[str, _Source],
) -> list[str]:
    """Match exact paths and unique absolute suffixes, excluding deletions."""
    changed: dict[str, dict[int, str]] = {}
    blobs = {}
    for patch in files:
        if not patch.new:
            continue
        path = _path(patch.new)
        if path in changed:
            raise ValueError("Duplicate patch path")
        changed[path] = {}
        indexes = _INDEX.findall(patch.text)
        if len(indexes) == 1:
            blobs[path] = indexes[0]
        for row in patch.rows:
            if row.old is None and row.new is not None:
                changed[path][row.new] = row.text[1:].rstrip("\r\n")
    previous = set(_locations(prior or ""))
    result = []
    for (path, number), test in _locations(diagnostics).items():
        target = path
        if target not in changed and re.match(r"^(?:/|[A-Za-z]:/)", path):
            parts = path.split("/")
            candidates = []
            for index in range(1, min(len(parts), 100)):
                suffix = "/".join(parts[index:])
                if suffix in changed:
                    candidates.append(suffix)
            if len(candidates) != 1:
                continue
            target = candidates[0]
        if target not in changed or number not in changed[target]:
            continue
        added = changed[target][number]
        symbol = ""
        if target in sources:
            symbol = sources[target].describe(number, added)
        prefix = ""
        if prior is not None:
            prefix = "SEEN " if (path, number) in previous else "NEW "
        evidence = f"{prefix}{target}:{number}{symbol} | +{added[:240]}"
        if test:
            evidence += f"\n  test {test}"
        # A file's index applies to all of its hunks, so show it only once.
        if target in blobs:
            evidence += f"\n  blobs {blobs.pop(target)}"
        result.append(evidence)
        if len(result) == 100:
            result.append("[Stopped after 100 matches]")
            break
    return result


def explain(
    diff_id: str,
    diagnostics_id: str,
    *,
    sources: tuple[str, ...] = (),
    previous: str | None = None,
    session: str | None = None,
) -> str:
    """Link stack locations to additions using only stored observations.

    Args:
        diff_id: Complete Git diff or single git show snapshot.
        diagnostics_id: Test or compiler output snapshot.
        sources: Optional outline snapshots of post-change files.
        previous: Optional previous diagnostic snapshot for frame comparison.
        session: Exact MCP session boundary, or None for local CLI access.

    Returns:
        Matching locations, snapshot IDs and any captured Git identifiers
        or unambiguous Python test names, without asserting causality.

    Raises:
        ValueError: A snapshot was missing, ambiguous or unsupported.
        OSError: Snapshot storage is inaccessible.
        sqlite3.Error: Database failure.
    """
    patch = recall.read(diff_id, full=True, session=session)
    diagnostics = recall.read(diagnostics_id, full=True, session=session)
    prior = None
    if previous is not None:
        prior = recall.read(previous, full=True, session=session)
        if prior is None:
            raise ValueError("Missing previous run")
    files, commit = _read_diff(patch or "")
    if not files or diagnostics is None:
        raise ValueError("Expected patch and diagnostics")
    matches = _correlate(
        files, diagnostics, prior, _source_map(sources, session)
    )
    if not matches:
        return "No diagnostic locations matched added lines.\n"
    ids = f"Snapshots: diff {diff_id}, diagnostics {diagnostics_id}"
    if previous:
        ids += f", previous {previous}"
    if sources:
        ids += f", sources {', '.join(sources)}"
    if commit:
        ids += f"\nGit commit {commit}"
    return (
        "Diagnostic locations on changed lines (verify cause):\n"
        + ids
        + "\n"
        + "\n".join(matches)
        + "\n"
    )
