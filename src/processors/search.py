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

"""Search output processor: grep -r, rg, ag, fd."""

import collections
import re

from src import config
from src import delta_redaction
from src.processors import base
from src.processors import critical
from src.processors import generic
from src.processors import utils

# Match a displayed path with a suffix or a following line number. Keep drive
# letters, embedded spaces and extensionless files such as bin/token-saver.
_PATH = re.compile(
    r"^((?:[A-Za-z]:[\\/])?(?:[^:]+\.\w+|[^:]+(?=:\d+:)|(?=[^:]*[\\/])[^:]+)):"
)
_LOCATION = re.compile(r"^(?:\d+:){1,2}")
_DEFINITION = re.compile(
    r"^(?:(?:export|default|public|protected|private|internal|static|abstract"
    r"|async|override|final|pub|unsafe|open|declare)\s+)*"
    r"(?:(?:def|class|interface|struct|enum|trait|fn|func|function|fun)\b"
    r"|(?:const|let|var)\s+[\w$]+\s*=\s*(?:async\s+)?"
    r"(?:function\b|(?:<[^();]+>\s*)?(?:\([^)]*\)|[\w$]+)"
    r"\s*(?::[^{};=]+)?=>)"
    r"|(?:async|public|private|protected|static|override)\s+"
    r"[\w$]+(?:<[^();]+>)?\s*\([^)]*$"
    r"|(?!(?:if|while|for|switch|catch|with)\b)"
    r"(?:[\w.$<>\[\]]+\s+)?[\w$]+(?:<[^();]+>)?\s*"
    r"\([^)]*\)\s*(?:\{|:[^{};]+[;{]))"
)


