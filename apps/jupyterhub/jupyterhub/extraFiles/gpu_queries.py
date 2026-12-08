"""GPU availability queries shared by the Hub's profile form and the agentic
interface, so the two never disagree about how many GPUs are free.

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
# Finished pods keep their request series; count only Pending and Running.
_REQUESTED = (
    "kube_pod_container_resource_requests{"
    + _GPU_RESOURCE
    + "}"
    + _NODE_SCOPE
    + " * on (namespace, pod) group_left() (max by (namespace, pod) "
    '(kube_pod_status_phase{phase=~"Pending|Running"}) == bool 1)'
)
_PREEMPTIBLE = 'kube_pod_info{priority_class="' + PREEMPTIBLE_PRIORITY_CLASS + '"}'
USED_QUERY = (
    "sum by (resource) (("
    + _REQUESTED
    + ") unless on (namespace, pod) "
    + _PREEMPTIBLE
    + ")"
)
# The GPUs USED_QUERY leaves out: those preemptible pods hold.
PREEMPTIBLE_QUERY = (
    "sum by (resource) ("
    + _REQUESTED
    + " * on (namespace, pod) group_left() group by (namespace, pod) ("
    + _PREEMPTIBLE
    + "))"
)
