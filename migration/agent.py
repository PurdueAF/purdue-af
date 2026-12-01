"""In-pod half of migrate-pvc. Stdlib only; runs on alpine with rsync + python3.

Roles (argv[1]):
  serve        source: read-only rsync daemon over /src
  shards       source: list shard directories at SHARD_DEPTH (JSON)
  skeleton     dest: copy entries down to SHARD_DEPTH into staging (fake-super)
  copy         dest: copy this pod's shards into staging (fake-super)
  hash-src     source: fingerprint this pod's shards from real metadata
  hash-dst     dest: fingerprint this pod's shards from staging + fake-super xattrs
  commit       dest: apply real owners/modes, swap staging into place, clean up
  abort        dest: drop staging and restore the volume root

Staging keeps every entry root-owned with its real owner/mode in the
user.rsync.%stat xattr (rsync --fake-super), so root without DAC_OVERRIDE
can rerun copies; real metadata is applied once, at commit.
Results are printed as one JSON line between BEGIN-RESULT / END-RESULT.
"""

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from typing import Any

SRC = "/src"
DST = "/dst"
WORK = os.path.join(DST, ".pvc-migrate")
STAGE = os.path.join(WORK, "staging")
OLD = os.path.join(WORK, "old")
# An xattr on WORK: after commit rewrites a large tree's metadata, CephFS refuses file writes (EDQUOT).
JOURNAL = "user.pvc-migrate.journal"
XATTR = "user.rsync.%stat"
FULL_BYTES = 64 << 20
SAMPLE = 1 << 20

DEPTH = int(os.environ.get("SHARD_DEPTH", "1"))
VERIFY = os.environ.get("VERIFY", "full")  # full | meta
INDEX = int(os.environ.get("JOB_COMPLETION_INDEX", "0"))
WORKERS = int(os.environ.get("WORKERS", "1"))
SOURCE = os.environ.get("SOURCE_ADDR", "")


def result(doc: dict[str, Any]) -> None:
    print("BEGIN-RESULT")
    print(json.dumps(doc))
    print("END-RESULT", flush=True)


def my_shards() -> tuple[list[tuple[int, str]], list[str]]:
    with open("/plan/shards.json") as f:
        shards = json.load(f)
    return [(i, s) for i, s in enumerate(shards) if i % WORKERS == INDEX], shards


# ---------------------------------------------------------------- fingerprints


def content_key(path: str, size: int, mtime_ns: int) -> str:
    if VERIFY == "meta":
        return f"m:{size}:{mtime_ns}"
    h = hashlib.sha256()
    with open(path, "rb", buffering=0) as f:
        if size <= FULL_BYTES:
            while chunk := f.read(4 << 20):
                h.update(chunk)
            return "f:" + h.hexdigest()
        h.update(f"{size}:{mtime_ns}".encode())
        h.update(f.read(SAMPLE))
        f.seek(max(0, size - SAMPLE))
        h.update(f.read(SAMPLE))
    return "s:" + h.hexdigest()


def fake_meta(path: str) -> tuple[int, int, int]:
    """(mode_with_type, uid, gid) as rsync --fake-super stored it; the real values when it stored none."""
    try:
        raw = os.getxattr(path, XATTR, follow_symlinks=False).decode()  # type: ignore[attr-defined,unused-ignore]  # Linux-only
    except OSError:
        st = os.lstat(path)
        return st.st_mode, st.st_uid, st.st_gid
    mode, _dev, owner = raw.split()
    uid, gid = owner.split(":")
    return int(mode, 8), int(uid), int(gid)


def pin_meta(path: str) -> None:
    """Record an entry's metadata in the xattr before its real mode is changed."""
    mode, uid, gid = fake_meta(path)
    value = f"{mode:o} 0,0 {uid}:{gid}".encode()
    os.setxattr(path, XATTR, value, follow_symlinks=False)  # type: ignore[attr-defined,unused-ignore]  # Linux-only


def make_writable(d: str) -> None:
    pin_meta(d)
    os.chmod(d, 0o700)


