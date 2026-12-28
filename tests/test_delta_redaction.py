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

"""Check retention redaction without losing neighboring actionable output."""

import json
import os

import pytest

from src import config
from src import delta_redaction
from src import engine
from src import outline
from src import recall


@pytest.mark.parametrize(
    ("original", "expected"),
    [
        ("PASSWORD=synthetic-value", "PASSWORD=***"),
        ("+PASSWORD=synthetic with spaces", "+PASSWORD=***"),
        ("-PASSWORD=synthetic with spaces", "-PASSWORD=***"),
        ("-ghp_" + "a" * 36, "-***"),
        (
            '  ~ password = "before" -> "after" # forces replacement',
            '  ~ password = "***" -> "***" # forces replacement',
        ),
        (
            '  ~ password = "" -> "long replacement"',
            '  ~ password = "***" -> "***"',
        ),
        (
            '  ~ password = null -> "long replacement"',
            "  ~ password = ***",
        ),
        (
            "\x1b[31m-API_\x1b[0mKEY=synthetic\n+API_KEY=replacement\n",
            "-API_KEY=***\n+API_KEY=***\n",
        ),
        ("export APP_TOKEN=synthetic-value", "export APP_TOKEN=***"),
        ("secret = 'synthetic value'", "secret = '***'"),
        ('api_key = "synthetic value"', 'api_key = "***"'),
        ('password: str = "synthetic value"', 'password: str = "***"'),
        (
            "token: bytes | None = b'synthetic-value'",
            "token: bytes | None = b'***'",
        ),
        ('password = r"synthetic value"', 'password = r"***"'),
        ('password = f"synthetic {value}"', 'password = f"***"'),
        ('{"password": "synthetic value"}', '{"password": "***"}'),
        ('{"credentials": 1234}', '{"credentials": "***"}'),
        ("{\"private_key\":'synthetic-value'}", "{\"private_key\":'***'}"),
        (
            "options={'access_key': 'synthetic-value'}",
            "options={'access_key': '***'}",
        ),
        ("service.passwd: synthetic-value", "service.passwd: ***"),
        (
            "service-secret = synthetic-value # comment",
            "service-secret = *** # comment",
        ),
        (
            "E   assert password == 'required'",
            "E   assert password == 'required'",
        ),
        (
            "E   client(token='synthetic-value', timeout=2)",
            "E   client(token='***', timeout=2)",
        ),
        ('password="unterminated synthetic value', 'password="***'),
        ("?token=synthetic-value&limit=10", "?token=***&limit=10"),
        ("TOKEN=\nValueError: retry", "TOKEN=\nValueError: retry"),
        ('token=""', 'token=""'),
    ],
)
def test_assignment_mask_keeps_surrounding_shape(original, expected):
    assert delta_redaction.sanitize(original) == expected
    assert delta_redaction.sanitize(expected) == expected


@pytest.mark.parametrize(
    "value",
    [
        'synthetic "quoted" value',
        "synthetic \\ escaped value",
        "synthetic \\" + '" quoted value',
        "échec\t秘密",
    ],
)
def test_json_escaped_value_remains_valid_json(value):
    original = json.dumps({"token": value, "error": "still broken"})

    result = delta_redaction.sanitize(original)

    assert json.loads(result) == {"token": "***", "error": "still broken"}
    assert delta_redaction.sanitize(result) == result


@pytest.mark.parametrize(
    "value",
    [
        'synthetic "quoted" value',
        "synthetic" + "\\" * 1,
        "synthetic" + "\\" * 2,
        "synthetic" + "\\" * 3,
        'synthetic"' + "\\" * 2 + '"',
    ],
)
def test_json_encoded_inside_string_masks_whole_escaped_value(value):
    inner = json.dumps({"token": value, "count": 2})
    original = json.dumps({"output": inner})

    result = delta_redaction.sanitize(original)

    assert json.loads(json.loads(result)["output"]) == {
        "token": "***",
        "count": 2,
    }
    assert delta_redaction.sanitize(result) == result


@pytest.mark.parametrize("scheme", ["Bearer", "Basic", "bearer", "BASIC"])
def test_authorization_header_preserves_scheme(scheme):
    original = f"Authorization: {scheme} synthetic-value\r\nHTTP 403\r\n"

    assert delta_redaction.sanitize(original) == (
        f"Authorization: {scheme} ***\r\nHTTP 403\r\n"
    )


