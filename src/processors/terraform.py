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

"""Terraform output processor: plan, apply, init, output, state."""

import re

from src import diagnostics
from src.processors import base
from src.processors import diagnostic_blocks

_TF_CMD_RE = re.compile(
    r"\b(terraform|tofu)\s+(plan|apply|destroy|init|output|validate|fmt|"
    r"state\s+(?:list|show))\b"
)


_RESOURCE = re.compile(
    r"^\s*# (\S+) (will be created|will be destroyed|will be updated in-place|"
    r"must be replaced|will be replaced)$"
)
_PLAN = re.compile(r"Plan: (\d+) to add, (\d+) to change, (\d+) to destroy\.")


def _plan_snapshot(
    lines: list[str], exit_code: int | None, detailed: bool
) -> diagnostics.Snapshot | None:
    """Reconcile complete resource blocks with Terraform's action totals."""
    blocks = []
    added = changed = destroyed = 0
    summary_index = None
    index = 0
    while index < len(lines):
        text = lines[index].rstrip("\r\n")
        totals = _PLAN.fullmatch(text)
        if totals or text.startswith("No changes."):
            expected = tuple(map(int, totals.groups())) if totals else (0, 0, 0)
            if (
                summary_index is not None
                or (added, changed, destroyed) != expected
            ):
                return None
            summary_index = index
        resource = _RESOURCE.fullmatch(text)
        if not resource:
            index += 1
            continue
        if summary_index is not None:
            return None
        path, action = resource.groups()
        added += int(action.endswith(("created", "replaced")))
        changed += int(action.endswith("in-place"))
        destroyed += int(action.endswith(("destroyed", "replaced")))
        stop = index + 1
        while stop < len(lines) and lines[stop].strip().startswith("#"):
            stop += 1
        if stop == len(lines) or not re.match(
            r'^\s*[-+~/]+\s+resource "[^"]+" "[^"]+" \{', lines[stop]
        ):
            return None
        indent = lines[stop].index("resource")
        stop += 1
        while stop < len(lines) and lines[stop].rstrip() != " " * indent + "}":
            stop += 1
        if stop == len(lines):
            return None
        blocks.append(diagnostic_blocks.Block(index, stop + 1, path, action))
        index = stop + 1
    if summary_index is None:
        return None
    if exit_code is not None and exit_code != (2 if detailed and blocks else 0):
        return None
    return diagnostic_blocks.snapshot(
        "terraform",
        lines,
        blocks,
        summary=lines[summary_index].strip(),
        summary_index=summary_index,
    )


def _terraform_errors(lines: list[str]) -> diagnostics.Snapshot | None:
    """Require a source location for each boxed or plain text failure."""
    blocks = []
    for index, line in enumerate(lines):
        header = re.match(r"^(│ )?Error: (.+)", line)
        if not header:
            continue
        stop = index + 1
        location = ""
        while stop < len(lines):
            text = lines[stop]
            if text.startswith(("Error:", "Warning:", "╷", "╵")):
                break
            match = re.match(r"^(?:│ )?\s*on (.+) line (\d+)\b", text)
            if match and not location:
                location = f"{match[1]}:{match[2]}"
            stop += 1
        if not location:
            return None
        start = index
        if header[1]:
            if stop == len(lines) or not lines[stop].startswith("╵"):
                return None
            stop += 1
            if index and lines[index - 1].startswith("╷"):
                start -= 1
        blocks.append(
            diagnostic_blocks.Block(start, stop, location, header[2].strip())
        )
    if not blocks:
        return None
    return diagnostic_blocks.snapshot(
        "terraform", lines, blocks, summary=f"{len(blocks)} error(s)"
    )


