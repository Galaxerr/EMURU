"""Fake PTB and Hermes boundaries exercise the installed bridge's actual guards."""

import asyncio
import json
import sys
from types import SimpleNamespace as NS

import pytest
from telegram_helpers import DeterministicTelegram
from telegram_helpers import update as raw

from emuru.telegram.queue import TelegramQueue
from emuru.telegram.worker import TelegramWorker, TurnResult


def test_ingress_progress_includes_filtered_status_and_duplicate_updates(boundary):
    b = boundary

    async def check():
        rejected = raw(1, "text accompanying forbidden media")
        rejected["message"]["photo"] = [{"file_id": "synthetic"}]
        b.bot.batch = [
            b.Update(rejected),
            b.Update(raw(2, "hello")),
            b.Update(raw(3, "/status")),
            b.Update(raw(2, "hello")),
        ]
        await b.bot.get_updates()
        for update in b.bot.batch:
            await b.app.process_update(update)
        assert b.adapter._updates_dispatched_total == 4
        assert not b.effects
        assert b.queue.status() == {"queued": 1, "completed": 1}
        assert await b.bridge.once()
        assert b.adapter._updates_dispatched_total == 4
        assert b.effects == ["hello"]

    asyncio.run(check())


@pytest.mark.parametrize(
    "decision",
    [
        "voice_accept",
        "button_accept",
        "text_accept",
        "button_reject",
        "text_reject",
        "command_reject",
        "addressed_command_reject",
        "explicit_command_reject",
        "large_accept",
        "expire",
    ],
)
def test_single_proposal_message_revision_and_decisions(boundary, tmp_path, decision):
    from telegram_helpers import callback_update
    from vault_helpers import create_vault

    from emuru.vault import mutations as m

    b = boundary
    home = tmp_path / "profile"
    home.mkdir(mode=0o700)
    policy = home / "mutation-policy.json"
    policy.write_text('{"enabled":false,"roots":["10_Projects"]}')
    policy.chmod(0o600)
    vault = create_vault(tmp_path)
    b.execution.mutation_target = (home, vault)
    previews = []

    async def model(event):
        draft = await b.bot._post(
            "sendMessage", {"chat_id": 42, "text": "Draft streaming"}
        )
        await b.bot._post(
            "editMessageText",
            {
                "chat_id": 42,
                "message_id": draft["message_id"],
                "text": "Updated streaming draft",
            },
        )
        if "What does this mean?" in event.text:
            return {"final_response": "A draft needs your approval."}
        result = m.propose_note(
            home,
            vault,
            "10_Projects/new.md",
            content="# Revised"
            if previews
            else "# Original"
            + ("\n" + "😀" * 9000 if decision == "large_accept" else ""),
            authenticated_id=m.authenticated_request(home, vault),
        )
        previews.append(result)
        return {"final_response": "Proposal stored; please approve."}

    b.adapter.runner._run_agent = model

    async def request(payload):
        if "callback_query" in payload:
            b.bot.batch = [NS(to_json=lambda: json.dumps(payload))]
            await b.bot.get_updates()
            assert b.network[-1] == (
                "answerCallbackQuery",
                {"callback_query_id": payload["callback_query"]["id"]},
            )
        else:
            payload["message"]["message_id"] += 1000
            b.bot.batch = [b.Update(payload)]
            await b.bot.get_updates()
        assert await b.bridge.once()
        assert (
            b.queue.db.execute(
                "SELECT state FROM updates WHERE update_id=?", (payload["update_id"],)
            ).fetchone()[0]
            == "completed"
        )

    async def check():
        request_text = "create project at 10_Projects/new.md"
        spoken = decision == "voice_accept"
        if spoken:

            async def transcribe(file_id):
                return request_text

            b.execution._transcribe = transcribe
            payload = voice()
        else:
            payload = raw(1, request_text)
            payload["message"]["link_preview_options"] = {"is_disabled": True}
        await request(payload)
        first = previews[0]
        messages = [
            data
            for endpoint, data in b.network
            if endpoint in {"sendMessage", "sendDocument"}
        ]
        message = messages[-1]
        card = message.get("text", message.get("caption"))
        assert (
            "# Original" in card or b"# Original" in message["document"]
        ) and "Apply these exact changes?" in card
        buttons = message["reply_markup"]["inline_keyboard"][0]
        if spoken:
            assert "type" in card
            b.queue.recover(receive=True)
            assert b.queue.stage(7, [payload]) == ["completed"]
            first_voice_delivery = b.bot.proposal_message_id
            forged = callback_update(2, "", "")
            forged["callback_query"]["message"]["message_id"] = (
                b.bot.proposal_message_id
            )
            forged["callback_query"]["data"] = buttons[-1]["callback_data"].replace(
                ":r:", ":a:"
            )
            await request(forged)
            await request(raw(3, "I accept"))
            assert not (vault / first["path"]).exists()
            await request(raw(4, "Change the goal"))
            latest = b.bot.proposal_message_id
            confirm = raw(5, "I accept")
            confirm["message"]["reply_to_message"] = {
                "message_id": first_voice_delivery,
                "chat": {"id": 42, "type": "private"},
                "from": {"id": 7, "is_bot": True},
                "text": card,
            }
            await request(confirm)
            assert not (vault / first["path"]).exists()
            confirm["update_id"] = 6
            confirm["message"]["reply_to_message"]["message_id"] = latest
            await request(confirm)
            assert (vault / first["path"]).read_text() == "# Revised"
            assert b.queue.stage(7, [confirm]) == ["completed"]
            assert not await b.bridge.once()
            return
        assert [button["text"] for button in buttons] == ["Accept", "Decline"]
        first_delivery = b.bot.proposal_message_id
        assert all(len(button["callback_data"].encode()) <= 64 for button in buttons)
        if decision == "expire":
            import time

            with m.journal(home) as db:
                db.execute(
                    "UPDATE proposal_lifecycle SET created_at=?", (time.time() - 86401,)
                )
                db.commit()
            b.bot.batch = ()
            await b.bot.get_updates()
            assert (
                m.owner_preview(home, vault, first["proposal_id"], 42, 7)["outcome"]
                == "expired"
            )
            assert not (vault / first["path"]).exists()
            return
        await request(raw(2, "What does this mean?"))
        assert b.network[-1][1]["text"] == "A draft needs your approval."
        await request(raw(3, "Change the goal"))
        revised = previews[-1]
        assert revised["proposal_id"] == first["proposal_id"]
        assert revised["approval_digest"] != first["approval_digest"]
        assert b.network[-1][1]["text"].count("# Revised") == 1
        revised_buttons = b.network[-1][1]["reply_markup"]["inline_keyboard"][0]
        stale_button = callback_update(4, "", "")
        stale_button["callback_query"]["data"] = buttons[0]["callback_data"]
        await request(stale_button)
        assert "No applicable" in b.network[-1][1]["text"]
        assert not (vault / first["path"]).exists()
        stale = raw(5, "I accept")
        stale["message"]["reply_to_message"] = {
            "message_id": first_delivery,
            "chat": {"id": 42, "type": "private"},
            "from": {"id": 7, "is_bot": True},
            "text": card,
        }
        await request(stale)
        assert "No applicable" in b.network[-1][1]["text"]
        assert not (vault / first["path"]).exists()
        if decision.startswith("button"):
            payload = callback_update(
                6,
                revised["proposal_id"],
                revised["approval_digest"][:16],
                "a" if decision.endswith("accept") else "r",
            )
            payload["callback_query"]["message"]["message_id"] = (
                b.bot.proposal_message_id
            )
            index = 0 if decision.endswith("accept") else 1
            payload["callback_query"]["data"] = revised_buttons[index]["callback_data"]
        else:
            payload = raw(
                6,
                f"/reject {revised['proposal_id']}"
                if decision == "explicit_command_reject"
                else "/reject@emuru"
                if decision == "addressed_command_reject"
                else "/reject"
                if decision == "command_reject"
                else "I accept"
                if decision.endswith("accept")
                else "I reject",
            )
        await request(payload)
        outcome = m.owner_preview(home, vault, revised["proposal_id"], 42, 7)
        assert outcome["outcome"] == (
            "applied" if decision.endswith("accept") else "cancelled"
        )
        if decision.endswith("accept"):
            assert (vault / revised["path"]).read_text() == "# Revised"
        else:
            assert not (vault / revised["path"]).exists()
            assert (
                b.network[-1][1]["text"]
                == f"I declined the proposal for {revised['path']}."
            )
        assert b.queue.stage(7, [payload], "emuru") == ["completed"]
        assert not await b.bridge.once()

    asyncio.run(check())


@pytest.mark.parametrize("count", [0, 2])
def test_reject_requires_one_pending_proposal(boundary, tmp_path, count):
    from vault_helpers import create_vault

    from emuru.vault import mutations as m

    b = boundary
    home = tmp_path / "profile"
    home.mkdir(mode=0o700)
    policy = home / "mutation-policy.json"
    policy.write_text('{"enabled":false,"roots":["10_Projects"]}')
    policy.chmod(0o600)
    vault = create_vault(tmp_path)
    b.execution.mutation_target = (home, vault)
    for uid in range(count):
        identity, _ = m.begin_request(home, vault, 42, 7, uid, f"project {uid}")
        m.propose_note(
            home,
            vault,
            f"10_Projects/{uid}.md",
            content="# Draft",
            authenticated_id=identity,
        )

    async def check():
        b.queue.stage(7, [raw(10, "/reject")], "emuru")
        assert await b.bridge.once()
        assert b.network[-1][1]["text"] == (
            "No pending proposal."
            if not count
            else "Several proposals are pending. Use /cancel <proposal-id>."
        )
        assert len(m.pending_previews(home, vault, 42, 7)) == count
        assert not b.adapter.runner.model_histories

    asyncio.run(check())


@pytest.mark.parametrize("command", ["/new", "/new@emuru", "/help", "/stop"])
def test_native_commands_ignore_interrupted_proposal_request(
    boundary, tmp_path, command
):
    from vault_helpers import create_vault

    from emuru.vault import mutations as m

    b = boundary
    home = tmp_path / "profile"
    home.mkdir(mode=0o700)
    vault = create_vault(tmp_path)
    b.execution.mutation_target = (home, vault)
    stale, _ = m.begin_request(home, vault, 42, 7, 100, command)
    runner = b.adapter.runner
    runner.histories["A"] = [{"role": "user", "content": "Preserve history"}]

    async def check():
        for uid in (101, 102):
            b.queue.stage(7, [raw(uid, command)], "emuru")
            worked = await b.bridge.once()
            if command == "/stop":
                assert not worked
                assert b.network[-1][1]["text"] == "There’s no active request."
            else:
                assert worked
                assert b.network[-1][1]["text"].split("\n")[0] == (
                    "New session started. Previous conversation preserved."
                    if command.startswith("/new")
                    else "native command"
                )
            assert b.queue.stage(7, [raw(uid, command)], "emuru") == ["completed"]
            assert not await b.bridge.once()
        assert runner.resets == (2 if command.startswith("/new") else 0)
        assert runner.histories["A"] == [
            {"role": "user", "content": "Preserve history"}
        ]
        assert not runner.model_histories
        with m.journal(home) as db:
            assert (
                db.execute(
                    "SELECT state FROM owner_requests WHERE id=?", (stale,)
                ).fetchone()[0]
                == "started"
            )

    asyncio.run(check())


def test_failed_read_can_be_asked_again_without_replaying_updates(boundary, tmp_path):
    from vault_helpers import create_vault

    from emuru.vault import mutations

    b = boundary
    home = tmp_path / "profile"
    home.mkdir(mode=0o700)
    vault = create_vault(tmp_path)
    b.execution.mutation_target = (home, vault)
    question = (
        "Identify projects, documented status, and source path. Do not update notes."
    )
    before = {p: p.read_bytes() for p in vault.rglob("*.md")}

    async def check():
        b.adapter.runner.agent_result = {"failed": True}
        b.queue.stage(7, [raw(1, question)])
        assert await b.bridge.once()
        assert await b.bridge.once()
        b.adapter.runner.agent_result = {"final_response": "native reply"}
        b.queue.stage(7, [raw(2, question), raw(2, question)])
        assert await b.bridge.once()
        assert not await b.bridge.once()
        assert b.network[-1][1]["text"] == "native reply"
        assert len(b.adapter.runner.model_histories) == 2
        assert b.queue.stage(7, [raw(1, question)]) == ["failed"]
        assert not await b.bridge.once()
        with mutations.journal(home) as db:
            assert db.execute("SELECT count(*) FROM owner_requests").fetchone()[0] == 2
        assert {p: p.read_bytes() for p in vault.rglob("*.md")} == before

    asyncio.run(check())


