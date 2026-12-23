#!/usr/bin/env python3
"""Compute a content-addressed review identity (`scope_sha`) for a git worktree.

Usage: review-scope.sh <worktree-path> [base-branch]
  Success -> rc 0 + JSON {version, status: "ok", repo, base, merge_base, tree, scope_sha}
  Unknown -> rc 2 + JSON {version, status: "UNKNOWN", why} (never emits a synthetic scope_sha)

Identity = sha256("rsv1\\0" + merge_base(HEAD, base_ref) + "\\0" + full_working_tree_hash).
Read-only: copies index and writes temporary objects inside TemporaryDirectory; never mutates the repo.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile

VERSION = "rsv1"

ENV = {
    k: v
    for k, v in os.environ.items()
    if not k.startswith(("GIT_INDEX", "GIT_DIR", "GIT_WORK_TREE", "GIT_OBJECT", "GIT_ALTERNATE", "GIT_COMMON"))
}
ENV["GIT_TERMINAL_PROMPT"] = "0"

BASE_BY_PREFIX = (("release-fix/", "staging"), ("release/", "staging"), ("hotfix/", "main"))


class Unknown(Exception):
    """Fail-closed identity resolution error."""


def git(cwd: str, *args: str, env=None) -> str:
    r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, env=env or ENV)
    if r.returncode != 0:
        raise Unknown(f"git {args[0]} rc={r.returncode}: {r.stderr.strip()[:200] or '(no stderr)'}")
    return r.stdout.strip()


def _ref_exists(top: str, ref: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", top, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            capture_output=True,
            env=ENV,
        ).returncode
        == 0
    )


def hexish(value: str, n: int, what: str) -> str:
    if len(value) != n or any(c not in "0123456789abcdef" for c in value):
        raise Unknown(f"{what} is not a {n}-char hex string: {value[:80]!r}")
    return value


def base_ref(top: str, explicit_base: str = "") -> str:
    """Resolve target base ref deterministically (fail-closed if explicitly specified ref does not exist)."""
    if explicit_base:
        ref = explicit_base if "/" in explicit_base else f"origin/{explicit_base}"
        if not _ref_exists(top, ref):
            raise Unknown(f"base ref not found: {ref}")
        return ref

    env_base = os.environ.get("AGENT_OPS_BASE_BRANCH", "").strip()
    if env_base:
        ref = env_base if "/" in env_base else f"origin/{env_base}"
        if not _ref_exists(top, ref):
            raise Unknown(f"AGENT_OPS_BASE_BRANCH ref not found: {ref}")
        return ref

    branch = git(top, "rev-parse", "--abbrev-ref", "HEAD")
    for prefix, wanted in BASE_BY_PREFIX:
        if branch.startswith(prefix):
            ref = f"origin/{wanted}"
            if _ref_exists(top, ref):
                return ref
            raise Unknown(f"base ref not found: {ref} (branch {branch})")

    # Try origin/HEAD, then origin/main, origin/develop, origin/master
    sym = subprocess.run(
        ["git", "-C", top, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"],
        capture_output=True,
        text=True,
        env=ENV,
    )
    if sym.returncode == 0 and sym.stdout.strip():
        short = sym.stdout.strip().removeprefix("refs/remotes/")
        if _ref_exists(top, short):
            return short

    for candidate in ("origin/main", "origin/develop", "origin/master"):
        if _ref_exists(top, candidate):
            return candidate
    raise Unknown(f"no default remote base ref found (checked origin/HEAD, main, develop, master; branch={branch})")


def scope(worktree: str, explicit_base: str = "") -> dict:
    if not os.path.isdir(worktree):
        raise Unknown(f"not a directory: {worktree}")
    top = git(worktree, "rev-parse", "--show-toplevel")
    base = base_ref(top, explicit_base=explicit_base)
    merge_base = hexish(git(top, "merge-base", "HEAD", base), 40, "merge_base")
    index = git(top, "rev-parse", "--path-format=absolute", "--git-path", "index")
    objects = os.path.join(git(top, "rev-parse", "--path-format=absolute", "--git-common-dir"), "objects")
    remote_res = subprocess.run(["git", "-C", top, "remote", "get-url", "origin"], capture_output=True, text=True, env=ENV)
    if remote_res.returncode == 0 and remote_res.stdout.strip():
        repo = os.path.basename(remote_res.stdout.strip().rstrip("/")).removesuffix(".git")
    else:
        repo = os.path.basename(top)
    if not repo:
        raise Unknown("repository name is empty")

    with tempfile.TemporaryDirectory(prefix="agent-ops-review-scope-") as tmp:
        idx = os.path.join(tmp, "idx")
        obj = os.path.join(tmp, "obj")
        os.mkdir(obj)
        if os.path.exists(index):
            shutil.copyfile(index, idx)
        env = dict(ENV, GIT_INDEX_FILE=idx, GIT_OBJECT_DIRECTORY=obj, GIT_ALTERNATE_OBJECT_DIRECTORIES=objects)
        git(top, "add", "-A", env=env)
        tree = hexish(git(top, "write-tree", env=env), 40, "tree")

    digest = hashlib.sha256(VERSION.encode() + b"\0" + merge_base.encode() + b"\0" + tree.encode()).hexdigest()
    return {
        "version": VERSION,
        "status": "ok",
        "repo": repo,
        "base": base,
        "merge_base": merge_base,
        "tree": tree,
        "scope_sha": digest,
    }


def unknown(why: str) -> int:
    print(json.dumps({"version": VERSION, "status": "UNKNOWN", "why": why}, ensure_ascii=False))
    return 2


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3):
        return unknown("usage: review-scope.sh <worktree-path> [base-branch]")
    try:
        record = scope(argv[1], explicit_base=argv[2] if len(argv) == 3 else "")
    except Unknown as exc:
        return unknown(str(exc))
    except Exception as exc:
        return unknown(f"{type(exc).__name__}: {exc}")
    print(json.dumps(record, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
