#!/usr/bin/env python3
"""Copy one cms PVC from Geddes to Geddes2, verified, as one resumable run.

    migrate_pvc.py NAME                    # plan only: what would run, on what
    migrate_pvc.py NAME --execute          # copy into staging + verify (repeatable, online)
    migrate_pvc.py NAME --execute --commit # copy + verify + swap staging into place
    migrate_pvc.py NAME --abort            # drop staging, restore the target volume root
    add --create-target to create a missing Geddes2 PVC as a copy of the source's
    add --subpath DIR to migrate one directory of the volume as if it were the volume

Data moves from a read-only rsync daemon on Geddes (behind a private-pool
LoadBalancer, password per run) to WORKERS rsync pods on Geddes2 writing a
staging tree with --fake-super, so root without DAC_OVERRIDE can rerun it.
Every pass copies only what changed. Verification compares per-shard
fingerprints (contents, owners, modes) computed on both clusters. Commit
applies the real owners and modes and swaps the staging tree into place
under a journal that rolls back on failure. Every object a run creates is
deleted when it ends, however it ends; staging stays for the next run.
"""

import argparse
import base64
import datetime as dt
import json
import pathlib
import secrets
import subprocess
import sys
import time
from collections.abc import Sequence
from typing import Any

HERE = pathlib.Path(__file__).parent
NS = "cms"
SRC_CTX, DST_CTX = "geddes", "geddes2"
DST_CAPS = ["CHOWN", "FOWNER", "FSETID"]
IMAGE = "geddes2-registry.rcac.purdue.edu/dockerhub-proxy-cache/library/alpine:3.24"
LB_POOL = "geddes-private-pool"
LEDGER = HERE / "out" / "migrations.jsonl"
NODE_SELECTOR = {"cms-af-prod": "true"}
TOLERATIONS = [
    {
        "key": "hub.jupyter.org/dedicated",
        "operator": "Equal",
        "value": "cms-af",
        "effect": "NoSchedule",
    }
]
EXCLUDE_NODES: list[str] = []
SUBPATH = ""
BOOT = "apk add --no-cache -q rsync python3 && exec python3 -c \"import os; exec(os.environ['AGENT_PY'])\" "


def log(msg: str) -> None:
    print(f"{dt.datetime.now():%H:%M:%S} {msg}", flush=True)


def kubectl(ctx: str, *args: str, input_: str | None = None, check: bool = True) -> str:
    p = subprocess.run(
        ["kubectl", "--context", ctx, "-n", NS, *args],
        input=input_,
        capture_output=True,
        text=True,
    )
    if check and p.returncode:
        raise RuntimeError(
            f"{ctx}: kubectl {' '.join(args[:3])}: {p.stderr.strip()[-500:]}"
        )
    return p.stdout


def get_json(ctx: str, *args: str) -> Any:
    return json.loads(kubectl(ctx, "get", *args, "-o", "json"))


def apply(ctx: str, obj: dict[str, Any]) -> None:
    kubectl(ctx, "apply", "-f", "-", input_=json.dumps(obj))


# ------------------------------------------------------------------ preflight


def pvc_info(ctx: str, name: str) -> dict[str, Any] | None:
    try:
        pvc = get_json(ctx, "pvc", name)
    except RuntimeError:
        return None
    pods = get_json(ctx, "pods")["items"]
    mounters = []
    for p in pods:
        if p["status"].get("phase") != "Running":
            continue
        for v in p["spec"].get("volumes", []):
            c = v.get("persistentVolumeClaim")
            if c and c["claimName"] == name:
                mounters.append(
                    {
                        "pod": p["metadata"]["name"],
                        "node": p["spec"]["nodeName"],
                        "readOnly": bool(
                            c.get("readOnly")
                            or any(
                                m.get("readOnly")
                                for ct in p["spec"]["containers"]
                                for m in ct.get("volumeMounts", [])
                                if m["name"] == v["name"]
                            )
                        ),
                    }
                )
    return {
        "phase": pvc["status"].get("phase"),
        "class": pvc["spec"].get("storageClassName"),
        "mode": pvc["spec"]["accessModes"][0],
        "capacity": pvc["status"].get("capacity", {}).get("storage"),
        "mounters": mounters,
    }


