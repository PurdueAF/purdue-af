#!/usr/bin/env python3
"""Post-install smoke test for a pixi environment: import every direct
dependency, each in its OWN fresh interpreter.

Imports only, no GPU. What is checked comes from the manifest's
[dependencies] + [pypi-dependencies]; import names are derived from the env's
conda-meta/*.json and importlib.metadata, and packages with no Python modules
report "nopy" without failing. One subprocess per package, because import
failures can depend on load order.

Usage (with the ENV's python, so metadata resolves against it; any other
interpreter is refused):

    cd /work/pixi/global
    pixi run python /path/to/pixi/check-env.py            # or:
    .pixi/envs/default/bin/python /path/to/pixi/check-env.py \
        --manifest /work/pixi/global/pixi.toml --env default -j 8

Exit code: 0 if every derived import succeeded, 1 otherwise.
"""

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

# top-level artifacts that are not real importable APIs
_SKIP_TOPLEVEL = {"tests", "test", "docs", "examples", "__pycache__", "benchmarks"}
_SP_RE = re.compile(
    r"(?:^|/)site-packages/([A-Za-z_][\w\-]*)(/__init__\.py|\.py|\.[\w-]+\.so)$"
)


def parse_manifest(path: Path) -> tuple[list[str], list[str]]:
    """pixi.toml → (conda_deps, pypi_deps)."""
    doc = tomllib.loads(path.read_text())
    return list(doc.get("dependencies", {})), list(doc.get("pypi-dependencies", {}))


def conda_toplevels(env_dir: Path) -> dict[str, list[str]]:
    """conda-meta/*.json → {package name: sorted importable top-levels}.

    Metapackages (matplotlib, dask, jupyter, ...) install no files
    themselves — their code lives in dependencies (matplotlib-base,
    dask-core, ...). For packages with no own top-levels, follow ONE level
    of conda `depends` so their imports are still smoke-tested."""
    records = {}
    for meta in (env_dir / "conda-meta").glob("*.json"):
        try:
            rec = json.loads(meta.read_text())
        except ValueError:
            continue
        tops = set()
        for f in rec.get("files", []):
            m = _SP_RE.search(f)
            if m and not f.endswith(".pth"):
                name = m.group(1)
                if not name.startswith("_") and name not in _SKIP_TOPLEVEL:
                    tops.add(name)
        records[rec.get("name", meta.stem)] = (tops, rec.get("depends", []))

    result = {}
    for name, (tops, depends) in records.items():
        if not tops:  # metapackage: union the direct deps' own top-levels
            for dep in depends:
                dep_name = dep.split()[0]
                if dep_name in records:
                    tops |= records[dep_name][0]
        result[name] = sorted(tops)
    return result


def pypi_toplevels(name: str) -> list[str] | None:
    """Installed-dist metadata → importable top-levels (run with env python)."""
    import importlib.metadata as md

    norm = re.sub(r"[-_.]+", "-", name).lower()
    for dist in md.distributions():
        # A failure here wipes the live env, so an unrelated unreadable dist cannot be one.
        try:
            dist_name = dist.metadata.get("Name") or ""
        except (OSError, ValueError):
            continue
        if re.sub(r"[-_.]+", "-", dist_name).lower() != norm:
            continue
        tl = dist.read_text("top_level.txt")
        if tl:
            tops = {t.strip() for t in tl.splitlines() if t.strip()}
        else:
            tops = {
                str(f).split("/", 1)[0].split(".", 1)[0]
                for f in (dist.files or [])
                if str(f).endswith((".py", ".so"))
                and "/" not in str(f).rstrip("/")
                or str(f).endswith("/__init__.py")
                and str(f).count("/") == 1
            }
        return sorted(
            t
            for t in tops
            if not t.startswith("_") and t not in _SKIP_TOPLEVEL and "." not in t
        )
    return None  # not installed at all


def reclaim(root: str) -> None:
    """Give `root`'s tree to the caller's uid, top-down, so it can be removed.

    Root's tar extraction (juliapkg's Julia) restores the archive's owners;
    without DAC_OVERRIDE, root then cannot enter or empty those directories."""
    uid, gid = os.getuid(), os.getgid()
    try:
        os.chown(root, uid, gid)
        os.chmod(root, 0o700)
    except OSError:
        pass
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = os.path.join(dirpath, name)
            try:
                if os.lstat(path).st_uid != uid:
                    os.chown(path, uid, gid, follow_symlinks=False)
                if name in dirnames and not os.path.islink(path):
                    os.chmod(path, 0o700)
            except OSError:
                pass


def parse_user(spec: str) -> tuple[int, int]:
    """`UID:GID` → (uid, gid)."""
    uid, _, gid = spec.partition(":")
    if not (uid.isdigit() and gid.isdigit()):
        raise argparse.ArgumentTypeError(f"expected UID:GID, got {spec!r}")
    return int(uid), int(gid)


