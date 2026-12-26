"""Local, read-only Feishu message adapter. Raw responses stay in memory."""

from __future__ import annotations

import hmac
import json
import os
import re
import sqlite3
import subprocess
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import journal, store
from .git import _clean

Data = dict[str, Any]
SCHEMA = """
CREATE TABLE IF NOT EXISTS external_items(
 repo TEXT NOT NULL REFERENCES repositories(id), item TEXT NOT NULL, kind TEXT NOT NULL,
 number TEXT NOT NULL, PRIMARY KEY(repo,item));
CREATE TABLE IF NOT EXISTS external_events(
 repo TEXT NOT NULL, source TEXT NOT NULL, msg TEXT NOT NULL, happened INTEGER NOT NULL,
 revision INTEGER NOT NULL, recorded INTEGER NOT NULL, body TEXT NOT NULL,
 PRIMARY KEY(repo,source,msg,revision,body));
CREATE TABLE IF NOT EXISTS wiki_metadata(
 repo TEXT NOT NULL, ref TEXT NOT NULL, title TEXT NOT NULL, observed INTEGER NOT NULL,
 PRIMARY KEY(repo,ref));
CREATE TABLE IF NOT EXISTS external_refs(
 repo TEXT NOT NULL, evidence TEXT NOT NULL, ref TEXT NOT NULL, happened INTEGER NOT NULL,
 PRIMARY KEY(repo,evidence,ref));
CREATE TABLE IF NOT EXISTS source_cursors(
 repo TEXT NOT NULL, source TEXT NOT NULL, until INTEGER, checked INTEGER, error TEXT,
 hidden INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(repo,source));
CREATE TABLE IF NOT EXISTS association_feedback(
 id INTEGER PRIMARY KEY, repo TEXT NOT NULL, item TEXT NOT NULL, task TEXT NOT NULL,
 action TEXT NOT NULL, recorded INTEGER NOT NULL, reverts INTEGER UNIQUE);
CREATE VIEW IF NOT EXISTS task_associations AS
 SELECT * FROM association_feedback WHERE id IN
 (SELECT MAX(id) FROM association_feedback GROUP BY repo,item,task);
"""
ITEM = re.compile(
    r"https://project\.feishu\.cn/([\w-]+)/(issue|gnxq|version)/detail/(\d+)(?![a-zA-Z0-9])"
)
DOC = re.compile(r"https://(?:[\w-]+\.)*(?:feishu\.cn|larksuite\.com)/(wiki|docx)/([A-Za-z0-9_-]+)")
WORDS = (
    "位姿 录包 打点 OTA WBC 内存 上传 升级 日志 导出 互锁 事件包 "
    "参数服务 固件 网络诊断 存储 操作记录"
).split()


class Failure(Exception):
    """A safe error category, never a subprocess response."""


def config(root: Path, name: str) -> Data:
    file = root / "lark.json"
    if not file.is_file():
        return {}
    raw = json.loads(file.read_text())
    if not isinstance(raw, dict) or not isinstance(raw.get(name, {}), dict):
        raise ValueError("Invalid private lark.json")
    v = raw.get(name, {})
    if v and (
        not all(
            isinstance(v.get(k), str) and v[k]
            for k in ("bot_chat", "bot_sender", "space", "key", "user")
        )
        or len(v["key"]) < 32
        or not isinstance(v.get("groups"), list)
        or v["bot_chat"] in v["groups"]
        or not all(isinstance(c, str) and c for c in v["groups"])
    ):
        raise ValueError("Invalid private lark.json")
    return dict(v)


def code(cfg: Data, s: str) -> str:
    return hmac.digest(cfg["key"].encode(), s.encode(), "sha256").hex()[:24]


def sources(cfg: Data) -> dict[str, str]:
    return {
        code(
            cfg,
            cfg["user"]
            + ":"
            + cfg["space"]
            + ":"
            + c
            + (":" + cfg["bot_sender"] if c == cfg["bot_chat"] else ""),
        ): c
        for c in [cfg["bot_chat"], *cfg["groups"]]
    }


def is_closed(status: str) -> bool:
    return status in ("已关闭", "关闭", "已完结")


def key(cfg: Data, kind: str, n: str) -> str:
    return f"{kind}-{n}-" + code(cfg, cfg["space"])[:8]


