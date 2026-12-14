import asyncio
import json
import logging
import os
from pathlib import Path

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MessageOriginChannel,
    Update,
)
from telegram.error import RetryAfter, TelegramError
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# تنظیمات لاگ برای مشاهده وضعیت در کنسول Railway
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# خواندن متغیرهای محیطی (Environment Variables)
BOT_TOKEN = os.environ["BOT_TOKEN"]
ARCHIVE_CHANNEL_ID = int(os.environ.get("ARCHIVE_CHANNEL_ID", "0"))
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))

# ساختارهای حافظه برای دسترسی سریع به گره‌های درخت
NODES: dict[str, dict] = {}
PARENTS: dict[str, str] = {}


def load_portfolio(filepath: str = "portfolio.json") -> None:
    """بارگذاری ساختار درختی از فایل JSON و ایندکس‌گذاری والدها."""
    NODES.clear()
    PARENTS.clear()

    data = json.loads(Path(filepath).read_text(encoding="utf-8"))

    def index_node(node: dict, parent_id: str | None = None) -> None:
        node_id = node["id"]
        NODES[node_id] = node
        if parent_id is not None:
            PARENTS[node_id] = parent_id
        for child in node.get("children", []):
            index_node(child, parent_id=node_id)

    index_node(data)
    logger.info("تعداد %d دسته‌بندی با موفقیت بارگذاری شد.", len(NODES))


def collect_all_items(node: dict) -> list[int]:
    """جمع‌آوری بازگشتی تمام message_idهای یک شاخه و تمام زیرشاخه‌های آن."""
    items = list(node.get("items", []))
    for child in node.get("children", []):
        items.extend(collect_all_items(child))
    # حذف موارد تکراری با حفظ ترتیب
    return list(dict.fromkeys(items))


def build_category_keyboard(node_id: str) -> InlineKeyboardMarkup:
    """ساخت کیبورد شیشه‌ای ۲ ستونه به همراه دکمه همه و دکمه‌های ناوبری."""
    node = NODES[node_id]
    children = node.get("children", [])
    rows: list[list[InlineKeyboardButton]] = []

    # چیدمان دکمه‌های زیرشاخه به‌صورت ۲ تایی در هر ردیف
    row: list[InlineKeyboardButton] = []
    for child in children:
        row.append(
            InlineKeyboardButton(
                text=child["title"],
                callback_data=f"cat:{child['id']}",
            )
        )
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    # افزودن دکمه «همه نمونه‌کارها» برای هر شاخه‌ای که زیرمجموعه و آیتم دارد
    all_items = collect_all_items(node)
    if children and all_items:
        all_label = (
            f"📂 مشاهده همه نمونه‌کارها ({len(all_items)} مورد)"
            if node_id == "root"
            else f"📂 همه نمونه‌کارهای {node['title']} ({len(all_items)} مورد)"
        )
        rows.append(
            [InlineKeyboardButton(text=all_label, callback_data=f"all:{node_id}")]
        )

    # دکمه‌های بازگشت و منوی اصلی
    nav_row: list[InlineKeyboardButton] = []
    parent_id = PARENTS.get(node_id)
    if parent_id:
        nav_row.append(
            InlineKeyboardButton(text="🔙 بازگشت", callback_data=f"cat:{parent_id}")
        )
        if parent_id != "root":
            nav_row.append(
                InlineKeyboardButton(text="🏠 منوی اصلی", callback_data="cat:root")
            )
    if nav_row:
        rows.append(nav_row)

    return InlineKeyboardMarkup(rows)


def build_after_send_keyboard(node_id: str) -> InlineKeyboardMarkup:
    """کیبورد ناوبری که پس از ارسال نمونه‌کارها در پایین صفحه نمایش داده می‌شود."""
    rows: list[list[InlineKeyboardButton]] = []
    parent_id = PARENTS.get(node_id)

    nav_row: list[InlineKeyboardButton] = []
    if node_id != "root" and NODES[node_id].get("children"):
        # اگر کاربر «همه» یک دسته را زده بود، دکمه بازگشت به همان دسته نمایش داده شود
        nav_row.append(
            InlineKeyboardButton(
                text=f"🔙 بازگشت به {NODES[node_id]['title']}",
                callback_data=f"cat:{node_id}",
            )
        )
    elif parent_id:
        nav_row.append(
            InlineKeyboardButton(
                text=f"🔙 بازگشت به {NODES[parent_id]['title']}",
                callback_data=f"cat:{parent_id}",
            )
        )

    nav_row.append(InlineKeyboardButton(text="🏠 منوی اصلی", callback_data="cat:root"))
    rows.append(nav_row)
    return InlineKeyboardMarkup(rows)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """پاسخ به دستور /start و نمایش منوی اصلی."""
    root = NODES["root"]
    text = root.get("description", "لطفاً یک دسته‌بندی را انتخاب کنید:")
    await update.message.reply_text(
        text=text,
        reply_markup=build_category_keyboard("root"),
    )


