#!/usr/bin/env python3
"""Tests release/deps-only-gate.py offline: its rules on literal files, then
the tag logic on throwaway repos. canary.yml runs it on every PR."""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "deps-only-gate.py"
sys.dont_write_bytecode = True  # no __pycache__ in the checkout
spec =importlib.util.spec_from_file_location("gate", SCRIPT)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

# The owner's git config (signing, hooks) stays out of the repos.
ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}
A, B = "a" * 64, "b" * 64

# --- rules -----------------------------------------------------------------

GOMOD = """module example.com/x

go 1.25.0

toolchain go1.25.3

require (
\tgithub.com/a/b v1.2.3
\tgithub.com/c/d v0.1.0 // indirect
)

require github.com/e/f v1.0.0

replace github.com/g/h => ../h
"""
assert gate.same("go.mod", GOMOD, GOMOD.replace("v1.2.3", "v1.3.0").replace("go 1.25.0", "go 1.26.0")
                 .replace("go1.25.3", "go1.26.1").replace("e/f v1.0.0", "e/f v1.0.1"))
assert gate.same("relay/go.mod", GOMOD, GOMOD.replace(")\n", "\tgithub.com/i/j v1.0.0 // indirect\n)\n", 1))
assert not gate.same("go.mod", GOMOD, GOMOD.replace("../h", "../i")), "replace changed"
assert not gate.same("go.mod", GOMOD, GOMOD + "exclude github.com/a/b v1.2.2\n")
# An exclude block entry reads like a requirement line by line.
assert not gate.same("go.mod", GOMOD, GOMOD + "exclude (\n\tgithub.com/a/b v1.2.2\n)\n")
assert not gate.same("go.mod", GOMOD, GOMOD + "godebug default=go1.21\n")
assert not gate.same("go.mod", GOMOD, GOMOD.replace("example.com/x", "example.com/y"))
assert not gate.same("go.mod", None, GOMOD), "added go.mod"

PKG = {"name": "web", "scripts": {"build": "vite build"}, "dependencies": {"a": "1.0.0"},
       "devDependencies": {"b": "^2.0.0"}, "packageManager": "bun@1.3.0"}


def pkg(**kw):
    return json.dumps({**PKG, **kw})


assert gate.same("package.json", pkg(), pkg(dependencies={"a": "1.1.0"}, packageManager="bun@1.4.0"))
assert not gate.same("package.json", pkg(), pkg(dependencies={"a": "1.0.0", "c": "1.0.0"})), "new dependency"
assert not gate.same("package.json", pkg(), pkg(scripts={"build": "vite build --mode x"}))
assert not gate.same("package.json", pkg(), "{not json")

DOCKERFILE = f"""ARG GO_VERSION=1.25.3
FROM --platform=$BUILDPLATFORM golang:1.25-alpine@sha256:{A} AS build
ARG VITE_API=https://a.example
RUN go build -o /app .
FROM gcr.io/distroless/static:nonroot
COPY --from=build /app /app
COPY --from=ghcr.io/x/y:1.0@sha256:{A} /bin/y /bin/y
"""
BUMPED = (DOCKERFILE.replace("1.25.3", "1.26.0").replace("1.25-alpine", "1.26-alpine")
          .replace(A, B).replace("y:1.0", "y:1.1"))
assert gate.same("Dockerfile", DOCKERFILE, BUMPED)
assert gate.same("api/Dockerfile.build-mcp", DOCKERFILE, BUMPED)
assert not gate.same("Dockerfile", DOCKERFILE, DOCKERFILE.replace("a.example", "b.example")), "other ARG"
assert not gate.same("Dockerfile", DOCKERFILE, DOCKERFILE.replace("-o /app", "-tags x -o /app"))
assert not gate.same("Dockerfile", DOCKERFILE, DOCKERFILE.replace("golang:", "evil/golang:")), "image name"
assert gate.image(f"host:5000/a/b:1.2@sha256:{A}") == "host:5000/a/b:T@sha256:D"
assert gate.image("build") == "build"

WORKFLOW = f"""jobs:
  test:
    container:
      image: docker.io/library/python:3.15@sha256:{A}
    steps:
      - uses: actions/checkout@{"1" * 40} # v6
      - run: make test
  go:
    uses: org/shared/.forgejo/workflows/go.yml@main
    with:
      postgres_image: postgres:17.5
"""
assert gate.same(".forgejo/workflows/ci.yml", WORKFLOW, WORKFLOW.replace("3.15", "3.16").replace(A, B)
                 .replace("1" * 40 + " # v6", "2" * 40 + " # v7").replace("17.5", "17.6"))
assert not gate.same(".github/workflows/ci.yml", WORKFLOW, WORKFLOW.replace("make test", "make all"))
assert not gate.same(".github/workflows/ci.yml", WORKFLOW, WORKFLOW.replace("actions/checkout", "evil/checkout"))
assert gate.same("go.sum", None, "x"), "go.sum is judged at file level"

assert gate.ignored("README.md", ["*.md"]) and not gate.ignored("skills/a/SKILL.md", ["*.md"])
assert gate.ignored("README.md", ["**/*.md"]) and gate.ignored("a/b/c.md", ["**/*.md"])
RELAY_IGNORE = "** !relay/** !shared/** **/*.md **/*_test.go shared/e2e/**".split()
assert gate.ignored("github/main.go", RELAY_IGNORE)
assert not gate.ignored("relay/main.go", RELAY_IGNORE)
assert not gate.ignored("shared/testutil/a.go", RELAY_IGNORE)
assert gate.ignored("relay/x_test.go", RELAY_IGNORE) and gate.ignored("shared/e2e/a.go", RELAY_IGNORE)

