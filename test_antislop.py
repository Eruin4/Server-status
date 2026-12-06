import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.antislop import DEFAULT_CONFIG, scan_path


ROOT = Path(__file__).parent
FIXTURES = ROOT / "tests/fixtures/antislop"


class AntislopTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads(DEFAULT_CONFIG.read_text())
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def check_source(self, source, suffix=".py"):
        path = self.root / ("fixture" + suffix)
        path.write_text(source)
        return scan_path(path, self.config)

    def test_each_rule_has_a_flagging_fixture_in_both_languages(self):
        for rule in self.config["rules"]:
            for language in ("py", "js"):
                with self.subTest(rule=rule, language=language):
                    source = (FIXTURES / f"{rule}.{language}.fixture").read_text()
                    found = self.check_source(source, "." + language)
                    self.assertIn(rule, [f["rule"] for f in found])
                    expected = "error" if rule in ("stub-body", "hardcoded-secret") else "warning"
                    self.assertTrue(any(f["rule"] == rule and f["severity"] == expected for f in found))

    def test_clean_fixtures(self):
        for language in ("py", "js"):
            with self.subTest(language=language):
                source = (FIXTURES / f"clean.{language}.fixture").read_text()
                self.assertEqual(self.check_source(source, "." + language), [])

    def test_html_script_findings_use_html_line_numbers(self):
        source = '<style>/* ---- */</style>\n<p>TODO</p>\n<script>\n// Step 1: read\nread();\n</script>'
        found = self.check_source(source, ".html")
        self.assertEqual([(f["line"], f["rule"]) for f in found], [(4, "step-comment")])

    def test_python_stub_variants(self):
        for body in ("...", "return", "return None", "return []", "return {}", "raise NotImplementedError()"):
            with self.subTest(body=body):
                self.assertIn("stub-body", [f["rule"] for f in self.check_source("def hook():\n    " + body)])

    def test_javascript_stub_variants(self):
        for source in ('const hook = () => { return null; };',
                       'function hook() { /* unfinished */ }',
                       'function hook() { throw new Error("not implemented"); }'):
            with self.subTest(source=source):
                self.assertIn("stub-body", [f["rule"] for f in self.check_source(source, ".js")])

    def test_block_fallback_and_unreachable_branches(self):
        for source, rule in [('read().catch(() => { return ""; });', "silent-fallback"),
                             ('read().catch(function () { return null; });', "silent-fallback"),
                             ('try { read(); } catch (e) { value = null; }', "silent-fallback"),
                             ('read().catch(() => {});', "empty-handler"),
                             ('if (false) { read(); }', "dead-code")]:
            with self.subTest(source=source):
                self.assertIn(rule, [f["rule"] for f in self.check_source(source, ".js")])
        self.assertIn("dead-code", [f["rule"] for f in self.check_source("if False:\n    read()")])

    def test_ignores_only_comment_markers(self):
        self.assertEqual(self.check_source("# Step 1: read  antislop: ignore - required procedure\nread()"), [])
        found = self.check_source('note = "antislop: ignore"\n# Step 1: read\nread()')
        self.assertEqual(found[0]["line"], 2)

    def test_generated_and_excluded_paths_and_symlinks(self):
        self.assertEqual(self.check_source("# Automatically generated; do not edit\n# TODO: generated code\ndef hook():\n    pass"), [])
        self.assertEqual(self.check_source("// @generated\nfunction hook() {}", ".js"), [])
        for directory in ("secrets", "vendor", "generated"):
            folder = self.root / directory
            folder.mkdir()
            (folder / "unread.py").write_text("def hook():\n    pass")
        self.assertEqual(scan_path(self.root / "secrets/unread.py", self.config), [])
        (self.root / "linked-directory").symlink_to(self.root / "secrets", target_is_directory=True)
        self.assertEqual(scan_path(self.root / "linked-directory/unread.py", self.config), [])
        (self.root / "link.py").symlink_to(self.root / "secrets/unread.py")
        self.config["exclude_globs"].append("ignored.py")
        (self.root / "ignored.py").write_text("def hook():\n    pass")
        (self.root / "fixture.js").unlink()
        (self.root / "fixture.py").unlink()
        self.assertEqual(scan_path(self.root, self.config), [])

    def test_all_secret_kinds_are_redacted(self):
        samples = {
            "aws-access-key": "AKIA" + "A" * 16,
            "github-token": "ghp_" + "a" * 24,
            "private-key": "-----BEGIN " + "PRIVATE KEY-----",
            "service-api-key": "sk-" + "a" * 24,
        }
        for kind, sample in samples.items():
            for language in (".py", ".js"):
                with self.subTest(kind=kind, language=language):
                    source = "value = " + json.dumps(sample)
                    findings = self.check_source(source, language)
                    self.assertEqual(len(findings), 1)
                    self.assertEqual(findings[0]["message"], kind)
                    self.assertNotIn(sample, json.dumps(findings))

    def test_comments_strings_and_context_are_distinct(self):
        self.assertEqual(self.check_source('raise ValueError("failed", "device read")'), [])
        self.assertEqual(self.check_source('throw new Error("failed" + operation);', ".js"), [])
        self.assertEqual(self.check_source('const access_token = `prefix-${id}`;', ".js"), [])
        self.assertEqual(self.check_source('try:\n    read()\nexcept OSError:\n    pass  # antislop: ignore - deliberate optional probe'), [])

    def test_missing_input_and_invalid_config_fail_closed(self):
        command = [sys.executable, "-B", str(ROOT / "tools/antislop.py")]
        result = subprocess.run(command + [str(self.root / "missing")], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        config = self.root / "invalid.json"
        config.write_text('{}')
        result = subprocess.run(command + [str(self.root), "--config", str(config)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)

    def test_patterns_and_severity_can_be_tuned_without_code(self):
        self.config["rules"]["step-comment"]["pattern"] = "^phase"
        self.config["rules"]["step-comment"]["severity"] = "error"
        found = self.check_source("# phase one\nread()")
        self.assertEqual([(f["rule"], f["severity"]) for f in found], [("step-comment", "error")])
        self.config["rules"]["step-comment"]["severity"] = "off"
        self.assertEqual(self.check_source("# phase one\nread()"), [])

    def test_cli_formats_exit_codes_and_secret_redaction(self):
        path = self.root / "input.py"
        command = [sys.executable, "-B", str(ROOT / "tools/antislop.py"), str(path)]
        for source, expected in [("value = 1", 0), ("# Step 1: read\nread()", 0),
                                 ('api_key = "fake-fixture-credential"', 1)]:
            path.write_text(source)
            for mode in ([], ["--json"]):
                with self.subTest(source=source, mode=mode):
                    result = subprocess.run(command + mode, capture_output=True, text=True)
                    self.assertEqual(result.returncode, expected)
                    self.assertNotIn("fake-fixture-credential", result.stdout + result.stderr)
                    if mode:
                        findings = json.loads(result.stdout)
                        if expected:
                            self.assertEqual(findings[0]["message"], "credential-assignment")
                    elif expected:
                        self.assertEqual(result.stdout.strip(), f"{path}:1:hardcoded-secret:credential-assignment")
        path.write_text('def broken(\n    "fake-fixture-credential"')
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("fake-fixture-credential", result.stderr)


if __name__ == "__main__":
    unittest.main()
