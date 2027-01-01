"""The transport layer: one method per public ``operation_id``.

Each method is named by dropping the ``public_`` prefix from the operation id in
``spec/openapi.json`` (``public_create_draft`` → :meth:`Client.create_draft`),
takes the path and query parameters that operation documents, and returns the
response model that operation declares. Nothing here decides anything: mapping a
folder to slots, polling a check run, retrying a submit are the *workflow*
layer's job (design D15), and that layer is built on this one.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator
from pathlib import Path
from time import sleep as _default_sleep
from typing import Any, TypeVar
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ValidationError

from ._http import DEFAULT_BASE_URL, Transport, clean_api_key
from .errors import IotaHubError
from .models import (
    PublicCheckRequest,
    PublicCheckResponse,
    PublicChecks,
    PublicCollectRequest,
    PublicConnectRequest,
    PublicConnectStarted,
    PublicDeclaredFile,
    PublicDismissRequest,
    PublicDraftCreated,
    PublicDraftCreateRequest,
    PublicDraftUpdateRequest,
    PublicEvent,
    PublicEventFileList,
    PublicEventList,
    PublicFileList,
    PublicFinalizeAttachmentRequest,
    PublicFinalizeUploadRequest,
    PublicInitUploadRequest,
    PublicKeyExchangeRequest,
    PublicKeyExchangeResult,
    PublicObservation,
    PublicObservationList,
    PublicSignInStarted,
    PublicSubmitRequest,
    PublicUploadTarget,
)
from .workflow import WorkflowMixin

_Model = TypeVar("_Model", bound=BaseModel)

#: The draft fields the API clears on an explicit ``null``.
_CLEARABLE_DRAFT_FIELDS = frozenset({"comments", "owc_comment", "owc_signup_choice"})


class Client(WorkflowMixin):
    """A connection to one IOTA Hub deployment, authenticated by one API key.

    ``base_url`` is the API base; ``/public/v1`` is appended (design D16).
    Pass a pre-built :class:`~iota_hub._http.Transport` as ``http`` to share one
    connection pool, or to install a test transport.
    """

    def __init__(
        self,
        api_key: str = "",
        base_url: str = DEFAULT_BASE_URL,
        *,
        timeout: float = 30.0,
        max_retries: int = 4,
        transport: httpx.BaseTransport | None = None,
        user_agent: str | None = None,
        sleep: Callable[[float], None] = _default_sleep,
        http: Transport | None = None,
    ) -> None:
        self.http = http or Transport(
            api_key,
            base_url,
            timeout=timeout,
            max_retries=max_retries,
            transport=transport,
            user_agent=user_agent,
            sleep=sleep,
        )

    def close(self) -> None:
        self.http.close()

    def upload_to_s3(
        self, target: PublicUploadTarget, path_or_bytes: str | Path | bytes
    ) -> None:
        """POST one file to the upload target an init or create call returned.

        The API key is not sent: the target's form fields are the credential.
        """
        self.http.upload_to_s3(target, path_or_bytes)

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ---------------------------------------------------------------- writes

    def create_draft(
        self,
        files: list[PublicDeclaredFile] | list[dict[str, Any]] | None = None,
        *,
        auto_submit_when_clean: bool = False,
        idempotency_key: str | None = None,
    ) -> PublicDraftCreated:
        """``public_create_draft`` — create a draft and presign its uploads."""
        body = PublicDraftCreateRequest(
            files=files or [],
            auto_submit_when_clean=auto_submit_when_clean,
        )
        response = self.http.request(
            "POST",
            "/observations/drafts",
            json=_body(body),
            idempotency_key=idempotency_key,
        )
        return _parse(PublicDraftCreated, response)

    def finalize_draft(
        self, observation_id: str, *, idempotency_key: str | None = None
    ) -> PublicObservation:
        """``public_finalize_draft`` — commit the uploaded files. No body."""
        response = self.http.request(
            "POST",
            f"/observations/{_seg(observation_id)}/finalize",
            idempotency_key=idempotency_key,
        )
        return _parse(PublicObservation, response)

    def init_file_upload(
        self,
        observation_id: str,
        slot: str,
        *,
        filename: str,
        sha256: str | None = None,
    ) -> PublicUploadTarget:
        """``public_init_file_upload`` — presign one slot's replacement file."""
        response = self.http.request(
            "POST",
            f"/observations/{_seg(observation_id)}/files/{_seg(slot)}/upload/init",
            json=_body(PublicInitUploadRequest(filename=filename, sha256=sha256)),
        )
        return _parse(PublicUploadTarget, response)

    def finalize_file_upload(
        self,
        observation_id: str,
        slot: str,
        *,
        file_key: str,
        filename: str,
        idempotency_key: str | None = None,
    ) -> PublicObservation:
        """``public_finalize_file_upload`` — commit one uploaded file."""
        response = self.http.request(
            "POST",
            f"/observations/{_seg(observation_id)}/files/{_seg(slot)}/upload/finalize",
            json=_body(
                PublicFinalizeUploadRequest(file_key=file_key, filename=filename)
            ),
            idempotency_key=idempotency_key,
        )
        return _parse(PublicObservation, response)

    def delete_file(self, observation_id: str, slot: str) -> PublicObservation:
        """``public_delete_file`` — clear one slot."""
        response = self.http.request(
            "DELETE", f"/observations/{_seg(observation_id)}/files/{_seg(slot)}"
        )
        return _parse(PublicObservation, response)

    def init_attachment_upload(
        self,
        observation_id: str,
        *,
        filename: str,
        sha256: str | None = None,
    ) -> PublicUploadTarget:
        """``public_init_attachment_upload`` — presign one more attachment."""
        response = self.http.request(
            "POST",
            f"/observations/{_seg(observation_id)}/attachments/upload/init",
            json=_body(PublicInitUploadRequest(filename=filename, sha256=sha256)),
        )
        return _parse(PublicUploadTarget, response)

    def finalize_attachment_upload(
        self,
        observation_id: str,
        *,
        file_key: str,
        attachment_id: str,
        filename: str,
        idempotency_key: str | None = None,
    ) -> PublicObservation:
        """``public_finalize_attachment_upload`` — commit one uploaded attachment."""
        response = self.http.request(
            "POST",
            f"/observations/{_seg(observation_id)}/attachments/upload/finalize",
            json=_body(
                PublicFinalizeAttachmentRequest(
                    file_key=file_key, attachment_id=attachment_id, filename=filename
                )
            ),
            idempotency_key=idempotency_key,
        )
        return _parse(PublicObservation, response)

    def delete_attachment(
        self, observation_id: str, attachment_id: str
    ) -> PublicObservation:
        """``public_delete_attachment`` — remove one attachment by id.

        On a submitted observation an owner can remove only attachments they
        uploaded; any other is ``403 forbidden`` (:class:`AuthError`).
        """
        response = self.http.request(
            "DELETE",
            f"/observations/{_seg(observation_id)}/attachments/{_seg(attachment_id)}",
        )
        return _parse(PublicObservation, response)

    def run_checks(self, observation_id: str) -> PublicChecks:
        """``public_run_checks`` — start an observer check run (``202``)."""
        response = self.http.request(
            "POST", f"/observations/{_seg(observation_id)}/validation/runs"
        )
        return _parse(PublicChecks, response)

    def dismiss_finding(
        self, observation_id: str, fingerprint: str, *, note: str
    ) -> PublicChecks:
        """``public_dismiss_finding`` — dismiss one finding with a note."""
        response = self.http.request(
            "POST",
            f"/observations/{_seg(observation_id)}"
            f"/validation/findings/{_seg(fingerprint)}/dismiss",
            json=_body(PublicDismissRequest(note=note)),
        )
        return _parse(PublicChecks, response)

    def undo_dismissal(self, observation_id: str, fingerprint: str) -> PublicChecks:
        """``public_undo_dismissal`` — undo one dismissal."""
        response = self.http.request(
            "DELETE",
            f"/observations/{_seg(observation_id)}"
            f"/validation/findings/{_seg(fingerprint)}/dismiss",
        )
        return _parse(PublicChecks, response)

    def update_draft(
        self,
        observation_id: str,
        *,
        version: int,
        owc_link_choice: str | None = None,
        owc_event: str | None = None,
        confirm_unnumbered_asteroid_id: bool | None = None,
        comments: str | None = None,
        bypass_required_files: bool | None = None,
        owc_comment: str | None = None,
        owc_signup_choice: str | None = None,
        owc_signup_ref: str | None = None,
        clear: Collection[str] = (),
    ) -> PublicObservation:
        """``public_update_draft`` -- set the client-owned fields of a draft.

        Only the arguments given (not ``None``) are sent; the rest are left as
        they are on the server. To clear ``comments``, ``owc_comment`` or
        ``owc_signup_choice``, name it in ``clear`` (a list, not a string):
        it is sent as ``null``. Any other name, or one also given a value,
        is a ``ValueError``.
        """
        fields = {
            "owc_link_choice": owc_link_choice,
            "owc_event": owc_event,
            "confirm_unnumbered_asteroid_id": confirm_unnumbered_asteroid_id,
            "comments": comments,
            "bypass_required_files": bypass_required_files,
            "owc_comment": owc_comment,
            "owc_signup_choice": owc_signup_choice,
            "owc_signup_ref": owc_signup_ref,
        }
        given = {name: value for name, value in fields.items() if value is not None}
        for name in set(clear):
            if name not in _CLEARABLE_DRAFT_FIELDS:
                raise ValueError(f"cannot clear {name!r}")
            if name in given:
                raise ValueError(f"{name} is both set and cleared")
            given[name] = None
        request = PublicDraftUpdateRequest(version=version, **given)
        response = self.http.request(
            "PATCH",
            f"/observations/{_seg(observation_id)}",
            json=request.model_dump(mode="json", exclude_unset=True),
        )
        return _parse(PublicObservation, response)

    def submit_draft(
        self,
        observation_id: str,
        *,
        version: int | None = None,
        idempotency_key: str | None = None,
    ) -> PublicObservation:
        """``public_submit_draft`` — submit, echoing the version you last read.

        ``version`` is optional: without one the body is ``{}`` and the server
        submits the current version. An observation that is already submitted
        answers ``200`` with its current state, not an error.
        """
        response = self.http.request(
            "POST",
            f"/observations/{_seg(observation_id)}/submit",
            json=PublicSubmitRequest(version=version).model_dump(
                mode="json", exclude_none=True
            ),
            idempotency_key=idempotency_key,
        )
        return _parse(PublicObservation, response)

    def delete_draft(self, observation_id: str) -> None:
        """``public_delete_draft`` — throw away an unsubmitted draft (``204``)."""
        self.http.request("DELETE", f"/observations/{_seg(observation_id)}")

    # ----------------------------------------------------------------- reads

    def check_observation(
        self,
        *,
        asteroid_name: str,
        star_id: str,
        observed_date: str,
        asteroid_id: str | None = None,
        star_catalog: str | None = None,
        station: str | None = None,
    ) -> PublicCheckResponse:
        """``public_check_observation`` — do I already have this observation?

        Looks the observation up by its natural identity: your own draft or
        submission, else whether the event exists. ``observed_date`` is the
        UTC date, ``YYYY-MM-DD``. A read (``read`` scope), though it is a POST.
        """
        request = PublicCheckRequest(
            asteroid_id=asteroid_id,
            asteroid_name=asteroid_name,
            star_catalog=star_catalog,
            star_id=star_id,
            observed_date=observed_date,
            station=station,
        )
        response = self.http.request("POST", "/observations/check", json=_body(request))
        return _parse(PublicCheckResponse, response)

    def list_events(
        self,
        *,
        status: str | list[str] | None = None,
        asteroid_id: str | None = None,
        asteroid_name: str | None = None,
        star_id: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        observer_names: list[str] | None = None,
        waiting_for: str | None = None,
        assigned_reviewer_id: list[str] | None = None,
        sort_by: str | None = None,
        sort_order: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> PublicEventList:
        """``public_list_events`` — one page of events."""
        response = self.http.request(
            "GET",
            "/events",
            params={
                "status": _comma(status),
                "asteroid_id": asteroid_id,
                "asteroid_name": asteroid_name,
                "star_id": star_id,
                "date_from": date_from,
                "date_to": date_to,
                "observer_names": observer_names,
                "waiting_for": waiting_for,
                "assigned_reviewer_id": assigned_reviewer_id,
                "sort_by": sort_by,
                "sort_order": sort_order,
                "limit": limit,
                "cursor": cursor,
            },
        )
        return _parse(PublicEventList, response)

    def get_event(self, event_id: str) -> PublicEvent:
        """``public_get_event``."""
        response = self.http.request("GET", f"/events/{_seg(event_id)}")
        return _parse(PublicEvent, response)

    def list_event_files(self, event_id: str) -> PublicEventFileList:
        """``public_list_event_files`` — presigned download links."""
        response = self.http.request("GET", f"/events/{_seg(event_id)}/files")
        return _parse(PublicEventFileList, response)

    def list_observations(
        self,
        *,
        observer_names: list[str] | None = None,
        event_status_group: str | None = None,
        submission_status: str | None = None,
        asteroid_id: str | None = None,
        asteroid_name: str | None = None,
        star_id: str | None = None,
        result_type: list[str] | None = None,
        ungrouped_only: bool | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        sort_by: str | None = None,
        sort_order: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> PublicObservationList:
        """``public_list_observations`` — one page of observations."""
        response = self.http.request(
            "GET",
            "/observations",
            params={
                "observer_names": observer_names,
                "event_status_group": event_status_group,
                "submission_status": submission_status,
                "asteroid_id": asteroid_id,
                "asteroid_name": asteroid_name,
                "star_id": star_id,
                "result_type": result_type,
                "ungrouped_only": ungrouped_only,
                "date_from": date_from,
                "date_to": date_to,
                "sort_by": sort_by,
                "sort_order": sort_order,
                "limit": limit,
                "cursor": cursor,
            },
        )
        return _parse(PublicObservationList, response)

    def get_observation(self, observation_id: str) -> PublicObservation:
        """``public_get_observation`` — the resource a client polls."""
        response = self.http.request("GET", f"/observations/{_seg(observation_id)}")
        return _parse(PublicObservation, response)

    def list_observation_files(self, observation_id: str) -> PublicFileList:
        """``public_list_observation_files`` — presigned download links."""
        response = self.http.request(
            "GET", f"/observations/{_seg(observation_id)}/files"
        )
        return _parse(PublicFileList, response)

    # ---------------------------------------------------------- key exchange
    #
    # These calls send no Hub key: they are how an application without one
    # gets one. An OccultWatcher key goes in ``OW-ApiKey``; the Hub key comes
    # back in the result, which leaves it and ``collect_code`` out of ``repr``.

    def key_exchange(
        self, ow_api_key: str, *, client: str | None = None
    ) -> PublicKeyExchangeResult:
        """``public_key_exchange`` — trade an OccultWatcher key for a Hub key.

        ``client`` names the application; omitted, the Hub assumes ``tangra``.
        ``404 no_matching_account`` means start a sign-in instead.
        """
        response = self.http.request(
            "POST",
            "/key-exchange",
            json=_body(PublicKeyExchangeRequest(client=client)),
            headers=_ow_headers(ow_api_key),
            authenticate=False,
        )
        return _parse(PublicKeyExchangeResult, response)

    def key_exchange_sign_in_start(
        self, ow_api_key: str, *, client: str | None = None
    ) -> PublicSignInStarted:
        """``public_key_exchange_sign_in_start`` — start a browser sign-in."""
        response = self.http.request(
            "POST",
            "/key-exchange/sign-in",
            json=_body(PublicKeyExchangeRequest(client=client)),
            headers=_ow_headers(ow_api_key),
            authenticate=False,
        )
        return _parse(PublicSignInStarted, response)

    def key_exchange_connect_start(self, *, client: str) -> PublicConnectStarted:
        """``public_key_exchange_connect_start`` — connect without an OW key.

        For an application that does not hold the user's OccultWatcher key.
        ``client`` is the id the Hub registered for it; any other is ``422
        unknown_client``. Show ``user_code``, open ``verification_url``, then
        collect with :meth:`key_exchange_sign_in_collect`, within 2 minutes of
        the approval.
        """
        response = self.http.request(
            "POST",
            "/key-exchange/connect",
            json=_body(PublicConnectRequest(client=client)),
            authenticate=False,
        )
        return _parse(PublicConnectStarted, response)

    def key_exchange_sign_in_collect(
        self, request_id: str, *, collect_code: str
    ) -> PublicKeyExchangeResult:
        """``public_key_exchange_sign_in_collect`` — collect the key, once.

        For a sign-in or a connection. ``409 sign_in_pending`` until the user
        approves in the browser; ``410 sign_in_expired`` means start again.
        Sends neither a Hub key nor an OccultWatcher key.
        """
        response = self.http.request(
            "POST",
            f"/key-exchange/sign-in/{_seg(request_id)}/collect",
            json=_body(PublicCollectRequest(collect_code=collect_code)),
            authenticate=False,
        )
        return _parse(PublicKeyExchangeResult, response)

    # ------------------------------------------------------------ pagination

    def iter_events(self, **filters: Any) -> Iterator[PublicEvent]:
        """Every event matching the filters, following ``next_cursor``."""
        cursor: str | None = filters.pop("cursor", None)
        while True:
            page = self.list_events(cursor=cursor, **filters)
            yield from page.items
            cursor = page.next_cursor
            if not cursor:
                return

    def iter_observations(self, **filters: Any) -> Iterator[PublicObservation]:
        """Every observation matching the filters, following ``next_cursor``."""
        cursor: str | None = filters.pop("cursor", None)
        while True:
            page = self.list_observations(cursor=cursor, **filters)
            yield from page.items
            cursor = page.next_cursor
            if not cursor:
                return

    # --------------------------------------------------------------------
    # The workflow layer (design D15, docs/client-conventions.md) is mixed in
    # from ``iota_hub/workflow.py``: submit_folder / submit_files,
    # wait_for_checks, replace_file, download_files. It is hand-written on top
    # of the methods above, and nothing above this line may grow a policy
    # decision.
    # --------------------------------------------------------------------


def _parse(model: type[_Model], response: httpx.Response) -> _Model:
    """One successful response as its model, or ``invalid_response``.

    The error says which call and which fields, never the body: that is the
    server's data, and pydantic's own message would quote it. Hence the
    ``from None``, too.
    """
    try:
        return model.model_validate(response.json())
    except ValueError as exc:  # bad JSON and pydantic's ValidationError are both
        call = f"{response.request.method} {response.request.url.path}"
        details: dict[str, Any] = {"call": call}
        if isinstance(exc, ValidationError):
            details["fields"] = [
                ".".join(str(part) for part in error["loc"]) or "(the whole body)"
                for error in exc.errors(include_input=False)[:10]
            ]
        raise IotaHubError(
            "invalid_response",
            f"The API's answer to {call} is not what this client expects.",
            hint=(
                "Check the base URL, and upgrade iota-hub. If it persists, "
                "report the call and the fields named here."
            ),
            details=details,
            status=response.status_code,
        ) from None


def _seg(value: str) -> str:
    """One path segment, escaped."""
    return quote(str(value), safe="")


def _ow_headers(ow_api_key: str) -> dict[str, str]:
    """The OccultWatcher key as its header, checked like a Hub key."""
    key = clean_api_key(
        ow_api_key,
        field="ow_api_key",
        hint="Copy the OccultWatcher API key again, as one line.",
    )
    return {"OW-ApiKey": key}


def _comma(value: str | list[str] | None) -> str | None:
    """``status`` is comma-separated for OR, not a repeated parameter."""
    if isinstance(value, list):
        return ",".join(value) or None
    return value


def _body(request: BaseModel) -> dict[str, Any]:
    """One request model as the body to send.

    The request side is typed too: every body here is built from the
    ``Public*Request`` model of ``spec/openapi.json``. Nothing is dropped --
    a declared ``sha256`` of ``null`` is part of the body the API documents.
    """
    return request.model_dump(mode="json")
