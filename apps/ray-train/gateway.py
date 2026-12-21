"""The Ray gateway: relays each AF user's Ray Client and Jobs API calls to Ray clusters of their own (README.md)."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import copy
import dataclasses
import hashlib
import hmac
import json
import logging
import os
import posixpath
import re
import secrets
import signal
import ssl
import string
import sys
import time
import urllib.parse
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeGuard

import grpc
import nrp_jobs
import yaml
from aiohttp import (
    ClientError,
    ClientResponseError,
    ClientSession,
    ClientTimeout,
    TCPConnector,
    WSMsgType,
    WSServerHandshakeError,
    web,
)
from gpu_queries import (
    GPU_METRICS,
    NODE_ALLOC_QUERY,
    NODE_USED_FOR_PREEMPTIBLE_QUERY,
    NODE_USED_QUERY,
    PREEMPTIBLE_PRIORITY_CLASS,
)
from nrp_gpus import Worker, as_dict, free_gpus, worker_of
from nrp_gpus import query as nrp_query
from nrp_gpus import room as nrp_room
from nrp_jobs import (
    ENTRYPOINT_ANNOTATION,
    MOST_VARIABLE,
    OWNER_LABEL,
    entrypoint_of,
    with_env_vars,
)
from yarl import URL

log = logging.getLogger("ray-train-gateway")

NAMESPACE = os.environ.get("NAMESPACE", "cms")
HUB_API = os.environ.get("JUPYTERHUB_API_URL", "http://hub:8081/hub/api")
# A cluster whose containerd defaults to runc gives GPU pods the NVIDIA runtime only by RuntimeClass.
GPU_RUNTIME_CLASS = os.environ.get("GPU_RUNTIME_CLASS", "")
CODE = Path(__file__)
# Beside this file in the ConfigMap, as in the repository.
TEMPLATE = CODE.with_name("raycluster.yaml")
CONFIG_FILE = CODE.with_name("config.yaml")
CONFIG: dict[str, Any] = yaml.safe_load(CONFIG_FILE.read_text())
CODE_POLL_S = float(CONFIG["codePollSeconds"])
IDLE_TIMEOUT_S = float(CONFIG["idleTimeoutSeconds"])
START_TIMEOUT_S = float(CONFIG["startTimeoutSeconds"])
START_POLL_S = float(CONFIG["startPollSeconds"])
PROVISION_TIMEOUT_S = float(CONFIG["provisionTimeoutSeconds"])
REAP_EVERY_S = float(CONFIG["reapEverySeconds"])
USER_CACHE_S = float(CONFIG["userCacheSeconds"])
GONE_S = float(CONFIG["goneSeconds"])
GRANT_S = float(CONFIG["grantSeconds"])
JOB_RECORD_S = float(CONFIG["jobRecordSeconds"])


@dataclass(frozen=True)
class Flavor:
    """A kind of GPU a worker may hold."""

    resource: str
    memory: float
    budget: int
    # The most of them one worker may hold.
    per_worker: int

    @property
    def group(self) -> str:
        """The name of its worker group: `gpu` for nvidia.com/gpu."""
        return re.sub(r"[^a-z0-9]+", "-", self.resource.rpartition("/")[2])


FLAVORS = [
    Flavor(
        str(g["resource"]),
        float(g["memoryGb"]),
        int(g["budget"]),
        int(g["maxPerWorker"]),
    )
    for g in CONFIG["gpus"]
]
WORKER_CPUS_MAX = int(CONFIG["workerCpusMax"])
WORKER_MEMORY_GB_MIN = int(CONFIG["workerMemoryGbMin"])
WORKER_MEMORY_GB_MAX = int(CONFIG["workerMemoryGbMax"])
PROMETHEUS_URL = str(CONFIG["prometheusUrl"])
NRP_PROMETHEUS_URL = str(CONFIG["nrpPrometheusUrl"])
NRP_START_TIMEOUT_S = float(CONFIG["nrpStartTimeoutSeconds"])
NRP_MIN_UTILIZATION = float(CONFIG["nrpMinGpuUtilization"])
NRP_UTILIZATION_WINDOW_S = int(CONFIG["nrpUtilizationWindowSeconds"])
# Beside this file in the ConfigMap, as in the repository.
NRP_TEMPLATE = CODE.with_name("rayjob-nrp.yaml")
# The interLink plugin's, from the kubeconfig-nrp-interlink Secret: without it, no job runs on NRP.
NRP_KUBECONFIG = Path("/etc/nrp/kubeconfig.yaml")
DEFAULT_ENV = str(CONFIG["defaultEnv"])
LDAP_HOST = str(CONFIG["ldapHost"])
LDAP_BASE = str(CONFIG["ldapBase"])
ACCOUNT_KEPT_VOLUMES = {str(name) for name in CONFIG["accountKeptVolumes"]}
# This service's own Hub token, from the `hub` Secret: the file appears once the Hub registers the service.
SERVICE_TOKEN_FILE = Path("/etc/hub-token/token")
# Workload accounts' declarations, from the af-accounts ConfigMap: read on every call.
ACCOUNTS_DIR = Path("/etc/af-accounts")
ACCOUNT_NAME = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?")
ACCOUNT_IDS = range(1000, 2000)
# Top-level directories, the AF's storage roots, PVCs and image user, and volumes of the clusters' pods.
RESERVED_NAMES = frozenset(
    "bin boot dev etc home lib lib32 lib64 libx32 media mnt opt proc root run sbin srv sys tmp usr var "
    "work depot eos cvmfs af-shared-storage hub-db-dir jovyan dask-credentials log-volume".split()
)
# The Hub's per-user PVCs.
RESERVED_PREFIXES = ("claim-",)
TOKEN_SHA256 = re.compile(r"[0-9a-f]{64}")
KUBE_API = "https://kubernetes.default.svc"
SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
RAYCLUSTERS = f"/apis/ray.io/v1/namespaces/{NAMESPACE}/rayclusters"
RAYJOBS = f"/apis/ray.io/v1/namespaces/{NAMESPACE}/rayjobs"
SECRETS = f"/api/v1/namespaces/{NAMESPACE}/secrets"
CONFIGMAPS = f"/api/v1/namespaces/{NAMESPACE}/configmaps"
MANAGED_BY = "ray-train-gateway"
MANAGED_SELECTOR = f"app.kubernetes.io/managed-by={MANAGED_BY}"
# The label KubeRay gives the cluster of a RayJob, which KubeRay, not the reaper, removes.
FROM_CRD = "ray.io/originated-from-crd"
# Why the gateway stopped a job, when it did.
STOPPED_ANNOTATION = "purdue-af/ray-stopped"
# The ConfigMap that keeps an ended job's logs.
LOGS_ANNOTATION = "purdue-af/ray-logs"
# A ConfigMap holds at most 1 MiB.
LOG_BYTES = 900 * 2**10
LOG_TIMEOUT_S = 120
# Of a call to Kubernetes or the Hub, which long stalls under load before it hangs.
API_TIMEOUT = ClientTimeout(total=30)
LDAP_TIMEOUT_S = 10
JOB_PATH = re.compile(r"/api/jobs/([^/]+)(/.*)?")
SUBMISSION_ALPHABET = string.ascii_letters + string.digits
# The label of a workload account's cluster's pods, which names the account.
PART_OF = "app.kubernetes.io/part-of"
# Ray Client's port, on the gateway as on every head.
CLIENT_PORT = 10001
# The dashboard's, whose HTTP API, the Jobs API's among it, the gateway relays.
DASHBOARD_PORT = 8265
METRICS_PORT = 9090
# What the name of every setting starts with: any other header or metadata so named is a mistake.
SETTING_PREFIX = "af-"
# Set by a notebook: ray.init(..., _metadata=[(ENV_METADATA, <environment>)]), or a header of JobSubmissionClient.
ENV_METADATA = SETTING_PREFIX + "env"
ENV_ANNOTATION = "purdue-af/ray-env"
# Set as the environment is: the cluster's workers, and the GPUs of each.
WORKERS_METADATA = SETTING_PREFIX + "n-workers"
WORKERS_ANNOTATION = "purdue-af/ray-workers"
# Set in place of the workers: the most of them, of which a cluster starts with those whose GPUs are free.
MOST_METADATA = SETTING_PREFIX + "max-workers"
LEAST_ANNOTATION = "purdue-af/ray-min-workers"
PER_WORKER_METADATA = SETTING_PREFIX + "gpus-per-worker"
PER_WORKER_ANNOTATION = "purdue-af/ray-gpus-per-worker"
# Set as the environment is: the least memory a worker's GPU may have, in GB.
MEMORY_METADATA = SETTING_PREFIX + "min-gpu-memory-gb"
MEMORY_ANNOTATION = "purdue-af/ray-gpu-memory"
# Set as the environment is: the CPU cores of each worker, and its memory in GB.
CPUS_METADATA = SETTING_PREFIX + "cpus-per-worker"
CPUS_ANNOTATION = "purdue-af/ray-worker-cpus"
RAM_METADATA = SETTING_PREFIX + "ram-per-worker-gb"
RAM_ANNOTATION = "purdue-af/ray-worker-memory"
# Where a cluster, or a job's, keeps each field of its Shape.
SHAPE_ANNOTATIONS = {
    "env": ENV_ANNOTATION,
    "workers": WORKERS_ANNOTATION,
    "memory": MEMORY_ANNOTATION,
    "cpus": CPUS_ANNOTATION,
    "ram": RAM_ANNOTATION,
    "per_worker": PER_WORKER_ANNOTATION,
    "least": LEAST_ANNOTATION,
}
# Set as the environment is, by a job: where it runs, and the directories of AF
# storage it reads from and writes to, which it finds in AF_INPUTS and AF_OUTPUT.
SITE_METADATA = SETTING_PREFIX + "site"
INPUTS_METADATA = SETTING_PREFIX + "inputs"
OUTPUT_METADATA = SETTING_PREFIX + "output"
SITES = ("purdue", "nrp")
SETTINGS = {
    ENV_METADATA,
    WORKERS_METADATA,
    MOST_METADATA,
    PER_WORKER_METADATA,
    MEMORY_METADATA,
    CPUS_METADATA,
    RAM_METADATA,
    SITE_METADATA,
    INPUTS_METADATA,
    OUTPUT_METADATA,
}
# What a job on NRP may set: its workers are those of rayjob-nrp.yaml, in its image's environment.
NRP_SETTINGS = {
    WORKERS_METADATA,
    MOST_METADATA,
    MEMORY_METADATA,
    SITE_METADATA,
    INPUTS_METADATA,
    OUTPUT_METADATA,
}
# A job on NRP's progress, on its RayJob: the stage it is at and since when, and whether
# it has outputs to copy back.
STAGE_ANNOTATION = "purdue-af/ray-stage"
SINCE_ANNOTATION = "purdue-af/ray-since"
OUTPUT_ANNOTATION = "purdue-af/ray-output"
OUTPUT_FAILED = "Copying its outputs back failed: they stay on NRP until the job is deleted, and the AF's admins can fetch them."
STOPPED_BY_USER = "The job was stopped."
STOPPED_INPUTS = "Copying its inputs to NRP failed: is it a directory you can read?"
STOPPED_NOT_STARTED = "Its Ray cluster on NRP did not start in time."
STOPPED_IDLE = (
    "Its idlest GPU was {busy:.0f}% busy over the last {minutes} minutes, and NRP asks each GPU "
    "for {least:.0f}%: keep them busier, with more data loaders or larger batches, or run it at Purdue."
)
# The Geddes Jobs that copy a job on NRP's inputs there and its outputs back.
JOBS = f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs"
# A setting's name without its prefix is no header of Ray's either.
UNPREFIXED = {name.removeprefix(SETTING_PREFIX) for name in SETTINGS}
REMOVED_IDLE = "Your Ray cluster was removed after it went idle: run ray.shutdown(), then ray.init() again."
REMOVED_BY_USER = (
    "Your Ray cluster was stopped: run ray.shutdown(), then ray.init() again."
)
REMOVED_UNPROVISIONED = "Your Ray cluster was removed, as not all of its GPUs started in time: ask for fewer or smaller workers, or try again later."
STOPPED_UNPROVISIONED = "The job was stopped, as not all of its GPUs started in time: ask for fewer or smaller workers, or try again later."
JOB_STARTING = "Its Ray cluster is starting."
# A Ray that ignores RAY_AUTH_MODE would serve anyone who reaches it.
OPEN_HEAD = "The Ray in that environment does not enforce the cluster's token."
# singleuser.podNameTemplate in the Hub values
SESSION_POD = re.compile(r"purdue-af-(\d+)")
# custom-spawner.py names the accounts from outside Purdue <login>-cern and <login>-fnal
EXTERNAL_SUFFIXES = ("-cern", "-fnal")
# KubeRay's longest RayCluster name: the Services it names after one must fit in 63 characters.
MAX_CLUSTER_NAME = 53
DNS_LABEL = re.compile(r"[a-z]([-a-z0-9]*[a-z0-9])?")
# An account's cluster is ray-train-<name>, as cluster_name gives a Hub user of its name.
ACCOUNT_NAME_MAX = MAX_CLUSTER_NAME - len("ray-train-")
# GRPC_OPTIONS in ray/util/client/common.py: Ray Client's message sizes and keepalives.
GRPC_OPTIONS = [
    ("grpc.max_send_message_length", 2**31 - 1),
    ("grpc.max_receive_message_length", 2**31 - 1),
    ("grpc.keepalive_time_ms", 30_000),
    ("grpc.keepalive_timeout_ms", 600_000),
    ("grpc.keepalive_permit_without_calls", 1),
    ("grpc.http2.max_pings_without_data", 0),
    ("grpc.http2.min_ping_interval_without_data_ms", 29_950),
    ("grpc.http2.max_ping_strikes", 0),
]
# Metadata a relayed call does not carry on: the gateway's own, and what gRPC sets itself.
NOT_RELAYED = {"authorization", "user-agent"} | SETTINGS
# Headers a relayed HTTP call carries on neither way: the gateway's own, and its connections' framing.
NOT_PASSED_ON = {
    "authorization",
    "host",
    *SETTINGS,
    "connection",
    "keep-alive",
    "upgrade",
    "transfer-encoding",
    "content-length",
}
# A long log tail or upload is no failure; only a head that cannot be reached is.
RELAY_TIMEOUT = ClientTimeout(total=None, sock_connect=10)
# How long a refusal waits for the call's first request, which a Ray client sends at once.
REFUSAL_READ_S = 5.0
# How the Jobs API's client shows a refusal: 401 and 403 as authentication errors, the rest with their text.
HTTP_STATUS = {
    grpc.StatusCode.INVALID_ARGUMENT: 400,
    grpc.StatusCode.UNAUTHENTICATED: 401,
    grpc.StatusCode.PERMISSION_DENIED: 403,
    grpc.StatusCode.NOT_FOUND: 404,
    grpc.StatusCode.FAILED_PRECONDITION: 409,
    grpc.StatusCode.ABORTED: 409,
    grpc.StatusCode.RESOURCE_EXHAUSTED: 429,
    grpc.StatusCode.UNAVAILABLE: 503,
}


class Refused(Exception):
    """A call the gateway answers itself."""

    def __init__(self, code: grpc.StatusCode, text: str) -> None:
        super().__init__(text)
        self.code = code
        self.text = text


# What a Ray Client call hears when the gateway's own call to Kubernetes or the Hub fails.
NO_ANSWER = Refused(
    grpc.StatusCode.UNAVAILABLE,
    "Kubernetes or JupyterHub did not answer: try again in a minute.",
)


@dataclass(frozen=True)
class User:
    name: str
    account: str
    uid: int
    gid: int
    # Whether their session holds a GPU of its own.
    session_gpu: bool = False
    # Whether it is a workload account rather than a Hub user.
    workload: bool = False

    @property
    def cluster(self) -> str:
        return cluster_name(self.name)

    @property
    def owner(self) -> str:
        """The workload account their cluster is of, or "" for a Hub user's."""
        return self.name if self.workload else ""

    @property
    def holder(self) -> str:
        """Who holds their clusters and jobs, as holder() reads it off one."""
        return f"{self.owner}/{self.cluster}"


@dataclass(frozen=True)
class Account:
    """A workload account, as its declaration states it."""

    name: str
    uid: int
    gid: int
    token_sha256: str


