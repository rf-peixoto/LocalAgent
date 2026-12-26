"""Personas and skills stored as Markdown files with a YAML front matter header.

personas/<anything>.md        one persona per file; `default.md` is the Default persona
skills/<folder>/SKILL.md      one skill per folder; folders may be nested (category/skill)

Both stores re-scan their folder when files are added, removed or edited, so changes
apply without restarting the server (the browser picks them up on its next refresh).
"""
import hashlib
import os
import re
import threading
from pathlib import Path

try:                       # PyYAML if installed; otherwise the small built-in parser below
    import yaml
except ImportError:        # pragma: no cover - depends on the environment
    yaml = None

REASONING_LEVELS = ("off", "low", "medium", "high", "on")
MAX_PERSONA_BYTES = 64 * 1024
MAX_SKILL_BYTES = 256 * 1024
_FRONT = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)(.*)\Z", re.S)


class HeaderError(ValueError):
    pass


_YAML_ERRORS = (yaml.YAMLError,) if yaml is not None else ()


_SCALARS = {"true": True, "yes": True, "on": True, "false": False, "no": False, "off": False,
            "null": None, "~": None, "": None}


def _scalar(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        return v[1:-1].replace("''", "'") if v[0] == "'" else v[1:-1].replace('\\"', '"')
    if v.lower() in _SCALARS:
        return _SCALARS[v.lower()]
    for cast in (int, float):
        try:
            return cast(v)
        except ValueError:
            pass
    return v


def _strip_comment(line):
    """Remove a trailing '# comment' that is outside quotes."""
    quote = None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i].rstrip()
    return line.rstrip()


def _mini_yaml(text):
    """The subset of YAML used in headers: `key: value`, `[a, b]` lists, `- item` lists,
    quoted strings, numbers, true/false/null, and `>`/`|` multi-line text."""
    meta, lines, i = {}, text.splitlines(), 0
    while i < len(lines):
        raw = lines[i]
        line = _strip_comment(raw)
        i += 1
        if not line.strip():
            continue
        if raw[:1] in " \t" or ":" not in line:
            raise HeaderError(f"line {i}: expected 'key: value'")
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if value in (">", "|", ">-", "|-"):
            block = []
            while i < len(lines) and (not lines[i].strip() or lines[i][:1] in " \t"):
                block.append(lines[i].strip())
                i += 1
            meta[key] = (" " if value[0] == ">" else "\n").join(block).strip()
        elif value.startswith("["):
            if not value.endswith("]"):
                raise HeaderError(f"line {i}: list must end with ']'")
            inner = value[1:-1].strip()
            meta[key] = [_scalar(x) for x in inner.split(",")] if inner else []
        elif value == "":
            items = []
            while i < len(lines) and lines[i].lstrip().startswith("- "):
                items.append(_scalar(_strip_comment(lines[i]).lstrip()[2:]))
                i += 1
            meta[key] = items if items else None
        else:
            meta[key] = _scalar(value)
    return meta


def _parse_header(text):
    if yaml is not None:
        return yaml.safe_load(text) or {}
    return _mini_yaml(text)


def split_front_matter(text):
    """Return (metadata dict, body). A file without a header is all body."""
    text = text.lstrip("﻿")
    m = _FRONT.match(text)
    if not m:
        return {}, text.strip()
    meta = _parse_header(m.group(1))
    if not isinstance(meta, dict):
        raise ValueError("the header between the --- lines must be 'key: value' pairs")
    return meta, m.group(2).strip()


def describe_error(exc):
    """Short, human-readable error (YAML errors are multi-line by default)."""
    if isinstance(exc, HeaderError):
        return f"invalid header: {exc}"
    if yaml is not None and isinstance(exc, yaml.YAMLError):
        mark = getattr(exc, "problem_mark", None)
        where = f" (header line {mark.line + 1})" if mark is not None else ""
        return f"invalid header{where}: {getattr(exc, 'problem', None) or 'YAML syntax error'}"
    return str(exc)


def estimate_tokens(text):
    return max(1, round(len(text) / 4))


def _snapshot(paths):
    """Cheap change detector: names, sizes and modification times."""
    out = []
    for p in paths:
        try:
            st = p.stat()
            out.append((str(p), st.st_size, st.st_mtime_ns))
        except OSError:
            pass
    return tuple(sorted(out))


def _opt_number(meta, key, lo, hi, integer=False):
    v = meta.get(key)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int if integer else (int, float)) or not lo <= v <= hi:
        raise ValueError(f"'{key}' must be {'an integer' if integer else 'a number'} between {lo} and {hi}")
    return v


def _opt_list(meta, key):
    v = meta.get(key)
    if v is None:
        return []
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
        raise ValueError(f"'{key}' must be a list of names")
    return [x.strip() for x in v]


