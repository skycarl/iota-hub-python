"""The workflow layer: submit, poll, re-upload, download, next actions."""

from __future__ import annotations

import errno
import io
import json
import os
import re
import shutil
import stat
from pathlib import Path

import httpx
import pytest
from conftest import FIXTURES, MockAPI, body_of

from iota_hub import (
    ConflictError,
    IotaHubError,
    RequestError,
    TransportError,
    next_actions_commands,
    sha256_base64,
)
from iota_hub.models import PublicChecks, PublicObservation
from iota_hub.workflow import advisory_findings, check_warnings, owc_commands

OBSERVATION_DIR = FIXTURES / "observation"
REPORT = OBSERVATION_DIR / "20180305_9721_Doty_Observer_POS.xlsx"
LIGHTCURVE = OBSERVATION_DIR / "20180305_9721_Doty_Observer_POS.csv"
LOG = OBSERVATION_DIR / "20180305_9721_Doty_Observer_POS_pyote_log.txt"
FILES = {"report": REPORT, "lightcurve": LIGHTCURVE, "log": LOG}

OBS_ID = "6f1d2c3b-4a5e-4f60-9a7b-8c9d0e1f2a3b"
DRAFTS = "/public/v1/observations/drafts"
FINALIZE = f"/public/v1/observations/{OBS_ID}/finalize"
GET = f"/public/v1/observations/{OBS_ID}"
SUBMIT = f"/public/v1/observations/{OBS_ID}/submit"
BUCKET = "/staging-bucket"

UUID4 = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)


# -- scripting the API ------------------------------------------------------


def observation(**overrides):
    body = {
        "observation_id": OBS_ID,
        "submission_status": "draft",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "version": 4,
        "observer_user_id": "user_1",
        "metadata": {"observer_name": "Test Observer"},
        "next_actions": ["poll"],
    }
    body.update(overrides)
    return body


def readiness(state="ready", **overrides):
    body = {"state": state, "checks_current": True}
    body.update(overrides)
    return body


def upload_target(slot, filename, *, url=f"https://s3.example.test{BUCKET}", key=None):
    file_key = key or f"staging/{OBS_ID}/{slot}/{filename}"
    return {
        "slot": slot,
        "filename": filename,
        "upload_url": url,
        # Deliberately more than one field, so "in the order returned" and
        # "the file part last" are assertable.
        "fields": {"key": file_key, "policy": "b64policy", "x-amz-signature": "sig"},
        "file_key": file_key,
    }


def script_create(mock_api: MockAPI, *, slots=("report", "lightcurve", "log")):
    mock_api.json(
        "POST",
        DRAFTS,
        {
            "observation": observation(next_actions=[]),
            "uploads": [upload_target(slot, FILES[slot].name) for slot in slots],
        },
        status=201,
    )


def script_upload(mock_api: MockAPI, *responses, path=BUCKET):
    mock_api.add("POST", path, *(responses or (httpx.Response(204),)))


def form_field_names(request: httpx.Request) -> list[str]:
    """The multipart part names, in the order they were written.

    The lookbehind keeps ``filename="…"`` out of the list.
    """
    return re.findall(r'(?<!file)name="([^"]+)"', request.content.decode("latin-1"))


def requests_to(mock_api: MockAPI, path: str) -> list[httpx.Request]:
    return [r for r in mock_api.requests if r.url.path == path]


# -- the whole job ----------------------------------------------------------


def test_submit_files_creates_uploads_finalizes_waits_and_submits(
    client, mock_api, sleeps
):
    script_create(mock_api)
    script_upload(mock_api)
    mock_api.json(
        "POST", FINALIZE, observation(checks={"run_id": "r1", "status": "running"})
    )
    mock_api.json(
        "GET",
        GET,
        observation(checks={"run_id": "r1", "status": "running"}),
        status=200,
    )
    mock_api.json("GET", GET, observation(checks={"run_id": "r1", "status": "pending"}))
    mock_api.json(
        "GET",
        GET,
        observation(
            checks={"run_id": "r1", "status": "complete", "open_findings": 0},
            readiness=readiness(),
            next_actions=["submit"],
        ),
    )
    mock_api.json(
        "POST",
        SUBMIT,
        observation(
            submission_status="submitted",
            submitted_at="2026-01-02T00:00:00Z",
            version=5,
            next_actions=[],
        ),
    )

    messages: list[str] = []
    result = client.submit_files(FILES, on_progress=messages.append)

    assert result.outcome == "submitted"
    assert result.submitted is True
    assert result.observation.submission_status == "submitted"
    assert result.uploads == {
        "report": REPORT.name,
        "lightcurve": LIGHTCURVE.name,
        "log": LOG.name,
    }

    # Every file is declared with its real size and digest.
    declared = body_of(requests_to(mock_api, DRAFTS)[0])["files"]
    assert [item["slot"] for item in declared] == ["report", "lightcurve", "log"]
    assert declared[1] == {
        "slot": "lightcurve",
        "filename": LIGHTCURVE.name,
        "size": LIGHTCURVE.stat().st_size,
        "sha256": sha256_base64(LIGHTCURVE),
    }

    # The S3 posts carry the signed fields in order, the file last, no key.
    posts = requests_to(mock_api, BUCKET)
    assert len(posts) == 3
    for post in posts:
        assert form_field_names(post) == ["key", "policy", "x-amz-signature", "file"]
        assert "X-API-Key" not in post.headers

    # One uuid4 idempotency key per logical write, never reused.
    keys = [
        request.headers["Idempotency-Key"]
        for request in mock_api.requests
        if "Idempotency-Key" in request.headers
    ]
    assert len(keys) == 3  # create, finalize, submit
    assert all(UUID4.match(key) for key in keys)
    assert len(set(keys)) == 3

    # 2 s, then x1.5, and no sleep after the terminal poll.
    assert sleeps == [2.0, 3.0]
    assert body_of(requests_to(mock_api, SUBMIT)[0]) == {"version": 4}
    assert messages[0].startswith("Creating draft")
    assert "Uploading lightcurve (2/3)..." in messages
    assert "Waiting for checks..." in messages


def test_findings_are_never_submitted(client, mock_api):
    script_create(mock_api)
    script_upload(mock_api)
    mock_api.json("POST", FINALIZE, observation())
    mock_api.json(
        "GET",
        GET,
        observation(
            checks={
                "run_id": "r1",
                "status": "complete",
                "open_findings": 1,
                "findings": [
                    {
                        "check_number": 3,
                        "code": "star_mismatch",
                        "name": "Star mismatch",
                        "severity": "error",
                        "message": "The star id does not match the event.",
                        "fingerprint": "a1a1a1a1a1a1a1a1",
                    }
                ],
            },
            readiness=readiness("needs_attention", open_findings=1),
            next_actions=["dismiss_or_fix"],
        ),
    )

    result = client.submit_files(FILES)

    assert result.outcome == "needs_attention"
    assert result.submitted is False
    assert requests_to(mock_api, SUBMIT) == []
    assert result.observation.checks.findings[0].fingerprint == "a1a1a1a1a1a1a1a1"


def test_missing_required_is_needs_attention_too(client, mock_api):
    script_create(mock_api)
    script_upload(mock_api)
    mock_api.json("POST", FINALIZE, observation())
    mock_api.json(
        "GET",
        GET,
        observation(
            checks={"run_id": "r1", "status": "complete"},
            readiness=readiness("in_progress", missing_required=["star"]),
            next_actions=["upload:report"],
        ),
    )

    result = client.submit_files(FILES)

    assert result.outcome == "needs_attention"
    assert requests_to(mock_api, SUBMIT) == []


def test_submit_false_stops_at_ready(client, mock_api):
    script_create(mock_api)
    script_upload(mock_api)
    mock_api.json("POST", FINALIZE, observation())
    mock_api.json(
        "GET",
        GET,
        observation(
            checks={"run_id": "r1", "status": "complete"},
            readiness=readiness(),
            next_actions=["submit"],
        ),
    )

    result = client.submit_files(FILES, submit=False)

    assert result.outcome == "ready"
    assert result.submitted is False
    assert requests_to(mock_api, SUBMIT) == []


