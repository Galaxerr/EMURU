"""Installed-native session regression, called by the offline runtime seam check."""

import json
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch


async def check(run, adapter, bridge, directory):
    from hermes_constants import get_hermes_home

    assert get_hermes_home().name.startswith("emuru-telegram-native-home-")
    from agent import system_prompt
    from gateway.config import GatewayConfig
    from gateway.run_turn_runner import TurnRunner
    from gateway.session import SessionStore
    from hermes_state import SessionDB

    counters = (
        "_updates_received_total",
        "_updates_dispatched_total",
        "_ingress_dispatched_seen",
        "_ingress_stalled_heartbeats",
    )
    saved = {name: getattr(adapter, name, 0) for name in counters}
    recoveries = []
    try:
        for name in counters:
            setattr(adapter, name, 0)
        rejected = {
            "update_id": 30,
            "message": {
                "message_id": 30,
                "date": int(bridge.queue.now()),
                "chat": {"id": 43, "type": "private"},
                "from": {"id": 43, "is_bot": False, "first_name": "Other"},
                "text": "Unauthorized input",
            },
        }
        adapter._record_updates_received([rejected])
        await adapter._app.process_update(
            bridge.execution._update.de_json(rejected, adapter._app.bot)
        )
        assert adapter._updates_dispatched_total == 1
        with patch.object(
            adapter, "_schedule_polling_recovery", lambda *a, **kw: recoveries.append(a)
        ):
            for _ in range(8):
                adapter._check_ingress_dispatch_stall()
            assert not recoveries
            adapter._record_updates_received([rejected])
            for _ in range(8):
                adapter._check_ingress_dispatch_stall()
            assert len(recoveries) == 1
    finally:
        for name, value in saved.items():
            setattr(adapter, name, value)

    root = Path(directory) / "native-session"
    root.mkdir()
    config = GatewayConfig(sessions_dir=root / "sessions", multiplex_profiles=False)
    runner = adapter.gateway_runner
    runner.__init__(config)
    store = runner.session_store
    db = SessionDB(get_hermes_home() / "state.db")
    runner.adapters = {run.Platform.TELEGRAM: adapter}
    captured, agents, transitions = [], [], []
    marker = "UNSAVED_SYNTHETIC_MARKER_984"
    question = "What synthetic marker did I give you?"

    async def executor(event):
        key = runner._session_key_for_source(event.source)
        if event.text == "/new":
            before = store._entries[key].session_id
            reply = await runner._handle_message(event)
            assert key not in runner._agent_cache
            transitions.append((before, store._entries[key].session_id))
            return reply
        entry = store.get_or_create_session(event.source)
        history = store.load_transcript(entry.session_id)
        notes = []
        await runner._hmwa_first_contact_notes(event.source, history, notes)
        assert not notes
        cached = runner._agent_cache.get(key)
        agent = (
            cached[0]
            if cached
            else NS(
                session_id=entry.session_id,
                _session_messages=[],
                valid_tool_names={"mcp__vault__vault_search"},
                model="synthetic",
                _tool_use_enforcement=False,
                _execution_guidance=False,
            )
        )
        agents.append(agent)
        context = NS(
            history=history,
            session_id=entry.session_id,
            session_key=key,
            channel_prompt=None,
            user_config={},
        )
        native_turn = TurnRunner(runner, context)
        provider_history, _, _ = native_turn._load_turn_history(agent, bool(cached))
        system = "\n".join(filter(None, system_prompt._guidance_parts(agent)))
        messages = [
            {"role": "system", "content": system},
            *provider_history,
            {"role": "user", "content": event.text},
        ]
        captured.append((entry.session_id, messages))
        assert "OUT-OF-BAND USER MESSAGE" not in json.dumps(messages)
        assert "<their message>" not in json.dumps(messages)
        user = {"role": "user", "content": event.text}
        reply = {"role": "assistant", "content": "Synthetic provider reply"}
        store.append_to_transcript(entry.session_id, user)
        store.append_to_transcript(entry.session_id, reply)
        agent._session_messages = [*provider_history, user, reply]
        runner._agent_cache[key] = (
            agent,
            "synthetic",
            len(agent._session_messages),
            entry.session_id,
        )
        return reply["content"]

    adapter._message_handler = executor
    bot = adapter._app.bot
    now = int(bridge.queue.now())
    updates = [
        {
            "update_id": uid,
            "message": {
                "message_id": uid,
                "date": now,
                "chat": {"id": 42, "type": "private"},
                "from": {"id": 42, "is_bot": False, "first_name": "Owner"},
                "text": text,
                "link_preview_options": {"is_disabled": True},
            },
        }
        for uid, text in ((31, marker), (32, "/new"), (33, question))
    ]
    updates = [
        json.loads(bridge.execution._update.de_json(payload, bot).to_json())
        for payload in updates
    ]
    from emuru.vault import mutations

    home, vault = root / "mutation-profile", root / "vault"
    home.mkdir(mode=0o700)
    vault.mkdir()
    mutations.begin_request(home, vault, 42, bot.id, 30, "/new")
    bridge.execution.mutation_target = (home, vault)
    try:
        bridge.queue.stage(bot.id, updates, bot.username)
        with patch("hermes_cli.lifecycle.invoke_hook"):
            while await bridge.once():
                pass
        assert len(captured) == 2 and len(transitions) == 1
        assert adapter._updates_dispatched_total == saved["_updates_dispatched_total"]
        old, new = transitions[0]
        assert old != new and captured[0][0] == old and captured[1][0] == new
        assert agents[0] is not agents[1] and agents[1].session_id == new
        assert marker not in json.dumps(captured[1][1])
        assert captured[1][1][-1] == {"role": "user", "content": question}
        assert marker in json.dumps(store.load_transcript(old))
        bridge.queue.stage(bot.id, [updates[1]], bot.username)
        assert not await bridge.once() and len(transitions) == 1
        histories = {sid: store.load_transcript(sid) for sid in (old, new)}
        db.close()
        db = SessionDB(get_hermes_home() / "state.db")
        recreated = SessionStore(config.sessions_dir, config)
        recreated._db = db
        assert {sid: recreated.load_transcript(sid) for sid in (old, new)} == histories

        if adapter._update_receipt_flush is not None:
            await adapter._update_receipt_flush
        receipts = bridge.execution._receipts
        replacement = NS(
            _update_receipt_dir=adapter._update_receipt_dir,
            _update_receipts_loaded=set(),
            _seen_update_ids={},
        )
        receipts._load_receipts(replacement, bot.id)
        assert {f"{bot.id}:{uid}" for uid in (1, 2, 31, 32, 33)}.issubset(
            replacement._seen_update_ids
        )
        receipt_path = receipts._receipt_path(adapter, bot.id)
        before = receipt_path.read_bytes(), receipt_path.stat().st_mtime_ns
        receipts._load_receipts(replacement, bot.id)
        assert (receipt_path.read_bytes(), receipt_path.stat().st_mtime_ns) == before
    finally:
        bridge.execution.mutation_target = None
        db.close()


