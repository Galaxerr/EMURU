"""Run with the pinned Hermes interpreter against a synthetic Telegram transport."""

import asyncio
import json
import os
import signal
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from telegram import Bot, Update
from telegram.ext import Updater
from telegram.request import BaseRequest

BOT = {"id": 7, "is_bot": True, "first_name": "Fixture", "username": "fixture_bot"}
UPDATE = {
    "update_id": 17,
    "message": {
        "message_id": 23,
        "date": 1700000000,
        "chat": {"id": 42, "type": "private"},
        "from": {"id": 42, "is_bot": False, "first_name": "Owner"},
        "text": "Fix the parser",
    },
}


class TelegramTransport(BaseRequest):
    read_timeout = None

    def __init__(self, record=None, crash=None):
        self.offsets = []
        self.confirmed = asyncio.Event()
        self.record = record
        self.crash = crash

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **kwargs):
        command = url.rsplit("/", 1)[-1]
        if command == "getMe":
            result = BOT
        elif command == "deleteWebhook":
            assert request_data.parameters.get("drop_pending_updates") is False
            result = True
        elif command == "sendMessage":
            assert request_data.parameters["chat_id"] == 42
            assert request_data.parameters["text"] == "Request 17 received."
            self.record("sent")
            result = {**UPDATE["message"], "from": BOT}
        else:
            assert command == "getUpdates"
            offset = request_data.parameters.get("offset", 0)
            self.offsets.append(offset)
            if offset > UPDATE["update_id"]:
                self.confirmed.set()
                if self.record:
                    self.record("confirmed")
                if self.crash:
                    self.crash("offset_confirmed")
            if self.confirmed.is_set():
                await asyncio.sleep(0.02)
                result = []
            else:
                if self.record:
                    self.record("fetched")
                result = [UPDATE, UPDATE] if self.record else [UPDATE]
        return 200, json.dumps({"ok": True, "result": result}).encode()


async def qualify():
    from gateway.config import PlatformConfig
    from gateway.platforms.base import MessageType
    from gateway.run_inbound import GatewayInboundMixin
    from hermes_cli.plugins import discover_plugins
    from plugins.platforms.telegram.adapter import TelegramAdapter

    discover_plugins()
    transport = TelegramTransport()
    bot = Bot("7:synthetic", request=transport, get_updates_request=transport)
    queued = asyncio.Queue()
    updater = Updater(bot, queued)
    runner = GatewayInboundMixin()
    runner.observed = []
    async with updater:
        await updater.start_polling(poll_interval=0.05, drop_pending_updates=False)
        try:
            # PTB can poll again while the Application consumer is stopped.
            await asyncio.wait_for(transport.confirmed.wait(), 5)
            assert transport.offsets[:2] == [0, 18]
            assert runner.observed == [] and queued.qsize() == 1
            update = queued.get_nowait()
        finally:
            await updater.stop()

    # A restart has an empty local queue. Telegram has already discarded the update.
    async with Bot(
        "7:synthetic", request=transport, get_updates_request=transport
    ) as restarted:
        assert await restarted.get_updates(offset=0) == ()

    adapter = TelegramAdapter(PlatformConfig())
    event = adapter._build_message_event(
        update.message, MessageType.TEXT, update.update_id
    )
    assert await runner._hm_pre_gateway_dispatch_hook(event, event.source) is None
    assert runner.observed == [(42, 42, 7, 17, "Fix the parser")]
    print(
        json.dumps(
            {
                "telegram_offsets_through_confirmation": transport.offsets[:2],
                "hook_calls_at_confirmation": 0,
                "redelivered_on_restart": False,
                "registered_hook_identity": runner.observed[0][:4],
            }
        )
    )


