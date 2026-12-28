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

"""Cloud CLI output processor: aws, gcloud, az."""

import json
import re

from src.processors import base
from src.processors import structured_log
from src.processors import utils

_CLOUD_CMD_RE = re.compile(
    rf"^(?!{structured_log.GCLOUD_READ})(?:aws|gcloud|az)\s+\S+"
)

_IMPORTANT_KEY_RE = re.compile(
    r"(?i)(error|status|state|name|id|arn|message"
    r"|code|reason|type|tags?|key|value|label)"
)


class CloudCliProcessor(base.Processor):
    """Summarize JSON, table, and text responses from cloud CLIs."""

    priority = 39
    hook_patterns = [_CLOUD_CMD_RE.pattern]

    @property
    def name(self) -> str:
        """The stable name used for processor routing and savings tracking."""
        return "cloud_cli"

    def can_handle(self, command: str) -> bool:
        """Return whether this processor supports the supplied command.

        Args:
            command: Shell command text used for routing.

        Returns:
            Whether the command matches this processor's supported tools.
        """
        return bool(_CLOUD_CMD_RE.match(re.sub(r"^\s*(?:\S*/)?", "", command)))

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

        stripped = output.strip()

        # JSON output (most common for describe/list commands)
        if stripped.startswith(("{", "[")):
            return self._process_json(stripped, command)

        # Table output (aws with --output table, gcloud default)
        lines = output.splitlines()
        if len(lines) > 3 and self._is_table(lines):
            return self._process_table(lines)

        # Text/TSV output (aws --output text)
        if len(lines) > 30:
            return self._process_text(lines)

        return output

    def _process_json(self, output: str, command: str) -> str:
        """Compress deeply nested JSON from describe/list commands."""
        del command  # JSON summaries depend on content, not the cloud provider.
        try:
            data = json.loads(output)
        except (json.JSONDecodeError, ValueError):
            lines = output.splitlines()
            if len(lines) <= 50:
                return output
            return self._truncate_text(lines)

        compressed = utils.compress_json_value(
            data,
            max_depth=4,
            important_key_re=_IMPORTANT_KEY_RE,
        )
        result = json.dumps(compressed, indent=2, default=str)

        # Add summary if significant compression
        orig_lines = output.count("\n")
        new_lines = result.count("\n")
        if orig_lines > new_lines + 10:
            result += (
                f"\n\n({orig_lines + 1} lines compressed to {new_lines + 1})"
            )

        return result

    def _is_table(self, lines: list[str]) -> bool:
        """Detect table output format."""
        for line in lines[:5]:
            stripped = line.strip()
            if re.match(r"^[+\-|─┼]+$", stripped):
                return True
            if re.search(r"\w+\s{2,}\w+\s{2,}\w+", stripped):
                return True
        return False

    def _process_table(self, lines: list[str]) -> str:
        """Compress tabular output: keep header + limited rows."""
        header_end = 0
        for i, line in enumerate(lines[:5]):
            stripped = line.strip()
            if re.match(r"^[+\\-|─┼]+$", stripped):
                header_end = i + 1
            elif stripped and header_end > 0:
                break

        if header_end == 0:
            header_end = 1

        sep_re = re.compile(r"^[+\-|─┼]+$")
        data_lines = [
            row
            for row in lines[header_end:]
            if not sep_re.match(row.strip()) and row.strip()
        ]

        if len(data_lines) <= 20:
            return "\n".join(lines)

        result = lines[:header_end]
        result.extend(data_lines[:15])
        omitted = len(data_lines) - 20
        result.append(f"... ({omitted} more rows)")
        result.extend(data_lines[-5:])

        return "\n".join(result)

    def _process_text(self, lines: list[str]) -> str:
        """Compress text/TSV output."""
        if len(lines) <= 30:
            return "\n".join(lines)
        return self._truncate_text(lines)

    def _truncate_text(self, lines: list[str]) -> str:
        """Truncate long text output: keep first 20 + last 10."""
        if len(lines) <= 30:
            return "\n".join(lines)
        result = lines[:20]
        result.append(f"... ({len(lines) - 30} lines omitted)")
        result.extend(lines[-10:])
        return "\n".join(result)
