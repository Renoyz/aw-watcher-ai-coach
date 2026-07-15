"""YAML rule loader."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

import yaml


@dataclass
class SubRule:
    activity_type: str
    confidence: float
    match_titles: List[str] = field(default_factory=list)
    match_urls: List[str] = field(default_factory=list)
    weight: Optional[float] = None


@dataclass
class AppRule:
    name: str
    match_apps: List[str]
    default_type: str
    confidence: float
    sub_rules: List[SubRule] = field(default_factory=list)
    skip_screenshot: bool = False
    skip_analysis: bool = False
    weight: Optional[float] = None
    priority: int = 0


def _parse_sub_rules(raw_subs: list) -> List[SubRule]:
    result = []
    for sub in raw_subs:
        result.append(SubRule(
            activity_type=sub.get("type", "unknown"),
            confidence=sub.get("confidence", 0.7),
            match_titles=sub.get("match_titles", []),
            match_urls=sub.get("match_urls", []),
            weight=sub.get("weight"),
        ))
    return result


def load_rules_from_file(path: Path, default_priority: int = 0) -> List[AppRule]:
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)

    if not data or "rules" not in data:
        return []

    rules = []
    for raw in data["rules"]:
        rule = AppRule(
            name=raw.get("name", "unnamed"),
            match_apps=raw.get("match_apps", []),
            default_type=raw.get("default_type", raw.get("type", "unknown")),
            confidence=raw.get("confidence", 0.7),
            sub_rules=_parse_sub_rules(raw.get("sub_rules", [])),
            skip_screenshot=raw.get("skip_screenshot", False),
            skip_analysis=raw.get("skip_analysis", False),
            weight=raw.get("weight"),
            priority=int(raw.get("priority", default_priority)),
        )
        rules.append(rule)

    return rules


def load_rules_from_dirs(directories: List[Path]) -> List[AppRule]:
    all_rules: List[AppRule] = []
    for directory_index, directory in enumerate(directories):
        if directory.exists():
            for path in sorted(directory.glob("*.yml")):
                all_rules.extend(
                    load_rules_from_file(path, default_priority=directory_index * 100)
                )
            for path in sorted(directory.glob("*.yaml")):
                all_rules.extend(
                    load_rules_from_file(path, default_priority=directory_index * 100)
                )
    return _merge_rules(all_rules)


def load_rules_from_dir(directory: Path) -> List[AppRule]:
    if not directory.exists():
        return []

    all_rules: List[AppRule] = []
    for path in sorted(directory.glob("*.yml")):
        all_rules.extend(load_rules_from_file(path))
    for path in sorted(directory.glob("*.yaml")):
        all_rules.extend(load_rules_from_file(path))

    return _merge_rules(all_rules)


def _merge_rules(rules: List[AppRule]) -> List[AppRule]:
    """Merge overlapping aliases while preserving explicit user precedence."""
    result: List[AppRule] = []

    for rule in rules:
        aliases = {name.lower() for name in rule.match_apps}
        matching_indices = [
            index
            for index, existing in enumerate(result)
            if aliases.intersection(name.lower() for name in existing.match_apps)
        ]
        if not matching_indices:
            result.append(rule)
            continue

        candidates = [result[index] for index in matching_indices] + [rule]
        winner = max(candidates, key=lambda item: item.priority)
        match_apps: List[str] = []
        seen_apps: set[str] = set()
        for candidate in candidates:
            for app_name in candidate.match_apps:
                if app_name.lower() not in seen_apps:
                    match_apps.append(app_name)
                    seen_apps.add(app_name.lower())
        ordered_candidates = sorted(
            enumerate(candidates),
            key=lambda item: (-item[1].priority, item[0]),
        )
        sub_rules = [
            sub_rule
            for _, candidate in ordered_candidates
            for sub_rule in candidate.sub_rules
        ]
        merged = AppRule(
            name=winner.name,
            match_apps=match_apps,
            default_type=winner.default_type,
            confidence=winner.confidence,
            sub_rules=sub_rules,
            skip_screenshot=winner.skip_screenshot,
            skip_analysis=winner.skip_analysis,
            weight=winner.weight,
            priority=winner.priority,
        )
        first = matching_indices[0]
        result[first] = merged
        for index in reversed(matching_indices[1:]):
            result.pop(index)

    return result
