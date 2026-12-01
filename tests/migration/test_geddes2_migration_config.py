"""The geddes2-migration settings give a copied home what the hub gives one on Geddes2."""

import tomllib

import yaml
from common import REPO

CONFIG = REPO / "migration" / "geddes2-migration.toml"
HUB_VALUES = REPO / "apps" / "jupyterhub" / "jupyterhub" / "values.yaml"
GEDDES2_ROOT = REPO / "flux" / "core-geddes2" / "flux-kustomization.yaml"


def test_the_home_rule_matches_the_hub_chart_on_geddes2():
    rule = next(
        t
        for t in tomllib.loads(CONFIG.read_text())["targets"]
        if t["match"] == "claim-*"
    )
    storage = yaml.safe_load(HUB_VALUES.read_text())["singleuser"]["storage"]
    variables = yaml.safe_load(GEDDES2_ROOT.read_text())["spec"]["postBuild"][
        "substitute"
    ]
    cls = storage["dynamic"]["storageClass"]
    if cls.startswith("${"):
        cls = variables[cls.strip("${}").split(":=")[0]]
    assert (rule["size"], rule["storage_class"], rule["access_modes"]) == (
        storage["capacity"],
        cls,
        storage["dynamic"]["storageAccessModes"],
    )