@pytest.mark.parametrize(
    "original",
    [
        '{"Authorization": "Bearer synthetic-value", "status": 403}',
        "E   headers = {'authorization': 'Basic synthetic-value'}",
        "Proxy-Authorization: Bearer synthetic-value",
    ],
)
def test_quoted_and_proxy_authorization_masks_credential(original):
    result = delta_redaction.sanitize(original)

    assert "synthetic-value" not in result
    assert delta_redaction.sanitize(result) == result


@pytest.mark.parametrize(
    "original",
    [
        "https://user:synthetic-value@example.invalid/path",
        "postgresql://user:synthetic%40value@example.invalid:5432/db",
        "redis://default:synthetic:value@example.invalid/0",
        "redis://:synthetic-value@example.invalid/0",
        "amqp://:synthetic%40value@example.invalid/vhost",
    ],
)
def test_url_password_masks_password_without_losing_location(original):
    result = delta_redaction.sanitize(original)

    assert "synthetic" not in result
    assert "***@example.invalid" in result
    assert delta_redaction.sanitize(result) == result


@pytest.mark.parametrize(
    "token",
    [
        "ghp_" + "a" * 36,
        "gho_" + "b" * 36,
        "github_pat_" + "c" * 22 + "_" + "d" * 59,
        "AKIA" + "A" * 16,
        "ASIA" + "B" * 16,
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c3ludGhldGlj",
    ],
)
def test_known_token_shape_masks_unlabeled_secret(token):
    original = f"E   received '{token}' instead of expected value\n"

    result = delta_redaction.sanitize(original)

    assert result == "E   received '***' instead of expected value\n"
    assert delta_redaction.sanitize(result) == result


@pytest.mark.parametrize("kind", ["", "RSA ", "EC ", "OPENSSH ", "ENCRYPTED "])
@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"])
def test_private_key_masks_each_body_line_and_keeps_diagnostic(kind, ending):
    original = ending.join(
        [
            f"-----BEGIN {kind}PRIVATE KEY-----",
            "synthetic-body-line-1",
            "synthetic-body-line-2",
            f"-----END {kind}PRIVATE KEY-----",
            "tests/test_keys.py:14: AssertionError: key rejected",
        ]
    )

    result = delta_redaction.sanitize(original)

    assert "synthetic" not in result
    assert result.count(ending) == original.count(ending)
    assert f"{ending}***{ending}***{ending}" in result
    assert result.endswith(
        "tests/test_keys.py:14: AssertionError: key rejected"
    )
    assert delta_redaction.sanitize(result) == result


def test_unterminated_private_key_masks_remaining_body():
    original = "-----BEGIN PRIVATE KEY-----\nsynthetic-body\nremaining-body"

    assert delta_redaction.sanitize(original) == (
        "-----BEGIN PRIVATE KEY-----\n***\n***"
    )


def test_multiline_source_literal_keeps_line_breaks():
    original = 'password = """synthetic\r\nmultiline\r\nvalue"""\nassert failed'

    result = delta_redaction.sanitize(original)

    assert result == 'password = """***\r\n***\r\n***"""\nassert failed'
    assert delta_redaction.sanitize(result) == result


@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"])
def test_multiline_transition_keeps_following_source_at_its_line(ending):
    source = ending.join(
        ['# token = "old" -> """', "synthetic", "", '# """', "def run(): pass"]
    )
    masked = delta_redaction.sanitize(source)
    assert masked == ending.join(
        ['# token = "***" -> """', "***", "", '***"""', "def run(): pass"]
    )
    assert delta_redaction.sanitize(masked) == masked


@pytest.mark.parametrize(
    "original",
    [
        "",
        "GIT_AUTHOR_NAME=Philippe\nMONKEY=banana\nKEYBOARD=azerty\n",
        "tests/test_tokens.py::test_refresh FAILED\r\n",
        "FAILED tests/test_tokens.py::test_refresh - TokenExpired: expired",
        "src/tokens.py:12:9: F821 Undefined name `token`\n",
        "E   assert token == expected\nE   TokenExpired: refresh required\n",
        "AssertionError: password was rejected; expected error code 403\n",
        "ValueError: échec de connexion; 秘密\r\n",
        "https://example.invalid/path?count=20",
        "PUBLIC_KEY=synthetic-public-value",
        "ghp_short_example",
    ],
)
def test_ordinary_diagnostics_and_identifiers_remain_unchanged(original):
    assert delta_redaction.sanitize(original) == original


def test_unicode_secret_masks_before_preserving_next_failure():
    original = (
        'E   password = "secret synthétique 密码"\r\n'
        "tests/test_login.py:23: AssertionError: échec\r\n"
    )

    assert delta_redaction.sanitize(original) == (
        'E   password = "***"\r\n'
        "tests/test_login.py:23: AssertionError: échec\r\n"
    )


