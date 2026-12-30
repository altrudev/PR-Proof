import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pr_proof


class ScoreTests(unittest.TestCase):
    def test_narrow_claim_with_material_change_is_surprising(self):
        flags = {k: False for k in (
            "behavior", "dependency", "config", "authority",
            "failure", "tests", "input", "assumption", "contradiction"
        )}
        flags["behavior"] = True
        flags["failure"] = True
        surprise, alignment = pr_proof.scores(
            "Refactor only",
            "No behavior change.",
            flags,
        )
        self.assertGreaterEqual(surprise, 70)
        self.assertLessEqual(alignment, 25)

    def test_intent_alignment_rewards_declared_change(self):
        flags = {k: False for k in (
            "behavior", "dependency", "config", "authority",
            "failure", "tests", "input", "assumption", "contradiction"
        )}
        flags["dependency"] = True
        surprise, alignment = pr_proof.scores(
            "Bump dependency",
            "Upgrade package only.",
            flags,
        )
        self.assertEqual(alignment, 100)
        self.assertLess(surprise, 30)

    def test_authority_failure_untested_blocks(self):
        findings = [
            pr_proof.Finding("authority", "review", "authority"),
            pr_proof.Finding("failure_modes", "review", "failure"),
            pr_proof.Finding("tests", "review", "untested"),
        ]
        impact, verdict = pr_proof.posture(findings, 50, 70)
        self.assertEqual(impact, "HIGH")
        self.assertEqual(verdict, "BLOCK")


    def test_cross_representation_contradiction_requires_surviving_disagreement(self):
        with mock.patch.object(pr_proof, "files_changed", return_value={"config/retry.yaml": "M"}), \
             mock.patch.object(pr_proof, "diff_lines", return_value=([], [])), \
             mock.patch.object(
                 pr_proof,
                 "cross_representation_contradictions",
                 return_value=["rollback_enabled: false @ config/retry.yaml <> true @ README.md"],
             ):
            findings, flags = pr_proof.analyze_diff("base", "head")
        self.assertTrue(flags["contradiction"])
        self.assertTrue(any(f.category == "contradictions" for f in findings))

    def test_declaration_change_alone_is_not_a_contradiction(self):
        with mock.patch.object(pr_proof, "files_changed", return_value={"config/retry.yaml": "M"}), \
             mock.patch.object(pr_proof, "diff_lines", return_value=(["count: 5"], ["count: 3"])), \
             mock.patch.object(pr_proof, "cross_representation_contradictions", return_value=[]):
            findings, flags = pr_proof.analyze_diff("base", "head")
        self.assertFalse(flags["contradiction"])
        self.assertFalse(any(f.category == "contradictions" for f in findings))

    def test_extracts_retry_declarations_across_representations(self):
        doc = "- retry count is 5\n- timeout is 10 seconds\n- rollback is enabled\n"
        cfg = "retry:\n  count: 5\n  timeout_seconds: 10\n  rollback_enabled: false\n"
        self.assertIn(("retry_count", "5"), pr_proof.extract_declarations("README.md", doc))
        self.assertIn(("timeout_seconds", "10"), pr_proof.extract_declarations("README.md", doc))
        self.assertIn(("rollback_enabled", "true"), pr_proof.extract_declarations("README.md", doc))
        self.assertIn(("rollback_enabled", "false"), pr_proof.extract_declarations("config.yaml", cfg))


    def test_render_quotes_evidence(self):
        proof = pr_proof.Proof(
            version="0.1.0",
            base="main",
            head="HEAD",
            changed_files=1,
            findings=[
                pr_proof.Finding(
                    "assumptions",
                    "review",
                    "Assumption changed",
                    ["# cache must be available"],
                )
            ],
            surprise_score=50,
            intent_alignment=50,
            overall_impact="MODERATE",
            verdict="REVIEW",
            proof_hash="abc",
        )
        rendered = pr_proof.render(proof)
        self.assertIn("`# cache must be available`", rendered)
        self.assertNotIn("\n  - # cache must be available", rendered)


    def test_spoofed_marker_comment_is_not_owned(self):
        spoofed = {
            "body": pr_proof.MARKER + "\nforged",
            "user": {"login": "attacker", "type": "User"},
        }
        owned = {
            "body": pr_proof.MARKER + "\nreal",
            "user": {"login": "github-actions[bot]", "type": "Bot"},
        }
        self.assertFalse(pr_proof.is_own_proof_comment(spoofed))
        self.assertTrue(pr_proof.is_own_proof_comment(owned))

    def test_own_comment_is_found_after_a_hundred_others(self):
        other = [{"body": "hi", "user": {"login": "a", "type": "User"}}] * 100
        mine = {"id": 7, "body": pr_proof.MARKER, "user": {"login": "github-actions[bot]", "type": "Bot"}}
        calls = []

        def api(method, url, token, payload=None):
            calls.append((method, url))
            return (other if url.endswith("&page=1") else [mine]) if method == "GET" else None

        with mock.patch.object(pr_proof, "api", api), mock.patch.dict("os.environ", {"DDC_GITHUB_TOKEN": "x"}):
            pr_proof.upsert_comment("new", "o/r", 1)
        self.assertEqual([m for m, _ in calls], ["GET", "GET", "PATCH"])


