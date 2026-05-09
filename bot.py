import logging
import httpx
from datetime import datetime
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
)
from database import (
    add_subscriber, remove_subscriber, is_subscribed,
    get_user_sites, add_user_site, remove_user_site,
    get_user_prefs, update_user_prefs,
    get_notification_stats, get_global_status,
    save_feedback, get_notification_by_id,
    get_user_feedback_profile, mute_category, unmute_category,
)
from ai_analyzer import (
    suggest_site_setup, generate_monitoring_recommendations,
    analyze_feedback_insights,
)

log = logging.getLogger(__name__)

CATEGORY_EMOJI = {
    "новости": "📰", "обновление": "🔄", "ошибка": "❌",
    "акция": "🎁", "персонаж": "⚔️", "патч": "🛠️",
    "обсуждение": "💬", "общее": "📋",
}
PRIORITY_EMOJI = {"высокий": "🔴", "средний": "🟡", "низкий": "🟢"}
PRIORITY_LABEL = {"высокий": "Высокий", "средний": "Средний", "низкий": "Низкий"}
ALL_CATEGORIES = ["новости", "обновление", "ошибка", "акция", "персонаж", "патч", "обсуждение", "общее"]


def feedback_keyboard(notification_id: int) -> InlineKeyboardMarkup:
    """Строит клавиатуру обратной связи для уведомления."""
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("👍 Полезно", callback_data=f"fb_l_{notification_id}"),
        InlineKeyboardButton("👎 Не нужно", callback_data=f"fb_d_{notification_id}"),
        InlineKeyboardButton("🔕 Заглушить", callback_data=f"fb_m_{notification_id}"),
    ]])


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    name = user.first_name or "пользователь"
    await update.message.reply_text(
        f"👋 Привет, <b>{name}</b>!\n\n"
        "Я бот мониторинга сайтов с ИИ-анализом и персонализацией.\n\n"
        "<b>Команды:</b>\n"
        "• /subscribe — подписаться на уведомления\n"
        "• /unsubscribe — отписаться\n"
        "• /monitor [url] — добавить сайт\n"
        "• /sites — мои сайты\n"
        "• /remove [id] — удалить сайт\n"
        "• /status — статистика\n"
        "• /profile — что ИИ узнал обо мне\n"
        "• /prefs — настройки приоритета\n"
        "• /mute [категория] — заглушить тип уведомлений\n"
        "• /interests [тема] — мои интересы\n"
        "• /recommendations — ИИ-советы\n"
        "• /help — справка",
        parse_mode="HTML",
    )


async def cmd_subscribe(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    added = add_subscriber(user.id, user.username or "", user.first_name or "")
    if added:
        await update.message.reply_text(
            "✅ <b>Подписка оформлена!</b>\n\n"
            "Вы будете получать умные уведомления с ИИ-анализом.\n"
            "Каждое уведомление можно оценить 👍/👎 — система обучится под ваши интересы.\n\n"
            "Добавьте сайт: <code>/monitor https://example.com</code>",
            parse_mode="HTML",
        )
    else:
        await update.message.reply_text(
            "ℹ️ Вы уже подписаны.\nСмотрите сайты: /sites",
        )


async def cmd_unsubscribe(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Да, отписаться", callback_data="unsubscribe_confirm"),
        InlineKeyboardButton("❌ Отмена", callback_data="unsubscribe_cancel"),
    ]])
    await update.message.reply_text(
        "❓ Вы уверены, что хотите отписаться?", reply_markup=keyboard
    )


