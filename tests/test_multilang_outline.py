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

"""Cross-language source ranges, declaration recognition and safe excerpts."""

import os
import pathlib
import subprocess
import sys

import pytest

from src import outline


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("client.TSX", "typescript"),
        ("test.d.ts", "typescript"),
        ("lib.mts", "typescript"),
        ("lib.cts", "typescript"),
        ("client.jsx", "javascript"),
        ("client.js", "javascript"),
        ("client.mjs", "javascript"),
        ("client.cjs", "javascript"),
        (r"src\example.go", "go"),
        ("src/Client.java", "java"),
        ("main.rs", "rust"),
        ("app.py", "python"),
        ("script", "python"),
    ],
)
def test_language_for_uses_suffix_without_opening_a_file(path, expected):
    assert outline.language_for(path) == expected


def test_typescript_interface_async_member_and_expression_component():
    source = """\
import { Item } from "./model"
export interface Service {
  fetch(key: string): Promise<Item>;
}
export class Client<T> implements Service {
  @trace("request")
  public async fetch(
    key: string
  ): Promise<Item> {
    return { key, label: `name: ${key}` }
  }
  click = (key: T) => alert(key);
}
export const Panel = (props: Props) => <div>{props.title}</div>;
"""
    index = outline.describe(source, language="typescript")
    assert 'L1 import { Item } from "./model"' in index
    assert "L3 Service.fetch(key: string): Promise<Item>" in index
    assert "L5-13 export class Client<T> implements Service" in index
    assert "public async Client.fetch(" in index
    assert "L12 Client.click = (key: T) =>" in index
    assert "L14 export const Panel = (props: Props) =>" in index
    assert "alert(key)" not in index
    assert "props.title" not in index
    assert (
        outline.describe(source, symbol="Panel", language="tsx")
        == source.splitlines()[-1]
    )
    assert outline.describe(
        source, symbol="Client.fetch", language="ts"
    ) == "\n".join(source.splitlines()[5:11])
    with pytest.raises(ValueError, match="ambiguous"):
        outline.describe(source, language="ts", symbol="fetch")


def test_javascript_ignores_comments_templates_patterns_and_call_sites():
    source = """\
const fs = require("node:fs");
/* class Fake { wrong() {} } */
const message = `line
function fake() {}
}`;
class Client {
  load() {
    // closing brace } function wrong() {
    const pattern = /[}]{3}/;
    if (pattern.test(message)) { report(); }
    function helper() { return "{"; }
  }
}
export const $hook = async value => { return value; };
"""
    symbols = outline.symbol_ranges(source, language="javascript")
    assert symbols == {
        "Client": [(6, 13)],
        "Client.load": [(7, 12)],
        "Client.load.helper": [(11, 11)],
        "$hook": [(14, 14)],
    }
    assert 'require("node:fs")' in outline.describe(source, language="js")
    assert (
        outline.describe(source, language="jsx", symbol="$hook")
        == source.splitlines()[-1]
    )


def test_go_import_group_pointer_receiver_generics_and_interface():
    source = """\
package app
import (
  "net/http"
  util "example.invalid/util"
)
type Client[T any] struct {
  name string
}
func (c *Client[T]) Fetch(
  key string,
) (*Item, error) {
  message := `func Fake() { }`
  return c.items[key], nil
}
type Worker interface {
  Run(task string) error
}
func main() {}
"""
    result = outline.describe(source, language="go")
    assert 'L2-5 import ( "net/http" util "example.invalid/util" )' in result
    assert "L6-8 type Client[T any] struct" in result
    assert "L9-14 func (c *Client[T]) Client.Fetch(" in result
    assert "L16 Worker.Run(task string) error" in result
    assert "L18 func main()" in result
    assert "Fake" not in result
    assert outline.describe(
        source, language="go", symbol="Client.Fetch"
    ) == "\n".join(source.splitlines()[8:14])


def test_java_nested_types_overloads_and_adjacent_members():
    source = """\
package api;
import java.util.List;
public class Client<T> {
  private String name = parse("()");
  public Client(String name) { this.name = name; }
  @Override
  public <X> String run(
      X key
  ) throws IOException {
    return printer.value("}");
  }
  public void run() {}
  static class Inner { void foo() {} void test() {} }
}
"""
    names = outline.symbol_ranges(source, language="java")
    assert names == {
        "Client": [(3, 14)],
        "Client.constructor": [(5, 5)],
        "Client.run": [(6, 11), (12, 12)],
        "Client.Inner": [(13, 13)],
        "Client.Inner.foo": [(13, 13)],
        "Client.Inner.test": [(13, 13)],
    }
    assert "L2 import java.util.List" in outline.describe(
        source, language="java"
    )
    with pytest.raises(ValueError, match="ambiguous"):
        outline.describe(source, language="java", symbol="Client.run")
    assert (
        outline.describe(source, language="java", symbol="Client.Inner.test")
        == "void test() {}"
    )


