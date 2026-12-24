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
    r"gcloud\s+(?:(?:--(?:project|configuration|format|region|account|"
    r"verbosity|impersonate-service-account|billing-project|flags-file)"
    r"""(?:=|\s+)(?:'[^']*'|"[^"]*"|[^\s'"]+)"""
    r"|--quiet|--log-http|--no-user-output-enabled|alpha|beta)\s+)*"
    r"(?:logging\s+read"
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
_STATUS_ERROR = re.compile(r"^[45]\d\d\b")
_HTTP_ERROR = re.compile(
    r'\b(?:HTTP(?:/[\d.]+)?"?|(?:http[._ -]?)?status(?:[._ -]?code)?'
    r"|GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS)"
    r"(?:\s+|\s*[:=]\s*)[45]\d\d\b"
    r"|\b(?:502 Bad Gateway|503 Service Unavailable|"
    r"500 Internal Server Error)\b",
    re.IGNORECASE,
)
_TEXT_ERROR = re.compile(r"\b(?:critical|emergency|alert)\b", re.IGNORECASE)
_TEXT_TRACE = re.compile(
    r"(?<![\w.-])(?:trace(?:[._-]?id|parent)?|span[._-]?id|request[._-]?id)"
    r"""\s*[:=]\s*["']?([^\s,;"'\]}]+)["']?""",
    re.IGNORECASE,
)
_TEXT_TIME = re.compile(
    r"^\[?(\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?"
    r"(?:Z|[+-]\d\d:\d\d)?)\]?\s+"
)


def is_incident_line(line: str) -> bool:
    """Recognize plain incidents consistently during grouping and sampling.

    Args:
        line: A log message, formatted group or original diagnostic line.

    Returns:
        Whether it contains a failure, HTTP error or severe text marker.
    """
    return bool(
        critical.is_critical(line)
        or _HTTP_ERROR.search(line)
        or _TEXT_ERROR.search(line)
    )


