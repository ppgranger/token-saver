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

"""Preservation contracts for searches and service incident reports."""

import json

import pytest

from src import config
from src import engine
from src.processors import cloud_cli
from src.processors import search
from src.processors import structured_log


@pytest.fixture
def compressor(tmp_path, monkeypatch):
    settings = dict(config._DEFAULTS, user_processors_dir=str(tmp_path))
    monkeypatch.setattr(config, "_config", settings)
    return engine.CompressionEngine()


@pytest.mark.parametrize("command", ["rg -n auth", "grep -rn auth .", "rg fd"])
@pytest.mark.parametrize("files", [1, 25, 50])
def test_declarations_have_locations_and_precede_references(
    compressor, command, files
):
    uses = []
    for index in range(files):
        for line in range(25):
            uses.append(f"dir{index}/a.py:{line}:result = auth(data)")
    declarations = [
        "dir0/a.py:57:    async def auth(self, data):",
        "dir0/a.py:79:class Auth:",
        "src/my dir/auth.ts:30:9:export const auth = (x) => x;",
        r"C:\src\auth.js:77:  async auth(input) {",
        "bin/login:88:func (s Server) auth() {",
        "src/écran.py:def auth_client():",
    ]
    error = "grep: private/secret: Permission denied"
    raw = "\n".join([*uses, *declarations, error])
    result, name, changed = compressor.compress(command, raw)
    assert changed
    assert name == "search"
    assert len(result) < len(raw)
    for declaration in declarations:
        assert result.count(declaration) == 1
        assert result.index(declaration) < result.index("result = auth(data)")
    assert error in result
    assert f"{len(raw.splitlines())} matches" in result


def test_smart_search_single_file_and_color(compressor):
    hits = [f"{i}:invoke(target)" for i in range(50)]
    hits.append("51:\x1b[31mdef target\x1b[0m():")
    result, _, _ = compressor.compress("rg -n target file.py", "\n".join(hits))
    assert "51:def target():" in result
    assert "more matches" in result


@pytest.mark.parametrize(
    "definition",
    [
        "src/auth.ts:88:  async foo<T>(data: T): Promise<T> {",
        "src/auth.ts:88:  public async foo(",
        "src/auth.ts:88:export const foo = async (x: string): Promise<X> => {",
        "src/auth.ts:88:  foo(data: User): Promise<Result> {",
        "src/auth.ts:88:  foo(data: User): Promise<Result>;",
        "bin/auth:def foo():",
    ],
)
def test_search_keeps_typescript_and_extensionless_definitions(
    compressor, definition
):
    refs = [f"src/auth.ts:{i}:  foo(data)" for i in range(50)]
    refs.extend(["bin/auth:foo(data)"] * 50)
    raw = "\n".join([*refs, definition])
    result, _, changed = compressor.compress("rg foo", raw)
    assert changed
    assert result.index(definition) < result.index("foo(data)")


def test_search_ratio_gate_keeps_definition_in_the_middle(compressor):
    config._config["min_compression_ratio"] = 0.9
    # Leave enough definitions for a generic pass to beat the size gate and
    # lose the central hit by grouping near-identical lines.
    hits = [f"file.py:{i}:def f{i}():" for i in range(300)]
    hits.insert(100, "file.py:100:pass")
    raw = "\n".join(hits)
    result, _, _ = compressor.compress("rg f file.py", raw)
    assert "file.py:155:def f155():" in result


def test_search_short_input_and_heading_mode_are_not_sampled():
    processor = search.SearchProcessor()
    for raw in ("", "one.py:1:def main():", "no matches\n"):
        assert processor.process("grep main", raw) == raw
    raw = "code.py\n" + "1:main()\n" * 50 + "51:def main():"
    assert processor.process("rg --heading main", raw) == raw


