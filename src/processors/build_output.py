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

"""Summarize build-tool output, compiler failures, and package audits."""

import re

from src import diagnostics
from src.processors import base
from src.processors import diagnostic_blocks

# Case-sensitive on purpose: 'error'/'Error'/'ERROR' as literal tokens.
# IGNORECASE would fold this into the same trap CRITICAL_RE's global
# IGNORECASE has — matching 'Extracting', 'entry', '[emitted]' — which is
# exactly the noise this processor's whole job is to filter out.
_ERROR_RE = re.compile(r"\b(error|Error|ERROR)\b")
_ZERO_ERRORS_RE = re.compile(r"\b0 errors?\b")

# Build-tool failure vocabulary that never says the word "error": jest's
# block header is bare "FAIL", make prints "Failure 1", ninja/rollup have
# their own wording.  Feeds ``has_error`` below, which gates whether
# "Build succeeded." is allowed to be printed at all.  Deliberately narrow
# and case-sensitive for the same reason as ``_ERROR_RE``.
_BUILD_FAILURE_RE = re.compile(
    r"\bFAIL\b|\bFailure\b|\bfatal\b|ninja: build stopped|Rollup failed|"
    r"compiled with \d+ errors?|✗"
)


def _is_error_line(stripped: str) -> bool:
    """True if ``stripped`` (already .strip()-ed) reports a build failure."""
    if _ZERO_ERRORS_RE.search(stripped):
        return False
    return bool(
        _ERROR_RE.search(stripped) or _BUILD_FAILURE_RE.search(stripped)
    )


_TSC_LOCATION = re.compile(
    r"^(.+?)(?:\((\d+),(\d+)\):|:(\d+):(\d+) -) error (TS\d+): (.+)$"
)


def _tsc_snapshot(
    output: str, exit_code: int | None
) -> diagnostics.Snapshot | None:
    """Keep indented type chains, source excerpts and any compiler totals."""
    if exit_code not in (0, 1, 2, None):
        return None
    if not output.strip() and exit_code == 0:
        return diagnostics.Snapshot("tsc", "No diagnostics", ())
    lines = output.splitlines(keepends=True)
    blocks: list[diagnostic_blocks.Block] = []
    summary_index = None
    index = 0
    while index < len(lines):
        line = lines[index].rstrip("\r\n")
        total = re.match(r"^Found (\d+) errors?\b", line)
        if total:
            if summary_index is not None or len(blocks) != int(total[1]):
                return None
            summary_index = index
        location = _TSC_LOCATION.fullmatch(line)
        if not location:
            if re.search(r"\berror TS\d+:", line):
                return None
            index += 1
            continue
        if summary_index is not None or exit_code == 0:
            return None
        path, row, col, alt_row, alt_col, code, message = location.groups()
        identifier = f"{path}:{row or alt_row}:{col or alt_col}:{code}"
        stop = index + 1
        while stop < len(lines) and re.match(r"^(?:\s|\d+\s)", lines[stop]):
            stop += 1
        blocks.append(
            diagnostic_blocks.Block(index, stop, identifier, message[:100])
        )
        index = stop
    if not blocks:
        return None
    summary = f"{len(blocks)} TypeScript diagnostics"
    if summary_index is not None:
        summary = lines[summary_index].strip()
    return diagnostic_blocks.snapshot(
        "tsc", lines, blocks, summary=summary, summary_index=summary_index
    )


