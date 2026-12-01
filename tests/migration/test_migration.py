"""Tests for migration/: the migration agent and the sync scanner agree on
what a volume's fingerprint is, staged metadata reads back as rsync wrote it,
and the pods the orchestrator creates carry what Geddes2 admits."""

import json
import os
import stat

import pytest
from common import REPO, load_script

MIGRATION = REPO / "migration"
linux_only = pytest.mark.skipif(
    not hasattr(os, "setxattr"), reason="extended attributes are Linux-only"
)


@pytest.fixture()
def agent():
    return load_script(MIGRATION / "agent.py", "migration_agent")


@pytest.fixture()
def scan():
    return load_script(MIGRATION / "scan.py", "migration_scan")


@pytest.fixture()
def migrate_pvc():
    return load_script(MIGRATION / "migrate_pvc.py", "migrate_pvc")


@pytest.fixture()
def pvc_sync():
    return load_script(MIGRATION / "pvc_sync.py", "pvc_sync")


@pytest.fixture()
def tree(tmp_path):
    root = tmp_path / "vol"
    (root / "users" / "a" / "private").mkdir(parents=True)
    (root / "users" / "a" / "notes").write_text("n")
    (root / "users" / "a" / "private" / "secret").write_text("s")
    (root / "users" / "a" / "private" / "secret").chmod(0o600)
    (root / "README").write_text("r")
    (root / "users" / "link").symlink_to("a/notes")
    big = root / "users" / "a" / "big"
    big.write_bytes(os.urandom(1024) * 1024 * 3)
    return root


def scan_hash(scan, root):
    scan.ROOT = str(root)
    records = sorted(rec for _, rec, _, _ in map(scan.record, scan.walk()))
    return scan.hashlib.sha256(
        b"".join(r.encode() + b"\n" for r in records)
    ).hexdigest()


def test_the_agent_and_the_scanner_fingerprint_a_tree_alike(agent, scan, tree):
    records, _ = agent.walk(str(tree), "", set(), False)
    assert agent.digest(records) == scan_hash(scan, tree)


def test_sampled_large_files_agree_too(agent, scan, tree):
    agent.FULL_BYTES = scan.FULL_BYTES = 1 << 20
    records, _ = agent.walk(str(tree), "", set(), False)
    assert any("\0s:" in r for r in records)
    assert agent.digest(records) == scan_hash(scan, tree)


def test_shards_and_skeleton_cover_every_entry_once(agent, tree):
    whole, _ = agent.walk(str(tree), "", set(), False)
    skeleton, _ = agent.walk(str(tree), "", {"users/a"}, False)
    shard, _ = agent.walk(str(tree), "users/a", set(), False)
    assert sorted(skeleton + shard) == sorted(whole)


def test_an_owner_or_mode_change_changes_the_fingerprint(agent, tree):
    before = agent.digest(agent.walk(str(tree), "", set(), False)[0])
    (tree / "README").chmod(0o640)
    assert agent.digest(agent.walk(str(tree), "", set(), False)[0]) != before


@linux_only
def test_staged_metadata_reads_back_as_rsync_wrote_it(agent, tmp_path):
    staged = tmp_path / "f"
    staged.write_text("x")
    try:
        os.setxattr(staged, agent.XATTR, b"100640 0,0 1001:100")
    except OSError:
        pytest.skip("this filesystem refuses user extended attributes")
    assert agent.fake_meta(str(staged)) == (stat.S_IFREG | 0o640, 1001, 100)


@linux_only
def test_an_entry_rsync_stored_nothing_for_reads_its_real_metadata(agent, tmp_path):
    plain = tmp_path / "f"
    plain.write_text("x")
    st = plain.lstat()
    assert agent.fake_meta(str(plain)) == (st.st_mode, st.st_uid, st.st_gid)


def test_target_pods_ask_only_for_capabilities_geddes2_admits(migrate_pvc):
    spec = migrate_pvc.pod_spec(
        "r", "copy", "v", "/dst", False, None, [], caps=migrate_pvc.DST_CAPS
    )
    added = set(spec["containers"][0]["securityContext"]["capabilities"]["add"])
    assert added <= {
        "CHOWN",
        "FOWNER",
        "FSETID",
        "SETUID",
        "SETGID",
        "NET_BIND_SERVICE",
        "KILL",
        "SYS_CHROOT",
    }


def test_a_single_node_volume_in_use_is_read_on_its_node(migrate_pvc):
    info = {
        "mode": "ReadWriteOnce",
        "mounters": [{"node": "n1", "pod": "p", "readOnly": False}],
    }
    spec = migrate_pvc.pod_spec(
        "r", "copy", "v", "/dst", False, migrate_pvc.pin_node(info), []
    )
    assert spec["nodeName"] == "n1"
    assert (
        migrate_pvc.pin_node({"mode": "ReadWriteMany", "mounters": info["mounters"]})
        is None
    )


