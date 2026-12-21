"""Availability queries shared by the Hub's profile form and spawn gate and the
agentic interface, so they never disagree about how many GPUs are free.

Pure constants: importable as a module (``import gpu_queries``) and harmless
when z2jh execs it as a config snippet alongside the others.

Availability = allocatable - requested on schedulable (not cordoned)
production AF nodes, from kube-state-metrics and af-node-monitor's
af_node_info via Prometheus — the same data the Grafana dashboards use, so no
extra RBAC is needed anywhere. A GPU that a pod of the
preemptible PriorityClass holds counts as free: the scheduler evicts that pod
for a session.
"""

PREEMPTIBLE_PRIORITY_CLASS = "medium-priority-preemptible"
# Dask burst workers and krab, which PREEMPTIBLE_PRIORITY_CLASS preempts too.
LOW_PRIORITY_CLASS = "low-priority-preemptible"
# Every class a session preempts: Ray's extra workers, Dask burst workers, krab.
SESSION_PREEMPTS = (PREEMPTIBLE_PRIORITY_CLASS, LOW_PRIORITY_CLASS)

GPU_METRICS = {
    "nvidia.com/mig-1g.5gb": "nvidia_com_mig_1g_5gb",
    "nvidia.com/mig-7g.40gb": "nvidia_com_mig_7g_40gb",
    "nvidia.com/gpu": "nvidia_com_gpu",
}

# Only nodes sessions schedule on count: production AF nodes, not cordoned.
_AF_NODES = 'af_node_info{node_pool="prod"}'
_NODE_SCOPE = (
    " * on (node) group_left() (kube_node_spec_unschedulable == bool 0)"
    " * on (node) group_left() group by (node) (" + _AF_NODES + ")"
)
_GPU_RESOURCE = 'resource=~"nvidia_com_(mig_.+|gpu)"'
# Non-empty whenever both af-node-monitor and kube-state-metrics are scraped, GPUs or not.
NODES_QUERY = "count(" + _AF_NODES + ") and on () count(kube_node_info)"
ALLOC_QUERY = (
    "sum by (resource) ("
    "kube_node_status_allocatable{" + _GPU_RESOURCE + "}" + _NODE_SCOPE + ")"
)


def _requested(resource: str) -> str:
    # Finished pods keep their request series; count only Pending and Running.
    return (
        "kube_pod_container_resource_requests{"
        + resource
        + "}"
        + _NODE_SCOPE
        + " * on (namespace, pod) group_left() (max by (namespace, pod) "
        '(kube_pod_status_phase{phase=~"Pending|Running"}) == bool 1)'
    )


_REQUESTED = _requested(_GPU_RESOURCE)
_PREEMPTIBLE = 'kube_pod_info{priority_class="' + PREEMPTIBLE_PRIORITY_CLASS + '"}'
USED_QUERY = (
    "sum by (resource) (("
    + _REQUESTED
    + ") unless on (namespace, pod) "
    + _PREEMPTIBLE
    + ")"
)
# Per node, what a pod can be scheduled on: allocatable, and what pods it cannot preempt request.
_FIT_RESOURCE = 'resource=~"cpu|memory|nvidia_com_(mig_.+|gpu)"'
NODE_ALLOC_QUERY = (
    "sum by (node, resource) ("
    "kube_node_status_allocatable{" + _FIT_RESOURCE + "}" + _NODE_SCOPE + ")"
)


def _node_used(preempted: tuple[str, ...]) -> str:
    return (
        "sum by (node, resource) (("
        + _requested(_FIT_RESOURCE)
        + ') unless on (namespace, pod) kube_pod_info{priority_class=~"'
        + "|".join(preempted)
        + '"})'
    )


# For a pod of the default priority: a session, or a guaranteed Ray worker.
NODE_USED_QUERY = _node_used(SESSION_PREEMPTS)
# For a pod of the preemptible PriorityClass, which preempts no other of its class.
NODE_USED_FOR_PREEMPTIBLE_QUERY = _node_used((LOW_PRIORITY_CLASS,))