# Set by the cluster that bound or provisioned the source volume, not by its owner.
CLUSTER_ANNOTATIONS = ("pv.kubernetes.io/", "volume.", "kubectl.kubernetes.io/")


HUB_VALUES = HERE.parent / "apps" / "jupyterhub" / "jupyterhub" / "values.yaml"


GEDDES2_ROOT = HERE.parent / "flux" / "core-geddes2" / "flux-kustomization.yaml"


def home_storage() -> dict[str, Any]:
    """What the hub chart gives every user home on Geddes2: size, class, access modes."""
    found: dict[str, Any] = {}
    for line in HUB_VALUES.read_text().splitlines():
        key, _, value = line.strip().partition(":")
        if (
            key in ("capacity", "storageClass", "storageAccessModes")
            and key not in found
        ):
            found[key] = value.strip()
    if len(found) != 3:
        raise RuntimeError(f"no home storage settings in {HUB_VALUES}")
    cls = found["storageClass"]
    if cls.startswith("${"):  # a Flux postBuild variable: Geddes2's value
        var = cls.strip("${}").split(":=")[0]
        for line in GEDDES2_ROOT.read_text().splitlines():
            if line.strip().startswith(var + ":"):
                cls = line.split(":", 1)[1].strip().strip('"')
                break
        else:
            raise RuntimeError(f"{var} is not set in {GEDDES2_ROOT}")
    return {
        "capacity": found["capacity"],
        "class": cls,
        "accessModes": json.loads(found["storageAccessModes"]),
    }


def target_pvc(source: dict[str, Any]) -> dict[str, Any]:
    """The source PVC as a new, unbound PVC: what KubeSpawner on Geddes2 adopts for a home.

    A user home gets the chart's home size, class and access modes, whatever it
    grew to or was given on Geddes."""
    meta, spec = source["metadata"], source["spec"]
    home = home_storage() if meta["name"].startswith("claim-") else None
    if not spec.get("storageClassName"):
        raise ValueError(
            f"{meta['name']} has no storage class to provision a copy from"
        )
    return {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {
            "name": meta["name"],
            "namespace": NS,
            "labels": dict(meta.get("labels") or {}),
            "annotations": {
                k: v
                for k, v in (meta.get("annotations") or {}).items()
                if not k.startswith(CLUSTER_ANNOTATIONS)
            },
        },
        "spec": {
            "accessModes": home["accessModes"] if home else spec["accessModes"],
            "resources": {
                "requests": {
                    "storage": home["capacity"]
                    if home
                    else spec["resources"]["requests"]["storage"]
                }
            },
            "storageClassName": home["class"] if home else spec["storageClassName"],
            "volumeMode": spec.get("volumeMode", "Filesystem"),
        },
    }


def create_target(name: str) -> dict[str, Any]:
    """Create the target PVC from the source's; → its pvc_info once it exists."""
    kubectl(
        DST_CTX,
        "create",
        "-f",
        "-",
        input_=json.dumps(target_pvc(get_json(SRC_CTX, "pvc", name))),
    )
    for _ in range(24):
        info = pvc_info(DST_CTX, name)
        if info and info["phase"] == "Bound":
            return info
        time.sleep(5)
    if info is None:
        raise RuntimeError(f"{name} was created on Geddes2 but cannot be read back")
    return info  # Pending: a WaitForFirstConsumer class binds when the first run pod mounts it


def pin_node(info: dict[str, Any]) -> str | None:
    """A single-node volume already attached somewhere must be read on that node."""
    if info["mode"] == "ReadWriteOnce" and info["mounters"]:
        return str(info["mounters"][0]["node"])
    return None


def check_subpath(path: str) -> str:
    """A directory below the volume root, normalized; refuses absolute paths and '..'."""
    parts = [p for p in path.split("/") if p not in ("", ".")]
    if path.startswith("/") or ".." in parts:
        raise SystemExit(f"--subpath must be relative to the volume root: {path}")
    return "/".join(parts)


# ------------------------------------------------------------------ objects


def labels(run: str, role: str) -> dict[str, str]:
    return {"app": "pvc-migrate", "pvc-migrate/run": run, "pvc-migrate/role": role}


