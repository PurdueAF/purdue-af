"""Scan every cms PVC on Geddes and Geddes2 and write pvc-sync.json.

Each user home (claim-*) is its own volume. A volume on both clusters gets one
short-lived read-only pod per side, placed on the node of the pod already
using it, so RWO volumes attach. Usage:

    python3 pvc_sync.py [--only NAME ...] [--merge]

Writes out/pvc-sync.json (full results) and out/rows.json (one flat row per
volume, the dashboard's dataset).
"""

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import pathlib
import secrets
import subprocess
import sys
import time
from typing import Any

HERE = pathlib.Path(__file__).parent
OUT = HERE / "out"
CONTEXTS = {"geddes": "Geddes", "geddes2": "Geddes2"}
NS = "cms"
IMAGE = (
    "geddes2-registry.rcac.purdue.edu/dockerhub-proxy-cache/library/python:3.12.16-slim"
)
SKIP = {"cvmfs"}
# Never migrated: monitoring data and Flyte run history (Geddes2 collects its own), the interLink cache,
# munge keys (copied by hand where needed), krab's volumes, and volumes with nothing to carry over.
NOT_MIGRATED = {
    "prometheus-data-pvc",
    "grafana",
    "grafana-private",
    "storage-loki-0",
    "pyroscope-data",
    "flyte-minio",
    "flyte-postgres",
    "interlink-cache",
    "munge-key",
    "munge-key-hammer",
    "munge-key-gautschi",
    "munge-key-negishi",
    "krab-outputs",
    "postgres-data-krab-postgres-0",
    "sonic-study-data",
    "agentic-analysis",
}
EXCLUDE_NODES: list[str] = []
TOO_LARGE = 1 << 40  # capacity at or above this is listed, not walked
DEADLINE_S = 600


def kubectl(ctx: str, *args: str, input_: str | None = None, check: bool = True) -> str:
    p = subprocess.run(
        ["kubectl", "--context", ctx, "-n", NS, *args],
        input=input_,
        capture_output=True,
        text=True,
    )
    if check and p.returncode:
        raise RuntimeError(f"{ctx} kubectl {' '.join(args[:3])}: {p.stderr.strip()}")
    return p.stdout


def quantity(q: str | None) -> int | None:
    if not q:
        return None
    units = {"Ki": 1 << 10, "Mi": 1 << 20, "Gi": 1 << 30, "Ti": 1 << 40, "Pi": 1 << 50}
    for u, m in units.items():
        if q.endswith(u):
            return int(float(q[:-2]) * m)
    return int(float(q))


def inventory(ctx: str) -> dict[str, Any]:
    pvcs = json.loads(kubectl(ctx, "get", "pvc", "-o", "json"))["items"]
    pods = json.loads(kubectl(ctx, "get", "pod", "-o", "json"))["items"]
    out = {}
    nodes: dict[str, set[str]] = {}
    for p in pods:
        if p["status"].get("phase") != "Running":
            continue
        for v in p["spec"].get("volumes", []):
            c = v.get("persistentVolumeClaim")
            if c:
                nodes.setdefault(c["claimName"], set()).add(p["spec"]["nodeName"])
    for pvc in pvcs:
        name = pvc["metadata"]["name"]
        if name in SKIP or name in NOT_MIGRATED:
            continue
        out[name] = {
            "storageClass": pvc["spec"].get("storageClassName") or "(static)",
            "capacity": quantity(
                pvc.get("status", {}).get("capacity", {}).get("storage")
            ),
            "accessMode": (pvc["spec"].get("accessModes") or ["?"])[0],
            "phase": pvc["status"].get("phase"),
            "nodes": sorted(nodes.get(name, [])),
            "kind": "home" if name.startswith("claim-") else "service",
        }
    return out


def pod_manifest(
    ctx: str,
    name: str,
    pvc: str,
    node: str | None,
    probe: bool = False,
    owner: tuple[int, int] | None = None,
) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "terminationGracePeriodSeconds": 0,
        "tolerations": [
            {
                "key": "hub.jupyter.org/dedicated",
                "operator": "Equal",
                "value": "cms-af",
                "effect": "NoSchedule",
            }
        ],
        "containers": [
            {
                "name": "scan",
                "image": IMAGE,
                "command": [
                    "python3",
                    "-I",
                    "-c",
                    "import os; exec(os.environ['SCAN_PY'])",
                ],
                "env": [
                    {"name": "SCAN_PY", "value": (HERE / "scan.py").read_text()},
                    {"name": "SCAN_ROOT", "value": "/data"},
                    {"name": "DEADLINE_S", "value": str(DEADLINE_S)},
                    {"name": "PROBE", "value": "1" if probe else "0"},
                ],
                # Geddes keeps root's default DAC_OVERRIDE; Geddes2 admission strips it.
                "securityContext": {
                    "runAsUser": owner[0] if owner else 0,
                    **({"runAsGroup": owner[1]} if owner else {}),
                    "allowPrivilegeEscalation": False,
                },
                "resources": {
                    "requests": {"cpu": "250m", "memory": "256Mi"},
                    "limits": {"cpu": "2", "memory": "1Gi"},
                },
                "volumeMounts": [
                    {"name": "data", "mountPath": "/data", "readOnly": True}
                ],
            }
        ],
        "volumes": [
            {
                "name": "data",
                "persistentVolumeClaim": {"claimName": pvc, "readOnly": True},
            }
        ],
    }
    if node:
        spec["nodeName"] = node
    else:
        spec["nodeSelector"] = {"cms-af-prod": "true"}
        if EXCLUDE_NODES:
            spec["affinity"] = {
                "nodeAffinity": {
                    "requiredDuringSchedulingIgnoredDuringExecution": {
                        "nodeSelectorTerms": [
                            {
                                "matchExpressions": [
                                    {
                                        "key": "kubernetes.io/hostname",
                                        "operator": "NotIn",
                                        "values": EXCLUDE_NODES,
                                    }
                                ]
                            }
                        ]
                    }
                }
            }
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "namespace": NS,
            "labels": {"app": "pvc-sync-scan", "pvc": pvc[:63]},
        },
        "spec": spec,
    }


