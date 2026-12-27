"""Folder → slot mapping: deterministic rules, never a guess.

One observation lives in one directory, its files named to the standard
``YYYYMMDD_<number>_<Name>_<LastName>[_<N>]_<POS|NEG|UNS>`` (station number
``N`` after the surname) plus ``.xlsx``, ``.csv``, ``.pyote_log.txt`` or
``.pymovie``/``.lc``. The rules below do not depend on that name: they are
``docs/client-conventions.md`` § 11,
and nothing else: no content sniffing, no classification. When a rule does not
pick exactly one file, that is an error naming the candidates and the flag that
settles it — a wrong guess costs an observer a bad submission.

Every file the five slots do not take becomes an **attachment**, under the
server's attachment rules, checked here before
anything is created so a folder the API would refuse fails before any call.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .errors import IotaHubError

#: Every slot the public API accepts, in the order a client fills them.
SLOTS = ("report", "lightcurve", "log", "vizier", "aperture_record")

#: The slots every observation needs. The light curve and log depend on the
#: result (POS/UNSURE need them, NEG does not), which only the server knows once
#: it has read the report: it reports them in ``readiness.missing_required``.
REQUIRED_SLOTS = ("report",)

#: The server's allow-list (``observation_file_validation.py``), slot by slot.
EXTENSIONS: dict[str, tuple[str, ...]] = {
    "report": (".xlsx", ".xls", ".json"),
    "lightcurve": (".csv",),
    "log": (".txt",),
    "vizier": (".dat",),
    "aperture_record": (".lc", ".pymovie"),
}

#: The CLI flag that overrides the rule for a slot, named in every error.
FLAGS = {slot: f"--{slot.replace('_', '-')}" for slot in SLOTS}

#: The declared ``slot`` of an attachment. It repeats; the five above do not.
ATTACHMENT_SLOT = "attachment"

#: The server's attachment rules (``file_limits`` and
#: ``BLOCKED_ATTACHMENT_EXTENSIONS`` in the API). Checked client-side only to
#: fail fast: the server enforces the same three and has the last word.
MAX_ATTACHMENTS = 25
ATTACHMENT_MAX_BYTES = 50 * 1024 * 1024
BLOCKED_ATTACHMENT_EXTENSIONS = frozenset(
    {
        ".exe",
        ".bat",
        ".cmd",
        ".sh",
        ".ps1",
        ".js",
        ".py",
        ".php",
        ".pl",
        ".rb",
        ".jar",
        ".msi",
        ".dll",
        ".so",
    }
)


class MappingError(IotaHubError):
    """A folder the rules cannot map to exactly one observation.

    Codes: ``ambiguous_files`` (two candidates for one slot, or two
    attachments with one filename),
    ``missing_files`` (a required slot has none, or a folder or an explicit
    path cannot be read), ``invalid_extension`` (an explicit override has the
    wrong extension), ``not_a_directory``, and the
    attachment rules: ``blocked_attachment``, ``attachment_too_large`` and
    ``too_many_attachments``.
    """


@dataclass
class FolderMapping:
    """What a directory maps to: the slots filled, the attachments, what was
    left alone (everything else with ``attachments=False``, and a chosen slot's
    other candidates) and the symlinks skipped."""

    directory: Path
    slots: dict[str, Path] = field(default_factory=dict)
    attachments: list[Path] = field(default_factory=list)
    ignored: list[Path] = field(default_factory=list)
    #: Symbolic links in the folder. Never mapped, never uploaded: a link
    #: uploads its *target's* bytes under the link's name, which is how a
    #: planted ``notes.txt -> ~/.ssh/id_ed25519`` would leave the machine and
    #: how a blocked extension would get past the blocklist.
    symlinks: list[Path] = field(default_factory=list)

    def missing_required(self) -> list[str]:
        """Required slots this mapping does not fill, in slot order."""
        return [slot for slot in REQUIRED_SLOTS if slot not in self.slots]


def map_folder(
    directory: str | Path,
    *,
    report: str | Path | None = None,
    lightcurve: str | Path | None = None,
    log: str | Path | None = None,
    vizier: str | Path | None = None,
    aperture_record: str | Path | None = None,
    attachments: bool = True,
    attach: list[str | Path] | tuple[str | Path, ...] = (),
) -> FolderMapping:
    """Map one directory to slots and attachments, or raise :class:`MappingError`.

    | Slot | Rule |
    |---|---|
    | ``report`` | exactly one ``.xlsx``/``.xls``/``.json`` |
    | ``lightcurve`` | at most one ``.csv`` |
    | ``log`` | at most one ``.txt`` whose name contains ``log`` |
    | ``vizier`` | at most one ``.dat`` |
    | ``aperture_record`` | at most one ``.lc``/``.pymovie`` |

    The listing is non-recursive and skips dotfiles, subdirectories and
    symbolic links (reported on ``symlinks``, so a caller can say why a file
    was not uploaded); extensions are matched case-insensitively. An explicit
    path replaces the
    rule for its slot and is checked only for its extension — the ``log`` name
    rule exists to tell two ``.txt`` files apart, and a caller who names the
    file has already done that.

    Explicit paths are used as given, so a relative one is relative to the
    current working directory, not to ``directory``. The folder's other
    candidates for an overridden slot are not attachments: they are reported
    on ``ignored``.

    Every other file in the listing is an attachment; ``attachments=False``
    leaves them out and reports them on ``ignored`` instead. ``attach`` adds
    files from anywhere (honoured either way), and a file it adds is not
    reported as ignored. The attachment rules are then checked for all of
    them at once (:func:`check_attachments`).
    """
    base = Path(directory)
    entries, symlinks = _list_folder(base)
    overrides = _overrides(
        report=report,
        lightcurve=lightcurve,
        log=log,
        vizier=vizier,
        aperture_record=aperture_record,
    )

    slots: dict[str, Path] = {}
    # Resolved, so an override spelled ``./dir/lc.csv`` still matches the
    # ``dir/lc.csv`` the listing produced and is not reported as ignored.
    claimed: set[Path] = set()
    # The folder's other candidates for an overridden slot. The caller chose a
    # different file for that slot, so these are not uploaded as attachments
    # either: a second light curve riding along would contradict the choice.
    displaced: set[Path] = set()
    for slot in SLOTS:
        candidates = [entry for entry in entries if _matches(slot, entry)]
        if slot in overrides:
            chosen = overrides[slot].resolve()
            slots[slot] = overrides[slot]
            claimed.add(chosen)
            displaced.update(
                entry.resolve() for entry in candidates if entry.resolve() != chosen
            )
            continue
        if len(candidates) > 1:
            raise _ambiguous(slot, candidates)
        if candidates:
            slots[slot] = candidates[0]
            claimed.add(candidates[0].resolve())

    leftovers = [entry for entry in entries if entry.resolve() not in claimed]
    mapping = FolderMapping(
        directory=base,
        slots=slots,
        attachments=[
            entry
            for entry in leftovers
            if attachments and entry.resolve() not in displaced
        ],
        ignored=[
            entry
            for entry in leftovers
            if not attachments or entry.resolve() in displaced
        ],
        symlinks=symlinks,
    )
    missing = mapping.missing_required()
    if missing:
        raise _missing(base, missing)

    seen = {path.resolve() for path in mapping.attachments}
    for value in attach:
        path = Path(value)
        if not os.path.isfile(path):
            raise MappingError(
                "missing_files",
                f"No such file to attach: {path}",
                hint="Check the path passed to --attach.",
                details={"missing": [ATTACHMENT_SLOT], "path": str(path)},
            )
        resolved = path.resolve()
        if resolved in seen or resolved in claimed:
            continue
        seen.add(resolved)
        mapping.attachments.append(path)
        # Attached on purpose, so it is no longer "not uploaded".
        mapping.ignored = [
            entry for entry in mapping.ignored if entry.resolve() != resolved
        ]
    check_attachments(mapping.attachments)
    return mapping


def check_readable(slot: str, path: Path) -> None:
    """Refuse an explicit path that is not a file this process can read.

    Opening it is the one test that covers every way a path goes bad, on every
    platform: not there, a directory (which Windows reports as access denied),
    no permission.
    """
    try:
        with open(path, "rb"):
            pass
    except OSError as exc:
        raise MappingError(
            "missing_files",
            f"Cannot read the {slot} file {path}: {exc.strerror or exc}.",
            hint=f"Check the path given for the {slot} slot.",
            details={"missing": [slot], "path": str(path)},
        ) from exc


def check_attachments(paths: list[Path], *, already_attached: int = 0) -> None:
    """Apply the server's attachment rules to ``paths``, naming every offender.

    Blocked extensions first (trailing dots and spaces stripped, as the server
    does), then the per-file size, then the count, then repeated filenames:
    the server keeps only the last attachment of a name, compared
    case-sensitively. Each error lists all the files it applies to, so one run
    tells the observer everything to fix.
    """
    blocked = [path for path in paths if _blocked_extension(path.name)]
    if blocked:
        names = ", ".join(path.name for path in blocked)
        raise MappingError(
            "blocked_attachment",
            f"The API refuses these file types as attachments: {names}.",
            hint=(
                "Move them out of the folder, or pass --no-attachments to upload "
                "only the report, light curve, log, VizieR and aperture record "
                "files."
            ),
            details={
                "files": [path.name for path in blocked],
                "blocked_extensions": sorted(BLOCKED_ATTACHMENT_EXTENSIONS),
            },
        )
    too_large = [path for path in paths if path.stat().st_size > ATTACHMENT_MAX_BYTES]
    if too_large:
        names = ", ".join(
            f"{path.name} ({path.stat().st_size} bytes)" for path in too_large
        )
        raise MappingError(
            "attachment_too_large",
            f"Attachments may be at most {ATTACHMENT_MAX_BYTES} bytes (50 MB): "
            f"{names}.",
            hint="Move them out of the folder, or pass --no-attachments.",
            details={
                "files": [path.name for path in too_large],
                "max_size_bytes": ATTACHMENT_MAX_BYTES,
            },
        )
    total = already_attached + len(paths)
    if total > MAX_ATTACHMENTS:
        raise MappingError(
            "too_many_attachments",
            f"{total} attachments; an observation takes at most "
            f"{MAX_ATTACHMENTS}. Attachments: "
            f"{', '.join(path.name for path in paths)}.",
            hint="Move some out of the folder, or pass --no-attachments.",
            details={
                "files": [path.name for path in paths],
                "count": total,
                "max_allowed": MAX_ATTACHMENTS,
            },
        )
    names = [path.name for path in paths]
    repeated = [str(path) for path in paths if names.count(path.name) > 1]
    if repeated:
        raise MappingError(
            "ambiguous_files",
            f"Attachments must have different filenames: {', '.join(repeated)}.",
            hint=(
                "The API keeps one attachment per filename. Rename the files, or "
                "attach only one of each name."
            ),
            details={"slot": ATTACHMENT_SLOT, "candidates": repeated},
        )


def _blocked_extension(filename: str) -> str | None:
    """The blocked extension ``filename`` ends in, if any (the server's rule)."""
    name = filename.lower().rstrip(". ")
    return next(
        (ext for ext in BLOCKED_ATTACHMENT_EXTENSIONS if name.endswith(ext)), None
    )


# -- rules ------------------------------------------------------------------


def _list_folder(base: Path) -> tuple[list[Path], list[Path]]:
    """The folder's own visible regular files, and apart from them its symlinks.

    Both sorted by name, codepoint order: ``Path`` ordering is case-insensitive
    on Windows, and the attachments are declared in this order everywhere.
    ``is_file()`` follows a symlink, so the link test comes first: a link is
    reported, whatever it points at (a file, a directory, nothing).
    """
    try:
        if not base.is_dir():
            raise MappingError(
                "not_a_directory",
                f"{base} is not a directory.",
                hint="Pass the folder holding one observation's files.",
                details={"path": str(base)},
            )
        visible = sorted(
            (entry for entry in base.iterdir() if not entry.name.startswith(".")),
            key=lambda entry: entry.name,
        )
        symlinks = [entry for entry in visible if entry.is_symlink()]
        files = [
            entry for entry in visible if not entry.is_symlink() and entry.is_file()
        ]
        return files, symlinks
    except OSError as exc:
        raise MappingError(
            "missing_files",
            f"Cannot read the folder {base}: {exc.strerror or exc}.",
            hint="Check the folder's permissions.",
            details={"missing": list(REQUIRED_SLOTS), "directory": str(base)},
        ) from exc


def _matches(slot: str, path: Path) -> bool:
    if path.suffix.lower() not in EXTENSIONS[slot]:
        return False
    if slot == "log":
        return "log" in path.name.lower()
    return True


def _overrides(**paths: str | Path | None) -> dict[str, Path]:
    """The explicit paths, checked for existence and extension."""
    resolved: dict[str, Path] = {}
    for slot, value in paths.items():
        if value is None:
            continue
        path = Path(value)
        if not os.path.isfile(path):
            raise MappingError(
                "missing_files",
                f"No such file for the {slot} slot: {path}",
                hint=f"Check the path passed to {FLAGS[slot]}.",
                details={"missing": [slot], "path": str(path)},
            )
        allowed = EXTENSIONS[slot]
        if path.suffix.lower() not in allowed:
            raise MappingError(
                "invalid_extension",
                f"{path.name} is not a {slot} file: the API accepts "
                f"{', '.join(allowed)} in that slot.",
                hint=f"Pass a {allowed[0]} file to {FLAGS[slot]}.",
                details={
                    "slot": slot,
                    "filename": path.name,
                    "allowed_extensions": list(allowed),
                },
            )
        resolved[slot] = path
    return resolved


# -- errors -----------------------------------------------------------------


def _ambiguous(slot: str, candidates: list[Path]) -> MappingError:
    names = ", ".join(path.name for path in candidates)
    hint = f"Pass the one you mean: {FLAGS[slot]} PATH."
    if slot == "report":
        hint = (
            f"{hint} A folder holding several stations (_Surname_1_POS, "
            "_Surname_2_POS) is not supported yet: submit one observation per "
            "folder."
        )
    return MappingError(
        "ambiguous_files",
        f"{len(candidates)} files could be the {slot}: {names}.",
        hint=hint,
        details={"slot": slot, "candidates": [path.name for path in candidates]},
    )


def _missing(directory: Path, missing: list[str]) -> MappingError:
    flags = " ".join(f"{FLAGS[slot]} PATH" for slot in missing)
    return MappingError(
        "missing_files",
        f"{directory} has no {' or '.join(missing)} file "
        "(one .xlsx, .xls or .json file).",
        hint=f"Add the file to the folder, or name it explicitly: {flags}.",
        details={"missing": missing, "directory": str(directory)},
    )
