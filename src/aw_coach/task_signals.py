"""Extract task signals from window title, URL, git, and user config."""

from __future__ import annotations

import re
import socket
from datetime import date
from typing import List, Optional, Tuple
from urllib.parse import urlparse

from aw_coach.config import TasksConfig
from aw_coach.context_parser import TitleParser
from aw_coach.git_context import GitContext
from aw_coach.task_models import TaskEvidence, WorkTask

TRUSTED_TASK_CONFIDENCE = 0.75
_SSH_CONFIDENCE = 0.45
_INVALID_PROJECT_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}|\d+\s+done\]?\s*\[?\d+\s+ongoing)$",
    re.IGNORECASE,
)

_MODE_TO_INTENT = {
    "coding": "implement",
    "debugging": "debug",
    "testing": "test",
    "researching": "research",
    "reviewing": "review",
    "writing": "document",
    "building": "build",
    "deploying": "deploy",
    "meeting": "meeting",
    "communication": "chatting",
    "chatting": "communicate",
    "ai_coding": "implement",
    "editing": "implement",
    "committing": "commit",
    "browsing": "browse",
    "terminal": "operate",
}

_ACTIVITY_TO_MODE = {
    "programming": "coding",
    "ai_assisted": "ai_coding",
    "writing": "writing",
    "design": "editing",
    "research": "researching",
    "meeting": "meeting",
    "admin": "browsing",
    "social": "chatting",
    "entertainment": "browsing",
    "terminal": "terminal",
}

_SUPPORT_ACTIVITY_TYPES = {"research", "ai_assisted"}


def _normalize_project(
    project: Optional[str],
    config: TasksConfig,
    git_ctx: Optional[GitContext] = None,
) -> Optional[str]:
    """Collapse project aliases/variants to one canonical identity.

    Handles ``name@host`` suffixes and ``A / B`` compounds via aliases, and
    refuses generic directory names (``build``, ``src`` ...) unless a git
    repo name can vouch for them.
    """
    if not project:
        return None
    p = " ".join(str(project).split())
    if _INVALID_PROJECT_RE.fullmatch(p.strip("[]")):
        return None
    aliases = config.aliases
    if p in aliases:
        p = aliases[p]
    elif " / " in p:
        for segment in p.split(" / "):
            segment = segment.strip()
            if segment in aliases:
                p = aliases[segment]
                break
    if "@" in p:
        base = p.split("@", 1)[0]
        if p in aliases:
            p = aliases[p]
        elif base in aliases:
            p = aliases[base]
        else:
            p = base
    if p.lower() in {d.lower() for d in config.generic_dirs}:
        return git_ctx.repo_name if git_ctx and git_ctx.repo_name else None
    return p or None


def _parse_issue_from_url(url: str) -> Optional[Tuple[str, str, float]]:
    if not url:
        return None
    parsed = urlparse(url)
    host = (parsed.netloc or "").lower().replace("www.", "")
    path = parsed.path.strip("/")
    segments = path.split("/") if path else []

    if (
        host == "github.com"
        and len(segments) >= 4
        and segments[2] in ("issues", "pull")
    ):
        repo = segments[1]
        num = segments[3].split("-")[0]
        if num.isdigit():
            kind = "issue" if segments[2] == "issues" else "pr"
            return f"github:{repo}#{num}", f"GitHub {kind} #{num} ({repo})", 0.92

    # GitLab canonical URLs use /namespace/repo/-/issues/42.  Keep support
    # for the older /namespace/repo/issues/42 shape, but never treat a list
    # page as an individual task.
    gitlab_kind_index = None
    if host == "gitlab.com":
        if len(segments) >= 5 and segments[2] == "-":
            gitlab_kind_index = 3
        elif len(segments) >= 4:
            gitlab_kind_index = 2
    if (
        gitlab_kind_index is not None
        and segments[gitlab_kind_index] in ("issues", "merge_requests")
        and len(segments) > gitlab_kind_index + 1
    ):
        repo = segments[1]
        kind = segments[gitlab_kind_index]
        num = segments[gitlab_kind_index + 1]
        if num.isdigit():
            return f"gitlab:{repo}#{num}", f"GitLab {kind} {num}", 0.9

    if "linear.app" in host:
        issue = segments[-1] if segments else None
        if issue and re.match(r"^[A-Z]+-\d+$", issue):
            return f"linear:{issue}", f"Linear {issue}", 0.9

    if "atlassian.net" in host and "browse" in path.lower():
        issue = segments[-1] if segments else None
        if issue and re.match(r"^[A-Z]+-\d+$", issue):
            return f"jira:{issue}", f"Jira {issue}", 0.88

    return None


