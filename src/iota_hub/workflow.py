"""The workflow layer: the part the API cannot do for you.

Mixed into :class:`~iota_hub.client.Client`, so a caller sees one object. Every
decision here — what to declare, when to re-initialize an upload, when a check
run is over, when it is safe to submit — is written down language-neutrally in
``docs/client-conventions.md``; this module is the Python rendering of it, and
the two change together.
"""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import shutil
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from ._http import sha256_base64
from .errors import IotaHubError, TransportError
from .files import (
    ATTACHMENT_SLOT,
    SLOTS,
    FolderMapping,
    check_attachments,
    check_readable,
    map_folder,
)
from .models import (
    PublicChecks,
    PublicDeclaredFile,
    PublicEventFileLink,
    PublicFileLink,
    PublicFinding,
    PublicObservation,
    PublicOWCCandidate,
    PublicSkippedCheck,
    PublicUploadTarget,
)

#: Polling policy (conventions § 8): 2 s, then x1.5, capped at 10 s.
POLL_FIRST_INTERVAL = 2.0
POLL_GROWTH = 1.5
POLL_CAP = 10.0

#: Default wait for a check run, in seconds.
POLL_TIMEOUT = 600.0

#: A run is over unless it is one of these. Testing the *non*-terminal values
#: means a status the API adds later ends the wait instead of hanging forever.
IN_FLIGHT = frozenset({"running", "pending"})

Progress = Callable[[str], None]


@dataclass
class SubmitResult:
    """What one ``submit_files`` / ``submit_folder`` call ended up doing.

    ``outcome`` is the vocabulary a script branches on (conventions § 12):

    | value | meaning |
    |---|---|
    | ``submitted`` | the observation is submitted (also when it already was) |
    | ``ready`` | clean, but ``submit=False`` left it a draft |
    | ``needs_attention`` | findings, missing items, or the run errored |
    | ``draft`` | ``wait=False``: uploaded and finalized, not waited on |
    """

    observation: PublicObservation
    submitted: bool
    outcome: str
    uploads: dict[str, str] = field(default_factory=dict)
    attachments: list[str] = field(default_factory=list)
    #: Filenames, like ``uploads`` and ``attachments``.
    ignored: list[str] = field(default_factory=list)
    #: Symbolic links found in the folder and skipped (``submit_folder`` only).
    symlinks: list[str] = field(default_factory=list)
    #: Taken from the draft as the checks left it, before any submit: the
    #: submitted observation no longer carries a draft's check run.
    skipped_checks: list[PublicSkippedCheck] = field(default_factory=list)
    owc_commands: list[str] = field(default_factory=list)
    #: Findings listed but not counted toward submit (:func:`advisory_findings`),
    #: taken from the draft like ``skipped_checks``.
    advisory_findings: list[PublicFinding] = field(default_factory=list)

    @property
    def observation_id(self) -> str:
        return self.observation.observation_id


