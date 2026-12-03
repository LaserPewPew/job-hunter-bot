import datetime
import html
import io
import json
import logging
import os
import re
import shlex
from typing import List, Tuple

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config_manager import ConfigManager, parse_workday_url
from models import DEFAULT_SOURCES, SearchPreset
from providers import run_aggregation, validate_workday_board

load_dotenv()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("job_bot")

cfg = ConfigManager()

ATS_ONLY_SOURCES = [
    "workday",
    "microsoft",
    "amazon",
    "greenhouse",
    "lever",
    "smartrecruiters",
    "ashby",
]


def esc(val: object) -> str:
    return html.escape(str(val), quote=True)


def get_allowed_users() -> set[int]:
    raw = os.getenv("ALLOWED_USER_IDS", "").strip()
    if not raw:
        return set()
    result = set()
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            result.add(int(part))
    return result


def is_authorized(user_id: int) -> bool:
    allowed = get_allowed_users()
    return not allowed or user_id in allowed


def parse_kv_args(text: str) -> dict:
    """
    Parses strings like:
    keywords="python, backend" exclude="senior, php" locations="remote, europe" remote_only=true only_new=true
    """
    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = text.split()

    parsed = {}
    free_words = []
    for tok in tokens:
        if "=" in tok:
            k, v = tok.split("=", 1)
            k = k.strip().lower()
            v = v.strip()
            if k in ("keywords", "kw", "q", "query"):
                parsed["keywords"] = [x.strip() for x in v.split(",") if x.strip()]
            elif k in ("exclude", "ex", "stop", "stopwords"):
                parsed["exclude"] = [x.strip() for x in v.split(",") if x.strip()]
            elif k in ("locations", "loc", "location"):
                parsed["locations"] = [x.strip() for x in v.split(",") if x.strip()]
            elif k in ("sources", "src"):
                parsed["sources"] = [x.strip() for x in v.split(",") if x.strip()]
            elif k in ("remote_only", "remote"):
                parsed["remote_only"] = v.lower() in ("1", "true", "yes", "y", "да")
            elif k in ("only_new", "new"):
                parsed["only_new"] = v.lower() in ("1", "true", "yes", "y", "да")
        else:
            free_words.append(tok)

    if free_words and "keywords" not in parsed:
        parsed["keywords"] = [
            x.strip() for x in " ".join(free_words).split(",") if x.strip()
        ]
    return parsed


def _parse_list_input(text: str) -> List[str]:
    cleaned = text.strip()
    if cleaned.lower() in ("-", "clear", "none", "пусто", "очистить", "удалить"):
        return []
    parts = re.split(r"[,\n;]+", cleaned)
    return [p.strip() for p in parts if p.strip()]


def _sanitize_preset_name(raw: str) -> str:
    name = re.sub(r"\s+", "_", raw.strip().lower())
    name = re.sub(r"[^a-z0-9а-яё_-]", "", name)
    return name[:32]


# ---------------------------------------------------------------------------
# Keyboards & View Builders
# ---------------------------------------------------------------------------


def build_presets_keyboard() -> InlineKeyboardMarkup:
    presets = cfg.get_presets()
    buttons = []
    for name in presets.keys():
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f"🚀 {name}", callback_data=f"run_preset:{name}"
                ),
                InlineKeyboardButton(
                    text="✏️ Настроить", callback_data=f"ed:{name}"
                ),
            ]
        )
    buttons.append(
        [
            InlineKeyboardButton(text="➕ Новый пресет", callback_data="ed_new"),
            InlineKeyboardButton(text="📥 config.yaml", callback_data="cfg_export"),
        ]
    )
    return InlineKeyboardMarkup(buttons)


def render_presets_overview() -> Tuple[str, InlineKeyboardMarkup]:
    presets = cfg.get_presets()
    if not presets:
        return (
            "🎛 <b>Пресеты не найдены.</b>\nСоздайте новый кнопкой ниже или через <code>/set_preset</code>.",
            build_presets_keyboard(),
        )

    lines = ["🎛 <b>Доступные пресеты поиска:</b>\n"]
    for name, p in presets.items():
        lines.append(
            f"🔹 <b>{esc(name)}</b>\n"
            f"   • keywords: <code>{esc(', '.join(p.keywords) or 'ANY')}</code>\n"
            f"   • exclude: <code>{esc(', '.join(p.exclude) or 'NONE')}</code>\n"
            f"   • locations: <code>{esc(', '.join(p.locations) or 'WORLDWIDE')}</code>\n"
            f"   • sources: <code>{len(p.sources)}/{len(DEFAULT_SOURCES)}</code> | "
            f"remote: <code>{'да' if p.remote_only else 'нет'}</code> | "
            f"new: <code>{'да' if p.only_new else 'нет'}</code>"
        )
    lines.append("\nНажмите 🚀 для запуска или ✏️ для настройки:")
    return "\n".join(lines), build_presets_keyboard()


