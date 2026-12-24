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

"""Deterministic, best-effort secret masking for opt-in Delta captures.

This recognizes credential assignments, authorization headers, URL passwords,
common token formats and PEM private keys. It is not a general secret detector:
unlabeled passwords, custom encodings and unfamiliar formats may remain. Callers
must sanitize before parsing, comparing or retaining output, and must never
restore original text after this step.
"""

import re

_MASK = "***"
_COLOR = re.compile(r"\x1b\[[\d;]*m")
_PYTHON_TYPE = (
    r"(?:(?:typing\.)?(?:Optional|Final|ClassVar)"
    r"\[[ \t]*(?:str|bytes)[ \t]*\]|(?:typing\.)?Final|"
    r"(?:str|bytes)(?:[ \t]*\|[ \t]*None)?)"
)
# Only skip known types followed by an assignment. A free-form type pattern
# could consume the actual value of a header or an unquoted YAML credential.
_BINDING_TYPE = (
    rf"(?:{_PYTHON_TYPE}|(?:typing\.)?(?:Final|ClassVar)"
    rf"\[[ \t]*{_PYTHON_TYPE}[ \t]*\]"
    r"|string(?:[ \t]*\|[ \t]*(?:null|undefined)){0,2}"
    r"|String|&[ \t]*(?:'[A-Za-z_]\w{0,31}[ \t]+)?str)"
)
_ASSIGNMENT = re.compile(
    r"(?:(?<![\w.-])|(?<=^-))(?P<key>[A-Za-z_][A-Za-z0-9_.-]{0,127})"
    r"(?P<quote>\\?[\"'])?"
    rf"(?:(?:[ \t]*:[ \t]*{_BINDING_TYPE}|[ \t]+string)"
    r"(?=[ \t]*=(?![:=])))?[ \t]*(?P<operator>:=|[:=])(?![:=])[ \t]*",
    re.MULTILINE,
)
_CAMEL_CASE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SECRET_NAME = re.compile(
    r"(?:^|[_.-])(?:password|passwd|passphrase|token|api_?key|secret|"
    r"authorization|access_?key|private_?key|credentials?)(?:$|[_.-])",
    re.IGNORECASE,
)
_AUTH_SCHEME = re.compile(r"(?:Bearer|Basic)[ \t]+", re.IGNORECASE)
_URL_PASSWORD = re.compile(
    r"(?P<prefix>[A-Za-z][A-Za-z0-9+.-]{0,31}://[^\s/@:]*:)"
    r"[^\s/@]*@"
)
_TOKEN = re.compile(
    r"(?:(?<![A-Za-z0-9_-])|(?<=^-))(?:"
    r"gh[pousr]_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|"
    r"(?:AKIA|ASIA)[A-Z0-9]{16}|"
    r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
    r")(?![A-Za-z0-9_-])",
    re.MULTILINE,
)
_PRIVATE_KEY = re.compile(
    r"(?P<begin>-----BEGIN (?P<kind>(?:[A-Z0-9]+ )?PRIVATE KEY)-----)"
    r"(?P<body>.*?)(?P<end>-----END (?P=kind)-----|\Z)",
    re.DOTALL,
)
_NON_NEWLINE = re.compile(r"[^\r\n]+")
_BARE_VALUE = re.compile(r"[^\s,;\]\[{}()\"']+")
_SOURCE_PREFIX = re.compile(r"(?i:[bruf]{1,2})(?=[\"'])")
_RUST_LITERAL = re.compile(r'b?r(#{1,255})"')
# These forms contain a literal beyond the first bare word. Mask the rest
# of the value instead of interpreting its type metadata or expression.
_COMPLEX_ANNOTATION = re.compile(
    r"[A-Za-z_][\w.]{0,95}\[[^\r\n=]{1,256}\][ \t]*=(?!=)"
)
_COMPLEX_VALUE = re.compile(
    r"(?:process|import\.meta)\.env\.[\w$]{1,128}[ \t]*(?:\|\||\?\?)"
)
_ENV_ASSIGNMENT = re.compile(
    r"(?:[ \t]*[+~-])?[ \t]*(?:export[ \t]+)?"
    r"[A-Za-z_][A-Za-z0-9_]*[ \t]*=[ \t]*"
)
_TRANSITION = re.compile(r"""["'][ \t]+->[ \t]+""")
_HEREDOC = re.compile(
    r"(?:[^\r\n]*?->[ \t]+)?<<-?([A-Za-z_][\w-]*)[ \t]*(?=[\r\n]|\Z)"
)
_PARENTHESIS = re.compile(r"(?:(?:String::from|\[\]byte)[ \t]*)?\([ \t\r\n]*")
_ADJACENT = re.compile(r"[ \t]*(?:\+[ \t]*)?(?:\\\r?\n[ \t]*)?")
_GROUPED = re.compile(r"[ \t\r\n]*(?:\+[ \t\r\n]*)?")
_SOURCE_LOCATION = re.compile(r"[0-9]{1,10}:")
_SOURCE_SUFFIX = re.compile(
    r"\.(?:pyi?|[jt]sx?|go|rs|java|cpp|rb|php|ya?ml|toml|json|env|ini)$"
)
_SEARCH_PREFIX = re.compile(
    r"(?:[a-zA-Z]:[\\/])?[^:\r\n]+\.\w+:(?:\d+:){0,2}[ \t]*"
)
_PARAMETER_TYPE = re.compile(rf"{_PYTHON_TYPE}[ \t]*(?=[,)])")
_FUNCTION_HEADER = re.compile(r"\bdef\s+[\w.]+\([^()]*$")