def test_excluded_nodes_are_kept_out(migrate_pvc):
    migrate_pvc.EXCLUDE_NODES[:] = ["bad"]
    spec = migrate_pvc.pod_spec("r", "copy", "v", "/dst", False, None, [])
    term = spec["affinity"]["nodeAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]["nodeSelectorTerms"][0]
    assert term["matchExpressions"] == [
        {"key": "kubernetes.io/hostname", "operator": "NotIn", "values": ["bad"]}
    ]


def test_a_subpath_run_mounts_only_that_directory(migrate_pvc, monkeypatch):
    monkeypatch.setattr(migrate_pvc, "SUBPATH", migrate_pvc.check_subpath("users/a/"))
    spec = migrate_pvc.pod_spec("r", "copy", "v", "/dst", False, None, [])
    assert spec["containers"][0]["volumeMounts"][0]["subPath"] == "users/a"


@pytest.mark.parametrize("path", ["/users/a", "users/../etc", ".."])
def test_a_subpath_stays_inside_the_volume(migrate_pvc, path):
    with pytest.raises(SystemExit):
        migrate_pvc.check_subpath(path)


def test_parallel_jobs_are_indexed(migrate_pvc):
    assert migrate_pvc.job("r", "copy", {}, 4)["spec"]["completionMode"] == "Indexed"
    assert "completionMode" not in migrate_pvc.job("r", "commit", {})["spec"]


def side(hash_, unreadable=0, files=1):
    return {
        "scan": {
            "hash": hash_,
            "complete": True,
            "unreadable": unreadable,
            "files": files,
        }
    }


@pytest.mark.parametrize(
    ("geddes", "geddes2", "expected"),
    [
        (side("a"), side("a"), "synced"),
        (side("a"), side("b"), "differs"),
        (side("a"), None, "missing"),
        (side("a", unreadable=1), side("a", unreadable=1), "unverified"),
    ],
)
def test_sync_status(pvc_sync, geddes, geddes2, expected):
    assert pvc_sync.status({"geddes": geddes, "geddes2": geddes2})[0] == expected


def row(pvc):
    return {
        "pvc": pvc,
        "status": "missing",
        "statusText": "",
        "scannedAt": "t",
        "geddes": None,
        "geddes2": None,
    }


def test_only_volumes_on_both_clusters_are_walked(pvc_sync):
    vol = {"capacity": 1 << 30}
    inv = {
        "geddes": {"claim-u1": dict(vol), "claim-u2": dict(vol)},
        "geddes2": {"claim-u1": dict(vol)},
    }
    walked = {
        (ctx, n) for ctx, n, _ in pvc_sync.walk_targets(inv, ["claim-u1", "claim-u2"])
    }
    assert walked == {("geddes", "claim-u1"), ("geddes2", "claim-u1")}


def test_each_user_home_is_its_own_dashboard_row(pvc_sync):
    out = pvc_sync.dashboard_rows(
        {"rows": [row("claim-u1"), row("claim-u2")], "generatedAt": "t"}
    )
    assert [(r["pvc"], r["kind"]) for r in out] == [
        ("claim-u1", "home"),
        ("claim-u2", "home"),
    ]


def test_volumes_that_are_never_migrated_leave_the_dashboard(pvc_sync):
    name = sorted(pvc_sync.NOT_MIGRATED)[0]
    doc = {
        "rows": [
            {
                "pvc": name,
                "status": "differs",
                "statusText": "",
                "scannedAt": "t",
                "geddes": None,
                "geddes2": None,
            }
        ],
        "generatedAt": "t",
    }
    assert pvc_sync.dashboard_rows(doc) == []


HOME_PVC = {
    "metadata": {
        "name": "claim-u1",
        "namespace": "cms",
        "uid": "abc",
        "resourceVersion": "1",
        "labels": {"component": "singleuser-storage", "hub.jupyter.org/username": "u1"},
        "annotations": {
            "hub.jupyter.org/username": "u1",
            "pv.kubernetes.io/bind-completed": "yes",
            "volume.beta.kubernetes.io/storage-provisioner": "rook-ceph.cephfs.csi.ceph.com",
            "volume.beta.kubernetes.io/storage-class": "geddes-standard-multinode",
        },
    },
    "spec": {
        "accessModes": ["ReadWriteMany"],
        "resources": {"requests": {"storage": "25Gi"}},
        "storageClassName": "geddes-standard-multinode",
        "volumeMode": "Filesystem",
        "volumeName": "pvc-123",
    },
    "status": {"phase": "Bound"},
}


def test_a_target_pvc_is_the_source_unbound(migrate_pvc):
    t = migrate_pvc.target_pvc(HOME_PVC)
    assert t["metadata"] == {
        "name": "claim-u1",
        "namespace": "cms",
        "labels": HOME_PVC["metadata"]["labels"],
        "annotations": {"hub.jupyter.org/username": "u1"},
    }
    assert t["spec"] == {
        "accessModes": ["ReadWriteMany"],
        "resources": {"requests": {"storage": "25Gi"}},
        "storageClassName": "geddes-standard-multinode",
        "volumeMode": "Filesystem",
    }
    assert "status" not in t


def test_a_grown_home_gets_the_charts_home_size(migrate_pvc):
    grown = {
        **HOME_PVC,
        "spec": {**HOME_PVC["spec"], "resources": {"requests": {"storage": "26Gi"}}},
    }
    size = migrate_pvc.target_pvc(grown)["spec"]["resources"]["requests"]["storage"]
    assert size == migrate_pvc.home_storage()["capacity"] == "25Gi"


def test_a_single_node_home_gets_the_charts_class(migrate_pvc):
    rwo = {
        **HOME_PVC,
        "spec": {
            **HOME_PVC["spec"],
            "storageClassName": "geddes-standard-singlenode",
            "accessModes": ["ReadWriteOnce"],
        },
    }
    spec = migrate_pvc.target_pvc(rwo)["spec"]
    assert (spec["storageClassName"], spec["accessModes"]) == (
        "geddes-standard-multinode",
        ["ReadWriteMany"],
    )


def test_a_shared_volume_keeps_its_size(migrate_pvc):
    vol = {
        **HOME_PVC,
        "metadata": {**HOME_PVC["metadata"], "name": "data"},
        "spec": {**HOME_PVC["spec"], "resources": {"requests": {"storage": "26Gi"}}},
    }
    assert (
        migrate_pvc.target_pvc(vol)["spec"]["resources"]["requests"]["storage"]
        == "26Gi"
    )


def test_a_pvc_without_a_storage_class_is_not_cloned(migrate_pvc):
    static = {**HOME_PVC, "spec": {**HOME_PVC["spec"], "storageClassName": ""}}
    with pytest.raises(ValueError):
        migrate_pvc.target_pvc(static)


def test_an_empty_copy_of_a_volume_with_data_is_red(pvc_sync):
    probed = {"scan": {"probe": True, "complete": False}}
    empty = {"scan": {"complete": True, "files": 0, "dirs": 0, "hash": "e3b0"}}
    assert pvc_sync.status({"geddes": probed, "geddes2": empty}) == (
        "missing",
        "Empty on Geddes2",
    )


def test_a_probe_walks_only_an_empty_volume(scan, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(scan, "PROBE", True)
    monkeypatch.setattr(scan, "ROOT", str(tmp_path))
    scan.main()
    empty = json.loads(
        capsys.readouterr().out.split("BEGIN-SCAN")[1].split("END-SCAN")[0]
    )
    assert empty["complete"] and empty["files"] == 0
    (tmp_path / "f").write_text("x")
    scan.main()
    held = json.loads(
        capsys.readouterr().out.split("BEGIN-SCAN")[1].split("END-SCAN")[0]
    )
    assert held["probe"] and not held["complete"]


def test_the_scanner_names_the_owner_of_what_it_could_not_read(scan, tree):
    if os.geteuid() == 0:
        pytest.skip("root reads private directories")
    private = tree / "users" / "a" / "private"
    private.chmod(0)
    try:
        scan.ROOT, scan.blocked[:] = str(tree), []
        list(map(scan.record, scan.walk()))
    finally:
        private.chmod(0o700)
    st = private.lstat()
    assert scan.blocked == [(st.st_uid, st.st_gid)]


def test_a_volume_is_rescanned_as_the_owner_of_its_private_entries(pvc_sync):
    root_owned = {"root_uid": 0, "root_gid": 0}
    assert pvc_sync.rescan_owner({**root_owned, "blocked_owner": [1001, 100]}) == [
        1001,
        100,
    ]
    assert pvc_sync.rescan_owner({**root_owned, "blocked_owner": None}) is None
    assert pvc_sync.rescan_owner({"root_uid": 1001, "root_gid": 100}) == [1001, 100]


def test_fifos_are_left_out_of_both_fingerprints(agent, scan, tree):
    before = agent.digest(agent.walk(str(tree), "", set(), False)[0])
    os.mkfifo(tree / "users" / "a" / "fifo")
    records, _ = agent.walk(str(tree), "", set(), False)
    assert agent.digest(records) == before == scan_hash(scan, tree)
