"""Live GPU counts on the profile form, and refusal of spawns that cannot run:
a GPU flavor in use everywhere, or requests no single node has room for.

If Prometheus is unreachable the form keeps its static labels and spawns are
allowed.
"""

import asyncio
import copy
import json
import os
import re
import sys
import time
from typing import Any
from urllib.parse import urlencode

from kubernetes_asyncio.client.models import V1EnvVar
from prometheus_client import REGISTRY, Counter
from tornado.httpclient import AsyncHTTPClient
from traitlets.log import get_logger

# JupyterHub injects `c` at exec time; the annotation is for type checkers only.
c: Any

PROMETHEUS_URL = "http://prometheus-server:9090"
PROMETHEUS_TIMEOUT = 5  # seconds
CACHE_TTL = 30  # seconds; form renders reuse the last Prometheus answer this long
GRANT_TTL = 120  # seconds; admitted spawns count as used until Prometheus sees them
# A cluster whose containerd defaults to runc gives GPU pods the NVIDIA runtime only by RuntimeClass.
GPU_RUNTIME_CLASS = os.environ.get("GPU_RUNTIME_CLASS", "")

# Shared with the agentic interface; z2jh execs snippets, hence the path.
_CONFIG_D = "/usr/local/etc/jupyterhub/jupyterhub_config.d"
if _CONFIG_D not in sys.path:
    sys.path.insert(0, _CONFIG_D)
from gpu_queries import ALLOC_QUERY as _ALLOC_QUERY  # noqa: E402
from gpu_queries import (  # noqa: E402
    GPU_METRICS,
    NODE_ALLOC_QUERY,
    NODE_USED_QUERY,
)
from gpu_queries import NODES_QUERY as _NODES_QUERY  # noqa: E402
from gpu_queries import USED_QUERY as _USED_QUERY  # noqa: E402

log = get_logger()

GPU_FLAVORS = {
    "nvidia.com/mig-1g.5gb": "A100 GPU slices (5GB)",
    "nvidia.com/mig-7g.40gb": "full A100 GPUs (40GB)",
    "nvidia.com/gpu": "NVIDIA T4 GPUs (16GB)",
}


# reason="reserved": a GPU looked free but an admission within GRANT_TTL took it.
GPU_SPAWN_REFUSED = Counter(
    "purdue_af_hub_gpu_spawn_refused_total",
    "GPU spawns refused by the availability gate",
    ["resource", "reason"],
    registry=REGISTRY,
)

# reason="too_large": no node could hold it even empty; "busy": none has room now.
SPAWN_UNSCHEDULABLE = Counter(
    "purdue_af_hub_spawn_unschedulable_total",
    "Spawns refused because no single node fits their requests",
    ["reason"],
    registry=REGISTRY,
)

FIT_METRICS = {"cpu": "cpu", "memory": "memory", **GPU_METRICS}
_UNITS: dict[str, float] = {
    "m": 1e-3,
    **{s: 1000**i for i, s in enumerate("kMGTPE", 1)},
}
_UNITS.update({s + "i": 1024**i for i, s in enumerate("KMGTPE", 1)})


def idle_note(services: Any) -> str | None:
    """The form's note on GPU choices, from the gpu-culler's own --timeout."""
    for service in services:
        if service.get("name") == "gpu-culler":
            for arg in service.get("command", []):
                if match := re.fullmatch(r"--timeout=(\d+)", arg):
                    return f"idle session timeout {int(match[1]) / 3600:g}h"
    return None


IDLE_NOTE = idle_note(c.JupyterHub.services)


async def _prom_samples(query: str) -> list[tuple[dict[str, str], float]]:
    """Instant PromQL query -> [(labels, value)]. Raises on failure."""
    url = f"{PROMETHEUS_URL}/api/v1/query?" + urlencode({"query": query})
    response = await AsyncHTTPClient().fetch(
        url, connect_timeout=PROMETHEUS_TIMEOUT, request_timeout=PROMETHEUS_TIMEOUT
    )
    payload = json.loads(response.body)
    return [
        (sample["metric"], float(sample["value"][1]))
        for sample in payload["data"]["result"]
    ]


async def _prom_query(query: str) -> dict[str, float]:
    """Instant PromQL query -> {resource label: value}. Raises on failure."""
    return {
        labels.get("resource", ""): value
        for labels, value in await _prom_samples(query)
    }