def test_wait_false_returns_the_finalized_draft(client, mock_api, sleeps):
    script_create(mock_api)
    script_upload(mock_api)
    mock_api.json(
        "POST", FINALIZE, observation(checks={"run_id": "r1", "status": "running"})
    )

    result = client.submit_files(FILES, wait=False)

    assert result.outcome == "draft"
    assert result.observation_id == OBS_ID
    assert requests_to(mock_api, GET) == []
    assert sleeps == []


def test_a_server_side_auto_submit_is_reported_as_submitted(client, mock_api):
    script_create(mock_api)
    script_upload(mock_api)
    mock_api.json("POST", FINALIZE, observation())
    mock_api.json(
        "GET",
        GET,
        observation(
            submission_status="submitted",
            checks={"run_id": "r1", "status": "complete"},
            next_actions=[],
        ),
    )

    result = client.submit_files(FILES, auto_submit_when_clean=True)

    assert body_of(requests_to(mock_api, DRAFTS)[0])["auto_submit_when_clean"] is True
    assert result.outcome == "submitted"
    assert result.submitted is True
    assert requests_to(mock_api, SUBMIT) == []


def test_submit_folder_reports_what_it_did_not_upload(client, mock_api, tmp_path):
    folder = tmp_path / "obs"
    folder.mkdir()
    for source in FILES.values():
        (folder / source.name).write_bytes(source.read_bytes())
    (folder / "_notes.txt").write_text("for the reviewer\n")

    script_create(mock_api)
    script_upload(mock_api)
    mock_api.json("POST", FINALIZE, observation())
    mock_api.json(
        "GET",
        GET,
        observation(
            checks={"run_id": "r1", "status": "complete"},
            readiness=readiness(),
        ),
    )
    mock_api.json("POST", SUBMIT, observation(submission_status="submitted"))

    result = client.submit_folder(folder, attachments=False)

    assert result.outcome == "submitted"
    assert result.ignored == ["_notes.txt"]
    assert result.attachments == []
    declared = body_of(requests_to(mock_api, DRAFTS)[0])["files"]
    assert [item["slot"] for item in declared] == ["report", "lightcurve", "log"]


def attachment_target(
    filename, attachment_id, *, url=f"https://s3.example.test{BUCKET}"
):
    target = upload_target(
        "attachment", filename, url=url, key=f"staging/{OBS_ID}/att_{attachment_id}"
    )
    target["attachment_id"] = attachment_id
    return target


def test_submit_folder_uploads_the_leftovers_as_attachments(client, mock_api, tmp_path):
    folder = tmp_path / "obs"
    folder.mkdir()
    for source in FILES.values():
        (folder / source.name).write_bytes(source.read_bytes())
    (folder / "X.pyote.png").write_bytes(b"png-bytes")
    (folder / "X_Tangra.xml").write_bytes(b"lc-bytes")
    (folder / ".hidden").write_bytes(b"never")

    mock_api.json(
        "POST",
        DRAFTS,
        {
            "observation": observation(next_actions=[]),
            "uploads": [
                *(upload_target(slot, FILES[slot].name) for slot in FILES),
                attachment_target("X.pyote.png", "att-1"),
                attachment_target("X_Tangra.xml", "att-2"),
            ],
        },
        status=201,
    )
    script_upload(mock_api)
    attached = [
        {
            "attachment_id": "att-1",
            "filename": "X.pyote.png",
            "size_bytes": 9,
            "uploaded_at": "2026-01-01T00:00:00Z",
        },
        {
            "attachment_id": "att-2",
            "filename": "X_Tangra.xml",
            "size_bytes": 8,
            "uploaded_at": "2026-01-01T00:00:00Z",
        },
    ]
    mock_api.json("POST", FINALIZE, observation(attachments=attached))
    mock_api.json(
        "GET",
        GET,
        observation(
            checks={"run_id": "r1", "status": "complete"},
            readiness=readiness(),
            attachments=attached,
        ),
    )

    messages: list[str] = []
    result = client.submit_folder(folder, submit=False, on_progress=messages.append)

    assert result.outcome == "ready"
    assert result.attachments == ["X.pyote.png", "X_Tangra.xml"]
    assert result.ignored == []
    assert [a.attachment_id for a in result.observation.attachments] == [
        "att-1",
        "att-2",
    ]

    declared = body_of(requests_to(mock_api, DRAFTS)[0])["files"]
    assert [item["slot"] for item in declared] == [
        "report",
        "lightcurve",
        "log",
        "attachment",
        "attachment",
    ]
    png = folder / "X.pyote.png"
    assert declared[3] == {
        "slot": "attachment",
        "filename": "X.pyote.png",
        "size": png.stat().st_size,
        "sha256": sha256_base64(png),
    }
    # Each attachment target got its own file, paired by position.
    posts = requests_to(mock_api, BUCKET)
    assert len(posts) == 5
    assert b"png-bytes" in posts[3].content
    assert b"lc-bytes" in posts[4].content
    assert "Uploading attachment X_Tangra.xml (5/5)..." in messages


def test_submit_files_checks_attachment_limits_before_any_call(
    client, mock_api, tmp_path
):
    blocked = tmp_path / "reduce.py"
    blocked.write_text("print()\n")

    with pytest.raises(IotaHubError) as excinfo:
        client.submit_files(FILES, attachments=[blocked])

    assert excinfo.value.code == "blocked_attachment"
    assert mock_api.requests == []


ATTACH_INIT = f"/public/v1/observations/{OBS_ID}/attachments/upload/init"
ATTACH_FINALIZE = f"/public/v1/observations/{OBS_ID}/attachments/upload/finalize"


def test_submit_files_refuses_two_attachments_with_one_filename(
    client, mock_api, tmp_path
):
    paths = [tmp_path / "a" / "plot.png", tmp_path / "b" / "plot.png"]
    for path in paths:
        path.parent.mkdir()
        path.write_bytes(b"png")
    report = tmp_path / "report.xlsx"
    report.write_bytes(b"xlsx")

    with pytest.raises(IotaHubError) as excinfo:
        client.submit_files({"report": report}, attachments=paths)

    assert excinfo.value.code == "ambiguous_files"
    assert mock_api.requests == []


def test_submit_files_declares_a_file_attached_twice_once(client, mock_api, tmp_path):
    plot = tmp_path / "plot.png"
    plot.write_bytes(b"png")
    report = tmp_path / "report.xlsx"
    report.write_bytes(b"xlsx")
    # Only the declaration matters here, so the create is refused.
    mock_api.json(
        "POST",
        "/public/v1/observations/drafts",
        {"code": "validation_error", "message": "stop here"},
        status=422,
    )

    with pytest.raises(IotaHubError) as excinfo:
        client.submit_files(
            {"report": report}, attachments=[plot, tmp_path / "." / "plot.png", plot]
        )

    assert excinfo.value.code == "validation_error"
    declared = json.loads(mock_api.last_request.content)["files"]
    assert [file["filename"] for file in declared] == ["report.xlsx", "plot.png"]