class WorkflowMixin:
    """``submit_files``, ``wait_for_checks``, ``replace_file``, downloads."""

    # -- submitting --------------------------------------------------------

    def submit_files(
        self,
        files: Mapping[str, str | Path],
        *,
        attachments: Sequence[str | Path] = (),
        auto_submit_when_clean: bool = False,
        wait: bool = True,
        submit: bool = True,
        timeout: float = POLL_TIMEOUT,
        on_progress: Progress | None = None,
    ) -> SubmitResult:
        """Create a draft from ``{slot: path}``, upload, finalize, submit.

        The whole job in one call: declare every file with its size and base64
        SHA-256, POST each presigned target, finalize, wait for the observer
        checks and submit when — and only when — the draft polls back
        ``ready``. A draft that is not ready is left alone for the caller to
        fix (the findings are on the returned observation); it is never
        deleted, because a partial draft is recoverable in the web app.

        ``attachments`` are declared after the slots, as ``slot:
        "attachment"``, and checked against the attachment rules before
        anything is sent (:func:`iota_hub.files.check_attachments`).
        """
        paths = _paths(files)
        # The same file given twice is one attachment, not a filename clash.
        extras = list(
            {
                (path.name, os.path.realpath(path)): path
                for path in map(Path, attachments)
            }.values()
        )
        to_declare = [*paths.items(), *((ATTACHMENT_SLOT, p) for p in extras)]
        for slot, path in to_declare:
            check_readable(slot, path)
        check_attachments(extras)
        declared = [
            PublicDeclaredFile(
                slot=slot,
                filename=path.name,
                size=path.stat().st_size,
                sha256=sha256_base64(path),
            )
            for slot, path in to_declare
        ]
        uploads = {slot: path.name for slot, path in paths.items()}
        attached = [path.name for path in extras]

        _say(on_progress, f"Creating draft ({len(declared)} files)...")
        created = self.create_draft(
            declared,
            auto_submit_when_clean=auto_submit_when_clean,
            idempotency_key=_idempotency_key(),
        )
        observation_id = created.observation.observation_id

        try:
            # The API answers one target per declared file, in declared order; the
            # attachment targets are paired with the attachment paths by position.
            pending_extras = iter(extras)
            total = len(created.uploads)
            for index, target in enumerate(created.uploads, start=1):
                if target.slot == ATTACHMENT_SLOT:
                    path = next(pending_extras)
                    label = f"attachment {path.name}"
                else:
                    path = paths[target.slot]
                    label = target.slot
                _say(on_progress, f"Uploading {label} ({index}/{total})...")
                self._upload(observation_id, target, path, on_progress=on_progress)

            _say(on_progress, "Finalizing draft...")
            observation = self.finalize_draft(
                observation_id, idempotency_key=_idempotency_key()
            )

            checked: PublicObservation | None = None

            def result(observation: PublicObservation, submitted: bool, outcome: str):
                return SubmitResult(
                    observation,
                    submitted,
                    outcome,
                    uploads,
                    attached,
                    skipped_checks=skipped_checks(checked) if checked else [],
                    owc_commands=owc_commands(checked) if checked else [],
                    advisory_findings=(
                        advisory_findings(checked.checks) if checked else []
                    ),
                )

            if not wait:
                return result(observation, False, "draft")

            observation = self.wait_for_checks(
                observation_id, timeout=timeout, on_progress=on_progress
            )
            checked = observation
            # Warn, never block (conventions section 8a): a skipped check and an
            # unresolved OWC link are said out loud, and the submit goes ahead.
            for line in check_warnings(observation):
                _say(on_progress, line)
            # ``auto_submit_when_clean`` means the validation worker may have
            # submitted it while we polled; that is a success, not an oversight.
            if observation.submission_status == "submitted":
                return result(observation, True, "submitted")
            if not _is_ready(observation):
                return result(observation, False, "needs_attention")
            if not submit:
                return result(observation, False, "ready")

            # A submit on an observation that is already submitted -- a lost
            # response retried, or the auto-submit worker winning the race --
            # answers 200 with its current state: that is "submitted" too.
            _say(on_progress, "Submitting...")
            observation = self.submit_draft(
                observation_id,
                version=observation.version,
                idempotency_key=_idempotency_key(),
            )
            return result(observation, True, "submitted")
        except IotaHubError as error:
            # The draft exists and stays, and this call never returned its id:
            # without this it could only be found by listing drafts.
            error.details.setdefault("observation_id", observation_id)
            raise

    def submit_folder(
        self,
        directory: str | Path,
        *,
        report: str | Path | None = None,
        lightcurve: str | Path | None = None,
        log: str | Path | None = None,
        vizier: str | Path | None = None,
        aperture_record: str | Path | None = None,
        attachments: bool = True,
        attach: Sequence[str | Path] = (),
        auto_submit_when_clean: bool = False,
        wait: bool = True,
        submit: bool = True,
        timeout: float = POLL_TIMEOUT,
        on_progress: Progress | None = None,
    ) -> SubmitResult:
        """Map one directory to slots and attachments (``iota_hub.files``), submit.

        Every file the slots did not take is uploaded as an attachment;
        ``attachments=False`` leaves them out, and they come back on
        :attr:`SubmitResult.ignored`. Symbolic links are never uploaded and
        come back on :attr:`SubmitResult.symlinks`. ``attach`` adds files from
        elsewhere.
        """
        mapping: FolderMapping = map_folder(
            directory,
            report=report,
            lightcurve=lightcurve,
            log=log,
            vizier=vizier,
            aperture_record=aperture_record,
            attachments=attachments,
            attach=tuple(attach),
        )
        result = self.submit_files(
            mapping.slots,  # type: ignore[arg-type]
            attachments=mapping.attachments,
            auto_submit_when_clean=auto_submit_when_clean,
            wait=wait,
            submit=submit,
            timeout=timeout,
            on_progress=on_progress,
        )
        result.ignored = [path.name for path in mapping.ignored]
        result.symlinks = [path.name for path in mapping.symlinks]
        return result

    # -- polling -----------------------------------------------------------

    def wait_for_checks(
        self,
        observation_id: str,
        *,
        timeout: float = POLL_TIMEOUT,
        on_progress: Progress | None = None,
    ) -> PublicObservation:
        """Poll the draft until its observer check run is over.

        ``timeout`` bounds the time spent *waiting between* polls — the
        requests themselves are bounded by the transport's own timeout — so
        the wait is deterministic with an injected ``sleep`` and tests never
        sleep at all.
        """
        waited = 0.0
        interval = POLL_FIRST_INTERVAL
        while True:
            observation = self.get_observation(observation_id)
            if _checks_done(observation):
                return observation
            if waited >= timeout:
                raise IotaHubError(
                    "timeout",
                    f"The checks on {observation_id} were still running after "
                    f"{timeout:g}s.",
                    hint=(
                        "The run is still going; poll again with "
                        f"`iota-hub drafts show {observation_id}`."
                    ),
                    details={
                        "observation_id": observation_id,
                        "timeout": timeout,
                        "checks_status": (
                            observation.checks.status if observation.checks else None
                        ),
                    },
                )
            delay = min(interval, timeout - waited)
            _say(on_progress, "Waiting for checks...")
            self.http.sleep(delay)
            waited += delay
            interval = min(interval * POLL_GROWTH, POLL_CAP)

    # -- the fix loop ------------------------------------------------------

    def replace_file(
        self,
        observation_id: str,
        slot: str,
        path: str | Path,
        *,
        on_progress: Progress | None = None,
    ) -> PublicObservation:
        """Put a new file in one slot: init, upload, finalize.

        Uploading the current file again (same name and contents) succeeds and
        changes nothing, so it does not amend a submitted observation.
        """
        file = Path(path)
        check_readable(slot, file)
        _say(on_progress, f"Uploading {slot} ({file.name})...")
        target = self.init_file_upload(
            observation_id, slot, filename=file.name, sha256=sha256_base64(file)
        )
        self.http.upload_to_s3(target, file)
        return self.finalize_file_upload(
            observation_id,
            slot,
            file_key=target.file_key,
            filename=file.name,
            idempotency_key=_idempotency_key(),
        )

    def add_attachment(
        self,
        observation_id: str,
        path: str | Path,
        *,
        on_progress: Progress | None = None,
    ) -> PublicObservation:
        """Add one attachment: check the rules, init, upload, finalize.

        The blocklist and size are checked before any call; the count is the
        server's to enforce, since it depends on what the draft already holds.
        """
        file = Path(path)
        check_readable(ATTACHMENT_SLOT, file)
        check_attachments([file])
        _say(on_progress, f"Uploading attachment {file.name}...")
        target = self.init_attachment_upload(
            observation_id, filename=file.name, sha256=sha256_base64(file)
        )
        self.http.upload_to_s3(target, file)
        return self.finalize_attachment_upload(
            observation_id,
            file_key=target.file_key,
            attachment_id=str(target.attachment_id),
            filename=file.name,
            idempotency_key=_idempotency_key(),
        )

    # -- downloads ---------------------------------------------------------

    def download_files(
        self,
        kind: str,
        resource_id: str,
        dest: str | Path,
        *,
        slot: str | None = None,
        overwrite: bool = False,
        on_progress: Progress | None = None,
    ) -> list[Path]:
        """Download an observation's or an event's files into ``dest``.

        The links are presigned, so they are fetched **without** the API key.
        Nothing is skipped silently: an existing file is ``file_exists`` unless
        ``overwrite`` is set, a link S3 refuses (an expired one answers ``403``)
        is ``download_failed``, a network failure is ``transport_error``, and a
        destination that cannot be written is ``not_writable``. A file appears
        under its own name only once it is complete, so a failure never leaves
        a partial one, though files finished before it stay. ``dest`` is
        created only when there is something to put in it.
        """
        if kind == "observation":
            links = self.list_observation_files(resource_id).files
        elif kind == "event":
            links = self.list_event_files(resource_id).files
        else:
            raise ValueError(f"kind must be 'observation' or 'event', not {kind!r}")

        if slot is not None:
            links = [link for link in links if link.slot == slot]

        directory = Path(dest)
        if os.path.exists(directory) and not os.path.isdir(directory):
            raise _not_a_directory(directory)
        if not links:
            return []

        # Check every destination before writing any of it: a refusal halfway
        # through would leave the caller with a partial download.
        targets = [(link, directory / _safe_name(link)) for link in links]
        # Two links with one name would have the second overwrite the first,
        # --force or not. Compared case-insensitively: the default Windows and
        # macOS file systems are.
        seen: dict[str, PublicFileLink | PublicEventFileLink] = {}
        for link, out in targets:
            first = seen.setdefault(out.name.casefold(), link)
            if first is not link:
                raise IotaHubError(
                    "download_failed",
                    f"The API listed two files that would both be written to "
                    f"{out}: {first.filename!r} ({first.slot}) and "
                    f"{link.filename!r} ({link.slot}).",
                    hint=(
                        "Download them one slot at a time (--slot) into "
                        "separate directories."
                    ),
                    details={
                        "filename": out.name,
                        "slots": [first.slot, link.slot],
                    },
                )
        for link, out in targets:
            # Before file_exists, whose way out (--force) cannot help here.
            if os.path.isdir(out):
                raise IotaHubError(
                    "not_writable",
                    f"Cannot write {out}: a directory has that name.",
                    hint="Download into another directory, or move that one away.",
                    details={"path": str(out), "slot": link.slot},
                )
        if not overwrite:
            for link, out in targets:
                # lexists: a symlink is an existing file even when it dangles.
                if os.path.lexists(out):
                    raise _file_exists(out, link.slot)

        try:
            directory.mkdir(parents=True, exist_ok=True)
        except (FileExistsError, NotADirectoryError) as exc:
            raise _not_a_directory(directory) from exc
        except OSError as exc:
            raise _not_writable(directory, exc) from exc

        written: list[Path] = []
        for link, out in targets:
            _say(on_progress, f"Downloading {out.name}...")
            self._download(link.url, out, slot=link.slot, overwrite=overwrite)
            written.append(out)
        return written

    # -- internals ---------------------------------------------------------

    def _upload(
        self,
        observation_id: str,
        target: PublicUploadTarget,
        path: Path,
        *,
        on_progress: Progress | None = None,
    ) -> None:
        """POST one file, re-initializing its target once if that fails.

        A presigned target expires, so a failed upload is retried with a fresh
        one rather than blindly (conventions § 6). The fresh target belongs to
        the per-slot fix loop, so it is committed with the per-slot finalize:
        that is what drops the slot from the draft's ``pending_uploads``, and
        without it the collapsed finalize would keep answering
        ``409 upload_missing`` for the target that expired.
        """
        try:
            self.http.upload_to_s3(target, path)
            return
        except IotaHubError as error:
            # A local file that cannot be read will not read on a fresh target.
            if error.code == "missing_files":
                raise
            _say(on_progress, f"Retrying {target.slot} with a fresh upload target...")

        if target.slot == ATTACHMENT_SLOT:
            fresh = self.init_attachment_upload(
                observation_id, filename=path.name, sha256=sha256_base64(path)
            )
            self.http.upload_to_s3(fresh, path)
            self.finalize_attachment_upload(
                observation_id,
                file_key=fresh.file_key,
                attachment_id=str(fresh.attachment_id),
                filename=path.name,
                idempotency_key=_idempotency_key(),
            )
            # The declaration the expired target belonged to would otherwise
            # keep the collapsed finalize answering ``upload_missing``.
            self.delete_attachment(observation_id, str(target.attachment_id))
            return

        fresh = self.init_file_upload(
            observation_id, target.slot, filename=path.name, sha256=sha256_base64(path)
        )
        self.http.upload_to_s3(fresh, path)
        self.finalize_file_upload(
            observation_id,
            target.slot,
            file_key=fresh.file_key,
            filename=path.name,
            idempotency_key=_idempotency_key(),
        )

    def _download(self, url: str, out: Path, *, slot: str, overwrite: bool) -> None:
        # ``self.http.client`` sends no API key of its own (the key is a
        # per-request header on API calls), which is what a presigned URL wants.
        #
        # Written beside the destination and renamed on success, so a failure
        # leaves ``out`` as it was: never a partial file. The temp name is not
        # derived from ``out.name``, which may already be as long as a name can
        # be, and its leading dot keeps ``submit`` from ever picking it up.
        temp = out.parent / f".iota-hub-{uuid.uuid4().hex}.part"
        try:
            with self.http.client.stream("GET", url) as response:
                if not response.is_success:
                    response.read()
                    raise IotaHubError(
                        "download_failed",
                        f"The download link for {out.name} was refused with HTTP "
                        f"{response.status_code}.",
                        hint="Links expire; list the files again for fresh ones.",
                        details={"slot": slot, "filename": out.name},
                        status=response.status_code,
                    )
                with open(temp, "xb") as handle:
                    for chunk in response.iter_bytes():
                        handle.write(chunk)
            if overwrite:
                # An overwrite keeps the mode the caller gave the file. A
                # dangling symlink has no mode to keep, hence exists().
                if os.name != "nt" and os.path.exists(out):
                    shutil.copymode(out, temp)
                os.replace(temp, out)
            else:
                _publish_new(temp, out)
        except FileExistsError as exc:
            # Created at ``out`` after the preflight check: kept, not replaced.
            raise _file_exists(out, slot) from exc
        except httpx.HTTPError as exc:
            # The message names the file, not the URL: a presigned URL is a
            # credential for as long as it lasts.
            raise TransportError(
                f"download of {out.name} failed: {exc}",
                hint=(
                    "Check the connection, then download again (--force replaces "
                    "files already finished)."
                ),
                details={"slot": slot, "filename": out.name},
                cause=exc,
            ) from exc
        except OSError as exc:
            raise _not_writable(out, exc) from exc
        finally:
            # Suppressed: the unlink must not mask the error being raised, and
            # a directory that refused the write may refuse this too.
            with contextlib.suppress(OSError):
                temp.unlink()