def project_link(cfg: Data, item: Data) -> str | None:
    if not cfg:
        return None
    space, kind, number = cfg["space"], item["type"], item["number"]
    url = f"https://project.feishu.cn/{space}/{kind}/detail/{number}"
    match = ITEM.fullmatch(url)
    if not match or match.groups() != (space, kind, number):
        return None
    if item["id"] != key(cfg, kind, number):
        return None
    return quote(url, safe=":/")


def references(cfg: Data, text: str) -> set[str]:
    out = {key(cfg, k, n) for s, k, n in ITEM.findall(text) if s == cfg["space"]}
    out.update("doc-" + code(cfg, k + "/" + v) for k, v in DOC.findall(text))
    out.update(
        key(cfg, k, n)
        for k, n in re.findall(r"(?i)(issue|bug|gnxq|缺陷|需求)\s*[#:：]\s*(\d{5,})(?![\d.])", text)
        for k in [{"bug": "issue", "缺陷": "issue", "需求": "gnxq"}.get(k.lower(), k.lower())]
    )
    return out


def tags(s: str) -> list[str]:
    s = re.sub(r"https?://\S+", "", s).lower()
    return [w for w in WORDS if w.lower() in s]


def call(*args: str) -> Data:
    try:
        proc = subprocess.run(
            ["lark-cli", *args, "--json"],
            timeout=25,
            capture_output=True,
            env=dict(
                os.environ,
                LARKSUITE_CLI_NO_UPDATE_NOTIFIER="1",
                LARKSUITE_CLI_NO_SKILLS_NOTIFIER="1",
            ),
        )
    except subprocess.TimeoutExpired:
        raise Failure("timeout") from None
    except OSError:
        raise Failure("cli_unavailable") from None
    try:
        obj = json.loads(proc.stderr if proc.returncode else proc.stdout)
    except ValueError:
        raise Failure("invalid_response") from None
    if not isinstance(obj, dict):
        raise Failure("invalid_response")
    if proc.returncode or obj.get("ok") is False:
        e = obj.get("error") or {}
        if not isinstance(e, dict):
            raise Failure("invalid_response")
        if e.get("type") in ("authentication", "authorization", "permission") or e.get("code") in (
            403,
            99991679,
        ):
            raise Failure("denied")
        if e.get("type") == "rate_limit" or e.get("code") in (429, 99991400):
            raise Failure("rate_limit")
        raise Failure("unavailable")
    data = obj.get("data", obj)
    if not isinstance(data, dict):
        raise Failure("invalid_response")
    return data


def identity(cfg: Data) -> Data:
    info = call("auth", "status", "--verify")
    identities = info.get("identities") or {}
    if not isinstance(identities, dict) or not isinstance(identities.get("user", {}), dict):
        raise Failure("invalid_response")
    user = identities.get("user", {})
    if (
        info.get("verified") is False
        and user.get("status") == "ready"
        and user.get("openId") == cfg["user"]
    ):
        raise Failure("verification_failed")
    if (
        info.get("verified") is False
        or user.get("openId") != cfg["user"]
        or user.get("status") not in (None, "ready")
    ):
        raise Failure("denied")
    return dict(user)


def pages(cfg: Data, chat: str, start: int, end: int) -> list[Data]:
    bot = chat == cfg["bot_chat"]
    args = [
        "im",
        "+messages-search" if bot else "+chat-messages-list",
        "--as",
        "user",
        "--chat-id",
        chat,
        "--start",
        datetime.fromtimestamp(start).astimezone().isoformat(),
        "--end",
        datetime.fromtimestamp(end).astimezone().isoformat(),
        "--no-reactions",
        "--page-size",
        "50",
    ]
    if bot:
        args += ["--sender-type", "bot", "--query", ""]
    token = ""
    seen = set()
    rows = []
    for _ in range(100):
        for retry in range(3):
            try:
                page = call(*args, *(["--page-token", token] if token else []))
                break
            except Failure as exc:
                if str(exc) != "rate_limit" or retry == 2:
                    raise
                time.sleep(2**retry)
        if (
            "messages" not in page
            or not isinstance(page.get("has_more"), bool)
            or (page["messages"] is not None and not isinstance(page["messages"], list))
        ):
            raise Failure("incomplete")
        for msg in page["messages"] or []:
            rows.append(msg)
            rows.extend(msg.get("thread_replies") or [])
        if not page["has_more"]:
            return rows
        token = page.get("page_token") or ""
        if not token or token in seen:
            raise Failure("incomplete")
        seen.add(token)
    raise Failure("page_limit")