def _entry(i, *, service="api", status=502, message="Échec du proxy"):
    return {
        "timestamp": f"2026-03-01T04:05:{i:02}Z",
        "severity": "ERROR" if status >= 500 else "INFO",
        "trace": f"projects/test/traces/trace-{i:02}",
        "resource": {"labels": {"service_name": service}},
        "httpRequest": {"status": status, "requestMethod": "GET"},
        "jsonPayload": {"message": message},
    }


@pytest.mark.parametrize(
    "command",
    [
        "gcloud logging read 'resource.type=cloud_run_revision' --format=json",
        "gcloud beta run services logs read api",
        "gcloud run jobs logs read svc",
        "gcloud --project=my-project run logs read svc",
        "gcloud --project demo alpha logging read",
        "gcloud --account user@example.invalid logging read",
        "gcloud --verbosity=info logging read",
        "stern svc --output raw",
        "kubetail svc",
    ],
)
def test_group_by_service_status_and_message_without_losing_traces(
    compressor, command
):
    records = [_entry(i) for i in reversed(range(12))]
    records.append(_entry(12, service="web"))
    records.append(_entry(13, status=504))
    records.append(_entry(14, message="separate incident"))
    records.append(_entry(15, status=200, message="OK"))
    raw = json.dumps(records, indent=2)
    result, name, changed = compressor.compress(command, raw, exit_code=0)
    assert changed
    assert name == "structured_log"
    assert "Errors (15)" in result
    assert "12x [ERROR] service=api status=502 GET Échec du proxy" in result
    assert "2026-03-01T04:05:00Z..2026-03-01T04:05:11Z" in result
    assert "1x [ERROR] service=web status=502" in result
    assert "1x [ERROR] service=api status=504" in result
    assert "separate incident" in result
    for i in range(15):
        assert f"projects/test/traces/trace-{i:02}" in result
    assert len(result) < len(raw)


def test_log_reader_routing_is_scoped_to_the_command():
    cloud = cloud_cli.CloudCliProcessor()
    logs = structured_log.StructuredLogProcessor()
    for command in (
        "gcloud run services describe demo",
        "gcloud logging sinks list",
        "gcloud projects list --filter='logging read'",
        "aws s3 ls",
        "az vm list",
    ):
        assert cloud.can_handle(command)
        assert not logs.can_handle(command)
    for command in (
        "echo stern",
        "cat kubetail.log",
        "rg 'gcloud logging read'",
    ):
        assert not logs.can_handle(command)
        assert not cloud.can_handle(command)


def test_smart_logs_preserve_mixed_output_and_each_error_beyond_ten(compressor):
    lines = ['{"level":"info","message":"ok"}'] * 25
    lines.append("ERROR collecting logs: denied")
    lines.append('{"incomplete":')
    for i in range(15):
        event = {
            "level": "error",
            "message": "x" * 210 + f"distinct-{i:02}",
            "code": 502,
            "trace_id": f"id-{i:02}",
            "metadata": "repeated " * 25,
        }
        lines.append("pod api " + json.dumps(event))
    raw = "\n".join(lines)
    result, name, changed = compressor.compress("stern api", raw, exit_code=1)
    assert changed
    assert name == "structured_log"
    assert "ERROR collecting logs: denied" in result
    assert '{"incomplete":' in result
    assert "Errors (15)" in result
    assert "service=pod api status=502" in result
    for i in range(15):
        assert f"distinct-{i:02}" in result
        assert f"trace_id=id-{i:02}" in result


def test_http_status_is_actionable_without_an_error_level(compressor):
    raw = "\n".join(
        [
            '{"severity":"INFO","textPayload":"ok"}\n' * 40,
            '{"httpRequest":{"status":502},"traceId":"trace-502"}',
            '{"severity":"INFO","message":"HTTP 404","request_id":"r1"}',
        ]
    )
    result, _, changed = compressor.compress("gcloud logging read", raw)
    assert changed
    for field in ("status=502", "trace-502", "HTTP 404", "r1"):
        assert field in result