def test_an_expired_attachment_target_is_replaced_and_the_old_one_dropped(
    client, mock_api, tmp_path
):
    plot = tmp_path / "plot.png"
    plot.write_bytes(b"png")
    mock_api.json(
        "POST",
        DRAFTS,
        {
            "observation": observation(next_actions=[]),
            "uploads": [
                *(upload_target(slot, FILES[slot].name) for slot in FILES),
                attachment_target("plot.png", "att-old"),
            ],
        },
        status=201,
    )
    script_upload(
        mock_api,
        httpx.Response(204),
        httpx.Response(204),
        httpx.Response(204),
        httpx.Response(403, text="<Error>AccessDenied</Error>"),
    )
    mock_api.json(
        "POST",
        ATTACH_INIT,
        attachment_target(
            "plot.png", "att-new", url=f"https://s3.example.test{SECOND_BUCKET}"
        ),
    )
    script_upload(mock_api, httpx.Response(204), path=SECOND_BUCKET)
    mock_api.json("POST", ATTACH_FINALIZE, observation())
    mock_api.json(
        "DELETE", f"/public/v1/observations/{OBS_ID}/attachments/att-old", observation()
    )
    mock_api.json("POST", FINALIZE, observation())

    result = client.submit_files(FILES, attachments=[plot], wait=False)

    assert result.outcome == "draft"
    assert body_of(requests_to(mock_api, ATTACH_FINALIZE)[0]) == {
        "file_key": f"staging/{OBS_ID}/att_att-new",
        "attachment_id": "att-new",
        "filename": "plot.png",
    }
    # The stale declaration is dropped before the collapsed finalize.
    paths = [request.url.path for request in mock_api.requests]
    assert paths.index(
        f"/public/v1/observations/{OBS_ID}/attachments/att-old"
    ) < paths.index(FINALIZE)


# -- polling ----------------------------------------------------------------


def test_wait_for_checks_times_out(client, mock_api, sleeps):
    mock_api.json("GET", GET, observation(checks={"run_id": "r1", "status": "running"}))

    with pytest.raises(IotaHubError) as excinfo:
        client.wait_for_checks(OBS_ID, timeout=5.0)

    error = excinfo.value
    assert error.code == "timeout"
    assert error.details["observation_id"] == OBS_ID
    assert error.details["checks_status"] == "running"
    # The last wait is trimmed to what is left of the timeout.
    assert sleeps == [2.0, 3.0]
    assert len(requests_to(mock_api, GET)) == 3


def test_wait_for_checks_stops_when_there_is_nothing_to_poll(client, mock_api, sleeps):
    mock_api.json(
        "GET",
        GET,
        observation(
            readiness=readiness("in_progress", missing_required=["report"]),
            next_actions=["upload:report"],
        ),
    )

    result = client.wait_for_checks(OBS_ID)

    assert result.checks is None
    assert sleeps == []


def test_wait_for_checks_ends_on_an_unknown_terminal_status(client, mock_api):
    mock_api.json(
        "GET", GET, observation(checks={"run_id": "r1", "status": "cancelled"})
    )

    assert client.wait_for_checks(OBS_ID).checks.status == "cancelled"


# -- upload failures --------------------------------------------------------


SECOND_BUCKET = "/retry-bucket"
INIT_LIGHTCURVE = f"/public/v1/observations/{OBS_ID}/files/lightcurve/upload/init"
FINALIZE_LIGHTCURVE = (
    f"/public/v1/observations/{OBS_ID}/files/lightcurve/upload/finalize"
)


def script_expired_lightcurve(mock_api: MockAPI):
    script_create(mock_api)
    # report succeeds, lightcurve's target has expired, log succeeds.
    script_upload(
        mock_api,
        httpx.Response(204),
        httpx.Response(403, text="<Error>AccessDenied</Error>"),
        httpx.Response(204),
    )
    mock_api.json(
        "POST",
        INIT_LIGHTCURVE,
        upload_target(
            "lightcurve",
            LIGHTCURVE.name,
            url=f"https://s3.example.test{SECOND_BUCKET}",
            key=f"staging/{OBS_ID}/lightcurve/retry.csv",
        ),
    )


def test_an_expired_target_is_reinitialized_once_and_committed_per_slot(
    client, mock_api
):
    script_expired_lightcurve(mock_api)
    script_upload(mock_api, httpx.Response(204), path=SECOND_BUCKET)
    mock_api.json("POST", FINALIZE_LIGHTCURVE, observation())
    mock_api.json("POST", FINALIZE, observation())
    mock_api.json(
        "GET",
        GET,
        observation(
            checks={"run_id": "r1", "status": "complete"}, readiness=readiness()
        ),
    )
    mock_api.json("POST", SUBMIT, observation(submission_status="submitted"))

    result = client.submit_files(FILES)

    assert result.outcome == "submitted"
    assert len(requests_to(mock_api, INIT_LIGHTCURVE)) == 1
    assert body_of(requests_to(mock_api, INIT_LIGHTCURVE)[0]) == {
        "filename": LIGHTCURVE.name,
        "sha256": sha256_base64(LIGHTCURVE),
    }
    # The per-slot finalize is what drops the slot from ``pending_uploads``;
    # without it the collapsed finalize would answer ``upload_missing``.
    assert body_of(requests_to(mock_api, FINALIZE_LIGHTCURVE)[0]) == {
        "file_key": f"staging/{OBS_ID}/lightcurve/retry.csv",
        "filename": LIGHTCURVE.name,
    }


def test_a_second_upload_failure_raises_and_leaves_the_draft(client, mock_api):
    script_expired_lightcurve(mock_api)
    script_upload(mock_api, httpx.Response(403), path=SECOND_BUCKET)

    with pytest.raises(IotaHubError) as excinfo:
        client.submit_files(FILES)

    assert excinfo.value.code == "upload_failed"
    assert excinfo.value.details["slot"] == "lightcurve"
    # The draft stays, and this is the only place its id is reported.
    assert excinfo.value.details["observation_id"] == OBS_ID
    assert len(requests_to(mock_api, INIT_LIGHTCURVE)) == 1
    # Nothing was finalized, and the draft was not deleted for the caller.
    assert requests_to(mock_api, FINALIZE) == []
    assert requests_to(mock_api, GET) == []


def test_the_retry_after_an_expired_target_sends_the_whole_file_again(client, mock_api):
    script_expired_lightcurve(mock_api)
    script_upload(mock_api, httpx.Response(204), path=SECOND_BUCKET)
    mock_api.json("POST", FINALIZE_LIGHTCURVE, observation())
    mock_api.json("POST", FINALIZE, observation())

    client.submit_files(FILES, wait=False)

    expired = requests_to(mock_api, BUCKET)[1]
    (retried,) = requests_to(mock_api, SECOND_BUCKET)
    for request in (expired, retried):
        assert LIGHTCURVE.read_bytes() in request.content
        assert form_field_names(request)[-1] == "file"


def test_a_file_that_vanishes_mid_submit_is_missing_files_with_the_draft_id(
    client, mock_api, tmp_path
):
    files = {slot: tmp_path / path.name for slot, path in FILES.items()}
    for slot, path in files.items():
        path.write_bytes(FILES[slot].read_bytes())
    script_create(mock_api)
    script_upload(mock_api)

    def delete_the_lightcurve(on_progress_line: str) -> None:
        if on_progress_line.startswith("Uploading lightcurve"):
            files["lightcurve"].unlink()

    with pytest.raises(IotaHubError) as excinfo:
        client.submit_files(files, on_progress=delete_the_lightcurve)

    error = excinfo.value
    assert error.code == "missing_files"
    assert error.details["slot"] == "lightcurve"
    assert error.details["filename"] == LIGHTCURVE.name
    assert error.details["observation_id"] == OBS_ID
    # Only the report reached S3; an unreadable file is not retried on a new
    # target, and nothing after it was sent.
    assert len(requests_to(mock_api, BUCKET)) == 1
    assert requests_to(mock_api, INIT_LIGHTCURVE) == []
    assert requests_to(mock_api, FINALIZE) == []


# -- the fix loop -----------------------------------------------------------


def test_replace_file_inits_uploads_and_finalizes(client, mock_api):
    mock_api.json("POST", INIT_LIGHTCURVE, upload_target("lightcurve", LIGHTCURVE.name))
    script_upload(mock_api)
    mock_api.json("POST", FINALIZE_LIGHTCURVE, observation(version=6))

    result = client.replace_file(OBS_ID, "lightcurve", LIGHTCURVE)

    assert result.version == 6
    assert body_of(requests_to(mock_api, INIT_LIGHTCURVE)[0])["sha256"] == (
        sha256_base64(LIGHTCURVE)
    )
    assert form_field_names(requests_to(mock_api, BUCKET)[0])[-1] == "file"
    assert UUID4.match(
        requests_to(mock_api, FINALIZE_LIGHTCURVE)[0].headers["Idempotency-Key"]
    )


