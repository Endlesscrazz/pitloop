"""Deterministic, stdlib-only local skill discovery and task matcher.

Scans SKILL.md frontmatter within the active workspace tree and an optional
global skill directory, then ranks relevant skills with zero LLM calls or
external deps. The global directory is opt-in: pass it, or set
`[skills].global_dir` in workflow.toml.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
import os
from pathlib import Path
import re
from typing import Any

_MAX_FRONTMATTER_BYTES = 4096

_SCOPE_PRIORITY: dict[str, int] = {
    "repo": 0,
    "tree": 1,
    "global": 2,
}

_STOPWORDS = frozenset({
    "a", "about", "above", "after", "all", "also", "an", "and", "any", "are",
    "as", "at", "be", "been", "being", "below", "between", "both", "but", "by",
    "can", "could", "did", "do", "does", "during", "each", "eg", "etc", "every",
    "few", "for", "from", "had", "has", "have", "he", "her", "here", "him",
    "his", "how", "i", "ie", "if", "in", "into", "is", "it", "its", "just",
    "may", "me", "might", "more", "most", "must", "my", "no", "nor", "not",
    "of", "on", "only", "onto", "or", "other", "our", "per", "she", "should",
    "so", "some", "such", "than", "that", "the", "their", "them", "then",
    "there", "these", "they", "this", "those", "through", "to", "too", "under",
    "use", "used", "using", "very", "via", "was", "we", "were", "what", "when",
    "where", "which", "while", "who", "whom", "why", "will", "with", "would",
    "yet", "you", "your",
})

_KEY_LINE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.*)$")
_BLOCK_HEADER_RE = re.compile(r"^([|>])([+-]?\d?|\d?[+-]?)\s*(?:#.*)?$")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?;])\s+|\n+")
_EXCLUDE_SENTENCE_RE = re.compile(r"^(?:excludes?|not\s+for)\b[:\s-]*(.+)$", re.IGNORECASE)
_DOUBLE_QUOTED_RE = re.compile(r'"([^"\n]{2,120})"')
_SINGLE_QUOTED_RE = re.compile(r"(?:^|[\s(,;:])'([^'\n]{2,80})'(?=$|[\s).,;:])")
_SLASH_CMD_RE = re.compile(r"(?<![A-Za-z0-9_./-])(/[A-Za-z][A-Za-z0-9:_-]{1,63})\b")
_TRIGGERS_FALLBACK_RE = re.compile(
    r"\btriggers?\s+include\s*:?\s*([^.\n]+)",
    re.IGNORECASE,
)
_EXCLUDE_CLAUSE_SPLIT_RE = re.compile(r"\s*(?:,|;|\band\b|\bor\b)\s*", re.IGNORECASE)


@dataclass(frozen=True)
class SkillEntry:
    name: str
    description: str
    path: Path
    scope: str = "global"
    triggers: tuple[str, ...] = ()
    excludes: tuple[str, ...] = ()


@dataclass(frozen=True)
class SkillMatch:
    name: str
    path: str
    scope: str
    score: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _strip_inline_comment(value: str) -> str:
    """Strip an unquoted trailing `# comment` from a scalar YAML value."""
    for idx, ch in enumerate(value):
        if ch == "#" and idx > 0 and value[idx - 1].isspace():
            return value[:idx].rstrip()
    return value.rstrip()


def _parse_quoted_scalar(raw: str) -> str | None:
    """Parse a single- or double-quoted YAML scalar; return None if malformed."""
    quote = raw[0]
    if quote == '"':
        chars: list[str] = []
        i = 1
        n = len(raw)
        while i < n:
            ch = raw[i]
            if ch == "\\":
                if i + 1 >= n:
                    return None
                nxt = raw[i + 1]
                escapes = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\", "/": "/"}
                chars.append(escapes.get(nxt, nxt))
                i += 2
                continue
            if ch == '"':
                rest = raw[i + 1 :].strip()
                if rest and not rest.startswith("#"):
                    return None
                return "".join(chars)
            chars.append(ch)
            i += 1
        return None
    if quote == "'":
        chars = []
        i = 1
        n = len(raw)
        while i < n:
            ch = raw[i]
            if ch == "'":
                if i + 1 < n and raw[i + 1] == "'":
                    chars.append("'")
                    i += 2
                    continue
                rest = raw[i + 1 :].strip()
                if rest and not rest.startswith("#"):
                    return None
                return "".join(chars)
            chars.append(ch)
            i += 1
        return None
    return raw


def _fold_block_lines(lines: list[str], style: str) -> str:
    """Join dedented block-scalar lines according to YAML literal (`|`) or folded (`>`)."""
    if style == "|":
        return "\n".join(lines).strip()

    # YAML folded scalar (`>`): fold single newlines between normal-indent lines
    # into spaces while preserving blank-line paragraph breaks and indented lines.
    out: list[str] = []
    prev_was_normal = False
    pending_blanks = 0
    for line in lines:
        if not line.strip():
            pending_blanks += 1
            continue
        is_more_indented = line[0].isspace()
        if not out:
            out.append(line.rstrip())
        elif pending_blanks > 0:
            out.append("\n" * pending_blanks + line.rstrip())
        elif prev_was_normal and not is_more_indented:
            out.append(" " + line.rstrip())
        else:
            out.append("\n" + line.rstrip())
        pending_blanks = 0
        prev_was_normal = not is_more_indented
    return "".join(out).strip()


def _parse_inline_list(raw: str) -> list[str] | None:
    """Parse a simple YAML flow list `[a, "b", 'c']`."""
    inner = raw[1:-1].strip()
    if not inner:
        return []
    items: list[str] = []
    buf: list[str] = []
    in_quote: str | None = None
    i = 0
    while i < len(inner):
        ch = inner[i]
        if in_quote:
            if ch == "\\" and in_quote == '"' and i + 1 < len(inner):
                buf.append(ch)
                buf.append(inner[i + 1])
                i += 2
                continue
            if ch == in_quote:
                if in_quote == "'" and i + 1 < len(inner) and inner[i + 1] == "'":
                    buf.append("''")
                    i += 2
                    continue
                in_quote = None
            buf.append(ch)
        else:
            if ch in ('"', "'"):
                in_quote = ch
                buf.append(ch)
            elif ch == ",":
                token = "".join(buf).strip()
                if token:
                    parsed = _parse_quoted_scalar(token) if token[0] in ('"', "'") else token
                    if parsed is None:
                        return None
                    items.append(parsed)
                buf = []
            else:
                buf.append(ch)
        i += 1
    if in_quote is not None:
        return None
    token = "".join(buf).strip()
    if token:
        parsed = _parse_quoted_scalar(token) if token[0] in ('"', "'") else token
        if parsed is None:
            return None
        items.append(parsed)
    return items


def _parse_frontmatter_mapping(fm_lines: list[str]) -> dict[str, Any] | None:
    """Parse top-level YAML frontmatter lines into a dictionary.

    Returns None when the frontmatter contains malformed top-level syntax.
    """
    data: dict[str, Any] = {}
    i = 0
    n = len(fm_lines)
    while i < n:
        line = fm_lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if line[0].isspace():
            # Indented line with no owning top-level key is malformed.
            return None
        match = _KEY_LINE_RE.match(line)
        if not match:
            return None
        key = match.group(1)
        rest = match.group(2).strip()
        i += 1

        # Case 1: Block scalar (`|`, `|-`, `|+`, `>`, `>-`, `>+`, optional indent digit).
        block_match = _BLOCK_HEADER_RE.match(rest)
        if block_match:
            style = block_match.group(1)
            modifier = block_match.group(2)
            explicit_indent: int | None = None
            for ch in modifier:
                if ch.isdigit() and ch != "0":
                    explicit_indent = int(ch)
            raw_block: list[str] = []
            while i < n:
                nxt = fm_lines[i]
                if not nxt.strip():
                    raw_block.append("")
                    i += 1
                    continue
                if nxt[0].isspace():
                    raw_block.append(nxt)
                    i += 1
                    continue
                break
            indent = explicit_indent
            if indent is None:
                for bl in raw_block:
                    if bl.strip():
                        indent = len(bl) - len(bl.lstrip(" "))
                        break
            indent = indent or 0
            dedented = [bl[indent:] if len(bl) >= indent else bl.lstrip(" ") for bl in raw_block]
            data[key] = _fold_block_lines(dedented, style)
            continue

        # Case 2: Empty inline value -> may be followed by nested mapping, list, or continuation.
        if not rest or rest.startswith("#"):
            list_items: list[str] = []
            cont_lines: list[str] = []
            has_nested_map = False
            while i < n:
                nxt = fm_lines[i]
                nxt_stripped = nxt.strip()
                if not nxt_stripped or nxt_stripped.startswith("#"):
                    i += 1
                    continue
                if not nxt[0].isspace():
                    break
                if nxt_stripped.startswith("- "):
                    item_raw = _strip_inline_comment(nxt_stripped[2:].strip())
                    if item_raw and item_raw[0] in ('"', "'"):
                        parsed_item = _parse_quoted_scalar(item_raw)
                        if parsed_item is None:
                            return None
                        list_items.append(parsed_item)
                    elif item_raw:
                        list_items.append(item_raw)
                elif _KEY_LINE_RE.match(nxt_stripped):
                    has_nested_map = True
                else:
                    cont_lines.append(nxt_stripped)
                i += 1
            if list_items:
                data[key] = list_items
            elif cont_lines and not has_nested_map:
                data[key] = " ".join(cont_lines)
            else:
                data[key] = ""
            continue

        # Case 3: Inline YAML flow list `[...]`.
        if rest.startswith("[") and rest.endswith("]"):
            parsed_list = _parse_inline_list(rest)
            if parsed_list is None:
                return None
            data[key] = parsed_list
            continue

        # Case 4: Quoted scalar (possibly spanning multiple indented lines).
        if rest[0] in ('"', "'"):
            combined = rest
            parsed = _parse_quoted_scalar(combined)
            while parsed is None and i < n and (
                not fm_lines[i].strip() or fm_lines[i][0].isspace()
            ):
                nxt = fm_lines[i].strip()
                combined = f"{combined} {nxt}" if nxt else f"{combined}\n"
                i += 1
                parsed = _parse_quoted_scalar(combined)
            if parsed is None:
                return None
            data[key] = parsed
            continue

        # Case 5: Plain scalar (possibly with indented continuation lines).
        plain_parts = [_strip_inline_comment(rest)]
        while i < n:
            nxt = fm_lines[i]
            nxt_stripped = nxt.strip()
            if not nxt_stripped:
                # Look ahead: only consume blank line if an indented continuation follows.
                if i + 1 < n and fm_lines[i + 1][:1].isspace() and fm_lines[i + 1].strip():
                    i += 1
                    continue
                break
            if nxt[0].isspace() and not nxt_stripped.startswith("#"):
                plain_parts.append(_strip_inline_comment(nxt_stripped))
                i += 1
                continue
            break
        data[key] = " ".join(part for part in plain_parts if part)

    return data


def _split_description_excludes(description: str) -> tuple[str, list[str]]:
    """Split description into (positive_text, exclude_sentences)."""
    positive_parts: list[str] = []
    excludes: list[str] = []
    for raw_sentence in _SENTENCE_SPLIT_RE.split(description.strip()):
        sentence = raw_sentence.strip()
        if not sentence:
            continue
        if _EXCLUDE_SENTENCE_RE.match(sentence):
            excludes.append(sentence.rstrip(".;"))
        else:
            positive_parts.append(sentence)
    return " ".join(positive_parts), excludes


def _extract_triggers_and_excludes(
    description: str,
    *,
    extra_triggers: Sequence[str] = (),
    extra_excludes: Sequence[str] = (),
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Extract trigger phrases and exclusion sentences from a skill description."""
    positive_text, excludes_list = _split_description_excludes(description)

    triggers_list: list[str] = []
    seen_triggers: set[str] = set()

    def _add_trigger(phrase: str) -> None:
        cleaned = " ".join(phrase.strip().split())
        if len(cleaned) < 2:
            return
        key = cleaned.lower()
        if key not in seen_triggers:
            seen_triggers.add(key)
            triggers_list.append(cleaned)

    for item in extra_triggers:
        _add_trigger(item)

    # Extract explicit `/skillname` commands from the non-exclude description text.
    for match in _SLASH_CMD_RE.finditer(positive_text):
        _add_trigger(match.group(1))

    # Extract double- and single-quoted trigger phrases.
    quoted_found = False
    for match in _DOUBLE_QUOTED_RE.finditer(positive_text):
        _add_trigger(match.group(1))
        quoted_found = True
    for match in _SINGLE_QUOTED_RE.finditer(positive_text):
        _add_trigger(match.group(1))
        quoted_found = True

    # Fallback: unquoted `Triggers include a, b, and c.` clauses.
    if not quoted_found:
        for match in _TRIGGERS_FALLBACK_RE.finditer(positive_text):
            for chunk in _EXCLUDE_CLAUSE_SPLIT_RE.split(match.group(1)):
                cleaned = chunk.strip().strip("\"'")
                if 2 <= len(cleaned) <= 80:
                    _add_trigger(cleaned)

    seen_excludes: set[str] = set()
    dedup_excludes: list[str] = []
    for item in [*extra_excludes, *excludes_list]:
        cleaned = " ".join(item.strip().split()).rstrip(".;")
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen_excludes:
            seen_excludes.add(key)
            dedup_excludes.append(cleaned)

    return tuple(triggers_list), tuple(dedup_excludes)


