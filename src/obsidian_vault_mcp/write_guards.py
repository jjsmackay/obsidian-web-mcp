"""In-process write-guard seam: the pre-write counterpart of ``write_events``.

Lets an extension VETO a vault mutation before it touches disk -- a schema check, a
protected-path rule, a secrets scan -- or approve it with warnings the agent sees in the
tool's response. The write listener in ``write_events`` runs after the write lands and so
can only react; this seam runs before and can refuse. Core stays a no-op callback list:
with zero guards the tools do no extra work and the stock server's behaviour is unchanged.

A guard receives one frozen ``WriteIntent`` and answers in one of three ways::

    from obsidian_vault_mcp.write_guards import WriteRejected, register_write_guard

    def overlaps(path, root="Templates"):
        # Whole components, either way round: a directory move names only the directory.
        return path is not None and (path == root or path.startswith(root + "/") or root.startswith(path + "/"))

    def guard(intent):
        if overlaps(intent.path) or overlaps(intent.source):
            raise WriteRejected("Templates/ is read-only")        # refuse
        if isinstance(intent.content, str) and "status:" not in intent.content:
            return ["status missing"]                              # approve, with warnings
        return None                                                # approve

    register_write_guard(guard)

It is a veto, never a transform: the intent is frozen, and core writes the content it
computed itself, never anything read back from the guard.

Unlike a listener, a guard FAILS CLOSED. Any exception other than ``WriteRejected`` also
refuses the write, as does any return value other than ``None`` or a ``list[str]``: a
guard that crashes, or returns ``False`` meaning "no", has not approved anything. A
coroutine function is refused at registration, because an un-awaited coroutine would
approve every write.

A rejected write returns the tool's usual error shape with ``"rejected": true`` and the
``WriteRejected`` payload merged in. Warnings, from an approval or from guards consulted
before a refusal, appear under ``"warnings"`` only when there are any. Guards are consulted
once per file; a batch reports per file. Guards run synchronously in the request path, so
keep them cheap. Dry runs do not consult guards.
"""

import inspect
import logging
from dataclasses import dataclass
from pathlib import Path

from . import config
from .vault import resolve_vault_path

logger = logging.getLogger(__name__)

# Registered at startup (before serving), consulted during request handling.
_write_guards: list = []


@dataclass(frozen=True)
class WriteIntent:
    """The mutation a guard is asked to approve.

    operation: "created" | "updated" | "moved" | "deleted".
    path:      vault-relative and canonical (symlinks resolved): where the write lands; for
               a delete, what is deleted.
    content:   the full resulting text, or bytes for a binary write; the source text for a
               moved ``.md``; a signed upload's staged file as a ``Path`` (outside the
               vault), so a large upload is not loaded into memory; ``None`` for a delete
               and any other move.
    source:    for "moved", the canonical source path; otherwise ``None``.

    A directory move or delete names the directory alone, not the files under it, so a
    path rule must treat ``path`` and ``source`` as possible ancestors of what it protects.
    """

    operation: str
    path: str
    content: str | bytes | Path | None = None
    source: str | None = None


class WriteRejected(Exception):
    """Raised by a write guard to refuse a mutation.

    ``payload`` is a dict merged into the tool's error response (e.g. ``{"errors": [...]}``);
    a plain string becomes ``{"reason": <string>}``. ``warnings`` are those returned by
    guards consulted before the refusal; core fills them in.
    """

    def __init__(self, payload=None, warnings=None):
        if payload is None:
            payload = {}
        elif not isinstance(payload, dict):
            payload = {"reason": str(payload)}
        self.payload = payload
        self.warnings = list(warnings or [])
        super().__init__(payload.get("reason") or "write rejected by guard")

    def response(self, path: str) -> dict:
        """The error response a tool returns for this rejection; core keys win over the payload."""
        result = {**self.payload, "error": str(self), "path": path, "rejected": True}
        return with_warnings(result, self.warnings)


def register_write_guard(callback) -> None:
    """Register a ``callback(intent: WriteIntent) -> None | list[str]`` consulted before a write.

    Raise ``WriteRejected`` to refuse; return ``None`` to approve, or a list of strings to
    approve with warnings. With no guards registered this seam is a no-op.
    """
    if not callable(callback):
        raise TypeError("a write guard must be callable")
    if inspect.iscoroutinefunction(callback) or inspect.iscoroutinefunction(getattr(callback, "__call__", None)):
        raise TypeError("a write guard must be synchronous; an un-awaited coroutine would approve every write")
    _write_guards.append(callback)


def has_write_guards() -> bool:
    """True when at least one guard is registered."""
    return bool(_write_guards)


def _refuse(guard, intent: WriteIntent, reason: str, warnings: list) -> WriteRejected:
    logger.error(
        "Write guard %s refused %s %s: %s", getattr(guard, "__name__", guard), intent.operation, intent.path, reason
    )
    return WriteRejected({"reason": f"write guard failed: {reason}"}, warnings)


def run_write_guards(intent: WriteIntent) -> list[str]:
    """Consult every guard in registration order and return their warnings.

    Raises ``WriteRejected`` on the first refusal, carrying the warnings gathered so far.
    Public so an extension that writes on its own path can gate those writes through the
    same guards; ``guard_write`` builds the intent with canonical paths.
    """
    warnings: list[str] = []
    for guard in _write_guards:
        try:
            result = guard(intent)
        except WriteRejected as e:
            e.warnings = warnings + e.warnings
            raise
        except Exception as e:
            raise _refuse(guard, intent, type(e).__name__, warnings) from e
        if result is None:
            continue
        if isinstance(result, list) and all(isinstance(w, str) for w in result):
            warnings.extend(result)
            continue
        if inspect.iscoroutine(result):
            result.close()  # never awaited; close it so it doesn't warn at garbage collection
        raise _refuse(guard, intent, f"returned {type(result).__name__}, not None or list[str]", warnings)
    return warnings


def _canonical(resolved: Path) -> str:
    return resolved.relative_to(config.VAULT_PATH.resolve()).as_posix()


def guard_write(
    path: str,
    content=None,
    *,
    operation: str | None = None,
    source: str | None = None,
    overwrite: bool = True,
) -> list[str]:
    """Consult the guards for a write to ``path`` and return their warnings.

    Paths are made canonical first. ``operation`` defaults to ``updated`` or ``created`` by
    whether the file exists now. A write the tool will refuse anyway is not put to the
    guards: a create-only write (``overwrite=False``) over an existing file, or a delete of
    a missing one. With no guards registered it returns before touching disk.
    """
    if not _write_guards:
        return []
    resolved = resolve_vault_path(path)
    exists = resolved.exists()
    if (exists and not overwrite) or (operation == "deleted" and not exists):
        return []
    if operation is None:
        operation = "updated" if exists else "created"
    canonical_source = _canonical(resolve_vault_path(source)) if source is not None else None
    return run_write_guards(WriteIntent(operation, _canonical(resolved), content, canonical_source))


def with_warnings(result: dict, warnings: list) -> dict:
    """Add ``warnings`` to a tool response when there are any; otherwise leave it unchanged."""
    if warnings:
        result["warnings"] = warnings
    return result
