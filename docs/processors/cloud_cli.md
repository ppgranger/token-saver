---
title: Cloud CLI
description: Sample AWS, Google Cloud and Azure command output and route recognized Google Cloud log reads to Smart Logs.
permalink: /processors/cloud_cli/
parent: Processors
---

# Cloud CLI Processor

**File:** `src/processors/cloud_cli.py` | **Priority:** 39 | **Name:** `cloud_cli`

The processor samples JSON, tables and text from `aws`, `gcloud` and `az`.

## Google Cloud log reads

[Smart Logs](structured_log.md) handles `gcloud logging read` and
`gcloud run [services|jobs] logs read`, including common global options such
as `--account user@example.invalid`, `--verbosity=info` and `--project demo`.
Other commands such as `gcloud logging sinks list` use the general sampler.

## Sampling limits

| Format | Strategy |
|---|---|
| JSON | Summarizes nested objects at depth 4 by default. Keys such as `status`, `error` and `name` allow extra depth. Strings longer than 200 characters are shortened. |
| JSON arrays | Keeps the first 3 elements and an omission count when an array has more than 5 items. |
| Tables | Keeps the header and the first 15 and last 5 data rows for tables over 20 rows. |
| Text and TSV | Keeps the first 20 and last 10 lines for streams over 30 lines. |

Fields inside omitted entries can disappear, including resource IDs and errors.
Add `--remember` to save a masked capture for [later inspection](../context.md).

## Example

A captured region list illustrates how array sampling works.

```bash
token-saver compress "aws ec2 describe-regions --query 'Regions[].RegionName'" <<'JSON'
["us-east-1", "us-east-2", "us-west-1", "us-west-2", "eu-west-1",
 "eu-west-2", "eu-west-3", "eu-central-1", "eu-north-1"]
JSON
```

```json
[
  "us-east-1",
  "us-east-2",
  "us-west-1",
  "... (6 more items)"
]
```
