import os
import json
import difflib
import logging
from openai import OpenAI

log = logging.getLogger(__name__)

_client: OpenAI | None = None

PRIORITY_ORDER = {"высокий": 3, "средний": 2, "низкий": 1}


def get_client() -> OpenAI | None:
    global _client
    if _client is None:
        base_url = os.getenv("AI_INTEGRATIONS_OPENAI_BASE_URL")
        api_key = os.getenv("AI_INTEGRATIONS_OPENAI_API_KEY")
        if base_url and api_key:
            _client = OpenAI(base_url=base_url, api_key=api_key)
    return _client


def _call_ai(prompt: str, fallback: any = None) -> str | None:
    client = get_client()
    if not client:
        return None
    try:
        resp = client.chat.completions.create(
            model="gpt-5-mini",
            max_completion_tokens=8192,
            messages=[{"role": "user", "content": prompt}],
        )
        return resp.choices[0].message.content.strip()
    except Exception as e:
        log.error("Ошибка ИИ-запроса: %s", e)
        return None


def build_diff(old_text: str, new_text: str, max_length: int = 3000) -> str:
    old_lines = old_text.splitlines(keepends=True)
    new_lines = new_text.splitlines(keepends=True)
    diff_lines = list(difflib.unified_diff(old_lines, new_lines, lineterm="", n=2))
    if not diff_lines:
        return ""
    diff_str = "".join(diff_lines)
    if len(diff_str) > max_length:
        diff_str = diff_str[:max_length] + "\n…(обрезано)"
    return diff_str


def _build_feedback_context(feedback_profile: dict) -> str:
    """Строит текстовое описание предпочтений пользователя для промпта."""
    if not feedback_profile:
        return ""

    lines = []
    liked_cats = feedback_profile.get("liked_categories", {})
    disliked_cats = feedback_profile.get("disliked_categories", {})
    muted = feedback_profile.get("muted_categories", [])
    like_rate = feedback_profile.get("like_rate")

    if liked_cats:
        top = sorted(liked_cats.items(), key=lambda x: -x[1])[:3]
        lines.append("Пользователь ставил 👍 уведомлениям категорий: " +
                     ", ".join(f"{cat}({cnt})" for cat, cnt in top))
    if disliked_cats:
        top = sorted(disliked_cats.items(), key=lambda x: -x[1])[:3]
        lines.append("Пользователь ставил 👎 уведомлениям категорий: " +
                     ", ".join(f"{cat}({cnt})" for cat, cnt in top))
    if muted:
        lines.append(f"Пользователь заглушил категории: {', '.join(muted)}")
    if like_rate is not None:
        lines.append(f"Общий рейтинг одобрения: {int(like_rate * 100)}%")

    return "\n".join(lines) if lines else ""


def analyze_change(site_name: str, url: str, old_text: str, new_text: str,
                   user_prefs: dict, feedback_profile: dict | None = None) -> dict:
    diff = build_diff(old_text, new_text)
    if not diff:
        return {
            "significant": False, "priority": "низкий", "summary": "",
            "headline": "", "category": "none", "recommendations": "",
        }

    client = get_client()
    if not client:
        log.warning("ИИ не настроен, базовый режим")
        return {
            "significant": True, "priority": "средний",
            "headline": f"Изменение на {site_name}",
            "summary": "Обнаружены изменения (ИИ-анализ недоступен).",
            "category": "общее", "recommendations": "",
        }

    interests = user_prefs.get("interests", "")
    fb_ctx = _build_feedback_context(feedback_profile or {})

    context_parts = []
    if interests:
        context_parts.append(f"Интересы пользователя: {interests}")
    if fb_ctx:
        context_parts.append(f"История предпочтений:\n{fb_ctx}")

    context_block = ("\n\nКОНТЕКСТ ПОЛЬЗОВАТЕЛЯ:\n" + "\n".join(context_parts)) if context_parts else ""

    liked_cats = (feedback_profile or {}).get("liked_categories", {})
    disliked_cats = (feedback_profile or {}).get("disliked_categories", {})
    adaptation_hint = ""
    if liked_cats or disliked_cats:
        adaptation_hint = (
            "\n\nАДАПТАЦИЯ ПРИОРИТЕТА:\n"
            "- Если категория часто получает 👍, смещай priority к 'высокий'\n"
            "- Если категория часто получает 👎, смещай priority к 'низкий'\n"
            "- Если пользователь заглушил категорию — significant=false"
        )

    prompt = f"""Ты аналитик изменений на веб-сайтах. Ответь ТОЛЬКО JSON без markdown.

Сайт: {site_name}
URL: {url}{context_block}

Изменения (unified diff):
{diff}
{adaptation_hint}

Верни JSON строго в формате:
{{
  "significant": true/false,
  "priority": "высокий"/"средний"/"низкий",
  "category": "новости"/"обновление"/"ошибка"/"акция"/"персонаж"/"патч"/"обсуждение"/"общее",
  "headline": "Заголовок одной строкой (до 80 символов)",
  "summary": "2-3 предложения: что изменилось и почему важно для пользователя",
  "recommendations": "Краткий совет пользователю или пустая строка"
}}

Общие правила:
- significant=false если: реклама, счётчики посещений, технические ID, timestamp, нет реального контента
- priority=высокий: патчи игры, новые персонажи, срочные новости, баги/фиксы, важные события
- priority=средний: обновления контента, новые обсуждения, анонсы
- priority=низкий: мелкие правки, косметические изменения, малозначимые обновления"""

    try:
        raw = _call_ai(prompt)
        if not raw:
            raise ValueError("Пустой ответ ИИ")
        result = json.loads(raw)
        result.setdefault("significant", True)
        result.setdefault("priority", "средний")
        result.setdefault("category", "общее")
        result.setdefault("headline", "Изменение")
        result.setdefault("summary", "")
        result.setdefault("recommendations", "")

        muted = (feedback_profile or {}).get("muted_categories", [])
        if result.get("category") in muted:
            result["significant"] = False
            log.info("Категория '%s' заглушена пользователем", result.get("category"))

        log.info("ИИ-анализ: приоритет=%s значимо=%s категория=%s",
                 result["priority"], result["significant"], result["category"])
        return result
    except Exception as e:
        log.error("Ошибка ИИ-анализа: %s", e)
        return {
            "significant": True, "priority": "средний", "category": "общее",
            "headline": f"Изменение на {site_name}",
            "summary": "Обнаружены изменения (ИИ-анализ временно недоступен).",
            "recommendations": "",
        }