class SearchProcessor(base.Processor):
    """Keep likely declarations and errors before sampling other matches."""

    priority = 35
    preserve_on_mismatch = True
    hook_patterns = [
        r"^(grep|rg|ag|fd|fdfind)\b",
    ]

    @property
    def name(self) -> str:
        """The stable name used for processor routing and savings tracking."""
        return "search"

    def can_handle(self, command: str) -> bool:
        """Return whether this processor supports the supplied command.

        Args:
            command: Shell command text used for routing.

        Returns:
            Whether the command matches this processor's supported tools.
        """
        return bool(re.match(r"\s*(?:\S*/)?(grep|rg|ag|fd|fdfind)\b", command))

    def redacted_secrets(self, command: str, output: str) -> bool:
        """Report whether recognized credentials were masked in search hits."""
        clean = generic.ANSI_RE.sub("", output)
        return delta_redaction.sanitize(clean) != clean

    def mask_fallback(self, output: str) -> str:
        """Mask assignments even in short or partially failed searches."""
        return delta_redaction.sanitize(generic.ANSI_RE.sub("", output))

    def process(self, command: str, output: str) -> str:
        """Show likely definitions with full locations before other matches.

        Recognition is line-oriented. Preserve the complete sanitized input
        when headings separate paths from hits or JSON encodes the results.

        Args:
            command: Original shell command used to select output handling.
            output: Captured command output before this transformation.

        Returns:
            Compressed text, or the input when no safe reduction is available.
        """
        output = self.mask_fallback(output)
        if not output.strip():
            return output

        # fd/fdfind produces file listing output -- delegate to grouping
        if re.match(r"\s*(?:\S*/)?(?:fd|fdfind)\b", command):
            return self._process_fd(output)

        lines = output.splitlines()
        if len(lines) < 20 or re.search(r"\s--(?:heading|json)\b", command):
            return output

        by_file: dict[str, list[str]] = collections.defaultdict(list)
        paths = set()
        priority = []
        plain = []

        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue

            # Skip binary file warnings
            if re.match(r"^Binary file .* matches", stripped):
                continue

            path = _PATH.match(stripped)
            if path:
                paths.add(path[1])
            content = stripped[path.end() :] if path else stripped
            content = _LOCATION.sub("", content).lstrip()
            if _DEFINITION.match(content) or critical.is_critical(stripped):
                priority.append(stripped)
            elif path:
                by_file[path[1]].append(stripped)
            else:
                plain.append(stripped)

        if not by_file and len(plain) <= 30:
            return output

        total = sum(map(len, by_file.values())) + len(plain) + len(priority)
        header = f"{total} matches"
        if paths:
            unit = "file" if len(paths) == 1 else "files"
            header += f" across {len(paths)} {unit}"
        result = [header + ":"]
        if priority:
            result.extend(
                ["Definitions and diagnostics:", *priority, "Other hits:"]
            )
        if len(by_file) > 30:
            result.extend(self._process_grouped_by_dir(by_file))
        else:
            result.extend(self._process_grouped_by_file(by_file))
        result.extend(plain[:25])
        if len(plain) > 25:
            result.append(f"... ({len(plain) - 25} more matches)")
        return "\n".join(result)

    def _process_grouped_by_file(
        self, by_file: dict[str, list[str]]
    ) -> list[str]:
        """Sample ordinary references from the files with the most hits."""
        max_per_file = config.get("search_max_per_file")
        max_files = config.get("search_max_files")
        result = []

        sorted_files = sorted(by_file.items(), key=lambda x: -len(x[1]))
        for filepath, matches in sorted_files[:max_files]:
            count = len(matches)
            if count > max_per_file:
                result.append(f"{filepath}: ({count} matches)")
                for match_line in matches[:max_per_file]:
                    # Strip the filepath prefix to avoid repetition
                    display = match_line
                    if display.startswith(filepath + ":"):
                        display = "  " + display[len(filepath) + 1 :]
                    else:
                        display = "  " + display
                    result.append(display)
                result.append(f"  ... ({count - max_per_file} more)")
            else:
                result.extend(matches)

        if len(by_file) > max_files:
            result.append(f"... ({len(by_file) - max_files} more files)")
        return result

    def _process_grouped_by_dir(
        self, by_file: dict[str, list[str]]
    ) -> list[str]:
        """Group search results by directory for large result sets."""
        max_per_file = config.get("search_max_per_file")
        max_files = config.get("search_max_files")

        by_dir: dict[str, dict[str, list[str]]] = {}
        for filepath, matches in by_file.items():
            parts = filepath.rsplit("/", 1)
            dir_name = parts[0] if len(parts) > 1 else "."
            by_dir.setdefault(dir_name, {})[filepath] = matches

        result = [f"{len(by_dir)} directories:"]

        dirs_shown = 0
        for dir_name, files in sorted(
            by_dir.items(), key=lambda x: -sum(len(v) for v in x[1].values())
        ):
            if dirs_shown >= max_files:
                break
            dir_matches = sum(len(v) for v in files.values())
            result.append(
                f"\n{dir_name}/ ({dir_matches} matches in {len(files)} files)"
            )

            # Show top 3 files in this directory
            for filepath, matches in sorted(
                files.items(), key=lambda x: -len(x[1])
            )[:3]:
                fname = filepath.rsplit("/", 1)[-1]
                if len(matches) > max_per_file:
                    result.append(f"  {fname}: ({len(matches)} matches)")
                    for m in matches[:max_per_file]:
                        display = (
                            m[len(filepath) + 1 :]
                            if m.startswith(filepath + ":")
                            else m
                        )
                        result.append(f"    {display}")
                    removed = len(matches) - max_per_file
                    result.append(f"    ... ({removed} more)")
                else:
                    for m in matches:
                        result.append(f"  {m}")

            remaining_files = len(files) - 3
            if remaining_files > 0:
                result.append(
                    f"  ... ({remaining_files} more files in this directory)"
                )

            dirs_shown += 1

        remaining_dirs = len(by_dir) - dirs_shown
        if remaining_dirs > 0:
            result.append(f"\n... ({remaining_dirs} more directories)")

        return result

    def _process_fd(self, output: str) -> str:
        """Compress fd/fdfind output: group by directory."""
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        if len(lines) < 20:
            return output

        by_dir = utils.group_paths_by_dir(lines)
        max_files = config.get("search_max_files")

        # Busiest directories first, capped: fd output is a haystack, and the
        # directories with the most hits are the ones worth showing.
        result = [f"{len(lines)} files found:"]
        dirs = sorted(by_dir.items(), key=lambda x: -len(x[1]))
        for dir_path, files in dirs[:max_files]:
            result.extend(utils.format_dir_group(dir_path, files))

        if len(dirs) > max_files:
            result.append(f"... ({len(dirs) - max_files} more directories)")

        return "\n".join(result)