def parse_skill_frontmatter(path: Path, *, scope: str = "global") -> SkillEntry | None:
    """Parse YAML frontmatter from the first ~4KB of a SKILL.md file.

    Returns None gracefully if the file is missing, unreadable, or malformed.
    """
    skill_path = Path(path)
    try:
        with skill_path.open("rb") as handle:
            raw_bytes = handle.read(_MAX_FRONTMATTER_BYTES)
    except OSError:
        return None

    text = raw_bytes.decode("utf-8", errors="replace")
    if text.startswith("\ufeff"):
        text = text[1:]
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return None

    closing_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() in ("---", "..."):
            closing_idx = idx
            break
    if closing_idx is None:
        return None

    mapping = _parse_frontmatter_mapping(lines[1:closing_idx])
    if mapping is None:
        return None

    raw_name = mapping.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return None
    name = raw_name.strip()

    raw_desc = mapping.get("description", "")
    description = raw_desc.strip() if isinstance(raw_desc, str) else ""

    fm_triggers: list[str] = []
    if isinstance(mapping.get("triggers"), list):
        fm_triggers = [str(v) for v in mapping["triggers"] if str(v).strip()]
    elif isinstance(mapping.get("triggers"), str) and mapping["triggers"].strip():
        fm_triggers = [mapping["triggers"].strip()]

    fm_excludes: list[str] = []
    if isinstance(mapping.get("excludes"), list):
        fm_excludes = [str(v) for v in mapping["excludes"] if str(v).strip()]
    elif isinstance(mapping.get("excludes"), str) and mapping["excludes"].strip():
        fm_excludes = [mapping["excludes"].strip()]

    triggers, excludes = _extract_triggers_and_excludes(
        description,
        extra_triggers=fm_triggers,
        extra_excludes=fm_excludes,
    )

    return SkillEntry(
        name=name,
        description=description,
        path=skill_path,
        scope=scope,
        triggers=triggers,
        excludes=excludes,
    )


