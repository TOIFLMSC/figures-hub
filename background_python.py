"""Background Python commands in the caller's own environment."""

import os
from pathlib import Path
import subprocess
import sys


def run_python(args, *, env=None):
    executable = Path(args[0])
    if os.name == "nt" and executable.name.lower() == "python.exe":
        executable = executable.with_name("pythonw.exe")
    subprocess.run(
        [str(executable), *args[1:]],
        check=True,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=None if sys.stdout is not None else subprocess.DEVNULL,
        stderr=None if sys.stderr is not None else subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