@pytest.mark.parametrize("rotated", [False, True])
def test_reset_reports_actual_session_transition(boundary, rotated, caplog):
    b = boundary
    runner = b.adapter.runner
    runner.reset_error_before, runner.reset_error_after = not rotated, rotated

    async def check():
        b.queue.stage(7, [raw(1, "/new")], "emuru")
        assert await b.bridge.once()
        if rotated:
            assert (
                b.network[-1][1]["text"]
                == "New session started. Previous conversation preserved."
            )
            assert b.queue.status() == {"completed": 1}
        else:
            assert b.queue.status() == {"failed": 1}
        assert runner.resets == int(rotated)
        assert not runner.model_histories
        assert "SYNTHETIC_SECRET" not in caplog.text
        b.queue.stage(7, [raw(1, "/new")], "emuru")
        await b.bridge.once()
        assert runner.resets == int(rotated)

    asyncio.run(check())


@pytest.mark.parametrize(
    "error", [RuntimeError("SYNTHETIC_SECRET"), asyncio.CancelledError()]
)
def test_reset_survives_failed_typing_indicator(boundary, error, caplog):
    b = boundary
    b.bot.action_error = error
    b.adapter.runner.reset_typing = True

    async def check():
        b.queue.stage(7, [raw(1, "/new")], "emuru")
        assert await b.bridge.once()
        assert b.queue.status() == {"completed": 1}
        assert b.adapter.runner.resets == 1
        assert (
            b.network[-1][1]["text"]
            == "New session started. Previous conversation preserved."
        )
        assert not b.adapter.runner.model_histories
        assert "SYNTHETIC_SECRET" not in caplog.text

    asyncio.run(check())


def test_registry_adapter_starts_consumer_and_drains_ingress(
    boundary, runtime, monkeypatch
):
    b = boundary
    monkeypatch.setattr(runtime.native, "verify_native_contract", lambda *a, **kw: None)

    async def check():
        adapter = b.adapter.runner._create_adapter("telegram", b.adapter.config)
        assert type(adapter) is b.plugin_cls
        b.app.adapter = adapter
        adapter._app = b.app
        b.bot.batch = [b.Update(raw(20, "factory request"))]
        await b.bot.get_updates()
        assert b.queue.status() == {"queued": 1}
        await adapter.connect()
        await b.bridge.require_consumer()
        await asyncio.wait_for(b.started.wait(), 1)
        for _ in range(100):
            if b.queue.status() == {"completed": 1}:
                break
            await asyncio.sleep(0.001)
        assert b.effects == ["factory request"]
        assert b.queue.status() == {"completed": 1}
        assert b.execution.identity()[0] == b.bot.id == 7
        assert b.network == [
            ("sendMessage", {"chat_id": 42, "text": "On it, boss!"}),
            ("sendMessage", {"chat_id": 42, "text": "native reply"}),
        ]
        await adapter.disconnect()

    asyncio.run(check())


def test_readiness_requires_real_consumer_and_bot_scope(boundary):
    b = boundary

    async def check():
        with pytest.raises(RuntimeError, match="consumer_not_running"):
            await b.bridge.require_consumer()
        await b.adapter.connect()
        await b.bridge.require_consumer()
        assert b.bridge.queue is b.queue
        b.bot.id = 8
        with pytest.raises(RuntimeError, match="consumer_not_running"):
            await b.bridge.require_consumer()
        await b.bridge.stop()

    asyncio.run(check())


def test_local_status_bypasses_active_turn_and_keeps_duplicate_receipt(boundary):
    b = boundary

    async def check():
        b.queue.stage(7, [raw(1, "wait")])
        await b.adapter.connect()
        await asyncio.wait_for(b.started.wait(), 1)
        b.bot.batch = [b.Update(raw(2, "/status@emuru"))]
        await b.bot.get_updates()
        await b.app.process_update(b.bot.batch[0])
        assert b.queue.status() == {"started": 1, "completed": 1}
        assert b.effects == ["wait"]
        assert b.network[0][1]["text"].startswith("I’m ready.")
        await b.bot.get_updates()
        await b.app.process_update(b.bot.batch[0])
        assert len(b.network) == 1
        unauthorized = raw(3, "/status")
        unauthorized["message"]["from"]["id"] = 43
        b.bot.batch = [b.Update(unauthorized)]
        await b.bot.get_updates()
        await b.app.process_update(b.bot.batch[0])
        assert len(b.network) == 1
        b.release.set()
        await b.bridge.stop()

    asyncio.run(check())


@pytest.mark.parametrize("command", ["/stop", "/stop@emuru"])
@pytest.mark.parametrize("suppress_cancel", [False, True])
@pytest.mark.parametrize("distinct_stop", [False, True])
def test_owner_stop_interrupts_blocked_turn_and_preserves_pending(
    boundary, command, suppress_cancel, distinct_stop
):
    b = boundary
    if suppress_cancel:
        native = b.adapter.runner._handle_message_with_agent

        async def ignores_cancel(event):
            try:
                return await native(event)
            except asyncio.CancelledError:
                return "must not escape"

        b.adapter.runner._handle_message_with_agent = ignores_cancel

    async def check():
        b.queue.stage(7, [raw(1, "wait"), raw(2, "second")])
        await b.adapter.connect()
        await asyncio.wait_for(b.started.wait(), 1)
        try:
            b.bot.batch = [
                b.Update(raw(3, command)),
                b.Update(raw(4 if distinct_stop else 3, command)),
            ]
            await b.bot.get_updates()
            await b.app.process_update(b.bot.batch[0])
            await b.app.process_update(b.bot.batch[1])
            done, _ = await asyncio.wait({b.bridge._task}, timeout=1)
            assert done, "Stop must interrupt before release or the owner deadline"
            assert not b.release.is_set()
            assert b.queue.status() == {
                "interrupted": 1,
                "queued": 1,
                "completed": 2 if distinct_stop else 1,
            }
            assert b.bridge.retired and b.effects == ["wait"]
            assert len(b.network) == (2 if distinct_stop else 1)
            for _, data in b.network:
                assert "Restart the gateway" in data["text"]
            with pytest.raises(RuntimeError, match="restart"):
                await b.bridge.once()
            b.release.set()
            await asyncio.sleep(0)
            assert all(data.get("text") != "native reply" for _, data in b.network)
        finally:
            b.release.set()
            await b.bridge.stop()

        recovered = TelegramQueue(
            b.queue.path, b.queue.settings, 42, clock=lambda: 100000
        )
        calls = []

        async def execute(payload):
            calls.append(payload["update_id"])
            return TurnResult(True)

        try:
            recovered.recover()
            assert recovered.stage(7, [raw(1, "wait"), raw(3, command)], "emuru") == [
                "interrupted",
                "completed",
            ]
            restarted = TelegramWorker(recovered, DeterministicTelegram(execute))
            while await restarted.once():
                pass
            assert calls == [2]
        finally:
            recovered.close()

    asyncio.run(check())


@pytest.mark.parametrize("command", ["/stop", "/stop@emuru"])
def test_idle_stop_does_not_interrupt_later_input_in_same_batch(boundary, command):
    b = boundary

    async def check():
        b.queue.stage(7, [raw(1, command), raw(2, "hello")], "emuru")
        assert await b.bridge.once()
        assert b.queue.status() == {"completed": 2}
        assert b.effects == ["hello"] and not b.bridge.retired
        assert b.network[0][1]["text"] == "There’s no active request."
        assert not await b.bridge.once()

    asyncio.run(check())


@pytest.mark.parametrize("refusal", ["owner", "chat", "bot", "address", "dispatch"])
def test_untrusted_or_readmitted_stop_cannot_interrupt_active_turn(boundary, refusal):
    b = boundary

    async def check():
        b.queue.stage(7, [raw(1, "wait")])
        await b.adapter.connect()
        await asyncio.wait_for(b.started.wait(), 1)
        update = raw(2, "/stop")
        if refusal == "owner":
            update["message"]["from"]["id"] = 43
        elif refusal == "chat":
            update["message"]["chat"]["type"] = "group"
        elif refusal == "bot":
            update["message"]["from"]["is_bot"] = True
        elif refusal == "address":
            update["message"]["text"] = "/stop@other"
        try:
            b.bot.batch = [b.Update(update)]
            await b.bot.get_updates()
            if refusal == "dispatch":
                b.queue.owner_id = 43
            await b.app.process_update(b.bot.batch[0])
            assert not b.bridge.retired and not b.bridge._task.done()
            assert b.effects == ["wait"] and not b.network
            assert b.queue.status() == (
                {"started": 1, "rejected": 1}
                if refusal == "dispatch"
                else {"started": 1}
            )
        finally:
            b.queue.owner_id = 42
            b.release.set()
            await b.bridge.stop()

    asyncio.run(check())


def test_new_is_fifo_control_without_model_and_preserves_old_transcript(boundary):
    b = boundary
    runner = b.adapter.runner
    marker = "UNSAVED_SYNTHETIC_MARKER"
    runner.histories["A"] = [{"role": "user", "content": marker}]
    runner.cached_history = list(runner.histories["A"])

    async def check():
        b.bot.batch = [
            b.Update(raw(1, "wait")),
            b.Update(raw(2, "before boundary")),
            b.Update(raw(3, "/new@emuru")),
            b.Update(raw(4, "after boundary")),
        ]
        await b.bot.get_updates()
        await b.adapter.connect()
        await asyncio.wait_for(b.started.wait(), 1)
        await b.app.process_update(b.bot.batch[2])
        assert runner.resets == 0
        assert runner.session_store._entries["owner"].session_id == "A"
        b.release.set()
        for _ in range(100):
            if b.queue.status() == {"completed": 4}:
                break
            await asyncio.sleep(0.001)
        assert b.queue.status() == {"completed": 4}
        assert runner.resets == 1
        assert runner.session_store._entries["owner"].session_id == "B1"
        assert runner.cached_agent is runner.cached_history is None
        assert runner.histories["A"] == [{"role": "user", "content": marker}]
        assert [(text, sid) for text, sid, _ in runner.model_histories] == [
            ("wait", "A"),
            ("before boundary", "A"),
            ("after boundary", "B1"),
        ]
        assert runner.model_histories[-1][2] == []
        assert b.network[5] == (
            "sendMessage",
            {
                "chat_id": 42,
                "text": "New session started. Previous conversation preserved.",
            },
        )
        assert (
            b.queue.db.execute("SELECT DISTINCT session_key FROM updates").fetchall()[
                0
            ][0]
            == "owner"
        )
        b.bot.batch = [b.Update(raw(3, "/new@emuru"))]
        await b.bot.get_updates()
        await b.app.process_update(b.bot.batch[0])
        await asyncio.sleep(0)
        assert runner.resets == 1 and len(b.network) == 7
        await b.bridge.stop()

    asyncio.run(check())


def test_worker_exit_reports_safe_health_and_preserves_pending(
    boundary, monkeypatch, caplog
):
    b = boundary

    async def crash():
        raise RuntimeError("SYNTHETIC_SECRET")

    monkeypatch.setattr(b.bridge, "once", crash)

    async def check():
        b.queue.stage(7, [raw(1)])
        await b.adapter.connect()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert b.bridge.health_error == "consumer_failed" and b.bridge.intake_failed
        assert b.fatal and b.queue.status() == {"queued": 1}
        with pytest.raises(RuntimeError, match="consumer_failed"):
            await b.bridge.require_consumer()
        assert json.loads((b.queue.path.parent / "health.json").read_text()) == {
            "health": ["consumer_failed"]
        }
        await b.bridge.stop()

    asyncio.run(check())
    assert "SYNTHETIC_SECRET" not in caplog.text


