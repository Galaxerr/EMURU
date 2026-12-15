"""Fresh, read-only evidence for the owner's Hermes daily review."""

import os
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from emuru.projects import board

REQUEST = re.compile(
    r"(?:please )?(?:plan my day|brief me for today|advice for today|"
    r"(?:give me |prepare |show me )?(?:a |my |today's )?(?:read-only )?"
    r"(?:daily (?:brief(?:ing)?|review|plan(?:ning)?|advice)|advice)|"
    r"what should I (?:prioriti[sz]e|focus on|do)(?: today| next)?)[?.!]?",
    re.IGNORECASE,
)
ROME = ZoneInfo("Europe/Rome")


def render(evidence, advice):
    return f"{evidence}\n\n**Suggestions**\n{advice}" if advice else advice


def facts(target, root, owner, bot, timestamp, *, scheduled=False):
    now = datetime.fromtimestamp(timestamp, UTC)
    today = now.astimezone(ROME).date()
    tasks, commitments, actions, blockers = [], [], [], []
    conflicts = {}
    unavailable = []
    missing = "**Stored facts**\nVault and project evidence unavailable."
    if not target:
        return missing
    try:
        from emuru.vault import indexer

        home, vault = target
        notes, failed = indexer._parse_snapshot(vault, indexer._snapshot(vault))
        unavailable.extend(failed)
    except (ImportError, OSError, ValueError):
        return missing

    items = {}
    links = []
    targets = {
        (e["source"], e["raw_target"].casefold()): e["target"]
        for e in indexer.build_graph(notes)["edges"]
    }
    for note in notes:
        section = ""
        for number, line in enumerate(note.body.splitlines(), 1):
            if line.startswith("#"):
                section = line.lstrip("# ").strip().casefold()
            match = re.fullmatch(r"\s*[-*] (?:\[([ xX])\] )?(.+?)\s*", line)
            if not match:
                continue
            check, text = match.groups()
            anchor = re.search(r" \^([\w-]+)$", text)
            ref = (
                f"{note.path}#^{anchor[1]}"
                if anchor
                else f"{note.path} (body line {number})"
            )
            if anchor:
                text = text[: anchor.start()]
            if check is None and section not in {
                "next actions",
                "blockers",
                "operational blockers",
                "commitments",
            }:
                continue
            link = re.fullmatch(r"\[\[([^#]+)#\^([\w-]+)(?:\|[^]]*)?\]\]", text)
            if link:
                path = targets.get((note.path, link[1].removesuffix(".md").casefold()))
                links.append((ref, check, f"{path}#^{link[2]}"))
                continue
            value = (check, text, "task" if check else section)
            if items.setdefault(ref, value) != value:
                old, previous, _ = items[ref]
                conflicts[ref] = (
                    f"Conflict at {ref}: [{old or ' '}] {previous} / [{check or ' '}] {text}"
                )

    for source, check, ref in links:
        if ref not in items:
            unavailable.append(source)
        elif check and items[ref][0] and check.lower() != items[ref][0].lower():
            conflicts[ref] = (
                f"Conflict: {source} and {ref} disagree on completion of {items[ref][1]}"
            )

    for ref, (check, text, section) in items.items():
        if ref in conflicts:
            continue
        entry = f"{text} ({ref})"
        if check:
            if check != " " or re.search(
                r"status: (done|completed)\b", text, re.IGNORECASE
            ):
                continue
            due = re.search(r"(?:📅|\bdue:?)\s*(\d{4}-\d\d-\d\d)", text, re.IGNORECASE)
            label = "undated"
            if due:
                try:
                    date = datetime.fromisoformat(due[1]).date()
                except ValueError:
                    unavailable.append(ref)
                else:
                    if date > today:
                        continue
                    label = "Overdue" if date < today else "Today"
            tasks.append(f"{label} · {entry}")
        elif section == "commitments":
            stamp = re.search(
                r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d)?(?:Z|[+-]\d\d:\d\d)?", text
            )
            if not stamp:
                unavailable.append(ref)
                continue
            try:
                instant = datetime.fromisoformat(stamp[0])
            except ValueError:
                unavailable.append(ref)
                continue
            if instant.tzinfo is None:
                instant = instant.replace(tzinfo=ROME)
            if now <= instant < now + timedelta(hours=24):
                commitments.append(entry)
        elif section == "next actions":
            actions.append(entry)
        else:
            blockers.append(entry)

    try:
        with board.project_board_readonly(home, root) as (kb, db):
            for note in notes:
                if note.path.startswith("10_Projects/"):
                    tenant = board._digest(
                        [str(owner), str(bot), os.path.abspath(vault), note.path]
                    )
                    for card in kb.list_tasks(db, tenant=tenant):
                        if card.status == "blocked":
                            blockers.append(
                                f"{note.path} · project status {card.id}: blocked"
                            )
    except (ImportError, OSError, ValueError, sqlite3.Error):
        unavailable.append("project status")

    sections = ["**Stored facts**"]
    for title, entries in (
        ("Open tasks", tasks),
        ("Commitments in the next 24 hours", commitments),
        ("Project next actions", actions),
        ("Operational blockers", blockers),
    ):
        empty = "No confirmed matches" if unavailable else "None"
        sections.append("\n".join([title, *(entries or [empty])]))
    warnings = list(conflicts.values())
    if unavailable:
        warnings.append("Evidence unavailable: " + ", ".join(unavailable))
    if warnings:
        sections.append("\n".join(warnings))
    evidence = "\n".join(sections)
    if scheduled and len(evidence) > 3900:
        # Reserve space for lateness and advice. Keep citations intact across five sections.
        evidence = "\n".join(
            part
            if len(part) <= 740
            else part[:740].rpartition("\n")[0] + "\n… more omitted"
            for part in sections
        )
    return evidence
