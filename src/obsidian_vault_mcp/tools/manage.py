"""Management tools for the Obsidian vault MCP server."""

import logging

from ..links import update_links_for_move
from ..serialization import dumps
from ..vault import check_move, list_directory, move_path, delete_path, read_file
from ..write_events import fire_write
from ..write_guards import WriteRejected, _guard_write, _has_write_guards, _with_warnings

logger = logging.getLogger(__name__)


def vault_list(
    path: str = "",
    depth: int = 1,
    include_files: bool = True,
    include_dirs: bool = True,
    pattern: str | None = None,
) -> str:
    """List directory contents in the vault."""
    try:
        items = list_directory(
            path,
            depth=depth,
            include_files=include_files,
            include_dirs=include_dirs,
            pattern=pattern,
        )
        return dumps({"items": items, "total": len(items)})
    except ValueError as e:
        return dumps({"error": str(e)})
    except FileNotFoundError:
        return dumps({"error": f"Directory not found: {path}"})
    except Exception as e:
        logger.error(f"vault_list error: {e}")
        return dumps({"error": str(e)})


def _moved_content(source: str, destination: str):
    """The text a move carries, for the write guards, when either end is a .md file; else None.

    Judged by both ends: renaming notes.txt to notes.md lands a note as surely as a write does.
    """
    if not (source.lower().endswith(".md") or destination.lower().endswith(".md")):
        return None
    try:
        content, _ = read_file(source)
        return content
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def vault_move(source: str, destination: str, create_dirs: bool = True, dry_run: bool = False) -> str:
    """Move or rename a file or directory within the vault.

    Every reference to the moved note is repointed afterwards, the way Obsidian
    does on a rename: a link that followed the note before the move follows it
    after. The rewrite runs after the move and never undoes it, so if it fails
    the summary says so and the move still stands.

    dry_run moves nothing and writes nothing. It checks the move would be allowed
    and returns the same links summary plus a diff for each file, so the caller
    sees how many notes a move would edit before making it.
    """
    try:
        if dry_run:
            check_move(source, destination, create_dirs)
            return dumps({
                "source": source,
                "destination": destination,
                "moved": False,
                "dry_run": True,
                "links": update_links_for_move(source, destination, dry_run=True),
            })
        warnings = []
        if _has_write_guards():  # skips the extra validation and the source read when unguarded
            check_move(source, destination, create_dirs)  # validate before any guard sees the path
            warnings = _guard_write(destination, _moved_content(source, destination), operation="moved", source=source).warnings
        moved = move_path(source, destination, create_dirs=create_dirs)
        if moved:
            fire_write("moved", [source, destination])
        result = _with_warnings({"source": source, "destination": destination, "moved": moved}, warnings)

        if moved:
            summary = update_links_for_move(source, destination)
            result["links"] = summary
            if summary["files_updated"]:
                fire_write("updated", summary["files"])
        return dumps(result)
    except WriteRejected as e:
        return dumps({**e.response(destination), "source": source, "destination": destination, "moved": False})
    except ValueError as e:
        return dumps({"error": str(e), "source": source, "destination": destination})
    except Exception as e:
        logger.error(f"vault_move error: {e}")
        return dumps({"error": str(e), "source": source, "destination": destination})


def vault_delete(path: str, confirm: bool = False) -> str:
    """Delete a file by moving it to .trash/ in the vault."""
    if not confirm:
        return dumps({
            "error": "Set confirm=true to execute deletion. Files are moved to .trash/, not hard deleted.",
            "path": path,
        })

    try:
        warnings = _guard_write(path, operation="deleted").warnings
        deleted = delete_path(path)
        if deleted:
            fire_write("deleted", [path])
        return dumps(_with_warnings({"path": path, "deleted": deleted}, warnings))
    except WriteRejected as e:
        return dumps({**e.response(path), "deleted": False})
    except ValueError as e:
        return dumps({"error": str(e), "path": path})
    except Exception as e:
        logger.error(f"vault_delete error: {e}")
        return dumps({"error": str(e), "path": path})
