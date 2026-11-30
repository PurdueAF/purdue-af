# interLink — virtual nodes

Each subdirectory registers one [interLink](https://github.com/interlink-hq/interLink)
virtual node in the `cms` namespace. A pod scheduled onto such a node is
translated by the node's plugin into work on a remote system — a Slurm job, or
a pod in a remote Kubernetes cluster — and run there; to Kubernetes it still
looks like an ordinary pod.

| Node               | Remote system                  | Plugin                       | Credential (out of band)         | Offloaded work                     |
| ------------------ | ------------------------------ | ---------------------------- | -------------------------------- | ---------------------------------- |
| `interlink-hammer` | Hammer, partition `hammer-nodes` | Slurm sidecar → `sbatch`   | `munge-key-hammer` PVC           | Slurm jobs under Singularity       |
| `interlink-nrp`    | NRP Nautilus                   | Kubernetes → remote pods     | `kubeconfig-nrp-interlink` Secret | pods in namespace `interlink-cms` |

Every node is three containers in one Deployment (`<nodeName>-node`) from the
shared chart (`helmrepo.yaml`): the interLink API, the plugin that submits the
work to the remote system, and the virtual kubelet that registers the Node
object. Chart resources are all named `<nodeName>-*`. [`values.yaml`](values.yaml)
holds what the nodes share, including the shadow template; each release reads
it first, then its own `values.yaml`: maps merge, a list replaces.

The chart sets no container security context, so each release's
`postRenderers` adds it. The interLink API runs as root, like the virtual
kubelet: the API creates `/var/run/interlink.sock` with mode 0755, and the
kubelet must own it to connect where root lacks `DAC_OVERRIDE`. hammer's
Slurm plugin is granted `CHOWN`, `SETUID` and `SETGID` for its `chown` and
`su` at start.

hammer's plugin runs the site Slurm sidecar image
([`docker/interlink-slurm-plugin/README.md`](../../docker/interlink-slurm-plugin/README.md));
nrp's runs the site [interlink-kubernetes-plugin](https://github.com/interlink-hq/interlink-kubernetes-plugin)
image ([`docker/interlink-kubernetes-plugin/README.md`](../../docker/interlink-kubernetes-plugin/README.md)).

A node is listed in `flux/experimental/kustomization.yaml` once its credential
exists: without it the node pod never starts.

To use a node, target it explicitly — it carries a
`virtual-node.interlink/no-schedule` taint so nothing lands there by accident:

```yaml
nodeSelector:
  kubernetes.io/hostname: interlink-hammer
tolerations:
  - key: virtual-node.interlink/no-schedule
    operator: Exists
```

Slurm submission options come from pod annotations
(`slurm-job.vk.io/flags`, `slurm-job.vk.io/singularity-options`). On
interlink-nrp, GPU pods request `nvidia.com/gpu`, which the node advertises;
NRP places them on any free GPU unless the pod's
`interlink.eu/remote-affinity` annotation narrows it, on NRP's
`nvidia.com/gpu.*` node labels. Remote pods never restart in place: one that
exits leaves its local pod failed, and its controller makes a new one.

On interlink-nrp only `emptyDir`, ConfigMap, Secret and PersistentVolumeClaim
volumes reach the remote pod; every other volume and its mounts are dropped. A
PVC is offloaded only when the pod names it in the `interlink.io/remote-pvc`
annotation (comma-separated); the plugin uses the claim of that name in
`interlink-cms`. For `/cvmfs`, that claim is `cvmfs`, created out of band
([`nrp/to-deploy-at-nrp/cvmfs-pvc.yaml`](nrp/to-deploy-at-nrp/cvmfs-pvc.yaml))
on NRP's `cvmfs` storage class, so a pod that mounts the AF's `cvmfs` claim
gets the same mount on NRP:

```yaml
metadata:
  annotations:
    interlink.io/remote-pvc: cvmfs
```

Both nodes make an offloaded pod's declared container ports reachable from
Geddes with wstunnel: the virtual kubelet stands up a shadow pod behind an
ingress under `geddes.rcac.purdue.edu`, and gives the pod its IP; the remote
side opens a reverse tunnel to it — on Hammer the job's own command, on NRP
the plugin's `wstunnel-client` sidecar
([`docker/interlink-kubernetes-plugin/README.md`](../../docker/interlink-kubernetes-plugin/README.md)).
Nothing on either side runs privileged.

On both nodes:

- The shadow Ingress is served by [`traefik/`](traefik/values.yaml).
  `geddes.rcac.purdue.edu` has no wildcard DNS, so the client dials Traefik's
  pinned address and sends the shadow's hostname as `Host`.
- A pod sets `interlink.eu/shadow-same-ns: "true"` so its shadow lands in
  `cms`; without it the virtual kubelet uses a `cms-wstunnel` namespace.
- The shadow's hostname is built from the pod's name, truncated past 63
  characters, so a Deployment's name must be short enough that its replicas
  stay distinct — `tests/manifests/test_interlink.py` checks the SuperSONIC
  releases.
- A slow first start can outlast how long the virtual kubelet waits for the
  shadow pod's IP; the pod annotation
  `interlink.virtual-kubelet.io/wstunnel-timeout` raises it.

[`traefik/`](traefik/values.yaml) is a Traefik in `cms` on a pinned
`geddes-public-pool` address. It serves only Ingresses in `cms` annotated
`kubernetes.io/ingress.class: interlink-tunnel`, from a namespaced Role, and
applies route changes without closing open connections.

The facility's NRP S3 keys, endpoint and bucket are the `nrp-s3` Secret,
SOPS-encrypted in [`nrp/secret-s3.yaml`](nrp/secret-s3.yaml). The keys belong
to one S3 pool, and `AWS_ENDPOINT_URL` names it.

## What is not in git

The credential each plugin authenticates to its remote system with — created
and populated out of band, never in this repo.

Munge keys live in per-cluster RWX PVCs, never as Secrets.
`munge-key-hammer` is also mounted by the AF sessions
(`apps/jupyterhub/jupyterhub/values.yaml`).
To add a further Slurm cluster, see
[`slurm/README.md`](../../slurm/README.md#adding-a-cluster).

The NRP kubeconfig is the `kubeconfig-nrp-interlink` Secret in `cms`, minted
by [`nrp/to-deploy-at-nrp/generate-nrp-kubeconfig.sh`](nrp/to-deploy-at-nrp/generate-nrp-kubeconfig.sh)
against the RBAC in the same directory, applied to NRP out of band. Its token
lasts `LIFETIME_S` in [`renew.py`](nrp/token-renewal/renew.py). The daily
CronJob in [`nrp/token-renewal`](nrp/token-renewal) mints the next one with it
and writes it into the Secret as the key `token`, beside a `kubeconfig.yaml`
whose user reads that file through an `exec` command; the plugin and the
ray-train gateway read the renewed token without a restart.
`AFNrpTokenRenewalFailing` fires when renewals stop. Once the token has expired,
rerun the script, replace the Secret with its output, and renew at once, which
puts the Secret back in the form the plugin reads:

```bash
kubectl -n cms create secret generic kubeconfig-nrp-interlink \
  --from-file=kubeconfig.yaml="$HOME/.kube/nrp-interlink-cms.yaml" \
  --dry-run=client -o yaml | kubectl -n cms replace -f -
kubectl -n cms create job --from=cronjob/interlink-nrp-token-renewal interlink-nrp-token-renewal-now
```

## Verifying a node

```bash
kubectl get node <nodeName>
```

Schedule a short-lived pod with the nodeSelector/tolerations above — on
hammer, with the Slurm annotations your partition expects. The pod should
reach `Running`: `squeue` on Hammer shows the matching job, and NRP shows the
offloaded pod in `interlink-cms`. Delete it afterwards — it is not managed by
Flux.