def test_add_attachment_inits_uploads_and_finalizes(client, mock_api, tmp_path):
    plot = tmp_path / "plot.png"
    plot.write_bytes(b"png")
    mock_api.json("POST", ATTACH_INIT, attachment_target("plot.png", "att-1"))
    script_upload(mock_api)
    mock_api.json("POST", ATTACH_FINALIZE, observation(version=7))

    result = client.add_attachment(OBS_ID, plot)

    assert result.version == 7
    assert body_of(requests_to(mock_api, ATTACH_INIT)[0]) == {
        "filename": "plot.png",
        "sha256": sha256_base64(plot),
    }
    assert body_of(requests_to(mock_api, ATTACH_FINALIZE)[0])["attachment_id"] == (
        "att-1"
    )
    assert UUID4.match(
        requests_to(mock_api, ATTACH_FINALIZE)[0].headers["Idempotency-Key"]
    )


def test_add_attachment_refuses_a_blocked_type_without_calling(
    client, mock_api, tmp_path
):
    script = tmp_path / "setup.exe"
    script.write_bytes(b"MZ")

    with pytest.raises(IotaHubError) as excinfo:
        client.add_attachment(OBS_ID, script)

    assert excinfo.value.code == "blocked_attachment"
    assert mock_api.requests == []


# -- downloads --------------------------------------------------------------


FILE_LIST = f"/public/v1/observations/{OBS_ID}/files"
REPORT_URL = "/download/report.xlsx"
CURVE_URL = "/download/curve.csv"


def script_file_list(mock_api: MockAPI):
    mock_api.json(
        "GET",
        FILE_LIST,
        {
            "observation_id": OBS_ID,
            "expires_in": 900,
            "files": [
                {
                    "slot": "report",
                    "filename": "report.xlsx",
                    "size_bytes": 12,
                    "url": f"https://s3.example.test{REPORT_URL}?sig=1",
                    "expires_in": 900,
                },
                {
                    "slot": "lightcurve",
                    "filename": "curve.csv",
                    "size_bytes": 4,
                    "url": f"https://s3.example.test{CURVE_URL}?sig=2",
                    "expires_in": 900,
                },
            ],
        },
    )


def test_download_files_writes_every_file_without_the_key(client, mock_api, tmp_path):
    script_file_list(mock_api)
    mock_api.add("GET", REPORT_URL, httpx.Response(200, content=b"report-bytes"))
    mock_api.add("GET", CURVE_URL, httpx.Response(200, content=b"t,v\n"))

    written = client.download_files("observation", OBS_ID, tmp_path / "out")

    assert [path.name for path in written] == ["report.xlsx", "curve.csv"]
    assert (tmp_path / "out" / "report.xlsx").read_bytes() == b"report-bytes"
    assert (tmp_path / "out" / "curve.csv").read_text() == "t,v\n"
    for request in requests_to(mock_api, REPORT_URL) + requests_to(mock_api, CURVE_URL):
        assert "X-API-Key" not in request.headers


def test_download_files_honours_the_slot_filter(client, mock_api, tmp_path):
    script_file_list(mock_api)
    mock_api.add("GET", CURVE_URL, httpx.Response(200, content=b"t,v\n"))

    written = client.download_files("observation", OBS_ID, tmp_path, slot="lightcurve")

    assert [path.name for path in written] == ["curve.csv"]
    assert requests_to(mock_api, REPORT_URL) == []


def test_download_files_refuses_to_overwrite(client, mock_api, tmp_path):
    script_file_list(mock_api)
    (tmp_path / "report.xlsx").write_bytes(b"mine")

    with pytest.raises(IotaHubError) as excinfo:
        client.download_files("observation", OBS_ID, tmp_path)

    assert excinfo.value.code == "file_exists"
    # Nothing was fetched: the check happens before the first byte is written.
    assert requests_to(mock_api, CURVE_URL) == []
    assert (tmp_path / "report.xlsx").read_bytes() == b"mine"


def test_a_file_created_during_the_download_is_not_overwritten(
    client, mock_api, tmp_path
):
    script_file_list(mock_api)
    mock_api.add("GET", REPORT_URL, httpx.Response(200, content=b"fresh"))
    report = tmp_path / "report.xlsx"

    with pytest.raises(IotaHubError) as excinfo:
        # The callback runs after the preflight check, like another writer.
        client.download_files(
            "observation",
            OBS_ID,
            tmp_path,
            slot="report",
            on_progress=lambda _: report.write_bytes(b"mine"),
        )

    assert excinfo.value.code == "file_exists"
    assert report.read_bytes() == b"mine"
    assert [path.name for path in tmp_path.iterdir()] == ["report.xlsx"]


def test_without_hard_links_a_new_file_is_still_published(
    client, mock_api, tmp_path, monkeypatch
):
    script_file_list(mock_api)
    mock_api.add("GET", REPORT_URL, httpx.Response(200, content=b"fresh"))

    def unsupported(*_args, **_kwargs):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "link", unsupported)

    client.download_files("observation", OBS_ID, tmp_path, slot="report")

    assert (tmp_path / "report.xlsx").read_bytes() == b"fresh"
    assert [path.name for path in tmp_path.iterdir()] == ["report.xlsx"]


def test_without_hard_links_a_file_created_during_the_download_is_kept(
    client, mock_api, tmp_path, monkeypatch
):
    script_file_list(mock_api)
    mock_api.add("GET", REPORT_URL, httpx.Response(200, content=b"fresh"))
    report = tmp_path / "report.xlsx"

    def unsupported(*_args, **_kwargs):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "link", unsupported)

    with pytest.raises(IotaHubError) as excinfo:
        client.download_files(
            "observation",
            OBS_ID,
            tmp_path,
            slot="report",
            on_progress=lambda _: report.write_bytes(b"mine"),
        )

    assert excinfo.value.code == "file_exists"
    assert report.read_bytes() == b"mine"
    assert [path.name for path in tmp_path.iterdir()] == ["report.xlsx"]


class _FullDisk(io.BufferedWriter):
    """A file whose buffered bytes cannot be flushed, as on a full disk."""

    def flush(self):
        raise OSError(errno.ENOSPC, "No space left on device")


def _copy_fails(source, target):
    target.write(source.read(2))
    raise OSError(errno.ENOSPC, "No space left on device")


@pytest.mark.skipif(os.name == "nt", reason="the copy fallback is POSIX only")
@pytest.mark.parametrize("failure", ["copy", "flush"])
def test_without_hard_links_a_failed_copy_leaves_no_file(
    client, mock_api, tmp_path, monkeypatch, failure
):
    script_file_list(mock_api)
    mock_api.add("GET", REPORT_URL, httpx.Response(200, content=b"fresh"))
    report = tmp_path / "report.xlsx"

    def unsupported(*_args, **_kwargs):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "link", unsupported)
    if failure == "copy":
        monkeypatch.setattr(shutil, "copyfileobj", _copy_fails)
    else:
        real_open = open

        def full_disk_open(file, mode="r", *args, **kwargs):
            if Path(file) == report and mode == "xb":
                return _FullDisk(io.FileIO(file, "xb"))
            return real_open(file, mode, *args, **kwargs)

        monkeypatch.setattr("iota_hub.workflow.open", full_disk_open, raising=False)

    with pytest.raises(IotaHubError) as excinfo:
        client.download_files("observation", OBS_ID, tmp_path, slot="report")

    assert excinfo.value.code == "not_writable"
    assert list(tmp_path.iterdir()) == []


def symlink_or_skip(link, target):
    """Plant a symlink, or skip where the platform will not let a test do so."""
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create a symlink here: {exc}")


