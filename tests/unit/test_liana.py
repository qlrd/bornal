import os

import pytest

from bornal import daemon
from bornal.daemon import CompilerError
from bornal.plugins import liana
from bornal.plugins.liana import LianaCompiler


def test_register():
    registred = daemon.registry()
    assert "liana" in registred
    assert isinstance(registred["liana"], LianaCompiler)
    assert daemon.build_flag_for("liana") == "--build-liana"


def test_cargo_build_locked_release_bin(paths, spy_build, liana_compiler):
    paths.ensure()
    out = liana_compiler.ensure(paths, revision="16.0")
    assert out == os.path.join(paths.binaries_dir, "lianad")
    assert os.path.exists(out)
    clone = next(c for c in spy_build if c[:2] == ["git", "clone"])
    assert "v16.0" in clone
    assert "https://github.com/wizardsardine/liana" in clone
    assert [
        "cargo",
        "build",
        "--locked",
        "--release",
        "--bin",
        "lianad",
    ] in spy_build.calls


def test_is_latest(paths, spy_build, liana_compiler):
    paths.ensure()
    liana_compiler.ensure(paths)
    clone = next(c for c in spy_build if c[:2] == ["git", "clone"])
    assert "v16.0" in clone
    assert liana_compiler.read_build_meta(paths) == {"revision": "latest"}


def test_skip_rebuild(paths, spy_build, liana_compiler):
    paths.ensure()
    liana_compiler.ensure(paths, revision="16.0")
    built = len(spy_build.calls)
    liana_compiler.ensure(paths, revision="16.0")
    assert len(spy_build.calls) == built


def test_rebuild_other_revision(paths, spy_build, liana_compiler):
    paths.ensure()
    liana_compiler.ensure(paths, revision="16.0")
    built = len(spy_build.calls)
    liana_compiler.ensure(paths, revision="15.0")
    assert len(spy_build.calls) > built
    assert liana_compiler.read_build_meta(paths) == {"revision": "15.0"}


def test_cache_prefered(paths, spy_build, liana_compiler, monkeypatch):
    paths.ensure()
    liana_compiler.ensure(paths)

    def never_called(self):
        raise AssertionError("PATH lookup must not shadow the cache")

    monkeypatch.setattr(LianaCompiler, "on_path", never_called)
    liana_compiler.ensure(paths)


def test_from_path(paths, liana_compiler, monkeypatch, tmp_path):
    fake = tmp_path / "lianad"
    fake.write_text("#!/bin/sh\n")
    monkeypatch.setattr(LianaCompiler, "on_path", lambda self: str(fake))
    out = liana_compiler.ensure(paths)
    assert os.path.exists(out)
    assert liana_compiler.read_build_meta(paths) == {"revision": "path"}


def test_parse_revision():
    assert liana.parse_revision("16.0") == (16, 0)
    assert liana.parse_revision("v5.0") == (5, 0)
    assert liana.parse_revision("master") is None
    assert liana.parse_revision("v16.0rc1") is None


def test_refuse_older_than_v5(paths, spy_build, liana_compiler):
    paths.ensure()
    with pytest.raises(SystemExit):
        liana_compiler.ensure(paths, revision="4.0")
    assert not any(c[:2] == ["git", "clone"] for c in spy_build)
    assert not os.path.exists(liana_compiler.dest(paths))


def test_check_revision(liana_compiler):
    liana_compiler.check_revision("5.0")
    liana_compiler.check_revision("master")  # not a release: unchecked
    with pytest.raises(CompilerError, match=r"liana >= 5.0 is required"):
        liana_compiler.check_revision("4.0")


def test_export_liana_path(paths):
    env = daemon.get("liana").env(paths)
    assert env["LIANA_PATH"] == paths.binaries_dir
    assert env["LIANAD"] == os.path.join(paths.binaries_dir, "lianad")