@pytest.mark.parametrize("failure", ["storage", "serialization", "capacity"])
def test_poll_stages_before_return_and_durability_failure_prevents_ack(
    boundary, monkeypatch, failure
):
    b = boundary

    async def check():
        b.bot.batch = [b.Update(raw(1)), b.Update(raw(1)), b.Update(raw(2))]
        result = await b.bot.get_updates(offset=0)
        assert len(result) == 3 and b.queue.status() == {"queued": 2}
        assert b.effects == []

        def fail(*args):
            raise OSError("disk full")

        if failure == "storage":
            monkeypatch.setattr(b.queue, "stage", fail)
        elif failure == "serialization":
            monkeypatch.setattr(b.Update, "to_json", fail)
        else:
            monkeypatch.setitem(b.queue.settings, "max_pending_updates", 3)
            b.bot.batch = [b.Update(raw(3)), b.Update(raw(4))]
        with pytest.raises(RuntimeError, match="persistence failed"):
            await b.bot.get_updates(offset=3)
        assert b.bridge.intake_failed and len(b.fatal) == 1
        assert b.queue.status() == {"queued": 2}
        with pytest.raises(RuntimeError, match="intake stopped"):
            await b.bot.get_updates(offset=999)
        assert b.bot.poll_offsets == [0, 3]
        assert b.effects == []

    asyncio.run(check())


def test_actual_background_turns_are_serialized_and_never_merged(boundary):
    b = boundary

    async def check():
        b.bot.batch = [b.Update(raw(1, "wait")), b.Update(raw(2, "second"))]
        await b.bot.get_updates()
        await b.adapter.connect()
        await asyncio.wait_for(b.started.wait(), 1)
        await b.app.process_update(b.Update(raw(1, "wait")))
        await asyncio.sleep(0)
        assert b.effects == ["wait"]
        assert b.queue.status() == {"started": 1, "queued": 1}
        b.release.set()
        for _ in range(100):
            if b.queue.status() == {"completed": 2}:
                break
            await asyncio.sleep(0.001)
        assert b.effects == ["wait", "second"]
        assert b.queue.status() == {"completed": 2}
        await b.bridge.stop()
        assert not b.fatal

    asyncio.run(check())


def test_egress_owner_text_only_and_no_send_retry_after_uncertain_failure(
    boundary, caplog
):
    b = boundary

    async def check():
        with pytest.raises(RuntimeError, match="durable staging"):
            await b.bot._post("getUpdates", {"offset": 999})
        for endpoint, data in (
            ("sendMessage", {"chat_id": 42, "text": "outside turn"}),
            ("sendPhoto", {"chat_id": 42}),
            ("getFile", {"file_id": "private"}),
        ):
            with pytest.raises(RuntimeError, match="egress"):
                await b.bot._post(endpoint, data)
        with b.execution._turn_scope(1):
            with pytest.raises(RuntimeError, match="egress"):
                await b.bot._post(
                    "editMessageText", {"chat_id": 43, "text": "wrong destination"}
                )
            b.bot.fail_send = True
            with pytest.raises(RuntimeError):
                await b.bot._post("sendMessage", {"chat_id": 42, "text": "original"})
            with pytest.raises(RuntimeError, match="egress"):
                await b.bot._post(
                    "sendMessage", {"chat_id": 42, "text": "native formatting fallback"}
                )
        assert len(b.network) == 1
        b.queue.stage(7, [raw(1)])
        assert await b.bridge.once()
        assert b.queue.status() == {"failed": 1}
        assert await b.bridge.once()
        assert b.reports == [1]
        assert b.effects == ["hello"]
        assert "SYNTHETIC_TOKEN" not in caplog.text

    asyncio.run(check())


@pytest.mark.parametrize(
    "result",
    [
        {"failed": True},
        "exception",
        {"error": "SYNTHETIC_SECRET"},
        {"messages": [{"role": "tool", "content": '{"error":"SYNTHETIC_SECRET"}'}]},
    ],
)
def test_returned_provider_or_tool_failure_is_terminal(boundary, result, caplog):
    b = boundary
    b.adapter.runner.agent_error = result == "exception"
    b.adapter.runner.agent_result = result

    async def check():
        b.queue.stage(7, [raw(1)])
        assert await b.bridge.once()
        assert b.queue.status() == {"failed": 1}
        assert b.delivery_attempts == []
        assert b.network == []
        assert b.queue.db.execute("SELECT text FROM updates").fetchone()[0] is None
        assert await b.bridge.once()
        b.queue.stage(7, [raw(1)])
        assert not await b.bridge.once()
        assert b.effects == ["hello"] and b.reports == [1]

    asyncio.run(check())
    assert "SYNTHETIC_SECRET" not in caplog.text


def test_changed_native_signature_fails_closed(
    boundary, runtime, tmp_path, monkeypatch
):
    b = boundary
    monkeypatch.setitem(sys.modules, "telegram", NS(__version__="synthetic"))
    (tmp_path / "infra/hermes").mkdir(parents=True)
    (tmp_path / "infra/hermes/telegram-native-contract.json").write_text(
        json.dumps(
            {
                "telegram_version": "synthetic",
                "methods": {"Bot.get_updates": [True, "(bot, *args, **kwargs)"]},
            }
        )
    )
    classes = (
        type(b.bot),
        type(b.app),
        b.Updater,
        type(b.adapter),
        type(b.adapter.runner),
    )
    runtime.native.verify_native_contract(tmp_path, *classes)

    async def changed(bot, unexpected):
        pass

    monkeypatch.setattr(type(b.bot), "get_updates", changed)
    with pytest.raises(RuntimeError, match="seam changed"):
        runtime.native.verify_native_contract(tmp_path, *classes)


def test_unclaimed_synthetic_recovery_and_second_turn_are_blocked(boundary):
    b = boundary

    async def check():
        event = b.adapter._build_message_event(NS(text="hello"), None, 1)
        with pytest.raises(RuntimeError, match="durable claim"):
            await b.adapter.runner._handle_message(event)
        assert [
            e.origin.platform for e in b.adapter.runner._resume_pending_candidates()
        ] == ["discord"]
        with b.execution._turn_scope(1):
            event.internal = True
            with pytest.raises(RuntimeError, match="Unclaimed"):
                await b.adapter.runner._handle_message(event)
            event.internal = False
            await b.adapter.runner._handle_message_with_agent(event)
            with pytest.raises(RuntimeError, match="second agent"):
                await b.adapter.runner._handle_message_with_agent(event)
        assert b.effects == ["hello"]

        async def detached_send():
            await asyncio.sleep(0)
            await b.bot._post("sendMessage", {"chat_id": 42, "text": "late reply"})

        with b.execution._turn_scope(2):
            late = asyncio.create_task(detached_send())
        with pytest.raises(RuntimeError, match="egress"):
            await late
        assert b.network == []

    asyncio.run(check())


def test_native_receipts_and_polling_contract_are_reused(boundary):
    b = boundary

    async def check():
        b.adapter._seen_update_ids["7:1"] = 100000
        b.queue.stage(7, [raw(1)])
        assert await b.bridge.once()
        assert b.effects == [] and b.queue.status() == {"completed": 1}
        options = await b.Updater().start_polling(drop_pending_updates=True, timeout=99)
        assert options["drop_pending_updates"] is False
        assert options["timeout"] == 25 and options["allowed_updates"] == [
            "message",
            "callback_query",
        ]
        b.adapter.config.extra["max_concurrent_updates"] = 2
        with pytest.raises(RuntimeError, match="settings changed"):
            await b.adapter.connect()
        with pytest.raises(RuntimeError, match="Dropping pending"):
            await b.bot._post("deleteWebhook", {"drop_pending_updates": True})

    asyncio.run(check())


def test_cancelled_native_turn_is_ambiguous_and_cannot_restart_in_process(boundary):
    b = boundary

    async def check():
        b.queue.stage(7, [raw(1, "wait"), raw(2, "second")])
        await b.adapter.connect()
        await asyncio.wait_for(b.started.wait(), 1)
        await b.bridge.stop()
        assert b.queue.status() == {"interrupted": 1, "queued": 1}
        assert b.effects == ["wait"] and b.bridge.retired
        with pytest.raises(RuntimeError, match="restart"):
            await b.adapter.connect()

    asyncio.run(check())


def test_native_startup_gate_cannot_requeue_or_merge_durable_pending_input(boundary):
    b = boundary

    async def check():
        b.queue.stage(7, [raw(1), raw(2, "second")])
        b.adapter.runner._startup_restore_in_progress = True
        await b.adapter.connect()
        await asyncio.sleep(0)
        assert b.queue.status() == {"queued": 2} and b.effects == []
        b.adapter.runner._startup_restore_in_progress = False
        await asyncio.wait_for(b.started.wait(), 1)
        for _ in range(100):
            if b.queue.status() == {"completed": 2}:
                break
            await asyncio.sleep(0.001)
        assert b.effects == ["hello", "second"]
        assert b.queue.status() == {"completed": 2}
        await b.bridge.stop()

    asyncio.run(check())


@pytest.mark.parametrize(
    "outcome,state,error",
    [
        (TurnResult(True), "completed", None),
        (TurnResult(False, "provider_failed"), "failed", "provider_failed"),
        (TurnResult(False, "tool_failed"), "failed", "tool_failed"),
        (
            TurnResult(False, "native_cancelled", True),
            "interrupted",
            "turn_interrupted",
        ),
        (RuntimeError("SYNTHETIC_SECRET"), "failed", "turn_failed"),
        (asyncio.CancelledError(), "interrupted", "turn_interrupted"),
        (False, "failed", "turn_failed"),
    ],
)
def test_worker_outcomes_through_execution_seam(
    tmp_path, policy, caplog, outcome, state, error
):
    queue = TelegramQueue(tmp_path / "queue.sqlite3", policy, 42, clock=lambda: 100000)
    calls = []

    async def execute(payload):
        calls.append(payload["update_id"])
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    execution = DeterministicTelegram(execute)
    worker = TelegramWorker(queue, execution)

    async def check():
        worker.stage(7, [raw(1), raw(1)])
        if isinstance(outcome, asyncio.CancelledError):
            with pytest.raises(asyncio.CancelledError):
                await worker.once()
        else:
            assert await worker.once()
        row = queue.db.execute("SELECT * FROM updates").fetchone()
        assert (row["state"], row["error_code"], row["session_key"], row["text"]) == (
            state,
            error,
            "owner",
            None,
        )
        if state == "interrupted":
            with pytest.raises(RuntimeError, match="restart"):
                await worker.once()
            worker_after_restart = TelegramWorker(queue, execution)
            assert await worker_after_restart.once()
            assert not await worker_after_restart.once()
        else:
            if state == "failed":
                assert await worker.once()
            assert not await worker.once()
        assert calls == [1]
        assert execution.notices == ([] if state == "completed" else [1])

    try:
        asyncio.run(check())
        assert "SYNTHETIC_SECRET" not in caplog.text
    finally:
        queue.close()


def test_owner_deadline_stops_turn_and_preserves_pending(boundary):
    b = boundary
    b.execution.turn_timeout = 0.01

    async def check():
        b.queue.stage(7, [raw(1, "wait"), raw(2, "second")])
        await b.bridge.once()
        assert b.queue.status() == {"interrupted": 1, "queued": 1}
        assert b.bridge.retired
        b.release.set()
        await asyncio.sleep(0)
        assert not b.network

    asyncio.run(check())


def test_terminal_notices_use_durable_tool_dispatch_facts(boundary):
    b = boundary
    b.queue.stage(7, [raw(1, "hello")])
    b.queue.claim(7)
    assert b.queue.terminal_notice(7, 1) == (
        "I can’t reach a model right now, so I couldn’t carry out this request. Please try again later."
    )
    b.queue.mark_tools_started(7, 1)
    b.queue.finish(1, False)
    assert b.queue.terminal_notice(7, 1) == (
        "I couldn’t finish this request. Some actions may already have completed; please check before trying again."
    )
    assert b.queue.terminal_notice(7, 999).startswith("I couldn’t finish")