def test_a_dangling_symlink_is_an_existing_file(client, mock_api, tmp_path):
    script_file_list(mock_api)
    mock_api.add("GET", REPORT_URL, httpx.Response(200, content=b"fresh"))
    mock_api.add("GET", CURVE_URL, httpx.Response(200, content=b"t,v\n"))
    curve = tmp_path / "curve.csv"
    # A relative target: readlink returns it as given on every platform.
    symlink_or_skip(curve, "missing")

    with pytest.raises(IotaHubError) as excinfo:
        client.download_files("observation", OBS_ID, tmp_path)

    assert excinfo.value.code == "file_exists"
    # Refused before any request: the link is untouched and nothing was written.
    assert requests_to(mock_api, REPORT_URL) == []
    assert requests_to(mock_api, CURVE_URL) == []
    assert curve.is_symlink()
    assert os.readlink(curve) == "missing"
    assert not (tmp_path / "report.xlsx").exists()


def test_download_files_overwrites_when_told_to(client, mock_api, tmp_path):
    script_file_list(mock_api)
    mock_api.add("GET", REPORT_URL, httpx.Response(200, content=b"fresh"))
    mock_api.add("GET", CURVE_URL, httpx.Response(200, content=b"t,v\n"))
    (tmp_path / "report.xlsx").write_bytes(b"stale")

    client.download_files("observation", OBS_ID, tmp_path, overwrite=True)

    assert (tmp_path / "report.xlsx").read_bytes() == b"fresh"


REFUSED_NAMES = ["..", ".", "", "sub/..", "sub/", "sub/.", "a\x00b"]
if os.name != "nt":
    # A lone surrogate cannot be encoded for a POSIX file system; Windows
    # file names can hold one.
    REFUSED_NAMES.append("a\ud800b")


@pytest.mark.parametrize("filename", REFUSED_NAMES)
def test_a_filename_that_names_no_file_is_refused(client, mock_api, tmp_path, filename):
    # Sent as ASCII JSON, so a lone surrogate travels as a \u escape, as a
    # server would send it.
    body = {
        "observation_id": OBS_ID,
        "expires_in": 900,
        "files": [
            {
                "slot": "report",
                "filename": filename,
                "size_bytes": 12,
                "url": f"https://s3.example.test{REPORT_URL}?sig=1",
                "expires_in": 900,
            }
        ],
    }
    mock_api.add(
        "GET",
        FILE_LIST,
        httpx.Response(
            200,
            content=json.dumps(body).encode("ascii"),
            headers={"content-type": "application/json"},
        ),
    )
    mock_api.add("GET", REPORT_URL, httpx.Response(200, content=b"fresh"))

    with pytest.raises(IotaHubError) as excinfo:
        client.download_files("observation", OBS_ID, tmp_path)

    assert excinfo.value.code == "download_failed"
    # Refused before any request: nothing was fetched and nothing was written.
    assert requests_to(mock_api, REPORT_URL) == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("second", ["report.xlsx", "REPORT.XLSX", "sub/report.xlsx"])
def test_two_files_with_one_name_are_refused(client, mock_api, tmp_path, second):
    link = {"size_bytes": 12, "expires_in": 900}
    mock_api.json(
        "GET",
        FILE_LIST,
        {
            "observation_id": OBS_ID,
            "expires_in": 900,
            "files": [
                {
                    **link,
                    "slot": "report",
                    "filename": "report.xlsx",
                    "url": f"https://s3.example.test{REPORT_URL}?sig=1",
                },
                {
                    **link,
                    "slot": "attachment",
                    "filename": second,
                    "url": f"https://s3.example.test{CURVE_URL}?sig=2",
                },
            ],
        },
    )

    with pytest.raises(IotaHubError) as excinfo:
        client.download_files("observation", OBS_ID, tmp_path, overwrite=True)

    assert excinfo.value.code == "download_failed"
    # Refused before any request: the second file never overwrote the first.
    assert requests_to(mock_api, REPORT_URL) == []
    assert requests_to(mock_api, CURVE_URL) == []
    assert list(tmp_path.iterdir()) == []


def test_an_expired_link_is_download_failed(client, mock_api, tmp_path):
    script_file_list(mock_api)
    mock_api.add("GET", REPORT_URL, httpx.Response(403, text="<Error>Expired</Error>"))

    with pytest.raises(IotaHubError) as excinfo:
        client.download_files("observation", OBS_ID, tmp_path)

    assert excinfo.value.code == "download_failed"
    assert excinfo.value.status == 403


class _DiesMidway(httpx.SyncByteStream):
    """A response body that delivers some bytes and then loses the connection."""

    def __iter__(self):
        yield b"partial"
        raise httpx.ReadError("connection reset")


def test_a_network_failure_on_a_download_is_transport_error(client, mock_api, tmp_path):
    script_file_list(mock_api)
    mock_api.add("GET", REPORT_URL, httpx.ConnectError("dns failure"))

    with pytest.raises(TransportError) as excinfo:
        client.download_files("observation", OBS_ID, tmp_path)

    assert excinfo.value.code == "transport_error"
    assert "report.xlsx" in excinfo.value.message
    # A presigned URL is a credential: it stays out of the message.
    assert "sig=" not in str(excinfo.value)
    assert excinfo.value.details == {"slot": "report", "filename": "report.xlsx"}
    assert list(tmp_path.iterdir()) == []


def test_a_transport_failure_midway_names_the_file_being_fetched(
    client, mock_api, tmp_path
):
    script_file_list(mock_api)
    mock_api.add("GET", REPORT_URL, httpx.Response(200, content=b"whole"))
    mock_api.add("GET", CURVE_URL, httpx.Response(200, stream=_DiesMidway()))

    with pytest.raises(TransportError) as excinfo:
        client.download_files("observation", OBS_ID, tmp_path)

    error = excinfo.value
    assert error.details == {"slot": "lightcurve", "filename": "curve.csv"}
    assert "--force" in error.hint
    assert error.status is None
    assert isinstance(error.cause, httpx.ReadError)


def test_a_download_that_dies_midway_leaves_no_partial_file(client, mock_api, tmp_path):
    script_file_list(mock_api)
    mock_api.add("GET", REPORT_URL, httpx.Response(200, stream=_DiesMidway()))

    with pytest.raises(TransportError):
        client.download_files("observation", OBS_ID, tmp_path)

    assert list(tmp_path.iterdir()) == []


def test_a_failed_overwrite_keeps_the_old_file(client, mock_api, tmp_path):
    script_file_list(mock_api)
    existing = tmp_path / "report.xlsx"
    existing.write_bytes(b"the old one")
    mock_api.add("GET", REPORT_URL, httpx.Response(200, stream=_DiesMidway()))

    with pytest.raises(TransportError):
        client.download_files("observation", OBS_ID, tmp_path, overwrite=True)

    assert existing.read_bytes() == b"the old one"
    assert [path.name for path in tmp_path.iterdir()] == ["report.xlsx"]


def test_files_finished_before_a_failure_stay_complete(client, mock_api, tmp_path):
    script_file_list(mock_api)
    mock_api.add("GET", REPORT_URL, httpx.Response(200, content=b"whole"))
    mock_api.add("GET", CURVE_URL, httpx.Response(200, stream=_DiesMidway()))

    with pytest.raises(TransportError):
        client.download_files("observation", OBS_ID, tmp_path)

    assert (tmp_path / "report.xlsx").read_bytes() == b"whole"
    assert [path.name for path in tmp_path.iterdir()] == ["report.xlsx"]


@pytest.mark.parametrize("overwrite", [False, True])
def test_a_refused_rename_is_not_writable_and_leaves_no_temp_file(
    client, mock_api, tmp_path, monkeypatch, overwrite
):
    script_file_list(mock_api)
    mock_api.add("GET", REPORT_URL, httpx.Response(200, content=b"whole"))

    def refuse(*_args, **_kwargs):
        raise PermissionError(13, "Permission denied")

    # os.replace publishes an overwrite; a new file goes through _publish_new.
    if overwrite:
        monkeypatch.setattr(os, "replace", refuse)
    else:
        monkeypatch.setattr("iota_hub.workflow._publish_new", refuse)

    with pytest.raises(IotaHubError) as excinfo:
        client.download_files(
            "observation", OBS_ID, tmp_path, slot="report", overwrite=overwrite
        )

    assert excinfo.value.code == "not_writable"
    assert excinfo.value.details["path"] == str(tmp_path / "report.xlsx")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes only")
