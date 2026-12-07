"""Persistent, explicitly started publication queue."""
import json
import msvcrt
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from expanded import save_project

PENDING = "waiting"
SENDING = "sending"
DONE = "done"
REVIEW = "review"
MOSCOW = timezone(timedelta(hours=3), "МСК")
CHECK_DELAYS = (20, 75, 180)
TIKTOK_SUBMISSION_STATES = {"submitted", "reviewing", "reviewing_unverified"}


def editable_job(job):
    return job["status"] == PENDING or (
        job["status"] == REVIEW and job.get("platform") == "tiktok"
        and job.get("studio_result") == "retry" and not job.get("remote_id") and not job.get("needs_login"))


def job_key(job):
    return job["path"].casefold(), job.get("platform", "youtube")


def publication_time(date, hour, minute, second):
    try:
        day = datetime.strptime(date.strip().replace(".", "-"), "%d-%m-%Y")
        return day.replace(hour=int(hour), minute=int(minute), second=int(second),
                           tzinfo=MOSCOW).timestamp()
    except (TypeError, ValueError):
        raise ValueError("Укажите дату ДД.ММ.ГГГГ и время от 00:00:00 до 23:59:59 (МСК).") from None


class QueueStore:
    def __init__(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "publication.json"
        self.file = (directory / "publication.lock").open("a+b")
        try:
            self.file.seek(0)
            msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            self.file.close()
            raise ValueError("Очередь уже открыта в другом окне «Кадра».") from exc
        try:
            if self.path.is_file():
                self.state = json.loads(self.path.read_text(encoding="utf-8"))
                if self.state.get("version") != 1:
                    raise ValueError("Не удалось открыть сохранённую очередь.")
            else:
                self.state = dict(version=1, paused=True, started=False, due=0, jobs=[], first=1, interval=30)
            legacy = "user_paused" not in self.state
            self.state.setdefault("user_paused", False)
            now = time.time()
            for job in self.jobs:
                if job["status"] == SENDING:
                    check_only = job.pop("check_only", False)
                    if check_only:
                        job["status"] = REVIEW
                    else:
                        job.update(status=REVIEW, note="Отправка прервалась. Кадр сверит результат с площадкой.")
                        self.advance(job, now)
                    if not check_only or job.get("studio_result") not in TIKTOK_SUBMISSION_STATES:
                        job.pop("studio_result", None)
                if (job["status"] == PENDING and job.get("platform", "youtube") == "youtube"
                        and (job.get("method") != "api" or not job.get("channel_id"))
                        and not job.get("requires_start")):
                    job.update(method="api", requires_start=True, needs_login=False,
                               note="Отправка через API. Проверьте канал и запустите очередь.")
                if job["status"] == PENDING and legacy and self.state["paused"]:
                    job.setdefault("requires_start", True)
                if job["status"] == REVIEW and "check_at" not in job and job.get("studio_result") != "retry":
                    job["check_at"] = now + CHECK_DELAYS[0]
            self.save()
        except Exception:
            self.file.close()
            raise

    @property
    def jobs(self):
        return self.state["jobs"]

    @property
    def pending(self):
        return [job for job in self.jobs if job["status"] == PENDING]

    @property
    def active(self):
        return any(job["status"] == SENDING for job in self.jobs)

    @property
    def armed(self):
        return [job for job in self.pending if not job.get("requires_start")]

    def save(self):
        save_project(self.path, self.state)

    def close(self):
        self.file.close()

    def configure(self, first, interval):
        if not (1 <= first <= 1440 and 1 <= interval <= 1440):
            raise ValueError("Введите целое число минут от 1 до 1440.")
        self.state.update(first=first, interval=interval)
        self.save()

    def add(self, entries, auto_start=False, now=None):
        entries = tuple(entries)
        if not entries:
            return []
        now = time.time() if now is None else now
        truly_empty = not self.pending and not self.active
        was_empty = not self.armed and not self.active
        exact = all(item.get("scheduled_at") for item in entries)
        relative_active = any(not job.get("scheduled_at") and (
                              job["status"] == SENDING or job["status"] == PENDING and not job.get("requires_start"))
                              for job in self.jobs)
        active = {job_key(job) for job in self.jobs
                  if job.get("path") and job["status"] in (PENDING, SENDING, REVIEW)}
        keys = [job_key(item) for item in entries if item.get("path")]
        if len(keys) != len(set(keys)) or active.intersection(keys):
            raise ValueError("Этот ролик уже ожидает отправки или проверки на выбранной площадке.")
        requires_start = not auto_start and self.state["paused"]
        added = [dict(item, id=uuid4().hex, status=PENDING, not_before=0, requires_start=requires_start)
                 for item in entries]
        self.jobs.extend(added)
        clock = {key: self.state[key] for key in ("paused", "user_paused", "started", "due")}
        if auto_start:
            if truly_empty or not self.state["user_paused"]:
                self.state.update(paused=False, user_paused=False)
            if not exact and not relative_active:
                self.state.update(started=True, due=now + added[0].get("first", self.state["first"]) * 60)
        elif was_empty:
            self.state.update(paused=True, started=False, due=0)
        elif not exact and not relative_active and not self.state["paused"]:
            now = time.time() if now is None else now
            self.state.update(started=True, due=now + added[0].get("first", self.state["first"]) * 60)
        try:
            self.save()
        except OSError:
            self.state.update(clock)
            if added:
                del self.jobs[-len(added):]
            raise
        return added

    def pause(self):
        self.state.update(paused=True, user_paused=True)
        self.save()

    def resume(self, now=None):
        now = time.time() if now is None else now
        key = "interval" if self.state["started"] else "first"
        job = next((job for job in self.pending if not job.get("scheduled_at")), {})
        delay = job.get(key, self.state[key])
        for pending in self.pending:
            pending["requires_start"] = False
        self.state.update(paused=False, user_paused=False, started=True, due=now + delay * 60)
        self.save()

    def start_selected(self, entries, now=None):
        selected = {entry["id"]: entry for entry in entries}
        pending = self.pending
        if self.active or not selected or not selected.keys() <= {job["id"] for job in pending}:
            raise ValueError("Список ожидающих роликов изменился. Выберите ролики ещё раз.")
        paused = self.state["paused"]
        has_relative = not paused and any(not job.get("scheduled_at") for job in self.armed)
        clock = {key: self.state[key] for key in ("paused", "user_paused", "started", "due")}
        previous = [job.copy() for job in pending]
        for job in pending:
            entry = selected.get(job["id"])
            if entry:
                job.update(entry, requires_start=False)
            elif paused:
                job["requires_start"] = True
        first = next((job for job in pending if job["id"] in selected and not job.get("scheduled_at")), None)
        self.state.update(paused=False, user_paused=False)
        if first and not has_relative:
            now = time.time() if now is None else now
            self.state.update(started=True, due=now + first.get("first", self.state["first"]) * 60)
        try:
            self.save()
        except OSError:
            self.state.update(clock)
            for job, old in zip(pending, previous):
                job.clear()
                job.update(old)
            raise

    def scheduled(self):
        candidates = self.armed
        if self.state["paused"] or self.active or not candidates:
            return None
        retry = next((job for job in candidates if job.get("connection_attempts") and not job.get("scheduled_at")),
                     None)
        if retry is not None:
            candidates = [job for job in candidates if job is retry or job.get("scheduled_at")]
        job = min(candidates, key=self.scheduled_time)
        return job, self.scheduled_time(job)

    def scheduled_time(self, job):
        return max(job.get("scheduled_at") or self.state["due"], job["not_before"])

    def next_job(self, now=None):
        now = time.time() if now is None else now
        result = self.scheduled()
        if result and result[1] <= now:
            return result[0]
        return None

    def postpone(self, job, minutes, now=None):
        if job["status"] != PENDING or not 1 <= minutes <= 10080:
            raise ValueError("Укажите от 1 до 10 080 минут.")
        job["not_before"] = (time.time() if now is None else now) + minutes * 60
        self.save()

    def reschedule(self, job, when):
        if job["status"] != PENDING or when <= time.time():
            raise ValueError("Укажите будущие дату и время публикации.")
        job.update(scheduled_at=when, not_before=0)
        self.save()

    def remove(self, job):
        self.remove_many({job["id"]})

    def remove_many(self, identifiers):
        previous = self.jobs[:]
        self.jobs[:] = [job for job in previous if job["id"] not in identifiers or job["status"] == SENDING]
        try:
            self.save()
        except OSError:
            self.jobs[:] = previous
            raise

    def edit(self, job, fields):
        if not editable_job(job):
            raise ValueError("Задание уже отправляется или отправлено.")
        if any(other is not job and other["status"] in (PENDING, SENDING, REVIEW) and other.get("path")
               and job_key(fields) == job_key(other) for other in self.jobs):
            raise ValueError("На этой площадке уже есть задание для этого ролика.")
        previous = dict(job)
        job.update(fields)
        if job["status"] == REVIEW:
            job["note"] = "Параметры сохранены. Закройте окно Studio и нажмите «Повторить…»."
        try:
            self.save()
        except OSError:
            job.clear()
            job.update(previous)
            raise

    def draft(self, path):
        return self.state.get("drafts", {}).get(str(path).casefold(), {})

    def save_drafts(self, jobs):
        previous = self.state.get("drafts", {})
        drafts = self.state["drafts"] = previous.copy()
        keys = ("title", "description", "platform", "shorts", "privacy", "brand", "kids", "paid", "synthetic")
        for job in jobs:
            drafts[job["path"].casefold()] = {key: job[key] for key in keys}
            drafts[job["path"].casefold()]["shorts_requested"] = job.get("shorts_requested", job["shorts"])
            if "method" in job:
                drafts[job["path"].casefold()]["method"] = job["method"]
        try:
            self.save()
        except OSError:
            self.state["drafts"] = previous
            raise

    def cancel_pending(self, identifiers):
        previous = self.jobs[:]
        self.jobs[:] = [job for job in previous if not (job["id"] in identifiers and job["status"] == PENDING)]
        try:
            self.save()
        except OSError:
            self.jobs[:] = previous
            raise
        return len(previous) - len(self.jobs)

    def claim(self, job, recheck=False, clear_reference=False, check_only=None, recover_draft=False):
        accepted = REVIEW if recheck else PENDING
        if job["status"] != accepted or self.active:
            raise ValueError("Очередь уже отправляет ролик.")
        previous = dict(job)
        job.update(status=SENDING, check_only=recheck if check_only is None else check_only)
        if not job["check_only"]:
            job["note"] = ""
            job["requires_start"] = False
            job.pop("send_error", None)
        if recover_draft:
            job["draft_recovered"] = True
        if not job["check_only"] or job.get("studio_result") not in TIKTOK_SUBMISSION_STATES:
            job.pop("studio_result", None)
        if clear_reference:
            job.pop("remote_id", None)
        try:
            self.save()
        except OSError:
            job.clear()
            job.update(previous)
            raise
        return dict(job)

    def receipt(self, identifier, video_id):
        job = next(job for job in self.jobs if job["id"] == identifier)
        job["remote_id"] = video_id
        self.save()

    def wait_for_login(self, identifier, message):
        job = next(job for job in self.jobs if job["id"] == identifier)
        job.update(status=REVIEW, note=message, studio_result="retry", check_at=0, needs_login=True)
        if not job.pop("check_only", False):
            self.advance(job, time.time())
            if not job.get("scheduled_at"):
                job["login_due"] = self.state["due"]
        self.save()

    def login_restored(self, platform, method="browser", channel_id=None):
        changed = False
        for job in self.jobs:
            job_method = job.get("method", "api" if job.get("channel_id") else "browser")
            if job_method != method or (method == "api" and job.get("channel_id") != channel_id):
                continue
            if (job["status"] == REVIEW and job.get("needs_login")
                    and job.get("platform", "youtube") == platform):
                job.update(status=PENDING, note="")
                job.pop("needs_login", None)
                job.pop("studio_result", None)
                due = job.pop("login_due", None)
                if due == self.state["due"]:
                    self.state["due"] = min(due, time.time()+60)
                changed = True
        if changed:
            self.save()

    def retry_connection(self, identifier, message, now=None):
        job = next(job for job in self.jobs if job["id"] == identifier)
        now = time.time() if now is None else now
        attempts = job.get("connection_attempts", 0)
        job.pop("check_only", None)
        if attempts < 2:
            job.update(status=PENDING, note=message, connection_attempts=attempts+1,
                       not_before=max(job["not_before"], now + (12 if attempts == 0 else 40)))
        else:
            job.update(status=REVIEW, note=message, studio_result="retry", check_at=0,
                       connection_attempts=attempts+1)
            self.advance(job, now)
        self.save()

    def not_sent(self, identifier, message, result="retry"):
        job = next(job for job in self.jobs if job["id"] == identifier)
        job.update(status=REVIEW, note=message, studio_result=result, check_at=0)
        job.pop("check_only", None)
        self.advance(job, time.time())
        self.save()

    def studio_review(self, identifier, result, video_id, message):
        job = next(job for job in self.jobs if job["id"] == identifier)
        if (job.get("studio_result") == "submitted" and result in {"missing", "uncertain", "ambiguous"}):
            result = "submitted"
        if (job.get("studio_result") in {"reviewing", "reviewing_unverified"}
                and result in {"missing", "uncertain", "ambiguous"}):
            job["studio_result"] = "reviewing_unverified"
        else:
            job["studio_result"] = result
        self.finish(identifier, video_id, message)

    def finish(self, identifier, video_id, error="", now=None):
        job = next(job for job in self.jobs if job["id"] == identifier)
        now = time.time() if now is None else now
        check_only = job.pop("check_only", False)
        if error:
            if not check_only:
                job["send_error"] = error
            original = job.get("send_error")
            detail = f"{original}\n{error}" if original and error != original else error
            job.update(status=REVIEW, note=detail)
            if video_id:
                job["remote_id"] = video_id
            if not check_only:
                job["check_attempts"] = 0
            attempts = job.get("check_attempts", 0) + int(check_only)
            if job.get("studio_result") == "reviewing":
                job["check_attempts"] = 0
                job["check_at"] = now + 120
                attempts = 0
            elif (job.get("studio_result") == "draft" and job.get("remote_id") and not job.get("draft_recovered")):
                job["check_at"] = now
            else:
                job["check_at"] = now + CHECK_DELAYS[attempts] if attempts < len(CHECK_DELAYS) else 0
            if check_only:
                job["check_attempts"] = attempts
        else:
            job.update(status=DONE, remote_id=video_id, note="", at=now)
            job.pop("studio_result", None)
            job.pop("check_at", None)
            job.pop("send_error", None)
        if not check_only:
            self.advance(job, now)
        self.save()

    def advance(self, job, now):
        if not job.get("scheduled_at"):
            self.state.update(due=now + job.get("interval", self.state["interval"]) * 60, started=True)
