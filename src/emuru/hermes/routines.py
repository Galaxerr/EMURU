"""Owner routines on the pinned Hermes gateway ticker."""

import asyncio
import logging
import re
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta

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


def reminder_request(text, origin, voice):
    home = profile_home()
    if home != hermes.get_hermes_home() or home != hermes.get_process_hermes_home():
        raise ValueError("Wrong reminder profile")
    with routine_store():
        now = hermes_time.now()
        pending = {
            job["id"]: job
            for job in jobs.list_jobs()
            if jobs.is_job_runnable(job)
            and job["name"] == "reminder"
            and job["deliver"] == "local"
            and job.get("origin") == origin
            and job["schedule"]["kind"] == "once"
            and not job.get("fire_claim")
            and not job.get("run_claim")
            and not job.get("manual_run_at")
            and not job.get("latest_execution")
            and job.get("next_run_at")
            and job["next_run_at"][:10] >= now.date().isoformat()
        }

        def when(due):
            if due.date() == now.date():
                day = "today"
            elif due.date() == now.date() + timedelta(days=1):
                day = "tomorrow"
            else:
                day = f"on {due:%d %B %Y}"
            return f"{day} at {due:%H:%M}"

        if text.lower().startswith(("list", "show")):
            if not pending:
                return "You don’t have any reminders coming up."
            lines = [
                f"• {when(datetime.fromisoformat(job['next_run_at']))} — {job['prompt']}"
                for job in sorted(pending.values(), key=lambda job: job["next_run_at"])
            ]
            return "Here’s what I’ll remind you about (Rome time).\n" + "\n".join(lines)
        flags = re.IGNORECASE | re.DOTALL
        if text.lower().startswith("cancel"):
            match = re.fullmatch(r"cancel (?:my )?reminder (.+)", text, flags)
            target = match[1] if match else ""
            matches = []
            for key, job in pending.items():
                due = datetime.fromisoformat(job["next_run_at"])
                prompt = job["prompt"]
                exact = f"{due:%Y-%m-%d at %H:%M} to {prompt}"
                if target == key or target.casefold() in (
                    f"to {prompt}".casefold(),
                    exact.casefold(),
                ):
                    matches.append((key, exact))
            if len(matches) == 1:
                key, exact = matches[0]
                if voice:
                    return f"Type to confirm: Cancel reminder {exact}"
                if jobs.remove_job(key):
                    return "I’ve cancelled that reminder."
                return "I couldn’t cancel that reminder. Please check your list."
            if matches:
                return "Which one? Please type one of these.\n" + "\n".join(
                    f"Cancel reminder {exact}" for _, exact in matches
                )
            return (
                "Which reminder should I cancel? Try “Cancel my reminder to call Sam”."
            )
        day_pattern = r"(?P<day>today|tomorrow|\d{4}-\d{2}-\d{2}) "
        at = r"at (?P<clock>\d{1,2}:\d{2})"
        match = re.fullmatch(
            f"remind me (?:{day_pattern})?{at} to (?P<text>.+)", text, flags
        ) or re.fullmatch(f"remind me to (?P<text>.+?) {day_pattern}{at}", text, flags)
        clarify = "Which future Rome time and message? Try ‘Remind me tomorrow at 16:00 to call Sam’."
        if not match or not (prompt := match["text"].strip()):
            return clarify
        clock = match["clock"]
        day = (match["day"] or "today").lower()
        if day in ("today", "tomorrow"):
            day = str(now.date() + timedelta(days=day == "tomorrow"))
        try:
            due = datetime.strptime(f"{day} {clock}", "%Y-%m-%d %H:%M").replace(
                tzinfo=now.tzinfo
            )
        except ValueError:
            return clarify
        if due.utcoffset() != due.replace(fold=1).utcoffset() or due <= now:
            return clarify
        if len(prompt) + len("Late reminder: ") > 4096:
            return "Please shorten the reminder for Telegram."
        if voice:
            return f"Type to confirm: Remind me {due:%Y-%m-%d at %H:%M} to {prompt}"
        if not any(
            j["prompt"] == prompt and j["next_run_at"] == due.isoformat()
            for j in pending.values()
        ):
            jobs.create_job(
                prompt, due.isoformat(), name="reminder", deliver="local", origin=origin
            )
        return f"I’ll remind you {when(due)} (Rome time) to {prompt}"


def _due_today(due, now):
    return due.date() == now.date() and due.timestamp() <= now.timestamp()


BRIEF = "0 10 * * *"


def _brief(job):
    return (
        job["name"] == job["prompt"] == "brief"
        and job["schedule"]["kind"] == "cron"
        and job["schedule"]["expr"] == BRIEF
    )


def _slot(now):
    return now.replace(hour=10, minute=0, second=0, microsecond=0)


def eligible_routine(job, home, bot, owner):
    now = hermes_time.now()
    current = jobs.get_job(job["id"])
    return (
        home == profile_home() == hermes.get_process_hermes_home()
        and hermes.get_hermes_home() == home / "emuru-routines"
        and str(now.tzinfo) == "Europe/Rome"
        and current
        and jobs.is_job_runnable(current)
        and current["name"] == job["name"]
        and current["deliver"] == "local"
        and current["origin"]
        == {"platform": "telegram", "chat_id": owner, "bot_id": bot}
        and current["prompt"] == job["prompt"]
        and current.get("fire_claim")
        and current["fire_claim"] == job["fire_claim"]
        and (
            _brief(current)
            and scheduled_instant(_slot(now).isoformat()) == job["_scheduled_instant"]
            or current["name"] == "reminder"
            and current["schedule"]["kind"] == "once"
            and scheduled_instant(current["schedule"]["run_at"])
            == job["_scheduled_instant"]
        )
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
            with routine_store():
                if not any(
                    _brief(job) and job.get("origin") == self.origin
                    for job in jobs.list_jobs(include_disabled=True)
                ):
                    job = jobs.create_job(
                        "brief",
                        BRIEF,
                        name="brief",
                        deliver="local",
                        origin=self.origin,
                    )
                    jobs.update_job(
                        job["id"], {"next_run_at": _slot(hermes_time.now()).isoformat()}
                    )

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
            with suppress(Exception):
                self.send(job, now.timestamp() - due.timestamp() >= 60)
                return None
            message = "Owner routine unconfirmed, no retry"
            logging.getLogger(__name__).warning(message)
            return message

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
                and job.get("origin") != self.origin
                or job.get("run_claim")
                or job.get("manual_run_at")
                or job.get("deliver") != "local"
            ):
                continue
            due = datetime.fromisoformat(job["next_run_at"]).astimezone(now.tzinfo)
            if _brief(job):
                if due.date() < now.date():
                    due = _slot(now)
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