def render_preset_editor(preset: SearchPreset) -> Tuple[str, InlineKeyboardMarkup]:
    name = preset.name
    text = (
        f"⚙️ <b>Редактор пресета: {esc(name)}</b>\n\n"
        f"🔑 <b>Ключевые слова:</b>\n<code>{esc(', '.join(preset.keywords) or 'любые (без фильтра)')}</code>\n\n"
        f"🚫 <b>Стоп-слова:</b>\n<code>{esc(', '.join(preset.exclude) or 'нет')}</code>\n\n"
        f"📍 <b>Локации:</b>\n<code>{esc(', '.join(preset.locations) or 'весь мир')}</code>\n\n"
        f"🌐 <b>Источники ({len(preset.sources)}/{len(DEFAULT_SOURCES)}):</b>\n"
        f"<code>{esc(', '.join(preset.sources) or 'не выбраны')}</code>\n\n"
        f"🌍 <b>Только remote:</b> <code>{'Да' if preset.remote_only else 'Нет'}</code>\n"
        f"🆕 <b>Только новые:</b> <code>{'Да' if preset.only_new else 'Нет'}</code>"
    )
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(text="🔑 Keywords", callback_data=f"ef:kw:{name}"),
                InlineKeyboardButton(text="🚫 Exclude", callback_data=f"ef:ex:{name}"),
            ],
            [
                InlineKeyboardButton(text="📍 Locations", callback_data=f"ef:loc:{name}"),
                InlineKeyboardButton(
                    text=f"🌐 Источники ({len(preset.sources)})",
                    callback_data=f"es:{name}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"🌍 Remote only: {'✅' if preset.remote_only else '❌'}",
                    callback_data=f"et:rem:{name}",
                ),
                InlineKeyboardButton(
                    text=f"🆕 Only new: {'✅' if preset.only_new else '❌'}",
                    callback_data=f"et:new:{name}",
                ),
            ],
            [
                InlineKeyboardButton(text="🚀 Запустить", callback_data=f"run_preset:{name}"),
                InlineKeyboardButton(text="📋 Дублировать", callback_data=f"ec:{name}"),
            ],
            [
                InlineKeyboardButton(text="🗑 Удалить", callback_data=f"ed_del:{name}"),
                InlineKeyboardButton(text="⬅️ К пресетам", callback_data="ed_back"),
            ],
        ]
    )
    return text, kb


def render_sources_editor(preset: SearchPreset) -> Tuple[str, InlineKeyboardMarkup]:
    name = preset.name
    active = {s.lower() for s in preset.sources}
    text = (
        f"🌐 <b>Источники для пресета: {esc(name)}</b>\n\n"
        f"Включено: <b>{len(active)}</b> из <b>{len(DEFAULT_SOURCES)}</b>.\n"
        f"Нажимайте на кнопки, чтобы включать или отключать источники:"
    )
    rows = []
    row = []
    for idx, src in enumerate(DEFAULT_SOURCES):
        mark = "✅" if src in active else "❌"
        row.append(
            InlineKeyboardButton(
                text=f"{mark} {src}", callback_data=f"es_t:{idx}:{name}"
            )
        )
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    rows.append(
        [
            InlineKeyboardButton(text="✅ Включить все", callback_data=f"es_all:{name}"),
            InlineKeyboardButton(text="🏢 Только корп/ATS", callback_data=f"es_ats:{name}"),
        ]
    )
    rows.append([InlineKeyboardButton(text="⬅️ Назад к пресету", callback_data=f"ed:{name}")])
    return text, InlineKeyboardMarkup(rows)


async def _safe_edit(query, text: str, reply_markup: InlineKeyboardMarkup) -> None:
    try:
        await query.edit_message_text(
            text=text, parse_mode=ParseMode.HTML, reply_markup=reply_markup
        )
    except BadRequest as e:
        if "Message is not modified" not in str(e):
            raise


# ---------------------------------------------------------------------------
# Search Execution
# ---------------------------------------------------------------------------