def test_aliases_and_nested_fields_cannot_hide_incidents(compressor):
    records = [{"severity": "INFO", "message": "routine check"}] * 30
    records.extend(
        [
            {
                "severity": "INFO",
                "message": "outer message",
                "jsonPayload": {
                    "level": "ERROR",
                    "message": "database unavailable",
                    "trace_id": "tr-599",
                },
            },
            {
                "level": "info",
                "message": "request completed",
                "status": "ok",
                "statusCode": 502,
                "trace": "tr-502",
            },
            {
                "httpRequest": {"status": 200, "requestMethod": "GET"},
                "jsonPayload": {
                    "httpRequest": {"status": 504, "requestUrl": "/health"}
                },
                "trace": "tr-504",
            },
            {
                "severity": "ERROR",
                "message": "operation aborted",
                "status": "bad",
                "statusCode": 502,
                "errorCode": "ECONNRESET",
                "jsonPayload": {
                    "message": "disk capacity exceeded",
                    "stackTrace": "src/auth.py:172",
                },
            },
        ]
    )
    raw = "\n".join(map(json.dumps, records))
    result, _, changed = compressor.compress("gcloud logging read", raw)
    assert changed
    assert "Errors (4)" in result
    assert "[ERROR] outer message | database unavailable" in result
    assert "tr-599" in result
    assert "status=502 status=ok request completed trace=tr-502" in result
    assert "status=504 status=200 GET /health trace=tr-504" in result
    assert "status=502 status=bad code=ECONNRESET" in result
    assert "operation aborted | disk capacity exceeded" in result
    assert "stackTrace=src/auth.py:172" in result


def test_entries_envelope_and_diagnostic_prefix_retain_failures(compressor):
    raw = json.dumps(
        {
            "severity": "ERROR",
            "message": "credentials rejected",
            "trace": "unique-trace",
            "entries": [{"level": "INFO", "message": "child"}] * 50,
        }
    )
    result, _, _ = compressor.compress("gcloud logging read", raw)
    assert result == raw
    warnings = [
        'ERROR: {"severity":"INFO","message":"cannot fetch more"}',
        'HTTP 502 {"severity":"INFO","message":"upstream unavailable"}',
        'trace_id=tr-555 {"severity":"INFO","message":"retry pending"}',
    ]
    mixed = '{"level":"info","message":"routine check"}\n' * 40
    mixed += "\n".join(warnings)
    result, _, changed = compressor.compress("stern api", mixed)
    assert changed
    for warning in warnings:
        assert warning in result


@pytest.mark.parametrize("as_json", [True, False])
def test_counts_and_durations_are_not_http_statuses(compressor, as_json):
    line = "processed 500 items in 400 ms"
    if as_json:
        line = json.dumps({"level": "info", "message": line})
    else:
        line = "2026-03-20T14:00:00Z INFO " + line
    result, _, _ = compressor.compress("stern api", (line + "\n") * 60)
    assert "Errors (" not in result


@pytest.mark.parametrize(
    "command",
    ["docker logs api", "docker compose logs api", "kubectl logs api"],
)
def test_plain_container_incident_survives_head_tail_sampling(
    compressor, command
):
    raw = (
        "2026-03-20T14:00:00Z INFO request accepted\n" * 28
        + "2026-03-20T14:30:01Z HTTP 502 trace_id=unique-trace\n"
        + "2026-03-20T14:59:59Z INFO request accepted\n" * 32
    )
    result, _, changed = compressor.compress(command, raw)
    assert changed
    assert "HTTP 502" in result
    assert "trace_id=unique-trace" in result
    assert "2026-03-20T14:30:01Z" in result


def test_plain_cloud_run_logs_keep_trace_ids_and_time_range(compressor):
    raw = "\n".join(
        f"2026-03-01 09:00:{i:02} ERROR service=gw HTTP 502 trace_id=tr-{i}"
        for i in range(30)
    )
    result, _, changed = compressor.compress(
        "gcloud run services logs read", raw
    )
    assert changed
    assert "30x ERROR service=gw HTTP 502" in result
    assert "09:00:00..2026-03-01 09:00:29" in result
    assert "trace_id=tr-17" in result