# --------------------------------------------------------------------------- personas

class PersonaStore:
    def __init__(self, folder: Path, fallback_prompt="You are a helpful assistant."):
        self.folder = folder
        self.fallback_prompt = fallback_prompt
        self._lock = threading.Lock()
        self._snap = None
        self.personas = []
        self.errors = []

    def _files(self):
        if not self.folder.is_dir():
            return []
        return [p for p in self.folder.glob("*.md") if p.is_file() and not p.name.startswith((".", "_"))]

    def get(self, integration_names=()):
        """Current personas (Default first), re-reading the folder if anything changed."""
        with self._lock:
            files = self._files()
            snap = _snapshot(files)
            if snap != self._snap:
                self._load(files, set(integration_names))
                self._snap = snap
            return self.personas

    def _load(self, files, integration_names):
        personas, errors = [], []
        for path in files:
            try:
                if path.stat().st_size > MAX_PERSONA_BYTES:
                    raise ValueError(f"file is larger than {MAX_PERSONA_BYTES // 1024} KB")
                meta, body = split_front_matter(path.read_text(encoding="utf-8"))
                if not body:
                    raise ValueError("the prompt (text below the header) is empty")
                is_default = path.stem.lower() == "default"
                name = "Default" if is_default else str(meta.get("name") or path.stem.replace("_", " ").replace("-", " ").title()).strip()
                reasoning = meta.get("reasoning")
                if isinstance(reasoning, bool):   # YAML reads unquoted on/off as true/false
                    reasoning = "on" if reasoning else "off"
                if reasoning is not None and reasoning not in REASONING_LEVELS:
                    raise ValueError(f"'reasoning' must be one of: {', '.join(REASONING_LEVELS)}")
                model = meta.get("model")
                if model is not None and (not isinstance(model, str) or not model.strip()):
                    raise ValueError("'model' must be a model key")
                tools = _opt_list(meta, "tools")
                unknown = [t for t in tools if integration_names and t not in integration_names]
                if unknown:
                    raise ValueError(f"unknown tools (not in config.json integrations): {', '.join(unknown)}")
                personas.append({
                    "name": name,
                    "file": path.name,
                    "description": str(meta.get("description") or "").strip(),
                    "system_prompt": body,
                    "temperature": _opt_number(meta, "temperature", 0, 1),
                    "reasoning": reasoning,
                    "model": model.strip() if model else None,
                    "tools": tools,
                    "skills": _opt_list(meta, "skills"),
                    "order": _opt_number(meta, "order", -1000, 1000, integer=True) or 0,
                    "tokens": estimate_tokens(body),
                })
            except (OSError, UnicodeDecodeError, ValueError, *_YAML_ERRORS) as exc:
                errors.append(f"{path.name}: {describe_error(exc)}")
        # Default first, then by 'order', then alphabetically; later duplicates of a name are ignored.
        personas.sort(key=lambda p: (p["name"] != "Default", p["order"], p["name"].lower()))
        seen, unique = set(), []
        for p in personas:
            if p["name"].lower() in seen:
                errors.append(f"{p['file']}: another persona is already named {p['name']!r}")
                continue
            seen.add(p["name"].lower())
            unique.append(p)
        if not unique or unique[0]["name"] != "Default":
            unique.insert(0, {"name": "Default", "file": None, "description": "", "system_prompt": self.fallback_prompt,
                              "temperature": None, "reasoning": None, "model": None, "tools": [], "skills": [],
                              "order": 0, "tokens": estimate_tokens(self.fallback_prompt)})
            if self.folder.is_dir():
                errors.append("default.md is missing — using a generic Default prompt")
        self.personas, self.errors = unique, errors
        for e in errors:
            print(f"[personas] {e}")

    def default_prompt(self, integration_names=()):
        return self.get(integration_names)[0]["system_prompt"]