def record(root: str, rel: str, fake: bool) -> tuple[str, int]:
    path = os.path.join(root, rel)
    st = os.lstat(path)
    if fake:
        mode, uid, gid = fake_meta(path)
    else:
        mode, uid, gid = st.st_mode, st.st_uid, st.st_gid
    if stat.S_ISDIR(mode):
        kind, key = "d", ""
    elif stat.S_ISLNK(mode):
        kind = "l"
        if fake:  # fake-super stores a symlink as a file holding its target
            with open(path, "rb") as f:
                key = f.read().decode("utf-8", "surrogateescape")
        else:
            key = os.readlink(path)
    elif stat.S_ISREG(mode):
        kind, key = "f", content_key(path, st.st_size, st.st_mtime_ns)
    else:
        raise RuntimeError(f"unsupported file type {oct(mode)}")
    return f"{rel}\0{kind}\0{uid}\0{gid}\0{stat.S_IMODE(mode):o}\0{key}", (
        st.st_size if kind == "f" else 0
    )


def walk(root: str, start: str, prune: set[str], fake: bool) -> tuple[list[str], int]:
    """Records of entries under root/start; dirs whose rel path is in prune are recorded, not entered."""
    out, nbytes = [], 0
    stack = [start]
    while stack:
        rel = stack.pop()
        with os.scandir(os.path.join(root, rel) if rel else root) as it:
            # Sockets, FIFOs and devices belong to running processes; rsync skips them too.
            names = [
                e.name
                for e in it
                if e.is_dir(follow_symlinks=False)
                or e.is_file(follow_symlinks=False)
                or e.is_symlink()
            ]
        for name in names:
            r = f"{rel}/{name}" if rel else name
            if rel == "" and name == ".pvc-migrate":
                continue
            rec, n = record(root, r, fake)
            out.append(rec)
            nbytes += n
            if "\0d\0" in rec and r not in prune:
                stack.append(r)
    return out, nbytes


def digest(records: list[str]) -> str:
    h = hashlib.sha256()
    for r in sorted(records):
        h.update(r.encode("utf-8", "surrogateescape") + b"\n")
    return h.hexdigest()


def fingerprint(root: str, fake: bool) -> dict[str, Any]:
    mine, shards = my_shards()
    prune = set(shards)
    out = {}
    if INDEX == 0:
        recs, n = walk(root, "", prune, fake)
        out["skeleton"] = {"hash": digest(recs), "entries": len(recs), "bytes": n}
    for i, s in mine:
        recs, n = walk(root, s, set(), fake)
        out[str(i)] = {"hash": digest(recs), "entries": len(recs), "bytes": n}
    return out


# ---------------------------------------------------------------- source


def serve() -> None:
    with open("/etc/rsyncd.conf", "w") as f:
        f.write(
            "uid = root\ngid = root\nuse chroot = no\nnumeric ids = yes\n"
            "max connections = 0\nreverse lookup = no\nlog file = /dev/stdout\n"
            "[data]\npath = /src\nread only = yes\nauth users = migrate\n"
            "secrets file = /secret/rsyncd.secrets\n"
        )
    print("READY", flush=True)
    os.execvp(
        "rsync", ["rsync", "--daemon", "--no-detach", "--config=/etc/rsyncd.conf"]
    )


def shards() -> None:
    out = []
    if DEPTH > 0:
        stack = [("", 0)]
        while stack:
            rel, d = stack.pop()
            with os.scandir(os.path.join(SRC, rel) if rel else SRC) as it:
                for e in it:
                    if not e.is_dir(follow_symlinks=False):
                        continue
                    r = f"{rel}/{e.name}" if rel else e.name
                    if d + 1 == DEPTH:
                        out.append(r)
                    else:
                        stack.append((r, d + 1))
    try:  # CephFS counts one directory's bytes; statvfs sees the whole volume
        used = int(os.getxattr(SRC, "ceph.dir.rbytes"))  # type: ignore[attr-defined,unused-ignore]  # Linux-only
    except (OSError, AttributeError, ValueError):
        st = os.statvfs(SRC)
        used = (st.f_blocks - st.f_bfree) * st.f_frsize
    result({"shards": sorted(out), "used_bytes": used})


# ---------------------------------------------------------------- dest copy


def rsync(args: list[str]) -> int:
    cmd = [
        "rsync",
        "-aH",
        "--numeric-ids",
        "--fake-super",
        "--no-specials",
        "--no-devices",
        "-W",
        "--delete",
        "--stats",
        *args,
    ]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode not in (0,):
        raise RuntimeError(f"rsync exit {p.returncode}: {p.stderr.strip()[-800:]}")
    sent = 0
    for line in p.stdout.splitlines():
        if line.startswith("Total transferred file size:"):
            sent = int(line.split(":")[1].split()[0].replace(",", ""))
    return sent


