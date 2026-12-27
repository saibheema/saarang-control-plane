"""Container entry point. Only the approved source snapshot is mounted."""
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

from graphify.extract import extract


def index(root):
    paths = sorted(path for path in root.rglob("*") if path.is_file())
    graph = extract(paths, root=root, cache_root=Path("/tmp"), parallel=False)
    nodes = [{key: node.get(key) for key in ("id", "label", "source_file", "source_location")}
             for node in graph["nodes"]]
    edges = [{key: edge.get(key) for key in ("source", "target", "relation", "confidence")}
             for edge in graph["edges"]]
    if not nodes:
        raise ValueError("Graphify found no supported code in the approved paths")
    return {"nodes": nodes, "edges": edges}


if __name__ == "__main__":
    with redirect_stdout(sys.stderr):
        graph = index(Path("/source"))
    print(json.dumps(graph))