# --- tags on throwaway repos -----------------------------------------------


class Repo:
    def __init__(self, path):
        self.path = path
        path.mkdir()
        self.git("init", "-q", "-b", "main")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.path, env=ENV, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, files):
        """One commit writing each path's content; None deletes it."""
        for p, content in files.items():
            f = self.path / p
            if content is None:
                f.unlink()
            else:
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(content)
        self.git("add", "-A")
        self.git("commit", "-qm", " ".join(files))

    def tag(self, name, *message, at="HEAD"):
        self.git("tag", "-a", name, "-m", name, *[x for m in message for x in ("-m", m)], at)

    def run(self, *args, prefix="v", deps="go.mod go.sum Dockerfile", ignore="**/*.md docs/**"):
        r = subprocess.run([sys.executable, str(SCRIPT), "--prefix", prefix, "--deps", deps,
                            "--ignore", ignore, *args], cwd=self.path, env=ENV, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        return dict(line.split("=", 1) for line in r.stdout.splitlines()), r.stderr


def check(out, **want):
    got, log = out
    for k, v in want.items():
        assert got.get(k) == v, f"{k}={got.get(k)!r}, want {v!r}\n{log}"


with tempfile.TemporaryDirectory() as tmp:
    r = Repo(Path(tmp) / "server")
    r.commit({"go.mod": GOMOD, "go.sum": "a\n", "Dockerfile": DOCKERFILE, "main.go": "package main\n"})
    check(r.run(), base="", deps_only="false")
    r.tag("v1.0.0")
    # An app-build marker numbered above the release line is not a base.
    r.tag("v9.0.0-b1")
    r.commit({"docs/a.md": "x"})
    check(r.run(), base="v1.0.0", deps_only="false")  # nothing to ship

    r.commit({"go.sum": "b\n", "go.mod": GOMOD.replace("v1.2.3", "v1.3.0"), "README.md": "x"})
    check(r.run(), base="v1.0.0", next="v1.0.1", newest_rc="", rc="v1.0.1-rc.1", deps_only="true")
    r.tag("v1.0.1-rc.1")
    r.commit({"docs/b.md": "x"})
    check(r.run(), base="v1.0.0", newest_rc="v1.0.1-rc.1", rc="", deps_only="true")
    r.commit({"go.sum": "c\n"})
    check(r.run(), rc="v1.0.1-rc.2", deps_only="true")

    # promote: the candidate's commit, with a hold on main.
    r.commit({".release-hold": "x"})
    check(r.run("--at", "v1.0.1-rc.1"), deps_only="true")
    check(r.run("--at", "v1.0.1-rc.1", "--hold-at", "HEAD"), deps_only="false")
    check(r.run(), deps_only="false")
    r.commit({".release-hold": None})
    r.commit({"main.go": "package main\n\n// x\n"})
    check(r.run(), deps_only="false")  # code since v1.0.0

    # rollback of an automatic release, and only of that.
    r.tag("v1.0.1", "promoted-from: v1.0.1-rc.1", at="v1.0.1-rc.1^{commit}")
    check(r.run("--rollback-of", "v1.0.0"), rollback="false")  # not the newest
    check(r.run("--rollback-of", "v1.0.1"), good="v1.0.0", next="v1.0.2", restore="go.mod go.sum", rollback="true")
    r.tag("v1.0.2", "rollback-of: v1.0.1", at="v1.0.0^{commit}")
    check(r.run("--rollback-of", "v1.0.2"), rollback="false")  # a rollback is never rolled back
    # After a rollback a person releases next, even for a dependency bump.
    r.commit({"main.go": "package main\n"})
    check(r.run(), base="v1.0.2", deps_only="false")
    r.git("tag", "v1.0.3")
    check(r.run("--rollback-of", "v1.0.3"), rollback="false")  # cut by hand
    r.commit({"go.sum": "d\n"})
    check(r.run(), base="v1.0.3", rc="v1.0.4-rc.1", deps_only="true")

    # A newer stable tag off this history: fail closed.
    r.git("checkout", "-q", "-b", "side", "HEAD~1")
    r.commit({"main.go": "package side\n"})
    r.tag("v1.1.0")
    r.git("checkout", "-q", "main")
    check(r.run(), base="v1.1.0", deps_only="false")

    # The relay leg of a monorepo: its own prefix, every other module ignored,
    # workflow pins allowed.
    m = Repo(Path(tmp) / "mono")
    m.commit({"relay/go.mod": GOMOD, "relay/go.sum": "a\n", "github/main.go": "x",
              ".github/workflows/ci.yml": WORKFLOW, "relay/main.go": "x", "shared/a.go": "x"})
    m.tag("relay/v0.4.0")
    m.tag("github/v2.0.0")
    m.commit({"relay/go.sum": "b\n", "github/main.go": "y", "relay/README.md": "y",
              ".github/workflows/ci.yml": WORKFLOW.replace("17.5", "17.6")})
    relay = dict(prefix="relay/v", deps="relay/go.mod relay/go.sum relay/Dockerfile shared/go.mod shared/go.sum",
                 ignore=" ".join(RELAY_IGNORE))
    check(m.run(**relay), base="relay/v0.4.0", rc="relay/v0.4.1-rc.1", deps_only="true")
    # git quotes this path; quoted paths are never judged.
    m.commit({"relay/caf\u00e9.md": "x"})
    check(m.run(**relay), deps_only="false")
    check(m.run("--at", "HEAD~1", **relay), deps_only="true")
    m.commit({"relay/caf\u00e9.md": None})
    check(m.run(**relay), deps_only="true")
    m.commit({"shared/a.go": "y"})
    check(m.run(**relay), deps_only="false")

print("deps-only-gate_test: ok")
