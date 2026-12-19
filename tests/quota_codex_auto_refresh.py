#!/usr/bin/env python3
"""With $TAUCETI_CODEX_AUTO_REFRESH=1, the worker renews the operator's Codex access token instead of
stalling on 401.

The Codex twin of quota_auto_refresh.py, and it runs on macOS as well: Codex keeps its credential in a
file on every platform. The cases are the same boundary — a refresh token is single-use, so every path
where it might not be ours to spend (no opt-in, --auto-refresh alone, a placeholder-only mirror, an
inspecting caller, a credential store that is not the file) must leave it alone.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import base64
import json
import os
import shutil
import signal
import sys
import tempfile
import time
import types
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import tauceti_worker as tc  # noqa: E402
from tauceti_worker import oauth  # noqa: E402
from tauceti_worker.quota import CODEX_REFRESH_SKEW_S, CODEX_RT_PLACEHOLDER  # noqa: E402
from tauceti_worker.worker_manager import _worker_configuration_lines  # noqa: E402

fails = 0
DAY = 86400


def check(name, got, expect):
    global fails
    ok = got == expect
    print(f"[{'OK ' if ok else 'XX '}] {name}: {got!r}")
    if not ok:
        print(f"      expected: {expect!r}")
        fails += 1


def jwt(expires_in, plan="plus"):
    claims = {"exp": int(time.time() + expires_in)}
    if plan is not None:
        claims["https://api.openai.com/auth"] = {"chatgpt_plan_type": plan}
    claims = json.dumps(claims).encode()
    return f"header.{base64.urlsafe_b64encode(claims).decode().rstrip('=')}.signature"


# Both windows half elapsed and barely used, so the pace curve says "launchable" and the verdict under
# test is the credential, not the pacing.
USAGE_OK = {
    "rate_limit": {
        "limit_reached": False,
        "primary_window": {"used_percent": 5, "limit_window_seconds": 18000, "reset_after_seconds": 9000},
        "secondary_window": {"used_percent": 5, "limit_window_seconds": 7 * DAY, "reset_after_seconds": 3 * DAY},
    }
}
EXPIRED = "codex token expired; refresh left to the operator"


def auth(access, refresh="operator-refresh"):
    return json.dumps({"auth_mode": "chatgpt", "tokens": {"access_token": access, "refresh_token": refresh}})


def tokens(path):
    return json.loads(path.read_text())["tokens"]


def setup(tmp, *, expires_in=60, refresh="operator-refresh", opt_in=True, plan="plus", claude_opt_in=False):
    """An isolated worker: it reads a MIRROR of the operator's auth.json, with a marker naming the
    original. Returns (quota, source path, mirror path, the access token both start with)."""
    src, dst = tmp / "real" / ".codex", tmp / "iso" / ".codex"
    for d in (src, dst):
        d.mkdir(parents=True)
    (dst / ".tauceti-creds-source").write_text(str(src))
    for key in (
        "CLAUDE_CONFIG_DIR",
        "TAUCETI_AUTO_REFRESH",
        "TAUCETI_CODEX_AUTO_REFRESH",
        "TAUCETI_REFRESH_MIRROR",
        "TAUCETI_CODEX_REFRESH_PLANS",
    ):
        os.environ.pop(key, None)
    os.environ["CODEX_HOME"] = str(dst)
    if opt_in:
        os.environ["TAUCETI_CODEX_AUTO_REFRESH"] = "1"
    if claude_opt_in:
        os.environ["TAUCETI_AUTO_REFRESH"] = "1"
    stale = jwt(expires_in, plan)
    (src / "auth.json").write_text(auth(stale, refresh))
    (dst / "auth.json").write_text(auth(stale, CODEX_RT_PLACEHOLDER))
    # Codex's administrator layers, redirected into the temporary tree.
    etc = tmp / "etc" / "codex"
    etc.mkdir(parents=True)
    tc.quota.CODEX_SYSTEM_CONFIG = etc / "config.toml"
    tc.quota.CODEX_REQUIREMENT_FILES = (etc / "requirements.toml", etc / "managed_config.toml")
    tc.quota.CODEX_MANAGED_PREFERENCES = tmp / "Managed Preferences"
    cfg = types.SimpleNamespace(home=tmp / "iso", quota_cache=tmp / "cache", state=tmp / "state")
    return tc.Quota(cfg), src / "auth.json", dst / "auth.json", stale


def rotates_to(access):
    return patch.object(oauth, "_post_json", return_value=(200, {"access_token": access, "refresh_token": "rt2"}))


def usage_seen(*answers):
    """Record the bearer token each usage read was made with; answer the scripted sequence, then 200."""
    seen, script = [], list(answers)

    def fake(url, headers, timeout=15):
        seen.append(headers["Authorization"])
        return script.pop(0) if script else (200, USAGE_OK, None)

    return seen, patch.object(tc.quota, "_http_get_json", side_effect=fake)


def renews_with(
    tmp, files, *, expires_in=60, first=(200, USAGE_OK, None), plan="plus", named=None, checkout="checkout"
):
    """Write `files` (path relative to tmp -> text), then make one renewing read. Returns how many
    token exchanges it made."""
    quota, src, mirror, stale = setup(tmp, expires_in=expires_in, plan=plan)
    quota.cfg.checkout = tmp / checkout
    if named is not None:
        os.environ["TAUCETI_CODEX_REFRESH_PLANS"] = named
    for rel, text in files.items():
        path = tmp / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    seen, usage = usage_seen(first)
    with rotates_to(jwt(10 * DAY)) as post, usage:
        quota.codex(renew=True)
    return post.call_count


# 1) A credential inside the skew is rotated at the SOURCE, and the fresh token reaches both the
#    isolated worker's mirror and the usage request made in the same call.
tmp = Path(tempfile.mkdtemp())
try:
    fresh = jwt(10 * DAY)
    quota, src, mirror, stale = setup(tmp, expires_in=CODEX_REFRESH_SKEW_S - 60)
    seen, usage = usage_seen()
    with rotates_to(fresh) as post, usage:
        prov = quota.codex(renew=True)
    check("a credential inside the skew is rotated", post.call_count, 1)
    check("the exchange spends the source's refresh token", post.call_args.args[1]["refresh_token"], "operator-refresh")
    check(
        "the rotation writes the operator's source file", tokens(src), {"access_token": fresh, "refresh_token": "rt2"}
    )
    check(
        "the isolated worker's mirror picks it up, placeholder kept",
        tokens(mirror),
        {"access_token": fresh, "refresh_token": CODEX_RT_PLACEHOLDER},
    )
    check("the markers sit beside the source", (src.parent / ".auth.json.refresh.last-success").exists(), True)
    check("...and not beside the mirror", list(mirror.parent.glob(".auth.json.refresh.*")), [])
    check("the same call reads usage with the fresh token", seen, [f"Bearer {fresh}"])
    check("the provider is usable again", prov.available, True)

    # The success marker binds a forced rotation too, so a 401 that arrives right after another worker
    # rotated does not retire the token that worker was just issued.
    seen, usage = usage_seen((401, {}, None))
    with patch.object(oauth, "_post_json") as post, usage:
        prov = quota.codex(refresh=True, renew=True)
    check("a 401 inside the success cooldown does not rotate again", post.call_count, 0)
    check("...and is reported as the credential it is", prov.error, EXPIRED)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

# 2) A credential outside the skew is left alone — and not even locked, since renewal is offered on
#    every loop poll.
tmp = Path(tempfile.mkdtemp())
try:
    quota, src, mirror, stale = setup(tmp, expires_in=CODEX_REFRESH_SKEW_S + 3600)
    seen, usage = usage_seen()
    with patch.object(oauth, "_post_json") as post, usage:
        quota.codex(renew=True)
    check("a live credential is not rotated", post.call_count, 0)
    check("no lock file is created for a live credential", list(src.parent.glob("*.lock")), [])
finally:
    shutil.rmtree(tmp, ignore_errors=True)

# 3) Renewal is opt-in per caller: an inspecting read never rotates, a selection about to launch does.
tmp = Path(tempfile.mkdtemp())
try:
    quota, src, mirror, stale = setup(tmp, expires_in=-60)
    seen, usage = usage_seen((401, {}, None), (401, {}, None))
    with patch.object(oauth, "_post_json") as post, usage:
        plain = quota.codex()
        tc.Quota(quota.cfg).choose("codex", refresh=True)
    check("an inspecting read never rotates", post.call_count, 0)
    check("...even when the endpoint refuses the token", plain.error, EXPIRED)
    check("the credential file is untouched", tokens(src)["access_token"], stale)
    fresh = jwt(10 * DAY)
    with rotates_to(fresh) as post, usage:
        chosen, _snap = tc.Quota(quota.cfg).choose("codex", refresh=True, renew=True)
    check("choose(renew=True) reaches the codex credential", (post.call_count, chosen), (1, "codex"))
finally:
    shutil.rmtree(tmp, ignore_errors=True)

# 4) The Docker shape: the source is itself a placeholder-only mirror, maintained by the dedicated
#    single-writer refresher. There is nothing here the worker may spend.
tmp = Path(tempfile.mkdtemp())
try:
    quota, src, mirror, stale = setup(tmp, refresh=CODEX_RT_PLACEHOLDER)
    seen, usage = usage_seen()
    with patch.object(oauth, "_post_json") as post, usage:
        quota.codex(renew=True)
    check("a placeholder-only source is never rotated", post.call_count, 0)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

# 5) The default. Without the opt-in the worker never touches the operator's refresh token, even on a
#    renewing call with an expiring credential.
tmp = Path(tempfile.mkdtemp())
try:
    quota, src, mirror, stale = setup(tmp, opt_in=False)
    seen, usage = usage_seen()
    with patch.object(oauth, "_post_json") as post, usage:
        quota.codex(renew=True)
    check("without the opt-in nothing rotates", post.call_count, 0)
    check("the stale token is still used as-is", seen, [f"Bearer {stale}"])
    check("the credential file is untouched", tokens(src), {"access_token": stale, "refresh_token": "operator-refresh"})
finally:
    shutil.rmtree(tmp, ignore_errors=True)

# 5b) --auto-refresh vouches for the Claude credential only. A `codex` session renewing the same
#     auth.json takes no TauCeti lock, so --auto-refresh alone must not spend its refresh token, on the
#     skew path or on a 401.
for name, expires_in, first in (("inside the skew", 60, (200, USAGE_OK, None)), ("a 401", 5 * DAY, (401, {}, None))):
    tmp = Path(tempfile.mkdtemp())
    try:
        quota, src, mirror, stale = setup(tmp, expires_in=expires_in, opt_in=False, claude_opt_in=True)
        before = src.read_bytes()
        seen, usage = usage_seen(first)
        with patch.object(oauth, "_post_json") as post, usage:
            quota.codex(refresh=True, renew=True)
        check(f"--auto-refresh alone, {name}: no exchange", post.call_count, 0)
        check(f"--auto-refresh alone, {name}: auth.json is byte-identical", src.read_bytes(), before)
        check(f"--auto-refresh alone, {name}: no refresh markers", list(src.parent.glob(".auth.json.refresh.*")), [])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

# 5c) A misspelt opt-in is not silently off: renewal stands down with a log line, and every command
#     refuses to start.
for value in ("true", "yes", " 1", "2"):
    tmp = Path(tempfile.mkdtemp())
    try:
        quota, src, mirror, stale = setup(tmp, opt_in=False)
        os.environ["TAUCETI_CODEX_AUTO_REFRESH"] = value
        logged = []
        with (
            patch.object(oauth, "_post_json") as post,
            usage_seen()[1],
            patch.object(tc.quota, "log", side_effect=logged.append),
        ):
            quota.codex(renew=True)
        check(f"opt-in {value!r} renews nothing", post.call_count, 0)
        check(f"...and says so ({value!r})", any("TAUCETI_CODEX_AUTO_REFRESH" in line for line in logged), True)
    finally:
        os.environ.pop("TAUCETI_CODEX_AUTO_REFRESH", None)
        shutil.rmtree(tmp, ignore_errors=True)
for value, want in (("1", True), ("0", False), ("", False), (None, False)):
    check(f"opt-in {value!r} parses", tc.quota.codex_auto_refresh(value), want)

# 6) Under a keyring or ephemeral store auth.json is not the credential codex uses, and a leftover file
#    may share its refresh token with the store that is.
tmp = Path(tempfile.mkdtemp())
try:
    quota, src, mirror, stale = setup(tmp)
    (mirror.parent / "config.toml").write_text('cli_auth_credentials_store = "keyring"\n')
    with patch.object(oauth, "_post_json") as post:
        quota.codex(renew=True)
    check("a non-file credential store is never rotated", post.call_count, 0)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

# 6b) An isolated worker spends the SOURCE's refresh token, so the source's own config must be file-backed
#     too; the isolated directory has no config of its own and defaults to file.
for name, body in (
    ("keyring", 'cli_auth_credentials_store = "keyring"\n'),
    ("auto", 'cli_auth_credentials_store = "auto"\n'),
    ("malformed", "cli_auth_credentials_store = [\n"),
):
    tmp = Path(tempfile.mkdtemp())
    try:
        quota, src, mirror, stale = setup(tmp)
        (src.parent / "config.toml").write_text(body)
        seen, usage = usage_seen()
        with rotates_to(jwt(10 * DAY)) as post, usage:
            quota.codex(renew=True)
        check(f"a source store that is {name} is never rotated", post.call_count, 0)
        check(f"...and its refresh token is kept ({name})", tokens(src)["refresh_token"], "operator-refresh")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

tmp = Path(tempfile.mkdtemp())
try:
    quota, src, mirror, stale = setup(tmp)
    (src.parent / "config.toml").write_text('cli_auth_credentials_store = "file"\n')
    with rotates_to(jwt(10 * DAY)) as post, usage_seen()[1]:
        quota.codex(renew=True)
    check("a source store that is file is rotated", post.call_count, 1)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

# 6c) Codex reads /etc/codex/config.toml below the user layer, and requirements.toml and the legacy
#     managed_config.toml above it; a forced macOS managed preference can set the store too. With the
#     user layers silent, an administrator's non-file store is the one codex uses.
KEYRING = 'cli_auth_credentials_store = "keyring"\n'
FILE = 'cli_auth_credentials_store = "file"\n'
SOURCE, WORKER = "real/.codex/config.toml", "iso/.codex/config.toml"
for name, files, expires_in, first, want in (
    ("system keyring", {"etc/codex/config.toml": KEYRING}, 60, (200, USAGE_OK, None), 0),
    ("system keyring, 401 path", {"etc/codex/config.toml": KEYRING}, 5 * DAY, (401, {}, None), 0),
    ("system auto", {"etc/codex/config.toml": 'cli_auth_credentials_store = "auto"\n'}, 60, (200, USAGE_OK, None), 0),
    (
        "unreadable system config",
        {"etc/codex/config.toml": "cli_auth_credentials_store = [\n"},
        60,
        (200, USAGE_OK, None),
        0,
    ),
    (
        "system keyring under a source-only file override",
        {"etc/codex/config.toml": KEYRING, SOURCE: FILE},
        60,
        (200, USAGE_OK, None),
        0,
    ),
    (
        "system keyring under file overrides in both user layers",
        {"etc/codex/config.toml": KEYRING, SOURCE: FILE, WORKER: FILE},
        60,
        (200, USAGE_OK, None),
        1,
    ),
    (
        "requirements keyring",
        {"etc/codex/requirements.toml": KEYRING, SOURCE: FILE, WORKER: FILE},
        60,
        (200, USAGE_OK, None),
        0,
    ),
    (
        "managed_config keyring",
        {"etc/codex/managed_config.toml": KEYRING, SOURCE: FILE, WORKER: FILE},
        60,
        (200, USAGE_OK, None),
        0,
    ),
    ("system file", {"etc/codex/config.toml": FILE}, 60, (200, USAGE_OK, None), 1),
    ("a managed preference", {"Managed Preferences/com.openai.codex.plist": ""}, 60, (200, USAGE_OK, None), 0),
    (
        "a per-user managed preference",
        {"Managed Preferences/someone/com.openai.codex.plist": ""},
        60,
        (200, USAGE_OK, None),
        0,
    ),
):
    tmp = Path(tempfile.mkdtemp())
    try:
        check(f"{name}: exchanges", renews_with(tmp, files, expires_in=expires_in, first=first), want)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# 6e) An unreadable managed-preference directory, at either level, cannot show that no policy applies.
for name, locked in (("root", "Managed Preferences"), ("per-user directory", "Managed Preferences/someone")):
    tmp = Path(tempfile.mkdtemp())
    try:
        quota, src, mirror, stale = setup(tmp)
        (tmp / "Managed Preferences/someone").mkdir(parents=True)
        (tmp / "Managed Preferences/someone/com.openai.codex.plist").write_text("")
        (tmp / locked).chmod(0)

        def denied(path, locked=tmp / locked, real_scandir=os.scandir):
            # Mode 0 does not stop root from listing, so deny it explicitly as well.
            if Path(path) == locked:
                raise PermissionError(13, "Permission denied", str(path))
            return real_scandir(path)

        with rotates_to(jwt(10 * DAY)) as post, usage_seen()[1], patch.object(os, "scandir", denied):
            quota.codex(renew=True)
        check(f"an unreadable managed-preference {name} blocks renewal", post.call_count, 0)
    finally:
        for d in ("Managed Preferences", "Managed Preferences/someone"):
            if (tmp / d).exists():
                (tmp / d).chmod(0o755)
        shutil.rmtree(tmp, ignore_errors=True)

# 6f) Codex fetches a cloud policy for business, education and enterprise workspaces, whose defaults
#     can choose the store when the user's config.toml does not. Without that setting, renewal runs
#     only for a plan outside that set.
for plan, want in (("plus", 1), ("team", 1), ("business", 0), ("hc", 0), ("edu_plus", 0), ("someday", 0), (None, 0)):
    tmp = Path(tempfile.mkdtemp())
    try:
        quota, src, mirror, stale = setup(tmp, plan=plan)
        with rotates_to(jwt(10 * DAY)) as post, usage_seen()[1]:
            quota.codex(renew=True)
        check(f"plan {plan!r} with the store unset: exchanges", post.call_count, want)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# 6g) $TAUCETI_CODEX_REFRESH_PLANS names further plans the operator asserts are file-backed. Only the
#     exact strings named are added; everything else above still applies, and a malformed value
#     disables Codex renewal with a log line rather than widening it.
def named(tmp, value, plan, *, source_store="file"):
    quota, src, mirror, stale = setup(tmp, plan=plan)
    os.environ["TAUCETI_CODEX_REFRESH_PLANS"] = value
    (src.parent / "config.toml").write_text(f'cli_auth_credentials_store = "{source_store}"\n')
    logged = []
    with (
        rotates_to(jwt(10 * DAY)) as post,
        usage_seen()[1],
        patch.object(tc.quota, "log", side_effect=logged.append),
    ):
        quota.codex(renew=True)
    os.environ.pop("TAUCETI_CODEX_REFRESH_PLANS", None)
    return post.call_count, logged


for name, value, plan, store, want in (
    ("a named plan renews", "edu_pro", "edu_pro", "file", 1),
    ("one of several named plans renews", "business,edu_pro", "edu_pro", "file", 1),
    ("an unnamed plan is still refused", "edu_pro", "business", "file", 0),
    ("a plan is matched exactly", "edu", "edu_pro", "file", 0),
    ("a named plan still needs a file store", "edu_pro", "edu_pro", "keyring", 0),
    ("the default plans still renew beside a named one", "edu_pro", "plus", "file", 1),
    ("an empty value adds nothing", "", "edu_pro", "file", 0),
):
    tmp = Path(tempfile.mkdtemp())
    try:
        check(f"{name}: exchanges", named(tmp, value, plan, source_store=store)[0], want)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

for value in ("*", "edu_pro,", "edu pro", "EDU_PRO", "edu_pro;business"):
    tmp = Path(tempfile.mkdtemp())
    try:
        count, logged = named(tmp, value, "plus")
        check(f"malformed {value!r} renews nothing, not even a default plan", count, 0)
        check(
            f"...and says so ({value!r})",
            any("TAUCETI_CODEX_REFRESH_PLANS" in line for line in logged),
            True,
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

check(
    "the setting parses to the named plans", tc.quota.codex_refresh_plans("business,edu_pro"), {"business", "edu_pro"}
)
for value in ("*", ",", "a b"):
    try:
        tc.quota.codex_refresh_plans(value)
        raised = False
    except ValueError:
        raised = True
    check(f"parsing {value!r} raises", raised, True)


# 6h) Every command checks the setting at startup, beside the other configuration lints.
class Reached(Exception):
    pass


def startup(value, variable="TAUCETI_CODEX_REFRESH_PLANS"):
    with (
        patch.dict(os.environ, {variable: value}),
        patch.object(tc.cli, "resolve_pace", side_effect=Reached),
    ):
        try:
            tc.cli.main(["usage"])
        except tc.Die as e:
            return str(e)
        except Reached:
            return "reached"


check("a well-formed setting passes the startup check", startup("edu_pro"), "reached")
check("a malformed setting stops the command", "TAUCETI_CODEX_REFRESH_PLANS" in startup("edu pro"), True)
check("the opt-in passes the startup check", startup("1", "TAUCETI_CODEX_AUTO_REFRESH"), "reached")
check(
    "a malformed opt-in stops the command",
    "TAUCETI_CODEX_AUTO_REFRESH" in startup("true", "TAUCETI_CODEX_AUTO_REFRESH"),
    True,
)


# 6i) A `config_server` in a local requirements file makes Codex fetch configuration from that server
#     for any plan, and its defaults can choose the store; nothing is renewed while one is enrolled.
SERVER = '[config_server]\nbase_url = "https://config.invalid"\n'
OK, UNAUTHORIZED = (200, USAGE_OK, None), (401, {}, None)
for name, files, kwargs, want in (
    ("requirements.toml", {"etc/codex/requirements.toml": SERVER}, {}, 0),
    (
        "requirements.toml, 401 path",
        {"etc/codex/requirements.toml": SERVER},
        {"expires_in": 5 * DAY, "first": UNAUTHORIZED},
        0,
    ),
    ("managed_config.toml", {"etc/codex/managed_config.toml": SERVER}, {}, 0),
    ("a gateway table", {"etc/codex/requirements.toml": '[gateway]\nbase_url = "https://gw.invalid"\n'}, {}, 0),
    ("a named plan", {"etc/codex/requirements.toml": SERVER}, {"plan": "edu_pro", "named": "edu_pro"}, 0),
    ("control: a named plan without one", {}, {"plan": "edu_pro", "named": "edu_pro"}, 1),
    ("control: other requirements", {"etc/codex/requirements.toml": "allowed_login_methods = []\n"}, {}, 1),
):
    tmp = Path(tempfile.mkdtemp())
    try:
        check(f"config server, {name}: exchanges", renews_with(tmp, files, **kwargs), want)
    finally:
        os.environ.pop("TAUCETI_CODEX_REFRESH_PLANS", None)
        shutil.rmtree(tmp, ignore_errors=True)


# 6j) An explicit `file` in both user layers is not enough: a cloud policy or configuration server can
#     also set the store as a requirement, above the user layer, so the plan rule and the server
#     refusal still apply.
BOTH = {SOURCE: FILE, WORKER: FILE}
for name, files, kwargs, want in (
    ("an unlisted plan", BOTH, {"plan": "business"}, 0),
    ("an unlisted plan, 401 path", BOTH, {"plan": "edu_pro", "expires_in": 5 * DAY, "first": UNAUTHORIZED}, 0),
    ("no plan claim", BOTH, {"plan": None}, 0),
    ("an enrolled configuration server", {**BOTH, "etc/codex/requirements.toml": SERVER}, {"plan": "plus"}, 0),
    ("control: a listed plan", BOTH, {"plan": "plus"}, 1),
    ("control: a named plan", BOTH, {"plan": "business", "named": "business"}, 1),
):
    tmp = Path(tempfile.mkdtemp())
    try:
        check(f"explicit file in both, {name}: exchanges", renews_with(tmp, files, **kwargs), want)
    finally:
        os.environ.pop("TAUCETI_CODEX_REFRESH_PLANS", None)
        shutil.rmtree(tmp, ignore_errors=True)


# 6k) Codex loads every .codex/config.toml between its working directory and the project root, above
#     the user layer. The worker launches it from the checkout, the state directory and fresh progress
#     writer and overlap-scan directories, so a store set in any of their ancestors refuses.
PROJECT_MARKERS = 'cli_auth_credentials_store = "file"\nproject_root_markers = ["outer.marker"]\n'
for name, files, want in (
    ("an ancestor of the progress writer", {**BOTH, "state/progress/.codex/config.toml": KEYRING}, 0),
    ("the progress-writing directory itself", {**BOTH, "state/progress/writing/.codex/config.toml": KEYRING}, 0),
    ("an ancestor of the state directory", {**BOTH, "state/.codex/config.toml": KEYRING}, 0),
    ("the overlap-scan directory", {**BOTH, "state/overlap-runs/.codex/config.toml": KEYRING}, 0),
    (
        "an ancestor of the checkout under configured markers",
        {
            SOURCE: PROJECT_MARKERS,
            WORKER: PROJECT_MARKERS,
            "outer/outer.marker": "",
            "outer/checkout/.git/HEAD": "ref: refs/heads/main\n",
            "outer/.codex/config.toml": KEYRING,
        },
        0,
    ),
    ("an unreadable ancestor policy", {**BOTH, "state/progress/.codex/config.toml": "x = [\n"}, 0),
    ("control: an ancestor policy that says file", {**BOTH, "state/progress/.codex/config.toml": FILE}, 1),
    ("control: an ancestor .codex without a config", {**BOTH, "state/progress/.codex/notes": ""}, 1),
):
    tmp = Path(tempfile.mkdtemp())
    try:
        exchanges = renews_with(tmp, files, plan="plus", checkout="outer/checkout")
        check(f"project layers, {name}: exchanges", exchanges, want)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    tmp = Path(tempfile.mkdtemp())
    try:
        exchanges = renews_with(
            tmp, files, plan="plus", checkout="outer/checkout", expires_in=5 * DAY, first=UNAUTHORIZED
        )
        check(f"project layers, {name}, 401 path: exchanges", exchanges, want)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# 6d) A stop signal that lands while the endpoint answers must not unwind before the answer is
#     written: the endpoint has already retired the old refresh token. The stop is honoured after.
class Stopped(KeyboardInterrupt):
    pass


def stop(_signum, _frame):
    raise Stopped


for sig in (signal.SIGTERM, signal.SIGINT):
    tmp = Path(tempfile.mkdtemp())
    previous = signal.signal(sig, stop)
    try:
        quota, src, mirror, stale = setup(tmp)
        fresh = jwt(10 * DAY)

        def answer(url, payload, timeout=15, sig=sig, fresh=fresh):
            signal.raise_signal(sig)
            return 200, {"access_token": fresh, "refresh_token": "rt2"}

        stopped = False
        with patch.object(oauth, "_post_json", side_effect=answer), usage_seen()[1]:
            try:
                quota.codex(renew=True)
            except Stopped:
                stopped = True
        check(f"{sig.name} during the exchange still stops the caller", stopped, True)
        check(
            f"...after the rotated token is saved ({sig.name})",
            tokens(src),
            {"access_token": fresh, "refresh_token": "rt2"},
        )
        check(f"...and the handler is restored ({sig.name})", signal.getsignal(sig), stop)
    finally:
        signal.signal(sig, previous)
        shutil.rmtree(tmp, ignore_errors=True)

# 7) The stored expiry says the token is live and the endpoint says otherwise. Believe the endpoint:
#    rotate once, then re-read rather than reporting a 401 we can fix.
tmp = Path(tempfile.mkdtemp())
try:
    rescued = jwt(10 * DAY)
    quota, src, mirror, stale = setup(tmp, expires_in=5 * DAY)
    seen, usage = usage_seen((401, {}, None))
    with rotates_to(rescued) as post, usage:
        prov = quota.codex(renew=True)
    check("a 401 forces exactly one rotation", post.call_count, 1)
    check("the retry uses the rotated token", seen, [f"Bearer {stale}", f"Bearer {rescued}"])
    check("the rescued read decides the verdict", prov.available, True)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

# 8) A 401 that rotation cannot fix (the refresh token is dead too) is tried once and stays the
#    operator-facing hard block.
tmp = Path(tempfile.mkdtemp())
try:
    quota, src, mirror, stale = setup(tmp, expires_in=5 * DAY)
    seen, usage = usage_seen((401, {}, None))
    with patch.object(oauth, "_post_json", return_value=(400, None)) as post, usage:
        prov = quota.codex(renew=True)
    check("an unrecoverable 401 is tried once", (post.call_count, len(seen)), (1, 1))
    check("...and stays a hard block with the existing error", (prov.available, prov.error), (False, EXPIRED))
finally:
    shutil.rmtree(tmp, ignore_errors=True)

# 10) Where the renewal writes. A symlinked auth.json is renewed at its target, so the link survives
#     and the markers sit beside the target; a hard-linked one, or one that is also the refresh
#     mirror, is left alone, since replacing one name would strand the consumed token under the other.
tmp = Path(tempfile.mkdtemp())
try:
    quota, src, mirror, stale = setup(tmp)
    target = tmp / "vault" / "auth.json"
    target.parent.mkdir()
    src.replace(target)
    src.symlink_to(target)
    seen, usage = usage_seen()
    with rotates_to(jwt(10 * DAY)) as post, usage:
        quota.codex(renew=True)
    check("a symlinked source is renewed", post.call_count, 1)
    check("...the link survives", src.is_symlink(), True)
    check("...the target holds the rotated token", tokens(target)["refresh_token"], "rt2")
    check(
        "...and the markers sit beside the target", (target.parent / ".auth.json.refresh.last-success").exists(), True
    )
finally:
    shutil.rmtree(tmp, ignore_errors=True)

tmp = Path(tempfile.mkdtemp())
try:
    quota, src, mirror, stale = setup(tmp)
    os.link(src, tmp / "other-name.json")
    seen, usage = usage_seen()
    with rotates_to(jwt(10 * DAY)) as post, usage:
        quota.codex(renew=True)
    check("a hard-linked source is not renewed", post.call_count, 0)
    check("...and keeps its refresh token", tokens(src)["refresh_token"], "operator-refresh")
finally:
    shutil.rmtree(tmp, ignore_errors=True)

tmp = Path(tempfile.mkdtemp())
try:
    quota, src, mirror, stale = setup(tmp)
    os.environ["TAUCETI_REFRESH_MIRROR"] = str(src)
    seen, usage = usage_seen()
    with rotates_to(jwt(10 * DAY)) as post, usage:
        quota.codex(renew=True)
    check("a source that is also the refresh mirror is not renewed", post.call_count, 0)
    check("...and keeps its refresh token", tokens(src)["refresh_token"], "operator-refresh")
finally:
    os.environ.pop("TAUCETI_REFRESH_MIRROR", None)
    shutil.rmtree(tmp, ignore_errors=True)

# 11) A renewing read waits a bounded time for another process's refresh of the same file, then gives
#     up for this poll without contacting the endpoint.
tmp = Path(tempfile.mkdtemp())
try:
    import subprocess

    quota, src, mirror, stale = setup(tmp)
    lock_path = src.with_name(".auth.json.refresh.lock")
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl,sys,time; f=open(sys.argv[1],'a'); fcntl.flock(f,fcntl.LOCK_EX); "
            "print('held',flush=True); time.sleep(30)",
            str(lock_path),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        check("another process holds the refresh lock", holder.stdout.readline().strip(), "held")
        seen, usage = usage_seen()
        began = time.monotonic()
        with (
            patch.object(tc.quota, "CODEX_REFRESH_LOCK_WAIT_S", 0.5),
            rotates_to(jwt(10 * DAY)) as post,
            usage,
        ):
            prov = quota.codex(renew=True)
        check("the busy lock is given up on, not waited out", time.monotonic() - began < 10, True)
        check("...without contacting the endpoint", post.call_count, 0)
        check("...and the source keeps its refresh token", tokens(src)["refresh_token"], "operator-refresh")
    finally:
        holder.kill()
        holder.wait()
finally:
    shutil.rmtree(tmp, ignore_errors=True)

# 9) The manager's status names only the tokens the worker's agent can renew, each under its own opt-in:
#    agy, Kiro and OpenRouter agents never reach the pacer that renews them.
CLAUDE_LINE = "renews its own Claude access token (--auto-refresh)"
CODEX_LINE = "renews its own Codex access token (TAUCETI_CODEX_AUTO_REFRESH)"
CODEX_ON = {"TAUCETI_CODEX_AUTO_REFRESH": "1"}
for agent, auto_refresh, env, want in (
    ("auto", True, {}, [CLAUDE_LINE]),
    ("auto", False, CODEX_ON, [CODEX_LINE]),
    ("auto", True, CODEX_ON, [CLAUDE_LINE, CODEX_LINE]),
    ("claude", True, CODEX_ON, [CLAUDE_LINE]),
    ("codex", True, {}, []),
    ("codex", False, CODEX_ON, [CODEX_LINE]),
    ("agy", True, CODEX_ON, []),
    ("kiro", True, CODEX_ON, []),
    ("deepseek", True, CODEX_ON, []),
):
    lines = _worker_configuration_lines({"spec": {"agent": agent, "auto_refresh": auto_refresh, "env": env}}, 120)
    start = next((i for i, line in enumerate(lines) if line.startswith("  credential:")), len(lines))
    block = lines[start : start + 1] + [line for line in lines[start + 1 : start + 2] if line.startswith(" " * 13)]
    got = [line.removeprefix("  credential:").strip() for line in block]
    check(f"the credential lines of an {agent!r} worker ({auto_refresh}, {sorted(env)})", got, want)

print("FAIL" if fails else "PASS")
sys.exit(1 if fails else 0)