async def get_free_gpus() -> dict[str, int] | None:
    """{k8s resource: free count} on schedulable AF nodes; None when unknown."""
    try:
        allocatable, used = await asyncio.gather(
            _prom_query(_ALLOC_QUERY), _prom_query(_USED_QUERY)
        )
        nodes = {} if allocatable else await _prom_query(_NODES_QUERY)
    except Exception as exc:
        log.warning("[gpu-availability] Prometheus query failed: %s", exc)
        return None
    if not allocatable and not nodes:
        log.warning("[gpu-availability] no kube-state-metrics data in Prometheus")
        return None
    return {
        resource: max(
            int(allocatable.get(metric, 0) - used.get(metric, 0)),
            0,
        )
        for resource, metric in GPU_METRICS.items()
    }


# Admissions count as used until scraped; keyed by spawner so a cancel frees them.
# [(monotonic timestamp, k8s resource name, spawner key)]
_recent_grants: list[tuple[float, str, str]] = []
_cache_expires: float = 0.0
_cache_free: dict[str, int] | None = None


def _spawner_key(spawner: Any) -> str:
    """Stable id for a spawner: one user's one named server."""
    user = getattr(spawner, "user", None)
    return f"{getattr(user, 'name', '?')}/{getattr(spawner, 'name', '')}"


def _grants_in_flight(resource: str) -> int:
    now = time.monotonic()
    _recent_grants[:] = [g for g in _recent_grants if now - g[0] < GRANT_TTL]
    return sum(1 for g in _recent_grants if g[1] == resource)


def _release_grants(owner: str) -> None:
    """Drop `owner`'s reservations; whatever they were held for is gone."""
    _recent_grants[:] = [g for g in _recent_grants if g[2] != owner]


async def observed_free_gpus(use_cache: bool = True) -> dict[str, int] | None:
    """Cached availability as Prometheus reports it, before reservations."""
    global _cache_expires, _cache_free
    now = time.monotonic()
    if not use_cache or _cache_free is None or now >= _cache_expires:
        _cache_free = await get_free_gpus()
        _cache_expires = now + CACHE_TTL
    return _cache_free


async def free_gpus(use_cache: bool = True) -> dict[str, int] | None:
    """Cached availability minus spawns admitted in the last GRANT_TTL seconds."""
    observed = await observed_free_gpus(use_cache)
    if observed is None:
        return None
    return {
        resource: max(count - _grants_in_flight(resource), 0)
        for resource, count in observed.items()
    }


def _gpu_requests_in(kubespawner_override: dict[str, Any] | None) -> dict[str, int]:
    """GPU resources (with amount > 0) requested by a kubespawner override."""
    limits = (kubespawner_override or {}).get("extra_resource_limits") or {}
    return {
        resource: int(amount)
        for resource, amount in limits.items()
        if resource in GPU_FLAVORS and int(amount) > 0
    }


def _annotate_gpu_choices(
    profiles: list[dict[str, Any]], free: dict[str, int] | None
) -> list[dict[str, Any]]:
    """Append live availability and the idle note to every GPU choice.

    The live count replaces the "subject to availability" hedge only when known.
    """
    for profile in profiles:
        for option in (profile.get("profile_options") or {}).values():
            for choice in (option.get("choices") or {}).values():
                for resource in _gpu_requests_in(choice.get("kubespawner_override")):
                    parts = []
                    count = None if free is None else free.get(resource)
                    if count is not None:
                        parts.append(
                            f"{count} available now"
                            if count
                            else "none available right now"
                        )
                    if IDLE_NOTE:
                        parts.append(IDLE_NOTE)
                    if not parts:
                        continue
                    name = choice["display_name"]
                    if count is not None:
                        name = name.removesuffix(" - subject to availability")
                    choice["display_name"] = f"{name} — {', '.join(parts)}"
    return profiles


_static_profile_list = c.KubeSpawner.profile_list


async def profile_list_with_gpu_counts(spawner: Any) -> list[dict[str, Any]]:
    profiles = copy.deepcopy(_static_profile_list)
    free = await free_gpus()
    return _annotate_gpu_choices(profiles, free)


class GPUsUnavailableError(Exception):
    """Aborts a spawn that requests an exhausted GPU flavor."""


class NoNodeFitsError(Exception):
    """Aborts a spawn that no single node has room for."""


def quantity(value: Any) -> float:
    """A Kubernetes quantity ("64", "500m", "32G", "256Mi") as a number."""
    text = str(value)
    number = text.rstrip("kKMGTPEim")
    return float(number) * _UNITS.get(text[len(number) :], 1)