def test_expired_enrollment_reply(boundary, monkeypatch, tmp_path):
    from contextlib import nullcontext

    from emuru.projects.coder import coder_admission
    from emuru.vault import mutations

    b = boundary
    b.execution.mutation_target = (None, None)
    monkeypatch.setattr(mutations, "authenticated_request", lambda *_: "request")
    monkeypatch.setattr(mutations, "request_previews", lambda *_: [])
    goal = "Edit README in repo"
    payload = raw(1, goal)
    b.queue.stage(7, [payload])
    b.queue.claim(7)
    monkeypatch.setenv("EMURU_REPOSITORY_PROVIDER", "approved")
    monkeypatch.setattr(coder_admission.supervisor, "enabled", lambda _: True)
    monkeypatch.setattr(coder_admission.repository_intent, "intake", lambda *_: None)
    monkeypatch.setattr(coder_admission, "require_admission", lambda _: None)

    def admit(*_, **__):
        pytest.fail("A refused request must never admit a draft")

    monkeypatch.setattr(coder_admission.repository_intent, "admit", admit)
    records = [
        {
            "kind": "repository-policy",
            "repository": "repo",
            "owner": 42,
            "bot": 7,
            "expires": 1,
            "scope": {},
        }
    ]
    monkeypatch.setattr(
        coder_admission, "transaction", lambda _: nullcontext((records, None))
    )
    admission = coder_admission.RepositoryAdmission(
        tmp_path, None, goal, 42, 7, "request", 1
    )

    async def complete(_):
        assert (
            json.loads(
                admission.dispatch(
                    coder_admission.RESOLVE,
                    coder_admission.resolve_tool,
                    {"references": ["repo"], "source": "current"},
                )
            )["status"]
            == "unavailable"
        )
        await b.app.bot.send_message(chat_id=42, text="Done.")
        b.execution._current.get().completed = True

    monkeypatch.setattr(b.app, "process_update", complete)
    assert asyncio.run(
        b.execution._execute_native(payload, "owner", admission=admission)
    ).success
    messages = [
        data["text"] for endpoint, data in b.network if endpoint == "sendMessage"
    ]
    assert (
        messages and "Done." not in messages and "No draft was started." in messages[-1]
    )


@pytest.mark.parametrize("outcome", ["success", "refused", "timeout", "receipt_failed"])
def test_managed_renewal_continues_the_native_edit_turn(boundary, monkeypatch, outcome):
    from emuru.vault import mutations

    b = boundary
    goal = "Edit README in repo"
    payload = raw(1, goal)
    b.queue.stage(7, [payload])
    b.queue.claim(7)
    b.execution.mutation_target = (None, None)
    monkeypatch.setattr(mutations, "authenticated_request", lambda *_: "request")
    monkeypatch.setattr(mutations, "request_previews", lambda *_: [])
    branch = "emuru/work"
    steps = []
    baseline = "a" * 40

    async def complete(_):
        steps.append("model")
        await b.app.bot.send_message(chat_id=42, text="Done.")
        b.execution._current.get().completed = True

    def verify():
        steps.append("verified")
        if outcome == "refused":
            raise ValueError("The managed branch moved.")
        if outcome == "timeout":
            raise TimeoutError
        return baseline

    def renew(deadline, head):
        assert head == baseline
        steps.append("renewed")

    def commit(root, deadline, *, delivery):
        assert delivery == 501
        steps.append("admitted")
        return ""

    send = b.bot.send_message

    async def deliver(**kwargs):
        if outcome == "receipt_failed" and kwargs["text"] == "Starting the edit":
            raise OSError
        await send(**kwargs)
        return NS(message_id=501)

    monkeypatch.setattr(b.app, "process_update", complete)
    monkeypatch.setattr(b.bot, "send_message", deliver)
    admission = NS(
        acknowledgement=lambda: "Starting the edit",
        renewal=True,
        verify_renewal=verify,
        renew=renew,
        commit=commit,
        branch=branch,
        owner_turn=(None, None, goal, 42, 7, "request", 1),
    )
    result = asyncio.run(
        b.execution._execute_native(payload, "owner", admission=admission)
    )
    messages = [data["text"] for _, data in b.network]
    if outcome == "receipt_failed":
        assert not result.success and result.error_code == "receipt_failed"
        assert not messages
        assert steps == ["model", "verified", "renewed"]
    else:
        assert result.success
        expected = {
            "refused": "The managed branch moved. No draft was started.",
            "timeout": "Managed repository grant verification timed out. No draft was started.",
            "success": "Starting the edit",
        }
        assert messages == [expected[outcome]]
        assert steps == ["model", "verified"] + (
            ["renewed", "admitted"] if outcome == "success" else []
        )


@pytest.mark.parametrize("error", [ValueError("ruleset proof missing"), OSError()])
def test_named_branch_preflight_refusal_starts_no_draft(boundary, monkeypatch, error):
    from emuru.projects import publication_owner

    b = boundary
    branch = "emuru/qualification"
    goal = f"Edit README on branch {branch}."
    b.queue.stage(7, [raw(1, goal)])
    b.queue.claim(7)

    def refuse(home, repo, owner, bot, name):
        assert (repo, owner, bot, name) == ("repo", 42, 7, branch)
        raise error

    def commit(*_, **__):
        pytest.fail("A refused branch must never admit a draft")

    async def complete(_):
        b.execution._current.get().completed = True

    monkeypatch.setattr(publication_owner, "check_branch", refuse)
    monkeypatch.setattr(b.app, "process_update", complete)
    admission = NS(
        acknowledgement=lambda: "Starting the edit",
        renewal=None,
        owner_turn=(None, None, goal, 42, 7, 1, 1),
        selected=("repo", 1),
        branch=branch,
        commit=commit,
    )
    result = asyncio.run(
        b.execution._execute_native(raw(1, goal), "owner", admission=admission)
    )
    assert result.success
    assert [data["text"] for _, data in b.network] == [
        f"I couldn’t verify that {branch} is safe for this edit. No draft was started."
    ]


def test_tool_guard_blocks_late_calls_and_records_before_effect(boundary):
    b = boundary
    calls = []
    executor = NS(
        _dispatch_authorized_once=lambda agent, state, ref, *, execute: execute({})
    )
    b.execution.install_tool_guard(executor)
    b.queue.stage(7, [raw(1, "hello")])
    b.queue.claim(7)
    agent = NS()
    with b.execution._turn_scope(1) as turn:
        assert b.execution.inference_permitted(agent)
        executor._dispatch_authorized_once(
            agent, None, None, execute=lambda args: calls.append("write")
        )
        assert b.queue.terminal_notice(7, 1).startswith("I couldn’t finish")
        turn.voice = True
        with pytest.raises(RuntimeError, match="Voice"):
            executor._dispatch_authorized_once(
                agent,
                None,
                NS(name="mcp__vault__vault_write"),
                execute=lambda args: calls.append("write"),
            )
        turn.completed = True
    with pytest.raises(RuntimeError, match="tool execution rejected"):
        executor._dispatch_authorized_once(
            agent, None, None, execute=lambda args: calls.append("late write")
        )
    assert calls == ["write"]


@pytest.mark.parametrize("complete", [True, False])
def test_shutdown_closes_intake_drains_one_turn_and_preserves_pending(
    boundary, complete
):
    b = boundary

    async def check():
        b.execution.turn_timeout = 0.1
        b.queue.stage(7, [raw(1, "wait"), raw(2, "pending")])
        await b.adapter.connect()
        await asyncio.wait_for(b.started.wait(), 1)
        stopped_poll = asyncio.Event()

        async def stop_poll():
            assert b.bridge._stopping
            stopped_poll.set()

        b.app.updater = NS(running=True, stop=stop_poll)
        stopping = asyncio.create_task(b.execution.shutdown())
        await asyncio.wait_for(stopped_poll.wait(), 1)
        with pytest.raises(RuntimeError, match="stopping"):
            b.bridge.stage(7, [raw(3, "new")])
        with pytest.raises(RuntimeError, match="stopping"):
            await b.bot.get_updates()
        assert b.queue.status() == {"started": 1, "queued": 1}
        assert not stopping.done()
        if complete:
            b.release.set()
        await asyncio.wait_for(stopping, 1)
        await b.execution.shutdown()
        assert b.queue.status() == {
            "completed" if complete else "interrupted": 1,
            "queued": 1,
        }
        assert b.effects == ["wait"]
        assert len(b.network) == (1 if complete else 0)
        if complete:
            assert b.network[0] == (
                "sendMessage",
                {"chat_id": 42, "text": "native reply"},
            )
        else:
            b.release.set()
            await asyncio.sleep(0.01)
            assert b.network == []
        with pytest.raises(RuntimeError):
            await b.adapter.connect()

    asyncio.run(check())


@pytest.mark.parametrize("control", ["shutdown", "stop"])
def test_interruption_during_tool_preserves_uncertainty_and_blocks_late_effects(
    boundary, monkeypatch, control
):
    import contextvars
    import threading

    b = boundary
    tool_started, tool_release, tool_done = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    errors = []
    threads = []
    effects = []
    executor = NS(
        _dispatch_authorized_once=lambda agent, state, ref, *, execute: execute({})
    )
    b.execution.install_tool_guard(executor)

    interrupts = []
    monkeypatch.setitem(
        sys.modules,
        "agent.interrupt_compat",
        NS(request_hard_interrupt=lambda *args: interrupts.append(True)),
    )

    def tool(agent):
        def write(args):
            effects.append("write")
            tool_started.set()
            assert tool_release.wait(2)

        executor._dispatch_authorized_once(agent, None, None, execute=write)
        with pytest.raises(RuntimeError, match="tool execution rejected"):
            executor._dispatch_authorized_once(
                agent, None, None, execute=lambda args: effects.append("late write")
            )

    async def run_agent(*args):
        agent = NS()
        assert b.execution.inference_permitted(agent)

        def invoke():
            try:
                tool(agent)
            except BaseException as error:  # noqa: BLE001
                errors.append(error)
            finally:
                tool_done.set()

        thread = threading.Thread(
            target=contextvars.copy_context().run, args=(invoke,), daemon=True
        )
        threads.append(thread)
        thread.start()
        while not tool_done.is_set():
            await asyncio.sleep(0.001)
        return {"final_response": "must not escape"}

    b.adapter.runner._run_agent = run_agent

    async def check():
        b.execution.turn_timeout = 0.1
        b.queue.stage(7, [raw(1, "tool"), raw(2, "pending")])
        await b.adapter.connect()
        while not tool_started.is_set():
            await asyncio.sleep(0.001)
        if control == "shutdown":
            await b.execution.shutdown()
        else:
            b.bot.batch = [b.Update(raw(3, "/stop"))]
            await b.bot.get_updates()
            await b.app.process_update(b.bot.batch[0])
            done, _ = await asyncio.wait({b.bridge._task}, timeout=1)
            assert done
        expected = {"interrupted": 1, "queued": 1}
        if control == "stop":
            expected["completed"] = 1
        assert b.queue.status() == expected
        assert "Some actions may already have completed" in b.queue.terminal_notice(
            7, 1
        )
        tool_release.set()
        await asyncio.sleep(0.02)
        assert tool_done.is_set() and errors == []
        assert effects == ["write"]
        assert len(b.network) == (1 if control == "stop" else 0)
        assert interrupts == [True]
        b.queue.recover()
        assert b.queue.status() == expected

    try:
        asyncio.run(asyncio.wait_for(check(), 2))
    finally:
        tool_release.set()
        for thread in threads:
            thread.join(timeout=2)
            assert not thread.is_alive()


