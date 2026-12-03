#!/usr/bin/env python3
"""May this commit ship as a dependency-only release?

The auto-tag reusables of both forges fetch this file from master and run it
in a full clone with tags (modes rc, deps, promote and rollback):

  deps-only-gate.py --prefix v --deps "go.mod go.sum Dockerfile" \\
      --ignore "**/*.md docs/**" [--at REV] [--hold-at REV ...]

Prints its reasons on stderr and these lines on stdout:

  base=       newest stable tag (<prefix>X.Y.Z), empty when there is none
  next=       the patch after it
  newest_rc=  newest existing <next>-rc.N
  rc=         the release candidate to cut at REV: empty when nothing shipped
              changed since newest_rc
  deps_only=  true when REV may ship as <next> without a person

deps_only is true only when all of these hold, and fails closed otherwise:
- base exists, is an ancestor of REV and is not an automatic rollback
  (annotated `rollback-of:`): after a rollback, a person releases next;
- no `.release-hold` at REV or at any --hold-at;
- every path changed between base and REV (git diff --no-renames) is a
  dependency input (--deps, exact paths) that passes its rule below, a
  workflow file whose only change is pins, or a path that never ships
  (--ignore); at least one dependency input changed.

Rules for a dependency input, by file name:
- go.mod: only require entries, `go` and `toolchain` lines change;
- package.json: only the versions in dependencies, devDependencies,
  optionalDependencies, peerDependencies and overrides (same names), and the
  packageManager value;
- Dockerfile*: only image digests, the tag of FROM and COPY --from= images
  and the value of `ARG *_VERSION=`;
- anything else (go.sum, bun.lock): any change.
A workflow file (.github/workflows/*, .forgejo/workflows/*) may change only
@sha256 digests, the ref of `uses:` (and its trailing comment) and the tag of
an `image:` or `<name>_image:` value. These checks come before --ignore.

--ignore globs match the whole path: `*` and `?` stay inside one directory,
`**` crosses directories and `**/` also matches the top level. A glob starting
with `!` takes a path back out; the last glob that matches decides.

  deps-only-gate.py --prefix v --deps "..." --rollback-of vX.Y.Z

checks that vX.Y.Z may be rolled back automatically (the newest stable tag,
annotated `promoted-from:` or `auto-release: deps-only`) and prints good= (the
stable tag before it), next= (the tag the rollback is released as), restore=
(the dependency inputs that changed from good to it) and rollback=true|false.

Exits non-zero only when it cannot answer (bad arguments, a git failure); the
caller then fails and tags nothing.
"""

import argparse
import json
import re
import subprocess
import sys

HOLD = ".release-hold"
WORKFLOW = re.compile(r"\.(github|forgejo)/workflows/[^/]+\Z")
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}")
# The tag of an image reference; a registry port is never taken for one.
IMAGE_TAG = re.compile(r"\A([^@\s]*?[^/@\s]):[\w][\w.-]*(?=@|\Z)")
DEP_SECTIONS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies", "overrides")
AUTOMATIC = ("promoted-from:", "auto-release: deps-only")


def note(msg):
    print(msg, file=sys.stderr)


