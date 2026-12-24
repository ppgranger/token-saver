---
title: Context Recall and Code Outline
description: Inspect Python symbols without running a file, save masked command output locally and recover selected lines with Token-Saver.
permalink: /context/
nav_order: 11
---

# Read a signature, a symbol or a saved result

Start with a short view of the code. If a method looks relevant, ask for
its definition. To revisit an earlier command after an edit, explicitly
save a snapshot and filter the captured text.

## Inspect Python without executing it

From a Token-Saver checkout, try these commands.

```bash
python3 bin/token-saver outline src/engine.py
python3 bin/token-saver outline src/engine.py --symbol CompressionEngine.compress
python3 bin/token-saver outline src/engine.py --lines 14:25
```

The outline lists imports, classes, functions, methods and nested definitions
with one-based, inclusive line ranges. It uses the running Python interpreter's
syntax tree. Defaults and annotations are never evaluated. A short symbol name
works when unique. Otherwise give its qualified name. Symbol selection includes
decorators. Line selection can also inspect incomplete source.

The file must be regular UTF-8 text within the smaller of `max_output_bytes`
and 1 MiB. A signature affected by masking can be abbreviated to `(***)`.
Ordinary source reads are unchanged. Add `--remember` to keep a masked
snapshot of both the preview and source before editing.

## Save a search and revisit the omitted lines

```bash
rg -n --no-heading 'compress' src | token-saver compress 'rg -n compress src' --remember
```

The filter never executes the quoted label. Text mode prints a Context ID on
stderr, leaving stdout usable in a pipeline. With `--format json` the ID is
in `context_id`. Use the actual ID in place of `ID` below. A unique prefix
of at least five lowercase hexadecimal characters also works.

```bash
token-saver show ID
token-saver show ID --file src/engine.py
token-saver show ID --file src/engine.py --lines 120:180
token-saver show ID --lines 1:10
token-saver show ID --full
token-saver recall clear
```

| Selection | What you get |
|---|---|
| No option | Saved preview |
| `--file PATH` | Rows starting with the exact displayed path followed by a colon |
| `--file PATH --lines N:M` | Captured `path:line:...` matches in the inclusive source range |
| `--lines N:M` | Rows N through M of the full capture, counting from 1 |
| `--full` | Complete retained text after masking |

`show` never opens the supplied path or reruns a command. A search captures
only matching rows. Missing or expired data and empty selections return
status 1. Invalid filters, ambiguous IDs and unreadable storage return 2.

## Choose what to retain

Both automatic capture and [Delta](delta.md) are disabled by default.
Passing `--remember` requests one local capture. To retain shortened
single-command results automatically in the shell wrapper, set the following
in your global configuration or use `TOKEN_SAVER_RECALL_ENABLED=true`.

```json
{
  "recall_enabled": true,
  "recall_retention_hours": 24,
  "recall_max_runs": 100
}
```

Project configuration cannot enable capture or change these limits.
Automatic capture skips dry runs, chains, pipes, truncated input and results
with processor-specific redaction. The wrapper appends a Context ID only
after successful storage. The standalone filter and outline require
`--remember` even when automatic wrapper capture is enabled.

Recall stores the masked preview and capture in `recall/snapshots.sqlite3`
under the data directory or `TOKEN_SAVER_DB_DIR`. The combined serialized
record must fit in 1 MiB. Storage failure leaves the output usable. JSON mode
reports `context_id: null` when a requested capture cannot be retained.

Records expire on access after 24 hours by default, with a separate cap of
100 snapshots. Allowed limits are 1–168 hours and 1–1,000 records. IDs identify
records within this user profile across projects. Masking recognizes common
credential formats but may miss sensitive content. Keep storage off for
sensitive workloads. Clearing removes Recall records independently of Delta
and cannot erase backups or filesystem snapshots.
