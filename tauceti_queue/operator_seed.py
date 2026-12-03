"""Seed the repair cache from an operator's verified build (``tauceti-queue seed-outputs``, decision 298).

An operator sometimes has a complete build the queue lacks: the Mathlib bump lead in /tmp/tc-bump-lead
built every module of the fixed tree (commit 5bd78e124a) while batch 1492's repair rebuilt them from
scratch. This publishes such a build to the repair cache under its commit and lists that commit for one
batch, so the batch's repair tasks (`Controller._warm_revs`) and staging runs (`_repair_outputs_revs`)
restore it. Lake reuses an output only when its input trace matches, so the outputs serve exactly the
modules whose inputs are unchanged.

What it accepts, checked here and in this order (any failure publishes nothing):

* ``BUILD`` is a Git checkout at ``--revision`` (when given) with no tracked change, a
  platform-independent layout with no toolchain-scoping option, and a toolchain pin;
* ``lake build --no-build`` succeeds: every target is built and up to date, so the build succeeded;
* every root-package archive (``.lake/build/ir/**/*.ltar`` and its ``.hash``) is removed, and
  ``lake build --rehash -o .lake/outputs.jsonl`` into a private artifact cache writes the native output
  map and packs each module's archive afresh from its outputs (it compiles nothing after the check
  above; without the removal Lake would reuse an archive another build left);
* the checkout is still at the same commit with no tracked change;
* every output and every archive the map names is the bytes its trace or name says
  (``repair_outputs.damaged``, the check publication runs);
* ``lake cache stage`` stages the map, and the stage passes ``repair_publish.validate_native_stage``.

Then it asks the queue service to record the seed (``POST /admin/seed-outputs``, an admin's token; the
service records the authenticated login as the operator and journals it, and refuses a revision a worker
already published or a batch reached), and only once the seed is recorded, so that no pool can restore
the outputs before the controller knows to keep them out of attestations, uploads the stage exactly as
a repair publication does (``repair_upload.upload``: artifacts the bucket lacks, then the map). A failed
upload leaves a recorded seed whose lookups miss; running the command again completes it. A
record of every step, the operator's name included, is written to ``--logdir``.

Seeded outputs never count toward an attestation: the controller refuses any verification pool seeded
from a recorded revision (``Controller._pool_problem``), since they were built outside every worker's
batch pool. Staging's audits and lints run on whatever is built from them, as for any repair output.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tauceti_queue import repair_outputs, repair_publish, repair_upload

SHA = re.compile(r"[0-9a-f]{40}")
LAKE_KEYS = ("LAKE_CONFIG", "LAKE_CACHE_DIR", "LAKE_ARTIFACT_CACHE", "LAKE_RESTORE_ARTIFACTS", "LAKE_NO_CACHE")
BUILD_TIMEOUT = 3 * 3600.0


class SeedError(RuntimeError):
    """The build cannot be seeded; nothing was published."""


def _git(build: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(build), *args], capture_output=True, text=True, timeout=120, check=False)
    if done.returncode:
        raise SeedError(f"git {' '.join(args)} failed in {build}: {done.stderr.strip()[:300]}")
    return done.stdout


def _state(build: Path) -> tuple[str, str]:
    return _git(build, "rev-parse", "HEAD").strip(), _git(build, "status", "--porcelain", "--untracked-files=no")


def _run(argv: list[str], build: Path, env: dict, log: Path, timeout: float) -> int:
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("w") as handle:
        handle.write("$ " + " ".join(argv) + "\n")
        handle.flush()
        try:
            return subprocess.run(
                argv, cwd=build, env=env, stdout=handle, stderr=subprocess.STDOUT, timeout=timeout, check=False
            ).returncode
        except subprocess.TimeoutExpired:
            handle.write(f"timed out after {timeout:.0f}s\n")
            return 124
        except OSError as error:
            handle.write(f"{error}\n")
            return 127


def verify_and_stage(
    build: Path,
    logdir: Path,
    *,
    revision: str | None = None,
    lake: tuple[str, ...] = ("lake",),
    env: dict | None = None,
    timeout: float = BUILD_TIMEOUT,
    damaged: Callable[[Path, dict], list] = repair_outputs.damaged,
) -> dict[str, Any]:
    """Check ``build`` as the module docstring says and stage its outputs under ``logdir/stage``.
    Returns ``revision``, ``toolchain``, ``stage``, ``artifacts`` and ``modules``; raises SeedError."""
    build = build.resolve()
    head, dirty = _state(build)
    if not SHA.fullmatch(head):
        raise SeedError(f"{build} is not at a commit")
    if revision is not None and head != revision:
        raise SeedError(f"{build} is at {head}, not {revision}")
    if dirty.strip():
        raise SeedError(f"{build} has tracked changes; seed only a committed tree")
    try:
        layout = tomllib.loads((build / "lakefile.toml").read_text())
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise SeedError(f"{build}/lakefile.toml cannot be read: {error}") from None
    if layout.get("platformIndependent") is not True or layout.get("fixedToolchain") or layout.get("bootstrap"):
        raise SeedError("the build is not platform-independent, or scopes its outputs to a toolchain")
    try:
        toolchain = (build / "lean-toolchain").read_text().strip()
    except OSError as error:
        raise SeedError(f"no toolchain pin: {error}") from None
    if not toolchain or any(c.isspace() for c in toolchain):
        raise SeedError(f"invalid toolchain pin {toolchain!r}")
    logdir.mkdir(parents=True, exist_ok=True)
    cache = logdir / "cache"
    stage = logdir / "stage"
    for path in (cache, stage):
        if path.exists() or path.is_symlink():
            raise SeedError(f"{path} already exists; use a fresh --logdir")
    lake_env = {k: v for k, v in (os.environ if env is None else env).items() if k not in LAKE_KEYS}
    lake_env.update(LAKE_CACHE_DIR=str(cache), LAKE_ARTIFACT_CACHE="true")
    if _run([*lake, "build", "--no-build"], build, lake_env, logdir / "no-build.log", timeout):
        raise SeedError(
            f"`lake build --no-build` failed: the build is incomplete or failed (see {logdir}/no-build.log)"
        )
    # Lake reuses a module's existing archive (`.ltar`) for the map without repacking it, so an archive
    # left by another build would be published under this build's input. Remove every root-package
    # archive first: Lake then packs each one afresh from the outputs `damaged` checks below.
    ir = build / ".lake/build/ir"
    if ir.is_dir() and not ir.is_symlink():
        for archive in [*ir.rglob("*.ltar"), *ir.rglob("*.ltar.hash")]:
            if archive.is_file() or archive.is_symlink():
                archive.unlink()
    mapping = build / ".lake/outputs.jsonl"
    mapping.unlink(missing_ok=True)
    if _run([*lake, "build", "--rehash", "-o", str(mapping)], build, lake_env, logdir / "map-build.log", timeout):
        raise SeedError(f"writing the output map failed (see {logdir}/map-build.log)")
    if _state(build) != (head, dirty):
        raise SeedError(f"{build} changed while it was checked")
    if not mapping.is_file():
        raise SeedError("Lake wrote no output map")
    try:
        found = damaged(build, lake_env)
    except (repair_outputs.Unavailable, OSError) as error:
        raise SeedError(f"the outputs could not be checked against their traces: {error}") from None
    if found:
        raise SeedError(f"{len(found)} output(s) differ from their traces or names, for example {found[0]}")
    if _run([*lake, "cache", "stage", str(mapping), str(stage)], build, lake_env, logdir / "cache-stage.log", timeout):
        shutil.rmtree(stage, ignore_errors=True)
        raise SeedError(f"`lake cache stage` failed (see {logdir}/cache-stage.log)")
    try:
        repair_publish.validate_native_stage(stage)
        repair_publish.detach(stage)
    except Exception as error:
        shutil.rmtree(stage, ignore_errors=True)
        raise SeedError(f"the staged outputs are not a valid native stage: {error}") from None
    modules = len((stage / "outputs.jsonl").read_text().splitlines()) - 1
    return {
        "revision": head,
        "toolchain": toolchain,
        "stage": str(stage),
        "artifacts": len(repair_upload.staged_artifacts(stage)),
        "modules": modules,
    }


def publish(staged: dict, settings: repair_publish.Settings, *, repository: str, logdir: Path) -> dict:
    """Upload the stage to the repair cache under its revision, as a repair publication does."""
    reason = settings.disabled_reason()
    if reason:
        raise SeedError(f"repair cache publication is unavailable: {reason}")
    result = repair_upload.upload(
        Path(staged["stage"]),
        base=str(settings.upload_base),
        repository=repository,
        toolchain=staged["toolchain"],
        revision=staged["revision"],
        key=settings.key() or "",
        env=dict(os.environ),
        log_path=logdir / "cache-put.log",
        timeout=settings.timeout,
        record_path=settings.record_path(),
    )
    if result.get("rc"):
        raise SeedError(f"the upload failed (see {logdir}/cache-put.log)")
    return {k: result.get(k) for k in ("rc", "seconds", "artifacts", "recorded", "present", "uploaded")}


def write_record(logdir: Path, record: dict) -> Path:
    path = logdir / "seed.json"
    path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
    return path


def run(
    build: Path,
    *,
    batch_id: int,
    logdir: Path,
    settings: repair_publish.Settings,
    register: Callable[[dict], dict],
    operator: str,
    revision: str | None = None,
    repository: str = "TauCetiProject/TauCeti",
    note: str = "",
    lake: tuple[str, ...] = ("lake",),
    dry_run: bool = False,
    damaged: Callable[[Path, dict], list] = repair_outputs.damaged,
) -> dict:
    """Verify, stage, upload and register; the record (also written to ``logdir/seed.json``) says how
    far it got. Raises SeedError before anything is published when the build does not qualify."""
    logdir.mkdir(parents=True, exist_ok=True)
    for path in (logdir / "cache", logdir / "stage", logdir / "seed.json"):
        if path.exists() or path.is_symlink():
            raise SeedError(f"{path} already exists; use a fresh --logdir")
    record: dict[str, Any] = {
        "build": str(build),
        "batch_id": batch_id,
        "operator": operator,
        "repository": repository,
        "note": note,
        "started_at": time.time(),
        "dry_run": dry_run,
    }
    try:
        staged = verify_and_stage(build, logdir, revision=revision, lake=lake, damaged=damaged)
        record["staged"] = staged
        if dry_run:
            record["result"] = "verified; nothing published (dry run)"
            return record
        reason = settings.disabled_reason()
        if reason:
            raise SeedError(f"repair cache publication is unavailable: {reason}")
        answer = register(
            {
                "batch_id": batch_id,
                "revision": staged["revision"],
                "toolchain": staged["toolchain"],
                "artifacts": staged["artifacts"],
                "note": note,
            }
        )
        record["registered"] = answer
        if not answer.get("seeded"):
            raise SeedError(f"the queue did not record the seed: {answer.get('reason') or answer}")
        record["upload"] = publish(staged, settings, repository=repository, logdir=logdir)
        record["result"] = f"seeded batch {batch_id} with {staged['revision']}"
        return record
    except SeedError as error:
        record["error"] = str(error)
        raise
    finally:
        record["finished_at"] = time.time()
        shutil.rmtree(logdir / "cache", ignore_errors=True)
        shutil.rmtree(logdir / "stage", ignore_errors=True)
        write_record(logdir, record)