def session_gpu_refusal(what: str) -> Refused:
    return Refused(
        grpc.StatusCode.FAILED_PRECONDITION,
        f"Your session holds a GPU, and {what} are for sessions without one: train on your session's GPU, or start a session without a GPU.",
    )


def duplicate_refusal(submission: str) -> Refused:
    return Refused(
        grpc.StatusCode.FAILED_PRECONDITION,
        f"You have a job {submission} already: submit it under another ID, or without one.",
    )


class AccountRefused(Exception):
    """A declaration that breaks a rule, which the exception names."""


@dataclass(frozen=True)
class Shape:
    """What a user's cluster runs: an environment, the most workers it has, the
    memory of the smallest GPU it may hold, in GB, the CPU cores, the memory,
    in GB, and the GPUs of each worker, and the fewest workers it starts with."""

    env: str
    workers: str
    memory: str
    cpus: str
    ram: str
    per_worker: str
    least: str
    site: str = "purdue"

    @property
    def flavors(self) -> list[Flavor]:
        return [
            f
            for f in FLAVORS
            if f.memory >= float(self.memory) and f.per_worker >= int(self.per_worker)
        ]


# Per node, its amount of each resource, as kube-state-metrics names them.
NodeAmounts = dict[str, dict[str, float]]


@dataclass(frozen=True)
class NodeRoom:
    """What the nodes allocate, and what the pods request that a worker cannot evict."""

    allocatable: NodeAmounts
    # By pods a guaranteed worker cannot evict.
    kept: NodeAmounts
    # By pods a preemptible worker cannot: the other preemptible workers too.
    kept_or_preemptible: NodeAmounts

    def workers(self, flavor: Flavor, shape: Shape, used: NodeAmounts) -> int:
        """How many workers of `shape` on GPUs of `flavor` fit beside `used`, each on one node."""
        needs = {
            GPU_METRICS[flavor.resource]: int(shape.per_worker),
            "cpu": int(shape.cpus),
            "memory": int(shape.ram) * 2**30,
        }
        return sum(
            max(
                min(
                    int((room.get(r, 0) - used.get(node, {}).get(r, 0)) // amount)
                    for r, amount in needs.items()
                ),
                0,
            )
            for node, room in self.allocatable.items()
        )

    def free_gpus(self, shape: Shape) -> dict[str, tuple[int, int]]:
        """Of each GPU resource `shape` allows, the GPUs that workers of its size
        can take, and those a guaranteed one could take besides by evicting
        preemptible workers."""
        each = int(shape.per_worker)
        free = {}
        for flavor in shape.flavors:
            now = self.workers(flavor, shape, self.kept_or_preemptible)
            evicting = self.workers(flavor, shape, self.kept)
            free[flavor.resource] = (now * each, max(evicting - now, 0) * each)
        return free


@dataclass(frozen=True)
class Waiting:
    """A RayJob whose head is up and waits for its job: what a submission's package
    uploads reach, and then the submission itself."""

    name: str
    head: str
    shape: Shape
    since: float


def cluster_name(username: str) -> str:
    """ray-train-<username>, or for a username that cannot be part of a
    Kubernetes name, what can stay of it and a hash that keeps it apart."""
    name = f"ray-train-{username}"
    if len(name) <= MAX_CLUSTER_NAME and DNS_LABEL.fullmatch(name):
        return name
    stem = re.sub(r"[^a-z0-9]+", "-", username.lower()).strip("-")
    suffix = "---" + hashlib.sha256(username.encode()).hexdigest()[:8]
    return f"ray-train-{stem}"[: MAX_CLUSTER_NAME - len(suffix)] + suffix


def checked_account(declared: Any) -> Account:
    """The account a declaration states, if it keeps the rules."""
    if not isinstance(declared, dict) or set(declared) != {
        "name",
        "uid",
        "gid",
        "tokenSha256",
    }:
        raise AccountRefused("keys")
    name = declared["name"]
    if (
        not isinstance(name, str)
        or len(name) > ACCOUNT_NAME_MAX
        or not ACCOUNT_NAME.fullmatch(name)
    ):
        raise AccountRefused("name")
    if (
        name in RESERVED_NAMES
        or name.startswith(RESERVED_PREFIXES)
        or name.endswith(EXTERNAL_SUFFIXES)
    ):
        raise AccountRefused("reserved-name")
    for key in ("uid", "gid"):
        if type(declared[key]) is not int or declared[key] not in ACCOUNT_IDS:
            raise AccountRefused(key)
    token_sha256 = declared["tokenSha256"]
    if not isinstance(token_sha256, str) or not TOKEN_SHA256.fullmatch(token_sha256):
        raise AccountRefused("token-hash")
    return Account(name, declared["uid"], declared["gid"], token_sha256)


def read_accounts(paths: list[Path]) -> dict[str, Account]:
    """The valid declarations among `paths`, by name; the others are logged and left out."""
    found: list[Account] = []
    for path in paths:
        try:
            found.append(checked_account(yaml.safe_load(path.read_text())))
        except AccountRefused as refused:
            log.warning("workload account %s refused: reason=%s", path.name, refused)
        except Exception:
            log.warning("workload account %s refused: reason=unreadable", path.name)
    names = collections.Counter(a.name for a in found)
    hashes = collections.Counter(a.token_sha256 for a in found)
    valid: dict[str, Account] = {}
    for account in found:
        if names[account.name] > 1 or hashes[account.token_sha256] > 1:
            log.warning("workload account %s refused: reason=duplicate", account.name)
        else:
            valid[account.name] = account
    return valid


_accounts: tuple[list[tuple[Path, int, int, int]] | None, dict[str, Account]] = (
    None,
    {},
)


def accounts() -> dict[str, Account]:
    """The valid workload accounts by name, read again when a declaration changes; none without ACCOUNTS_DIR."""
    global _accounts
    stamp = []
    try:
        paths = sorted(ACCOUNTS_DIR.glob("*.yaml"))
    except OSError:
        paths = []
    for path in paths:
        try:
            found = path.stat()
        except OSError:
            continue
        stamp.append((path, found.st_ino, found.st_mtime_ns, found.st_size))
    if stamp != _accounts[0]:
        _accounts = (stamp, read_accounts([entry[0] for entry in stamp]))
    return _accounts[1]


def token_account(token: str) -> Account | None:
    """The workload account whose token this is, or None."""
    # A header that is no UTF-8 reaches here with its bytes as surrogates.
    digest = hashlib.sha256(token.encode("utf-8", "surrogateescape")).hexdigest()
    owner = None
    for account in accounts().values():
        if hmac.compare_digest(digest, account.token_sha256):
            owner = account
    return owner


def refuse_account_name(name: str) -> None:
    """Refuses a Hub user whose cluster would be a workload account's."""
    if cluster_name(name) in {cluster_name(a) for a in accounts()}:
        log.warning("Hub user refused: reason=account-name account=%s", name)
        raise Refused(
            grpc.StatusCode.PERMISSION_DENIED,
            f"{name} is the name of a workload account: no Ray cluster runs for a Hub user of it.",
        )


def bearer_token(header: str) -> str | None:
    """The header's token; none in one that is not printable ASCII, as Hub and account tokens are."""
    scheme, _, token = header.partition(" ")
    token = token.strip()
    if scheme.lower() not in ("bearer", "token") or not token:
        return None
    return token if token.isascii() and token.isprintable() else None


def session_pod(user_model: dict[str, Any]) -> re.Match[str] | None:
    """The pod name of the user's running session, and the AF id in it."""
    server = (user_model.get("servers") or {}).get("") or {}
    pod_name = (server.get("state") or {}).get("pod_name", "")
    return SESSION_POD.fullmatch(pod_name)


def session_gpus_query(pod: str) -> str:
    """The GPUs a session pod asks for, of every kind a session may hold."""
    resources = "|".join(GPU_METRICS.values())
    return (
        "sum by (resource) (kube_pod_container_resource_requests"
        f'{{namespace="{NAMESPACE}",pod="{pod}",resource=~"{resources}"}})'
    )


def pooled_account(af_id: int) -> str:
    """The account a session from outside Purdue runs as (set-user-info.py)."""
    if af_id > 399:
        raise Refused(
            grpc.StatusCode.PERMISSION_DENIED,
            f"There is no pooled account for AF user {af_id}.",
        )
    return f"paf{af_id:04d}"


def ldap_ids(account: str) -> tuple[int, int]:
    """UID/GID of an account, read by its DN as set-user-info.py does."""
    from ldap3 import BASE, Connection, Server
    from ldap3.core.exceptions import LDAPException

    conn = Connection(
        Server(
            host=LDAP_HOST,
            use_ssl=True,
            get_info="ALL",
            connect_timeout=LDAP_TIMEOUT_S,
        ),
        version=3,
        authentication="ANONYMOUS",
        receive_timeout=LDAP_TIMEOUT_S,
    )
    try:
        try:
            conn.start_tls()
            conn.search(
                search_base=f"uid={account},{LDAP_BASE}",
                search_filter="(objectClass=*)",
                search_scope=BASE,
                attributes=["uidNumber", "gidNumber"],
            )
            entries = json.loads(conn.response_to_json())["entries"]
        finally:
            conn.unbind()
    except (LDAPException, OSError) as e:
        log.warning("LDAP lookup failed: reason=%s", type(e).__name__)
        raise Refused(
            grpc.StatusCode.UNAVAILABLE,
            "The LDAP directory did not answer: try again in a minute.",
        ) from e
    if not entries:
        raise Refused(
            grpc.StatusCode.PERMISSION_DENIED, f"There is no LDAP account {account}."
        )
    found = entries[0]["attributes"]
    return int(found["uidNumber"]), int(found["gidNumber"])


def cluster_token(key: str, cluster: str) -> str:
    """Derived rather than stored, so the gateway never reads a Secret."""
    return hmac.new(key.encode(), cluster.encode(), hashlib.sha256).hexdigest()


def head_url(cluster: str) -> str:
    return f"http://{cluster}-head-svc.{NAMESPACE}.svc.cluster.local:{DASHBOARD_PORT}"


def client_address(cluster: str) -> str:
    return f"{cluster}-head-svc.{NAMESPACE}.svc.cluster.local:{CLIENT_PORT}"


def passed_on(headers: Mapping[str, str]) -> list[tuple[str, str]]:
    """What a relayed HTTP call or answer carries on of its headers."""
    return [
        (key, value)
        for key, value in headers.items()
        if key.lower() not in NOT_PASSED_ON
        and not key.lower().startswith("sec-websocket-")
    ]


def submits(request: web.Request) -> bool:
    """Whether an HTTP call submits a job, or checks for or uploads a package it takes along."""
    return request.path.startswith("/api/packages/") or (
        request.method == "POST" and request.path == "/api/jobs/"
    )


def build_cluster(
    template: dict[str, Any],
    user: User,
    shape: Shape,
    mix: dict[str, int],
    guaranteed: bool = True,
) -> dict[str, Any]:
    """The user's cluster, with `mix` workers of each GPU resource; its first
    worker is guaranteed if `guaranteed`, and every other one preemptible."""
    cluster = copy.deepcopy(template)
    metadata = cluster["metadata"]
    metadata["name"] = user.cluster
    metadata.setdefault("labels", {})["app.kubernetes.io/managed-by"] = MANAGED_BY
    metadata.setdefault("annotations", {}).update(
        {key: getattr(shape, field) for field, key in SHAPE_ANNOTATIONS.items()}
    )
    spec = cluster["spec"]
    spec["authOptions"]["secretName"] = user.cluster
    (group,) = spec["workerGroupSpecs"]
    for container in group["template"]["spec"]["containers"]:
        for amounts in container["resources"].values():
            amounts.update(cpu=shape.cpus, memory=f"{shape.ram}Gi")
    for template in (spec["headGroupSpec"]["template"], group["template"]):
        pod = template["spec"]
        pod.setdefault("securityContext", {}).update(
            {"runAsUser": user.uid, "runAsGroup": user.gid}
        )
        for container in pod["containers"]:
            variables = container.setdefault("env", [])
            # `ray start`, and with it every Ray process, then come from the environment.
            for variable in variables:
                if variable["name"] == "PATH":
                    variable["value"] = f"{shape.env}/bin:{variable['value']}"
            variables.append({"name": "CONDA_PREFIX", "value": shape.env})
            variables.append({"name": "USER", "value": user.account})
            variables.append({"name": MOST_VARIABLE, "value": shape.workers})
    spec["workerGroupSpecs"] = []
    kept = int(guaranteed)
    for flavor in FLAVORS:
        workers = mix.get(flavor.resource, 0)
        for replicas, preemptible in (
            (min(kept, workers), False),
            (workers - kept, True),
        ):
            if replicas > 0:
                spec["workerGroupSpecs"].append(
                    worker_group(
                        group, flavor, int(shape.per_worker), replicas, preemptible
                    )
                )
        kept = max(kept - workers, 0)
    return cluster


def worker_group(
    template: dict[str, Any],
    flavor: Flavor,
    per_worker: int,
    replicas: int,
    preemptible: bool,
) -> dict[str, Any]:
    """The template's worker group, as `replicas` workers with `per_worker` GPUs of `flavor` each."""
    group = copy.deepcopy(template)
    group["groupName"] = flavor.group + ("-preemptible" if preemptible else "")
    group.update(replicas=replicas, minReplicas=replicas, maxReplicas=replicas)
    pod = group["template"]["spec"]
    if preemptible:
        pod["priorityClassName"] = PREEMPTIBLE_PRIORITY_CLASS
    if GPU_RUNTIME_CLASS:
        pod["runtimeClassName"] = GPU_RUNTIME_CLASS
    for container in pod["containers"]:
        for amounts in container["resources"].values():
            for other in FLAVORS:
                amounts.pop(other.resource, None)
            amounts[flavor.resource] = per_worker
    return group


def token_secret(name: str, kind: str, owner_uid: str, token: str) -> dict[str, Any]:
    """KubeRay reads the cluster's token from it; it goes with the RayCluster or RayJob `name`."""
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": name,
            "labels": {"app.kubernetes.io/managed-by": MANAGED_BY},
            "ownerReferences": [
                {
                    "apiVersion": "ray.io/v1",
                    "kind": kind,
                    "name": name,
                    "uid": owner_uid,
                }
            ],
        },
        "stringData": {"auth_token": token},
    }


def new_submission() -> str:
    """A submission ID as Ray makes one."""
    return "raysubmit_" + "".join(
        secrets.choice(SUBMISSION_ALPHABET) for _ in range(16)
    )


def job_name(user: User, key: str) -> str:
    """A RayJob of the user's, made before its job is known: short enough for the cluster KubeRay names after it."""
    digest = hashlib.sha256(f"{user.owner}/{user.cluster}/{key}".encode()).hexdigest()
    return f"ray-job-{digest[:16]}"


def build_job(
    template: dict[str, Any],
    user: User,
    shape: Shape,
    mix: dict[str, int],
    name: str,
    guaranteed: bool = True,
) -> dict[str, Any]:
    """A RayJob whose cluster is the one build_cluster makes, which waits until
    the gateway sets the jobId of the job it submits, and whose head, with that
    job's logs, goes the idle timeout after the job ends."""
    cluster = build_cluster(template, user, shape, mix, guaranteed)
    cluster["spec"]["authOptions"]["secretName"] = name
    metadata = cluster["metadata"]
    return {
        "apiVersion": "ray.io/v1",
        "kind": "RayJob",
        "metadata": {
            "name": name,
            # KubeRay gives them to the cluster too, which admission then counts.
            "labels": {**metadata["labels"], OWNER_LABEL: user.cluster},
            "annotations": metadata["annotations"],
        },
        "spec": {
            "submissionMode": "InteractiveMode",
            "shutdownAfterJobFinishes": True,
            "ttlSecondsAfterFinished": int(IDLE_TIMEOUT_S),
            "rayClusterSpec": cluster["spec"],
        },
    }


def epoch_ms(stamp: str | None) -> int | None:
    return int(datetime.fromisoformat(stamp).timestamp() * 1000) if stamp else None


def job_ended(job: dict[str, Any]) -> bool:
    return (job.get("status") or {}).get("jobStatus") in (
        "SUCCEEDED",
        "FAILED",
        "STOPPED",
    )