@pytest.mark.parametrize(
    ("command", "raw"),
    [
        ("stern service", '{"level":"error","token":"fake-demo-key"}'),
        ("rg -n API_KEY", 'src/mod.py:37:API_KEY="fake-demo-key"'),
        ("gcloud logging read", "HTTP 502 Authorization: Bearer fake-demo-key"),
    ],
)
def test_ratio_gate_does_not_restore_masked_input(compressor, command, raw):
    config._config["min_compression_ratio"] = 1.0
    result, _, changed = compressor.compress(command, raw)
    assert changed
    assert compressor.last_event["redacted"]
    assert "fake-demo-key" not in result
    assert "***" in result


def test_color_sequences_cannot_hide_assignments(compressor):
    raw = 'src/secret.py:2:\x1b[31mAPI_KEY\x1b[0m="fake-demo-key"'
    result, _, _ = compressor.compress("rg KEY", raw)
    assert 'src/secret.py:2:API_KEY="***"' in result
    assert "fake-demo-key" not in result


@pytest.mark.parametrize(
    ("times", "period"),
    [
        ([10, 9, 8], "8..10"),
        (
            ["2026-03-01T04:00:00Z", "2026-03-01T05:00:00+02:00"],
            "2026-03-01T05:00:00+02:00..2026-03-01T04:00:00Z",
        ),
        (["later", "earlier"], "later, earlier"),
    ],
)
def test_logs_do_not_assume_input_or_lexical_time_order(
    compressor, times, period
):
    records = []
    for index, timestamp in enumerate(times):
        event = _entry(index)
        event["timestamp"] = timestamp
        event["jsonPayload"]["code"] = "UPSTREAM_DOWN"
        records.append(event)
    result, _, changed = compressor.compress("stern api", json.dumps(records))
    assert changed
    assert period in result
    assert "status=502 code=UPSTREAM_DOWN" in result


def test_multiline_cloud_format_retains_trace_and_request_context(compressor):
    raw = "---\n" + "field: value\n" * 50 + "trace: trace-id\nstatus: 502"
    result, _, _ = compressor.compress("gcloud logging read", raw)
    assert result == raw


def test_structured_text_cannot_inject_terminal_escape_sequences(compressor):
    record = _entry(0, message="failed: \x1b]8;;invalid\x07")
    result, _, _ = compressor.compress("stern api", json.dumps([record] * 5))
    assert "\x1b" not in result
    assert "failed:" in result


def test_untimed_repeated_logs_preserve_all_correlations(compressor):
    raw = "\n".join(
        f"ERROR service=api status=502 upstream refused trace_id=tr-{i}"
        for i in range(50)
    )
    result, _, changed = compressor.compress("kubetail api", raw)
    assert changed
    assert "50x ERROR service=api status=502 upstream refused" in result
    assert "trace_id=tr-41" in result


@pytest.mark.parametrize(
    ("command", "processor", "prefix"),
    [
        ("docker logs web", "docker", ""),
        ("docker --context test logs web", "docker", ""),
        ("docker compose logs web", "docker", "web-1  | "),
        ("kubectl logs pod/web", "kubectl", ""),
        ("kubectl -n test logs pod/web", "kubectl", "[pod/web/api] "),
        ("oc logs web", "kubectl", ""),
    ],
)
def test_container_logs_share_incident_grouping_and_masking(
    compressor, command, processor, prefix
):
    records = []
    for i in range(18):
        entry = _entry(i)
        entry["jsonPayload"].update({"secret": "mock-sensitive"})
        records.append(prefix + json.dumps(entry))
    raw = "\n".join(records)
    result, name, changed = compressor.compress(command, raw, exit_code=1)
    assert changed
    assert compressor.last_event["redacted"]
    assert processor == name
    assert "18x [ERROR] service=api status=502" in result
    assert "trace-07" in result
    assert "mock-sensitive" not in result
    assert len(result) < len(raw)


