"""Tests for apps/ray-train/gateway.py against fake JupyterHub, Kubernetes and Ray heads.

What the isolation rests on: a call, of Ray Client's or of the Jobs API's, is
resolved to a user only by the Hub, or to a workload account only by its
declaration, it reaches that user's cluster and no other, the cluster runs as
the user's LDAP account or as the account's IDs, and a head only ever sees its
own derived token, never a session's.
"""

import asyncio
import copy
import dataclasses
import json
import logging
import os
import re
import signal
import socket
import ssl
import sys
import time
import types
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import grpc
import pytest
import yaml
from aiohttp import (
    ClientConnectionError,
    ClientSession,
    WSMsgType,
    WSServerHandshakeError,
    web,
)
from aiohttp.test_utils import TestServer
from common import (
    REFUSED_ACCOUNTS,
    REPO,
    account,
    load_script,
    mount_configmap,
    sample,
)
from yarl import URL

gw = load_script(REPO / "apps" / "ray-train" / "gateway.py", "ray_train_gateway")
nrp_gpus = sys.modules["nrp_gpus"]

TEMPLATE = REPO / "apps" / "ray-train" / "raycluster.yaml"
SERVICE_TOKEN = "service-token"
# session token -> (JupyterHub name, AF id of the running session, or None)
SESSIONS = {
    "session-a": ("user-a", 7),
    "session-b": ("user-b-cern", 42),
    "session-idle": ("user-c-fnal", None),
    "session-named-like-an-account": ("demo-workload", 11),
    "session-with-a-colon": ("account:demo-workload", 13),
}
# service token -> the name of the Hub service it belongs to
SERVICES = {"metrics-token": "prometheus"}
# Users the fake Hub was asked about
LOOKUPS = []
# The offsets of the pages of users the fake Hub was asked for
LISTINGS = []
LDAP = {"user-a": (5001, 500), "paf0042": (6042, 600)}
# A workload account (apps/dask-gateway/README.md#workload-accounts) and its token.
WORKLOAD_TOKEN = "workload-token"
WORKLOAD = account(token=WORKLOAD_TOKEN)
# The name a Hub user demo-workload's would have, by which the dashboards name its user.
WORKLOAD_CLUSTER = "ray-train-demo-workload"
WORKLOAD_ENV = "/demo-workload/run/jfc/.pixi/envs/default"
ENV_A = "/work/users/user-a/proj/.pixi/envs/default"
T4 = "nvidia.com/gpu"
SLICE = "nvidia.com/mig-1g.5gb"
SLICE_METRIC = "nvidia_com_mig_1g_5gb"
# The heads' own, whatever a test makes of the gateway's.
HeadWebSocket = web.WebSocketResponse
ENV_B = "/depot/cms/users/user-a/other"
# Ray Client methods: a unary call, a stream, and one the fake head refuses.
PING = "/ray.rpc.RayletDriver/ClusterInfo"
DATAPATH = "/ray.rpc.RayletDataStreamer/Datapath"
FAILING = "/ray.rpc.RayletDriver/GetObject"
LOGS = "/ray.rpc.RayletLogStreamer/Logstream"
# The setting each keyword of call() and job_headers() sets.
SETTINGS = {
    "env_path": gw.ENV_METADATA,
    "gpus": gw.WORKERS_METADATA,
    "most": gw.MOST_METADATA,
    "memory": gw.MEMORY_METADATA,
    "cpus": gw.CPUS_METADATA,
    "ram": gw.RAM_METADATA,
    "per_worker": gw.PER_WORKER_METADATA,
    "site": gw.SITE_METADATA,
    "inputs": gw.INPUTS_METADATA,
    "output": gw.OUTPUT_METADATA,
}


