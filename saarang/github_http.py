"""Single bounded GitHub API exchange. Credentials arrive only on stdin."""
import json
import os
import sys
import threading
import urllib.request
if __package__:
    from . import runtime
else:
    # The isolated helper runs with -I and has no package search path.
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import runtime
    sys.path.pop(0)



class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError("GitHub redirect rejected")


def exchange(token, path, body):
    request = urllib.request.Request("https://api.github.com/" + path,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Accept": "application/vnd.github+json",
                                              "Authorization": "Bearer " + token,
                                              "Content-Type": "application/json"})
    with urllib.request.build_opener(NoRedirect).open(request, timeout=5) as response:
        if response.status not in (200, 201) or response.headers.get("Content-Range") or response.headers.get("Link"):
            raise ValueError("Incomplete GitHub response")
        data = response.read(4 * 1024 * 1024 + 1)
    if len(data) > 4 * 1024 * 1024 or token.encode() in data:
        raise ValueError("Rejected GitHub response")
    return data


def watch_host(descriptor):
    os.read(descriptor, 1)
    os._exit(1)


if __name__ == "__main__":
    threading.Thread(target=watch_host, args=(runtime.pipe_fd(sys.argv[1]),), daemon=True).start()
    try:
        sys.stdout.buffer.write(exchange(*json.load(sys.stdin)))
    except (OSError, ValueError):
        raise SystemExit(1)