class BuildOutputProcessor(base.Processor):
    """Remove build progress while retaining errors and result summaries."""

    priority = 25
    handles_failure = True
    # The text-based checks above cover most failure shapes, but a build can
    # fail with neither "error" nor any word in _BUILD_FAILURE_RE — a bare
    # non-zero exit is the only signal.  wants_exit_code lets the engine pass
    # it through so this processor never prints "Build succeeded." on a run
    # that actually failed.
    wants_exit_code = True
    hook_patterns = [
        (
            r"^(npm\s+(run|install|build|ci|audit)|yarn\s+(run|install|build|"
            r"add|audit)|pnpm\s+(run|install|build|add|audit))\b"
        ),
        r"^(make|cmake|ant)\b",
        (
            r"^(tsc|webpack|vite(\s+build)?|esbuild|rollup|next\s+build|"
            r"nuxt\s+build)\b"
        ),
        (
            r"^(turbo\s+run|turbo\s+build|nx\s+(run|build)|bazel\s+build|sbt\b|"
            r"mix\s+compile)\b"
        ),
        r"^docker\s+(build|compose\s+build)\b",
        r"^bun\s+(install|build|run)\b",
        (
            r"^npx\s+(webpack|vite|esbuild|tsc|next\s+build|nuxt\s+build|"
            r"turbo\s+run)\b"
        ),
    ]

    @property
    def name(self) -> str:
        """The stable name used for processor routing and savings tracking."""
        return "build"

    def diagnostics(
        self, command: str, output: str, *, exit_code: int | None = None
    ) -> diagnostics.Snapshot | None:
        """Parse TypeScript errors with locations in plain text.

        Args:
            command: Direct tsc or npx tsc invocation.
            output: Complete sanitized compiler output.
            exit_code: Compiler status, including 2 for emitted diagnostics.

        Returns:
            Unambiguous diagnostics, or None for other builds or watch mode.
        """
        arguments = diagnostic_blocks.node_arguments(command, "tsc")
        if arguments is None or any(
            arg in ("--watch", "-w", "--build", "-b") for arg in arguments
        ):
            return None
        return _tsc_snapshot(output, exit_code)

    def can_handle(self, command: str) -> bool:
        # Exclude package listing commands (handled by PackageListProcessor)
        """Return whether this processor supports the supplied command.

        Args:
            command: Shell command text used for routing.

        Returns:
            Whether the command matches this processor's supported tools.
        """
        if re.search(
            r"\b(pip3?\s+(list|freeze)|npm\s+(ls|list)|conda\s+list)\b", command
        ):
            return False
        # Exclude Python install (handled by PythonInstallProcessor)
        if re.search(
            (
                r"\b(pip3?\s+install|poetry\s+(install|update|add)|"
                r"uv\s+(pip\s+install|sync))\b"
            ),
            command,
        ):
            return False
        # Exclude Maven/Gradle (handled by MavenGradleProcessor)
        if re.search(r"\b(mvn|mvnw|gradle|gradlew)\b", command):
            return False
        return bool(
            re.search(
                r"\b(npm\s+(run|install|ci|build|audit)|yarn\s+(run|install|"
                r"build|add|audit)|pnpm\s+(run|install|build|add|audit)|"
                r"make\b|cmake\b|ant\b|"
                r"tsc\b|webpack\b|vite(\s+build)?|esbuild\b|rollup\b|"
                r"next\s+build|nuxt\s+build|"
                r"docker\s+(build|compose\s+build)|"
                r"turbo\s+(run|build)|nx\s+(run|build)|bazel\s+build|sbt\b|"
                r"mix\s+compile|"
                r"bun\s+(install|build|run)|"
                r"npx\s+(webpack|vite|esbuild|tsc|next\s+build|nuxt\s+build|"
                r"turbo\s+run))\b",
                command,
            )
        )

    def process(
        self, command: str, output: str, *, exit_code: int | None = None
    ) -> str:
        """Compress captured output according to this processor's rules.

        Args:
            command: Original shell command used to select output handling.
            output: Captured command output before this transformation.
            exit_code: Process exit status, or None when unavailable. A known
                failure prevents a success summary based only on output text.

        Returns:
            Compressed text, or the input when no safe reduction is available.
        """
        if not output or not output.strip():
            return output

        # tsc --noEmit is a type-check (lint), not a build — group errors by
        # code
        if re.search(r"\btsc\b.*--noEmit", command):
            return self._process_tsc_typecheck(output)

        # Piped output may be partial — skip aggressive summarization to
        # avoid claiming "Build succeeded" when errors were piped away.
        if "|" in command:
            return output

        if re.search(r"\b(npm|yarn|pnpm)\s+audit\b", command):
            return self._process_audit(output)
        if re.search(r"\bdocker\s+(build|compose\s+build)\b", command):
            return self._process_docker_build(output)

        lines = output.splitlines()

        has_error = any(
            _is_error_line(line) and not self._is_progress_line(line.strip())
            for line in lines
        )

        # The text-based check above misses failure shapes with no
        # recognized vocabulary at all (e.g. a bare non-zero exit from a
        # custom Makefile target).  A known non-zero exit code is decisive:
        # never print "Build succeeded." over it.
        failed_by_exit_code = exit_code is not None and exit_code != 0

        if has_error or failed_by_exit_code:
            return self._extract_errors(
                lines, forced=failed_by_exit_code and not has_error
            )
        return self._summarize_success(lines)

    def _extract_errors(self, lines: list[str], forced: bool = False) -> str:
        """Extract error blocks or retain a known failure's final output.

        Args:
            lines: Build output split into lines without their line endings.
            forced: Whether a nonzero exit proves failure even when the output
                has no recognized error marker.

        Returns:
            Error blocks with context. If forced and no block is recognized,
            the final output lines with an explicit failure notice.
        """
        result = []
        in_error_block = False
        blank_count = 0

        for line in lines:
            stripped = line.strip()

            if self._is_progress_line(stripped):
                continue

            # Error start
            if _is_error_line(stripped):
                in_error_block = True
                blank_count = 0
                result.append(line)
                continue

            if in_error_block:
                if not stripped:
                    blank_count += 1
                    # For TypeScript/multi-file errors: tolerate single blank
                    # lines,
                    # end block only after 2+ consecutive blanks
                    if blank_count >= 2:
                        in_error_block = False
                    else:
                        result.append(line)
                    continue
                blank_count = 0
                # Context lines (stack trace, code pointers, etc.)
                if (
                    stripped.startswith(
                        ("at ", "-->", "  |", "   |", ">", "~~", "^^")
                    )
                    or re.match(r"^\d+\s*\|", stripped)
                    or re.match(r"^\s+\d+:\d+", stripped)
                ):
                    result.append(line)
                elif re.search(
                    r"\b(warning|Warning|note|Note|help|Help)\b", stripped
                ):
                    result.append(line)
                    in_error_block = False
                else:
                    result.append(line)
                continue

            # Keep summary lines
            if re.search(
                r"\d+\s+(errors?|warnings?|problems?)", stripped.lower()
            ):
                result.append(line)

        if not result:
            tail = "\n".join(lines[-30:])
            if forced:
                # No recognized error vocabulary anywhere — the exit code is
                # the only evidence of failure.  Say so explicitly rather
                # than silently falling back to the raw tail, which could
                # otherwise still read as an unremarkable, successful build.
                return (
                    f"[token-saver] command exited non-zero; no error markers "
                    f"recognized\n{tail}"
                )
            return tail
        return "\n".join(result)

    def _summarize_success(self, lines: list[str]) -> str:
        """Retain build result details and summarize routine progress."""
        result = []
        warning_count = 0
        warning_samples: list[str] = []
        output_lines = []

        for line in lines:
            stripped = line.strip()

            if self._is_progress_line(stripped):
                continue

            if re.search(r"\bwarn(ing)?\b", stripped, re.IGNORECASE):
                warning_count += 1
                if len(warning_samples) < 5:
                    warning_samples.append(stripped)
                continue

            # Keep meaningful output lines
            if any(
                kw in stripped.lower()
                for kw in [
                    "built",
                    "compiled",
                    "success",
                    "done",
                    "complete",
                    "finish",
                    "written",
                    "created",
                    "generated",
                    "output",
                    "bundle",
                    "size",
                    "gzip",
                    "chunk",
                    "cached",
                    "remote:",
                    "tasks",
                ]
            ):
                output_lines.append(stripped)

        summary = "Build succeeded."
        if warning_count > 0:
            summary += f" ({warning_count} warnings)"

        result.append(summary)
        if warning_samples:
            for sample in warning_samples:
                result.append(f"  {sample}")
        # Keep last few meaningful lines (often contain size/timing info)
        if output_lines:
            result.extend(output_lines[-3:])

        return "\n".join(result)

    def _process_docker_build(self, output: str) -> str:
        """Compress docker build output: keep steps, errors, final result."""
        lines = output.splitlines()
        result = []
        step_count = 0

        for line in lines:
            stripped = line.strip()

            # Keep step headers
            if re.match(r"^(Step \d+/\d+|#\d+\s|\[\d+/\d+\])", stripped):
                step_count += 1
                result.append(stripped)
                continue

            # Always keep errors
            if re.search(r"\b(error|Error|ERROR|failed|FAILED)\b", stripped):
                result.append(stripped)
                continue

            # Keep final image/tag info
            if re.search(
                r"(Successfully (built|tagged)|naming to |writing image|DONE)",
                stripped,
                re.IGNORECASE,
            ):
                result.append(stripped)
                continue

            # Skip noise: intermediate containers, sha256 hashes, RUN output
            # details
            if re.match(
                r"^(Running in |Removing intermediate| ---> |sha256:)", stripped
            ):
                continue
            if re.match(
                r"^(Sending build context|Downloading|Extracting|Pulling)",
                stripped,
            ):
                continue
            if re.search(r"\d+(\.\d+)?%", stripped):
                continue

        if not result:
            return "\n".join(lines[-10:])
        return "\n".join(result)

    def _process_audit(self, output: str) -> str:
        """Compress npm/yarn audit: group vulnerabilities by severity."""
        lines = output.splitlines()
        severities: dict[str, int] = {}
        packages: dict[str, list[str]] = {}  # severity -> package names
        summary_lines = []
        current_package = ""

        for line in lines:
            stripped = line.strip()

            # Severity detection
            sev_match = re.search(
                r"\b(critical|high|moderate|low)\b", stripped, re.IGNORECASE
            )

            # Package name in vulnerability blocks
            pkg_match = re.match(r"^(\S+)\s+[<>=]", stripped)
            if not pkg_match:
                pkg_match = re.match(r"^Package\s+(\S+)", stripped)

            if pkg_match:
                current_package = pkg_match.group(1)

            if sev_match:
                sev = sev_match.group(1).lower()
                severities[sev] = severities.get(sev, 0) + 1
                if current_package:
                    packages.setdefault(sev, [])
                    if current_package not in packages[sev]:
                        packages[sev].append(current_package)

            # Keep summary/total lines
            if re.search(
                r"\d+\s+(vulnerabilit|package)", stripped, re.IGNORECASE
            ):
                summary_lines.append(stripped)

            # Keep fix recommendation lines
            if re.search(
                r"(npm audit fix|run .* to fix|breaking change)",
                stripped,
                re.IGNORECASE,
            ):
                summary_lines.append(stripped)

        if not severities:
            # Could not parse -- fall through to generic
            return "\n".join(lines)

        result = []
        total = sum(severities.values())
        result.append(f"{total} vulnerabilities found:")
        for sev in ["critical", "high", "moderate", "low"]:
            if sev in severities:
                pkgs = packages.get(sev, [])
                pkg_str = f" ({', '.join(pkgs[:5])})" if pkgs else ""
                if len(pkgs) > 5:
                    pkg_str = f" ({', '.join(pkgs[:5])} +{len(pkgs) - 5} more)"
                result.append(f"  {sev}: {severities[sev]}{pkg_str}")

        # Deduplicate summary lines
        seen = set()
        for line in summary_lines:
            if line not in seen:
                result.append(line)
                seen.add(line)

        return "\n".join(result)

    def _process_tsc_typecheck(self, output: str) -> str:
        """Compress tsc --noEmit: group errors by TS error code."""
        lines = output.splitlines()
        by_code: dict[str, list[str]] = {}
        summary_line = ""

        for line in lines:
            stripped = line.strip()
            # TS error format: src/file.ts(10,5): error TS2322: message
            m = re.match(
                r"^(.+?)\(\d+,\d+\):\s+error\s+(TS\d+):\s+(.+)$", stripped
            )
            if not m:
                # Also match: src/file.ts:10:5 - error TS2322: message
                m = re.match(
                    r"^(.+?):\d+:\d+\s+-\s+error\s+(TS\d+):\s+(.+)$", stripped
                )
            if m:
                code = m.group(2)
                by_code.setdefault(code, []).append(stripped)
                continue
            # Summary line: Found N errors in M files.
            if re.match(r"^Found \d+ error", stripped):
                summary_line = stripped

        if not by_code:
            return output

        total = sum(len(v) for v in by_code.values())
        result = [f"{total} type errors across {len(by_code)} codes:"]
        for code, violations in sorted(
            by_code.items(), key=lambda x: -len(x[1])
        ):
            count = len(violations)
            if count > 3:
                result.append(f"  {code}: {count} occurrences")
                for v in violations[:2]:
                    result.append(f"    {v}")
                result.append(f"    ... ({count - 2} more)")
            else:
                for v in violations:
                    result.append(f"  {v}")

        if summary_line:
            result.append(summary_line)
        return "\n".join(result)

    def _is_progress_line(self, line: str) -> bool:
        """Return whether the line is routine build progress or decoration."""
        if not line:
            return False
        patterns = [
            (
                r"^\s*(Downloading|Installing|Fetching|Resolving|Unpacking|"
                r"Linking|Extracting)"
            ),
            r"^\s*added \d+ packages?",
            r"^\s*\d+ packages? are looking",
            r"^\s*(GET|fetch)\s+http",
            r"^\s*npm\s+(WARN|notice|warn)\b",
            r"^\s*\d+(\.\d+)?\s*%",
            r"^\s*(⠋|⠙|⠹|⠸|⠼|⠴|⠦|⠧|⠇|⠏|⣾|⣽|⣻|⢿|⡿|⣟|⣯|⣷)",
            r"^\s*\[\d+/\d+\]",  # [1/5] progress indicators
            r"^\s*(Compiling|Updating|Preparing)\s+\S+",  # cargo
            r"^\s*Already up to date",
            r"^\s*Using\s+(cached|version)\b",
            r"^\s*Collecting\s+\S+",  # pip
            r"^\s*━",  # pip progress bar
            # Yarn Berry v2+.
            r"^\s*\u27a4?\s*YN\d+:.*\b(Resolution|Fetch|Link)\s+step\b",
            # pnpm resolved/reused/downloaded statistics.
            r"^\s*Progress:\s+resolved\s+\d+",
            # pnpm content-addressable store.
            r"^\s*[Pp]ackages?\s+(are|is)\s+hard linked",
        ]
        return any(re.match(p, line) for p in patterns)