def _ssh_project_from_title(
    title: str, config: TasksConfig
) -> Optional[Tuple[str, float]]:
    """Derive a project hint from a *remote* SSH terminal prompt user@host: cwd."""
    parsed = TitleParser._parse_terminal_prompt(title)
    if parsed is None:
        return None
    _user, host, cwd = parsed
    dir_name = TitleParser._cwd_to_dir(cwd)
    if not dir_name:
        return None
    # Local prompts are handled by regular project signals
    local_host = socket.gethostname().lower()
    host_lower = host.lower()
    if host_lower == local_host or local_host.startswith(host_lower):
        return None
    return f"{dir_name}@{host}", _SSH_CONFIDENCE


def _branch_task_id(
    project: str, branch: Optional[str], config: TasksConfig
) -> Optional[Tuple[str, str, float]]:
    if not branch or branch in ("main", "master", "develop", "dev"):
        return None
    for pattern in config.branch_patterns:
        if pattern.endswith("*"):
            prefix = pattern[:-1]
            if branch.startswith(prefix):
                return f"{project}:{branch}", f"{project} ({branch})", 0.82
        elif branch == pattern:
            return f"{project}:{branch}", f"{project} ({branch})", 0.82
    if "/" in branch or branch.startswith("issue-"):
        return f"{project}:{branch}", f"{project} ({branch})", 0.82
    return None


class TaskSignalExtractor:
    def __init__(self, config: TasksConfig) -> None:
        self.config = config
        self._parser = TitleParser()

    def extract(
        self,
        app: str,
        title: str,
        url: Optional[str],
        likely_mode: str,
        activity_type: str,
        git_ctx: Optional[GitContext] = None,
        filename: Optional[str] = None,
        project: Optional[str] = None,
        ssh_target: Optional[str] = None,
    ) -> WorkTask:
        evidence: List[TaskEvidence] = []
        # (task_id, label, project, confidence); WorkTask.intent always carries
        # the mode-derived intent and never leaks into the task identity.
        candidates: List[Tuple[str, str, Optional[str], float]] = []

        user_task_date = getattr(self.config, "user_task_date", None)
        user_override_active = not user_task_date or user_task_date == date.today().isoformat()
        if (
            self.config.user_task_id
            and self.config.user_task_label
            and user_override_active
        ):
            candidates.append((
                self.config.user_task_id,
                self.config.user_task_label,
                _normalize_project(project, self.config),
                0.98,
            ))
            evidence.append(TaskEvidence("user", self.config.user_task_label, 0.98))

        issue = _parse_issue_from_url(url or "")
        if issue:
            tid, label, conf = issue
            candidates.append((tid, label, None, conf))
            evidence.append(TaskEvidence("url", url or "", conf))

        if git_ctx and git_ctx.repo_name and not project:
            project = git_ctx.repo_name

        # Webmail-like browser titles (user@mail.com: subject) are not SSH prompts
        ssh_hit = None
        ssh_project_conf: Optional[float] = None
        if not project and not TitleParser._is_browser(app):
            ssh_hit = _ssh_project_from_title(title, self.config)
        if ssh_hit:
            project_hint, ssh_project_conf = ssh_hit
            if ssh_target and _ssh_hosts_match(ssh_target, title):
                # Two independent sources agree on the remote host.
                ssh_project_conf = 0.85
            project = project_hint
            evidence.append(TaskEvidence("terminal", title, ssh_project_conf))
        if ssh_target:
            evidence.append(TaskEvidence("ssh", ssh_target, 0.8))

        project = _normalize_project(project, self.config, git_ctx=git_ctx)

        if git_ctx and project:
            branch_hit = _branch_task_id(project, git_ctx.branch, self.config)
            if branch_hit:
                tid, label, conf = branch_hit
                candidates.append((tid, label, project, conf))
                evidence.append(TaskEvidence("git", git_ctx.branch or "", conf))

        # Filenames are evidence only; opening a file is not a task switch.
        if project and filename:
            evidence.append(TaskEvidence("title", filename, 0.65))

        if project:
            # Project known, work item unknown — identity stays at project level
            # instead of degenerating to unknown:<activity>.
            from_repo_url = bool(url and self._parser._url_to_project(url) == project)
            if git_ctx and git_ctx.repo_name:
                conf = 0.82
            elif from_repo_url:
                conf = 0.80
            else:
                conf = ssh_project_conf if ssh_project_conf is not None else 0.45
            candidates.append((project, project, project, conf))

        tid = f"unknown:{activity_type or 'unknown'}"
        candidates.append((tid, activity_type or "unknown", None, 0.2))

        best = max(candidates, key=lambda c: c[3])
        return WorkTask(
            task_id=best[0],
            label=best[1],
            project=best[2],
            intent=_MODE_TO_INTENT.get(likely_mode, "unknown"),
            confidence=best[3],
            evidence=evidence,
        )