def _dump_value(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return "[" + ", ".join(_dump_value(x) for x in v) + "]"
    if v in ("on", "off"):
        return v
    return '"' + str(v).replace('"', '\\"') + '"'


def migrate_personas(cfg_raw, folder: Path):
    """One-time export of the old config.json 'system_prompt'/'personas' into files.

    Only runs when the personas folder has no .md files yet; never overwrites anything.
    Returns the number of files written.
    """
    if folder.is_dir() and any(folder.glob("*.md")):
        return 0
    old = cfg_raw.get("personas")
    prompt = cfg_raw.get("system_prompt")
    if not isinstance(old, list) and not isinstance(prompt, str):
        return 0
    folder.mkdir(parents=True, exist_ok=True)
    written = 0

    def write(fname, meta, body):
        nonlocal written
        path = folder / fname
        if path.exists():
            return
        meta = {k: v for k, v in meta.items() if v not in (None, [], "")}
        header = "\n".join(f"{k}: {_dump_value(v)}" for k, v in meta.items())
        path.write_text(f"---\n{header}\n---\n\n{body.strip()}\n", encoding="utf-8")
        written += 1

    if isinstance(prompt, str) and prompt.strip():
        write("default.md", {"name": "Default", "temperature": cfg_raw.get("temperature")}, prompt)
    for i, p in enumerate(old or [], 1):
        if isinstance(p, dict) and isinstance(p.get("name"), str) and isinstance(p.get("system_prompt"), str):
            slug = re.sub(r"[^a-z0-9]+", "-", p["name"].lower()).strip("-") or f"persona-{i}"
            write(f"{slug}.md", {"name": p["name"], "order": i * 10, "temperature": p.get("temperature"),
                                 "reasoning": p.get("reasoning"), "model": p.get("model"), "tools": p.get("tools")},
                  p["system_prompt"])
    return written


# --------------------------------------------------------------------------- skills

class SkillStore:
    """Every folder (at any depth) under skills/ that contains a SKILL.md is a skill.
    Its id is the folder path relative to skills/, e.g. "security/yara-rules"."""

    def __init__(self, folder: Path, max_depth=4):
        self.folder = folder
        self.max_depth = max_depth
        self._lock = threading.Lock()
        self._snap = None
        self.skills = {}
        self.errors = []
        self.etag = '"empty"'

    def _skill_files(self):
        if not self.folder.is_dir():
            return []
        found = []
        root_depth = len(self.folder.parts)
        for dirpath, dirnames, filenames in os.walk(self.folder):
            depth = len(Path(dirpath).parts) - root_depth
            dirnames[:] = [d for d in dirnames if not d.startswith((".", "_"))] if depth < self.max_depth else []
            if "SKILL.md" in filenames and depth > 0:
                found.append(Path(dirpath) / "SKILL.md")
        return found

    def _watch_paths(self, skill_files):
        paths = list(skill_files)
        for s in self.skills.values():   # included files of known skills are watched too
            paths.extend(self.folder / s["id"] / inc for inc in s["includes"])
        return paths

    def get(self):
        with self._lock:
            files = self._skill_files()
            snap = _snapshot(self._watch_paths(files))
            if snap != self._snap:
                self._load(files)
                self._snap = _snapshot(self._watch_paths(files))
                self.etag = '"' + hashlib.sha256(repr(self._snap).encode()).hexdigest()[:16] + '"'
            return self.skills

    def _load(self, files):
        skills, errors = {}, []
        for path in files:
            sid = path.parent.relative_to(self.folder).as_posix()
            try:
                if path.stat().st_size > MAX_SKILL_BYTES:
                    raise ValueError(f"SKILL.md is larger than {MAX_SKILL_BYTES // 1024} KB")
                meta, body = split_front_matter(path.read_text(encoding="utf-8"))
                if not body:
                    raise ValueError("SKILL.md has no instructions below the header")
                includes = _opt_list(meta, "include")
                parts = [body]
                for inc in includes:
                    target = (path.parent / inc).resolve()
                    if path.parent.resolve() not in target.parents:
                        raise ValueError(f"include {inc!r} points outside the skill folder")
                    if not target.is_file():
                        raise ValueError(f"include {inc!r} not found")
                    parts.append(f"--- {inc} ---\n{target.read_text(encoding='utf-8').strip()}")
                content = "\n\n".join(parts)
                if len(content.encode()) > MAX_SKILL_BYTES:
                    raise ValueError(f"skill with its includes is larger than {MAX_SKILL_BYTES // 1024} KB")
                extra_files = sorted(p.relative_to(path.parent).as_posix() for p in path.parent.rglob("*")
                                     if p.is_file() and p.name != "SKILL.md" and not any(x.startswith(".") for x in p.parts))
                skills[sid] = {
                    "id": sid,
                    "name": str(meta.get("name") or path.parent.name).strip(),
                    "description": " ".join(str(meta.get("description") or "").split()),
                    "category": path.parent.parent.relative_to(self.folder).as_posix() if path.parent.parent != self.folder else "",
                    "content": content,
                    "includes": includes,
                    "files": extra_files[:50],
                    "hash": hashlib.sha256(content.encode()).hexdigest()[:12],
                    "tokens": estimate_tokens(content),
                }
            except (OSError, UnicodeDecodeError, ValueError, *_YAML_ERRORS) as exc:
                errors.append({"id": sid, "error": describe_error(exc)})
        self.skills, self.errors = dict(sorted(skills.items())), errors
        for e in errors:
            print(f"[skills] {e['id']}: {e['error']}")

    def content(self, sid):
        s = self.get().get(sid)
        return s["content"] if s else None

    def public_list(self):
        skills = self.get()
        return ([{k: v for k, v in s.items() if k != "content"} for s in skills.values()], list(self.errors))
