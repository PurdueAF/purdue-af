# Geddes → Geddes2 volume migration

The AF's settings for [geddes2-migration](https://github.com/PurdueAF/geddes2-migration),
which copies the `cms` PVCs, user homes and `af-shared-storage` directories
included, from Geddes to Geddes2 and verifies each copy.

| File | What it is |
| --- | --- |
| `geddes2-migration.toml` | Namespace, contexts, pod placement, the volumes never migrated, and the home PVC rule |

From a checkout of that repository:

```bash
python3 migrate.py --config PATH/TO/purdue-af/migration/geddes2-migration.toml claim-NAME --execute --commit
python3 compare.py --config PATH/TO/purdue-af/migration/geddes2-migration.toml --directories af-shared-storage --depth 2
```

The `[[targets]]` rule's size, class and access modes copy the home storage
settings in `apps/jupyterhub/jupyterhub/values.yaml`.