def pod_spec(
    run: str,
    role: str,
    pvc: str,
    mount: str,
    read_only: bool,
    node: str | None,
    agent_env: list[dict[str, Any]],
    caps: list[str] | None = None,
    extra_vols: Sequence[dict[str, Any]] = (),
    extra_mounts: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    container: dict[str, Any] = {
        "name": "agent",
        "image": IMAGE,
        "command": ["sh", "-c", BOOT + role],
        "env": agent_env,
        "resources": {
            "requests": {"cpu": "500m", "memory": "512Mi"},
            "limits": {"cpu": "4", "memory": "4Gi"},
        },
        "securityContext": {"runAsUser": 0, "allowPrivilegeEscalation": False},
        "volumeMounts": [
            {"name": "data", "mountPath": mount, "readOnly": read_only},
            *extra_mounts,
        ],
    }
    if SUBPATH:
        container["volumeMounts"][0]["subPath"] = SUBPATH
    if caps:
        container["securityContext"]["capabilities"] = {"add": caps}
    spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "tolerations": TOLERATIONS,
        "containers": [container],
        "volumes": [
            {
                "name": "data",
                "persistentVolumeClaim": {"claimName": pvc, "readOnly": read_only},
            },
            *extra_vols,
        ],
    }
    if node:
        spec["nodeName"] = node
    else:
        spec["nodeSelector"] = NODE_SELECTOR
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
    return spec


def job(
    run: str, role: str, spec: dict[str, Any], completions: int = 1
) -> dict[str, Any]:
    meta = {"name": f"pvcmig-{run}-{role}", "labels": labels(run, role)}
    jspec: dict[str, Any] = {
        "backoffLimit": 0,
        "completions": completions,
        "parallelism": completions,
        "template": {"metadata": {"labels": labels(run, role)}, "spec": spec},
    }
    if completions > 1:
        jspec["completionMode"] = "Indexed"
    return {"apiVersion": "batch/v1", "kind": "Job", "metadata": meta, "spec": jspec}