class RealRepository(unittest.TestCase):
    """Runs the command line against small real pull requests."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.git("init", "-q", "-b", "main")
        self.write("app.py", "a = 1\n")
        self.write("tests/test_a.py", "assert 1\n")
        self.write("run.sh", "set -e\n")
        self.commit()
        self.git("checkout", "-q", "-b", "change")

    def git(self, *args):
        who = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
        subprocess.run(["git", *args], cwd=self.dir, check=True, env={**os.environ, **who}, stdout=subprocess.DEVNULL)

    def write(self, name, content):
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "x")

    def proof(self, title="change the logic", base="main", **env):
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "DDC_"))}
        done = subprocess.run([sys.executable, pr_proof.__file__, "analyze", "--base=" + base, "--title", title, "--output", str(self.dir / ".git/proof.json")],
                              cwd=self.dir, env={**clean, **env}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
        self.code, self.err = done.returncode, done.stderr
        path = self.dir / ".git/proof.json"
        data = json.loads(path.read_text()) if path.exists() else {"findings": []}
        return data, {f["category"]: f for f in data["findings"] if f["severity"] == "review"}

    def test_scripts_containers_and_sql_are_code(self):
        for name in ("run.sh", "Dockerfile", "db/drop.sql", "infra.tf"):
            with self.subTest(name):
                self.write(name, "set -e\nmore\n")
                self.commit()
                data, review = self.proof("Docs only typo")
                self.assertNotEqual(data["verdict"], "PASS")
                self.assertIn("tests", review)

    def test_a_kind_of_file_nobody_knows_is_never_a_silent_pass(self):
        self.write("model.weird", "x\n")
        self.commit()
        data, review = self.proof()
        self.assertEqual(data["verdict"], "REVIEW")
        self.assertEqual(review["not_analyzed"]["evidence"], ["model.weird"])

    def test_removed_tests_are_not_test_evidence(self):
        self.write("app.py", "a = 2\n")
        (self.dir / "tests/test_a.py").unlink()
        self.commit()
        data, _ = self.proof()
        said = [f["summary"] for f in data["findings"] if f["category"] == "tests" and f["severity"] == "review"]
        self.assertEqual(said, ["1 test file(s) removed", "Implementation changed without a test-file change"])

    def test_lines_that_look_like_diff_headers_are_read(self):
        self.write("app.py", "a = 1\n++ permission\n")
        self.commit()
        self.assertIn("++ permission", self.proof()[1]["authority"]["evidence"])

    def test_gitattributes_cannot_hide_a_file(self):
        self.write(".gitattributes", "*.py -diff\n")
        self.write("app.py", "a = 1\npermission = 'admin'\n")
        self.commit()
        self.assertIn("authority", self.proof()[1])

    def test_a_file_in_another_encoding_does_not_stop_it(self):
        self.write("app.py", b"a = 'caf\xe9'\nrole = 1\n")
        self.commit()
        data, review = self.proof()
        self.assertEqual(self.code, 0, self.err)
        self.assertIn("authority", review)

    def test_missing_base_and_misspelled_gate_stop_with_an_error(self):
        self.proof(base="nowhere")
        self.assertEqual(self.code, 1)
        self.assertIn("fetch-depth: 0", self.err)
        self.proof(base="--output=x")
        self.assertEqual(self.code, 1)
        self.proof(DDC_FAIL_ON="blok")
        self.assertEqual(self.code, 1)

    def test_removed_lines_are_evidence(self):
        self.write("app.py", "a = 1\ndef rollback(): pass\n")
        self.git("checkout", "-q", "main")
        self.commit()
        self.git("branch", "-qf", "change")
        self.git("checkout", "-q", "change")
        self.write("app.py", "a = 1\n")
        self.commit()
        self.assertIn("removed: def rollback(): pass", self.proof()[1]["failure_modes"]["evidence"])

    def test_a_document_that_now_disagrees_with_the_code(self):
        self.write("README.md", "The retry count is 3.\nretry count: 3\n")
        self.commit()
        self.write("app.py", "RETRY_COUNT = 5\n")
        self.commit()
        self.assertEqual(self.proof()[1]["contradictions"]["evidence"], ["retry_count: 3 @ README.md <> 5 @ app.py"])
        (self.dir / "README.md").unlink()
        self.write("elsewhere", "retry count: 3\n")
        (self.dir / "README.md").symlink_to("elsewhere")
        self.commit()
        self.assertNotIn("contradictions", self.proof()[1])

    def test_the_base_named_by_github_is_used(self):
        self.write("app.py", "a = 2\n")
        self.commit()
        for env in ({"GITHUB_BASE_REF": "main"}, {"DDC_BASE": "main"}, {}):
            with mock.patch.dict("os.environ", env):
                here = os.getcwd()
                os.chdir(self.dir)
                try:
                    self.assertEqual(pr_proof.resolve_base(None), "main")
                finally:
                    os.chdir(here)
        self.assertEqual(self.proof()[0]["changed_files"], 1)

    def test_the_gate(self):
        self.write("app.py", "try:\n  role = 1\nexcept Exception:\n  pass\n")
        self.commit()
        data, _ = self.proof("Refactor only")
        self.assertEqual((data["verdict"], self.code), ("BLOCK", 0))
        self.proof("Refactor only", DDC_FAIL_ON="block")
        self.assertEqual(self.code, 2)


if __name__ == "__main__":
    unittest.main()
