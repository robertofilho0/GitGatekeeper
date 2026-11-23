from __future__ import annotations

import pytest

from gitgatekeeper.intelligence.analysis import (
    FIX_PATTERN,
    PERF_PATTERN,
    FileCategory,
    categorize,
    extract_definitions,
    has_signal,
    is_formatting_only,
)

C = FileCategory


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/app/main.py", C.SOURCE),
        ("cmd/server/main.go", C.SOURCE),
        ("lib/util.rs", C.SOURCE),
        ("tests/test_x.py", C.TEST),
        ("pkg/thing_test.go", C.TEST),
        ("web/app.spec.ts", C.TEST),
        ("web/app.test.js", C.TEST),
        ("conftest.py", C.TEST),
        ("src/__tests__/a.ts", C.TEST),
        ("README.md", C.DOCS),
        ("docs/guide.txt", C.DOCS),
        ("CHANGELOG", C.DOCS),
        ("LICENSE", C.DOCS),
        ("notes.rst", C.DOCS),
        (".github/workflows/ci.yml", C.CI),
        (".gitlab-ci.yml", C.CI),
        ("Jenkinsfile", C.CI),
        (".circleci/config.yml", C.CI),
        ("pyproject.toml", C.BUILD),
        ("package.json", C.BUILD),
        ("Dockerfile", C.BUILD),
        ("Dockerfile.dev", C.BUILD),
        ("requirements-dev.txt", C.BUILD),
        ("Makefile", C.BUILD),
        ("go.mod", C.BUILD),
        ("api/composer.json", C.BUILD),
        ("api/composer.lock", C.BUILD),
        ("Gemfile", C.BUILD),
        ("Gemfile.lock", C.BUILD),
        ("mix.exs", C.BUILD),
        ("docker/nginx/default.conf", C.CONFIG),
        ("web/vite.config.ts", C.CONFIG),
        ("eslint.config.js", C.CONFIG),
        ("jest.config.mjs", C.CONFIG),
        (".eslintrc.cjs", C.CONFIG),
        (".prettierrc", C.CONFIG),
        ("web/tsconfig.app.json", C.CONFIG),
        ("src/config.ts", C.SOURCE),
        ("src/app.config.service.ts", C.SOURCE),
        ("my.cnf", C.CONFIG),
        ("app.properties", C.CONFIG),
        ("deploy/app.service", C.CONFIG),
        ("pubspec.yaml", C.BUILD),
        ("bun.lockb", C.BUILD),
        (".gitignore", C.CONFIG),
        ("config/projects.yaml", C.CONFIG),
        (".env.example", C.CONFIG),
        ("settings.ini", C.CONFIG),
    ],
)
def test_categorize(path: str, expected: FileCategory) -> None:
    assert categorize(path) is expected


def test_precedence_ci_over_config_and_test_over_docs() -> None:
    assert categorize(".github/workflows/test.yaml") is C.CI
    assert categorize("tests/README.md") is C.TEST
    assert categorize("docs/config.yaml") is C.DOCS


def test_categorize_is_case_insensitive() -> None:
    assert categorize("Docs/Guide.TXT") is C.DOCS
    assert categorize("README.MD") is C.DOCS


@pytest.mark.parametrize(
    ("line", "kind", "name"),
    [
        ("def run(x):", "function", "run"),
        ("async def go():", "function", "go"),
        ("    def method(self):", "function", "method"),
        ("class Foo:", "class", "Foo"),
        ("class Foo(Base):", "class", "Foo"),
        ("function render(a) {", "function", "render"),
        ("export async function load() {", "function", "load"),
        ("export default class View {", "class", "View"),
        ("const add = (a, b) => a + b", "function", "add"),
        ("export const f = async x => x", "function", "f"),
        ("func (s *Server) Start() error {", "function", "Start"),
        ("func main() {", "function", "main"),
        ("type Config struct {", "type", "Config"),
        ("pub fn parse(x: &str) {", "function", "parse"),
        ("pub(crate) async fn fetch() {", "function", "fetch"),
        ("pub struct Point {", "type", "Point"),
        ("enum Kind {", "type", "Kind"),
    ],
)
def test_extract_definitions(line: str, kind: str, name: str) -> None:
    (found,) = extract_definitions([line])
    assert (found.kind, found.name) == (kind, name)


@pytest.mark.parametrize(
    "line",
    [
        "x = 1",
        "# def commented():",
        "    return define(x)",
        "default = 3",
        "classify(x)",
        "print('def not_code():')",
        "",
    ],
)
def test_extract_definitions_ignores_non_definitions(line: str) -> None:
    assert extract_definitions([line]) == []


def test_extract_definitions_dedupes_and_keeps_order() -> None:
    names = [d.name for d in extract_definitions(["def b():", "def a():", "def b():"])]
    assert names == ["b", "a"]


def test_definition_visibility_and_indent() -> None:
    private, public = extract_definitions(["    def _hidden():", "def shown():"])
    assert not private.is_public and private.indent == 4
    assert public.is_public and public.indent == 0


@pytest.mark.parametrize(
    "line",
    [
        "# fix crash on empty input",
        "handle the Regression here",
        "// workaround for race condition",
        "bug fixed",
        "off-by-one error",
        "closes a leak",
    ],
)
def test_fix_signal(line: str) -> None:
    assert has_signal([line], FIX_PATTERN)


@pytest.mark.parametrize(
    "line",
    ["prefix = 1", "debugger()", "bugle()", "fixture = 1", "leakage = 2", "x"],
)
def test_fix_signal_needs_whole_words(line: str) -> None:
    assert not has_signal([line], FIX_PATTERN)


@pytest.mark.parametrize(
    "line",
    [
        "# optimize loop",
        "@lru_cache",
        "speed up lookup",
        "performance tweak",
        "memoize",
    ],
)
def test_perf_signal(line: str) -> None:
    assert has_signal([line], PERF_PATTERN)


def test_no_signal_in_empty_input() -> None:
    assert not has_signal([], FIX_PATTERN)


@pytest.mark.parametrize(
    ("added", "removed", "expected"),
    [
        (["    x = 1"], ["x = 1"], True),
        (["a = f(1,", "      2)"], ["a = f(1, 2)"], True),
        (["x = 1"], ["x = 2"], False),
        ([], [], False),
        (["x"], [], False),
        ([""], [], True),  # a blank line is only whitespace
    ],
)
def test_is_formatting_only(
    added: list[str], removed: list[str], expected: bool
) -> None:
    assert is_formatting_only(added, removed) is expected