async def send_portfolio_items(
    chat_id: int,
    node_id: str,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """ارسال ترتیبی نمونه‌کارها از کانال آرشیو با مدیریت محدودیت نرخ ارسال تلگرام."""
    if ARCHIVE_CHANNEL_ID == 0:
        await context.bot.send_message(
            chat_id=chat_id,
            text="⚠️ شناسه کانال آرشیو (ARCHIVE_CHANNEL_ID) هنوز تنظیم نشده است.",
        )
        return

    if context.user_data.get("is_sending"):
        await context.bot.send_message(
            chat_id=chat_id,
            text="⏳ لطفاً چند لحظه صبر کنید تا ارسال نمونه‌کارهای قبلی تمام شود.",
        )
        return

    node = NODES[node_id]
    items = collect_all_items(node)

    if not items:
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"در بخش «{node['title']}» هنوز نمونه‌کاری ثبت نشده است.",
            reply_markup=build_after_send_keyboard(node_id),
        )
        return

    context.user_data["is_sending"] = True
    try:
        status_msg = await context.bot.send_message(
            chat_id=chat_id,
            text=f"⏳ در حال ارسال {len(items)} نمونه‌کار از بخش «{node['title']}»...",
        )

        sent_count = 0
        for msg_id in items:
            try:
                await context.bot.copy_message(
                    chat_id=chat_id,
                    from_chat_id=ARCHIVE_CHANNEL_ID,
                    message_id=msg_id,
                )
                sent_count += 1
                await asyncio.sleep(0.35)
            except RetryAfter as e:
                logger.warning("محدودیت نرخ تلگرام؛ مکث به مدت %s ثانیه", e.retry_after)
                await asyncio.sleep(e.retry_after + 1)
                await context.bot.copy_message(
                    chat_id=chat_id,
                    from_chat_id=ARCHIVE_CHANNEL_ID,
                    message_id=msg_id,
                )
                sent_count += 1
            except TelegramError as e:
                logger.error("خطا در ارسال پیام شماره %s: %s", msg_id, e)

        try:
            await status_msg.delete()
        except TelegramError:
            pass

        await context.bot.send_message(
            chat_id=chat_id,
            text=f"✅ تعداد {sent_count} نمونه‌کار از بخش «{node['title']}» ارسال شد.\nبرای ادامه یکی از گزینه‌های زیر را انتخاب کنید:",
            reply_markup=build_after_send_keyboard(node_id),
        )
    finally:
        context.user_data["is_sending"] = False


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """مدیریت کلیک روی تمام دکمه‌های شیشه‌ای."""
    query = update.callback_query
    await query.answer()

    if not query.data or ":" not in query.data:
        return

    action, node_id = query.data.split(":", 1)
    node = NODES.get(node_id)
    if not node:
        await query.edit_message_text("❌ این دسته‌بندی یافت نشد. لطفاً /start را بزنید.")
        return

    if action == "cat":
        # اگر زیرشاخه دارد، منوی زیرشاخه‌ها را باز کن
        if node.get("children"):
            text = node.get(
                "description",
                f"📂 بخش «{node['title']}» — لطفاً زیرشاخه مورد نظر را انتخاب کنید:",
            )
            await query.edit_message_text(
                text=text,
                reply_markup=build_category_keyboard(node_id),
            )
        else:
            # اگر آخرین شاخه است، مستقیم نمونه‌کارهای آن را بفرست
            await send_portfolio_items(query.message.chat_id, node_id, context)

    elif action == "all":
        await send_portfolio_items(query.message.chat_id, node_id, context)


async def admin_forward_helper(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """ابزار کمکی ادمین: فوروارد هر پست از کانال آرشیو به ربات برای دریافت شناسه کانال و پست."""
    user = update.effective_user
    if not user or user.id != ADMIN_ID:
        return

    origin = update.message.forward_origin
    if isinstance(origin, MessageOriginChannel):
        await update.message.reply_text(
            text=(
                f"📌 اطلاعات پست فوروارد شده:\n\n"
                f"🔹 شناسه کانال (ARCHIVE_CHANNEL_ID):\n`{origin.chat.id}`\n\n"
                f"🔹 شماره پست (message_id):\n`{origin.message_id}`"
            ),
            parse_mode="Markdown",
        )


def main() -> None:
    load_portfolio()
    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(
        MessageHandler(filters.FORWARDED & filters.ChatType.PRIVATE, admin_forward_helper)
    )

    logger.info("ربات با موفقیت شروع به کار کرد...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
