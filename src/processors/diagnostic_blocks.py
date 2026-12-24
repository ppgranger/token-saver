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

"""Build Delta snapshots from disjoint spans of sanitized tool output."""

from typing import NamedTuple

from src import diagnostics


class Block(NamedTuple):
    """A diagnostic's line range and stable presentation fields.

    Attributes:
        start: First line of the complete diagnostic, zero based.
        stop: First line after this diagnostic.
        identifier: Tool-specific location or test name.
        summary: Brief description shown on unchanged runs.
    """

    start: int
    stop: int
    identifier: str
    summary: str


def snapshot(
    family: str,
    lines: list[str],
    blocks: list[Block],
    *,
    summary: str,
    summary_index: int | None = None,
) -> diagnostics.Snapshot | None:
    """Retain complete details and every unclassified line as context.

    Args:
        family: Tool name used in the comparison scope.
        lines: Already sanitized input with original line endings.
        blocks: Ordered spans of recognized diagnostics.
        summary: Tool totals or a count of the recognized records.
        summary_index: Optional line already represented by the totals.

    Returns:
        A complete snapshot, or None for ambiguous or unsafe captures.
    """
    if len(blocks) > diagnostics.MAX_DIAGNOSTICS:
        return None
    if any(
        "\x00" in line
        or "\x1b" in line
        or line.startswith("[token-saver] Output truncated")
        for line in lines
    ):
        return None
    records = []
    identifiers = set()
    context = lines.copy()
    if summary_index is not None:
        context[summary_index] = ""
    cursor = 0
    for block in blocks:
        if (
            not cursor <= block.start < block.stop <= len(lines)
            or not block.identifier
            or block.identifier in identifiers
        ):
            return None
        identifiers.add(block.identifier)
        for index in range(block.start, block.stop):
            context[index] = ""
        detail = "".join(lines[block.start : block.stop])
        records.append(
            diagnostics.Diagnostic(block.identifier, block.summary, detail)
        )
        cursor = block.stop
    return diagnostics.Snapshot(
        family, summary, tuple(records), context="".join(context)
    )


def node_arguments(command: str, tool: str) -> list[str] | None:
    """Recognize a direct command or its simple npx launcher.

    Args:
        command: Command label with no shell composition.
        tool: Exact executable name of the JavaScript tool.

    Returns:
        Arguments following the tool name, or None for other invocations.
    """
    arguments = diagnostics.command_arguments(command, ("npx",))
    if arguments is not None and arguments[:1] == [tool]:
        return arguments[1:]
    return diagnostics.command_arguments(command, (tool,))
