"""Run one configured test command in a disposable, credential-free Kubernetes Job."""
import base64
import json
import os
import resource
import subprocess
import sys
import tempfile
from pathlib import Path


def main():
    root = Path("/work/src")
    if sys.argv[1] == "prepare":
        request = json.loads(base64.b64decode("".join(sys.argv[2:]), validate=True))
        for name, text in request["files"].items():
            if Path(name).is_absolute() or ".." in Path(name).parts:
                raise ValueError("Invalid file path")
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        Path("/work/test.json").write_text(json.dumps({"command": request["command"], "input": request["input"]},
                                                      sort_keys=True))
        return 0
    request = json.loads(Path("/work/test.json").read_text())
    limit = 256 * 1024
    with tempfile.TemporaryFile() as output:
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit + 1, limit + 1))
        result = subprocess.run(request["command"], cwd=root, input=json.dumps(request["input"], sort_keys=True).encode(),
                                stdout=output, stderr=subprocess.DEVNULL,
                                env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp",
                                     "PYTHONDONTWRITEBYTECODE": "1"}, timeout=30)
        if result.returncode or os.fstat(output.fileno()).st_size > limit:
            return 1
        output.seek(0)
        data = output.read(limit + 1)
        print(f"SAARANG:{len(data)}:{base64.b64encode(data).decode()}:END")
        return 0


if __name__ == "__main__":
    sys.exit(main())
