import os
import sys
import hashlib
import logging
import asyncio
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv
from bs4 import BeautifulSoup
import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from telegram import Bot, InlineKeyboardMarkup
from telegram.error import TelegramError
from telegram.ext import Application

from database import (
    init_db, get_all_active_sites, get_snapshot, save_snapshot,
    log_notification, get_user_prefs, is_subscribed,
    add_pending_notification, get_pending_notifications,
    get_all_pending_user_ids, clear_pending_notifications,
    get_user_feedback_profile,
)
from ai_analyzer import (
    analyze_change, personalize_notification,
    build_digest, PRIORITY_ORDER,
)
from bot import build_application, feedback_keyboard

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")

CATEGORY_EMOJI = {
    "новости": "📰", "обновление": "🔄", "ошибка": "❌",
    "акция": "🎁", "персонаж": "⚔️", "патч": "🛠️",
    "обсуждение": "💬", "общее": "📋",
}
PRIORITY_EMOJI = {"высокий": "🔴", "средний": "🟡", "низкий": "🟢"}
PRIORITY_LABEL = {"высокий": "Высокий", "средний": "Средний", "низкий": "Низкий"}
PRIORITY_ORDER_MAP = {"высокий": 3, "средний": 2, "низкий": 1}

DIGEST_INTERVAL_MINUTES = 15


def fetch_page(url: str, timeout: int = 30) -> str | None:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"
    }
    try:
        resp = httpx.get(url, headers=headers, timeout=timeout, follow_redirects=True)
        resp.raise_for_status()
        return resp.text
    except httpx.HTTPStatusError as e:
        log.error("HTTP %s для %s", e.response.status_code, url)
    except httpx.RequestError as e:
        log.error("Ошибка запроса к %s: %s", url, e)
    return None


def extract_text(html: str, selector: str | None) -> str:
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "meta", "link"]):
        tag.decompose()
    if selector:
        targets = soup.select(selector)
        if targets:
            return "\n".join(t.get_text(separator="\n", strip=True) for t in targets)
        log.warning("Селектор '%s' не нашёл элементов", selector)
    return soup.get_text(separator="\n", strip=True)


def compute_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


async def send_telegram(bot: Bot, user_id: int, message: str,
                        keyboard: InlineKeyboardMarkup | None = None) -> int | None:
    """Отправляет сообщение и возвращает telegram message_id."""
    try:
        msg = await bot.send_message(
            chat_id=user_id,
            text=message,
            parse_mode="HTML",
            reply_markup=keyboard,
        )
        log.info("Уведомление → user_id=%s msg_id=%s", user_id, msg.message_id)
        return msg.message_id
    except TelegramError as e:
        log.error("Ошибка отправки user_id=%s: %s", user_id, e)
        return None


def build_single_notification(analysis: dict, site: dict, personal_note: str) -> str:
    """Собирает текст уведомления об одном изменении."""
    priority = analysis.get("priority", "средний")
    category = analysis.get("category", "общее")
    headline = analysis.get("headline", "Изменение")
    summary = analysis.get("summary", "")
    recommendations = analysis.get("recommendations", "")

    p_emoji = PRIORITY_EMOJI.get(priority, "🔔")
    c_emoji = CATEGORY_EMOJI.get(category, "📋")

    lines = [
        f"{p_emoji} <b>{headline}</b>",
        "",
        f"{c_emoji} Категория: <b>{category.capitalize()}</b>",
        f"📌 Сайт: <b>{site['name']}</b>",
        f"🔗 {site['url']}",
        f"⏰ {datetime.now().strftime('%d.%m.%Y %H:%M')}",
        f"📊 Приоритет: <b>{PRIORITY_LABEL.get(priority, priority)}</b>",
    ]
    if summary:
        lines += ["", "📝 <b>Что изменилось:</b>", summary]
    if recommendations:
        lines += ["", "💡 <b>Рекомендация:</b>", recommendations]
    if personal_note:
        lines += ["", f"🤖 {personal_note}"]
    return "\n".join(lines)


def build_digest_message(digest: dict) -> str:
    """Собирает текст дайджеста из нескольких изменений."""
    priority = digest.get("priority", "средний")
    headline = digest.get("headline", "Дайджест изменений")
    body = digest.get("body", "")
    recommendations = digest.get("recommendations", "")
    count = digest.get("grouped_count", 0)
    sites = digest.get("sites", [])

    p_emoji = PRIORITY_EMOJI.get(priority, "🔔")

    lines = [
        f"{p_emoji} <b>{headline}</b>",
        "",
        f"📦 Сгруппировано изменений: <b>{count}</b>",
        f"🌐 Сайт(ы): {', '.join(sites)}",
        f"⏰ {datetime.now().strftime('%d.%m.%Y %H:%M')}",
    ]
    if body:
        lines += ["", body]
    if recommendations:
        lines += ["", "💡 <b>Что сделать:</b>", recommendations]
    lines += ["", "<i>💡 Оцените дайджест, чтобы ИИ лучше понял ваши интересы.</i>"]
    return "\n".join(lines)