def check_tools(execution, directory):
    """Actual pinned dispatch callback; synthetic effect survives failure without replay."""
    from agent import tool_executor

    queue = execution.queue
    bot, username = execution.identity()
    now = int(queue.now())
    payload = {
        "update_id": 90,
        "message": {
            "message_id": 90,
            "date": now,
            "chat": {"id": 42, "type": "private"},
            "from": {"id": 42, "is_bot": False},
            "text": "synthetic effect",
        },
    }
    queue.stage(bot, [payload], username)
    row = queue.claim(bot, username)
    assert row["update_id"] == 90
    execution.install_tool_guard(tool_executor)
    agent = NS(_tool_guardrails=NS(before_call=lambda *args: NS(allows_execution=True)))
    state = NS(args={})
    ref = NS(name="mcp__vault__vault_write", args={})
    inbox = Path(directory) / "synthetic-vault" / "00_Inbox"
    inbox.mkdir(parents=True)
    note = inbox / "one.md"

    def write(args):
        with note.open("x") as file:
            file.write("# Synthetic committed effect\n")
        return "created"

    with (
        patch.object(tool_executor, "_pre_tool_block", return_value=(None, {})),
        patch.object(tool_executor, "_begin_tool_execution"),
        patch.object(
            tool_executor,
            "_run_with_activity_heartbeat",
            side_effect=lambda agent, name, callback: callback(),
        ),
        patch("agent.terminal_approval_batch.prepare_current_terminal"),
    ):
        with execution._turn_scope(90) as turn:
            assert execution.inference_permitted(agent)
            result = tool_executor._dispatch_authorized_once(
                agent,
                state,
                ref,
                execute=write,
                scope_block=None,
                display_index=None,
                begin_execution=None,
                authorization_gate=None,
            )
            assert result == "created"
            turn.completed = True
        try:
            tool_executor._dispatch_authorized_once(
                agent,
                state,
                ref,
                execute=write,
                scope_block=None,
                display_index=None,
                begin_execution=None,
                authorization_gate=None,
            )
        except RuntimeError as error:
            assert str(error) == "Owner turn ended; tool execution rejected"
        else:
            raise AssertionError("Late tool dispatch was allowed")
    queue.finish(row["sequence"], False, "provider_failed")
    assert note.exists() and len(list(inbox.glob("*.md"))) == 1
    assert queue.terminal_notice(bot, 90).startswith("I couldn’t finish")
    assert queue.stage(bot, [payload], username) == ["failed"]
    assert queue.claim(bot, username) is None


