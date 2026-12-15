"""tools/selector_models.py: domains, per-domain models and keys, configured without hand-editing JSON."""
from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import selector_models as sm  # noqa: E402


class SelectorModels(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old = (sm.ROOT, sm.MODELS, sm.SCOPES, sm.SECRETS)
        sm.MODELS = os.path.join(self.tmp, "config", "selector", "models.json")
        sm.SCOPES = os.path.join(self.tmp, "scopes.json")
        sm.SECRETS = os.path.join(self.tmp, "secrets")
        with open(sm.SCOPES, "w") as fh:
            json.dump({"remotes": {"acme/": "org:acme"}}, fh)
        self.addCleanup(lambda: setattr(sm, "MODELS", self.old[1]) or setattr(sm, "SCOPES", self.old[2])
                        or setattr(sm, "SECRETS", self.old[3]))

    def run_cmd(self, *argv, stdin=None):
        out, err = io.StringIO(), io.StringIO()
        old_in = sys.stdin
        sys.stdin = io.StringIO(stdin) if stdin is not None else old_in
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = sm.main(list(argv))
        finally:
            sys.stdin = old_in
        return code, out.getvalue() + err.getvalue()

    def test_a_domain_model_needs_its_domain_defined_first(self):
        code, msg = self.run_cmd("add", "work", "--provider", "anthropic", "--model", "claude-haiku-5-5", "--domain", "acme")
        self.assertEqual(code, 2)
        self.assertIn("unknown domain", msg)
        self.assertFalse(os.path.exists(sm.MODELS))

    def test_domain_then_model_then_key(self):
        self.assertEqual(self.run_cmd("domain", "acme", "--org", "org:acme", "--account", "@Acme.com")[0], 0)
        cfg = json.load(open(sm.SCOPES))
        self.assertEqual(cfg["domains"]["acme"], {"orgs": ["org:acme"], "accounts": ["@acme.com"]})
        self.assertEqual(cfg["remotes"], {"acme/": "org:acme"}, "the rest of scopes.json is kept")
        code, msg = self.run_cmd("add", "work", "--provider", "anthropic", "--model", "claude-haiku-5-5", "--domain", "acme")
        self.assertEqual(code, 0, msg)
        doc = json.load(open(sm.MODELS))
        self.assertEqual([m["name"] for m in doc["models"]], ["local", "work"], "the current local model is kept first")
        self.assertEqual(doc["models"][1]["domains"], ["acme"])
        self.assertIn("no key yet", msg)
        code, msg = self.run_cmd("key", "work", stdin="sk-test-123\n")
        self.assertEqual(code, 0, msg)
        kp = os.path.join(sm.SECRETS, "work.key")
        self.assertEqual(open(kp).read(), "sk-test-123\n")
        self.assertEqual(stat.S_IMODE(os.stat(kp).st_mode), 0o600)
        self.assertNotIn("sk-test-123", msg, "the key is never printed")
        code, msg = self.run_cmd("list")
        self.assertIn("only for acme", msg)
        self.assertIn("key present", msg)
        self.assertNotIn("sk-test-123", msg)

    def test_hosted_openai_gets_an_empty_extra_body_and_bad_input_is_refused(self):
        self.assertEqual(self.run_cmd("add", "or", "--provider", "openai", "--model", "q",
                                      "--url", "https://openrouter.ai/api/v1")[0], 0)
        self.assertEqual(json.load(open(sm.MODELS))["models"][-1]["extra_body"], {})
        self.assertEqual(self.run_cmd("add", "x", "--provider", "openai", "--model", "q")[0], 2, "openai needs --url")
        self.assertEqual(self.run_cmd("domain", "bad", "--org", "acme")[0], 2, "orgs are org: scopes")
        self.assertEqual(self.run_cmd("remove", "or")[0], 0)
        self.assertEqual([m["name"] for m in json.load(open(sm.MODELS))["models"]], ["local"])


if __name__ == "__main__":
    unittest.main()