def _scan_skills_dir(skills_dir: Path, scope: str) -> list[SkillEntry]:
    """Scan `<skills_dir>/*/SKILL.md` in deterministic alphabetical order."""
    entries: list[SkillEntry] = []
    try:
        if not skills_dir.is_dir():
            return entries
        children = sorted(skills_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return entries

    for child in children:
        try:
            if not child.is_dir():
                continue
            skill_md = child / "SKILL.md"
            if not skill_md.is_file():
                continue
        except OSError:
            continue
        parsed = parse_skill_frontmatter(skill_md, scope=scope)
        if parsed is not None:
            entries.append(parsed)
    return entries


def _active_tree_ancestors(start: Path, home: Path) -> list[Path]:
    """Return active-tree directories from `start` upward without crossing boundaries.

    - Never includes `home` itself, so a skills folder in the home directory is
      never picked up as repo or tree scope.
    - When `start` is under `home`, walks upward strictly inside the active tree
      below `home` (never entering sibling trees).
    - When `start` is outside `home`, stops at the outermost `.git` ancestor if
      any `.git` marker exists, otherwise walks to the filesystem root.
    """
    current = start
    if current.is_file():
        current = current.parent

    if current == home:
        return []

    is_under_home = current.is_relative_to(home)
    raw_chain: list[Path] = []
    while True:
        if current == home:
            break
        raw_chain.append(current)
        parent = current.parent
        if parent == current:
            break
        current = parent

    if is_under_home:
        return raw_chain

    # Outside home: if any ancestor contains a `.git` marker, bound at the
    # outermost `.git` directory so we stay inside the active repo/tree root.
    outermost_git_idx: int | None = None
    for idx, directory in enumerate(raw_chain):
        try:
            if (directory / ".git").exists():
                outermost_git_idx = idx
        except OSError:
            continue
    if outermost_git_idx is not None:
        return raw_chain[: outermost_git_idx + 1]
    return raw_chain


def discover_skills(
    *,
    cwd: Path | None = None,
    global_skills_dir: Path | None = None,
    extra_dirs: Sequence[Path] = (),
) -> list[SkillEntry]:
    """Discover skills in the active tree and the optional global directory with deduplication.

    Priority order: `repo > tree > global`. Never crosses into sibling trees.
    Without `global_skills_dir`, the global directory comes from workflow.toml
    `[skills].global_dir`; when that is empty, no global directory is scanned.
    """
    home = Path.home().resolve()
    start = Path(cwd).expanduser().resolve() if cwd is not None else Path.cwd().resolve()
    global_dir: Path | None
    if global_skills_dir is not None:
        global_dir = Path(global_skills_dir).expanduser().resolve()
    else:
        from .config import load_workflow_policy

        configured = load_workflow_policy().skills.global_dir.strip()
        global_dir = Path(os.path.expandvars(configured)).expanduser() if configured else None

    ancestors = _active_tree_ancestors(start, home)

    nearest_git_root: Path | None = None
    for directory in ancestors:
        try:
            if (directory / ".git").exists():
                nearest_git_root = directory
                break
        except OSError:
            continue

    collected: list[SkillEntry] = []
    seen_repo_skills_dir = False
    passed_nearest_git_root = False
    scanned_dirs: set[Path] = set()

    for directory in ancestors:
        skills_dir = directory / ".agents" / "skills"
        try:
            dir_exists = skills_dir.is_dir()
        except OSError:
            dir_exists = False
        if dir_exists:
            resolved_dir = skills_dir.resolve()
            if resolved_dir not in scanned_dirs:
                scanned_dirs.add(resolved_dir)
                if seen_repo_skills_dir or passed_nearest_git_root:
                    scope = "tree"
                else:
                    scope = "repo"
                    seen_repo_skills_dir = True
                collected.extend(_scan_skills_dir(skills_dir, scope))
        if nearest_git_root is not None and directory == nearest_git_root:
            passed_nearest_git_root = True

    # Scan caller-supplied extra_dirs (global scope, ahead of default global_skills_dir).
    for extra in extra_dirs:
        extra_path = Path(extra).expanduser()
        try:
            resolved_extra = extra_path.resolve()
        except OSError:
            continue
        if resolved_extra in scanned_dirs:
            continue
        scanned_dirs.add(resolved_extra)
        try:
            if (extra_path / "SKILL.md").is_file():
                parsed = parse_skill_frontmatter(extra_path / "SKILL.md", scope="global")
                if parsed is not None:
                    collected.append(parsed)
            elif (extra_path / ".agents" / "skills").is_dir():
                collected.extend(_scan_skills_dir(extra_path / ".agents" / "skills", "global"))
            elif extra_path.is_dir():
                collected.extend(_scan_skills_dir(extra_path, "global"))
        except OSError:
            continue

    # Scan the global skills directory when one is set.
    if global_dir is not None:
        try:
            resolved_global = global_dir.resolve()
        except OSError:
            resolved_global = global_dir
        if resolved_global not in scanned_dirs:
            scanned_dirs.add(resolved_global)
            collected.extend(_scan_skills_dir(global_dir, "global"))

    # Deduplicate by skill name (case-insensitive) keeping highest-priority scope,
    # and nearest-to-cwd order within the same scope.
    by_name: dict[str, SkillEntry] = {}
    for entry in collected:
        key = entry.name.lower()
        existing = by_name.get(key)
        if existing is None:
            by_name[key] = entry
        else:
            if _SCOPE_PRIORITY.get(entry.scope, 99) < _SCOPE_PRIORITY.get(existing.scope, 99):
                by_name[key] = entry

    return sorted(
        by_name.values(),
        key=lambda e: (_SCOPE_PRIORITY.get(e.scope, 99), e.name.lower()),
    )


def _tokenize(text: str) -> frozenset[str]:
    """Extract lowercased alphanumeric tokens with stopwords and 1-char tokens removed."""
    return frozenset(
        tok
        for tok in _TOKEN_RE.findall(text.lower())
        if len(tok) > 1 and tok not in _STOPWORDS
    )


def _has_phrase_match(phrase_norm: str, task_norm: str) -> bool:
    """Return True if normalized phrase appears on word/command boundaries in task_norm."""
    if not phrase_norm or phrase_norm not in task_norm:
        return False
    if phrase_norm.startswith("/"):
        pattern = rf"(?<![a-z0-9_./-]){re.escape(phrase_norm)}(?![a-z0-9_-])"
    else:
        pattern = rf"(?<![a-z0-9]){re.escape(phrase_norm)}(?![a-z0-9])"
    return re.search(pattern, task_norm) is not None


def _matches_exclude(
    excludes: Sequence[str],
    task_norm: str,
    task_tokens: frozenset[str],
) -> str | None:
    """Return the matched exclusion clause if task_text strongly matches an exclude."""
    for sentence in excludes:
        body = _EXCLUDE_SENTENCE_RE.sub(r"\1", sentence).strip()
        clauses = [c.strip() for c in _EXCLUDE_CLAUSE_SPLIT_RE.split(body) if c.strip()]
        if body and body not in clauses:
            clauses.append(body)
        for clause in clauses:
            clause_norm = " ".join(clause.lower().split())
            if len(clause_norm) < 4:
                continue
            word_count = len(clause_norm.split())
            if (word_count >= 2 or len(clause_norm) >= 6) and _has_phrase_match(
                clause_norm, task_norm
            ):
                return clause
            clause_tokens = _tokenize(clause)
            if len(clause_tokens) >= 2:
                shared = task_tokens & clause_tokens
                if len(shared) >= 2 and (len(shared) / len(clause_tokens)) >= 0.65:
                    return clause
    return None


def _score_skill(
    entry: SkillEntry,
    task_norm: str,
    task_tokens: frozenset[str],
) -> tuple[float, str]:
    """Compute deterministic relevance score and concise reason for one skill."""
    score = 0.0
    reasons: list[str] = []

    name_lower = entry.name.lower()
    explicit_slash = f"/{name_lower}"
    explicit_name_hit = False

    # 1. Explicit `/name` or exact skill name mention (+1.0).
    if _has_phrase_match(explicit_slash, task_norm):
        score += 1.0
        explicit_name_hit = True
        reasons.append(f"explicit {explicit_slash}")
    elif re.search(
        rf"(?<![a-z0-9_/-]){re.escape(name_lower)}(?![a-z0-9_/-]|\.[a-z0-9])",
        task_norm,
    ):
        score += 1.0
        explicit_name_hit = True
        reasons.append(f"exact skill name '{entry.name}'")

    # 2. Substring match on extracted trigger phrases (+0.75).
    matched_trigger: str | None = None
    for trigger in entry.triggers:
        trig_norm = " ".join(trigger.lower().split())
        if explicit_name_hit and trig_norm in (explicit_slash, name_lower):
            continue
        if _has_phrase_match(trig_norm, task_norm):
            if matched_trigger is None or len(trigger) > len(matched_trigger):
                matched_trigger = trigger
    if matched_trigger is not None:
        score += 0.75
        reasons.append(f"trigger '{matched_trigger}'")

    # 3. Token overlap between task_text and name + non-exclude description (0.0..0.6).
    positive_desc, _ = _split_description_excludes(entry.description)
    name_tokens = _tokenize(entry.name)
    skill_tokens = name_tokens | _tokenize(positive_desc)
    if task_tokens and skill_tokens:
        overlap = task_tokens & skill_tokens
        if overlap:
            recall = len(overlap) / len(task_tokens)
            precision = len(overlap) / len(skill_tokens)
            f2 = (5.0 * precision * recall) / (4.0 * precision + recall)
            token_score = 0.6 * f2
            if overlap & name_tokens:
                token_score = min(0.6, token_score + 0.10)
            elif len(overlap) == 1:
                token_score *= 0.5
            token_score = min(0.6, max(0.0, token_score))
            score += token_score
            if token_score >= 0.12 or not reasons:
                sample = ", ".join(sorted(overlap)[:4])
                reasons.append(f"token overlap ({sample})")

    # 4. Penalty (-0.5) if task_text strongly matches an Excludes / Not for phrase.
    excluded_clause = _matches_exclude(entry.excludes, task_norm, task_tokens)
    if excluded_clause is not None:
        score -= 0.5
        reasons.append(f"excluded penalty ('{excluded_clause}')")

    reason = "; ".join(reasons) if reasons else "no match"
    return round(score, 4), reason


def match_skills(
    task_text: str,
    *,
    cwd: Path | None = None,
    global_skills_dir: Path | None = None,
    extra_dirs: Sequence[Path] = (),
    top_k: int = 2,
    min_score: float = 0.20,
) -> list[SkillMatch]:
    """Match a task description against discovered skills deterministically."""
    if not task_text or not task_text.strip() or top_k <= 0:
        return []

    task_norm = " ".join(task_text.lower().split())
    task_tokens = _tokenize(task_text)

    entries = discover_skills(
        cwd=cwd,
        global_skills_dir=global_skills_dir,
        extra_dirs=extra_dirs,
    )

    matches: list[SkillMatch] = []
    for entry in entries:
        score, reason = _score_skill(entry, task_norm, task_tokens)
        if score >= min_score:
            matches.append(
                SkillMatch(
                    name=entry.name,
                    path=str(entry.path),
                    scope=entry.scope,
                    score=score,
                    reason=reason,
                )
            )

    matches.sort(key=lambda m: (-m.score, _SCOPE_PRIORITY.get(m.scope, 99), m.name))
    return matches[:top_k]


def format_skill_pointers(matches: Sequence[SkillMatch]) -> str:
    """Render compact 1-line-per-skill pointer instructions."""
    lines = []
    for match in matches:
        clean_reason = " ".join(match.reason.split())
        lines.append(f"Read {match.path} before proceeding ({match.name}: {clean_reason})")
    return "\n".join(lines)
