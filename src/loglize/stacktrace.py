"""Turns Python exceptions and tracebacks into the protocol's exception and frame shapes (PROTOCOL.md section 5)."""

from __future__ import annotations

import linecache
import os
import sys
import sysconfig
from types import FrameType, TracebackType
from typing import Any, Iterable

from .utils import safe_repr

_STDLIB = {os.path.normcase(p) for p in (sysconfig.get_paths().get("stdlib"), sysconfig.get_paths().get("platstdlib")) if p}
_SITE_MARKERS = ("site-packages", "dist-packages")
MAX_FRAMES = 100
CONTEXT_LINES = 5


def is_in_app(module: str | None, abs_path: str | None, in_app_include: Iterable[str], in_app_exclude: Iterable[str]) -> bool:
    mod = module or ""
    for prefix in in_app_include:
        if mod == prefix or mod.startswith(prefix + "."):
            return True
    for prefix in in_app_exclude:
        if mod == prefix or mod.startswith(prefix + "."):
            return False
    if mod == "loglize" or mod.startswith("loglize."):
        return False
    if not abs_path:
        return False
    norm = os.path.normcase(abs_path)
    if any(m in norm for m in _SITE_MARKERS):
        return False
    if any(norm.startswith(p) for p in _STDLIB):
        return False
    if norm.startswith("<"):
        return False
    return True


def _filename(abs_path: str, module: str | None) -> str:
    if module:
        base = module.replace(".", "/")
        if abs_path.endswith("__init__.py"):
            return base + "/__init__.py"
        return base + os.path.splitext(abs_path)[1]
    return os.path.basename(abs_path)


def _context(abs_path: str, lineno: int) -> dict[str, Any]:
    if not abs_path or not lineno:
        return {}
    lines = linecache.getlines(abs_path)
    if not lines or lineno > len(lines):
        return {}
    i = lineno - 1
    strip = lambda s: s.rstrip("\r\n")[:500]
    return {
        "pre_context": [strip(l) for l in lines[max(0, i - CONTEXT_LINES) : i]],
        "context_line": strip(lines[i]),
        "post_context": [strip(l) for l in lines[i + 1 : i + 1 + CONTEXT_LINES]],
    }


def frame_to_json(frame: FrameType, lineno: int, opts: dict[str, Any], with_vars: bool) -> dict[str, Any]:
    code = frame.f_code
    abs_path = code.co_filename
    module = frame.f_globals.get("__name__") if isinstance(frame.f_globals.get("__name__"), str) else None
    func = getattr(code, "co_qualname", None) or code.co_name
    out: dict[str, Any] = {
        "filename": _filename(abs_path, module) if not abs_path.startswith("<") else abs_path,
        "abs_path": abs_path,
        "function": func,
        "module": module,
        "lineno": lineno,
        "in_app": is_in_app(module, abs_path, opts.get("in_app_include") or (), opts.get("in_app_exclude") or ()),
    }
    if opts.get("include_source_context", True):
        out.update(_context(abs_path, lineno))
    if with_vars:
        out["vars"] = {k: safe_repr(v, 256) for k, v in list(frame.f_locals.items())[:50] if not k.startswith("__")}
    return out


def frames_from_traceback(tb: TracebackType | None, opts: dict[str, Any]) -> list[dict[str, Any]]:
    entries = []
    while tb is not None:
        if not tb.tb_frame.f_locals.get("__traceback_hide__"):
            entries.append((tb.tb_frame, tb.tb_lineno))
        tb = tb.tb_next
    if len(entries) > MAX_FRAMES:
        half = MAX_FRAMES // 2
        entries = entries[:half] + entries[-half:]
    with_vars = bool(opts.get("include_local_variables"))
    return [frame_to_json(f, ln, opts, with_vars) for f, ln in entries]


def frames_from_stack(opts: dict[str, Any], skip: int = 0) -> list[dict[str, Any]]:
    """Frames of the current call stack (for capture_message with attach_stacktrace), oldest first."""
    frame = sys._getframe(skip + 1)
    entries = []
    while frame is not None and len(entries) < MAX_FRAMES:
        mod = frame.f_globals.get("__name__", "")
        if not (isinstance(mod, str) and (mod == "loglize" or mod.startswith("loglize."))):
            entries.append((frame, frame.f_lineno))
        frame = frame.f_back
    entries.reverse()
    return [frame_to_json(f, ln, opts, False) for f, ln in entries]


def _type_name(exc: BaseException) -> tuple[str, str | None]:
    cls = type(exc)
    mod = cls.__module__ if cls.__module__ not in ("builtins", "__main__") else None
    return cls.__qualname__, mod


def exceptions_from_error(exc: BaseException, opts: dict[str, Any], mechanism: dict[str, Any] | None = None,
                          max_chain: int = 10) -> list[dict[str, Any]]:
    """Builds exception.values for an error and its cause chain, innermost (the raised one) last.

    Chain is __cause__ / __context__; exception groups add their sub-exceptions with parent ids.
    """
    out: list[dict[str, Any]] = []
    seen: set[int] = set()

    def add(e: BaseException, mech: dict[str, Any], parent_id: int | None) -> None:
        if id(e) in seen or len(out) >= max_chain:
            return
        seen.add(id(e))
        tname, mod = _type_name(e)
        exc_id = len(out)
        m = dict(mech)
        m["exception_id"] = exc_id
        if parent_id is not None:
            m["parent_id"] = parent_id
        is_group = hasattr(e, "exceptions") and isinstance(getattr(e, "exceptions"), (tuple, list))
        if is_group:
            m["is_exception_group"] = True
        value = str(e)
        notes = getattr(e, "__notes__", None)
        if isinstance(notes, list) and notes:
            value = (value + "\n" + "\n".join(str(n) for n in notes)).strip()
        entry: dict[str, Any] = {"type": tname, "value": value, "mechanism": m}
        if mod:
            entry["module"] = mod
        frames = frames_from_traceback(e.__traceback__, opts)
        if frames:
            entry["stacktrace"] = {"frames": frames}
        out.append(entry)
        if is_group:
            for i, sub in enumerate(e.exceptions):  # type: ignore[attr-defined]
                if isinstance(sub, BaseException):
                    add(sub, {"type": "chained", "source": "exceptions[%d]" % i, "handled": mech.get("handled", True)}, exc_id)
        cause = e.__cause__ or (None if e.__suppress_context__ else e.__context__)
        if cause is not None:
            src = "__cause__" if e.__cause__ is not None else "__context__"
            add(cause, {"type": "chained", "source": src, "handled": mech.get("handled", True)}, exc_id)

    add(exc, mechanism or {"type": "generic", "handled": True}, None)
    # Protocol order: the raised exception last, its causes before it.
    out.reverse()
    return out
