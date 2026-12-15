"""Owner routines on the pinned Hermes gateway ticker."""

import asyncio
import logging
from contextlib import contextmanager
from datetime import datetime

import hermes_constants as hermes
import hermes_time
from cron import delivery_queue, executions, jobs
from cron.occurrences import scheduled_instant
from cron.scheduler_provider import InProcessCronScheduler

from emuru.hermes.profile import no_symlinks, profile_home


@contextmanager
def routine_store():
    """Keep the gateway's generic due scan and delivery drain out of owner routines."""
    home = hermes.get_hermes_home() / "emuru-routines"
    no_symlinks(home / "cron")
    home.mkdir(mode=0o700, exist_ok=True)
    token = hermes.set_hermes_home_override(home)
    try:
        with jobs.use_cron_store(home):
            if str(hermes_time.now().tzinfo) != "Europe/Rome":
                raise ValueError("Owner routines require Europe/Rome")
            yield
    finally:
        hermes.reset_hermes_home_override(token)


def _due_today(due, now):
    return due.date() == now.date() and due.timestamp() <= now.timestamp()


def eligible_reminder(job, home, bot, owner):
    now = hermes_time.now()
    current = jobs.get_job(job["id"])
    return (
        home == profile_home() == hermes.get_process_hermes_home()
        and hermes.get_hermes_home() == home / "emuru-routines"
        and str(now.tzinfo) == "Europe/Rome"
        and current
        and jobs.is_job_runnable(current)
        and current["name"] == "reminder"
        and current["deliver"] == "local"
        and current["origin"]
        == {"platform": "telegram", "chat_id": owner, "bot_id": bot}
        and current["prompt"] == job["prompt"]
        and current.get("fire_claim")
        and current["fire_claim"] == job["fire_claim"]
        and current["schedule"]["kind"] == "once"
        and scheduled_instant(current["schedule"]["run_at"])
        == job["_scheduled_instant"]
        and _due_today(
            datetime.fromisoformat(job["_scheduled_instant"]).astimezone(now.tzinfo),
            now,
        )
    )


class Routines(InProcessCronScheduler):
    name = "emuru_routines"

    def __init__(self, send=None):
        self.send = send
        self.origin = None

    def start(self, stop_event, *, can_dispatch=None, **kwargs):
        home = hermes.get_hermes_home()

        if self.send is None:
            from gateway.config import Platform

            adapter = kwargs["adapters"].get(Platform.TELEGRAM)
            if not hasattr(adapter, "emuru_notice") or home != profile_home():
                return super().start(stop_event, can_dispatch=can_dispatch, **kwargs)

            self.origin, notice = adapter.emuru_notice

            def send(job, late):
                future = asyncio.run_coroutine_threadsafe(
                    notice(job, late), kwargs["loop"]
                )
                try:
                    future.result(timeout=60)
                except TimeoutError:
                    future.cancel()
                    raise RuntimeError("Routine outcome unknown, no retry") from None

            self.send = send

        def dispatch():
            if can_dispatch and not can_dispatch():
                return False
            if hermes.get_hermes_home() == home:
                with routine_store():
                    self._recover()
            return True

        super().start(stop_event, can_dispatch=dispatch, **kwargs)

    def _deliver(self, job, content, failed):
        owner = (job.get("fire_claim") or {}).get("by")
        if not owner or failed:
            return "Missing routine claim"
        with jobs.fire_claim_fence(job["id"], expected_owner=owner) as held:
            current = jobs.get_job(job["id"])
            now = hermes_time.now()
            due = datetime.fromisoformat(job["_scheduled_instant"]).astimezone(
                now.tzinfo
            )
            if (
                not held
                or not current
                or current.get("origin") != job.get("origin")
                or current["deliver"] != job["deliver"]
                or content != current["prompt"]
                or not jobs.is_job_runnable(current)
                or not _due_today(due, now)
            ):
                return "Routine no longer eligible"
            try:
                self.send(job, now.timestamp() - due.timestamp() >= 60)
            except Exception:  # noqa: BLE001 - never persist Telegram exception details
                logging.getLogger(__name__).warning(
                    "Owner routine unconfirmed, no retry"
                )
                return "Owner routine unconfirmed, no retry"

    def _recover(self):
        if (
            executions.recover_interrupted_executions()
            + delivery_queue.recover_abandoned()
        ):
            logging.getLogger(__name__).warning(
                "Interrupted owner routine, outcome unknown"
            )
        delivery_queue.drain(self._deliver)
        now = hermes_time.now()
        for job in jobs.list_jobs():
            key = job["id"]
            if (
                not jobs.is_job_runnable(job)
                or self.origin
                and (job.get("origin") != self.origin or job["name"] != "reminder")
                or job.get("run_claim")
                or job.get("manual_run_at")
                or job.get("deliver") != "local"
            ):
                continue
            due = datetime.fromisoformat(job["next_run_at"]).astimezone(now.tzinfo)
            if job["name"] == "brief" and job["schedule"].get("expr") == "0 10 * * *":
                if due.date() < now.date():
                    due = now.replace(hour=10, minute=0, second=0, microsecond=0)
                    jobs.update_job(key, {"next_run_at": due.isoformat()})
            elif (
                job["name"] != "reminder"
                or job["schedule"]["kind"] != "once"
                or job.get("fire_claim")
            ):
                continue
            if not _due_today(due, now):
                continue
            instant = scheduled_instant(due.isoformat())
            last = job["latest_execution"] or {}
            if last.get(
                "scheduled_instant"
            ) == instant or executions.live_inflight_execution(key):
                continue
            claimed = jobs.claim_job_for_fire(key, return_job=True)
            if not claimed or claimed["_scheduled_instant"] != instant:
                continue
            run = executions.create_execution(
                key, source="cron", scheduled_instant=instant
            )["id"]
            delivery_queue.enqueue(run, claimed, claimed["prompt"])
            delivery_queue.drain(self._deliver)
            status = delivery_queue.get_status(run)["status"]
            ok = status == "delivered"
            executions.finish_execution(run, success=ok, delivery_outcome=status)
            jobs.mark_job_run(
                key, success=ok, expected_fire_owner=claimed["fire_claim"]["by"]
            )
