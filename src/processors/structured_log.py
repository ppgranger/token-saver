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

"""Preserve incidents from JSON, JSON Lines and timestamped service logs."""

from __future__ import annotations

import collections
import dataclasses
import datetime
import json
import re
from typing import TYPE_CHECKING

from src import config
from src import delta_redaction
from src.processors import base
from src.processors import critical
from src.processors import generic
from src.processors import utils

if TYPE_CHECKING:
    from collections.abc import Callable

# CloudCliProcessor uses this same expression to leave log reads to us. Avoid
# matching a command whose filter or arguments happen to mention a log reader.
GCLOUD_READ = (
    r"gcloud\s+(?:(?:--(?:project|configuration|format|region)(?:=|\s+)\S+"
    r"|--quiet|alpha|beta)\s+)*(?:logging\s+read"
    r"|run\s+(?:(?:services|jobs)\s+)?logs\s+read)(?=\s|$)"
)
_COMMAND = re.compile(rf"^(?:(?:stern|kubetail)(?=\s|$)|{GCLOUD_READ})")
_LEVEL_KEYS = ("level", "severity", "log_level", "loglevel", "lvl", "log.level")
_MESSAGE_KEYS = ("msg", "message", "textPayload", "text", "log", "body")
_TIMESTAMP_KEYS = ("timestamp", "time", "ts", "@timestamp", "datetime", "date")
_STATUS_KEYS = (
    "status",
    "statusCode",
    "status_code",
    "http_status",
    "http.status_code",
    "http_status_code",
    "httpStatusCode",
    "httpStatus",
    "code",
)
_TRACE_KEYS = (
    "trace",
    "traceId",
    "trace_id",
    "trace.id",
    "logging.googleapis.com/trace",
    "spanId",
    "span_id",
    "requestId",
    "request_id",
    "traceparent",
)
_ERROR_LEVELS = {
    "error",
    "fatal",
    "critical",
    "panic",
    "err",
    "crit",
    "emerg",
    "emergency",
    "alert",
}
_STATUS_ERROR = re.compile(r"\b[45]\d\d\b")
_TEXT_ERROR = re.compile(r"\b(?:critical|emergency|alert)\b", re.IGNORECASE)
_TEXT_TRACE = re.compile(
    r"\b(?:trace(?:[._-]?id|parent)?|span[._-]?id|request[._-]?id)"
    r"\s*[:=]\s*[^\s,;]+",
    re.IGNORECASE,
)
_TEXT_TIME = re.compile(
    r"^\[?(\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?"
    r"(?:Z|[+-]\d\d:\d\d)?)\]?\s+"
)


