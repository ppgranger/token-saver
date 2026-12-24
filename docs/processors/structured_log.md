---
title: Structured Log
description: Group repeated service incidents from Cloud Run, Cloud Logging, Stern and Kubetail while keeping status codes, time ranges and traces.
permalink: /processors/structured_log/
parent: Processors
---

# Smart Logs

The `structured_log` processor (priority 45) recognizes `stern`, `kubetail`,
`gcloud logging read` and `gcloud run [services|jobs] logs read`. For Cloud
Logging, use JSON output to expose nested request and resource fields.
The Docker and Kubernetes processors also use Smart Logs for recognized
incidents in `docker logs`, `docker compose logs` and `kubectl logs`.

## Example

```bash
token-saver compress 'gcloud logging read --format=json' --preserve 502 --preserve t2 <<'LOG'
{"severity":"ERROR","service":"api","message":"upstream","httpRequest":{"status":502},"timestamp":"2026-03-01T04:05:00Z","trace":"t1"}
{"severity":"ERROR","service":"api","message":"upstream","httpRequest":{"status":502},"timestamp":"2026-03-01T04:05:11Z","trace":"t2"}
LOG
```

```text
2 log entries:
  error: 2
Errors (2):
  2x [ERROR] service=api status=502 upstream 2026-03-01T04:05:00Z..2026-03-01T04:05:11Z trace=t1 trace=t2
```

The processor accepts JSON arrays, JSON Lines and recognized timestamped
text. Matching incidents share a signature including available service,
severity, HTTP status, request details and message. A different service or
status starts another group. Counts refer to observed entries. The period
uses the earliest and latest comparable timestamps, and distinct trace,
span and request identifiers are kept for recognized incidents.

Ordinary events may be reduced to level counts. Unrecognized mixed lines
remain visible. Use JSON for structured fields, since free-form text can be
ambiguous. The plain log fallback uses `kubectl_keep_head` (5) and
`kubectl_keep_tail` (10). A summary that cannot safely reduce the capture
can leave the masked text intact.