def import_check(
    python: str,
    modules: list[str],
    timeout: float,
    user: tuple[int, int] | None = None,
) -> tuple[bool, float, str]:
    """Import `modules` in ONE fresh interpreter; → (ok, seconds, detail).

    Each subprocess gets a private HOME, TMPDIR and working directory:
    parallel imports of runtime-compiling packages (ROOT/cling in particular)
    race on shared cache/temp files and crash spuriously otherwise. With
    `user`, the import runs as that uid:gid, as a session does: an import that
    installs something (juliacall installs Julia) then extracts without root's
    owner restoring."""
    code = "; ".join(f"import {m}" for m in modules)
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="check-env-") as scratch:
        env = dict(
            os.environ,
            MPLBACKEND="Agg",
            HOME=scratch,
            TMPDIR=scratch,
        )
        if user is not None:
            os.chown(scratch, *user)
            # traversable by root, which enters it before dropping to `user`
            os.chmod(scratch, 0o711)
        try:
            proc = subprocess.run(
                [python, "-c", code],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
                cwd=scratch,
                user=user[0] if user else None,
                group=user[1] if user else None,
                extra_groups=[] if user else None,
            )
        except subprocess.TimeoutExpired:
            return False, timeout, f"import hung for {timeout:.0f}s"
        finally:
            reclaim(scratch)
    elapsed = time.monotonic() - start
    if proc.returncode == 0:
        return True, elapsed, ""
    lines = (proc.stdout + proc.stderr).strip().splitlines()
    # crash backtraces (e.g. cling's) put the informative frames well above
    # the end — keep a generous tail so CI logs are actionable
    detail = "\n        ".join(lines[-30:]) if lines else f"exit {proc.returncode}"
    if "GLIBCXX" in proc.stdout + proc.stderr:
        detail += "  [hint: system libstdc++ shadows the env's — see check-gpu.py]"
    return False, elapsed, detail


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--manifest",
        type=Path,
        default=Path("pixi.toml"),
        help="pixi.toml to read deps from [%(default)s]",
    )
    parser.add_argument("--env", default="default", help="env name [%(default)s]")
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=min(8, os.cpu_count() or 1),
        help="parallel import processes [%(default)s]",
    )
    parser.add_argument(
        "--timeout", type=float, default=180, help="seconds per package [%(default)s]"
    )
    parser.add_argument(
        "--user",
        type=parse_user,
        metavar="UID:GID",
        help="run each import as this unprivileged user (needs root)",
    )
    args = parser.parse_args()

    manifest = args.manifest.resolve()
    if not manifest.exists():
        sys.exit(f"no {manifest} — run from the env directory or pass --manifest")
    env_dir = manifest.parent / ".pixi" / "envs" / args.env
    python = env_dir / "bin" / "python"
    if not python.exists():
        sys.exit(f"no interpreter at {python} — has `pixi install` run?")
    if not os.path.samefile(sys.executable, python):
        sys.exit(f"run this with {python}, not {sys.executable}")

    conda_deps, pypi_deps = parse_manifest(manifest)
    meta = conda_toplevels(env_dir)

    plan = {}  # package -> modules to import (None → not resolvable)
    for dep in conda_deps:
        plan[dep] = meta.get(dep)
    for dep in pypi_deps:
        plan[dep] = pypi_toplevels(dep)

    checks = {p: m for p, m in plan.items() if m}
    nopy = sorted(p for p, m in plan.items() if m is not None and not m)
    missing = sorted(p for p, m in plan.items() if m is None)

    print(f"manifest: {manifest}\nenv python: {python}")
    print(
        f"packages: {len(plan)} declared | {len(checks)} importable |"
        f" {len(nopy)} no-python | {len(missing)} NOT INSTALLED\n"
    )
    failed = list(missing)
    with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
        futures = {
            pool.submit(import_check, str(python), mods, args.timeout, args.user): pkg
            for pkg, mods in sorted(checks.items())
        }
        for fut in concurrent.futures.as_completed(futures):
            pkg = futures[fut]
            ok, elapsed, detail = fut.result()
            status = "PASS" if ok else "FAIL"
            extra = f"({', '.join(checks[pkg])})" if ok else detail
            print(f"{status:<5} {pkg:<24} {elapsed:5.1f}s  {extra}")
            if not ok:
                failed.append(pkg)

    for pkg in missing:
        print(f"FAIL  {pkg:<24}   n/a   not installed in the env")
    if nopy:
        print(f"\nno python modules (skipped): {', '.join(nopy)}")
    print()
    if failed:
        print(f"FAILURES: {', '.join(sorted(failed))}")
        return 1
    print("all imports OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