def ensure_staging() -> None:
    if not os.path.isdir(WORK) and not os.access(DST, os.W_OK):
        # A volume root owned by someone else: take it over, remember it for abort.
        st = os.lstat(DST)
        os.lchown(DST, 0, 0)
        os.chmod(DST, 0o755)
        os.makedirs(WORK)
        with open(os.path.join(WORK, "root-meta.json"), "w") as f:
            json.dump([st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)], f)
    os.makedirs(STAGE, exist_ok=True)
    os.chmod(WORK, 0o700)
    probe = os.path.join(WORK, ".xattr-probe")
    open(probe, "w").close()
    os.setxattr(probe, "user.pvc-migrate", b"1")  # type: ignore[attr-defined,unused-ignore]  # Linux-only
    os.unlink(probe)


def skeleton() -> None:
    ensure_staging()
    filters = []
    for d in range(1, max(DEPTH, 1) + 1):
        filters.append("--include=/" + "/".join(["*"] * d))
    filters.append("--exclude=*")
    t = time.time()
    n = rsync([*filters, f"rsync://migrate@{SOURCE}/data/", STAGE + "/"])
    result({"bytes": n, "seconds": round(time.time() - t, 1)})


def copy() -> None:
    mine, _ = my_shards()
    t, total = time.time(), 0
    for _i, s in mine:
        total += rsync([f"rsync://migrate@{SOURCE}/data/{s}/", f"{STAGE}/{s}/"])
    result({"shards": len(mine), "bytes": total, "seconds": round(time.time() - t, 1)})


# ---------------------------------------------------------------- dest commit


def apply_meta(path: str) -> None:
    """Turn a staged entry into the real thing: owner, group, mode, symlink."""
    mode, uid, gid = fake_meta(path)
    if stat.S_ISLNK(mode):
        with open(path, "rb") as f:
            target = f.read()
        parent = os.path.dirname(path)
        if not os.access(parent, os.W_OK):
            make_writable(parent)
        tmp = path + ".pvc-migrate-link"
        os.symlink(target, tmp)
        os.replace(tmp, path)
        os.lchown(path, uid, gid)
        return
    try:
        os.removexattr(path, XATTR, follow_symlinks=False)  # type: ignore[attr-defined,unused-ignore]  # Linux-only
    except OSError:
        pass
    os.lchown(path, uid, gid)
    os.chmod(path, stat.S_IMODE(mode))
    st = os.lstat(path)
    if (st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)) != (
        uid,
        gid,
        stat.S_IMODE(mode),
    ):
        raise RuntimeError(f"metadata did not stick on {path}")


def apply_tree(top: str) -> int:
    """Post-order below top (not top itself): children before parents, so root keeps access."""
    count = 0
    for dirpath, dirnames, filenames in os.walk(top, topdown=False):
        for name in filenames + dirnames:
            p = os.path.join(dirpath, name)
            if os.path.islink(p):
                continue
            apply_meta(p)
            count += 1
    return count


def take_ownership(path: str) -> None:
    """Make an existing tree removable by root without DAC_OVERRIDE (pre-order)."""
    for dirpath, dirnames, _ in os.walk(path, topdown=True):
        for d in [dirpath] + [os.path.join(dirpath, x) for x in dirnames]:
            if not os.path.islink(d):
                os.lchown(d, 0, 0)
                os.chmod(d, 0o700)


def save_journal(j: dict[str, Any]) -> None:
    os.setxattr(WORK, JOURNAL, json.dumps(j).encode())  # type: ignore[attr-defined,unused-ignore]  # Linux-only


def load_journal() -> dict[str, Any] | None:
    try:
        raw = os.getxattr(WORK, JOURNAL)  # type: ignore[attr-defined,unused-ignore]  # Linux-only
    except OSError:
        return None
    journal: dict[str, Any] = json.loads(raw)
    return journal