def field(text: str, label: str) -> str:
    m = re.search(r"(?m)^[ \t]*" + label + r"[ \t]*[:：][ \t]*(.*)$", text)
    return m[1].strip() if m else ""


def clean(s: str) -> str:
    s = re.sub(r"@[^\n(]*\(ou_[^)]+\)|(?:ou|om|oc)_[A-Za-z0-9_-]+|<[^>]+>", "", s)
    return _clean(re.split(r"(?i)password|secret|token|密码|密钥|bearer", s)[0])[:120]


def parse(cfg: Data, chat: str, m: Data, start: int, end: int) -> Data | None:
    if m["chat_id"] != chat:
        return None
    sender = m.get("sender") or {}
    trusted = sender.get("sender_type") in ("app", "bot") and sender.get("id") == cfg["bot_sender"]
    if chat == cfg["bot_chat"] and not trusted:
        return None
    ts = int(datetime.fromisoformat(m["create_time"]).timestamp())
    if not start <= ts < end:
        return None
    deleted = bool(m.get("deleted"))
    text = "" if deleted else m["content"]
    if not isinstance(text, str) or not isinstance(m["message_id"], str) or not m["message_id"]:
        raise Failure("malformed")
    rev = int(datetime.fromisoformat(m["update_time"]).timestamp()) if m.get("update_time") else ts
    card = trusted and m.get("msg_type") == "interactive"
    header = re.search(r'^<card title="([^"]*)"', text)
    label = header[1] if card and header else ""
    fields = text.replace("**", "")
    objs = {}
    for match in ITEM.finditer(text):
        space, kind, n = match.groups()
        if space != cfg["space"]:
            continue
        item = key(cfg, kind, n)
        if item in objs:
            continue
        prefix = text[: match.start()]
        title = re.search(r"\[([^\n]{1,250}?)\]\($", prefix.split("\n")[-1])
        name = clean(title[1]) if title and title[1] not in ("查看详情", "详情") else ""
        objs[item] = dict(number=n, type=kind, title=name, kind="reference")
    primary = re.search(r"(?m)^[^\n]*·[^\n]*·\s*#(\d+)", text)
    targets = [k for k, v in objs.items() if not primary or primary[1] == v["number"]]
    if label and len(targets) == 1:
        v = objs[targets[0]]
        issue_card = v["type"] == "issue" and ("状态" in label or "流转" in label)
        state = field(fields, "状态")
        if issue_card or (v["type"] == "issue" and "缺陷创建通知" in label):
            state = field(fields, "当前状态") or field(fields, "缺陷状态") or state
        transition = re.fullmatch(r"(.{1,40}?)\s*(?:👉|→|->)\s*(.{1,40})", state)
        node = field(fields, "节点名称") or field(fields, "节点")
        is_node = bool(node) or "节点" in label
        v["kind"] = "notice"
        if "缺陷创建通知" in label or "新建需求" in label:
            v["kind"] = "create"
            p = re.fullmatch(r"P\d+", field(fields, "优先级"))
            if p:
                v["priority"] = p[0]
        elif "评论" in label:
            v["kind"] = "comment"
        elif transition and ("状态变更" in text or "状态" in label or issue_card):
            v.update(
                kind="node" if is_node else "transition",
                previous=clean(transition[1]),
                status=clean(transition[2]),
                node=clean(node),
            )
        elif "转单" in label:
            v["kind"] = "transfer"
        elif "变更" in label:
            v["kind"] = "change"
        if (
            v["type"] == "issue"
            and not is_node
            and (v["kind"] == "create" or (issue_card and v["kind"] in ("notice", "change")))
            and re.fullmatch(r"[\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z0-9 _-]{0,39}", state)
        ):
            v["status"] = clean(state)
        if v["kind"] in ("create", "transfer", "change"):
            owners = field(fields, "责任人" if v["type"] == "issue" else "开发人员")
            if v["kind"] == "transfer":
                transfer = re.search(r"“责任人”角色变更[:：]\s*[^\n]*?👉([^\n]+)", fields)
                if transfer:
                    owners = transfer[1]
            ids = set(re.findall(r"ou_[A-Za-z0-9_-]+", owners))
            if ids:
                v.update(owners=sorted(code(cfg, x) for x in ids), mine=cfg["user"] in ids)
        if v["kind"] not in ("comment", "reference"):
            for name, label_text in [
                ("fix_version", "修复版本"),
                ("retest", "复测结果"),
                ("submitted", "提测时间"),
            ]:
                value = field(fields, label_text)
                if value:
                    v[name] = clean(value)
    parent = m.get("reply_to") or m.get("root_id") or m.get("thread_id")
    docs = sorted(x for x in references(cfg, text) if x.startswith("doc-"))
    personal = sender.get("id") == cfg["user"] or any(
        a.get("id") == cfg["user"] for a in m.get("mentions") or []
    )
    return dict(
        msg=code(cfg, m["message_id"]),
        ts=ts,
        revision=max(ts, rev),
        body=dict(
            deleted=deleted,
            objects=objs,
            docs=docs,
            personal=personal,
            parent=code(cfg, parent) if parent and not deleted else None,
            terms=tags(text),
        ),
    )