async def execute_search_and_reply(target_message, preset: SearchPreset) -> None:
    status_msg = await target_message.reply_text(
        f"⏳ Собираю вакансии по пресету <b>{esc(preset.name)}</b>...\n"
        f"• Ключевые слова: <code>{esc(', '.join(preset.keywords) or 'все')}</code>\n"
        f"• Стоп-слова: <code>{esc(', '.join(preset.exclude) or 'нет')}</code>\n"
        f"• Локации: <code>{esc(', '.join(preset.locations) or 'весь мир')}</code>\n"
        f"• Только remote: <code>{'да' if preset.remote_only else 'нет'}</code> | "
        f"Только новые: <code>{'да' if preset.only_new else 'нет'}</code>",
        parse_mode=ParseMode.HTML,
    )

    try:
        companies = cfg.get_companies()
        matched_jobs, raw_counts, matched_counts = await run_aggregation(preset, companies)
        final_jobs, new_count = cfg.filter_and_mark_seen(
            matched_jobs, only_new=preset.only_new
        )

        total_scanned = sum(raw_counts.values())
        now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d_%H-%M")

        breakdown_lines = []
        for src in preset.sources:
            r_cnt = raw_counts.get(src, 0)
            m_cnt = matched_counts.get(src, 0)
            if r_cnt > 0 or m_cnt > 0:
                breakdown_lines.append(f"• <b>{esc(src)}</b>: {m_cnt}/{r_cnt}")

        summary_text = (
            f"✅ <b>Поиск завершён: {esc(preset.name)}</b>\n"
            f"📊 Проверено: <b>{total_scanned}</b> | Подошло: <b>{len(matched_jobs)}</b> | "
            f"Новых: <b>{new_count}</b> | В JSON: <b>{len(final_jobs)}</b>\n\n"
            f"🌐 <b>По источникам (подошло/проверено):</b>\n"
            + ("\n".join(breakdown_lines) if breakdown_lines else "• нет данных")
        )

        if final_jobs:
            header = "\n\n🔥 <b>Первые вакансии:</b>\n"
            if len(summary_text) + len(header) <= 1000:
                summary_text += header
                for idx, j in enumerate(final_jobs[:5], 1):
                    rem_badge = "🌍" if j.remote else "📍"
                    new_badge = "🆕 " if j.is_new else ""
                    line = (
                        f"{idx}. {new_badge}<a href=\"{esc(j.url)}\">{esc(j.title)}</a> — "
                        f"<b>{esc(j.company)}</b> ({rem_badge} {esc(j.location)}) [{esc(j.source)}]\n"
                    )
                    if len(summary_text) + len(line) <= 1000:
                        summary_text += line
                    else:
                        break

        payload = {
            "generated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "preset": preset.to_dict(),
            "stats": {
                "total_scanned": total_scanned,
                "total_matched": len(matched_jobs),
                "new_discovered": new_count,
                "returned_count": len(final_jobs),
                "by_source_scanned": raw_counts,
                "by_source_matched": matched_counts,
            },
            "jobs": [j.to_dict() for j in final_jobs],
        }

        json_bytes = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        filename = f"jobs_{preset.name}_{now_str}.json"
        file_obj = io.BytesIO(json_bytes)
        file_obj.name = filename

        try:
            await target_message.reply_document(
                document=file_obj,
                filename=filename,
                caption=summary_text,
                parse_mode=ParseMode.HTML,
            )
        except Exception as send_err:
            logger.warning(f"HTML reply_document failed ({send_err}), retrying plain text caption")
            file_obj.seek(0)
            plain_caption = (
                f"Поиск завершён: {preset.name}\n"
                f"Проверено: {total_scanned} | Подошло: {len(matched_jobs)} | "
                f"Новых: {new_count} | В JSON: {len(final_jobs)}"
            )
            await target_message.reply_document(
                document=file_obj,
                filename=filename,
                caption=plain_caption[:1024],
            )
    except Exception as e:
        logger.exception("Search execution failed")
        await target_message.reply_text(f"❌ Ошибка при выполнении поиска: {e}")
    finally:
        try:
            await status_msg.delete()
        except Exception:
            pass