@pytest.mark.usefixtures("mcp_environment")
@pytest.mark.parametrize("failed_preview", [False, True])
def test_bound_stdio_proposals_preview_apply_and_repetition(
    boundary, tmp_path, monkeypatch, failed_preview
):
    from pathlib import Path

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from vault_helpers import create_vault

    from emuru.telegram.worker import TurnResult
    from emuru.vault import mutations

    b = boundary
    home = tmp_path / "profile"
    home.mkdir(mode=0o700)
    vault = create_vault(tmp_path)
    for name, value in {
        "mutation-policy.json": {
            "enabled": True,
            "roots": ["10_Projects"],
            "vault_path": str(vault),
        },
        "vault-target.json": {"mode": "real", "vault_path": str(vault)},
    }.items():
        record = home / name
        record.write_text(json.dumps(value))
        record.chmod(0o600)
    b.execution.mutation_target = (home, vault)
    model_calls = []
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "emuru.vault.server"],
        env={"EMURU_VAULT_PATH": str(vault), "EMURU_MUTATION_PROFILE_HOME": str(home)},
        cwd=str(Path(__file__).resolve().parents[2]),
    )

    async def check():
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as client,
        ):
            await client.initialize()
            tools = {tool.name for tool in (await client.list_tools()).tools}
            assert "vault_propose" in tools and "vault_apply" not in tools
            denied = await client.call_tool(
                "vault_propose",
                {
                    "path": "10_Projects/new.md",
                    "content": "claimed authority",
                    "request_id": "owner",
                },
            )
            assert denied.is_error

            async def model(payload, session):
                model_calls.append(payload["message"]["text"])
                result = await client.call_tool(
                    "vault_propose",
                    {
                        "path": "10_Projects/new.md",
                        "content": "# Project\n" + "😀" * 5000,
                        "request_id": "model-cannot-set-owner",
                    },
                )
                assert not result.is_error
                return TurnResult(True)

            monkeypatch.setattr(b.execution, "_execute_native", model)
            b.queue.stage(7, [raw(1, "create project")])
            if failed_preview:
                b.bot.fail_send = True
            await b.bridge.once()
            assert not (vault / "10_Projects/new.md").exists()
            with mutations.journal(home) as db:
                proposal = db.execute(
                    "SELECT proposal_id FROM proposal_bindings"
                ).fetchone()[0]
                complete = db.execute(
                    "SELECT complete FROM preview_deliveries"
                ).fetchone()[0]
                assert complete == int(not failed_preview)
            b.bot.fail_send = False
            if failed_preview:
                await b.bridge.once()
                b.queue.stage(7, [raw(2, f"/apply {proposal} writers-paused")])
                await b.bridge.once()
                assert not (vault / "10_Projects/new.md").exists()
            b.queue.stage(7, [raw(3, "create project")])
            await b.bridge.once()
            assert model_calls == ["create project"]
            sent = [data for endpoint, data in b.network if endpoint == "sendDocument"]
            assert sent and all(
                "Note: 10_Projects/new.md" in data["caption"] for data in sent
            )
            assert all(
                ("+" + "😀" * 5000 + "\n\\ No newline at end of file\n").encode()
                in data["document"]
                for data in sent
            )
            assert all(
                len(data["reply_markup"]["inline_keyboard"][0]) == 2 for data in sent
            )
            b.queue.stage(7, [raw(4, "/apply"), raw(5, f"/apply {proposal}")])
            await b.bridge.once()
            await b.bridge.once()
            assert not (vault / "10_Projects/new.md").exists()
            b.queue.stage(7, [raw(6, f"/apply {proposal} writers-paused")])
            b.bot.fail_send = failed_preview
            await b.bridge.once()
            b.bot.fail_send = False
            if failed_preview:
                await b.bridge.once()
                assert any(
                    "I saved the note." in data.get("text", "")
                    for endpoint, data in b.network
                    if endpoint == "sendMessage"
                )
            assert (vault / "10_Projects/new.md").exists()
            modified = (vault / "10_Projects/new.md").stat().st_mtime_ns
            b.queue.stage(7, [raw(7, f"/apply {proposal} writers-paused")])
            b.bot.fail_send = failed_preview
            await b.bridge.once()
            b.bot.fail_send = False
            if failed_preview:
                await b.bridge.once()
                assert "I saved the note." in b.network[-1][1]["text"]
            assert (vault / "10_Projects/new.md").stat().st_mtime_ns == modified
            b.queue.stage(7, [raw(8, "/new"), raw(9, "create project")])
            row = b.queue.claim(7)
            b.queue.finish(row["sequence"], True)
            await b.bridge.once()
            assert model_calls == ["create project"]
            with b.queue.transaction():
                b.queue._prune(100000 + 8 * 86400)
            b.queue.stage(7, [raw(10, "create project")])
            await b.bridge.once()
            assert model_calls == ["create project"]
            b.queue.stage(
                7,
                [
                    raw(11, "/propose-new create project"),
                    raw(11, "/propose-new create project"),
                ],
            )
            await b.bridge.once()
            assert model_calls == ["create project", "create project"]
            assert not await b.bridge.once()

            async def capture(payload, session):
                model_calls.append("capture")
                result = await client.call_tool(
                    "vault_write",
                    {"path": "00_Inbox/owned-capture.md", "content": "idea"},
                )
                assert not result.is_error
                return TurnResult(True)

            monkeypatch.setattr(b.execution, "_execute_native", capture)
            b.queue.stage(7, [raw(12, "capture idea"), raw(13, "capture idea")])
            await b.bridge.once()
            await b.bridge.once()
            assert model_calls.count("capture") == 1
            assert (vault / "00_Inbox/owned-capture.md").read_text() == "idea\n"

            import hashlib

            target = vault / "10_Projects/qa.md"
            original = "---\nstatus: active\n---\n# QA\nQA_SOURCE_500\n- [ ] Existing ^task-existing\n"
            target.write_text(original)
            replacement = "- [ ] Existing ^task-existing\n- [ ] Verify Telegram delivery ^task-telegram"
            after = original.replace("- [ ] Existing ^task-existing", replacement)
            attempts = []

            async def update(payload, session):
                attempts.append(payload["message"]["text"])
                result = await client.call_tool(
                    "vault_propose",
                    {
                        "path": "10_Projects/qa.md",
                        "expected_revision": hashlib.sha256(
                            original.encode()
                        ).hexdigest(),
                        "anchor": "- [ ] Existing ^task-existing",
                        "replacement": replacement,
                        "content": "conflicting content"
                        if len(attempts) == 1
                        else after,
                    },
                )
                assert result.is_error == (len(attempts) == 1)
                return TurnResult(True)

            monkeypatch.setattr(b.execution, "_execute_native", update)
            b.queue.stage(7, [raw(14, "update QA"), raw(15, "update QA")])
            await b.bridge.once()
            await b.bridge.once()
            assert attempts == ["update QA", "update QA"]
            assert target.read_text() == original
            assert any(
                "+- [ ] Verify Telegram delivery ^task-telegram" in data.get("text", "")
                and "+++ 10_Projects/qa.md" in data["text"]
                for endpoint, data in b.network
                if endpoint == "sendMessage"
            )
            b.queue.stage(7, [raw(16, "/reject")], receive=True)
            b.queue.stage(7, [raw(17, "update QA")])
            await b.bridge.once()
            await b.bridge.once()
            assert attempts == ["update QA", "update QA"]
            assert target.read_text() == original
            with mutations.journal(home) as db:
                assert (
                    db.execute(
                        "SELECT outcome FROM proposals WHERE target=?",
                        ("10_Projects/qa.md",),
                    ).fetchone()[0]
                    == "cancelled"
                )

    asyncio.run(asyncio.wait_for(check(), 60))


def test_model_and_previews_share_one_turn_budget(boundary, monkeypatch):
    b = boundary
    b.execution.turn_timeout = 0.1
    phases = []

    async def model_and_previews(payload, session):
        await asyncio.sleep(0.01)
        phases.append("model completed")
        await asyncio.sleep(0.15)
        phases.append("preview completed")
        return TurnResult(True)

    monkeypatch.setattr(b.execution, "_execute", model_and_previews)
    b.queue.stage(7, [raw(1)])
    asyncio.run(b.bridge.once())
    assert phases == ["model completed"]
    assert b.queue.status() == {"interrupted": 1}
    assert b.bridge.retired


@pytest.mark.parametrize("addressed", [False, True])
def test_project_command_uses_owner_turn_fences(
    boundary, tmp_path, monkeypatch, addressed
):
    from emuru.projects import board
    from emuru.vault import mutations

    b = boundary
    home, vault = tmp_path / "profile", tmp_path / "vault"
    home.mkdir(mode=0o700)
    vault.mkdir()
    b.execution.mutation_target = (home, vault)
    calls = []

    def project(home_arg, vault_arg, root, text, owner, bot):
        assert (home_arg, vault_arg, owner, bot) == (home, vault, 42, 7)
        mutations.authenticated_request(home, vault)
        assert (
            b.queue.db.execute("SELECT tools_started FROM turn_effects").fetchone()[0]
            == 1
        )
        calls.append(text)
        return "Tracking only; execution not authorized."

    monkeypatch.setattr(board, "project_command", project)
    text = "/project" + ("@emuru" if addressed else "") + " track " + "a" * 32
    b.queue.stage(7, [raw(1, text), raw(1, text), raw(2, text, owner_id=43)], "emuru")
    asyncio.run(b.bridge.once())
    assert calls == [text]
    assert b.effects == []
    assert b.queue.status() == {"completed": 1}
    assert any(
        data.get("text") == "Tracking only; execution not authorized."
        for _, data in b.network
    )


