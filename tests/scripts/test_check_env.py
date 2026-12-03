"""Tests for pixi/check-env.py — the post-install import smoke run by
ci-pixi-base.yml, ci-pixi-global.yml and the image build. Import-name
derivation, per-package subprocess outcome and the exit-code decision."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from common import REPO, load_script

SCRIPT = REPO / "pixi" / "check-env.py"


@pytest.fixture()
def check_env():
    return load_script(SCRIPT, "check_env")


MANIFEST = """\
[workspace]
name = "x"
platforms = [
    "linux-64",
]

[dependencies]
python = "3.12.*"  # comment
root = "*"
gsl = "*"

[pypi-dependencies]
dbs3-client = ">=4"
"""


class TestParseManifest:
    def test_tomllib(self, check_env, tmp_path):
        path = tmp_path / "pixi.toml"
        path.write_text(MANIFEST)
        assert check_env.parse_manifest(path) == (
            ["python", "root", "gsl"],
            ["dbs3-client"],
        )


def _meta(env_dir, name, files=(), depends=()):
    meta = env_dir / "conda-meta"
    meta.mkdir(parents=True, exist_ok=True)
    (meta / f"{name}-1.0-0.json").write_text(
        json.dumps({"name": name, "files": list(files), "depends": list(depends)})
    )


SP = "lib/python3.12/site-packages"


class TestCondaToplevels:
    def test_derives_import_names(self, check_env, tmp_path):
        _meta(
            tmp_path,
            "root",
            [
                f"{SP}/ROOT/__init__.py",
                f"{SP}/cppyy.py",
                f"{SP}/libcppyy.cpython-312-x86_64-linux-gnu.so",
                f"{SP}/_private/__init__.py",
                f"{SP}/tests/__init__.py",
                f"{SP}/ROOT/sub/__init__.py",
                "bin/root",
            ],
        )
        _meta(tmp_path, "gsl", ["lib/libgsl.so"])
        assert check_env.conda_toplevels(tmp_path) == {
            "root": ["ROOT", "cppyy", "libcppyy"],
            "gsl": [],
        }

    def test_metapackage_follows_one_level_of_depends(self, check_env, tmp_path):
        _meta(tmp_path, "matplotlib", [], ["matplotlib-base >=3.9", "tornado"])
        _meta(tmp_path, "matplotlib-base", [f"{SP}/matplotlib/__init__.py"])
        _meta(tmp_path, "tornado", [f"{SP}/tornado/__init__.py"])
        assert check_env.conda_toplevels(tmp_path)["matplotlib"] == [
            "matplotlib",
            "tornado",
        ]

    def test_skips_unparseable_records(self, check_env, tmp_path):
        _meta(tmp_path, "ok", [f"{SP}/ok.py"])
        (tmp_path / "conda-meta" / "broken.json").write_text("{not json")
        assert check_env.conda_toplevels(tmp_path) == {"ok": ["ok"]}


class _Dist:
    def __init__(self, name, top_level=None, files=()):
        self.metadata = {"Name": name}
        self._top_level = top_level
        self.files = list(files)

    def read_text(self, filename):
        return self._top_level if filename == "top_level.txt" else None


class TestPypiToplevels:
    @pytest.fixture()
    def dists(self, monkeypatch):
        found = []
        monkeypatch.setattr(
            "importlib.metadata.distributions", lambda: iter(found), raising=True
        )
        return found

    def test_top_level_txt_with_normalised_name(self, check_env, dists):
        dists += [
            _Dist("other", "other\n"),
            _Dist("DBS3_Client", "dbs\n_private\ntests\n\n"),
        ]
        assert check_env.pypi_toplevels("dbs3.client") == ["dbs"]

    def test_record_files_fallback(self, check_env, dists):
        dists.append(
            _Dist(
                "hepdata-lib",
                files=[
                    "hepdata_lib/__init__.py",
                    "hepdata_lib/helpers.py",
                    "single.py",
                    "compiled.cpython-312-x86_64-linux-gnu.so",
                    "_hidden.py",
                    "hepdata_lib-1.0.dist-info/METADATA",
                ],
            )
        )
        assert check_env.pypi_toplevels("hepdata_lib") == [
            "compiled",
            "hepdata_lib",
            "single",
        ]

    def test_not_installed(self, check_env, dists):
        assert check_env.pypi_toplevels("absent") is None

    def test_an_unreadable_dist_does_not_fail_the_lookup(self, check_env, dists):
        """A failed check wipes the live env, so one bad METADATA must not."""

        class Unreadable:
            @property
            def metadata(self):
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

        dists += [Unreadable(), _Dist("wanted", "wanted\n")]
        assert check_env.pypi_toplevels("wanted") == ["wanted"]


def _completed(returncode, stdout="", stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class TestImportCheck:
    def test_real_interpreter_pass_and_fail(self, check_env):
        ok, _, detail = check_env.import_check(sys.executable, ["json", "csv"], 60)
        assert (ok, detail) == (True, "")
        ok, _, detail = check_env.import_check(
            sys.executable, ["json", "no_such_module_xyz"], 60
        )
        assert not ok and "No module named 'no_such_module_xyz'" in detail

    def test_isolated_env_and_one_statement_per_module(self, check_env, monkeypatch):
        seen = {}

        def fake_run(cmd, **kwargs):
            seen.update(cmd=cmd, **kwargs)
            return _completed(0)

        monkeypatch.setattr(check_env.subprocess, "run", fake_run)
        check_env.import_check("/env/python", ["a", "b"], 5)
        assert seen["cmd"] == ["/env/python", "-c", "import a; import b"]
        env = seen["env"]
        assert env["HOME"] == env["TMPDIR"]
        assert "check-env-" in env["HOME"]
        assert env["MPLBACKEND"] == "Agg"
        assert seen["timeout"] == 5
        assert seen["cwd"] == env["HOME"]
        assert (seen["user"], seen["group"], seen["extra_groups"]) == (None, None, None)

    def test_drops_to_the_given_user(self, check_env, monkeypatch):
        seen, chowned = {}, []

        def fake_run(cmd, **kwargs):
            seen.update(kwargs)
            return _completed(0)

        monkeypatch.setattr(check_env.subprocess, "run", fake_run)
        monkeypatch.setattr(check_env.os, "chown", lambda *a: chowned.append(a))
        assert check_env.import_check("/env/python", ["a"], 5, (65534, 65534))[0]
        assert (seen["user"], seen["group"], seen["extra_groups"]) == (65534, 65534, [])
        assert chowned[0] == (seen["cwd"], 65534, 65534)

    @pytest.mark.skipif(os.geteuid() != 0, reason="dropping to another uid needs root")
    def test_an_import_runs_as_the_user_and_its_tree_is_removed(
        self, check_env, monkeypatch
    ):
        # Outside pytest's 0700 tmp_path, which the import's user cannot enter.
        base = Path(tempfile.mkdtemp())
        try:
            base.chmod(0o755)
            scratch_root, pkg = base / "tmp", base / "lib"
            scratch_root.mkdir(mode=0o755)
            pkg.mkdir(mode=0o755)
            monkeypatch.setattr(check_env.tempfile, "tempdir", str(scratch_root))
            # Writes a tree as the import's user, as juliapkg does when it installs Julia.
            (pkg / "writes_tree.py").write_text(
                "import os, pathlib\n"
                "assert os.geteuid() == 65534\n"
                "d = pathlib.Path(os.environ['HOME'], 'julia', 'bin')\n"
                "d.mkdir(parents=True)\n"
                "(d / 'julia').write_text('x')\n"
                "d.chmod(0o555)\n"
            )
            (pkg / "writes_tree.py").chmod(0o644)
            monkeypatch.setenv("PYTHONPATH", str(pkg))
            ok, _, detail = check_env.import_check(
                sys.executable, ["writes_tree"], 60, (65534, 65534)
            )
            assert (ok, detail) == (True, "")
            assert list(scratch_root.iterdir()) == []
        finally:
            shutil.rmtree(base)

    def test_keeps_a_30_line_tail_and_flags_glibcxx(self, check_env, monkeypatch):
        out = "".join(f"line{i}\n" for i in range(40))
        err = "ImportError: /usr/lib64/libstdc++.so.6: version `GLIBCXX_3.4.29'"
        monkeypatch.setattr(
            check_env.subprocess, "run", lambda *a, **k: _completed(1, out, err)
        )
        ok, _, detail = check_env.import_check("py", ["ROOT"], 5)
        assert not ok
        assert "line10" not in detail and "line11" in detail
        assert detail.endswith("see check-gpu.py]")

    def test_silent_failure_reports_exit_code(self, check_env, monkeypatch):
        monkeypatch.setattr(
            check_env.subprocess, "run", lambda *a, **k: _completed(-11)
        )
        assert check_env.import_check("py", ["ROOT"], 5)[2] == "exit -11"

    def test_timeout(self, check_env, monkeypatch):
        def hang(cmd, timeout, **kwargs):
            raise subprocess.TimeoutExpired(cmd, timeout)

        monkeypatch.setattr(check_env.subprocess, "run", hang)
        assert check_env.import_check("py", ["ROOT"], 7) == (
            False,
            7,
            "import hung for 7s",
        )


@pytest.fixture()
def env_dir(tmp_path):
    (tmp_path / "pixi.toml").write_text(MANIFEST)
    env = tmp_path / ".pixi" / "envs" / "default"
    (env / "bin").mkdir(parents=True)
    (env / "bin" / "python").touch()
    _meta(env, "python", ["lib/python3.12/os.py"])
    _meta(env, "root", [f"{SP}/ROOT/__init__.py"])
    _meta(env, "gsl", ["lib/libgsl.so"])
    return tmp_path


def _python(env_dir):
    return env_dir / ".pixi" / "envs" / "default" / "bin" / "python"


def _run_main(check_env, monkeypatch, env_dir, pypi, failing=()):
    calls = []

    def fake_import(python, modules, timeout, user=None):
        calls.append(modules)
        return (modules[0] not in failing, 0.1, "boom")

    monkeypatch.setattr(check_env, "pypi_toplevels", pypi.__getitem__)
    monkeypatch.setattr(check_env, "import_check", fake_import)
    monkeypatch.setattr(sys, "executable", str(_python(env_dir)))
    monkeypatch.setattr(
        sys, "argv", ["check-env.py", "--manifest", str(env_dir / "pixi.toml")]
    )
    return check_env.main(), calls


class TestMain:
    def test_all_ok(self, check_env, monkeypatch, env_dir, capsys):
        rc, calls = _run_main(check_env, monkeypatch, env_dir, {"dbs3-client": ["dbs"]})
        out = capsys.readouterr().out
        assert rc == 0
        # python's stdlib is not under site-packages -> no-python, like gsl
        assert sorted(calls) == [["ROOT"], ["dbs"]]
        assert "4 declared | 2 importable | 2 no-python | 0 NOT INSTALLED" in out
        assert "no python modules (skipped): gsl, python" in out
        assert out.rstrip().endswith("all imports OK")

    def test_import_failure_fails(self, check_env, monkeypatch, env_dir, capsys):
        rc, _ = _run_main(
            check_env,
            monkeypatch,
            env_dir,
            {"dbs3-client": ["dbs"]},
            failing={"ROOT"},
        )
        out = capsys.readouterr().out
        assert rc == 1
        assert "FAIL  root" in out and "boom" in out
        assert "FAILURES: root" in out

    def test_uninstalled_pypi_dep_fails(self, check_env, monkeypatch, env_dir, capsys):
        rc, _ = _run_main(check_env, monkeypatch, env_dir, {"dbs3-client": None})
        out = capsys.readouterr().out
        assert rc == 1
        assert "not installed in the env" in out
        assert "FAILURES: dbs3-client" in out

    def test_conda_dep_absent_from_env_fails(self, check_env, monkeypatch, env_dir):
        for meta in (env_dir / ".pixi/envs/default/conda-meta").glob("root-*"):
            meta.unlink()
        rc, _ = _run_main(check_env, monkeypatch, env_dir, {"dbs3-client": ["dbs"]})
        assert rc == 1

    def test_missing_manifest(self, check_env, monkeypatch, tmp_path):
        monkeypatch.setattr(
            sys, "argv", ["x", "--manifest", str(tmp_path / "pixi.toml")]
        )
        with pytest.raises(SystemExit, match="no .*pixi.toml"):
            check_env.main()

    def test_missing_interpreter(self, check_env, monkeypatch, env_dir):
        monkeypatch.setattr(
            sys,
            "argv",
            ["x", "--manifest", str(env_dir / "pixi.toml"), "--env", "gpu"],
        )
        with pytest.raises(SystemExit, match="has `pixi install` run"):
            check_env.main()

    def test_refuses_another_interpreter(self, check_env, monkeypatch, env_dir):
        monkeypatch.setattr(
            sys, "argv", ["x", "--manifest", str(env_dir / "pixi.toml")]
        )
        with pytest.raises(SystemExit, match="run this with .*bin/python"):
            check_env.main()

    def test_accepts_a_symlink_to_the_env_python(
        self, check_env, monkeypatch, env_dir, tmp_path_factory
    ):
        alias = tmp_path_factory.mktemp("alias") / "python"
        alias.symlink_to(_python(env_dir))
        rc, _ = _run_main(check_env, monkeypatch, env_dir, {"dbs3-client": ["dbs"]})
        assert rc == 0
        monkeypatch.setattr(sys, "executable", str(alias))
        assert check_env.main() == 0


def test_resolves_pypi_in_the_running_interpreter(tmp_path):
    site = tmp_path / "site"
    (site / "real_dist-1.0.dist-info").mkdir(parents=True)
    (site / "real_dist-1.0.dist-info" / "METADATA").write_text("Name: real-dist\n")
    (site / "real_dist-1.0.dist-info" / "top_level.txt").write_text("real_dist\n")
    (site / "real_dist.py").touch()
    python = tmp_path / ".pixi" / "envs" / "default" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    (python.parent.parent / "conda-meta").mkdir()
    manifest = tmp_path / "pixi.toml"
    manifest.write_text('[pypi-dependencies]\nreal-dist = "*"\nno-such-dist = "*"\n')
    proc = subprocess.run(
        [str(python), str(SCRIPT), "--manifest", str(manifest)],
        capture_output=True,
        text=True,
        timeout=60,
        env=dict(os.environ, PYTHONPATH=str(site)),
    )
    assert "PASS  real-dist" in proc.stdout
    assert "FAILURES: no-such-dist\n" in proc.stdout
    assert proc.returncode == 1