def _mask_private_key(match: re.Match[str]) -> str:
    """Retain PEM delimiters and line endings while removing its body."""
    body = _NON_NEWLINE.sub(_MASK, match.group("body"))
    return match.group("begin") + body + match.group("end")


def _quoted_end(text: str, start: int, quote: str) -> int:
    """Find a closing quote without interpreting the quoted value.

    A delimiter escaped by one backslash handles JSON printed inside a string.
    Escape runs distinguish a quoted character from an escaped delimiter.
    An unterminated value is
    masked through its current physical line; triple-quoted literals may span
    lines and are masked through the end of the input when unterminated.
    """
    index = start
    multiline = len(quote) == 3 or quote == "`"
    while index < len(text) and (multiline or text[index] not in "\r\n"):
        if text[index] == "\\":
            end = index + 1
            while end < len(text) and text[end] == "\\":
                end += 1
            if quote.startswith("\\"):
                if (end - index) % 4 == 1 and text.startswith(quote[1:], end):
                    return end - 1
                index = end
                if index < len(text) and text[index] not in "\r\n":
                    index += 1
            else:
                escaped = (end - index) % 2
                index = end
                if escaped and index < len(text) and text[index] not in "\r\n":
                    index += 1
            continue
        if text.startswith(quote, index):
            return index
        index += 1
    return index


def _value_span(text: str, start: int) -> tuple[int, int, int]:
    """Return content bounds and quote width, zero for an unquoted value."""
    raw = _RUST_LITERAL.match(text, start)
    if raw:
        delimiter = '"' + raw[1]
        end = text.find(delimiter, raw.end())
        return raw.end(), len(text) if end < 0 else end, len(delimiter)
    quote = ""
    prefix = _SOURCE_PREFIX.match(text, start)
    if prefix:
        start = prefix.end()
    if text.startswith(('"""', "'''"), start):
        quote = text[start : start + 3]
    elif text.startswith(('\\"', "\\'"), start):
        quote = text[start : start + 2]
    elif text.startswith(('"', "'", "`"), start):
        quote = text[start]
    if quote:
        start += len(quote)
        return start, _quoted_end(text, start, quote), len(quote)
    value = _BARE_VALUE.match(text, start)
    return start, value.end() if value else start, 0


def _heredoc_end(text: str, opener: re.Match[str]) -> int:
    """Consume sensitive Terraform blocks through the named end or EOF."""
    for line in _NON_NEWLINE.finditer(text, opener.end()):
        marker = line.group().strip()
        if marker == opener[1] or marker.startswith(opener[1] + " -> "):
            return line.end()
    return len(text)


def _masked_literals(
    text: str, start: int, end: int, width: int, *, grouped: bool
) -> tuple[str, int]:
    """Mask each adjacent Python source literal without joining lines."""
    chunks = []
    separator = _GROUPED if grouped else _ADJACENT
    while True:
        chunks.append(_NON_NEWLINE.sub(_MASK, text[start:end]))
        gap = separator.match(text, end + width)
        if gap is None:
            break
        next_start, next_end, width = _value_span(text, gap.end())
        if not width:
            break
        chunks.append(text[end:next_start])
        start, end = next_start, next_end
    return "".join(chunks), end


def _bare_end(text: str, match: re.Match[str], start: int, end: int) -> int:
    """Respect complete environment values and URL query delimiters.

    Environment output does not quote punctuation or spaces in values, so an
    assignment occupying a physical line must mask the entire value. Query
    parameters have explicit delimiters, and source literals retain their
    surrounding syntax through the ordinary value parser.
    """
    line_start = (
        max(
            text.rfind("\n", 0, match.start()),
            text.rfind("\r", 0, match.start()),
        )
        + 1
    )
    location = _SEARCH_PREFIX.match(text, line_start, match.start())
    if location:
        line_start = location.end()
    if (
        _ENV_ASSIGNMENT.fullmatch(text[line_start : match.end()])
        or (
            match["operator"] == ":"
            and not match["quote"]
            and (
                (location and line_start == match.start())
                or _COMPLEX_ANNOTATION.match(text, start)
            )
        )
        or (
            match["operator"] in {"=", ":="}
            and _COMPLEX_VALUE.match(text, start)
        )
    ):
        tail = _NON_NEWLINE.match(text, start)
        return tail.end() if tail else start
    if match.start() > 0 and text[match.start() - 1] in "?&":
        for delimiter in "&#":
            position = text.find(delimiter, start, end)
            if position != -1:
                end = position
    return end


