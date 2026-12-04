"""Retry behaviour for footage jobs: auto retry, email and Telegram."""

from __future__ import annotations

import json
import os
import types
import uuid

from app import models


def _make_job(db, *, status="partial", result=None, request=None):
    payload = request or {
        "cameras": [
            {"nvr_id": 1, "channel": 1},
            {"nvr_id": 1, "channel": 2},
        ],
        "date": "01-01-2026",
        "start_time": "10:00",
        "end_time": "10:05",
        "folder_name": "Retry email test",
        "notify_emails": ["ops@example.com"],
        "notify_approver": False,
    }
    job = models.Job(
        ref=f"RETRY-TEST-{uuid.uuid4().hex[:6].upper()}",
        source="web",
        kind="footage",
        status=status,
        progress=100,
        folder_name="Retry email test",
        request_json=json.dumps(payload),
        result_json=json.dumps(
            result
            or {
                "files": [
                    {
                        "filename": "front.mp4",
                        "size_bytes": 10,
                        "channel": 1,
                        "camera": "Front",
                        "nvr": "NVR",
                    }
                ],
                "cameras": [
                    {
                        "nvr_id": 1,
                        "channel": 1,
                        "nvr": "NVR",
                        "camera": "Front",
                        "status": "success",
                        "filename": "front.mp4",
                    },
                    {
                        "nvr_id": 1,
                        "channel": 2,
                        "nvr": "NVR",
                        "camera": "Back",
                        "status": "failed",
                        "message": "timeout",
                    },
                ],
                "errors": [],
            }
        ),
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def test_download_retry_recovers_on_fifth_attempt(monkeypatch, tmp_path):
    from app.services import downloader

    calls: list[str] = []

    def fake_download(nvr, channel, start_dt, end_dt, output_path, progress=None):
        calls.append(output_path)
        if len(calls) < 5:
            return False, "temporary NVR timeout"
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        with open(output_path, "wb") as handle:
            handle.write(b"video")
        return True, "Downloaded"

    monkeypatch.setattr(downloader, "download_camera", fake_download)
    retries: list[tuple] = []
    output = tmp_path / "camera.mp4"

    ok, message = downloader.download_camera_with_retry(
        None,
        1,
        None,
        None,
        str(output),
        attempts=5,
        delays=(0, 0, 0, 0),
        sleep=lambda _seconds: None,
        on_retry=lambda *args: retries.append(args),
    )

    assert ok is True
    assert message == "Downloaded"
    assert len(calls) == 5
    assert [row[0] for row in retries] == [2, 3, 4, 5]
    assert output.read_bytes() == b"video"


def test_download_retry_stops_on_permanent_error(monkeypatch, tmp_path):
    from app.services import downloader

    calls: list[str] = []

    def fake_download(nvr, channel, start_dt, end_dt, output_path, progress=None):
        calls.append(output_path)
        return False, "Unsupported protocol: rtsp"

    monkeypatch.setattr(downloader, "download_camera", fake_download)

    ok, message = downloader.download_camera_with_retry(
        None,
        1,
        None,
        None,
        str(tmp_path / "camera.mp4"),
        attempts=5,
        delays=(0, 0, 0, 0),
        sleep=lambda _seconds: None,
    )

    assert ok is False
    assert "Unsupported protocol" in message
    assert len(calls) == 1


def test_auto_retry_still_sends_email(client, db, monkeypatch, tmp_path):
    from app.services import jobs

    nvr = models.NVR(
        name=f"Auto retry NVR {uuid.uuid4().hex[:6]}",
        code=f"AR{uuid.uuid4().hex[:6]}",
        campus="tk",
        zone="ecp",
        protocol="hikvision",
        host="192.0.2.10",
        port=80,
        username="admin",
        password_enc="secret",
    )
    db.add(nvr)
    db.commit()
    db.refresh(nvr)
    camera = models.Camera(nvr_id=nvr.id, channel=1, name="Front", enabled=True)
    db.add(camera)
    db.commit()

    job = models.Job(
        ref=f"AUTO-{uuid.uuid4().hex[:6].upper()}",
        source="web",
        kind="footage",
        status="queued",
        progress=0,
        message="Queued",
        folder_name="Auto retry email",
        request_json=json.dumps(
            {
                "cameras": [{"nvr_id": nvr.id, "channel": 1}],
                "date": "01-01-2026",
                "start_time": "10:00",
                "end_time": "10:05",
                "folder_name": "Auto retry email",
                "upload": True,
                "notify_emails": ["ops@example.com"],
                "notify_approver": False,
            }
        ),
    )
    db.add(job)
    db.commit()
    db.refresh(job)

    calls: list[str] = []

    def fake_download(nvr_arg, channel, start_dt, end_dt, output_path, progress=None):
        calls.append(output_path)
        if len(calls) < 5:
            return False, "temporary NVR timeout"
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        with open(output_path, "wb") as handle:
            handle.write(b"video")
        return True, "Downloaded"

    monkeypatch.setattr("app.services.downloader.download_camera", fake_download)
    monkeypatch.setattr(
        jobs,
        "get_all_settings",
        lambda _db: {
            "compression.enabled": "false",
            "compression.max_parallel": "1",
            "google.upload_enabled": "true",
            "google.share_expiry_days": "30",
            "jobs.retry_attempts": "5",
            "jobs.retry_delays": "0,0,0,0",
        },
    )

    def fake_upload(*args, **kwargs):
        return {
            "folder_id": "folder-1",
            "folder_link": "https://drive.example/folder-1",
        }

    monkeypatch.setattr(jobs.drive, "upload_job_files", fake_upload)

    class FakeDriveService:
        @classmethod
        def from_settings(cls, _db):
            return cls()

        def grant_access(self, *args, **kwargs):
            return None

    monkeypatch.setattr(jobs.drive, "DriveService", FakeDriveService)

    sent: list[tuple[str, str]] = []

    def fake_send_email(_db, email, link, _data, **kwargs):
        sent.append((email, link))
        return True, "sent"

    monkeypatch.setattr(jobs.mailer, "send_footage_email", fake_send_email)

    jobs._run_job(job.id)

    db.expire_all()
    stored = db.get(models.Job, job.id)
    assert stored.status == "completed"
    assert len(calls) == 5
    # Auto retry recovered the camera, so the normal email phase still ran.
    assert sent == [("ops@example.com", "https://drive.example/folder-1")]
    assert json.loads(stored.result_json)["files"][0]["filename"]

    for file in list(stored.files):
        if file.local_path and os.path.exists(file.local_path):
            os.remove(file.local_path)
    db.delete(stored)
    db.commit()


def test_telegram_retry_callback_reuses_retry_service(client, db, monkeypatch):
    from app import bot
    from app.services import jobs as job_service
    from app.settings_service import get_setting

    job = _make_job(db)
    started: list[int] = []
    watched: list[tuple] = []

    # Other tests may configure a Telegram group; use it so the callback passes
    # the same allow-list check as a real button press.
    chat_id = get_setting(db, "telegram.group_id").strip() or "100"
    try:
        chat_id = int(chat_id)
    except ValueError:
        pass

    monkeypatch.setattr(job_service, "start_job", lambda job_id: started.append(job_id))
    monkeypatch.setattr(bot, "_watch_job", lambda *args: watched.append(args))

    class FakeBot:
        def answer_callback_query(self, *args, **kwargs):
            return None

        def edit_message_text(self, *args, **kwargs):
            return None

    monkeypatch.setattr(bot, "_bot", FakeBot())

    call = types.SimpleNamespace(
        id="callback-1",
        data=f"retry|{job.id}",
        from_user=types.SimpleNamespace(id=42),
        message=types.SimpleNamespace(
            chat=types.SimpleNamespace(id=chat_id),
            message_id=555,
        ),
    )

    bot._on_callback(call)

    db.expire_all()
    stored = db.get(models.Job, job.id)
    assert stored.status == "queued"
    assert started == [job.id]
    assert watched == [(job.id, chat_id, 555)]
    assert json.loads(stored.retry_json) == [{"nvr_id": 1, "channel": 2}]
    # The original request (and therefore its email recipients) is untouched.
    assert json.loads(stored.request_json)["notify_emails"] == ["ops@example.com"]

    db.delete(stored)
    db.commit()
