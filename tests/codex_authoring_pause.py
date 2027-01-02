"""A paused Codex authoring model declines only the candidates that need it."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from fixtures.review_runtime_stub import install_runtime_stub  # noqa: E402

install_runtime_stub()

from tauceti_worker import agents  # noqa: E402
from tauceti_worker import work_units as wu  # noqa: E402
from tauceti_worker.config import NoProgress  # noqa: E402
from tauceti_worker.quota import Quota  # noqa: E402
from tauceti_worker.survey import Candidate, Counters, Survey  # noqa: E402


class PausedAuthoring(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        home = root / "home"
        (home / ".codex").mkdir(parents=True)
        (home / ".codex" / "auth.json").write_text(
            json.dumps({"tokens": {"account_id": "acct-test", "access_token": "initial"}})
        )
        for name in ("state", "cache", "logdir"):
            (root / name).mkdir()
        self.cfg = SimpleNamespace(
            home=home,
            quota_cache=root / "cache",
            state=root / "state",
            logdir=root / "logdir",
            wid="w1",
            sbcache=root / "sb",
            store_dir=root / "review",
        )
        self.w = SimpleNamespace(
            cfg=self.cfg,
            gh=SimpleNamespace(repo="org/repo"),
            claims=SimpleNamespace(),
            rs=None,
            counters=Counters(self.cfg),
        )
        self.pinned = agents.resolve_authoring_profile("codex", cli_model="gpt-6.3-astra")
        self.opts = wu.RoundOpts(
            only=["rebase", "fix", "review"],
            agent="codex",
            work_model="codex",
            sandbox_host=True,
            dry_run=False,
            authoring_profile=self.pinned,
        )
        self.logs = []
        self.calls = []
        patches = [
            patch.dict(
                os.environ,
                {"CODEX_HOME": str(home / ".codex"), "TAUCETI_REVIEW_FIRST": "0", "TAUCETI_ROADMAP_SKIP": ""},
            ),
            patch.object(wu, "_branch_claimed_elsewhere", return_value=False),
            patch.object(wu, "_review_claimed_elsewhere", return_value=False),
            patch.object(wu, "throttle_review"),
            patch.object(wu, "mirror_creds"),
            patch.object(wu, "roadmap_only", return_value=None),
            patch("tauceti_worker.umbrellas.read_umbrella", return_value=None),
            patch("tauceti_worker.survey.me", return_value="science"),
            patch.object(wu, "spread_candidates", side_effect=lambda cs: cs),
            patch.object(wu, "age_spread", side_effect=lambda cs: cs),
            patch.object(wu, "_still_actionable", return_value=True),
            patch.object(wu, "_check_stage_read_quota"),
            patch.object(wu, "_fix_cap_reached", return_value=False),
            patch.object(wu, "_progress_snapshot", return_value=None),
            patch.object(wu.shutil, "which", return_value="/usr/bin/codex"),
            patch.object(wu, "log", side_effect=self.logs.append),
            patch("tauceti_worker.activity.select"),
            patch("tauceti_worker.claude_api.api_mode", return_value=False),
        ]
        for name in ("TAUCETI_AUTHORING_CODEX_MODEL", "TAUCETI_CODEX_MODEL", "TAUCETI_FLEET_ADMISSION_FILE"):
            self.stack.enter_context(patch.dict(os.environ))
            os.environ.pop(name, None)
        for item in patches:
            self.stack.enter_context(item)

        def run_stage(stage, fn, w, sv, c, opts, bubble):
            self.calls.append((stage, c.pr))
            return 0

        self.stack.enter_context(patch.object(wu, "_run_github_stage", side_effect=run_stage))

    def pause(self, model):
        (self.cfg.quota_cache / "codex-authoring-refusal.json").write_text(
            json.dumps({"fp": Quota(self.cfg).codex_account_fingerprint(), "model": model, "until": time.time() + 300})
        )

    def round(self, candidates):
        prepared = Survey(worker_id="w1", roadmap_only="auto")
        prepared._round_scope = (True, False)
        for stage, pr in candidates:
            prepared.kind(stage).actionable = [Candidate(pr, "a" * 40)]
        try:
            return wu.run_round(self.w, self.opts, prepared_survey=prepared)
        except NoProgress as error:
            return error

    def test_paused_fixes_leave_the_review_available(self):
        self.pause(self.pinned.model)
        result = self.round([("rebase", 10), ("fix", 11), ("review", 12)])
        self.assertEqual(result, 0)
        self.assertEqual(self.calls, [("review", 12)])
        pauses = [line for line in self.logs if "authoring paused" in line]
        self.assertEqual(len(pauses), 1)

    def test_only_paused_candidates_raise_the_pause_reason(self):
        self.pause(self.pinned.model)
        result = self.round([("rebase", 10), ("fix", 11)])
        self.assertIsInstance(result, NoProgress)
        self.assertIn("authoring paused until the access recheck", str(result))
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
