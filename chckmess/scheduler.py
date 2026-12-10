"""Фоновые задачи: напоминания о сроках и сводки по расписанию."""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime, timedelta

from aiogram import Bot

from .config import Config
from .db import DB

log = logging.getLogger(__name__)


def _line(t) -> str:
    deadline = t["deadline"] or "без срока"
    return f"• #{t['id']} {html.escape(t['title'])} — {deadline} (от {html.escape(t['requester_name'] or '?')})"


async def build_digest(cfg: Config, db: DB, now: datetime) -> str:
    today = now.date().isoformat()
    tomorrow = (now.date() + timedelta(days=1)).isoformat()
    tasks = await db.open_tasks()

    overdue = [t for t in tasks if t["deadline"] and t["deadline"] < today]
    due_today = [t for t in tasks if t["deadline"] == today]
    due_tomorrow = [t for t in tasks if t["deadline"] == tomorrow]
    later = [t for t in tasks if t not in overdue + due_today + due_tomorrow]

    drafts = await db.pending_drafts()
    since = await db.kv_get("last_digest_at") or (now - timedelta(days=1)).isoformat(timespec="minutes")
    closed = await db.tasks_done_since(since)

    out = [f"<b>Сводка на {now:%d.%m %H:%M}</b>"]
    if not tasks and not drafts:
        out.append("Всё чисто: ничего не ждёт подписи, вопросов без ответа нет 🎉")
    for title, group in (("🔥 Просрочено", overdue), ("🔴 Сегодня", due_today),
                         ("🟡 Завтра", due_tomorrow), ("⚪ Дальше / без срока", later)):
        if group:
            out.append(f"\n<b>{title}</b>\n" + "\n".join(_line(t) for t in group))
    if drafts:
        out.append(f"\n<b>💬 Вопросы ждут вашего ответа: {len(drafts)}</b>\n"
                   + "\n".join(f"• {html.escape(d['asker_name'] or '?')}: {html.escape(d['question'][:80])}"
                               for d in drafts)
                   + "\n/drafts — открыть черновики")
    if closed:
        out.append(f"\n✅ Закрыто с прошлой сводки: {len(closed)}")
    if tasks:
        out.append("\n/tasks — отметить подписанное")
    return "\n".join(out)


async def _tick(bot: Bot, cfg: Config, db: DB) -> None:
    now = datetime.now(cfg.tz)
    hhmm = now.strftime("%H:%M")
    today = now.date().isoformat()

    # Сводки
    for t in cfg.digest_times:
        key = f"digest:{today}:{t}"
        if hhmm >= t and not await db.kv_get(key):
            await db.kv_set(key, "1")
            # Не шлём «догоняющие» сводки, если бот запустили сильно позже времени сводки.
            if hhmm[:2] == t[:2]:
                await bot.send_message(cfg.owner_id, await build_digest(cfg, db, now))
                await db.kv_set("last_digest_at", now.isoformat(timespec="minutes"))

    # Напоминания о сроках
    if hhmm < cfg.remind_time:
        return
    tomorrow = (now.date() + timedelta(days=1)).isoformat()
    for task in await db.open_tasks():
        if task["deadline"] == tomorrow and not task["reminded_before"]:
            await bot.send_message(cfg.owner_id, f"⏰ Завтра срок: {_line(task)}\n/tasks")
            await db.update_task(task["id"], reminded_before=1)
        elif task["deadline"] and task["deadline"] <= today and not task["reminded_today"]:
            await bot.send_message(cfg.owner_id, f"🔴 Срок сегодня или уже прошёл: {_line(task)}\n/tasks")
            await db.update_task(task["id"], reminded_today=1)


async def run_scheduler(bot: Bot, cfg: Config, db: DB) -> None:
    while True:
        try:
            await _tick(bot, cfg, db)
        except Exception:  # планировщик не должен падать из-за одной ошибки
            log.exception("Ошибка в планировщике")
        await asyncio.sleep(30)