def _is_source_syntax(text: str, match: re.Match[str]) -> bool:
    """Distinguish source locations and parameter types from colon values.

    Quoted keys, assignment defaults, headers and bare values still go
    through the normal masking logic. Bound the lookbehind on long lines.
    """
    if match["operator"] != ":" or match["quote"]:
        return False
    start = match.start()
    before = text[max(0, start - 512) : start]
    prefix = before.rsplit("\n", 1)[-1].rsplit("\r", 1)[-1]
    if _PARAMETER_TYPE.match(text, match.end()):
        return bool(_FUNCTION_HEADER.search(prefix))
    if prefix.startswith(("grep: ", "rg: ", "ag: ")) and text.startswith(
        ("Permission denied", "No such file or directory"), match.end()
    ):
        return True
    # A credential-like filename must not consume the actual assignment.
    # Both rg and grep may omit the line number before a matched line.
    return bool(
        (not prefix or prefix.endswith(("/", "\\")))
        and (_SOURCE_SUFFIX.search(match["key"]) or prefix)
        and (
            _SOURCE_LOCATION.match(text, match.end())
            or _ASSIGNMENT.match(text, match.end())
        )
    )


def is_sensitive_name(name: str) -> bool:
    """Identify a credential key using the same rules as retained captures.

    Args:
        name: Identifier without its assignment operator or value.

    Returns:
        True when a recognized credential word occurs at a name boundary.
    """
    return bool(_SECRET_NAME.search(name))


def _mask_assignments(text: str) -> str:
    """Mask recognized values while retaining adjacent diagnostic content."""
    parts: list[str] = []
    cursor = 0
    has_heredoc = "<<" in text
    for match in _ASSIGNMENT.finditer(text):
        if match.start() < cursor:
            continue
        key = match["key"]
        if match["operator"] in {"=", ":="}:
            key = _CAMEL_CASE.sub("_", key)
        if not is_sensitive_name(key):
            continue
        if _is_source_syntax(text, match):
            continue
        start = match.end()
        if "authorization" in match["key"].lower():
            scheme = _AUTH_SCHEME.match(text, start)
            if scheme:
                start = scheme.end()
        heredoc = _HEREDOC.match(text, start) if has_heredoc else None
        if heredoc:
            end = _heredoc_end(text, heredoc)
            parts.append(text[cursor:start])
            parts.append(_NON_NEWLINE.sub(_MASK, text[start:end]))
            cursor = end
            continue
        parenthesis = _PARENTHESIS.match(text, start)
        value_start = parenthesis.end() if parenthesis else start
        start, end, width = _value_span(text, value_start)
        if width:
            replacement, end = _masked_literals(
                text, start, end, width, grouped=parenthesis is not None
            )
        else:
            end = _bare_end(text, match, start, end)
            replacement = _NON_NEWLINE.sub(_MASK, text[start:end])
        # A Terraform attribute change names only its first value. The
        # replacement may be sensitive even when the previous value was empty.
        transition = _TRANSITION.match(text, end) if width else None
        if transition:
            new_start, new_end, _ = _value_span(text, transition.end())
            # Outline and Recall address the original physical line numbers.
            masked = _NON_NEWLINE.sub(_MASK, text[new_start:new_end])
            parts.extend(
                (
                    text[cursor:start],
                    replacement or _MASK,
                    text[end:new_start],
                    masked or _MASK,
                )
            )
            cursor = new_end
            continue
        if start == end:
            continue
        if not width and match["quote"] and match["operator"] == ":":
            # Keep JSON or dictionary syntax valid when the value was numeric.
            replacement = match["quote"] + _MASK + match["quote"]
        parts.append(text[cursor:start])
        parts.append(replacement)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def sanitize(text: str) -> str:
    """Mask recognized secrets without disk, configuration or network access.

    Assignment keys are ASCII identifiers up to 128 characters, with credential
    words separated by underscores, dots or hyphens. Quoted values support
    ordinary escapes and JSON escaped once inside another string. Value lengths
    are unrestricted; CR/LF sequences and surrounding diagnostic lines survive.
    Unquoted environment assignment lines mask the entire remaining value,
    including spaces and punctuation; URL queries retain parameter delimiters.
    ANSI color codes are removed before matching. Signed diff lines and
    Terraform changes mask credentials on both sides of a change. Adjacent
    string literals and sensitive heredocs are masked through their end.
    Common Python, TypeScript, Go and Rust string declarations keep their
    annotations when the following assignment can be identified.
    Truncated ordinary quoted values are masked through their line; truncated
    multiline literals and PEM blocks through the remaining input.
    Repeated calls produce the same result.

    This heuristic intentionally has no allowlist and cannot guarantee removal
    of arbitrary secrets. Capture-size and retention limits belong to callers.

    Args:
        text: Captured command output, or previously sanitized output.

    Returns:
        Text with recognized credential values replaced by ``***``. Unrecognized
        text is unchanged; source text is never read from another location.
    """
    # Colored diffs can interleave presentation codes and credential names.
    text = _COLOR.sub("", text)
    text = _PRIVATE_KEY.sub(_mask_private_key, text)
    text = _mask_assignments(text)
    text = _URL_PASSWORD.sub(lambda match: match["prefix"] + _MASK + "@", text)
    return _TOKEN.sub(_MASK, text)
