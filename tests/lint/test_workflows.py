"""workflow-lint positive and negative fixtures."""
import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "lint" / "workflows.py"
SPEC = importlib.util.spec_from_file_location("workflow_lint", SCRIPT)
lint = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(lint)
SHA = "0123456789abcdef0123456789abcdef01234567"
GUARD = "github.event.pull_request.head.repo.full_name == github.repository"


def caller(ref):
    return f"""on: pull_request
jobs:
  quality:
    uses: LeePepe/shared-ci/.github/workflows/quality.yml@{ref}
"""


def self_hosted(condition=None, runs_on="[self-hosted, macOS, ARM64]", on="pull_request_target"):
    line = f"    if: {condition}\n" if condition is not None else ""
    return f"""on:
  {on}:
jobs:
  review:
{line}    runs-on: {runs_on}
    steps:
      - uses: actions/checkout@{SHA}
        with:
          ref: ${{{{ github.event.pull_request.base.sha }}}}
"""


def kinds(text):
    return [finding["kind"] for finding in lint.lint_text("w.yml", text)]


class SharedCiRefTests(unittest.TestCase):
    def test_full_sha_accepted(self):
        self.assertEqual([], kinds(caller(SHA)))

    def test_tag_rejected(self):
        self.assertEqual(["shared_ci_ref_not_sha"], kinds(caller("v1.2.0")))

    def test_branch_rejected(self):
        self.assertEqual(["shared_ci_ref_not_sha"], kinds(caller("main")))

    def test_short_sha_rejected(self):
        self.assertEqual(["shared_ci_ref_not_sha"], kinds(caller(SHA[:7])))

    def test_uppercase_sha_rejected(self):
        self.assertEqual(["shared_ci_ref_not_sha"], kinds(caller(SHA.upper())))

    def test_missing_ref_rejected(self):
        self.assertEqual(["shared_ci_ref_not_sha"],
                         kinds("jobs:\n  q:\n    uses: LeePepe/shared-ci/.github/workflows/quality.yml\n"))

    def test_step_level_action_ref_checked(self):
        text = f"on: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: leepepe/shared-ci/actions/x@main\n"
        self.assertEqual(["shared_ci_ref_not_sha"], kinds(text))

    def test_quoted_ref_checked(self):
        text = 'jobs:\n  q:\n    uses: "LeePepe/shared-ci/.github/workflows/quality.yml@main"\n'
        self.assertEqual(["shared_ci_ref_not_sha"], kinds(text))

    def test_other_repositories_ignored(self):
        text = "on: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/setup-python@v5\n"
        self.assertEqual([], kinds(text))

    def test_local_reusable_workflow_ignored(self):
        self.assertEqual([], kinds("on: workflow_call\njobs:\n  l:\n    uses: ./.github/workflows/workflow-lint.yml\n"))


