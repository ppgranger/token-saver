---
title: Search
description: Find likely declarations and errors before sampled references in ripgrep, grep and ag output.
permalink: /processors/search/
parent: Processors
---

# Smart Search

The `search` processor (priority 35) handles `rg`, `grep`, `ag`, `fd` and
`fdfind`. It looks for declarations and diagnostics before sampling ordinary
references. For example, a definition after 40 calls remains visible with
its path and line number.

```bash
rg -n --no-heading login src | token-saver compress 'rg -n login src' --preserve 'def login'
```

A representative excerpt from a long search looks like this.

```text
41 matches across 1 file:
Definitions and diagnostics:
src/auth.py:121:def login(user):
Other hits:
src/auth.py: (40 matches)
  1:login(user)
  2:login(user)
  3:login(user)
  ... (37 more)
```

Recognition is line-based. Multiline or unfamiliar syntax can be missed.
Short results and explicit `--heading` or `--json` formats pass through after
masking. For more than 30 files of ordinary references, the processor groups
by directory and samples up to three files per directory. `fd` and `fdfind`
use directory grouping for path lists. Binary-match notices may be omitted.

| Parameter | Default | Scope |
|---|---|---|
| `search_max_per_file` | 3 | Sampled references per file |
| `search_max_files` | 15 | Files or directories in the sample |

Recognized declarations and critical lines are outside those quotas. Use
[Context Recall](../context.md) to retrieve omitted matches from a saved search.