async def check_mutations(adapter, execution, directory):
    """Pinned PTB command admission and final preview/application; no provider or network."""
    import shutil

    from emuru.vault import mutations

    home = Path(directory) / "mutation-profile"
    home.mkdir(mode=0o700)
    vault = Path(directory) / "mutation-vault"
    shutil.copytree(
        Path(__file__).resolve().parents[1] / "fixtures/hermes-vault", vault
    )
    for name, data in {
        "mutation-policy.json": {
            "enabled": True,
            "roots": ["10_Projects"],
            "vault_path": str(vault),
        },
        "vault-target.json": {"mode": "real", "vault_path": str(vault)},
    }.items():
        record = home / name
        record.write_text(json.dumps(data))
        record.chmod(0o600)
    execution.mutation_target = (home, vault)
    proposals, model_calls = [], []

    async def model(event):
        model_calls.append(event.text)
        identity = mutations.authenticated_request(home, vault)
        number = len(proposals) + 1
        revising = event.text.startswith(
            "The owner is following up on a pending proposal."
        )
        path = (
            proposals[-1]["path"]
            if revising
            else f"10_Projects/native-owner-{number}.md"
        )
        content = (
            "# Revised native project\n- [ ] Revised task ^task-native\n"
            if revising
            else f"# Native owner project {number}\n- [ ] Task ^task-native-{number}\n"
            + ("Preview context line.\n" * 500 if number == 3 else "")
        )
        result = mutations.propose_note(
            home,
            vault,
            path,
            content=content,
            authenticated_id=identity,
        )
        proposals.append(result)
        return "Stored proposal; no mutation applied."

    adapter._message_handler = model
    queue, bot = execution.queue, adapter._app.bot

    async def request(uid, text, reply=None, button=None):
        payload = {
            "update_id": uid,
            "message": {
                "message_id": uid,
                "date": int(queue.now()),
                "chat": {"id": 42, "type": "private"},
                "from": {"id": 42, "is_bot": False},
                "text": text,
                "link_preview_options": {"is_disabled": True},
            },
        }
        if reply is not None:
            payload["message"]["reply_to_message"] = {
                "message_id": 500,
                "date": int(queue.now()),
                "chat": {"id": 42, "type": "private"},
                "from": {"id": bot.id, "is_bot": True, "first_name": "EMURU"},
                "text": "EMURU approval: "
                + reply
                + "\nRevision: "
                + mutations.owner_preview(home, vault, reply, 42, bot.id)[
                    "approval_digest"
                ][:16],
            }
        if button is not None:
            payload = {
                "update_id": uid,
                "callback_query": {
                    "id": str(uid),
                    "chat_instance": "synthetic",
                    "from": payload["message"]["from"],
                    "data": f"emuru:{text}:{button['proposal_id']}:{button['approval_digest'][:16]}",
                    "message": {
                        **payload["message"],
                        "from": {"id": bot.id, "is_bot": True},
                    },
                },
            }
        queue.stage(bot.id, [payload], bot.username)
        while await execution.worker.once():
            pass
        assert (
            queue.db.execute(
                "SELECT state FROM updates WHERE update_id=?", (uid,)
            ).fetchone()[0]
            == "completed"
        )

    await request(100, "create native project")
    proposal = proposals[0]
    identity = proposal["proposal_id"]
    assert not (vault / proposal["path"]).exists()
    await request(101, "create native project")
    assert model_calls == ["create native project"]
    await request(102, "/apply")
    await request(103, f"/apply {identity}")
    assert not (vault / proposal["path"]).exists()
    await request(104, f"/apply {identity} writers-paused")
    assert (vault / proposal["path"]).read_text() == proposal["content"]
    modified = (vault / proposal["path"]).stat().st_mtime_ns
    await request(105, f"/apply {identity} writers-paused")
    assert (vault / proposal["path"]).stat().st_mtime_ns == modified
    await request(106, "/propose-new create native project")
    assert model_calls == ["create native project", "create native project"]
    cancelled = proposals[1]
    assert cancelled["proposal_id"] != identity
    assert not (vault / cancelled["path"]).exists()
    owner, bot_id = execution.queue.owner_id, execution.identity()[0]
    assert (
        mutations.owner_preview(home, vault, cancelled["proposal_id"], owner, bot_id)[
            "proposal_id"
        ]
        == cancelled["proposal_id"]
    )
    try:
        mutations.owner_preview(
            home, vault, cancelled["proposal_id"], owner + 1, bot_id
        )
    except ValueError:
        pass
    else:
        raise AssertionError("Proposal preview was not bound to its owner")
    await request(108, f"/cancel {cancelled['proposal_id']}")
    await request(109, f"/apply {cancelled['proposal_id']} writers-paused")
    assert not (vault / cancelled["path"]).exists()
    await request(107, f"/cancel {identity}")
    assert (vault / proposal["path"]).stat().st_mtime_ns == modified
    await request(110, "/propose-new create conversational project")
    pending = proposals[-1]
    assert not (vault / pending["path"]).exists()
    await request(111, "Change the first task", reply=pending["proposal_id"])
    revised = proposals[-1]
    assert (
        revised["proposal_id"] == pending["proposal_id"]
        and revised["path"] == pending["path"]
    )
    assert (
        mutations.owner_preview(home, vault, pending["proposal_id"], owner, bot_id)[
            "outcome"
        ]
        == "proposed"
    )
    assert not (vault / revised["path"]).exists()
    await request(118, "a", button=pending)
    assert not (vault / revised["path"]).exists()
    await request(112, "yes", reply=revised["proposal_id"])
    assert (vault / revised["path"]).read_text() == revised["content"]
    await request(113, "approve, writers paused", reply=revised["proposal_id"])
    assert (vault / revised["path"]).read_text() == revised["content"]
    stamp = (vault / revised["path"]).stat().st_mtime_ns
    await request(114, "approve, writers paused", reply=revised["proposal_id"])
    assert (vault / revised["path"]).stat().st_mtime_ns == stamp
    await request(115, "/propose-new create rejected project")
    rejected = proposals[-1]
    await request(116, "r", button=rejected)
    await request(117, "approve, writers paused", reply=rejected["proposal_id"])
    assert not (vault / rejected["path"]).exists()
    assert (
        mutations.owner_preview(home, vault, rejected["proposal_id"], owner, bot_id)[
            "outcome"
        ]
        == "cancelled"
    )
    await request(119, "/propose-new create button-accepted project")
    accepted = proposals[-1]
    await request(120, "a", button=accepted)
    assert (vault / accepted["path"]).read_text() == accepted["content"]
    execution.mutation_target = None