def owns(user: User, job: dict[str, Any]) -> bool:
    """Whether the job is the user's: of their cluster's name, and running as they do, person or account."""
    labels = job["metadata"].get("labels") or {}
    cluster = {"spec": job["spec"]["rayClusterSpec"]}
    return (
        labels.get(OWNER_LABEL) == user.cluster and cluster_owner(cluster) == user.owner
    )


def job_details(job: dict[str, Any]) -> dict[str, Any]:
    """The job as the Jobs API reports one, from its RayJob: what is left once its cluster is gone."""
    status = job.get("status") or {}
    ran = status.get("rayJobInfo") or {}
    annotations = job["metadata"].get("annotations") or {}
    stopped = annotations.get(STOPPED_ANNOTATION)
    state = "STOPPED" if stopped else status.get("jobStatus") or "PENDING"
    message = stopped or status.get("message") or JOB_STARTING
    stage = annotations.get(STAGE_ANNOTATION)
    if stage == "inputs":
        state, message = "PENDING", "Copying its inputs to NRP."
    elif stage == "outputs" or (
        # Ended, and the reaper not yet at it.
        stage == "running"
        and job_ended(job)
        and annotations.get(OUTPUT_ANNOTATION) == "true"
    ):
        # Not ended for its client before what it wrote is back.
        state, message = "RUNNING", f"The job is {state}: copying its outputs back."
    elif stage == "done" and annotations.get(OUTPUT_ANNOTATION) == OUTPUT_FAILED:
        message = f"{message} {OUTPUT_FAILED}"
    return {
        "type": "SUBMISSION",
        "job_id": None,
        "submission_id": job["spec"]["jobId"],
        "driver_info": None,
        "status": state,
        "entrypoint": annotations.get(ENTRYPOINT_ANNOTATION, ""),
        "message": message,
        "error_type": None,
        "start_time": epoch_ms(ran.get("startTime") or status.get("startTime")),
        "end_time": epoch_ms(ran.get("endTime") or status.get("endTime")),
        "metadata": {},
        "runtime_env": {},
        "driver_agent_http_address": None,
        "driver_node_id": None,
        "driver_exit_code": None,
    }


def live(cluster: dict[str, Any] | None) -> TypeGuard[dict[str, Any]]:
    """Whether the cluster exists and is not being deleted."""
    return cluster is not None and not cluster["metadata"].get("deletionTimestamp")


def head_ready(cluster: dict[str, Any]) -> bool:
    conditions = (cluster.get("status") or {}).get("conditions") or []
    return any(
        c.get("type") == "HeadPodReady" and c.get("status") == "True"
        for c in conditions
    )


def unprovisioned(cluster: dict[str, Any], now: float) -> bool:
    """Whether the cluster still waits for its first full set of pods, past the time it has for it."""
    metadata = cluster["metadata"]
    conditions = (cluster.get("status") or {}).get("conditions") or []
    if metadata.get("deletionTimestamp") or not any(
        c.get("type") == "RayClusterProvisioned" and c.get("status") == "False"
        for c in conditions
    ):
        return False
    created = datetime.fromisoformat(metadata["creationTimestamp"])
    return now - created.timestamp() >= PROVISION_TIMEOUT_S


def held_gpus(cluster: dict[str, Any]) -> dict[str, int]:
    """The GPUs the cluster's workers have of each resource."""
    held: dict[str, int] = {}
    for group in cluster["spec"].get("workerGroupSpecs") or []:
        for container in group["template"]["spec"]["containers"]:
            limits = (container.get("resources") or {}).get("limits") or {}
            for flavor in FLAVORS:
                if flavor.resource in limits:
                    held[flavor.resource] = held.get(flavor.resource, 0) + int(
                        group.get("replicas", 0)
                    ) * int(limits[flavor.resource])
    return held


def holds_guaranteed(cluster: dict[str, Any]) -> bool:
    """Whether a worker of the cluster is not preemptible."""
    return any(
        int(group.get("replicas", 0)) > 0
        and group["template"]["spec"].get("priorityClassName")
        != PREEMPTIBLE_PRIORITY_CLASS
        for group in cluster["spec"].get("workerGroupSpecs") or []
    )


def holder(cluster: dict[str, Any]) -> str:
    """Whose a cluster is, as User.holder states it: a RayJob's carries its owner's label, a user's own cluster its name."""
    labels = cluster["metadata"].get("labels") or {}
    return f"{cluster_owner(cluster)}/{labels.get(OWNER_LABEL, cluster['metadata']['name'])}"


def load_template() -> dict[str, Any]:
    # Through JSON, which drops YAML's aliases: an edit of one pod stays out of the other.
    template: dict[str, Any] = json.loads(
        json.dumps(yaml.safe_load(TEMPLATE.read_text()))
    )
    return template


def nrp_template() -> dict[str, Any]:
    template: dict[str, Any] = yaml.safe_load(NRP_TEMPLATE.read_text())
    return template


def nrp_worker() -> Worker:
    """Read at each use, as raycluster.yaml is: a new template ends no connection."""
    return worker_of(nrp_template())


def cluster_template(user: User) -> dict[str, Any]:
    """The template of the user's cluster: a workload account's keeps
    ACCOUNT_KEPT_VOLUMES of its volumes and mounts its own at /<name>."""
    template = load_template()
    if not user.workload:
        return template
    volume = {"name": user.name, "persistentVolumeClaim": {"claimName": user.name}}
    mount = {"name": user.name, "mountPath": f"/{user.name}"}
    spec = template["spec"]
    for pod in (
        spec["headGroupSpec"]["template"],
        *(group["template"] for group in spec["workerGroupSpecs"]),
    ):
        pod["metadata"]["labels"][PART_OF] = user.name
        pod["spec"]["volumes"] = [
            v for v in pod["spec"]["volumes"] if v["name"] in ACCOUNT_KEPT_VOLUMES
        ] + [volume]
        for container in pod["spec"]["containers"]:
            container["volumeMounts"] = [
                m
                for m in container["volumeMounts"]
                if m["name"] in ACCOUNT_KEPT_VOLUMES
            ] + [mount]
    return template


def env_roots(template: dict[str, Any]) -> list[str]:
    """Where an environment may live: the storage a cluster mounts."""
    pod = template["spec"]["headGroupSpec"]["template"]["spec"]
    scratch = {v["name"] for v in pod["volumes"] if "emptyDir" in v}
    (container,) = pod["containers"]
    return [
        m["mountPath"] for m in container["volumeMounts"] if m["name"] not in scratch
    ]


def requested_env(value: str, template: dict[str, Any]) -> str:
    """The environment a call asks for, or the global one."""
    if not value:
        return DEFAULT_ENV
    return mounted_env(value, template)


def mounted_env(value: str, template: dict[str, Any]) -> str:
    """The environment at `value`, on storage the template's cluster mounts."""
    path = posixpath.normpath(value)
    roots = env_roots(template)
    if not value.startswith("/") or not any(
        path == root or path.startswith(root.rstrip("/") + "/") for root in roots
    ):
        raise Refused(
            grpc.StatusCode.INVALID_ARGUMENT,
            f"{value} is not on storage your Ray cluster mounts: {', '.join(roots)}.",
        )
    return path


def worker_size(template: dict[str, Any]) -> tuple[str, str]:
    """The CPU cores and the memory, in GB, of the template's worker."""
    (group,) = template["spec"]["workerGroupSpecs"]
    (container,) = group["template"]["spec"]["containers"]
    limits = container["resources"]["limits"]
    return str(limits["cpu"]), str(limits["memory"]).removesuffix("Gi")


def whole(value: str, least: int = 1, most: int | None = None) -> bool:
    """Whether `value` is a whole number in bounds, written plainly: a Shape compares it as text."""
    # Nine digits at most: int() refuses thousands.
    return (
        re.fullmatch(r"[1-9][0-9]{0,8}", value) is not None
        and int(value) >= least
        and (most is None or int(value) <= most)
    )


def requested_size(name: str, value: str, default: str, least: int, most: int) -> str:
    """What a call asks each worker to have of CPU cores or memory, or the template's."""
    if not value:
        return default
    if whole(value, least, most):
        return value
    raise Refused(
        grpc.StatusCode.INVALID_ARGUMENT,
        f"{name} is a whole number from {least} to {most}.",
    )


def gpu_memory(value: str) -> float:
    """The GPU memory a call asks of each worker, in GB: 0 for any GPU."""
    try:
        wanted = float(value or 0)
    except ValueError:
        wanted = -1
    if not 0 <= wanted < float("inf"):
        raise Refused(
            grpc.StatusCode.INVALID_ARGUMENT,
            f"{MEMORY_METADATA} is a number of GB.",
        )
    return wanted


def requested_memory(value: str) -> str:
    """The GPU memory a call asks of each worker, as that of the smallest GPU that has it."""
    wanted = gpu_memory(value)
    enough = [f.memory for f in FLAVORS if f.memory >= wanted]
    if not enough:
        raise Refused(
            grpc.StatusCode.INVALID_ARGUMENT,
            f"No GPU of a Ray cluster has {wanted:g} GB: the largest has {max(f.memory for f in FLAVORS):g} GB.",
        )
    return f"{min(enough):g}"


def requested_per_worker(value: str, memory: str) -> str:
    """The GPUs a call asks each worker to have, one by default."""
    if not value:
        return "1"
    most = max(f.per_worker for f in FLAVORS if f.memory >= float(memory))
    if whole(value, most=most):
        return value
    raise Refused(
        grpc.StatusCode.INVALID_ARGUMENT,
        f"{PER_WORKER_METADATA} is a number of GPUs from 1 to {most}.",
    )


def requested_workers(
    exactly: str, at_most: str, most: int | None = None
) -> tuple[str, str]:
    """The most workers a call asks for and the fewest its cluster starts with:
    all of `exactly`, or one of up to `at_most`; one worker by default. On NRP
    there is no `most`: start_nrp_job holds a job to what NRP's nodes hold empty."""
    if exactly and at_most:
        raise Refused(
            grpc.StatusCode.INVALID_ARGUMENT,
            f"{WORKERS_METADATA} asks for a number of workers and {MOST_METADATA} for up to as many: set one of them.",
        )
    value = exactly or at_most
    if not value:
        return "1", "1"
    if whole(value, most=most):
        return value, exactly or "1"
    name = WORKERS_METADATA if exactly else MOST_METADATA
    raise Refused(
        grpc.StatusCode.INVALID_ARGUMENT,
        f"{name} is a whole number of workers, 1 or more, on NRP."
        if most is None
        else f"{name} is a number of workers from 1 to {most}.",
    )


def data_paths(user: User, headers: Mapping[str, str]) -> dict[str, str]:
    """The directories of AF storage a job reads and writes, by `inputs` and `output`."""
    roots = env_roots(cluster_template(user))
    out = {}
    for key, name in (("inputs", INPUTS_METADATA), ("output", OUTPUT_METADATA)):
        value = headers.get(name, "")
        if not value:
            continue
        path = posixpath.normpath(value)
        if not value.startswith("/") or not any(
            path.startswith(root.rstrip("/") + "/") for root in roots
        ):
            raise Refused(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"{name}: {value} is not on storage your jobs mount: {', '.join(roots)}.",
            )
        if key == "output" and posixpath.dirname(path) in {
            r.rstrip("/") for r in roots
        }:
            raise Refused(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"{name}: {value} would be made at the top of {posixpath.dirname(path)}, which is shared: name a directory inside your own, such as one under /work/users.",
            )
        out[key] = path
    return out


def stage_job(
    template: dict[str, Any],
    user: User,
    name: str,
    direction: str,
    source: str,
    target: str,
) -> dict[str, Any]:
    """A Job that copies a job on NRP's inputs there (`in`), or its outputs back (`out`):
    stage.py, run as the user, with their cluster's storage and the Ray image's Python."""
    pod = copy.deepcopy(template["spec"]["headGroupSpec"]["template"])
    spec = pod["spec"]
    spec["restartPolicy"] = "Never"
    spec.setdefault("securityContext", {}).update(
        {"runAsUser": user.uid, "runAsGroup": user.gid}
    )
    (head,) = spec["containers"]
    spec["containers"] = [
        {
            "name": "stage",
            "image": head["image"],
            "command": ["python", "/stage/stage.py", direction, source, target],
            "envFrom": [{"secretRef": {"name": "nrp-s3"}}],
            "resources": {
                "requests": {"cpu": "1", "memory": "2Gi"},
                "limits": {"cpu": "2", "memory": "4Gi"},
            },
            "volumeMounts": [
                *head.get("volumeMounts", []),
                {"name": "stage", "mountPath": "/stage", "readOnly": True},
            ],
        }
    ]
    spec["volumes"] = [
        *spec.get("volumes", []),
        {
            "name": "stage",
            "configMap": {
                "name": "ray-train-gateway",
                "items": [{"key": "stage.py", "path": "stage.py"}],
            },
        },
    ]
    pod["metadata"] = {"labels": {"app": "ray-train-stage"}}
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": f"{name}-{direction}",
            "labels": {
                "app.kubernetes.io/managed-by": MANAGED_BY,
                OWNER_LABEL: user.cluster,
            },
        },
        # The copy back waits until the job ends.
        "spec": {"suspend": direction == "out", "backoffLimit": 1, "template": pod},
    }