async def check_site(site: dict, bot: Bot):
    """Проверяет один сайт и либо отправляет сразу (высокий приоритет), либо добавляет в очередь."""
    site_id = site["id"]
    user_id = site["user_id"]
    name = site["name"]
    url = site["url"]
    selector = site.get("selector")

    log.info("Проверяю [%s] '%s' (user=%s)", site_id, name, user_id)

    html = fetch_page(url)
    if html is None:
        if is_subscribed(user_id):
            await send_telegram(
                bot, user_id,
                f"⚠️ <b>Ошибка доступа</b>\nСайт: <b>{name}</b>\nURL: {url}\nНе удалось загрузить.",
            )
        return

    new_text = extract_text(html, selector)
    new_hash = compute_hash(new_text)
    old_snapshot = get_snapshot(site_id)

    if old_snapshot is None:
        save_snapshot(site_id, new_hash, new_text)
        log.info("Первый снимок [%s] '%s'", site_id, name)
        if is_subscribed(user_id):
            await send_telegram(
                bot, user_id,
                f"✅ <b>Мониторинг запущен</b>\n"
                f"Сайт: <b>{name}</b>\nURL: {url}\n"
                f"Первый снимок сохранён. Буду уведомлять об изменениях.",
            )
        return

    if new_hash == old_snapshot["content_hash"]:
        log.info("Нет изменений: [%s] '%s'", site_id, name)
        return

    log.info("Изменения на [%s] '%s'! Запускаю ИИ-анализ...", site_id, name)

    if not is_subscribed(user_id):
        save_snapshot(site_id, new_hash, new_text)
        return

    user_prefs = get_user_prefs(user_id)
    feedback_profile = get_user_feedback_profile(user_id)

    analysis = analyze_change(
        name, url, old_snapshot["raw_text"], new_text,
        user_prefs, feedback_profile,
    )

    if not analysis.get("significant", True):
        log.info("ИИ: незначимые изменения на [%s], пропускаю", site_id)
        save_snapshot(site_id, new_hash, new_text)
        return

    priority = analysis.get("priority", "средний")
    category = analysis.get("category", "общее")
    min_priority = user_prefs.get("min_priority", "низкий")

    if PRIORITY_ORDER_MAP.get(priority, 1) < PRIORITY_ORDER_MAP.get(min_priority, 1):
        log.info("ИИ: приоритет '%s' ниже минимума '%s', пропускаю", priority, min_priority)
        save_snapshot(site_id, new_hash, new_text)
        return

    headline = analysis.get("headline", "")
    summary = analysis.get("summary", "")
    recommendations = analysis.get("recommendations", "")

    save_snapshot(site_id, new_hash, new_text)

    if priority == "высокий":
        personal_note = personalize_notification(analysis, user_prefs, feedback_profile)
        message = build_single_notification(analysis, site, personal_note)
        notif_id = log_notification(user_id, site_id, priority, category, headline, summary)
        keyboard = feedback_keyboard(notif_id)
        tg_msg_id = await send_telegram(bot, user_id, message, keyboard)
        if tg_msg_id:
            from database import get_conn
            conn = get_conn()
            conn.execute("UPDATE notification_history SET tg_message_id=? WHERE id=?", (tg_msg_id, notif_id))
            conn.commit()
            conn.close()
        log.info("🔴 НЕМЕДЛЕННО отправлен [%s] '%s'", site_id, name)
    else:
        add_pending_notification(
            user_id, site_id, name, url,
            priority, category, headline, summary, recommendations,
        )
        log.info("%s Добавлено в очередь дайджеста [%s] '%s'",
                 PRIORITY_EMOJI.get(priority, "•"), site_id, name)