def test_an_overwrite_keeps_the_files_mode(client, mock_api, tmp_path):
    script_file_list(mock_api)
    existing = tmp_path / "report.xlsx"
    existing.write_bytes(b"old")
    existing.chmod(0o600)
    (tmp_path / "curve.csv").write_bytes(b"old")
    mock_api.add("GET", REPORT_URL, httpx.Response(200, content=b"new"))
    mock_api.add("GET", CURVE_URL, httpx.Response(200, content=b"new"))

    client.download_files("observation", OBS_ID, tmp_path, overwrite=True)

    assert existing.read_bytes() == b"new"
    assert stat.S_IMODE(existing.stat().st_mode) == 0o600


def test_download_files_reads_event_files_too(client, mock_api, tmp_path):
    mock_api.json(
        "GET",
        "/public/v1/events/evt_1/files",
        {
            "event_id": "evt_1",
            "expires_in": 900,
            "files": [
                {
                    "slot": "damit",
                    "filename": "model.txt",
                    "size_bytes": 5,
                    "url": f"https://s3.example.test{REPORT_URL}",
                    "expires_in": 900,
                }
            ],
        },
    )
    mock_api.add("GET", REPORT_URL, httpx.Response(200, content=b"damit"))

    written = client.download_files("event", "evt_1", tmp_path)

    assert written == [tmp_path / "model.txt"]


def test_download_files_rejects_an_unknown_kind(client, tmp_path):
    with pytest.raises(ValueError, match="observation"):
        client.download_files("draft", OBS_ID, tmp_path)


# -- next_actions -----------------------------------------------------------


def with_actions(*verbs, checks=None) -> PublicObservation:
    return PublicObservation.model_validate(
        observation(next_actions=list(verbs), checks=checks)
    )


def test_every_verb_becomes_the_command_that_answers_it():
    assert next_actions_commands(with_actions("upload:report")) == [
        f"iota-hub drafts files add {OBS_ID} report <path>"
    ]
    assert next_actions_commands(with_actions("upload:lightcurve", "upload:log")) == [
        f"iota-hub drafts files add {OBS_ID} lightcurve <path>",
        f"iota-hub drafts files add {OBS_ID} log <path>",
    ]
    assert next_actions_commands(with_actions("run_checks")) == [
        f"iota-hub drafts check {OBS_ID}"
    ]
    assert next_actions_commands(with_actions("poll")) == [
        f"iota-hub drafts show {OBS_ID}"
    ]
    assert next_actions_commands(with_actions("submit")) == [
        f"iota-hub drafts submit {OBS_ID}"
    ]


def test_dismiss_or_fix_lists_one_command_per_open_finding():
    checks = {
        "run_id": "r1",
        "status": "complete",
        "open_findings": 2,
        "findings": [
            {
                "check_number": 1,
                "code": "a",
                "name": "A",
                "severity": "error",
                "message": "m",
                "fingerprint": "a1a1a1a1a1a1a1a1",
            },
            {
                "check_number": 2,
                "code": "b",
                "name": "B",
                "severity": "warning",
                "message": "m",
                "fingerprint": "b2b2b2b2b2b2b2b2",
            },
            {
                "check_number": 3,
                "code": "c",
                "name": "C",
                "severity": "warning",
                "message": "m",
                "fingerprint": "c3c3c3c3c3c3c3c3",
                "dismissal": {
                    "dismissed_by": "user_1",
                    "dismissed_at": "2026-01-01T00:00:00Z",
                    "note": "known",
                },
            },
        ],
    }

    commands = next_actions_commands(with_actions("dismiss_or_fix", checks=checks))

    assert commands[0] == (
        f"iota-hub drafts dismiss {OBS_ID} a1a1a1a1a1a1a1a1 "
        '--note "why this is expected"'
    )
    assert commands[1] == (
        f"iota-hub drafts dismiss {OBS_ID} b2b2b2b2b2b2b2b2 "
        '--note "why this is expected"'
    )
    # The dismissed finding is not offered again, and fixing is the other way.
    assert len(commands) == 3
    assert "files add" in commands[2]


def file_name_finding(fingerprint="f13f13f13f13f13f", **overrides):
    body = {
        "check_number": 13,
        "code": "file_name_consistency",
        "name": "File names",
        "severity": "warning",
        "message": "20180305_777_Example_Observer_POS.csv names another asteroid.",
        "fingerprint": fingerprint,
    }
    body.update(overrides)
    return body


def blocking_finding(fingerprint="a1a1a1a1a1a1a1a1"):
    return {
        "check_number": 3,
        "code": "star_mismatch",
        "name": "Star mismatch",
        "severity": "error",
        "message": "The star id does not match the event.",
        "fingerprint": fingerprint,
    }


def test_a_file_name_finding_the_server_does_not_count_is_advisory():
    checks = PublicChecks.model_validate(
        {
            "run_id": "r1",
            "status": "complete",
            "open_findings": 1,
            "findings": [blocking_finding(), file_name_finding()],
        }
    )

    assert [f.fingerprint for f in advisory_findings(checks)] == ["f13f13f13f13f13f"]


def test_a_file_name_finding_the_server_counts_is_open():
    """A web-created draft, or the API once the check blocks (#1019)."""
    checks = PublicChecks.model_validate(
        {
            "run_id": "r1",
            "status": "complete",
            "open_findings": 2,
            "findings": [blocking_finding(), file_name_finding()],
        }
    )

    assert advisory_findings(checks) == []


def test_a_gap_the_known_codes_do_not_explain_labels_nothing():
    checks = PublicChecks.model_validate(
        {
            "run_id": "r1",
            "status": "complete",
            "open_findings": 0,
            "findings": [blocking_finding(), file_name_finding()],
        }
    )

    assert advisory_findings(checks) == []
    assert advisory_findings(None) == []


def test_a_dismissed_file_name_finding_is_not_advisory():
    dismissal = {
        "dismissed_by": "user_1",
        "dismissed_at": "2026-01-01T00:00:00Z",
        "note": "named by the camera",
    }
    checks = PublicChecks.model_validate(
        {
            "run_id": "r1",
            "status": "complete",
            "open_findings": 0,
            "findings": [file_name_finding(dismissal=dismissal)],
        }
    )

    assert advisory_findings(checks) == []


def test_dismiss_or_fix_leaves_out_advisory_findings():
    checks = {
        "run_id": "r1",
        "status": "complete",
        "open_findings": 1,
        "findings": [blocking_finding(), file_name_finding()],
    }

    commands = next_actions_commands(with_actions("dismiss_or_fix", checks=checks))

    assert commands[0] == (
        f"iota-hub drafts dismiss {OBS_ID} a1a1a1a1a1a1a1a1 "
        '--note "why this is expected"'
    )
    assert len(commands) == 2
    assert not any("f13f13f13f13f13f" in command for command in commands)


def test_an_advisory_finding_does_not_stop_the_submit_and_is_kept(client, mock_api):
    script_create(mock_api)
    script_upload(mock_api)
    mock_api.json("POST", FINALIZE, observation())
    mock_api.json(
        "GET",
        GET,
        observation(
            created_via="api",
            checks={
                "run_id": "r1",
                "status": "complete",
                "open_findings": 0,
                "findings": [file_name_finding()],
            },
            readiness=readiness(),
            next_actions=["submit"],
        ),
    )
    mock_api.json(
        "POST",
        SUBMIT,
        observation(submission_status="submitted", version=5, next_actions=[]),
    )

    result = client.submit_files(FILES)

    assert result.outcome == "submitted"
    # The submitted observation has no check run; the finding is kept from
    # the draft, like the skipped checks.
    assert result.observation.checks is None
    assert [f.code for f in result.advisory_findings] == ["file_name_consistency"]