class ForkGuardTests(unittest.TestCase):
    def test_guarded_self_hosted_accepted(self):
        self.assertEqual([], kinds(self_hosted(GUARD)))

    def test_guard_with_extra_conjunct_accepted(self):
        self.assertEqual([], kinds(self_hosted(f"github.event_name == 'pull_request_target' && {GUARD}")))
        self.assertEqual(
            [],
            kinds(self_hosted(f"\"github.event[vars.PR_CONTEXT || 'pull_request'] != null && ({GUARD})\"")),
        )
        self.assertEqual(
            [],
            kinds(self_hosted(f"""'((github.event_name != '')'') && ({GUARD}))'""")),
        )
        self.assertEqual(
            [],
            kinds(self_hosted(f"""'((github.event_name != ''it'''')'') && ({GUARD}))'""")),
        )

    def test_kimi_probe_dependency_preserves_required_fork_guard(self):
        text = (REPO / ".github/workflows/kimi-review.yml").read_text()
        self.assertEqual([], kinds(text))
        # Probe + execution now share one self-hosted job. The completion-only
        # job is hosted, with no checkout and no permissions.
        self.assertEqual(["self_hosted_unguarded"],
                         kinds(text.replace(GUARD, "needs.kimi-execute.outputs.completed == 'true'")))

    def test_guard_in_expression_syntax_accepted(self):
        self.assertEqual([], kinds(self_hosted("${{ " + GUARD + " }}")))

    def test_missing_guard_rejected(self):
        self.assertEqual(["self_hosted_unguarded"], kinds(self_hosted()))

    def test_unrelated_condition_rejected(self):
        self.assertEqual(["self_hosted_unguarded"], kinds(self_hosted("github.actor == 'owner'")))

    def test_disjunction_does_not_count(self):
        self.assertEqual(["self_hosted_unguarded"], kinds(self_hosted(f"{GUARD} || always()")))
        self.assertEqual(["self_hosted_unguarded"],
                         kinds(self_hosted(f'"!cancelled() && {GUARD} || always()"')))
        self.assertEqual(["self_hosted_unguarded"],
                         kinds(self_hosted(f'"always() || !cancelled() && ({GUARD})"')))
        self.assertEqual(["self_hosted_unguarded"],
                         kinds(self_hosted(f"""'(github.event_name == ''('' ) || ({GUARD})'""")))
        self.assertEqual(["self_hosted_unguarded"],
                         kinds(self_hosted(f"""'(github.event_name == ''it''''('' ) || ({GUARD})'""")))

    def test_negated_guard_rejected(self):
        self.assertEqual(["self_hosted_unguarded"],
                         kinds(self_hosted("github.event.pull_request.head.repo.full_name != github.repository")))

    def test_string_label_and_group_forms(self):
        self.assertEqual(["self_hosted_unguarded"], kinds(self_hosted(runs_on="self-hosted")))
        self.assertEqual(["self_hosted_unguarded"], kinds(self_hosted(runs_on="{group: mac-runners}")))

    def test_expression_runs_on_treated_as_self_hosted(self):
        self.assertEqual(["self_hosted_unguarded"], kinds(self_hosted(runs_on="${{ fromJSON(inputs.runs-on) }}")))
        self.assertEqual([], kinds(self_hosted(GUARD, runs_on="${{ fromJSON(inputs.runs-on) }}")))

    def test_hosted_runner_needs_no_guard(self):
        self.assertEqual([], kinds(self_hosted(runs_on="ubuntu-latest", on="pull_request")))

    def test_push_trusted_alternative_accepted(self):
        self.assertEqual([], kinds(self_hosted(f"github.event.pull_request == null || {GUARD}", on="push")))

    def _mutate_job_if(self, text, job_id, new_if):
        lines = text.splitlines(keepends=True)
        in_jobs = False
        in_job = False
        mutated = False
        out = []
        for line in lines:
            stripped = line.lstrip(" ")
            indent = len(line) - len(stripped)
            if not stripped.strip() or stripped.startswith("#"):
                out.append(line)
                continue
            if indent == 0 and stripped.startswith("jobs:"):
                in_jobs = True
                in_job = False
            elif in_jobs and indent == 0:
                in_jobs = False
                in_job = False
            elif in_jobs and indent == 2:
                in_job = stripped.startswith(f"{job_id}:")
            if in_job and indent == 4 and stripped.startswith("if:"):
                mutated = True
                if new_if is not None:
                    out.append(f"    if: {json.dumps(new_if)}\n")
                continue
            out.append(line)
        self.assertTrue(mutated, f"did not find job-level if: on job {job_id!r}")
        return "".join(out)

    def test_quality_workflow_guarded_self_hosted_contract(self):
        rel = ".github/workflows/quality.yml"
        text = (REPO / rel).read_text(encoding="utf-8")
        self.assertEqual([], lint.lint_text(rel, text))

        data = lint._fm.parse(text)
        self.assertEqual({"contents": "read", "pull-requests": "read"}, data.get("permissions"))
        expected_guard = f"github.event.pull_request == null || {GUARD}"
        expected_meta_runs_on = "${{ github.event_name == 'merge_group' && 'ubuntu-latest' || inputs.meta-runs-on }}"
        for lane in ("verify", "lint", "build", "test"):
            with self.subTest(lane=lane):
                job = data["jobs"][lane]
                self.assertNotIn("permissions", job)
                expected_if = f"!cancelled() && inputs.{lane}-command != '' && ({expected_guard})"
                self.assertEqual(expected_if, job.get("if"))
                self.assertTrue(lint.has_fork_guard(job.get("if")))
                expected_runs_on = (
                    "${{ github.event_name == 'merge_group' && 'ubuntu-latest' || "
                    "((inputs.changed-only && needs.select.result == 'success' "
                    "&& needs.select.outputs.any-layer == 'false') && inputs.meta-runs-on "
                    f"|| (inputs.{lane}-runs-on != '' && inputs.{lane}-runs-on || inputs.runs-on)) }}}}"
                )
                self.assertEqual(expected_runs_on, job.get("runs-on"))

        on = data.get("on", data.get(True))
        inputs = on["workflow_call"]["inputs"]
        self.assertEqual("string", inputs["meta-runs-on"].get("type"))
        self.assertEqual("ubuntu-latest", inputs["meta-runs-on"].get("default"))
        for name in ("runs-on", "meta-runs-on", "verify-runs-on", "lint-runs-on", "build-runs-on", "test-runs-on"):
            with self.subTest(input_name=name):
                description = inputs[name].get("description", "")
                self.assertIsInstance(description, str)
                lower = description.lower()
                self.assertIn("self-hosted", lower)
                self.assertIn("must be credential-isolated", lower)
                self.assertIn("ambient host credentials", lower)
                self.assertNotIn("hosted runners only", lower)
                self.assertNotIn("hosted-runners-only", lower)
        self.assertIn("merge_group", inputs["meta-runs-on"].get("description", "").lower())

        expected_meta_ifs = {
            "select": expected_guard,
            "contract": f"inputs.contract-audit && ({expected_guard})",
            "workflow-lint": f"inputs.workflow-lint && ({expected_guard})",
            "test-integrity": f"inputs.test-integrity && ({expected_guard})",
            "aggregate-trusted": f"always() && ({expected_guard})",
        }
        for job_id, expected_if in expected_meta_ifs.items():
            with self.subTest(meta_job=job_id):
                job = data["jobs"][job_id]
                self.assertNotIn("permissions", job)
                self.assertEqual(expected_if, job.get("if"))
                self.assertTrue(lint.has_fork_guard(job.get("if")))
                self.assertEqual(expected_meta_runs_on, job.get("runs-on"))

        expected_needs = [
            "select", "verify", "lint", "build", "test", "contract", "workflow-lint", "test-integrity",
        ]
        self.assertNotIn("aggregate", data["jobs"])
        aggregate_trusted = data["jobs"]["aggregate-trusted"]
        aggregate_fork = data["jobs"]["aggregate-fork"]
        self.assertEqual(expected_needs, aggregate_trusted.get("needs"))
        self.assertEqual(expected_needs, aggregate_fork.get("needs"))
        self.assertEqual({"tested-sha": "${{ steps.gate.outputs.tested-sha }}"}, aggregate_trusted.get("outputs"))
        self.assertEqual(
            f"${{{{ ({expected_guard}) && 'aggregate' || 'aggregate-trusted' }}}}",
            aggregate_trusted.get("name"),
        )
        fork_cond = (
            "github.event.pull_request != null && "
            "github.event.pull_request.head.repo.full_name != github.repository"
        )
        self.assertEqual(
            f"${{{{ ({fork_cond}) && 'aggregate' || 'aggregate-fork' }}}}",
            aggregate_fork.get("name"),
        )
        self.assertEqual(f"always() && {fork_cond}", aggregate_fork.get("if"))
        self.assertEqual("ubuntu-latest", aggregate_fork.get("runs-on"))
        self.assertEqual({}, aggregate_fork.get("permissions"))
        self.assertEqual(
            "${{ jobs.aggregate-trusted.outputs.tested-sha }}",
            on["workflow_call"]["outputs"]["tested-sha"]["value"],
        )
        # Evaluate actual parsed name/if/runs-on expressions from quality.yml across event types,
        # covering both evaluated-name and raw-job_id-fallback skipped-job check naming:
        def eval_expr(expr, event_name="pull_request", pr_repo="o/r", meta_runner="ci-light"):
            raw = lint._strip_expression(expr)
            ctx = {
                "github.event_name": event_name,
                "github.repository": "o/r",
                "github.event.pull_request": None if pr_repo is None else {"head": pr_repo},
                "github.event.pull_request.head.repo.full_name": pr_repo or "",
                "inputs.meta-runs-on": meta_runner,
            }
            if raw == f"({expected_guard}) && 'aggregate' || 'aggregate-trusted'":
                cond = ctx["github.event.pull_request"] is None or (
                    ctx["github.event.pull_request.head.repo.full_name"] == ctx["github.repository"]
                )
                return "aggregate" if cond else "aggregate-trusted"
            if raw == f"({fork_cond}) && 'aggregate' || 'aggregate-fork'":
                cond = ctx["github.event.pull_request"] is not None and (
                    ctx["github.event.pull_request.head.repo.full_name"] != ctx["github.repository"]
                )
                return "aggregate" if cond else "aggregate-fork"
            if raw == f"always() && ({expected_guard})":
                return ctx["github.event.pull_request"] is None or (
                    ctx["github.event.pull_request.head.repo.full_name"] == ctx["github.repository"]
                )
            if raw == f"always() && {fork_cond}":
                return ctx["github.event.pull_request"] is not None and (
                    ctx["github.event.pull_request.head.repo.full_name"] != ctx["github.repository"]
                )
            if raw == "github.event_name == 'merge_group' && 'ubuntu-latest' || inputs.meta-runs-on":
                return "ubuntu-latest" if ctx["github.event_name"] == "merge_group" else ctx["inputs.meta-runs-on"]
            if raw == "ubuntu-latest":
                return "ubuntu-latest"
            self.fail(f"unexpected workflow expression: {expr!r}")

        for event_name, pr_repo, expected_active, expected_runner, expected_names in (
            ("push", None, "aggregate-trusted", "ci-light", ("aggregate", "aggregate-fork")),
            ("merge_group", None, "aggregate-trusted", "ubuntu-latest", ("aggregate", "aggregate-fork")),
            ("pull_request", "o/r", "aggregate-trusted", "ci-light", ("aggregate", "aggregate-fork")),
            ("pull_request", "fork/r", "aggregate-fork", "ubuntu-latest", ("aggregate-trusted", "aggregate")),
        ):
            with self.subTest(event_name=event_name, pr_repo=pr_repo):
                evaluated_names = (
                    eval_expr(aggregate_trusted["name"], event_name, pr_repo),
                    eval_expr(aggregate_fork["name"], event_name, pr_repo),
                )
                self.assertEqual(expected_names, evaluated_names)
                self.assertEqual(1, evaluated_names.count("aggregate"))
                fallback_names = tuple(
                    eval_expr(job["name"], event_name, pr_repo) if eval_expr(job["if"], event_name, pr_repo) else jid
                    for jid, job in (("aggregate-trusted", aggregate_trusted), ("aggregate-fork", aggregate_fork))
                )
                self.assertEqual(expected_names, fallback_names)
                self.assertEqual(1, fallback_names.count("aggregate"))
                active = [
                    (jid, eval_expr(job["name"], event_name, pr_repo), eval_expr(job["runs-on"], event_name, pr_repo))
                    for jid, job in (("aggregate-trusted", aggregate_trusted), ("aggregate-fork", aggregate_fork))
                    if eval_expr(job["if"], event_name, pr_repo)
                ]
                self.assertEqual([(expected_active, "aggregate", expected_runner)], active)
        fork_steps = aggregate_fork.get("steps") or []
        self.assertEqual(1, len(fork_steps))
        step = fork_steps[0]
        self.assertFalse(step.get("continue-on-error"))
        self.assertEqual("sh", step.get("shell"))
        self.assertNotIn("${{", step.get("run", ""))
        with tempfile.TemporaryDirectory() as temp:
            res = subprocess.run(["sh", "-eu", "-c", step["run"]],
                                 cwd=temp, env={"PATH": "/usr/bin:/bin"},
                                 capture_output=True, text=True, timeout=10)
            self.assertNotEqual(0, res.returncode, res.stdout + res.stderr)

    def test_select_workflow_guarded_self_hosted_contract(self):
        rel = ".github/workflows/select.yml"
        text = (REPO / rel).read_text(encoding="utf-8")
        self.assertEqual([], lint.lint_text(rel, text))

        data = lint._fm.parse(text)
        self.assertEqual({"contents": "read"}, data.get("permissions"))
        on = data.get("on", data.get(True))
        meta_input = on["workflow_call"]["inputs"]["meta-runs-on"]
        self.assertEqual("string", meta_input.get("type"))
        self.assertEqual("ubuntu-latest", meta_input.get("default"))
        description = meta_input.get("description", "")
        self.assertIsInstance(description, str)
        lower = description.lower()
        self.assertIn("self-hosted", lower)
        self.assertIn("must be credential-isolated", lower)
        self.assertIn("ambient host credentials", lower)
        self.assertIn("merge_group", lower)
        self.assertNotIn("hosted runners only", lower)
        self.assertNotIn("hosted-runners-only", lower)

        self.assertEqual({"select", "select-fork"}, set(data["jobs"]))
        job = data["jobs"]["select"]
        self.assertNotIn("permissions", job)
        expected_guard = f"github.event.pull_request == null || {GUARD}"
        self.assertEqual(expected_guard, job.get("if"))
        self.assertTrue(lint.has_fork_guard(job.get("if")))
        self.assertEqual(
            "${{ github.event_name == 'merge_group' && 'ubuntu-latest' || inputs.meta-runs-on }}",
            job.get("runs-on"),
        )
        fork_job = data["jobs"]["select-fork"]
        self.assertNotIn("permissions", fork_job)
        self.assertEqual(
            "github.event.pull_request != null && github.event.pull_request.head.repo.full_name != github.repository",
            fork_job.get("if"),
        )
        self.assertEqual("ubuntu-latest", fork_job.get("runs-on"))
        self.assertEqual(job.get("outputs"), fork_job.get("outputs"))
        self.assertEqual(job.get("steps"), fork_job.get("steps"))
        outputs = on["workflow_call"]["outputs"]
        for out_name in job["outputs"]:
            self.assertEqual(
                f"${{{{ jobs.select.outputs.{out_name} || jobs.select-fork.outputs.{out_name} }}}}",
                outputs[out_name]["value"],
            )

    def test_meta_job_fork_guard_mutations_rejected(self):
        targets = (
            (".github/workflows/quality.yml", ("select", "contract", "workflow-lint", "test-integrity", "aggregate-trusted")),
            (".github/workflows/select.yml", ("select",)),
        )
        for rel, job_ids in targets:
            text = (REPO / rel).read_text(encoding="utf-8")
            data = lint._fm.parse(text)
            for job_id in job_ids:
                original_if = data["jobs"][job_id]["if"]
                with self.subTest(workflow=rel, job=job_id, mutation="drop_if"):
                    mutated = self._mutate_job_if(text, job_id, None)
                    findings = lint.lint_text(rel, mutated)
                    self.assertEqual(["self_hosted_unguarded"], [f["kind"] for f in findings])
                    self.assertEqual([f"{rel}#{job_id}"], [f["path"] for f in findings])
                with self.subTest(workflow=rel, job=job_id, mutation="top_level_or_always"):
                    mutated = self._mutate_job_if(text, job_id, f"{original_if} || always()")
                    findings = lint.lint_text(rel, mutated)
                    self.assertEqual(["self_hosted_unguarded"], [f["kind"] for f in findings])
                    self.assertEqual([f"{rel}#{job_id}"], [f["path"] for f in findings])


