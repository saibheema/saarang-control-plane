"""In-memory GitHub transport shared by delivery and lifecycle tests."""
import hashlib


class GitHub:
    def __init__(self, repo):
        self.repo = repo
        self.base = "a"*40
        self.head = "b"*40
        self.ref = None
        self.pull = None
        self.writes = []
        self.comments = []
        self.reviews = []
        self.lost = False
        self.change = "def value(): return 1\n"

    def __call__(self, path, body=None):
        if body:
            self.writes.append(path)
        if path == "user":
            return {"login": "owner"}
        if path == "repos/" + self.repo:
            return {"full_name": self.repo, "permissions": {"push": True}, "archived": False,
                    "default_branch": "main"}
        if path.endswith("/commits/main"):
            return {"sha": self.base, "commit": {"tree": {"sha": "c"*40}}}
        if "/git/commits/" in path:
            sha = path.split("/")[-1]
            return {"sha": sha, "parents": [] if sha == self.base else [{"sha": self.base}],
                    "tree": {"sha": "c"*40 if sha == self.base else "d"*40}}
        if "/git/trees/" in path:
            sha = path.split("/")[-1].split("?")[0]
            data = ("def value(): return 0\n" if sha == "c"*40 else self.change).encode()
            blob = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
            return {"sha": sha, "truncated": False,
                    "tree": [{"path": "app.py", "type": "blob", "mode": "100644", "sha": blob}]}
        if path.endswith("/git/trees"):
            return {"sha": "d"*40}
        if path.endswith("/git/commits"):
            return {"sha": self.head}
        if path.endswith("/git/refs"):
            self.ref = {"ref": body["ref"], "object": {"type": "commit", "sha": body["sha"]}}
            return self.ref
        if "/git/matching-refs/" in path:
            return [self.ref] if self.ref else []
        if "/pulls?" in path:
            return [self.pull] if self.pull else []
        if path.endswith("/pulls"):
            self.pull = {"number": 9, "html_url": f"https://github.com/{self.repo}/pull/9",
                         "user": {"login": "owner"}, "draft": body["draft"], "state": "open",
                         "head": {"sha": self.head, "ref": body["head"], "repo": {"full_name": self.repo}},
                         "base": {"sha": self.base, "ref": body["base"], "repo": {"full_name": self.repo}}}
            if self.lost:
                raise TimeoutError("Lost response")
            return self.pull
        if path.endswith("/pulls/9"):
            return self.pull
        if "/issues/9/comments?" in path:
            return self.comments
        if "/pulls/9/comments?" in path:
            return []
        if "/pulls/9/reviews?" in path:
            return self.reviews
        if path.endswith("/permission"):
            return {"permission": "read" if "stranger" in path else "write"}
        raise AssertionError(path)