def personalize_notification(analysis: dict, user_prefs: dict,
                              feedback_profile: dict | None = None) -> str:
    """Генерирует персональный постскриптум к уведомлению."""
    client = get_client()
    if not client or not analysis.get("summary"):
        return ""

    interests = user_prefs.get("interests", "")
    first_name = user_prefs.get("first_name", "")
    fb_ctx = _build_feedback_context(feedback_profile or {})

    if not interests and not fb_ctx:
        return ""

    context = []
    if first_name:
        context.append(f"Имя пользователя: {first_name}")
    if interests:
        context.append(f"Его интересы: {interests}")
    if fb_ctx:
        context.append(f"История предпочтений:\n{fb_ctx}")

    prompt = f"""Создай короткий персональный комментарий к уведомлению.

{chr(10).join(context)}

Анализ изменения: {analysis.get('summary', '')}
Категория: {analysis.get('category', '')}
Рекомендация ИИ: {analysis.get('recommendations', '')}

Напиши 1-2 предложения на русском языке:
- Если есть имя, обратись к пользователю лично
- Объясни почему это изменение важно именно для него (исходя из его интересов и того что он лайкал)
- Если нет совпадений с интересами — одно общее ободряющее предложение
Только текст, никаких смайликов в начале, без markdown."""

    result = _call_ai(prompt)
    return result or ""


def build_digest(pending: list[dict], user_prefs: dict,
                 feedback_profile: dict | None = None) -> dict:
    """
    Группирует несколько ожидающих уведомлений в единый дайджест.
    Возвращает dict с ключами: headline, body, priority, grouped_count, sites.
    """
    client = get_client()

    if len(pending) == 1:
        p = pending[0]
        return {
            "headline": p["headline"],
            "body": p["summary"],
            "priority": p["priority"],
            "grouped_count": 1,
            "sites": [p["site_name"]],
            "recommendations": p.get("recommendations", ""),
        }

    by_site: dict[str, list] = {}
    by_category: dict[str, list] = {}
    for item in pending:
        by_site.setdefault(item["site_name"], []).append(item)
        by_category.setdefault(item["category"], []).append(item)

    max_priority = max(pending, key=lambda x: PRIORITY_ORDER.get(x["priority"], 0))["priority"]

    if not client:
        site_list = list(by_site.keys())
        summary_lines = []
        for item in pending[:5]:
            summary_lines.append(f"• [{item['site_name']}] {item['headline']}")
        return {
            "headline": f"Дайджест: {len(pending)} изменений на {len(by_site)} сайт(ах)",
            "body": "\n".join(summary_lines),
            "priority": max_priority,
            "grouped_count": len(pending),
            "sites": site_list,
            "recommendations": "",
        }

    items_json = json.dumps([
        {
            "site": p["site_name"],
            "category": p["category"],
            "priority": p["priority"],
            "headline": p["headline"],
            "summary": p["summary"],
        }
        for p in pending
    ], ensure_ascii=False)

    interests = user_prefs.get("interests", "")
    fb_ctx = _build_feedback_context(feedback_profile or {})

    context_parts = []
    if interests:
        context_parts.append(f"Интересы: {interests}")
    if fb_ctx:
        context_parts.append(fb_ctx)
    context_block = ("\n" + "\n".join(context_parts)) if context_parts else ""

    prompt = f"""Сгруппируй и объедини {len(pending)} уведомлений об изменениях на сайтах в один умный дайджест.{context_block}

Входные данные (JSON):
{items_json}

Правила группировки:
- Объединяй похожие по теме/категории изменения в один блок
- Выдели самые важные (высокий приоритет) первыми
- Если пользователь часто лайкает определённые категории — упоминай их подробнее
- Дайджест должен читаться легко, как сводка новостей

Верни ТОЛЬКО JSON без markdown:
{{
  "headline": "Заголовок дайджеста (до 80 символов)",
  "body": "Структурированный текст дайджеста (3-7 строк, можно разбить по сайтам или темам)",
  "recommendations": "1-2 действия которые стоит предпринять или пустая строка"
}}"""

    try:
        raw = _call_ai(prompt)
        if not raw:
            raise ValueError("Пустой ответ")
        result = json.loads(raw)
        return {
            "headline": result.get("headline", f"Дайджест: {len(pending)} изменений"),
            "body": result.get("body", ""),
            "priority": max_priority,
            "grouped_count": len(pending),
            "sites": list(by_site.keys()),
            "recommendations": result.get("recommendations", ""),
        }
    except Exception as e:
        log.error("Ошибка группировки дайджеста: %s", e)
        lines = [f"• [{p['site_name']}] {p['headline']}" for p in pending[:6]]
        return {
            "headline": f"Дайджест: {len(pending)} изменений",
            "body": "\n".join(lines),
            "priority": max_priority,
            "grouped_count": len(pending),
            "sites": list(by_site.keys()),
            "recommendations": "",
        }