class PullRequestTargetTests(unittest.TestCase):
    def test_head_checkout_rejected(self):
        text = self_hosted(GUARD).replace("pull_request.base.sha", "pull_request.head.sha")
        self.assertEqual(["prt_checks_out_pr_code"], kinds(text))

    def test_head_ref_rejected(self):
        text = self_hosted(GUARD).replace("${{ github.event.pull_request.base.sha }}", "${{ github.head_ref }}")
        self.assertEqual(["prt_checks_out_pr_code"], kinds(text))


class RunnerContextTests(unittest.TestCase):
    def workflow(self, fields):
        return "on: push\njobs:\n  build:\n    runs-on: ubuntu-latest\n" + fields

    def test_job_env_fixture_reports_location(self):
        text = (REPO / "tests/lint/fixtures/runner-job-env.yml").read_text()
        found = lint.lint_text("w.yml", text)
        self.assertEqual(1, len(found))
        self.assertEqual("runner_context_unavailable", found[0]["kind"])
        self.assertEqual("w.yml#jobs.build.env.X", found[0]["path"])

    def test_step_env_fixture_is_legal(self):
        text = (REPO / "tests/lint/fixtures/runner-step-env.yml").read_text()
        self.assertEqual([], kinds(text))

    def test_other_unavailable_job_locations(self):
        fields = [
            "    name: ${{ runner.os }}\n",
            "    if: ${{ runner.os == 'Linux' }}\n",
            "    if: runner.os == 'Linux'\n",
            "    concurrency: ${{ runner.name }}\n",
            "    continue-on-error: ${{ runner.os == 'Linux' }}\n",
            "    timeout-minutes: ${{ runner.os == 'Linux' && 30 || 10 }}\n",
            "    strategy:\n      matrix:\n        os: ['${{ runner.os }}']\n",
            "    defaults:\n      run:\n        working-directory: ${{ runner.temp }}\n",
            "    container:\n      image: ${{ runner.os }}\n",
            "    container:\n      credentials:\n        username: ${{ runner.name }}\n",
            "    services:\n      db:\n        image: ${{ runner.os }}\n",
            "    services:\n      db:\n        credentials:\n          username: ${{ runner.name }}\n",
            "    environment:\n      name: ${{ runner.environment }}\n",
            "    uses: ./.github/workflows/callee.yml\n    with:\n      temp: ${{ runner.temp }}\n",
            "    uses: ./.github/workflows/callee.yml\n    secrets:\n      temp: ${{ runner.temp }}\n",
            "    env:\n      steps: ${{ runner.temp }}\n",
        ]
        for field in fields:
            with self.subTest(field=field):
                self.assertEqual(["runner_context_unavailable"], kinds(self.workflow(field)))
        text = self.workflow(f"    if: {GUARD}\n").replace(
            "runs-on: ubuntu-latest", "runs-on: ${{ runner.os }}")
        self.assertEqual(["runner_context_unavailable"], kinds(text))

    def test_unavailable_workflow_locations(self):
        for field in ("env:\n  X: ${{ runner.temp }}\n",
                      "run-name: ${{ runner.name }}\n",
                      "concurrency: ${{ runner.name }}\n"):
            with self.subTest(field=field):
                self.assertEqual(["runner_context_unavailable"], kinds(field + self.workflow("")))

    def test_legal_job_locations(self):
        fields = [
            "    outputs:\n      temp: ${{ runner.temp }}\n",
            "    environment:\n      name: preview\n      url: ${{ runner.temp }}\n",
            "    container:\n      image: alpine\n      env:\n        X: ${{ runner.temp }}\n",
            "    services:\n      db:\n        image: postgres\n        env:\n          X: ${{ runner.temp }}\n",
        ]
        for field in fields:
            with self.subTest(field=field):
                self.assertEqual([], kinds(self.workflow(field)))

    def test_legal_step_locations(self):
        fields = [
            "        name: ${{ runner.name }}\n",
            "        if: ${{ runner.os == 'Linux' }}\n",
            "        env:\n          X: ${{ runner.temp }}\n",
            "        run: echo '${{ runner.temp }}'\n",
            "        with:\n          path: ${{ runner.temp }}\n",
            "        working-directory: ${{ runner.temp }}\n",
            "        continue-on-error: ${{ runner.os == 'Linux' }}\n",
            "        timeout-minutes: ${{ runner.os == 'Linux' && 30 || 10 }}\n",
        ]
        for field in fields:
            with self.subTest(field=field):
                self.assertEqual([], kinds(self.workflow("    steps:\n      - id: check\n" + field)))

    def test_expression_references_and_yaml_shapes(self):
        values = [
            "${{runner.temp}}",
            "${{ runner['temp'] }}",
            "${{ toJSON(runner) }}",
            "${{ RUNNER.temp }}",
            "prefix/${{ format('{0}', runner.temp) }}/suffix",
            "${{ format('}} {0}', runner.temp) }}",
            "${{ format('it''s {0}', runner.temp) }}",
            "${{ vars.directory }}/${{ runner.temp }}",
        ]
        for value in values:
            with self.subTest(value=value):
                self.assertEqual(["runner_context_unavailable"],
                                 kinds(self.workflow("    env:\n      X: " + value + "\n")))
        for field in ("    env: {X: '${{ runner.temp }}'}\n",
                      "    env:\n      X: >-\n        ${{ format('{0}',\n            runner.temp) }}\n"):
            with self.subTest(field=field):
                self.assertEqual(["runner_context_unavailable"], kinds(self.workflow(field)))

    def test_literals_comments_and_other_context_properties_are_ignored(self):
        values = [
            "runner.temp",
            "literal # ${{ runner.temp }}",
            "${{ 'runner.temp' }}",
            "${{ format('runner.temp: {0}', vars.directory) }}",
            "${{ format('it''s runner.temp') }}",
            "${{ '}} runner.temp' }}",
            "${{ github.event.runner.temp }}",
            "${{ vars.runner }}",
            "${{ vars['runner'] }}",
            "${{ inputs.runner_temp }}",
            "${{ vars.directory }}/runner.temp",
        ]
        for value in values:
            with self.subTest(value=value):
                self.assertEqual([], kinds(self.workflow("    env:\n      X: " + value + "\n")))


