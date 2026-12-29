"""Check a protected release, the current candidate and rollback with synthetic ASGI requests."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


async def exercise(step, directory, release, permissions, settings):
    sys.path[:0] = [str(release), str(ROOT / "local/fh-web-deps"), str(ROOT / "tests")]
    import test_fh_web as gate
    from fh_web.hub import Hub, OPTIONAL
    import storage
    assert Path(storage.__file__).resolve().parent == release
    assert set(permissions) == OPTIONAL.keys() | {"write"}
    path = directory / "personal.sqlite"
    if step == "prepare":
        key, pepper = gate.Fernet.generate_key(), gate.Fernet.generate_key()
        with patch.object(gate.Fernet, "generate_key", side_effect=[key, pepper]):
            fixture = gate.Fixture(directory, 4)
        fixture.path.rename(path)
        return {"key": key.decode(), "pepper": pepper.decode(), "code": fixture.credentials()["code"]}
    owner = gate.Owner(directory / "access.sqlite", settings["key"], settings["pepper"],
                       clock=lambda: 1800000030)
    portal = gate.Portal(owner, path, hub=Hub(path, permissions))
    async with gate.httpx.AsyncClient(base_url=gate.ORIGIN, headers=gate.HEADERS,
            transport=gate.httpx.ASGITransport(app=portal)) as client:
        test = gate.Web()
        test.client = client
        assert (await client.post("/hub", json={})).status_code == 401
        if step == "old":
            headers = await test.unlock(data=dict(gate.CREDENTIALS, code=settings.pop("code")))
            settings["cookie"] = client.cookies[gate.COOKIE]
        else:
            client.cookies.set(gate.COOKIE, settings["cookie"], domain=gate.HOST, path="/")
            stale = await client.post("/access/check", headers=settings["headers"], json={})
            assert stale.status_code == 401
            _, mode = await test.begin(client)
            assert mode == "pin"
            headers = await test.unlock(data={"pin": gate.PIN})
            assert client.cookies[gate.COOKIE] == settings["cookie"]
        settings["headers"] = headers
        state = (await client.post("/hub", headers=headers, json={"action": "state", "body": {}})).json()
        assert state["config"]["permissions"] == sorted(permissions)
        family = next(iter(state["collection"]))
        assert state["collection"][family]["status"] == ("owned" if step in ("old", "upgrade") else "want")
        if step == "upgrade":
            params = {"action": "collection", "body": {"key": family, "status": "want"}}
            response = await client.post("/hub", headers=headers, json=params)
            result = await client.post("/hub", headers=headers,
                    json=dict(params, challenge=response.json()["challenge"], pin=gate.PIN))
            assert result.status_code == 200
        with storage.db(path, read_only=True) as db:
            assert db.execute("SELECT status FROM collection_items").fetchone()[0] == (
                "owned" if step == "old" else "want")
            assert not storage.rows(db, "jobs")
        with owner.tx(False) as db:
            assert db.execute("SELECT count(*) FROM devices").fetchone()[0] == 1
            assert db.execute("SELECT count(*) FROM codes").fetchone()[0] == 8
            assert db.execute("SELECT last_counter FROM owner").fetchone()[0] == 1800000000 // 30 + 1
    portal.hub.close()
    return settings


def main():
    if not __debug__:
        raise SystemExit("Assertions are required")
    if sys.argv[1:2] == ["--step"]:
        _, _, step, tmp, release, profile = sys.argv
        with patch.dict(os.environ, FIGURES_HUB_HOME=tmp, TIRAZH_DATA=tmp, FH_WEB_PRIVATE=tmp,
                        TIRAZH_CODEX="0", FIGURES_HUB_ALERTS="0", LOCALAPPDATA=tmp):
            result = asyncio.run(exercise(step, Path(tmp), Path(release), profile.split(), json.load(sys.stdin)))
            sys.stdout.write(json.dumps(result))
        return
    sys.path.insert(0, str(ROOT))
    import web_release as package
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, type=str.lower)
    parser.add_argument("--candidate", required=True, type=str.lower)
    args = parser.parse_args()
    package.verify(ROOT, package.RELEASES, args.base)
    old = package.target(package.RELEASES, args.base)
    with tempfile.TemporaryDirectory() as tmp:
        package.stage(ROOT, Path(tmp), package.source(ROOT), args.candidate)
        new = package.target(Path(tmp), args.candidate)
        data = "{}"
        for step in ("prepare", "old", "upgrade", "restart", "rollback"):
            folder = old if step in ("prepare", "old", "rollback") else new
            run = subprocess.run([sys.executable, "-I", "-B", __file__, "--step", step, tmp,
                                  str(folder), package.PROFILE], input=data, cwd=folder,
                    capture_output=True, text=True, timeout=45,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if run.returncode:
                raise RuntimeError(step + " failed: " + run.stderr)
            data = run.stdout
            print(step, "OK")


if __name__ == "__main__":
    main()