def stamp(when: float) -> str:
    return datetime.fromtimestamp(when, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


async def submitted_json(request: web.Request) -> dict[str, Any]:
    try:
        submitted = json.loads(await request.read())
    except ValueError:
        submitted = None
    if not isinstance(submitted, dict):
        raise Refused(
            grpc.StatusCode.INVALID_ARGUMENT, "A job submission is a JSON object."
        )
    return submitted


def cluster_shape(cluster: dict[str, Any]) -> Shape:
    annotations = cluster["metadata"].get("annotations") or {}
    return Shape(
        **{
            field: str(annotations.get(key, ""))
            for field, key in SHAPE_ANNOTATIONS.items()
        }
    )


def cluster_owner(cluster: dict[str, Any]) -> str:
    """Whose a cluster is, as User.owner states it."""
    head = cluster["spec"]["headGroupSpec"]["template"]
    return str(((head.get("metadata") or {}).get("labels") or {}).get(PART_OF, ""))


def refuse_others(cluster: dict[str, Any], user: User) -> None:
    """Refuses the user a cluster of their cluster's name that is someone else's."""
    if cluster_owner(cluster) != user.owner:
        log.warning("%s refused: reason=owner", user.cluster)
        raise Refused(
            grpc.StatusCode.PERMISSION_DENIED,
            f"{user.cluster} is someone else's Ray cluster.",
        )


def runs(cluster: dict[str, Any], shape: Shape) -> bool:
    """Whether the cluster stays up and is of `shape`."""
    return live(cluster) and cluster_shape(cluster) == shape


@dataclass(frozen=True)
class NrpUsage:
    """What a job on NRP holds: its owner's name ("" if no known name has its key),
    its GPUs by the phase of the pods that hold them, and how busy they are, 0 to 1."""

    cluster: str
    user: str
    gpus: dict[str, int]
    utilization: float | None


def nrp_usage_queries(namespace: str) -> tuple[str, str]:
    """The GPUs of each pod of our jobs on NRP by its phase, and each GPU's utilization, as NRP's Prometheus has them."""
    pods = f'namespace="{namespace}", pod=~"ray-job-.+"'
    held = (
        f'sum by (pod, phase) (kube_pod_container_resource_requests{{{pods}, resource="nvidia_com_gpu"}}'
        f' * on(pod) group_left(phase) (kube_pod_status_phase{{{pods}, phase=~"Pending|Running"}} == 1))'
    )
    return held, f"DCGM_FI_DEV_GPU_UTIL{{{pods}}}"


def nrp_usage(
    jobs: list[dict[str, Any]],
    held: list[dict[str, Any]],
    busy: list[dict[str, Any]],
    owners: Mapping[str, str],
) -> list[NrpUsage]:
    """The usage of each job whose pods hold GPUs, from the samples of nrp_usage_queries."""
    found = []
    for job in jobs:
        cluster = (job.get("status") or {}).get("rayClusterName")
        if not cluster:
            continue
        gpus: dict[str, int] = collections.Counter()
        for sample in held:
            if sample["metric"].get("pod", "").startswith(f"{cluster}-"):
                gpus[sample["metric"]["phase"]] += round(float(sample["value"][1]))
        percents = [
            float(s["value"][1])
            for s in busy
            if s["metric"].get("pod", "").startswith(f"{cluster}-")
        ]
        if not any(gpus.values()) and not percents:
            continue
        key = (job["metadata"].get("labels") or {}).get(OWNER_LABEL, "")
        found.append(
            NrpUsage(
                cluster,
                owners.get(key, ""),
                dict(gpus),
                sum(percents) / len(percents) / 100 if percents else None,
            )
        )
    return found


def label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def nrp_usage_lines(usage: list[NrpUsage]) -> list[str]:
    """The jobs on NRP in Prometheus's text format."""
    lines = [
        "# HELP ray_train_nrp_job_gpus The GPUs a job on NRP holds, by the phase of the pods that hold them.",
        "# TYPE ray_train_nrp_job_gpus gauge",
    ]
    for job in usage:
        labels = (
            f'ray_cluster="{label_value(job.cluster)}",user="{label_value(job.user)}"'
        )
        lines += [
            f'ray_train_nrp_job_gpus{{{labels},phase="{phase}"}} {count}'
            for phase, count in sorted(job.gpus.items())
        ]
    lines += [
        "# HELP ray_train_nrp_job_gpu_utilization How busy the GPUs of a job on NRP are, on average, 0 to 1.",
        "# TYPE ray_train_nrp_job_gpu_utilization gauge",
    ]
    for job in usage:
        if job.utilization is not None:
            labels = f'ray_cluster="{label_value(job.cluster)}",user="{label_value(job.user)}"'
            lines.append(
                f"ray_train_nrp_job_gpu_utilization{{{labels}}} {job.utilization:g}"
            )
    return lines


class Gateway:
    def __init__(
        self,
        http: ClientSession,
        kube: ClientSession,
        token_file: Path,
        nrp: nrp_jobs.NrpApi | None = None,
        bucket: nrp_jobs.Bucket | None = None,
    ) -> None:
        self.http = http
        # Without either, no job runs on NRP.
        self.nrp = nrp
        self.bucket = bucket
        self.kube_http = kube
        self.token_file = token_file
        self.last_used: dict[str, float] = {}
        # Whose each cluster was last found to be, and in what shape, so that a call skips the checks.
        self.started: dict[str, tuple[str, Shape]] = {}
        self.channels: dict[str, grpc.aio.Channel] = {}
        # cluster -> the Ray Client ids it serves; client id -> until when its cluster is known removed, and why
        self.clients: dict[str, set[str]] = {}
        self.gone: dict[str, tuple[float, str]] = {}
        # cluster -> why it was removed before it ever ran, until the user's next one
        self.never_started: dict[str, str] = {}
        # cluster -> the GPUs it was admitted with, and until when they count as taken
        # cluster -> its GPUs, until when, and the holder whose guaranteed worker it has, or ""
        self.grants: dict[str, tuple[dict[str, int], float, str]] = {}
        self.admitting = asyncio.Lock()
        self._users: dict[str, tuple[float, User]] = {}
        # user's cluster -> their job that waits for its submission, and the lock that makes one at a time
        self.waiting: dict[str, Waiting] = {}
        self.submitting: dict[str, asyncio.Lock] = collections.defaultdict(asyncio.Lock)
        # user's cluster -> the RayJob on NRP whose code their submission uploads, and since when
        self.nrp_waiting: dict[str, tuple[str, float]] = {}
        # Jobs on NRP whose code is deleted, until their records are
        self.nrp_cleaned: set[str] = set()
        # owner key of a job on NRP -> its owner's name, and when the Hub was last asked for names
        self.nrp_owners: dict[str, str] = {}
        self.nrp_owners_asked = float("-inf")
        # What the jobs on NRP held at the reaper's last pass; None if NRP did not say.
        self.nrp_held: list[NrpUsage] | None = None

    @property
    def service_token(self) -> str:
        """Reads session pod names, and keys the cluster tokens; empty until the Hub makes it."""
        try:
            return self.token_file.read_text().strip()
        except FileNotFoundError:
            return ""

    def cluster_auth(self, cluster: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {cluster_token(self.service_token, cluster)}"}

    async def relay(
        self,
        method: str,
        requests: AsyncIterator[bytes],
        context: grpc.aio.ServicerContext[bytes, bytes],
    ) -> AsyncIterator[bytes]:
        metadata = tuple(context.invocation_metadata() or ())
        values = {key: str(value) for key, value in metadata}
        client = values.get("client_id", "")
        try:
            user, shape = await self.caller(values)
            now = time.monotonic()
            self.gone = {c: gone for c, gone in self.gone.items() if gone[0] > now}
            # Ray Client reconnecting: its session went with the cluster.
            if client in self.gone:
                raise Refused(grpc.StatusCode.NOT_FOUND, self.gone[client][1])
            cluster = await self.cluster_for(user, shape)
        except (Refused, ClientError, asyncio.TimeoutError) as e:
            refusal = e if isinstance(e, Refused) else NO_ANSWER
            # Refusing ahead of the request races the client's write of it, which grpc reports as INTERNAL.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(anext(requests, None), REFUSAL_READ_S)
            await context.abort(refusal.code, refusal.text)
        self.clients.setdefault(cluster, set()).add(client)
        self.gone.pop(client, None)
        forwarded = [(k, v) for k, v in metadata if k not in NOT_RELAYED]
        forwarded.append(("authorization", self.cluster_auth(cluster)["Authorization"]))
        relayed: grpc.aio.StreamStreamMultiCallable[bytes, bytes] = self.channel(
            cluster
        ).stream_stream(method)
        call = relayed(self.tracked(cluster, requests), metadata=forwarded)
        try:
            async for response in call:
                yield response
        except grpc.aio.AioRpcError as e:
            if e.code() == grpc.StatusCode.UNAVAILABLE:
                self.started.pop(cluster, None)
            await context.abort(e.code(), e.details() or "")

    async def tracked(
        self, cluster: str, requests: AsyncIterator[bytes]
    ) -> AsyncIterator[bytes]:
        """What the notebook sends keeps its cluster; what the cluster sends, its logs among it, does not."""
        async for request in requests:
            self.last_used[cluster] = time.monotonic()
            yield request

    async def caller(self, values: dict[str, str]) -> tuple[User, Shape]:
        """Who makes a call, from its token, and the cluster it asks for."""
        if not self.service_token:
            raise Refused(
                grpc.StatusCode.UNAVAILABLE,
                "Ray is not enabled: JupyterHub has not registered the ray-train-gateway service.",
            )
        token = bearer_token(values.get("authorization", ""))
        if token is None:
            raise Refused(
                grpc.StatusCode.UNAUTHENTICATED,
                "No token: RAY_AUTH_MODE=token and RAY_AUTH_TOKEN=$JUPYTERHUB_API_TOKEN must be set.",
            )
        unknown = sorted(
            name
            for name in values
            if name in UNPREFIXED
            or (name.startswith(SETTING_PREFIX) and name not in SETTINGS)
        )
        if unknown:
            raise Refused(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"{', '.join(unknown)} is no setting of a Ray cluster: the settings are {', '.join(sorted(SETTINGS))}.",
            )
        site = values.get(SITE_METADATA) or "purdue"
        if site not in SITES:
            raise Refused(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"{SITE_METADATA} is one of {', '.join(SITES)}.",
            )
        user = await self.user_for(token)
        if site == "nrp":
            others = sorted(name for name in values if name in SETTINGS - NRP_SETTINGS)
            if others:
                worker = nrp_worker()
                raise Refused(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    f"{', '.join(others)} sets a Ray cluster at Purdue: a job on NRP runs the AF's global environment on workers of {worker.gpus} GPU, {worker.cpus:g} CPUs and {worker.memory_gb:g} GB, and takes only {WORKERS_METADATA}, {MOST_METADATA} or {MEMORY_METADATA}.",
                )
            workers, least = requested_workers(
                values.get(WORKERS_METADATA, ""), values.get(MOST_METADATA, "")
            )
            memory = f"{gpu_memory(values.get(MEMORY_METADATA, '')):g}"
            return user, Shape("", workers, memory, "", "", "1", least, site)
        template = cluster_template(user)
        cpus, ram = worker_size(template)
        memory = requested_memory(values.get(MEMORY_METADATA, ""))
        shape = Shape(
            requested_env(values.get(ENV_METADATA, ""), template),
            "1",
            memory,
            requested_size(
                CPUS_METADATA, values.get(CPUS_METADATA, ""), cpus, 1, WORKER_CPUS_MAX
            ),
            requested_size(
                RAM_METADATA,
                values.get(RAM_METADATA, ""),
                ram,
                WORKER_MEMORY_GB_MIN,
                WORKER_MEMORY_GB_MAX,
            ),
            requested_per_worker(values.get(PER_WORKER_METADATA, ""), memory),
            "1",
        )
        workers, least = requested_workers(
            values.get(WORKERS_METADATA, ""),
            values.get(MOST_METADATA, ""),
            sum(f.budget // int(shape.per_worker) for f in shape.flavors),
        )
        return user, dataclasses.replace(shape, workers=workers, least=least)

    async def cluster_for(self, user: User, shape: Shape) -> str:
        """The user's cluster, started in `shape` unless it runs in it."""
        if shape.site != "purdue":
            raise Refused(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"{SITE_METADATA}: {shape.site} is for jobs a JobSubmissionClient submits: Ray Client reaches your own cluster at Purdue.",
            )
        if user.session_gpu:
            raise session_gpu_refusal("Ray clusters")
        # Here rather than in caller: asking after jobs needs no environment.
        mounted_env(shape.env, cluster_template(user))
        if self.started.get(user.cluster) != (user.owner, shape):
            await self.start_cluster(user, shape)
            self.started[user.cluster] = (user.owner, shape)
        self.last_used[user.cluster] = time.monotonic()
        return user.cluster

    async def running(self, user: User) -> str:
        """The user's cluster in whatever shape: asking about jobs starts none."""
        known = self.started.get(user.cluster)
        if known is None or known[0] != user.owner:
            cluster = await self.cluster(user.cluster)
            if not live(cluster):
                raise Refused(
                    grpc.StatusCode.NOT_FOUND,
                    self.never_started.get(
                        user.cluster,
                        "You have no Ray cluster: one is removed once idle, with the records and logs of its jobs.",
                    ),
                )
            refuse_others(cluster, user)
        self.last_used[user.cluster] = time.monotonic()
        return user.cluster

    async def submission(
        self, user: User, shape: Shape, request: web.Request
    ) -> tuple[str, str, bytes | None]:
        """The head a submission or one of its uploads goes to, the job whose token
        it carries, and a submission's body, which names the job that head waits for."""
        if user.session_gpu:
            raise session_gpu_refusal("Ray jobs")
        mounted_env(shape.env, cluster_template(user))
        submitted: dict[str, Any] | None = None
        if request.method == "POST":
            submitted = await submitted_json(request)
        async with self.submitting[user.cluster]:
            if submitted is not None:
                asked = str(submitted.get("submission_id") or new_submission())
                if await self.submitted_before(user, asked):
                    raise duplicate_refusal(asked)
            data = data_paths(user, request.headers)
            waiting = self.waiting.pop(user.cluster, None)
            if waiting is not None and (
                waiting.shape != shape
                or time.monotonic() - waiting.since > START_TIMEOUT_S
            ):
                # The reaper removes what no submission came to.
                waiting = None
            if waiting is None:
                waiting = await self.start_job(user, shape)
            if submitted is None:
                self.waiting[user.cluster] = waiting
                return waiting.head, waiting.name, None
            # KubeRay follows the job whose jobId is set on a RayJob that waits for one.
            submitted["submission_id"] = asked
            if data:
                submitted["runtime_env"] = with_env_vars(
                    submitted.get("runtime_env") or {},
                    {f"AF_{key.upper()}": path for key, path in data.items()},
                )
            status, answer = await self.kube(
                "PATCH",
                f"{RAYJOBS}/{waiting.name}",
                {
                    "metadata": {
                        "annotations": {ENTRYPOINT_ANNOTATION: entrypoint_of(submitted)}
                    },
                    "spec": {"jobId": asked},
                },
            )
            if status != 200:
                await self.delete_rayjob(waiting.name)
                raise Refused(
                    grpc.StatusCode.UNAVAILABLE,
                    f"Could not start your Ray job: {answer.get('message', status)}",
                )
        return waiting.head, waiting.name, json.dumps(submitted).encode()

    async def start_job(self, user: User, shape: Shape) -> Waiting:
        """Create a RayJob that waits for its job, and return once its head answers."""
        name = job_name(user, new_submission())
        mix, guaranteed = await self.admit(user, shape, name=name)
        status, created = await self.kube(
            "POST",
            RAYJOBS,
            build_job(cluster_template(user), user, shape, mix, name, guaranteed),
        )
        if status != 201:
            self.grants.pop(name, None)
            raise Refused(
                grpc.StatusCode.UNAVAILABLE,
                f"Could not create your Ray job: {created.get('message', status)}",
            )
        log.info("created %s", name)
        secret = token_secret(
            name,
            "RayJob",
            created["metadata"]["uid"],
            cluster_token(self.service_token, name),
        )

        async def job_head() -> str | None:
            job = await self.rayjob(name)
            return ((job or {}).get("status") or {}).get("rayClusterName")

        try:
            head = await self.head_up(secret, job_head, name, "Ray job")
            if await self.head_status(head, authorized=False) == 200:
                raise Refused(grpc.StatusCode.INVALID_ARGUMENT, OPEN_HEAD)
        except Refused:
            await self.delete_rayjob(name)
            raise
        return Waiting(name, head, shape, time.monotonic())

    async def rayjob(self, name: str) -> dict[str, Any] | None:
        return await self.kube_get(RAYJOBS, name, "the Ray job")

    async def job(
        self, user: User, submission: str
    ) -> tuple[dict[str, Any], str | None] | None:
        """The user's RayJob of `submission`, and its cluster while that is up; None if they have none of it."""
        job = next(
            (j for j in await self.jobs(user) if j["spec"]["jobId"] == submission),
            None,
        )
        if job is None:
            return None
        head = (job.get("status") or {}).get("rayClusterName")
        if head:
            if not live(await self.cluster(head)):
                head = None
        return job, head

    async def jobs(self, user: User) -> list[dict[str, Any]]:
        status, listing = await self.listed(RAYJOBS, f"{OWNER_LABEL}={user.cluster}")
        if status != 200:
            raise Refused(
                grpc.StatusCode.UNAVAILABLE,
                f"Kubernetes answered HTTP {status} for your Ray jobs.",
            )
        # One that waits for its job yet is none of the user's jobs.
        return [
            job
            for job in listing.get("items", [])
            if owns(user, job) and job["spec"].get("jobId")
        ]

    async def recorded(
        self, job: dict[str, Any], method: str, rest: str
    ) -> web.StreamResponse:
        """A call about a job whose cluster is not up, answered from its RayJob."""
        name = job["metadata"]["name"]
        ended = job_ended(job)
        if method == "GET" and not rest:
            return web.json_response(job_details(job))
        if method == "DELETE" and not rest:
            if not ended:
                raise Refused(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    "The job has not ended: stop it first",
                )
            await self.delete_record(name)
            return web.json_response({"deleted": True})
        if method == "POST" and rest == "/stop":
            if not ended:
                # Its cluster never came up: nothing ran, and nothing need wait for it.
                await self.delete_record(name)
            return web.json_response({"stopped": not ended})
        raise Refused(
            grpc.StatusCode.NOT_FOUND,
            f"The job's Ray cluster was removed {int(IDLE_TIMEOUT_S // 60)} minutes after the job ended, and its logs with it"
            if ended
            else "The job's Ray cluster is starting: ask again in a minute",
        )

    async def delete_record(self, name: str) -> None:
        """Delete a RayJob a user asks to, or refuse: one already gone is deleted."""
        status = await self.delete_rayjob(name)
        if status not in (200, 202, 404):
            raise Refused(
                grpc.StatusCode.UNAVAILABLE,
                f"Kubernetes answered HTTP {status} deleting the Ray job.",
            )

    async def kept_logs(
        self, request: web.Request, configmap: str, rest: str
    ) -> web.StreamResponse:
        """An ended job's logs, as its head would answer for them, from the ConfigMap that keeps them."""
        status, body = await self.kube("GET", f"{CONFIGMAPS}/{configmap}")
        if status != 200:
            raise Refused(
                grpc.StatusCode.UNAVAILABLE,
                f"The job's logs could not be read: Kubernetes answered HTTP {status}",
            )
        logs = str((body.get("data") or {}).get("logs", ""))
        if rest == "/logs":
            return web.json_response({"logs": logs})
        response = web.WebSocketResponse()
        await response.prepare(request)
        if logs:
            await response.send_str(logs)
        await response.close()
        return response

    async def submitted_before(self, user: User, submission: str) -> bool:
        """Whether the user has a job of that ID, at Purdue or on NRP."""
        if any(j["spec"]["jobId"] == submission for j in await self.jobs(user)):
            return True
        return await self.nrp_job(user, submission) is not None

    async def nrp_submission(
        self, user: User, shape: Shape, request: web.Request
    ) -> web.StreamResponse:
        """A submission to NRP, or an upload of the code it takes along, which goes to
        the S3 prefix of its RayJob: one the gateway creates on NRP at the submission."""
        if self.nrp is None or self.bucket is None:
            raise Refused(
                grpc.StatusCode.UNAVAILABLE,
                "Jobs on NRP are not enabled: the gateway has no NRP kubeconfig or S3 keys.",
            )
        async with self.submitting[user.cluster]:
            name, since = self.nrp_waiting.get(user.cluster, ("", 0.0))
            if not name or time.monotonic() - since > START_TIMEOUT_S:
                name = job_name(user, new_submission())
            package = request.path.rpartition("/")[2]
            if request.path.startswith("/api/packages/"):
                self.nrp_waiting[user.cluster] = (name, time.monotonic())
                key = f"{nrp_jobs.code_prefix(name)}/{package}"
                if request.method == "PUT":
                    await self.bucket.put(key, await request.read())
                    return web.Response()
                return web.Response(
                    status=200 if await self.bucket.exists(key) else 404
                )
            submitted = await submitted_json(request)
            data = data_paths(user, request.headers)
            self.nrp_waiting.pop(user.cluster, None)
            asked = str(submitted.get("submission_id") or new_submission())
            if await self.submitted_before(user, asked):
                raise duplicate_refusal(asked)
            await self.start_nrp_job(
                user, shape, name, submitted | {"submission_id": asked}, data
            )
        # As Ray answers: its client reads job_id too.
        return web.json_response({"job_id": asked, "submission_id": asked})

    async def start_nrp_job(
        self,
        user: User,
        shape: Shape,
        name: str,
        submitted: dict[str, Any],
        data: dict[str, str],
    ) -> None:
        """Create the job's RayJob on NRP, of as many workers as are free of those it
        asks for and no fewer than it starts with, on GPUs of the memory it asks for, and
        the Jobs that copy its inputs there and its outputs back."""
        assert self.nrp is not None and self.bucket is not None
        wanted, least = int(shape.workers), int(shape.least)
        memory = float(shape.memory or 0)
        template = nrp_template()
        try:
            models = await free_gpus(self.http, NRP_PROMETHEUS_URL, worker_of(template))
        except (ClientError, asyncio.TimeoutError, KeyError, ValueError) as e:
            log.warning("asking NRP's Prometheus: %r", e)
            models = {}
        if not models:
            raise Refused(
                grpc.StatusCode.UNAVAILABLE,
                "NRP's Prometheus shows none of its GPU nodes now: try again later.",
            )
        room = nrp_room(models, memory)
        if room.models == []:
            raise Refused(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"No GPU on NRP has {memory:g} GB.",
            )
        if room.workers_empty < least:
            gpus = f"GPUs of {memory:g} GB or more" if memory else "GPU nodes"
            raise Refused(
                grpc.StatusCode.RESOURCE_EXHAUSTED,
                f"Your job asks for {least} workers, and NRP's {gpus} have room for at most {room.workers_empty}, empty: ask for fewer.",
            )
        job = nrp_jobs.build_job(
            template,
            name,
            nrp_jobs.owner_key(user.cluster, user.owner),
            submitted,
            self.bucket.name,
            min(wanted, max(room.workers, least)),
            room.models,
            # Its log is its submitter's, which outlasts the cluster: the GPUs go at once.
            0,
            {
                f"AF_{key.upper()}": nrp_jobs.data_uri(self.bucket.name, name, key)
                for key in data
            },
        )
        job["metadata"]["annotations"].update(
            {
                STAGE_ANNOTATION: "inputs" if "inputs" in data else "running",
                SINCE_ANNOTATION: stamp(time.time()),
                OUTPUT_ANNOTATION: "true" if "output" in data else "",
            }
        )
        status, created = await self.nrp.call("POST", self.nrp.path("rayjobs"), job)
        if status != 201:
            message = (
                created.get("message", status) if isinstance(created, dict) else status
            )
            raise Refused(
                grpc.StatusCode.UNAVAILABLE, f"NRP did not take your job: {message}"
            )
        log.info("created %s on NRP", name)
        cluster = cluster_template(user)
        for direction, source, target in (
            (
                "in",
                data.get("inputs"),
                nrp_jobs.data_uri(self.bucket.name, name, "inputs"),
            ),
            (
                "out",
                nrp_jobs.data_uri(self.bucket.name, name, "output"),
                data.get("output"),
            ),
        ):
            if source and target:
                status, body = await self.kube(
                    "POST",
                    JOBS,
                    stage_job(cluster, user, name, direction, source, target),
                )
                if status != 201:
                    await self.stop_nrp(created, STOPPED_INPUTS)
                    raise Refused(
                        grpc.StatusCode.UNAVAILABLE,
                        f"Could not create the Job that copies your job's data: {body.get('message', status)}",
                    )
        await self.advance_nrp(created)

    async def resume_nrp(self, job: dict[str, Any]) -> None:
        """Let KubeRay start the job's cluster, from when its start is timed."""
        stage = {STAGE_ANNOTATION: "running", SINCE_ANNOTATION: stamp(time.time())}
        await self.nrp_patch(
            job["metadata"]["name"],
            {"metadata": {"annotations": stage}, "spec": {"suspend": False}},
        )
        job["metadata"].setdefault("annotations", {}).update(stage)
        job["spec"]["suspend"] = False

    async def nrp_patch(self, name: str, body: dict[str, Any]) -> None:
        assert self.nrp is not None
        status, answer = await self.nrp.call(
            "PATCH", f"{self.nrp.path('rayjobs')}/{name}", body
        )
        if status != 200:
            raise Refused(
                grpc.StatusCode.UNAVAILABLE,
                f"NRP answered HTTP {status} changing the Ray job.",
            )

    async def set_stage(self, job: dict[str, Any], stage: str, **more: str) -> None:
        job["metadata"].setdefault("annotations", {}).update(
            {STAGE_ANNOTATION: stage, SINCE_ANNOTATION: stamp(time.time()), **more}
        )
        await self.nrp_patch(
            job["metadata"]["name"],
            {
                "metadata": {
                    "annotations": {
                        STAGE_ANNOTATION: stage,
                        SINCE_ANNOTATION: stamp(time.time()),
                        **more,
                    }
                }
            },
        )

    async def stop_nrp(self, job: dict[str, Any], why: str) -> None:
        """Stop a job on NRP, keeping its record, which says why; a job that started has its outputs copied back."""
        annotations = job["metadata"].get("annotations") or {}
        if not job_ended(job):
            await self.nrp_patch(job["metadata"]["name"], {"spec": {"suspend": True}})
        # A job that never started wrote nothing to copy back.
        started = ((job.get("status") or {}).get("rayJobInfo") or {}).get("startTime")
        wrote = annotations.get(OUTPUT_ANNOTATION) == "true" and started
        after = "outputs" if wrote else "done"
        await self.set_stage(job, after, **{STOPPED_ANNOTATION: why})
        log.info("stopped %s on NRP: %s", job["metadata"]["name"], why)

    async def stage_state(self, name: str) -> str | None:
        """Where the Geddes Job of that name is: suspended, running, succeeded or failed; None if there is none."""
        body = await self.kube_get(JOBS, name, f"the Job {name}")
        if body is None:
            return None
        state = body.get("status") or {}
        for condition in state.get("conditions") or []:
            if condition.get("status") == "True" and condition.get("type") in (
                "Complete",
                "Failed",
            ):
                return "succeeded" if condition["type"] == "Complete" else "failed"
        return "suspended" if body["spec"].get("suspend") else "running"

    async def idle_utilization(self, job: dict[str, Any], now: float) -> float | None:
        """How busy a job's idlest GPU was over the window, if under NRP's ask: None for
        a job that has not run that long, or whose GPUs NRP's Prometheus does not report."""
        assert self.nrp is not None
        state = job.get("status") or {}
        started = epoch_ms((state.get("rayJobInfo") or {}).get("startTime"))
        cluster = state.get("rayClusterName")
        if (
            state.get("jobStatus") != "RUNNING"
            or started is None
            or not cluster
            or now - started / 1000 < NRP_UTILIZATION_WINDOW_S
        ):
            return None
        series = (
            "DCGM_FI_DEV_GPU_UTIL"
            f'{{namespace="{self.nrp.namespace}", pod=~"{cluster}-.*"}}'
        )
        window = f"{NRP_UTILIZATION_WINDOW_S}s"
        # Per GPU, of the pods the job has now that span the window: an average hides a hung rank, a replaced pod is no longer its, and a new one has few samples.
        promql = f"avg_over_time({series}[{window}]) and {series} and ({series} offset {window})"
        try:
            samples = await nrp_query(self.http, NRP_PROMETHEUS_URL, promql)
        except (ClientError, asyncio.TimeoutError, KeyError, ValueError) as e:
            log.warning("asking NRP's Prometheus about %s: %r", cluster, e)
            return None
        if not samples:
            return None
        busy = min(float(sample["value"][1]) for sample in samples)
        return busy if busy < NRP_MIN_UTILIZATION else None

    async def advance_nrp(self, job: dict[str, Any]) -> None:
        """Move a job on NRP on: its inputs copied and its cluster started, its outputs
        copied back once it ends, its code deleted, and its record once kept long enough."""
        assert self.nrp is not None and self.bucket is not None
        name = job["metadata"]["name"]
        annotations = job["metadata"].get("annotations") or {}
        # A job from before its progress was kept runs, since it was made.
        stage = annotations.get(STAGE_ANNOTATION) or "running"
        since = datetime.fromisoformat(
            annotations.get(SINCE_ANNOTATION) or job["metadata"]["creationTimestamp"]
        ).timestamp()
        now = time.time()
        if stage == "inputs":
            copied = await self.stage_state(f"{name}-in")
            if copied in ("failed", None):
                await self.stop_nrp(job, STOPPED_INPUTS)
                return
            if copied == "succeeded":
                await self.resume_nrp(job)
            return
        # Left suspended by a gateway that placed workers itself.
        if stage == "placing":
            await self.resume_nrp(job)
            return
        if stage == "running":
            if job_ended(job):
                after = (
                    "outputs"
                    if annotations.get(OUTPUT_ANNOTATION) == "true"
                    else "done"
                )
                await self.set_stage(job, after)
                stage = after
            elif (job.get("status") or {}).get("jobDeploymentStatus") in (
                None,
                "",
                "Initializing",
            ) and now - since >= NRP_START_TIMEOUT_S:
                await self.stop_nrp(job, STOPPED_NOT_STARTED)
                return
            else:
                busy = await self.idle_utilization(job, now)
                if busy is not None:
                    await self.stop_nrp(
                        job,
                        STOPPED_IDLE.format(
                            busy=busy,
                            minutes=NRP_UTILIZATION_WINDOW_S // 60,
                            least=NRP_MIN_UTILIZATION,
                        ),
                    )
                return
        if stage == "outputs":
            copied = await self.stage_state(f"{name}-out")
            if copied == "suspended":
                await self.kube(
                    "PATCH", f"{JOBS}/{name}-out", {"spec": {"suspend": False}}
                )
                return
            if copied == "running":
                return
            failed = {OUTPUT_ANNOTATION: OUTPUT_FAILED} if copied != "succeeded" else {}
            await self.set_stage(job, "done", **failed)
            stage, since = "done", now
        if stage == "done":
            # Outputs that did not come back stay until the record goes.
            if name not in self.nrp_cleaned and (
                annotations.get(OUTPUT_ANNOTATION) != OUTPUT_FAILED
            ):
                await self.bucket.delete_prefix(nrp_jobs.code_prefix(name))
                self.nrp_cleaned.add(name)
            if now - since >= JOB_RECORD_S:
                await self.delete_nrp(name)
                log.info("deleted the record of %s on NRP", name)

    async def nrp_listing(self, user: User | None = None) -> list[dict[str, Any]]:
        """The gateway's RayJobs on NRP, or the user's."""
        assert self.nrp is not None
        selector = MANAGED_SELECTOR
        if user is not None:
            selector = f"{OWNER_LABEL}={nrp_jobs.owner_key(user.cluster, user.owner)}"
        status, listing = await self.nrp.call(
            "GET",
            f"{self.nrp.path('rayjobs')}?labelSelector={urllib.parse.quote(selector)}",
        )
        if status != 200:
            raise Refused(
                grpc.StatusCode.UNAVAILABLE,
                f"NRP answered HTTP {status} for the Ray jobs.",
            )
        return list(listing.get("items", []))

    async def nrp_jobs(self, user: User) -> list[dict[str, Any]]:
        """The user's jobs on NRP; none, if NRP does not answer, with a warning."""
        if self.nrp is None:
            return []
        try:
            return await self.nrp_listing(user)
        except (Refused, ClientError, asyncio.TimeoutError) as e:
            log.warning("listing jobs on NRP: %r", e)
            return []

    async def nrp_job(self, user: User, submission: str) -> dict[str, Any] | None:
        for job in await self.nrp_jobs(user):
            if job["spec"].get("jobId") == submission:
                return job
        return None

    async def nrp_recorded(
        self, request: web.Request, job: dict[str, Any], rest: str
    ) -> web.StreamResponse:
        """A call about a job on NRP, answered from its RayJob and its submitter's log."""
        assert self.nrp is not None
        name = job["metadata"]["name"]
        ended = job_ended(job)
        if request.method == "GET" and not rest:
            return web.json_response(job_details(job))
        if request.method == "GET" and rest == "/logs":
            if request.headers.get("Upgrade", "").lower() != "websocket":
                return web.json_response({"logs": await self.nrp_log(name)})
        if request.method == "GET" and rest == "/logs/tail":
            return await self.nrp_tail(request, name)
        annotations = job["metadata"].get("annotations") or {}
        finished = ended or STOPPED_ANNOTATION in annotations
        if request.method == "POST" and rest == "/stop":
            if not finished:
                await self.stop_nrp(job, STOPPED_BY_USER)
            return web.json_response({"stopped": not finished})
        if request.method == "DELETE" and not rest:
            if annotations.get(STAGE_ANNOTATION, "done") != "done":
                raise Refused(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    "The job has not ended, or its outputs are being copied back: stop it, or wait",
                )
            await self.delete_nrp(name)
            return web.json_response({"deleted": True})
        raise Refused(grpc.StatusCode.NOT_FOUND, "Not found")

    async def nrp_submitter(self, name: str) -> str | None:
        """The pod of the job's submitter, which KubeRay names after it, once it runs."""
        assert self.nrp is not None
        selector = urllib.parse.quote(f"job-name={name}")
        status, listing = await self.nrp.call(
            "GET", f"{self.nrp.path('pods')}?labelSelector={selector}"
        )
        if status != 200:
            return None
        for pod in listing.get("items", []):
            if (pod.get("status") or {}).get("phase") in (
                "Running",
                "Succeeded",
                "Failed",
            ):
                return str(pod["metadata"]["name"])
        return None

    async def nrp_log(self, name: str) -> str:
        """What the job printed, as its submitter followed it."""
        assert self.nrp is not None
        pod = await self.nrp_submitter(name)
        if pod is None:
            return ""
        status, text = await self.nrp.call("GET", f"{self.nrp.path('pods')}/{pod}/log")
        return text if status == 200 and isinstance(text, str) else ""

    async def nrp_tail(self, request: web.Request, name: str) -> web.StreamResponse:
        """The job's log as its submitter prints it, until the job ends."""
        assert self.nrp is not None
        response = web.WebSocketResponse()
        await response.prepare(request)
        deadline = time.monotonic() + NRP_START_TIMEOUT_S
        pod = await self.nrp_submitter(name)
        while pod is None and time.monotonic() < deadline:
            await asyncio.sleep(START_POLL_S)
            pod = await self.nrp_submitter(name)
        if pod is not None:
            with contextlib.suppress(ConnectionResetError):
                async for line in self.nrp.lines(
                    f"{self.nrp.path('pods')}/{pod}/log?follow=true"
                ):
                    await response.send_str(line)
        await response.close()
        return response

    async def delete_nrp(self, name: str) -> None:
        """Remove a job's RayJob on NRP, the Jobs nothing else finds without it, and its code."""
        assert self.nrp is not None and self.bucket is not None
        await self.nrp.call(
            "DELETE",
            f"{self.nrp.path('rayjobs')}/{name}",
            {"propagationPolicy": "Background"},
        )
        for direction in ("in", "out"):
            await self.kube(
                "DELETE",
                f"{JOBS}/{name}-{direction}",
                {"propagationPolicy": "Background"},
            )
        self.nrp_cleaned.discard(name)
        await self.bucket.delete_prefix(nrp_jobs.code_prefix(name))

    async def read_nrp_usage(self, jobs: list[dict[str, Any]]) -> list[NrpUsage]:
        assert self.nrp is not None
        held, busy = nrp_usage_queries(self.nrp.namespace)
        samples = await asyncio.gather(
            nrp_query(self.http, NRP_PROMETHEUS_URL, held),
            nrp_query(self.http, NRP_PROMETHEUS_URL, busy),
        )
        keys = {
            (job["metadata"].get("labels") or {}).get(OWNER_LABEL, "") for job in jobs
        }
        return nrp_usage(jobs, *samples, await self.nrp_owner_names(keys - {""}))

    async def nrp_owner_names(self, keys: set[str]) -> dict[str, str]:
        """Whose each owner key is: the workload accounts' and the Hub users', the Hub
        asked again, at most every USER_CACHE_S, while a key matches no name."""
        for name in accounts():
            self.nrp_owners[nrp_jobs.owner_key(cluster_name(name), name)] = name
        now = time.monotonic()
        if (
            keys - self.nrp_owners.keys()
            and now - self.nrp_owners_asked >= USER_CACHE_S
        ):
            self.nrp_owners_asked = now
            try:
                names = await self.hub_names()
            except (Refused, ClientError, asyncio.TimeoutError, KeyError) as e:
                log.warning("listing Hub users: %r", e)
                names = []
            for name in names:
                self.nrp_owners[nrp_jobs.owner_key(cluster_name(name), "")] = name
        return self.nrp_owners

    async def hub_names(self) -> list[str]:
        """The names of all Hub users, a page at a time."""
        names: list[str] = []
        offset: int | None = 0
        while offset is not None:
            async with self.http.get(
                f"{HUB_API}/users",
                params={"offset": str(offset), "limit": "200"},
                headers={
                    "Authorization": f"token {self.service_token}",
                    "Accept": "application/jupyterhub-pagination+json",
                },
                timeout=API_TIMEOUT,
            ) as r:
                if r.status != 200:
                    raise Refused(
                        grpc.StatusCode.UNAVAILABLE,
                        f"JupyterHub answered HTTP {r.status} for its users.",
                    )
                page: dict[str, Any] = await r.json()
            names += [str(user["name"]) for user in page["items"]]
            following = (page.get("_pagination") or {}).get("next")
            offset = int(following["offset"]) if following else None
        return names

    async def reap_nrp(self) -> None:
        """Move every job on NRP on (advance_nrp), and delete code no job took."""
        if self.nrp is None or self.bucket is None:
            return
        try:
            jobs = await self.nrp_listing()
        except (Refused, ClientError, asyncio.TimeoutError) as e:
            log.warning("listing Ray jobs on NRP: %r", e)
            self.nrp_held = None
            return
        try:
            self.nrp_held = await self.read_nrp_usage(jobs)
        except (ClientError, asyncio.TimeoutError, KeyError, ValueError) as e:
            log.warning("asking NRP's Prometheus what its jobs hold: %r", e)
            self.nrp_held = None
        now = time.time()
        for job in jobs:
            try:
                await self.advance_nrp(job)
            except Exception:
                log.exception("checking %s on NRP", job["metadata"]["name"])
        taken = {j["metadata"]["name"] for j in jobs} | {
            name for name, _ in self.nrp_waiting.values()
        }
        for name, written in (await self.bucket.jobs()).items():
            if name not in taken and now - written >= 2 * START_TIMEOUT_S:
                await self.bucket.delete_prefix(nrp_jobs.code_prefix(name))
                log.info("deleted the code of %s, which no job took", name)

    async def handle(self, request: web.Request) -> web.StreamResponse:
        """An HTTP call to a dashboard, the Jobs API's among them: a submission and
        its uploads reach a RayJob of its own, a call about a job that job's
        cluster or its record, and any other call the caller's own cluster."""
        try:
            user, shape = await self.caller(
                {key.lower(): value for key, value in request.headers.items()}
            )
            if request.path == "/api/version":
                # Answered here, so that a client asking after its jobs starts no cluster: the oldest Ray a cluster runs passes every check the client makes.
                return web.json_response(
                    {"ray_version": load_template()["spec"]["rayVersion"]}
                )
            body = None
            about = JOB_PATH.fullmatch(request.path)
            if submits(request) and shape.site == "nrp":
                return await self.nrp_submission(user, shape, request)
            if submits(request):
                head, keyed, body = await self.submission(user, shape, request)
            elif about:
                found = await self.job(user, about[1])
                if found is None:
                    on_nrp = await self.nrp_job(user, about[1])
                    if on_nrp is not None:
                        return await self.nrp_recorded(request, on_nrp, about[2] or "")
                    # A job submitted to the user's own cluster.
                    try:
                        head = keyed = await self.running(user)
                    except Refused as e:
                        if (
                            e.code != grpc.StatusCode.NOT_FOUND
                            or user.cluster in self.never_started
                        ):
                            raise
                        raise Refused(
                            grpc.StatusCode.NOT_FOUND,
                            f"You have no job {about[1]}: a job's record goes when it is deleted, or {int(JOB_RECORD_S // 60)} minutes after the job ends.",
                        ) from e
                else:
                    job, cluster = found
                    annotations = job["metadata"].get("annotations") or {}
                    kept = annotations.get(LOGS_ANNOTATION)
                    if (
                        kept
                        and request.method == "GET"
                        and about[2] in ("/logs", "/logs/tail")
                    ):
                        return await self.kept_logs(request, kept, about[2])
                    # The head of a job the gateway stopped does not know why.
                    why = (
                        STOPPED_ANNOTATION in annotations
                        and request.method == "GET"
                        and not about[2]
                    )
                    if cluster is None or request.method == "DELETE" or why:
                        return await self.recorded(job, request.method, about[2] or "")
                    head, keyed = cluster, job["metadata"]["name"]
            elif request.method == "GET" and request.path == "/api/jobs/":
                listed = await self.jobs(user) + await self.nrp_jobs(user)
                return web.json_response([job_details(j) for j in listed])
            else:
                head = keyed = await self.running(user)
            url = URL(head_url(head) + request.rel_url.raw_path_qs, encoded=True)
            headers = passed_on(request.headers)
            headers += self.cluster_auth(keyed).items()
            if request.headers.get("Upgrade", "").lower() == "websocket":
                return await self.relay_logs(request, head, url, headers)
            return await self.relay_http(request, head, url, headers, body)
        except Refused as e:
            # JobSubmissionClient ends the text with a period of its own.
            text = e.text.removesuffix(".")
            return web.Response(status=HTTP_STATUS[e.code], reason=text, text=text)

    async def relay_http(
        self,
        request: web.Request,
        cluster: str,
        url: URL,
        headers: list[tuple[str, str]],
        body: bytes | None = None,
    ) -> web.StreamResponse:
        """The call's body, or `body` in its place, and the head's answer, passed on as they come."""
        if body is None and request.body_exists:
            data: Any = request.content
        else:
            data = body
        try:
            upstream = await self.http.request(
                request.method,
                url,
                headers=headers,
                data=data,
                allow_redirects=False,
                auto_decompress=False,
                timeout=RELAY_TIMEOUT,
            )
        except (ClientError, asyncio.TimeoutError) as e:
            raise self.head_silent(cluster) from e
        async with upstream:
            response = web.StreamResponse(
                status=upstream.status,
                reason=upstream.reason,
                headers=passed_on(upstream.headers),
            )
            await response.prepare(request)
            async for chunk in upstream.content.iter_any():
                await response.write(chunk)
            await response.write_eof()
        return response

    async def relay_logs(
        self,
        request: web.Request,
        cluster: str,
        url: URL,
        headers: list[tuple[str, str]],
    ) -> web.StreamResponse:
        """A job's log tail: a WebSocket the head writes lines to until the job ends."""
        try:
            upstream = await self.http.ws_connect(url, headers=headers)
        except WSServerHandshakeError as e:
            return web.Response(status=e.status, text=e.message)
        except (ClientError, asyncio.TimeoutError) as e:
            raise self.head_silent(cluster) from e
        async with upstream:
            response = web.WebSocketResponse()
            await response.prepare(request)
            # A session that left is noticed only by the next line sent to it.
            with contextlib.suppress(ConnectionResetError):
                async for message in upstream:
                    if message.type != WSMsgType.TEXT:
                        break
                    await response.send_str(message.data)
                await response.close()
        return response

    def head_silent(self, cluster: str) -> Refused:
        """The refusal of a call its cluster did not answer, which then counts as not started."""
        self.started.pop(cluster, None)
        return Refused(
            grpc.StatusCode.UNAVAILABLE,
            "Your Ray cluster did not answer: try again in a minute.",
        )

    def channel(self, cluster: str) -> grpc.aio.Channel:
        if cluster not in self.channels:
            self.channels[cluster] = grpc.aio.insecure_channel(
                client_address(cluster), options=GRPC_OPTIONS
            )
        return self.channels[cluster]

    async def user_for(self, token: str) -> User:
        workload = token_account(token)
        if workload is not None:
            return User(
                name=workload.name,
                account=workload.name,
                uid=workload.uid,
                gid=workload.gid,
                workload=True,
            )
        key = hashlib.sha256(token.encode()).hexdigest()
        now = time.monotonic()
        cached = self._users.get(key)
        if cached and cached[0] > now:
            refuse_account_name(cached[1].name)
            return cached[1]
        kind, name = await self.whoami(token)
        if kind != "user":
            log.warning("Hub %s refused: reason=not-a-user", kind)
            raise Refused(
                grpc.StatusCode.PERMISSION_DENIED,
                f"A Ray cluster is for a JupyterHub user, not a {kind}.",
            )
        if ":" in name:
            log.warning("Hub user refused: reason=colon")
            raise Refused(
                grpc.StatusCode.PERMISSION_DENIED,
                f"{name} is no name a Ray cluster runs for.",
            )
        refuse_account_name(name)
        account = name
        pod = session_pod(await self.hub_user(name))
        if name.endswith(EXTERNAL_SUFFIXES):
            if pod is None:
                raise Refused(
                    grpc.StatusCode.FAILED_PRECONDITION,
                    "Start your AF session first: a Ray cluster runs as the user of a running session.",
                )
            # Numbered after the hub id, which the pod name of the user's session carries.
            account = pooled_account(int(pod[1]))
        uid, gid = await asyncio.to_thread(ldap_ids, account)
        user = User(
            name=name,
            account=account,
            uid=uid,
            gid=gid,
            session_gpu=pod is not None and await self.session_holds_gpu(pod[0]),
        )
        self._users = {k: v for k, v in self._users.items() if v[0] > now}
        self._users[key] = (now + USER_CACHE_S, user)
        return user

    async def whoami(self, token: str) -> tuple[str, str]:
        """The kind and the name of the token's owner."""
        async with self.http.get(
            f"{HUB_API}/user",
            headers={"Authorization": f"token {token}"},
            timeout=API_TIMEOUT,
        ) as r:
            if r.status in (401, 403):
                log.warning("token refused: reason=unknown-token")
                raise Refused(
                    grpc.StatusCode.UNAUTHENTICATED,
                    "No workload account has RAY_AUTH_TOKEN, and JupyterHub did not accept it: in a session, it must be the session's JUPYTERHUB_API_TOKEN.",
                )
            if r.status != 200:
                raise Refused(
                    grpc.StatusCode.UNAVAILABLE, f"JupyterHub answered HTTP {r.status}."
                )
            model: dict[str, Any] = await r.json()
        return str(model.get("kind")), str(model["name"])

    async def hub_user(self, name: str) -> dict[str, Any]:
        async with self.http.get(
            f"{HUB_API}/users/{urllib.parse.quote(name, safe='')}",
            headers={"Authorization": f"token {self.service_token}"},
            timeout=API_TIMEOUT,
        ) as r:
            if r.status != 200:
                raise Refused(
                    grpc.StatusCode.UNAVAILABLE,
                    f"JupyterHub answered HTTP {r.status} for the user's session.",
                )
            model: dict[str, Any] = await r.json()
        return model

    async def kube(
        self, method: str, path: str, body: Any = None
    ) -> tuple[int, dict[str, Any]]:
        """A call to Kubernetes; a PATCH is a JSON patch if `body` is a list of operations, else a merge patch."""
        token = (SERVICE_ACCOUNT / "token").read_text().strip()
        headers = {"Authorization": f"Bearer {token}"}
        if method == "PATCH":
            headers["Content-Type"] = (
                "application/json-patch+json"
                if isinstance(body, list)
                else "application/merge-patch+json"
            )
        async with self.kube_http.request(
            method,
            KUBE_API + path,
            json=None if method == "PATCH" else body,
            data=json.dumps(body) if method == "PATCH" else None,
            headers=headers,
        ) as r:
            data: dict[str, Any] = await r.json(content_type=None)
            return r.status, data

    async def kube_get(
        self, collection: str, name: str, what: str
    ) -> dict[str, Any] | None:
        """The object of that name, or None if there is none; `what` names it in the refusal otherwise."""
        status, body = await self.kube("GET", f"{collection}/{name}")
        if status == 404:
            return None
        if status != 200:
            raise Refused(
                grpc.StatusCode.UNAVAILABLE,
                f"Kubernetes answered HTTP {status} for {what}.",
            )
        return body

    async def listed(
        self, collection: str, selector: str
    ) -> tuple[int, dict[str, Any]]:
        """The objects a label selects, for the caller to judge the answer."""
        quoted = urllib.parse.quote(selector, safe="")
        return await self.kube("GET", f"{collection}?labelSelector={quoted}")

    async def delete_rayjob(self, name: str) -> int:
        """The status Kubernetes answers, which only a caller that reports it reads."""
        status, _ = await self.kube(
            "DELETE", f"{RAYJOBS}/{name}", {"propagationPolicy": "Background"}
        )
        return status

    async def cluster(self, name: str) -> dict[str, Any] | None:
        return await self.kube_get(RAYCLUSTERS, name, "the Ray cluster")

    async def start_cluster(self, user: User, shape: Shape) -> None:
        """Create the user's cluster in `shape` unless it is in it; return once its head answers."""
        cluster = await self.cluster(user.cluster)
        if live(cluster):
            refuse_others(cluster, user)
        # Only a call the cluster's owner makes keeps it from being reaped.
        self.last_used[user.cluster] = time.monotonic()
        if cluster is not None and not runs(cluster, shape):
            if live(cluster):
                if await self.busy(cluster):
                    raise Refused(
                        grpc.StatusCode.FAILED_PRECONDITION,
                        "Your Ray cluster runs other settings, and tasks or jobs: wait for them, or stop them.",
                    )
                # Before the deletion: a refusal leaves the user the cluster they have.
                mix, guaranteed = await self.admit(user, shape, held_gpus(cluster))
                await self.delete(user.cluster)
            else:
                mix, guaranteed = await self.admit(user, shape)
            await self.wait_until_gone(user.cluster)
            cluster = None
        elif cluster is None:
            mix, guaranteed = await self.admit(user, shape)
        if cluster is None:
            status, created = await self.kube(
                "POST",
                RAYCLUSTERS,
                build_cluster(cluster_template(user), user, shape, mix, guaranteed),
            )
            if status == 201:
                log.info("created %s", user.cluster)
                self.never_started.pop(user.cluster, None)
                cluster = created
            elif status == 409:
                # Another call created it first.
                cluster = await self.cluster(user.cluster)
                if cluster is not None:
                    refuse_others(cluster, user)
            else:
                self.grants.pop(user.cluster, None)
                raise Refused(
                    grpc.StatusCode.UNAVAILABLE,
                    f"Could not create your Ray cluster: {created.get('message', status)}",
                )
        if cluster is None or not runs(cluster, shape):
            raise Refused(
                grpc.StatusCode.ABORTED,
                "Another call is replacing your Ray cluster: try again in a minute.",
            )
        secret = token_secret(
            user.cluster,
            "RayCluster",
            cluster["metadata"]["uid"],
            cluster_token(self.service_token, user.cluster),
        )

        async def own_head() -> str:
            return user.cluster

        await self.head_up(secret, own_head, user.cluster, "Ray cluster")
        if await self.head_status(user.cluster, authorized=False) == 200:
            await self.delete(user.cluster)
            raise Refused(grpc.StatusCode.INVALID_ARGUMENT, OPEN_HEAD)

    async def head_up(
        self,
        secret: dict[str, Any],
        find_head: Callable[[], Awaitable[str | None]],
        keyed: str,
        noun: str,
    ) -> str:
        """The head of a cluster that starts, once it answers with the token of `keyed`."""
        deadline = time.monotonic() + START_TIMEOUT_S
        while True:
            # Again on every pass: a Secret left by a deleted namesake is collected with it.
            status, body = await self.kube("POST", SECRETS, secret)
            if status not in (201, 409):
                raise Refused(
                    grpc.StatusCode.UNAVAILABLE,
                    f"Could not create your {noun}'s token: {body.get('message', status)}",
                )
            head = await find_head()
            if head and await self.head_status(head, keyed=keyed) == 200:
                return head
            if time.monotonic() > deadline:
                raise Refused(
                    grpc.StatusCode.UNAVAILABLE,
                    f"Your {noun}'s head did not start in time: try again later.",
                )
            await asyncio.sleep(START_POLL_S)

    async def admit(
        self,
        user: User,
        shape: Shape,
        replaced: dict[str, int] | None = None,
        name: str | None = None,
    ) -> tuple[dict[str, int], bool]:
        """The workers a cluster gets of each GPU resource its shape allows, the
        first of FLAVORS first: as many of those it asks for as fit on a node with
        free GPUs, or one that fits by evicting preemptible workers. Refuse one that gets fewer
        than it starts with; `replaced` are the GPUs its predecessor gives back.
        `name` is a RayJob's, whose cluster it is; the user's own cluster's by default.
        Also whether its first worker is guaranteed: only if no other cluster or
        job of the user's has a guaranteed worker, so that a user holds one at most."""
        name = name or user.cluster
        wanted, least = int(shape.workers), int(shape.least)
        per_worker = int(shape.per_worker)
        replaced = replaced or {}
        async with self.admitting:
            status, listing = await self.listed(RAYCLUSTERS, MANAGED_SELECTOR)
            if status != 200:
                raise Refused(
                    grpc.StatusCode.UNAVAILABLE,
                    f"Kubernetes answered HTTP {status} for the Ray clusters.",
                )
            now = time.monotonic()
            self.grants = {c: g for c, g in self.grants.items() if g[1] > now}
            # A RayJob's cluster under the name of the RayJob it was granted to.
            others = {
                (c["metadata"].get("labels") or {}).get(
                    "ray.io/originated-from-cr-name", c["metadata"]["name"]
                ): held_gpus(c)
                for c in listing.get("items", [])
            }
            others.pop(name, None)
            granted = {c: g[0] for c, g in self.grants.items() if c != name}
            guaranteed = not any(
                holder(c) == user.holder and holds_guaranteed(c)
                for c in listing.get("items", [])
                if live(c)
                and (c["metadata"].get("labels") or {}).get(
                    "ray.io/originated-from-cr-name", c["metadata"]["name"]
                )
                != name
            ) and not any(
                g[2] == user.holder for c, g in self.grants.items() if c != name
            )
            room = await self.node_room()
            free = None if room is None else room.free_gpus(shape)
            mix: dict[str, int] = {}
            evicting = None
            for flavor in shape.flavors:
                resource = flavor.resource
                taken = sum(g.get(resource, 0) for g in granted.values())
                if free is None:
                    # A cluster admitted and not created yet is in no listing.
                    held = {**granted, **others}.values()
                    available = flavor.budget - sum(h.get(resource, 0) for h in held)
                else:
                    unheld, preemptible = free[resource]
                    # Prometheus may not see the pods of a cluster just admitted.
                    available = unheld + replaced.get(resource, 0) - taken
                    # Its predecessor's preemptible workers leave with it.
                    if unheld + preemptible - replaced.get(resource, 0) - taken > 0:
                        evicting = evicting or resource
                mix[resource] = max(
                    min(available // per_worker, wanted - sum(mix.values())), 0
                )
            available = sum(mix.values())
            if per_worker == 1 and not available and evicting and guaranteed:
                # One guaranteed worker, and no more, may evict a preemptible one.
                mix[evicting] = available = 1
            if least > available:
                log.info(
                    "refused %s %d workers of %d GPUs: %d available, %s free",
                    name,
                    least,
                    per_worker,
                    available,
                    free,
                )
                gpus = "a GPU" if per_worker == 1 else f"{per_worker} GPUs"
                smallest = dataclasses.replace(
                    shape, cpus="1", ram=str(WORKER_MEMORY_GB_MIN)
                )
                smaller = (
                    f"ask for smaller workers with {CPUS_METADATA} and {RAM_METADATA}, or "
                    if room is not None
                    and free is not None
                    and sum(g[0] for g in room.free_gpus(smallest).values())
                    > sum(g[0] for g in free.values())
                    else ""
                )
                fewer = (
                    f"ask for fewer with {WORKERS_METADATA}, for those that are free with {MOST_METADATA}, or "
                    if least > 1
                    else ""
                )
                raise Refused(
                    grpc.StatusCode.RESOURCE_EXHAUSTED,
                    f"Your Ray cluster asks for {least} workers with {gpus} of {shape.memory} GB or more, {shape.cpus} CPU cores and {shape.ram} GB of memory each, and Ray clusters can take {available} more now: {fewer}{smaller}try again later.",
                )
            log.info(
                "admitted %s with %d of %d workers, guaranteed=%s",
                name,
                available,
                wanted,
                guaranteed,
            )
            self.grants[name] = (
                {resource: workers * per_worker for resource, workers in mix.items()},
                now + GRANT_S,
                user.holder if guaranteed else "",
            )
            return mix, guaranteed

    async def own_cluster(self, request: web.Request) -> web.Response:
        """The caller's own cluster: read, started in the shape of the headers, or stopped."""
        try:
            user, shape = await self.caller(
                {key.lower(): value for key, value in request.headers.items()}
            )
            if request.method == "POST":
                await self.cluster_for(user, shape)
            cluster = await self.cluster(user.cluster)
            if not live(cluster):
                if request.method == "DELETE":
                    raise Refused(grpc.StatusCode.NOT_FOUND, "You have no Ray cluster.")
                return web.json_response({"exists": False})
            refuse_others(cluster, user)
            if request.method == "DELETE":
                if request.query.get("force") != "true" and await self.busy(cluster):
                    raise Refused(
                        grpc.StatusCode.FAILED_PRECONDITION,
                        "Your Ray cluster runs tasks or jobs: wait for them, or stop it anyway.",
                    )
                await self.delete(user.cluster, REMOVED_BY_USER)
                self.last_used.pop(user.cluster, None)
                return web.json_response({"exists": False})
            status = cluster.get("status") or {}
            shape = cluster_shape(cluster)
            return web.json_response(
                {
                    "exists": True,
                    "name": user.cluster,
                    "ready": head_ready(cluster),
                    "busy": await self.busy(cluster),
                    "workers": int(shape.workers or 0),
                    "workers_ready": int(status.get("readyWorkerReplicas") or 0),
                    "min_gpu_memory_gb": float(shape.memory),
                    "gpus_per_worker": int(shape.per_worker),
                    "cpus_per_worker": shape.cpus,
                    "ram_per_worker_gb": shape.ram,
                    "environment": shape.env,
                }
            )
        except Refused as e:
            text = e.text.removesuffix(".")
            return web.Response(status=HTTP_STATUS[e.code], reason=text, text=text)

    async def capacity(self, values: Mapping[str, str]) -> dict[str, Any]:
        """How many workers of the size `values` ask for fit now at either site, and
        the most a job there may ask for."""
        wanted = gpu_memory(values.get(MEMORY_METADATA, ""))
        at_purdue = any(f.memory >= wanted for f in FLAVORS)
        memory = requested_memory(f"{wanted:g}") if at_purdue else f"{wanted:g}"
        per_worker = (
            requested_per_worker(values.get(PER_WORKER_METADATA, ""), memory)
            if at_purdue
            else values.get(PER_WORKER_METADATA) or "1"
        )
        cpus, ram = worker_size(load_template())
        cpus = requested_size(
            CPUS_METADATA, values.get(CPUS_METADATA, ""), cpus, 1, WORKER_CPUS_MAX
        )
        ram = requested_size(
            RAM_METADATA,
            values.get(RAM_METADATA, ""),
            ram,
            WORKER_MEMORY_GB_MIN,
            WORKER_MEMORY_GB_MAX,
        )
        shape = Shape("", "1", memory, cpus, ram, per_worker, "1")
        each = int(per_worker) if whole(per_worker) else 0
        room = await self.node_room()
        free = None if room is None else room.free_gpus(shape) if each else {}
        kinds = [
            {
                "resource": f.resource,
                "memory_gb": f.memory,
                "workers_most": f.budget // each,
                "workers_free": None if free is None else free[f.resource][0] // each,
                "workers_preemptible": (
                    None if free is None else free[f.resource][1] // each
                ),
            }
            for f in shape.flavors
        ]
        return {
            "purdue": {
                "known": free is not None,
                "worker": {"cpus": int(cpus), "memory_gb": int(ram)},
                "workers_free": sum(k["workers_free"] or 0 for k in kinds),
                "workers_preemptible": sum(
                    k["workers_preemptible"] or 0 for k in kinds
                ),
                "workers_most": sum(k["workers_most"] for k in kinds),
                "kinds": kinds,
            },
            "nrp": (
                await self.nrp_capacity(wanted) if each == nrp_worker().gpus else None
            ),
        }

    async def nrp_capacity(self, memory: float) -> dict[str, Any]:
        """The workers of a job on NRP with GPUs of `memory` GB or more that fit now,
        and on empty nodes, by GPU model."""
        worker = nrp_worker()
        known = dataclasses.asdict(worker)
        try:
            models = await free_gpus(self.http, NRP_PROMETHEUS_URL, worker)
        except (ClientError, asyncio.TimeoutError, KeyError, ValueError) as e:
            log.warning("asking NRP's Prometheus: %r", e)
            return {"known": False, "worker": known}
        room = nrp_room(models, memory)
        return {
            "known": bool(models),
            "worker": known,
            "workers_free": room.workers,
            "workers_most": room.workers_empty,
            "models": [
                {
                    "model": name,
                    "memory_gb": model.memory_gb,
                    "workers": model.workers,
                }
                for name, model in sorted(models.items(), key=lambda m: -m[1].workers)
                if name and (room.models is None or name in room.models)
            ],
        }

    async def node_room(self) -> NodeRoom | None:
        """What the AF nodes have for workers; None if Prometheus does not say."""
        try:
            room = NodeRoom(
                *await asyncio.gather(
                    self.node_amounts(NODE_ALLOC_QUERY),
                    self.node_amounts(NODE_USED_QUERY),
                    self.node_amounts(NODE_USED_FOR_PREEMPTIBLE_QUERY),
                )
            )
        except (ClientError, asyncio.TimeoutError, LookupError, TypeError, ValueError):
            log.warning("Prometheus did not say how many GPUs are free")
            return None
        seen = {resource for node in room.allocatable.values() for resource in node}
        if not {GPU_METRICS[f.resource] for f in FLAVORS} <= seen:
            return None
        return room

    async def session_holds_gpu(self, pod: str) -> bool:
        """Whether a session pod holds a GPU; not, if Prometheus does not say."""
        try:
            held = await self.prometheus(session_gpus_query(pod))
        except (ClientError, asyncio.TimeoutError, LookupError, TypeError, ValueError):
            log.warning("Prometheus did not say whether %s holds a GPU", pod)
            return False
        return any(count > 0 for count in held.values())

    async def node_amounts(self, query: str) -> NodeAmounts:
        amounts: NodeAmounts = {}
        for labels, value in await self.samples(query):
            amounts.setdefault(labels["node"], {})[labels["resource"]] = value
        return amounts

    async def prometheus(self, query: str) -> dict[str, float]:
        return {labels["resource"]: v for labels, v in await self.samples(query)}

    async def samples(self, query: str) -> list[tuple[dict[str, str], float]]:
        async with self.http.get(
            f"{PROMETHEUS_URL}/api/v1/query",
            params={"query": query},
            timeout=ClientTimeout(total=5),
            raise_for_status=True,
        ) as r:
            samples = (await r.json())["data"]["result"]
        return [(s["metric"], float(s["value"][1])) for s in samples]

    async def delete(self, name: str, why: str = REMOVED_IDLE) -> None:
        # Foreground: the RayCluster outlasts its pods, so waiting it out frees the user's GPUs.
        status, _ = await self.kube(
            "DELETE", f"{RAYCLUSTERS}/{name}", {"propagationPolicy": "Foreground"}
        )
        if status not in (200, 202, 404):
            raise Refused(
                grpc.StatusCode.UNAVAILABLE,
                f"Kubernetes answered HTTP {status} deleting the Ray cluster.",
            )
        self.started.pop(name, None)
        until = time.monotonic() + GONE_S
        for client in self.clients.pop(name, set()):
            self.gone[client] = (until, why)
        channel = self.channels.pop(name, None)
        if channel is not None:
            await channel.close()

    async def wait_until_gone(self, name: str) -> None:
        deadline = time.monotonic() + START_TIMEOUT_S
        while await self.cluster(name) is not None:
            if time.monotonic() > deadline:
                raise Refused(
                    grpc.StatusCode.UNAVAILABLE,
                    "Your previous Ray cluster is still shutting down: try again in a minute.",
                )
            await asyncio.sleep(START_POLL_S)

    async def head_status(
        self, cluster: str, authorized: bool = True, keyed: str | None = None
    ) -> int | None:
        """What the head answers, with the token of `keyed`, its RayJob, or of the cluster itself."""
        try:
            async with self.http.get(
                head_url(cluster) + "/api/version",
                headers=self.cluster_auth(keyed or cluster) if authorized else {},
                timeout=ClientTimeout(total=5),
            ) as r:
                return r.status
        except (ClientError, asyncio.TimeoutError):
            return None

    async def job_owners(self) -> dict[str, str]:
        """The cluster of each RayJob that has one, and its owner's own cluster."""
        status, listing = await self.listed(RAYJOBS, MANAGED_SELECTOR)
        if status != 200:
            raise RuntimeError(f"listing Ray jobs: HTTP {status}")
        owners = {}
        for job in listing.get("items", []):
            cluster = (job.get("status") or {}).get("rayClusterName")
            owner = (job["metadata"].get("labels") or {}).get(OWNER_LABEL)
            if cluster and owner:
                owners[cluster] = owner
        return owners

    async def reap_idle(self) -> None:
        status, listing = await self.listed(RAYCLUSTERS, MANAGED_SELECTOR)
        if status != 200:
            log.warning("listing Ray clusters: HTTP %s", status)
            return
        now = time.monotonic()
        for cluster in listing.get("items", []):
            name = cluster["metadata"]["name"]
            if (cluster["metadata"].get("labels") or {}).get(FROM_CRD) == "RayJob":
                continue
            try:
                # Busy or not: its workers hold GPUs for work that waits on the rest.
                if unprovisioned(cluster, time.time()):
                    await self.delete(name, REMOVED_UNPROVISIONED)
                    self.last_used.pop(name, None)
                    self.never_started[name] = REMOVED_UNPROVISIONED
                    log.info("deleted %s: its workers did not all start", name)
                # Its idle clock starts when its last task or job ends, or its last call does.
                elif await self.busy(cluster):
                    self.last_used[name] = now
                # A cluster first seen here (the gateway restarted) starts its idle clock now.
                elif now - self.last_used.setdefault(name, now) >= IDLE_TIMEOUT_S:
                    await self.delete(name)
                    self.last_used.pop(name, None)
                    log.info("deleted idle %s", name)
            except Exception:
                log.exception("checking %s", name)

    async def reap_jobs(self) -> None:
        """Remove a RayJob no job was submitted to in time, and a job's record once
        kept long enough; free an ended job's GPUs; stop a job without the workers
        it needs to start in time."""
        status, listing = await self.listed(RAYJOBS, MANAGED_SELECTOR)
        if status != 200:
            log.warning("listing Ray jobs: HTTP %s", status)
            return
        now = time.time()
        # An upload no submission followed in time waits for nothing: submission() replaces it.
        fresh = time.monotonic() - START_TIMEOUT_S
        waited_for = {w.name for w in self.waiting.values() if w.since > fresh}
        for job in listing.get("items", []):
            metadata = job["metadata"]
            name = metadata["name"]
            state = job.get("status") or {}
            try:
                created = datetime.fromisoformat(
                    metadata["creationTimestamp"]
                ).timestamp()
                if metadata.get("deletionTimestamp"):
                    continue
                # The gateway sets jobId as it submits the job.
                submission = job["spec"].get("jobId")
                if not submission:
                    if name not in waited_for and now - created >= 2 * START_TIMEOUT_S:
                        await self.delete_rayjob(name)
                        log.info("deleted %s: no job was submitted to it", name)
                elif not state.get("jobStatus"):
                    await self.follow_on_head(job, submission, created, now)
                elif job_ended(job):
                    await self.free_workers(job, state.get("rayClusterName"))
                    ended = epoch_ms(state.get("endTime"))
                    if ended is not None and now - ended / 1000 >= JOB_RECORD_S:
                        await self.delete_rayjob(name)
                        log.info("deleted the record of %s", name)
            except Exception:
                log.exception("checking %s", name)

    async def follow_on_head(
        self, job: dict[str, Any], submission: str, created: float, now: float
    ) -> None:
        """A submitted job KubeRay does not follow yet, as it does only once every
        pod of its cluster runs: free its workers once its head says it ended, which
        lets KubeRay follow it to its end; remove it if its head never ran it; stop
        it if fewer workers than it starts with are up in time."""
        name = job["metadata"]["name"]
        head = (job.get("status") or {}).get("rayClusterName")
        cluster = await self.cluster(head) if head else None
        if not head or not live(cluster):
            if now - created >= JOB_RECORD_S:
                await self.delete_rayjob(name)
                log.info("deleted the record of %s, which has no cluster", name)
            return
        state = await self.head_job_status(head, name, submission)
        if state in ("SUCCEEDED", "FAILED", "STOPPED"):
            await self.free_workers(job, head)
        elif state == "" and now - created >= 2 * START_TIMEOUT_S:
            await self.delete_rayjob(name)
            log.info("deleted %s: its head runs no job %s", name, submission)
        elif state and unprovisioned(cluster, now):
            least = job["metadata"]["annotations"].get(LEAST_ANNOTATION) or 1
            up = (cluster.get("status") or {}).get("readyWorkerReplicas") or 0
            if int(up) < int(least):
                await self.stop_unprovisioned(job, head)

    async def head_job_status(
        self, head: str, keyed: str, submission: str
    ) -> str | None:
        """The job's status as its head says; "" if the head has no such job, None if it does not answer."""
        try:
            async with self.http.get(
                f"{head_url(head)}/api/jobs/{submission}",
                headers=self.cluster_auth(keyed),
                timeout=ClientTimeout(total=10),
            ) as r:
                if r.status == 404:
                    return ""
                r.raise_for_status()
                return str((await r.json()).get("status") or "")
        except (ClientError, asyncio.TimeoutError, ValueError):
            return None

    async def free_workers(self, job: dict[str, Any], head: str | None) -> None:
        """Keep an ended job's logs, then suspend the worker groups of its cluster,
        as KubeRay's DeleteWorkers does: their GPUs go, the head stays."""
        name = job["metadata"]["name"]
        cluster = await self.cluster(head) if head else None
        if not head or not live(cluster):
            return
        await self.keep_logs(job, head)
        groups = cluster["spec"].get("workerGroupSpecs") or []
        suspend = [
            {"op": "add", "path": f"/spec/workerGroupSpecs/{i}/suspend", "value": True}
            for i, group in enumerate(groups)
            if not group.get("suspend")
        ]
        if not suspend:
            return
        status, body = await self.kube("PATCH", f"{RAYCLUSTERS}/{head}", suspend)
        if status != 200:
            log.warning("suspending the workers of %s: HTTP %s", name, status)
            return
        log.info("suspended the workers of %s: its job ended", name)

    async def keep_logs(self, job: dict[str, Any], head: str) -> None:
        """Copy the last LOG_BYTES of an ended job's logs into a ConfigMap the RayJob
        owns, while every node its driver may have run on is up."""
        metadata = job["metadata"]
        if LOGS_ANNOTATION in (metadata.get("annotations") or {}):
            return
        name = metadata["name"]
        url = f"{head_url(head)}/api/jobs/{job['spec']['jobId']}/logs/tail"
        kept = bytearray()
        try:
            async with asyncio.timeout(LOG_TIMEOUT_S):
                async with self.http.ws_connect(
                    url, headers=self.cluster_auth(name)
                ) as ws:
                    async for message in ws:
                        if message.type != WSMsgType.TEXT:
                            break
                        kept += message.data.encode()
                        if len(kept) > 2 * LOG_BYTES:
                            del kept[:-LOG_BYTES]
        except WSServerHandshakeError as e:
            log.warning("keeping the logs of %s: HTTP %s", name, e.status)
            return
        except (ClientError, asyncio.TimeoutError) as e:
            log.warning("keeping the logs of %s: %s", name, type(e).__name__)
            return
        logs = bytes(kept[-LOG_BYTES:]).decode(errors="ignore")
        if len(kept) > LOG_BYTES:
            logs = (
                f"[the first lines are cut: only the last {LOG_BYTES // 2**10} KiB are kept]\n"
                + logs.partition("\n")[2]
            )
        configmap = f"{name}-logs"
        status, _ = await self.kube(
            "POST",
            CONFIGMAPS,
            {
                "metadata": {
                    "name": configmap,
                    "labels": {
                        "app.kubernetes.io/managed-by": MANAGED_BY,
                        OWNER_LABEL: metadata["labels"][OWNER_LABEL],
                    },
                    "ownerReferences": [
                        {
                            "apiVersion": "ray.io/v1",
                            "kind": "RayJob",
                            "name": name,
                            "uid": metadata["uid"],
                        }
                    ],
                },
                "data": {"logs": logs},
            },
        )
        if status not in (201, 409):
            log.warning("keeping the logs of %s: HTTP %s", name, status)
            return
        await self.kube(
            "PATCH",
            f"{RAYJOBS}/{name}",
            {"metadata": {"annotations": {LOGS_ANNOTATION: configmap}}},
        )
        log.info("kept the logs of %s", name)

    async def stop_unprovisioned(self, job: dict[str, Any], head: str) -> None:
        """Say why on its RayJob, and stop the job on its head: the next pass finds
        it ended. KubeRay would make a deleted cluster again."""
        name = job["metadata"]["name"]
        await self.kube(
            "PATCH",
            f"{RAYJOBS}/{name}",
            {"metadata": {"annotations": {STOPPED_ANNOTATION: STOPPED_UNPROVISIONED}}},
        )
        try:
            async with self.http.post(
                f"{head_url(head)}/api/jobs/{job['spec']['jobId']}/stop",
                headers=self.cluster_auth(name),
                timeout=ClientTimeout(total=10),
                raise_for_status=True,
            ):
                pass
        except (ClientError, asyncio.TimeoutError) as e:
            log.warning("stopping %s: %s", name, type(e).__name__)
            return
        log.info("stopped %s: its workers did not start in time", name)

    async def busy(self, cluster: dict[str, Any]) -> bool:
        """A running task or job keeps a cluster; so does a ready head that did not
        answer, or answered as no Ray this gateway knows does."""
        name = cluster["metadata"]["name"]
        try:
            tasks = await self.head_get(
                name,
                "/api/v0/tasks",
                {
                    "filter_keys": "state",
                    "filter_predicates": "=",
                    "filter_values": "RUNNING",
                    "limit": "1",
                },
            )
            jobs = await self.head_get(name, "/api/jobs/")
            # A job's own process is no task: only its status tells it runs.
            return bool(tasks["data"]["result"]["result"]) or any(
                job.get("type") == "SUBMISSION"
                and job.get("status") in ("PENDING", "RUNNING")
                for job in jobs
            )
        except ClientResponseError as e:
            if e.status in (401, 403):
                # Made under another service token: nothing can reach it any more.
                return False
            return head_ready(cluster)
        # The head runs whatever Ray its environment has, whose answers may differ.
        except (ClientError, asyncio.TimeoutError, LookupError, TypeError, ValueError):
            return head_ready(cluster)

    async def head_get(
        self, cluster: str, path: str, params: dict[str, str] | None = None
    ) -> Any:
        async with self.http.get(
            head_url(cluster) + path,
            params=params,
            headers=self.cluster_auth(cluster),
            timeout=ClientTimeout(total=10),
            raise_for_status=True,
        ) as r:
            return await r.json()

    async def close(self) -> None:
        for channel in self.channels.values():
            await channel.close()
        if self.nrp is not None:
            await self.nrp.close()


class Relay(grpc.GenericRpcHandler):
    """Every call, whatever its method, relayed as a stream of raw messages."""

    def __init__(self, gateway: Gateway) -> None:
        self.gateway = gateway

    def service(
        self, handler_call_details: grpc.HandlerCallDetails
    ) -> grpc.RpcMethodHandler[bytes, bytes]:
        method = handler_call_details.method

        async def relay(
            requests: AsyncIterator[bytes],
            context: grpc.aio.ServicerContext[bytes, bytes],
        ) -> AsyncIterator[bytes]:
            async for response in self.gateway.relay(method, requests, context):
                yield response

        return grpc.stream_stream_rpc_method_handler(relay)


async def reap_forever(gateway: Gateway) -> None:
    while True:
        await asyncio.sleep(REAP_EVERY_S)
        try:
            await gateway.reap_idle()
        except Exception:
            log.exception("reaping idle Ray clusters")
        try:
            await gateway.reap_jobs()
        except Exception:
            log.exception("reaping Ray jobs")
        try:
            await gateway.reap_nrp()
        except Exception:
            log.exception("reaping Ray jobs on NRP")


def dashboard_app(gateway: Gateway) -> web.Application:
    async def nrp_gpus(request: web.Request) -> web.Response:
        """The GPUs free on NRP for Ray workers, by GPU model: public, so asked by no user."""
        try:
            models = await free_gpus(gateway.http, NRP_PROMETHEUS_URL, nrp_worker())
        except (ClientError, asyncio.TimeoutError, KeyError, ValueError) as error:
            log.warning("asking NRP's Prometheus: %r", error)
            return web.Response(status=503, text="NRP's Prometheus did not answer")
        return web.json_response(as_dict(models))

    async def capacity(request: web.Request) -> web.Response:
        """The workers of a shape that fit at either site: as public as the above."""
        try:
            return web.json_response(await gateway.capacity(request.query))
        except Refused as e:
            return web.Response(status=HTTP_STATUS[e.code], reason=e.text, text=e.text)

    app = web.Application()
    app.router.add_get("/af/nrp-gpus", nrp_gpus)
    app.router.add_get("/af/capacity", capacity)
    app.router.add_route("*", "/af/cluster", gateway.own_cluster)
    app.router.add_route("*", "/{path:.*}", gateway.handle)
    return app


def metrics_app(gateway: Gateway) -> web.Application:
    async def metrics(request: web.Request) -> web.Response:
        try:
            owners = await gateway.job_owners()
        except (ClientError, asyncio.TimeoutError, RuntimeError) as error:
            log.warning("%r", error)
            return web.Response(status=503, text="Kubernetes did not list Ray jobs")
        lines = [
            "# HELP ray_train_job_owner The owner's own cluster of each Ray job cluster.",
            "# TYPE ray_train_job_owner gauge",
            *(
                f'ray_train_job_owner{{ray_cluster="{cluster}",owner="{owner}"}} 1'
                for cluster, owner in sorted(owners.items())
            ),
        ]
        if gateway.nrp_held is not None:
            lines += nrp_usage_lines(gateway.nrp_held)
        return web.Response(text="\n".join(lines) + "\n")

    app = web.Application()
    app.router.add_get("/metrics", metrics)
    return app


async def serve() -> None:
    kube_tls = ssl.create_default_context(cafile=str(SERVICE_ACCOUNT / "ca.crt"))
    async with (
        # Unlimited: a relayed log tail holds its connection for as long as its job runs.
        ClientSession(connector=TCPConnector(limit=0)) as http,
        ClientSession(
            connector=TCPConnector(ssl=kube_tls), timeout=API_TIMEOUT
        ) as kube,
    ):
        nrp = bucket = None
        if NRP_KUBECONFIG.exists() and nrp_jobs.bucket_name():
            nrp = nrp_jobs.NrpApi(NRP_KUBECONFIG)
            bucket = nrp_jobs.Bucket(nrp_jobs.bucket_name())
        gateway = Gateway(http, kube, SERVICE_TOKEN_FILE, nrp, bucket)
        server = grpc.aio.server(options=GRPC_OPTIONS)
        server.add_generic_rpc_handlers((Relay(gateway),))
        server.add_insecure_port(f"0.0.0.0:{CLIENT_PORT}")
        await server.start()
        # Within the pod's grace period, open log tails or not.
        dashboard = web.AppRunner(
            dashboard_app(gateway), access_log=None, shutdown_timeout=5
        )
        await dashboard.setup()
        await web.TCPSite(dashboard, "0.0.0.0", DASHBOARD_PORT).start()
        metrics = web.AppRunner(metrics_app(gateway), access_log=None)
        await metrics.setup()
        await web.TCPSite(metrics, "0.0.0.0", METRICS_PORT).start()
        try:
            await reap_forever(gateway)
        finally:
            await server.stop(None)
            await dashboard.cleanup()
            await metrics.cleanup()
            await gateway.close()


async def until_changed(path: Path, running: bytes) -> None:
    """Return once kubelet has swapped other content than `running` into the mounted ConfigMap."""
    while path.read_bytes() == running:
        await asyncio.sleep(CODE_POLL_S)
    log.info("%s changed: exiting, for the container to restart on it", path)


def code_files() -> list[Path]:
    """This file and the modules beside it that it imports: the code the gateway runs.

    Python imports them from the directory behind the ConfigMap's links, which
    kubelet deletes at every swap, so each is watched at its path beside this file.
    """
    here = CODE.resolve().parent
    beside = {CODE}
    for module in list(sys.modules.values()):
        file = getattr(module, "__file__", None)
        if file and Path(file).resolve().parent == here:
            beside.add(CODE.with_name(Path(file).name))
    return sorted(beside)


async def main() -> None:
    """Serve until SIGTERM, which Python as a container's PID 1 would otherwise ignore,
    or until its code or its settings change."""
    serving = asyncio.ensure_future(serve())
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, serving.cancel)
    changed = [
        asyncio.ensure_future(until_changed(path, path.read_bytes()))
        for path in (*code_files(), CONFIG_FILE)
    ]
    for change in changed:
        change.add_done_callback(lambda _: serving.cancel())
    with contextlib.suppress(asyncio.CancelledError):
        await serving
    for change in changed:
        change.cancel()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    asyncio.run(main())
