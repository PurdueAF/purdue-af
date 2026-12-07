"""Tests for the home-directory setup in docker/purdue-af/scripts/run-as-root.sh:
every write below the home goes through af_as_user, and none is fatal.

The script is trimmed to that section (munge and Slurm setup need a real
image), with the image paths pointed at a sandbox."""

import os
import re
import subprocess

import pytest
from common import REPO
from script_helpers import image_file, sandboxed

SCRIPT = REPO / "docker" / "purdue-af" / "scripts" / "run-as-root.sh"
HELPER = REPO / "docker" / "purdue-af" / "scripts" / "af-as-user.sh"

ID_ROOT_STUB = """#!/bin/bash
if [ "$1" = "-u" ]; then echo 0; exit 0; fi
exec /usr/bin/id "$@"
"""

# setpriv --reuid U --regid G --init-groups env HOME=... USER=... LOGNAME=... cmd...
SETPRIV_STUB = """#!/bin/bash
printf '%s\\n' "$*" >> "$SETPRIV_LOG"
shift 5
exec "$@"
"""

# chown/chmod to a user the test host does not have; the calls must be
# survivable anyway, so stub them rather than skipping the assertions.
NOOP_STUB = "#!/bin/bash\nexit 0\n"


@pytest.fixture()
def home_setup(tmp_path):
    """The home-directory section of the hook, ending before the Slurm and
    kernel work that needs the image."""
    home = tmp_path / "home" / "jovyan"
    home.mkdir(parents=True)

    body = sandboxed(
        SCRIPT,
        {
            "source /usr/local/bin/af-as-user.sh": f"source {HELPER}",
            # Reads /etc/secrets and would su to a user we do not have.
            "if [ -f /etc/secrets/munge/munge.key ]; then": "if false; then",
        },
    )
    section = body[: body.index('mkdir -p "/work/users/$NB_USER"')]
    section = re.sub(
        r"^NEW_HOME=.*$", f'NEW_HOME="{home}"', section, count=1, flags=re.M
    )

    script = tmp_path / "run-as-root-home.sh"
    script.write_text(section)
    return script, home, tmp_path


@pytest.fixture()
def run_hook(home_setup):
    script, home, tmp_path = home_setup
    bindir = tmp_path / "bin"
    bindir.mkdir()
    setpriv_log = tmp_path / "setpriv.log"

    def _run(as_root=False):
        for name in ("chown", "chmod"):
            (bindir / name).write_text(NOOP_STUB)
            (bindir / name).chmod(0o755)
        if as_root:
            setpriv_log.write_text("")
            for name, body in (("id", ID_ROOT_STUB), ("setpriv", SETPRIV_STUB)):
                (bindir / name).write_text(body)
                (bindir / name).chmod(0o755)
        return subprocess.run(
            ["bash", "-c", f"set -e; source {script}"],
            capture_output=True,
            text=True,
            env={
                "PATH": f"{bindir}:{os.environ['PATH']}",
                "HOME": str(tmp_path),
                "NB_USER": "jovyan",
                "NB_UID": "1000",
                "SETPRIV_LOG": str(setpriv_log),
            },
        )

    def _delegated():
        return [ln for ln in setpriv_log.read_text().splitlines() if ln.strip()]

    _run.delegated = _delegated
    return _run, home


def test_home_directories_are_created(run_hook):
    run, home = run_hook
    result = run()
    assert result.returncode == 0, result.stderr
    assert (home / ".local/share/jupyter/runtime").is_dir()
    assert (home / ".jupyter/lab/workspaces").is_dir()
    assert (home / ".jupyter/migrated").is_file()


def test_as_root_the_home_writes_are_delegated_to_the_user(run_hook):
    """Writes below the home go through af_as_user, never as root."""
    run, _ = run_hook
    result = run(as_root=True)
    assert result.returncode == 0, result.stderr

    calls = run.delegated()
    assert calls, "nothing was delegated: run-as-root.sh still writes as root"
    for needle in (".local/share/jupyter", ".jupyter"):
        assert any(needle in c for c in calls), f"{needle} not delegated: {calls}"
    assert all(c.startswith("--reuid ") and " USER=jovyan " in c for c in calls), calls