def test_rust_trait_and_impl_keep_lifetimes_and_ignore_raw_strings():
    source = """\
use crate::api::{Request,Response};
#[derive(Debug)]
pub struct Client<'a> {
  value: &'a str,
}
impl<'a> Client<'a> {
  pub async fn fetch(&self, id: u32) -> Result<Response, Error> {
    let label = r#"fn ignored() }"#;
    /* nested /* fn test() { */ } */
    Ok(Response {id})
  }
}
pub trait Service { fn run(&self); }
impl Service for Client<'_> {
 fn run(&self) {}
}
"""
    result = outline.describe(source, language="rust")
    assert "L1 use crate::api::{Request,Response}" in result
    assert "L2-5 #[derive(Debug)] pub struct Client<'a>" in result
    assert "L7-11 pub async fn Client.fetch(&self, id: u32)" in result
    assert "L13 fn Service.run(&self)" in result
    assert "L15 fn Client.run(&self)" in result
    assert "ignored" not in result
    assert "test()" not in result
    assert (
        outline.describe(source, language="rs", symbol="Client.run")
        == " fn run(&self) {}"
    )


@pytest.mark.parametrize(
    ("language", "header", "assignment"),
    [
        ("ts", "function load()", 'const password: string = "synthetic";'),
        ("js", "function load()", "const api_key = `synthetic\r\nvalue`;"),
        ("go", "func load()", "token := `synthetic`"),
        ("java", "class load", 'private String password = "synthetic";'),
        ("rust", "fn load()", 'let secret: &str = r#"synthetic"#;'),
    ],
)
def test_mask_credential_before_selecting_or_storing_source(
    language, header, assignment
):
    source = f"{header} {{\r\n    {assignment}\r\n}}\r\n"
    masked = outline.sanitize_source(source, language=language)
    selected = outline.describe(source, language=language, symbol="load")
    assert "synthetic" not in selected + masked
    assert "value" not in selected + masked
    assert "***" in selected
    assert masked.count("\r\n") == source.count("\r\n")
    assert selected == masked.replace("\r\n", "\n").rstrip("\n")


def test_python_ranges_never_include_covered_names_or_values():
    source = """\
# -----BEGIN PRIVATE KEY-----
def hidden(): pass
# -----END PRIVATE KEY-----
class Visible:
    @decorator
    def load(self, password="synthetic"): pass
"""
    assert outline.symbol_ranges(source) == {
        "Visible": [(4, 6)],
        "Visible.load": [(5, 6)],
    }


def test_invalid_blocks_and_unknown_languages_do_not_echo_source():
    with pytest.raises(ValueError, match="unbalanced"):
        outline.describe('function f() { "synthetic"', language="js")
    with pytest.raises(ValueError, match="unsupported"):
        outline.describe("synthetic", language="some-other-language")


@pytest.mark.parametrize(
    ("filename", "symbol", "source", "expected"),
    [
        (
            "Client.ts",
            "Client.login",
            "export class Client {\r\n"
            "  login(user: string) {\r\n"
            "    const accessToken: string = `id:${`synthetic-token`}`\r\n"
            "    const label = 'retained'\r\n"
            "    return label\r\n"
            "  }\r\n"
            "  other() { return false; }\r\n"
            "}\r\n",
            "login(user: string)",
        ),
        (
            "Client.java",
            "Client.constructor",
            "public class Client {\n"
            "  public Client(String name) {\n"
            '    String clientSecret = "synthetic-token";\n'
            '    this.name = "retained";\n'
            "  }\n"
            "  public void other() {}\n"
            "}\n",
            "public Client(String name)",
        ),
    ],
)
def test_cli_recalls_masked_symbol_after_removing_the_source(
    tmp_path, filename, symbol, source, expected
):
    launcher = pathlib.Path(__file__).resolve().parents[1] / "bin/token-saver"
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("TOKEN_SAVER_")
    }
    for key in ("HOME", "USERPROFILE", "APPDATA"):
        env[key] = str(tmp_path)
    env["TOKEN_SAVER_DB_DIR"] = str(tmp_path / "data")
    (tmp_path / ".token-saver.json").write_text("{}", encoding="utf-8")

    def run(*args):
        return subprocess.run(  # noqa: S603 — local CLI and synthetic source.
            [sys.executable, "-I", "-S", str(launcher), *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )

    path = tmp_path / filename
    path.write_bytes(source.encode("utf-8"))
    summary = run("outline", filename, "--remember")
    assert summary.returncode == 0, summary.stderr
    assert symbol in summary.stdout
    direct = run("outline", filename, "--symbol", symbol)
    assert direct.returncode == 0, direct.stderr
    path.unlink()
    context_id = summary.stderr.split()[-1]
    result = run("show", context_id, "--symbol", symbol)
    assert result.returncode == 0, result.stderr
    assert result.stdout.rstrip("\n") == direct.stdout
    assert expected in result.stdout
    assert "retained" in result.stdout
    assert "***" in result.stdout
    assert "other()" not in result.stdout
    assert "synthetic-token" not in result.stdout + summary.stdout
    database = tmp_path / "data/recall/snapshots.sqlite3"
    assert b"synthetic-token" not in database.read_bytes()


def test_jsx_text_and_nested_templates_do_not_consume_the_next_function():
    source = """\
export function View({title}) {
  const hint = `State: ${`nested } value`}`
  return <section>Don't forget {title}</section>
}
export function ready() { return true }
"""
    assert outline.symbol_ranges(source, language="jsx") == {
        "View": [(1, 4)],
        "ready": [(5, 5)],
    }


def test_oversized_token_stream_fails_without_exposing_source():
    with pytest.raises(ValueError, match="too many source tokens"):
        outline.describe(";" * 200_001, language="typescript")