def test_long_value_is_entirely_redacted_without_truncation():
    original = 'token="' + "synthetic" * 20000 + '"\nValueError: failed\n'

    assert delta_redaction.sanitize(original) == (
        'token="***"\nValueError: failed\n'
    )


@pytest.mark.parametrize(
    "value",
    [
        "synthetic#suffix",
        "synthetic&suffix",
        "synthetic;[]{}()suffix",
        "synthetic'quoted'suffix",
        'synthetic"quoted"suffix',
        "synthetic value with spaces",
    ],
)
@pytest.mark.parametrize(
    "prefix", ["PASSWORD=", "export API_KEY=", " token = "]
)
def test_unquoted_environment_punctuation_is_entirely_masked(prefix, value):
    original = f"{prefix}{value}\r\nAssertionError: retained\r\n"

    result = delta_redaction.sanitize(original)

    assert result == f"{prefix}***\r\nAssertionError: retained\r\n"
    assert delta_redaction.sanitize(result) == result


def test_bare_authorization_punctuation_is_entirely_masked():
    assert (
        delta_redaction.sanitize(
            "Authorization: Bearer synthetic#suffix&tail\nHTTP 403\n"
        )
        == "Authorization: Bearer ***\nHTTP 403\n"
    )


def test_url_query_mask_keeps_next_parameter_and_fragment():
    original = "https://example.invalid/?token=synthetic&limit=10#section"

    assert delta_redaction.sanitize(original) == (
        "https://example.invalid/?token=***&limit=10#section"
    )


@pytest.mark.parametrize(
    "original",
    [
        "src/secret.py:3:def test():",
        r"C:\projects\access_token.ts:132:7:export class Session {",
        "grep: private/secret: Permission denied",
        "rg: path/password: No such file or directory (os error 2)",
        "def login(token: str):",
        "services/auth.py:19:async def validate(self, password: bytes | None):",
        "def Session.validate(token: str, key: bytes):",
    ],
)
def test_source_locations_and_parameter_types_survive(original):
    assert delta_redaction.sanitize(original) == original


@pytest.mark.parametrize(
    "original",
    [
        'secret.py:3:def test(token: str = "synthetic"):',
        'src/secret.py:7:PASSWORD="synthetic"',
        'def login(token: str, password="synthetic"):',
        '{"secret.py": "132:synthetic"}',
        '{"token": "str, synthetic"}',
        "Authorization: Bearer synthetic",
        "token: 42:synthetic",
    ],
)
def test_source_syntax_does_not_exempt_secret_values(original):
    masked = delta_redaction.sanitize(original)
    assert "synthetic" not in masked
    assert "***" in masked
    assert delta_redaction.sanitize(masked) == masked


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('src/secret.py:API_KEY="synthetic"', 'src/secret.py:API_KEY="***"'),
        (
            'src/secret.yaml:12:token: "synthetic value"',
            'src/secret.yaml:12:token: "***"',
        ),
        (
            "src/secret.yaml:12:token: synthetic value",
            "src/secret.yaml:12:token: ***",
        ),
        (
            r"C:\my files\secret.env:12:5:TOKEN=synthetic value",
            r"C:\my files\secret.env:12:5:TOKEN=***",
        ),
        ('token: Optional[str] = "synthetic"', 'token: Optional[str] = "***"'),
        (
            'def login(token: typing.Optional[str] = "synthetic", port=42):',
            'def login(token: typing.Optional[str] = "***", port=42):',
        ),
        (
            'def login(password: Optional[bytes] = b"left" b"right"):',
            'def login(password: Optional[bytes] = b"***" b"***"):',
        ),
        ('token = "left" "right"', 'token = "***" "***"'),
        ('token = "left" + r"right"', 'token = "***" + r"***"'),
        ('token = (\n"left"\n "right")', 'token = (\n"***"\n "***")'),
        (
            "def login(token: Optional[str], port=42):",
            "def login(token: Optional[str], port=42):",
        ),
    ],
)
def test_source_assignments_keep_paths_and_complete_literal_boundaries(
    source, expected
):
    assert delta_redaction.sanitize(source) == expected
    assert delta_redaction.sanitize(expected) == expected


@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("operator", ["<<END", "<<-END", '"old" -> <<-END'])
def test_terraform_heredocs_preserve_following_failures(ending, operator):
    source = ending.join(
        [
            f"    ~ password = {operator}",
            "        - synthetic-old",
            "        + synthetic-new",
            "      END",
            "Error: provider unavailable",
        ]
    )
    result = delta_redaction.sanitize(source)
    assert "synthetic" not in result
    assert "old" not in result
    assert result.count(ending) == source.count(ending)
    assert result.endswith("Error: provider unavailable")
    assert delta_redaction.sanitize(result) == result


