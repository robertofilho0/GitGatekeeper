"""Messages that name what changed, using local evidence only."""

from __future__ import annotations

from dataclasses import replace

from gitgatekeeper.core import CommitEngine, Outcome
from gitgatekeeper.git import ChangeType, DiffSummary, FileDiff
from gitgatekeeper.intelligence import (
    CommitType,
    RuleBasedGenerator,
    validate_message,
)
from gitgatekeeper.intelligence.profile import (
    ModuleRule,
    ProjectProfile,
    detect_profile,
)

from .conftest import RepoFactory
from .diff_helpers import commit_all, fd, write

A, M, D = ChangeType.ADDED, ChangeType.MODIFIED, ChangeType.DELETED
PROFILE = ProjectProfile(python_packages=frozenset({"gitgatekeeper"}))


def gen(*files: FileDiff, profile: ProjectProfile | None = None):
    message = RuleBasedGenerator(profile=profile).generate(DiffSummary(tuple(files)))
    assert validate_message(message.text) == [], message.text
    return message


def touched(f: FileDiff, *names: str) -> FileDiff:
    return replace(f, touched=tuple(names))


def test_new_file_is_named_by_its_class() -> None:
    m = gen(
        fd(
            "src/ActivityService.php",
            A,
            add=["final class ActivityService", "{", "    public function x() {}"],
        )
    )
    assert m.header == "feat: add ActivityService"


def test_new_file_without_classes_keeps_the_file_name() -> None:
    m = gen(fd("src/core.py", A, add=["def run():", "    pass"]))
    assert m.header == "feat: add core"


def test_modified_file_names_the_touched_definitions() -> None:
    f = touched(
        fd("src/cart.py", M, add=["    return 42"], rem=["    return 1"]),
        "Cart.total",
        "helper",
    )
    m = gen(f)
    assert m.header == "refactor: update Cart.total and helper"


def test_fix_keyword_keeps_specific_targets() -> None:
    f = touched(
        fd("src/cart.py", M, add=["# fix crash on empty cart"], rem=["x"]),
        "Cart.total",
    )
    m = gen(f)
    assert m.type is CommitType.FIX
    assert m.header == "fix: update Cart.total"


def test_stylesheet_is_named_by_its_selectors() -> None:
    m = gen(
        fd(
            "style.css",
            M,
            add=[".heatmap-cell {", "  width: 12px;", "}", ".stats dt {", "}"],
            rem=[".old {"],
        )
    )
    assert m.header.endswith("update heatmap-cell and stats styles")


def test_new_stylesheet_with_many_selectors_counts_the_rest() -> None:
    selectors = [f".c{i}-x {{" for i in range(6)]
    m = gen(fd("a.css", A, add=selectors))
    assert m.header == "feat: add c0 and c1 and 4 more styles"


def test_stylesheet_without_selectors_falls_back_to_the_name() -> None:
    m = gen(fd("site.css", M, add=["  color: red;"], rem=["  color: blue;"]))
    assert "site styles" in m.header


def test_modified_docs_name_the_sections() -> None:
    m = gen(
        fd(
            "README.md",
            M,
            add=["## Testes", "texto", "### Calendário de constância"],
            rem=["x"],
        )
    )
    assert m.type is CommitType.DOCS
    assert m.header == "docs: document Testes and Calendário de constância sections"


def test_docs_suffix_agrees_with_the_number_of_sections() -> None:
    one = gen(fd("README.md", M, add=["## Testes"], rem=["x"]))
    assert one.header == "docs: document Testes section"
    many = gen(
        fd("README.md", M, add=[f"## S{i}" for i in range(6)], rem=["x"]),
    )
    assert many.header.endswith(" more sections")
    assert " 1 more sections" not in many.header


def _mig(
    name: str, status=A, body=("public function up() {}", "public function down() {}")
):
    return fd(f"database/migrations/{name}", status, add=list(body), rem=[])


def test_migrations_are_named_by_file_not_by_up_and_down() -> None:
    m = gen(
        _mig("2026_11_01_000001_create_orders_table.php"),
        _mig("2026_11_01_000002_create_payments_table.php"),
    )
    assert m.type is CommitType.FEAT
    assert m.header == "feat(database): add orders table and payments table migrations"


def test_a_single_migration_is_singular_and_a_leading_add_is_not_repeated() -> None:
    one = gen(_mig("2026_11_02_000000_add_status_to_orders.php"))
    assert one.header == "feat(database): add status to orders migration"
    assert "up" not in one.subject.split()


def test_many_migrations_count_the_rest_in_the_plural() -> None:
    names = [f"2026_11_03_00000{i}_create_t{i}_table.php" for i in range(1, 6)]
    m = gen(*[_mig(n) for n in names])
    assert m.header.endswith("and 2 more migrations"), m.header


def test_a_numbered_migration_without_timestamp_keeps_its_name() -> None:
    m = gen(_mig("0001_initial.py", body=("class Migration: pass",)))
    assert "initial migration" in m.header


