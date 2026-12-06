"""Validate the working manifests or compare two committed Git trees."""

import argparse
import http.client
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile
import zlib

from packages import check_online, check_stream
from schema import Invalid, MAX_INDEX, field_error, field_location, index_bytes, manifest, public_url

ROOT = Path(__file__).resolve().parents[1]
RECORD_PATH = re.compile(r"manifests/([a-z0-9][a-z0-9_-]{1,63})\.json")
MAINTENANCE = re.compile(r"(?:README\.md|\.gitignore|\.gitattributes|\.github/pull_request_template\.md"
                         r"|\.github/workflows/[a-z0-9_-]+\.yml|(?:scripts|tests)/[a-z0-9_]+\.py)")
MAX_INPUT = 2 * MAX_INDEX


def git(root, *args):
    p = subprocess.run(["git", "-C", str(root), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode:
        raise Invalid(f"git {args[0]}: {p.stderr.decode('utf-8', 'replace').strip()}")
    return p.stdout


def commit_id(root, ref):
    return git(root, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()


def sources(root, commit=None):
    total = 0
    if commit:
        rows = git(root, "ls-tree", "-r", "-l", "-z", commit, "--", "manifests").split(b"\0")
        for row in filter(None, rows):
            meta, path = row.split(b"\t", 1)
            mode, objtype, oid, size = meta.split()
            name = path.decode()
            if mode != b"100644" or objtype != b"blob" or not RECORD_PATH.fullmatch(name):
                raise Invalid(f"{name!r}: expected a regular manifests/<id>.json blob")
            total += int(size)
            if int(size) > MAX_INDEX or total > MAX_INPUT:
                raise Invalid(f"{name}: manifest input exceeds limit")
            yield name, git(root, "cat-file", "blob", oid.decode())
    else:
        folder = root / "manifests"
        if folder.is_symlink() or folder.is_junction() or not folder.is_dir():
            raise Invalid("manifests: expected directory")
        for p in sorted(folder.iterdir()):
            name = "manifests/" + p.name
            if not RECORD_PATH.fullmatch(name) or p.is_symlink() or not p.is_file():
                raise Invalid(f"{name!r}: expected a regular manifests/<id>.json file")
            size = p.stat().st_size
            total += size
            if size > MAX_INDEX or total > MAX_INPUT:
                raise Invalid(f"{name}: manifest input exceeds limit")
            yield name, p.read_bytes()


def catalog(root, commit=None):
    records = {}
    for name, data in sources(root, commit):
        rec = manifest(data, name, name.split("/")[1])
        records[rec["id"]] = rec
    index_bytes(records.values())
    return records


def github_publisher(url):
    p = public_url(url)
    if p.hostname == "github.com":
        match = re.fullmatch(r"/([A-Za-z0-9_-]+)/([A-Za-z0-9_.-]+)/releases/download/[^/]+/[^/]+", p.path)
        if not match or any(s in (".", "..") for s in p.path.split("/")) or "%" in p.path:
            return None
        return (p.hostname, *(s.lower() for s in match.groups()))
    return None


def same_publisher(old, new):
    a, b = old["download_url"], new["download_url"]
    if public_url(a).hostname == "github.com":
        repo = github_publisher(a)
        return repo is not None and github_publisher(b) == repo
    # On shared CDNs the same host can serve unrelated publishers. Preserve the
    # complete location, including tenant path and query, except the release number.
    return (public_url(a).netloc == public_url(b).netloc and old["version"] in a
            and a.replace(old["version"], new["version"]) == b)


def pr_policy(root, base, head, maintainer):
    changed = git(root, "diff", "--no-renames", "--name-only", "-z", base, head).split(b"\0")
    paths = [s.decode() for s in changed if s]
    ids = set()
    for name in paths:
        if name.casefold() == "dist/index.json":
            raise Invalid(f"{name}: only the main publication workflow may change the index")
        m = RECORD_PATH.fullmatch(name)
        if m:
            ids.add(m[1])
        elif not (maintainer and MAINTENANCE.fullmatch(name)):
            raise Invalid(f"{name!r}: PR path not allowed")
    if ids and len(paths) != len(ids):
        raise Invalid("submit registry maintenance separately from manifests")
    before = catalog(root, base)
    after = catalog(root, head)
    for pid in sorted(ids):
        old, new = before.get(pid), after.get(pid)
        name = f"manifests/{pid}.json"
        if new is None:
            raise Invalid(f"{name}: deleting a published plugin or its history is forbidden")
        source = git(root, "show", f"{head}:{name}").decode("utf-8")
        def fail(path, message):
            field_error(source, name, path, message)
        if not maintainer and (new["trust_tier"] != "community" or (old and old["trust_tier"] != "community")):
            fail(("trust_tier",), "protected tier or entry requires registry maintainer")
        if not old:
            continue
        if new["runtime"] != old["runtime"]:
            fail(("runtime",), "would reinterpret published versions")
        if not maintainer:
            for k in ("homepage", "author"):
                if new[k] != old[k]:
                    fail((k,), "publisher change requires registry maintainer")
        positions = {v["version"]: i for i, v in enumerate(new["versions"])}
        history = {v["version"]: v for v in old["versions"]}
        for v, record in history.items():
            if v not in positions:
                fail(("versions",), f"published version {v} removed")
            i = positions[v]
            for k, value in record.items():
                if new["versions"][i][k] != value:
                    fail(("versions", i, k), f"published version {v} is immutable")
        if not maintainer:
            for v, i in positions.items():
                if v not in history and not any(same_publisher(h, new["versions"][i]) for h in history.values()):
                    fail(("versions", i, "download_url"), "new publishing location requires registry maintainer")
    return after, ids


def run(args):
    root = args.root.resolve()
    if bool(args.base) != bool(args.head) or (args.maintainer and not args.base):
        raise Invalid("--base and --head must be used together; --maintainer requires a Git comparison")
    if args.base:
        base, head = (commit_id(root, x) for x in (args.base, args.head))
        records, selected = pr_policy(root, base, head, args.maintainer)
    else:
        records = catalog(root)
        selected = records.keys()
    print(f"Static checks passed: {len(records)} plugins; index {len(index_bytes(records.values()))} bytes.")
    if not (args.online or args.packages):
        print("Static only: no ZIP bytes checked.")
        return
    errors = []
    checked = 0
    for pid in sorted(selected):
        item = records[pid]
        name = f"manifests/{pid}.json"
        source = (git(root, "show", f"{head}:{name}").decode("utf-8") if args.base else
                  (root / name).read_text(encoding="utf-8"))
        for i, v in enumerate(item["versions"]):
            label = f"{name} versions[{i}] ({v['version']})"
            try:
                if args.online:
                    check_online(item, v)
                else:
                    path = args.packages / f"{pid}-v{v['version']}.zip"
                    size = path.stat().st_size
                    if size != v["size"]:
                        raise Invalid(f"size: expected {v['size']}, local ZIP has {size} bytes")
                    with path.open("rb") as src, tempfile.TemporaryFile() as out:
                        check_stream(src, out, item, v)
                print(f"OK {label}: {v['size']} bytes, SHA-256 {v['sha256']}, plugin.json matched")
                checked += 1
            except (ValueError, OSError, zipfile.BadZipFile, http.client.HTTPException, EOFError, zlib.error) as exc:
                key = str(exc).partition(":")[0]
                path = ("versions", i, key) if key in v else ("versions", i)
                errors.append(f"{field_location(source, name, path)} ({v['version']}): {exc}")
    if errors:
        raise Invalid("\n".join(errors))
    print(f"Verified {checked} {'remote' if args.online else 'local'} ZIP(s).")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=ROOT)
    p.add_argument("--base", help="trusted base commit")
    p.add_argument("--head", help="candidate merge commit")
    p.add_argument("--maintainer", action="store_true", help="CI supplies this from trusted PR metadata only")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--online", action="store_true", help="fetch actual public HTTPS assets")
    group.add_argument("--packages", type=Path, metavar="DIR", help="read each <id>-v<version>.zip from DIR")
    try:
        run(p.parse_args())
    except (ValueError, OSError) as exc:
        for line in str(exc).splitlines():
            print(f"ERROR: {line}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
