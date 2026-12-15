"""Shared test imports; Telegram checks also run independently of the root suite."""

import asyncio
import importlib.util
import json
from contextlib import suppress
from enum import Enum
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from project_fixtures import controls, enrollment, scout_enrollment  # noqa: F401

from emuru.telegram.queue import TelegramQueue

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def policy():
    return json.loads((ROOT / "infra/hermes/telegram-settings.json").read_text())


@pytest.fixture
def runtime():
    spec = importlib.util.spec_from_file_location(
        "telegram_runtime", ROOT / "infra/hermes/telegram-runtime.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def boundary(tmp_path, policy, runtime, monkeypatch):
    effects, network, reports, fatal = [], [], [], []
    delivery_attempts = []
    release, started = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(runtime.os, "kill", lambda *args: fatal.append(args))
    queue = TelegramQueue(
        tmp_path / "boundary-profile" / "emuru-telegram" / "queue.sqlite3",
        policy,
        42,
        clock=lambda: 100000,
    )

    class Kind(Enum):
        TEXT = "text"
        COMMAND = "command"

    class Update:
        def __init__(self, payload):
            self.payload = payload
            self.update_id = payload["update_id"]
            self.message = NS(text=payload["message"].get("text"))

        def to_json(self):
            return json.dumps(self.payload)

        @classmethod
        def de_json(cls, payload, bot):
            return cls(payload)

    class Bot:
        id = 7
        username = "emuru"
        batch = ()
        fail_send = False
        action_error = None

        def __init__(self):
            self.poll_offsets = []
            self.proposal_message_id = 499

        def proposal_receipt(self, markup, result):
            buttons = (markup or {}).get("inline_keyboard", [])
            if buttons and buttons[0][0]["callback_data"].startswith("emuru:repo:"):
                self.proposal_message_id += 1
                return NS(message_id=self.proposal_message_id)
            return result

        async def get_updates(self, *args, **kwargs):
            self.poll_offsets.append(kwargs.get("offset"))
            return self.batch

        async def _post(self, endpoint, data=None, **kwargs):
            network.append((endpoint, data))
            if (
                endpoint in {"sendChatAction", "setMessageReaction"}
                and self.action_error
            ):
                raise self.action_error
            if self.fail_send and endpoint in {"sendMessage", "sendDocument"}:
                raise RuntimeError("SYNTHETIC_TOKEN must not be logged")
            return True

        async def send_message(self, chat_id, text, **kwargs):
            if text.startswith(("I can’t reach", "I couldn’t finish")):
                reports.append(1)
            api_kwargs = kwargs.pop("api_kwargs", None)
            result = await self._post(
                "sendMessage",
                {"chat_id": chat_id, "text": text, **kwargs},
                api_kwargs=api_kwargs,
            )
            if text.startswith("On it, boss! I’ll revise the change"):
                return NS(message_id=499)
            return self.proposal_receipt(kwargs.get("reply_markup"), result)

        async def send_document(self, chat_id, document, **kwargs):
            result = await self._post(
                "sendDocument",
                {"chat_id": chat_id, "document": document.getvalue(), **kwargs},
            )
            return self.proposal_receipt(kwargs.get("reply_markup"), result)

    class Updater:
        async def start_polling(self, **kwargs):
            return kwargs

    class Runner:
        def __init__(self):
            self.session_store = NS(_entries={"owner": NS(session_id="A")})
            self.histories = {"A": []}
            self.cached_agent = object()
            self.cached_history = []
            self.model_histories = []
            self.resets = 0

        def _session_key_for_source(self, source):
            return "owner"

        async def _handle_reset_command(self, event):
            if getattr(self, "reset_typing", False):
                with suppress(RuntimeError, asyncio.CancelledError):
                    await bot._post(
                        "sendChatAction", {"chat_id": 42, "action": "typing"}
                    )
            if getattr(self, "reset_error_before", False):
                raise RuntimeError("SYNTHETIC_SECRET")
            self.resets += 1
            self.session_store._entries["owner"] = NS(session_id=f"B{self.resets}")
            self.histories[f"B{self.resets}"] = []
            self.cached_agent = self.cached_history = None
            if getattr(self, "reset_error_after", False):
                raise RuntimeError("SYNTHETIC_SECRET")
            return "native reset notice"

        async def _hm_cmd_new(self, event, source, _quick_key):
            raise AssertionError("Native callback confirmation must be bypassed")

        async def _hmwa_first_contact_notes(self, source, history, turn_sidecar_notes):
            if not history:
                network.append(("onboarding", {"text": "Set a home channel"}))
                turn_sidecar_notes.append("Profile onboarding")

        def _create_adapter(self, platform, config):
            return self.adapter_factory()

        async def _handle_message(self, event):
            if event.text.split(maxsplit=1)[0].lower() in {"/new", "/new@emuru"}:
                handled, result = await self._hm_cmd_new(event, event.source, "owner")
                assert handled
                return result
            if event.text.startswith("/"):
                effects.append(event.text)
                return "native command"
            return await self._handle_message_with_agent(event)

        async def _handle_message_with_agent(self, event):
            effects.append(event.text)
            started.set()
            if event.text == "wait":
                await release.wait()
            try:
                result = await self._run_agent(event)
            except RuntimeError as error:
                return await self._hmwa_agent_error_reply(error)
            return result.get("final_response", "native reply")

        async def _run_agent(self, *args, **kwargs):
            if getattr(self, "agent_error", False):
                raise RuntimeError("SYNTHETIC_SECRET")
            sid = self.session_store._entries["owner"].session_id
            notes = []
            await self._hmwa_first_contact_notes(
                args[0].source, self.histories[sid], notes
            )
            self.model_histories.append((args[0].text, sid, list(self.histories[sid])))
            return getattr(self, "agent_result", {"final_response": "native reply"})

        async def _hmwa_agent_error_reply(self, error, *args, **kwargs):
            return "native error"

        def _resume_pending_candidates(self, *args, **kwargs):
            return [
                NS(origin=NS(platform="telegram")),
                NS(origin=NS(platform="discord")),
            ]

    class Application:
        async def process_update(self, update):
            self.adapter._updates_dispatched_total += 1
            key = f"{self.bot.id}:{update.update_id}"
            if key in self.adapter._seen_update_ids:
                return
            event = self.adapter._build_message_event(
                update.message, Kind.TEXT, update.update_id
            )
            await self.adapter.handle_message(event)
            self.adapter._seen_update_ids[key] = 100000

    class Adapter:
        def __init__(self):
            self.config = NS(
                extra={"drop_pending_on_cold_boot": False, "max_concurrent_updates": 1}
            )
            self._active_sessions, self._session_tasks, self._pending_messages = (
                {},
                {},
                {},
            )
            self._seen_update_ids = {}
            self._updates_dispatched_total = 0
            self._pending_text_batch_tasks = {}
            self.runner = Runner()
            self.gateway_runner = self.runner

        async def connect(self):
            return True

        async def disconnect(self):
            pass

        def _event_session_key(self, event):
            return "owner"

        def _build_message_event(self, message, kind, update_id):
            return NS(
                text=message.text,
                platform_update_id=update_id,
                internal=False,
                source=NS(
                    chat_id="42", user_id="42", chat_type="dm", platform="telegram"
                ),
            )

        async def _run_processing_hook(self, name, *args, **kwargs):
            pass

        async def handle_message(self, event):
            async def background():
                try:
                    answer = await self.runner._handle_message(event)
                    if answer:
                        delivery_attempts.append(answer)
                        await bot._post("sendMessage", {"chat_id": 42, "text": answer})
                    await self._run_processing_hook(
                        "on_processing_complete", event, "success"
                    )
                except Exception:  # noqa: BLE001
                    await self._run_processing_hook(
                        "on_processing_complete", event, "failure"
                    )
                finally:
                    self._active_sessions.clear()
                    self._session_tasks.clear()

            self._active_sessions["owner"] = True
            self._session_tasks["owner"] = asyncio.create_task(background())

    bot, adapter = Bot(), Adapter()
    plugin_cls = type(
        "TelegramAdapter",
        (),
        {
            k: v
            for k, v in Adapter.__dict__.items()
            if k not in {"__dict__", "__weakref__"}
        },
    )
    adapter.runner.adapter_factory = plugin_cls
    app = Application()
    app.bot, app.adapter = bot, adapter
    adapter._app = app

    prompt = NS(STEER_CHANNEL_NOTE="[OUT-OF-BAND USER MESSAGE] <their message>")
    runtime.native.restrict_prompt(prompt)
    receipts = NS(
        _load_receipts=lambda adapter, bot: None,
        _record_receipt=lambda adapter, key: adapter._seen_update_ids.update(
            {key: 100000}
        ),
    )
    execution = runtime.native.NativeTelegram(
        queue,
        runtime.ROOT,
        app=app,
        Bot=Bot,
        Application=Application,
        Updater=Updater,
        Adapter=Adapter,
        Runner=Runner,
        Update=Update,
        MessageType=Kind,
        receipts=receipts,
    )
    result = NS(
        queue=queue,
        bridge=execution.worker,
        execution=execution,
        bot=bot,
        adapter=adapter,
        app=app,
        Update=Update,
        effects=effects,
        network=network,
        delivery_attempts=delivery_attempts,
        reports=reports,
        fatal=fatal,
        started=started,
        release=release,
        Updater=Updater,
        plugin_cls=plugin_cls,
        prompt=prompt,
    )
    yield result
    queue.close()
