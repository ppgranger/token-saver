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

"""Summarize Docker resources, logs, transfers, and Compose operations."""

import json
import re

from src import config
from src.processors import base
from src.processors import structured_log
from src.processors import utils

# Optional docker global options that may appear before the subcommand.
# Covers: --context <ctx>, -H <host>, --host <host>
_DOCKER_OPTS = (
    r"(?:--context(?:=|\s+)\S+\s+"
    r"|-H\s+\S+\s+|--host(?:=|\s+)\S+\s+)*"
)

_DOCKER_CMD_RE = re.compile(
    rf"\bdocker\s+{_DOCKER_OPTS}"
    r"(ps|images|logs|pull|push|inspect|stats|run|exec|"
    r"compose\s+(?:ps|logs|up|down|build|run|exec))\b"
)


class DockerProcessor(base.Processor):
    """Summarize Docker resources, logs, transfers, and Compose operations."""

    priority = 31
    handles_failure = True
    hook_patterns = [
        rf"^docker\s+{_DOCKER_OPTS}"
        r"(pull|push|images|ps|logs|inspect|stats|run|exec|compose)\b",
    ]

    @property
    def name(self) -> str:
        """The stable name used for processor routing and savings tracking."""
        return "docker"

    def can_handle(self, command: str) -> bool:
        """Return whether this processor supports the supplied command.

        Args:
            command: Shell command text used for routing.

        Returns:
            Whether the command matches this processor's supported tools.
        """
        return bool(_DOCKER_CMD_RE.search(command))

    def _get_subcmd(self, command: str) -> str | None:
        """Extract the docker subcommand, skipping any global options."""
        m = _DOCKER_CMD_RE.search(command)
        return m.group(1) if m else None

    def preserve_output(self, command: str, output: str) -> bool:
        """Protect log evidence when a size gate declines the summary."""
        return (self._get_subcmd(command) or "").endswith("logs")

    def redacted_secrets(self, command: str, output: str) -> bool:
        """Protect masked log credentials without changing other commands."""
        logs = (self._get_subcmd(command) or "").endswith("logs")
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
        if subcmd and subcmd.endswith("logs"):
            return structured_log.summarize(output, fallback=self._process_logs)
        if subcmd and subcmd.startswith("compose"):
            if "ps" in subcmd:
                return self._process_ps(output)
            if "up" in subcmd:
                return self._process_compose_up(output)
            if "down" in subcmd:
                return self._process_compose_down(output)
            if "build" in subcmd:
                return self._process_compose_build(output)
            if "run" in subcmd or "exec" in subcmd:
                return self._process_logs(output)
            return output
        if subcmd == "ps":
            return self._process_ps(output)
        if subcmd == "images":
            return self._process_images(output)
        if subcmd in ("pull", "push"):
            return self._process_pull(output)
        if subcmd == "inspect":
            return self._process_inspect(output)
        if subcmd == "stats":
            return self._process_stats(output)
        if subcmd in ("run", "exec"):
            return self._process_logs(output)
        return output

    def _process_ps(self, output: str) -> str:
        """Compress docker ps: drop CONTAINER ID and COMMAND columns."""
        lines = output.splitlines()
        if len(lines) <= 2:
            return output

        header = lines[0]
        entries = lines[1:]

        # Parse column positions from header
        col_positions = self._parse_columns(header)
        if not col_positions or "NAMES" not in col_positions:
            return output

        # Extract relevant fields
        result_entries = []
        for line in entries:
            if not line.strip():
                continue
            fields = self._extract_fields(line, col_positions)
            name = fields.get("NAMES", "").strip()
            image = fields.get("IMAGE", "").strip()
            status = fields.get("STATUS", "").strip()
            ports = fields.get("PORTS", "").strip()

            entry = f"  {name}"
            if image:
                entry += f"  ({image})"
            if status:
                entry += f"  {status}"
            if ports:
                entry += f"  {ports}"
            result_entries.append(entry)

        # Group by status
        running = [e for e in result_entries if "Up " in e]
        stopped = [
            e
            for e in result_entries
            if re.search(r"\b(Exited|Created|Dead)\b", e)
        ]
        other = [
            e for e in result_entries if e not in running and e not in stopped
        ]

        result = [f"{len(entries)} containers:"]
        if running:
            result.append(f"Running ({len(running)}):")
            result.extend(running)
        if stopped:
            if len(stopped) > 10:
                names = ", ".join(s.strip().split()[0] for s in stopped[:5])
                result.append(
                    f"Stopped ({len(stopped)}): {names} ... "
                    f"+{len(stopped) - 5} more"
                )
            else:
                result.append(f"Stopped ({len(stopped)}):")
                result.extend(stopped)
        if other:
            result.extend(other)

        return "\n".join(result)

    def _process_images(self, output: str) -> str:
        """Compress docker images: filter dangling, drop IMAGE ID column."""
        lines = output.splitlines()
        if len(lines) <= 2:
            return output

        header = lines[0]
        entries = lines[1:]

        col_positions = self._parse_columns(header)
        if not col_positions:
            return output

        real_images = []
        dangling_count = 0

        for line in entries:
            if not line.strip():
                continue
            fields = self._extract_fields(line, col_positions)
            repo = fields.get("REPOSITORY", "").strip()
            tag = fields.get("TAG", "").strip()
            size = fields.get("SIZE", "").strip()

            if repo == "<none>" or tag == "<none>":
                dangling_count += 1
                continue

            real_images.append(f"  {repo}:{tag}  {size}")

        result = [f"{len(entries)} images:"]
        if len(real_images) > 30:
            result.extend(real_images[:20])
            result.append(f"  ... ({len(real_images) - 20} more)")
        else:
            result.extend(real_images)
        if dangling_count:
            result.append(f"  ({dangling_count} dangling images)")

        return "\n".join(result)

    def _process_logs(self, output: str) -> str:
        """Keep Docker log boundaries and errors while collapsing repetition."""
        lines = output.splitlines()
        keep_head = config.get("docker_log_keep_head")
        keep_tail = config.get("docker_log_keep_tail")

        if len(lines) <= keep_head + keep_tail:
            return output

        # Detect compose log format: "service-name  | message"
        compose_re = re.compile(r"^(\S+)\s+\|\s+(.*)$")
        is_compose = any(compose_re.match(line) for line in lines[:20])

        if is_compose:
            return self._process_compose_logs(lines, compose_re)

        return utils.compress_log_lines(
            lines,
            keep_head=keep_head,
            keep_tail=keep_tail,
            context_lines=2,
        )

    def _process_compose_logs(
        self, lines: list[str], compose_re: re.Pattern
    ) -> str:
        """Group Compose logs by service and keep errors and recent entries."""
        service_lines: dict[str, list[str]] = {}
        for line in lines:
            m = compose_re.match(line)
            if m:
                service = m.group(1)
                service_lines.setdefault(service, []).append(line)
            else:
                service_lines.setdefault("_other", []).append(line)

        result = [
            f"{len(lines)} log lines across {len(service_lines)} services:"
        ]

        for service, svc_lines in sorted(service_lines.items()):
            if service == "_other":
                continue
            error_count = sum(
                1
                for ln in svc_lines
                if re.search(
                    r"\b(error|ERROR|exception|fatal|FATAL|panic)\b", ln, re.I
                )
            )
            result.append(
                f"\n--- {service} ({len(svc_lines)} lines, {error_count} "
                f"errors) ---"
            )

            # Show errors with context + last 3 lines
            errors_shown: list[str] = []
            for i, line in enumerate(svc_lines):
                if re.search(
                    r"\b(error|ERROR|exception|fatal|FATAL|panic)\b", line, re.I
                ):
                    start = max(0, i - 1)
                    end = min(len(svc_lines), i + 2)
                    for el in svc_lines[start:end]:
                        if el not in errors_shown:
                            errors_shown.append(el)

            if errors_shown:
                result.extend(errors_shown[:20])
            # Always show last 3 lines per service
            for line in svc_lines[-3:]:
                if line not in errors_shown:
                    result.append(line)

        return "\n".join(result)

    def _process_pull(self, output: str) -> str:
        """Keep transfer digests and status while removing layer progress."""
        lines = output.splitlines()
        result = []

        for line in lines:
            stripped = line.strip()
            # Skip layer progress
            if re.match(
                r"^[0-9a-f]+:\s*(Downloading|Extracting|Pulling|Waiting|"
                r"Verifying|Download complete|Pull complete|Already exists)",
                stripped,
            ):
                continue
            # Skip progress bars
            if re.search(r"\d+(\.\d+)?%", stripped) and re.search(
                r"\[=*>?\s*\]", stripped
            ):
                continue
            result.append(stripped)

        return "\n".join(result) if result else output

    def _process_inspect(self, output: str) -> str:
        """Compress docker inspect: summarize JSON structure."""
        lines = output.splitlines()
        raw = "\n".join(lines)

        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            # Not valid JSON -- truncate
            if len(lines) > 50:
                return (
                    "\n".join(lines[:40])
                    + f"\n... ({len(lines) - 40} more lines)"
                )
            return output

        if isinstance(data, list) and len(data) == 1:
            data = data[0]

        if not isinstance(data, dict):
            if len(lines) > 50:
                return (
                    "\n".join(lines[:40])
                    + f"\n... ({len(lines) - 40} more lines)"
                )
            return output

        result = []
        # Extract key fields
        important_keys = [
            "Id",
            "Name",
            "State",
            "Config",
            "NetworkSettings",
            "Image",
            "Created",
            "Platform",
            "Status",
        ]

        for key in important_keys:
            if key not in data:
                continue
            val = data[key]
            if isinstance(val, dict):
                # Show top-level keys within the nested dict
                sub_keys = list(val.keys())
                if key == "State":
                    # State is always important -- show all
                    result.append(f"{key}:")
                    for sk, sv in val.items():
                        if isinstance(sv, (str, int, float, bool)):
                            result.append(f"  {sk}: {sv}")
                elif key == "Config":
                    result.append(f"{key}:")
                    for sk in ["Image", "Cmd", "Env", "ExposedPorts", "Labels"]:
                        if sk in val:
                            sv = val[sk]
                            if isinstance(sv, list) and len(sv) > 5:
                                result.append(f"  {sk}: [{len(sv)} items]")
                            elif isinstance(sv, dict) and len(sv) > 5:
                                result.append(f"  {sk}: {{{len(sv)} keys}}")
                            else:
                                sv_str = str(sv)
                                if len(sv_str) > 120:
                                    sv_str = sv_str[:100] + "..."
                                result.append(f"  {sk}: {sv_str}")
                elif key == "NetworkSettings":
                    result.append(f"{key}:")
                    if "Ports" in val:
                        result.append(f"  Ports: {val['Ports']}")
                    if "Networks" in val and isinstance(val["Networks"], dict):
                        for net_name, net_info in val["Networks"].items():
                            ip = net_info.get("IPAddress", "")
                            result.append(f"  {net_name}: {ip}")
                else:
                    result.append(f"{key}: {{{len(sub_keys)} keys}}")
            elif isinstance(val, str):
                if len(val) > 100:
                    result.append(f"{key}: {val[:80]}...")
                else:
                    result.append(f"{key}: {val}")
            else:
                result.append(f"{key}: {val}")

        if not result:
            # No recognized keys -- show top-level structure
            result.append(f"docker inspect: {len(data)} top-level keys")
            for k in list(data.keys())[:15]:
                v = data[k]
                if isinstance(v, dict):
                    result.append(f"  {k}: {{{len(v)} keys}}")
                elif isinstance(v, list):
                    result.append(f"  {k}: [{len(v)} items]")
                else:
                    sv = str(v)
                    if len(sv) > 80:
                        sv = sv[:60] + "..."
                    result.append(f"  {k}: {sv}")

        result.append(f"\n({len(lines)} total lines)")
        return "\n".join(result)

    def _process_stats(self, output: str) -> str:
        """Compress docker stats: keep header + data, strip decoration."""
        lines = output.splitlines()
        if len(lines) <= 15:
            return output

        # docker stats --no-stream produces a header + rows
        # docker stats (streaming) produces repeated blocks
        # Keep only the last block
        header_indices = [
            i
            for i, line in enumerate(lines)
            if "CONTAINER" in line and "CPU" in line
        ]
        if header_indices:
            last_header = header_indices[-1]
            return "\n".join(lines[last_header:])

        return output

    def _process_compose_up(self, output: str) -> str:
        """Compress docker compose up: keep created/started/error lines."""
        lines = output.splitlines()
        if len(lines) <= 20:
            return output

        result = []
        for line in lines:
            stripped = line.strip()
            if (
                re.search(
                    r"(Created|Started|Running|Healthy|Error|error|failed)",
                    stripped,
                    re.I,
                )
                or re.search(
                    r"(Network|Volume)\s+\S+\s+(Created|Found)", stripped
                )
                or (
                    re.search(r"(Pulling|Building|Creating|Starting)", stripped)
                    and not re.search(r"\d+%", stripped)
                )
            ):
                result.append(stripped)

        if not result:
            return "\n".join(lines[-10:])
        return "\n".join(result)

    def _process_compose_down(self, output: str) -> str:
        """Compress docker compose down: keep stopped/removed lines."""
        lines = output.splitlines()
        if len(lines) <= 15:
            return output

        result = []
        for line in lines:
            stripped = line.strip()
            if re.search(
                r"(Stopped|Removed|Removing|removed)", stripped, re.I
            ) or re.search(
                r"(Network|Volume)\s+\S+\s+(Removed|removed)", stripped
            ):
                result.append(stripped)

        if not result:
            return "\n".join(lines[-10:])
        return "\n".join(result)

    def _process_compose_build(self, output: str) -> str:
        """Compress docker compose build: keep step headers and results."""
        lines = output.splitlines()
        if len(lines) <= 20:
            return output

        result = []
        for line in lines:
            stripped = line.strip()
            if (
                re.match(r"^\S+\s+(Building|building)", stripped)
                or re.match(r"^(Step \d+/\d+|#\d+\s|\[\d+/\d+\])", stripped)
                or re.search(r"\b(error|Error|ERROR|failed|FAILED)\b", stripped)
                or re.search(
                    r"(Successfully|naming to |writing image|DONE)",
                    stripped,
                    re.I,
                )
            ):
                result.append(stripped)

        if not result:
            return "\n".join(lines[-10:])
        return "\n".join(result)

    def _parse_columns(self, header: str) -> dict[str, int]:
        """Parse column start positions from a tabular header line."""
        columns = {}
        for m in re.finditer(r"(\S+(?:\s\S+)*)", header):
            col_name = m.group(1)
            columns[col_name] = m.start()
        return columns

    def _extract_fields(
        self, line: str, col_positions: dict[str, int]
    ) -> dict[str, str]:
        """Extract field values based on column positions."""
        fields = {}
        sorted_cols = sorted(col_positions.items(), key=lambda x: x[1])
        for i, (name, start) in enumerate(sorted_cols):
            if i + 1 < len(sorted_cols):
                end = sorted_cols[i + 1][1]
            else:
                end = len(line)
            if start < len(line):
                fields[name] = line[start:end]
            else:
                fields[name] = ""
        return fields
