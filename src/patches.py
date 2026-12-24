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

"""Index masked unified Git patches without consulting the working tree."""

from __future__ import annotations

import ast
import dataclasses
import re
from typing import NamedTuple

_COMMIT = re.compile(
    r"commit ([a-f0-9]{4,64})(?: \([^\r\n]*\))?\r?$", re.MULTILINE
)
_NEXT_HEADER = re.compile(r"^(?:diff|commit) ", re.MULTILINE)
_HEADER = re.compile(
    r"^@@ -(\d{1,10})(?:,(\d{1,10}))? \+(\d{1,10})(?:,(\d{1,10}))? @@"
)


def physical_lines(text: str) -> list[str]:
    """Split at CRLF, LF and CR only, preserving the original endings."""
    return re.findall(r"[^\r\n]*(?:\r\n|[\r\n])|[^\r\n]+$", text)


class Row(NamedTuple):
    """Line of a hunk with one-based coordinates on each applicable side."""

    old: int | None
    new: int | None
    text: str


@dataclasses.dataclass
class Patch:
    """One file section with complete text and validated hunk coordinates.

    Attributes:
        old: Path before the edit or empty for a new file.
        new: Path after the edit or empty for a deletion.
        text: Entire file section, including Git metadata.
        rows: Hunk lines in display order, excluding headers.
    """

    old: str
    new: str
    text: str
    rows: list[Row]

    @property
    def path(self) -> str:
        """Prefer the destination, except on file deletion."""
        return self.new or self.old

    def excerpt(self, path: str, bounds: tuple[int, int]) -> str:
        """Return signed rows for the selected side of a file.

        Args:
            path: An old or new path. For edits in place use new coordinates.
            bounds: One-based inclusive start and end.
        """
        use_old = path != self.new
        keep = []
        for row in self.rows:
            n = row.old if use_old else row.new
            if n is not None and bounds[0] <= n <= bounds[1]:
                keep.append(row.text)
        return "".join(keep)

    def label(self) -> str:
        """Summarize additions, removals and renames without the patch body."""
        added = sum(row.old is None for row in self.rows)
        removed = sum(row.new is None for row in self.rows)
        name = self.path
        if not self.new:
            name += " [deleted]"
        elif self.old and self.old != self.new:
            name = f"{self.old} -> {self.new}"
        return f"{name} +{added} -{removed}"


def _path(raw: str, prefix: str = "") -> str:
    """Decode Git's quoted UTF-8 paths, rejecting unsafe display characters."""
    path = raw.rstrip("\r\n").split("\t", 1)[0]
    if path == "/dev/null":
        return ""
    if path.startswith('"'):
        if not re.fullmatch(r'"(?:[^"\\]|\\.)*"', path):
            raise ValueError("Invalid patch path")
        try:
            path = ast.literal_eval("b" + path).decode("utf-8")
        except (SyntaxError, UnicodeError) as error:
            raise ValueError("Invalid patch path") from error
    if not path.startswith(prefix) or not path.isprintable():
        raise ValueError("Unexpected patch path")
    return path.removeprefix(prefix)


def _parse(lines: list[str]) -> Patch | None:
    """Require a complete section before deriving line numbers or totals."""
    old = new = ""
    pos = 1
    while pos < len(lines):
        line = lines[pos]
        if line.startswith("--- "):
            if pos + 1 >= len(lines) or not lines[pos + 1].startswith("+++ "):
                return None
            old = _path(line[4:], "a/")
            new = _path(lines[pos + 1][4:], "b/")
            pos += 2
            break
        if line.startswith("rename from "):
            old = _path(line[12:])
        elif line.startswith("rename to "):
            new = _path(line[10:])
        elif not line.startswith(
            (
                "index ",
                "similarity index ",
                "new file mode ",
                "deleted file mode ",
                "old mode ",
                "new mode ",
            )
        ):
            return None
        pos += 1
    if not (old or new):
        return None
    rows = []
    before = after = 0
    while pos < len(lines):
        header = _HEADER.match(lines[pos])
        if header is None:
            return None
        left = int(header[1])
        right = int(header[3])
        old_count = int(header[2] or 1)
        new_count = int(header[4] or 1)
        # Git anchors empty ranges at the preceding line. Convert both
        # sides to half-open intervals before checking for overlap.
        left += int(not old_count)
        right += int(not new_count)
        if (
            (old_count and (not left or not old))
            or (new_count and (not right or not new))
            or left < before
            or right < after
            or not (old_count or new_count)
        ):
            return None
        before = left + old_count
        after = right + new_count
        pos += 1
        while pos < len(lines) and not lines[pos].startswith("@@ "):
            line = lines[pos]
            pos += 1
            if line.startswith("\\ No newline at end of file"):
                continue
            if line[0] not in " +-":
                return None
            minus = line[0] == "-"
            plus = line[0] == "+"
            rows.append(
                Row(None if plus else left, None if minus else right, line)
            )
            left += int(not plus)
            right += int(not minus)
        if left != before or right != after:
            return None
    if not rows and not (old and new and old != new):
        return None
    return Patch(old, new, "".join(lines), rows)


def parse(text: str) -> list[Patch]:
    """Read complete standard Git file patches, declining ambiguous input.

    Args:
        text: Sanitized output of a Git diff.

    Returns:
        Ordered patches, or an empty list for an unsupported or partial diff.
    """
    if not text.startswith("diff --git "):
        return []
    lines = physical_lines(text)
    starts = [
        i for i, line in enumerate(lines) if line.startswith("diff --git ")
    ]
    result = []
    starts.append(len(lines))
    for index, start in enumerate(starts[:-1]):
        try:
            patch = _parse(lines[start : starts[index + 1]])
        except ValueError:
            return []
        if patch is None:
            return []
        result.append(patch)
    return result


def read_diff(text: str) -> tuple[list[Patch], str]:
    """Read a plain diff or a single commit with a standard git show header.

    Args:
        text: A masked capture, including any commit preamble.

    Returns:
        Validated patches and the supplied commit ID, if any. Author, ref
        names and commit messages are excluded from file selections.
    """
    header = _COMMIT.match(text)
    if not header:
        return parse(text), ""
    start = _NEXT_HEADER.search(text, header.end())
    if not start:
        return [], ""
    return parse(text[start.start() :]), header[1]