def test_web_only_verbs_say_so_and_unknown_verbs_point_at_the_guide():
    (command,) = next_actions_commands(with_actions("resolve_event_files_conflict"))
    assert "web app" in command
    assert next_actions_commands(with_actions("confirm_asteroid_id")) == [
        f"iota-hub drafts confirm-asteroid {OBS_ID}"
    ]

    assert next_actions_commands(with_actions("teleport")) == [
        "teleport: see iota-hub guide"
    ]


# The commands are run by people and agents, so a value spliced into one is
# only ever a value of the shape the server issues. A crafted one -- from a
# compromised server, or a third-party OWC feed -- becomes a placeholder.

HOSTILE = "x; rm -rf ~ #"


def test_an_observation_id_that_is_not_a_uuid_is_never_put_on_a_command_line():
    draft = PublicObservation.model_validate(
        observation(observation_id=HOSTILE, next_actions=["poll", "submit"])
    )

    commands = next_actions_commands(draft)

    assert commands == [
        "iota-hub drafts show <observation-id>",
        "iota-hub drafts submit <observation-id>",
    ]


def test_a_fingerprint_that_is_not_one_is_never_put_on_a_command_line():
    checks = {
        "run_id": "r1",
        "status": "complete",
        "open_findings": 1,
        "findings": [
            {
                "check_number": 1,
                "code": "a",
                "name": "A",
                "severity": "error",
                "message": "m",
                "fingerprint": HOSTILE,
            }
        ],
    }

    commands = next_actions_commands(with_actions("dismiss_or_fix", checks=checks))

    assert commands[0] == (
        f'iota-hub drafts dismiss {OBS_ID} <fingerprint> --note "why this is expected"'
    )
    assert not any(HOSTILE in command for command in commands)


def test_an_owc_event_id_that_is_not_one_is_never_put_on_a_command_line():
    draft = PublicObservation.model_validate(
        observation(
            owc={
                "choice": None,
                "owc_event_id": None,
                "owc_event_url": None,
                "resolution": {
                    "status": "ambiguous",
                    "candidates": [
                        {
                            "owc_event_id": HOSTILE,
                            "owc_event_url": "https://owc.example.test",
                        },
                        {
                            "owc_event_id": "1964-121_1-242136-646569-U088777",
                            "owc_event_url": "https://owc.example.test",
                        },
                        {
                            "owc_event_id": "1848-49808-171055-648956-T02013-1",
                            "owc_event_url": "https://owc.example.test",
                        },
                        # A UUID is not an OWC id: the second group is not numeric.
                        {
                            "owc_event_id": OBS_ID,
                            "owc_event_url": "https://owc.example.test",
                        },
                    ],
                },
            }
        )
    )

    commands = owc_commands(draft)

    assert commands[:4] == [
        f"iota-hub drafts owc {OBS_ID} --pick <owc-event-id>",
        f"iota-hub drafts owc {OBS_ID} --pick 1964-121_1-242136-646569-U088777",
        f"iota-hub drafts owc {OBS_ID} --pick 1848-49808-171055-648956-T02013-1",
        f"iota-hub drafts owc {OBS_ID} --pick <owc-event-id>",
    ]
    assert not any(HOSTILE in command for command in commands)
    # The candidate *listing* still shows the value as text (display is
    # sanitized at the CLI boundary); no command line in the block carries it.
    commands_in_block = [
        line for line in check_warnings(draft) if line.lstrip().startswith("iota-hub ")
    ]
    assert len(commands_in_block) == 6
    assert not any(HOSTILE in line for line in commands_in_block)


@pytest.mark.parametrize(
    ("verb", "expected"),
    [
        (HOSTILE, "(unrecognized next action): see iota-hub guide"),
        ("teleport:$(id)", "(unrecognized next action): see iota-hub guide"),
        ("upload:../etc", f"iota-hub drafts files add {OBS_ID} <slot> <path>"),
        ("upload:attachment", f"iota-hub drafts files add {OBS_ID} attachment <path>"),
        ("new_verb:qualified", "new_verb:qualified: see iota-hub guide"),
    ],
)
def test_a_verb_is_only_echoed_when_it_is_shaped_like_one(verb, expected):
    assert next_actions_commands(with_actions(verb)) == [expected]


def test_the_commands_are_plain_ascii():
    """A non-UTF-8 Windows console has to survive everything we print."""
    for command in next_actions_commands(
        with_actions("poll", "confirm_asteroid_id", "resolve_event_files_conflict")
    ):
        command.encode("ascii")


def test_progress_messages_are_plain_ascii(client, mock_api):
    script_create(mock_api)
    script_upload(mock_api)
    mock_api.json("POST", FINALIZE, observation())
    mock_api.json(
        "GET", GET, observation(checks={"run_id": "r1", "status": "complete"})
    )

    messages: list[str] = []
    client.submit_files(FILES, on_progress=messages.append)

    assert messages
    for message in messages:
        message.encode("ascii")


def test_unknown_slots_are_rejected_before_anything_is_sent(client, mock_api):
    with pytest.raises(ValueError, match="attachment"):
        client.submit_files({"attachment": Path("notes.txt")})

    assert mock_api.requests == []


# -- the aperture record, submit-twice, check and amend ---------------------


def test_submit_folder_declares_and_uploads_the_aperture_record(
    client, mock_api, tmp_path
):
    folder = tmp_path / "obs"
    folder.mkdir()
    for source in FILES.values():
        (folder / source.name).write_bytes(source.read_bytes())
    record = folder / "X.pymovie"
    record.write_bytes(b"PYMOVIE\x00frames")
    mock_api.json(
        "POST",
        DRAFTS,
        {
            "observation": observation(next_actions=[]),
            "uploads": [
                *(upload_target(slot, path.name) for slot, path in FILES.items()),
                upload_target("aperture_record", record.name),
            ],
        },
        status=201,
    )
    script_upload(mock_api)
    mock_api.json("POST", FINALIZE, observation())

    result = client.submit_folder(folder, wait=False)

    declared = body_of(requests_to(mock_api, DRAFTS)[0])["files"]
    assert [item["slot"] for item in declared] == [
        "report",
        "lightcurve",
        "log",
        "aperture_record",
    ]
    assert declared[3]["filename"] == "X.pymovie"
    assert declared[3]["size"] == record.stat().st_size
    assert result.uploads["aperture_record"] == "X.pymovie"
    assert result.attachments == []
    assert len(requests_to(mock_api, BUCKET)) == 4


def test_a_200_from_an_already_submitted_observation_is_submitted(client, mock_api):
    """The worker won the race: submit answers 200 with the current state."""
    script_create(mock_api)
    script_upload(mock_api)
    mock_api.json("POST", FINALIZE, observation())
    mock_api.json(
        "GET",
        GET,
        observation(
            checks={"run_id": "r1", "status": "complete"},
            readiness=readiness(),
            next_actions=["submit"],
        ),
    )
    mock_api.json(
        "POST",
        SUBMIT,
        observation(
            submission_status="submitted",
            status="submitted",
            submitted_at="2026-01-01T00:00:01Z",
            next_actions=[],
        ),
    )

    result = client.submit_files(FILES)

    assert result.outcome == "submitted"
    assert result.submitted is True
    assert result.observation.status == "submitted"


def test_submit_draft_without_a_version_sends_an_empty_body(client, mock_api):
    mock_api.json("POST", SUBMIT, observation(submission_status="submitted"))

    client.submit_draft(OBS_ID)
    client.submit_draft(OBS_ID, version=9)

    bodies = [body_of(request) for request in requests_to(mock_api, SUBMIT)]
    assert bodies == [{}, {"version": 9}]


CHECK = "/public/v1/observations/check"