def test_truncated_heredoc_masks_until_end_of_capture():
    source = "    + token = <<-EOT\n   synthetic\n  NOT_EOT\n  synthetic-tail"
    result = delta_redaction.sanitize(source)
    assert "synthetic" not in result
    assert result.count("\n") == source.count("\n")


@pytest.mark.parametrize(
    "binding",
    [
        'const apiKey: string = "synthetic value";',
        'const accessToken: string | null = "synthetic value";',
        'let clientSecret: string | undefined = "synthetic value";',
        'let token: &str = "synthetic value";',
        'let token: String = "synthetic value".into();',
        'let token: &\'static str = r##"synthetic value"##;',
        'token := "synthetic value"',
        "token := `synthetic value`",
        'var token string = "synthetic value"',
        'api_key: Final = "synthetic value"',
        'api_key: Final[str] = "synthetic value"',
        'api_key: typing.Final[Optional[str]] = "synthetic value"',
        'def connect(token: ClassVar[bytes] = b"synthetic value"):',
    ],
)
@pytest.mark.parametrize("prefix", ["", "+", "-", "src/secret.ts:12:5:  "])
def test_typed_source_masks_the_value_after_the_annotation(binding, prefix):
    source = prefix + binding + "\r\nError: retry\r\n"
    masked = delta_redaction.sanitize(source)
    assert masked == source.replace("synthetic value", "***")
    assert delta_redaction.sanitize(masked) == masked


@pytest.mark.parametrize(
    "source",
    [
        'def login(token: Annotated[str, "hint"] = "synthetic"):',
        'let token: String = String::from("synthetic");',
        'token := []byte("synthetic")',
        'const apiKey = process.env.KEY || "synthetic";',
        'const apiKey: string = import.meta.env.KEY ?? "synthetic";',
        "token := `synthetic\r\nsynthetic`",
    ],
)
def test_complex_source_does_not_leave_the_literal_after_a_mask(source):
    original = source + "\nAssertionError: retry"
    safe = delta_redaction.sanitize(original)
    assert "synthetic" not in safe
    assert safe.endswith("\nAssertionError: retry")
    assert safe.count("\n") == original.count("\n")
    assert delta_redaction.sanitize(safe) == safe


@pytest.mark.parametrize(
    "value", ["string = synthetic", "Final[str] = synthetic", "synthetic=="]
)
def test_annotation_like_json_values_stay_fully_masked(value):
    raw = json.dumps({"token": value, "status": 403})
    assert json.loads(delta_redaction.sanitize(raw)) == {
        "token": "***",
        "status": 403,
    }


def test_typed_credentials_do_not_reach_recall_storage(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("TOKEN_SAVER_"):
            monkeypatch.delenv(key)
    for name in ("HOME", "USERPROFILE", "APPDATA"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("TOKEN_SAVER_DB_DIR", str(tmp_path / "data"))
    monkeypatch.chdir(tmp_path)
    settings = dict(config._DEFAULTS, user_processors_dir=str(tmp_path))
    monkeypatch.setattr(config, "_config", settings)
    search = (
        'src/settings.ts:12:const apiKey: string = "synthetic";\n'
        'src/main.go:7:token := "synthetic"\n'
        'src/auth.rs:9:let token: &str = "synthetic";\n'
        'src/auth.py:3:API_KEY: Final[str] = "synthetic"\n'
    )
    result, name, _ = engine.CompressionEngine().compress("rg -n key", search)
    assert name == "search"
    assert (
        result.splitlines() == search.replace("synthetic", "***").splitlines()
    )
    source = 'API_KEY: Final[str] = "synthetic"\n'
    assert outline.sanitize_source(source) == source.replace("synthetic", "***")
    patch = (
        "diff --git a/auth.py b/auth.py\n--- a/auth.py\n+++ b/auth.py\n"
        "@@ -1 +1 @@\n"
        '-API_KEY: Final[str] = "old-synthetic"\n'
        '+API_KEY: Final[str] = "new-synthetic"\n'
    )
    for raw in (search, patch, source):
        handle = recall.remember(raw, raw)
        assert handle is not None
        assert "synthetic" not in recall.read(handle, full=True)
    database = tmp_path / "data/recall/snapshots.sqlite3"
    assert b"synthetic" not in database.read_bytes()