def _ssh_target_host(ssh_target: str) -> str:
    return ssh_target.split("@", 1)[-1].lower()


def _ssh_hosts_match(ssh_target: str, title: str) -> bool:
    """True when the ssh destination and the title prompt name the same host."""
    parsed = TitleParser._parse_terminal_prompt(title)
    if parsed is None:
        return False
    target_host = _ssh_target_host(ssh_target)
    title_host = parsed[1].lower()
    return (
        target_host == title_host
        or target_host.startswith(title_host + ".")
        or title_host.startswith(target_host + ".")
    )


def resolve_slice_project(
    ctx_project: Optional[str],
    git_repo: Optional[str],
    config: TasksConfig,
) -> Tuple[Optional[str], bool]:
    """Pick the project identity for a slice.

    Returns ``(project, git_trusted)``.  When the focused window's own title
    and the attached context snapshot disagree, the title wins: snapshots
    may describe a *different* terminal window (multi-terminal setups have
    no window-level PID matching), so the attached git data — including its
    branch — must not be trusted either.
    """
    ctx_norm = _normalize_project(ctx_project, config)
    git_norm = _normalize_project(git_repo, config)
    if ctx_norm and git_norm and ctx_norm != git_norm:
        return ctx_norm, False
    return git_norm or ctx_norm, True


def _mode_for_slice(activity_type: str, action_hint: Optional[str]) -> str:
    if action_hint:
        return action_hint
    return _ACTIVITY_TO_MODE.get(activity_type, "unknown")


def annotate_task_slices(slices, rules, config: TasksConfig) -> None:
    """Annotate historical ActivitySlice objects with fused task identity."""
    if not config.enabled or not slices:
        return

    from aw_coach.task_fusion import TaskFusionEngine

    extractor = TaskSignalExtractor(config)
    fusion = TaskFusionEngine(
        confirm_seconds=float(getattr(config, "switch_confirm_seconds", 75))
    )
    parser = TitleParser()

    paired = sorted(zip(slices, rules), key=lambda item: item[0].start)
    previous_end = None
    for s, r in paired:
        # AFK or a long gap breaks any pending switch confirmation.
        if s.is_afk or (
            previous_end is not None
            and (s.start - previous_end).total_seconds() > 300
        ):
            fusion.clear_confirmed()
        previous_end = s.end
        if s.is_afk:
            # AFK slices are excluded from session building; their titles are
            # too noisy to feed the fusion engine.
            continue

        ctx = parser.parse(s.primary_app, s.primary_title, s.web_url)
        project, git_trusted = resolve_slice_project(ctx.project, s.git_repo, config)
        git_ctx = None
        if git_trusted and (getattr(s, "git_repo", None) or getattr(s, "git_branch", None)):
            git_ctx = GitContext(repo_name=s.git_repo, branch=s.git_branch)

        if (
            not project
            and r.activity_type in _SUPPORT_ACTIVITY_TYPES
            and fusion.state.confirmed_project
        ):
            project = fusion.state.confirmed_project

        likely_mode = _mode_for_slice(
            r.activity_type,
            getattr(s, "terminal_action", None) or ctx.action_hint,
        )
        candidate = extractor.extract(
            app=s.primary_app,
            title=s.primary_title,
            url=s.web_url,
            likely_mode=likely_mode,
            activity_type=r.activity_type,
            git_ctx=git_ctx,
            filename=ctx.filename,
            project=project,
            ssh_target=getattr(s, "ssh_target", None),
        )
        task = fusion.resolve(candidate, duration_sec=s.duration)
        s.semantic_project = task.project
        s.task_id = task.task_id
        s.task_label = task.label
        s.task_confidence = task.confidence