def test_non_migration_files_in_the_same_commit_keep_the_normal_naming() -> None:
    m = gen(
        _mig("2026_11_01_000001_create_orders_table.php"),
        fd("app/Models/Order.php", A, add=["class Order {}"], rem=[]),
    )
    assert "migration" not in m.header


def test_type_declaration_files_drop_the_dot_d() -> None:
    m = gen(fd("web/src/api/schema.d.ts", M, add=["export type A = 1"], rem=["x"]))
    assert "schema.d" not in m.header
    assert "schema" in m.header


def test_tool_config_files_are_chore_not_feat() -> None:
    m = gen(
        fd("web/vite.config.ts", A, add=["export default {}"], rem=[]),
        fd("web/eslint.config.js", A, add=["export default []"], rem=[]),
    )
    assert m.type is CommitType.CHORE
    assert "vite.config.ts" in m.header


def test_one_remaining_section_is_singular() -> None:
    names = ("Alpha section here", "Beta section here", "Gamma section here")
    adds = [f"## {name}" for name in names]
    m = gen(fd("README.md", M, add=adds, rem=["x"]))
    assert m.header.endswith("and 1 more section"), m.header
    assert "1 more sections" not in m.header


def test_conf_files_are_config_and_keep_their_extension() -> None:
    m = gen(fd("docker/nginx/default.conf", M, add=["listen 80;"], rem=["x"]))
    assert m.type is CommitType.CHORE
    assert "default.conf" in m.header


def test_camel_case_test_names_do_not_repeat_the_word_test() -> None:
    m = gen(fd("tests/Feature/InvoiceTest.php", M, add=["a"], rem=["b"]))
    assert m.type is CommitType.TEST
    assert "InvoiceTest" not in m.header
    assert m.header.endswith("Invoice tests"), m.header


def test_composer_manifest_and_lock_are_a_build_change_not_a_refactor() -> None:
    lock = fd(
        "api/composer.lock",
        M,
        add=["a"] * 5,
        rem=[f"line {i}" for i in range(80)],
    )
    manifest = fd("api/composer.json", M, add=['"x": 1'], rem=['"y": 2'])
    m = gen(manifest, lock)
    assert m.type is CommitType.BUILD
    assert m.header.startswith("build")


def test_new_docs_and_title_only_changes_stay_plain() -> None:
    assert gen(fd("README.md", A, add=["# hi", "## Uso"])).header == (
        "docs: add README.md"
    )
    assert gen(fd("README.md", M, add=["# New title"], rem=["# Old"])).header == (
        "docs: update README.md"
    )


def test_biggest_change_names_the_commit() -> None:
    small = fd("src/Small.php", A, add=["class Small {}"])
    big = fd("src/Big.php", A, add=["class Big {}"] + ["x"] * 50)
    assert gen(small, big).header == "feat: add Big and Small"


def test_scope_comes_from_the_dominant_module() -> None:
    core = fd("src/gitgatekeeper/core/a.py", A, add=["x"] * 20)
    git_ = fd("src/gitgatekeeper/git/b.py", A, add=["x"] * 3)
    assert gen(core, git_, profile=PROFILE).scope == "core"


def test_no_scope_when_no_module_dominates() -> None:
    a = fd("src/gitgatekeeper/core/a.py", A, add=["x"] * 10)
    b = fd("src/gitgatekeeper/git/b.py", A, add=["x"] * 10)
    assert gen(a, b, profile=PROFILE).scope is None


def test_flat_layout_scope_comes_from_the_file_name() -> None:
    m = gen(fd("src/ActivityService.php", M, add=["x"], rem=["y"]), profile=PROFILE)
    assert m.scope == "activity"


def test_user_modules_decide_the_scope() -> None:
    profile = ProjectProfile(rules=(ModuleRule("payments", ("src/billing",)),))
    m = gen(fd("src/billing/x.py", A, add=["x"]), profile=profile)
    assert m.scope == "payments"


def test_without_a_profile_the_scope_is_the_old_directory_rule() -> None:
    m = gen(fd("src/gitgatekeeper/core/a.py", A, add=["x"]))
    assert m.scope == "core"


def test_docs_and_tests_keep_directory_based_scope() -> None:
    assert gen(fd("tests/test_x.py", A, add=["x"]), profile=PROFILE).scope is None
    assert gen(fd("README.md", A, add=["x"]), profile=PROFILE).scope is None


def test_body_lists_identifiers_per_file() -> None:
    m = gen(
        fd(
            "src/Cart.php",
            A,
            add=["class Cart {", "  public function total() {}", "}"],
        ),
        touched(fd("src/Order.php", M, add=["x"], rem=["y"]), "Order.pay"),
        fd("style.css", M, add=[".cart {", "}"], rem=["z"]),
    )
    assert "- added src/Cart.php (+3/-0): Cart, total" in m.body
    assert "- modified src/Order.php (+1/-1): Order.pay" in m.body
    assert "- modified style.css (+2/-1): cart" in m.body


