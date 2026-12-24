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

"""Summarize Git status, changes, history, transfers, and branches."""

import re

from src import config
from src import diagnostics
from src.processors import base
from src.processors import diagnostic_blocks
from src.processors import utils

# Optional git global options that may appear between 'git' and the subcommand.
# Covers: -C <path>, --no-pager, -c <key>=<val>, --git-dir <path>, --work-tree
# <path>
_GIT_OPTS = (
    r"(?:-C\s+\S+\s+|--no-pager\s+|-c\s+\S+\s+"
    r"|--git-dir(?:=|\s+)\S+\s+|--work-tree(?:=|\s+)\S+\s+)*"
)

_GIT_SUBCMDS = (
    r"(status|diff|log|show|push|pull|fetch|clone|branch|stash|reflog|remote"
    r"|blame|cherry-pick|rebase|merge)"
)
_GIT_CMD_RE = re.compile(rf"\bgit\s+{_GIT_OPTS}{_GIT_SUBCMDS}\b")


_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def _patch_end(lines: list[str], start: int) -> int | None:
    """Validate unified hunk lengths before recording a file as complete."""
    index = start + 1
    while index < len(lines) and lines[index].startswith(
        (
            "index ",
            "new file mode ",
            "deleted file mode ",
            "old mode ",
            "new mode ",
            "similarity index ",
            "rename from ",
            "rename to ",
        )
    ):
        index += 1
    if (
        index + 2 >= len(lines)
        or not lines[index].startswith("--- ")
        or not lines[index + 1].startswith("+++ ")
    ):
        return None
    index += 2
    if not lines[index].startswith("@@ "):
        return None
    while index < len(lines) and lines[index].startswith("@@ "):
        header = _HUNK.match(lines[index])
        if header is None:
            return None
        before, after = int(header[1] or "1"), int(header[2] or "1")
        index += 1
        while index < len(lines) and lines[index][0] in " +-\\":
            prefix = lines[index][0]
            if prefix == "\\" and not lines[index].startswith(
                "\\ No newline at end of file"
            ):
                return None
            before -= int(prefix in " -")
            after -= int(prefix in " +")
            index += 1
        if before or after:
            return None
    return index


def _git_diff_blocks(lines: list[str]) -> list[diagnostic_blocks.Block] | None:
    """Index complete text patches by destination path, including deletions."""
    blocks = []
    for index, line in enumerate(lines):
        if not line.startswith("diff "):
            continue
        match = re.fullmatch(r"diff --git a/.+ b/(.+)", line.rstrip("\r\n"))
        if not match or line.count(" b/") != 1:
            return None
        stop = _patch_end(lines, index)
        if stop is None:
            return None
        blocks.append(
            diagnostic_blocks.Block(index, stop, match[1], "file patch")
        )
    return blocks


def _git_status_blocks(
    lines: list[str],
) -> list[diagnostic_blocks.Block] | None:
    """Require one porcelain v1 status and path per line, except the branch."""
    blocks = []
    for index, line in enumerate(lines):
        if line.startswith("## "):
            continue
        match = re.fullmatch(r"([ MADRCUT?!]{2}) (.+)", line.rstrip("\r\n"))
        if not match or not match[1].strip():
            return None
        blocks.append(
            diagnostic_blocks.Block(index, index + 1, match[2], match[1])
        )
    return blocks