def needs_full_context(output: str) -> bool:
    """Keep multiline tracebacks and YAML intact across grouping and budgets.

    Args:
        output: Masked text that might include a multi-line incident.

    Returns:
        Whether sampling could separate related frames, values or fields.
    """
    return output.lstrip().startswith("---") or (
        "Traceback (most recent call last):" in output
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


def _values(records: tuple[dict, ...], keys: tuple[str, ...]) -> list[str]:
    """Keep distinct aliases in order, including conflicting nested fields."""
    values: dict[str, None] = {}
    for record in records:
        for key in keys:
            value = record.get(key)
            if value is not None and value != "":
                values[str(value)] = None
    return list(values)


def _trace_fields(record: dict) -> list[tuple[str, str]]:
    """Collect named correlations from the event and its logging metadata."""
    payload = _mapping(record.get("jsonPayload"))
    fields = (
        record,
        payload,
        _mapping(record.get("labels")),
        _mapping(_mapping(record.get("resource")).get("labels")),
        _mapping(record.get("httpRequest")),
        _mapping(payload.get("httpRequest")),
    )
    traces = []
    for item in fields:
        for key in _TRACE_KEYS:
            value = item.get(key)
            if value is not None and value != "":
                traces.append((key, str(value)))
    return traces


def _event(
    record: dict,
    prefix: str,
) -> tuple[str, str, str, list[str]]:
    """Extract a level and optional incident signature from a single entry."""
    payload = _mapping(record.get("jsonPayload"))
    requests = (
        _mapping(record.get("httpRequest")),
        _mapping(payload.get("httpRequest")),
    )
    labels = _mapping(_mapping(record.get("resource")).get("labels"))
    fields = (record, payload, _mapping(record.get("labels")))
    levels = [v.strip().lower() for v in _values(fields, _LEVEL_KEYS)]
    level = next((v for v in levels if v in _ERROR_LEVELS), "")
    if not level and levels:
        level = levels[0]
    message = " | ".join(_values(fields, _MESSAGE_KEYS))
    statuses = _values((*requests, *fields), _STATUS_KEYS)
    codes = _values(fields, ("code", "errorCode", "error_code"))
    # A generic status such as "ok" must never hide statusCode=502.
    status = next((s for s in statuses if _STATUS_ERROR.match(s)), "")
    if not status and statuses:
        status = statuses[0]
    details = []
    for key in (
        "error",
        "exception",
        "stack",
        "stacktrace",
        "stack_trace",
        "stackTrace",
    ):
        for item in fields:
            if item.get(key):
                details.append(f"{key}={item[key]}")
    if not (
        level in _ERROR_LEVELS
        or details
        or critical.is_critical(message)
        or _STATUS_ERROR.match(status)
        or any(critical.is_critical(value) for value in statuses)
        or _HTTP_ERROR.search(message)
        or _TEXT_ERROR.search(message)
        or any(critical.is_critical(code) for code in codes)
    ):
        return level or "unknown", "", "", []

    services = _values(
        (*fields, labels), ("service", "service_name", "serviceName", "app")
    )
    service = ",".join(services) or prefix
    times = _values(fields, _TIMESTAMP_KEYS)
    timestamp = times[0] if times else ""
    traces = [f"{key}={value}" for key, value in _trace_fields(record)]
    traces.extend(match[0] for match in _TEXT_TRACE.finditer(message))
    signature = [f"[{(level or 'error').upper()}]"]
    if service:
        signature.append(f"service={service}")
    if status:
        signature.append(f"status={status}")
    for other in statuses:
        if other != status and other not in codes:
            signature.append(f"status={other}")
    for code in codes:
        if code != status:
            signature.append(f"code={code}")
    signature.extend(_values(requests, ("requestMethod", "requestUrl")))
    if message:
        signature.append(_TEXT_TRACE.sub("", message).strip())
    signature.extend(details)
    if not (message or details or status):
        # An unknown error shape may hold its only evidence in other fields.
        signature.append(json.dumps(record, ensure_ascii=False))
    return level or "error", " ".join(signature).strip(), timestamp, traces


def _decode(text: str) -> object:
    """Decode a possible JSON entry without rejecting neighboring text."""
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def _matches_trace(value: str, trace: str) -> bool:
    """Compare exact IDs, including the ID in a Cloud Trace resource name."""
    if value == trace:
        return True
    resource = re.fullmatch(r"projects/[^/]+/traces/([^/]+)", value)
    return bool(resource and resource[1] == trace)


def _matching_record(record: dict, trace: str) -> bool:
    """Match only named correlation fields or explicit tags in log messages."""
    for _, value in _trace_fields(record):
        if _matches_trace(value, trace):
            return True
    fields = (
        record,
        _mapping(record.get("jsonPayload")),
        _mapping(record.get("labels")),
    )
    for message in _values(fields, _MESSAGE_KEYS):
        if any(
            _matches_trace(m[1], trace) for m in _TEXT_TRACE.finditer(message)
        ):
            return True
    return False


def select_trace(text: str, trace: str) -> str:
    """Filter captured logs by an exact named trace, span or request ID.

    Args:
        text: Captured JSON array, JSON Lines, prefixed entries or plain logs.
        trace: Case-sensitive identifier. A Cloud Trace resource accepts its
            complete name or the final identifier after the traces segment.

    Returns:
        A filtered JSON array for array inputs or entries envelopes. Other
        inputs retain matching lines with their original prefixes and endings.
        Recognized credentials are masked before filtering. An empty string
        indicates no matching entry.
    """
    if not trace:
        return ""
    safe = mask_log(text)
    document = _decode(safe)
    if isinstance(document, dict):
        if _matching_record(document, trace):
            return safe
        document = document.get("entries")
    if isinstance(document, list):
        selected = [
            item
            for item in document
            if isinstance(item, dict) and _matching_record(item, trace)
        ]
        if not selected:
            return ""
        try:
            return delta_redaction.sanitize(json.dumps(selected))
        except RecursionError:
            return ""
    lines = []
    for line in safe.splitlines(keepends=True):
        prefix, brace, remainder = line.partition("{")
        entry = _decode(brace + remainder) if brace else None
        if isinstance(entry, dict):
            if _matching_record(entry, trace):
                lines.append(line)
                continue
            line_tags = prefix
        else:
            line_tags = line
        if any(
            _matches_trace(m[1], trace) for m in _TEXT_TRACE.finditer(line_tags)
        ):
            lines.append(line)
    return "".join(lines)


def _parse(output: str) -> tuple[list[tuple[dict, str]], list[str]]:
    """Separate JSON entries from unclassified lines, retaining mixed output."""
    records: list[tuple[dict, str]] = []
    plain = []
    if output.lstrip().startswith(("[", "{")):
        document = _decode(output)
        if isinstance(document, dict):
            if set(document) == {"entries"}:
                document = document["entries"]
            else:
                return [(document, "")], []
        if isinstance(document, list):
            if all(isinstance(item, dict) for item in document):
                return [(item, "") for item in document], []
            return [], [output]

    for line in output.splitlines():
        # Stern commonly prefixes a JSON entry with its pod and container.
        prefix, brace, remainder = line.partition("{")
        if (
            brace
            and len(prefix.split()) <= 2
            and not is_incident_line(prefix)
            and not _TEXT_TRACE.search(prefix)
        ):
            entry = _decode(brace + remainder)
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
    if needs_full_context(output):
        return output
    records, plain = _parse(output)
    counts: collections.Counter[str] = collections.Counter()
    groups: dict[str, _Incident] = collections.defaultdict(_Incident)
    extra = []
    for record, prefix in records:
        if "entries" in record:
            # An envelope may have a failure and trace of its own.
            return output
        level, signature, timestamp, traces = _event(record, prefix)
        counts[level] += 1
        if signature:
            groups[signature].add(timestamp, traces)
        elif level == "unknown":
            extra.append(f"{prefix} {json.dumps(record, ensure_ascii=False)}")

    if (
        fallback is not None
        and not groups
        and not any(
            _HTTP_ERROR.search(line)
            or _TEXT_ERROR.search(line)
            or _TEXT_TRACE.search(line)
            for line in plain
        )
    ):
        return fallback(output)
    if records:
        extra.extend(plain)
    else:
        for line in plain:
            stamp = _TEXT_TIME.match(line)
            body = line[stamp.end() :] if stamp else line
            if is_incident_line(body):
                signature = _TEXT_TRACE.sub("", body).strip()
                groups[signature].add(
                    stamp[1] if stamp else "",
                    [m[0] for m in _TEXT_TRACE.finditer(body)],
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


def mask_log(output: str) -> str:
    """Mask recognized credentials after removing terminal formatting.

    Args:
        output: Log stream before record parsing or truncation.

    Returns:
        The complete stream with recognized credentials masked.
    """
    return delta_redaction.sanitize(generic.ANSI_RE.sub("", output))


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
    safe = mask_log(output)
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

    def mask_fallback(self, output: str) -> str:
        """Retain complete masked logs when a threshold prevents grouping."""
        return mask_log(output)

    def process(self, command: str, output: str) -> str:
        """Retain recognized error signatures, time ranges and trace IDs.

        Args:
            command: Label used only to select this processor.
            output: Captured logs, possibly interspersed with command errors.

        Returns:
            A summary or sanitized original when no shorter result is safe.
        """
        return summarize(output)
