"""Prepare and verify immutable Figures Hub web packages. Never start a service."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import tempfile

ROOT = Path(__file__).resolve().parent
RELEASES = ROOT.parents[1] / "fh-webui-03" / "releases"
MANIFEST = "manifest.sha256"
ROUTE = "Caddyfile.figures"
PROFILE = "write settings jobs monitoring history categories vk-import"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def local(path):
    if path.is_symlink() or path.is_junction():
        raise ValueError(f"Link in package path: {path}")
    return path


def read(base, name):
    path = local(base)
    for part in name.split("/"):
        path = local(path / part)
    if not path.is_file():
        raise ValueError(f"Required file missing: {name}")
    return path.read_bytes()


def fragment(files):
    template = files.get("docs/fh-web.Caddyfile", b"")
    if b"figures.example.invalid" not in template:
        raise ValueError("Missing Figures Hub site binding in proxy template")
    return template.replace(b"figures.example.invalid", b"anime-figures.toinex.com")


def source(root):
    names = read(root, "docs/fh-release-files.txt").decode("ascii").splitlines()
    if names != sorted(set(names)) or not {"fh_web/serve_local.py", "static/index.html",
            "fh_web/web/access.js", "fh_web/web/hub.js", "docs/fh-web.Caddyfile"} <= set(names):
        raise ValueError("Invalid package inventory")
    files = {}
    for name in names:
        if not re.fullmatch(r"(?:\w+\.py|requirements\.txt|docs/fh-web\.(?:md|Caddyfile)|"
                            r"fh_web/\w+\.py|(?:static|fh_web/web)/[\w-]+\.(?:css|js|html|png|webmanifest))", name):
            raise ValueError(f"Invalid package entry: {name}")
        files[name] = read(root, name)
    files[ROUTE] = fragment(files)
    for sub in ("static", "fh_web", "fh_web/web"):
        for path in (root / sub).iterdir():
            if path.name == "__pycache__":
                continue
            if local(path).is_file() and path.relative_to(root).as_posix() not in files:
                raise ValueError(f"Review new web file before release: {path.name}")
    return files


def manifest(files):
    return "".join(f"{digest(files[name])}  {name}\n" for name in sorted(files)).encode("ascii")


def target(releases, sha):
    if not re.fullmatch("[a-f0-9]{64}", sha):
        raise ValueError("Expected full manifest SHA-256")
    return local(local(releases) / sha[:16])


def verify(root, releases, sha, *, check_source=False):
    directory = target(releases, sha)
    data = read(directory, MANIFEST)
    if digest(data) != sha:
        raise ValueError("Manifest mismatch")
    files = {}
    for folder, dirs, names in directory.walk():
        for name in dirs:
            local(folder / name)
        for name in names:
            key = (folder / name).relative_to(directory).as_posix()
            if key != MANIFEST:
                if not re.fullmatch(r"[A-Za-z0-9_./-]+", key):
                    raise ValueError("Invalid released file name")
                files[key] = read(directory, key)
    if manifest(files) != data:
        raise ValueError("Unexpected, missing or changed release files")
    if files.get(ROUTE) != fragment(files):
        raise ValueError("Proxy fragment differs from the packaged site template")
    if check_source:
        changes = changed_files(files, source(root))
        if changes:
            raise ValueError("Source mismatch: " + ", ".join(changes))
    return files


def changed_files(previous, files):
    return sorted(key for key in files.keys() | previous.keys() if files.get(key) != previous.get(key))


def stage(root, releases, files, expected):
    directory = target(releases, expected)
    data = manifest(files)
    if digest(data) != expected:
        raise ValueError("Source differs from reviewed SHA-256")
    if not directory.exists():
        with tempfile.TemporaryDirectory(dir=releases) as tmp:
            package = Path(tmp) / directory.name
            package.mkdir()
            for name, content in {**files, MANIFEST: data}.items():
                path = package / name
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as out:
                    out.write(content)
            verify(root, Path(tmp), expected)
            package.rename(directory)
    verify(root, releases, expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--base", type=str.lower, help="Verified current release for comparison")
    group.add_argument("--verify", type=str.lower, help="Verify an existing release, including rollback")
    parser.add_argument("--stage", type=str.lower, help="Only stage this reviewed candidate SHA-256")
    parser.add_argument("--check-source", action="store_true", help="Require exact current source match")
    args = parser.parse_args()
    if (args.stage and not args.base) or (args.check_source and not args.verify):
        parser.error("--stage requires --base and --check-source requires --verify")
    previous = verify(ROOT, RELEASES, args.base or args.verify, check_source=args.check_source)
    files = source(ROOT) if args.base else previous
    changes = changed_files(previous, files)
    sha = digest(manifest(files))
    if args.stage:
        stage(ROOT, RELEASES, files, args.stage)
    script = b"(() => {\n" + files["fh_web/web/access.js"] + files["fh_web/web/hub.js"] + b"\n})();"
    print(json.dumps(dict(sha256=sha, files=len(files), changed=changes,
                          verified=bool(args.verify or args.stage), permissionProfile=PROFILE,
                          fragmentSHA256=digest(files[ROUTE]), accessJsSHA256=digest(script))))


if __name__ == "__main__":
    main()