def rollback(j: dict[str, Any]) -> None:
    for name in reversed(j["moved_new"]):
        os.rename(os.path.join(DST, name), os.path.join(STAGE, name))
    for name, meta in reversed(j["moved_old"]):
        os.rename(os.path.join(OLD, name), os.path.join(DST, name))
        if meta:
            os.lchown(os.path.join(DST, name), meta[0], meta[1])
            os.chmod(os.path.join(DST, name), meta[2])
    os.removexattr(WORK, JOURNAL)  # type: ignore[attr-defined,unused-ignore]  # Linux-only


def abort() -> None:
    """Drop staging and restore the volume root; the volume's own data is untouched."""
    if (j := load_journal()) is not None:
        rollback(j)
    meta_file = os.path.join(WORK, "root-meta.json")
    st = os.lstat(DST)
    meta = (
        json.load(open(meta_file))
        if os.path.exists(meta_file)
        else [st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)]
    )
    if os.path.isdir(WORK):
        if not os.access(DST, os.W_OK):
            os.lchown(DST, 0, 0)
            os.chmod(DST, 0o755)
        take_ownership(WORK)
        shutil.rmtree(WORK)
    os.lchown(DST, meta[0], meta[1])
    os.chmod(DST, meta[2])
    result({"aborted": True})


def commit() -> None:
    t = time.time()
    if (pending := load_journal()) is not None:
        rollback(pending)
        raise RuntimeError(
            "an interrupted commit was rolled back; run the commit again"
        )
    if not os.path.isdir(STAGE):
        raise RuntimeError("nothing is staged; run a copy first")
    tops = sorted(os.listdir(STAGE))
    pin_meta(STAGE)
    for n in tops:
        p = os.path.join(STAGE, n)
        if os.path.isdir(p) and not os.path.islink(p):
            make_writable(p)  # renaming a directory needs write on it
    applied = sum(
        apply_tree(os.path.join(STAGE, n))
        for n in tops
        if os.path.isdir(os.path.join(STAGE, n))
        and not os.path.islink(os.path.join(STAGE, n))
    )
    os.makedirs(OLD, exist_ok=True)
    j: dict[str, Any] = {"moved_old": [], "moved_new": []}
    save_journal(j)
    try:
        for name in sorted(os.listdir(DST)):
            if name == ".pvc-migrate":
                continue
            p = os.path.join(DST, name)
            st = os.lstat(p)
            meta = None
            if stat.S_ISDIR(st.st_mode) and (
                st.st_uid != 0 or not st.st_mode & stat.S_IWUSR
            ):
                meta = [st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)]
                os.lchown(p, 0, 0)
                os.chmod(p, 0o700)
            os.rename(p, os.path.join(OLD, name))
            j["moved_old"].append([name, meta])
            save_journal(j)
        for name in tops:
            os.rename(os.path.join(STAGE, name), os.path.join(DST, name))
            j["moved_new"].append(name)
            save_journal(j)
    except Exception:
        rollback(j)
        raise
    # Past this point the new tree is in place; finish metadata, then drop the old tree.
    for name in tops:
        apply_meta(os.path.join(DST, name))
        applied += 1
    mode, uid, gid = fake_meta(STAGE)
    os.removexattr(WORK, JOURNAL)  # type: ignore[attr-defined,unused-ignore]  # Linux-only
    replaced = len(j["moved_old"])
    take_ownership(OLD)
    shutil.rmtree(WORK)
    # The volume root last: once it carries the source's owner, root may lose write on it.
    os.lchown(DST, uid, gid)
    os.chmod(DST, stat.S_IMODE(mode))
    result(
        {
            "applied": applied,
            "replaced_entries": replaced,
            "seconds": round(time.time() - t, 1),
        }
    )


def main() -> None:
    role = sys.argv[1]
    try:
        if role == "serve":
            serve()
        elif role == "shards":
            shards()
        elif role == "skeleton":
            skeleton()
        elif role == "copy":
            copy()
        elif role == "hash-src":
            result(fingerprint(SRC, fake=False))
        elif role == "hash-dst":
            result(fingerprint(STAGE, fake=True))
        elif role == "commit":
            commit()
        elif role == "abort":
            abort()
        else:
            raise SystemExit(f"unknown role {role}")
    except Exception as e:  # noqa: BLE001
        result({"error": f"{type(e).__name__}: {e}"[-1500:]})
        sys.exit(1)


if __name__ == "__main__":
    main()
