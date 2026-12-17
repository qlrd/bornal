import os
import tempfile

from ..daemon import Compiler, CompilerError, abort, run
from ..deps import check_installed
from ..git import Git
from ..logger import LOG

__all__ = ["LianaCompiler"]

_NAME = "liana"
_BINARY = "lianad"
_REPO = "https://github.com/wizardsardine/liana"
_BUILD_META = "lianad.build.json"

MIN_REVISION = (5, 0)


def parse_revision(rev):
    """``"v16.0"`` -> ``(16, 0)``; ``None`` for branches and commits"""
    parts = rev.lstrip("v").split(".")
    if parts and all(p.isdigit() for p in parts):
        return tuple(int(p) for p in parts)
    return None


class LianaCompiler(Compiler):
    """Builds lianad with cargo. ``--nproc`` is ignored."""

    name = _NAME
    repo = _REPO
    binary_name = _BINARY
    build_meta = _BUILD_META

    def check_revision(self, revision):
        """Refuse releases older than ``MIN_REVISION``"""
        version = parse_revision(revision)
        if version is None:
            LOG.warning("%s %s is not a release: unchecked", self.name, revision)
        elif version < MIN_REVISION:
            raise CompilerError(
                "%s >= %s is required" % (self.name, ".".join(map(str, MIN_REVISION))),
                [Exception("requested %s" % revision)],
            )

    def ensure(self, paths, *args, force=False, revision=None, **kwargs) -> str:
        dest = self.dest(paths)
        wanted = {"revision": revision or "latest"}
        wants_specific = revision is not None

        if os.path.exists(dest) and not force:
            if not wants_specific or self.read_build_meta(paths) == wanted:
                LOG.info("%s matching build, skip it", self.name)
                return dest
            LOG.info("%s rebuilding", self.name)
        elif not (force or wants_specific):
            found = self.on_path()
            if found:
                LOG.info("lianad on PATH: %s", found)
                self.install(paths, found)
                self.write_build_meta(paths, {"revision": "path"})
                return dest
        check_installed("git", "cargo")
        revision = self.resolve_revision(revision)

        try:
            self.check_revision(revision)
            self.check_compiler("gcc", "clang")
            with tempfile.TemporaryDirectory() as workdir:
                src = os.path.join(workdir, "liana")

                LOG.info(f"cloning {self.name} {self.git_ref(revision)}")
                Git.clone(_REPO, src, branch=self.git_ref(revision), depth=1)

                LOG.info(f"building {self.name}")
                run(
                    ["cargo", "build", "--locked", "--release", "--bin", _BINARY],
                    cwd=src,
                )

                self.install(paths, os.path.join(src, "target", "release", _BINARY))
        except CompilerError as exc:
            abort(exc)
        self.write_build_meta(paths, wanted)
        LOG.info(f"{self.name} built at {paths.binaries_dir}")
        LOG.info(
            f"reuse it elsewhere with:\n\texport PATH={paths.binaries_dir}:$PATH\n\n"
        )
        return dest
