"""Loopback, read-only viewer for one registered pilot project."""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import sqlite3
import subprocess
import threading
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

from . import browsers, continuity, journal, lark, semantic, store, topics, views, workitems
from . import timeline as daily
from .git import digest
from .lark import project_link as project_link
from .semantic import Data

ASSETS = {
    "/": ("templates/workbench.html", "text/html"),
    "/workbench.css": ("static/workbench.css", "text/css"),
    "/workbench.js": ("static/workbench.js", "text/javascript"),
}


def public(text: str | None) -> str:
    value = text or ""
    return semantic.clean(value, 240).replace("[路径]", "…").replace("[redacted]", "…")


def public_title(text: str | None) -> str:
    # Structured titles can retain context around a masked path. Keep the
    # full sensitivity check for URLs, secrets and unstructured excerpts.
    value = re.sub(r"(?<![:/])/(?!/)[\w.~/\-]+", "…", text or "")
    return public(value)


def pick(record: Data, fields: str) -> Data:
    return {k: record.get(k) for k in fields.split()}


def event(e: Data, labels: Data) -> Data:
    at = e.get("at") or datetime.fromtimestamp(e["ts"]).isoformat()
    body = e.get("excerpt") or e.get("summary") or e.get("text") or e.get("title", "")
    if e["kind"] == "junit":
        body = f"{e['scope']} · {e['result']}"
    return dict(
        at=at, id=e["id"], kind=e["kind"], text=public(body), label=public(labels.get(e["id"]))
    )


def notice(x: Data, cfg: Data) -> Data:
    events = []
    # IM rounds transition times to minutes. Prefer the matching project log's seconds.
    transitions = {
        (e["at"][:16], e["previous"], e["status"])
        for e in x["events"]
        if e["kind"] == "project_status"
    }
    for e in x["events"]:
        if (
            e["kind"] == "transition"
            and (e["at"][:16], e.get("previous"), e["status"]) in transitions
        ):
            continue
        events.append(
            dict(
                at=e["at"],
                kind=e["kind"],
                id=e["evidence"],
                text=" → ".join(public(e.get(k)) for k in ("previous", "status") if e.get(k)),
            )
        )
    return dict(
        **pick(
            x,
            "id number type created updated priority role owner_count created_mine "
            "confirmed closed tasks",
        ),
        title=public_title(x["title"]) or ("标题已隐藏" if x["title"] else "未提供标题"),
        source_url=project_link(cfg, x),
        status_source=x.get("status_source", "notice"),
        page={
            name: public(x["page"].get(name))
            for name in ("observed", "status", "authorized_role", "resolution", "plan", "history")
        }
        if x.get("page")
        else None,
        status=public(x["status"]),
        events=events,
        submitted=public(x["submitted"]),
        retest=public(x["retest"]),
        fix_version=public(x["fix_version"]),
    )


def labels_for(root: Path, project: str) -> Data:
    file = root / "web-labels.json"
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if isinstance(data, dict) and isinstance(data.get(project), dict):
        return {k: v for k, v in data[project].items() if isinstance(v, str)}
    return {}


def indexed_session(repo: str, event: Data) -> str | None:
    if event["kind"] != "codex":
        return None
    session, turn = event.get("session"), event.get("turn")
    if (
        not isinstance(session, str)
        or not re.fullmatch(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}", session)
        or not turn
    ):
        return None
    # Same identity check as sources.codex. Never accept a URI from the browser.
    expected = "codex:" + digest(f"{repo}:{session}:{turn}")[:24]
    return session if event["id"] == expected else None