async def send_config_yaml(target_message) -> None:
    raw = cfg.read_raw_yaml()
    if not raw:
        await target_message.reply_text("❌ Файл config.yaml пока не создан.")
        return
    file_obj = io.BytesIO(raw.encode("utf-8"))
    file_obj.name = "config.yaml"
    await target_message.reply_document(
        document=file_obj,
        filename="config.yaml",
        caption=(
            "📄 <b>Текущий config.yaml</b>\n\n"
            "Отредактируйте файл в любом редакторе и просто <b>отправьте его обратно в этот чат</b> — "
            "бот проверит синтаксис, сохранит бэкап (<code>config.yaml.bak</code>) и применит настройки.\n"
            "Если что-то пойдёт не так: /restore_config"
        ),
        parse_mode=ParseMode.HTML,
    )


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        await update.message.reply_text("⛔ Доступ ограничен.")
        return
    context.user_data.pop("pending_edit", None)

    text = (
        "👋 <b>Global Job Hunter Bot</b>\n"
        "Агрегатор вакансий (Workday, Microsoft, Amazon, Greenhouse, Lever, SmartRecruiters, Ashby, Startup.jobs, Remotive, Arbeitnow, RemoteOK, Himalayas).\n\n"
        "<b>Запуск и настройка пресетов:</b>\n"
        "• /presets — список пресетов с кнопками 🚀 запуска и ✏️ настройки\n"
        "• <code>/edit [имя_пресета]</code> — открыть интерактивный редактор пресета\n"
        "• <code>/run [имя_пресета]</code> — запуск поиска по пресету\n"
        "• <code>/search keywords=\"python, data\" locations=\"prague, brno, remote\"</code> — разовый поиск\n\n"
        "<b>Конфиг файлом (массовые правки):</b>\n"
        "• /export_config — скачать <code>config.yaml</code> (отправьте отредактированный файл обратно в чат, чтобы применить)\n"
        "• /restore_config — откатить <code>config.yaml</code> из последнего бэкапа\n\n"
        "<b>Текстовое управление пресетами (как раньше):</b>\n"
        "• <code>/set_preset my_role keywords=\"golang, rust\" exclude=\"intern\" locations=\"prague, remote\" only_new=true</code>\n"
        "• <code>/del_preset my_role</code> — удалить пресет\n\n"
        "<b>Управление компаниями:</b>\n"
        "• /companies — показать все отслеживаемые компании\n"
        "• <code>/add_company workday https://redhat.wd5.myworkdayjobs.com/en-US/Jobs Red Hat</code>\n"
        "• <code>/add_company greenhouse purestorage</code> | <code>ashby apify</code> | <code>smartrecruiters BoschGroup</code>\n"
        "• <code>/remove_company workday Red Hat</code> — удалить компанию\n\n"
        "<b>Прочее:</b>\n"
        "• /clear_seen — сбросить базу просмотренных вакансий | /cancel — отменить ввод | /id — ваш ID"
    )
    await update.message.reply_text(
        text, parse_mode=ParseMode.HTML, reply_markup=build_presets_keyboard()
    )


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        f"Ваш Telegram User ID: <code>{update.effective_user.id}</code>",
        parse_mode=ParseMode.HTML,
    )


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return
    if context.user_data.pop("pending_edit", None):
        await update.message.reply_text("❌ Редактирование отменено.")
    else:
        await update.message.reply_text("Нет активного редактирования.")