def suggest_site_setup(url: str, html_sample: str) -> dict:
    """Предлагает настройки мониторинга для нового сайта."""
    prompt = f"""Ты помогаешь настроить мониторинг сайта.
URL: {url}
HTML (фрагмент, первые 3000 символов):
{html_sample[:3000]}

Верни ТОЛЬКО JSON без markdown:
{{
  "name": "Короткое название сайта",
  "selector": "CSS-селектор для отслеживания (article/main/.content/null если весь текст)",
  "interval": 30 или 60 или 120,
  "tip": "Короткий совет что будет отслеживаться"
}}"""

    raw = _call_ai(prompt)
    if not raw:
        return {"name": url, "selector": None, "interval": 60, "tip": ""}
    try:
        result = json.loads(raw)
        result.setdefault("name", url)
        result.setdefault("selector", None)
        result.setdefault("interval", 60)
        result.setdefault("tip", "")
        return result
    except Exception as e:
        log.error("Ошибка анализа сайта: %s", e)
        return {"name": url, "selector": None, "interval": 60, "tip": ""}


def generate_monitoring_recommendations(sites: list[dict], stats: dict,
                                        feedback_profile: dict | None = None) -> str:
    """Генерирует рекомендации по настройке мониторинга."""
    sites_summary = "\n".join(
        f"- {s['name']} ({s['url']}, каждые {s['interval_minutes']} мин)" for s in sites
    )
    fb_ctx = _build_feedback_context(feedback_profile or {})

    fb_block = ("Профиль предпочтений:\n" + fb_ctx) if fb_ctx else ""

    prompt = f"""Пользователь мониторит следующие сайты:
{sites_summary or 'Нет сайтов'}

Статистика: {json.dumps(stats, ensure_ascii=False)}
{fb_block}

Дай 2-3 конкретные персонализированные рекомендации на русском языке:
- Учитывай что пользователь лайкает/дизлайкает
- Предлагай конкретные действия (изменить интервал, добавить сайт, настроить приоритет)
Нумерованный список, без заголовков markdown."""

    return _call_ai(prompt) or ""


def analyze_feedback_insights(feedback_profile: dict, first_name: str) -> str:
    """Объясняет пользователю что ИИ узнал о его предпочтениях."""
    total = feedback_profile.get("total_liked", 0) + feedback_profile.get("total_disliked", 0)
    if total < 3:
        return ""

    fb_ctx = _build_feedback_context(feedback_profile)

    prompt = f"""На основе поведения пользователя {first_name or 'пользователь'} объясни что ИИ узнал о его предпочтениях.

Данные:
{fb_ctx}
Всего оценок: {total} (👍 {feedback_profile.get('total_liked', 0)}, 👎 {feedback_profile.get('total_disliked', 0)})

Напиши 3-5 выводов на русском языке в виде нумерованного списка:
- Что интересует пользователя больше всего
- Что его раздражает или неинтересно
- Как система адаптировала фильтрацию
Тон: дружелюбный, конкретный. Без markdown-заголовков."""

    return _call_ai(prompt) or ""