async def guarded_process(root, directory, phase, *, restart):
    from gateway.platforms.event import MessageType
    from gateway.run import GatewayRunner
    from plugins.platforms.telegram import update_admission
    from plugins.platforms.telegram.adapter import TelegramAdapter

    from emuru.telegram.native import NativeTelegram, verify_native_contract
    from emuru.telegram.queue import TelegramQueue, load_telegram_settings
    from emuru.telegram.worker import TurnResult

    def crash(at):
        if not restart and phase == at:
            os.kill(os.getpid(), signal.SIGKILL)

    events = directory / "telegram-events"

    def record(event):
        with events.open("a") as output:
            output.write(event + "\n")

    def observed():
        return events.read_text().splitlines() if events.exists() else []

    settings = load_telegram_settings(root / "infra/hermes/telegram-settings.json")
    queue = TelegramQueue(
        directory / "queue.sqlite3", settings, 42, clock=lambda: 1700000000
    )
    if restart:
        before_recovery = {
            "before_commit": None,
            "after_commit": ("queued", "receipt_pending", 0),
            "offset_confirmed": ("queued", "receipt_pending", 0),
            "receipt_uncertain": ("queued", "receipt_sending", 0),
            "receipt_confirmed": ("queued", "receipt_delivered", 0),
            "after_claim": ("started", None, 1),
        }
        rows = queue.db.execute(
            "SELECT state,error_code,confirmed FROM updates "
            "JOIN repository_origins USING (sequence)"
        ).fetchall()
        expected = before_recovery[phase]
        assert [tuple(row) for row in rows] == ([expected] if expected else [])
        assert queue.db.execute("SELECT count(*) FROM updates").fetchone()[0] == len(
            rows
        )
    queue.recover(receive=True)
    application = update_admission.TelegramApplication
    verify_native_contract(
        root, Bot, application, Updater, TelegramAdapter, GatewayRunner
    )
    execution = NativeTelegram(
        queue,
        root,
        Bot=Bot,
        Application=application,
        Updater=Updater,
        Adapter=TelegramAdapter,
        Runner=GatewayRunner,
        Update=Update,
        MessageType=MessageType,
        receipts=update_admission,
    )
    transport = TelegramTransport(record, crash)
    prior = observed()
    if "confirmed" in prior:
        transport.confirmed.set()
    transaction = queue.transaction
    stage = queue.stage
    finish_receipt = queue.finish_receipt
    deliver_receipts = execution._deliver_receipts
    poll_staged = asyncio.Event()

    @contextmanager
    def crash_in_transaction():
        with transaction():
            yield
            crash("before_commit")

    def stage_and_crash(*args, **kwargs):
        if phase == "before_commit" and not restart:
            queue.transaction = crash_in_transaction
        result = stage(*args, **kwargs)
        if not restart and not poll_staged.is_set():
            assert queue.claim(7) is None
        crash("after_commit")
        poll_staged.set()
        return result

    def finish_and_crash(sequence, *, delivered):
        assert delivered
        crash("receipt_uncertain")
        finish_receipt(sequence, delivered=delivered)
        crash("receipt_confirmed")

    async def deliver_after_offset(bot):
        # Force a deterministic gap between the durable poll stage and receipt delivery.
        await transport.confirmed.wait()
        await deliver_receipts(bot)

    queue.stage = stage_and_crash
    queue.finish_receipt = finish_and_crash
    execution._deliver_receipts = deliver_after_offset
    bot = Bot("7:synthetic", request=transport, get_updates_request=transport)
    updater = Updater(bot, asyncio.Queue())
    async with updater:
        await updater.start_polling()
        await asyncio.wait_for(poll_staged.wait(), 5)
        await asyncio.wait_for(transport.confirmed.wait(), 5)
        await updater.stop()
        await asyncio.wait_for(execution._receipt_task, 5)

        # Drive the actual worker. Its downstream seam checks the claim before
        # any inference or repository access would be allowed.
        async def execute(payload, session_key):
            row = queue.db.execute("SELECT * FROM updates").fetchone()
            assert payload["update_id"] == 17
            assert (
                row["bot_id"],
                row["user_id"],
                row["chat_id"],
                row["update_id"],
            ) == (7, 42, 42, 17)
            assert row["text"] == UPDATE["message"]["text"]
            assert row["session_key"] == session_key == "native:owner"
            assert queue.repository_receipt(7, 17)
            record("claimed")
            crash("after_claim")
            return TurnResult(True)

        async def notice(uid):
            assert uid == 17
            record("notice")

        execution._app = SimpleNamespace(bot=bot)
        execution.wait_ready = lambda: asyncio.sleep(0)
        execution.route = lambda payload: "native:owner"
        execution.execute = execute
        execution.notice = notice
        assert await execution.worker.once()
        assert not await execution.worker.once()
    uncertain = phase == "receipt_uncertain"
    interrupted = restart and phase == "after_claim"
    if uncertain or interrupted:
        assert not queue.repository_receipt(7, 17)
        assert queue.status() == ({"failed": 1} if uncertain else {"interrupted": 1})
    else:
        assert queue.status() == {"completed": 1}
    assert queue.stage(7, [UPDATE], receive=True) == list(queue.status())
    assert queue.claim(7) is None
    trace = observed()
    assert trace.count("fetched") == (
        2 if phase in {"before_commit", "after_commit"} else 1
    )
    assert trace.count("sent") == 1
    assert trace.count("claimed") == (0 if uncertain else 1)
    assert trace.count("notice") == int(uncertain or interrupted)
    if not uncertain:
        assert trace.index("sent") < trace.index("claimed")
    queue.close()
    return trace


def qualify_guard(root):
    from emuru.hermes.profile import installed_runtime

    assert installed_runtime(root) == Path.cwd()
    phases = (
        "before_commit",
        "after_commit",
        "offset_confirmed",
        "receipt_uncertain",
        "receipt_confirmed",
        "after_claim",
    )
    report = {}
    for phase in phases:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            os.environ["HERMES_HOME"] = directory
            for restart in (False, True):
                pid = os.fork()
                if pid == 0:
                    trace = asyncio.run(
                        guarded_process(root, home, phase, restart=restart)
                    )
                    (home / "trace.json").write_text(json.dumps(trace))
                    os._exit(0)
                _, status = os.waitpid(pid, 0)
                assert os.waitstatus_to_exitcode(status) == (
                    0 if restart else -signal.SIGKILL
                ), phase
            report[phase] = json.loads((home / "trace.json").read_text())
    print(json.dumps(report))


if __name__ == "__main__":
    if len(sys.argv) == 2:
        root = Path(sys.argv[1]).resolve()
        sys.path.insert(0, str(root / "src"))
        qualify_guard(root)
        sys.exit(0)
    with tempfile.TemporaryDirectory() as directory:
        os.environ["HERMES_HOME"] = directory
        home = Path(directory)
        (home / "config.yaml").write_text("plugins:\n  enabled: [intake-probe]\n")
        plugin = home / "plugins/intake-probe"
        plugin.mkdir(parents=True)
        (plugin / "plugin.yaml").write_text("name: intake-probe\nversion: 0.1.0\n")
        (plugin / "__init__.py").write_text(
            """def register(ctx):
    def inspect_original(event, gateway, session_store):
        raw = event.raw_message
        gateway.observed.append((
            raw.from_user.id, raw.chat.id, raw.get_bot().id,
            event.platform_update_id, raw.text,
        ))
        return {"action": "skip", "reason": "disposable fixture"}
    ctx.register_hook("pre_gateway_dispatch", inspect_original)
"""
        )
        asyncio.run(qualify())