async def callback_unsubscribe(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = update.effective_user
    if query.data == "unsubscribe_confirm":
        removed = remove_subscriber(user.id)
        text = "👋 Вы отписались. Для повторной подписки: /subscribe" if removed else "ℹ️ Вы не были подписаны."
    else:
        text = "✅ Отписка отменена."
    await query.edit_message_text(text)


async def callback_feedback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Обрабатывает лайки/дизлайки/заглушение категорий уведомлений."""
    query = update.callback_query
    user = update.effective_user
    data = query.data

    if data.startswith("fb_l_") or data.startswith("fb_d_"):
        action = "like" if data.startswith("fb_l_") else "dislike"
        try:
            notif_id = int(data.split("_")[-1])
        except ValueError:
            await query.answer("Ошибка")
            return

        notif = get_notification_by_id(notif_id)
        if not notif or notif["user_id"] != user.id:
            await query.answer("Уведомление не найдено")
            return
        if notif["feedback"]:
            emoji = "👍" if notif["feedback"] == "like" else "👎"
            await query.answer(f"Вы уже оценили: {emoji}")
            return

        save_feedback(notif_id, action)
        if action == "like":
            await query.answer("👍 Спасибо! ИИ запомнит что вам интересно.")
            new_kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Отмечено как полезное", callback_data="fb_done"),
            ]])
        else:
            category = notif.get("category", "общее")
            await query.answer("👎 Понял! Буду реже показывать такое.")
            new_kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("🔕 Заглушить всю категорию", callback_data=f"fb_mute_cat_{category}_{notif_id}"),
                InlineKeyboardButton("✗ Закрыть", callback_data="fb_done"),
            ]])
        try:
            await query.edit_message_reply_markup(reply_markup=new_kb)
        except Exception:
            pass

    elif data.startswith("fb_mute_cat_"):
        parts = data.split("_")
        category = parts[3]
        try:
            notif_id = int(parts[4])
        except (IndexError, ValueError):
            await query.answer("Ошибка")
            return
        mute_category(user.id, category)
        emoji = CATEGORY_EMOJI.get(category, "📋")
        await query.answer(f"🔕 Категория '{category}' заглушена")
        try:
            await query.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(f"✅ {emoji} {category.capitalize()} заглушена", callback_data="fb_done"),
            ]]))
        except Exception:
            pass

    elif data.startswith("fb_m_"):
        try:
            notif_id = int(data.split("_")[-1])
        except ValueError:
            await query.answer("Ошибка")
            return
        notif = get_notification_by_id(notif_id)
        if not notif or notif["user_id"] != user.id:
            await query.answer("Не найдено")
            return
        category = notif.get("category", "общее")
        emoji = CATEGORY_EMOJI.get(category, "📋")
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton(f"🔕 Заглушить «{category}»", callback_data=f"fb_mute_cat_{category}_{notif_id}"),
            InlineKeyboardButton("Только этот раз", callback_data=f"fb_d_{notif_id}"),
            InlineKeyboardButton("✗ Нет", callback_data="fb_done"),
        ]])
        await query.answer()
        try:
            await query.edit_message_reply_markup(reply_markup=keyboard)
        except Exception:
            pass

    elif data == "fb_done":
        await query.answer("✓")


async def cmd_profile(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Показывает что ИИ узнал о предпочтениях пользователя."""
    user = update.effective_user
    msg = await update.message.reply_text(
        "🤖 <i>ИИ анализирует ваш профиль...</i>", parse_mode="HTML"
    )

    profile = get_user_feedback_profile(user.id)
    stats = get_notification_stats(user.id)
    prefs = get_user_prefs(user.id)
    first_name = prefs.get("first_name") or user.first_name or ""

    total_fb = profile["total_liked"] + profile["total_disliked"]

    lines = [f"🧠 <b>Профиль обучения ИИ</b>\n"]

    if total_fb == 0:
        lines.append(
            "ИИ ещё не знает ваших предпочтений.\n\n"
            "Оценивайте уведомления кнопками 👍/👎 — система будет адаптировать "
            "фильтрацию и персонализировать сообщения под вас."
        )
        await msg.edit_text("\n".join(lines), parse_mode="HTML")
        return

    lines.append(f"📊 <b>Оценено уведомлений:</b> {total_fb}")
    lines.append(f"   👍 Полезных: {profile['total_liked']}")
    lines.append(f"   👎 Ненужных: {profile['total_disliked']}")
    if profile["like_rate"] is not None:
        lines.append(f"   ✨ Точность подбора: <b>{int(profile['like_rate'] * 100)}%</b>")

    if profile["liked_categories"]:
        top = sorted(profile["liked_categories"].items(), key=lambda x: -x[1])[:4]
        cats = " · ".join(f"{CATEGORY_EMOJI.get(c, '•')}{c}" for c, _ in top)
        lines.append(f"\n💚 <b>Нравятся:</b> {cats}")

    if profile["disliked_categories"]:
        top = sorted(profile["disliked_categories"].items(), key=lambda x: -x[1])[:4]
        cats = " · ".join(f"{CATEGORY_EMOJI.get(c, '•')}{c}" for c, _ in top)
        lines.append(f"❌ <b>Не нравятся:</b> {cats}")

    if profile["muted_categories"]:
        cats = " · ".join(f"🔕{c}" for c in profile["muted_categories"])
        lines.append(f"🔇 <b>Заглушены:</b> {cats}")

    insights = analyze_feedback_insights(profile, first_name)
    if insights:
        lines.append(f"\n🔍 <b>Выводы ИИ:</b>\n{insights}")

    lines.append(f"\n<i>Чем больше оценок — тем точнее фильтрация.</i>")

    await msg.edit_text("\n".join(lines), parse_mode="HTML")


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    subscribed = is_subscribed(user.id)
    sites = get_user_sites(user.id)
    stats = get_notification_stats(user.id)
    global_stats = get_global_status()

    sub_status = "✅ Активна" if subscribed else "❌ Не активна"
    last_notif = stats.get("last_sent_at") or "нет"

    lines = [
        f"📊 <b>Статус мониторинга</b>\n",
        f"👤 Подписка: {sub_status}",
        f"🌐 Отслеживаемых сайтов: <b>{len(sites)}</b>",
        f"📬 Уведомлений получено: <b>{stats['total']}</b>",
        f"⏰ Последнее: {last_notif}",
    ]

    if stats["liked"] or stats["disliked"]:
        total_fb = stats["liked"] + stats["disliked"]
        rate = int(stats["liked"] / total_fb * 100) if total_fb else 0
        lines.append(f"🎯 Точность ИИ: <b>{rate}%</b> ({stats['liked']}👍 {stats['disliked']}👎)\n")

    if stats["by_priority"]:
        lines.append("<b>По приоритету:</b>")
        for p, cnt in stats["by_priority"].items():
            emoji = PRIORITY_EMOJI.get(p, "•")
            lines.append(f"  {emoji} {PRIORITY_LABEL.get(p, p)}: {cnt}")
        lines.append("")

    if sites:
        lines.append("<b>Ваши сайты:</b>")
        for s in sites:
            lines.append(f"  • [{s['id']}] {s['name']} — каждые {s['interval_minutes']} мин.")
    else:
        lines.append("📭 Нет сайтов.\nДобавьте: <code>/monitor https://example.com</code>")

    lines.append(f"\n🌍 Система: {global_stats['sites']} сайт(ов), {global_stats['subscribers']} подписчик(ов)")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_monitor(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_subscribed(user.id):
        await update.message.reply_text("⚠️ Сначала подпишитесь: /subscribe")
        return
    if not ctx.args:
        await update.message.reply_text(
            "📎 Укажите URL:\n<code>/monitor https://example.com</code>", parse_mode="HTML"
        )
        return

    url = ctx.args[0].strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url

    msg = await update.message.reply_text(
        f"🔍 Анализирую <b>{url}</b>...\n<i>ИИ подбирает настройки</i>", parse_mode="HTML"
    )

    try:
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"}
        resp = httpx.get(url, headers=headers, timeout=20, follow_redirects=True)
        resp.raise_for_status()
        html = resp.text
    except Exception as e:
        await msg.edit_text(
            f"❌ Не удалось загрузить:\n<code>{e}</code>", parse_mode="HTML"
        )
        return

    setup = suggest_site_setup(url, html)
    name = ((" ".join(ctx.args[1:])) if len(ctx.args) > 1 else None) or setup.get("name") or url
    selector = setup.get("selector")
    interval = int(setup.get("interval") or 60)
    tip = setup.get("tip") or ""

    site_id = add_user_site(user.id, name, url, selector, interval)
    if site_id is None:
        await msg.edit_text(
            f"ℹ️ Сайт <b>{name}</b> уже отслеживается. /sites", parse_mode="HTML"
        )
        return

    selector_text = f"<code>{selector}</code>" if selector else "весь текст страницы"
    await msg.edit_text(
        f"✅ <b>Сайт добавлен!</b>\n\n"
        f"🌐 <b>{name}</b>\n🔗 {url}\n"
        f"🎯 Отслеживаю: {selector_text}\n"
        f"⏱ Каждые: {interval} мин."
        f"{chr(10) + chr(10) + '💡 ' + tip if tip else ''}\n\n"
        f"Уведомления будут приходить с кнопками 👍/👎 для обучения ИИ.",
        parse_mode="HTML",
    )
    log.info("Пользователь %s добавил сайт: %s (id=%s)", user.id, url, site_id)


async def cmd_sites(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    sites = get_user_sites(user.id)
    if not sites:
        await update.message.reply_text(
            "📭 Нет сайтов.\nДобавьте: <code>/monitor https://example.com</code>",
            parse_mode="HTML",
        )
        return
    lines = ["🌐 <b>Ваши сайты:</b>\n"]
    for s in sites:
        sel = f"<code>{s['selector']}</code>" if s["selector"] else "весь текст"
        lines.append(f"[{s['id']}] <b>{s['name']}</b>\n   🔗 {s['url']}\n   🎯 {sel} | ⏱ {s['interval_minutes']} мин.\n")
    lines.append("Удалить: <code>/remove [id]</code>")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_remove(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not ctx.args:
        await update.message.reply_text(
            "❓ Укажите ID: <code>/remove 1</code> (смотрите /sites)", parse_mode="HTML"
        )
        return
    try:
        site_id = int(ctx.args[0])
    except ValueError:
        await update.message.reply_text("❌ ID должен быть числом.")
        return
    removed = remove_user_site(user.id, site_id)
    text = f"✅ Сайт #{site_id} удалён." if removed else f"❌ Сайт #{site_id} не найден."
    await update.message.reply_text(text)


async def cmd_prefs(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    prefs = get_user_prefs(user.id)
    min_priority = prefs.get("min_priority", "низкий")
    interests = prefs.get("interests", "не указаны")
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("🔴 Только важные", callback_data="pref_priority_высокий"),
        InlineKeyboardButton("🟡 Средние+", callback_data="pref_priority_средний"),
        InlineKeyboardButton("🟢 Все", callback_data="pref_priority_низкий"),
    ]])
    current_emoji = PRIORITY_EMOJI.get(min_priority, "🟢")
    await update.message.reply_text(
        f"⚙️ <b>Настройки</b>\n\n"
        f"Минимальный приоритет: {current_emoji} <b>{PRIORITY_LABEL.get(min_priority, min_priority)}</b>\n"
        f"Интересы: <i>{interests}</i>\n\n"
        f"Выберите минимальный приоритет:",
        parse_mode="HTML",
        reply_markup=keyboard,
    )


async def callback_prefs(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = update.effective_user
    if query.data.startswith("pref_priority_"):
        priority = query.data.replace("pref_priority_", "")
        prefs = get_user_prefs(user.id)
        prefs["min_priority"] = priority
        update_user_prefs(user.id, prefs)
        emoji = PRIORITY_EMOJI.get(priority, "")
        await query.edit_message_text(
            f"✅ Сохранено: {emoji} <b>{PRIORITY_LABEL.get(priority, priority)}</b>\n\n"
            f"Укажите интересы: <code>/interests SWGOH персонажи патчи</code>",
            parse_mode="HTML",
        )


async def cmd_interests(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not ctx.args:
        prefs = get_user_prefs(user.id)
        current = prefs.get("interests", "не указаны")
        await update.message.reply_text(
            f"💡 <b>Интересы:</b> <i>{current}</i>\n\n"
            f"Задайте: <code>/interests SWGOH патчи новые персонажи</code>",
            parse_mode="HTML",
        )
        return
    interests = " ".join(ctx.args)
    prefs = get_user_prefs(user.id)
    prefs["interests"] = interests
    update_user_prefs(user.id, prefs)
    await update.message.reply_text(
        f"✅ Интересы сохранены: <i>{interests}</i>\nИИ учтёт их при анализе.", parse_mode="HTML"
    )


async def cmd_mute(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Заглушает или разглушает категорию уведомлений."""
    user = update.effective_user
    profile = get_user_feedback_profile(user.id)
    muted = profile.get("muted_categories", [])

    if not ctx.args:
        cats_list = "\n".join(
            f"  {'🔕' if c in muted else '🔔'} {CATEGORY_EMOJI.get(c, '•')} {c}" for c in ALL_CATEGORIES
        )
        await update.message.reply_text(
            f"🔕 <b>Управление категориями</b>\n\n{cats_list}\n\n"
            f"Заглушить: <code>/mute патч</code>\n"
            f"Разглушить: <code>/mute патч</code> (повторно)",
            parse_mode="HTML",
        )
        return

    category = ctx.args[0].lower().strip()
    if category not in ALL_CATEGORIES:
        await update.message.reply_text(
            f"❓ Категория <b>{category}</b> не найдена.\n"
            f"Доступные: {', '.join(ALL_CATEGORIES)}",
            parse_mode="HTML",
        )
        return

    emoji = CATEGORY_EMOJI.get(category, "📋")
    if category in muted:
        unmute_category(user.id, category)
        await update.message.reply_text(f"🔔 {emoji} Категория <b>{category}</b> разглушена.", parse_mode="HTML")
    else:
        mute_category(user.id, category)
        await update.message.reply_text(f"🔕 {emoji} Категория <b>{category}</b> заглушена.", parse_mode="HTML")


async def cmd_recommendations(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = await update.message.reply_text("🤖 <i>ИИ анализирует...</i>", parse_mode="HTML")
    sites = get_user_sites(user.id)
    stats = get_notification_stats(user.id)
    profile = get_user_feedback_profile(user.id)
    recs = generate_monitoring_recommendations(sites, stats, profile)
    if recs:
        await msg.edit_text(f"💡 <b>ИИ-рекомендации:</b>\n\n{recs}", parse_mode="HTML")
    else:
        await msg.edit_text("💡 Добавьте сайты и оцените несколько уведомлений — тогда ИИ даст персональные советы.")


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📖 <b>Справка</b>\n\n"
        "<b>Подписка:</b>\n"
        "/subscribe — подписаться\n"
        "/unsubscribe — отписаться\n\n"
        "<b>Мониторинг:</b>\n"
        "/monitor [url] — добавить сайт\n"
        "/sites — список сайтов\n"
        "/remove [id] — удалить сайт\n\n"
        "<b>Статистика и обучение:</b>\n"
        "/status — статус и статистика\n"
        "/profile — что ИИ узнал обо мне\n"
        "/recommendations — ИИ-советы\n\n"
        "<b>Настройки:</b>\n"
        "/prefs — минимальный приоритет\n"
        "/interests [тема] — мои интересы\n"
        "/mute [категория] — заглушить тип\n\n"
        "<b>Как работает обучение:</b>\n"
        "Оценивайте уведомления кнопками 👍/👎\n"
        "ИИ адаптирует фильтрацию под ваши предпочтения\n"
        "Чем больше оценок — тем точнее результат\n\n"
        "<b>Приоритеты:</b>\n"
        "🔴 Высокий — патчи, персонажи, срочные новости\n"
        "🟡 Средний — обновления контента\n"
        "🟢 Низкий — мелкие изменения",
        parse_mode="HTML",
    )


def build_application(token: str) -> Application:
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("subscribe", cmd_subscribe))
    app.add_handler(CommandHandler("unsubscribe", cmd_unsubscribe))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("monitor", cmd_monitor))
    app.add_handler(CommandHandler("sites", cmd_sites))
    app.add_handler(CommandHandler("remove", cmd_remove))
    app.add_handler(CommandHandler("prefs", cmd_prefs))
    app.add_handler(CommandHandler("interests", cmd_interests))
    app.add_handler(CommandHandler("mute", cmd_mute))
    app.add_handler(CommandHandler("profile", cmd_profile))
    app.add_handler(CommandHandler("recommendations", cmd_recommendations))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CallbackQueryHandler(callback_unsubscribe, pattern="^unsubscribe_"))
    app.add_handler(CallbackQueryHandler(callback_prefs, pattern="^pref_"))
    app.add_handler(CallbackQueryHandler(callback_feedback, pattern="^fb_"))
    return app