async def check_notices(run, adapter, execution, sent, verify_routines, sample):
    import asyncio
    import os
    from datetime import timedelta
    from threading import Event

    import hermes_time
    from cron import jobs
    from cron.scheduler_provider import resolve_cron_scheduler
    from hermes_constants import get_hermes_home

    from emuru.deployment import install_routines
    from emuru.hermes.routines import Routines, routine_store
    from emuru.projects import daily

    home = get_hermes_home() / "profiles/emuru"
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(
        "timezone: Europe/Rome\ncron:\n  provider: emuru_routines\n"
    )
    install_routines(home, apply=True)
    origin = {"platform": "telegram", "chat_id": 42, "bot_id": 7}
    with patch.dict(
        os.environ, HERMES_HOME=str(home), EMURU_HERMES_PROFILE_HOME=str(home)
    ):
        verify_routines()
        now = hermes_time.now().replace(
            year=2027, month=3, day=27, hour=16, minute=0, second=0, microsecond=0
        )
        uid = 2

        async def ask(text, *, voice=False):
            nonlocal uid
            uid += 1
            message = dict(sample["message"], message_id=uid, text=text)
            if voice:
                del message["text"]
                message["voice"] = {"file_id": "sample"}
            update = {"update_id": uid, "message": message}
            async with asyncio.timeout(5):
                with patch.object(execution, "_transcribe", return_value=text):
                    execution.worker.stage(7, [update, update], "synthetic")
                    while execution.queue.status() != {"completed": uid}:
                        await asyncio.sleep(0.01)
            return sent.pop()

        with (
            patch.object(hermes_time, "now", lambda: now),
            patch.object(jobs, "_hermes_now", lambda: now),
        ):
            request = "Remind me tomorrow at 16:00 to /delete *literal*"
            for when in (
                "",
                "today at 15:59",
                "tomorrow at 02:30",
                "2027-10-31 at 02:30",
            ):
                assert "Which" in await ask(f"Remind me {when} to call")
            confirm = await ask(request, voice=True)
            assert "don’t have any reminders" in await ask("List my reminders")
            assert "tomorrow at 16:00" in await ask(confirm.split(": ", 1)[1])
            await ask(request)
            assert "tomorrow at 16:00" in await ask(
                "Remind me to call tomorrow at 16:00"
            )
            assert "Which" in await ask("Cancel my reminder")
            await ask("Remind me tomorrow at 17:00 to call")
            choices = await ask("Cancel my reminder to call")
            assert choices.count("Cancel reminder 2027-03-28") == 2
            assert "cancelled" in await ask(
                "Cancel reminder 2027-03-28 at 17:00 to call"
            )
            now += timedelta(days=1)
            with (
                routine_store(),
                patch.object(jobs, "_hermes_now", lambda: now - timedelta(days=2)),
            ):
                for minutes, text, target in (
                    (360, "late", origin),
                    (1440, "expired", origin),
                    (0, "foreign", origin | {"chat_id": 43}),
                    (0, "wrong bot", origin | {"bot_id": 8}),
                    (0, "unrelated", None),
                    (0, "midnight", origin),
                    (0, "rerouted", origin),
                    (0, "uncertain", origin),
                ):
                    jobs.create_job(
                        text,
                        (now - timedelta(minutes=minutes)).isoformat(),
                        name="reminder",
                        deliver="local",
                        origin=target,
                    )
            vault = home / "vault"
            (vault / "00_Inbox").mkdir(parents=True)
            execution.mutation_target = home, vault
            note = vault / "00_Inbox/Day.md"
            note.write_text("---\ntags: [daily]\n---\n- [ ] Old task")
            assert "Old task" in daily.facts(
                execution.mutation_target, execution.root, 42, 7, now.timestamp()
            )
            content = (
                """- [ ] New task
## Commitments
- 2027-03-28T17:00 Meet Sam
## Next actions
- Book room
## Blockers
- Missing key
"""
                + "- [ ] "
                + "x" * 4100
            )
            note.write_text(content)
            pending = await ask("list reminders")
            assert pending.count("/delete *literal*") == 1
            assert not any(
                word in pending
                for word in ("brief", "expired", "foreign", "wrong bot", "unrelated")
            )
            assert "today at 16:00 — call" in pending
            with routine_store():
                assert all(job["id"] not in pending for job in jobs.list_jobs())
            cancel = "Cancel my reminder to call"
            confirm = await ask(cancel, voice=True)
            assert (
                confirm
                == "Type to confirm: Cancel reminder 2027-03-28 at 16:00 to call"
            )
            assert "cancelled" in await ask(confirm.split(": ", 1)[1])
            assert "Which" in await ask(cancel)
            bot = type(adapter._app.bot)
            send = bot.send_message
            attempts = []

            async def transport(self, **kwargs):
                if kwargs["text"] == "midnight":
                    with patch.object(
                        hermes_time, "now", lambda: now + timedelta(days=1)
                    ):
                        return await send(self, **kwargs)
                if kwargs["text"] == "rerouted":
                    return await send(self, **kwargs, api_kwargs={"chat_id": 43})
                if kwargs["text"] == "uncertain":
                    attempts.append(1)
                    raise TimeoutError
                return await send(self, **kwargs)

            with patch.object(bot, "send_message", transport):
                for _ in range(2):
                    provider = resolve_cron_scheduler()
                    assert isinstance(provider, Routines)
                    stop = Event()
                    stop.wait = lambda timeout, stop=stop: stop.set()
                    await asyncio.to_thread(
                        provider.start,
                        stop,
                        adapters={run.Platform.TELEGRAM: adapter},
                        loop=asyncio.get_running_loop(),
                    )
            assert "don’t have any reminders" in await ask("list reminders")
            assert attempts == [1]
            execution.mutation_target = None
            with routine_store():
                briefs = [j for j in jobs.list_jobs() if j["name"] == "brief"]
                assert (
                    len(briefs) == 1 and briefs[0]["schedule"]["expr"] == "0 10 * * *"
                )
            (brief,) = [text for text in sent[2:] if "**Stored facts**" in text]
            assert len(brief) <= 4096 and "omitted" in brief
            facts, advice = brief.split("**Suggestions**")
            assert (
                facts.startswith("Late") and "Old task" not in facts and advice.strip()
            )
            for item in ("New task", "Meet Sam", "Book room", "Missing key"):
                assert item + " (00_Inbox/Day.md" in facts, facts
            assert note.read_text() == content
            sent.remove(brief)
            assert sorted(sent[2:]) == ["/delete *literal*", "Late reminder: late"], (
                sent[2:]
            )
            del sent[2:]


