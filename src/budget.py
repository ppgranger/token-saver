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

"""Choose a bounded preview while prioritizing evidence over token targets."""

from __future__ import annotations

import itertools
import re

from src import patches
from src.processors import structured_log

_PROTECTED = re.compile(
    r"(?:\b(?:HTTP(?:/\S+)?|status(?:Code)?|status_code)[\s\"':=]+[45]\d\d\b"
    r"|\b(?:trace(?:_?id)?|span_?id|request_?id)[\s\"':=]+"
    r"|^\s*(?:NEW|CHANGED|FAILED|FAIL|FATAL|Traceback|File \")"
    r"|^\s*\d+x\s+|^\s*\[(?:error|critical|fatal)\])",
    re.IGNORECASE,
)
_DECLARATION = re.compile(
    r"(?:^|:)\s*(?:export\s+)?(?:async\s+)?"
    r"(?:class|def|function|func|fn|interface|struct)\s+"
)


def important(line: str) -> bool:
    """Identify diagnostics that must survive adaptive sampling and repeats."""
    return structured_log.is_incident_line(line) or bool(
        _PROTECTED.search(line)
    )


def _manifest(text: str, required: tuple[str, ...]) -> str | None:
    """Build a navigable overview only for a complete recoverable patch."""
    items, commit = patches.read_diff(text)
    if not items:
        return None
    labels = [f"{len(items)} file(s) changed"]
    if commit:
        labels.append(f"Git commit {commit}")
    for item in items:
        labels.append(item.label())
        for row in item.rows:
            if important(row.text) or any(t in row.text for t in required):
                labels.append("  " + row.text.rstrip("\r\n"))
    return "\n".join(labels) + "\n"


def preview(
    ordinary: str,
    *,
    capture: str,
    tokens: int,
    ratio: float,
    required: tuple[str, ...] = (),
    failed: bool = False,
) -> str:
    """Select whole lines from masked text, keeping failures and constraints.

    Args:
        ordinary: Existing processor result.
        capture: Recoverable masked input, or empty for stateless selection.
        tokens: Requested output token estimate, at least zero.
        ratio: Validated characters per estimated token.
        required: Literals explicitly requested by the caller.
        failed: Known nonzero command status. Never resample a failing run.

    Returns:
        Compact text or a larger result if protected evidence cannot fit.
        The caller must report any overrun and undo a storage-dependent
        reduction if saving fails.
    """
    if failed or structured_log.needs_full_context(ordinary):
        return ordinary
    numerator, denominator = ratio.as_integer_ratio()
    capacity = tokens * numerator // denominator
    manifest = _manifest(capture, required)
    if (
        manifest
        and len(manifest) < len(ordinary)
        and all(t not in ordinary or t in manifest for t in required)
    ):
        # A diagnostic under the wrong file header is worse than an overrun.
        # The manifest already omits unprotected hunk bodies.
        return manifest
    text = ordinary
    if text.startswith("diff --git ") or "\ndiff --git " in text:
        return text
    if len(text) <= capacity:
        return text
    lines = patches.physical_lines(text)
    if len(lines) < 2:
        return text
    marker = "[... omitted to fit budget ...]\n"
    keep = set()
    used = len(marker)
    candidates = []
    for index, line in enumerate(lines):
        if important(line) or any(t in line for t in required):
            keep.add(index)
            used += len(line)
        elif _DECLARATION.search(line) or index == 0:
            candidates.append(index)
    for index in itertools.chain(candidates, range(len(lines))):
        if index not in keep and used + len(lines[index]) <= capacity:
            keep.add(index)
            used += len(lines[index])
    result = []
    omitted = False
    for index, line in enumerate(lines):
        if index in keep:
            result.append(line)
        elif not omitted:
            result.append(marker)
            omitted = True
    selection = "".join(result)
    if not keep or len(selection) >= len(text):
        return text
    if any(t in ordinary and t not in selection for t in required):
        return ordinary
    return selection
