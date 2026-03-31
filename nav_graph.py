"""Navigation graph — shortest path algorithm for Android UI navigation."""

import json
import os
from pathlib import Path

NAV_MAPS_DIR = Path(__file__).parent / "nav_maps"


def _expand_keys(keys: list[str]) -> list[str]:
    """Expand shorthand: ['down*5', 'center'] → ['down','down','down','down','down','center']"""
    result = []
    for k in keys:
        if "*" in k:
            key, count = k.split("*", 1)
            result.extend([key] * int(count))
        else:
            result.append(k)
    return result


def _compress_keys(keys: list[str]) -> list[str]:
    """Compress: ['down','down','down','center'] → ['down*3','center']"""
    if not keys:
        return []
    result = []
    prev, count = keys[0], 1
    for k in keys[1:]:
        if k == prev:
            count += 1
        else:
            result.append(f"{prev}*{count}" if count > 1 else prev)
            prev, count = k, 1
    result.append(f"{prev}*{count}" if count > 1 else prev)
    return result


def load_graph(package: str) -> dict | None:
    """Load nav map JSON for a package. Returns None if not found."""
    path = NAV_MAPS_DIR / f"{package}.json"
    if not path.exists():
        return None
    with open(path) as f:
        return json.load(f)


def save_graph(package: str, data: dict) -> None:
    """Save nav map JSON."""
    NAV_MAPS_DIR.mkdir(parents=True, exist_ok=True)
    path = NAV_MAPS_DIR / f"{package}.json"
    with open(path, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def list_packages() -> list[str]:
    """List all packages with nav maps."""
    if not NAV_MAPS_DIR.exists():
        return []
    return [f.stem for f in NAV_MAPS_DIR.glob("*.json")]


def list_screens(package: str) -> list[dict]:
    """List all screens in a package's nav map."""
    graph = load_graph(package)
    if not graph:
        return []
    return [
        {"id": sid, "name": s.get("name", sid), "activity": s.get("activity", "")}
        for sid, s in graph.get("screens", {}).items()
    ]


def find_shortest_path(package: str, from_screen: str, to_screen: str) -> dict:
    """Dijkstra shortest path. Weight = total key presses (expanded).

    Returns:
        {
            "found": bool,
            "from": str,
            "to": str,
            "path": ["screen_a", "screen_b", "screen_c"],
            "keys": ["left", "down*11", "center"],  # compressed
            "keys_expanded": ["left", "down", ..., "center"],
            "total_presses": int,
        }
    """
    graph = load_graph(package)
    if not graph:
        return {"found": False, "error": f"No nav map for {package}"}

    screens = graph.get("screens", {})
    if from_screen not in screens:
        return {"found": False, "error": f"Screen '{from_screen}' not in nav map"}
    if to_screen not in screens:
        return {"found": False, "error": f"Screen '{to_screen}' not in nav map"}
    if from_screen == to_screen:
        return {
            "found": True,
            "from": from_screen,
            "to": to_screen,
            "path": [from_screen],
            "keys": [],
            "keys_expanded": [],
            "total_presses": 0,
        }

    # Dijkstra
    import heapq

    # dist[node] = (cost, prev_node, keys_to_here)
    INF = float("inf")
    dist: dict[str, float] = {s: INF for s in screens}
    dist[from_screen] = 0
    prev: dict[str, str | None] = {s: None for s in screens}
    edge_keys: dict[str, list[str]] = {}  # edge_keys[node] = keys used to reach it

    pq = [(0, from_screen)]

    while pq:
        cost, node = heapq.heappop(pq)
        if cost > dist[node]:
            continue
        if node == to_screen:
            break

        transitions = screens[node].get("transitions", {})
        for target, info in transitions.items():
            if target not in screens:
                continue
            keys = info.get("keys", [])
            expanded = _expand_keys(keys)
            w = len(expanded)
            new_cost = cost + w
            if new_cost < dist.get(target, INF):
                dist[target] = new_cost
                prev[target] = node
                edge_keys[target] = keys
                heapq.heappush(pq, (new_cost, target))

    if dist.get(to_screen, INF) == INF:
        return {"found": False, "error": f"No path from '{from_screen}' to '{to_screen}'"}

    # Reconstruct path
    path = []
    all_keys = []
    node = to_screen
    while node is not None:
        path.append(node)
        if node in edge_keys:
            all_keys = edge_keys[node] + all_keys
        node = prev[node]

    expanded = _expand_keys(all_keys)
    compressed = _compress_keys(expanded)

    return {
        "found": True,
        "from": from_screen,
        "to": to_screen,
        "path": path,
        "keys": compressed,
        "keys_expanded": expanded,
        "total_presses": len(expanded),
    }


def locate_by_activity(package: str, activity: str) -> list[dict]:
    """Match current activity to screen nodes. Returns list of candidates
    sorted by specificity (exact activity match first, then package match).

    Each candidate: {"screen_id": str, "name": str, "match": "exact"|"package"}
    """
    graph = load_graph(package)
    if not graph:
        return []

    screens = graph.get("screens", {})
    candidates = []
    activity_lower = activity.lower().strip()

    for sid, s in screens.items():
        s_activity = s.get("activity", "").lower().strip()
        if not s_activity:
            continue
        # Exact match: full activity string matches
        if s_activity == activity_lower or activity_lower.endswith(s_activity) or s_activity.endswith(activity_lower):
            candidates.append({"screen_id": sid, "name": s.get("name", sid), "match": "exact"})
        # Package-level match: same package but different activity
        elif activity_lower.startswith(package.lower()):
            candidates.append({"screen_id": sid, "name": s.get("name", sid), "match": "package"})

    # Sort: exact matches first
    candidates.sort(key=lambda c: 0 if c["match"] == "exact" else 1)
    return candidates


def locate_auto(activity: str) -> list[dict]:
    """Auto-detect package from activity and locate screen across all nav maps.

    Returns list of candidates with package info added.
    """
    results = []
    for pkg in list_packages():
        # Check if activity belongs to this package
        if pkg.lower() in activity.lower():
            candidates = locate_by_activity(pkg, activity)
            for c in candidates:
                c["package"] = pkg
                results.append(c)
    return results


def upsert_screen(
    package: str,
    screen_id: str,
    name: str | None = None,
    activity: str | None = None,
    visual_hint: str | None = None,
    transitions: dict | None = None,
) -> dict:
    """Add or update a screen node in the nav map. Returns the updated screen.

    - If the screen exists, only provided fields are updated (None = keep existing).
    - Transitions are merged: existing targets are updated, new targets are added.
    - Validates transition structure: each must have 'keys' as list[str].
    """
    graph = load_graph(package)
    if not graph:
        graph = {
            "package": package,
            "last_updated": "",
            "device": "",
            "device_type": "",
            "screens": {},
        }

    screens = graph.setdefault("screens", {})
    screen = screens.get(screen_id, {})

    if name is not None:
        screen["name"] = name
    if activity is not None:
        screen["activity"] = activity
    if visual_hint is not None:
        screen["visual_hint"] = visual_hint

    # Merge transitions
    if transitions:
        existing_trans = screen.get("transitions", {})
        for target_id, info in transitions.items():
            # Validate
            if not isinstance(info, dict) or "keys" not in info:
                raise ValueError(f"Transition to '{target_id}' must have 'keys' list")
            if not isinstance(info["keys"], list):
                raise ValueError(f"Transition to '{target_id}': 'keys' must be a list")
            existing_trans[target_id] = info
        screen["transitions"] = existing_trans

    screens[screen_id] = screen

    # Update timestamp
    from datetime import datetime, timezone, timedelta
    tz = timezone(timedelta(hours=8))
    graph["last_updated"] = datetime.now(tz).strftime("%Y-%m-%dT%H:%M:%S")

    save_graph(package, graph)
    return screen


def fuzzy_find_screen(package: str, query: str) -> str | None:
    """Find screen by fuzzy matching name or id."""
    graph = load_graph(package)
    if not graph:
        return None
    screens = graph.get("screens", {})
    query_lower = query.lower()

    # Exact match on id
    if query_lower in screens:
        return query_lower

    # Match on name
    for sid, s in screens.items():
        if s.get("name", "").lower() == query_lower:
            return sid

    # Partial match on id or name
    for sid, s in screens.items():
        if query_lower in sid.lower() or query_lower in s.get("name", "").lower():
            return sid

    return None