class CliTests(unittest.TestCase):
    def run_lint(self, files):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / ".github/workflows").mkdir(parents=True)
            for name, text in files.items():
                (root / ".github/workflows" / name).write_text(text)
            return subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "--root", str(root)],
                                  capture_output=True, text=True, timeout=20)

    def test_cli_clean_and_failing(self):
        result = self.run_lint({"ci.yml": caller(SHA)})
        self.assertEqual((0, True), (result.returncode, json.loads(result.stdout)["ok"]))
        result = self.run_lint({"ci.yml": caller("main"), "r.yml": self_hosted()})
        self.assertEqual(1, result.returncode)
        found = sorted(json.loads(line)["kind"] for line in result.stderr.splitlines())
        self.assertEqual(["self_hosted_unguarded", "shared_ci_ref_not_sha"], found)

    def test_unparseable_workflow_fails_closed(self):
        result = self.run_lint({"bad.yml": "jobs: [unterminated\n"})
        self.assertEqual(1, result.returncode)
        self.assertIn("workflow_unparseable", result.stderr)

    def test_runner_context_fixtures(self):
        for name, expected_code in (("runner-job-env.yml", 1), ("runner-step-env.yml", 0)):
            with self.subTest(name=name):
                result = self.run_lint({name: (REPO / "tests/lint/fixtures" / name).read_text()})
                self.assertEqual(expected_code, result.returncode, result.stderr)
                self.assertEqual(expected_code == 0, json.loads(result.stdout)["ok"])
                if expected_code:
                    self.assertEqual("runner_context_unavailable", json.loads(result.stderr)["kind"])

    def test_no_workflows_fails_closed(self):
        self.assertEqual(1, self.run_lint({}).returncode)

    def test_shared_ci_own_workflows_are_clean(self):
        result = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "--root", str(REPO)],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(0, result.returncode, result.stderr)


if __name__ == "__main__":
    unittest.main()
