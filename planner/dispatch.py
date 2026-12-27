"""Compile validated work into a bounded developer schedule, without starting workers."""
from graphlib import TopologicalSorter


def schedule(draft, graph, limit=3):
    if type(limit) is not int or not 1 <= limit <= 3:
        raise ValueError("Developer limit must be between one and three")
    tasks = {task.id: task for task in draft.tasks}
    if not tasks or len(tasks) != len(draft.tasks):
        raise ValueError("Expected distinct task IDs")
    if any(set(task.depends_on) - tasks.keys() for task in draft.tasks):
        raise ValueError("Unknown dependency")
    checks = {check.id: check for check in draft.acceptance}
    nodes = {node["id"]: node["source_file"] for node in graph["nodes"]}
    owners = {}
    for task in draft.tasks:
        for node in task.nodes:
            owners.setdefault(node, set()).add(task.id)
    links = set()
    for edge in graph.get("edges", []):
        for left in owners.get(edge["source"], ()):
            for right in owners.get(edge["target"], ()):
                if left != right:
                    links.add(frozenset((left, right)))
    sorter = TopologicalSorter({name: item.depends_on for name, item in tasks.items()})
    sorter.prepare()
    ready = []
    waves = []
    while sorter.is_active():
        ready.extend(sorter.get_ready())
        batch = []
        for name in ready:
            task = tasks[name]
            if any(set(task.files).intersection(tasks[other].files + tasks[other].read_files)
                   or set(task.read_files).intersection(tasks[other].files)
                   or frozenset((name, other)) in links for other in batch):
                continue
            batch.append(name)
            if len(batch) == limit:
                break
        ready = [name for name in ready if name not in batch]
        handoffs = []
        for slot, name in enumerate(batch, 1):
            task = tasks[name]
            # Limits apply to candidate attempts, including the original implementation.
            attempts = 1
            if len(task.checks) > 1 or len(task.files) > 1:
                attempts = 2
            if len(task.checks) > 4 or len(task.files) > 3:
                attempts = 3
            handoffs.append({
                "developer": f"dev-{slot}", "task": name, "base_commit": graph["commit"],
                "action": task.action, "steps": task.steps, "deliverable": task.deliverable,
                "requirements": [item.model_dump() for item in draft.requirements if item.id in task.covers],
                "depends_on": task.depends_on, "write_paths": task.files,
                "read_paths": sorted({nodes[node] for node in task.nodes} | set(task.files) | set(task.read_files)),
                "checks": [checks[ref].model_dump() for ref in task.checks],
                "pattern": "bounded_loop" if attempts > 1 else "single_pass",
                "max_attempts": attempts,
                "pass": "all assigned checks pass on the same candidate",
                "stop": ["attempt limit", "time or model budget", "repeated candidate",
                         "changed base or policy", "scope violation", "merge conflict", "cancelled"],
            })
        waves.append({"pattern": "parallel" if len(batch) > 1 else "sequence",
                      "handoffs": handoffs})
        sorter.done(*batch)
    return {"developer_count": max(len(wave["handoffs"]) for wave in waves),
            "waves": waves, "integration": "verify each batch before releasing dependent tasks"}
