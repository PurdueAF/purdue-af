"""Fingerprint one mounted volume: content and ownership, order-independent.

Runs inside a pod with the PVC mounted read-only at ROOT. Prints one JSON
document between BEGIN-SCAN / END-SCAN markers (Geddes prefixes exec/log
streams with runtime noise).

Each entry contributes a record  path \0 type \0 uid \0 gid \0 mode \0 key
where key is, for a regular file, sha256 of its content (files up to
FULL_BYTES) or of size + mtime + first/last SAMPLE_BYTES (larger files);
for a symlink its target; for a directory empty. The volume hash is the
sha256 of the sorted records. Names never leave the pod: top-level entries
are reported by a salted-free short hash of their name.
"""

import hashlib
import json
import os
import stat
import sys
import time
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

ROOT = os.environ.get("SCAN_ROOT", "/data")
FULL_BYTES = int(os.environ.get("FULL_BYTES", str(64 << 20)))
SAMPLE_BYTES = 1 << 20
DEADLINE_S = float(os.environ.get("DEADLINE_S", "900"))
THREADS = int(os.environ.get("THREADS", "16"))
# Only whether the volume holds anything: a full fingerprint when it is empty.
PROBE = os.environ.get("PROBE") == "1"

started = time.time()


def content_key(path: str, st: os.stat_result) -> str:
    h = hashlib.sha256()
    with open(path, "rb", buffering=0) as f:
        if st.st_size <= FULL_BYTES:
            while chunk := f.read(4 << 20):
                h.update(chunk)
            return "f:" + h.hexdigest()
        h.update(f"{st.st_size}:{st.st_mtime_ns}".encode())
        h.update(f.read(SAMPLE_BYTES))
        f.seek(max(0, st.st_size - SAMPLE_BYTES))
        h.update(f.read(SAMPLE_BYTES))
    return "s:" + h.hexdigest()


blocked: list[tuple[int, int]] = []  # owners of what could not be read


def walk() -> Iterator[tuple[str, os.stat_result | None, str | None]]:
    stack = [""]
    while stack:
        rel = stack.pop()
        if time.time() - started > DEADLINE_S:
            raise TimeoutError
        try:
            with os.scandir(os.path.join(ROOT, rel)) as it:
                entries = list(it)
        except OSError as err:
            st = os.lstat(os.path.join(ROOT, rel))
            blocked.append((st.st_uid, st.st_gid))
            yield rel, None, f"unreadable-dir:{err.errno}"
            continue
        for e in entries:
            if not (
                e.is_dir(follow_symlinks=False)
                or e.is_file(follow_symlinks=False)
                or e.is_symlink()
            ):
                continue  # sockets, FIFOs and devices are not migrated
            relp = f"{rel}/{e.name}" if rel else e.name
            try:
                st = e.stat(follow_symlinks=False)
            except OSError as err:
                yield relp, None, f"unstatable:{err.errno}"
                continue
            if stat.S_ISDIR(st.st_mode):
                stack.append(relp)
            yield relp, st, None


def record(
    item: tuple[str, os.stat_result | None, str | None],
) -> tuple[str, str, int, int]:
    relp, st, err = item
    if st is None:
        return relp, f"{relp}\0?\0\0\0\0{err}", 0, 1
    if stat.S_ISREG(st.st_mode):
        kind = "f"
        try:
            key = content_key(os.path.join(ROOT, relp), st)
            bad = 0
        except OSError as e:
            key, bad = f"unreadable:{e.errno}", 1
            blocked.append((st.st_uid, st.st_gid))
    elif stat.S_ISLNK(st.st_mode):
        kind, key, bad = "l", os.readlink(os.path.join(ROOT, relp)), 0
    else:
        kind, key, bad = "d", "", 0
    rec = (
        f"{relp}\0{kind}\0{st.st_uid}\0{st.st_gid}\0{stat.S_IMODE(st.st_mode):o}\0{key}"
    )
    size = st.st_size if kind == "f" else 0
    return relp, rec, size, bad


def main() -> None:
    out = {"root": ROOT, "full_bytes": FULL_BYTES}
    vfs = os.statvfs(ROOT)
    out["used_bytes"] = (vfs.f_blocks - vfs.f_bfree) * vfs.f_frsize
    if PROBE and os.listdir(ROOT):
        out.update(probe=True, complete=False, seconds=round(time.time() - started, 1))
        print("BEGIN-SCAN")
        print(json.dumps(out))
        print("END-SCAN", flush=True)
        return
    records: list[str] = []
    top: dict[str, list[str]] = {}
    files = dirs = nbytes = unreadable = 0
    try:
        with ThreadPoolExecutor(THREADS) as pool:
            for relp, rec, size, bad in pool.map(record, walk(), chunksize=64):
                records.append(rec)
                top.setdefault(relp.split("/", 1)[0], []).append(rec)
                nbytes += size
                unreadable += bad
                if "\0d\0" in rec:
                    dirs += 1
                else:
                    files += 1
        out["complete"] = True
    except TimeoutError:
        out["complete"] = False
    records.sort()
    h = hashlib.sha256()
    for r in records:
        h.update(r.encode("utf-8", "surrogateescape") + b"\n")
    out.update(
        hash=h.hexdigest(),
        files=files,
        dirs=dirs,
        bytes=nbytes,
        unreadable=unreadable,
        seconds=round(time.time() - started, 1),
        top={
            hashlib.sha256(name.encode("utf-8", "surrogateescape")).hexdigest()[
                :12
            ]: hashlib.sha256(
                "\n".join(sorted(recs)).encode("utf-8", "surrogateescape")
            ).hexdigest()[:16]
            for name, recs in top.items()
        },
        uid=os.getuid(),
        root_uid=os.stat(ROOT).st_uid,
        root_gid=os.stat(ROOT).st_gid,
        blocked_owner=Counter(blocked).most_common(1)[0][0] if blocked else None,
    )
    print("BEGIN-SCAN")
    print(json.dumps(out))
    print("END-SCAN")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
