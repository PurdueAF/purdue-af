# Geddes → Geddes2 volume migration

Commands run from a checkout, with kube contexts `geddes` and `geddes2`, that
copy `cms` PVCs from Geddes to Geddes2 and show which volumes already match.
Nothing here is deployed by Flux. Each run creates short-lived objects labelled
`app=pvc-migrate` (or pods named `pvc-sync-scan-*`) and deletes them when it ends.

| File | What it is |
| --- | --- |
| `migrate_pvc.py` | Copies one PVC: preflight, copy, verify, commit, cleanup |
| `agent.py` | The in-pod half of `migrate_pvc.py`, one role per pod |
| `pvc_sync.py` | Fingerprints every PVC on both clusters; writes `out/pvc-sync.json` and `out/rows.json` |
| `scan.py` | The in-pod fingerprint `pvc_sync.py` runs |
| `localtest.sh` | `agent.py` end to end in Docker, the target limited to Geddes2's capabilities |

`out/` holds run results and the migration ledger (`out/migrations.jsonl`); git
ignores it.

## Migrating a volume

```bash
python3 migration/migrate_pvc.py NAME                              # plan only
python3 migration/migrate_pvc.py NAME --execute                    # copy + verify into staging
python3 migration/migrate_pvc.py NAME --execute --commit           # ... then put it in place
python3 migration/migrate_pvc.py NAME --abort                      # drop staging
```

A run serves the Geddes volume read-only from an rsync daemon behind a
LoadBalancer in the private pool, with a password generated for that run. On
Geddes2, worker pods pull it into `.pvc-migrate/staging` on the target volume
with `rsync --fake-super`. Every staged entry stays owned by root, and its real
owner, group and mode are kept in the `user.rsync.%stat` extended attribute. A
staging pass can rerun any number of times, while the volume is in use, and
copies only what changed. Sockets, FIFOs and device files belong to running
processes and are neither copied nor fingerprinted.

Verify computes a fingerprint of every shard on both clusters, from contents,
owners and modes. A run that finds a differing shard stops before commit; the
next `--execute` recopies it.

`--commit` needs the volume's writers stopped on both clusters, or
`--allow-writers`. It then applies the real owners and modes, deepest entries
first. Under a journal that rolls back on any error, it moves the target's
existing top-level entries aside and the staged ones into place. Last, it deletes
what it replaced and gives the volume root the source root's owner and mode.

The Geddes2 pods ask for `CHOWN`, `FOWNER` and `FSETID`, which Geddes2 admits;
`FSETID` keeps a setgid bit on a group root is not in. Nothing here needs
`DAC_OVERRIDE`, which Geddes2 refuses.

## Moving a user home

The hub on Geddes2 spawns a user's session on the PVC its spawner state names
(`claim-<username>`, carried over in the restored hub database). When that PVC
already exists, the spawner uses it as it is, so a home moves before the user's
first Geddes2 spawn:

```bash
python3 migration/migrate_pvc.py claim-NAME --execute --create-target   # create, copy, verify
python3 migration/migrate_pvc.py claim-NAME --execute --commit          # with no session on either cluster
```

`--create-target` copies the source PVC's labels, annotations, storage class,
size and access modes, leaving out what Geddes set when it bound the volume.

## Moving one directory of a shared volume

`--subpath DIR` migrates one directory of a volume as if it were the whole
volume: both clusters mount the volume with `subPath: DIR`, so staging, verify
and commit see only that directory, and its own owner and mode come over last.
A missing target directory is created by the kubelet. Every user and project
under `af-shared-storage` moves this way:

```bash
python3 migration/migrate_pvc.py af-shared-storage --subpath users/NAME --execute --commit
```

The volume's mounters say nothing about one directory, so `--subpath` does not
check them: commit only a directory nobody is writing to, such as one whose
CephFS `ceph.dir.rctime` is months old.

## Tuning

| Option | Effect |
| --- | --- |
| `--shard-depth N` | Directories at depth N are the units of work: `2` makes each `users/<name>` of `af-shared-storage` one shard |
| `--workers N` | Copy and fingerprint pods on each cluster (1 for a single-node volume in use) |
| `--source-replicas N` | rsync daemon pods; a ReadWriteMany source only |
| `--verify meta` | Fingerprint size and modification time, not contents; rsync checksums each file in transit |
| `--create-target` | Creates a missing Geddes2 PVC as a copy of the source's |
| `--exclude-node NODE` | Keeps the run's pods off a node, such as one that cannot pull the image |
| `--subpath DIR` | Migrates one directory of the volume and nothing else |

## Checking which volumes match

```bash
python3 migration/pvc_sync.py                                  # every volume
python3 migration/pvc_sync.py --only NAME --merge               # one volume, keep the other rows
```

`NOT_MIGRATED` in `pvc_sync.py` lists the volumes that are never copied.
Each user home (`claim-*`) is a volume of its own. A volume is walked only when
it exists on both clusters; volumes of 1 TiB or more are listed but not walked.

## Testing

```bash
migration/localtest.sh
```