async def cmd_presets(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return
    context.user_data.pop("pending_edit", None)
    text, kb = render_presets_overview()
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def cmd_edit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return
    context.user_data.pop("pending_edit", None)
    parts = (update.message.text or "").split(maxsplit=1)
    preset_name = parts[1].strip() if len(parts) > 1 else None
    if not preset_name:
        text, kb = render_presets_overview()
        await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return
    preset = cfg.get_preset(preset_name)
    if not preset:
        await update.message.reply_text(
            f"❌ Пресет <code>{esc(preset_name)}</code> не найден. Посмотрите /presets",
            parse_mode=ParseMode.HTML,
        )
        return
    text, kb = render_preset_editor(preset)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def cmd_export_config(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return
    await send_config_yaml(update.message)


async def cmd_restore_config(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return
    ok, msg = cfg.restore_backup()
    await update.message.reply_text(
        f"{'✅' if ok else '⚠️'} {esc(msg)}",
        parse_mode=ParseMode.HTML,
        reply_markup=build_presets_keyboard() if ok else None,
    )


async def cmd_run(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return
    context.user_data.pop("pending_edit", None)
    parts = (update.message.text or "").split(maxsplit=1)
    preset_name = parts[1].strip() if len(parts) > 1 else None
    preset = cfg.get_preset(preset_name)
    if not preset:
        await update.message.reply_text(
            f"❌ Пресет <code>{esc(preset_name)}</code> не найден. Посмотрите доступные через /presets",
            parse_mode=ParseMode.HTML,
        )
        return
    await execute_search_and_reply(update.message, preset)


async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return
    context.user_data.pop("pending_edit", None)
    parts = (update.message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await update.message.reply_text(
            "Использование:\n"
            "<code>/search keywords=\"python, backend\" exclude=\"senior\" locations=\"remote, europe\" remote_only=true</code>\n"
            "Или просто: <code>/search devops, kubernetes</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    parsed = parse_kv_args(parts[1])
    base_preset = cfg.get_preset() or SearchPreset(name="custom")
    custom_preset = SearchPreset(
        name="custom",
        keywords=parsed.get("keywords", []),
        exclude=parsed.get("exclude", base_preset.exclude),
        locations=parsed.get("locations", []),
        remote_only=parsed.get("remote_only", False),
        sources=parsed.get("sources", base_preset.sources),
        only_new=parsed.get("only_new", False),
    )
    await execute_search_and_reply(update.message, custom_preset)


async def cmd_set_preset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return
    context.user_data.pop("pending_edit", None)
    parts = (update.message.text or "").split(maxsplit=2)
    if len(parts) < 3:
        await update.message.reply_text(
            "Использование:\n"
            "<code>/set_preset имя_пресета keywords=\"...\" exclude=\"...\" locations=\"...\" remote_only=true only_new=false</code>\n"
            "Или используйте удобный редактор: /presets",
            parse_mode=ParseMode.HTML,
        )
        return

    name = parts[1].strip()
    parsed = parse_kv_args(parts[2])
    existing = cfg.get_preset(name) or SearchPreset(name=name)

    preset = SearchPreset(
        name=name,
        keywords=parsed.get("keywords", existing.keywords),
        exclude=parsed.get("exclude", existing.exclude),
        locations=parsed.get("locations", existing.locations),
        remote_only=parsed.get("remote_only", existing.remote_only),
        sources=parsed.get("sources", existing.sources),
        only_new=parsed.get("only_new", existing.only_new),
    )
    cfg.save_preset(preset)
    text, kb = render_preset_editor(preset)
    await update.message.reply_text(
        f"✅ Пресет <b>{esc(name)}</b> сохранён!\n\n{text}",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )


async def cmd_del_preset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return
    parts = (update.message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await update.message.reply_text(
            "Укажите имя пресета: <code>/del_preset имя</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    name = parts[1].strip()
    if cfg.delete_preset(name):
        await update.message.reply_text(
            f"🗑 Пресет <b>{esc(name)}</b> удалён.", parse_mode=ParseMode.HTML
        )
    else:
        await update.message.reply_text(
            f"❌ Пресет <b>{esc(name)}</b> не найден.", parse_mode=ParseMode.HTML
        )


async def cmd_companies(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return
    comps = cfg.get_companies()
    wd = comps.get("workday", [])
    gh = comps.get("greenhouse", [])
    lv = comps.get("lever", [])
    sr = comps.get("smartrecruiters", [])
    ab = comps.get("ashby", [])

    wd_names = [
        f"{esc(c.get('name', c.get('tenant', '?')))} ({esc(c.get('tenant', ''))})"
        for c in wd
    ]
    text = (
        f"🏢 <b>Отслеживаемые компании в конфиге:</b>\n\n"
        f"🟠 <b>Workday ({len(wd)}):</b>\n"
        f"<code>{', '.join(wd_names) or 'пусто'}</code>\n\n"
        f"🟢 <b>Greenhouse ({len(gh)}):</b>\n"
        f"<code>{esc(', '.join(gh)) or 'пусто'}</code>\n\n"
        f"🔵 <b>Lever ({len(lv)}):</b>\n"
        f"<code>{esc(', '.join(lv)) or 'пусто'}</code>\n\n"
        f"🟣 <b>SmartRecruiters ({len(sr)}):</b>\n"
        f"<code>{esc(', '.join(sr)) or 'пусто'}</code>\n\n"
        f"⚪ <b>Ashby ({len(ab)}):</b>\n"
        f"<code>{esc(', '.join(ab)) or 'пусто'}</code>\n\n"
        f"➕ Workday: <code>/add_company workday https://host.wd5.myworkdayjobs.com/Site [Имя]</code>\n"
        f"➕ Другие: <code>/add_company greenhouse|lever|smartrecruiters|ashby slug</code>\n"
        f"➖ Удалить: <code>/remove_company workday|greenhouse|... имя_или_slug</code>"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_add_company(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return
    parts = (update.message.text or "").split(maxsplit=3)
    if len(parts) < 3:
        await update.message.reply_text(
            "Использование:\n"
            "• <code>/add_company workday https://redhat.wd5.myworkdayjobs.com/en-US/Jobs Red Hat</code>\n"
            "• <code>/add_company greenhouse purestorage</code>\n"
            "• <code>/add_company smartrecruiters BoschGroup</code>\n"
            "• <code>/add_company ashby apify</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    provider = parts[1].lower().strip()
    target = parts[2].strip()

    if provider == "workday":
        custom_name = parts[3].strip() if len(parts) > 3 else None
        parsed = parse_workday_url(target, custom_name=custom_name)
        if not parsed:
            await update.message.reply_text(
                "⚠️ Некорректная ссылка Workday. Пример:\n"
                "<code>/add_company workday https://redhat.wd5.myworkdayjobs.com/en-US/Jobs Red Hat</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        checking = await update.message.reply_text(
            f"⏳ Проверяю Workday CXS API для <code>{esc(parsed['host'])}</code>...",
            parse_mode=ParseMode.HTML,
        )
        ok_api, resolved, total, info = await validate_workday_board(parsed)
        await checking.delete()
        if not ok_api:
            await update.message.reply_text(f"❌ {esc(info)}", parse_mode=ParseMode.HTML)
            return
        ok_save, msg = cfg.add_workday_company(resolved)
        await update.message.reply_text(
            f"{'✅' if ok_save else '⚠️'} {esc(msg)}\n"
            f"🔎 Проверка API: <b>{total}</b> открытых вакансий на борде.",
            parse_mode=ParseMode.HTML,
        )
        return

    ok, msg = cfg.add_company(provider, target)
    await update.message.reply_text(
        f"{'✅' if ok else '⚠️'} {esc(msg)}", parse_mode=ParseMode.HTML
    )


async def cmd_remove_company(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not is_authorized(update.effective_user.id):
        return
    parts = (update.message.text or "").split(maxsplit=2)
    if len(parts) < 3:
        await update.message.reply_text(
            "Использование:\n"
            "• <code>/remove_company workday Red Hat</code>\n"
            "• <code>/remove_company greenhouse stripe</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    ok, msg = cfg.remove_company(parts[1], parts[2])
    await update.message.reply_text(
        f"{'✅' if ok else '⚠️'} {esc(msg)}", parse_mode=ParseMode.HTML
    )


async def cmd_clear_seen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return
    count = cfg.clear_seen()
    await update.message.reply_text(
        f"🧹 Очищено <b>{count}</b> записей из истории просмотренных вакансий.",
        parse_mode=ParseMode.HTML,
    )


# ---------------------------------------------------------------------------
# Callback Query Handlers (Interactive Editor)
# ---------------------------------------------------------------------------


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not is_authorized(query.from_user.id):
        await query.answer("Нет доступа", show_alert=True)
        return

    data = query.data or ""

    # 1. Run preset
    if data.startswith("run_preset:"):
        preset_name = data.split(":", 1)[1]
        preset = cfg.get_preset(preset_name)
        if not preset:
            await query.answer(f"Пресет {preset_name} не найден", show_alert=True)
            return
        await query.answer(f"Запускаю {preset_name}...")
        await execute_search_and_reply(query.message, preset)
        return

    # 2. Export config.yaml button
    if data == "cfg_export":
        await query.answer("Отправляю config.yaml...")
        await send_config_yaml(query.message)
        return

    # 3. Back to presets list
    if data == "ed_back":
        context.user_data.pop("pending_edit", None)
        await query.answer()
        text, kb = render_presets_overview()
        await _safe_edit(query, text, kb)
        return

    # 4. Cancel pending text input
    if data == "ed_cancel":
        pending = context.user_data.pop("pending_edit", None)
        await query.answer("Отменено")
        preset_name = pending.get("preset") if isinstance(pending, dict) else None
        preset = cfg.get_preset(preset_name) if preset_name else None
        if preset:
            text, kb = render_preset_editor(preset)
            await _safe_edit(query, text, kb)
        else:
            text, kb = render_presets_overview()
            await _safe_edit(query, text, kb)
        return

    # 5. Open preset editor card
    if data.startswith("ed:"):
        context.user_data.pop("pending_edit", None)
        name = data.split(":", 1)[1]
        preset = cfg.get_preset(name)
        if not preset:
            await query.answer("Пресет не найден", show_alert=True)
            return
        await query.answer()
        text, kb = render_preset_editor(preset)
        await _safe_edit(query, text, kb)
        return

    # 6. Create new preset prompt
    if data == "ed_new":
        context.user_data["pending_edit"] = {"action": "new_preset"}
        await query.answer()
        await query.message.reply_text(
            "➕ <b>Создание нового пресета</b>\n\n"
            "Отправьте короткое имя для нового пресета (латиницей/цифрами, например: <code>qa_prague</code> или <code>ai_remote</code>):",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton(text="❌ Отмена", callback_data="ed_cancel")]]
            ),
        )
        return

    # 7. Clone preset prompt
    if data.startswith("ec:"):
        src_name = data.split(":", 1)[1]
        if not cfg.get_preset(src_name):
            await query.answer("Пресет не найден", show_alert=True)
            return
        context.user_data["pending_edit"] = {"action": "clone_preset", "preset": src_name}
        await query.answer()
        await query.message.reply_text(
            f"📋 <b>Дублирование пресета {esc(src_name)}</b>\n\n"
            f"Отправьте имя для копии (например: <code>{esc(src_name)}_v2</code>):",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton(text="❌ Отмена", callback_data="ed_cancel")]]
            ),
        )
        return

    # 8. Edit text list field (kw / ex / loc)
    if data.startswith("ef:"):
        _, field, name = data.split(":", 2)
        preset = cfg.get_preset(name)
        if not preset:
            await query.answer("Пресет не найден", show_alert=True)
            return
        labels = {
            "kw": ("🔑 Ключевые слова", preset.keywords, "python, backend, data"),
            "ex": ("🚫 Стоп-слова", preset.exclude, "intern, junior, working student"),
            "loc": ("📍 Локации", preset.locations, "prague, brno, czech, remote"),
        }
        title, current, example = labels[field]
        context.user_data["pending_edit"] = {
            "action": "edit_field",
            "field": field,
            "preset": name,
        }
        await query.answer()
        await query.message.reply_text(
            f"{title} для пресета <b>{esc(name)}</b>\n\n"
            f"Сейчас: <code>{esc(', '.join(current) or 'пусто')}</code>\n\n"
            f"Отправьте новый список через запятую (пример: <code>{example}</code>).\n"
            f"Чтобы очистить список, отправьте <code>-</code>.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton(text="❌ Отмена", callback_data="ed_cancel")]]
            ),
        )
        return

    # 9. Toggle boolean flags (remote_only / only_new)
    if data.startswith("et:"):
        _, flag, name = data.split(":", 2)
        preset = cfg.get_preset(name)
        if not preset:
            await query.answer("Пресет не найден", show_alert=True)
            return
        if flag == "rem":
            preset.remote_only = not preset.remote_only
            await query.answer(f"Remote only: {'Да' if preset.remote_only else 'Нет'}")
        elif flag == "new":
            preset.only_new = not preset.only_new
            await query.answer(f"Только новые: {'Да' if preset.only_new else 'Нет'}")
        cfg.save_preset(preset)
        text, kb = render_preset_editor(preset)
        await _safe_edit(query, text, kb)
        return

    # 10. Open Sources toggle menu
    if data.startswith("es:"):
        name = data.split(":", 1)[1]
        preset = cfg.get_preset(name)
        if not preset:
            await query.answer("Пресет не найден", show_alert=True)
            return
        await query.answer()
        text, kb = render_sources_editor(preset)
        await _safe_edit(query, text, kb)
        return

    # 11. Toggle individual source
    if data.startswith("es_t:"):
        _, idx_str, name = data.split(":", 2)
        preset = cfg.get_preset(name)
        if not preset:
            await query.answer("Пресет не найден", show_alert=True)
            return
        idx = int(idx_str)
        if 0 <= idx < len(DEFAULT_SOURCES):
            src = DEFAULT_SOURCES[idx]
            if src in preset.sources:
                preset.sources = [s for s in preset.sources if s != src]
                await query.answer(f"Отключено: {src}")
            else:
                preset.sources.append(src)
                # Keep canonical ordering
                preset.sources = [s for s in DEFAULT_SOURCES if s in preset.sources]
                await query.answer(f"Включено: {src}")
            cfg.save_preset(preset)
            text, kb = render_sources_editor(preset)
            await _safe_edit(query, text, kb)
        return

    # 12. Bulk source selection
    if data.startswith("es_all:") or data.startswith("es_ats:"):
        cmd_key, name = data.split(":", 1)
        preset = cfg.get_preset(name)
        if not preset:
            await query.answer("Пресет не найден", show_alert=True)
            return
        if cmd_key == "es_all":
            preset.sources = list(DEFAULT_SOURCES)
            await query.answer("Включены все источники")
        else:
            preset.sources = list(ATS_ONLY_SOURCES)
            await query.answer("Выбраны только корп/ATS источники")
        cfg.save_preset(preset)
        text, kb = render_sources_editor(preset)
        await _safe_edit(query, text, kb)
        return

    # 13. Delete confirmation
    if data.startswith("ed_del:"):
        name = data.split(":", 1)[1]
        if not cfg.get_preset(name):
            await query.answer("Пресет не найден", show_alert=True)
            return
        await query.answer()
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        text=f"🗑 Да, удалить {name}", callback_data=f"ed_del_ok:{name}"
                    ),
                    InlineKeyboardButton(text="⬅️ Отмена", callback_data=f"ed:{name}"),
                ]
            ]
        )
        await _safe_edit(
            query,
            f"⚠️ Точно удалить пресет <b>{esc(name)}</b>?",
            kb,
        )
        return

    if data.startswith("ed_del_ok:"):
        name = data.split(":", 1)[1]
        cfg.delete_preset(name)
        await query.answer(f"Удалён: {name}")
        text, kb = render_presets_overview()
        await _safe_edit(query, text, kb)
        return


# ---------------------------------------------------------------------------
# Text Input & YAML Document Upload Handlers
# ---------------------------------------------------------------------------


async def handle_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not is_authorized(update.effective_user.id):
        return
    pending = context.user_data.get("pending_edit")
    if not pending:
        return

    action = pending.get("action")
    raw_text = (update.message.text or "").strip()

    if action == "edit_field":
        name = pending["preset"]
        field = pending["field"]
        preset = cfg.get_preset(name)
        context.user_data.pop("pending_edit", None)
        if not preset:
            await update.message.reply_text("❌ Пресет не найден.")
            return
        values = _parse_list_input(raw_text)
        if field == "kw":
            preset.keywords = values
        elif field == "ex":
            preset.exclude = values
        elif field == "loc":
            preset.locations = values
        cfg.save_preset(preset)
        text, kb = render_preset_editor(preset)
        await update.message.reply_text(
            f"✅ Сохранено!\n\n{text}", parse_mode=ParseMode.HTML, reply_markup=kb
        )
        return

    if action == "new_preset":
        name = _sanitize_preset_name(raw_text)
        if not name:
            await update.message.reply_text(
                "⚠️ Имя должно содержать буквы или цифры. Попробуйте ещё раз или нажмите /cancel."
            )
            return
        if cfg.get_preset(name):
            await update.message.reply_text(
                f"⚠️ Пресет <code>{esc(name)}</code> уже существует. Введите другое имя или /cancel.",
                parse_mode=ParseMode.HTML,
            )
            return
        context.user_data.pop("pending_edit", None)
        new_preset = SearchPreset(name=name)
        cfg.save_preset(new_preset)
        text, kb = render_preset_editor(new_preset)
        await update.message.reply_text(
            f"✅ Пресет <b>{esc(name)}</b> создан! Настройте параметры ниже:\n\n{text}",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return

    if action == "clone_preset":
        src_name = pending["preset"]
        src_preset = cfg.get_preset(src_name)
        new_name = _sanitize_preset_name(raw_text)
        if not new_name:
            await update.message.reply_text(
                "⚠️ Имя должно содержать буквы или цифры. Попробуйте ещё раз или /cancel."
            )
            return
        if cfg.get_preset(new_name):
            await update.message.reply_text(
                f"⚠️ Пресет <code>{esc(new_name)}</code> уже существует. Введите другое имя или /cancel.",
                parse_mode=ParseMode.HTML,
            )
            return
        context.user_data.pop("pending_edit", None)
        if not src_preset:
            await update.message.reply_text("❌ Исходный пресет не найден.")
            return
        cloned = SearchPreset(
            name=new_name,
            keywords=list(src_preset.keywords),
            exclude=list(src_preset.exclude),
            locations=list(src_preset.locations),
            remote_only=src_preset.remote_only,
            sources=list(src_preset.sources),
            only_new=src_preset.only_new,
        )
        cfg.save_preset(cloned)
        text, kb = render_preset_editor(cloned)
        await update.message.reply_text(
            f"✅ Скопировано в <b>{esc(new_name)}</b>!\n\n{text}",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return


async def handle_document_upload(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not update.message or not update.message.document:
        return
    if not is_authorized(update.effective_user.id):
        await update.message.reply_text("⛔ Доступ ограничен.")
        return

    doc = update.message.document
    fname = (doc.file_name or "").lower()
    if not (fname.endswith(".yaml") or fname.endswith(".yml")):
        await update.message.reply_text(
            "ℹ️ Для обновления настроек отправьте файл с расширением <code>.yaml</code> или <code>.yml</code> (получить текущий: /export_config).",
            parse_mode=ParseMode.HTML,
        )
        return

    if doc.file_size and doc.file_size > 1_000_000:
        await update.message.reply_text("⚠️ Файл слишком большой (максимум 1 МБ).")
        return

    tg_file = await doc.get_file()
    raw_bytes = await tg_file.download_as_bytearray()
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        await update.message.reply_text("❌ Файл должен быть в кодировке UTF-8.")
        return

    ok, msg = cfg.validate_and_import_yaml(raw_text)
    if ok:
        await update.message.reply_text(
            f"✅ <b>{esc(msg)}</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=build_presets_keyboard(),
        )
    else:
        await update.message.reply_text(
            f"❌ <b>Конфиг не применён:</b>\n<code>{esc(msg)}</code>",
            parse_mode=ParseMode.HTML,
        )


def main() -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token or token == "your_bot_token_here":
        print(
            "❌ Ошибка: Не задан TELEGRAM_BOT_TOKEN в файле .env!\n"
            "Скопируйте .env.example в .env и вставьте ваш токен от @BotFather."
        )
        return

    app = ApplicationBuilder().token(token).build()
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("presets", cmd_presets))
    app.add_handler(CommandHandler("edit", cmd_edit))
    app.add_handler(CommandHandler("export_config", cmd_export_config))
    app.add_handler(CommandHandler("restore_config", cmd_restore_config))
    app.add_handler(CommandHandler("run", cmd_run))
    app.add_handler(CommandHandler("search", cmd_search))
    app.add_handler(CommandHandler("set_preset", cmd_set_preset))
    app.add_handler(CommandHandler("del_preset", cmd_del_preset))
    app.add_handler(CommandHandler("companies", cmd_companies))
    app.add_handler(CommandHandler("add_company", cmd_add_company))
    app.add_handler(CommandHandler("remove_company", cmd_remove_company))
    app.add_handler(CommandHandler("clear_seen", cmd_clear_seen))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document_upload))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_input))

    logger.info("Starting Global Job Hunter Bot...")
    app.run_polling()


if __name__ == "__main__":
    main()