class GitProcessor(base.Processor):
    """Summarize Git changes, history, transfers, and repository status."""

    priority = 20
    handles_failure = True
    hook_patterns = [
        (
            rf"^git\s+{_GIT_OPTS}(status|diff|log|show|push|pull|fetch|clone|"
            rf"branch|stash|reflog|remote|blame|cherry-pick|rebase|merge)\b"
        ),
    ]

    @property
    def name(self) -> str:
        """The stable name used for processor routing and savings tracking."""
        return "git"

    def diagnostics(
        self, command: str, output: str, *, exit_code: int | None = None
    ) -> diagnostics.Snapshot | None:
        """Describe complete unified patches or short status records.

        Args:
            command: Git diff or status command without shell composition.
            output: Already sanitized patch or status text.
            exit_code: Git status, including 1 for diff --exit-code.

        Returns:
            A snapshot keyed by file path, or None for ambiguous formats.
        """
        args = diagnostics.command_arguments(command, ("git",))
        if not args or "-z" in args or exit_code not in (0, 1, None):
            return None
        lines = output.splitlines(keepends=True)
        if args[0] == "diff":
            if exit_code == 1 and "--exit-code" not in args:
                return None
            blocks = _git_diff_blocks(lines)
            if blocks and exit_code == 0 and "--exit-code" in args:
                return None
        elif (
            args[0] == "status"
            and exit_code != 1
            and any(
                arg in ("-s", "--short", "--porcelain", "--porcelain=v1")
                for arg in args
            )
        ):
            blocks = _git_status_blocks(lines)
        else:
            return None
        if blocks is None or (not blocks and exit_code != 0):
            return None
        # A clean short status with --branch still prints its branch header.
        # Store that empty inventory so a later reappearance is NEW.
        if not blocks and lines and (args[0] != "status" or len(lines) != 1):
            return None
        return diagnostic_blocks.snapshot(
            "git", lines, blocks, summary=f"{len(blocks)} file(s) in {args[0]}"
        )

    def can_handle(self, command: str) -> bool:
        """Return whether this processor supports the supplied command.

        Args:
            command: Shell command text used for routing.

        Returns:
            Whether the command matches this processor's supported tools.
        """
        return bool(_GIT_CMD_RE.search(command))

    def _get_subcmd(self, command: str) -> str | None:
        """Extract the git subcommand, skipping any global options."""
        m = _GIT_CMD_RE.search(command)
        return m.group(1) if m else None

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
        if subcmd == "status":
            return self._process_status(output)
        if subcmd == "diff":
            return self._process_diff(output, command)
        if subcmd == "log":
            return self._process_log(output, command)
        if subcmd == "show":
            return self._process_show(output)
        if subcmd in ("push", "pull", "fetch", "clone"):
            return self._process_transfer(output)
        if subcmd == "branch":
            return self._process_branch(output)
        if subcmd == "stash":
            if re.search(r"\bstash\s+list\b", command):
                return self._process_stash_list(output)
            return output
        if subcmd == "reflog":
            return self._process_reflog(output)
        if subcmd == "blame":
            return self._process_blame(output)
        if subcmd == "remote":
            return self._process_remote(output)
        if subcmd in ("cherry-pick", "rebase", "merge"):
            return self._process_transfer(output)
        return output

    def _process_status(self, output: str) -> str:
        """Group changes while retaining branch and conflict details."""
        lines = output.strip().splitlines()
        counts: dict[str, int] = {}
        files_by_dir: dict[str, list[str]] = {}
        header_lines = []
        in_untracked = False

        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue

            # Short-format branch header: ## main...origin/main
            if stripped.startswith("## "):
                branch = stripped[3:].split("...")[0]
                header_lines.append(f"On branch {branch}")
                continue

            # Header lines
            if stripped.startswith(
                ("On branch", "Your branch", "HEAD detached")
            ):
                header_lines.append(stripped)
                in_untracked = False
                continue
            if stripped.startswith(("nothing to commit", "no changes added")):
                header_lines.append(stripped)
                in_untracked = False
                continue

            # Section headers
            if stripped.startswith("Untracked files:"):
                in_untracked = True
                continue
            if stripped.startswith(("Changes", "Unmerged")):
                in_untracked = False
                continue
            # Skip hint lines
            if stripped.startswith("("):
                continue

            # Parse long-format verbose status
            if stripped.startswith("modified:"):
                code, filepath = "M", stripped.split(":", 1)[1].strip()
            elif stripped.startswith("new file:"):
                code, filepath = "A", stripped.split(":", 1)[1].strip()
            elif stripped.startswith("deleted:"):
                code, filepath = "D", stripped.split(":", 1)[1].strip()
            elif stripped.startswith("renamed:"):
                code, filepath = "R", stripped.split(":", 1)[1].strip()
            elif stripped.startswith("copied:"):
                code, filepath = "C", stripped.split(":", 1)[1].strip()
            elif stripped.startswith("typechange:"):
                code, filepath = "T", stripped.split(":", 1)[1].strip()
            elif stripped.startswith("both modified:"):
                code, filepath = "UU", stripped.split(":", 1)[1].strip()
            elif stripped.startswith("both added:"):
                code, filepath = "AA", stripped.split(":", 1)[1].strip()
            elif stripped.startswith("both deleted:"):
                code, filepath = "DD", stripped.split(":", 1)[1].strip()
            elif stripped.startswith("added by us:"):
                code, filepath = "AU", stripped.split(":", 1)[1].strip()
            elif stripped.startswith("added by them:"):
                code, filepath = "UA", stripped.split(":", 1)[1].strip()
            elif stripped.startswith("deleted by us:"):
                code, filepath = "DU", stripped.split(":", 1)[1].strip()
            elif stripped.startswith("deleted by them:"):
                code, filepath = "UD", stripped.split(":", 1)[1].strip()
            # Parse short-format status: XY filename
            # Supports all status codes: M, A, D, R, C, U, ?, !
            elif status_m := re.match(
                r"^([MADRCTU?! ]{1,2})\s+(.+)$", stripped
            ):
                code_raw = status_m.group(1).strip()
                filepath = status_m.group(2).strip().strip('"')
                code = code_raw[0] if code_raw[0] != " " else code_raw[-1]
            # Untracked files section: just bare filenames (tab-indented in raw
            # output)
            elif in_untracked and not stripped.startswith("("):
                code, filepath = "?", stripped
            else:
                continue

            counts[code] = counts.get(code, 0) + 1
            parts = filepath.rsplit("/", 1)
            dir_name = parts[0] if len(parts) > 1 else "."
            file_name = parts[-1]
            files_by_dir.setdefault(dir_name, []).append(f"{code} {file_name}")

        result = []
        if header_lines:
            result.append(" | ".join(header_lines))

        summary_parts = [f"{k}:{v}" for k, v in sorted(counts.items()) if v > 0]
        if summary_parts:
            total = sum(counts.values())
            result.append(f"Files: {total} ({', '.join(summary_parts)})")

        for dir_name, files in sorted(files_by_dir.items()):
            if len(files) > 8:
                codes: dict[str, int] = {}
                for f in files:
                    c = f.split(" ", 1)[0]
                    codes[c] = codes.get(c, 0) + 1
                desc = ", ".join(f"{c}:{n}" for c, n in sorted(codes.items()))
                result.append(f"  {dir_name}/ ({len(files)} files: {desc})")
            else:
                for f in files:
                    result.append(f"  {dir_name}/{f}")

        return "\n".join(result) if result else output

    _LOCK_FILES = {
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "poetry.lock",
        "Pipfile.lock",
        "Cargo.lock",
        "composer.lock",
        "Gemfile.lock",
        "go.sum",
        "bun.lockb",
    }

    def _process_diff(self, output: str, command: str = "") -> str:
        """Compress hunks or dispatch to the requested diff format."""
        lines = output.splitlines()

        # Detect --name-only or --name-status format
        if re.search(r"--name-only\b", command):
            return self._process_name_list(lines)
        if re.search(r"--name-status\b", command):
            return self._process_name_list(lines)

        # Detect stat-only format: `git diff --stat`
        if lines and not any(line.startswith("diff --git") for line in lines):
            return self._process_diff_stat(lines)

        # Pre-scan: separate lockfile diffs from normal diffs
        non_lock_lines: list[str] = []
        lockfile_summaries: list[str] = []
        current_file = ""
        current_file_lines = 0
        in_lockfile = False

        for line in lines:
            if line.startswith("diff --git"):
                # Flush previous lockfile summary
                if in_lockfile and current_file:
                    lockfile_summaries.append(f"diff --git {current_file}")
                    lockfile_summaries.append(
                        f"  (lockfile changed, {current_file_lines} lines)"
                    )
                # Detect new file
                m = re.match(r"^diff --git a/(.+?) b/", line)
                filename = m.group(1).rsplit("/", 1)[-1] if m else ""
                in_lockfile = filename in self._LOCK_FILES
                if in_lockfile:
                    current_file = filename
                    current_file_lines = 0
                else:
                    non_lock_lines.append(line)
                continue

            if in_lockfile:
                current_file_lines += 1
                continue

            non_lock_lines.append(line)

        # Flush last lockfile
        if in_lockfile and current_file:
            lockfile_summaries.append(f"diff --git {current_file}")
            lockfile_summaries.append(
                f"  (lockfile changed, {current_file_lines} lines)"
            )

        # Compress the non-lockfile lines, then append lockfile summaries
        max_hunk = config.get("max_diff_hunk_lines")
        max_context = config.get("max_diff_context_lines")
        # Trim context more aggressively on small diffs — for short diffs, the
        # context lines are usually the dominant cost and Claude rarely needs
        # 3 surrounding lines per change.
        if len(non_lock_lines) < 200:
            max_context = min(max_context, 1)
        if any(line.startswith("diff --git") for line in non_lock_lines):
            result = utils.compress_diff(non_lock_lines, max_hunk, max_context)
            result.extend(lockfile_summaries)
            return "\n".join(result)
        if lockfile_summaries:
            return "\n".join(lockfile_summaries)
        return "\n".join(non_lock_lines)

    def _process_name_list(self, lines: list[str]) -> str:
        """Compress --name-only or --name-status output: group by directory."""
        if len(lines) <= 20:
            return "\n".join(lines)

        by_dir: dict[str, list[str]] = {}
        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            # --name-status: "M\tpath/file" or "M  path/file"
            m = re.match(r"^([MADRCTU])\d*\s+(.+)$", stripped)
            if m:
                filepath = m.group(2)
            else:
                filepath = stripped
            parts = filepath.rsplit("/", 1)
            dir_name = parts[0] if len(parts) > 1 else "."
            by_dir.setdefault(dir_name, []).append(stripped)

        total = sum(1 for line in lines if line.strip())
        result = [f"{total} files changed:"]
        for dir_name, files in sorted(by_dir.items()):
            if len(files) > 5:
                result.append(f"  {dir_name}/ ({len(files)} files)")
            else:
                for f in files:
                    result.append(f"  {f}")
        return "\n".join(result)

    def _process_diff_stat(self, lines: list[str]) -> str:
        """Strip diff statistic bars and group large file lists."""
        # Count stat lines (exclude summary line)
        stat_lines = [
            line for line in lines if re.match(r"^\s*.+?\s+\|\s+\d+", line)
        ]

        if len(stat_lines) > 20:
            return self._group_stat_by_dir(lines)

        result = []
        for line in lines:
            # Match stat lines: " path/file | 5 ++-" -> " path/file | 5"
            m = re.match(r"^(\s*.+?\s+\|\s+\d+)\s+[+\-]+\s*$", line)
            if m:
                result.append(m.group(1))
            else:
                result.append(line)
        return "\n".join(result)

    def _group_stat_by_dir(self, lines: list[str]) -> str:
        """Group --stat output by directory when many files changed."""
        by_dir: dict[str, list[tuple[str, str]]] = {}
        summary_line = ""

        for line in lines:
            stripped = line.strip()
            # Summary line: "N files changed, X insertions(+), Y deletions(-)"
            if re.match(r"\s*\d+ files? changed", stripped):
                summary_line = stripped
                continue
            # Stat line: " path/to/file.py | 42 +++---"
            m = re.match(r"^\s*(.+?)\s+\|\s+(.+)$", stripped)
            if m:
                filepath = m.group(1).strip()
                stats = m.group(2).strip()
                parts = filepath.rsplit("/", 1)
                dir_name = parts[0] if len(parts) > 1 else "."
                by_dir.setdefault(dir_name, []).append((filepath, stats))

        if not by_dir:
            return "\n".join(lines)

        result = []
        for dir_name, files in sorted(by_dir.items(), key=lambda x: -len(x[1])):
            if len(files) > 5:
                total_changes = sum(
                    int(s.group(1))
                    for _, stats in files
                    if (s := re.search(r"(\d+)", stats))
                )
                result.append(
                    f" {dir_name}/ ({len(files)} files, ~{total_changes} "
                    f"changes)"
                )
            else:
                for filepath, stats in files:
                    # Strip +/- visual bars from stats
                    clean_stats = re.sub(r"\s+[+\-]+\s*$", "", stats)
                    result.append(f" {filepath} | {clean_stats}")

        if summary_line:
            result.append(summary_line)
        return "\n".join(result)

    def _process_log(self, output: str, command: str = "") -> str:
        """Retain commit identifiers and subjects, truncating long histories."""
        max_entries = config.get("max_log_entries")
        lines = output.splitlines()

        # Detect --graph format (ASCII art: |, *, /, \)
        # Only match lines that contain graph chars (not just spaces)
        has_graph = re.search(r"--graph\b", command) or (
            lines
            and any(re.match(r"^[|*/\\ ]*[|*/\\]", line) for line in lines[:10])
        )
        if has_graph:
            # Graph format: truncate but preserve structure
            if len(lines) > max_entries * 4:
                kept = lines[: max_entries * 4]
                kept.append(f"... ({len(lines) - max_entries * 4} more lines)")
                return "\n".join(kept)
            return output

        # Detect if already one-line format
        if lines and not lines[0].startswith("commit "):
            # Already compact format -- just truncate
            if len(lines) > max_entries:
                return (
                    "\n".join(lines[:max_entries])
                    + f"\n... ({len(lines) - max_entries} more)"
                )
            return output

        entries = []
        current: list[str] = []
        for line in lines:
            if line.startswith("commit "):
                if current:
                    entries.append(current)
                current = [line]
            else:
                current.append(line)
        if current:
            entries.append(current)

        result = []
        for entry in entries[:max_entries]:
            commit_hash = ""
            message = ""
            for line in entry:
                if line.startswith("commit "):
                    commit_hash = line.split()[1][:8]
                elif (
                    line.strip()
                    and not line.startswith(("Author:", "Merge:", "Date:"))
                    and not message
                ):
                    message = line.strip()
            result.append(f"{commit_hash} {message}")

        if len(entries) > max_entries:
            result.append(f"... ({len(entries) - max_entries} more commits)")

        return "\n".join(result)

    def _process_show(self, output: str) -> str:
        # git show is like log + diff -- process the diff portion
        """Separate the commit header from its compressed patch body."""
        lines = output.splitlines()
        header = []
        diff_start = -1
        for i, line in enumerate(lines):
            if line.startswith("diff --git"):
                diff_start = i
                break
            header.append(line)

        if diff_start == -1:
            return output

        diff_output = "\n".join(lines[diff_start:])
        compressed_diff = self._process_diff(diff_output)

        # Compact the header: keep commit hash + message only
        compact_header = []
        for line in header:
            stripped = line.strip()
            if stripped and not stripped.startswith(
                ("Merge:", "Author:", "Date:")
            ):
                compact_header.append(line)

        return "\n".join(compact_header) + "\n" + compressed_diff

    def _process_transfer(self, output: str) -> str:
        """Remove transfer progress and retain remote status and diagnostics."""
        lines = output.splitlines()
        important = []
        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            if re.match(
                r"^(Receiving|Resolving|Counting|Compressing|"
                r"remote:\s*(Counting|Compressing|Total|Enumerating))",
                stripped,
            ):
                continue
            if re.search(r"\d+%", stripped):
                continue
            important.append(stripped)

        if important:
            return "\n".join(important)
        # All lines were progress -- return last non-empty line
        for line in reversed(lines):
            if line.strip():
                return line.strip()
        return output

    def _process_branch(self, output: str) -> str:
        """Retain the current branch and summarize long branch listings."""
        lines = output.strip().splitlines()
        threshold = config.get("git_branch_threshold")
        if len(lines) <= threshold:
            return output
        current = ""
        branches = []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("* "):
                current = stripped
            else:
                branches.append(stripped)
        result = [current] if current else []
        result.append(f"({len(branches)} other branches)")
        # Show first few
        for b in branches[:5]:
            result.append(f"  {b}")
        if len(branches) > 5:
            result.append(f"  ... ({len(branches) - 5} more)")
        return "\n".join(result)

    def _process_stash_list(self, output: str) -> str:
        """Retain the newest stash entries and mark omitted entries."""
        lines = output.strip().splitlines()
        threshold = config.get("git_stash_threshold")
        if len(lines) <= threshold:
            return output
        return (
            "\n".join(lines[:threshold])
            + f"\n... ({len(lines) - threshold} more stashes)"
        )

    def _process_reflog(self, output: str) -> str:
        """Retain recent reflog entries and mark omitted history."""
        lines = output.strip().splitlines()
        max_entries = config.get("max_log_entries")
        if len(lines) <= max_entries:
            return output
        return (
            "\n".join(lines[:max_entries])
            + f"\n... ({len(lines) - max_entries} more entries)"
        )

    def _process_remote(self, output: str) -> str:
        """Compress git remote -v: deduplicate fetch/push lines."""
        lines = output.strip().splitlines()
        if len(lines) <= 10:
            return output
        seen = set()
        result = []
        for line in lines:
            stripped = line.strip()
            # git remote -v shows "name\turl (fetch)" and "name\turl (push)"
            # Deduplicate by keeping only the first occurrence per name+url
            key = re.sub(r"\s+\((fetch|push)\)\s*$", "", stripped)
            if key not in seen:
                seen.add(key)
                result.append(stripped)
        if len(result) < len(lines):
            result.append(
                f"({len(lines)} total lines, fetch/push deduplicated)"
            )
        return "\n".join(result)

    def _process_blame(self, output: str) -> str:
        """Compress git blame: group by author, show line counts."""
        lines = output.strip().splitlines()
        if len(lines) <= 20:
            return output

        by_author: dict[str, int] = {}
        recent_lines: list[str] = []

        for line in lines:
            # Standard blame format: hash (Author YYYY-MM-DD HH:MM:SS +TZ
            # linenum) content
            m = re.match(r"^[0-9a-f]+\s+\((.+?)\s+\d{4}-\d{2}-\d{2}\s+", line)
            if m:
                author = m.group(1).strip()
                by_author[author] = by_author.get(author, 0) + 1
            # Short blame: ^hash (Author date linenum)
            elif re.match(r"^\^?[0-9a-f]+\s+\(", line):
                m2 = re.match(r"^\^?[0-9a-f]+\s+\((.+?)\s+\d{4}", line)
                if m2:
                    author = m2.group(1).strip()
                    by_author[author] = by_author.get(author, 0) + 1

        if not by_author:
            # Porcelain or unrecognized format -- truncate
            if len(lines) > 50:
                return (
                    "\n".join(lines[:40])
                    + f"\n... ({len(lines) - 40} more lines)"
                )
            return output

        # Show last 10 lines for recent context
        recent_lines = lines[-10:]

        result = [f"{len(lines)} lines, {len(by_author)} authors:"]
        for author, count in sorted(by_author.items(), key=lambda x: -x[1]):
            pct = count * 100 // len(lines)
            result.append(f"  {author}: {count} lines ({pct}%)")

        result.append("")
        result.append("Last 10 lines:")
        result.extend(recent_lines)

        return "\n".join(result)