def git(*args, ok=(0,)):
    r = subprocess.run(["git", *args], capture_output=True, text=True)
    if r.returncode not in ok:
        sys.exit(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r


def show(rev, path):
    """The file at rev, or None when it does not exist there."""
    if git("cat-file", "-e", f"{rev}:{path}", ok=(0, 128)).returncode:
        return None
    return git("show", f"{rev}:{path}").stdout


def is_ancestor(a, b):
    return git("merge-base", "--is-ancestor", a, b, ok=(0, 1)).returncode == 0


def annotation(tag):
    return git("for-each-ref", "--format=%(contents)", f"refs/tags/{tag}").stdout.splitlines()


def changed(a, b):
    return [f for f in git("diff", "--no-renames", "--name-only", a, b).stdout.splitlines() if f]


def stable_tags(prefix):
    pat = re.compile(re.escape(prefix) + r"(\d+)\.(\d+)\.(\d+)\Z")
    tags = []
    for t in git("tag", "--list", f"{prefix}*").stdout.split():
        m = pat.match(t)
        if m:
            tags.append((tuple(int(x) for x in m.groups()), t))
    return [t for _, t in sorted(tags)]


def bump(prefix, tag):
    x, y, z = tag[len(prefix):].split(".")
    return f"{prefix}{x}.{y}.{int(z) + 1}"


def newest_rc(next_tag):
    pat = re.compile(re.escape(next_tag) + r"-rc\.(\d+)\Z")
    ns = [int(m.group(1)) for t in git("tag", "--list", f"{next_tag}-rc.*").stdout.split() if (m := pat.match(t))]
    return (f"{next_tag}-rc.{max(ns)}", max(ns)) if ns else ("", 0)


def glob_re(glob):
    out, i = "", 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif glob.startswith("**", i):
            out, i = out + ".*", i + 2
        elif glob[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif glob[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(glob[i]), i + 1
    return re.compile(out + r"\Z")


def ignored(path, globs):
    hit = False
    for g in globs:
        neg = g.startswith("!")
        if glob_re(g[1:] if neg else g).match(path):
            hit = not neg
    return hit


def image(ref):
    return IMAGE_TAG.sub(r"\1:T", DIGEST.sub("@sha256:D", ref))


def gomod_rest(text):
    """go.mod without its require entries, go and toolchain lines."""
    kept, block = [], None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if block:
            if line == ")":
                block = None
            elif block != "require":
                kept.append(f"{block} {line}")
            continue
        m = re.match(r"(\w+)\s*\(\Z", line)
        if m:
            block = m.group(1)
        elif line.split()[0] not in ("require", "go", "toolchain"):
            kept.append(line)
    return kept


def package_rest(text):
    """package.json without dependency versions and the packageManager value."""
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None
    for s in DEP_SECTIONS:
        sec = doc.pop(s, {})
        if not isinstance(sec, dict):
            return None
        doc["names " + s] = sorted(sec)
    if "packageManager" in doc:
        doc["packageManager"] = ""
    return doc


def dockerfile_rest(text):
    out = []
    for line in text.splitlines():
        m = re.match(r"(\s*FROM\s+(?:--platform=\S+\s+)?)(\S+)(.*)\Z", line, re.I)
        if m:
            line = m.group(1) + image(m.group(2)) + m.group(3)
        line = re.sub(r"(--from=)(\S+)", lambda m: m.group(1) + image(m.group(2)), line)
        line = DIGEST.sub("@sha256:D", line)
        out.append(re.sub(r"\A(\s*ARG\s+[A-Z0-9_]*_VERSION=)\S*", r"\1V", line, flags=re.I))
    return out


def workflow_rest(text):
    out = []
    for line in text.splitlines():
        line = DIGEST.sub("@sha256:D", line)
        line = re.sub(r"\A(\s*(?:-\s+)?uses:\s*[^\s@#]+)@\S+(\s+#.*)?\Z", r"\1@R", line)
        m = re.match(r"(\s*(?:-\s+)?[\w-]*image:\s*[\"']?)(\S+?)([\"']?\s*(?:#.*)?)\Z", line)
        if m:
            line = m.group(1) + image(m.group(2)) + m.group(3)
        out.append(line)
    return out


def same(path, old, new):
    """True when old -> new is a change the path's rule allows."""
    name = path.rsplit("/", 1)[-1]
    if WORKFLOW.match(path):
        rest = workflow_rest
    elif name == "go.mod":
        rest = gomod_rest
    elif name == "package.json":
        rest = package_rest
    elif name.startswith("Dockerfile"):
        rest = dockerfile_rest
    else:
        return True
    if old is None or new is None:
        return False
    a, b = rest(old), rest(new)
    return a is not None and a == b


def gate(a):
    deps, globs = set(a.deps.split()), a.ignore.split()
    stable = stable_tags(a.prefix)
    base = stable[-1] if stable else ""
    nxt = bump(a.prefix, base) if base else ""
    rc_newest, n = newest_rc(nxt) if nxt else ("", 0)
    print(f"base={base}\nnext={nxt}\nnewest_rc={rc_newest}")

    ok = True
    if not base:
        note(f"no {a.prefix}X.Y.Z tag; a person cuts the first release")
        ok = False
    elif not is_ancestor(base, a.at):
        note(f"{base} is not an ancestor of {a.at}")
        ok = False
    elif any(line.startswith("rollback-of:") for line in annotation(base)):
        note(f"{base} is an automatic rollback; a person cuts the next release")
        ok = False
    for rev in [a.at, *a.hold_at]:
        if show(rev, HOLD) is not None:
            note(f"{HOLD} at {rev}: releases are on hold")
            ok = False
    if not ok:
        print("rc=\ndeps_only=false")
        return

    paths, ndeps = changed(base, a.at), 0
    for p in paths:
        if p.startswith('"'):
            note(f"unusual path, not judged: {p}")
            ok = False
        elif p in deps or WORKFLOW.match(p):
            if not same(p, show(base, p), show(a.at, p)):
                note(f"changes more than versions: {p}")
                ok = False
            elif p in deps:
                note(f"dependency input: {p}")
                ndeps += 1
            else:
                note(f"pins only:        {p}")
        elif ignored(p, globs):
            note(f"never shipped:    {p}")
        else:
            note(f"other change since {base}: {p}")
            ok = False
    if ok and not ndeps:
        note(f"no dependency input changed since {base}; nothing to ship")
        ok = False

    rc = f"{nxt}-rc.{n + 1}" if ok else ""
    # A candidate already on trial covers a later commit that ships nothing new
    # (docs, tests, CI pins), so such a commit does not restart the trial.
    if rc and rc_newest and is_ancestor(rc_newest, a.at) and not deps.intersection(changed(rc_newest, a.at)):
        note(f"no dependency input changed since {rc_newest}; no new candidate")
        rc = ""
    print(f"rc={rc}\ndeps_only={'true' if ok else 'false'}")


def rollback(a):
    deps, bad = set(a.deps.split()), a.rollback_of
    stable = stable_tags(a.prefix)
    ok = True
    if not stable or stable[-1] != bad:
        note(f"{bad} is not the newest stable {a.prefix}X.Y.Z tag")
        ok = False
    elif not any(line.startswith(AUTOMATIC) for line in annotation(bad)):
        note(f"{bad} was not released automatically")
        ok = False
    elif len(stable) < 2:
        note(f"no release before {bad}")
        ok = False
    if not ok:
        print("rollback=false")
        return
    good = stable[-2]
    restore = sorted(deps.intersection(changed(good, bad)))
    note(f"{bad} goes back to the content of {good}; restoring {' '.join(restore) or 'nothing'}")
    print(f"good={good}\nnext={bump(a.prefix, bad)}\nrestore={' '.join(restore)}\nrollback=true")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--prefix", required=True, help="tag prefix including the v: v, relay/v")
    p.add_argument("--deps", required=True, help="dependency inputs, space-separated paths")
    p.add_argument("--ignore", default="", help="paths that never ship, space-separated globs")
    p.add_argument("--at", default="HEAD", help="the commit to judge")
    p.add_argument("--hold-at", action="append", default=[], help="another revision whose .release-hold counts")
    p.add_argument("--rollback-of", help="check a rollback of this tag instead")
    a = p.parse_args()
    if not re.fullmatch(r"([a-z0-9][a-z0-9-]*/)?v", a.prefix):
        p.error(f"--prefix {a.prefix!r}: lowercase letters, digits and dashes ending in a slash, then v")
    if not a.deps.split():
        p.error("--deps is empty")
    if a.rollback_of:
        rollback(a)
    else:
        a.at = git("rev-parse", "--verify", f"{a.at}^{{commit}}").stdout.strip()
        gate(a)


if __name__ == "__main__":
    main()