def test_container_log_prefixes_supply_missing_time_and_service(compressor):
    message = '{"level":"error","message":"HTTP 502","trace":"trace-test"}'
    stamped = "\n".join(
        f"2026-03-01T04:05:{i:02}Z {message}" for i in range(12)
    )
    result, _, _ = compressor.compress("kubectl logs --timestamps web", stamped)
    assert "12x [ERROR] HTTP 502" in result
    assert "2026-03-01T04:05:00Z..2026-03-01T04:05:11Z" in result
    compose = "\n".join([f"web-1  | {message}", f"db-1  | {message}"] * 10)
    result, _, _ = compressor.compress("docker compose logs", compose)
    assert "10x [ERROR] service=web-1 HTTP 502" in result
    assert "10x [ERROR] service=db-1 HTTP 502" in result


@pytest.mark.parametrize(
    ("logs", "other", "processor"),
    [
        ("kubectl logs web", "kubectl get pods", "kubectl"),
        ("docker logs web", "docker exec web tool", "docker"),
    ],
)
def test_only_log_commands_opt_in_to_masking_and_size_protection(
    compressor, logs, other, processor
):
    instance = compressor._by_name[processor]
    plain = "Authorization: Bearer mock-sensitive"
    result, _, _ = compressor.compress(logs, plain)
    assert "mock-sensitive" not in result
    assert compressor.last_event["redacted"]
    assert instance.preserve_output(logs, plain)
    assert not instance.preserve_output(other, plain)
    assert not instance.redacted_secrets(other, plain)


@pytest.mark.parametrize(
    "command",
    ["rg API_KEY", "docker logs svc", "kubectl logs svc", "stern svc"],
)
def test_short_output_still_masks_credentials(command, compressor):
    config._config["min_input_length"] = 500
    raw = 'API_KEY="mock-sensitive"'
    result, _, _ = compressor.compress(command, raw)
    assert "mock-sensitive" not in result
    assert "***" in result


@pytest.mark.parametrize("as_envelope", [False, True])
def test_select_trace_filters_cloud_records_and_nested_aliases(as_envelope):
    records = [
        _entry(0),
        _entry(1),
        {"jsonPayload": {"traceId": "trace-00", "message": "retry"}},
        {"message": "ordinary text trace-00"},
        {"trace": "trace-001"},
    ]
    text = json.dumps(
        {"entries": records} if as_envelope else records, indent=2
    )
    selected = structured_log.select_trace(text, "trace-00")
    assert json.loads(selected) == [records[0], records[2]]
    full_name = structured_log.select_trace(text, records[0]["trace"])
    assert json.loads(full_name) == [records[0]]
    assert not structured_log.select_trace(text, "TRACE-00")
    assert not structured_log.select_trace(text, "")


def test_select_trace_preserves_matching_prefixes_and_mixed_text():
    lines = [
        '{"message":"request received", "trace_id":"tr-1"}\r\n',
        'web-1  | {"jsonPayload":{"trace":"tr-1"}}\n',
        'pod api {"message":"retry trace_id=tr-1"}\n',
        '2026-03-20T14:30:01Z HTTP 502 trace_id="tr-1"\n',
        '[web] trace.id=tr-1 {"message":"retry queued"}\n',
        "2026-03-20T14:30:02Z HTTP 502 trace_id=tr-10\n",
        'pod api {"message":"references tr-1", "trace_id":"tr-10"}\n',
        "not-a-trace=tr-1\n",
    ]
    raw = "".join(lines)
    assert structured_log.select_trace(raw, "tr-1") == "".join(lines[:5])
    assert not structured_log.select_trace(raw, "tr")
    assert not structured_log.select_trace(raw, "missing")


def test_select_trace_keeps_details_and_masks_sensitive_fields():
    raw = '{"trace_id":"tr-1","password":"mock-sensitive","code":502}'
    selected = structured_log.select_trace(raw, "tr-1")
    assert "mock-sensitive" not in selected
    assert json.loads(selected)["code"] == 502