# What pods outside cms request on each AF node; the AF Prometheus keeps no such series.
NODE_RESERVE = {
    "cpu": quantity(os.environ.get("NODE_RESERVE_CPU", "0")),
    "memory": quantity(os.environ.get("NODE_RESERVE_MEMORY", "0")),
}


def _requests_of(resources: Any) -> dict[str, Any]:
    """A container's requests, defaulted from its limits as the API server does."""
    if isinstance(resources, dict):
        limits, requests = resources.get("limits"), resources.get("requests")
    else:
        limits = getattr(resources, "limits", None)
        requests = getattr(resources, "requests", None)
    return {**(limits or {}), **(requests or {})}


def pod_requests(pod: Any) -> dict[str, float]:
    """{k8s resource: amount} the scheduler fits the pod by, for FIT_METRICS only."""
    total: dict[str, float] = {}
    for container in pod.spec.containers:
        for resource, amount in _requests_of(container.resources).items():
            if resource in FIT_METRICS:
                total[resource] = total.get(resource, 0) + quantity(amount)
    return {resource: amount for resource, amount in total.items() if amount > 0}


async def node_room() -> (
    tuple[dict[str, dict[str, float]], dict[str, dict[str, float]]] | None
):
    """({node: allocatable}, {node: free}) per k8s resource; None when unknown.

    Free counts what preemptible pods hold, and both leave NODE_RESERVE out.
    """
    try:
        allocatable, used = await asyncio.gather(
            _prom_samples(NODE_ALLOC_QUERY), _prom_samples(NODE_USED_QUERY)
        )
    except Exception as exc:
        log.warning("[node-fit] Prometheus query failed: %s", exc)
        return None
    resource_of = {metric: resource for resource, metric in FIT_METRICS.items()}
    capacity: dict[str, dict[str, float]] = {}
    for labels, value in allocatable:
        if resource := resource_of.get(labels.get("resource", "")):
            reserve = NODE_RESERVE.get(resource, 0)
            capacity.setdefault(labels["node"], {})[resource] = value - reserve
    if not capacity:
        log.warning("[node-fit] no allocatable series in Prometheus")
        return None
    free = {node: dict(room) for node, room in capacity.items()}
    for labels, value in used:
        resource = resource_of.get(labels.get("resource", ""))
        if resource and labels.get("node") in free:
            room = free[labels["node"]]
            room[resource] = room.get(resource, 0) - value
    return capacity, free


def _fits(need: dict[str, float], room: dict[str, float]) -> bool:
    return all(room.get(resource, 0) >= amount for resource, amount in need.items())


def _describe(resource: str, amount: float) -> str:
    if resource == "cpu":
        return f"{amount:.0f} CPUs"
    if resource == "memory":
        return f"{amount / 1e9:.0f} GB of memory"
    flavor = GPU_FLAVORS.get(resource, resource)
    return f"{amount:g} {flavor.replace('s (', ' (') if amount == 1 else flavor}"


def _largest_alongside(
    need: dict[str, float], nodes: dict[str, dict[str, float]]
) -> list[str]:
    """For each resource short everywhere: the most of it a node with the rest offers."""
    shortfalls = []
    for resource, amount in need.items():
        rest = {r: a for r, a in need.items() if r != resource}
        best = max(
            (room.get(resource, 0) for room in nodes.values() if _fits(rest, room)),
            default=None,
        )
        if best is not None and best < amount:
            shown = int(best) if resource != "memory" else best
            shortfalls.append("at most " + _describe(resource, max(shown, 0)))
    return shortfalls


async def refuse_spawn_no_node_fits(spawner: Any, pod: Any) -> None:
    """Refuse a spawn the scheduler would leave Pending: no node fits all of it."""
    need = pod_requests(pod)
    if not need:
        return
    room = await node_room()
    if room is None:
        spawner.log.warning("[node-fit] node room unknown, allowing spawn")
        return
    capacity, free = room
    if any(_fits(need, node) for node in free.values()):
        return
    *most, last = (_describe(r, a) for r, a in need.items())
    asked = f"{', '.join(most)} and {last}" if most else last
    too_large = not any(_fits(need, node) for node in capacity.values())
    reason = "too_large" if too_large else "busy"
    SPAWN_UNSCHEDULABLE.labels(reason=reason).inc()
    spawner.log.info(
        "[node-fit] refused %s (%s): asked %s", _spawner_key(spawner), reason, need
    )
    shortfalls = _largest_alongside(need, capacity if too_large else free)
    offer = (
        f" With the rest of the request, a node has {', or '.join(shortfalls)}."
        if shortfalls
        else ""
    )
    if too_large:
        raise NoNodeFitsError(
            f"No node of the facility is large enough for {asked}.{offer} "
            "Please start a smaller session."
        )
    raise NoNodeFitsError(
        f"No node has {asked} free right now.{offer} "
        "Please start a smaller session, or try again later."
    )