def stamp(seconds_ago=0):
    """A Kubernetes timestamp."""
    return datetime.fromtimestamp(time.time() - seconds_ago, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def free_port():
    """An address nothing listens on."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def hub_app():
    async def whoami(request):
        _, _, token = request.headers.get("Authorization", "").partition(" ")
        if token == "hub-down":
            return web.json_response({}, status=500)
        if token in SERVICES:
            return web.json_response({"kind": "service", "name": SERVICES[token]})
        if token not in SESSIONS:
            return web.json_response({}, status=403)
        return web.json_response({"kind": "user", "name": SESSIONS[token][0]})

    async def user(request):
        if request.headers.get("Authorization") != f"token {SERVICE_TOKEN}":
            return web.json_response({}, status=403)
        name = request.match_info["name"]
        LOOKUPS.append(name)
        (af_id,) = [i for n, i in SESSIONS.values() if n == name]
        servers = (
            {} if af_id is None else {"": {"state": {"pod_name": f"purdue-af-{af_id}"}}}
        )
        return web.json_response({"name": name, "servers": servers})

    async def users(request):
        if request.headers.get("Authorization") != f"token {SERVICE_TOKEN}":
            return web.json_response({}, status=403)
        assert request.headers["Accept"] == "application/jupyterhub-pagination+json"
        offset = int(request.query["offset"])
        LISTINGS.append(offset)
        names = sorted(name for name, _ in SESSIONS.values())
        # Pages smaller than asked for, as a Hub's page limit makes them.
        following = offset + 2 < len(names)
        return web.json_response(
            {
                "items": [{"name": n} for n in names[offset : offset + 2]],
                "_pagination": {
                    "offset": offset,
                    "limit": 2,
                    "total": len(names),
                    "next": {"offset": offset + 2, "limit": 2} if following else None,
                },
            }
        )

    app = web.Application()
    app.router.add_get("/hub/api/user", whoami)
    app.router.add_get("/hub/api/users", users)
    app.router.add_get("/hub/api/users/{name}", user)
    return app


# The suffix KubeRay adds to a RayJob's name to name its cluster.
JOB_SUFFIX = "-abcde"


def selected(request, items):
    """The items with the label of the request's labelSelector, if it has one."""
    wanted = request.query.get("labelSelector")
    if not wanted:
        return items
    key, _, value = wanted.partition("=")
    return [i for i in items if i["metadata"]["labels"].get(key) == value]


class FakeKube:
    def __init__(self):
        self.clusters = {}
        # RayJobs, each with its cluster, as KubeRay creates it
        self.jobs = {}
        # RayClusters the gateway patched, once for each patch
        self.cluster_patches = []
        # Geddes batch Jobs: those that copy a job on NRP's data
        self.batch = {}
        self.secrets = {}
        self.configmaps = {}
        self.fail_get = False
        self.fail_list = False
        self.reject_create = False
        self.reject_secret = False
        # Whether Kubernetes refuses to change a RayJob
        self.reject_patch = False
        # Clusters and RayJobs whose deletion Kubernetes refuses
        self.reject_delete = set()
        # Clusters another call is creating, absent to a GET and present to a POST:
        # name -> the environment that call asks for, or None if it deletes the cluster again.
        self.racing = {}
        # Clusters being deleted: name -> the GETs that still find them.
        self.linger = {}
        # uid -> name of each cluster whose head pod is up, and the most there ever were.
        self.pods = {}
        self.most_pods = 0
        self.created = 0

    def app(self):
        def stored(body):
            self.created += 1
            name = body["metadata"]["name"]
            body["metadata"]["uid"] = f"uid-{name}-{self.created}"
            self.clusters[name] = body
            self.pods[body["metadata"]["uid"]] = name
            self.most_pods = max(self.most_pods, len(self.pods))

        def removed(name):
            self.pods.pop(self.clusters.pop(name)["metadata"]["uid"])

        def getter(store, failing=lambda: False):
            async def get(request):
                name = request.match_info["name"]
                if failing():
                    return web.json_response({}, status=500)
                if name not in store:
                    return web.json_response({"message": "not found"}, status=404)
                return web.json_response(store[name])

            return get

        def creator(store, rejected=lambda: False):
            async def create(request):
                body = await request.json()
                name = body["metadata"]["name"]
                if rejected():
                    return web.json_response({"message": "forbidden"}, status=403)
                if name in store:
                    return web.json_response({"message": "exists"}, status=409)
                store[name] = body
                return web.json_response(body, status=201)

            return create

        def lister(store):
            async def listing(request):
                if self.fail_list:
                    return web.json_response({}, status=500)
                return web.json_response(
                    {"items": selected(request, list(store.values()))}
                )

            return listing

        async def create(request):
            body = await request.json()
            name = body["metadata"]["name"]
            if self.reject_create:
                return web.json_response({"message": "invalid spec"}, status=422)
            if name in self.racing:
                other_env = self.racing.pop(name)
                if other_env is not None:
                    body["metadata"]["annotations"][gw.ENV_ANNOTATION] = other_env
                    stored(body)
                return web.json_response({"message": "exists"}, status=409)
            if name in self.clusters:
                return web.json_response({"message": "exists"}, status=409)
            stored(body)
            return web.json_response(body, status=201)

        async def get(request):
            name = request.match_info["name"]
            if self.fail_get:
                return web.json_response({}, status=500)
            if self.linger.get(name) == 0:
                del self.linger[name]
                removed(name)
            elif name in self.linger:
                self.linger[name] -= 1
            if name in self.racing or name not in self.clusters:
                return web.json_response({"message": "not found"}, status=404)
            return web.json_response(self.clusters[name])

        async def patch(request):
            assert request.content_type == "application/json-patch+json"
            name = request.match_info["name"]
            self.cluster_patches.append(name)
            for op in json.loads(await request.read()):
                _, spec, groups, index, field = op["path"].split("/")
                self.clusters[name][spec][groups][int(index)][field] = op["value"]
            return web.json_response(self.clusters[name])

        async def delete(request):
            name = request.match_info["name"]
            if name in self.reject_delete:
                return web.json_response({"message": "forbidden"}, status=403)
            if name not in self.clusters:
                return web.json_response({}, status=404)
            if (await request.json()).get("propagationPolicy") == "Foreground":
                # The cluster stays, marked, until its pod is gone.
                self.clusters[name]["metadata"]["deletionTimestamp"] = "now"
                self.linger.setdefault(name, 1)
            else:
                # The cluster goes at once, its pod some time later.
                del self.clusters[name]
            return web.json_response({})

        async def create_job(request):
            body = await request.json()
            name = body["metadata"]["name"]
            if self.reject_create:
                return web.json_response({"message": "invalid spec"}, status=422)
            if name in self.jobs:
                return web.json_response({"message": "exists"}, status=409)
            self.created += 1
            body["metadata"]["uid"] = f"uid-{name}-{self.created}"
            body["metadata"]["creationTimestamp"] = stamp()
            labels = body["metadata"]["labels"]
            stored(
                {
                    "metadata": {
                        "name": name + JOB_SUFFIX,
                        "labels": labels
                        | {
                            gw.FROM_CRD: "RayJob",
                            "ray.io/originated-from-cr-name": name,
                        },
                    },
                    "spec": copy.deepcopy(body["spec"]["rayClusterSpec"]),
                }
            )
            body["status"] = {
                "jobDeploymentStatus": "Running",
                "rayClusterName": name + JOB_SUFFIX,
            }
            self.jobs[name] = body
            return web.json_response(body, status=201)

        async def patch_job(request):
            name = request.match_info["name"]
            assert request.content_type == "application/merge-patch+json"
            patch = json.loads(await request.read())
            if self.reject_patch:
                return web.json_response({"message": "invalid jobId"}, status=422)
            if name not in self.jobs:
                return web.json_response({"message": "not found"}, status=404)
            annotations = self.jobs[name]["metadata"].setdefault("annotations", {})
            annotations.update(patch["metadata"]["annotations"])
            self.jobs[name]["spec"].update(patch.get("spec", {}))
            return web.json_response(self.jobs[name])

        async def delete_job(request):
            name = request.match_info["name"]
            if name in self.reject_delete:
                return web.json_response({"message": "forbidden"}, status=403)
            if name not in self.jobs:
                return web.json_response({}, status=404)
            del self.jobs[name]
            if name + JOB_SUFFIX in self.clusters:
                removed(name + JOB_SUFFIX)
            return web.json_response({})

        async def create_batch(request):
            body = await request.json()
            self.batch[body["metadata"]["name"]] = body
            return web.json_response(body, status=201)

        async def patch_batch(request):
            assert request.content_type == "application/merge-patch+json"
            self.batch[request.match_info["name"]]["spec"].update(
                json.loads(await request.read())["spec"]
            )
            return web.json_response({})

        async def delete_batch(request):
            self.batch.pop(request.match_info["name"], None)
            return web.json_response({})

        clusters = "/apis/ray.io/v1/namespaces/cms/rayclusters"
        rayjobs = "/apis/ray.io/v1/namespaces/cms/rayjobs"
        batch = "/apis/batch/v1/namespaces/cms/jobs"
        configmaps = "/api/v1/namespaces/cms/configmaps"
        app = web.Application()
        # apps/ray-train/rbac.yaml, verb for verb: a call the Role denies fails here as on Geddes.
        for method, path, handler in (
            ("POST", clusters, create),
            ("GET", clusters, lister(self.clusters)),
            ("GET", clusters + "/{name}", get),
            ("PATCH", clusters + "/{name}", patch),
            ("DELETE", clusters + "/{name}", delete),
            ("POST", rayjobs, create_job),
            ("GET", rayjobs, lister(self.jobs)),
            ("GET", rayjobs + "/{name}", getter(self.jobs, lambda: self.fail_get)),
            ("PATCH", rayjobs + "/{name}", patch_job),
            ("DELETE", rayjobs + "/{name}", delete_job),
            ("POST", batch, create_batch),
            ("GET", batch + "/{name}", getter(self.batch)),
            ("PATCH", batch + "/{name}", patch_batch),
            ("DELETE", batch + "/{name}", delete_batch),
            (
                "POST",
                "/api/v1/namespaces/cms/secrets",
                creator(self.secrets, lambda: self.reject_secret),
            ),
            ("POST", configmaps, creator(self.configmaps)),
            ("GET", configmaps + "/{name}", getter(self.configmaps)),
        ):
            app.router.add_route(method, path, handler)
        return app


class FakePrometheus:
    """The T4s of the AF nodes, and those some pod holds; the A100 slices likewise."""

    def __init__(self):
        self.up = True
        self.allocatable = 8
        self.used = 0
        # Of the used, those preemptible workers hold.
        self.preemptible = 0
        self.slices = 0
        self.slices_used = 0
        self.slices_preemptible = 0
        # CPU cores and GB of memory free on the node of the slices, and what its preemptible workers hold.
        self.slices_room = (1000, 4000)
        self.slices_evictable = (0, 0)
        # Without the series of kube-state-metrics
        self.empty = False
        # Session pod -> the GPUs it holds
        self.session_gpus = {}

    def app(self):
        async def query(request):
            if not self.up:
                return web.json_response({}, status=503)
            cores, memory = self.slices_room
            more_cores, more_memory = self.slices_evictable
            # T4s, slices, and the cores and GB of the slices' node.
            counts = {
                gw.NODE_ALLOC_QUERY: (
                    self.allocatable,
                    self.slices,
                    cores + more_cores,
                    memory + more_memory,
                ),
                gw.NODE_USED_QUERY: (
                    self.used - self.preemptible,
                    self.slices_used - self.slices_preemptible,
                    0,
                    0,
                ),
                gw.NODE_USED_FOR_PREEMPTIBLE_QUERY: (
                    self.used,
                    self.slices_used,
                    more_cores,
                    more_memory,
                ),
            }
            query = request.query["query"]
            if query not in counts:
                (pod,) = [
                    f"purdue-af-{af_id}"
                    for _, af_id in SESSIONS.values()
                    if query == gw.session_gpus_query(f"purdue-af-{af_id}")
                ]
                held = self.session_gpus.get(pod)
                result = (
                    [{"metric": {"resource": SLICE_METRIC}, "value": [0, str(held)]}]
                    if held is not None and not self.empty
                    else []
                )
                return web.json_response(
                    {"status": "success", "data": {"result": result}}
                )
            t4s, slices, cores, memory = counts[query]
            plenty = 10**6 if query == gw.NODE_ALLOC_QUERY else 0
            samples = [
                {
                    "metric": {"node": node, "resource": metric},
                    "value": [0, str(value)],
                }
                for node, metric, value in (
                    ("paf-a00", "nvidia_com_gpu", t4s),
                    ("paf-a00", "cpu", plenty),
                    ("paf-a00", "memory", plenty * 2**30),
                    ("geddes-g001", "nvidia_com_mig_1g_5gb", slices),
                    ("geddes-g001", "cpu", cores),
                    ("geddes-g001", "memory", memory * 2**30),
                )
            ]
            result = [] if self.empty else samples
            return web.json_response({"status": "success", "data": {"result": result}})

        app = web.Application()
        app.router.add_get("/api/v1/query", query)
        return app


class FakeHeads:
    """Every user's Ray head: a dashboard at /<cluster>/... that accepts only its
    own token, and one Ray Client server standing in for all of them."""

    def __init__(self):
        self.up = True
        # A head whose Ray predates token authentication serves anyone.
        self.open = False
        self.down_checks = 0
        # cluster -> its running tasks
        self.running = {}
        # Clusters whose task listing comes back in a shape no Ray gives
        self.malformed = set()
        # (method, metadata) of every call a head's Ray Client server took
        self.calls = []
        # Holds back a log stream's second line.
        self.more_logs = asyncio.Event()
        # cluster -> its jobs, as the Jobs API lists them
        self.jobs = {}
        # (cluster, package) -> what was uploaded
        self.packages = {}
        # (cluster, method, raw path, headers, body) of every call to a dashboard but the gateway's checks
        self.seen = []
        # Holds back a log tail's second line.
        self.more_lines = asyncio.Event()

    def dashboards(self):
        @web.middleware
        async def check(request, handler):
            if not self.up:
                raise web.HTTPServiceUnavailable()
            cluster = request.match_info.get("cluster", "")
            token = request.headers.get("Authorization", "")
            # A RayJob's cluster takes the RayJob's token.
            keyed = cluster.removesuffix(JOB_SUFFIX)
            expected = f"Bearer {gw.cluster_token(SERVICE_TOKEN, keyed)}"
            if not self.open and token != expected:
                raise web.HTTPUnauthorized()
            checks = ("/api/version", "/api/v0/tasks", "/api/jobs/")
            if not (request.method == "GET" and request.path.endswith(checks)):
                body = await request.read()
                self.seen.append(
                    (
                        cluster,
                        request.method,
                        request.rel_url.raw_path_qs,
                        dict(request.headers),
                        body,
                    )
                )
            return await handler(request)

        async def version(request):
            if self.down_checks:
                self.down_checks -= 1
                raise web.HTTPServiceUnavailable()
            return web.json_response({"version": "4", "ray_version": "2.58.0"})

        async def tasks(request):
            assert (request.query["filter_keys"], request.query["filter_values"]) == (
                "state",
                "RUNNING",
            )
            if request.match_info["cluster"] in self.malformed:
                return web.json_response({})
            running = self.running.get(request.match_info["cluster"], [])
            limit = int(request.query["limit"])
            listing = {"total": len(running), "result": running[:limit]}
            return web.json_response({"result": True, "data": {"result": listing}})

        def found(request):
            cluster = request.match_info["cluster"]
            return {j["submission_id"]: j for j in self.jobs.get(cluster, [])}

        async def list_jobs(request):
            return web.json_response(self.jobs.get(request.match_info["cluster"], []))

        async def submit(request):
            submitted = await request.json()
            return web.json_response(
                {"submission_id": submitted.get("submission_id") or "raysubmit_1"}
            )

        async def job(request):
            submission = request.match_info["job"]
            if submission not in found(request):
                return web.Response(status=404, text=f"Job {submission} does not exist")
            return web.json_response(found(request)[submission])

        async def stop(request):
            return web.json_response(
                {"stopped": request.match_info["job"] in found(request)}
            )

        async def package(request):
            key = (request.match_info["cluster"], request.match_info["package"])
            if request.method == "PUT":
                self.packages[key] = await request.read()
                return web.Response()
            return web.Response(status=200 if key in self.packages else 404)

        async def tail(request):
            submission = request.match_info["job"]
            if submission not in found(request):
                return web.Response(status=404, text=f"Job {submission} does not exist")
            ws = HeadWebSocket()
            await ws.prepare(request)
            await ws.send_str("line 1\n")
            if found(request)[submission].get("binary"):
                await ws.send_bytes(b"not a line")
            # A job that ended has written its last line.
            if found(request)[submission]["status"] == "RUNNING":
                await self.more_lines.wait()
            await ws.send_str("line 2\n")
            await ws.close()
            return ws

        # As Ray's: working_dir uploads may reach 100 MiB.
        app = web.Application(middlewares=[check], client_max_size=100 * 2**20)
        app.router.add_get("/{cluster}/api/version", version)
        app.router.add_get("/{cluster}/api/v0/tasks", tasks)
        app.router.add_get("/{cluster}/api/jobs/", list_jobs)
        app.router.add_post("/{cluster}/api/jobs/", submit)
        app.router.add_get("/{cluster}/api/jobs/{job}", job)
        app.router.add_get("/{cluster}/api/jobs/{job}/logs/tail", tail)
        app.router.add_post("/{cluster}/api/jobs/{job}/stop", stop)
        app.router.add_route("*", "/{cluster}/api/packages/gcs/{package}", package)
        return app

    def client_server(self):
        calls, more_logs = self.calls, self.more_logs

        class Handler(grpc.GenericRpcHandler):
            def service(self, details):
                method = details.method

                async def answer(requests, context):
                    calls.append((method, dict(context.invocation_metadata())))
                    if method == FAILING:
                        # Refusing ahead of the request races the relay's write of it, which grpc reports as INTERNAL.
                        await anext(requests, None)
                        await context.abort(grpc.StatusCode.NOT_FOUND, "no such object")
                    if method == LOGS:
                        yield b"log 1"
                        await more_logs.wait()
                        yield b"log 2"
                        return
                    async for request in requests:
                        yield b"echo:" + request

                return grpc.stream_stream_rpc_method_handler(answer)

        server = grpc.aio.server()
        server.add_generic_rpc_handlers((Handler(),))
        return server


@pytest.fixture
async def env(monkeypatch, tmp_path):
    LOOKUPS.clear()
    LISTINGS.clear()
    kube, heads, prometheus = FakeKube(), FakeHeads(), FakePrometheus()
    servers = [
        TestServer(hub_app()),
        TestServer(kube.app()),
        TestServer(heads.dashboards()),
        TestServer(prometheus.app()),
    ]
    for server in servers:
        await server.start_server()
    hub, kube_server, dashboards, prometheus_server = servers
    monkeypatch.setattr(
        gw, "PROMETHEUS_URL", str(prometheus_server.make_url("")).rstrip("/")
    )
    client_server = heads.client_server()
    client_port = client_server.add_insecure_port("127.0.0.1:0")
    await client_server.start()
    (tmp_path / "token").write_text("sa-token")
    accounts = tmp_path / "af-accounts"
    accounts.mkdir()
    mount_configmap(accounts, "1", {"demo-workload.yaml": yaml.safe_dump(WORKLOAD)})
    monkeypatch.setattr(gw, "ACCOUNTS_DIR", accounts)
    token_file = tmp_path / "hub-token"
    token_file.write_text(SERVICE_TOKEN + "\n")
    monkeypatch.setattr(gw, "HUB_API", str(hub.make_url("/hub/api")))
    monkeypatch.setattr(gw, "KUBE_API", str(kube_server.make_url("")).rstrip("/"))
    monkeypatch.setattr(gw, "SERVICE_ACCOUNT", tmp_path)
    monkeypatch.setattr(gw, "START_TIMEOUT_S", 5)
    monkeypatch.setattr(gw, "LOG_TIMEOUT_S", 2)
    monkeypatch.setattr(gw, "START_POLL_S", 0)
    monkeypatch.setattr(gw, "ldap_ids", lambda account: LDAP[account])
    dashboards_url = str(dashboards.make_url("")).rstrip("/")
    monkeypatch.setattr(gw, "head_url", lambda cluster: f"{dashboards_url}/{cluster}")
    monkeypatch.setattr(
        gw, "client_address", lambda cluster: f"127.0.0.1:{client_port}"
    )

    async with (
        ClientSession() as http,
        ClientSession() as kube_http,
        ClientSession() as session,
    ):
        gateway = gw.Gateway(http, kube_http, token_file)
        server = grpc.aio.server(options=gw.GRPC_OPTIONS)
        server.add_generic_rpc_handlers((gw.Relay(gateway),))
        port = server.add_insecure_port("127.0.0.1:0")
        await server.start()
        channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
        dashboard = TestServer(gw.dashboard_app(gateway))
        await dashboard.start_server()
        yield SimpleNamespace(
            channel=channel,
            dashboard=str(dashboard.make_url("")).rstrip("/"),
            session=session,
            gateway=gateway,
            kube=kube,
            heads=heads,
            prometheus=prometheus,
            token_file=token_file,
            accounts=accounts,
        )
        await dashboard.close()
        await channel.close()
        await server.stop(None)
        await gateway.close()
    await client_server.stop(None)
    for server in servers:
        await server.close()


def settings(**asked):
    """The settings the keywords of SETTINGS name, as headers or metadata."""
    return {SETTINGS[key]: value for key, value in asked.items() if value is not None}


async def call(
    env, token="session-a", method=PING, messages=(b"ping",), client="client-1", **asked
):
    """A Ray Client call from a session, as the stream of raw messages the gateway sees."""
    metadata = [("client_id", client), *settings(**asked).items()]
    if token is not None:
        metadata.append(("authorization", f"Bearer {token}"))
    responses = env.channel.stream_stream(method)(iter(messages), metadata=metadata)
    return [response async for response in responses]


async def refused(env, **kwargs):
    with pytest.raises(grpc.aio.AioRpcError) as e:
        await call(env, **kwargs)
    return e.value.code()


def job_headers(token="session-a", **asked):
    headers = settings(**asked)
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return headers


async def job_call(env, method="GET", path="/api/jobs/", body=None, **kwargs):
    """A call of JobSubmissionClient's from a session: its status, reason and body."""
    async with env.session.request(
        method, env.dashboard + path, data=body, headers=job_headers(**kwargs)
    ) as r:
        return r.status, r.reason, await r.read()


async def submit(env, **kwargs):
    return await job_call(
        env,
        "POST",
        "/api/jobs/",
        json.dumps({"entrypoint": "python train.py"}),
        **kwargs,
    )


def running_job(submission="raysubmit_1", **fields):
    return {
        "type": "SUBMISSION",
        "submission_id": submission,
        "status": "RUNNING",
    } | fields


def rayjob(env, submission=None):
    """The RayJob of `submission`, or the one RayJob there is."""
    if submission is None:
        (job,) = env.kube.jobs.values()
        return job
    (job,) = (j for j in env.kube.jobs.values() if j["spec"]["jobId"] == submission)
    return job


def job_cluster(env, submission=None):
    return rayjob(env, submission)["metadata"]["name"] + JOB_SUFFIX


async def submitted(env, **kwargs):
    """Submit a job; its submission ID."""
    status, _, body = await submit(env, **kwargs)
    assert status == 200, body
    return json.loads(body)["submission_id"]


def kuberay_reports(env, submission, **status):
    """KubeRay's status of the job's RayJob, as it updates it from the job's head."""
    rayjob(env, submission)["status"].update(status)


def head_pod(env, name="ray-train-user-a"):
    return env.kube.clusters[name]["spec"]["headGroupSpec"]["template"]["spec"]


def head_env(env, name="ray-train-user-a"):
    (container,) = head_pod(env, name)["containers"]
    return {v["name"]: v["value"] for v in container["env"]}


def cluster_env(env, name="ray-train-user-a"):
    return env.kube.clusters[name]["metadata"]["annotations"][gw.ENV_ANNOTATION]


def cluster_spec(env, name="ray-train-user-a"):
    return env.kube.clusters[name]["spec"]


def workers(env, name="ray-train-user-a"):
    """The worker that keeps its GPU."""
    return cluster_spec(env, name)["workerGroupSpecs"][0]


def preemptible(env, name="ray-train-user-a"):
    """The workers that give their GPUs up to pods of the default priority."""
    (group,) = cluster_spec(env, name)["workerGroupSpecs"][1:]
    return group


def gpus(env, name="ray-train-user-a"):
    """The workers of each group, by its name, and the GPU resource of each."""
    held = {}
    for group in cluster_spec(env, name)["workerGroupSpecs"]:
        (container,) = group["template"]["spec"]["containers"]
        (resource,) = (r for r in container["resources"]["limits"] if "nvidia" in r)
        assert container["resources"]["requests"][resource] == 1
        held[group["groupName"]] = (group["replicas"], resource)
    return held


def gpus_of(env, name="ray-train-user-a"):
    """The GPUs the cluster's workers hold of each resource."""
    return gw.held_gpus(env.kube.clusters[name])


def counts(group):
    return group["replicas"], group["minReplicas"], group["maxReplicas"]


def live(env):
    """The clusters not being deleted."""
    return {
        name
        for name, cluster in env.kube.clusters.items()
        if not cluster["metadata"].get("deletionTimestamp")
    }


def idle(env, *clusters):
    long_ago = time.monotonic() - gw.IDLE_TIMEOUT_S - 1
    env.gateway.last_used.update(dict.fromkeys(clusters, long_ago))


def provisioning(env, name="ray-train-user-a", age=0.0, provisioned="False"):
    """The cluster as KubeRay reports it `age` seconds in, its pods not all ready yet."""
    cluster = env.kube.clusters[name]
    cluster["metadata"]["creationTimestamp"] = stamp(age)
    cluster["status"] = {
        "conditions": [
            {"type": "HeadPodReady", "status": "True"},
            {"type": "RayClusterProvisioned", "status": provisioned},
        ]
    }


def scraped(env):
    """Prometheus has seen every admitted cluster's pods."""
    env.gateway.grants.clear()


async def test_a_call_without_a_token_is_refused(env):
    assert await refused(env, token=None) == grpc.StatusCode.UNAUTHENTICATED
    assert env.kube.clusters == {}


async def test_a_refusal_waits_for_the_calls_first_request(env):
    stream = env.channel.stream_stream(PING)()
    reading = asyncio.ensure_future(stream.read())
    await asyncio.sleep(0.1)
    assert not reading.done()
    await stream.write(b"ping")
    with pytest.raises(grpc.aio.AioRpcError) as e:
        await reading
    assert e.value.code() == grpc.StatusCode.UNAUTHENTICATED


async def test_a_call_that_sends_nothing_is_refused_once_the_wait_passes(
    env, monkeypatch
):
    monkeypatch.setattr(gw, "REFUSAL_READ_S", 0.1)
    with pytest.raises(grpc.aio.AioRpcError) as e:
        await asyncio.wait_for(env.channel.stream_stream(PING)().read(), timeout=5)
    assert e.value.code() == grpc.StatusCode.UNAUTHENTICATED


async def test_a_token_the_hub_does_not_know_is_refused(env):
    assert await refused(env, token="stolen") == grpc.StatusCode.UNAUTHENTICATED
    assert env.kube.clusters == {}


async def test_nothing_is_relayed_before_the_hub_registers_the_service(env):
    env.token_file.unlink()
    assert await refused(env) == grpc.StatusCode.UNAVAILABLE
    assert env.kube.clusters == {}


async def test_the_service_token_is_read_when_it_appears(env):
    env.token_file.unlink()
    await refused(env)
    env.token_file.write_text(SERVICE_TOKEN)
    assert await call(env) == [b"echo:ping"]


async def test_connecting_starts_the_users_cluster_as_them(env):
    assert await call(env) == [b"echo:ping"]
    cluster = env.kube.clusters["ray-train-user-a"]
    assert (
        cluster["metadata"]["labels"]["app.kubernetes.io/managed-by"] == gw.MANAGED_BY
    )
    assert cluster["spec"]["authOptions"]["secretName"] == "ray-train-user-a"
    context = head_pod(env)["securityContext"]
    assert (context["runAsUser"], context["runAsGroup"]) == (5001, 500)
    assert 100 in context["supplementalGroups"]
    assert head_env(env)["USER"] == "user-a"
    secret = env.kube.secrets["ray-train-user-a"]
    assert secret["stringData"]["auth_token"] == gw.cluster_token(
        SERVICE_TOKEN, "ray-train-user-a"
    )
    assert secret["metadata"]["ownerReferences"][0]["uid"] == cluster["metadata"]["uid"]


async def test_a_head_sees_its_own_token_and_the_clients_own_metadata(env):
    await call(env, env_path=ENV_A, gpus="2")
    ((method, metadata),) = env.heads.calls
    assert method == PING
    assert metadata["authorization"] == (
        f"Bearer {gw.cluster_token(SERVICE_TOKEN, 'ray-train-user-a')}"
    )
    assert metadata["client_id"] == "client-1"
    assert gw.ENV_METADATA not in metadata
    assert gw.WORKERS_METADATA not in metadata
    assert "session-a" not in json.dumps(metadata)


async def test_an_external_user_runs_as_their_pooled_account(env):
    await call(env, token="session-b")
    assert (
        head_pod(env, "ray-train-user-b-cern")["securityContext"]["runAsUser"] == 6042
    )
    assert head_env(env, "ray-train-user-b-cern")["USER"] == "paf0042"


async def test_a_users_session_is_looked_up_in_the_hub_once(env):
    await call(env)
    await call(env)
    assert LOOKUPS == ["user-a"]
    await call(env, token="session-b")
    assert LOOKUPS == ["user-a", "user-b-cern"]


async def test_a_user_whose_session_holds_a_gpu_gets_no_cluster(env):
    env.prometheus.session_gpus["purdue-af-7"] = 1
    assert await refused(env) == grpc.StatusCode.FAILED_PRECONDITION
    status, reason, _ = await submit(env)
    assert (status, "session holds a GPU" in reason) == (409, True)
    assert env.kube.clusters == {}
    await call(env, token="session-b")
    assert list(env.kube.clusters) == ["ray-train-user-b-cern"]


def worker_resources(env):
    (container,) = workers(env)["template"]["spec"]["containers"]
    return container["resources"]


async def test_a_worker_has_the_cores_and_memory_of_the_template(env):
    await call(env)
    template = yaml.safe_load(TEMPLATE.read_text())
    (group,) = template["spec"]["workerGroupSpecs"]
    (container,) = group["template"]["spec"]["containers"]
    assert worker_resources(env) == container["resources"]


async def test_a_worker_has_the_cores_and_memory_a_call_asks_for(env):
    await call(env, cpus="2", ram="48", gpus="2")
    for group in cluster_spec(env)["workerGroupSpecs"]:
        (container,) = group["template"]["spec"]["containers"]
        for amounts in container["resources"].values():
            assert (amounts["cpu"], amounts["memory"]) == ("2", "48Gi")
    (head,) = head_pod(env)["containers"]
    assert head["resources"]["limits"]["cpu"] != "2"


@pytest.mark.parametrize(
    "name",
    ["af-gpus", "af-n-worker", "n-workers", "env", "ram-per-worker-gb"],
)
async def test_a_setting_the_gateway_does_not_know_is_refused_with_those_it_does(
    env, name
):
    with pytest.raises(grpc.aio.AioRpcError) as e:
        await env.channel.stream_stream(PING)(
            iter([b"ping"]),
            metadata=[("authorization", "Bearer session-a"), (name, "2")],
        ).read()
    assert e.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert all(setting in e.value.details() for setting in gw.SETTINGS)
    async with env.session.post(
        env.dashboard + "/api/jobs/",
        data="{}",
        headers={"Authorization": "Bearer session-a", name.title(): "2"},
    ) as r:
        assert r.status == 400
        assert name in r.reason and all(s in r.reason for s in gw.SETTINGS)
    assert env.kube.clusters == {}


async def test_workers_have_the_gpus_a_call_asks_for_each(env):
    await call(env, gpus="2", per_worker="2")
    for group in cluster_spec(env)["workerGroupSpecs"]:
        (container,) = group["template"]["spec"]["containers"]
        assert group["replicas"] == 1
        for amounts in container["resources"].values():
            assert amounts[T4] == 2 and SLICE not in amounts
    annotations = env.kube.clusters["ray-train-user-a"]["metadata"]["annotations"]
    assert annotations[gw.WORKERS_ANNOTATION] == "2"
    assert annotations[gw.PER_WORKER_ANNOTATION] == "2"


async def test_workers_of_two_gpus_take_no_slices(env):
    env.prometheus.slices = 14
    await call(env, per_worker="2")
    assert gpus_of(env) == {T4: 2}


@pytest.mark.parametrize("per_worker", ["0", "3", "two", "1.5"])
async def test_more_gpus_a_worker_than_any_may_hold_are_refused(env, per_worker):
    assert await refused(env, per_worker=per_worker) == grpc.StatusCode.INVALID_ARGUMENT
    assert env.kube.clusters == {}


async def test_a_worker_starts_only_while_all_its_gpus_are_free(env):
    env.prometheus.used = 7
    assert await refused(env, per_worker="2") == grpc.StatusCode.RESOURCE_EXHAUSTED
    env.prometheus.used = 3
    assert (
        await refused(env, gpus="3", per_worker="2")
        == grpc.StatusCode.RESOURCE_EXHAUSTED
    )
    await call(env, gpus="2", per_worker="2")
    assert gpus_of(env) == {T4: 4}


async def test_a_worker_of_two_gpus_evicts_none(env):
    env.prometheus.used, env.prometheus.preemptible = 8, 4
    with pytest.raises(grpc.aio.AioRpcError) as e:
        await call(env, per_worker="2")
    assert e.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
    assert "Ray clusters can take 0 more" in e.value.details()


async def test_without_prometheus_every_gpu_of_a_worker_counts_against_the_budget(
    env,
):
    env.prometheus.up = False
    await call(env, gpus="3", per_worker="2")
    assert (
        await refused(env, token="session-b", gpus="2", per_worker="2")
        == grpc.StatusCode.RESOURCE_EXHAUSTED
    )
    await call(env, token="session-b", per_worker="2")


async def test_no_more_workers_than_the_gpus_allow_may_be_asked_for(env):
    assert (
        await refused(env, gpus="5", per_worker="2") == grpc.StatusCode.INVALID_ARGUMENT
    )


async def test_no_setting_reaches_a_head(env):
    await call(env, env_path=ENV_A, gpus="2", memory="5", cpus="2", ram="8")
    ((_, metadata),) = env.heads.calls
    assert not gw.SETTINGS & set(metadata)


@pytest.mark.parametrize(
    "size",
    [
        {"cpus": "0"},
        {"cpus": "1.5"},
        {"cpus": str(gw.WORKER_CPUS_MAX + 1)},
        {"ram": str(gw.WORKER_MEMORY_GB_MIN - 1)},
        {"ram": str(gw.WORKER_MEMORY_GB_MAX + 1)},
        {"ram": "32Gi"},
    ],
)
async def test_a_worker_size_out_of_range_is_refused(env, size):
    assert await refused(env, **size) == grpc.StatusCode.INVALID_ARGUMENT
    assert env.kube.clusters == {}


async def test_a_call_for_another_worker_size_replaces_an_idle_cluster(env):
    await call(env)
    await call(env, cpus="4")
    assert worker_resources(env)["limits"]["cpu"] == "4"
    assert env.kube.created == 2


async def test_a_session_asking_for_no_gpu_gets_a_cluster(env):
    env.prometheus.session_gpus["purdue-af-7"] = 0
    await call(env)
    assert list(env.kube.clusters) == ["ray-train-user-a"]


async def test_a_session_gets_a_cluster_while_prometheus_does_not_say_what_it_holds(
    env,
):
    env.prometheus.session_gpus["purdue-af-7"] = 1
    env.prometheus.up = False
    await call(env)
    assert list(env.kube.clusters) == ["ray-train-user-a"]


async def test_a_session_that_holds_a_gpu_follows_and_stops_the_jobs_of_its_users_cluster(
    env,
):
    await submit(env)
    env.prometheus.session_gpus["purdue-af-7"] = 1
    env.gateway._users.clear()
    status, _, body = await job_call(env)
    assert (status, len(json.loads(body))) == (200, 1)
    assert (await submit(env))[0] == 409
    assert list(env.kube.clusters) == [job_cluster(env)]


async def test_a_user_from_outside_purdue_without_a_running_session_is_told_to_start_one(
    env,
):
    assert (
        await refused(env, token="session-idle") == grpc.StatusCode.FAILED_PRECONDITION
    )
    assert env.kube.clusters == {}


async def test_users_reach_only_their_own_cluster(env):
    await call(env, token="session-a")
    await call(env, token="session-b")
    assert [metadata["authorization"] for _, metadata in env.heads.calls] == [
        f"Bearer {gw.cluster_token(SERVICE_TOKEN, name)}"
        for name in ("ray-train-user-a", "ray-train-user-b-cern")
    ]


async def test_a_workload_account_runs_as_itself_on_cvmfs_and_its_own_volume(env):
    assert await call(env, token=WORKLOAD_TOKEN, env_path=WORKLOAD_ENV) == [
        b"echo:ping"
    ]
    assert LOOKUPS == []
    spec = cluster_spec(env, WORKLOAD_CLUSTER)
    for template in (
        spec["headGroupSpec"]["template"],
        *(group["template"] for group in spec["workerGroupSpecs"]),
    ):
        pod = template["spec"]
        context = pod["securityContext"]
        assert (context["runAsUser"], context["runAsGroup"]) == (1234, 1235)
        volumes = {v["name"]: v for v in pod["volumes"]}
        assert volumes.keys() == {*gw.ACCOUNT_KEPT_VOLUMES, "demo-workload"}
        storage = {name for name, v in volumes.items() if "emptyDir" not in v}
        assert storage == {"cvmfs", "demo-workload"}
        assert volumes["demo-workload"]["persistentVolumeClaim"] == {
            "claimName": "demo-workload"
        }
        (container,) = pod["containers"]
        assert {m["name"] for m in container["volumeMounts"]} == volumes.keys()
        assert {"name": "demo-workload", "mountPath": "/demo-workload"} in container[
            "volumeMounts"
        ]
        labels = template["metadata"]["labels"]
        assert labels["app.kubernetes.io/part-of"] == "demo-workload"
        assert labels["app"] == "ray-train-cluster"
    assert head_env(env, WORKLOAD_CLUSTER)["USER"] == "demo-workload"
    assert cluster_env(env, WORKLOAD_CLUSTER) == WORKLOAD_ENV
    assert env.heads.calls[-1][1]["authorization"] == (
        f"Bearer {gw.cluster_token(SERVICE_TOKEN, WORKLOAD_CLUSTER)}"
    )


async def test_a_workload_account_submits_jobs_that_run_as_itself(env):
    status, _, _ = await submit(env, token=WORKLOAD_TOKEN, env_path=WORKLOAD_ENV)
    assert status == 200
    assert list(env.kube.clusters) == [job_cluster(env)]
    assert runs_as(env, job_cluster(env)) == (1234, 1235)
    status, _, body = await job_call(env, token=WORKLOAD_TOKEN, env_path=WORKLOAD_ENV)
    assert (status, len(json.loads(body))) == (200, 1)
    assert [seen[0] for seen in env.heads.seen] == [job_cluster(env)]


def test_an_accounts_cluster_is_named_as_a_hub_user_of_its_name_would_be():
    for name in ("demo-workload", "0x", "a" * gw.ACCOUNT_NAME_MAX):
        user = gw.User(name=name, account=name, uid=1234, gid=1235, workload=True)
        assert user.cluster == gw.cluster_name(name) == f"ray-train-{name}"
        assert re.fullmatch("ray-train-(.+)", user.cluster)[1] == name
        assert len(user.cluster) <= gw.MAX_CLUSTER_NAME


@pytest.mark.parametrize(
    "env_path",
    [
        None,
        ENV_A,
        ENV_B,
        "/demo-workload-old/env",
        "/demo-workload/../work/env",
        "demo-workload/env",
        "/other-workload/env",
        "/eos/purdue/env",
    ],
)
async def test_a_workload_account_runs_only_an_environment_its_pods_mount(
    env, env_path
):
    assert (
        await refused(env, token=WORKLOAD_TOKEN, env_path=env_path)
        == grpc.StatusCode.INVALID_ARGUMENT
    )
    assert env.kube.clusters == {}


@pytest.mark.parametrize(
    "token, reason",
    [
        ("metrics-token", "not-a-user"),
        ("session-named-like-an-account", "account-name account=demo-workload"),
        ("session-with-a-colon", "colon"),
    ],
)
async def test_no_hub_service_and_no_hub_user_of_an_accounts_name_gets_a_cluster(
    env, token, reason, caplog
):
    with caplog.at_level(logging.WARNING, logger="ray-train-gateway"):
        assert (
            await refused(env, token=token, env_path="/cvmfs/env")
            == grpc.StatusCode.PERMISSION_DENIED
        )
        status, _, _ = await submit(env, token=token, env_path="/cvmfs/env")
    assert status == 403
    assert env.kube.clusters == {}
    assert LOOKUPS == []
    assert f"refused: reason={reason}" in caplog.text
    assert token not in caplog.text


async def test_a_hub_user_is_refused_once_an_account_of_their_name_is_declared(env):
    assert await call(env, env_path=ENV_A) == [b"echo:ping"]
    mount_configmap(
        env.accounts,
        "2",
        {
            "demo-workload.yaml": yaml.safe_dump(WORKLOAD),
            "user-a.yaml": yaml.safe_dump(account("user-a", "user-a-token")),
        },
    )
    assert await refused(env, env_path=ENV_A) == grpc.StatusCode.PERMISSION_DENIED


async def test_without_the_registry_an_account_token_is_refused(env, monkeypatch):
    monkeypatch.setattr(gw, "ACCOUNTS_DIR", env.accounts / "missing")
    assert (
        await refused(env, token=WORKLOAD_TOKEN, env_path=WORKLOAD_ENV)
        == grpc.StatusCode.UNAUTHENTICATED
    )
    assert env.kube.clusters == {}


async def test_an_account_token_follows_the_registry(env):
    await call(env, token=WORKLOAD_TOKEN, env_path=WORKLOAD_ENV)
    replaced = account(token="new-token")
    mount_configmap(env.accounts, "2", {"demo-workload.yaml": yaml.safe_dump(replaced)})
    assert (
        await refused(env, token=WORKLOAD_TOKEN, env_path=WORKLOAD_ENV)
        == grpc.StatusCode.UNAUTHENTICATED
    )
    assert await call(env, token="new-token", env_path=WORKLOAD_ENV) == [b"echo:ping"]


async def test_an_account_asks_after_its_jobs_without_naming_its_environment(env):
    status, _, _ = await submit(env, token=WORKLOAD_TOKEN, env_path=WORKLOAD_ENV)
    assert status == 200
    for path in ("/api/version", "/api/jobs/"):
        status, _, _ = await job_call(env, path=path, token=WORKLOAD_TOKEN)
        assert status == 200, path
    status, reason, _ = await submit(env, token=WORKLOAD_TOKEN)
    assert status == 400
    assert gw.DEFAULT_ENV in reason
    assert list(env.kube.clusters) == [job_cluster(env)]
    assert rayjob(env)["metadata"]["annotations"][gw.ENV_ANNOTATION] == WORKLOAD_ENV


@pytest.fixture
def namesake(monkeypatch):
    """The session token of a Hub user of the workload account's name, and their LDAP account."""
    monkeypatch.setitem(LDAP, "demo-workload", (7777, 777))
    return "session-named-like-an-account"


def runs_as(env, name):
    context = head_pod(env, name)["securityContext"]
    return context["runAsUser"], context["runAsGroup"]


async def refused_as_a_namesake(env, token, env_path="/cvmfs/env", job="raysubmit_1"):
    """Neither of a gateway's ways in reaches the cluster, whether or not it knows it."""
    for restarted in (False, True):
        if restarted:
            env.gateway.started.clear()
        assert (
            await refused(env, token=token, env_path=env_path)
            == grpc.StatusCode.PERMISSION_DENIED
        )
        status, _, body = await job_call(env, path=f"/api/jobs/{job}", token=token)
        assert status == 403
        assert job.encode() not in body


async def test_an_account_never_reaches_a_cluster_of_its_name_that_runs_as_a_person(
    env, namesake, monkeypatch, caplog
):
    monkeypatch.setattr(gw, "ACCOUNTS_DIR", env.accounts / "missing")
    assert await call(env, token=namesake, env_path="/cvmfs/env") == [b"echo:ping"]
    env.heads.jobs[WORKLOAD_CLUSTER] = [running_job("raysubmit_persons_job")]
    monkeypatch.setattr(gw, "ACCOUNTS_DIR", env.accounts)
    relayed = len(env.heads.calls)
    with caplog.at_level(logging.WARNING, logger="ray-train-gateway"):
        await refused_as_a_namesake(env, WORKLOAD_TOKEN, job="raysubmit_persons_job")
    assert len(env.heads.calls) == relayed
    assert env.kube.created == 1
    assert runs_as(env, WORKLOAD_CLUSTER) == (7777, 777)
    assert f"{WORKLOAD_CLUSTER} refused: reason=owner" in caplog.text


@pytest.mark.parametrize("env_path", ["/cvmfs/env", "/cvmfs/other-env"])
async def test_a_person_never_reaches_a_cluster_of_their_name_that_runs_as_an_account(
    env, namesake, monkeypatch, env_path
):
    assert await call(env, token=WORKLOAD_TOKEN, env_path="/cvmfs/env") == [
        b"echo:ping"
    ]
    monkeypatch.setattr(gw, "ACCOUNTS_DIR", env.accounts / "missing")
    relayed = len(env.heads.calls)
    await refused_as_a_namesake(env, namesake, env_path)
    assert len(env.heads.calls) == relayed
    assert live(env) == {WORKLOAD_CLUSTER}
    assert runs_as(env, WORKLOAD_CLUSTER) == (1234, 1235)


async def test_a_refused_namesake_leaves_the_clusters_idle_clock_alone(
    env, namesake, monkeypatch
):
    assert await call(env, token=WORKLOAD_TOKEN, env_path="/cvmfs/env") == [
        b"echo:ping"
    ]
    idle(env, WORKLOAD_CLUSTER)
    long_ago = env.gateway.last_used[WORKLOAD_CLUSTER]
    monkeypatch.setattr(gw, "ACCOUNTS_DIR", env.accounts / "missing")
    await refused_as_a_namesake(env, namesake)
    assert env.gateway.last_used[WORKLOAD_CLUSTER] == long_ago


async def test_a_user_whose_ids_changed_still_reaches_their_own_cluster(
    env, monkeypatch
):
    assert await call(env) == [b"echo:ping"]
    env.heads.jobs["ray-train-user-a"] = [running_job("raysubmit_their_job")]
    monkeypatch.setitem(LDAP, "user-a", (5002, 501))
    env.gateway._users.clear()
    env.gateway.started.clear()
    assert await call(env) == [b"echo:ping"]
    status, _, body = await job_call(env, path="/api/jobs/raysubmit_their_job")
    assert status == 200
    assert b"raysubmit_their_job" in body
    assert env.kube.created == 1


@pytest.mark.parametrize("declared", [True, False])
async def test_a_token_no_one_has_is_refused_and_logged(
    env, monkeypatch, caplog, declared
):
    """A token no declaration has goes to the Hub, as a session's does."""
    token = "0" * 64
    if not declared:
        monkeypatch.setattr(gw, "ACCOUNTS_DIR", env.accounts / "missing")
        token = WORKLOAD_TOKEN
    with caplog.at_level(logging.WARNING, logger="ray-train-gateway"):
        assert (
            await refused(env, token=token, env_path=WORKLOAD_ENV)
            == grpc.StatusCode.UNAUTHENTICATED
        )
        status, _, _ = await job_call(env, token=token)
    assert status == 401
    assert caplog.text.count("token refused: reason=unknown-token") == 2
    assert token not in caplog.text
    assert WORKLOAD["tokenSha256"] not in caplog.text
    assert env.kube.clusters == {}


async def test_a_hub_user_whose_cluster_name_is_an_accounts_is_refused(
    env, monkeypatch, caplog
):
    """A name that is no DNS label gets a hashed cluster name, which an account's may equal."""
    monkeypatch.setitem(SESSIONS, "session-some-user", ("Some.User", 21))
    name = gw.cluster_name("Some.User").removeprefix("ray-train-")
    assert name != "Some.User"
    mount_configmap(
        env.accounts, "2", {"collides.yaml": yaml.safe_dump(account(name, "c-token"))}
    )
    assert list(gw.accounts()) == [name]
    with caplog.at_level(logging.WARNING, logger="ray-train-gateway"):
        assert (
            await refused(env, token="session-some-user", env_path=ENV_A)
            == grpc.StatusCode.PERMISSION_DENIED
        )
    assert "reason=account-name account=Some.User" in caplog.text
    assert env.kube.clusters == {}
    assert LOOKUPS == []


def test_a_token_that_is_no_utf8_is_no_accounts():
    """aiohttp hands a header's bytes that are no UTF-8 on as surrogates."""
    assert gw.token_account("\udcff\udcfe") is None


async def test_a_token_that_is_no_utf8_is_no_token(env):
    url = URL(env.dashboard)
    reader, writer = await asyncio.open_connection(url.host, url.port)
    writer.write(
        b"GET /api/jobs/ HTTP/1.1\r\nHost: gateway\r\n"
        b"Authorization: Bearer \xff\xfe\r\nConnection: close\r\n\r\n"
    )
    await writer.drain()
    assert (await reader.readline()).split()[1] == b"401"
    writer.close()
    await writer.wait_closed()


def declare(directory, **files):
    for name, declared in files.items():
        (directory / name).write_text(yaml.safe_dump(declared))


@pytest.mark.parametrize("declared, reason", REFUSED_ACCOUNTS)
def test_a_declaration_that_breaks_a_rule_is_refused_and_logged(
    monkeypatch, tmp_path, caplog, declared, reason
):
    monkeypatch.setattr(gw, "ACCOUNTS_DIR", tmp_path)
    declare(tmp_path, **{"kept.yaml": WORKLOAD, "refused.yaml": declared})
    with caplog.at_level(logging.WARNING, logger="ray-train-gateway"):
        assert list(gw.accounts()) == ["demo-workload"]
    assert f"refused.yaml refused: reason={reason}" in caplog.text
    assert WORKLOAD["tokenSha256"] not in caplog.text


def test_the_longest_name_is_accepted(monkeypatch, tmp_path):
    monkeypatch.setattr(gw, "ACCOUNTS_DIR", tmp_path)
    longest = account("a" * gw.ACCOUNT_NAME_MAX)
    declare(tmp_path, **{"longest.yaml": longest})
    (name,) = gw.accounts()
    assert gw.cluster_name(name) == f"ray-train-{name}"
    assert len(gw.cluster_name(name)) == gw.MAX_CLUSTER_NAME


def test_an_unparsable_declaration_is_refused(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(gw, "ACCOUNTS_DIR", tmp_path)
    (tmp_path / "broken.yaml").write_text(
        f"name: [demo\ntokenSha256: {WORKLOAD['tokenSha256']}\n"
    )
    with caplog.at_level(logging.WARNING, logger="ray-train-gateway"):
        assert gw.accounts() == {}
    assert "broken.yaml refused: reason=unreadable" in caplog.text
    assert WORKLOAD["tokenSha256"] not in caplog.text


@pytest.mark.parametrize(
    "second",
    [
        account(token="second-token", uid=1500),
        account("second-workload", WORKLOAD_TOKEN),
    ],
)
def test_declarations_sharing_a_name_or_a_hash_are_all_refused(
    monkeypatch, tmp_path, caplog, second
):
    monkeypatch.setattr(gw, "ACCOUNTS_DIR", tmp_path)
    other = account("other-workload", "other-token")
    declare(tmp_path, **{"a.yaml": WORKLOAD, "b.yaml": second, "c.yaml": other})
    with caplog.at_level(logging.WARNING, logger="ray-train-gateway"):
        assert list(gw.accounts()) == ["other-workload"]
    assert "reason=duplicate" in caplog.text


async def test_streams_are_relayed_both_ways(env):
    replies = await call(env, method=DATAPATH, messages=(b"a", b"b", b"c"))
    assert replies == [b"echo:a", b"echo:b", b"echo:c"]


async def test_a_heads_error_comes_back_as_it_is(env):
    with pytest.raises(grpc.aio.AioRpcError) as e:
        await call(env, method=FAILING)
    assert (e.value.code(), e.value.details()) == (
        grpc.StatusCode.NOT_FOUND,
        "no such object",
    )


async def test_calls_to_a_started_cluster_skip_the_checks(env):
    await call(env)
    env.kube.fail_get = True
    assert await call(env) == [b"echo:ping"]


async def test_an_unreachable_head_is_checked_again_on_the_next_call(env, monkeypatch):
    port = free_port()
    monkeypatch.setattr(gw, "client_address", lambda cluster: f"127.0.0.1:{port}")
    assert await refused(env) == grpc.StatusCode.UNAVAILABLE
    assert "ray-train-user-a" not in env.gateway.started


async def test_a_client_of_a_removed_cluster_is_told_so_and_starts_nothing(env):
    await call(env)
    idle(env, "ray-train-user-a")
    await env.gateway.reap_idle()
    assert await refused(env) == grpc.StatusCode.NOT_FOUND
    assert live(env) == set()
    assert await call(env, client="client-2") == [b"echo:ping"]
    assert "ray-train-user-a" in env.kube.clusters


async def test_a_removed_clusters_clients_are_forgotten_in_time(env, monkeypatch):
    monkeypatch.setattr(gw, "GONE_S", 0)
    await call(env)
    idle(env, "ray-train-user-a")
    await env.gateway.reap_idle()
    assert await call(env) == [b"echo:ping"]


async def test_a_user_never_holds_two_gpu_pods(env):
    """A replaced or removed cluster's pod is gone before its successor's starts."""
    await call(env, env_path=ENV_A)
    await call(env, env_path=ENV_B)
    idle(env, "ray-train-user-a")
    await env.gateway.reap_idle()
    await call(env, env_path=ENV_A, client="client-2")
    assert env.kube.created == 3
    assert env.kube.most_pods == 1


async def test_a_client_switching_environments_keeps_its_session(env):
    await call(env, env_path=ENV_A)
    await call(env, env_path=ENV_B)
    assert await call(env, env_path=ENV_B) == [b"echo:ping"]


async def test_a_head_that_comes_up_late_is_waited_for(env):
    env.heads.down_checks = 2
    assert await call(env) == [b"echo:ping"]


@pytest.mark.parametrize("head", ["not ready", "unreachable"])
async def test_a_cluster_that_does_not_start_is_reported(env, monkeypatch, head):
    if head == "not ready":
        env.heads.up = False
    else:
        port = free_port()
        monkeypatch.setattr(gw, "head_url", lambda cluster: f"http://127.0.0.1:{port}")
    monkeypatch.setattr(gw, "START_TIMEOUT_S", 0)
    assert await refused(env) == grpc.StatusCode.UNAVAILABLE


@pytest.mark.parametrize(
    "other_env, joined",
    [(gw.DEFAULT_ENV, True), (ENV_A, False), (None, False)],
    ids=["same-environment", "other-environment", "deleted-again"],
)
async def test_a_concurrent_creation_is_joined_only_if_it_runs_the_same_environment(
    env, other_env, joined
):
    env.kube.racing["ray-train-user-a"] = other_env
    if joined:
        assert await call(env) == [b"echo:ping"]
    else:
        assert await refused(env) == grpc.StatusCode.ABORTED


async def test_a_cluster_being_deleted_is_waited_out(env):
    await call(env)
    env.gateway.started.clear()
    env.kube.clusters["ray-train-user-a"]["metadata"]["deletionTimestamp"] = "now"
    env.kube.linger["ray-train-user-a"] = 2
    assert await call(env) == [b"echo:ping"]
    assert "deletionTimestamp" not in env.kube.clusters["ray-train-user-a"]["metadata"]


async def test_a_cluster_that_stays_in_deletion_is_reported(env, monkeypatch):
    await call(env)
    env.gateway.started.clear()
    env.kube.clusters["ray-train-user-a"]["metadata"]["deletionTimestamp"] = "now"
    monkeypatch.setattr(gw, "START_TIMEOUT_S", 0)
    assert await refused(env) == grpc.StatusCode.UNAVAILABLE


async def test_a_named_environment_runs_the_whole_cluster(env):
    await call(env, env_path=ENV_A)
    assert cluster_env(env) == ENV_A
    variables = head_env(env)
    assert variables["PATH"].startswith(f"{ENV_A}/bin:")
    assert variables["CONDA_PREFIX"] == ENV_A


async def test_without_an_environment_the_global_one_runs(env):
    await call(env)
    assert cluster_env(env) == gw.DEFAULT_ENV
    assert head_env(env)["PATH"].startswith(f"{gw.DEFAULT_ENV}/bin:")


@pytest.mark.parametrize(
    "path",
    ["/home/user-a/env", "work/users/user-a/env", "/work/../etc", "/workshop/env"],
)
async def test_an_environment_off_the_clusters_storage_is_refused(env, path):
    assert await refused(env, env_path=path) == grpc.StatusCode.INVALID_ARGUMENT
    assert env.kube.clusters == {}


async def test_switching_environments_replaces_an_idle_cluster(env):
    await call(env, env_path=ENV_A)
    assert await call(env, env_path=ENV_B) == [b"echo:ping"]
    assert cluster_env(env) == ENV_B


async def test_switching_environments_leaves_a_busy_cluster_alone(env):
    await call(env, env_path=ENV_A)
    env.heads.running["ray-train-user-a"] = [{"task_id": "t", "state": "RUNNING"}]
    assert await refused(env, env_path=ENV_B) == grpc.StatusCode.FAILED_PRECONDITION
    assert cluster_env(env) == ENV_A


async def test_a_ray_without_token_authentication_is_refused(env):
    env.heads.open = True
    assert await refused(env, env_path=ENV_A) == grpc.StatusCode.INVALID_ARGUMENT
    assert live(env) == set()


async def test_a_cluster_holds_one_gpu_unless_asked_for_more(env):
    await call(env)
    (group,) = cluster_spec(env)["workerGroupSpecs"]
    assert counts(group) == (1, 1, 1)
    assert "priorityClassName" not in group["template"]["spec"]


async def test_gpus_asked_for_are_held_from_the_start(env):
    await call(env, gpus="4")
    assert counts(workers(env)) == (1, 1, 1)
    assert counts(preemptible(env)) == (3, 3, 3)
    annotations = env.kube.clusters["ray-train-user-a"]["metadata"]["annotations"]
    assert annotations[gw.WORKERS_ANNOTATION] == "4"


async def test_only_the_gpus_past_the_first_are_preemptible(env):
    await call(env, gpus="3")
    first, rest = workers(env), preemptible(env)
    assert first["groupName"] != rest["groupName"]
    assert "priorityClassName" not in first["template"]["spec"]
    assert (
        rest["template"]["spec"].pop("priorityClassName")
        == gw.PREEMPTIBLE_PRIORITY_CLASS
    )
    assert rest["template"] == first["template"]


def guaranteed(env, name):
    """The cluster's workers that keep their GPU."""
    return sum(
        group["replicas"]
        for group in cluster_spec(env, name)["workerGroupSpecs"]
        if "priorityClassName" not in group["template"]["spec"]
    )


async def test_a_user_holds_one_guaranteed_worker_across_their_jobs(env):
    first = await submitted(env, gpus="2")
    second = await submitted(env, gpus="2")
    assert guaranteed(env, job_cluster(env, first)) == 1
    assert guaranteed(env, job_cluster(env, second)) == 0
    assert counts(workers(env, job_cluster(env, second))) == (2, 2, 2)


async def test_a_job_beside_the_users_own_cluster_has_no_guaranteed_worker(env):
    await call(env)
    assert guaranteed(env, job_cluster(env, await submitted(env))) == 0


async def test_another_users_job_keeps_its_guaranteed_worker(env):
    await submitted(env)
    other = await submitted(env, token="session-b")
    assert guaranteed(env, job_cluster(env, other)) == 1


async def test_a_job_has_a_guaranteed_worker_once_the_users_other_one_is_gone(env):
    first = await submitted(env)
    del env.kube.clusters[job_cluster(env, first)]
    scraped(env)
    await call(env)
    assert guaranteed(env, "ray-train-user-a") == 1


async def test_a_cluster_without_a_guaranteed_worker_evicts_no_preemptible_one(env):
    await submitted(env)
    scraped(env)
    env.prometheus.used, env.prometheus.preemptible = 8, 7
    assert await refused(env) == grpc.StatusCode.RESOURCE_EXHAUSTED
    assert await call(env, token="session-b", client="client-b") == [b"echo:ping"]


async def test_gpu_workers_run_under_the_gpu_runtime_class(env, monkeypatch):
    monkeypatch.setattr(gw, "GPU_RUNTIME_CLASS", "nvidia")
    await call(env, gpus="2")
    for group in cluster_spec(env)["workerGroupSpecs"]:
        assert group["template"]["spec"]["runtimeClassName"] == "nvidia"
    head = cluster_spec(env)["headGroupSpec"]["template"]["spec"]
    assert "runtimeClassName" not in head


async def test_no_runtime_class_unless_one_is_set(env):
    await call(env)
    (group,) = cluster_spec(env)["workerGroupSpecs"]
    assert "runtimeClassName" not in group["template"]["spec"]


async def test_head_and_workers_run_as_the_user_in_the_environment(env):
    await call(env, gpus="2", env_path=ENV_A)
    head = cluster_spec(env)["headGroupSpec"]["template"]
    worker = workers(env)["template"]
    (head_container,) = head["spec"]["containers"]
    (worker_container,) = worker["spec"]["containers"]
    assert worker_container["env"] == head_container["env"]
    assert any(v["value"].startswith(f"{ENV_A}/bin:") for v in worker_container["env"])
    assert worker["spec"]["securityContext"] == head["spec"]["securityContext"]
    assert worker["spec"]["securityContext"]["runAsUser"] == 5001


@pytest.mark.parametrize("setting", ["gpus", "most"])
@pytest.mark.parametrize("gpus", ["0", "23", "two", "1.5", "auto"])
async def test_a_gpu_count_out_of_range_is_refused(env, setting, gpus):
    assert await refused(env, **{setting: gpus}) == grpc.StatusCode.INVALID_ARGUMENT
    assert env.kube.clusters == {}


async def test_a_call_for_a_number_of_workers_and_for_up_to_as_many_is_refused(env):
    assert await refused(env, gpus="2", most="4") == grpc.StatusCode.INVALID_ARGUMENT
    assert env.kube.clusters == {}


@pytest.mark.parametrize(("used", "rest"), [(0, 3), (6, 1)])
async def test_a_cluster_of_up_to_some_workers_starts_with_those_whose_gpus_are_free(
    env, used, rest
):
    env.prometheus.used = used
    assert await call(env, most="4") == [b"echo:ping"]
    assert counts(workers(env)) == (1, 1, 1)
    assert counts(preemptible(env)) == (rest, rest, rest)
    assert gpus_of(env) == {T4: 1 + rest}


async def test_a_cluster_of_up_to_some_workers_takes_its_first_gpu_from_a_preemptible_worker(
    env,
):
    env.prometheus.used, env.prometheus.preemptible = 8, 3
    assert await call(env, most="4") == [b"echo:ping"]
    (group,) = cluster_spec(env)["workerGroupSpecs"]
    assert counts(group) == (1, 1, 1)
    assert "priorityClassName" not in group["template"]["spec"]


async def test_a_cluster_of_up_to_some_workers_needs_the_gpu_of_one(env):
    env.prometheus.used = 8
    status, reason, _ = await submit(env, most="4")
    assert status == 429
    assert "Ray clusters can take 0 more now: try again later" in reason
    assert env.kube.clusters == {}


@pytest.mark.parametrize(
    ("asked", "most"), [({}, "1"), ({"gpus": "3"}, "3"), ({"most": "4"}, "4")]
)
async def test_a_clusters_pods_read_the_most_workers_it_has(env, asked, most):
    env.prometheus.used = 5
    await call(env, **asked)
    assert head_env(env)[gw.MOST_VARIABLE] == most


async def test_asking_for_up_to_as_many_workers_replaces_an_idle_cluster_of_that_many(
    env,
):
    await call(env, gpus="3")
    assert await call(env, most="3") == [b"echo:ping"]
    assert env.kube.created == 2
    annotations = env.kube.clusters["ray-train-user-a"]["metadata"]["annotations"]
    assert annotations[gw.LEAST_ANNOTATION] == "1"


async def test_asking_for_other_gpus_replaces_an_idle_cluster(env):
    await call(env)
    assert await call(env, gpus="3") == [b"echo:ping"]
    assert counts(preemptible(env)) == (2, 2, 2)


async def test_asking_for_other_gpus_leaves_a_busy_cluster_alone(env):
    await call(env)
    env.heads.running["ray-train-user-a"] = [{"task_id": "t", "state": "RUNNING"}]
    assert await refused(env, gpus="2") == grpc.StatusCode.FAILED_PRECONDITION
    assert counts(workers(env)) == (1, 1, 1)


async def test_a_cluster_asking_for_more_gpus_than_are_free_is_refused(env):
    env.prometheus.used = 6
    assert await refused(env, gpus="3") == grpc.StatusCode.RESOURCE_EXHAUSTED
    assert env.kube.clusters == {}
    assert await call(env, gpus="2") == [b"echo:ping"]


async def test_a_refused_submission_says_how_many_gpus_are_free(env):
    env.prometheus.used = 7
    status, reason, _ = await submit(env, gpus="4")
    assert status == 429
    assert (
        "asks for 4 workers with a GPU of 5 GB or more, 8 CPU cores and 32 GB of memory each, and Ray clusters can take 1 more"
        in reason
    )
    assert gw.WORKERS_METADATA in reason and gw.MOST_METADATA in reason
    assert env.kube.clusters == {}


async def test_a_refused_submission_counts_the_worker_that_may_evict_a_preemptible_one(
    env,
):
    env.prometheus.used, env.prometheus.preemptible = 8, 1
    status, reason, _ = await submit(env, gpus="2")
    assert status == 429
    assert (
        "asks for 2 workers with a GPU of 5 GB or more, 8 CPU cores and 32 GB of memory each, and Ray clusters can take 1 more"
        in reason
    )
    assert await call(env) == [b"echo:ping"]


async def test_gpus_just_admitted_count_as_taken_until_prometheus_sees_them(env):
    env.prometheus.used = 4
    await call(env, gpus="3")
    assert (
        await refused(env, token="session-b", gpus="2")
        == grpc.StatusCode.RESOURCE_EXHAUSTED
    )
    assert await call(env, token="session-b", client="client-b") == [b"echo:ping"]


async def test_one_cluster_may_hold_every_gpu(env):
    await call(env, gpus="8")
    assert counts(preemptible(env)) == (7, 7, 7)


async def test_a_cluster_of_one_gpu_takes_it_from_a_preemptible_worker(env):
    await call(env, gpus="8")
    scraped(env)
    env.prometheus.used, env.prometheus.preemptible = 8, 7
    assert (
        await refused(env, token="session-b", gpus="2")
        == grpc.StatusCode.RESOURCE_EXHAUSTED
    )
    assert await call(env, token="session-b", client="client-b") == [b"echo:ping"]
    assert live(env) == {"ray-train-user-a", "ray-train-user-b-cern"}


async def test_no_cluster_takes_a_gpu_from_a_pod_that_keeps_it(env):
    env.prometheus.used = 8
    assert await refused(env) == grpc.StatusCode.RESOURCE_EXHAUSTED
    assert env.kube.clusters == {}


async def test_a_preemptible_gpu_is_taken_by_one_cluster_only(env):
    env.prometheus.used, env.prometheus.preemptible = 8, 1
    await call(env)
    assert await refused(env, token="session-b") == grpc.StatusCode.RESOURCE_EXHAUSTED


async def test_a_replacement_takes_no_gpu_of_its_predecessors_workers(env):
    await call(env, gpus="3")
    scraped(env)
    env.prometheus.used, env.prometheus.preemptible = 8, 2
    assert await refused(env, gpus="4") == grpc.StatusCode.RESOURCE_EXHAUSTED
    assert live(env) == {"ray-train-user-a"}


async def test_a_replacement_may_take_the_gpus_its_predecessor_holds(env):
    await call(env, gpus="2")
    scraped(env)
    env.prometheus.used = 6
    assert await call(env, gpus="4") == [b"echo:ping"]
    assert counts(preemptible(env)) == (3, 3, 3)
    # Prometheus has not seen the four yet.
    assert (
        await refused(env, token="session-b", gpus="3")
        == grpc.StatusCode.RESOURCE_EXHAUSTED
    )


async def test_a_refused_replacement_leaves_the_cluster_it_would_replace(env):
    await call(env, gpus="2")
    scraped(env)
    env.prometheus.used = 8
    assert await refused(env, gpus="3") == grpc.StatusCode.RESOURCE_EXHAUSTED
    assert live(env) == {"ray-train-user-a"}
    assert counts(preemptible(env)) == (1, 1, 1)


@pytest.mark.parametrize("failure", ["up", "empty"])
async def test_without_prometheus_only_the_budget_holds(env, monkeypatch, failure):
    setattr(env.prometheus, failure, failure == "empty")
    env.prometheus.used = 8
    assert await call(env, gpus="6", memory="16") == [b"echo:ping"]
    assert (
        await refused(env, token="session-b", gpus="3", memory="16")
        == grpc.StatusCode.RESOURCE_EXHAUSTED
    )
    assert await call(env, token="session-b", client="client-b", gpus="3") == [
        b"echo:ping"
    ]
    assert gpus(env, "ray-train-user-b-cern") == {
        "mig-1g-5gb": (1, SLICE),
        "mig-1g-5gb-preemptible": (2, SLICE),
    }


async def test_small_gpus_are_taken_before_large_ones(env):
    env.prometheus.slices = 14
    env.prometheus.slices_used = 12
    await call(env, gpus="5")
    assert gpus(env) == {
        "mig-1g-5gb": (1, SLICE),
        "mig-1g-5gb-preemptible": (1, SLICE),
        "gpu-preemptible": (3, T4),
    }
    annotations = env.kube.clusters["ray-train-user-a"]["metadata"]["annotations"]
    assert annotations[gw.MEMORY_ANNOTATION] == "5"


@pytest.mark.parametrize("memory", ["0", "2.5", "5"])
async def test_a_worker_that_needs_little_memory_may_hold_any_gpu(env, memory):
    env.prometheus.slices = 14
    await call(env, gpus="22", memory=memory)
    assert gpus(env) == {
        "mig-1g-5gb": (1, SLICE),
        "mig-1g-5gb-preemptible": (13, SLICE),
        "gpu-preemptible": (8, T4),
    }


@pytest.mark.parametrize("memory", ["5.5", "8", "16"])
async def test_a_worker_that_needs_more_memory_than_a_slice_holds_a_t4(env, memory):
    env.prometheus.slices = 14
    assert (
        await refused(env, gpus="9", memory=memory) == grpc.StatusCode.INVALID_ARGUMENT
    )
    await call(env, gpus="8", memory=memory)
    assert gpus(env) == {"gpu": (1, T4), "gpu-preemptible": (7, T4)}
    annotations = env.kube.clusters["ray-train-user-a"]["metadata"]["annotations"]
    assert annotations[gw.MEMORY_ANNOTATION] == "16"


@pytest.mark.parametrize("memory", ["16.5", "40", "inf", "nan", "lots"])
async def test_memory_that_no_gpu_has_is_refused(env, memory):
    env.prometheus.slices = 14
    assert await refused(env, memory=memory) == grpc.StatusCode.INVALID_ARGUMENT
    assert env.kube.clusters == {}


async def test_asking_for_more_memory_replaces_an_idle_cluster_of_slices(env):
    env.prometheus.slices = 14
    await call(env)
    assert gpus(env) == {"mig-1g-5gb": (1, SLICE)}
    await call(env, memory="4")
    assert env.kube.created == 1
    await call(env, memory="10")
    assert env.kube.created == 2
    assert gpus(env) == {"gpu": (1, T4)}


async def test_clusters_count_the_gpus_of_each_kind_just_admitted(env):
    env.prometheus.slices = 2
    await call(env, gpus="2")
    await call(env, token="session-b", client="client-b", gpus="2")
    assert gpus(env, "ray-train-user-b-cern") == {
        "gpu": (1, T4),
        "gpu-preemptible": (1, T4),
    }


@pytest.mark.parametrize("room", [(7, 4000), (1000, 31)])
async def test_a_slice_without_the_cores_or_memory_of_a_worker_is_not_free(env, room):
    env.prometheus.slices, env.prometheus.slices_room = 14, room
    await call(env, gpus="2")
    assert gpus(env) == {"gpu": (1, T4), "gpu-preemptible": (1, T4)}


async def test_a_refusal_says_when_smaller_workers_would_fit(env):
    env.prometheus.used = 8
    env.prometheus.slices, env.prometheus.slices_room = 14, (7, 4000)
    status, reason, _ = await submit(env)
    assert status == 429
    assert f"ask for smaller workers with {gw.CPUS_METADATA}" in reason
    env.prometheus.slices_used = 14
    assert "smaller" not in (await submit(env))[1]


async def test_smaller_workers_take_the_slices_that_larger_ones_cannot(env):
    env.prometheus.slices, env.prometheus.slices_room = 14, (8, 64)
    await call(env, gpus="4", cpus="2", ram="16")
    assert gpus(env) == {
        "mig-1g-5gb": (1, SLICE),
        "mig-1g-5gb-preemptible": (3, SLICE),
    }


async def test_only_a_guaranteed_worker_takes_the_cores_preemptible_ones_hold(env):
    env.prometheus.used = 8
    env.prometheus.slices = 14
    env.prometheus.slices_room, env.prometheus.slices_evictable = (0, 0), (64, 256)
    assert await refused(env, gpus="2") == grpc.StatusCode.RESOURCE_EXHAUSTED
    await call(env)
    assert gpus(env) == {"mig-1g-5gb": (1, SLICE)}
    scraped(env)
    status, reason, _ = await submit(env)
    assert status == 429
    assert "Ray clusters can take 0 more" in reason


def test_two_gpus_of_a_worker_are_on_one_node():
    ample = {"cpu": 100.0, "memory": 100.0 * 2**30}
    node = {"nvidia_com_gpu": 1.0, **ample}
    room = gw.NodeRoom({"a": node, "b": node}, {}, {})
    one = gw.Shape("", "1", "16", "8", "32", "1", "1")
    assert room.free_gpus(one) == {T4: (2, 0)}
    assert room.free_gpus(dataclasses.replace(one, per_worker="2")) == {T4: (0, 0)}


async def test_a_cluster_of_one_gpu_takes_a_preemptible_slice(env):
    env.prometheus.used = 8
    env.prometheus.slices = env.prometheus.slices_used = 14
    assert await refused(env) == grpc.StatusCode.RESOURCE_EXHAUSTED
    env.prometheus.slices_preemptible = 3
    assert await refused(env, memory="16") == grpc.StatusCode.RESOURCE_EXHAUSTED
    await call(env)
    assert gpus(env) == {"mig-1g-5gb": (1, SLICE)}


async def test_admission_needs_the_listing_of_clusters(env):
    env.kube.fail_list = True
    assert await refused(env) == grpc.StatusCode.UNAVAILABLE
    assert env.kube.clusters == {}


async def test_a_cluster_whose_workers_never_all_start_is_removed(env):
    await call(env, gpus="4")
    env.heads.jobs["ray-train-user-a"] = [running_job()]
    provisioning(env, age=gw.PROVISION_TIMEOUT_S + 1)

    await env.gateway.reap_idle()

    assert live(env) == set()
    assert await refused(env) == grpc.StatusCode.NOT_FOUND
    status, reason, _ = await job_call(env, path="/api/jobs/raysubmit_1")
    assert status == 404
    assert "not all of its GPUs started" in reason


async def test_the_next_cluster_forgets_why_the_last_was_removed(env):
    await call(env, gpus="4")
    provisioning(env, age=gw.PROVISION_TIMEOUT_S + 1)
    await env.gateway.reap_idle()
    await call(env, client="client-2")
    assert env.gateway.never_started == {}


async def test_a_cluster_still_within_its_time_to_start_is_kept(env):
    await call(env, gpus="4")
    provisioning(env, age=gw.PROVISION_TIMEOUT_S - 60)
    await env.gateway.reap_idle()
    assert live(env) == {"ray-train-user-a"}


@pytest.mark.parametrize("provisioned", ["True", None])
async def test_a_cluster_that_started_is_never_removed_for_a_worker_lost_later(
    env, provisioned
):
    """KubeRay sets RayClusterProvisioned once, and an operator without the
    condition says nothing about it."""
    await call(env, gpus="4")
    provisioning(env, age=gw.PROVISION_TIMEOUT_S + 1, provisioned=provisioned)
    await env.gateway.reap_idle()
    assert live(env) == {"ray-train-user-a"}


async def test_a_job_client_without_a_token_is_refused(env):
    status, _, _ = await job_call(env, path="/api/version", token=None)
    assert status == 401
    assert env.kube.clusters == {}


async def test_the_version_check_starts_no_cluster(env):
    status, _, body = await job_call(env, path="/api/version")
    assert status == 200
    template = yaml.safe_load(TEMPLATE.read_text())
    assert json.loads(body) == {"ray_version": template["spec"]["rayVersion"]}
    assert env.kube.clusters == {}


async def test_a_refusal_says_why_in_its_status_line(env):
    """JobSubmissionClient's version check shows a refusal's status line only."""
    status, reason, body = await job_call(env, path="/api/version", gpus="23")
    assert status == 400
    assert reason == body.decode()
    assert reason.startswith(gw.WORKERS_METADATA)


async def test_a_submission_runs_in_a_rayjob_of_its_own_in_the_shape_it_names(env):
    status, _, body = await submit(env, env_path=ENV_A, gpus="2")
    assert status == 200
    submission = json.loads(body)["submission_id"]
    job = rayjob(env)
    assert job["spec"] | {"rayClusterSpec": None} == {
        "submissionMode": "InteractiveMode",
        "jobId": submission,
        "shutdownAfterJobFinishes": True,
        "ttlSecondsAfterFinished": int(gw.IDLE_TIMEOUT_S),
        "rayClusterSpec": None,
    }
    assert job["metadata"]["labels"][gw.OWNER_LABEL] == "ray-train-user-a"
    annotations = job["metadata"]["annotations"]
    assert annotations[gw.ENV_ANNOTATION] == ENV_A
    assert annotations[gw.ENTRYPOINT_ANNOTATION] == "python train.py"
    cluster = job_cluster(env)
    assert counts(preemptible(env, cluster)) == (1, 1, 1)
    assert runs_as(env, cluster) == (5001, 500)
    ((head, method, path, headers, sent),) = env.heads.seen
    assert (head, method, path) == (cluster, "POST", f"/{cluster}/api/jobs/")
    assert headers["Authorization"] == (
        f"Bearer {gw.cluster_token(SERVICE_TOKEN, job['metadata']['name'])}"
    )
    assert not {gw.ENV_METADATA, gw.WORKERS_METADATA} & {k.lower() for k in headers}
    assert "session-a" not in json.dumps(headers)
    assert json.loads(sent) == {
        "entrypoint": "python train.py",
        "submission_id": submission,
    }
    # The user's own cluster is for Ray Client alone.
    assert "ray-train-user-a" not in env.kube.clusters


async def test_a_job_takes_the_submission_id_its_client_names(env):
    body = json.dumps({"entrypoint": "python train.py", "submission_id": "my-job"})
    status, _, answer = await job_call(env, "POST", "/api/jobs/", body)
    assert (status, json.loads(answer)) == (200, {"submission_id": "my-job"})
    assert rayjob(env)["spec"]["jobId"] == "my-job"
    status, reason, _ = await job_call(env, "POST", "/api/jobs/", body)
    assert status == 409
    assert "my-job" in reason


async def test_a_job_whose_code_was_uploaded_first_takes_the_id_its_client_names(
    env,
):
    await job_call(env, "PUT", "/api/packages/gcs/_ray_pkg_1.zip", b"zip")
    assert "jobId" not in rayjob(env)["spec"]
    body = json.dumps({"entrypoint": "python train.py", "submission_id": "my-job"})
    status, _, answer = await job_call(env, "POST", "/api/jobs/", body)
    assert (status, json.loads(answer)) == (200, {"submission_id": "my-job"})
    assert rayjob(env)["spec"]["jobId"] == "my-job"
    assert json.loads(env.heads.seen[-1][4])["submission_id"] == "my-job"


@pytest.mark.parametrize("body", [b"[1]", b"not json"])
async def test_a_submission_that_is_no_json_object_is_refused(env, body):
    status, _, _ = await job_call(env, "POST", "/api/jobs/", body)
    assert status == 400
    assert env.kube.jobs == {}


async def test_every_submission_gets_a_cluster_of_its_own(env):
    first = await submitted(env)
    second = await submitted(env)
    assert first != second
    assert live(env) == {job_cluster(env, first), job_cluster(env, second)}


async def test_a_submission_leaves_the_users_own_cluster_alone(env):
    assert await call(env, env_path=ENV_A) == [b"echo:ping"]
    await submitted(env, env_path=ENV_B)
    assert cluster_env(env) == ENV_A
    assert len(live(env)) == 2


async def test_an_upload_reaches_the_head_of_the_job_it_comes_with(env):
    package = os.urandom(3 * 2**20)
    path = "/api/packages/gcs/_ray_pkg_1.zip"
    assert (await job_call(env, "GET", path))[0] == 404
    assert (await job_call(env, "PUT", path, package))[0] == 200
    cluster = job_cluster(env)
    assert env.heads.packages[(cluster, "_ray_pkg_1.zip")] == package
    assert (await job_call(env, "GET", path))[0] == 200
    await submitted(env)
    assert len(env.kube.jobs) == 1
    assert env.heads.seen[-1][:2] == (cluster, "POST")
    assert env.gateway.waiting == {}


async def scrape(env):
    """The gateway's /metrics, as Prometheus scrapes it: its status and text."""
    server = TestServer(gw.metrics_app(env.gateway))
    await server.start_server()
    try:
        async with env.session.get(server.make_url("/metrics")) as r:
            return r.status, await r.text()
    finally:
        await server.close()


async def test_metrics_name_the_owner_of_each_jobs_cluster(env):
    mine = await submitted(env)
    theirs = await submitted(env, token="session-b")
    status, text = await scrape(env)
    assert status == 200
    samples = sorted(line for line in text.splitlines() if not line.startswith("#"))
    assert samples == sorted(
        [
            f'ray_train_job_owner{{ray_cluster="{job_cluster(env, mine)}",owner="ray-train-user-a"}} 1',
            f'ray_train_job_owner{{ray_cluster="{job_cluster(env, theirs)}",owner="ray-train-user-b-cern"}} 1',
        ]
    )


async def test_metrics_fail_while_kubernetes_lists_no_jobs(env):
    env.kube.fail_list = True
    status, _ = await scrape(env)
    assert status == 503


async def test_an_upload_in_another_shape_starts_another_job(env):
    path = "/api/packages/gcs/_ray_pkg_1.zip"
    await job_call(env, "PUT", path, b"zip", env_path=ENV_A)
    await submitted(env, env_path=ENV_B)
    assert len(env.kube.jobs) == 2


async def test_a_job_no_submission_came_to_is_removed(env):
    await job_call(env, "PUT", "/api/packages/gcs/_ray_pkg_1.zip", b"zip")
    await env.gateway.reap_jobs()
    assert len(env.kube.jobs) == 1
    env.gateway.waiting.clear()
    rayjob(env)["metadata"]["creationTimestamp"] = stamp(2 * gw.START_TIMEOUT_S + 1)
    await env.gateway.reap_jobs()
    assert env.kube.jobs == {}


async def test_a_job_whose_upload_no_accepted_submission_follows_is_removed(env):
    await job_call(env, "PUT", "/api/packages/gcs/_ray_pkg_1.zip", b"zip")
    status, _, _ = await submit(env, output="/depot/cms/runs")
    assert status == 400
    rayjob(env)["metadata"]["creationTimestamp"] = stamp(2 * gw.START_TIMEOUT_S + 1)
    await env.gateway.reap_jobs()
    assert len(env.kube.jobs) == 1
    (user,) = env.gateway.waiting
    env.gateway.waiting[user] = dataclasses.replace(
        env.gateway.waiting[user], since=time.monotonic() - gw.START_TIMEOUT_S - 1
    )
    await env.gateway.reap_jobs()
    assert env.kube.jobs == {}


async def test_a_job_whose_id_kubernetes_refuses_is_removed_and_goes_to_no_head(env):
    env.kube.reject_patch = True
    status, reason, _ = await submit(env)
    assert status == 503
    assert "invalid jobId" in reason
    assert env.kube.jobs == {}
    assert env.heads.seen == []


async def test_a_record_kubernetes_keeps_is_reported(env):
    submission = await submitted(env)
    ended(env, submission)
    env.kube.reject_delete.add(rayjob(env)["metadata"]["name"])
    status, reason, _ = await job_call(env, "DELETE", f"/api/jobs/{submission}")
    assert status == 503
    assert "HTTP 403" in reason
    assert len(env.kube.jobs) == 1


async def test_a_job_whose_cluster_never_came_up_is_reported_if_it_stays(env):
    submission = await submitted(env)
    env.kube.clusters.pop(job_cluster(env, submission))
    env.kube.reject_delete.add(rayjob(env)["metadata"]["name"])
    status, _, _ = await job_call(env, "POST", f"/api/jobs/{submission}/stop")
    assert status == 503


async def test_a_record_already_gone_counts_as_deleted(env):
    submission = await submitted(env)
    ended(env, submission)
    job = env.kube.jobs.pop(rayjob(env)["metadata"]["name"])
    answer = await env.gateway.recorded(job, "DELETE", "")
    assert json.loads(answer.text) == {"deleted": True}


def created_ago(env, submission, seconds):
    rayjob(env, submission)["metadata"]["creationTimestamp"] = stamp(seconds)


async def test_a_submitted_job_kuberay_does_not_follow_yet_is_kept_while_it_runs(env):
    # KubeRay reports a job only once every pod of its cluster runs.
    submission = await submitted(env, gpus="2")
    created_ago(env, submission, 2 * gw.START_TIMEOUT_S + 1)
    env.heads.jobs[job_cluster(env, submission)] = [running_job(submission)]
    await env.gateway.reap_jobs()
    assert len(env.kube.jobs) == 1
    assert suspended(env, submission) == [False, False]
    env.heads.up = False
    await env.gateway.reap_jobs()
    assert len(env.kube.jobs) == 1


@pytest.mark.parametrize("state", ["SUCCEEDED", "FAILED", "STOPPED"])
async def test_a_job_its_head_says_ended_frees_its_gpus_before_kuberay_follows_it(
    env, state
):
    submission = await submitted(env, gpus="2")
    env.heads.jobs[job_cluster(env, submission)] = [
        running_job(submission, status=state)
    ]
    await env.gateway.reap_jobs()
    assert suspended(env, submission) == [True, True]
    assert len(env.kube.jobs) == 1


async def test_a_submitted_job_its_head_does_not_have_is_removed_in_time(env):
    submission = await submitted(env)
    await env.gateway.reap_jobs()
    assert len(env.kube.jobs) == 1
    created_ago(env, submission, 2 * gw.START_TIMEOUT_S + 1)
    await env.gateway.reap_jobs()
    assert env.kube.jobs == {}


async def test_a_submitted_job_whose_cluster_is_gone_is_forgotten_in_time(env):
    submission = await submitted(env)
    env.kube.clusters.pop(job_cluster(env, submission))
    created_ago(env, submission, 2 * gw.START_TIMEOUT_S + 1)
    await env.gateway.reap_jobs()
    assert len(env.kube.jobs) == 1
    created_ago(env, submission, gw.JOB_RECORD_S + 1)
    await env.gateway.reap_jobs()
    assert env.kube.jobs == {}


@pytest.mark.parametrize(
    "path", ["/api/jobs/raysubmit_1", "/api/jobs/raysubmit_1/logs"]
)
async def test_asking_about_jobs_without_a_cluster_starts_none(env, path):
    status, _, body = await job_call(env, path=path)
    assert status == 404
    assert body.startswith(b"You have no job raysubmit_")
    assert env.kube.clusters == {}


async def test_the_jobs_listed_are_the_users_own(env):
    status, _, body = await job_call(env)
    assert (status, json.loads(body)) == (200, [])
    mine = await submitted(env)
    await submitted(env, token="session-b")
    status, _, body = await job_call(env)
    (listed,) = json.loads(body)
    assert listed["submission_id"] == mine
    assert listed["status"] == "PENDING"
    assert listed["entrypoint"] == "python train.py"


async def test_a_user_never_reaches_another_users_job(env):
    theirs = await submitted(env, token="session-b")
    status, _, body = await job_call(env, path=f"/api/jobs/{theirs}")
    assert status == 404
    assert body.startswith(b"You have no job raysubmit_")


async def test_a_jobs_status_comes_from_its_head_while_its_cluster_is_up(env):
    submission = await submitted(env, env_path=ENV_A)
    env.heads.jobs[job_cluster(env)] = [running_job(submission)]
    status, _, body = await job_call(env, path=f"/api/jobs/{submission}")
    assert (status, json.loads(body)["status"]) == (200, "RUNNING")
    assert env.heads.seen[-1][:2] == (job_cluster(env), "GET")


async def test_a_heads_answer_comes_back_as_it_is(env):
    submission = await submitted(env)
    status, _, body = await job_call(env, path=f"/api/jobs/{submission}")
    assert (status, body) == (404, f"Job {submission} does not exist".encode())


async def test_paths_and_queries_reach_the_head_as_sent(env):
    body = json.dumps({"entrypoint": "python train.py", "submission_id": "my job#1"})
    await job_call(env, "POST", "/api/jobs/", body)
    cluster = job_cluster(env)
    await job_call(env, path="/api/jobs/my%20job%231?verbose=1")
    assert env.heads.seen[-1][1:3] == (
        "GET",
        f"/{cluster}/api/jobs/my%20job%231?verbose=1",
    )


def ended(env, submission, ago=0):
    """The job ended, its cluster gone: what KubeRay leaves the idle timeout after."""
    kuberay_reports(
        env,
        submission,
        jobStatus="SUCCEEDED",
        jobDeploymentStatus="Complete",
        message="Job finished successfully.",
        endTime=stamp(ago),
    )
    env.kube.clusters.pop(job_cluster(env, submission))


async def test_a_jobs_status_outlives_its_cluster(env):
    submission = await submitted(env)
    ended(env, submission)
    status, _, body = await job_call(env, path=f"/api/jobs/{submission}")
    details = json.loads(body)
    assert status == 200
    assert (details["status"], details["message"], details["entrypoint"]) == (
        "SUCCEEDED",
        "Job finished successfully.",
        "python train.py",
    )
    assert details["end_time"] is not None
    status, reason, _ = await job_call(env, path=f"/api/jobs/{submission}/logs")
    assert status == 404
    assert "logs with it" in reason


def suspended(env, submission):
    """Whether each worker group of the job's cluster is suspended."""
    groups = env.kube.clusters[job_cluster(env, submission)]["spec"]["workerGroupSpecs"]
    return [bool(g.get("suspend")) for g in groups]


@pytest.mark.parametrize("state", ["SUCCEEDED", "FAILED", "STOPPED"])
async def test_an_ended_job_frees_its_gpus_and_keeps_its_head_for_its_logs(env, state):
    submission = await submitted(env, gpus="2")
    kuberay_reports(env, submission, jobStatus=state, endTime=stamp())
    await env.gateway.reap_jobs()
    assert suspended(env, submission) == [True, True]
    assert job_cluster(env, submission) in live(env)
    env.heads.jobs[job_cluster(env, submission)] = [
        running_job(submission, status=state)
    ]
    status, _, body = await job_call(env, path=f"/api/jobs/{submission}")
    assert (status, json.loads(body)["status"]) == (200, state)
    await env.gateway.reap_jobs()
    assert env.kube.cluster_patches == [job_cluster(env, submission)]


async def test_a_running_job_keeps_its_workers(env):
    submission = await submitted(env)
    kuberay_reports(env, submission, jobStatus="RUNNING")
    await env.gateway.reap_jobs()
    assert suspended(env, submission) == [False]
    assert env.kube.cluster_patches == []


async def test_a_jobs_record_goes_once_kept_long_enough(env):
    submission = await submitted(env)
    ended(env, submission, ago=gw.JOB_RECORD_S + 1)
    await env.gateway.reap_jobs()
    assert env.kube.jobs == {}


async def test_a_job_is_deleted_only_once_it_ended(env):
    submission = await submitted(env)
    env.kube.clusters.pop(job_cluster(env))
    status, reason, _ = await job_call(env, "DELETE", f"/api/jobs/{submission}")
    assert status == 400
    assert "stop it first" in reason
    kuberay_reports(env, submission, jobStatus="STOPPED")
    status, _, body = await job_call(env, "DELETE", f"/api/jobs/{submission}")
    assert (status, json.loads(body)) == (200, {"deleted": True})
    assert env.kube.jobs == {}


async def test_stopping_a_job_whose_cluster_is_not_up_removes_it(env):
    submission = await submitted(env)
    env.kube.clusters.pop(job_cluster(env))
    status, _, body = await job_call(env, "POST", f"/api/jobs/{submission}/stop")
    assert (status, json.loads(body)) == (200, {"stopped": True})
    assert env.kube.jobs == {}


def stopped_on_head(env, submission):
    cluster = job_cluster(env, submission)
    stop = (cluster, "POST", f"/{cluster}/api/jobs/{submission}/stop")
    return stop in [call[:3] for call in env.heads.seen]


def waiting_for_workers(env, submission, age, ready=0):
    """The job runs on its head, which KubeRay does not follow before every worker is up."""
    cluster = job_cluster(env, submission)
    provisioning(env, cluster, age=age)
    env.kube.clusters[cluster]["status"]["readyWorkerReplicas"] = ready
    env.heads.jobs[cluster] = [running_job(submission)]


async def test_a_job_whose_workers_do_not_start_is_stopped_and_says_why(env):
    submission = await submitted(env)
    waiting_for_workers(env, submission, age=gw.PROVISION_TIMEOUT_S + 1)
    await env.gateway.reap_jobs()
    assert stopped_on_head(env, submission)
    # KubeRay would make a deleted cluster again.
    assert job_cluster(env, submission) in live(env)
    _, _, body = await job_call(env, path=f"/api/jobs/{submission}")
    details = json.loads(body)
    assert (details["status"], details["message"]) == (
        "STOPPED",
        gw.STOPPED_UNPROVISIONED,
    )
    env.heads.jobs[job_cluster(env, submission)] = [
        running_job(submission, status="STOPPED")
    ]
    await env.gateway.reap_jobs()
    assert suspended(env, submission) == [True]


async def test_a_job_still_within_its_time_to_start_is_kept(env):
    submission = await submitted(env)
    waiting_for_workers(env, submission, age=gw.PROVISION_TIMEOUT_S - 60)
    await env.gateway.reap_jobs()
    assert not stopped_on_head(env, submission)


@pytest.mark.parametrize(("asked", "stopped"), [("most", False), ("gpus", True)])
async def test_a_job_with_some_of_its_workers_runs_on_if_it_can_start_with_them(
    env, asked, stopped
):
    submission = await submitted(env, **{asked: "4"})
    waiting_for_workers(env, submission, age=gw.PROVISION_TIMEOUT_S + 1, ready=3)
    await env.gateway.reap_jobs()
    assert stopped_on_head(env, submission) is stopped


async def test_the_idle_reaper_leaves_a_jobs_cluster_to_kuberay(env):
    await submitted(env)
    idle(env, job_cluster(env))
    await env.gateway.reap_idle()
    assert live(env) == {job_cluster(env)}


async def test_a_jobs_gpus_count_as_taken_until_prometheus_sees_them(env):
    await submitted(env, gpus="8", memory="16")
    status, _, _ = await submit(env, memory="16")
    assert status == 429


async def test_without_prometheus_a_job_counts_against_the_budget_once(env):
    env.prometheus.up = False
    await submitted(env, gpus="4", memory="16")
    await submitted(env, gpus="4", memory="16")
    status, _, _ = await submit(env, memory="16")
    assert status == 429


async def test_a_rayjob_kubernetes_refuses_is_reported_and_frees_its_grant(env):
    env.kube.reject_create = True
    status, reason, _ = await submit(env)
    assert status == 503
    assert "invalid spec" in reason
    assert env.gateway.grants == {}


async def test_a_job_whose_token_secret_is_refused_is_removed(env):
    env.kube.reject_secret = True
    status, reason, _ = await submit(env)
    assert status == 503
    assert "token" in reason
    assert env.kube.jobs == {}


async def test_a_job_whose_head_does_not_start_in_time_is_removed(env, monkeypatch):
    monkeypatch.setattr(gw, "START_TIMEOUT_S", 0.2)
    env.heads.up = False
    status, reason, _ = await submit(env)
    assert status == 503
    assert "did not start in time" in reason
    assert env.kube.jobs == {}


async def test_a_job_on_a_ray_without_token_authentication_is_removed(env):
    env.heads.open = True
    status, reason, _ = await submit(env)
    assert status == 400
    assert "does not enforce" in reason
    assert env.kube.jobs == {}


async def test_a_failed_reading_of_jobs_is_reported(env):
    env.kube.fail_list = True
    assert (await job_call(env))[0] == 503
    env.kube.fail_list = False
    await submitted(env)
    env.kube.fail_get = True
    assert (await submit(env))[0] == 503


async def test_a_job_submitted_to_the_users_own_cluster_is_still_reached(env):
    assert await call(env) == [b"echo:ping"]
    env.heads.jobs["ray-train-user-a"] = [running_job("raysubmit_old")]
    status, _, body = await job_call(env, path="/api/jobs/raysubmit_old")
    assert (status, json.loads(body)["status"]) == (200, "RUNNING")


async def test_other_dashboard_calls_reach_the_users_own_cluster(env):
    assert await call(env) == [b"echo:ping"]
    path = "/api/v0/tasks?filter_keys=state&filter_predicates=%3D&filter_values=RUNNING&limit=1"
    status, _, body = await job_call(env, path=path)
    assert (status, json.loads(body)["data"]["result"]["total"]) == (200, 0)


async def test_the_job_reaper_waits_out_a_failed_listing(env, caplog):
    await submitted(env)
    env.kube.fail_list = True
    with caplog.at_level(logging.WARNING, logger="ray-train-gateway"):
        await env.gateway.reap_jobs()
    assert "listing Ray jobs: HTTP 500" in caplog.text
    assert len(env.kube.jobs) == 1


async def test_the_job_reaper_passes_over_a_job_being_deleted_and_outlives_a_bad_one(
    env, caplog
):
    first = await submitted(env)
    second = await submitted(env)
    for submission in (first, second):
        ended(env, submission, ago=gw.JOB_RECORD_S + 1)
    rayjob(env, first)["metadata"]["deletionTimestamp"] = "now"
    del rayjob(env, second)["metadata"]["creationTimestamp"]
    with caplog.at_level(logging.ERROR, logger="ray-train-gateway"):
        await env.gateway.reap_jobs()
    assert len(env.kube.jobs) == 2
    assert f"checking {rayjob(env, second)['metadata']['name']}" in caplog.text


async def tail(env, submission):
    """JobSubmissionClient.tail_job_logs, as the lines it yields."""
    lines = []
    url = f"{env.dashboard}/api/jobs/{submission}/logs/tail"
    async with env.session.ws_connect(url, headers=job_headers()) as ws:
        async for message in ws:
            assert message.type == WSMsgType.TEXT
            lines.append(message.data)
            env.heads.more_lines.set()
    return lines


async def test_an_ended_jobs_logs_are_kept_before_its_workers_go(env):
    submission = await submitted(env, gpus="2")
    env.heads.jobs[job_cluster(env)] = [running_job(submission, status="SUCCEEDED")]
    kuberay_reports(env, submission, jobStatus="SUCCEEDED", endTime=stamp())
    await env.gateway.reap_jobs()
    assert suspended(env, submission) == [True, True]
    job = rayjob(env)
    configmap = env.kube.configmaps[job["metadata"]["annotations"][gw.LOGS_ANNOTATION]]
    assert configmap["data"] == {"logs": "line 1\nline 2\n"}
    ((owner),) = configmap["metadata"]["ownerReferences"]
    assert (owner["kind"], owner["uid"]) == ("RayJob", job["metadata"]["uid"])
    # Its head, which has its logs no longer, is asked no more.
    ended(env, submission)
    env.heads.jobs.clear()
    status, _, body = await job_call(env, path=f"/api/jobs/{submission}/logs")
    assert (status, json.loads(body)) == (200, {"logs": "line 1\nline 2\n"})
    assert await tail(env, submission) == ["line 1\nline 2\n"]
    await env.gateway.reap_jobs()
    assert len(env.kube.configmaps) == 1


async def test_only_the_end_of_long_logs_is_kept(env, monkeypatch):
    monkeypatch.setattr(gw, "LOG_BYTES", 10)
    submission = await submitted(env)
    env.heads.jobs[job_cluster(env)] = [running_job(submission, status="FAILED")]
    kuberay_reports(env, submission, jobStatus="FAILED", endTime=stamp())
    await env.gateway.reap_jobs()
    (configmap,) = env.kube.configmaps.values()
    first, kept = configmap["data"]["logs"].split("\n", 1)
    assert "first lines are cut" in first
    assert kept == "line 2\n"


async def test_logs_that_could_not_be_kept_do_not_keep_the_gpus(env):
    submission = await submitted(env)
    kuberay_reports(env, submission, jobStatus="FAILED", endTime=stamp())
    await env.gateway.reap_jobs()
    assert suspended(env, submission) == [True]
    assert env.kube.configmaps == {}
    assert gw.LOGS_ANNOTATION not in rayjob(env)["metadata"].get("annotations", {})


async def test_a_jobs_log_tail_is_relayed_until_the_job_ends(env):
    submission = await submitted(env)
    env.heads.jobs[job_cluster(env)] = [running_job(submission)]
    assert await tail(env, submission) == ["line 1\n", "line 2\n"]


async def test_a_log_tail_ends_at_anything_but_a_line(env):
    submission = await submitted(env)
    env.heads.jobs[job_cluster(env)] = [running_job(submission, binary=True)]
    assert await tail(env, submission) == ["line 1\n"]


async def test_a_tail_to_a_session_gone_without_a_word_ends_quietly(
    env, monkeypatch, caplog
):
    """A session pod that vanished leaves its connection half open: only a write finds out."""

    class HalfOpen(web.WebSocketResponse):
        async def send_str(self, data, compress=None):
            raise ConnectionResetError("Cannot write to closing transport")

    submission = await submitted(env)
    monkeypatch.setattr(web, "WebSocketResponse", HalfOpen)
    env.heads.jobs[job_cluster(env)] = [running_job(submission)]
    env.heads.more_lines.set()
    assert await tail(env, submission) == []
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_the_log_tail_of_an_unknown_job_is_refused(env):
    submission = await submitted(env)
    with pytest.raises(WSServerHandshakeError) as e:
        await tail(env, submission)
    assert e.value.status == 404


@pytest.mark.parametrize("call", ["http", "websocket"])
async def test_an_unreachable_head_is_reported(env, monkeypatch, call):
    submission = await submitted(env)
    port = free_port()
    monkeypatch.setattr(gw, "head_url", lambda cluster: f"http://127.0.0.1:{port}")
    if call == "http":
        assert (await job_call(env, path=f"/api/jobs/{submission}"))[0] == 503
    else:
        with pytest.raises(WSServerHandshakeError) as e:
            await tail(env, submission)
        assert e.value.status == 503


# --- jobs on NRP ---------------------------------------------------------------


class FakeNrp:
    """NRP's API as the gateway sees it: RayJobs in interlink-cms, and their submitters' pods and logs."""

    def __init__(self):
        self.jobs = {}
        self.pods = {}
        self.fail_list = False

    def app(self):
        rayjobs = "/apis/ray.io/v1/namespaces/interlink-cms/rayjobs"
        pods = "/api/v1/namespaces/interlink-cms/pods"

        async def create(request):
            body = await request.json()
            body["metadata"]["creationTimestamp"] = stamp(0)
            body["status"] = {
                "jobDeploymentStatus": "Suspended"
                if body["spec"]["suspend"]
                else "Initializing"
            }
            self.jobs[body["metadata"]["name"]] = body
            return web.json_response(body, status=201)

        async def listing(request):
            if self.fail_list:
                return web.json_response({"message": "down"}, status=500)
            return web.json_response(
                {"items": selected(request, list(self.jobs.values()))}
            )

        async def patch(request):
            assert request.content_type == "application/merge-patch+json"
            job = self.jobs[request.match_info["name"]]
            change = json.loads(await request.read())
            job["metadata"].setdefault("annotations", {}).update(
                (change.get("metadata") or {}).get("annotations") or {}
            )
            job["spec"].update(change.get("spec") or {})
            if change.get("spec", {}).get("suspend") is False:
                job["status"] = {"jobDeploymentStatus": "Initializing"}
            return web.json_response(job)

        async def delete(request):
            self.jobs.pop(request.match_info["name"], None)
            return web.json_response({})

        async def pod_list(request):
            name = request.query["labelSelector"].removeprefix("job-name=")
            items = [
                {"metadata": {"name": pod}, "status": {"phase": "Running"}}
                for pod, (job, _) in self.pods.items()
                if job == name
            ]
            return web.json_response({"items": items})

        async def log(request):
            _, lines = self.pods[request.match_info["pod"]]
            return web.Response(text="".join(lines))

        app = web.Application()
        app.router.add_post(rayjobs, create)
        app.router.add_get(rayjobs, listing)
        app.router.add_patch(rayjobs + "/{name}", patch)
        app.router.add_delete(rayjobs + "/{name}", delete)
        app.router.add_get(pods, pod_list)
        app.router.add_get(pods + "/{pod}/log", log)
        return app


class FakeBucket:
    def __init__(self):
        self.name = "bucket"
        # key -> (body, when written)
        self.objects = {}

    async def put(self, key, body):
        self.objects[key] = (body, time.time())

    async def exists(self, key):
        return key in self.objects

    async def delete_prefix(self, prefix):
        gone = [k for k in self.objects if k.startswith(prefix + "/")]
        for key in gone:
            del self.objects[key]
        return len(gone)

    async def jobs(self):
        newest = {}
        for key, (_, written) in self.objects.items():
            job = key.removeprefix("ray-nrp/jobs/").split("/", 1)[0]
            newest[job] = max(newest.get(job, 0.0), written)
        return newest


def nrp_node(name, gpus, model="NVIDIA A10"):
    return (
        [
            sample(gpus, node=name, resource="nvidia_com_gpu"),
            sample(64, node=name, resource="cpu"),
            sample(512 * 2**30, node=name, resource="memory"),
        ],
        sample(1, Hostname=name, modelName=model),
    )


@pytest.fixture
async def nrp_env(env, monkeypatch):
    """The env, with NRP's API, its S3 bucket and its Prometheus: four free A10s and two V100s."""
    fake = FakeNrp()
    nodes = [
        nrp_node("west-1", 3),
        nrp_node("west-2", 1),
        nrp_node("east-1", 2, "Tesla V100-SXM2-16GB"),
    ]
    answers = {
        nrp_gpus.ALLOCATABLE: [s for n in nodes for s in n[0]],
        nrp_gpus.REQUESTED: [],
        nrp_gpus.UNSCHEDULABLE: [],
        nrp_gpus.MODELS: [n[1] for n in nodes],
        nrp_gpus.MEMORY: [
            sample(23_028, modelName="NVIDIA A10"),
            sample(16_179, modelName="Tesla V100-SXM2-16GB"),
        ],
        **{promql: [] for promql in gw.nrp_usage_queries("interlink-cms")},
    }

    utilization = {}

    async def query(request):
        promql = request.query["query"]
        if promql.startswith("avg_over_time(DCGM_FI_DEV_GPU_UTIL"):
            busy = [v for c, v in utilization.items() if f'pod=~"{c}-' in promql]
            gpus = busy[0] if busy and isinstance(busy[0], list) else busy
            # A GPU that has run for less than the window has no sample that far back.
            if " offset " in promql:
                gpus = [b for b in gpus if b not in env.young_gpus]
            return web.json_response({"data": {"result": [sample(b) for b in gpus]}})
        return web.json_response({"data": {"result": answers[promql]}})

    prometheus = web.Application()
    prometheus.router.add_get("/api/v1/query", query)
    servers = [TestServer(fake.app()), TestServer(prometheus)]
    for server in servers:
        await server.start_server()
    api = gw.nrp_jobs.NrpApi.__new__(gw.nrp_jobs.NrpApi)
    api.server = str(servers[0].make_url("")).rstrip("/")
    api.namespace, api.http = "interlink-cms", None
    api.token_file = Path("/nonexistent/token")
    api.tls = ssl.create_default_context()
    env.gateway.nrp, env.gateway.bucket = api, FakeBucket()
    monkeypatch.setattr(
        gw, "NRP_PROMETHEUS_URL", str(servers[1].make_url("")).rstrip("/")
    )
    env.nrp, env.answers, env.utilization = fake, answers, utilization
    env.young_gpus = set()
    yield env
    await api.close()
    for server in servers:
        await server.close()


INPUTS = "/work/users/user-a/skims"
OUTPUT = "/work/users/user-a/runs"


async def nrp_call(
    env, method="GET", path="/api/jobs/", body=None, site="nrp", **asked
):
    return await job_call(env, method, path, body, site=site, **asked)


async def nrp_submit(env, body=None, **asked):
    body = body or {"entrypoint": "python train.py"}
    return await nrp_call(env, "POST", "/api/jobs/", json.dumps(body), **asked)


async def nrp_submitted(env, **asked):
    status, _, body = await nrp_submit(env, **asked)
    assert status == 200, body
    return json.loads(body)["submission_id"]


def nrp_job(env, submission=None):
    if submission is None:
        (job,) = env.nrp.jobs.values()
        return job
    (job,) = (j for j in env.nrp.jobs.values() if j["spec"]["jobId"] == submission)
    return job


def nrp_workers(job):
    (group,) = job["spec"]["rayClusterSpec"]["workerGroupSpecs"]
    affinity = group["template"]["spec"].get("affinity")
    if affinity is None:
        return group["replicas"], None
    (term,) = affinity["nodeAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]["nodeSelectorTerms"]
    return group["replicas"], term["matchExpressions"][0]["values"]


async def details(env, submission):
    status, _, body = await job_call(env, path=f"/api/jobs/{submission}")
    assert status == 200, body
    return json.loads(body)


def copied(env, name, condition="Complete"):
    """The Geddes Job `name` ended so."""
    env.kube.batch[name]["status"] = {
        "conditions": [{"type": condition, "status": "True"}]
    }


def kuberay_ends(env, submission, state="SUCCEEDED"):
    job = nrp_job(env, submission)
    job["status"] = {
        "jobDeploymentStatus": "Complete",
        "jobStatus": state,
        "message": "Job finished successfully.",
        "endTime": stamp(0),
    }


async def test_a_job_on_nrp_is_a_rayjob_there_named_for_no_one(nrp_env):
    env = nrp_env
    status, _, body = await nrp_submit(env)
    assert status == 200
    submission = json.loads(body)["submission_id"]
    assert json.loads(body) == {"job_id": submission, "submission_id": submission}
    job = nrp_job(env)
    assert job["spec"]["jobId"] == submission
    assert job["spec"]["entrypoint"] == "python train.py"
    # Without inputs it starts at once, on any GPU.
    assert job["spec"]["suspend"] is False
    # Its cluster goes as soon as it ends; its log is its submitter's.
    assert job["spec"]["ttlSecondsAfterFinished"] == 0
    assert nrp_workers(job) == (1, None)
    assert "user-a" not in json.dumps(job)
    # Nothing runs at Purdue.
    assert env.kube.jobs == {} and env.kube.clusters == {} and env.kube.batch == {}


async def test_a_job_on_nrp_asking_for_gpu_memory_runs_on_gpus_that_have_it(nrp_env):
    await nrp_submitted(nrp_env, gpus="4", memory="24")
    assert nrp_workers(nrp_job(nrp_env)) == (4, ["NVIDIA-A10"])


async def test_a_job_on_nrp_of_up_to_some_workers_takes_those_with_room(nrp_env):
    nrp_env.answers[nrp_gpus.REQUESTED] = [
        sample(1, node="west-2", resource="nvidia_com_gpu")
    ]
    await nrp_submitted(nrp_env, most="9")
    assert nrp_workers(nrp_job(nrp_env))[0] == 5


async def test_a_job_on_nrp_of_a_number_of_workers_is_created_without_room_for_them(
    nrp_env,
):
    env = nrp_env
    env.answers[nrp_gpus.REQUESTED] = [
        sample(3, node="west-1", resource="nvidia_com_gpu")
    ]
    submission = await nrp_submitted(env, gpus="4")
    job = nrp_job(env)
    # NRP's scheduler starts its workers as room comes, or the gateway stops it in time.
    assert (job["spec"]["suspend"], nrp_workers(job)[0]) == (False, 4)
    job["metadata"]["annotations"][gw.SINCE_ANNOTATION] = stamp(
        gw.NRP_START_TIMEOUT_S + 1
    )
    await env.gateway.reap_nrp()
    found = await details(env, submission)
    assert (found["status"], found["message"]) == ("STOPPED", gw.STOPPED_NOT_STARTED)


async def test_a_job_on_nrp_asks_for_no_more_workers_than_its_gpus_hold_empty(
    nrp_env,
):
    status, reason, _ = await nrp_submit(nrp_env, gpus="7")
    assert status == 429
    assert "GPU nodes have room for at most 6" in reason
    status, reason, _ = await nrp_submit(nrp_env, gpus="5", memory="20")
    assert status == 429
    assert "GPUs of 20 GB or more have room for at most 4" in reason
    # Room taken by other pods still counts: such a job waits for it.
    await nrp_submitted(nrp_env, gpus="6")
    await nrp_submitted(nrp_env, gpus="6")


async def test_a_job_on_nrp_asking_for_more_gpu_memory_than_any_has_is_refused(
    nrp_env,
):
    status, reason, _ = await nrp_submit(nrp_env, memory="80")
    assert (status, reason) == (400, "No GPU on NRP has 80 GB")
    status, reason, _ = await nrp_submit(nrp_env, memory="lots")
    assert status == 400
    assert "is a number of GB" in reason
    assert nrp_env.nrp.jobs == {}


async def test_a_job_on_nrp_left_suspended_for_placing_is_started(nrp_env):
    env = nrp_env
    submission = await nrp_submitted(env)
    job = nrp_job(env)
    job["spec"]["suspend"] = True
    job["metadata"]["annotations"][gw.STAGE_ANNOTATION] = "placing"
    await env.gateway.reap_nrp()
    assert job["spec"]["suspend"] is False
    assert job["metadata"]["annotations"][gw.STAGE_ANNOTATION] == "running"
    assert (await details(env, submission))["status"] == "PENDING"


async def test_a_job_on_nrp_is_refused_while_nrp_prometheus_shows_no_nodes(nrp_env):
    nrp_env.answers[nrp_gpus.ALLOCATABLE] = []
    status, reason, _ = await nrp_submit(nrp_env)
    assert status == 503
    assert "none of its GPU nodes" in reason
    assert nrp_env.nrp.jobs == {}


async def test_a_job_on_nrp_is_refused_while_nrp_prometheus_does_not_answer(nrp_env):
    del nrp_env.answers[nrp_gpus.ALLOCATABLE]
    status, reason, _ = await nrp_submit(nrp_env)
    assert status == 503
    assert "none of its GPU nodes" in reason
    assert nrp_env.nrp.jobs == {}


@pytest.mark.parametrize("workers", ["0", "-1", "two", "1.5", "007"])
async def test_a_job_on_nrp_asks_for_a_whole_number_of_workers(nrp_env, workers):
    for setting in ("gpus", "most"):
        status, reason, _ = await nrp_submit(nrp_env, **{setting: workers})
        assert status == 400
        assert "whole number of workers" in reason
    assert nrp_env.nrp.jobs == {}


async def own_cluster(env, method, token="session-a", path="/af/cluster", **asked):
    async with env.session.request(
        method, env.dashboard + path, headers=job_headers(token, **asked)
    ) as r:
        body = await r.json() if r.status == 200 else None
        return r.status, r.reason, body


async def test_a_user_with_no_cluster_is_told_so_and_none_starts(env):
    assert (await own_cluster(env, "GET"))[2] == {"exists": False}
    assert env.kube.clusters == {}


async def test_a_cluster_starts_in_the_shape_asked_and_reports_it(env):
    status, _, found = await own_cluster(env, "POST", most="2", cpus="4")
    assert status == 200
    assert found["exists"] is True
    assert (found["name"], found["workers"]) == ("ray-train-user-a", 2)
    assert found["cpus_per_worker"] == "4"
    assert "ray-train-user-a" in env.kube.clusters
    assert (await own_cluster(env, "GET"))[2]["workers"] == 2


async def test_a_cluster_is_not_for_nrp(env):
    status, reason, _ = await own_cluster(env, "POST", site="nrp")
    assert status == 400
    assert "Ray Client reaches your own cluster" in reason


async def test_a_call_with_no_token_reaches_no_cluster(env):
    async with env.session.get(env.dashboard + "/af/cluster") as r:
        assert r.status == 401


async def test_stopping_a_cluster_removes_it_and_tells_its_clients(env):
    await own_cluster(env, "POST")
    env.gateway.clients["ray-train-user-a"] = {"client"}
    assert (await own_cluster(env, "DELETE"))[0] == 200
    assert (await own_cluster(env, "GET"))[2] == {"exists": False}
    assert env.gateway.gone["client"][1] == gw.REMOVED_BY_USER


async def test_stopping_no_cluster_says_so(env):
    status, reason, _ = await own_cluster(env, "DELETE")
    assert (status, reason) == (404, "You have no Ray cluster")


async def test_a_busy_cluster_stops_only_by_force(env, monkeypatch):
    await own_cluster(env, "POST")

    async def busy(cluster):
        return True

    monkeypatch.setattr(env.gateway, "busy", busy)
    status, reason, _ = await own_cluster(env, "DELETE")
    assert status == 409
    assert "runs tasks or jobs" in reason
    assert (await own_cluster(env, "GET"))[2]["exists"] is True
    assert (await own_cluster(env, "DELETE", path="/af/cluster?force=true"))[0] == 200
    assert (await own_cluster(env, "GET"))[2] == {"exists": False}


def free_gpus_of(gateway, monkeypatch, free):
    async def answer():
        return free and SimpleNamespace(free_gpus=lambda shape: free)

    monkeypatch.setattr(gateway, "node_room", answer)


async def test_capacity_counts_workers_of_a_shape_at_both_sites(nrp_env, monkeypatch):
    free_gpus_of(
        nrp_env.gateway,
        monkeypatch,
        {"nvidia.com/mig-1g.5gb": (3, 1), "nvidia.com/gpu": (2, 2)},
    )
    nrp_env.answers[nrp_gpus.REQUESTED] = [
        sample(1, node="west-2", resource="nvidia_com_gpu")
    ]
    found = await nrp_env.gateway.capacity({})
    purdue, on_nrp = found["purdue"], found["nrp"]
    assert (purdue["workers_free"], purdue["workers_preemptible"]) == (5, 3)
    assert purdue["workers_most"] == 22
    # Taken room counts now, and not for the most a job may ask for.
    assert (on_nrp["workers_free"], on_nrp["workers_most"]) == (5, 6)
    assert [(m["model"], m["workers"]) for m in on_nrp["models"]] == [
        ("NVIDIA A10", 3),
        ("Tesla V100-SXM2-16GB", 2),
    ]


async def test_capacity_of_a_shape_only_t4s_can_be(nrp_env, monkeypatch):
    free_gpus_of(
        nrp_env.gateway,
        monkeypatch,
        {"nvidia.com/mig-1g.5gb": (3, 0), "nvidia.com/gpu": (5, 1)},
    )
    found = await nrp_env.gateway.capacity(
        {gw.MEMORY_METADATA: "16", gw.PER_WORKER_METADATA: "2"}
    )
    assert found["purdue"]["workers_free"] == 2
    assert found["purdue"]["workers_most"] == 4
    assert [k["resource"] for k in found["purdue"]["kinds"]] == ["nvidia.com/gpu"]
    assert found["nrp"] is None


async def test_capacity_is_unknown_rather_than_zero_without_metrics(
    nrp_env, monkeypatch
):
    free_gpus_of(nrp_env.gateway, monkeypatch, None)
    del nrp_env.answers[nrp_gpus.ALLOCATABLE]
    found = await nrp_env.gateway.capacity({})
    assert found["purdue"]["known"] is False
    assert found["nrp"]["known"] is False


async def test_capacity_of_more_gpu_memory_than_purdues_gpus_have_is_nrps(
    nrp_env, monkeypatch
):
    free_gpus_of(
        nrp_env.gateway,
        monkeypatch,
        {"nvidia.com/mig-1g.5gb": (3, 0), "nvidia.com/gpu": (5, 1)},
    )
    found = await nrp_env.gateway.capacity({gw.MEMORY_METADATA: "20"})
    assert (found["purdue"]["workers_most"], found["purdue"]["kinds"]) == (0, [])
    on_nrp = found["nrp"]
    assert (on_nrp["workers_free"], on_nrp["workers_most"]) == (4, 4)
    assert [m["model"] for m in on_nrp["models"]] == ["NVIDIA A10"]
    found = await nrp_env.gateway.capacity({gw.MEMORY_METADATA: "4000"})
    assert (found["purdue"]["workers_most"], found["nrp"]["workers_most"]) == (0, 0)


async def test_capacity_refuses_gpu_memory_that_is_no_number(nrp_env):
    with pytest.raises(gw.Refused, match="is a number of GB"):
        await nrp_env.gateway.capacity({gw.MEMORY_METADATA: "lots"})


async def test_the_code_a_job_on_nrp_uploads_reaches_it_through_its_s3_prefix(nrp_env):
    env = nrp_env
    path = "/api/packages/gcs/_ray_pkg_1.zip"
    assert (await nrp_call(env, "GET", path))[0] == 404
    assert (await nrp_call(env, "PUT", path, b"zip"))[0] == 200
    assert (await nrp_call(env, "GET", path))[0] == 200
    body = {
        "entrypoint": "python train.py",
        "runtime_env": {"working_dir": "gcs://_ray_pkg_1.zip"},
    }
    assert (await nrp_submit(env, body))[0] == 200
    job = nrp_job(env)
    name = job["metadata"]["name"]
    assert (
        env.gateway.bucket.objects[f"ray-nrp/jobs/{name}/_ray_pkg_1.zip"][0] == b"zip"
    )
    assert yaml.safe_load(job["spec"]["runtimeEnvYAML"]) == {
        "working_dir": f"s3://bucket/ray-nrp/jobs/{name}/_ray_pkg_1.zip"
    }


async def test_a_job_on_nrp_has_its_inputs_copied_there_and_its_outputs_back(nrp_env):
    env = nrp_env
    submission = await nrp_submitted(env, inputs=INPUTS, output=OUTPUT)
    job = nrp_job(env)
    name = job["metadata"]["name"]
    prefix = f"s3://bucket/ray-nrp/jobs/{name}"
    assert yaml.safe_load(job["spec"]["runtimeEnvYAML"])["env_vars"] == {
        "AF_INPUTS": f"{prefix}/inputs",
        "AF_OUTPUT": f"{prefix}/output",
    }
    # NRP sees no AF path, which names its user.
    assert "user-a" not in json.dumps(job)
    copy_in, copy_out = env.kube.batch[f"{name}-in"], env.kube.batch[f"{name}-out"]
    pod = copy_in["spec"]["template"]["spec"]
    assert pod["containers"][0]["command"][-3:] == ["in", INPUTS, f"{prefix}/inputs"]
    assert (
        pod["securityContext"]["runAsUser"],
        pod["securityContext"]["runAsGroup"],
    ) == (5001, 500)
    assert (copy_in["spec"]["suspend"], copy_out["spec"]["suspend"]) == (False, True)
    assert (await details(env, submission))["message"] == "Copying its inputs to NRP."
    assert job["spec"]["suspend"] is True

    copied(env, f"{name}-in")
    await env.gateway.reap_nrp()
    assert job["spec"]["suspend"] is False
    assert nrp_workers(job) == (1, None)

    kuberay_ends(env, submission)
    # Before the reaper's next pass, as after it.
    assert (await details(env, submission))["status"] == "RUNNING"
    await env.gateway.reap_nrp()
    found = await details(env, submission)
    # Not ended for its client before its outputs are back.
    assert (found["status"], found["message"]) == (
        "RUNNING",
        "The job is SUCCEEDED: copying its outputs back.",
    )
    assert copy_out["spec"]["suspend"] is False

    await env.gateway.bucket.put(f"ray-nrp/jobs/{name}/output/model.pt", b"m")
    copied(env, f"{name}-out")
    await env.gateway.reap_nrp()
    assert (await details(env, submission))["status"] == "SUCCEEDED"
    assert env.gateway.bucket.objects == {}


async def test_a_job_on_nrp_whose_inputs_could_not_be_copied_says_so(nrp_env):
    env = nrp_env
    submission = await nrp_submitted(env, inputs=INPUTS)
    name = nrp_job(env)["metadata"]["name"]
    copied(env, f"{name}-in", "Failed")
    await env.gateway.reap_nrp()
    found = await details(env, submission)
    assert (found["status"], found["message"]) == ("STOPPED", gw.STOPPED_INPUTS)


async def test_a_job_on_nrp_stopped_before_it_started_copies_nothing_back(nrp_env):
    env = nrp_env
    submission = await nrp_submitted(env, inputs=INPUTS, output=OUTPUT)
    name = nrp_job(env)["metadata"]["name"]
    copied(env, f"{name}-in", "Failed")
    await env.gateway.reap_nrp()
    await env.gateway.reap_nrp()
    found = await details(env, submission)
    assert (found["status"], found["message"]) == ("STOPPED", gw.STOPPED_INPUTS)
    assert env.kube.batch[f"{name}-out"]["spec"]["suspend"] is True


async def test_a_job_on_nrp_whose_outputs_could_not_be_copied_back_says_so(nrp_env):
    env = nrp_env
    submission = await nrp_submitted(env, output=OUTPUT)
    job = nrp_job(env)
    name = job["metadata"]["name"]
    kept = f"ray-nrp/jobs/{name}/output/model.pt"
    await env.gateway.bucket.put(kept, b"m")
    kuberay_ends(env, submission)
    await env.gateway.reap_nrp()
    copied(env, f"{name}-out", "Failed")
    await env.gateway.reap_nrp()
    await env.gateway.reap_nrp()
    found = await details(env, submission)
    assert found["status"] == "SUCCEEDED"
    assert found["message"].endswith(gw.OUTPUT_FAILED)
    # What did not come back stays, until the job's record goes.
    assert list(env.gateway.bucket.objects) == [kept]
    job["metadata"]["annotations"][gw.SINCE_ANNOTATION] = stamp(gw.JOB_RECORD_S + 1)
    await env.gateway.reap_nrp()
    assert env.gateway.bucket.objects == {} and env.nrp.jobs == {}


@pytest.mark.parametrize(
    "setting, path",
    [
        ("inputs", "/etc/passwd"),
        ("inputs", "relative/dir"),
        ("inputs", "/work/../etc"),
        # The top of shared storage.
        ("output", "/depot/cms/runs"),
        ("output", "/work/runs"),
        ("output", "/depot/cms/runs/"),
    ],
)
async def test_data_off_the_users_storage_is_refused(nrp_env, setting, path):
    status, reason, _ = await nrp_submit(nrp_env, **{setting: path})
    assert status == 400
    assert SETTINGS[setting] in reason
    assert nrp_env.nrp.jobs == {}


async def test_an_output_at_the_top_of_shared_storage_is_refused_at_purdue(env):
    status, reason, _ = await submit(env, output="/depot/cms/runs")
    assert status == 400
    assert gw.OUTPUT_METADATA in reason
    assert env.kube.clusters == {}


async def test_a_job_at_purdue_finds_its_data_at_its_paths(env):
    await submitted(env, inputs=INPUTS, output=OUTPUT)
    sent = json.loads(env.heads.seen[-1][4])
    assert sent["runtime_env"]["env_vars"] == {"AF_INPUTS": INPUTS, "AF_OUTPUT": OUTPUT}


@pytest.mark.parametrize("setting", ["env_path", "cpus", "per_worker"])
async def test_a_job_on_nrp_takes_no_setting_of_a_cluster_at_purdue(nrp_env, setting):
    status, reason, _ = await nrp_submit(nrp_env, **{setting: "2"})
    assert status == 400
    assert gw.WORKERS_METADATA in reason
    assert nrp_env.nrp.jobs == {}


async def test_a_site_the_gateway_does_not_know_is_refused(nrp_env):
    status, reason, _ = await nrp_call(nrp_env, path="/api/version", site="mars")
    assert status == 400
    assert "purdue" in reason


async def test_ray_client_does_not_reach_nrp(env):
    assert await refused(env, site="nrp") == grpc.StatusCode.INVALID_ARGUMENT


async def test_without_nrp_a_job_for_it_is_refused(env):
    status, reason, _ = await nrp_submit(env)
    assert status == 503
    assert "not enabled" in reason


async def test_a_job_on_nrp_is_followed_from_its_rayjob_and_its_submitter(nrp_env):
    env = nrp_env
    submission = await nrp_submitted(env)
    await submit(env)
    status, _, body = await job_call(env)
    listed = [j["submission_id"] for j in json.loads(body)]
    assert len(listed) == 2 and submission in listed
    job = nrp_job(env)
    job["status"] = {"jobDeploymentStatus": "Running", "jobStatus": "RUNNING"}
    assert (await details(env, submission))["status"] == "RUNNING"
    env.nrp.pods["submitter"] = (job["metadata"]["name"], ["line 1\n", "line 2\n"])
    status, _, body = await job_call(env, path=f"/api/jobs/{submission}/logs")
    assert json.loads(body) == {"logs": "line 1\nline 2\n"}
    assert await tail(env, submission) == ["line 1\n", "line 2\n"]


async def test_stopping_a_job_on_nrp_keeps_its_record_and_deletes_its_code(nrp_env):
    env = nrp_env
    await nrp_call(env, "PUT", "/api/packages/gcs/_ray_pkg_1.zip", b"zip")
    submission = await nrp_submitted(env)
    status, _, body = await job_call(env, "POST", f"/api/jobs/{submission}/stop")
    assert (status, json.loads(body)) == (200, {"stopped": True})
    assert nrp_job(env)["spec"]["suspend"] is True
    found = await details(env, submission)
    assert (found["status"], found["message"]) == ("STOPPED", gw.STOPPED_BY_USER)
    await env.gateway.reap_nrp()
    assert env.gateway.bucket.objects == {}
    status, _, body = await job_call(env, "DELETE", f"/api/jobs/{submission}")
    assert (status, json.loads(body)) == (200, {"deleted": True})
    assert env.nrp.jobs == {}


async def test_a_job_on_nrp_is_deleted_only_once_its_outputs_are_back(nrp_env):
    env = nrp_env
    submission = await nrp_submitted(env, output=OUTPUT)
    kuberay_ends(env, submission)
    await env.gateway.reap_nrp()
    status, reason, _ = await job_call(env, "DELETE", f"/api/jobs/{submission}")
    assert status == 400
    assert "copied back" in reason


async def test_users_reach_only_their_own_jobs_on_nrp(nrp_env):
    env = nrp_env
    submission = await nrp_submitted(env)
    status, _, body = await job_call(env, token="session-b")
    assert json.loads(body) == []
    status, _, _ = await job_call(
        env, path=f"/api/jobs/{submission}", token="session-b"
    )
    assert status == 404


def running_for(env, submission, seconds, cluster="c1"):
    """KubeRay's status of a job that has run `seconds`, on `cluster`."""
    nrp_job(env, submission)["status"] = {
        "jobDeploymentStatus": "Running",
        "jobStatus": "RUNNING",
        "rayClusterName": cluster,
        "rayJobInfo": {"startTime": stamp(seconds)},
    }


async def test_a_job_on_nrp_whose_gpus_sit_idle_is_stopped_and_says_why(nrp_env):
    env = nrp_env
    submission = await nrp_submitted(env, output=OUTPUT)
    running_for(env, submission, gw.NRP_UTILIZATION_WINDOW_S + 60)
    env.utilization["c1"] = 12.4
    await env.gateway.reap_nrp()
    job = nrp_job(env)
    assert job["spec"]["suspend"] is True
    message = job["metadata"]["annotations"][gw.STOPPED_ANNOTATION]
    assert message.startswith("Its idlest GPU was 12% busy over the last 30 minutes")
    # What it wrote is still copied back, from the reaper's next pass.
    assert (await details(env, submission))["status"] == "RUNNING"
    await env.gateway.reap_nrp()
    assert env.kube.batch[f"{job['metadata']['name']}-out"]["spec"]["suspend"] is False


async def test_a_job_on_nrp_with_one_idle_gpu_is_stopped_though_its_average_is_high(
    nrp_env,
):
    env = nrp_env
    submission = await nrp_submitted(env, most="4")
    running_for(env, submission, gw.NRP_UTILIZATION_WINDOW_S + 60)
    # A hung rank: NCCL spins on the GPUs that wait, while the others do nothing.
    env.utilization["c1"] = [100.0, 100.0, 0.0, 0.0]
    await env.gateway.reap_nrp()
    message = nrp_job(env)["metadata"]["annotations"][gw.STOPPED_ANNOTATION]
    assert message.startswith("Its idlest GPU was 0% busy")


@pytest.mark.parametrize(
    "seconds, busy",
    [
        (gw.NRP_UTILIZATION_WINDOW_S + 60, 85.0),
        (gw.NRP_UTILIZATION_WINDOW_S + 60, [85.0, 62.0]),
        (gw.NRP_UTILIZATION_WINDOW_S - 60, 5.0),
        (gw.NRP_UTILIZATION_WINDOW_S + 60, None),
    ],
    ids=["busy", "all-gpus-busy", "young", "unreported"],
)
async def test_a_job_on_nrp_is_kept_unless_long_idle(nrp_env, seconds, busy):
    env = nrp_env
    submission = await nrp_submitted(env)
    running_for(env, submission, seconds)
    if busy is not None:
        env.utilization["c1"] = busy
    await env.gateway.reap_nrp()
    assert gw.STOPPED_ANNOTATION not in nrp_job(env)["metadata"]["annotations"]


async def test_a_job_on_nrp_is_not_judged_by_the_gpu_of_a_replaced_worker(nrp_env):
    env = nrp_env
    submission = await nrp_submitted(env, most="4")
    running_for(env, submission, gw.NRP_UTILIZATION_WINDOW_S + 60)
    env.utilization["c1"] = [85.0, 3.0]
    env.young_gpus.add(3.0)
    await env.gateway.reap_nrp()
    assert gw.STOPPED_ANNOTATION not in nrp_job(env)["metadata"]["annotations"]


async def test_jobs_at_purdue_are_listed_while_nrp_does_not_answer(nrp_env, caplog):
    env = nrp_env
    await submit(env)
    env.nrp.fail_list = True
    status, _, body = await job_call(env)
    assert (status, len(json.loads(body))) == (200, 1)
    assert "listing jobs on NRP" in caplog.text


def holds(env, held, busy):
    """NRP's Prometheus reports the pods' GPUs, {pod: (phase, GPUs)}, and how busy each GPU is, {pod: percent}."""
    queried_held, queried_busy = gw.nrp_usage_queries("interlink-cms")
    env.answers[queried_held] = [
        sample(gpus, pod=pod, phase=phase) for pod, (phase, gpus) in held.items()
    ]
    env.answers[queried_busy] = [
        sample(percent, pod=pod, gpu=str(i))
        for i, (pod, percent) in enumerate(busy.items())
    ]


def nrp_samples(text):
    return sorted(
        line for line in text.splitlines() if line.startswith("ray_train_nrp_")
    )


async def test_metrics_name_the_user_gpus_and_utilization_of_each_job_on_nrp(nrp_env):
    env = nrp_env
    mine = await nrp_submitted(env)
    theirs = await nrp_submitted(env, token="session-b")
    running_for(env, mine, 60, cluster="c1")
    running_for(env, theirs, 60, cluster="c2")
    holds(
        env,
        held={
            "c1-gpu-worker-a": ("Running", 1),
            "c1-gpu-worker-b": ("Running", 1),
            "c1-gpu-worker-c": ("Pending", 1),
            "c2-gpu-worker-a": ("Pending", 1),
            "other-pod": ("Running", 1),
        },
        busy={"c1-gpu-worker-a": 90.0, "c1-gpu-worker-b": 30.0, "other-pod": 100.0},
    )
    await env.gateway.reap_nrp()
    status, text = await scrape(env)
    assert status == 200
    assert nrp_samples(text) == sorted(
        [
            'ray_train_nrp_job_gpus{ray_cluster="c1",user="user-a",phase="Pending"} 1',
            'ray_train_nrp_job_gpus{ray_cluster="c1",user="user-a",phase="Running"} 2',
            'ray_train_nrp_job_gpus{ray_cluster="c2",user="user-b-cern",phase="Pending"} 1',
            'ray_train_nrp_job_gpu_utilization{ray_cluster="c1",user="user-a"} 0.6',
        ]
    )


async def test_a_job_on_nrp_whose_owner_has_no_known_name_is_reported_without_one(
    nrp_env,
):
    env = nrp_env
    submission = await nrp_submitted(env)
    running_for(env, submission, 60)
    nrp_job(env)["metadata"]["labels"][gw.OWNER_LABEL] = "0" * 32
    holds(env, held={"c1-gpu-worker-a": ("Running", 1)}, busy={})
    await env.gateway.reap_nrp()
    await env.gateway.reap_nrp()
    _, text = await scrape(env)
    assert nrp_samples(text) == [
        'ray_train_nrp_job_gpus{ray_cluster="c1",user="",phase="Running"} 1'
    ]
    # Every page once: the Hub is asked again only after the user cache's time.
    assert LISTINGS == [0, 2, 4]


async def test_a_workload_accounts_job_on_nrp_is_named_without_the_hub(nrp_env):
    env = nrp_env
    submission = await nrp_submitted(env)
    running_for(env, submission, 60)
    nrp_job(env)["metadata"]["labels"][gw.OWNER_LABEL] = gw.nrp_jobs.owner_key(
        WORKLOAD_CLUSTER, WORKLOAD["name"]
    )
    holds(env, held={"c1-gpu-worker-a": ("Running", 1)}, busy={})
    await env.gateway.reap_nrp()
    _, text = await scrape(env)
    assert nrp_samples(text) == [
        f'ray_train_nrp_job_gpus{{ray_cluster="c1",user="{WORKLOAD["name"]}",phase="Running"}} 1'
    ]
    assert LISTINGS == []


async def test_metrics_leave_out_jobs_on_nrp_while_nrp_does_not_say_what_they_hold(
    nrp_env,
):
    env = nrp_env
    submission = await nrp_submitted(env)
    running_for(env, submission, 60)
    holds(env, held={"c1-gpu-worker-a": ("Running", 1)}, busy={})
    await env.gateway.reap_nrp()
    env.nrp.fail_list = True
    await env.gateway.reap_nrp()
    status, text = await scrape(env)
    assert status == 200
    assert nrp_samples(text) == []


async def test_the_nrp_reaper_ends_what_did_not_start_and_forgets_old_records(nrp_env):
    env = nrp_env
    bucket = env.gateway.bucket
    old = await nrp_submitted(env)
    stuck = await nrp_submitted(env)
    kuberay_ends(env, old, "FAILED")
    await env.gateway.reap_nrp()
    nrp_job(env, old)["metadata"]["annotations"][gw.SINCE_ANNOTATION] = stamp(
        gw.JOB_RECORD_S + 1
    )
    nrp_job(env, stuck)["metadata"]["annotations"][gw.SINCE_ANNOTATION] = stamp(
        gw.NRP_START_TIMEOUT_S + 1
    )
    await bucket.put("ray-nrp/jobs/ray-job-orphan/_ray_pkg_2.zip", b"zip")
    bucket.objects["ray-nrp/jobs/ray-job-orphan/_ray_pkg_2.zip"] = (
        b"zip",
        time.time() - 2 * gw.START_TIMEOUT_S - 1,
    )
    await bucket.put("ray-nrp/jobs/ray-job-fresh/_ray_pkg_3.zip", b"zip")
    await env.gateway.reap_nrp()
    assert [j["spec"]["jobId"] for j in env.nrp.jobs.values()] == [stuck]
    found = await details(env, stuck)
    assert (found["status"], found["message"]) == ("STOPPED", gw.STOPPED_NOT_STARTED)
    assert list(bucket.objects) == ["ray-nrp/jobs/ray-job-fresh/_ray_pkg_3.zip"]


def test_environments_live_on_the_storage_the_cluster_mounts():
    template = yaml.safe_load(TEMPLATE.read_text())
    assert gw.env_roots(template) == ["/work", "/depot/cms", "/eos", "/cvmfs"]
    assert gw.requested_env(ENV_A + "/", template) == ENV_A


@pytest.mark.parametrize(
    "failure, token",
    [
        ("fail_get", "session-a"),
        ("reject_create", "session-a"),
        ("reject_secret", "session-a"),
        (None, "hub-down"),
    ],
)
async def test_upstream_failures_are_reported_as_unavailable(env, failure, token):
    if failure:
        setattr(env.kube, failure, True)
    assert await refused(env, token=token) == grpc.StatusCode.UNAVAILABLE


async def test_a_service_token_the_hub_refuses_is_reported(env):
    env.token_file.write_text("not-the-service-token")
    assert await refused(env, token="session-b") == grpc.StatusCode.UNAVAILABLE


async def test_idle_clusters_are_deleted_and_busy_ones_kept(env):
    await call(env, token="session-a")
    await call(env, token="session-b")
    env.heads.running["ray-train-user-a"] = [{"task_id": "t", "state": "RUNNING"}]
    idle(env, "ray-train-user-a", "ray-train-user-b-cern")

    await env.gateway.reap_idle()

    assert live(env) == {"ray-train-user-a"}
    assert set(env.gateway.channels) == {"ray-train-user-a"}


async def test_relayed_traffic_keeps_a_cluster(env):
    await call(env)
    idle(env, "ray-train-user-a")
    await call(env, method=DATAPATH, messages=(b"x",))
    await env.gateway.reap_idle()
    assert "ray-train-user-a" in env.kube.clusters


async def test_logs_from_a_cluster_do_not_keep_it(env):
    await call(env)
    lines = []
    stream = env.channel.stream_stream(LOGS)(
        iter([b"subscribe"]), metadata=[("authorization", "Bearer session-a")]
    )
    async for line in stream:
        lines.append(line)
        idle(env, "ray-train-user-a")
        env.heads.more_logs.set()
    assert lines == [b"log 1", b"log 2"]
    await env.gateway.reap_idle()
    assert live(env) == set()


async def test_a_ready_head_that_does_not_answer_is_kept(env):
    await call(env)
    env.kube.clusters["ray-train-user-a"]["status"] = {
        "conditions": [{"type": "HeadPodReady", "status": "True"}]
    }
    env.heads.up = False
    idle(env, "ray-train-user-a")

    await env.gateway.reap_idle()

    assert "ray-train-user-a" in env.kube.clusters


async def test_an_unreachable_head_that_never_came_up_is_deleted(env, monkeypatch):
    await call(env)
    port = free_port()
    monkeypatch.setattr(gw, "head_url", lambda cluster: f"http://127.0.0.1:{port}")
    idle(env, "ray-train-user-a")
    await env.gateway.reap_idle()
    assert live(env) == set()


async def test_a_cluster_made_under_another_service_token_is_deleted(env):
    await call(env)
    env.token_file.write_text("rotated-service-token")
    idle(env, "ray-train-user-a")
    await env.gateway.reap_idle()
    assert live(env) == set()


async def test_a_ready_head_answering_out_of_shape_is_kept_and_not_replaced(env):
    await call(env)
    env.kube.clusters["ray-train-user-a"]["status"] = {
        "conditions": [{"type": "HeadPodReady", "status": "True"}]
    }
    env.heads.malformed.add("ray-train-user-a")
    idle(env, "ray-train-user-a")

    await env.gateway.reap_idle()

    assert "ray-train-user-a" in live(env)
    assert await refused(env, gpus="2") == grpc.StatusCode.FAILED_PRECONDITION


async def test_a_refused_deletion_is_tried_again_and_holds_up_no_other_cluster(env):
    await call(env, token="session-a")
    await call(env, token="session-b", client="client-b")
    # Listed first, so the rest are reaped only past it.
    env.kube.reject_delete.add("ray-train-user-a")
    idle(env, "ray-train-user-a", "ray-train-user-b-cern")

    await env.gateway.reap_idle()

    assert live(env) == {"ray-train-user-a"}
    assert await call(env) == [b"echo:ping"]
    idle(env, "ray-train-user-a")
    env.kube.reject_delete.clear()
    await env.gateway.reap_idle()
    assert live(env) == set()


async def test_reaping_waits_out_a_failed_listing(env):
    await call(env)
    env.kube.fail_list = True
    idle(env, "ray-train-user-a")
    await env.gateway.reap_idle()
    assert "ray-train-user-a" in env.kube.clusters


async def test_the_reaper_outlives_its_errors(monkeypatch):
    calls = []

    def failing(name):
        async def reap():
            calls.append(name)
            raise RuntimeError("Kubernetes is down")

        return reap

    reapers = ("reap_idle", "reap_jobs", "reap_nrp")
    monkeypatch.setattr(gw, "REAP_EVERY_S", 0)
    reaper = asyncio.create_task(
        gw.reap_forever(SimpleNamespace(**{name: failing(name) for name in reapers}))
    )
    while len(calls) < 2 * len(reapers):
        await asyncio.sleep(0)
    reaper.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reaper
    assert calls[:6] == [*reapers, *reapers]


@pytest.mark.parametrize("failure", [TimeoutError(), ClientConnectionError()])
async def test_a_kubernetes_that_does_not_answer_is_reported_as_unavailable(
    env, monkeypatch, failure
):
    async def kube(*_):
        raise failure

    monkeypatch.setattr(env.gateway, "kube", kube)
    assert await refused(env) == grpc.StatusCode.UNAVAILABLE


async def test_a_job_on_nrp_whose_code_s3_keeps_loses_its_copying_jobs(
    nrp_env, monkeypatch
):
    env = nrp_env
    await nrp_submitted(env, output=OUTPUT)
    name = nrp_job(env)["metadata"]["name"]

    async def kept(prefix):
        raise RuntimeError("S3 kept a key")

    monkeypatch.setattr(env.gateway.bucket, "delete_prefix", kept)
    with pytest.raises(RuntimeError):
        await env.gateway.delete_nrp(name)
    assert env.kube.batch == {} and env.nrp.jobs == {}


async def test_the_gateway_serves_both_ports_until_stopped(monkeypatch, tmp_path):
    monkeypatch.setattr(gw, "SERVICE_ACCOUNT", tmp_path)
    monkeypatch.setattr(
        gw,
        "ssl",
        SimpleNamespace(
            create_default_context=lambda cafile: ssl.create_default_context()
        ),
    )
    monkeypatch.setattr(gw, "SERVICE_TOKEN_FILE", tmp_path / "hub-token")
    port, dashboard_port = free_port(), free_port()
    monkeypatch.setattr(gw, "CLIENT_PORT", port)
    monkeypatch.setattr(gw, "DASHBOARD_PORT", dashboard_port)
    serving = asyncio.create_task(gw.serve())
    async with grpc.aio.insecure_channel(f"127.0.0.1:{port}") as channel:
        await channel.channel_ready()
        with pytest.raises(grpc.aio.AioRpcError) as e:
            async for _ in channel.stream_stream(PING)(iter([b"ping"])):
                pass
    assert e.value.code() == grpc.StatusCode.UNAVAILABLE
    async with ClientSession() as session:
        while True:
            try:
                async with session.get(
                    f"http://127.0.0.1:{dashboard_port}/api/version"
                ) as r:
                    assert r.status == 503
                    break
            except ClientConnectionError:
                await asyncio.sleep(0.05)
    serving.cancel()
    with pytest.raises(asyncio.CancelledError):
        await serving


@pytest.fixture
def stopped(monkeypatch):
    """Set once the gateway stops serving, which it does nothing else for."""
    event = asyncio.Event()

    async def serve():
        try:
            await asyncio.Event().wait()
        finally:
            event.set()

    monkeypatch.setattr(gw, "serve", serve)
    return event


async def test_the_gateway_stops_at_sigterm(stopped):
    default = signal.getsignal(signal.SIGTERM)
    main = asyncio.create_task(gw.main())
    for _ in range(100):
        if signal.getsignal(signal.SIGTERM) is not default:
            break
        await asyncio.sleep(0)
    # Never signal the test run itself before the gateway handles it.
    assert signal.getsignal(signal.SIGTERM) is not default
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(main, timeout=5)
    assert stopped.is_set()


async def test_only_new_gateway_code_ends_the_gateway(monkeypatch, tmp_path):
    """A new raycluster.yaml is read at the next cluster creation; ending the
    gateway for it would end every open Ray Client connection."""
    files = {"gateway.py": "running", "raycluster.yaml": "template"}
    mount_configmap(tmp_path, 1, files)
    monkeypatch.setattr(gw, "CODE_POLL_S", 0)
    changed = asyncio.create_task(gw.until_changed(tmp_path / "gateway.py", b"running"))
    mount_configmap(tmp_path, 2, {**files, "raycluster.yaml": "new template"})
    for _ in range(10):
        await asyncio.sleep(0)
    assert not changed.done()
    mount_configmap(tmp_path, 3, {**files, "gateway.py": "new code"})
    await asyncio.wait_for(changed, timeout=5)


@pytest.mark.parametrize("changing", ["CODE", "CONFIG_FILE"])
async def test_the_gateway_stops_when_its_code_or_settings_change(
    monkeypatch, tmp_path, stopped, changing
):
    """It exits cleanly, and kubelet restarts the container on the new file."""
    code = tmp_path / "gateway.py"
    code.write_text("running")
    monkeypatch.setattr(gw, changing, code)
    monkeypatch.setattr(gw, "CODE_POLL_S", 0)
    main = asyncio.create_task(gw.main())
    await asyncio.sleep(0)
    code.write_text("new code")
    await asyncio.wait_for(main, timeout=5)
    assert stopped.is_set()


async def test_the_gateway_stops_when_a_module_it_imports_changes(
    monkeypatch, tmp_path, stopped
):
    """On a ConfigMap mount Python imports a module from the versioned directory
    behind the links, which the next swap deletes."""
    files = {"gateway.py": "running", "placing.py": "placing"}
    mount_configmap(tmp_path, 1, files)
    code, module = tmp_path / "gateway.py", tmp_path / "placing.py"
    monkeypatch.setitem(
        sys.modules,
        "placing",
        types.SimpleNamespace(__file__=str(tmp_path / "..1" / "placing.py")),
    )
    monkeypatch.setattr(gw, "CODE", code)
    monkeypatch.setattr(gw, "CODE_POLL_S", 0)
    assert gw.code_files() == [code, module]
    main = asyncio.create_task(gw.main())
    await asyncio.sleep(0)
    mount_configmap(tmp_path, 2, {**files, "placing.py": "placing anew"})
    await asyncio.wait_for(main, timeout=5)
    assert stopped.is_set()


def test_the_fake_kubernetes_allows_what_the_gateways_role_does():
    """A call the Role denies then fails in these tests, not only on Geddes."""
    role = next(
        doc
        for doc in yaml.safe_load_all(
            (REPO / "apps" / "ray-train" / "rbac.yaml").read_text()
        )
        if doc["kind"] == "Role"
    )
    granted = {
        (resource, verb)
        for rule in role["rules"]
        for resource in rule["resources"]
        for verb in rule["verbs"]
    }
    routed = set()
    for route in FakeKube().app().router.routes():
        path = route.resource.canonical
        verbs = {"POST": "create", "PATCH": "patch", "DELETE": "delete"}
        read = "get" if path.endswith("{name}") else "list"
        routed.add(
            (
                path.removesuffix("/{name}").rpartition("/")[2],
                verbs.get(route.method, read),
            )
        )
    assert routed == granted


class LDAPException(Exception):
    """Not an OSError, as ldap3's LDAPSessionTerminatedByServerError is not."""


@pytest.fixture
def directory(monkeypatch):
    """A fake ldap3: holds user-a, `failures` names what raises, `unbinds` counts."""
    state = SimpleNamespace(searched=[], unbinds=0, failures={})

    class Connection:
        def __init__(self, server, version, authentication, receive_timeout):
            assert server["connect_timeout"] == receive_timeout == gw.LDAP_TIMEOUT_S
            self.entries = []

        def start_tls(self):
            if "start_tls" in state.failures:
                raise state.failures["start_tls"]

        def search(self, search_base, search_filter, search_scope, attributes):
            if "search" in state.failures:
                raise state.failures["search"]
            state.searched.append((search_base, search_scope))
            attrs = {"uidNumber": 5001, "gidNumber": 500}
            self.entries = (
                [{"attributes": attrs}] if search_base.startswith("uid=user-a,") else []
            )

        def unbind(self):
            state.unbinds += 1
            if "unbind" in state.failures:
                raise state.failures["unbind"]

        def response_to_json(self):
            return json.dumps({"entries": self.entries})

    fake = types.SimpleNamespace(
        BASE="BASE", Connection=Connection, Server=lambda **kw: kw
    )
    errors = types.SimpleNamespace(LDAPException=LDAPException)
    monkeypatch.setitem(sys.modules, "ldap3", fake)
    monkeypatch.setitem(sys.modules, "ldap3.core.exceptions", errors)
    return state


def test_ldap_ids_reads_the_account_at_its_dn(directory):
    assert gw.ldap_ids("user-a") == (5001, 500)
    assert directory.searched == [(f"uid=user-a,{gw.LDAP_BASE}", "BASE")]
    assert directory.unbinds == 1
    with pytest.raises(gw.Refused) as e:
        gw.ldap_ids("nobody")
    assert e.value.code == grpc.StatusCode.PERMISSION_DENIED
    assert directory.unbinds == 2


@pytest.mark.parametrize("step", ["start_tls", "search", "unbind"])
@pytest.mark.parametrize("error", [LDAPException("gone"), TimeoutError("no answer")])
def test_a_directory_that_fails_refuses_the_call_as_unavailable(directory, step, error):
    directory.failures[step] = error
    with pytest.raises(gw.Refused) as e:
        gw.ldap_ids("user-a")
    assert e.value.code == grpc.StatusCode.UNAVAILABLE
    assert e.value.__cause__ is error
    assert directory.unbinds == 1


def test_a_clusters_head_is_its_kuberay_service():
    assert (
        gw.head_url("ray-train-user-a")
        == "http://ray-train-user-a-head-svc.cms.svc.cluster.local:8265"
    )
    assert (
        gw.client_address("ray-train-user-a")
        == f"ray-train-user-a-head-svc.cms.svc.cluster.local:{gw.CLIENT_PORT}"
    )


def test_accounts_from_outside_purdue_map_onto_the_pool():
    assert gw.pooled_account(42) == "paf0042"
    assert gw.pooled_account(3) == "paf0003"
    with pytest.raises(gw.Refused) as e:
        gw.pooled_account(400)
    assert e.value.code == grpc.StatusCode.PERMISSION_DENIED


def test_a_user_without_a_running_session_has_no_session_pod():
    assert gw.session_pod({"name": "user-a", "servers": {}}) is None
    assert gw.session_pod({"name": "user-a"}) is None


@pytest.mark.parametrize(
    "header, token",
    [
        ("Bearer abc", "abc"),
        ("token abc", "abc"),
        ("bearer  abc ", "abc"),
        ("Basic abc", None),
        ("Bearer", None),
        ("", None),
        ("Bearer \udcff\udcfe", None),
        ("Bearer caf\u00e9", None),
    ],
)
def test_bearer_token(header, token):
    assert gw.bearer_token(header) == token


def test_building_a_cluster_leaves_the_template_alone():
    template = yaml.safe_load(TEMPLATE.read_text())
    before = copy.deepcopy(template)
    user = gw.User(name="user-a", account="user-a", uid=5001, gid=500)
    gw.build_cluster(
        template, user, gw.Shape(ENV_A, "4", "5", "8", "32", "1", "4"), {T4: 4}
    )
    assert template == before


def test_each_cluster_has_its_own_token():
    assert gw.cluster_token("k", "ray-train-user-a") != gw.cluster_token(
        "k", "ray-train-user-b-cern"
    )
    assert gw.cluster_token("k", "ray-train-user-a") != gw.cluster_token(
        "other", "ray-train-user-a"
    )


@pytest.mark.parametrize("username", ["user-a", "user-b-cern", "a1", "x" * 43])
def test_a_cluster_is_named_after_its_user(username):
    assert gw.cluster_name(username) == f"ray-train-{username}"


@pytest.mark.parametrize("username", ["john.doe", "a_b", "trail-", "x" * 44, "日本"])
def test_a_username_that_cannot_be_a_name_is_hashed_into_one(username):
    name = gw.cluster_name(username)
    assert len(name) <= gw.MAX_CLUSTER_NAME
    assert gw.DNS_LABEL.fullmatch(name)
    assert name != gw.cluster_name(username + "x")


def test_usernames_that_slug_alike_keep_their_own_clusters():
    assert gw.cluster_name("a_b") != gw.cluster_name("a.b")