def test_body_marks_overflow_and_stays_short() -> None:
    names = [f"f{i}" for i in range(9)]
    f = touched(fd("src/a.py", M, add=["x"], rem=["y"]), *names)
    m = gen(f, fd("src/b.py", M, add=["x"], rem=["y"]))
    assert "f0, f1, f2, f3, f4 and 4 more" in m.body
    assert all(len(line) <= 100 for line in m.body.splitlines())


def test_single_file_with_many_names_gets_a_body() -> None:
    few = touched(fd("src/a.py", M, add=["x"], rem=["y"]), "a", "b")
    many = touched(fd("src/a.py", M, add=["x"], rem=["y"]), "a", "b", "c", "d")
    assert gen(few).body == ""
    assert "a, b, c, d" in gen(many).body


def test_deleted_file_body_names_what_was_removed() -> None:
    m = gen(
        fd("src/old.py", D, rem=["def gone():", "    pass"]),
        fd("src/new.py", A, add=["x"]),
    )
    assert "- deleted src/old.py (+0/-2): gone" in m.body


def test_sensitive_and_unread_files_never_get_details() -> None:
    m = gen(
        fd("src/a.py", M, add=["x"], rem=["y"], content=False),
        fd("src/b.py", A, add=["def b(): pass"], sensitive=True),
    )
    assert all(line.endswith(")") for line in m.body.splitlines())


# -- end to end with a real repository and the engine -----------------------------


def run_engine(repo, **kw):
    engine = CommitEngine(
        lock_dir=repo.parent / "locks",
        dry_run=True,
        generator_for=lambda root: RuleBasedGenerator(profile=detect_profile(root)),
        **kw,
    )
    return engine.run(repo)


def test_engine_message_names_the_changed_method(make_repo: RepoFactory) -> None:
    repo = make_repo("r")
    write(
        repo,
        "cart.py",
        "class Cart:\n    def total(self):\n        return 1\n\n"
        "    def add(self, i):\n        return i\n",
    )
    commit_all(repo)
    write(
        repo,
        "cart.py",
        "class Cart:\n    def total(self):\n        return 2\n\n"
        "    def add(self, i):\n        return i\n",
    )
    result = run_engine(repo)
    assert result.outcome is Outcome.DRY_RUN
    assert result.message is not None
    assert result.message.header.endswith("Cart.total")


def test_engine_falls_back_when_the_generator_factory_fails(
    make_repo: RepoFactory,
) -> None:
    repo = make_repo("r")
    write(repo, "a.py", "def a():\n    return 1\n")

    def boom(root):
        raise RuntimeError("broken profile")

    engine = CommitEngine(
        lock_dir=repo.parent / "locks", dry_run=True, generator_for=boom
    )
    result = engine.run(repo)
    assert result.outcome is Outcome.DRY_RUN
    assert result.message is not None
    assert result.message.header == "feat: add a"


# -- comments and naming -------------------------------------------------------


def test_comment_only_change_is_docs_not_feat() -> None:
    m = gen(fd("style.css", M, add=["/* teste do GitGatekeeper */"]))
    assert m.type is CommitType.DOCS
    assert m.header == "docs: update comments in style.css"
    assert "only comments changed" in m.reasons


def test_comment_only_change_in_code_files() -> None:
    m = gen(
        fd("src/a.py", M, add=["# explains why"], rem=["# old note"]),
        fd("src/b.php", M, add=["// note", "/**", " * Docblock", " */"]),
    )
    assert m.header == "docs: update comments in b.php and a.py"


def test_comment_with_a_fix_word_is_still_docs() -> None:
    m = gen(fd("src/a.py", M, add=["# fix for the crash described in #12"]))
    assert m.type is CommitType.DOCS


def test_code_next_to_a_comment_is_not_comment_only() -> None:
    m = gen(fd("src/a.py", M, add=["# note", "x = 1"]))
    assert m.type is not CommitType.DOCS


def test_stylesheet_id_selector_is_not_a_comment() -> None:
    m = gen(fd("style.css", M, add=["#main { color: red; }"]))
    assert m.type is not CommitType.DOCS


def test_python_star_args_are_not_comments() -> None:
    m = gen(fd("src/a.py", M, add=["*rest, last = items"]))
    assert m.type is not CommitType.DOCS


def test_many_files_with_comment_changes_are_counted() -> None:
    files = [fd(f"src/f{i}.py", M, add=["# c"]) for i in range(4)]
    assert gen(*files).header == "docs: update comments in f0.py and f1.py and 2 more"


def test_a_stylesheet_called_style_does_not_repeat_itself() -> None:
    m = gen(fd("style.css", M, add=["  color: red;"], rem=["  color: blue;"]))
    assert m.header.endswith("update style")
    assert "style styles" not in m.header


def test_few_selectors_keep_their_full_names() -> None:
    m = gen(fd("style.css", M, add=[".teste-gitgatekeeper { color: red; }"]))
    assert m.header == "feat: update teste-gitgatekeeper styles"


def test_many_selectors_are_grouped_by_prefix() -> None:
    selectors = [".heatmap-cell {", ".heatmap-col {", ".heatmap-legend {", ".stats {"]
    m = gen(fd("style.css", M, add=selectors, rem=["x"]))
    assert m.header.endswith("update heatmap and stats styles")
