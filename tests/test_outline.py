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

"""Static Python source navigation and masking at extraction boundaries."""

import pytest

from src import outline

_SAMPLE = """\
import logging as log
from .models import (
    Item,
    Row as Record,
)

class Client(Base):
    @classmethod
    @retry(
        times=3,
    )
    async def fetch(
        cls, key: str, *, limit=5
    ) -> Item:
        import json
        return json.loads(key)

def helper(): return 42
"""


def test_qualified_signatures_dependencies_and_inclusive_line_ranges():
    assert outline.describe(_SAMPLE).splitlines() == [
        "L1 import logging as log",
        "L2-5 from .models import Item, Row as Record",
        "L7-16 class Client(Base)",
        "L8-16 async def Client.fetch(cls, key: str, *, limit=5) -> Item",
        "L15 import json",
        "L18 def helper()",
    ]


@pytest.mark.parametrize("name", ["fetch", "Client.fetch"])
@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"])
def test_method_includes_decorators_but_no_adjacent_code(name, ending):
    source = "\ufeff" + _SAMPLE.replace("\n", ending)
    expected = "\n".join(_SAMPLE.splitlines()[7:16])
    assert outline.describe(source, symbol=name) == expected


def test_nested_class_and_conditional_function_keep_lexical_names():
    source = """\
if enabled:
    def outer():
        class Étiquette:
            def render(self): return 'été'
        return Étiquette
"""
    assert "L4 def outer.Étiquette.render(self)" in outline.describe(source)
    assert outline.describe(source, symbol="outer.Étiquette") == (
        "        class Étiquette:\n            def render(self): return 'été'"
    )


def test_multiline_parenthesized_decorator():
    source = "unused = 1\n@(\n    decorator\n)\ndef target(): pass"
    assert outline.describe(source) == "L2-5 def target()"
    assert outline.describe(source, symbol="target").startswith("@(\n")


def test_only_unique_names_resolve():
    source = """\
class A:
    def run(self): pass
class B:
    def run(self): return 42
"""
    with pytest.raises(ValueError, match="ambiguous"):
        outline.describe(source, symbol="run")
    assert outline.describe(source, symbol="B.run") == (
        "    def run(self): return 42"
    )
    with pytest.raises(ValueError, match="ambiguous"):
        outline.describe(source + source, symbol="A.run")


@pytest.mark.parametrize("name", ["", "A..run", "run()", ".run", "A/run"])
def test_invalid_names_are_rejected(name):
    with pytest.raises(ValueError, match="dotted"):
        outline.describe(_SAMPLE, symbol=name)


def test_missing_symbol_has_content_free_error():
    with pytest.raises(ValueError, match="not found") as error:
        outline.describe(_SAMPLE, symbol="synthetic_sensitive_name")
    assert "synthetic" not in str(error.value)


def test_imports_defaults_and_decorators_are_never_executed():
    source = """\
import non_existent_outline_test_dependency
raise RuntimeError('must never run')
@missing_decorator
def build(value=missing_callable()): pass
"""
    assert "def build(value=missing_callable())" in outline.describe(source)
    assert outline.describe(source, symbol="build").startswith(
        "@missing_decorator"
    )


@pytest.mark.parametrize("symbol", [None, "connect"])
def test_source_and_signatures_mask_parameters_and_credentials(symbol):
    source = """\
@authenticate(token='synthetic-decorator')
def connect(password: str = "synthetic-default"):
    api_key = 'synthetic-assignment'
    return 'https://user:synthetic-url@example.invalid'
"""
    result = outline.describe(source, symbol=symbol)
    assert "synthetic" not in result
    assert "***" in result
    assert "connect" in result


@pytest.mark.parametrize("symbol", [None, "connect"])
def test_normalized_signature_cannot_restore_masked_expression(symbol):
    source = """\
def connect(
    password=derive("synthetic-value"),
): pass
"""
    assert "synthetic" not in outline.describe(source, symbol=symbol)


@pytest.mark.parametrize("symbol", [None, "hidden"])
def test_masking_starts_before_selected_block(symbol):
    source = """\
# -----BEGIN PRIVATE KEY-----
def hidden(value="synthetic-value"):
    return value
# -----END PRIVATE KEY-----
"""
    result = outline.describe(source, symbol=symbol)
    assert "synthetic" not in result
    assert "***" in result


@pytest.mark.parametrize(
    "source",
    ["def broken(token='synthetic'", "synthetic\0", "synthetic\ud800"],
)
def test_invalid_python_has_content_free_diagnostics(source, capsys):
    with pytest.raises(ValueError, match="invalid Python") as error:
        outline.describe(source)
    assert "synthetic" not in str(error.value)
    assert capsys.readouterr().err == ""


def test_limit_counts_utf8_bytes_and_empty_source_is_valid():
    assert outline.describe("") == ""
    with pytest.raises(ValueError, match="size limit"):
        outline.describe("#" + "é" * (outline.MAX_SOURCE_BYTES // 2))


def test_repeated_scope_prefixes_cannot_expand_output_indefinitely(monkeypatch):
    source = "class LongName:\n    def a(): pass\n    def b(): pass"
    monkeypatch.setattr(outline, "MAX_SOURCE_BYTES", len(source))
    with pytest.raises(ValueError, match="outline exceeds"):
        outline.describe(source)
    assert outline.describe(source, symbol="LongName.a") == "    def a(): pass"


def test_masked_body_does_not_hide_unaffected_signature():
    source = "def login(user):\n    password = 'synthetic'"
    assert outline.describe(source) == "L1-2 def login(user)"


def test_masked_parent_name_is_not_rebuilt_in_a_child_signature():
    source = """\
# -----BEGIN PRIVATE KEY-----
class SyntheticHiddenName:
    # -----END PRIVATE KEY-----
    def run(self): pass
"""
    result = outline.describe(source)
    assert "SyntheticHiddenName" not in result
    assert "run(self)" in result


def test_import_masking_can_span_multiple_lines():
    source = """\
from package import (
    # -----BEGIN PRIVATE KEY-----
    SyntheticHiddenName,
    # -----END PRIVATE KEY-----
    Item,
)
"""
    assert "SyntheticHiddenName" not in outline.describe(source)