# --------------------------------------------------------------------------
# next_actions → commands
# --------------------------------------------------------------------------
#
# The commands are printed for a person -- or an agent following SKILL.md -- to
# run, so every value spliced into one is server data that ends up on a command
# line. A value goes in only when it has the shape the server issues (the
# patterns below are the server's own); anything else becomes a placeholder,
# like the ``<path>`` the commands already carry. ``shlex.quote`` is the belt
# to that brace: for a value of the right shape it is a no-op, so the commands
# read the same on cmd.exe, which does not understand single quotes.

#: An observation id is a UUID.
_OBSERVATION_ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)
#: A finding's fingerprint is the first 16 hex digits of a SHA-256.
_FINGERPRINT = re.compile(r"[0-9a-f]{16}")
#: An OWC event id: four numeric groups (the asteroid one may carry a
#: ``_<n>`` satellite suffix), then one or more alphanumeric groups.
_OWC_EVENT_ID = re.compile(r"\d+-\d+(?:_\d+)?-\d+-\d+-[0-9A-Za-z]+(?:-[0-9A-Za-z]+)*")
#: A ``next_actions`` verb, known or not: a snake_case word, maybe ``:``-qualified.
_VERB = re.compile(r"[a-z0-9_]+(?::[a-z0-9_]+)?")


