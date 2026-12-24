---
title: Structured Log
description: Group repeated service incidents from Cloud Run, Cloud Logging, Stern and Kubetail while keeping status codes, time ranges and traces.
permalink: /processors/structured_log/
parent: Processors
---

# Smart Logs

The `structured_log` processor (priority 45) recognizes `stern`, `kubetail`,
`gcloud logging read` and `gcloud run [services|jobs] logs read`. Common
global options such as `--account`, `--project` and `--verbosity` may precede
the Google Cloud command. Use JSON output for nested request and service
fields. [Docker](docker.md) and [Kubernetes](kubectl.md) also use Smart Logs
for recognized incidents in their `logs` commands.

## Example

```bash
token-saver compress 'gcloud --verbosity=info logging read --format=json' \
  --remember --preserve 502 --preserve t2 <<'LOG'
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

The example saves a masked local capture with [Context Recall](../context.md).
Replace `ID` with the Context ID printed on stderr to read the second entry.

```bash
token-saver show ID --trace t2
```

`--trace` matches an exact, case-sensitive trace, span or request ID in a
recognized field or text tag. For `projects/demo/traces/t2`, either the full
name or `t2` works. The filter returns matching records from JSON arrays or
`entries` lists and matching lines from JSON Lines or text, including service
prefixes. Untagged continuation lines need a wider view such as `--full`.

## How incidents are grouped

For JSON events, the signature includes available service, severity, status,
request details and messages. A nested error or `statusCode: 502` can surface
even when an outer field says `INFO` or `ok`. Matching incidents share a count,
the earliest and latest comparable timestamps, and distinct correlation IDs.

Text logs can also group repeated messages such as `HTTP 502 trace_id=t2`.
A count such as `processed 500 items` alone does not indicate an HTTP error.
Ordinary JSON events may become level counts. For plain logs without recognized
incidents or trace tags, the default sample keeps 5 initial and 10 final lines
(`kubectl_keep_head` and `kubectl_keep_tail`) plus error context. A capture
that cannot be shortened safely may remain intact after masking.

A recognized Python traceback keeps the masked stream intact, including
timestamped frames and source lines. Small `--budget` values can be exceeded
to keep this evidence or an incident group. Check `budget_exceeded` in JSON.