def test_an_unwritable_dot_local_does_not_kill_the_session(run_hook, tmp_path):
    """The end-to-end property. A ~/.local that cannot be written — the depot
    symlink, reproduced with a read-only parent — must not exit the hook."""
    run, home = run_hook
    depot = tmp_path / "depot"
    depot.mkdir()
    (home / ".local").symlink_to(depot / "local")
    depot.chmod(0o500)
    try:
        result = run()
    finally:
        depot.chmod(0o700)

    assert result.returncode == 0, (
        "run-as-root.sh must not fail on an unwritable depot path, sourced here "
        f"under `set -e`.\nstderr:\n{result.stderr}"
    )
    # The rest of the home setup still happened.
    assert (home / ".jupyter/lab/workspaces").is_dir()


def test_the_shared_helper_is_shipped_and_sourced():
    """The hooks source it by absolute path, so a missing COPY is a crash at
    spawn time, not a build failure — and config-extensions.sh is not part of
    the build smoke check (it reaches the network)."""
    assert image_file("/usr/local/bin/af-as-user.sh") == HELPER
    for hook in ("run-as-root.sh", "config-extensions.sh", "config-agents.sh"):
        body = (REPO / "docker" / "purdue-af" / "scripts" / hook).read_text()
        assert "source /usr/local/bin/af-as-user.sh" in body, hook
        assert "af_as_user " in body, hook


SESSION_ENV = {
    "NB_USER": "alice",
    "NB_UID": "1234",
    "NB_GID": "5678",
    "PYROSCOPE_SERVER": "http://pyroscope:4040",
    "DASK_GATEWAY__ADDRESS": "http://gateway",
}


def bashrc_af(tmp_path, **env):
    """The file the hook writes, from the environment the hub gives the hook."""
    body = SCRIPT.read_text()
    start = body.index('bashrc_af_file="$NEW_HOME/.bashrc_af"')
    end = 'chmod 644 "$bashrc_af_file"\n'
    writer = body[start : body.index(end, start) + len(end)]
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "chown").write_text(NOOP_STUB)
    (bindir / "chown").chmod(0o755)
    subprocess.run(
        ["bash", "-c", f'NEW_HOME="{tmp_path}"\nsource {HELPER}\n{writer}'],
        env={"PATH": f"{bindir}:{os.environ['PATH']}", **env},
        check=True,
    )
    return tmp_path / ".bashrc_af"


def clean_shell(command):
    """A shell started the way sshd starts one: nothing from the pod's environment."""
    result = subprocess.run(
        ["/usr/bin/env", "-i", "bash", "--norc", "--noprofile", "-c", command],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.splitlines()


def test_a_shell_without_the_pod_env_gets_the_session_values(tmp_path):
    source = bashrc_af(tmp_path, **SESSION_ENV)
    lines = clean_shell(f"source {source} >/dev/null; env")
    env = dict(line.split("=", 1) for line in lines)

    assert {key: env[key] for key in SESSION_ENV} == SESSION_ENV
    assert "PYROSCOPE_APP" not in env
    assert env["PIXI_HOME"] == "/work/users/alice/.pixi-home"
    assert env["PIXI_CACHE_DIR"] == "/work/users/alice/.pixi-cache/"
    assert env["PATH"].startswith("/usr/local/bin:/opt/npm-global/bin:")


def test_a_nested_shell_leaves_path_alone(tmp_path):
    source = bashrc_af(tmp_path, **SESSION_ENV)
    first, second = clean_shell(
        f'source {source} >/dev/null; echo "$PATH"; source {source} >/dev/null; echo "$PATH"'
    )
    assert first == second