def _argument(value: str | None, pattern: re.Pattern[str], placeholder: str) -> str:
    """``value`` as one command-line word, or ``placeholder`` if it is not one."""
    if value is None or not pattern.fullmatch(value):
        return placeholder
    return shlex.quote(value)


def next_actions_commands(observation: PublicObservation) -> list[str]:
    """The literal ``iota-hub`` commands the API's ``next_actions`` ask for.

    Lives in the library, not the CLI, so a script that embeds the library
    prints the same guidance the CLI does. An unknown verb is never dropped:
    it becomes a pointer at ``iota-hub guide`` (the verbs are additive, and a
    client must not pretend a verb it does not know is not there).
    """
    observation_id = _argument(
        observation.observation_id, _OBSERVATION_ID, "<observation-id>"
    )
    commands: list[str] = []
    for verb in observation.next_actions:
        for command in _commands_for(verb, observation_id, observation):
            if command not in commands:
                commands.append(command)
    return commands


def _commands_for(
    verb: str, observation_id: str, observation: PublicObservation
) -> list[str]:
    if verb.startswith("upload:"):
        slot = verb.split(":", 1)[1]
        if slot not in (*SLOTS, ATTACHMENT_SLOT):
            slot = "<slot>"
        return [f"iota-hub drafts files add {observation_id} {slot} <path>"]
    if verb == "run_checks":
        return [f"iota-hub drafts check {observation_id}"]
    if verb == "poll":
        return [f"iota-hub drafts show {observation_id}"]
    if verb == "submit":
        return [f"iota-hub drafts submit {observation_id}"]
    if verb == "dismiss_or_fix":
        commands = [
            f"iota-hub drafts dismiss {observation_id} "
            f"{_argument(finding.fingerprint, _FINGERPRINT, '<fingerprint>')} "
            f'--note "why this is expected"'
            for finding in _open_findings(observation)
        ]
        commands.append(
            f"iota-hub drafts files add {observation_id} <slot> <path>"
            "   (fix the file instead of dismissing)"
        )
        return commands
    if verb == "confirm_asteroid_id":
        return [f"iota-hub drafts confirm-asteroid {observation_id}"]
    if verb == "resolve_event_files_conflict":
        return [
            "Resolve the staged event-files conflict in the web app: the "
            "public API has no verb for it."
        ]
    return [
        f"{_argument(verb, _VERB, '(unrecognized next action)')}: see iota-hub guide"
    ]


