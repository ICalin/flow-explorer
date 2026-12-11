"""End-to-end checks on small throwaway git repos. Run: bin/test"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import flow_explorer.describe as describe
from flow_explorer.complexity import decisions
import flow_explorer.split as split
from flow_explorer.graph import _comment_lines, build_graph, diff_line_numbers
from flow_explorer.render import render_html
from flow_explorer.sources import FlowError, _existing_checkouts, local_source, parse_pr_target

BASE_APP = """\
from pkg.helpers import helper, old_helper
LIMIT = 10

def entry():
    helper()
    old_helper()
    return LIMIT

def untouched():
    return 1
"""

BASE_HELPERS = """\
def helper():
    return 1

def old_helper():
    return 2
"""


def git(cwd: Path, *args: str) -> str:
    env = [
        "-c", "user.email=t@example.com", "-c", "user.name=t",
        "-c", "init.defaultBranch=main",
    ]
    result = subprocess.run(
        ["git", *env, "-C", str(cwd), *args],
        capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


class RepoCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        self.write("pyproject.toml", "")
        self.write("pkg/__init__.py", "")
        self.write("pkg/app.py", BASE_APP)
        self.write("pkg/helpers.py", BASE_HELPERS)
        self.commit("base")

    def write(self, path: str, text: str, repo: Path | None = None) -> None:
        target = (repo or self.repo) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def commit(self, message: str) -> None:
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", message)

    def graph(self, path: Path | None = None, **options) -> dict:
        return build_graph(local_source(str(path or self.repo), "main"), **options)

    def statuses(self, graph: dict) -> dict[str, str]:
        return {node["qual"]: node["status"] for node in graph["nodes"].values()}

    def tree(self, graph: dict) -> dict[str, list[str]]:
        names = {row["key"]: graph["nodes"][row["id"]]["qual"] for row in graph["rows"]}
        tree: dict[str, list[str]] = {}
        for row in graph["rows"]:
            if row["parent"] is not None:
                tree.setdefault(names[row["parent"]], []).append(names[row["key"]])
        return tree


class UncommittedChanges(RepoCase):
    def test_no_changes_gives_an_empty_tree(self) -> None:
        self.assertEqual(self.graph()["rows"], [])

    def test_uncommitted_edits_and_new_files_are_marked(self) -> None:
        self.write(
            "pkg/helpers.py",
            "from pkg.fresh import fresh\n\n"
            "def helper():\n    return fresh()\n\n"
            "def old_helper():\n    return 2\n",
        )
        self.write("pkg/fresh.py", "def fresh():\n    return 3\n")
        statuses = self.statuses(self.graph())
        self.assertEqual(statuses["helper"], "changed")
        self.assertEqual(statuses["fresh"], "added")
        self.assertNotIn("untouched", statuses)

    def test_removed_function_stays_under_its_old_caller(self) -> None:
        self.write(
            "pkg/app.py",
            "from pkg.helpers import helper\nLIMIT = 10\n\n"
            "def entry():\n    helper()\n    return LIMIT\n\n"
            "def untouched():\n    return 1\n",
        )
        self.write("pkg/helpers.py", "def helper():\n    return 1\n")
        graph = self.graph()
        self.assertEqual(self.statuses(graph)["old_helper"], "removed")
        self.assertIn("old_helper", self.tree(graph)["entry"])
        removed = next(
            row for row in graph["rows"]
            if graph["nodes"][row["id"]]["qual"] == "old_helper"
        )
        self.assertEqual(removed["edge"], "removed")

    def test_committed_branch_work_counts_as_a_change(self) -> None:
        git(self.repo, "checkout", "-q", "-b", "feature")
        self.write("pkg/helpers.py", BASE_HELPERS.replace("return 1", "return 9"))
        self.commit("edit")
        self.assertEqual(self.statuses(self.graph())["helper"], "changed")


class CheckoutKinds(RepoCase):
    def test_main_checkout_is_labelled_and_linked(self) -> None:
        self.write("pkg/helpers.py", BASE_HELPERS.replace("return 1", "return 9"))
        graph = self.graph()
        self.assertEqual(graph["source"]["checkout"], "main")
        node = graph["nodes"]["pkg/helpers.py::helper"]
        self.assertIn(str(self.repo), node["editor_url"])

    def test_worktree_is_labelled_and_links_to_its_own_folder(self) -> None:
        other = self.tmp / "other"
        git(self.repo, "worktree", "add", "-q", "-b", "feature", str(other))
        self.write("pkg/helpers.py", BASE_HELPERS.replace("return 1", "return 9"), other)
        graph = self.graph(other)
        self.assertEqual(graph["source"]["checkout"], "worktree")
        self.assertEqual(graph["source"]["root"], str(other))
        node = graph["nodes"]["pkg/helpers.py::helper"]
        self.assertIn(str(other), node["editor_url"])
        self.assertNotIn(str(self.repo), node["editor_url"])


class CallResolution(RepoCase):
    def change(self, path: str, text: str) -> dict:
        self.write(path, text)
        return self.graph()

    def test_inherited_method_called_on_a_variable(self) -> None:
        self.write(
            "pkg/shapes.py",
            "class Base:\n    def area(self):\n        return 1\n\n"
            "class Square(Base):\n    pass\n",
        )
        self.commit("shapes")
        self.write(
            "pkg/use.py",
            "from pkg.shapes import Square\n\n"
            "def run():\n    square = Square()\n    return square.area()\n",
        )
        self.write(
            "pkg/shapes.py",
            "class Base:\n    def area(self):\n        return 2\n\n"
            "class Square(Base):\n    pass\n",
        )
        self.assertIn("Base.area", self.tree(self.graph())["run"])

    def test_closure_sees_the_outer_variable_type(self) -> None:
        self.write("pkg/tool.py", "class Tool:\n    def use(self):\n        return 1\n")
        self.write(
            "pkg/outer.py",
            "from pkg.tool import Tool\n\ndef outer():\n    tool = Tool()\n"
            "    def inner():\n        return tool.use()\n    return inner()\n",
        )
        self.commit("closure")
        self.write("pkg/tool.py", "class Tool:\n    def use(self):\n        return 2\n")
        graph = self.graph()
        self.assertEqual(graph["nodes"]["pkg/tool.py::Tool.use"]["status"], "changed")
        self.assertEqual(self.statuses(graph)["Tool.use"], "changed")

    def test_property_read_is_a_call(self) -> None:
        self.write(
            "pkg/prop.py",
            "class Box:\n    @property\n    def size(self):\n        return 1\n\n"
            "    def show(self):\n        return self.size\n",
        )
        self.commit("prop")
        self.write(
            "pkg/prop.py",
            "class Box:\n    @property\n    def size(self):\n        return 2\n\n"
            "    def show(self):\n        return self.size + 1\n",
        )
        self.assertIn("Box.size", self.tree(self.graph())["Box.show"])

    def test_base_method_leads_to_changed_override(self) -> None:
        self.write(
            "pkg/shapes.py",
            "class Base:\n    def name(self):\n        return 'b'\n\n"
            "    def show(self):\n        return self.name()\n\n"
            "class Child(Base):\n    def name(self):\n        return 'c'\n",
        )
        self.commit("override")
        self.write(
            "pkg/shapes.py",
            "class Base:\n    def name(self):\n        return 'b'\n\n"
            "    def show(self):\n        return self.name() + '!'\n\n"
            "class Child(Base):\n    def name(self):\n        return 'changed'\n",
        )
        graph = self.graph()
        self.assertEqual(self.statuses(graph)["Child.name"], "changed")
        self.assertIn("Child.name", self.tree(graph)["Base.name"])

    def test_reexported_function_resolves_to_its_definition(self) -> None:
        self.write("pkg/api.py", "from pkg.helpers import helper\n")
        self.write(
            "pkg/caller.py",
            "from pkg.api import helper\n\ndef caller():\n    return helper()\n",
        )
        self.commit("reexport")
        self.write("pkg/helpers.py", BASE_HELPERS.replace("return 1", "return 9"))
        tree = self.tree(self.graph(entry="pkg/caller.py:caller"))
        self.assertEqual(tree["caller"], ["helper"])

    def test_stdlib_name_does_not_match_a_repo_file(self) -> None:
        self.write("pkg/json.py", "def dumps():\n    return 1\n")
        graph = self.change(
            "pkg/use_json.py", "import json\n\ndef run():\n    return json.dumps({})\n"
        )
        self.assertEqual(self.tree(graph).get("run", []), [])


class Callers(RepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.write("pkg/low.py", "def low():\n    return 1\n")
        self.write(
            "pkg/mid.py",
            "from pkg.low import low\n\ndef mid():\n    return low()\n",
        )
        self.write(
            "pkg/top.py",
            "from pkg.mid import mid\n\ndef top():\n    return mid()\n",
        )
        self.commit("chain")

    def changed_graph(self) -> dict:
        self.write("pkg/low.py", "def low():\n    return 2\n")
        return self.graph()

    def test_callers_of_a_root_are_found_level_by_level(self) -> None:
        graph = self.changed_graph()
        self.assertEqual(
            [(c["id"], c["target"]) for c in graph["callers"]],
            [
                ("pkg/mid.py::mid", "pkg/low.py::low"),
                ("pkg/top.py::top", "pkg/mid.py::mid"),
            ],
        )
        self.assertEqual(graph["nodes"]["pkg/top.py::top"]["status"], "unchanged")

    def test_a_same_named_function_elsewhere_is_not_a_caller(self) -> None:
        self.write("pkg/other.py", "def low():\n    return 9\n\ndef uses():\n    return low()\n")
        self.commit("other")
        graph = self.changed_graph()
        self.assertNotIn("pkg/other.py::uses", [c["id"] for c in graph["callers"]])

    def test_tests_do_not_count_as_callers(self) -> None:
        self.write(
            "pkg/tests/test_low.py",
            "from pkg.low import low\n\ndef test_low():\n    assert low()\n",
        )
        self.commit("test")
        graph = self.changed_graph()
        self.assertNotIn("test_low", " ".join(c["id"] for c in graph["callers"]))

    def test_extra_callers_are_counted_not_drawn(self) -> None:
        for index in range(6):
            self.write(
                f"pkg/use{index}.py",
                f"from pkg.low import low\n\ndef use{index}():\n    return low()\n",
            )
        self.commit("many")
        graph = self.changed_graph()
        direct = [c for c in graph["callers"] if c["target"] == "pkg/low.py::low"]
        self.assertEqual(len(direct), 4)
        self.assertEqual(graph["more_callers"], {"pkg/low.py::low": 3})

    def test_override_is_reached_through_a_call_to_the_base_method(self) -> None:
        self.write(
            "pkg/shapes.py",
            "class Base:\n    def name(self):\n        return 'b'\n\n"
            "class Child(Base):\n    def name(self):\n        return 'c'\n\n"
            "def show(item: Base):\n    return item.name()\n",
        )
        self.commit("shapes")
        self.write(
            "pkg/shapes.py",
            "class Base:\n    def name(self):\n        return 'b'\n\n"
            "class Child(Base):\n    def name(self):\n        return 'new'\n\n"
            "def show(item: Base):\n    return item.name()\n",
        )
        graph = self.graph()
        self.assertIn(
            ("pkg/shapes.py::show", "pkg/shapes.py::Child.name"),
            [(c["id"], c["target"]) for c in graph["callers"]],
        )


class CeleryTasks(RepoCase):
    TASKS = (
        "class Task:\n    pass\n\n"
        "class SendEmail(Task):\n    def run(self):\n        return 1\n\n"
        "def plain_task():\n    return 2\n"
    )

    def setUp(self) -> None:
        super().setUp()
        self.write("pkg/tasks.py", self.TASKS)
        self.write("pkg/view.py", "def view():\n    return 1\n")
        self.commit("tasks")

    def rows_for(self, body: str) -> tuple[dict, dict]:
        self.write(
            "pkg/view.py",
            "from pkg.tasks import SendEmail, plain_task\n\n"
            f"def view():\n{body}\n",
        )
        graph = self.graph()
        rows = {graph["nodes"][row["id"]]["qual"]: row for row in graph["rows"]}
        return graph, rows

    def test_task_class_points_at_its_run_method(self) -> None:
        _, rows = self.rows_for("    SendEmail.delay()\n    return 1")
        self.assertEqual(rows["SendEmail.run"]["kind"], "task")

    def test_task_registered_under_its_own_name(self) -> None:
        self.write(
            "pkg/registered.py",
            "from pkg.celery import app\n\n"
            "class Notify:\n    def run(self):\n        return 1\n\n"
            "Notify = app.register_task(Notify())\n",
        )
        self.commit("registered")
        self.write(
            "pkg/view.py",
            "from pkg.registered import Notify\n\ndef view():\n    return Notify.delay()\n",
        )
        graph = self.graph()
        rows = {graph["nodes"][row["id"]]["qual"]: row for row in graph["rows"]}
        self.assertEqual(rows["Notify.run"]["kind"], "task")

    def test_task_registered_under_another_name(self) -> None:
        self.write(
            "pkg/registered.py",
            "from pkg.celery import app\n\n"
            "class NotifyTask:\n    def run(self):\n        return 1\n\n"
            "notify_task = app.register_task(NotifyTask())\n",
        )
        self.commit("registered")
        self.write(
            "pkg/view.py",
            "from pkg.registered import notify_task\n\n"
            "def view():\n    return notify_task.apply_async()\n",
        )
        graph = self.graph()
        rows = {graph["nodes"][row["id"]]["qual"]: row for row in graph["rows"]}
        self.assertEqual(rows["NotifyTask.run"]["kind"], "task")

    def test_task_function_and_apply_async(self) -> None:
        _, rows = self.rows_for("    plain_task.apply_async()\n    return 1")
        self.assertEqual(rows["plain_task"]["kind"], "task")

    def test_task_started_inside_a_lambda(self) -> None:
        _, rows = self.rows_for("    return run_later(lambda: SendEmail.delay())")
        self.assertEqual(rows["SendEmail.run"]["kind"], "task")

    def test_unchanged_task_shows_without_the_neighbours_toggle(self) -> None:
        _, rows = self.rows_for("    SendEmail.delay()\n    return 1")
        self.assertFalse(rows["SendEmail.run"]["neighbour"])

    def test_delay_on_something_unknown_adds_nothing(self) -> None:
        _, rows = self.rows_for("    something.delay()\n    return 1")
        self.assertEqual(list(rows), ["view"])

    def test_a_task_is_a_caller_of_what_it_starts(self) -> None:
        self.write(
            "pkg/view.py",
            "from pkg.tasks import plain_task\n\ndef view():\n    return plain_task.delay()\n",
        )
        self.commit("view")
        self.write("pkg/tasks.py", self.TASKS.replace("return 2", "return 3"))
        graph = self.graph()
        self.assertIn(
            ("pkg/view.py::view", "pkg/tasks.py::plain_task"),
            [(c["id"], c["target"]) for c in graph["callers"]],
        )


class Descriptions(RepoCase):
    def setUp(self) -> None:
        super().setUp()
        cache = tempfile.TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        original = describe.CACHE_DIR
        describe.CACHE_DIR = Path(cache.name)
        self.addCleanup(setattr, describe, "CACHE_DIR", original)
        self.write("pkg/helpers.py", BASE_HELPERS.replace("return 1", "return 9"))
        self.source = local_source(str(self.repo), "main")
        self.prompts: list[str] = []

    def fake_model(self, prompt: str) -> dict:
        self.prompts.append(prompt)
        return {
            "summary": "Helper now returns nine.",
            "notes": [
                {"id": "pkg/helpers.py::helper", "text": "Returns nine.", "important": True},
                {"id": "pkg/made/up.py::ghost", "text": "Not real.", "important": True},
            ],
        }

    def describe(self) -> dict:
        graph = build_graph(self.source)
        describe.describe_changes(self.source, graph, self.fake_model)
        return describe.cached_descriptions(self.source, build_graph(self.source))

    def test_nothing_is_saved_until_asked(self) -> None:
        graph = build_graph(self.source)
        self.assertEqual(
            describe.cached_descriptions(self.source, graph), {"summary": None, "notes": {}}
        )

    def test_notes_are_saved_and_unknown_ids_are_dropped(self) -> None:
        found = self.describe()
        self.assertEqual(found["summary"], "Helper now returns nine.")
        self.assertEqual(
            found["notes"],
            {"pkg/helpers.py::helper": {"text": "Returns nine.", "important": True}},
        )

    def test_the_prompt_holds_the_diff(self) -> None:
        self.describe()
        self.assertIn("+    return 9", self.prompts[0])

    def test_unchanged_code_does_not_ask_again(self) -> None:
        self.describe()
        self.describe()
        self.assertEqual(len(self.prompts), 1)

    def test_changed_code_asks_again(self) -> None:
        self.describe()
        self.write("pkg/helpers.py", BASE_HELPERS.replace("return 1", "return 8"))
        self.source = local_source(str(self.repo), "main")
        self.assertEqual(
            describe.cached_descriptions(self.source, build_graph(self.source))["summary"], None
        )
        self.describe()
        self.assertEqual(len(self.prompts), 2)

    def test_long_notes_are_cut(self) -> None:
        graph = build_graph(self.source)
        long_text = "word " * 100
        describe.describe_changes(
            self.source,
            graph,
            lambda _: {
                "summary": "s",
                "notes": [
                    {"id": "pkg/helpers.py::helper", "text": long_text, "important": False}
                ],
            },
        )
        note = describe.cached_descriptions(self.source, graph)["notes"]["pkg/helpers.py::helper"]
        self.assertLessEqual(len(note["text"]), describe.MAX_NOTE_CHARS)


class ReviewDigest(RepoCase):
    def test_digest_changes_only_when_the_function_does(self) -> None:
        self.write("pkg/helpers.py", BASE_HELPERS.replace("return 1", "return 9"))
        first = self.graph()["nodes"]["pkg/helpers.py::helper"]["digest"]
        self.assertEqual(self.graph()["nodes"]["pkg/helpers.py::helper"]["digest"], first)
        self.write("pkg/helpers.py", BASE_HELPERS.replace("return 1", "return 8"))
        self.assertNotEqual(self.graph()["nodes"]["pkg/helpers.py::helper"]["digest"], first)


class TypeScript(RepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.write(
            "apps/shop/tsconfig.json",
            '{\n  // the app\n  "compilerOptions": {"paths": {"src/*": ["./src/*"],},},\n}\n',
        )
        self.write(
            "packages/ui/package.json",
            '{"name": "@acme/ui", "exports": {"./v2/*": "./src/v2/*.tsx", ".": "./src/index.ts"}}',
        )
        self.write(
            "packages/ui/src/v2/button.tsx",
            "export function Button() {\n  return <button />\n}\n",
        )
        self.write(
            "packages/ui/src/index.ts", "export { Button as Btn } from './v2/button'\n"
        )
        self.write("apps/shop/src/lib/price.ts", "export const format = (n: number) => `${n}`\n")
        self.write("apps/shop/src/lib/index.ts", "export * from './price'\n")
        self.write(
            "apps/shop/src/card.tsx",
            "import { Button } from '@acme/ui/v2/button'\n"
            "import { Btn } from '@acme/ui'\n"
            "import { format } from 'src/lib'\n"
            "import type { Thing } from 'src/lib/thing'\n\n"
            "export default function Card({ total }: { total: Thing }) {\n"
            "  const onClick = () => format(total)\n"
            "  return <Button onClick={onClick}><Btn /></Button>\n"
            "}\n",
        )
        self.commit("web")

    def graph_tree(self) -> tuple[dict, dict]:
        graph = self.graph()
        return graph, self.tree(graph)

    def test_function_change_is_found_through_jsx_and_nested_handler(self) -> None:
        self.write("apps/shop/src/lib/price.ts", "export const format = (n: number) => `$${n}`\n")
        self.write(
            "apps/shop/src/card.tsx",
            (self.repo / "apps/shop/src/card.tsx").read_text().replace("return <Button", "return <Button id='x'"),
        )
        graph, tree = self.graph_tree()
        self.assertIn("Card.onClick", tree["Card"])
        self.assertEqual(tree["Card.onClick"], ["format"])
        self.assertEqual(graph["nodes"]["apps/shop/src/lib/price.ts::format"]["status"], "changed")

    def test_workspace_package_through_exports_and_barrel_alias(self) -> None:
        self.write(
            "packages/ui/src/v2/button.tsx",
            "export function Button() {\n  return <button type='button' />\n}\n",
        )
        graph = self.graph()
        callers = {(c["id"], c["target"]) for c in graph["callers"]}
        self.assertIn(("apps/shop/src/card.tsx::Card", "packages/ui/src/v2/button.tsx::Button"), callers)

    def test_type_only_import_makes_no_edge(self) -> None:
        self.write("apps/shop/src/lib/thing.ts", "export type Thing = number\n")
        self.commit("thing")
        self.write("apps/shop/src/lib/thing.ts", "export type Thing = string\n")
        graph = self.graph()
        self.assertEqual(graph["rows"], [])
        self.assertEqual(graph["not_shown"]["files_without_symbols"], ["apps/shop/src/lib/thing.ts"])

    def test_added_and_removed_functions(self) -> None:
        self.write(
            "apps/shop/src/lib/price.ts",
            "export const fresh = () => 1\n",
        )
        statuses = self.statuses(self.graph())
        self.assertEqual(statuses["fresh"], "added")
        self.assertEqual(statuses["format"], "removed")

    def test_memo_forward_ref_and_default_export_of_a_const(self) -> None:
        self.write(
            "apps/shop/src/wrapped.tsx",
            "import { memo } from 'react'\nconst Inner = memo(function Inner() { return helper() })\n"
            "function helper() { return 1 }\nexport default Inner\n",
        )
        self.write(
            "apps/shop/src/user.tsx",
            "import Wrapped from './wrapped'\nexport function User() { return <Wrapped /> }\n",
        )
        self.commit("wrapped")
        self.write(
            "apps/shop/src/wrapped.tsx",
            "import { memo } from 'react'\nconst Inner = memo(function Inner() { return helper() })\n"
            "function helper() { return 2 }\nexport default Inner\n",
        )
        graph = self.graph()
        callers = {(c["id"], c["target"]) for c in graph["callers"]}
        self.assertIn(("apps/shop/src/wrapped.tsx::Inner", "apps/shop/src/wrapped.tsx::helper"), callers)
        self.assertIn(("apps/shop/src/user.tsx::User", "apps/shop/src/wrapped.tsx::Inner"), callers)

    def test_dynamic_import_counts_as_a_use(self) -> None:
        self.write("apps/shop/src/late.tsx", "export default function Late() { return 1 }\n")
        self.write(
            "apps/shop/src/host.tsx",
            "import dynamic from 'next/dynamic'\nconst Lazy = dynamic(() => import('./late'))\n"
            "export function Host() { return <Lazy /> }\n",
        )
        self.commit("dynamic")
        self.write("apps/shop/src/late.tsx", "export default function Late() { return 2 }\n")
        callers = {(c["id"], c["target"]) for c in self.graph()["callers"]}
        self.assertIn(("apps/shop/src/host.tsx::Lazy", "apps/shop/src/late.tsx::Late"), callers)

    def test_class_method_and_inherited_method_via_this(self) -> None:
        self.write(
            "apps/shop/src/api.ts",
            "class Base {\n  send() {\n    return 1\n  }\n}\n"
            "export class Api extends Base {\n  load() {\n    return this.send()\n  }\n}\n",
        )
        self.commit("api")
        self.write(
            "apps/shop/src/api.ts",
            "class Base {\n  send() {\n    return 2\n  }\n}\n"
            "export class Api extends Base {\n  load() {\n    return this.send() + 1\n  }\n}\n",
        )
        self.assertIn("Base.send", self.tree(self.graph())["Api.load"])

    def test_a_local_variable_is_not_a_call_to_the_same_named_import(self) -> None:
        self.write(
            "apps/shop/src/shadow.tsx",
            "import { format } from 'src/lib'\n"
            "export function Shadow(format: () => number) { return format() }\n",
        )
        self.commit("shadow")
        self.write("apps/shop/src/lib/price.ts", "export const format = (n: number) => `$${n}`\n")
        callers = [c["id"] for c in self.graph()["callers"]]
        self.assertNotIn("apps/shop/src/shadow.tsx::Shadow", callers)

    def test_test_and_story_files_are_left_out(self) -> None:
        self.write("apps/shop/src/card.test.tsx", "export const test1 = () => 1\n")
        self.write("apps/shop/src/card.stories.tsx", "export const story = () => 1\n")
        graph = self.graph()
        self.assertEqual(graph["rows"], [])
        self.assertEqual(len(graph["not_shown"]["tests"]), 2)

    def test_test_support_packages_are_not_callers(self) -> None:
        self.write(
            "packages/mock-data/src/order.ts",
            "import { format } from '../../../apps/shop/src/lib/price'\n"
            "export function orderMock() { return format(1) }\n",
        )
        self.commit("mocks")
        self.write("apps/shop/src/lib/price.ts", "export const format = (n: number) => `$${n}`\n")
        self.assertNotIn(
            "packages/mock-data/src/order.ts::orderMock",
            [c["id"] for c in self.graph()["callers"]],
        )

    def test_node_views_work_for_typescript(self) -> None:
        self.write("apps/shop/src/lib/price.ts", "export const format = (n: number) => `$${n}`\n")
        graph = self.graph(include_files=True)
        view = graph["nodes"]["apps/shop/src/lib/price.ts::format"]["view"]
        self.assertEqual(view["kind"], "diff")
        self.assertIn("+export const format", view["patch"])


class ClassMethods(RepoCase):
    BUILDER = (
        "class Builder:\n    def build(self):\n        return {value}\n\n"
        "    def unused(self):\n        return {value}\n"
    )

    def setUp(self) -> None:
        super().setUp()
        self.write("pkg/builder.py", self.BUILDER.format(value=1))

    def test_called_method_sits_under_its_caller_only(self) -> None:
        self.write(
            "pkg/use.py",
            "from pkg.builder import Builder\n\n"
            "def run():\n    return Builder().build()\n",
        )
        self.commit("builder")
        self.write(
            "pkg/builder.py",
            self.BUILDER.format(value=1).replace("return 1", "return 2", 1),
        )
        self.write(
            "pkg/use.py",
            "from pkg.builder import Builder\n\n"
            "def run():\n    return Builder().build() + 1\n",
        )
        graph = self.graph()
        tree = self.tree(graph)
        self.assertIn("Builder.build", tree["run"])
        self.assertNotIn("Builder", tree)
        builds = [
            row for row in graph["rows"]
            if graph["nodes"][row["id"]]["qual"] == "Builder.build"
        ]
        self.assertEqual([row["kind"] for row in builds], ["call"])
        self.assertFalse(builds[0]["repeat"])

    def test_method_with_no_seen_caller_stays_under_its_class(self) -> None:
        self.write(
            "pkg/use.py",
            "from pkg.builder import Builder\n\n"
            "def run():\n    return Builder()\n",
        )
        self.commit("builder")
        self.write("pkg/builder.py", self.BUILDER.format(value=2))
        self.write(
            "pkg/use.py",
            "from pkg.builder import Builder\n\n"
            "def run():\n    return [Builder()]\n",
        )
        tree = self.tree(self.graph())
        self.assertIn("Builder", tree["run"])
        self.assertCountEqual(tree["Builder"], ["Builder.build", "Builder.unused"])


class Tree(RepoCase):
    def test_shared_callee_is_expanded_once_and_marked_after(self) -> None:
        self.write(
            "pkg/shared.py",
            "def leaf():\n    return 1\n\ndef shared():\n    return leaf()\n\n"
            "def a():\n    return shared()\n\ndef b():\n    return shared()\n\n"
            "def top():\n    return a() + b()\n",
        )
        graph = self.graph()
        rows = [
            row for row in graph["rows"]
            if graph["nodes"][row["id"]]["qual"] == "shared"
        ]
        self.assertEqual([row["repeat"] for row in rows], [False, True])

    def test_only_the_top_changed_function_is_a_root(self) -> None:
        self.write(
            "pkg/chain.py",
            "def low():\n    return 1\n\ndef mid():\n    return low()\n\n"
            "def top():\n    return mid()\n",
        )
        graph = self.graph()
        roots = [row for row in graph["rows"] if row["parent"] is None]
        self.assertEqual([graph["nodes"][r["id"]]["qual"] for r in roots], ["top"])

    def test_recursion_does_not_loop(self) -> None:
        self.write(
            "pkg/rec.py",
            "def ping(n):\n    return pong(n)\n\ndef pong(n):\n    return ping(n)\n",
        )
        self.assertEqual(len(self.graph()["rows"]), 2)

    def test_test_files_are_left_out_unless_asked(self) -> None:
        self.write("pkg/tests/test_app.py", "def test_x():\n    return 1\n")
        graph = self.graph()
        self.assertEqual(graph["rows"], [])
        self.assertEqual(graph["not_shown"]["tests"], ["pkg/tests/test_app.py"])
        self.assertEqual(len(self.graph(include_tests=True)["rows"]), 1)

    def test_nodes_come_out_in_a_stable_order(self) -> None:
        graph = self.graph(entry="pkg/app.py:entry")
        self.assertEqual(list(graph["nodes"]), sorted(graph["nodes"]))

    def test_entry_shows_unchanged_code(self) -> None:
        graph = self.graph(entry="pkg/app.py:entry")
        self.assertEqual(self.tree(graph)["entry"], ["helper", "old_helper"])


class NodeViews(RepoCase):
    TWO_FUNCTIONS = "def first():\n    return 1\n\ndef second():\n    return 2\n"

    def rebuild(self, graph: dict, node_id: str) -> tuple[str, str]:
        """Rebuild the two file sides the way the plugin page does."""
        node = graph["nodes"][node_id]
        view = node["view"]
        lines = graph["files"][node["file"]][view["text"]].split("\n")
        edited = [*lines[: view["start"]], *view["replacement"], *lines[view["end"] :]]
        real, spliced = "\n".join(lines), "\n".join(edited)
        return (spliced, real) if view["edit_side"] == "old" else (real, spliced)

    def test_patch_shows_only_this_symbol_when_the_file_has_other_changes(self) -> None:
        self.write("pkg/two.py", self.TWO_FUNCTIONS)
        self.commit("two")
        self.write(
            "pkg/two.py",
            "def first():\n    return 'one'\n\ndef second():\n    return 'two'\n",
        )
        graph = self.graph(include_files=True)
        patch = graph["nodes"]["pkg/two.py::first"]["view"]["patch"]
        self.assertIn("+    return 'one'", patch)
        self.assertNotIn("+    return 'two'", patch)

    def test_both_sides_differ_only_inside_the_symbol(self) -> None:
        self.write("pkg/two.py", self.TWO_FUNCTIONS)
        self.commit("two")
        self.write(
            "pkg/two.py",
            "def first():\n    return 'one'\n\ndef second():\n    return 'two'\n",
        )
        graph = self.graph(include_files=True)
        old, new = self.rebuild(graph, "pkg/two.py::first")
        self.assertIn("return 1", old)
        self.assertNotIn("return 1", new)
        self.assertIn("return 'two'", old)
        self.assertEqual(new, (self.repo / "pkg/two.py").read_text())

    def test_added_symbol_is_absent_from_the_old_side(self) -> None:
        self.write("pkg/two.py", self.TWO_FUNCTIONS)
        self.commit("two")
        self.write("pkg/two.py", self.TWO_FUNCTIONS + "\ndef third():\n    return 3\n")
        graph = self.graph(include_files=True)
        old, new = self.rebuild(graph, "pkg/two.py::third")
        self.assertEqual(old.rstrip("\n"), new.split("\ndef third")[0].rstrip("\n"))
        self.assertIn("def third", new)

    def test_removed_symbol_uses_the_base_file(self) -> None:
        self.write(
            "pkg/app.py",
            "from pkg.helpers import helper\nLIMIT = 10\n\n"
            "def entry():\n    helper()\n    return LIMIT\n\n"
            "def untouched():\n    return 1\n",
        )
        self.write("pkg/helpers.py", "def helper():\n    return 1\n")
        graph = self.graph(include_files=True)
        view = graph["nodes"]["pkg/helpers.py::old_helper"]["view"]
        self.assertEqual(view["text"], "base")
        old, new = self.rebuild(graph, "pkg/helpers.py::old_helper")
        self.assertIn("def old_helper", old)
        self.assertNotIn("def old_helper", new)

    def test_unchanged_symbol_points_at_its_lines_in_the_file(self) -> None:
        self.write("pkg/helpers.py", BASE_HELPERS.replace("return 1", "return 9"))
        graph = self.graph(entry="pkg/app.py:entry", include_files=True)
        view = graph["nodes"]["pkg/app.py::entry"]["view"]
        self.assertEqual(view, {"kind": "source", "start": 4, "end": 7})
        self.assertEqual(
            graph["files"]["pkg/app.py"]["head"], (self.repo / "pkg/app.py").read_text()
        )

    def test_files_are_left_out_of_the_standalone_page_data(self) -> None:
        self.write("pkg/helpers.py", BASE_HELPERS.replace("return 1", "return 9"))
        graph = self.graph()
        self.assertEqual(graph["files"], {})
        self.assertNotIn("view", graph["nodes"]["pkg/helpers.py::helper"])


class CommentLines(RepoCase):
    TWO = "def first():\n    a = 1\n    b = 2\n    return a + b\n\ndef second():\n    return 2\n"

    def lines_for(self, text: str, node: str) -> list[dict]:
        self.write("pkg/two.py", self.TWO)
        self.commit("two")
        if text:
            self.write("pkg/two.py", text)
        else:
            (self.repo / "pkg/two.py").unlink()
        graph = self.graph(include_files=True)
        return graph["nodes"][f"pkg/two.py::{node}"]["view"]["comment_lines"]

    def test_added_lines_use_their_real_line_number_on_the_new_side(self) -> None:
        lines = self.lines_for(self.TWO.replace("    b = 2\n", "    b = 2\n    c = 3\n"), "first")
        self.assertEqual(lines, [{"line": 4, "side": "RIGHT", "text": "    c = 3"}])

    def test_line_numbers_stay_real_when_an_earlier_function_grew(self) -> None:
        text = self.TWO.replace("    a = 1\n", "    a = 1\n    z = 0\n").replace("return 2", "return 3")
        lines = self.lines_for(text, "second")
        self.assertEqual(lines, [{"line": 8, "side": "RIGHT", "text": "    return 3"}])

    def test_deletion_only_offers_the_lines_around_it(self) -> None:
        lines = self.lines_for(self.TWO.replace("    b = 2\n", ""), "first")
        self.assertTrue(lines)
        self.assertTrue(all(line["side"] == "RIGHT" for line in lines))
        self.assertIn({"line": 2, "side": "RIGHT", "text": "    a = 1"}, lines)

    def test_removed_function_uses_the_old_side(self) -> None:
        lines = self.lines_for("def first():\n    a = 1\n    b = 2\n    return a + b\n", "second")
        self.assertEqual(
            lines,
            [
                {"line": 6, "side": "LEFT", "text": "def second():"},
                {"line": 7, "side": "LEFT", "text": "    return 2"},
            ],
        )


class Commentable(RepoCase):
    def test_nothing_is_commentable_outside_a_pr(self) -> None:
        self.write("pkg/helpers.py", BASE_HELPERS.replace("return 1", "return 9"))
        view = self.graph(include_files=True)["nodes"]["pkg/helpers.py::helper"]["view"]
        self.assertEqual(view["commentable"], [])

    def test_a_pr_offers_new_side_lines_of_gits_diff(self) -> None:
        git(self.repo, "checkout", "-q", "-b", "feature")
        self.write("pkg/helpers.py", BASE_HELPERS.replace("return 1", "return 9"))
        self.commit("edit")
        source = local_source(str(self.repo), "main")
        source.head_sha = git(self.repo, "rev-parse", "HEAD")
        view = build_graph(source, include_files=True)["nodes"]["pkg/helpers.py::helper"]["view"]
        self.assertIn(["RIGHT", 2], view["commentable"])
        self.assertTrue(all(side == "RIGHT" for side, _ in view["commentable"]))


class TestFiles(RepoCase):
    TEST = "def test_one():\n    assert 1\n\ndef test_two():\n    assert 2\n"

    def setUp(self) -> None:
        super().setUp()
        self.write("pkg/tests/test_app.py", self.TEST)
        self.write("pkg/tests/test_old.py", "def test_old():\n    assert 0\n")
        self.commit("tests")
        self.write("pkg/tests/test_app.py", self.TEST.replace("assert 2", "assert 3"))
        (self.repo / "pkg/tests/test_old.py").unlink()
        self.write("pkg/tests/test_new.py", "def test_new():\n    assert 4\n")

    def rebuild(self, graph: dict, node_id: str) -> tuple[str, str]:
        node = graph["nodes"][node_id]
        view = node["view"]
        lines = graph["files"][node["file"]][view["text"]].split("\n")
        edited = [*lines[: view["start"]], *view["replacement"], *lines[view["end"] :]]
        real, spliced = "\n".join(lines), "\n".join(edited)
        return (spliced, real) if view["edit_side"] == "old" else (real, spliced)

    def test_tests_stay_out_of_the_tree_but_are_listed_as_files(self) -> None:
        graph = self.graph(include_files=True)
        self.assertEqual(graph["rows"], [])
        self.assertEqual(
            graph["test_files"],
            ["pkg/tests/test_app.py::", "pkg/tests/test_new.py::", "pkg/tests/test_old.py::"],
        )
        statuses = [graph["nodes"][node_id]["status"] for node_id in graph["test_files"]]
        self.assertEqual(statuses, ["changed", "added", "removed"])

    def test_other_changed_files_are_listed_as_files_too(self) -> None:
        self.write("api/schema.json", '{"paths": {}}\n')
        self.write("api/requests/Pause Account.bru", "post {\n  url: /pause\n}\n")
        (self.repo / "logo.png").write_bytes(b"\x89PNG\x00\x01")
        graph = self.graph(include_files=True)
        self.assertEqual(
            graph["other_files"], ["api/requests/Pause Account.bru::", "api/schema.json::"]
        )
        self.assertEqual(graph["nodes"]["api/schema.json::"]["status"], "added")
        # A binary file has no lines, so it is only named.
        self.assertIn("logo.png", graph["not_shown"]["other_files"])
        self.assertNotIn("logo.png::", graph["nodes"])

    def test_code_files_with_no_changed_function_are_listed_as_files(self) -> None:
        self.write("pkg/settings.py", "DEBUG = False\n")
        self.commit("settings")
        self.write("pkg/settings.py", "DEBUG = True\nTIMEOUT = 30\n")
        graph = self.graph(include_files=True)
        self.assertEqual(graph["files_without_symbols"], ["pkg/settings.py::"])
        node = graph["nodes"]["pkg/settings.py::"]
        self.assertEqual((node["status"], node["added"], node["removed"]), ("changed", 2, 1))

    def test_both_sides_are_the_whole_old_and_new_file(self) -> None:
        graph = self.graph(include_files=True)
        old, new = self.rebuild(graph, "pkg/tests/test_app.py::")
        self.assertEqual(old, self.TEST)
        self.assertEqual(new, (self.repo / "pkg/tests/test_app.py").read_text())
        old, new = self.rebuild(graph, "pkg/tests/test_new.py::")
        self.assertEqual((old, new), ("", "def test_new():\n    assert 4\n"))
        old, new = self.rebuild(graph, "pkg/tests/test_old.py::")
        self.assertEqual((old, new), ("def test_old():\n    assert 0\n", ""))

    def test_counts_and_patch(self) -> None:
        node = self.graph(include_files=True)["nodes"]["pkg/tests/test_app.py::"]
        self.assertEqual((node["added"], node["removed"]), (1, 1))
        self.assertIn("+    assert 3", node["view"]["patch"])

    def test_not_listed_when_tests_are_in_the_tree_or_for_the_page_file(self) -> None:
        self.assertEqual(self.graph(include_files=True, include_tests=True)["test_files"], [])
        self.assertEqual(self.graph()["test_files"], [])

    def test_a_pr_offers_both_sides_of_gits_diff(self) -> None:
        git(self.repo, "checkout", "-q", "-b", "feature")
        self.commit("feature")
        source = local_source(str(self.repo), "main")
        source.head_sha = git(self.repo, "rev-parse", "HEAD")
        view = build_graph(source, include_files=True)["nodes"]["pkg/tests/test_app.py::"]["view"]
        self.assertIn(["RIGHT", 5], view["commentable"])
        self.assertIn(["LEFT", 5], view["commentable"])


class NewSincePush(RepoCase):
    def setUp(self) -> None:
        super().setUp()
        remote = self.tmp / "remote.git"
        git(self.tmp, "init", "-q", "--bare", str(remote))
        git(self.repo, "remote", "add", "origin", str(remote))
        git(self.repo, "push", "-q", "origin", "main")
        git(self.repo, "checkout", "-q", "-b", "feature")
        self.write("pkg/helpers.py", BASE_HELPERS.replace("return 1", "return 9"))
        self.write("pkg/tests/test_app.py", "def test_a():\n    assert 1\n")
        self.commit("pushed work")
        git(self.repo, "push", "-q", "-u", "origin", "feature")

    def flags(self, **options) -> dict[str, bool]:
        graph = self.graph(include_files=True, **options)
        return {node["qual"]: node["new"] for node in graph["nodes"].values()}

    def test_nothing_is_new_right_after_a_push(self) -> None:
        graph = self.graph(include_files=True)
        self.assertEqual(graph["source"]["pushed"]["ref"], "origin/feature")
        self.assertFalse(any(node["new"] for node in graph["nodes"].values()))

    def test_later_edits_and_new_code_are_new(self) -> None:
        self.write(
            "pkg/helpers.py",
            BASE_HELPERS.replace("return 1", "return 10").replace("return 2", "return 2"),
        )
        self.write("pkg/fresh.py", "def fresh():\n    return 3\n")
        flags = self.flags()
        self.assertTrue(flags["helper"])
        self.assertTrue(flags["fresh"])

    def test_pushed_change_left_alone_is_not_new(self) -> None:
        self.write("pkg/fresh.py", "def fresh():\n    return 3\n")
        flags = self.flags()
        self.assertFalse(flags["helper"])
        self.assertTrue(flags["fresh"])

    def test_committed_but_not_pushed_is_new(self) -> None:
        self.write("pkg/helpers.py", BASE_HELPERS.replace("return 1", "return 11"))
        self.commit("local only")
        self.assertTrue(self.flags()["helper"])

    def test_test_file_changed_since_push_is_new(self) -> None:
        self.write("pkg/tests/test_app.py", "def test_a():\n    assert 2\n")
        self.assertTrue(self.flags()["test_app.py"])

    def test_a_branch_never_pushed_marks_nothing(self) -> None:
        git(self.repo, "checkout", "-q", "-b", "other")
        self.write("pkg/fresh.py", "def fresh():\n    return 3\n")
        graph = self.graph(include_files=True)
        self.assertIsNone(graph["source"]["pushed"])
        self.assertFalse(any(node["new"] for node in graph["nodes"].values()))

    def assert_nothing_pushed(self) -> None:
        self.write("pkg/fresh.py", "def fresh():\n    return 3\n")
        graph = self.graph(include_files=True)
        self.assertIsNone(graph["source"]["pushed"])
        self.assertFalse(any(node["new"] for node in graph["nodes"].values()))

    def test_no_branch_checked_out_marks_nothing(self) -> None:
        git(self.repo, "remote", "set-head", "origin", "main")
        git(self.repo, "checkout", "-q", "--detach", "main")
        self.assert_nothing_pushed()

    def test_a_branch_tracking_the_base_marks_nothing(self) -> None:
        git(self.repo, "checkout", "-q", "-b", "other", "--track", "origin/main")
        self.assert_nothing_pushed()

    def test_an_amended_branch_is_still_a_pushed_one(self) -> None:
        self.write("pkg/helpers.py", BASE_HELPERS.replace("return 1", "return 12"))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "--amend", "--no-edit")
        graph = self.graph(include_files=True)
        self.assertEqual(graph["source"]["pushed"]["ref"], "origin/feature")


class StackedBranches(RepoCase):
    """A branch built on another branch is compared with that branch, not with main."""

    SPEC = "class Spec:\n    name: str = ''\n    size: int = 0\n"

    def setUp(self) -> None:
        super().setUp()
        remote = self.tmp / "remote.git"
        git(self.tmp, "init", "-q", "--bare", str(remote))
        git(self.repo, "remote", "add", "origin", str(remote))
        git(self.repo, "push", "-q", "origin", "main")
        git(self.repo, "checkout", "-q", "-b", "pr1")
        self.write("pkg/spec.py", self.SPEC)
        self.commit("pr1 adds Spec")

    def stack_pr2(self) -> None:
        git(self.repo, "checkout", "-q", "-b", "pr2")
        self.write("pkg/spec.py", self.SPEC + "    flag: bool = False\n")
        self.commit("pr2 adds a field")

    def source(self):
        return local_source(str(self.repo), None)

    def test_a_stacked_branch_is_compared_with_the_branch_below(self) -> None:
        git(self.repo, "push", "-q", "origin", "pr1")
        self.stack_pr2()
        self.assertTrue(self.source().base_label.startswith("origin/pr1 "))
        spec = build_graph(self.source())["nodes"]["pkg/spec.py::Spec"]
        self.assertEqual((spec["status"], spec["added"], spec["removed"]), ("changed", 1, 0))

    def test_the_branch_below_may_be_local_only(self) -> None:
        self.stack_pr2()
        self.assertTrue(self.source().base_label.startswith("pr1 "))

    def test_a_branch_on_main_is_compared_with_main(self) -> None:
        self.assertTrue(self.source().base_label.startswith("origin/main "))

    def test_its_own_pushed_copy_is_not_the_branch_below(self) -> None:
        git(self.repo, "push", "-q", "-u", "origin", "pr1")
        self.write("pkg/more.py", "def more():\n    return 1\n")
        self.commit("pr1 continues")
        self.assertTrue(self.source().base_label.startswith("origin/main "))

    def test_a_branch_tracking_the_branch_below_compares_with_it(self) -> None:
        git(self.repo, "push", "-q", "origin", "pr1")
        git(self.repo, "checkout", "-q", "-b", "pr2", "--track", "origin/pr1")
        self.write("pkg/spec.py", self.SPEC + "    flag: bool = False\n")
        self.commit("pr2 adds a field")
        graph = build_graph(self.source())
        self.assertTrue(graph["source"]["base"].startswith("origin/pr1 "))
        # PR 1 is not this branch's pushed copy, so nothing is "new since push".
        self.assertIsNone(graph["source"]["pushed"])

    def test_a_new_branch_with_only_uncommitted_work_compares_with_the_one_below(self) -> None:
        git(self.repo, "checkout", "-q", "-b", "pr2")
        self.write("pkg/spec.py", self.SPEC + "    flag: bool = False\n")
        spec = build_graph(self.source())["nodes"]["pkg/spec.py::Spec"]
        self.assertEqual((spec["status"], spec["added"]), ("changed", 1))

    def test_no_branch_checked_out_on_a_branch_tip_keeps_main(self) -> None:
        git(self.repo, "checkout", "-q", "--detach", "pr1")
        self.assertTrue(self.source().base_label.startswith("origin/main "))

    def test_the_branch_above_at_the_same_commit_is_not_the_one_below(self) -> None:
        git(self.repo, "push", "-q", "-u", "origin", "pr1")
        git(self.repo, "branch", "-q", "--track", "pr2", "origin/pr1")
        self.write("pkg/spec.py", self.SPEC + "    more: int = 1\n")
        graph = build_graph(self.source())
        self.assertTrue(graph["source"]["base"].startswith("origin/main "))
        self.assertEqual(graph["source"]["pushed"]["ref"], "origin/pr1")

    def test_a_given_base_wins(self) -> None:
        self.stack_pr2()
        self.assertTrue(local_source(str(self.repo), "main").base_label.startswith("main "))


class Decisions(unittest.TestCase):
    def test_python_counts_branches_not_words_in_strings(self) -> None:
        code = (
            "    def f(a, b):\n"
            "        # if this were counted it would be wrong\n"
            "        if a and b:\n"
            "            return 'for or while'\n"
            "        for x in a:\n"
            "            try:\n"
            "                pass\n"
            "            except ValueError:\n"
            "                pass\n"
            "        return [y for y in b if y]\n"
        )
        self.assertEqual(decisions("pkg/a.py", code), 6)

    def test_typescript_counts_branches_not_optional_types(self) -> None:
        code = (
            "function f(a?: string, b?: number) {\n"
            "  // if in a comment\n"
            "  const c = a?.length ?? 0;\n"
            "  if (a && b) return 'if || for';\n"
            "  return b > 1 ? `x ${a}` : null;\n"
            "}\n"
        )
        self.assertEqual(decisions("web/a.ts", code), 4)


class SplitSuggestions(RepoCase):
    def setUp(self) -> None:
        super().setUp()
        cache = tempfile.TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        original = describe.CACHE_DIR
        describe.CACHE_DIR = Path(cache.name)
        self.addCleanup(setattr, describe, "CACHE_DIR", original)
        self.write(
            "pkg/chain.py",
            "def low():\n    return 1\n\ndef top():\n    return low()\n\n"
            "def alone():\n    return 3\n",
        )
        self.write("pkg/tests/test_chain.py", "def test_low():\n    assert 1\n")
        self.source = local_source(str(self.repo), "main")
        self.prompts: list[str] = []

    def proposal(self, prs: list[dict]) -> dict:
        graph = build_graph(self.source)

        def fake(prompt: str, schema: dict) -> dict:
            self.prompts.append(prompt)
            return {"advice": "Split it.", "prs": prs}

        split.suggest_split(self.source, graph, fake)
        return split.cached_split(self.source, build_graph(self.source))

    def test_callee_first_builds_cleanly(self) -> None:
        result = self.proposal(
            [
                {"title": "Low", "why": "a", "functions": ["pkg/chain.py::low"],
                 "tests": ["pkg/tests/test_chain.py::"]},
                {"title": "Top", "why": "b", "functions": ["pkg/chain.py::top"], "tests": []},
                {"title": "Alone", "why": "c", "functions": ["pkg/chain.py::alone"], "tests": []},
            ]
        )
        self.assertEqual(result["prs"][1]["builds_on"], [0])
        self.assertEqual(result["prs"][1]["needs_later"], [])
        self.assertEqual(result["prs"][0]["tests"], ["pkg/tests/test_chain.py::"])
        self.assertEqual(result["unplaced"], [])

    def test_caller_first_is_flagged(self) -> None:
        result = self.proposal(
            [
                {"title": "Top", "why": "", "functions": ["pkg/chain.py::top"], "tests": []},
                {"title": "Low", "why": "", "functions": ["pkg/chain.py::low"], "tests": []},
            ]
        )
        self.assertEqual(
            result["prs"][0]["needs_later"],
            [{"id": "pkg/chain.py::top", "needs": "pkg/chain.py::low", "pr": 1}],
        )
        self.assertIn("pkg/chain.py::alone", result["unplaced"])
        self.assertIn("pkg/tests/test_chain.py::", result["unplaced"])

    def test_made_up_and_repeated_ids_are_dropped(self) -> None:
        result = self.proposal(
            [
                {"title": "A", "why": "", "functions": ["pkg/chain.py::low", "pkg/x.py::ghost"],
                 "tests": []},
                {"title": "B", "why": "", "functions": ["pkg/chain.py::low"], "tests": []},
            ]
        )
        self.assertEqual(result["prs"][0]["functions"], ["pkg/chain.py::low"])
        self.assertEqual(result["prs"][1]["functions"], [])

    def test_one_pr_means_keep_it_whole(self) -> None:
        result = self.proposal(
            [{"title": "All", "why": "", "functions": ["pkg/chain.py::low"], "tests": []}]
        )
        self.assertTrue(result["keep_as_one"])
        self.assertEqual((result["prs"], result["unplaced"]), ([], []))

    def test_size_is_given_to_the_model_and_the_reader(self) -> None:
        result = self.proposal(
            [{"title": "All", "why": "", "functions": ["pkg/chain.py::low"], "tests": []}]
        )
        self.assertEqual(
            result["size"],
            {
                "lines": 6,
                "lines_in_existing_code": 0,
                "functions": 3,
                "new_functions": 3,
                "independent_parts": 0,
                "folders": 1,
                "decisions_added": 0,
                "test_files": 1,
                "parts": [],
            },
        )
        self.assertIn("- 0 independent parts", self.prompts[0])
        self.assertIn("what a reviewer needs", self.prompts[0])

    def test_an_empty_reply_is_asked_again_and_never_saved(self) -> None:
        graph = build_graph(self.source)
        replies = [{"advice": "placeholder", "prs": []}] * 2

        def fake(prompt: str, schema: dict) -> dict:
            return replies.pop()

        with self.assertRaises(FlowError):
            split.suggest_split(self.source, graph, ask=fake)
        self.assertEqual(replies, [])
        self.assertIsNone(split.cached_split(self.source, graph))

    def test_prompt_lists_what_each_function_needs(self) -> None:
        self.proposal(
            [{"title": "All", "why": "", "functions": ["pkg/chain.py::low"], "tests": []}]
        )
        self.assertIn("id: pkg/chain.py::top\nstatus: added\ndecisions: 0 -> 0\nneeds: pkg/chain.py::low", self.prompts[0])

    def test_asks_once_per_version_of_the_code(self) -> None:
        prs = [{"title": "All", "why": "", "functions": ["pkg/chain.py::low"], "tests": []}]
        self.proposal(prs)
        self.proposal(prs)
        self.assertEqual(len(self.prompts), 1)
        self.assertIn("pkg/chain.py::low", self.prompts[0])
        self.write("pkg/chain.py", (self.repo / "pkg/chain.py").read_text().replace("3", "4"))
        self.source = local_source(str(self.repo), "main")
        self.assertIsNone(split.cached_split(self.source, build_graph(self.source)))


class CommentLinesAgainstGitsDiff(unittest.TestCase):
    PATCH = (
        "--- a/f\n+++ b/f\n@@ -1,2 +1,3 @@\n keep\n+moved one\n+moved two\n keep too\n"
    )

    def test_lines_outside_gits_diff_are_dropped(self) -> None:
        lines = _comment_lines(self.PATCH, False, {("RIGHT", 3)})
        self.assertEqual(lines, [{"line": 3, "side": "RIGHT", "text": "moved two"}])

    def test_nothing_is_offered_when_git_shows_none_of_them(self) -> None:
        self.assertEqual(_comment_lines(self.PATCH, False, {("RIGHT", 40)}), [])

    def test_no_filter_outside_a_pr(self) -> None:
        self.assertEqual(len(_comment_lines(self.PATCH, False, None)), 2)

    def test_reads_both_sides_of_a_diff(self) -> None:
        patch = "@@ -5,2 +5,2 @@\n same\n-old\n+new\n"
        self.assertEqual(
            diff_line_numbers(patch),
            {("LEFT", 5), ("RIGHT", 5), ("LEFT", 6), ("RIGHT", 6)},
        )


class Page(RepoCase):
    def test_closing_script_tag_in_code_cannot_break_the_page(self) -> None:
        self.write("pkg/html.py", "def page():\n    return '</script><b>'\n")
        html = render_html(self.graph())
        self.assertNotIn("</script><b>", html)
        self.assertNotIn("/*__GRAPH__*/", html)


class ExistingCheckouts(RepoCase):
    def setUp(self) -> None:
        super().setUp()
        git(self.repo, "remote", "add", "origin", "https://github.com/acme/repo.git")

    def test_no_folders_set_means_no_checkouts(self) -> None:
        with mock.patch.dict(os.environ, {"FLOW_REPO_DIRS": ""}):
            self.assertEqual(_existing_checkouts("acme", "repo"), [])

    def test_the_folder_setting_finds_the_repo(self) -> None:
        with mock.patch.dict(os.environ, {"FLOW_REPO_DIRS": f"/missing:{self.tmp}"}):
            self.assertEqual(_existing_checkouts("acme", "repo"), [self.repo])

    def test_a_different_repo_of_the_same_name_is_ignored(self) -> None:
        with mock.patch.dict(os.environ, {"FLOW_REPO_DIRS": str(self.tmp)}):
            self.assertEqual(_existing_checkouts("other", "repo"), [])


class Targets(unittest.TestCase):
    def test_pr_targets(self) -> None:
        for target in (
            "acme/shop#123",
            "https://github.com/acme/shop/pull/123",
            "https://github.com/acme/shop/pull/123/files",
        ):
            self.assertEqual(parse_pr_target(target), ("acme", "shop", 123))

    def test_a_path_is_not_a_pr(self) -> None:
        self.assertIsNone(parse_pr_target("."))
        self.assertIsNone(parse_pr_target("some/folder"))


if __name__ == "__main__":
    unittest.main()
