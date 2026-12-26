"""Opt-in, local evidence adapters. No model calls, command output or full transcripts."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterator
from xml.etree import ElementTree as ET

from . import journal, lark
from .git import _clean, digest


def excerpt(text: str, size: int = 110) -> str:
    text = re.sub(r"`{3}.*?(`{3}|$)", " ", text, flags=re.S)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    for line in text.splitlines():
        line = line.strip(" *-#\t")
        if re.fullmatch(
            r"(?:[一二三四五六七八九十0-9]+[、.．]\s*)?"
            r"(?:(?:排查|分析|定位|初步)?结论|现象描述|问题描述|摘要|背景|处理结果)[：:]?",
            line,
        ):
            continue
        if not line or line.startswith(("<", "{", "[", "$", "/", "You are ", "AGENTS.md")):
            continue
        if re.match(
            r"(?i)(started by user|running as |pipeline |building remotely|jenkins |"
            r"\[pipeline|\S+@\S+[:>]|.*(?:\$|#) (?:git|cd|sudo) )",
            line,
        ):
            continue
        if re.search(
            r"(?i)(password|token|secret|api.key|bearer|密码|凭据|私钥|密钥|sk-\S+)", line
        ):
            line = re.split(
                r"(?i)(?:password|token|secret|api.key|bearer|密码|凭据|私钥|密钥|sk-)", line
            )[0]
            if not line.strip():
                return ""
        line = re.sub(r"(?:~?/|[A-Za-z]:\\)[^\s，。]+", "[路径]", _clean(line))
        line = re.sub(r"\*\*|`", "", line)
        if len(re.sub(r"\[redacted\]|\[路径\]|[^\w]", "", line)) < 2:
            continue
        return line.strip()[:size]
    return ""


def timestamp(value: str) -> int:
    ts = int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    if ts > time.time() + 1:
        raise ValueError("Future timestamp")
    return ts


def turns(
    f: Path,
    path: Path,
    stats: Counter[str],
    extract: Callable[[str], set[str]] | None = None,
    *,
    selected: dict[str, set[str]] | None = None,
) -> Iterator[dict[str, Any]]:
    with f.open("rb") as fp:
        try:
            header = json.loads(fp.readline())
            if header["type"] != "session_meta":
                stats["unknown_header"] += 1
                return
            m = header["payload"]
            if selected is not None and m.get("id") not in selected:
                return
            if m.get("forked_from_id") or Path(m["cwd"]).resolve() != path or not m.get("id"):
                return
        except (ValueError, KeyError, TypeError, AttributeError, OSError):
            stats["unknown_header"] += 1
            return
        stats["files"] += 1
        turn = None
        active = False
        prompt = ""
        for line in fp:
            if not line.endswith(b"\n"):
                stats["partial"] += 1
                break
            try:
                r = json.loads(line)
                typ = r["type"]
                p = r["payload"]
                kind = p.get("type")
                if typ == "event_msg" and kind == "task_started":
                    turn = p.get("turn_id")
                    if selected is not None and turn not in selected[m["id"]]:
                        turn = None
                    active = False
                    prompt = ""
                    external: set[str] = set()
                    started = timestamp(r["timestamp"])
                elif typ == "turn_context":
                    active = bool(
                        turn and p.get("turn_id") == turn and Path(p["cwd"]).resolve() == path
                    )
                    if not active:
                        turn = None
                elif (
                    active
                    and typ == "response_item"
                    and kind == "message"
                    and p.get("role") == "user"
                ):
                    for item in p["content"]:
                        text = item.get("text", "").strip()
                        if item.get("type") == "input_text" and not text.startswith(("<", "#")):
                            if extract:
                                external.update(extract(text))
                            if not prompt:
                                prompt = excerpt(text, 84)
                elif active and typ == "event_msg" and kind == "user_message":
                    if extract:
                        external.update(extract(p["message"]))
                    if not prompt:
                        prompt = excerpt(p["message"], 84)
                elif active and typ == "event_msg" and kind in ("task_complete", "turn_aborted"):
                    active = False
                    if not prompt or p.get("turn_id") != turn:
                        stats["skipped"] += 1
                        continue
                    end = timestamp(r["timestamp"])
                    if end < started:
                        continue
                    final = p.get("last_agent_message") or ""
                    next_match = re.search(
                        r"(?:下一步[：:]|尚需|还需要|后续需要|待验证[：:]|建议下一步)\s*"
                        r"([^。\n]{4,100})",
                        final,
                    )
                    step = excerpt(next_match[1]) if next_match else ""
                    if re.fullmatch(
                        r"(?:注意|防范|考虑|关注)(?:一个|以下|这些)?(?:问题|边界|情况|风险)|补充的日志",
                        step,
                    ):
                        step = ""
                    yield dict(
                        **({"external": external | extract(final)} if extract else {}),
                        session=m["id"],
                        turn=turn,
                        start=started,
                        end=end,
                        title=prompt,
                        summary=excerpt(final) if kind == "task_complete" else "本轮中断",
                        next_step=step,
                        citations=re.findall(r"(?i)\b[a-f0-9]{7,40}\b", final),
                        mentions=re.findall(
                            r"(?i)(?:已(?:完成)?(?:本地)?提交|committed)"
                            r"[:：\s`*]*([a-f0-9]{7,40})\b",
                            final,
                        ),
                    )
                elif typ == "session_meta":
                    break
            except (AttributeError, ValueError, KeyError, TypeError, OSError, OverflowError):
                active = False
                turn = None
                stats["malformed"] += 1


def codex(
    db: sqlite3.Connection, root: Path, name: str, start: date, end: date, dry: bool
) -> dict[str, Any]:
    repo = journal.project(db, root, name)
    source = Path.home() / ".codex/sessions"
    if not source.is_dir():
        raise ValueError("Codex sessions unavailable")
    git = journal.git_rows(db, repo["id"], journal.bound(end + timedelta(days=1)))
    stats: Counter[str] = Counter(inserted=0, matched=0)
    cfg = lark.config(root, name)
    if cfg and not dry:
        db.executescript(lark.SCHEMA)
    pending = {}
    for f in sorted(source.glob("????/??/??/*.jsonl")):
        if f.is_symlink() or not f.resolve().is_relative_to(source.resolve()):
            continue
        try:
            opened = date.fromisoformat("-".join(f.parts[-4:-1]))
        except ValueError:
            continue
        if opened > end or f.stat().st_mtime < journal.bound(start):
            continue
        previous = ""
        for row in turns(
            f, Path(repo["worktree"]), stats, (lambda s: lark.references(cfg, s)) if cfg else None
        ):
            key = digest(f"{repo['id']}:{row['session']}:{row['turn']}")
            eid = "codex:" + key[:24]
            task = "t-" + key[:16]
            # Explicit continuation or ticket only. Reusing a window is not a task ID.
            ticket = re.search(r"(?<!\w)([A-Z]{2,10}-\d+|#\d+)\b", row["title"])
            if ticket:
                task = "t-" + digest(repo["id"] + ":ticket:" + ticket[1])[:16]
            elif previous and re.fullmatch(
                r"(继续|继续执行|继续实现|按上述方案执行|implement the plan|直接执行|"
                r"(?:帮我)?(?:直接)?(?:推送|push)(?:到?远端)?(?:一下)?吧?)[。.！! ]*",
                row["title"],
                re.I,
            ):
                task = previous
            previous = task
            if not start <= date.fromtimestamp(row["end"]) <= end:
                continue
            refs = set()
            context = set()
            mentions = set(row.pop("mentions"))
            for prefix in set(row.pop("citations")) | mentions:
                hits = [
                    k
                    for k, g in git.items()
                    if g["version"].startswith(prefix.lower()) and g["ts"] <= row["end"]
                ]
                if len(hits) == 1:
                    if prefix in mentions and git[hits[0]]["role"] == "self":
                        refs.update(hits)
                    else:
                        context.update(hits)
            row["context_refs"] = sorted(context - refs)
            row["refs"] = sorted(refs)
            pending[eid] = (task, row)
    stats["matched"] = len(pending)
    for eid, (task, row) in pending.items():
        if dry:
            continue
        for ref in sorted(row.pop("external", set())):
            db.execute(
                "INSERT OR IGNORE INTO external_refs VALUES(?,?,?,?)",
                (repo["id"], eid, ref, row["end"]),
            )
        stats["inserted"] += journal.add(db, repo["id"], task, eid, "codex", row["end"], row)
    return dict(project=name, dry_run=dry, **stats)


def junit(
    db: sqlite3.Connection,
    root: Path,
    task: str,
    file: Path,
    scope: str,
    commit: str | None,
    clean: bool,
    at: str,
) -> dict[str, Any]:
    repo = journal.lookup(db, root, task)
    ts = timestamp(at)
    if not scope.strip():
        raise ValueError("Missing test scope")
    if not file.is_file() or file.stat().st_size > 16_000_000:
        raise ValueError("Expected a local JUnit report under 16 MB")
    raw = file.read_bytes()
    if len(raw) > 16_000_000 or b"<!DOCTYPE" in raw.upper():
        raise ValueError("Unsupported XML")
    try:
        tree = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ValueError("Invalid JUnit XML") from exc
    if tree.tag not in ("testsuites", "testsuite"):
        raise ValueError("Expected JUnit suites")
    cases = list(tree.iter("testcase"))
    skipped = sum(
        1
        for c in cases
        if c.find("skipped") is not None
        or c.get("status", "").lower() in ("notrun", "disabled", "skipped")
    )
    failed = any(
        t.tag in ("error", "failure")
        or t.get("status", "").lower() in ("fail", "failed", "error")
        or int(t.get("failures", "0"))
        or int(t.get("errors", "0"))
        for t in tree.iter()
    )
    unknown_status = any(
        case.get("status", "run").lower() not in ("run", "passed", "pass", "success")
        or case.get("result", "completed").lower() not in ("completed", "pass", "passed", "success")
        for case in cases
    )
    incomplete = any(
        int(s.get("tests", len(list(s.iter("testcase"))))) != len(list(s.iter("testcase")))
        or int(s.get("skipped", "0")) > 0
        or int(s.get("disabled", "0")) > 0
        for s in tree.iter()
        if s.tag in ("testsuite", "testsuites")
    )
    version = None
    if commit and clean:
        hits = [
            g["version"]
            for g in journal.git_rows(db, repo["id"], ts + 1).values()
            if len(commit) >= 7 and g["version"].startswith(commit.lower())
        ]
        if len(hits) == 1:
            version = hits[0]
    result = "unknown"
    if version:
        if failed:
            result = "failed"
        elif cases and not skipped and not incomplete and not unknown_status:
            result = "passed"
    data = dict(
        scope=_clean(scope),
        result=result,
        version=version,
        tests=len(cases),
        skipped=skipped,
        failure_observed=failed,
        clean=clean,
        report_hash=digest(raw.hex()),
    )
    key = "test:" + digest(task + str(ts) + json.dumps(data))[:24]
    journal.add(db, repo["id"], task, key, "junit", ts, data)
    return dict(id=key, **data)