# --------------------------------------------------------------------------
# Skipped checks and the OWC link: warn, never block
# --------------------------------------------------------------------------

#: The OWC choices under which a draft is linked, or deliberately not.
#: ``report`` is the event the JSON report itself named.
SETTLED_OWC_CHOICES = frozenset(
    {"matched", "picked", "pasted", "report", "proceed_unlinked"}
)


def skipped_checks(observation: PublicObservation) -> list[PublicSkippedCheck]:
    """The checks of the latest run that did not run (conventions section 8a).

    A skipped check does not block submit on a draft created through the API,
    so a ``ready`` draft can still have some; a client has to say so, loudly, or
    nobody learns the check did not happen. On a draft created in the web app, a
    check with status ``error`` also has an open finding, which does block.
    """
    if observation.checks is None:
        return []
    return list(observation.checks.skipped)


def owc_unresolved(observation: PublicObservation) -> bool:
    """True when a draft has no OWC link and no deliberate "no link".

    Only a draft can be resolved from here, and only once the server has had
    its own go (``owc.resolution`` present): before that there is nothing to
    choose from.
    """
    owc = observation.owc
    return (
        observation.submission_status == "draft"
        and owc is not None
        and owc.resolution is not None
        and owc.choice not in SETTLED_OWC_CHOICES
    )


