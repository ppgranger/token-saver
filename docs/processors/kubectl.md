---
title: Kubernetes
description: Handles kubectl and oc (OpenShift) commands. Supports global options (`-n`, `--namespace`, `--context`, `-A`, `--all-namespaces`, `--kubeconfig`).
permalink: /processors/kubectl/
parent: Processors
---

# Kubernetes Processor

**File:** `src/processors/kubectl.py` | **Priority:** 32 | **Name:** `kubectl`

Handles kubectl and oc (OpenShift) commands. Supports global options (`-n`, `--namespace`, `--context`, `-A`, `--all-namespaces`, `--kubeconfig`).

## Supported Commands

| Command | Strategy |
|---|---|
| `kubectl get pods` | In long listings, shows unhealthy pods first and summarizes groups of more than five ready or completed pods. |
| `kubectl get` (other resources) | Long tables omit AGE. Tables over 50 entries keep the first 40 rows and an omission count. |
| `kubectl describe` | Keeps key fields such as name, namespace, node, status, container states, conditions and warning events. |
| `kubectl logs`, `oc logs` | [Smart Logs](structured_log.md) handles JSON incidents, plain HTTP errors and trace tags. Other streams keep the first and last lines and error context. |
| `kubectl top` | Uses the same table sampling as `get` for long listings. |
| `kubectl apply` | Keeps result lines (created/configured/unchanged), errors, and warnings |
| `kubectl delete` | Keeps result lines (deleted), errors |
| `kubectl create` | Keeps result lines (created), errors |

## Timestamped text example

```bash
token-saver compress 'kubectl logs api' <<'LOG'
2026-03-01T04:05:01Z HTTP 502 trace_id=t1
2026-03-01T04:05:02Z HTTP 502 trace_id=t2
2026-03-01T04:05:03Z HTTP 502 trace_id=t3
2026-03-01T04:05:04Z HTTP 502 trace_id=t4
LOG
```

```text
4 log entries:
Errors (4):
  4x HTTP 502 2026-03-01T04:05:01Z..2026-03-01T04:05:04Z trace_id=t1 trace_id=t2 trace_id=t3 trace_id=t4
```

A plain `HTTP 502` can surface even without an `ERROR` label. With JSON logs,
a leading timestamp from `kubectl logs --timestamps` can supply a missing
event time.

## Configuration

These limits apply to the ordinary log sample.

| Parameter | Default | Description |
|---|---|---|
| `kubectl_keep_head` | 5 | Lines kept from start of logs |
| `kubectl_keep_tail` | 10 | Lines kept from end of logs |

## Multi-Container Ready Detection

Running pods count as ready when the two numbers in READY agree. For
example, `10/10` qualifies and `2/3` remains visible as an unhealthy pod.
