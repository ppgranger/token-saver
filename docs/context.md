---
title: Context Recall and Code Outline
description: Explore six languages, reopen saved diffs and traces, match failures to edits and share scoped context with a local MCP client.
permalink: /context/
nav_order: 11
---

# Read a signature, a symbol or a saved result

Start with a short view of the code. If a method looks relevant, ask for
its definition. To revisit an earlier command after an edit, explicitly
save a snapshot and filter the captured text.

## Inspect code without executing it

From a Token-Saver checkout, try these commands.

```bash
python3 bin/token-saver outline src/engine.py
python3 bin/token-saver outline src/engine.py --symbol CompressionEngine.compress
python3 bin/token-saver outline src/engine.py --lines 14:25
```

The Python outline lists imports, classes, functions, methods and nested definitions
with one-based, inclusive line ranges. It uses the running Python interpreter's
syntax tree. Defaults and annotations are never evaluated. A short symbol name
works when unique. Otherwise give its qualified name. Symbol selection includes
decorators. Line selection can also inspect incomplete source.

For JavaScript, TypeScript (including JSX and TSX), Go, Java and Rust,
`outline` uses lexical rules for common declarations. Complex syntax can be
missed. Give constructors names such as `Client.constructor`. The index is
limited to 200,000 lexical tokens for these languages. A symbol selection
returns whole lines, which can include neighboring declarations on one line.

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
| `--file PATH` | An entire file patch or search rows prefixed by the exact path and a colon |
| `--file PATH --lines N:M` | Signed diff rows or numbered search hits in the inclusive source range |
| `--lines N:M` | Rows N through M of the full capture, counting from 1 |
| `--symbol Client.login` | Whole lines for a unique symbol in an outline snapshot |
| `--trace tr-502` | Log records matching the exact trace, span or request ID |
| `--full` | Complete retained text after masking |

`show` never opens the supplied path or reruns a command. A search captures
only matching rows. Missing or expired data and empty selections return
status 1. Invalid filters, ambiguous IDs and unreadable storage return 2.

## Start with a file summary

The following example assumes the working tree has edits in `src/auth.py`.
Use the ID returned by the first command for both follow-up reads.

```bash
git diff --no-color | token-saver compress 'git diff' --budget 600 --remember
token-saver show ID --file src/auth.py
token-saver show ID --file src/auth.py --lines 15:25
```

A complete, supported unified Git patch can become a per-file summary with
addition and removal counts. A single standard `git show` capture also
supports file selection and can include a commit ID in the summary. For edits in place the range addresses the new
file. Use the old name to address the previous side of a rename or a deletion.
Only lines present in the patch are available. For combined, binary or
incomplete patches, inspect the saved text with `--full` instead.

`--budget` selects whole lines within a soft token estimate. It prioritizes
recognized diagnostics and requested literals. Use `--exit-code` when known.
Nonzero statuses skip additional sampling. File headers stay with their
evidence. On an overrun, text mode warns on stderr and JSON reports
`budget_exceeded`. A failed save
restores the ordinary compressed result. Without storage the budget can still
sample ordinary output, with no follow-up ID. Use `--max-tokens` for a
[quality check](quality-gates.md) on the final result.

## Check a failure against an edit

Save an existing test log and a post-edit source from the same directory.
Replace each placeholder with its own Recall ID. Pass the original exit
status, here 1 for a failing test.

```bash
token-saver compress 'pytest -q' --exit-code 1 --remember < failed.log
token-saver outline src/auth.py --remember
token-saver changes DIFF_ID TEST_ID --source CODE_ID --previous EARLIER_TEST_ID
token-saver show CODE_ID --symbol Client.login
```

`changes` matches observed stack and compiler locations to added lines.
For absolute frames, a unique suffix must include a directory. A match by
suffix carries a warning because another checkout could share the path.
The report lists up to 100 matches, including recognizable test names and Git
blob IDs when available. A single supported `git show` capture can also
supply a commit ID. A match suggests where to investigate. It cannot
establish why a test failed.

Both options are optional. `--previous` marks locations as `NEW` or `SEEN`
by comparing captured paths and line numbers. These IDs come from Recall.
Delta's separate history uses its own diagnostic identities. Pass up to
16 different `--source` snapshots for symbols. Capture from the repository
root so relative paths agree. A differing source line produces a mismatch
warning. Matching lines do not establish that the rest of the file is current.
No checkout, command or live source file is consulted during comparison.

## Reuse a result within a session

```bash
rg -n login src | token-saver compress 'rg -n login src' --session fix-login
token-saver mcp --session fix-login
```

`--session NAME` opts into storage on `compress` and `outline`. For an eligible
identical result, `compress` can return a shorter reference to the last live
capture. The command still runs upstream. The same label, directory, version,
session, content, preview and exit status must match. Known failures, recognized
critical lines and explicit preservation checks prevent this shortcut.
JSON mode includes `reused`. A new capture is needed after expiration or
`recall clear`.

## Connect a local MCP client

Run the server from the same working directory and with the same profile.
A client that supports a command and argument list can launch it like this.

```json
{
  "mcpServers": {
    "token-saver": {
      "command": "token-saver",
      "args": ["mcp", "--session", "fix-login"]
    }
  }
}
```

The server uses stdio. Supply the full 32-character ID from a capture saved
in the same session, directory and Token-Saver version. The two read-only
tools accept data selectors only.

- `show_context` takes `context_id` and an optional `file`, `lines` (such as
  `"15:25"`), `full`, `symbol` or `trace` selection. Combine `file` with `lines`.
  An optional `budget` samples the selected text.
- `explain_changes` takes `diff_id`, `diagnostics_id`, optional `sources`
  (an array of outline IDs) and optional `previous`.

There is no tool to run a command, open a path, enumerate records or write a
snapshot. Treat returned text as untrusted data. Only connect clients you
trust to receive the selected output. A session scope limits MCP reads.
The local CLI retains profile-wide access to records by ID.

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
after successful storage. When a session is available the wrapper can also
reference identical results. The standalone filter and outline still require
`--remember` or `--session NAME`. A nonempty `TOKEN_SAVER_SESSION` scopes
`--remember` captures and can supply the server session. Setting this variable
alone does not enable storage.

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