def owc_commands(observation: PublicObservation) -> list[str]:
    """The literal commands that settle an unresolved OWC link, or ``[]``."""
    if not owc_unresolved(observation):
        return []
    observation_id = _argument(
        observation.observation_id, _OBSERVATION_ID, "<observation-id>"
    )
    resolution = observation.owc.resolution  # type: ignore[union-attr]
    commands = [
        f"iota-hub drafts owc {observation_id} --pick "
        f"{_argument(candidate.owc_event_id, _OWC_EVENT_ID, '<owc-event-id>')}"
        for candidate in resolution.candidates  # type: ignore[union-attr]
    ]
    commands.append(f"iota-hub drafts owc {observation_id} --link <owc-url-or-id>")
    commands.append(f"iota-hub drafts owc {observation_id} --none")
    return commands


def check_warnings(observation: PublicObservation) -> list[str]:
    """The loud block to print once a check run is over, or ``[]``.

    Every skipped check with its reason, then an unresolved OWC link with its
    candidates and the commands that settle it. Plain ASCII apart from what
    the server's own reasons carry.
    """
    lines: list[str] = []
    skipped = skipped_checks(observation)
    if skipped:
        noun = "check" if len(skipped) == 1 else "checks"
        lines.append(
            f"WARNING: {len(skipped)} {noun} did not run on "
            f"{observation.observation_id}:"
        )
        lines.extend(
            f"  [{check.check_number}] {check.name}: {check.reason}"
            for check in skipped
        )
    if owc_unresolved(observation):
        resolution = observation.owc.resolution  # type: ignore[union-attr]
        reason = f": {resolution.reason}" if resolution.reason else ""  # type: ignore[union-attr]
        lines.append(f"WARNING: no OWC link ({resolution.status}){reason}")  # type: ignore[union-attr]
        candidates = resolution.candidates  # type: ignore[union-attr]
        if candidates:
            lines.append("  Candidates:")
            lines.extend(f"    {candidate_line(c)}" for c in candidates)
        lines.append("  To settle it (optional -- it never blocks submit):")
        lines.extend(f"    {command}" for command in owc_commands(observation))
    return lines