def check_routines(day, at, stage):
    from datetime import datetime, timedelta
    from threading import Event

    import hermes_time
    from cron import delivery_queue, executions, jobs
    from hermes_constants import get_hermes_home

    from emuru.hermes.routines import (
        Routines,
        eligible_routine,
        reminder_request,
        routine_store,
    )

    home = get_hermes_home()
    assert home.parent.parent.name.startswith("emuru-cron-")
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text("timezone: UTC\n")
    zone = hermes_time.now().tzinfo
    assert str(zone) == "Europe/Rome"
    today = datetime.fromisoformat(day).replace(tzinfo=zone)
    due = today.replace(hour=10)
    clock = today - timedelta(days=2)
    hermes_time.now = lambda: clock
    jobs._hermes_now = executions._hermes_now = delivery_queue._hermes_now = (
        hermes_time.now
    )
    origin = {"platform": "telegram", "chat_id": 42, "bot_id": 7}
    early = due - timedelta(hours=1)
    if stage in ("create", "resume", "crash"):
        with routine_store():

            def reminder(when):
                return jobs.create_job(
                    "literal",
                    when.isoformat(),
                    name="reminder",
                    deliver="local",
                    origin=origin,
                )["id"]

            reminder(due if at != "00:01" else today - timedelta(minutes=1))
            reminder(due + timedelta(days=1))
            jobs.pause_job(reminder(due))
            key = jobs.create_job(
                "cancel me",
                due.isoformat(),
                name="reminder",
                deliver="local",
                origin=origin,
            )["id"]
            brief = jobs.create_job(
                "brief", "0 10 * * *", name="brief", deliver="local", origin=origin
            )
            if at == "09:59":
                reminder(early)
            held = reminder(early)
            if at == "00:01":
                clock = due - timedelta(days=1)
                brief = jobs.claim_job_for_fire(brief["id"], return_job=True)
                run = executions.create_execution(
                    brief["id"],
                    source="cron",
                    scheduled_instant=brief["_scheduled_instant"],
                )
                delivery_queue.enqueue(run["id"], brief, brief["prompt"])
            else:
                clock = early
                assert jobs.claim_job_for_fire(held)
        assert "cancelled" in reminder_request(f"Cancel reminder {key}", origin, False)
        if stage == "create":
            return

    sent = []

    def send(job, late):
        assert eligible_routine(job, home, 7, 42)
        if stage == "crash" and job["name"] == "brief":
            os._exit(73)
        sent.append(
            (job["name"], datetime.fromisoformat(job["_scheduled_instant"]), late)
        )

    def tick():
        stop = Event()
        stop.wait = lambda timeout: stop.set()
        Routines(send).start(stop)
        assert not jobs.get_ticker_last_error()
        assert not jobs.list_jobs() and not delivery_queue.queue_path().exists()

    clock = datetime.fromisoformat(day + "T" + at).replace(tzinfo=zone)
    if at == "09:59":
        tick()
        assert sent == ([] if stage == "repeat" else [("reminder", early, True)])
        sent.clear()
        clock = due
    tick()
    tick()
    expected = (
        []
        if at == "00:01" or stage in ("repeat", "recover")
        else [(name, due, clock > due) for name in ("brief", "reminder")]
    )
    assert sorted(sent) == expected, (day, at, stage, sent)
    with routine_store():
        if stage == "recover":
            brief = next(j for j in jobs.list_jobs() if j["name"] == "brief")
            run = brief["latest_execution"]
            assert (
                run["status"]
                == delivery_queue.get_status(run["id"])["status"]
                == "unknown"
            )
        assert any(
            j["next_run_at"] == (due + timedelta(days=1)).isoformat()
            and j["name"] == "reminder"
            for j in jobs.list_jobs()
        )


