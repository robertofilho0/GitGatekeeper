"""Splitting changes into groups (pure function)."""

from __future__ import annotations

import pytest

from gitgatekeeper.core.grouping import MAX_GROUPS, group_paths, kind_of


def module_of(path: str) -> str | None:
    parts = path.split("/")
    return parts[1] if len(parts) > 2 and parts[0] in {"src", "tests"} else None


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("README.md", "docs"),
        ("docs/guide.rst", "docs"),
        ("notes.txt", "code"),
        ("docs/notes.txt", "docs"),
        ("pyproject.toml", "config"),
        (".github/workflows/ci.yml", "config"),
        ("requirements-dev.txt", "config"),
        ("config/app.yaml", "config"),
        ("src/app.py", "code"),
        ("tests/test_app.py", "code"),
    ],
)
def test_kind_of(path: str, kind: str) -> None:
    assert kind_of(path) == kind


def test_module_code_and_its_tests_stay_together() -> None:
    groups = group_paths(
        ["src/billing/a.py", "tests/billing/test_a.py", "src/users/b.py"], module_of
    )
    assert groups == [
        ("src/billing/a.py", "tests/billing/test_a.py"),
        ("src/users/b.py",),
    ]


def test_docs_and_config_get_their_own_groups_last() -> None:
    groups = group_paths(
        ["pyproject.toml", "README.md", "src/billing/a.py", "src/users/b.py"],
        module_of,
    )
    assert groups[-2:] == [("README.md",), ("pyproject.toml",)]
    assert len(groups) == 4


def test_single_group_is_not_split() -> None:
    assert group_paths(["src/billing/a.py", "src/billing/b.py"], module_of) == [
        ("src/billing/a.py", "src/billing/b.py")
    ]


def test_too_many_groups_fall_back_to_one_commit() -> None:
    paths = [f"src/m{i}/x.py" for i in range(MAX_GROUPS + 1)]
    assert group_paths(paths, module_of) == [tuple(sorted(paths))]


def test_is_an_exact_partition_and_deterministic() -> None:
    paths = ["b.md", "src/x/a.py", "src/y/a.py", "setup.cfg", "src/x/b.py"]
    first = group_paths(paths, module_of)
    assert sorted(p for g in first for p in g) == sorted(paths)
    assert group_paths(list(reversed(paths)), module_of) == first


def test_empty() -> None:
    assert group_paths([], module_of) == []


LARAVEL = [
    "SECURITY_AUDIT.md",
    "app/Actions/Pagamentos/RegistrarEstornoAction.php",
    "app/Livewire/Comandas/GerenciarComanda.php",
    "app/Models/CashRegister.php",
    "app/Models/Order.php",
    "app/Models/Payment.php",
    "app/Models/PaymentRefund.php",
    "app/Policies/OrderPolicy.php",
    "database/migrations/2024_01_02_000005_create_payment_refunds.php",
    "database/sql/app_role.sql",
    "database/sql/payment_refunds_up.sql",
    "docs/DB_SECURITY.md",
    "resources/views/livewire/comandas/gerenciar-comanda.blade.php",
    "tests/Feature/DatabaseIntegrityTest.php",
    "tests/Feature/EstornoTest.php",
]


def folder_module(path: str) -> str | None:
    parts = path.split("/")
    return parts[-1] if len(parts) > 1 else None  # every file is its own "module"


def test_layered_project_falls_back_to_broad_areas_not_one_commit() -> None:
    groups = group_paths(LARAVEL, folder_module)
    assert [g[0].split("/")[0] for g in groups] == [
        "database",
        "app",
        "tests",
        "SECURITY_AUDIT.md",
    ]
    assert sorted(p for g in groups for p in g) == sorted(LARAVEL)
    assert "database/sql/app_role.sql" in groups[0]
    assert "resources/views/livewire/comandas/gerenciar-comanda.blade.php" in groups[1]
    assert set(groups[3]) == {"SECURITY_AUDIT.md", "docs/DB_SECURITY.md"}


@pytest.mark.parametrize(
    ("path", "area"),
    [
        ("tests/Feature/EstornoTest.php", "tests"),
        ("app/Tests/Helper.php", "tests"),
        ("src/latest.php", "code"),
        ("src/foo.spec.ts", "tests"),
        ("test_app.py", "tests"),
        ("database/seeders/DemoSeeder.php", "database"),
        ("x/schema.sql", "database"),
        ("app/Models/Order.php", "code"),
        ("README.md", "docs"),
        ("composer.json", "config"),
        ("compose.yaml", "config"),
    ],
)
def test_coarse_kind(path: str, area: str) -> None:
    from gitgatekeeper.core.grouping import coarse_kind

    assert coarse_kind(path) == area


def test_manifest_lockfile_and_tsconfig_travel_together_in_config() -> None:
    paths = [
        ".gitignore",
        "package.json",
        "package-lock.json",
        "tsconfig.json",
        "jest.config.js",
        "docs/StreamGrid API.postman_collection.json",
        "gerar-token.ts",
        "src/api/routes/auth.ts",
    ]
    groups = group_paths(paths, lambda p: p.split("/")[-1].split(".")[0])
    by_area = {g[0]: set(g) for g in groups}
    config = next(g for g in groups if "package.json" in g)
    assert {
        ".gitignore",
        "package-lock.json",
        "tsconfig.json",
        "jest.config.js",
    } <= set(config)
    assert any("docs/StreamGrid API.postman_collection.json" in g for g in groups)
    assert not any(
        "package-lock.json" in g and "gerar-token.ts" in g for g in by_area.values()
    )


def test_placeholder_joins_the_biggest_group_instead_of_its_own_commit() -> None:
    paths = ["src/a/x.py", "src/a/y.py", "src/b/z.py", "public/uploads/.gitkeep"]
    groups = group_paths(paths, module_of)
    assert len(groups) == 2
    assert "public/uploads/.gitkeep" in groups[0]


def test_only_placeholders_still_make_one_commit() -> None:
    assert group_paths(["a/.gitkeep", "b/.keep"], module_of) == [
        ("a/.gitkeep", "b/.keep")
    ]