def test_check_observation_sends_the_identity_and_reads_the_answer(client, mock_api):
    mock_api.json(
        "POST",
        CHECK,
        {
            "found": "observation",
            "observation": {
                "observation_id": OBS_ID,
                "status": "draft",
                "amendment_count": 0,
                "web_url": f"https://hub.example.test/new-observation?draft={OBS_ID}",
            },
            "event": None,
        },
    )

    answer = client.check_observation(
        asteroid_id="9721",
        asteroid_name="Doty",
        star_id="1234-56789",
        observed_date="2018-03-05",
    )

    assert answer.found == "observation"
    assert answer.observation.observation_id == OBS_ID
    request = requests_to(mock_api, CHECK)[0]
    assert body_of(request) == {
        "asteroid_id": "9721",
        "asteroid_name": "Doty",
        "star_catalog": None,
        "star_id": "1234-56789",
        "observed_date": "2018-03-05",
        "station": None,
    }
    # A read: no idempotency key, and the key is sent like on every call.
    assert "Idempotency-Key" not in request.headers
    assert request.headers["X-API-Key"]


INIT_REPORT = f"/public/v1/observations/{OBS_ID}/files/report/upload/init"
FINALIZE_REPORT = f"/public/v1/observations/{OBS_ID}/files/report/upload/finalize"


def test_an_amend_with_another_identity_is_a_request_error_with_the_changes(
    client, mock_api
):
    changed = [{"field": "star_id", "stored": "1-2", "parsed": "1-3"}]
    mock_api.json("POST", INIT_REPORT, upload_target("report", REPORT.name))
    script_upload(mock_api)
    mock_api.json(
        "POST",
        FINALIZE_REPORT,
        {
            "code": "identity_changed",
            "message": "The replacement report describes a different observation",
            "hint": "Fix the report so it describes this observation.",
            "details": {
                "status": "submitted",
                "observation_id": OBS_ID,
                "amendment_count": 0,
                "changed": changed,
            },
        },
        status=422,
    )

    with pytest.raises(RequestError) as excinfo:
        client.replace_file(OBS_ID, "report", REPORT)

    error = excinfo.value
    assert error.code == "identity_changed"
    assert error.details["changed"] == changed
    assert error.details["status"] == "submitted"
    # A 4xx is never retried.
    assert len(requests_to(mock_api, FINALIZE_REPORT)) == 1


def test_an_amend_after_the_lock_is_a_conflict_with_the_state(client, mock_api):
    mock_api.json(
        "POST",
        INIT_REPORT,
        {
            "code": "already_processed",
            "message": "The event is in review",
            "details": {
                "status": "locked",
                "observation_id": OBS_ID,
                "amendment_count": 1,
            },
        },
        status=409,
    )

    with pytest.raises(ConflictError) as excinfo:
        client.replace_file(OBS_ID, "report", REPORT)

    assert excinfo.value.code == "already_processed"
    assert excinfo.value.details["status"] == "locked"
    assert requests_to(mock_api, BUCKET) == []


# -- regressions from the docs walkthrough ------------------------------


def test_replace_file_refuses_a_bad_path_without_calling(client, mock_api, tmp_path):
    missing = tmp_path / "nope.csv"
    with pytest.raises(IotaHubError) as excinfo:
        client.replace_file(OBS_ID, "lightcurve", missing)

    assert excinfo.value.code == "missing_files"
    assert excinfo.value.details == {"missing": ["lightcurve"], "path": str(missing)}
    assert mock_api.requests == []


def test_add_attachment_refuses_a_bad_path_without_calling(client, mock_api, tmp_path):
    with pytest.raises(IotaHubError) as excinfo:
        client.add_attachment(OBS_ID, tmp_path / "nope.png")

    assert excinfo.value.code == "missing_files"
    assert excinfo.value.details["missing"] == ["attachment"]
    assert mock_api.requests == []


@pytest.mark.parametrize(
    ("files", "attachments", "slot"),
    [
        ({"report": "nope.xlsx"}, [], "report"),
        ({"report": REPORT}, ["nope.png"], "attachment"),
        ({"report": "."}, [], "report"),  # A directory, not a file.
    ],
)
def test_submit_files_refuses_a_bad_path_before_creating_a_draft(
    client, mock_api, files, attachments, slot
):
    with pytest.raises(IotaHubError) as excinfo:
        client.submit_files(files, attachments=attachments)

    assert excinfo.value.code == "missing_files"
    assert excinfo.value.details["missing"] == [slot]
    assert mock_api.requests == []


def test_download_files_into_a_file_is_not_a_directory(client, mock_api, tmp_path):
    script_file_list(mock_api)
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")

    for dest in (blocker, blocker / "below"):
        with pytest.raises(IotaHubError) as excinfo:
            client.download_files("observation", OBS_ID, dest)
        assert excinfo.value.code == "not_a_directory"


def _script_failed_finalize(mock_api: MockAPI, **problem):
    script_create(mock_api)
    script_upload(mock_api)
    mock_api.json("POST", FINALIZE, problem, status=409)


def test_failed_finalize_names_the_draft(client, mock_api, sleeps):
    _script_failed_finalize(
        mock_api, code="upload_missing", message="A file never arrived."
    )

    with pytest.raises(ConflictError) as excinfo:
        client.submit_files(FILES)

    assert excinfo.value.code == "upload_missing"
    assert excinfo.value.details == {"observation_id": OBS_ID}
    # No retry and no extra request: create, three uploads, one finalize.
    assert len(mock_api.requests) == 5
    assert sleeps == []


def test_a_request_failing_during_the_wait_names_the_draft(client, mock_api):
    script_create(mock_api)
    script_upload(mock_api)
    mock_api.json("POST", FINALIZE, observation())
    mock_api.add("GET", GET, httpx.ConnectError("down"))

    with pytest.raises(TransportError) as excinfo:
        client.submit_files(FILES)

    assert excinfo.value.details == {"observation_id": OBS_ID}


def test_a_failed_submit_names_the_draft(client, mock_api):
    script_create(mock_api)
    script_upload(mock_api)
    mock_api.json("POST", FINALIZE, observation())
    mock_api.json(
        "GET",
        GET,
        observation(
            readiness=readiness(),
            checks={"run_id": "r", "status": "complete", "checks_current": True},
            next_actions=["submit"],
        ),
    )
    mock_api.json(
        "POST", SUBMIT, {"code": "checks_stale", "message": "Stale."}, status=409
    )

    with pytest.raises(ConflictError) as excinfo:
        client.submit_files(FILES)

    assert excinfo.value.details == {"observation_id": OBS_ID}


def test_failed_finalize_keeps_what_the_api_said(client, mock_api):
    _script_failed_finalize(
        mock_api,
        code="upload_missing",
        message="A file never arrived.",
        details={"observation_id": "obs_from_api", "slot": "log"},
    )

    with pytest.raises(ConflictError) as excinfo:
        client.submit_files(FILES)

    assert excinfo.value.details == {"observation_id": "obs_from_api", "slot": "log"}


def test_download_files_returns_nothing_for_an_empty_listing(
    client, mock_api, tmp_path
):
    mock_api.json(
        "GET",
        "/public/v1/events/evt_1/files",
        {"event_id": "evt_1", "expires_in": 900, "files": []},
    )

    assert client.download_files("event", "evt_1", tmp_path) == []


def test_download_files_creates_no_directory_for_an_empty_slot(
    client, mock_api, tmp_path
):
    script_file_list(mock_api)
    dest = tmp_path / "new" / "dir"

    assert client.download_files("observation", OBS_ID, dest, slot="damit") == []
    assert not (tmp_path / "new").exists()


def test_download_files_creates_no_directory_for_a_refused_listing(
    client, mock_api, tmp_path
):
    mock_api.json(
        "GET",
        FILE_LIST,
        {
            "observation_id": OBS_ID,
            "expires_in": 900,
            "files": [
                {
                    "slot": "report",
                    "filename": "..",
                    "size_bytes": 1,
                    "url": "https://s3.example.test/x",
                    "expires_in": 900,
                }
            ],
        },
    )
    dest = tmp_path / "new"

    with pytest.raises(IotaHubError) as excinfo:
        client.download_files("observation", OBS_ID, dest)

    assert excinfo.value.code == "download_failed"
    assert not dest.exists()