def scan(
    ctx: str,
    pvc: str,
    info: dict[str, Any],
    probe: bool = False,
    owner: tuple[int, int] | None = None,
) -> dict[str, Any]:
    name = f"pvc-sync-scan-{pvc[:36].rstrip('-')}-{secrets.token_hex(3)}"
    # Only a single-node volume in use must be read on its node.
    node = (
        info["nodes"][0]
        if info["nodes"] and info["accessMode"] == "ReadWriteOnce"
        else None
    )
    kubectl(
        ctx,
        "apply",
        "-f",
        "-",
        input_=json.dumps(pod_manifest(ctx, name, pvc, node, probe, owner)),
    )
    try:
        end = time.time() + DEADLINE_S + 300
        phase = ""
        while time.time() < end:
            phase = kubectl(
                ctx, "get", "pod", name, "-o", "jsonpath={.status.phase}", check=False
            )
            if phase in ("Succeeded", "Failed"):
                break
            waiting = kubectl(
                ctx,
                "get",
                "pod",
                name,
                "-o",
                "jsonpath={.status.containerStatuses[0].state.waiting.reason} {.spec.nodeName}",
                check=False,
            )
            if waiting.startswith(("ErrImagePull", "ImagePullBackOff")):
                return {
                    "error": f"cannot pull the image on node {waiting.split()[-1]}; use --exclude-node"
                }
            time.sleep(5)
        logs = kubectl(ctx, "logs", name, check=False)
        if "BEGIN-SCAN" in logs:
            body = logs.split("BEGIN-SCAN", 1)[1].split("END-SCAN", 1)[0]
            parsed: dict[str, Any] = json.loads(body)
            return parsed
        why = kubectl(
            ctx,
            "get",
            "events",
            "--field-selector",
            f"involvedObject.name={name}",
            "-o",
            "jsonpath={.items[-1:].message}",
            check=False,
        )
        return {"error": f"pod {phase or 'pending'}: {(why or logs).strip()[-200:]}"}
    finally:
        kubectl(ctx, "delete", "pod", name, "--wait=false", check=False)


def rescan_owner(scan: dict[str, Any]) -> list[int] | None:
    owner = scan.get("blocked_owner") or [scan.get("root_uid"), scan.get("root_gid")]
    return owner if owner[0] else None


def status(row: dict[str, Any]) -> tuple[str, str]:
    a, b = row["geddes"], row["geddes2"]
    if not a:
        return "geddes2-only", "Only on Geddes2"
    if not b:
        return "missing", "No PVC on Geddes2"
    sa, sb = a.get("scan") or {}, b.get("scan") or {}
    if sa.get("probe") and empty_copy(b):
        return "missing", "Empty on Geddes2"
    if not sa or not sb:
        return "unscanned", "Not scanned (too large)" if a.get("tooLarge") or b.get(
            "tooLarge"
        ) else "Not scanned"
    if "error" in sa or "error" in sb:
        return "error", "Scan failed"
    if not (sa.get("complete") and sb.get("complete")):
        return "incomplete", "Scan ran out of time"
    if sa.get("unreadable") or sb.get("unreadable"):
        if sa["hash"] == sb["hash"] or not sb.get("files"):
            n = (sa.get("unreadable") or 0) + (sb.get("unreadable") or 0)
            return ("unverified" if sb.get("files") else "differs"), (
                f"Can't verify ({n} unreadable)" if sb.get("files") else "Differs"
            )
        return "differs", "Differs"
    if sa["hash"] == sb["hash"]:
        return "synced", "In sync"
    return "differs", "Differs"