def available(db: sqlite3.Connection) -> bool:
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='external_events'").fetchone())


def cursors(db: sqlite3.Connection, repo: str) -> dict[str, Data]:
    if not available(db):
        return {}
    return {
        r["source"]: dict(r)
        for r in db.execute("SELECT * FROM source_cursors WHERE repo=?", (repo,))
    }


def sync(
    root: Path, project: str, start: date | None, end: date | None, dry_run: bool = False
) -> Data:
    cfg = config(root, project)
    if not cfg:
        raise ValueError("Configure lark.json for this project first")
    path = root / "memory.sqlite"
    with store.connect(path) as db:
        repo = journal.project(db, root, project)["id"]
        old = cursors(db, repo)
    now = int(time.time())
    stop = min(now, journal.bound(end + timedelta(days=1))) if end else now
    status = []
    auth = None
    try:
        identity(cfg)
    except Failure as exc:
        auth = str(exc)
    for index, (src, chat) in enumerate(sources(cfg).items()):
        last = old.get(src, {}).get("until")
        begin = (
            journal.bound(start)
            if start
            else ((last - 86400) if last else journal.bound(date.today() - timedelta(days=6)))
        )
        rows = []
        error = auth
        if not error:
            try:
                for msg in pages(cfg, chat, begin, stop):
                    row = parse(cfg, chat, msg, begin, stop)
                    if row:
                        rows.append(row)
            except Failure as exc:
                error = str(exc)
            except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
                error = "malformed"
        count = 0
        if not dry_run:
            with store.connect(path, write=True) as db:
                db.executescript(SCHEMA)
                db.execute("BEGIN IMMEDIATE")
                if not error:
                    for row in rows:
                        for item, v in row["body"]["objects"].items():
                            db.execute(
                                "INSERT OR IGNORE INTO external_items VALUES(?,?,?,?)",
                                (repo, item, v["type"], v["number"]),
                            )
                        count += db.execute(
                            "INSERT OR IGNORE INTO external_events VALUES(?,?,?,?,?,?,?)",
                            (
                                repo,
                                src,
                                row["msg"],
                                row["ts"],
                                row["revision"],
                                now,
                                json.dumps(row["body"], sort_keys=True, ensure_ascii=False),
                            ),
                        ).rowcount
                db.execute(
                    """INSERT INTO source_cursors VALUES(?,?,?,?,?,?)
                 ON CONFLICT(repo,source) DO UPDATE SET
                 until=CASE WHEN excluded.error IS NULL THEN max(coalesce(until,0),excluded.until)
                    ELSE until END, checked=excluded.checked,error=excluded.error,
                 hidden=CASE WHEN excluded.error IS NULL THEN 0
                    ELSE max(hidden,excluded.hidden) END""",
                    (repo, src, None if error else stop, now, error, int(error == "denied")),
                )
        status.append(
            dict(
                source="bot" if not index else f"group-{index}",
                messages=len(rows),
                inserted=count,
                error=error,
                objects=len({k for v in rows for k in v["body"]["objects"]}),
            )
        )
    return dict(
        project=project,
        dry_run=dry_run,
        sources=status,
        inserted=sum(x["inserted"] for x in status),
        partial=any(x["error"] for x in status),
    )