def candidate_line(candidate: PublicOWCCandidate) -> str:
    """One OWC candidate on one line: id, asteroid, star, magnitude, time."""
    parts = [
        candidate.owc_event_id,
        candidate.asteroid or "-",
        candidate.star or "-",
        f"mag {candidate.star_mag:.2f}" if candidate.star_mag is not None else "",
        candidate.closest_approach_utc or "",
    ]
    return "  ".join(part for part in parts if part)


# --------------------------------------------------------------------------
# Advisory findings: listed, not counted
# --------------------------------------------------------------------------

#: Checks whose findings the server lists on a draft created through the API
#: without counting them toward submit (conventions section 8b). Today only
#: observer check 13, File names: such a draft has no rename call yet.
ADVISORY_CHECK_CODES = frozenset({"file_name_consistency"})


def advisory_findings(checks: PublicChecks | None) -> list[PublicFinding]:
    """The undismissed findings the server lists but does not count as open.

    The API marks no finding as advisory; it leaves advisory findings out of
    ``checks.open_findings``. So a finding is advisory here only when its check
    is in :data:`ADVISORY_CHECK_CODES` *and* the server's open count is short
    of the undismissed findings by exactly that many. Anything else -- the
    check counted (a draft created in the web app, or once the API makes it
    blocking), or a gap this client cannot explain -- is ``[]``, and every
    undismissed finding is open, as the server's count then says.
    """
    if checks is None:
        return []
    undismissed = [f for f in checks.findings if f.dismissal is None]
    advisory = [f for f in undismissed if f.code in ADVISORY_CHECK_CODES]
    if advisory and len(undismissed) - checks.open_findings == len(advisory):
        return advisory
    return []


def _open_findings(observation: PublicObservation) -> list[PublicFinding]:
    """Undismissed findings that hold the draft back (advisory ones do not)."""
    checks = observation.checks
    if checks is None:
        return []
    advisory = {f.fingerprint for f in advisory_findings(checks)}
    return [
        f
        for f in checks.findings
        if f.dismissal is None and f.fingerprint not in advisory
    ]


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _not_a_directory(path: Path) -> IotaHubError:
    return IotaHubError(
        "not_a_directory",
        f"{path} is not a directory.",
        hint="Pass a directory to write the files into.",
        details={"path": str(path)},
    )


