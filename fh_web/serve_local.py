"""Explicit Windows listener entry point for a staged Figures Hub release."""

import os
from pathlib import Path
import sys


def main():
    if not sys.flags.isolated or not sys.dont_write_bytecode or len(sys.argv) not in (2, 3):
        raise SystemExit("Expected pythonw.exe -I -B fh_web/serve_local.py <absolute mvp path>")
    mvp = Path(sys.argv[1])
    profile = Path(os.environ["LOCALAPPDATA"])
    if not mvp.is_absolute() or not profile.is_absolute():
        raise SystemExit("Absolute paths required")
    mvp = mvp.resolve(strict=True)
    version = Path(__file__).resolve().parents[1]
    deps = mvp / "local" / "fh-web-deps"
    if not deps.is_dir() or not (mvp / "data").is_dir():
        raise SystemExit("Missing dependencies or data directory")
    sys.path[:0] = [str(version), str(deps)]
    os.environ["FH_WEB_PRIVATE"] = str(profile / "FiguresHub" / "web-access")
    os.environ["TIRAZH_DATA"] = str(mvp / "data")
    if len(sys.argv) == 3:
        if os.environ.get("FH_WEB_PERMISSIONS"):
            raise SystemExit("Ambiguous permission profile")
        os.environ["FH_WEB_PERMISSIONS"] = sys.argv[2]
    sys.argv[1:] = ["serve"]
    from fh_web.cli import main as serve
    serve()


if __name__ == "__main__":
    main()
