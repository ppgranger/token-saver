---
title: Docker
description: Handles Docker CLI and Docker Compose output. Supports global options (`--context`, `-H`, `--host`).
permalink: /processors/docker/
parent: Processors
---

# Docker Processor

**File:** `src/processors/docker.py` | **Priority:** 31 | **Name:** `docker`

Handles Docker CLI and Docker Compose output. Supports global options (`--context`, `-H`, `--host`).

## Supported Commands

| Command | Strategy |
|---|---|
| `docker ps` | Drops CONTAINER ID and COMMAND columns. Groups by status (Running/Stopped). Collapses > 10 stopped containers. Detects Exited, Created, and Dead statuses |
| `docker images` | Filters out dangling `<none>` images (shows count). Drops IMAGE ID column |
| `docker logs` | [Smart Logs](structured_log.md) groups JSON incidents and handles plain HTTP errors and trace tags. Other streams use the Docker log sample. |
| `docker pull/push` | Strips layer-by-layer progress, keeps digest and final status |
| `docker inspect` | Parses JSON, extracts key fields (Id, Name, State, Config, NetworkSettings). Shows State details, Config image/cmd/env, network ports and IPs. Falls back to structure summary for unrecognized keys |
| `docker stats` | Keeps only the last block from streaming output (header + data rows). Static `--no-stream` output passes through |
| `docker compose up` | Keeps Created/Started/Running/Error lines, network/volume creation. Strips progress percentages and log output |
| `docker compose down` | Keeps Stopped/Removed lines and network/volume removal |
| `docker compose build` | Normally handled by the Build Output processor. |
| `docker compose ps` | Same as `docker ps` |
| `docker compose logs` | Recognizes service prefixes on JSON entries. The fallback groups prefixed output by service and samples recent lines and errors. |
| `docker run`, `docker exec` and Compose equivalents | Use the Docker log sample without Smart Logs incident grouping. |

## Compose log example

```bash
token-saver compress 'docker compose logs web' <<'LOG'
web-1  | {"level":"error","message":"HTTP 502","trace_id":"t1"}
web-1  | {"level":"error","message":"HTTP 502","trace_id":"t2"}
web-1  | {"level":"error","message":"HTTP 502","trace_id":"t3"}
LOG
```

```text
3 log entries:
  error: 3
Errors (3):
  3x [ERROR] service=web-1 HTTP 502 trace_id=t1 trace_id=t2 trace_id=t3
```

The service prefix supplies a missing service name. Incidents with a different
service or status form a separate group. In plain text, `HTTP 502` and named
trace IDs can survive even in the middle of a long stream.

## Configuration

These limits apply to the ordinary log sample.

| Parameter | Default | Description |
|---|---|---|
| `docker_log_keep_head` | 5 | Lines kept from start of logs |
| `docker_log_keep_tail` | 10 | Lines kept from end of logs |

## Note

`docker build` and `docker compose build` output is handled by the **Build Output Processor** (priority 25), which processes it before Docker (priority 31).
