"""Обработчики Telegram: сообщения в группе, карточки одобрения, команды владельца."""

from __future__ import annotations

import html
import logging
from datetime import datetime

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .brain import Brain, Triage
from .config import Config
from .db import DB

log = logging.getLogger(__name__)

URGENCY_ICON = {"high": "🔴", "normal": "🟡", "low": "⚪"}


def esc(s: str | None) -> str:
    return html.escape(s or "")


def display_name(msg: Message) -> str:
    u = msg.from_user
    if not u:
        return "кто-то"
    return u.full_name + (f" (@{u.username})" if u.username else "")


def message_text(msg: Message) -> str:
    text = msg.text or msg.caption or ""
    if msg.document:
        text += f"\n[приложен файл: {msg.document.file_name or 'документ'}]"
    return text.strip()


def task_line(t) -> str:
    deadline = f"до {t['deadline']}" if t["deadline"] else "срок не указан"
    method = f", {t['method']}" if t["method"] else ""
    return f"#{t['id']} {URGENCY_ICON.get(t['urgency'], '')} {t['title']} — {deadline}{method} (от {t['requester_name']})"


def task_keyboard(task_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Подписал", callback_data=f"task:done:{task_id}"),
        InlineKeyboardButton(text="🗑 Не нужно", callback_data=f"task:drop:{task_id}"),
    ]])


def draft_keyboard(draft_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📤 Отправить", callback_data=f"draft:send:{draft_id}"),
        InlineKeyboardButton(text="🙅 Отвечу сам", callback_data=f"draft:skip:{draft_id}"),
    ]])


def urgent_keyboard(feedback_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Это было не срочно", callback_data=f"fb:noturgent:{feedback_id}"),
    ]])


async def edit_card(cb: CallbackQuery, text: str | None = None) -> None:
    """Обновить карточку, если Telegram ещё даёт её редактировать (сообщения старше 48 ч — нет)."""
    if not isinstance(cb.message, Message):
        return
    if text is None:
        await cb.message.edit_reply_markup(reply_markup=None)
    else:
        await cb.message.edit_text(text)


def message_link(chat_id: int, message_id: int) -> str:
    # Ссылка работает для супергрупп (id вида -100...)
    s = str(chat_id)
    if s.startswith("-100"):
        return f"https://t.me/c/{s[4:]}/{message_id}"
    return ""