def run_jobs(jobs: list[tuple[str, dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """Run [(ctx, job)] concurrently; → {role: [result per pod index]}; raises on any failure."""
    for ctx, j in jobs:
        apply(ctx, j)
    pending = {j["metadata"]["name"]: (ctx, j) for ctx, j in jobs}
    last = ""
    while pending:
        status = []
        for name, (ctx, j) in list(pending.items()):
            s = get_json(ctx, "job", name)["status"]
            done, failed = s.get("succeeded", 0), s.get("failed", 0)
            status.append(
                f"{j['metadata']['labels']['pvc-migrate/role']} {done}/{j['spec']['completions']}"
            )
            if failed or done == j["spec"]["completions"]:
                del pending[name]
                continue
            for pod in get_json(ctx, "pods", "-l", f"job-name={name}")["items"]:
                for cs in pod["status"].get("containerStatuses") or []:
                    why = (cs.get("state", {}).get("waiting") or {}).get("reason", "")
                    if why in (
                        "ErrImagePull",
                        "ImagePullBackOff",
                        "CreateContainerConfigError",
                    ):
                        raise RuntimeError(
                            f"{ctx} node {pod['spec'].get('nodeName')}: {why} for {name}; "
                            "rerun with --exclude-node for it"
                        )
        line = ", ".join(status)
        if line != last:
            log(f"  {line}")
            last = line
        if pending:
            time.sleep(10)
    out = {}
    for ctx, j in jobs:
        role = j["metadata"]["labels"]["pvc-migrate/role"]
        pods = get_json(ctx, "pods", "-l", f"job-name={j['metadata']['name']}")["items"]
        results = {}
        for p in pods:
            idx = int(
                p["metadata"]
                .get("annotations", {})
                .get("batch.kubernetes.io/job-completion-index", "0")
            )
            text = kubectl(ctx, "logs", p["metadata"]["name"], check=False)
            if "BEGIN-RESULT" in text:
                results[idx] = json.loads(
                    text.split("BEGIN-RESULT", 1)[1].split("END-RESULT", 1)[0]
                )
            else:
                results[idx] = {
                    "error": f"no result; pod {p['status'].get('phase')}: {text.strip()[-300:]}"
                }
        errors = [
            f"{role}[{i}]: {r['error']}"
            for i, r in sorted(results.items())
            if "error" in r
        ]
        if errors or len(results) < j["spec"]["completions"]:
            raise RuntimeError(
                "; ".join(errors)
                or f"{role}: {len(results)} of {j['spec']['completions']} pods reported"
            )
        out[role] = [results[i] for i in sorted(results)]
    return out


def diagnose(run: str) -> None:
    """What the run's pods looked like when it failed, before cleanup removes them."""
    for ctx in (SRC_CTX, DST_CTX):
        for p in get_json(ctx, "pods", "-l", f"pvc-migrate/run={run}")["items"]:
            name = p["metadata"]["name"]
            cs = (p["status"].get("containerStatuses") or [{}])[0]
            state = next(iter(cs.get("state", {}) or {"none": {}}))
            detail = (cs.get("state", {}).get(state) or {}).get("reason", "")
            log(f"  {ctx} {name}: {p['status'].get('phase')} {state} {detail}")
            ev = kubectl(
                ctx,
                "get",
                "events",
                "--field-selector",
                f"involvedObject.name={name}",
                "-o",
                "jsonpath={range .items[-3:]}{.reason}: {.message}{'\\n'}{end}",
                check=False,
            )
            for line in ev.strip().splitlines():
                log(f"    event {line[:300]}")
            tail = kubectl(ctx, "logs", name, "--tail=8", check=False)
            for line in tail.strip().splitlines():
                if "nvidia" not in line.lower():
                    log(f"    log {line[:300]}")


def cleanup(run: str) -> None:
    for ctx in (SRC_CTX, DST_CTX):
        kubectl(
            ctx,
            "delete",
            "deployment,service,job,configmap,secret",
            "-l",
            f"pvc-migrate/run={run}",
            "--wait=false",
            "--ignore-not-found",
            check=False,
        )
    log(f"removed run {run}'s objects from both clusters")


# ------------------------------------------------------------------ main


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("pvc")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument(
        "--commit",
        action="store_true",
        help="after a clean verify, swap staging into place",
    )
    ap.add_argument("--abort", action="store_true")
    ap.add_argument(
        "--workers",
        type=int,
        default=4,
        help="parallel copy/verify pods on each cluster",
    )
    ap.add_argument(
        "--source-replicas",
        type=int,
        default=1,
        help="rsync daemon pods (RWX sources only)",
    )
    ap.add_argument(
        "--shard-depth",
        type=int,
        default=1,
        help="directories at this depth are the units of work",
    )
    ap.add_argument(
        "--verify",
        choices=["full", "meta"],
        default="full",
        help="full: hash contents; meta: size+mtime (rsync already checksums in transit)",
    )
    ap.add_argument(
        "--exclude-node",
        action="append",
        default=[],
        help="keep the run's pods off this node",
    )
    ap.add_argument(
        "--create-target",
        action="store_true",
        help="create a missing Geddes2 PVC as a copy of the source's (a user home before its first Geddes2 spawn)",
    )
    ap.add_argument(
        "--allow-writers",
        action="store_true",
        help="proceed with read-write mounters on either side",
    )
    ap.add_argument(
        "--subpath",
        default="",
        help="migrate this directory of the volume (relative to its root) and nothing else",
    )
    a = ap.parse_args()
    EXCLUDE_NODES.extend(a.exclude_node)
    global SUBPATH
    SUBPATH = check_subpath(a.subpath)

    maybe_src, maybe_dst = pvc_info(SRC_CTX, a.pvc), pvc_info(DST_CTX, a.pvc)
    print(f"PVC {a.pvc}" + (f", directory {SUBPATH}" if SUBPATH else ""))
    if not maybe_src:
        sys.exit("  Geddes  (source): no such PVC")
    created = False
    if not maybe_dst:
        if not a.create_target or a.abort:
            sys.exit(
                "  Geddes2 (target): no such PVC (--create-target creates it from the source's)"
            )
        if not (a.execute or a.abort):
            planned = target_pvc(get_json(SRC_CTX, "pvc", a.pvc))
            print(
                f"  Geddes2 (target): none; --execute creates it as {planned['spec']['storageClassName']}, "
                f"{planned['spec']['accessModes'][0]}, {planned['spec']['resources']['requests']['storage']}, "
                f"labels {planned['metadata']['labels']}"
            )
            print("plan only; add --execute to run")
            return
        maybe_dst = create_target(a.pvc)
        created = True
        print(f"  Geddes2 (target): created from the source PVC ({maybe_dst['phase']})")
    src, dst = maybe_src, maybe_dst
    for label, info in (("Geddes  (source)", src), ("Geddes2 (target)", dst)):
        writers = [m["pod"] for m in info["mounters"] if not m["readOnly"]]
        shown = f"{len(writers)}" if SUBPATH else ", ".join(writers) or "none"
        print(
            f"  {label}: {info['phase']}, {info['class']}, {info['mode']}, {info['capacity']}; "
            f"read-write mounters: {shown}"
        )
        if info["phase"] != "Bound" and not (
            created and info is dst and info["phase"] == "Pending"
        ):
            sys.exit(f"  {label} is not Bound")
    src_node, dst_node = pin_node(src), pin_node(dst)
    if a.source_replicas > 1 and src_node:
        sys.exit(
            "a single-node source volume serves from one pod; drop --source-replicas"
        )
    workers = 1 if dst_node else a.workers
    # The volume's mounters say nothing about one directory: the caller picks an idle one.
    writers = (
        []
        if SUBPATH
        else [m for i in (src, dst) for m in i["mounters"] if not m["readOnly"]]
    )
    print(
        f"  plan: {'abort' if a.abort else 'copy + verify' + (' + commit' if a.commit else '')}; "
        f"{a.source_replicas} source pod(s){' on ' + src_node if src_node else ''}, "
        f"{workers} worker(s){' on ' + dst_node if dst_node else ''}, shard depth {a.shard_depth}, verify {a.verify}"
    )
    if a.commit:
        print(
            f"  commit replaces everything now in {SUBPATH or 'the volume'} on Geddes2 "
            "and deletes what it replaced"
        )
    if SUBPATH:
        print(
            "  the volume's mounters are not checked for one directory: commit only one nobody is writing to"
        )
    if writers and not a.allow_writers and (a.commit or not a.execute):
        print(
            "  read-write mounters are up: a commit needs them stopped (or --allow-writers)"
        )
    if not (a.execute or a.abort):
        print("plan only; add --execute to run")
        return
    if writers and a.commit and not a.allow_writers:
        sys.exit("refusing to commit while read-write mounters are up")

    run = dt.datetime.now().strftime("%m%d%H%M") + "-" + secrets.token_hex(2)
    ledger = {
        "run": run,
        "pvc": a.pvc,
        "subpath": SUBPATH,
        "started": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "workers": workers,
        "shard_depth": a.shard_depth,
        "verify": a.verify,
        "commit": a.commit,
    }
    agent = (HERE / "agent.py").read_text()
    common_env = [
        {"name": "AGENT_PY", "value": agent},
        {"name": "SHARD_DEPTH", "value": str(a.shard_depth)},
        {"name": "VERIFY", "value": a.verify},
        {"name": "WORKERS", "value": str(workers)},
    ]
    log(f"run {run}")
    try:
        if a.abort:
            r = run_jobs(
                [
                    (
                        DST_CTX,
                        job(
                            run,
                            "abort",
                            pod_spec(
                                run,
                                "abort",
                                a.pvc,
                                "/dst",
                                False,
                                dst_node,
                                common_env,
                                caps=DST_CAPS,
                            ),
                        ),
                    )
                ]
            )
            ledger["result"] = r["abort"][0]
            log("aborted: staging dropped, volume root restored")
            return

        password = secrets.token_urlsafe(24)
        for ctx, data in (
            (SRC_CTX, {"rsyncd.secrets": f"migrate:{password}\n"}),
            (DST_CTX, {"password": password}),
        ):
            apply(
                ctx,
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {
                        "name": f"pvcmig-{run}",
                        "labels": labels(run, "secret"),
                    },
                    "data": {
                        k: base64.b64encode(v.encode()).decode()
                        for k, v in data.items()
                    },
                },
            )

        # Source: read-only rsync daemon pods behind a private LoadBalancer.
        sspec = pod_spec(
            run,
            "serve",
            a.pvc,
            "/src",
            True,
            src_node,
            common_env,
            extra_vols=[
                {
                    "name": "secret",
                    "secret": {"secretName": f"pvcmig-{run}", "defaultMode": 0o400},
                }
            ],
            extra_mounts=[{"name": "secret", "mountPath": "/secret", "readOnly": True}],
        )
        sspec["restartPolicy"] = "Always"
        sspec["containers"][0]["readinessProbe"] = {
            "tcpSocket": {"port": 873},
            "periodSeconds": 5,
        }
        sspec["containers"][0]["ports"] = [{"containerPort": 873, "name": "rsync"}]
        apply(
            SRC_CTX,
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {
                    "name": f"pvcmig-{run}-serve",
                    "labels": labels(run, "serve"),
                },
                "spec": {
                    "replicas": a.source_replicas,
                    "selector": {"matchLabels": labels(run, "serve")},
                    "template": {
                        "metadata": {"labels": labels(run, "serve")},
                        "spec": sspec,
                    },
                },
            },
        )
        apply(
            SRC_CTX,
            {
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {
                    "name": f"pvcmig-{run}-serve",
                    "labels": labels(run, "serve"),
                    "annotations": {"metallb.universe.tf/address-pool": LB_POOL},
                },
                "spec": {
                    "type": "LoadBalancer",
                    "selector": labels(run, "serve"),
                    "ports": [{"name": "rsync", "port": 873, "targetPort": 873}],
                },
            },
        )
        log("waiting for the source rsync daemon and its LoadBalancer address")
        for _ in range(120):
            d = get_json(SRC_CTX, "deployment", f"pvcmig-{run}-serve")["status"]
            if d.get("readyReplicas", 0) >= a.source_replicas:
                break
            for p in get_json(SRC_CTX, "pods", "-l", f"pvc-migrate/run={run}")["items"]:
                for cs in p["status"].get("containerStatuses") or []:
                    if cs.get("restartCount", 0) >= 2:
                        raise RuntimeError("the source rsync daemon keeps exiting")
                    why = (cs.get("state", {}).get("waiting") or {}).get("reason", "")
                    if why in ("ErrImagePull", "ImagePullBackOff"):
                        raise RuntimeError(
                            f"node {p['spec'].get('nodeName')} cannot pull {IMAGE}; "
                            "rerun with --exclude-node for it"
                        )
                    if why == "CreateContainerConfigError":
                        raise RuntimeError(
                            f"the source pod cannot start ({why}): is {SUBPATH or 'the volume'} there?"
                        )
            time.sleep(5)
        else:
            raise RuntimeError(
                "the source rsync daemon did not become ready in 10 minutes"
            )
        addr = ""
        for _ in range(60):
            ing = (
                get_json(SRC_CTX, "service", f"pvcmig-{run}-serve")["status"]
                .get("loadBalancer", {})
                .get("ingress", [])
            )
            if ing:
                addr = ing[0].get("ip") or ing[0].get("hostname")
                break
            time.sleep(5)
        if not addr:
            raise RuntimeError("the source LoadBalancer got no address")
        pod = get_json(SRC_CTX, "pods", "-l", f"pvc-migrate/run={run}")["items"][0][
            "metadata"
        ]["name"]
        out = kubectl(
            SRC_CTX,
            "exec",
            pod,
            "--",
            "sh",
            "-c",
            "exec python3 -c \"import os; exec(os.environ['AGENT_PY'])\" shards",
        )
        listing = json.loads(out.split("BEGIN-RESULT", 1)[1].split("END-RESULT", 1)[0])
        shards = listing["shards"]
        ledger.update(shards=len(shards), source_used_bytes=listing["used_bytes"])
        log(
            f"source at {addr}: {len(shards)} shard(s), {listing['used_bytes'] / 2**30:.2f} GiB used"
        )
        for ctx in (SRC_CTX, DST_CTX):
            apply(
                ctx,
                {
                    "apiVersion": "v1",
                    "kind": "ConfigMap",
                    "metadata": {
                        "name": f"pvcmig-{run}",
                        "labels": labels(run, "plan"),
                    },
                    "data": {"shards.json": json.dumps(shards)},
                },
            )

        plan_vol = [{"name": "plan", "configMap": {"name": f"pvcmig-{run}"}}]
        plan_mount = [{"name": "plan", "mountPath": "/plan", "readOnly": True}]
        dst_env = common_env + [
            {"name": "SOURCE_ADDR", "value": addr},
            {
                "name": "RSYNC_PASSWORD",
                "valueFrom": {
                    "secretKeyRef": {"name": f"pvcmig-{run}", "key": "password"}
                },
            },
        ]
        dcaps = DST_CAPS

        def dst_job(role: str, completions: int = 1) -> tuple[str, dict[str, Any]]:
            return (
                DST_CTX,
                job(
                    run,
                    role,
                    pod_spec(
                        run,
                        role,
                        a.pvc,
                        "/dst",
                        False,
                        dst_node,
                        dst_env,
                        dcaps,
                        plan_vol,
                        plan_mount,
                    ),
                    completions,
                ),
            )

        t = time.time()
        log("copy: skeleton")
        run_jobs([dst_job("skeleton")])
        log(f"copy: {len(shards)} shard(s) on {workers} worker(s)")
        r = run_jobs([dst_job("copy", workers)])
        copied = sum(x["bytes"] for x in r["copy"])
        ledger.update(copied_bytes=copied, copy_seconds=round(time.time() - t, 1))
        log(f"copy: {copied / 2**30:.2f} GiB transferred in {time.time() - t:.0f}s")

        t = time.time()
        log("verify: fingerprints on both clusters")
        src_spec = pod_spec(
            run,
            "hash-src",
            a.pvc,
            "/src",
            True,
            src_node,
            common_env,
            None,
            plan_vol,
            plan_mount,
        )
        r = run_jobs(
            [
                (SRC_CTX, job(run, "hash-src", src_spec, workers)),
                dst_job("hash-dst", workers),
            ]
        )
        merged: dict[str, dict[str, Any]] = {k: {} for k in ("hash-src", "hash-dst")}
        for role in merged:
            for part in r[role]:
                merged[role].update(part)
        bad = [
            k
            for k in merged["hash-src"]
            if merged["hash-src"][k] != merged["hash-dst"].get(k)
        ]
        entries = sum(v["entries"] for v in merged["hash-src"].values())
        ledger.update(
            entries=entries,
            verify_seconds=round(time.time() - t, 1),
            mismatched_shards=len(bad),
        )
        if bad:
            raise RuntimeError(
                f"verify: {len(bad)} of {len(merged['hash-src'])} shard(s) differ; rerun --execute to recopy"
            )
        log(
            f"verify: all {len(merged['hash-src'])} shard fingerprint(s) match ({entries} entries)"
        )

        if a.commit:
            t = time.time()
            log("commit: applying owners and modes, swapping staging into place")
            r = run_jobs([dst_job("commit")])
            ledger.update(commit=r["commit"][0])
            log(
                f"commit: done in {time.time() - t:.0f}s, {r['commit'][0]['applied']} entries finalized, "
                f"{r['commit'][0]['replaced_entries']} old top-level entries replaced"
            )
        else:
            log(
                "staged and verified; rerun with --commit (workloads stopped) to put it in place"
            )
        ledger["result"] = "ok"
    except BaseException as e:
        ledger["result"] = f"failed: {e}"[:500]
        log(f"FAILED: {e}")
        try:
            diagnose(run)
        except Exception as d:  # noqa: BLE001
            log(f"  (diagnosis failed: {d})")
        raise SystemExit(1) from None
    finally:
        cleanup(run)
        ledger["finished"] = dt.datetime.now(dt.timezone.utc).isoformat(
            timespec="seconds"
        )
        LEDGER.parent.mkdir(exist_ok=True)
        with LEDGER.open("a") as f:
            f.write(json.dumps(ledger) + "\n")


if __name__ == "__main__":
    main()