async def send_digests(bot: Bot):
    """Группирует накопленные уведомления и отправляет дайджесты пользователям."""
    user_ids = get_all_pending_user_ids()
    if not user_ids:
        return

    log.info("Формирую дайджесты для %d пользователей...", len(user_ids))

    for user_id in user_ids:
        if not is_subscribed(user_id):
            clear_pending_notifications(user_id)
            continue

        pending = get_pending_notifications(user_id)
        if not pending:
            continue

        user_prefs = get_user_prefs(user_id)
        feedback_profile = get_user_feedback_profile(user_id)

        if len(pending) == 1:
            p = pending[0]
            site = {"id": p["site_id"], "name": p["site_name"], "url": p["site_url"]}
            analysis = {
                "priority": p["priority"], "category": p["category"],
                "headline": p["headline"], "summary": p["summary"],
                "recommendations": p.get("recommendations", ""),
            }
            personal_note = personalize_notification(analysis, user_prefs, feedback_profile)
            message = build_single_notification(analysis, site, personal_note)
            notif_id = log_notification(
                user_id, p["site_id"], p["priority"], p["category"],
                p["headline"], p["summary"],
            )
            keyboard = feedback_keyboard(notif_id)
            tg_msg_id = await send_telegram(bot, user_id, message, keyboard)
            if tg_msg_id:
                from database import get_conn
                conn = get_conn()
                conn.execute("UPDATE notification_history SET tg_message_id=? WHERE id=?", (tg_msg_id, notif_id))
                conn.commit()
                conn.close()
        else:
            digest = build_digest(pending, user_prefs, feedback_profile)
            message = build_digest_message(digest)
            top_priority = digest["priority"]
            sites_str = ", ".join(digest["sites"])
            notif_id = log_notification(
                user_id,
                pending[0]["site_id"],
                top_priority,
                "дайджест",
                digest["headline"],
                digest.get("body", ""),
            )
            keyboard = feedback_keyboard(notif_id)
            tg_msg_id = await send_telegram(bot, user_id, message, keyboard)
            if tg_msg_id:
                from database import get_conn
                conn = get_conn()
                conn.execute("UPDATE notification_history SET tg_message_id=? WHERE id=?", (tg_msg_id, notif_id))
                conn.commit()
                conn.close()
            log.info("Дайджест отправлен user=%s: %d изменений, приоритет=%s",
                     user_id, len(pending), top_priority)

        clear_pending_notifications(user_id)


async def monitor_loop(token: str):
    """Планировщик: проверяет сайты по расписанию, отправляет дайджесты."""
    bot = Bot(token=token)
    scheduler = AsyncIOScheduler()

    async def sync_site_jobs():
        """Добавляет задания для новых сайтов."""
        sites = get_all_active_sites()
        for site in sites:
            job_id = f"site_{site['id']}"
            if not scheduler.get_job(job_id):
                interval = site.get("interval_minutes", 60)
                scheduler.add_job(
                    check_site,
                    trigger="interval",
                    minutes=interval,
                    args=[site, bot],
                    id=job_id,
                    next_run_time=datetime.now(),
                )
                log.info("Запланирован [%s] '%s' каждые %d мин.", site["id"], site["name"], interval)

    scheduler.add_job(
        sync_site_jobs, trigger="interval", minutes=1, next_run_time=datetime.now()
    )
    scheduler.add_job(
        send_digests,
        trigger="interval",
        minutes=DIGEST_INTERVAL_MINUTES,
        args=[bot],
        id="digest_sender",
        next_run_time=datetime.now(),
    )

    scheduler.start()
    log.info("Планировщик запущен (дайджесты каждые %d мин.)", DIGEST_INTERVAL_MINUTES)

    try:
        while True:
            await asyncio.sleep(1)
    finally:
        scheduler.shutdown()


def migrate_from_config():
    """Импортирует сайты из config.yaml в БД для администратора."""
    import yaml
    from database import add_subscriber, add_user_site, is_subscribed

    config_path = Path(__file__).parent / "config.yaml"
    if not config_path.exists():
        return

    admin_id_str = os.getenv("TELEGRAM_CHAT_ID", "")
    try:
        admin_id = int(admin_id_str)
    except ValueError:
        return

    with open(config_path, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f) or {}

    sites = config.get("sites", [])
    if not sites:
        return

    if not is_subscribed(admin_id):
        add_subscriber(admin_id, "admin", "Admin")
        log.info("Администратор (id=%s) зарегистрирован", admin_id)

    for s in sites:
        site_id = add_user_site(
            user_id=admin_id,
            name=s.get("name", s["url"]),
            url=s["url"],
            selector=s.get("selector"),
            interval=s.get("interval_minutes", 60),
        )
        if site_id:
            log.info("Мигрирован сайт '%s' → id=%s", s.get("name"), site_id)


async def main():
    if not TELEGRAM_TOKEN:
        log.error("TELEGRAM_BOT_TOKEN не задан")
        sys.exit(1)

    init_db()
    migrate_from_config()
    log.info("База данных инициализирована")

    if os.getenv("AI_INTEGRATIONS_OPENAI_BASE_URL"):
        log.info("ИИ-анализ активен (gpt-5-mini via Replit AI Integrations)")
    else:
        log.warning("ИИ-анализ недоступен: AI_INTEGRATIONS_OPENAI_BASE_URL не задан")

    app: Application = build_application(TELEGRAM_TOKEN)

    await app.initialize()
    await app.start()
    await app.updater.start_polling(drop_pending_updates=True)
    log.info("Telegram бот запущен")

    await monitor_loop(TELEGRAM_TOKEN)

    await app.updater.stop()
    await app.stop()
    await app.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