@pytest.mark.parametrize(
    "tamper,lifecycle",
    [
        (False, "normal"),
        (True, "normal"),
        (False, "rejected"),
        (False, "expired"),
        (False, "stale"),
        (False, "index_pending"),
        (False, "crash_after"),
        (False, "crash_before"),
        (False, "uncertain"),
    ],
)
def test_result_capture_owner_preview_apply_and_evidence_fence(
    boundary, tmp_path, monkeypatch, tamper, lifecycle
):
    from vault_helpers import capture_binding, create_vault

    from emuru.projects import results
    from emuru.vault import mutations as m

    b = boundary
    home = tmp_path / "profile"
    home.mkdir(mode=0o700)
    vault = create_vault(tmp_path)
    for name, value in {
        "mutation-policy.json": {
            "enabled": True,
            "roots": ["10_Projects"],
            "vault_path": str(vault),
        },
        "vault-target.json": {"mode": "real", "vault_path": str(vault)},
    }.items():
        path = home / name
        path.write_text(json.dumps(value))
        path.chmod(0o600)
    b.execution.mutation_target = (home, vault)
    target = vault / "10_Projects/capture.md"
    original = "# Project\n- [x] Existing ^task-sample-first\n\nHuman text.\n"
    target.write_text(original)
    changed = False
    binding = capture_binding(vault)

    def verified(*args, **kwargs):
        if changed:
            raise ValueError("Evidence changed")
        return (
            binding,
            "10_Projects/capture.md",
            "^task-sample-first",
            "Verified artifact-only result.",
        )

    monkeypatch.setattr(results, "verify_completion", verified)

    def operator_verified(*args):
        return verified()[0]

    monkeypatch.setattr(results, "operator_verification", operator_verified)

    async def operator(operation, identity, writers_paused=False, approval_digest=None):
        request = m.authenticated_request(home, vault)
        if operation == "cancel":
            return m.cancel_proposal(home, identity, approval_digest=approval_digest)
        return m.apply_proposal(
            home,
            vault,
            identity,
            approval_digest,
            writers_paused=writers_paused,
            owner=42,
            bot=7,
            application_request=request,
        )

    monkeypatch.setattr(b.execution, "_operator", operator)

    async def scenario():
        nonlocal changed
        command = "/project capture " + "a" * 32 + " t_123abc 2"
        b.queue.stage(7, [raw(50, command.replace("capture ", "capture-new "))])
        await b.bridge.once()
        with m._read_database(home / "emuru-mutations/mutations.sqlite") as db:
            assert (
                db.execute("SELECT count(*) FROM project_result_captures").fetchone()[0]
                == 0
            )
        b.queue.stage(7, [raw(1, command)])
        await b.bridge.once()
        assert target.read_text() == original
        with m._read_database(home / "emuru-mutations/mutations.sqlite") as db:
            rows = db.execute(
                "SELECT proposal_id FROM project_result_captures"
            ).fetchall()
        assert len(rows) == 1
        identity = rows[0][0]
        assert any(
            "Apply these exact changes?" in data.get("text", "")
            for endpoint, data in b.network
            if endpoint == "sendMessage"
        )
        if lifecycle == "expired":
            assert m.expire_proposals(home, vault, now=10**12) == [identity]
        b.queue.stage(7, [raw(2, command)])
        await b.bridge.once()
        with m._read_database(home / "emuru-mutations/mutations.sqlite") as db:
            assert (
                db.execute("SELECT proposal_id FROM project_result_captures").fetchall()
                == rows
            )
        if lifecycle in {"rejected", "expired", "stale"}:
            old_identity = identity
            if lifecycle == "rejected":
                b.queue.stage(7, [raw(20, "/reject " + identity)])
                await b.bridge.once()
            elif lifecycle == "stale":
                target.write_text(original + "Fresh human edit.\n")
                b.queue.stage(7, [raw(20, "/apply " + identity + " writers-paused")])
                await b.bridge.once()
                assert target.read_text().endswith("Fresh human edit.\n")
            b.queue.stage(7, [raw(21, command)])
            await b.bridge.once()
            with m._read_database(home / "emuru-mutations/mutations.sqlite") as db:
                assert (
                    db.execute(
                        "SELECT count(*) FROM project_result_captures"
                    ).fetchone()[0]
                    == 1
                )
            b.queue.stage(7, [raw(22, command.replace("capture ", "capture-new "))])
            await b.bridge.once()
            with m._read_database(home / "emuru-mutations/mutations.sqlite") as db:
                generations = db.execute(
                    "SELECT proposal_id,generation,state FROM project_result_captures ORDER BY generation"
                ).fetchall()
            assert len(generations) == 2, b.network[-3:]
            assert generations[0] == (old_identity, 1, "closed")
            identity = generations[1][0]
            assert generations[1][1:] == (2, "active")
            for update_id in (22, 24):
                b.queue.stage(
                    7, [raw(update_id, command.replace("capture ", "capture-new "))]
                )
                await b.bridge.once()
            with m._read_database(home / "emuru-mutations/mutations.sqlite") as db:
                assert (
                    db.execute(
                        "SELECT count(*) FROM project_result_captures"
                    ).fetchone()[0]
                    == 2
                )
            b.queue.stage(7, [raw(23, "/apply " + old_identity + " writers-paused")])
            await b.bridge.once()
            assert "Verified artifact-only" not in target.read_text()
        b.queue.stage(7, [raw(3, "/apply " + identity)])
        await b.bridge.once()
        assert target.read_text() == original + (
            "Fresh human edit.\n" if lifecycle == "stale" else ""
        )
        changed = tamper
        published = []
        real_publish = m.publish_note

        def publish(*args, **kwargs):
            if lifecycle == "crash_before":
                raise RuntimeError("Injected process stop before replacement")
            if lifecycle == "uncertain":
                target.write_text("Conflicting external bytes.\n")
                raise RuntimeError("Injected process stop with conflicting bytes")
            real_publish(*args, **kwargs)
            published.append(identity)
            if lifecycle == "crash_after":
                raise RuntimeError("Injected process stop after replacement")

        monkeypatch.setattr(m, "publish_note", publish)
        if lifecycle == "index_pending":
            from emuru.vault import indexer

            def fail_index(*args, **kwargs):
                raise OSError("Injected index failure")

            monkeypatch.setattr(indexer, "index_vault", fail_index)
        b.queue.stage(7, [raw(4, "/apply " + identity + " writers-paused")])
        await b.bridge.once()
        if lifecycle in {"index_pending", "crash_after", "crash_before", "uncertain"}:
            import subprocess

            expected_outcome = (
                "index_pending" if lifecycle == "index_pending" else "prepared"
            )
            with m._read_database(home / "emuru-mutations/mutations.sqlite") as db:
                assert m._receipt(db, identity)["outcome"] == expected_outcome
            before_recovery = target.read_bytes(), target.stat().st_mtime_ns
            completed = await asyncio.to_thread(
                subprocess.run,
                [
                    sys.executable,
                    "-c",
                    "import json,sys; from pathlib import Path; from emuru.vault.mutations import recover_proposals; print(json.dumps(recover_proposals(Path(sys.argv[1]),Path(sys.argv[2]))))",
                    str(home),
                    str(vault),
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            )
            recovered = json.loads(completed.stdout)
            assert (target.read_bytes(), target.stat().st_mtime_ns) == before_recovery
            assert recovered[0]["outcome"] == {
                "crash_before": "not_applied",
                "uncertain": "quarantined",
            }.get(lifecycle, "applied")
            assert published == (
                [identity] if lifecycle in {"index_pending", "crash_after"} else []
            )
            m.recover_proposals(home, vault)
            assert (target.read_bytes(), target.stat().st_mtime_ns) == before_recovery
            if lifecycle != "index_pending":
                assert (
                    target.read_text()
                    == {
                        "crash_before": original,
                        "uncertain": "Conflicting external bytes.\n",
                        "crash_after": "# Project\n- [x] Existing ^task-sample-first\n  - Verified artifact-only result.\n\nHuman text.\n",
                    }[lifecycle]
                )
                return
        if tamper:
            assert target.read_text() == original
        else:
            expected = "# Project\n- [x] Existing ^task-sample-first\n  - Verified artifact-only result.\n\nHuman text.\n"
            if lifecycle == "stale":
                expected += "Fresh human edit.\n"
            assert target.read_text() == expected
            timestamp = target.stat().st_mtime_ns
            changed = True
            b.queue.stage(7, [raw(5, "/apply " + identity + " writers-paused")])
            await b.bridge.once()
            assert target.stat().st_mtime_ns == timestamp
            assert target.read_text() == expected
            assert published == [identity]
            target.write_text(expected + "Later human edit.\n")
            historical = target.read_bytes(), target.stat().st_mtime_ns

            def no_status_maintenance(*args, **kwargs):
                pytest.fail(
                    "Capture status cannot expire drafts or record owner activity"
                )

            for update_id, text in [
                (40, command),
                (41, command.replace("capture ", "capture-new ")),
                (42, command.replace("capture ", "capture-status ")),
            ]:
                if update_id == 42:
                    monkeypatch.setattr(m, "expire_proposals", no_status_maintenance)
                    monkeypatch.setattr(m, "note_owner_activity", no_status_maintenance)
                    b.bot.batch = [b.Update(raw(update_id, text))]
                    await b.bot.get_updates()
                else:
                    b.queue.stage(7, [raw(update_id, text)])
                await b.bridge.once()
                assert (target.read_bytes(), target.stat().st_mtime_ns) == historical
            with m._read_database(home / "emuru-mutations/mutations.sqlite") as db:
                assert db.execute(
                    "SELECT count(*) FROM project_result_captures"
                ).fetchone()[0] == (
                    2 if lifecycle in {"rejected", "expired", "stale"} else 1
                )

    asyncio.run(scenario())


def test_continuation_binding_inspect_transport_readonly_unicode(
    boundary, tmp_path, monkeypatch
):
    from emuru.projects import board
    from emuru.vault import mutations

    b = boundary
    home, vault = tmp_path / "profile", tmp_path / "vault"
    home.mkdir(mode=0o700)
    vault.mkdir()
    b.execution.mutation_target = (home, vault)
    calls = []

    def forbidden(*args, **kwargs):
        pytest.fail("Inspection cannot maintain proposal state or invoke a model")

    def inspect(*args):
        mutations.authenticated_request(home, vault, read_only=True)
        calls.append(args[3])
        return "😀" * 4000

    monkeypatch.setattr(mutations, "expire_proposals", forbidden)
    monkeypatch.setattr(mutations, "note_owner_activity", forbidden)
    monkeypatch.setattr(board, "project_command", inspect)
    command = "/project@emuru inspect " + "a" * 32
    b.queue.stage(7, [raw(1, command)], "emuru")
    asyncio.run(b.bridge.once())
    assert calls == [command]
    assert b.effects == []
    parts = [
        data["text"]
        for endpoint, data in b.network
        if endpoint == "sendMessage" and "😀" in data.get("text", "")
    ]
    assert len(parts) > 1
    assert sum(part.count("😀") for part in parts) == 4000
    assert all(len(part.encode("utf-16-le")) // 2 <= 4096 for part in parts)


@pytest.mark.parametrize(
    "text", ["Fix the parser in my project.", "How does binary search work?"]
)
def test_owner_text_receipt_precedes_native_model_call(boundary, text):
    b = boundary

    async def check():
        b.bot.batch = [
            b.Update(raw(1, text, owner_id=43)),
            b.Update(raw(2, text)),
            b.Update(raw(2, text)),
        ]
        await b.bot.get_updates()
        assert b.effects == []
        assert b.network == [("sendMessage", {"chat_id": 42, "text": "On it, boss!"})]
        await b.bot.get_updates()
        assert len(b.network) == 1
        assert await b.bridge.once()
        assert b.effects == [text]
        assert b.adapter.runner.model_histories == [(text, "A", [])]
        assert not await b.bridge.once()

    asyncio.run(check())


@pytest.mark.parametrize(
    ("text", "acknowledgement"),
    [
        ("Create a note for Lantern.", "On it, boss! I’ll create the note Lantern."),
        (
            "Edit the note 10_Projects/Lantern.md.",
            "On it, boss! I’ll edit the note 10_Projects/Lantern.md.",
        ),
    ],
)
def test_note_acknowledgement_precedes_drafting(boundary, text, acknowledgement):
    b = boundary

    async def check():
        b.bot.batch = [b.Update(raw(2, text)), b.Update(raw(2, text))]
        await b.bot.get_updates()
        assert b.effects == []
        assert b.network == [("sendMessage", {"chat_id": 42, "text": acknowledgement})]
        assert await b.bridge.once()
        assert b.effects == [text]

    asyncio.run(check())


def test_missing_note_target_asks_before_drafting(boundary):
    b = boundary

    async def check():
        b.bot.batch = [b.Update(raw(2, "Edit the project note."))]
        await b.bot.get_updates()
        assert b.network == [
            ("sendMessage", {"chat_id": 42, "text": "Which note should I work on?"})
        ]
        assert not await b.bridge.once()
        assert not b.effects

    asyncio.run(check())


def test_receipt_failure_blocks_execution_and_reports_cause(boundary):
    b = boundary

    async def check():
        b.bot.fail_send = True
        b.bot.batch = [b.Update(raw(1, "Create a Python REST API"))]
        await b.bot.get_updates()
        assert b.queue.status() == {"failed": 1}
        b.bot.fail_send = False
        assert await b.bridge.once()
        assert b.network[-1][1]["text"] == (
            "I couldn't confirm that my acknowledgement reached you. I paused before starting."
        )
        assert not await b.bridge.once()
        assert not b.effects

    asyncio.run(check())


def test_slow_receipt_keeps_poll_and_local_stop_available(boundary, monkeypatch):
    b = boundary
    waiting, release = asyncio.Event(), asyncio.Event()
    send = b.bot.send_message

    async def slow_send(*args, **kwargs):
        if kwargs["text"] == "On it, boss!":
            waiting.set()
            await release.wait()
        return await send(*args, **kwargs)

    async def check():
        monkeypatch.setattr(b.bot, "send_message", slow_send)
        b.bot.batch = [b.Update(raw(1, "Fix the authentication bug"))]
        await asyncio.wait_for(b.bot.get_updates(), 1)
        await asyncio.wait_for(waiting.wait(), 1)
        assert not await b.bridge.once()
        b.bot.batch = [b.Update(raw(2, "/stop"))]
        await asyncio.wait_for(b.bot.get_updates(), 1)
        await b.app.process_update(b.bot.batch[0])
        assert b.queue.status() == {"queued": 1, "completed": 1}
        assert not b.effects
        b.bridge.start()
        try:
            release.set()
            await asyncio.wait_for(b.started.wait(), 1)
            assert b.adapter.runner.model_histories == [
                ("Fix the authentication bug", "A", [])
            ]
        finally:
            await b.bridge.stop(grace=1)

    asyncio.run(check())


def test_later_receipt_does_not_block_acknowledged_turn(boundary, monkeypatch):
    b = boundary
    waiting, release = asyncio.Event(), asyncio.Event()
    send = b.bot.send_message

    async def slow_send(*args, **kwargs):
        if kwargs["text"] == "On it, boss!":
            waiting.set()
            await release.wait()
        return await send(*args, **kwargs)

    async def check():
        monkeypatch.setattr(b.bot, "send_message", slow_send)
        first = "Create a note for Lantern."
        b.bot.batch = [b.Update(raw(1, first)), b.Update(raw(2, "wait"))]
        await b.bot.get_updates()
        await asyncio.wait_for(waiting.wait(), 1)
        b.bridge.start()
        try:
            await asyncio.wait_for(b.started.wait(), 1)
            assert b.effects == [first]
            b.started.clear()
            release.set()
            await asyncio.wait_for(b.started.wait(), 1)
            assert b.effects == [first, "wait"]
        finally:
            release.set()
            b.release.set()
            await b.bridge.stop(grace=1)

    asyncio.run(check())


@pytest.mark.parametrize(
    "added",
    ["small", "😀 & <x>", "```", "😀" * 3000],
    ids=["small", "unicode", "fence", "oversized"],
)
@pytest.mark.parametrize("uncertain", [False, True])
def test_repository_status_delivers_exact_patch_privately(
    boundary, tmp_path, monkeypatch, added, uncertain
):
    from emuru.projects.coder import coder_intent as repository_intent

    b = boundary
    home, vault = tmp_path / "profile", tmp_path / "vault"
    home.mkdir(mode=0o700)
    vault.mkdir()
    b.execution.mutation_target = (home, vault)
    patch = f"--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+{added}\n"
    attempt = "a" * 32
    if uncertain:
        folder = repository_intent.delivery_folder(home)
        assert repository_intent.start_notice(folder, attempt, 42, 7, 1)

    def status(home, identity, owner, bot):
        assert (identity, owner, bot) == (attempt, 42, 7)
        return {
            "attempt": attempt,
            "outcome": "completed",
            "patch": patch,
            "workspace": "/private/workspace",
            "changed": ["app.py"],
            "checks": {"unit": {"exit": 0, "command": ["python", "check"]}},
        }

    monkeypatch.setattr(repository_intent, "status", status)
    command = "/project repository-status " + attempt
    b.queue.stage(7, [raw(1, command, owner_id=99), raw(2, command)], "emuru")
    asyncio.run(b.bridge.once())
    assert b.queue.stage(7, [raw(2, command)], "emuru") == ["completed"]
    assert repository_intent.notice_state(home, attempt) == (
        "delivered" if uncertain else "pending"
    )
    messages = [data for endpoint, data in b.network if endpoint == "sendMessage"]
    documents = [data for endpoint, data in b.network if endpoint == "sendDocument"]
    assert all(data["chat_id"] == 42 for data in messages + documents)
    summary = "\n".join(data["text"] for data in messages)
    assert all(
        s in summary
        for s in ("completed", "/private/workspace", "app.py", "unit", "exit 0")
    )
    snippets = [data for data in messages if data.get("entities")]
    assert len(snippets) == 1
    snippet = snippets[0]
    entity = snippet["entities"][0]
    encoded = snippet["text"].encode("utf-16-le")
    start = 2 * entity["offset"]
    content = encoded[start : start + 2 * entity["length"]].decode("utf-16-le")
    assert entity["type"] == "pre" and entity["language"] == "diff"
    if len(added) > 100:
        assert "excerpt" in snippet["text"].lower()
        assert patch.startswith(content)
        assert [doc["document"] for doc in documents] == [patch.encode()]
    else:
        assert content.encode() == patch.encode()
        assert not documents
    assert all(len(data["text"].encode("utf-16-le")) <= 8192 for data in messages)


@pytest.mark.parametrize("size", [4096, 4097, "4080-character patch"])
def test_complete_patch_preview_uses_one_message(boundary, size):
    from emuru.telegram.patch_preview import send_patch

    b = boundary
    prompt = "Review Lantern.md? Accept or decline."
    prefix = prompt + "\n\n"
    literal = "+😀 `example`\n+"
    length = 4080 if isinstance(size, str) else size - len(prefix)
    patch = literal + "x" * (length - len(literal))
    markup = {"inline_keyboard": [[{"text": "Accept", "callback_data": "accept"}]]}

    async def check():
        with b.execution._turn_scope(1, notice=True):
            await send_patch(b.bot, 42, prompt, patch, markup)

    asyncio.run(check())
    ((endpoint, message),) = b.network
    assert message["reply_markup"] == markup
    if size == 4096:
        assert endpoint == "sendMessage"
        assert message["text"] == prefix + patch
        entity = message["entities"][0]
        assert entity["type"] == "pre"
        assert (
            message["text"]
            .encode("utf-16-le")[entity["offset"] * 2 :]
            .decode("utf-16-le")
            == patch
        )
    else:
        assert endpoint == "sendDocument"
        assert message["caption"] == prompt
        assert message["document"] == patch.encode("utf-8")


def test_repository_patch_guard_checks_effective_recipient(boundary):
    async def send():
        with (
            boundary.execution._turn_scope(1, notice=True),
            pytest.raises(RuntimeError, match="Telegram egress rejected"),
        ):
            await boundary.bot.send_message(
                chat_id=42, text="private patch", api_kwargs={"chat_id": 99}
            )

    asyncio.run(send())
    assert not boundary.network


@pytest.mark.parametrize(
    "approval", ["button", "reply", "/accept", "I approve", "decline", "expired"]
)
def test_conversational_repository_preview_requires_separate_clean_owner_approval(
    boundary, monkeypatch, approval
):
    from telegram_helpers import callback_update

    from emuru.projects import publication_service

    b = boundary
    calls = []
    monkeypatch.setenv("EMURU_REPOSITORY_CREATION", "1")

    def publisher(message, *, guard):
        guard()
        calls.append(message)
        return {
            "status": "created",
            "repository": "Galaxerr/Lantern",
            "repository_id": 1234,
        }

    monkeypatch.setattr(publication_service, "call", publisher)

    async def request(payload):
        if "message" in payload:
            payload["message"]["message_id"] += 1000
        b.bot.batch = [NS(to_json=lambda: json.dumps(payload))]
        await b.bot.get_updates()
        if b.queue.status().get("queued"):
            assert await b.bridge.once()

    async def check():
        await request(raw(1, "Create a public repository called Obsolete."))
        obsolete = b.network[-1][1]["reply_markup"]["inline_keyboard"][0][0][
            "callback_data"
        ]
        await request(raw(2, "Create a repository called Lantern."))
        preview = b.network[-1][1]
        assert "Galaxerr/Lantern" in preview["text"]
        assert "private" in preview["text"] and "README" in preview["text"]
        button = preview["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        assert calls == []

        stale = callback_update(3, "", "")
        stale["callback_query"]["data"] = obsolete
        await request(stale)
        assert calls == []

        forwarded = raw(4, "/accept")
        forwarded["message"]["forward_origin"] = {"type": "user"}
        await request(forwarded)
        await request(raw(5, "/accept", owner_id=77))
        assert calls == []

        delivery = b.bot.proposal_message_id

        def reply(uid, mid):
            payload = raw(uid, "I approve")
            payload["message"]["reply_to_message"] = {
                "message_id": mid,
                "chat": {"id": 42, "type": "private"},
                "from": {"id": 7, "is_bot": True},
                "text": preview["text"],
            }
            return payload

        if approval == "reply":
            await request(reply(6, 499))
            assert calls == []
            accepted = reply(7, delivery)
        elif approval == "button":
            accepted = callback_update(6, "", "")
            accepted["callback_query"]["data"] = button
            accepted["callback_query"]["message"]["message_id"] = delivery
        elif approval == "expired":
            b.queue.clock = lambda: 100301
            accepted = raw(6, "/accept", date=100301)
        else:
            accepted = raw(6, "No" if approval == "decline" else approval)
        await request(accepted)
        await request(accepted)
        if approval in {"decline", "expired"}:
            assert calls == []
            return
        assert len(calls) == 1
        assert calls[0] == {
            "kind": "create",
            "name": "Lantern",
            "private": True,
            "identifier": button.split(":")[-1],
        }
        assert any(
            data.get("text") == "I created Galaxerr/Lantern on GitHub, boss."
            for _, data in b.network
        )

    asyncio.run(asyncio.wait_for(check(), 5))


@pytest.mark.parametrize("recovery_entry", ["conversation", "command"])
def test_creation_recovers_approved_setup_and_conversational_revocation(
    boundary, tmp_path, monkeypatch, recovery_entry
):
    from vault_helpers import create_vault

    from emuru.projects import publication_service, supervisor

    b = boundary
    home = b.queue.path.parent.parent
    home.chmod(0o700)
    projects = home / "emuru-projects"
    projects.mkdir(mode=0o700)
    supervisor._initialize(home)
    b.execution.mutation_target = (home, create_vault(tmp_path))
    monkeypatch.setenv("EMURU_REPOSITORY_CREATION", "1")
    limits = {
        "runs": 1,
        "seconds": 45,
        "model_iterations": 2,
        "checks": 1,
        "output_bytes": 2048,
    }
    for name, value in {
        "repository-setup.json": {
            "branch": "emuru/work",
            "scope": {
                "operations": ["check", "edit"],
                "read": ["README.md", "app.py"],
                "write": [],
                "create": ["app.py"],
                "checks": ["unit"],
                "providers": ["approved"],
            },
            "per_task": limits,
            "total": limits,
            "seconds": 300,
        },
        "repository-checks.json": {
            "unit": {
                "path": "app.py",
                "function": "total",
                "cases": [{"args": [], "expected": 1}],
            },
        },
    }.items():
        path = projects / name
        path.write_text(json.dumps(value))
        path.chmod(0o600)
    calls = []
    approval = None
    selected = False

    def publish(message, *, guard=None):
        nonlocal approval
        calls.append(message["kind"])
        if message["kind"] == "create":
            guard()
            approval = message["identifier"]
        return {
            "status": "created" if selected else "selection_required",
            "repository": "Galaxerr/Lantern",
            "repository_id": 321,
            "approval": approval,
        }

    monkeypatch.setattr(publication_service, "call", publish)

    async def request(uid, text):
        payload = raw(uid, text)
        payload["message"]["message_id"] += 1000
        b.bot.batch = [b.Update(payload)]
        await b.bot.get_updates()
        await b.bridge.once()
        assert (
            b.queue.db.execute(
                "SELECT state FROM updates WHERE update_id=?", (uid,)
            ).fetchone()[0]
            == "completed"
        )
        return b.network[-1][1]["text"]

    async def check():
        nonlocal selected
        preview = await request(1, "Create a repository called Lantern.")
        assert all(
            word in preview
            for word in ("emuru/work", "app.py", "300", "separate approval")
        )
        recovery = await request(2, "I approve")
        assert recovery == (
            "I created Galaxerr/Lantern, boss, but I couldn’t finish setting it up for edits. "
            "Say ‘finish setting up Lantern’ to try again."
        )
        assert calls == ["create", "creation-status", "creation-status"]
        selected = True
        retry = "finish setting up Lantern"
        if recovery_entry == "command":
            retry = "/project repository-enroll " + json.dumps(
                dict.fromkeys(
                    ("repository", "binding", "scope", "per_task", "total", "expires")
                )
                | {"repository": "Lantern"}
            )
        assert await request(3, retry) == (
            "Galaxerr/Lantern is ready for reviewed edits on emuru/work, boss."
        )
        assert (projects / "managed-repositories/321/README.md").is_file()
        assert (
            await request(4, "revoke edits for Lantern")
            == "I revoked edit authority for Lantern."
        )
        assert "revoked" in await request(5, retry)
        assert calls.count("create") == 1

    asyncio.run(check())


@pytest.mark.parametrize("note", ["project", "decline", "ordinary", "edit", "failed"])
def test_repository_offer_follows_only_a_saved_new_project_note(
    boundary, tmp_path, monkeypatch, note
):
    from vault_helpers import create_vault

    from emuru.vault import mutations

    b = boundary
    home = tmp_path / "profile"
    home.mkdir(mode=0o700)
    vault = create_vault(tmp_path)
    for name, value in {
        "mutation-policy.json": {
            "enabled": True,
            "roots": ["10_Projects"],
            "vault_path": str(vault),
        },
        "vault-target.json": {"mode": "real", "vault_path": str(vault)},
    }.items():
        record = home / name
        record.write_text(json.dumps(value))
        record.chmod(0o600)
    b.execution.mutation_target = (home, vault)
    monkeypatch.setenv("EMURU_REPOSITORY_CREATION", "1")
    path = "10_Projects/Lantern.md"
    if note == "edit":
        (vault / path).write_text("# Existing Lantern\n")
    preview = None

    async def model(payload, session):
        nonlocal preview
        preview = mutations.propose_note(
            home,
            vault,
            path,
            content="# Lantern\nPrivate note contents.\n",
            expected_revision=mutations._hash((vault / path).read_bytes())
            if note == "edit"
            else None,
            anchor="# Existing Lantern\n" if note == "edit" else None,
            replacement="# Lantern\nPrivate note contents.\n"
            if note == "edit"
            else None,
            authenticated_id=mutations.authenticated_request(home, vault),
        )
        return TurnResult(True)

    async def operator(operation, identity, writers_paused, approval_digest):
        if note == "failed":
            raise ValueError("Fixture save refused.")
        return mutations.apply_proposal(
            home,
            vault,
            identity,
            approval_digest,
            writers_paused=writers_paused,
            owner=42,
            bot=7,
            application_request=mutations.authenticated_request(home, vault),
        )

    monkeypatch.setattr(b.execution, "_execute_native", model)
    monkeypatch.setattr(b.execution, "_operator", operator)

    async def request(uid, text):
        payload = raw(uid, text)
        payload["message"]["message_id"] += 1000
        b.bot.batch = [b.Update(payload)]
        await b.bot.get_updates()
        assert await b.bridge.once()

    def offers():
        return [
            data["text"]
            for endpoint, data in b.network
            if endpoint == "sendMessage"
            and "prepare a GitHub repository" in data["text"]
        ]

    async def check():
        await request(
            1,
            "Create a note for Lantern."
            if note == "ordinary"
            else "Create a project note for Lantern.",
        )
        assert not offers()
        apply = f"/apply {preview['proposal_id']} writers-paused"
        await request(2, apply)
        if note == "failed":
            assert not (vault / path).exists()
        else:
            assert "Private note contents." in (vault / path).read_text()
        if note not in {"project", "decline"}:
            assert not offers()
            return
        assert len(offers()) == 1 and "Private note contents." not in offers()[0]
        await request(3, apply)
        assert len(offers()) == 1
        if note == "decline":
            await request(4, "/reject")
            assert b.network[-1][1]["text"] == "Repository action declined."
            assert (vault / path).exists()
            return
        await request(4, "/accept")
        assert "Create Galaxerr/lantern on GitHub?" in b.network[-1][1]["text"]
        await request(5, "No")
        assert (vault / path).exists()

    asyncio.run(asyncio.wait_for(check(), 10))


@pytest.mark.parametrize(
    "acceptance",
    [
        "button",
        "/accept",
        "I approve",
        "mixed button",
        "mixed reply",
        "conditional",
        "uncertain",
    ],
)
def test_reviewed_working_branch_preview_and_exact_owner_approval(
    boundary, tmp_path, monkeypatch, acceptance
):
    from telegram_helpers import callback_update
    from vault_helpers import create_vault

    from emuru.projects import publication_owner
    from emuru.projects.coder import coder_intent as repository_intent
    from emuru.projects.repository_publication import requested_branch
    from emuru.vault import mutations

    b = boundary
    home = tmp_path / "profile"
    home.mkdir(mode=0o700)
    vault = create_vault(tmp_path)
    b.execution.mutation_target = (home, vault)
    monkeypatch.setenv("EMURU_PUBLICATION_REPOSITORY", "lantern")
    policy = home / "mutation-policy.json"
    policy.write_text('{"enabled":false,"roots":["10_Projects"]}')
    policy.chmod(0o600)
    attempt, revised_attempt, evidence, commit = "a" * 32, "b" * 32, "b" * 64, "c" * 40
    first, final = "d" * 64, "e" * 64
    revised = "f" * 64
    goal = "Improve the help text in Lantern on working branch docs/first."
    branch = requested_branch(goal)
    assert branch == "docs/first"
    report = {
        "attempt": attempt,
        "outcome": "completed",
        "request": 1,
        "patch": "--- a/README.md\n+++ b/README.md\n-old\n+new\n",
        "publication_branch": branch,
    }

    def status(home_arg, attempt_arg, owner, bot):
        assert (home_arg, attempt_arg, owner, bot) == (home, attempt, 42, 7)
        return report

    def prepare(home_arg, attempt_arg, branch_arg, owner, bot, request):
        assert (home_arg, owner, bot) == (home, 42, 7)
        assert attempt_arg == report["attempt"]
        assert branch_arg in {"docs/first", "docs/revised"}
        identifier = first if branch_arg == "docs/first" else final
        return {
            "attempt": attempt_arg,
            "status": "preview",
            "repository": "Galaxerr/lantern",
            "repository_id": 1234,
            "expected": "f" * 40,
            "commit": commit,
            "branch": branch_arg,
            "files": ["README.md"],
            "evidence": evidence,
            "operation": "push",
            "id": revised if attempt_arg == revised_attempt else identifier,
            "actor": "fixture",
            "receipt": None,
            "patch": report["patch"],
        }

    approvals = []

    def approve(home_arg, identifier, owner, bot, request, guard):
        guard()
        assert identifier == (revised if acceptance == "conditional" else final)
        approvals.append(request)
        if acceptance == "uncertain":
            return prepare(home_arg, attempt, "docs/revised", owner, bot, request) | {
                "status": "uncertain",
            }
        return prepare(
            home_arg, report["attempt"], "docs/revised", owner, bot, request
        ) | {
            "status": "published",
            "receipt": {"commit": commit},
        }

    monkeypatch.setattr(repository_intent, "status", status)
    monkeypatch.setattr(publication_owner, "prepare_push", prepare)
    monkeypatch.setattr(publication_owner, "approve_push", approve)

    async def request(payload):
        if "message" in payload:
            payload["message"]["message_id"] = 1000 + payload["update_id"]
        b.bot.batch = [NS(to_json=lambda: json.dumps(payload))]
        await b.bot.get_updates()
        if b.queue.status().get("queued"):
            assert await b.bridge.once()

    async def check():
        await request(raw(2, f"/project repository-status {attempt}"))
        assert any(
            "Verified unified diff" in data.get("text", "") for _, data in b.network
        )
        assert not any(data.get("reply_markup") for _, data in b.network)
        with b.execution._turn_scope(2, notice=True):
            await b.execution._present_repository_report(
                b.bot, report, offer_publication=True
            )
        initial = b.network[-1][1]
        assert "docs/first" in initial["text"]
        stale = callback_update(4, "", "")
        stale["callback_query"]["data"] = initial["reply_markup"]["inline_keyboard"][0][
            0
        ]["callback_data"]

        await request(raw(3, "Publish it to branch docs/revised."))
        preview = b.network[-1][1]
        assert all(
            value in preview["text"]
            for value in (
                "Galaxerr/lantern",
                "docs/revised",
                "README.md",
            )
        )
        await request(stale)
        assert approvals == []

        if acceptance == "conditional":
            condition = "Yes, but keep the original heading."
            plan = {"repository": "lantern", "scope": {"write": ["README.md"]}}
            prepared = []

            def replan(home_arg, attempt_arg, owner, bot):
                assert (home_arg, attempt_arg, owner, bot) == (home, attempt, 42, 7)
                return plan, 8, "fixture-session", goal

            def verify_intake(home_arg, vault_arg, text, owner, bot, request, update):
                assert (home_arg, vault_arg, text, owner, bot, update) == (
                    home,
                    vault,
                    condition,
                    42,
                    7,
                    5,
                )
                return {"goal": text}

            def admit(home_arg, vault_arg, root, intent, scope, **binding):
                prepared.append((intent, scope, binding))

            monkeypatch.setattr(publication_owner, "revision_plan", replan)
            monkeypatch.setattr(publication_owner, "check_branch", lambda *_: None)
            monkeypatch.setattr(repository_intent, "intake", verify_intake)
            monkeypatch.setattr(repository_intent, "admit", admit)
            await request(raw(5, condition))
            await request(raw(5, condition))
            [(intent, scope, binding)] = prepared
            assert intent == {"goal": condition} and scope == plan
            assert binding["context"] == goal and binding["branch"] == "docs/revised"
            assert binding["delivery"] == 499
            await request(raw(6, f"/project publish-approve {final} ci-disabled"))
            assert b.network[-1][1]["text"] == "This proposal needs a fresh preview."
            assert not approvals
            revised_patch = "--- a/README.md\n+++ b/README.md\n-old body\n+new body\n"
            report.update(
                attempt=revised_attempt,
                request=5,
                patch=revised_patch,
                publication_branch="docs/revised",
            )
            with b.execution._turn_scope(5, notice=True):
                await b.execution._present_repository_report(
                    b.bot, report, offer_publication=True
                )
            preview = b.network[-1][1]
            assert revised_patch in preview["text"]

        code_delivery = b.bot.proposal_message_id
        approval_update = 7 if acceptance == "conditional" else 5
        if acceptance.startswith("mixed "):
            identity, _ = mutations.begin_request(home, vault, 42, 7, 4, "write note")
            note = mutations.propose_note(
                home,
                vault,
                "10_Projects/release.md",
                content="# Release",
                authenticated_id=identity,
            )
            with b.execution._turn_scope(4, notice=True):
                await b.execution._present_previews([note])
            await request(raw(5, "I approve"))
            question = b.network[-1][1]["text"]
            assert "10_Projects/release.md" in question and "docs/revised" in question
            await request(raw(6, "No"))
            assert b.network[-1][1]["text"] == question
            assert not approvals
            assert not (vault / note["path"]).exists()
            approval_update = 7
        if acceptance.endswith("button") or acceptance == "conditional":
            accepted = callback_update(approval_update, "", "")
            accepted["callback_query"]["message"]["message_id"] = code_delivery
            accepted["callback_query"]["data"] = preview["reply_markup"][
                "inline_keyboard"
            ][0][0]["callback_data"]
        elif acceptance == "mixed reply":
            accepted = raw(approval_update, "I approve")
            accepted["message"]["reply_to_message"] = {
                "message_id": code_delivery,
                "chat": {"id": 42, "type": "private"},
                "from": {"id": 7, "is_bot": True},
                "text": preview["text"],
            }
        else:
            accepted = raw(
                approval_update,
                "I approve" if acceptance == "uncertain" else acceptance,
            )
        await request(accepted)
        await request(accepted)
        assert approvals == [f"telegram-approval:7:{approval_update}"]
        success = (
            "I applied the accepted diff to the repository, boss! You can check out the changes here: "
            f"https://github.com/Galaxerr/lantern/commit/{commit}"
        )
        if acceptance == "uncertain":
            assert success not in [data.get("text") for _, data in b.network]
            monkeypatch.setattr(
                publication_owner, "confirmed_request", lambda *_: "fixture"
            )
            statuses = []

            def reconcile(message):
                assert message["kind"] == "status"
                statuses.append(message["identifier"])
                return prepare(home, attempt, "docs/revised", 42, 7, "fixture") | {
                    "status": "published",
                    "receipt": {"commit": commit},
                }

            monkeypatch.setattr(publication_owner, "call", reconcile)
            await request(raw(7, f"/project publish-status {final}"))
            await request(raw(8, f"/project publish-status {final}"))
            assert statuses == [final, final]
            assert approvals == ["telegram-approval:7:5"]
        assert [data.get("text") for _, data in b.network].count(success) == 1

    asyncio.run(asyncio.wait_for(check(), 10))


def voice(uid=1):
    payload = raw(uid)
    del payload["message"]["text"]
    payload["message"]["voice"] = {"file_id": "clip"}
    return payload


@pytest.mark.parametrize(
    "speech",
    ["hello", None, " ", "x" * 8001, "/stop", "I accept"],
    ids=["read", "failure", "silent", "long", "control", "approval"],
)
def test_voice_worker(boundary, speech):
    b = boundary

    async def transcribe(file_id):
        await b.bot._post("getFile", {"file_id": file_id})
        return speech

    b.execution._transcribe = transcribe

    async def check():
        payload = voice()
        for key in (
            "audio",
            "document",
            "text",
            "forward_origin",
            "caption",
            "reply_to_message",
        ):
            assert b.queue.stage(
                7, [{**payload, "message": {**payload["message"], key: "extra"}}]
            ) == [None]
        b.bot.batch = [NS(to_json=lambda: json.dumps(payload))] * 2
        await b.bot.get_updates()
        assert not b.network
        b.queue.recover(receive=True)
        assert await b.bridge.once()
        assert b.queue.status() == {"completed": 1}
        assert b.effects == (["hello"] if speech == "hello" else [])
        assert [d for e, d in b.network if e == "getFile"] == [{"file_id": "clip"}]
        if not b.effects:
            assert "type" in b.network[-1][1]["text"]
        await b.bot.get_updates()
        assert not await b.bridge.once()
        with pytest.raises(RuntimeError):
            await b.bot._post("getFile", {"file_id": "clip"})

    asyncio.run(check())