def launch_thread(session: str) -> None:
    try:
        subprocess.run(
            [
                "/usr/bin/gio",
                "launch",
                "/usr/share/applications/chatgpt.desktop",
                f"codex://threads/{session}",
            ],
            check=True,
            timeout=6,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.SubprocessError as exc:
        raise OSError("ChatGPT launcher unavailable") from exc


def open_thread(root: Path, project: str, day: str, evidence: str) -> int:
    until = journal.cutoff(day)
    with store.connect(root / "memory.sqlite") as db:
        repo = journal.project(db, root, project)["id"]
        groups = journal.groups(db, repo, until)
        match = next((e for rows in groups.values() for e in rows if e["id"] == evidence), None)
    session = indexed_session(repo, match) if match else None
    if not session:
        return 404
    base = (Path.home() / ".codex/sessions").resolve()
    if not any(
        f.is_file() and not f.is_symlink() and f.resolve().is_relative_to(base)
        for f in base.glob(f"????/??/??/rollout-*-{session}.jsonl")
    ):
        return 410
    launch_thread(session)
    return 204


def overview(root: Path, project: str, day: str, *, with_ai: bool = True) -> Data:
    return day_view(root, project, day, with_ai=with_ai, full=True)


def day_view(
    root: Path,
    project: str,
    day: str,
    *,
    with_ai: bool = True,
    full: bool = False,
    connection: sqlite3.Connection | None = None,
) -> Data:
    """Project only events feeding recovery unless the entire workbench was requested."""
    end = date.fromisoformat(day)
    if end.toordinal() <= 6:
        raise ValueError("Date outside recovery range")
    first = journal.bound(end - timedelta(days=6 if with_ai else 0))
    until = journal.cutoff(day)
    labels = labels_for(root, project)
    with (
        nullcontext(connection) if connection is not None else store.connect(root / "memory.sqlite")
    ) as db:
        if not db.in_transaction:
            db.execute("BEGIN")
        repo = journal.project(db, root, project)["id"]
        selected = views.find(db, root, project, "", day, 3, True) if full else {"tasks": []}
        groups = journal.groups(db, repo, until)
        git = journal.git_rows(db, repo, until)
        if not full:
            groups = {k: rows for k, rows in groups.items() if rows[-1]["ts"] >= first}
        tasks = []
        for key, rows in groups.items():
            t = journal.describe(rows, key)
            tasks.append(
                dict(
                    **pick(t, "id updated state version gap"),
                    title=public(labels.get(key) or t["title"]) or "研发记录",
                    progress=public(t["progress"]),
                    next=public(t["next_step"]),
                    checks={public(k): v["result"] for k, v in t["verification"].items()},
                    events=[
                        dict(
                            event(e, labels),
                            **(
                                {"start": daily.iso(e["start"]), "prompt": public(e["title"])}
                                if e["kind"] == "codex" and "start" in e
                                else {}
                            ),
                        )
                        for e in rows
                    ],
                )
            )
        tasks.sort(key=lambda t: t["updated"], reverse=True)
        authored = dict(
            db.execute(
                "SELECT g.id,g.authored FROM git_commits g JOIN evidence e ON g.id=e.id "
                "WHERE e.repo_id=? AND e.committed<?",
                (repo, until),
            )
        )
        commits = [
            dict(
                id=k,
                sha=v["version"],
                title=public_title(v["title"]) or f"Git 提交 {v['version'][:8]}",
                role=v["role"],
                authored=daily.iso(authored[k]),
                updated=datetime.fromtimestamp(v["ts"]).isoformat(),
            )
            for k, v in git.items()
            if full or v["ts"] >= first
        ]
        commits.sort(key=lambda g: g["updated"], reverse=True)
        unavailable = 0
        hidden: set[str] = set()
        deleted: set[str] = set()
        try:
            ext = workitems.snapshot(db, root, project, until)
            cfg = lark.config(root, project)
            hidden = {
                k for k, x in ext["items"].items() if x["type"] == "issue" and x["closed"] is True
            }
            deleted = {k for k, x in ext["items"].items() if x.get("deleted")}
            hidden.update(deleted)
            if end < date.today():
                current = workitems.snapshot(db, root, project, journal.current_cutoff(db))["items"]
                deleted.update(
                    k for k in ext["items"] if k not in current or current[k].get("deleted")
                )
                hidden.update(deleted)
                hidden.update(
                    k
                    for k in ext["items"].keys() & current.keys()
                    if current[k]["type"] == "issue" and current[k]["closed"] is True
                )
            visible = [x for k, x in ext["items"].items() if k not in hidden]
            items = sorted(
                (notice(x, cfg) for x in visible),
                key=lambda x: x["updated"],
                reverse=True,
            )
            pending = [x["id"] for x in workitems.pending_bugs(visible, until)]
            sources = [
                dict(synced_through=x["synced_through"], error=bool(x["error"] or x["hidden"]))
                for x in ext["sources"]
            ]
        except (OSError, ValueError, sqlite3.Error):
            items, pending, sources = [], [], []
            unavailable += 1
        panels = []
        pairs = []
        try:
            projection = topics.projections(db, root, project, end, True)
            unavailable += projection["unavailable"]
            for t in projection["topics"]:
                timeline = [e for e in t["timeline"] if e["source"] not in hidden]
                if hidden.intersection(t["members"] + t["background"]):
                    t.update(
                        needs_refresh=True,
                        ai_progress="",
                        ai_next="",
                        goal="",
                        title="关联待复核",
                        kind="",
                        module="",
                    )
                panels.append(
                    dict(
                        **pick(t, "id title kind module as_of state goal needs_refresh"),
                        members=[k for k in t["members"] if k not in hidden],
                        updated=max((e["at"] for e in timeline), default=t["updated"]),
                        progress=t["ai_progress"],
                        next=t["ai_next"],
                        events=[event(e, labels) for e in timeline],
                    )
                )
            panels.sort(key=lambda t: (t["state"] == "blocked", t["updated"]), reverse=True)
            pairs = [p for p in projection["pairs"] if p["target"] not in hidden]
        except (OSError, ValueError, sqlite3.Error):
            unavailable += 1
        # A project-scoped alias lets the UI collapse repeated turns without disclosing
        # raw local thread IDs or turning arbitrary links into desktop commands.
        aliases = {
            e["id"]: digest(f"{repo}:{session}")[:24]
            for rows in groups.values()
            for e in rows
            if (session := indexed_session(repo, e))
        }
        for record in tasks + panels:
            for ev in record["events"]:
                if ev["id"] in aliases:
                    ev["thread"] = aliases[ev["id"]]
        timeline_view = daily.build(db, repo, end, tasks, commits, items, panels, sources)
        meta = {}
        seen = set()
        for row in db.execute(
            """SELECT g.id,g.parents,g.author,g.authored,g.title_key
            FROM git_commits g JOIN evidence e ON g.id=e.id
            WHERE e.repo_id=? AND e.committed<? ORDER BY e.committed,g.id""",
            (repo, until),
        ):
            identity = (row["author"] or row["id"], row["authored"], row["title_key"])
            meta[row["id"]] = dict(
                merge=len(json.loads(row["parents"])) > 1, duplicate=identity in seen
            )
            seen.add(identity)
        context = dict(
            repo=repo,
            git_meta=meta,
            references={
                e["id"]: e.get("context_refs", []) for rows in groups.values() for e in rows
            },
            notes={e["id"]: public(e.get("next_step")) for rows in groups.values() for e in rows},
            tasks_by_id={t["id"]: t for t in tasks},
            modules={k: g["module"] for k, g in git.items()},
            feedback=topics.actions(db, repo),
        )
        context["feedback"].update({k: "reject" for k in topics.rejections(db, repo)})
        if with_ai:
            from .timeline_ai import attach

            observed = {e["at"][:10] for t in tasks + items for e in t["events"]}
            observed.update(c["updated"][:10] for c in commits)
            attach(root, project, day, timeline_view, items, context, db, observed)
        else:
            timeline_view.update(context)
        if full:
            delta = continuity.changes(db, root, project, end - timedelta(days=1), end, web=True)
    if not full:
        return dict(
            timeline=timeline_view,
            items=items,
            recovery=timeline_view.get("ai", {}).get("recovery", {}),
        )
    return dict(
        project=project,
        timeline=timeline_view,
        changes=delta["changes"],
        changes_partial=delta["work_items_partial"],
        recovery=timeline_view.get("ai", {}).get("recovery", {}),
        day=day,
        today=date.today().isoformat(),
        tasks=tasks,
        resume=[t["id"] for t in selected["tasks"]],
        commits=commits,
        items=items,
        hidden_closed=len(hidden - deleted),
        hidden_deleted=len(deleted),
        pending=pending,
        topics=panels,
        pairs=pairs,
        sources=sources,
        unavailable=unavailable,
    )


class Workbench(ThreadingHTTPServer):
    def __init__(self, root: Path, project: str, port: int, domain: bool = False):
        self.root = root
        self.project = project
        with store.connect(root / "memory.sqlite") as db:
            journal.project(db, root, project)
        assets = resources.files("aw_coach.web")
        self.content = {
            path: (assets.joinpath(*file.split("/")).read_bytes(), mime)
            for path, (file, mime) in ASSETS.items()
        }
        self.lock = threading.Lock()
        self.session = secrets.token_urlsafe(32)
        super().__init__(("127.0.0.1", port), Handler)
        self.origin = f"http://127.0.0.1:{self.server_port}"
        self.cookie = f"aw_memory_{self.server_port}"
        self.entry = root / f".web-{self.server_port}.url"
        try:
            self.domain = domain
            self.rotate()
            if domain:
                self.rotate(True)
        except OSError:
            self.server_close()
            raise

    def rotate(self, secure: bool = False) -> None:
        key = secrets.token_urlsafe(32)
        entry = self.entry.with_suffix(".https.url") if secure else self.entry
        origin = browsers.DOMAIN if secure else self.origin
        tmp = entry.with_suffix("." + secrets.token_hex(8))
        with tmp.open("x", encoding="utf-8") as fp:
            os.fchmod(fp.fileno(), 0o600)
            fp.write(f"{origin}/?token={key}\n")
        tmp.replace(entry)
        if secure:
            self.domain_key = key
        else:
            self.key = key

    def consume(self, value: str, secure: bool = False) -> bool:
        with self.lock:
            if (
                not value
                or not value.isascii()
                or not hmac.compare_digest(self.domain_key if secure else self.key, value)
            ):
                return False
            self.rotate(secure)
            return True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        # Request URLs can contain single-use credentials.
        pass

    def reply(
        self, status: int, body: bytes = b"", mime: str = "text/plain", **headers: str
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'none'; object-src 'none'; img-src 'self' data:",
        )
        for name, val in headers.items():
            self.send_header(name, val)
        self.end_headers()
        self.wfile.write(body)

    def do_PUT(self) -> None:
        self.reply(405)

    do_DELETE = do_PATCH = do_PUT

    def do_POST(self) -> None:
        self.handle_route()

    def do_GET(self) -> None:
        self.handle_route()

    def handle_route(self) -> None:
        server = cast(Workbench, self.server)
        host = self.headers.get("Host")
        secure = server.domain and host == "awcoach.com"
        origin = browsers.DOMAIN if secure else server.origin
        if not secure and host != server.origin[7:]:
            self.reply(421)
            return
        try:
            url = urlsplit(self.path)
            query = parse_qs(url.query, max_num_fields=3)
            if self.command == "POST" and url.path != "/api/open-thread":
                self.reply(405, Allow="GET")
                return
            default_origin = origin if self.command == "GET" else ""
            if self.headers.get("Origin", default_origin) != origin:
                self.reply(403)
                return
            if (
                url.path == "/"
                and self.command == "GET"
                and server.consume(query.get("token", [""])[0], secure)
            ):
                self.reply(
                    303,
                    b"",
                    "text/plain",
                    Location="/",
                    **{
                        "Set-Cookie": browsers.grant(
                            server.root, server.project, self.headers.get("User-Agent", "")
                        )
                        if secure
                        else f"{server.cookie}={server.session}; HttpOnly; Path=/; SameSite=Strict"
                    },
                )
                return
            cookies: SimpleCookie = SimpleCookie()
            cookies.load(self.headers.get("Cookie", ""))
            session = cookies.get(browsers.COOKIE if secure else server.cookie)
            if (
                not session
                or not session.value.isascii()
                or not (
                    browsers.valid(server.root, server.project, session.value)
                    if secure
                    else hmac.compare_digest(session.value, server.session)
                )
            ):
                msg = "请用本机终端重新打开工作台\n./aw-coach memory web --open" + (
                    " --domain" if secure else ""
                )
                if secure and url.path == "/":
                    if self.headers.get("Sec-Fetch-Site") == "cross-site" and not query:
                        # A same-site navigation can present an existing Strict cookie.
                        self.reply(
                            401,
                            b'<meta http-equiv="refresh" content="0;url=/?resume=1">',
                            "text/html",
                        )
                        return
                    self.reply(
                        401,
                        (
                            """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
                        <title>AW Coach · 本机授权</title><h2>AW Coach · 研发工作台</h2>
                        <p>请在本机应用菜单打开「AW Coach 工作台」以授权默认浏览器。</p>
                        <p>也可在试点目录执行 <code>./aw-coach memory web --domain --open</code></p>
                        <p>浏览器授权 180 天有效，可通过本机命令撤销。</p></html>"""
                        ).encode(),
                        "text/html",
                    )
                    return
                self.reply(401, msg.encode())
                return
            if url.path == "/api/open-thread":
                if self.command != "POST":
                    self.reply(405, Allow="POST")
                    return
                if set(query) != {"date", "event"} or any(len(v) != 1 for v in query.values()):
                    raise ValueError()
                day = query["date"][0]
                if date.fromisoformat(day).isoformat() != day:
                    raise ValueError()
                self.reply(open_thread(server.root, server.project, day, query["event"][0]))
            elif url.path in server.content:
                self.reply(200, *server.content[url.path])
            elif url.path == "/api/trends":
                end = date.fromisoformat(query.get("date", [date.today().isoformat()])[0])
                days = int(query.get("days", ["7"])[0])
                with store.connect(server.root / "memory.sqlite") as db:
                    data = continuity.trends(db, server.root, server.project, end, days, web=True)
                self.reply(200, json.dumps(data, ensure_ascii=False).encode(), "application/json")
            elif url.path == "/api/day":
                day = query.get("date", [date.today().isoformat()])[0]
                if date.fromisoformat(day).isoformat() != day:
                    raise ValueError()
                data = overview(server.root, server.project, day)
                self.reply(200, json.dumps(data, ensure_ascii=False).encode(), "application/json")
            else:
                self.reply(404)
        except (CookieError, ValueError):
            self.reply(400)
        except (BrokenPipeError, ConnectionResetError):
            return
        except (sqlite3.Error, OSError):
            self.reply(503)