def hide_gpus_from_pod(pod: Any) -> Any:
    """Inject NVIDIA_VISIBLE_DEVICES=void into every container of a 0-GPU pod.

    The AF image bakes in NVIDIA_VISIBLE_DEVICES=all, which the runtime honors.
    """
    for container in pod.spec.containers:
        env = getattr(container, "env", None) or []
        if any(getattr(e, "name", None) == "NVIDIA_VISIBLE_DEVICES" for e in env):
            continue  # explicitly configured elsewhere — leave it alone
        env.append(V1EnvVar(name="NVIDIA_VISIBLE_DEVICES", value="void"))
        container.env = env


async def refuse_gpu_spawn_if_unavailable(spawner: Any, pod: Any) -> Any:
    """modify_pod_hook: re-check availability at spawn time and refuse if 0.

    The form annotation above is only cosmetic (and may be stale by the time
    the user clicks Start); this is the actual gate, and it also covers spawns
    that bypass the form (e.g. the REST API / agentic interface). It also
    hides node GPUs from sessions that did not request any (see
    hide_gpus_from_pod), and gives sessions that did the GPU_RUNTIME_CLASS.
    Every spawn then has to fit on one node (refuse_spawn_no_node_fits).
    """
    requested: dict[str, int] = {}
    any_gpu = False
    for container in pod.spec.containers:
        limits = getattr(container.resources, "limits", None) or {}
        for resource, amount in limits.items():
            if resource.startswith("nvidia.com/") and int(amount) > 0:
                any_gpu = True
            if resource in GPU_FLAVORS and int(amount) > 0:
                requested[resource] = requested.get(resource, 0) + int(amount)
    if not any_gpu:
        hide_gpus_from_pod(pod)
        await refuse_spawn_no_node_fits(spawner, pod)
        return pod
    if GPU_RUNTIME_CLASS:
        pod.spec.runtime_class_name = GPU_RUNTIME_CLASS
    if not requested:
        await refuse_spawn_no_node_fits(spawner, pod)
        return pod

    # Release this spawner's earlier reservation, or a cancel-and-retry is refused.
    owner = _spawner_key(spawner)
    _release_grants(owner)

    observed = await observed_free_gpus(use_cache=False)
    if observed is None:
        # Prometheus unreachable: don't lock users out, let the scheduler decide.
        spawner.log.warning("[gpu-availability] availability unknown, allowing spawn")
        return pod

    for resource, amount in requested.items():
        if max(observed.get(resource, 0) - _grants_in_flight(resource), 0) >= amount:
            continue
        reason = "exhausted" if observed.get(resource, 0) < amount else "reserved"
        GPU_SPAWN_REFUSED.labels(resource=resource, reason=reason).inc()
        spawner.log.info(
            "[gpu-availability] refused %s for %s (%s): %d observed free, "
            "%d reserved in flight",
            resource,
            owner,
            reason,
            observed.get(resource, 0),
            _grants_in_flight(resource),
        )
        raise GPUsUnavailableError(
            f"All {GPU_FLAVORS[resource]} are currently in use by other sessions. "
            "Please start a session without a GPU, or try again later."
        )

    await refuse_spawn_no_node_fits(spawner, pod)
    _recent_grants.extend(
        (time.monotonic(), resource, owner)
        for resource, amount in requested.items()
        for _ in range(amount)
    )
    return pod


def release_gpu_grants_on_stop(spawner: Any) -> None:
    """post_stop_hook: a stopped pod's reservation is void immediately."""
    _release_grants(_spawner_key(spawner))


if isinstance(_static_profile_list, list) and _static_profile_list:
    c.KubeSpawner.profile_list = profile_list_with_gpu_counts
else:
    log.warning("[gpu-availability] static profileList not found; labels stay static")

c.KubeSpawner.modify_pod_hook = refuse_gpu_spawn_if_unavailable
c.KubeSpawner.post_stop_hook = release_gpu_grants_on_stop