def build_router(cfg: Config, db: DB, brain: Brain) -> Router:
    router = Router()

    def now() -> datetime:
        return datetime.now(cfg.tz)

    def is_owner(msg_or_cb) -> bool:
        return bool(msg_or_cb.from_user and msg_or_cb.from_user.id == cfg.owner_id)

    # ------------------------------------------------------------------ служебное

    @router.message(Command("id"))
    async def cmd_id(msg: Message):
        await msg.reply(f"chat id: <code>{msg.chat.id}</code>\nyour id: <code>{msg.from_user.id}</code>")

    @router.message(Command("start", "help"), F.chat.type == "private")
    async def cmd_start(msg: Message):
        if not is_owner(msg):
            await msg.answer("Я ассистент для рабочей группы. Пишите в группу — я всё передам.")
            return
        await msg.answer(
            "Я на связи 24/7 и слежу за группой.\n\n"
            "/tasks — что ждёт подписи\n"
            "/drafts — черновики ответов на одобрении\n"
            "/digest — сводка прямо сейчас\n"
            "/id — показать id чата\n\n"
            "Чтобы поправить черновик — ответьте (reply) на карточку своим текстом, я отправлю его в группу."
        )

    # ------------------------------------------------------------------ команды владельца

    @router.message(Command("tasks"), F.chat.type == "private")
    async def cmd_tasks(msg: Message):
        if not is_owner(msg):
            return
        tasks = await db.open_tasks()
        if not tasks:
            await msg.answer("Ничего не ждёт подписи 🎉")
            return
        for t in tasks:
            await msg.answer(esc(task_line(t)), reply_markup=task_keyboard(t["id"]))

    @router.message(Command("drafts"), F.chat.type == "private")
    async def cmd_drafts(msg: Message):
        if not is_owner(msg):
            return
        drafts = await db.pending_drafts()
        if not drafts:
            await msg.answer("Черновиков на одобрении нет.")
            return
        for d in drafts:
            await send_draft_card(msg.bot, d["id"], d["asker_name"], d["question"], d["draft"],
                                  d["chat_id"], d["message_id"])

    @router.message(Command("digest"), F.chat.type == "private")
    async def cmd_digest(msg: Message):
        if not is_owner(msg):
            return
        from .scheduler import build_digest  # локальный импорт, чтобы избежать цикла

        await msg.answer(await build_digest(cfg, db, now()))

    # Владелец отвечает (reply) на карточку черновика своим текстом → отправляем его в группу.
    @router.message(F.chat.type == "private", F.reply_to_message, F.text)
    async def owner_edit_draft(msg: Message):
        if not is_owner(msg):
            return
        d = await db.draft_by_card(msg.reply_to_message.message_id)
        if not d:
            return
        await msg.bot.send_message(d["chat_id"], msg.text, reply_to_message_id=d["message_id"])
        await db.set_draft_status(d["id"], "sent")
        await msg.reply("Отправил ваш вариант в группу ✅")

    # ------------------------------------------------------------------ группа

    @router.message(F.chat.type.in_({"group", "supergroup"}))
    async def on_group_message(msg: Message):
        if msg.chat.id not in cfg.group_ids:
            log.info("Сообщение из неизвестной группы %s — игнорирую (добавьте в GROUP_IDS)", msg.chat.id)
            return
        if not msg.from_user or msg.from_user.is_bot:
            return

        text = message_text(msg)
        if not text:
            return
        author = display_name(msg)
        reply_to = msg.reply_to_message.message_id if msg.reply_to_message else None

        history_rows = await db.recent_messages(msg.chat.id)
        await db.log_message(msg.chat.id, msg.message_id, msg.from_user.id, author, text, reply_to, now())

        # Свои сообщения владелец пишет сам — только логируем для контекста.
        if is_owner(msg):
            return

        history = [f"[{r['created_at'][11:16]}] {r['user_name']}: {r['text']}" for r in history_rows]
        tasks = await db.open_tasks(msg.chat.id)
        feedback = [f"«{f['text'][:120]}» — {f['note']}" for f in await db.recent_feedback()]

        triage = await brain.triage(
            now=now(), author=author, text=text, history=history,
            open_tasks=[task_line(t) for t in tasks], feedback=feedback,
        )
        if triage is None:
            await notify_owner(msg.bot, f"⚠️ Не смог разобрать сообщение от {esc(author)}:\n\n{esc(text[:800])}",
                               msg.chat.id, msg.message_id)
            return
        log.info("triage %s/%s: %s", triage.kind, triage.urgency, triage.summary)
        await act(msg, author, text, triage)

    async def act(msg: Message, author: str, text: str, t: Triage) -> None:
        bot = msg.bot
        file_id = msg.document.file_id if msg.document else None

        if t.kind == "sign_request" and t.sign:
            task_id = await db.add_task(
                chat_id=msg.chat.id, message_id=msg.message_id, requester_id=msg.from_user.id,
                requester_name=author, title=t.sign.title, deadline=t.sign.deadline,
                method=t.sign.method, file_id=file_id, urgency=t.urgency, now=now(),
            )
            await reply_in_group(msg, t.reply_to_group)
            missing = f"\nНе хватает: {esc(', '.join(t.sign.missing))}" if t.sign.missing else ""
            card = (f"{URGENCY_ICON[t.urgency]} <b>Новая задача на подпись</b>\n"
                    f"{esc(task_line(await db.get_task(task_id)))}{missing}")
            await notify_owner(bot, card, msg.chat.id, msg.message_id, task_keyboard(task_id))
            if file_id:
                await bot.send_document(cfg.owner_id, file_id, caption=f"Документ к задаче #{task_id}")
            return

        if t.kind == "sign_update" and t.update_task_id:
            task = await db.get_task(t.update_task_id)
            if task and task["status"] == "open":
                await db.update_task(
                    t.update_task_id,
                    deadline=t.sign.deadline if t.sign else None,
                    method=t.sign.method if t.sign else None,
                    file_id=file_id,
                    urgency=t.urgency if t.urgency == "high" else None,
                )
                await reply_in_group(msg, t.reply_to_group)
                if file_id:
                    await bot.send_document(cfg.owner_id, file_id, caption=f"Документ к задаче #{task['id']}")
                if t.urgency == "high":
                    await notify_owner(bot, f"🔴 Обновление по задаче: {esc(task_line(await db.get_task(task['id'])))}",
                                       msg.chat.id, msg.message_id, task_keyboard(task["id"]))
                return

        if t.kind == "science_question":
            if t.can_auto_answer and cfg.science_mode == "auto" and t.reply_to_group:
                await reply_in_group(msg, t.reply_to_group)
                await notify_owner(bot, f"🤖 Ответил сам на вопрос {esc(author)}:\n<i>{esc(text[:500])}</i>\n\n"
                                        f"Ответ: {esc(t.reply_to_group)}", msg.chat.id, msg.message_id)
                return
            draft = t.draft_answer or "(черновика нет — ответьте сами)"
            draft_id = await db.add_draft(chat_id=msg.chat.id, message_id=msg.message_id, asker_name=author,
                                          question=text, draft=draft, now=now())
            await reply_in_group(msg, f"Передал, {cfg.owner_name} ответит." if not t.reply_to_group
                                 else t.reply_to_group)
            await send_draft_card(bot, draft_id, author, text, draft, msg.chat.id, msg.message_id,
                                  urgency=t.urgency)
            return

        if t.kind == "simple_question":
            await reply_in_group(msg, t.reply_to_group)
            if t.reply_to_group:
                await notify_owner(bot, f"🤖 Ответил {esc(author)}: {esc(t.reply_to_group)}",
                                   msg.chat.id, msg.message_id)
            return

        # other: молчим, но срочное всё равно поднимаем владельцу.
        if t.urgency == "high":
            await notify_owner(bot, f"🔴 <b>Похоже, срочно</b>: {esc(t.summary)}", msg.chat.id, msg.message_id,
                               urgent_keyboard(str(msg.message_id)))
            await db.kv_set(f"fb:{msg.message_id}", text[:500])

    async def reply_in_group(msg: Message, text: str | None) -> None:
        if text:
            await msg.reply(esc(text))

    async def notify_owner(bot: Bot, text: str, chat_id: int, message_id: int,
                           markup: InlineKeyboardMarkup | None = None) -> None:
        link = message_link(chat_id, message_id)
        if link:
            text += f'\n\n<a href="{link}">→ к сообщению</a>'
        await bot.send_message(cfg.owner_id, text, reply_markup=markup, disable_web_page_preview=True)

    async def send_draft_card(bot: Bot, draft_id: int, asker: str, question: str, draft: str,
                              chat_id: int, message_id: int, urgency: str = "normal") -> None:
        text = (f"{URGENCY_ICON.get(urgency, '')} <b>Вопрос от {esc(asker)}</b>\n<i>{esc(question[:1500])}</i>\n\n"
                f"<b>Черновик ответа:</b>\n{esc(draft)}\n\n"
                f"Отправить как есть — кнопка. Поправить — ответьте на это сообщение своим текстом.")
        link = message_link(chat_id, message_id)
        if link:
            text += f'\n<a href="{link}">→ к вопросу</a>'
        card = await bot.send_message(cfg.owner_id, text, reply_markup=draft_keyboard(draft_id),
                                      disable_web_page_preview=True)
        await db.set_draft_card(draft_id, card.message_id)

    # ------------------------------------------------------------------ кнопки

    @router.callback_query(F.data.startswith("task:"))
    async def on_task_button(cb: CallbackQuery):
        if not is_owner(cb):
            await cb.answer("Это кнопка владельца", show_alert=True)
            return
        _, action, raw_id = cb.data.split(":")
        task = await db.get_task(int(raw_id))
        if not task or task["status"] != "open":
            await cb.answer("Задача уже закрыта")
            return
        if action == "done":
            await db.update_task(task["id"], status="done", done_at=now().isoformat(timespec="minutes"))
            await cb.bot.send_message(task["chat_id"], f"✅ Подписано: {esc(task['title'])}",
                                      reply_to_message_id=task["message_id"])
            await edit_card(cb, f"✅ {esc(task_line(task))}")
        else:
            await db.update_task(task["id"], status="dropped")
            await edit_card(cb, f"🗑 {esc(task_line(task))}")
        await cb.answer()

    @router.callback_query(F.data.startswith("draft:"))
    async def on_draft_button(cb: CallbackQuery):
        if not is_owner(cb):
            await cb.answer("Это кнопка владельца", show_alert=True)
            return
        _, action, raw_id = cb.data.split(":")
        d = await db.get_draft(int(raw_id))
        if not d or d["status"] != "pending":
            await cb.answer("Уже обработано")
            return
        if action == "send":
            await cb.bot.send_message(d["chat_id"], esc(d["draft"]), reply_to_message_id=d["message_id"])
            await db.set_draft_status(d["id"], "sent")
            await edit_card(cb)
            await cb.answer("Отправлено")
        else:
            await db.set_draft_status(d["id"], "skipped")
            await edit_card(cb)
            await cb.answer("Ок, ответите сами")

    @router.callback_query(F.data.startswith("fb:"))
    async def on_feedback_button(cb: CallbackQuery):
        if not is_owner(cb):
            return
        _, _, key = cb.data.split(":")
        text = await db.kv_get(f"fb:{key}") or ""
        await db.add_feedback(text, "владелец отметил: это НЕ срочно", now())
        await edit_card(cb)
        await cb.answer("Запомнил, буду точнее")

    return router