def dashboard_rows(doc: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for r in doc["rows"]:
        if r["pvc"] in NOT_MIGRATED:
            continue
        row = {
            "pvc": r["pvc"],
            "kind": "home" if r["pvc"].startswith("claim-") else "service",
            "status": r["status"],
            "status_text": r["statusText"],
            "scanned_at": r["scannedAt"],
        }
        tops = []
        for side in ("geddes", "geddes2"):
            info = r.get(side) or {}
            scan = info.get("scan") or {}
            row[f"{side}_class"] = info.get("storageClass")
            row[f"{side}_capacity"] = info.get("capacity")
            row[f"{side}_files"] = scan.get("files")
            row[f"{side}_bytes"] = scan.get("bytes")
            row[f"{side}_unreadable"] = scan.get("unreadable")
            row[f"{side}_hash"] = scan.get("hash") if scan.get("complete") else None
            tops.append(scan.get("top") if scan.get("complete") else None)
        a, b = tops
        if a is not None and b is not None and a:
            row["top_match"] = (
                f"{sum(1 for k, v in a.items() if b.get(k) == v)} of {len(a)}"
            )
        else:
            row["top_match"] = None
        rows.append(row)

    order = {
        "synced": 0,
        "differs": 1,
        "missing": 2,
        "incomplete": 3,
        "error": 4,
        "unscanned": 5,
        "geddes2-only": 6,
    }
    rows.sort(key=lambda r: (order.get(r["status"], 9), r["pvc"]))
    return rows


def walk_targets(
    inv: dict[str, dict[str, Any]], names: list[str]
) -> list[tuple[str, str, dict[str, Any]]]:
    """(context, pvc, info) to fingerprint: only volumes on both clusters can match."""
    jobs = []
    for n in names:
        if not all(n in inv[ctx] for ctx in CONTEXTS):
            continue
        for ctx in CONTEXTS:
            info = inv[ctx][n]
            if (info["capacity"] or 0) >= TOO_LARGE:
                info["tooLarge"] = True
                continue
            jobs.append((ctx, n, info))
    return jobs


def empty_copy(info: dict[str, Any]) -> bool:
    s = info.get("scan") or {}
    return bool(s.get("complete")) and not s.get("files") and not s.get("dirs")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--out", default=str(OUT / "pvc-sync.json"))
    ap.add_argument("--merge", action="store_true", help="keep other rows from --out")
    ap.add_argument(
        "--exclude-node",
        action="append",
        default=[],
        help="keep scan pods off this node",
    )
    ap.add_argument("--parallel", type=int, default=16, help="scan pods at a time")
    args = ap.parse_args()
    EXCLUDE_NODES.extend(args.exclude_node)

    inv = {ctx: inventory(ctx) for ctx in CONTEXTS}
    names = sorted(set(inv["geddes"]) | set(inv["geddes2"]))
    if args.only:
        names = [n for n in names if n in args.only]

    jobs = walk_targets(inv, names)

    def run(batch: list[tuple[Any, ...]]) -> None:
        with cf.ThreadPoolExecutor(args.parallel) as pool:
            futs = {pool.submit(scan, *j): j for j in batch}
            for f in cf.as_completed(futs):
                ctx, n, info = futs[f][:3]
                try:
                    info["scan"] = f.result()
                except Exception as e:  # noqa: BLE001
                    info["scan"] = {"error": str(e)[-200:]}
                s = info["scan"]
                what = (
                    "probe"
                    if s.get("probe")
                    else s.get("hash", s.get("error", ""))[:16]
                )
                print(
                    f"{ctx:8} {n:32} {what} files={s.get('files')} "
                    f"unreadable={s.get('unreadable')} {s.get('seconds')}s",
                    file=sys.stderr,
                )

    # Geddes2 first: a Geddes volume whose copy is empty is only probed, not walked.
    run([(c, n, i, False) for c, n, i in jobs if c == "geddes2"])
    # Root on Geddes2 has no DAC_READ_SEARCH: a volume with private entries is read
    # again as the owner of most of them.
    run(
        [
            (c, n, i, False, tuple(owner))
            for c, n, i in jobs
            if c == "geddes2"
            and (i.get("scan") or {}).get("unreadable")
            and (owner := rescan_owner(i["scan"]))
        ]
    )
    run([(c, n, i, empty_copy(inv["geddes2"][n])) for c, n, i in jobs if c == "geddes"])

    rows = {}
    out_path = pathlib.Path(args.out)
    if args.merge and out_path.exists():
        rows = {r["pvc"]: r for r in json.loads(out_path.read_text())["rows"]}
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    for n in names:
        row = {
            "pvc": n,
            "geddes": inv["geddes"].get(n),
            "geddes2": inv["geddes2"].get(n),
            "scannedAt": now,
        }
        row["status"], row["statusText"] = status(row)
        rows[n] = row
    doc = {
        "generatedAt": now,
        "rows": [rows[k] for k in sorted(rows)],
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(doc, indent=1))
    rows_path = out_path.with_name("rows.json")
    rows_path.write_text(
        "[\n" + ",\n".join(json.dumps(r) for r in dashboard_rows(doc)) + "\n]\n"
    )
    print(out_path)
    print(rows_path)


if __name__ == "__main__":
    main()