class TerraformProcessor(base.Processor):
    """Summarize Terraform resource changes, initialization, and state."""

    priority = 33
    handles_failure = True
    hook_patterns = [
        (
            r"^(terraform|tofu)\s+(plan|apply|destroy|init|output|validate|fmt|"
            r"state\s+(list|show))\b"
        ),
    ]

    @property
    def name(self) -> str:
        """The stable name used for processor routing and savings tracking."""
        return "terraform"

    def diagnostics(
        self, command: str, output: str, *, exit_code: int | None = None
    ) -> diagnostics.Snapshot | None:
        """Parse local observations from Terraform or OpenTofu text reports.

        Args:
            command: Direct plan or validate invocation.
            output: Complete sanitized output.
            exit_code: Process status, including 2 for a detailed plan.

        Returns:
            A resource inventory or located failures, or None when uncertain.
        """
        args = diagnostics.command_arguments(command, ("terraform", "tofu"))
        if not args or args[0] not in ("plan", "validate") or "-json" in args:
            return None
        lines = output.splitlines(keepends=True)
        if re.search(r"(?m)^(?:│ )?Error:", output):
            return _terraform_errors(lines) if exit_code in (1, None) else None
        if args[0] == "plan":
            return _plan_snapshot(
                lines, exit_code, "-detailed-exitcode" in args
            )
        if exit_code in (0, None) and output.strip().startswith("Success! "):
            return diagnostic_blocks.snapshot(
                "terraform", lines, [], summary="Configuration validated"
            )
        return None

    def can_handle(self, command: str) -> bool:
        """Return whether this processor supports the supplied command.

        Args:
            command: Shell command text used for routing.

        Returns:
            Whether the command matches this processor's supported tools.
        """
        return bool(_TF_CMD_RE.search(command))

    def _get_subcmd(self, command: str) -> str | None:
        """Extract the terraform subcommand."""
        m = _TF_CMD_RE.search(command)
        return m.group(2) if m else None

    def process(self, command: str, output: str) -> str:
        """Compress captured output according to this processor's rules.

        Args:
            command: Original shell command used to select output handling.
            output: Captured command output before this transformation.

        Returns:
            Compressed text, or the input when no safe reduction is available.
        """
        if not output or not output.strip():
            return output

        subcmd = self._get_subcmd(command)
        if subcmd == "init":
            return self._process_init(output)
        if subcmd == "output":
            return self._process_output(output)
        if subcmd and subcmd.startswith("state"):
            return self._process_state(output)

        lines = output.splitlines()
        if len(lines) <= 30:
            return output

        return self._process_plan_apply(lines)

    def process_plan_apply(self, lines: list[str]) -> str:
        """Summarize already selected Terraform plan, apply, or destroy lines.

        Adapters such as CDKTF apply their own size threshold before calling
        this method. It preserves their line boundaries without splitting the
        text again or applying another threshold.

        Args:
            lines: Captured lines after adapter-specific progress is removed.
                The list is read without modification.

        Returns:
            Summarized resource changes and diagnostics, or the lines joined
            with newlines when no recognized content can be selected.
        """
        return self._process_plan_apply(lines)

    def _process_plan_apply(self, lines: list[str]) -> str:
        """Compress terraform plan/apply/destroy output."""
        result = []
        in_resource_block = False
        resource_action = ""

        for line in lines:
            stripped = line.strip()

            # Provider initialization -- skip
            if re.match(
                r"^(Initializing|Acquiring|Installing|Reusing)\s+", stripped
            ):
                continue
            if re.match(r"^-\s+Installed\s+", stripped):
                continue

            # Backend/state info -- skip
            if re.match(
                r"^(Initializing the backend|Successfully configured)", stripped
            ):
                continue

            # Resource change header: # resource.name will be
            # created/destroyed/updated
            if re.match(r"^#\s+\S+", stripped) or re.match(
                r"^\s+#\s+\S+", stripped
            ):
                in_resource_block = True
                resource_action = ""
                result.append(line)
                # Extract action
                if "will be created" in stripped:
                    resource_action = "+"
                elif "will be destroyed" in stripped:
                    resource_action = "-"
                elif (
                    "will be updated" in stripped
                    or "must be replaced" in stripped
                ):
                    resource_action = "~"
                continue

            # Resource block boundary
            if in_resource_block and re.match(
                r"^\s*[+~-]\s+resource\s+", stripped
            ):
                result.append(line)
                continue
            if in_resource_block and stripped == "}":
                in_resource_block = False
                result.append(line)
                continue

            # Inside resource block -- filter attributes
            if in_resource_block:
                # Changed attributes (lines with -> or ~ prefix)
                if "->" in stripped or re.match(r"^\s*[~+-]", stripped):
                    result.append(line)
                    continue

                # Known-after-apply -- keep the key, it shows what will change
                if "(known after apply)" in stripped:
                    result.append(line)
                    continue

                # Forces replacement -- important
                if "forces replacement" in stripped:
                    result.append(line)
                    continue

                # For create (+) actions, keep all attributes (they're new)
                if resource_action == "+":
                    result.append(line)
                    continue

                # For destroy (-), just the header is enough
                if resource_action == "-":
                    continue

                # For update (~), skip unchanged attributes
                continue

            # Plan/Apply summary lines -- always keep
            if re.match(r"^Plan:", stripped):
                result.append(line)
                continue
            if re.match(
                r"^(Apply complete|Destroy complete|No changes)", stripped
            ):
                result.append(line)
                continue

            # Changes to Outputs -- keep
            if re.match(r"^Changes to Outputs:", stripped):
                result.append(line)
                continue

            # Output values
            if re.match(r"^\s*[+~-]\s+\w+\s*=", stripped):
                result.append(line)
                continue

            # Warnings and errors
            if re.search(r"\b(Error|Warning|error|warning)\b", stripped):
                result.append(line)
                continue

            # "Note:" lines
            if re.match(r"^Note:", stripped):
                result.append(line)
                continue

            # Blank lines between resources
            if (
                not stripped
                and in_resource_block is False
                and result
                and result[-1].strip()
            ):
                result.append(line)

        return "\n".join(result) if result else "\n".join(lines)

    def _process_init(self, output: str) -> str:
        """Retain provider details, diagnostics, and initialization status."""
        lines = output.splitlines()
        if len(lines) <= 20:
            return output

        result = []
        for line in lines:
            stripped = line.strip()

            # Keep provider version info: "- Installed hashicorp/aws v5.31.0
            # ..."
            if re.search(r"\bv\d+\.\d+", stripped) and re.match(
                r"^-\s+", stripped
            ):
                result.append(stripped)
                continue

            # Keep final result
            if re.search(
                (
                    r"(successfully initialized|has been successfully|"
                    r"Terraform has been)"
                ),
                stripped,
                re.I,
            ):
                result.append(stripped)
                continue

            # Keep errors/warnings
            if re.search(r"\b(Error|Warning|error|warning)\b", stripped):
                result.append(stripped)
                continue

            # Keep upgrade/reinitialization notices
            if re.search(
                r"(upgrade available|new version|rerun with -upgrade)",
                stripped,
                re.I,
            ):
                result.append(stripped)
                continue

            # Skip verbose initialization messages
            if re.match(
                (
                    r"^(Initializing|Acquiring|Installing|Reusing|Finding|"
                    r"Using)\s+"
                ),
                stripped,
            ):
                continue

        if not result:
            return output
        return "\n".join(result)

    def _process_output(self, output: str) -> str:
        """Compress terraform output: truncate long values."""
        lines = output.splitlines()
        if len(lines) <= 30:
            return output

        result = []
        for line in lines:
            # Truncate very long output values
            if len(line) > 200:
                key_match = re.match(r"^(\S+\s*=\s*)", line)
                if key_match:
                    result.append(
                        f"{key_match.group(1)}... ({len(line)} chars)"
                    )
                else:
                    result.append(line[:150] + f"... ({len(line)} chars)")
            else:
                result.append(line)

        return "\n".join(result)

    def _process_state(self, output: str) -> str:
        """Compress terraform state list/show."""
        lines = output.splitlines()
        if len(lines) <= 30:
            return output

        # state list: just resource names
        if all(re.match(r"^\S", line) for line in lines if line.strip()):
            result = [f"{len(lines)} resources in state:"]
            # Group by resource type
            by_type: dict[str, int] = {}
            for line in lines:
                stripped = line.strip()
                if not stripped:
                    continue
                # Extract type: module.x.aws_instance.y -> aws_instance
                parts = stripped.split(".")
                for part in parts:
                    if re.match(r"^[a-z]+_", part):
                        by_type[part] = by_type.get(part, 0) + 1
                        break
                else:
                    by_type[stripped] = by_type.get(stripped, 0) + 1

            for rtype, count in sorted(by_type.items(), key=lambda x: -x[1]):
                result.append(f"  {rtype}: {count}")
            return "\n".join(result)

        # state show: truncate long attribute values
        result = []
        for line in lines:
            if len(line) > 200:
                key_match = re.match(r"^(\s*\S+\s*=\s*)", line)
                if key_match:
                    result.append(
                        f"{key_match.group(1)}... ({len(line)} chars)"
                    )
                else:
                    result.append(line[:150] + f"... ({len(line)} chars)")
            else:
                result.append(line)

        if len(result) > 80:
            return (
                "\n".join(result[:60])
                + f"\n... ({len(result) - 60} more lines)"
            )
        return "\n".join(result)
