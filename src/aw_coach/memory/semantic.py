"""Read-only evidence packets. Keep transcripts, tool output and diffs out of packets."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from . import journal, lark, sources, workitems
from .git import _git, digest

Data = dict[str, Any]
VERSION = 1
SENSITIVE = re.compile(
    r"(?i)https?://|ssh://|(?:\w+@|@[^\s]+)|\b(?:ou|on|om|oc|cli)_[\w-]+|"
    r"(?:/|[A-Z]:\\)[\w.~-]+|(?:\d+\.){3}\d+|(?<!\d)1[3-9]\d{9}(?!\d)|"
    r"password|token|secret|api.?key|bearer|密码|凭据|私钥|密钥|sk-\S+|[\x00-\x1f\x7f]|"
    r"\x60|[{}<>]|#include|::|(?:^|\s)(?:sudo|curl|export|ssh|class|def|return|import|git|echo|int|void|const|auto|cd|bash|python)\s|"
    r"^\s*(?:if|for|while)\s*\(|;\s*$|^\s*[A-Za-z_]\w*\s*=|"
    r"[A-Za-z_]\w*\([^)]*\)\s*[;=]|[a-zA-Z0-9_+/=-]{45,}"
)


def clean(text: str, limit: int = 160) -> str:
    text = re.sub(r"(?s)\x60{3}.*?(?:\x60{3}|$)|\x60[^\x60\n]*\x60", " ", text)
    out = []
    for part in re.split(r"[\n。；]", text):
        part = part.strip()
        if not part or part.startswith(("#", "[", "$", "-", "You are ")) or SENSITIVE.search(part):
            continue
        out.append(" ".join(part.split()))
    return "。".join(out)[:limit]


def checksum(data: Any) -> str:
    return digest(json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def terms(root: Path, project: str) -> dict[str, list[str]]:
    path = root / "terms.json"
    if not path.exists():
        return {}
    raw = json.loads(path.read_text())
    val = raw.get(project, {}) if isinstance(raw, dict) else None
    if not isinstance(val, dict) or not all(
        isinstance(v, list)
        and all(isinstance(s, str) and 1 < len(s) <= 40 and s == clean(s) for s in [k, *v])
        for k, v in val.items()
    ):
        raise ValueError("Invalid terms.json")
    return val


def expand(info: sqlite3.Row, nodes: Data, groups: Data, first: int, until: float) -> None:
    """Supplement only already indexed turn IDs and commits selected for this packet."""
    code = Path(info["worktree"])
    folder = Path.home() / ".codex/sessions"
    ids = {
        e["id"]: task
        for task in nodes
        if task in groups
        for e in groups[task]
        if e["kind"] == "codex"
    }
    selected: dict[str, set[str]] = defaultdict(set)
    for task in set(ids.values()):
        for e in groups[task]:
            if e["id"] in ids and first <= e["ts"] < until and e.get("session") and e.get("turn"):
                selected[e["session"]].add(e["turn"])
    parts: dict[str, list[str]] = defaultdict(list)

    def snippets(s: str) -> set[str]:
        text = clean(s, 180)
        return {text} if text else set()

    for f in sorted(folder.glob("????/??/??/*.jsonl")) if ids else []:
        if (
            f.is_symlink()
            or not f.resolve().is_relative_to(folder.resolve())
            or f.stat().st_mtime < first
        ):
            continue
        for row in sources.turns(f, code, Counter(), snippets, selected=selected):
            key = "codex:" + digest(f"{info['id']}:{row['session']}:{row['turn']}")[:24]
            if key in ids and first <= row["end"] < until:
                parts[ids[key]].extend(sorted(row["external"]))
    shas = {v["sha"]: k for k, v in nodes.items() if v["type"] == "git"}
    for i in range(0, len(shas), 80):
        blobs = _git(
            code,
            "log",
            "--no-walk=unsorted",
            "--no-show-signature",
            "-z",
            "--format=%H%x00%B",
            *list(shas)[i : i + 80],
        ).split("\0")
        for sha, body in zip(blobs[::2], blobs[1::2]):
            if sha in shas:
                parts[shas[sha]].append(clean(body, 300))
    for k, values in parts.items():
        nodes[k]["extra"] = "。".join(dict.fromkeys(filter(None, values)))[:540]


def snapshot(
    db: sqlite3.Connection, root: Path, project: str, end: date, *, only: set[str] | None = None
) -> Data:
    until = journal.bound(end + timedelta(days=1))
    info = journal.project(db, root, project)
    repo = info["id"]
    groups = journal.groups(db, repo, until)
    external = workitems.snapshot(db, root, project, until)
    nodes: Data = {}
    aliases = terms(root, project)
    for task, rows in groups.items():
        if only is not None and task not in only:
            continue
        d = journal.describe(rows, task)
        records = [
            dict(
                id=e["id"],
                day=date.fromtimestamp(e["ts"]).isoformat(),
                kind=e["kind"],
                excerpt=clean(
                    "。".join(e.get(k, "") for k in ("title", "summary", "text", "next_step")), 300
                ),
            )
            for e in rows
        ]
        nodes[task] = dict(
            type="task",
            at=d["updated"],
            title=clean(d["title"]),
            records=records,
            context=d["context_refs"],
            version=d["version"],
            checks={clean(k): v for k, v in d["verification"].items() if clean(k)},
        )
    git = journal.git_rows(db, repo, until)
    for key, paths, count in db.execute(
        "SELECT g.id,paths,path_count FROM git_commits g "
        "JOIN evidence e ON e.id=g.id WHERE e.repo_id=? AND committed<?",
        (repo, until),
    ):
        if only is not None and key not in only:
            continue
        g = git[key]
        paths = json.loads(paths)
        files = sorted({clean(Path(path).name, 60) for path in paths} - {""})
        modules = sorted(
            {
                p.split("/")[2]
                for p in paths
                if p.startswith("src/modules/")
                and len(p.split("/")) > 2
                and clean(p.split("/")[2]) == p.split("/")[2]
            }
        )
        nodes[key] = dict(
            type="git",
            at=datetime.fromtimestamp(g["ts"]).isoformat(),
            sha=g["version"],
            title=clean(g["title"]),
            module=clean(g["module"]),
            role=g["role"],
            files=files,
            modules=modules,
            path_count=count,
        )
    for key, item in external["items"].items():
        if item.get("deleted") or (only is not None and key not in only):
            continue
        nodes[key] = dict(
            type=item["type"],
            at=item["updated"],
            title=clean(item["title"]),
            status=clean(item["status"] or ""),
            role=item["role"],
            linked=item["tasks"],
            events=[e["evidence"] for e in item["events"]],
            revisions=[
                checksum([e["evidence"], e["revision"], e["kind"], e.get("status")])[:20]
                for e in item["events"]
            ],
        )
    docs: dict[str, list[str]] = defaultdict(list)
    if lark.available(db):
        mapping = {e["id"]: t for t, rows in groups.items() for e in rows}
        for eid, ref in db.execute(
            "SELECT evidence,ref FROM external_refs "
            "WHERE repo=? AND happened<? AND ref LIKE 'doc-%'",
            (repo, until),
        ):
            for obj in {eid, mapping.get(eid)}:
                if obj in nodes:
                    docs[obj].append(ref)
        for key, obj in external["items"].items():
            if key not in nodes:
                continue
            for doc in external["doc_links"]:
                if set(nodes[key]["events"]).intersection(doc["messages"]):
                    docs[key].append(doc["document"])
    for k, v in nodes.items():
        v.update(id=k, docs=sorted(set(docs[k])))
        v["ref"] = k + "@" + checksum([VERSION, repo, v, aliases])[:24]
    if only is not None:
        return dict(
            info=info, groups=groups, external=external, nodes=nodes, aliases=aliases, hits={}
        )
    # Keep full-text hits constrained to this project's visible evidence.
    by_event = {e["id"]: k for k, rows in groups.items() for e in rows}
    hits: dict[str, set[str]] = defaultdict(set)
    for name, variants in aliases.items():
        for word in [name, *variants]:
            for eid in journal.matches(db, word) or ():
                if eid in by_event:
                    hits[by_event[eid]].add(name)
    return dict(
        info=info, groups=groups, external=external, nodes=nodes, aliases=aliases, hits=hits
    )


def window(snap: Data, start: date, end: date, expanded: bool, only: Iterable[str] = ()) -> Data:
    select = set(only)
    nodes = {
        k: dict(v)
        for k, v in snap["nodes"].items()
        if v["at"][:10] >= start.isoformat() and (not select or k in select)
    }
    if select - set(nodes):
        raise ValueError("Unknown or out-of-window evidence")
    if expanded:
        expand(
            snap["info"],
            nodes,
            snap["groups"],
            journal.bound(start),
            journal.bound(end + timedelta(days=1)),
        )
        for v in nodes.values():
            v["ref"] += "." + checksum(v.get("extra", ""))[:24]
    return nodes


def describe(v: Data) -> str:
    return " ".join(
        [
            v["title"],
            v.get("module", ""),
            v.get("extra", ""),
            *v.get("modules", []),
            *v.get("files", []),
            *[e["excerpt"] for e in v.get("records", [])],
        ]
    )


def match(snap: Data, nodes: Data) -> list[Data]:
    """Rank independent pairs only. Never infer ownership from graph connectivity."""
    hints: dict[tuple[str, str], set[str]] = defaultdict(set)

    def add(a: str, b: str, s: str) -> None:
        if a == b or a not in nodes or b not in nodes:
            return
        if nodes[a]["type"] != "task" or (nodes[b]["type"] == "task" and a > b):
            a, b = b, a
        if nodes[a]["type"] == "task":
            hints[a, b].add(s)

    for p in snap["external"]["suggestions"]:
        for r in p["reasons"]:
            if clean(r):
                add(p["task"], p["item"], clean(r))
    index: dict[str, list[str]] = defaultdict(list)
    dates = {}
    for k, v in nodes.items():
        text = describe(v).casefold()
        dates[k] = date.fromisoformat(v["at"][:10])
        words = workitems.phrases(text) | set(lark.tags(text)) | snap["hits"].get(k, set())
        words.update(
            name
            for name, aliases in snap["aliases"].items()
            if any(w.casefold() in text for w in [name, *aliases])
        )
        for word in words:
            if clean(word) == word:
                index[word].append(k)
        for t in v.get("linked", []):
            add(t, k, "已关联工作项")
        if v.get("version"):
            add(k, f"git:{snap['info']['id']}:{v['version']}", "已关联交付版本")
        for eid in v.get("context", []):
            add(k, eid, "讨论过此版本")
        for doc in v["docs"]:
            index[doc].append(k)
    for term, keys in index.items():
        if len(keys) > 24 and not term.startswith("doc-"):
            continue
        for a in keys:
            if nodes[a]["type"] != "task":
                continue
            for b in keys:
                if abs((dates[a] - dates[b]).days) <= 7:
                    add(a, b, "共同文档" if term.startswith("doc-") else term)
    pairs = []
    for (a, b), reasons in hints.items():
        distance = abs((dates[a] - dates[b]).days)
        priority = bool({"讨论过此版本", "已关联工作项", "共同文档", "已关联交付版本"} & reasons)
        pairs.append(
            dict(anchor=a, target=b, reasons=sorted(reasons)[:6], days=distance, priority=priority)
        )
    return sorted(
        pairs,
        key=lambda p: (not p["priority"], -len(p["reasons"]), p["days"], p["anchor"], p["target"]),
    )
