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

"""Kubernetes output processor: kubectl get, describe, logs, apply, delete."""

import re

from src import config
from src.processors import base
from src.processors import structured_log
from src.processors import utils

# Optional kubectl global options that may appear before the subcommand.
# Covers: -n <ns>, --namespace <ns>, --context <ctx>, --kubeconfig <path>,
#         -A / --all-namespaces, -o <fmt> (when before subcommand)
_KUBECTL_OPTS = (
    r"(?:-n\s+\S+\s+|--namespace(?:=|\s+)\S+\s+"
    r"|--context(?:=|\s+)\S+\s+|--kubeconfig(?:=|\s+)\S+\s+"
    r"|-A\s+|--all-namespaces\s+)*"
)

_KUBECTL_SUBCMDS = r"(get|describe|logs|top|apply|delete|create)"
_KUBECTL_CMD_RE = re.compile(
    rf"\b(kubectl|oc)\s+{_KUBECTL_OPTS}{_KUBECTL_SUBCMDS}\b"
)

# Regex to detect "all containers ready": e.g. 1/1, 2/2, 3/3, 10/10
_READY_RE = re.compile(r"\b(\d+)/(\d+)\b")


class KubectlProcessor(base.Processor):
    """Summarize Kubernetes resources and retain unhealthy states and logs."""

    priority = 32
    handles_failure = True
    hook_patterns = [
        (
            rf"^(kubectl|oc)\s+{_KUBECTL_OPTS}(get|describe|logs|top|apply|"
            rf"delete|create)\b"
        ),
    ]

    @property
    def name(self) -> str:
        """The stable name used for processor routing and savings tracking."""
        return "kubectl"

    def can_handle(self, command: str) -> bool:
        """Return whether this processor supports the supplied command.

        Args:
            command: Shell command text used for routing.

        Returns:
            Whether the command matches this processor's supported tools.
        """
        return bool(_KUBECTL_CMD_RE.search(command))

    def _get_subcmd(self, command: str) -> str | None:
        """Extract the kubectl subcommand, skipping any global options."""
        m = _KUBECTL_CMD_RE.search(command)
        return m.group(2) if m else None

    def preserve_output(self, command: str, output: str) -> bool:
        """Protect log evidence when a size gate declines the summary."""
        return self._get_subcmd(command) == "logs"

    def redacted_secrets(self, command: str, output: str) -> bool:
        """Protect masked log credentials without changing other commands."""
        logs = self._get_subcmd(command) == "logs"
        return logs and structured_log.masks_credentials(output)

    def mask_fallback(self, output: str) -> str:
        """Retain complete masked logs when a threshold prevents grouping."""
        return structured_log.mask_log(output)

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
        if subcmd == "describe":
            return self._process_describe(output)
        if subcmd == "logs":
            return structured_log.summarize(output, fallback=self._process_logs)
        if subcmd in ("get", "top"):
            return self._process_get(output)
        if subcmd in ("apply", "delete", "create"):
            return self._process_mutate(output)
        return output

    def _is_all_ready(self, line: str) -> bool:
        """Check if a pod line shows all containers ready (e.g. 2/2, 10/10)."""
        m = _READY_RE.search(line)
        if m:
            return m.group(1) == m.group(2)
        return False

    def _strip_column(
        self, header: str, lines: list[str], col_name: str
    ) -> tuple[str, list[str]]:
        """Remove a column by name from tabular output."""
        m = re.search(rf"\b{col_name}\b", header)
        if not m:
            return header, lines
        col_start = m.start()
        # Find end: next column start or end of line
        rest = header[m.end() :]
        next_col = re.search(r"\S", rest)
        col_end = m.end() + next_col.start() if next_col else len(header)

        new_header = header[:col_start] + header[col_end:]
        new_lines = []
        for line in lines:
            if len(line) >= col_end:
                new_lines.append(line[:col_start] + line[col_end:])
            elif len(line) > col_start:
                new_lines.append(line[:col_start])
            else:
                new_lines.append(line)
        return new_header, new_lines

    def _process_get(self, output: str) -> str:
        """Compress kubectl get: summarize healthy resources, show unhealthy."""
        lines = output.splitlines()
        if len(lines) <= 10:
            return output

        header = lines[0]
        entries = lines[1:]

        # Strip AGE column (rarely useful for LLM)
        if "AGE" in header:
            header, entries = self._strip_column(header, entries, "AGE")

        # Detect pods vs other resources
        is_pods = "STATUS" in header and "READY" in header

        if not is_pods:
            # Generic tabular output -- just truncate if very long
            if len(entries) > 50:
                result = [header]
                result.extend(entries[:40])
                result.append(f"... ({len(entries) - 40} more resources)")
                return "\n".join(result)
            return "\n".join([header, *entries])

        # Pod output: separate healthy from unhealthy
        healthy = []
        unhealthy = []

        for line in entries:
            stripped = line.strip()
            if not stripped:
                continue
            # Running + all containers ready = healthy
            is_running = re.search(r"\bRunning\b", line)
            is_completed = re.search(r"\bCompleted\b", line)
            all_ready = self._is_all_ready(line)

            if (is_running and all_ready) or is_completed:
                healthy.append(line)
            else:
                unhealthy.append(line)

        result = [header]

        if unhealthy:
            for line in unhealthy:
                result.append(line)

        if healthy:
            if len(healthy) > 5:
                result.append(f"... ({len(healthy)} pods Running/Ready)")
            else:
                result.extend(healthy)

        return "\n".join(result)

    def _process_describe(self, output: str) -> str:
        """Compress kubectl describe: keep key info, strip noise."""
        lines = output.splitlines()
        if len(lines) <= 15:
            return output

        result = []
        skip_section = False
        current_section = ""

        # Top-level keys that are noise
        noise_keys = {
            "tolerations",
            "volumes",
            "qos class",
            "node-selectors",
            "annotations",
            "managed fields",
        }

        # Top-level keys worth keeping -- use exact matching
        keep_keys = {
            "name",
            "namespace",
            "status",
            "state",
            "containers",
            "events",
            "conditions",
            "type",
            "reason",
            "message",
            "last state",
            "restart count",
            "port",
            "image",
            "node",
            "labels",
        }

        for line in lines:
            stripped = line.strip()

            # Top-level key-value lines (no leading whitespace, key: value)
            if re.match(r"^[A-Z][\w\s-]+:", line) and not line.startswith(
                (" ", "\t")
            ):
                key = line.split(":")[0].strip().lower()

                # Check if this starts a noise section
                if key in noise_keys:
                    skip_section = True
                    current_section = key
                    continue

                skip_section = False
                current_section = key

                # Exact match against keep_keys
                if key in keep_keys:
                    result.append(line)
                continue

            if skip_section:
                continue

            # Events section -- keep Warning events, skip Normal
            if current_section == "events":
                if "Warning" in line or "Error" in line or "Failed" in line:
                    result.append(line)
                elif re.match(r"^\s*Type\s+Reason", stripped):
                    result.append(line)  # Keep header
                elif "Normal" in line:
                    continue
                else:
                    result.append(line)
                continue

            # Container state info
            if re.search(
                (
                    r"(State|Last State|Restart Count|Exit Code|Reason|Ready|"
                    r"Image):"
                ),
                stripped,
            ):
                result.append(line)
                continue

            # Indented content under kept sections
            if line.startswith(("  ", "\t")):
                result.append(line)

        return "\n".join(result)

    def _process_logs(self, output: str) -> str:
        """Compress kubectl logs: keep errors, startup, recent lines."""
        lines = output.splitlines()
        keep_head = config.get("kubectl_keep_head")
        keep_tail = config.get("kubectl_keep_tail")

        if len(lines) <= keep_head + keep_tail:
            return output

        return utils.compress_log_lines(
            lines,
            keep_head=keep_head,
            keep_tail=keep_tail,
            context_lines=1,
        )

    def _process_mutate(self, output: str) -> str:
        """Retain mutation results while reducing verbose kubectl details."""
        lines = output.splitlines()
        if len(lines) <= 20:
            return output

        result = []
        for line in lines:
            stripped = line.strip()
            # Resource mutation results, errors, warnings, summaries
            if (
                re.search(
                    r"\b(created|configured|unchanged|deleted|patched)\b",
                    stripped,
                )
                or re.search(
                    r"\b(error|Error|ERROR|warning|Warning)\b", stripped
                )
                or re.search(r"\d+\s+resource", stripped)
            ):
                result.append(stripped)

        if not result:
            return output
        return "\n".join(result)
