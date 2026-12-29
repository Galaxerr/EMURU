import asyncio
import shutil
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from telegram_helpers import update

from emuru.projects import board
from emuru.vault import indexer


def test_daily_review_and_advice(boundary, tmp_path, monkeypatch):
    b = boundary
    home = tmp_path / "profile"
    home.mkdir(mode=0o700)
    policy = home / "mutation-policy.json"
    policy.write_text('{"enabled":false,"roots":["10_Projects"]}')
    policy.chmod(0o600)
    fixture = Path(__file__).resolve().parents[1] / "fixtures/hermes-vault"
    vault = shutil.copytree(fixture, tmp_path / "vault")
    b.execution.mutation_target = home, vault
    path = vault / "10_Projects/Daily-briefing.md"
    path.write_text(
        path.read_text()
        + """
## Tasks
- [ ] Old work 📅 1970-01-01 ^old
- [x] Already done ^done
- [ ] Same name ^one
- [ ] Same name ^two
- [ ] Duplicate ^repeat
- [ ] Duplicate ^repeat
- [ ] Disputed ^conflict
- [x] Disputed ^conflict

## Commitments
- 1970-01-02T03:46:40Z Start
- 1970-01-03T03:46:39Z Inside
- 1970-01-03T03:46:40Z End
"""
    )
    linked = vault / "00_Inbox/daily-briefing-idea.md"
    linked.write_text(
        linked.read_text()
        + """
- [ ] [[10_Projects/Daily-briefing#^task-format]]
- [x] [[10_Projects/Daily-briefing#^one]]
"""
    )
    indexer.index_vault(vault)
    cards = [NS(id="card1", status="blocked")]

    @contextmanager
    def readonly(home_arg, root):
        assert home_arg == home

        def tasks(db, *, tenant):
            project = board._digest(
                ["42", "7", str(vault), "10_Projects/Daily-briefing.md"]
            )
            return cards if tenant == project else []

        yield NS(list_tasks=tasks), None

    monkeypatch.setattr(board, "project_board_readonly", readonly)
    executor = NS(
        _dispatch_authorized_once=lambda agent, state, ref, *, execute: execute({})
    )
    b.execution.install_tool_guard(executor)

    async def model(event):
        agent = NS()
        assert b.execution.inference_permitted(agent)
        with pytest.raises(RuntimeError, match="read-only"):
            executor._dispatch_authorized_once(
                agent, None, None, execute=lambda _: pytest.fail("tool ran")
            )
        assert "Stored facts" in event.text
        return {"final_response": "Check the blocker first."}

    b.adapter.runner._run_agent = model

    def snapshot():
        return {p: p.read_bytes() for p in vault.rglob("*") if p.is_file()}

    async def request(uid, text):
        before = snapshot()
        b.bot.batch = [b.Update(update(uid, text))]
        await b.bot.get_updates()
        assert await b.bridge.once()
        assert snapshot() == before
        return b.delivery_attempts[-1]

    async def check():
        answer = await request(1, "Plan my day")
        facts, advice = answer.split("**Suggestions**")
        assert "**Stored facts**" in facts and "Check the blocker first." in advice
        assert "Overdue" in facts and "Old work" in facts and "undated" in facts
        assert facts.count("Draft briefing format") == facts.count("Duplicate") == 1
        assert facts.count("Same name") == 2 and "Already done" not in facts
        assert "Conflict" in facts and "Disputed" in facts
        assert "disagree on completion" in facts and linked.name in facts
        assert "Start" in facts and "Inside" in facts and "End" not in facts
        assert "10_Projects/Daily-briefing.md" in facts and "task-format" in facts
        assert "Review the format" in facts and "card1" in facts
        linked.write_text("# Idea")
        path.write_text("## Next actions\n- New action ^new\n")
        cards.clear()
        answer = await request(2, "What should I prioritize today?")
        assert (
            "New action" in answer
            and "Old work" not in answer
            and "card1" not in answer
        )
        assert "**Suggestions**" in answer and "None" in answer
        path.write_bytes(b"\xff")
        assert "unavailable" in await request(3, "Daily brief")

    asyncio.run(check())