if __name__ == "__main__":
    import os
    import subprocess
    import sys
    import tempfile

    if len(sys.argv) == 2:

        def exercise(day, at, *stages):
            with tempfile.TemporaryDirectory(prefix="emuru-cron-") as home:
                home = str(Path(home) / "profiles/emuru")
                for stage in stages:
                    result = subprocess.run(
                        [sys.executable, "-I", *sys.argv, day, at, stage],
                        check=False,
                        env=dict(
                            os.environ,
                            HERMES_HOME=home,
                            EMURU_HERMES_PROFILE_HOME=home,
                            HERMES_TIMEZONE="Europe/Rome",
                        ),
                    )
                    assert result.returncode == (73 if stage == "crash" else 0), stage

        exercise("2027-03-28", "16:00", "crash", "recover", "recover")
        for day in ("2027-03-28", "2027-10-31"):
            for mode in ("resume", "restart"):
                for at in ("09:59", "10:00", "16:00", "23:59", "00:01"):
                    stages = ["resume"] if mode == "resume" else ["create", "scan"]
                    exercise(day, at, *stages, "repeat")
                    print(day, mode, at, "passed")
    else:
        sys.path[:0] = [sys.argv[1], str(Path(__file__).resolve().parents[2] / "src")]
        check_routines(*sys.argv[2:])