def _period(times: list[str]) -> str:
    """Compare like timestamps, retaining unknown or mixed formats verbatim."""
    if len(times) == 1:
        return times[0]
    try:
        if all(re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", t) for t in times):
            first, last = min(times, key=float), max(times, key=float)
        else:
            dates = [
                datetime.datetime.fromisoformat(t.replace("Z", "+00:00"))
                for t in times
            ]
            first = times[dates.index(min(dates))]
            last = times[dates.index(max(dates))]
    except (ValueError, TypeError):
        return ", ".join(dict.fromkeys(times))
    return first if first == last else f"{first}..{last}"


@dataclasses.dataclass
class _Incident:
    """Count matching events in input order without losing trace identities."""

    count: int = 0
    times: list[str] = dataclasses.field(default_factory=list)
    traces: dict[str, None] = dataclasses.field(default_factory=dict)

    def add(self, timestamp: str, traces: list[str]) -> None:
        """Accumulate one occurrence, keeping distinct traces in order."""
        self.count += 1
        if timestamp:
            self.times.append(timestamp)
        for trace in traces:
            self.traces[trace] = None

    def render(self, signature: str) -> str:
        """Render the number of occurrences, observed range and trace IDs."""
        parts = [f"  {self.count}x", signature]
        if self.times:
            parts.append(_period(self.times))
        parts.extend(self.traces)
        return " ".join(parts)


def _mapping(value: object) -> dict:
    """Ignore non-object fields in loosely structured input."""
    return value if isinstance(value, dict) else {}


def _first(records: tuple[dict, ...], keys: tuple[str, ...]) -> str:
    """Pick the first available value, preserving non-string status codes."""
    for record in records:
        for key in keys:
            value = record.get(key)
            if value is not None and value != "":
                return str(value)
    return ""


def _event(
    record: dict,
    prefix: str,
) -> tuple[str, str, str, list[str]]:
    """Extract a level and optional incident signature from a single entry."""
    payload = _mapping(record.get("jsonPayload"))
    request = _mapping(record.get("httpRequest") or payload.get("httpRequest"))
    labels = _mapping(_mapping(record.get("resource")).get("labels"))
    fields = (record, payload, _mapping(record.get("labels")))
    level = _first(fields, _LEVEL_KEYS).strip().lower()
    message = _first(fields, _MESSAGE_KEYS)
    status = _first((request, *fields), _STATUS_KEYS)
    details = []
    for item in fields:
        for key in ("error", "exception", "stack", "stacktrace", "stack_trace"):
            if item.get(key):
                details.append(f"{key}={item[key]}")
    if not (
        level in _ERROR_LEVELS
        or details
        or critical.is_critical(message)
        or _STATUS_ERROR.search(status)
        or _STATUS_ERROR.search(message)
    ):
        return level or "unknown", "", "", []

    service = (
        _first(
            (*fields, labels), ("service", "service_name", "serviceName", "app")
        )
        or prefix
    )
    timestamp = _first(fields, _TIMESTAMP_KEYS)
    traces = []
    for item in (*fields, request, labels):
        for key in _TRACE_KEYS:
            if item.get(key):
                traces.append(f"{key}={item[key]}")
    traces.extend(_TEXT_TRACE.findall(message))
    signature = [f"[{(level or 'error').upper()}]"]
    if service:
        signature.append(f"service={service}")
    if status:
        signature.append(f"status={status}")
    code = _first(fields, ("code",))
    if code and code != status:
        signature.append(f"code={code}")
    for key in ("requestMethod", "requestUrl"):
        if request.get(key):
            signature.append(str(request[key]))
    if message:
        signature.append(_TEXT_TRACE.sub("", message).strip())
    signature.extend(details)
    if not (message or details or status):
        # An unknown error shape may hold its only evidence in other fields.
        signature.append(json.dumps(record, ensure_ascii=False))
    return level or "error", " ".join(signature).strip(), timestamp, traces


def _parse(output: str) -> tuple[list[tuple[dict, str]], list[str]]:
    """Separate JSON entries from unclassified lines, retaining mixed output."""
    records: list[tuple[dict, str]] = []
    plain = []
    if output.lstrip().startswith(("[", "{")):
        try:
            document = json.loads(output)
        except (ValueError, RecursionError):
            document = None
        if isinstance(document, dict):
            document = document.get("entries", [document])
        if isinstance(document, list):
            if all(isinstance(item, dict) for item in document):
                return [(item, "") for item in document], []
            return [], [output]

    for line in output.splitlines():
        # Stern commonly prefixes a JSON entry with its pod and container.
        prefix, brace, remainder = line.partition("{")
        if brace and len(prefix.split()) <= 2:
            try:
                entry = json.loads(brace + remainder)
            except (ValueError, RecursionError):
                entry = None
            if isinstance(entry, dict):
                stamp = _TEXT_TIME.match(prefix)
                if stamp:
                    entry.setdefault("timestamp", stamp[1])
                    prefix = prefix[stamp.end() :]
                records.append(
                    (entry, prefix.strip().removesuffix("|").strip())
                )
                continue
        if line.strip():
            plain.append(line)
    return records, plain


def _summarize(output: str, fallback: Callable[[str], str] | None) -> str:
    """Group recognized incidents and keep unknown mixed output verbatim."""
    # YAML separates related fields across lines. An ordinary head/tail
    # sample cannot safely retain every field belonging to a given request.
    if output.lstrip().startswith("---"):
        return output
    records, plain = _parse(output)
    counts: collections.Counter[str] = collections.Counter()
    groups: dict[str, _Incident] = collections.defaultdict(_Incident)
    extra = []
    for record, prefix in records:
        level, signature, timestamp, traces = _event(record, prefix)
        counts[level] += 1
        if signature:
            groups[signature].add(timestamp, traces)
        elif level == "unknown":
            extra.append(f"{prefix} {json.dumps(record, ensure_ascii=False)}")

    if fallback is not None and not groups:
        return fallback(output)
    if records:
        extra.extend(plain)
    else:
        for line in plain:
            stamp = _TEXT_TIME.match(line)
            body = line[stamp.end() :] if stamp else line
            if (
                critical.is_critical(body)
                or _STATUS_ERROR.search(body)
                or _TEXT_ERROR.search(body)
            ):
                signature = _TEXT_TRACE.sub("", body).strip()
                groups[signature].add(
                    stamp[1] if stamp else "", _TEXT_TRACE.findall(body)
                )
            elif not stamp or _TEXT_TRACE.search(body):
                extra.append(line)
        if not groups:
            if any(_TEXT_TRACE.search(line) for line in plain):
                return output
            return utils.compress_log_lines(
                output.splitlines(),
                keep_head=config.get("kubectl_keep_head"),
                keep_tail=config.get("kubectl_keep_tail"),
            )

    result = [f"{len(records) or len(plain)} log entries:"]
    for level, count in counts.most_common():
        result.append(f"  {level}: {count}")
    if groups:
        errors = sum(group.count for group in groups.values())
        result.append(f"Errors ({errors}):")
        for signature, group in groups.items():
            result.append(group.render(signature))
    result.extend(extra)
    return "\n".join(result)


def masks_credentials(output: str) -> bool:
    """Check for recognized credentials before a size or error fallback.

    Args:
        output: Original log stream, including any terminal formatting.

    Returns:
        Whether the sanitized log text differs beyond ANSI removal.
    """
    clean = generic.ANSI_RE.sub("", output)
    return delta_redaction.sanitize(clean) != clean


def summarize(
    output: str, *, fallback: Callable[[str], str] | None = None
) -> str:
    """Group incidents after masking recognized credentials.

    Args:
        output: The complete captured stream.
        fallback: Optional Docker or Kubernetes log formatter to retain for
            streams without identifiable JSON incidents. It only receives
            the masked stream.

    Returns:
        The shorter summary or the sanitized capture.
    """
    safe = delta_redaction.sanitize(generic.ANSI_RE.sub("", output))
    if not safe.strip():
        return safe
    try:
        summary = _summarize(safe, fallback)
    except RecursionError:
        # Nested JSON may exceed the serializer's recursion limit.
        return safe
    # A JSON string can introduce terminal controls or lone surrogates
    # even though its original spelling only contained ASCII escapes.
    summary = re.sub(
        r"[\x00-\x08\x0b-\x1f\x7f]",
        lambda match: repr(match[0])[1:-1],
        summary,
    )
    summary = summary.encode("utf-8", errors="backslashreplace").decode("utf-8")
    summary = delta_redaction.sanitize(summary)
    return summary if len(summary) < len(safe) else safe


class StructuredLogProcessor(base.Processor):
    """Group exact incident signatures, including service and HTTP status."""

    priority = 45
    handles_failure = True
    preserve_on_mismatch = True
    hook_patterns = [_COMMAND.pattern]

    @property
    def name(self) -> str:
        """The stable name used for processor routing and savings tracking."""
        return "structured_log"

    def can_handle(self, command: str) -> bool:
        """Recognize Stern, Kubetail and Google Cloud log reads."""
        return bool(_COMMAND.match(re.sub(r"^\s*(?:\S*/)?", "", command)))

    def redacted_secrets(self, command: str, output: str) -> bool:
        """Report whether recognized log credentials require a safe fallback."""
        return masks_credentials(output)

    def process(self, command: str, output: str) -> str:
        """Retain recognized error signatures, time ranges and trace IDs.

        Args:
            command: Label used only to select this processor.
            output: Captured logs, possibly interspersed with command errors.

        Returns:
            A summary or sanitized original when no shorter result is safe.
        """
        return summarize(output)
