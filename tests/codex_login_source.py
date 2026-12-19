#!/usr/bin/env python3
"""An isolated worker spends Codex only on a login that is still the one it was copied from.

isolate_home() copies the operator's Codex auth.json into the worker's own $CODEX_HOME once, records
the source directory, and mirror_creds() then follows that source's rotations. Two ways that copy
could be spent on the wrong login:

  - slot reuse: a worker id first started from one $CODEX_HOME is started again, under the same OS
    account, from another. The new login was never copied (the copy already exists) and mirroring
    keeps following the old source, so the worker would bill the earlier login;
  - a removed source: mirror_creds() keeps the copy when the source is missing or unreadable (so a
    torn read never blanks a good credential), which also left the copy usable after the operator
    logged out or removed that login.

Neither may stop legitimate use: a same-directory refresh or account switch is mirrored and
accepted, a restored login works again, and nothing deletes the copy or the worker's other data.
All credentials here are synthetic, in temporary homes; nothing reaches a network.
Exit 0 = every case agrees; 1 = a mismatch.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import base64
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import tauceti_worker as tc

agents, quota = tc.agents, tc.quota
fails = 0


def check(name, got, want):
    global fails
    ok = got == want
    fails += not ok
    print(f"[{'OK ' if ok else 'XX '}] {name}: got {got!r} want {want!r}")


def raises(fn, exc):
    try:
        fn()
    except exc as error:
        return str(error) or type(error).__name__
    return None


def jwt(claims: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{body}.signature"


def login(email: str, serial: int = 1) -> dict:
    """A synthetic ChatGPT-mode auth.json. `serial` stands for a refreshed access token."""
    acct = "acct-" + email.split("@")[0]
    return {
        "OPENAI_API_KEY": None,
        "auth_mode": "chatgpt",
        "tokens": {
            "account_id": acct,
            "access_token": jwt({"https://api.openai.com/profile": {"email": email}, "n": serial}),
            "id_token": jwt({"email": email, "https://api.openai.com/auth": {"chatgpt_account_id": acct}}),
            "refresh_token": f"rt-{email}-{serial}",
        },
    }


def save(directory: Path, auth: dict) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "auth.json").write_text(json.dumps(auth))


ENV = ("HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "TAUCETI_DATA_HOME", "TAUCETI_AGY_HOME")
ENV += ("TAUCETI_KIRO_HOME", "TAUCETI_KIRO_DATA_DIR", "TAUCETI_KIRO_PROCESS_HOME", "TAUCETI_KIRO_XDG_DATA_HOME")
ENV += ("GH_CONFIG_DIR", "GIT_CONFIG_GLOBAL")
saved_env = {k: os.environ.get(k) for k in ENV}


def restore_env():
    for k, v in saved_env.items():
        os.environ.pop(k, None)
        if v is not None:
            os.environ[k] = v


def start(platform, real, iso, codex_home, agent):
    """isolate_home for a worker whose slot lives at `iso`, started with $CODEX_HOME=`codex_home`."""
    saved_platform, saved_iso = agents.sys.platform, agents._worker_iso_home
    try:
        restore_env()
        for k in ENV:
            os.environ.pop(k, None)
        os.environ["HOME"] = str(real)
        os.environ["CODEX_HOME"] = str(codex_home)
        agents.sys.platform = platform
        agents._worker_iso_home = lambda wid, _base=None: Path(iso)
        agents.isolate_home("worker1", agent=agent)
    finally:
        agents.sys.platform, agents._worker_iso_home = saved_platform, saved_iso
        restore_env()


def refused(*args):
    """The refusal isolate_home gives for start(*args), or None if it was accepted."""
    try:
        start(*args)
    except tc.Die as error:
        return str(error)
    return None


# --- slot reuse across two Codex logins under one OS account ----------------------------------
for platform in ("darwin", "linux"):
    with tempfile.TemporaryDirectory() as root:
        root = Path(root)
        real, iso = root / "real", root / "iso"
        (real / ".claude").mkdir(parents=True)
        (real / ".config" / "gh").mkdir(parents=True)
        alice, bob = root / "alice-codex", root / "bob-codex"
        save(alice, login("alice@example.com"))
        save(bob, login("bob@example.com"))
        copy, marker = iso / ".codex" / "auth.json", iso / ".codex" / ".tauceti-creds-source"

        start(platform, real, iso, alice, "auto")
        check(f"{platform}: first start records Alice's login as the source", marker.read_text(), str(alice))
        seeded = copy.read_bytes()

        # Alice signs out; Bob starts the same worker id with his own login.
        (alice / "auth.json").unlink()
        for agent in ("auto", "codex"):
            error = refused(platform, real, iso, bob, agent)
            check(f"{platform}/{agent}: reused slot with another Codex login is refused", error is not None, True)
            check(f"{platform}/{agent}: the refusal names the recorded login", str(alice) in (error or ""), True)
            check(f"{platform}/{agent}: the copy is kept as it was", copy.read_bytes(), seeded)
            check(f"{platform}/{agent}: the marker still names Alice", marker.read_text(), str(alice))
        # Alice's directory may also still be live: still refused, since it is not the login selected.
        save(alice, login("alice@example.com"))
        check(
            f"{platform}: refused even while the recorded login is still present",
            refused(platform, real, iso, bob, "codex") is not None,
            True,
        )
        # An agent that never reads Codex is not stopped, and nothing is re-seeded under Alice's marker,
        # even when the copy is gone and would otherwise be taken afresh.
        copy.unlink()
        check(f"{platform}: a Claude-only start is not refused", refused(platform, real, iso, bob, "claude"), None)
        check(f"{platform}: a Claude-only start does not seed Bob's login", copy.exists(), False)
        check(f"{platform}: ... and leaves the marker naming Alice", marker.read_text(), str(alice))
        copy.write_bytes(seeded)
        # The same directory under another path is the same login.
        alias = root / "alias"
        alias.symlink_to(alice)
        check(
            f"{platform}: a symlinked path to the recorded login is accepted",
            refused(platform, real, iso, alias, "codex"),
            None,
        )
        check(
            f"{platform}: restarting on the recorded login is accepted",
            refused(platform, real, iso, alice, "auto"),
            None,
        )
        # A marker left empty names no login to go back to; the refusal must not invent one.
        recorded = marker.read_text()
        marker.write_text("")
        error = refused(platform, real, iso, bob, "codex")
        check(f"{platform}: an empty marker is refused", error is not None, True)
        check(f"{platform}: ... without a CODEX_HOME to restore", "CODEX_HOME=" in (error or ""), False)
        marker.write_text(recorded)
        # The recovery the message describes keeps everything else in the worker home.
        keep = iso / "keep-me"
        keep.write_text("worker data")
        copy.unlink()
        marker.unlink()
        check(
            f"{platform}: after removing the copy, Bob's start is accepted",
            refused(platform, real, iso, bob, "codex"),
            None,
        )
        check(f"{platform}: ... and records Bob's login", marker.read_text(), str(bob))
        check(f"{platform}: ... and keeps the worker's other data", keep.read_text(), "worker data")

# --- a copy whose source is gone or changed ---------------------------------------------------
tmp = Path(tempfile.mkdtemp(prefix="tauceti-codex-source-"))
source, home = tmp / "operator-codex", tmp / "worker"
mirror = home / ".codex"
mirror.mkdir(parents=True)
save(source, login("kim@example.com"))
(mirror / "auth.json").write_text((source / "auth.json").read_text())  # isolate_home's one-time copy
(mirror / ".tauceti-creds-source").write_text(str(source))
os.environ["CODEX_HOME"] = str(mirror)
os.environ["TAUCETI_DATA_HOME"] = str(home)
Cfg = SimpleNamespace(home=home, quota_cache=tmp / "quota-cache", checkout=tmp / "checkout")
no_claude = tc.Provider("claude", False, None, error="fixture: claude unavailable")
network = []


def offline(*_a, **_k):
    network.append(1)
    return 429, {}, 600


def selection(mode):
    """(chosen, codex verdict) for a round in `mode`, with no network and Claude unavailable."""
    with patch.object(tc.Quota, "claude", lambda *_a, **_k: no_claude):
        chosen, snap = tc.Quota(Cfg).choose(None if mode == "auto" else mode, refresh=True)
    return chosen, snap["codex"]


def launch():
    """A host launch of codex; reaching the process spawn would be a failure."""
    with patch.object(agents, "owned_process", side_effect=AssertionError("launched")):
        return raises(
            lambda: agents.run_agent_proc(["codex"], env={}, logdir=tmp, label="t", provider="codex", quota_cfg=Cfg),
            tc.NoProgress,
        )


try:
    with patch.object(quota, "_http_get_json", offline):
        check("present source: the check mirrors the seed copy and accepts it", quota.codex_mirror_current(home), True)
        check(
            "present source: launch gate passes",
            raises(lambda: quota.require_codex_mirror("codex", Cfg), tc.NoProgress),
            None,
        )
        check("present source: the copy is now current", quota.codex_mirror_current(home), True)
        stripped = json.loads((mirror / "auth.json").read_text())["tokens"]["refresh_token"]
        check("the copy carries no real refresh token", stripped, quota.CODEX_RT_PLACEHOLDER)

        # The operator logs out: the source file goes away.
        (source / "auth.json").unlink()
        kept = (mirror / "auth.json").read_bytes()
        for mode in ("auto", "codex"):
            network.clear()
            chosen, verdict = selection(mode)
            check(f"missing source, {mode}: codex is not chosen", chosen, None)
            check(f"missing source, {mode}: says why", "isolated Codex login" in (verdict.error or ""), True)
            check(f"missing source, {mode}: no usage request under the stale copy", network, [])
        check(
            "missing source: --account is not certified",
            tc.Quota(Cfg).codex_account_problem("kim@example.com") is None,
            False,
        )
        check("missing source: host launch is refused", "isolated Codex login" in (launch() or ""), True)
        check(
            "missing source: mixed reviewer list is refused",
            raises(lambda: quota.require_codex_mirror("claude, codex", Cfg), tc.NoProgress) is not None,
            True,
        )
        check(
            "missing source: a Claude-only launch is not affected",
            raises(lambda: quota.require_codex_mirror("claude", Cfg), tc.NoProgress),
            None,
        )
        check("missing source: the copy is kept for recovery", (mirror / "auth.json").read_bytes(), kept)

        # Torn or unusable sources are not a usable login either.
        for blob in ("{", "[]", '{"tokens": 42}', '{"tokens": {"access_token": " "}}'):
            (source / "auth.json").write_text(blob)
            check(
                f"unusable source {blob!r}: launch is refused",
                raises(lambda: quota.require_codex_mirror("codex", Cfg), tc.NoProgress) is not None,
                True,
            )
            check(f"unusable source {blob!r}: the copy is kept", (mirror / "auth.json").read_bytes(), kept)

        # Restored: the same login comes back, already refreshed.
        save(source, login("kim@example.com", serial=2))
        for mode in ("auto", "codex"):
            chosen, verdict = selection(mode)
            check(
                f"restored, {mode}: codex verdict no longer blames the login",
                "isolated Codex login" in (verdict.error or ""),
                False,
            )
        check(
            "restored: launch gate passes",
            raises(lambda: quota.require_codex_mirror("codex", Cfg), tc.NoProgress),
            None,
        )

        # Rotated since the round's last mirror: the launch gate mirrors first, so it is not refused.
        save(source, login("kim@example.com", serial=3))
        check(
            "rotated: launch gate accepts a refresh",
            raises(lambda: quota.require_codex_mirror("codex", Cfg), tc.NoProgress),
            None,
        )
        token = json.loads((mirror / "auth.json").read_text())["tokens"]["access_token"]
        check(
            "rotated: the copy now holds the new token",
            token,
            login("kim@example.com", serial=3)["tokens"]["access_token"],
        )
        # An account switch in the source directory is the operator's to make, and is followed.
        save(source, login("lee@example.com"))
        check(
            "switched in place: launch gate accepts it",
            raises(lambda: quota.require_codex_mirror("codex", Cfg), tc.NoProgress),
            None,
        )
        check(
            "switched in place: --account sees the new login",
            tc.Quota(Cfg).codex_account_problem("lee@example.com"),
            None,
        )

        # A refresh that lands while the check runs: the copy matches what was just mirrored.
        real_mirror = quota._mirror_creds_file

        def mirror_then_rotate(*args, **kwargs):
            result = real_mirror(*args, **kwargs)
            save(source, login("lee@example.com", serial=9))
            return result

        with patch.object(quota, "_mirror_creds_file", mirror_then_rotate):
            check(
                "rotated during the check: not refused",
                raises(lambda: quota.require_codex_mirror("codex", Cfg), tc.NoProgress),
                None,
            )
        # A source caught mid-write is retried rather than refused.
        real_read, torn = quota._read_json_file, []

        def torn_once(path):
            if path == source / "auth.json" and not torn:
                torn.append(path)
                return None
            return real_read(path)

        with patch.object(quota, "_read_json_file", torn_once):
            check(
                "torn source read: retried, not refused",
                raises(lambda: quota.require_codex_mirror("codex", Cfg), tc.NoProgress),
                None,
            )
        check("torn source read: the torn read happened", len(torn), 1)
        # The refusal names the directory to sign in again, never a bare `codex login`.
        (source / "auth.json").unlink()
        error = raises(lambda: quota.require_codex_mirror("codex", Cfg), tc.NoProgress)
        check("refusal names the source directory", f"CODEX_HOME={source}" in (error or ""), True)
        save(source, login("lee@example.com"))

        # A first-time setup with no copy at all keeps its own message.
        saved_copy = (mirror / "auth.json").read_bytes()
        (mirror / "auth.json").unlink()
        (source / "auth.json").unlink()  # never signed in
        check("no login anywhere: the pacer says so plainly", selection("codex")[1].error, "no ~/.codex/auth.json")
        (mirror / "auth.json").write_bytes(saved_copy)

        # An API-key login is not mirrored; its seeded copy stays usable while the source keeps that key.
        save(source, {"OPENAI_API_KEY": "sk-synthetic", "auth_mode": "apikey", "tokens": None})
        (mirror / "auth.json").write_text((source / "auth.json").read_text())
        check(
            "API-key login: launch is accepted",
            raises(lambda: quota.require_codex_mirror("codex", Cfg), tc.NoProgress),
            None,
        )
        save(source, {"OPENAI_API_KEY": "sk-other", "auth_mode": "apikey", "tokens": None})
        check(
            "API-key login replaced at the source: launch is refused",
            raises(lambda: quota.require_codex_mirror("codex", Cfg), tc.NoProgress) is not None,
            True,
        )
        save(source, login("lee@example.com"))
        (mirror / "auth.json").write_bytes(saved_copy)

        # Same access token but a different login around it is not current.
        changed = login("lee@example.com")
        changed["tokens"]["account_id"] = "acct-elsewhere"
        save(source, changed)
        with patch.object(quota, "_write_json_atomic", side_effect=OSError("read-only")):
            check(
                "unmirrorable change: launch is refused",
                raises(lambda: quota.require_codex_mirror("codex", Cfg), tc.NoProgress) is not None,
                True,
            )
        check(
            "mirrorable identity change: launch is accepted",
            raises(lambda: quota.require_codex_mirror("codex", Cfg), tc.NoProgress),
            None,
        )

        # A lost marker inside an isolated home is not an unisolated worker.
        (mirror / ".tauceti-creds-source").unlink()
        check(
            "lost marker: launch is refused",
            raises(lambda: quota.require_codex_mirror("codex", Cfg), tc.NoProgress) is not None,
            True,
        )
        (mirror / ".tauceti-creds-source").write_text(str(source))
        # An unisolated worker reads its live login directly; there is no copy to go stale.
        os.environ.pop("TAUCETI_DATA_HOME")
        plain = SimpleNamespace(home=tmp / "plain")
        os.environ["CODEX_HOME"] = str(tmp / "plain" / ".codex")
        check(
            "unisolated worker: gate does not apply",
            raises(lambda: quota.require_codex_mirror("codex", plain), tc.NoProgress),
            None,
        )
        os.environ["CODEX_HOME"] = str(mirror)
        os.environ["TAUCETI_DATA_HOME"] = str(home)

        # A review launched after its source disappeared is refused before the engine runs, and is
        # not charged to the pull request as a review failure.
        (source / "auth.json").unlink()
        root = tmp / "review"
        worker = SimpleNamespace(
            cfg=tc.Config("fixture", home, root, *(root / n for n in ("state", "co", "store", "sb", "logs", "q"))),
            gh=SimpleNamespace(repo="org/project"),
            rs=SimpleNamespace(review_rounds=lambda *_: 0),
            counters=SimpleNamespace(),
        )
        with (
            patch.object(tc.work_units, "run_to_logfile", side_effect=AssertionError("review engine ran")),
            patch.object(tc.work_units, "record_review_failure") as charged,
        ):
            error = raises(
                lambda: tc.work_units.do_review(
                    worker,
                    None,
                    SimpleNamespace(pr=1, head="a" * 40, contest=None),
                    SimpleNamespace(work_model="codex"),
                    False,
                ),
                tc.NoProgress,
            )
            check("review: refused before the engine runs", "isolated Codex login" in (error or ""), True)
            check("review: not charged as a review failure", charged.called, False)

    # Every launch path checks the copy; dispatch and bubble launches are too heavy to drive here.
    import inspect

    check(
        "dispatch checks the copy",
        "require_codex_mirror(opts.work_model" in inspect.getsource(tc.work_units.dispatch),
        True,
    )
    check(
        "bubble launches check the copy",
        "require_codex_mirror(cred_model, cfg)" in inspect.getsource(agents.run_in_bubble),
        True,
    )
finally:
    restore_env()
    shutil.rmtree(tmp, ignore_errors=True)

print(f"\n{'PASS' if not fails else 'FAIL'}: {fails} mismatch(es)")
sys.exit(1 if fails else 0)