def _not_writable(path: Path, cause: OSError) -> IotaHubError:
    return IotaHubError(
        "not_writable",
        f"Cannot write {path}: {cause.strerror or cause}.",
        hint="Check the permissions, or download into another directory.",
        details={"path": str(path)},
    )


def _file_exists(path: Path, slot: str) -> IotaHubError:
    return IotaHubError(
        "file_exists",
        f"{path} already exists.",
        hint="Download into another directory, or overwrite it (--force).",
        details={"path": str(path), "slot": slot},
    )


def _publish_new(temp: Path, out: Path) -> None:
    """Give the finished ``temp`` the name ``out`` unless ``out`` exists.

    The existence check and the publish are one operation, so a file or
    symlink that appeared at ``out`` after the preflight check is never
    replaced: ``FileExistsError`` is raised instead. ``temp`` is left for the
    caller to remove.
    """
    if os.name == "nt":
        # On Windows, rename refuses an existing destination.
        os.rename(temp, out)
        return
    try:
        # link() refuses an existing destination, including a symlink.
        os.link(temp, out)
    except FileExistsError:
        raise
    except OSError:
        # No hard link (FAT, some network shares, ...): create ``out``
        # exclusively and copy into it. A FileExistsError from this open
        # propagates and leaves the other writer's file alone.
        target = open(out, "xb")  # noqa: SIM115 -- closed by the with below
        try:
            with target, open(temp, "rb") as source:
                shutil.copyfileobj(source, target)
        except BaseException:
            # Covers a failed copy and a failed flush on close alike, so an
            # incomplete file never keeps the final name.
            with contextlib.suppress(OSError):
                os.unlink(out)
            raise


def _safe_name(link: PublicFileLink | PublicEventFileLink) -> str:
    """The file's bare name, refusing one that does not name a file.

    ``filename`` comes from the server: everything before the last path
    separator is dropped. A name whose final component is empty (it ends in
    a separator), ``.`` or ``..``, that contains NUL, or that the file system
    cannot encode, is refused before any request.
    """
    # basename, not Path.name: Path normalizes "sub/" and "sub/." to "sub".
    name = os.path.basename(link.filename)
    try:
        # Not every platform's fsencode rejects NUL, hence the check below.
        os.fsencode(name)
        encodable = True
    except ValueError:  # UnicodeEncodeError, e.g. a lone surrogate on POSIX
        encodable = False
    if name in {"", ".", ".."} or "\x00" in link.filename or not encodable:
        raise IotaHubError(
            "download_failed",
            f"The API named a file this client will not write: {link.filename!r}.",
            hint="Download it from the web app, and report the filename.",
            details={"filename": link.filename, "slot": link.slot},
        )
    return name


def _paths(files: Mapping[str, str | Path]) -> dict[str, Path]:
    """``{slot: path}`` in slot order, with the slot names checked."""
    unknown = sorted(set(files) - set(SLOTS))
    if unknown:
        raise ValueError(
            f"unknown slot(s) {', '.join(unknown)}; expected {', '.join(SLOTS)}"
        )
    return {slot: Path(files[slot]) for slot in SLOTS if slot in files}


def _is_ready(observation: PublicObservation) -> bool:
    return observation.readiness is not None and observation.readiness.state == "ready"


def _checks_done(observation: PublicObservation) -> bool:
    """Terminal: the run finished, or there is nothing left to poll for."""
    if observation.submission_status == "submitted":
        return True
    checks = observation.checks
    if checks is None:
        # No run to wait for. A draft still missing a file says so with its
        # upload verbs and never emits ``poll``; waiting on it would hang.
        return "poll" not in observation.next_actions
    return checks.status not in IN_FLIGHT


def _idempotency_key() -> str:
    """One uuid4 per logical call; every transport retry of it reuses this."""
    return str(uuid.uuid4())


def _say(on_progress: Progress | None, message: str) -> None:
    if on_progress is not None:
        on_progress(message)
