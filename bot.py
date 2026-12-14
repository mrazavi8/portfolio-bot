import asyncio
import json
import logging
import os
import re
import uuid
from pathlib import Path

import httpx
from telegram import (
    BotCommand,
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import (
    Application,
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

# خواندن متغیرهای محیطی
BOT_TOKEN = os.environ["BOT_TOKEN"]
ARCHIVE_CHANNEL_ID = int(os.environ.get("ARCHIVE_CHANNEL_ID", "0"))
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
RAW_GIST_ID = os.environ.get("GIST_ID", "").strip().rstrip("/")
GIST_ID = RAW_GIST_ID.split("/")[-1] if RAW_GIST_ID else ""

# متن دکمه‌های ثابت پایین صفحه چت
BTN_PORTFOLIO = "📂 مشاهده نمونه‌کارها"
BTN_ADMIN = "⚙️ پنل مدیریت"

DEFAULT_PORTFOLIO = {
    "id": "root",
    "title": "منوی اصلی",
    "description": "👋 سلام! به ربات نمونه‌کارها خوش آمدید.\nلطفاً یکی از دسته‌بندی‌های زیر را انتخاب کنید:",
    "items": [],
    "children": [],
}


class PortfolioStore:
    """مدیریت درخت دسته‌بندی‌ها و همگام‌سازی خودکار با GitHub Gist."""

    def __init__(self, local_path: str = "portfolio.json") -> None:
        self.local_path = Path(local_path)
        self.gist_filename = "portfolio.json"
        self.data: dict = {}
        self.nodes: dict[str, dict] = {}
        self.parents: dict[str, str] = {}
        self._lock = asyncio.Lock()

    def _rebuild_index(self) -> None:
        self.nodes.clear()
        self.parents.clear()

        def index_node(node: dict, parent_id: str | None = None) -> None:
            node.setdefault("items", [])
            node.setdefault("children", [])
            node_id = node["id"]
            self.nodes[node_id] = node
            if parent_id is not None:
                self.parents[node_id] = parent_id
            for child in node["children"]:
                index_node(child, parent_id=node_id)

        index_node(self.data)

    async def load(self) -> None:
        """بارگذاری اطلاعات از GitHub Gist یا فایل محلی."""
        loaded_data = None

        if GITHUB_TOKEN and GIST_ID:
            url = f"https://api.github.com/gists/{GIST_ID}"
            headers = {
                "Authorization": f"Bearer {GITHUB_TOKEN}",
                "Accept": "application/vnd.github+json",
            }
            try:
                async with httpx.AsyncClient(timeout=20.0) as client:
                    resp = await client.get(url, headers=headers)
                    resp.raise_for_status()
                    gist_json = resp.json()
                    files = gist_json.get("files", {})
                    if self.gist_filename in files:
                        content = files[self.gist_filename].get("content", "")
                    elif files:
                        first_name = next(iter(files))
                        self.gist_filename = first_name
                        content = files[first_name].get("content", "")
                    else:
                        content = ""

                    if content.strip():
                        parsed = json.loads(content)
                        if isinstance(parsed, dict) and parsed.get("id") == "root":
                            loaded_data = parsed
                            logger.info("اطلاعات با موفقیت از GitHub Gist بارگذاری شد.")
            except Exception as e:
                logger.error("خطا در خواندن از GitHub Gist: %s", e)

        if loaded_data is None and self.local_path.exists():
            try:
                parsed = json.loads(self.local_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict) and parsed.get("id") == "root":
                    loaded_data = parsed
                    logger.info("اطلاعات از فایل محلی portfolio.json بارگذاری شد.")
            except Exception as e:
                logger.error("خطا در خواندن فایل محلی: %s", e)

        if loaded_data is None:
            loaded_data = json.loads(json.dumps(DEFAULT_PORTFOLIO, ensure_ascii=False))
            logger.info("ساختار پیش‌فرض اولیه ساخته شد.")

        self.data = loaded_data
        self._rebuild_index()

        # اگر Gist خالی بود، ساختار فعلی را داخل آن ذخیره کن
        if GITHUB_TOKEN and GIST_ID:
            await self.save()

    async def save(self) -> tuple[bool, str]:
        """ذخیره تغییرات در حافظه، فایل محلی و GitHub Gist."""
        async with self._lock:
            self._rebuild_index()
            json_text = json.dumps(self.data, ensure_ascii=False, indent=2)

            try:
                self.local_path.write_text(json_text, encoding="utf-8")
            except Exception as e:
                logger.warning("ذخیره فایل محلی انجام نشد: %s", e)

            if not (GITHUB_TOKEN and GIST_ID):
                return (
                    True,
                    "⚠️ ذخیره فقط به‌صورت موقت انجام شد (GIST_ID یا GITHUB_TOKEN تنظیم نشده است).",
                )

            url = f"https://api.github.com/gists/{GIST_ID}"
            headers = {
                "Authorization": f"Bearer {GITHUB_TOKEN}",
                "Accept": "application/vnd.github+json",
            }
            payload = {"files": {self.gist_filename: {"content": json_text}}}
            try:
                async with httpx.AsyncClient(timeout=20.0) as client:
                    resp = await client.patch(url, headers=headers, json=payload)
                    resp.raise_for_status()
                return True, "✅ تغییرات با موفقیت در حافظه ابری ذخیره شد."
            except Exception as e:
                logger.error("خطا در ذخیره روی GitHub Gist: %s", e)
                return False, f"❌ خطا در ذخیره روی GitHub Gist:\n{e}"

    def collect_all_items(self, node_id: str) -> list[int]:
        """جمع‌آوری بازگشتی تمام شماره پیام‌های یک دسته و تمام زیرشاخه‌های آن."""
        node = self.nodes.get(node_id)
        if not node:
            return []
        items = list(node.get("items", []))
        for child in node.get("children", []):
            items.extend(self.collect_all_items(child["id"]))
        return list(dict.fromkeys(items))

    def get_breadcrumb(self, node_id: str) -> str:
        """ساخت مسیر کامل یک دسته برای نمایش در پنل مدیریت."""
        titles = []
        curr: str | None = node_id
        while curr and curr in self.nodes:
            titles.append(self.nodes[curr]["title"])
            curr = self.parents.get(curr)
        titles.reverse()
        return " ◀️ ".join(titles)


STORE = PortfolioStore()


def is_admin(user_id: int | None) -> bool:
    return bool(user_id and ADMIN_ID and user_id == ADMIN_ID)


def extract_message_ids(text: str) -> list[int]:
    """استخراج هوشمند شماره پیام‌ها از لینک گروه تاپیک‌دار، کانال یا اعداد ساده."""
    found: list[int] = []
    if "t.me/" in text.lower():
        # پشتیبانی از t.me/c/GROUP/TOPIC/MSG و t.me/c/GROUP/MSG?thread=TOPIC و t.me/c/GROUP/MSG
        pattern = re.compile(
            r"t\.me/c/\d+/(?:(\d+)\?thread=\d+|\d+/(\d+)|(\d+))",
            re.IGNORECASE,
        )
        for match in pattern.finditer(text):
            num_str = match.group(1) or match.group(2) or match.group(3)
            if num_str:
                found.append(int(num_str))
    else:
        for num_str in re.findall(r"\b\d+\b", text):
            found.append(int(num_str))

    return list(dict.fromkeys(found))


def build_persistent_keyboard(user_id: int | None) -> ReplyKeyboardMarkup:
    """دکمه‌های ثابت پایین صفحه چت برای دسترسی دائمی کاربر و ادمین."""
    buttons = [[KeyboardButton(BTN_PORTFOLIO)]]
    if is_admin(user_id):
        buttons.append([KeyboardButton(BTN_ADMIN)])
    return ReplyKeyboardMarkup(
        buttons,
        resize_keyboard=True,
        is_persistent=True,
    )


def build_user_category_keyboard(node_id: str) -> InlineKeyboardMarkup:
    """کیبورد شیشه‌ای نمایش دسته‌بندی‌ها برای کاربران عادی."""
    node = STORE.nodes[node_id]
    children = node.get("children", [])
    rows: list[list[InlineKeyboardButton]] = []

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

    all_items = STORE.collect_all_items(node_id)
    if children and all_items:
        all_label = (
            f"📂 مشاهده همه نمونه‌کارها ({len(all_items)} مورد)"
            if node_id == "root"
            else f"📂 همه نمونه‌کارهای {node['title']} ({len(all_items)} مورد)"
        )
        rows.append(
            [InlineKeyboardButton(text=all_label, callback_data=f"all:{node_id}")]
        )

    nav_row: list[InlineKeyboardButton] = []
    parent_id = STORE.parents.get(node_id)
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
    """کیبورد ناوبری زیر آخرین نمونه‌کار ارسال‌شده."""
    rows: list[list[InlineKeyboardButton]] = []
    parent_id = STORE.parents.get(node_id)
    node = STORE.nodes.get(node_id, STORE.nodes["root"])

    nav_row: list[InlineKeyboardButton] = []
    if node_id != "root" and node.get("children"):
        nav_row.append(
            InlineKeyboardButton(
                text=f"🔙 بازگشت به {node['title']}",
                callback_data=f"cat:{node_id}",
            )
        )
    elif parent_id and parent_id in STORE.nodes:
        nav_row.append(
            InlineKeyboardButton(
                text=f"🔙 بازگشت به {STORE.nodes[parent_id]['title']}",
                callback_data=f"cat:{parent_id}",
            )
        )

    nav_row.append(InlineKeyboardButton(text="🏠 منوی اصلی", callback_data="cat:root"))
    rows.append(nav_row)
    return InlineKeyboardMarkup(rows)


def build_admin_panel(node_id: str) -> tuple[str, InlineKeyboardMarkup]:
    """ساخت متن و کیبورد پنل مدیریت برای یک شاخه مشخص."""
    node = STORE.nodes.get(node_id) or STORE.nodes["root"]
    node_id = node["id"]
    children = node.get("children", [])
    direct_items = node.get("items", [])
    total_items = len(STORE.collect_all_items(node_id))

    breadcrumb = STORE.get_breadcrumb(node_id)
    desc = node.get("description", "—")
    storage_status = "☁️ متصل به GitHub Gist" if (GITHUB_TOKEN and GIST_ID) else "⚠️ موقت (Gist تنظیم نشده)"

    text = (
        f"⚙️ پنل مدیریت دسته‌بندی\n"
        f"📍 مسیر فعلی: {breadcrumb}\n"
        f"📁 تعداد زیرشاخه‌ها: {len(children)}\n"
        f"🖼 نمونه‌کارهای مستقیم این بخش: {len(direct_items)}\n"
        f"📦 کل نمونه‌کارها (با زیرشاخه‌ها): {total_items}\n"
        f"📝 متن توضیحات: {desc}\n"
        f"💾 وضعیت ذخیره: {storage_status}\n\n"
        f"برای مدیریت هر زیرشاخه روی نام آن بزنید یا از دکمه‌های زیر استفاده کنید:"
    )

    rows: list[list[InlineKeyboardButton]] = []

    # نمایش زیرشاخه‌های موجود برای ورود به مدیریت آن‌ها
    row: list[InlineKeyboardButton] = []
    for child in children:
        count = len(STORE.collect_all_items(child["id"]))
        row.append(
            InlineKeyboardButton(
                text=f"📁 {child['title']} ({count})",
                callback_data=f"adm_open:{child['id']}",
            )
        )
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    # دکمه‌های عملیاتی روی دسته فعلی
    rows.append(
        [
            InlineKeyboardButton(
                text="➕ افزودن زیرشاخه جدید",
                callback_data=f"adm_add_cat:{node_id}",
            ),
            InlineKeyboardButton(
                text="📥 افزودن نمونه‌کار",
                callback_data=f"adm_add_item:{node_id}",
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=f"📋 مدیریت نمونه‌کارهای این بخش ({len(direct_items)})",
                callback_data=f"adm_items:{node_id}:0",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="✏️ ویرایش عنوان",
                callback_data=f"adm_edit_title:{node_id}",
            ),
            InlineKeyboardButton(
                text="📝 ویرایش متن توضیحات",
                callback_data=f"adm_edit_desc:{node_id}",
            ),
        ]
    )

    if node_id != "root":
        rows.append(
            [
                InlineKeyboardButton(
                    text="🗑 حذف این دسته‌بندی",
                    callback_data=f"adm_del_ask:{node_id}",
                )
            ]
        )

    nav_row: list[InlineKeyboardButton] = []
    parent_id = STORE.parents.get(node_id)
    if parent_id:
        nav_row.append(
            InlineKeyboardButton(
                text="🔙 بازگشت به شاخه قبل",
                callback_data=f"adm_open:{parent_id}",
            )
        )
        if parent_id != "root":
            nav_row.append(
                InlineKeyboardButton(
                    text="🏠 ریشه مدیریت",
                    callback_data="adm_open:root",
                )
            )
    if nav_row:
        rows.append(nav_row)

    return text, InlineKeyboardMarkup(rows)


def build_admin_items_view(node_id: str, page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    """نمایش لیست صفحه‌بندی‌شده نمونه‌کارهای مستقیم یک دسته برای پیش‌نمایش یا حذف."""
    node = STORE.nodes[node_id]
    items: list[int] = node.get("items", [])
    per_page = 8
    total_pages = max(1, (len(items) + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))

    start_idx = page * per_page
    page_items = items[start_idx : start_idx + per_page]

    text = (
        f"📋 مدیریت نمونه‌کارهای «{node['title']}»\n"
        f"تعداد کل: {len(items)} مورد | صفحه {page + 1} از {total_pages}\n\n"
        f"با دکمه «👁 مشاهده» می‌توانید پست را ببینید و با «🗑 حذف» آن را از این دسته بردارید:"
    )

    rows: list[list[InlineKeyboardButton]] = []
    for msg_id in page_items:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"👁 مشاهده پست #{msg_id}",
                    callback_data=f"adm_preview:{msg_id}",
                ),
                InlineKeyboardButton(
                    text="🗑 حذف",
                    callback_data=f"adm_rm_item:{node_id}:{msg_id}:{page}",
                ),
            ]
        )

    if total_pages > 1:
        pager: list[InlineKeyboardButton] = []
        if page > 0:
            pager.append(
                InlineKeyboardButton(
                    text="◀️ صفحه قبل",
                    callback_data=f"adm_items:{node_id}:{page - 1}",
                )
            )
        if page < total_pages - 1:
            pager.append(
                InlineKeyboardButton(
                    text="صفحه بعد ▶️",
                    callback_data=f"adm_items:{node_id}:{page + 1}",
                )
            )
        rows.append(pager)

    rows.append(
        [
            InlineKeyboardButton(
                text="📥 افزودن نمونه‌کار جدید",
                callback_data=f"adm_add_item:{node_id}",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=f"🔙 بازگشت به مدیریت «{node['title']}»",
                callback_data=f"adm_open:{node_id}",
            )
        ]
    )
    return text, InlineKeyboardMarkup(rows)


async def safe_edit_message(query, text: str, reply_markup: InlineKeyboardMarkup) -> None:
    """ویرایش امن پیام شیشه‌ای بدون خطای تکراری بودن محتوا."""
    try:
        await query.edit_message_text(text=text, reply_markup=reply_markup)
    except BadRequest as e:
        if "message is not modified" not in str(e).lower():
            raise


# ==================== دستورات و منوهای کاربر ====================


async def show_root_portfolio(update: Update) -> None:
    """ارسال منوی اصلی دسته‌بندی‌ها برای کاربر."""
    root = STORE.nodes["root"]
    if not root.get("children") and not root.get("items"):
        await update.message.reply_text(
            "هنوز دسته‌بندی یا نمونه‌کاری در ربات ثبت نشده است."
        )
        return

    text = root.get("description", "لطفاً یکی از دسته‌بندی‌های زیر را انتخاب کنید:")
    await update.message.reply_text(
        text=text,
        reply_markup=build_user_category_keyboard("root"),
    )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """پاسخ به /start: فعال‌سازی دکمه ثابت پایین صفحه و نمایش دسته‌بندی‌ها."""
    context.user_data.pop("admin_state", None)
    user_id = update.effective_user.id if update.effective_user else None

    await update.message.reply_text(
        text="سلام! از دکمه پایین صفحه هر زمان می‌توانید به منوی نمونه‌کارها دسترسی داشته باشید 👇",
        reply_markup=build_persistent_keyboard(user_id),
    )
    await show_root_portfolio(update)


async def portfolio_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """پاسخ به دستور /portfolio یا دکمه ثابت مشاهده نمونه‌کارها."""
    context.user_data.pop("admin_state", None)
    await show_root_portfolio(update)


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """پاسخ به دستور /admin یا دکمه ثابت پنل مدیریت."""
    user_id = update.effective_user.id if update.effective_user else None
    if not is_admin(user_id):
        return

    context.user_data.pop("admin_state", None)
    text, markup = build_admin_panel("root")
    await update.message.reply_text(text=text, reply_markup=markup)


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """لغو عملیات در حال انجام در پنل مدیریت."""
    user_id = update.effective_user.id if update.effective_user else None
    if not is_admin(user_id):
        return

    state = context.user_data.pop("admin_state", None)
    target_id = state.get("node_id") or state.get("parent_id") or "root" if state else "root"
    if target_id not in STORE.nodes:
        target_id = "root"

    text, markup = build_admin_panel(target_id)
    await update.message.reply_text(text=f"❌ عملیات لغو شد.\n\n{text}", reply_markup=markup)


async def send_portfolio_items(
    chat_id: int,
    node_id: str,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """ارسال ترتیبی نمونه‌کارها از گروه یا کانال آرشیو."""
    if ARCHIVE_CHANNEL_ID == 0:
        await context.bot.send_message(
            chat_id=chat_id,
            text="⚠️ شناسه گروه/کانال آرشیو (ARCHIVE_CHANNEL_ID) هنوز تنظیم نشده است.",
        )
        return

    if context.user_data.get("is_sending"):
        await context.bot.send_message(
            chat_id=chat_id,
            text="⏳ لطفاً چند لحظه صبر کنید تا ارسال نمونه‌کارهای قبلی تمام شود.",
        )
        return

    node = STORE.nodes[node_id]
    items = STORE.collect_all_items(node_id)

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


# ==================== مدیریت کلیک روی دکمه‌های شیشه‌ای ====================


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    if not query.data or ":" not in query.data:
        return

    user_id = update.effective_user.id if update.effective_user else None
    parts = query.data.split(":")
    action = parts[0]

    # ---------- دکمه‌های کاربران عادی ----------
    if action in ("cat", "all"):
        node_id = parts[1]
        node = STORE.nodes.get(node_id)
        if not node:
            await safe_edit_message(
                query,
                "❌ این دسته‌بندی دیگر وجود ندارد. لطفاً از دکمه پایین صفحه منو را دوباره باز کنید.",
                build_user_category_keyboard("root"),
            )
            return

        if action == "cat":
            if node.get("children"):
                text = node.get(
                    "description",
                    f"📂 بخش «{node['title']}» — زیرشاخه مورد نظر را انتخاب کنید:",
                )
                await safe_edit_message(query, text, build_user_category_keyboard(node_id))
            else:
                await send_portfolio_items(query.message.chat_id, node_id, context)
        else:
            await send_portfolio_items(query.message.chat_id, node_id, context)
        return

    # ---------- دکمه‌های اختصاصی پنل مدیریت ----------
    if not action.startswith("adm_"):
        return
    if not is_admin(user_id):
        await query.answer("شما دسترسی مدیریت ندارید.", show_alert=True)
        return

    if action == "adm_open":
        context.user_data.pop("admin_state", None)
        node_id = parts[1] if parts[1] in STORE.nodes else "root"
        text, markup = build_admin_panel(node_id)
        await safe_edit_message(query, text, markup)

    elif action == "adm_add_cat":
        parent_id = parts[1]
        if parent_id not in STORE.nodes:
            return
        context.user_data["admin_state"] = {
            "action": "add_cat_title",
            "parent_id": parent_id,
        }
        cancel_kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("❌ انصراف", callback_data=f"adm_open:{parent_id}")]]
        )
        await safe_edit_message(
            query,
            f"➕ افزودن زیرشاخه جدید به «{STORE.nodes[parent_id]['title']}»\n\n"
            f"لطفاً عنوان دکمه جدید را تایپ و ارسال کنید (مثلاً: 🖼 پوستر):",
            cancel_kb,
        )

    elif action == "adm_edit_title":
        node_id = parts[1]
        if node_id not in STORE.nodes:
            return
        context.user_data["admin_state"] = {
            "action": "edit_title",
            "node_id": node_id,
        }
        cancel_kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("❌ انصراف", callback_data=f"adm_open:{node_id}")]]
        )
        await safe_edit_message(
            query,
            f"✏️ ویرایش عنوان «{STORE.nodes[node_id]['title']}»\n\n"
            f"لطفاً عنوان جدید را ارسال کنید:",
            cancel_kb,
        )

    elif action == "adm_edit_desc":
        node_id = parts[1]
        if node_id not in STORE.nodes:
            return
        context.user_data["admin_state"] = {
            "action": "edit_desc",
            "node_id": node_id,
        }
        cancel_kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("❌ انصراف", callback_data=f"adm_open:{node_id}")]]
        )
        await safe_edit_message(
            query,
            f"📝 ویرایش متن توضیحات «{STORE.nodes[node_id]['title']}»\n\n"
            f"متن جدیدی که هنگام باز شدن این منو به کاربر نمایش داده می‌شود را ارسال کنید:",
            cancel_kb,
        )

    elif action == "adm_add_item":
        node_id = parts[1]
        if node_id not in STORE.nodes:
            return
        context.user_data["admin_state"] = {
            "action": "add_items",
            "node_id": node_id,
        }
        done_kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "✅ اتمام و بازگشت به پنل",
                        callback_data=f"adm_open:{node_id}",
                    )
                ]
            ]
        )
        await safe_edit_message(
            query,
            f"📥 افزودن نمونه‌کار به بخش «{STORE.nodes[node_id]['title']}»\n\n"
            f"به هر یک از دو روش زیر می‌توانید نمونه‌کار اضافه کنید (حتی چند مورد پشت سر هم):\n"
            f"1️⃣ لینک پیام را از گروه تاپیک‌دار کپی و اینجا ارسال کنید (مثلاً https://t.me/c/6039556343/3/10) یا فقط شماره پیام‌ها را بفرستید.\n"
            f"2️⃣ خود عکس، ویدیو یا فایل را همراه با کپشن مستقیماً به همین چت بفرستید تا ربات به‌صورت خودکار در گروه آرشیو ثبت کند.\n\n"
            f"پس از پایان کار روی دکمه «✅ اتمام» بزنید:",
            done_kb,
        )

    elif action == "adm_items":
        node_id = parts[1]
        page = int(parts[2]) if len(parts) > 2 else 0
        if node_id not in STORE.nodes:
            return
        text, markup = build_admin_items_view(node_id, page)
        await safe_edit_message(query, text, markup)

    elif action == "adm_preview":
        msg_id = int(parts[1])
        try:
            await context.bot.copy_message(
                chat_id=query.message.chat_id,
                from_chat_id=ARCHIVE_CHANNEL_ID,
                message_id=msg_id,
            )
        except TelegramError as e:
            await context.bot.send_message(
                chat_id=query.message.chat_id,
                text=f"❌ خطا در نمایش پست #{msg_id}:\n{e}",
            )

    elif action == "adm_rm_item":
        node_id = parts[1]
        msg_id = int(parts[2])
        page = int(parts[3]) if len(parts) > 3 else 0
        node = STORE.nodes.get(node_id)
        if not node:
            return
        if msg_id in node.get("items", []):
            node["items"].remove(msg_id)
            ok, status_text = await STORE.save()
            if not ok:
                await context.bot.send_message(chat_id=query.message.chat_id, text=status_text)
        text, markup = build_admin_items_view(node_id, page)
        await safe_edit_message(query, text, markup)

    elif action == "adm_del_ask":
        node_id = parts[1]
        if node_id == "root" or node_id not in STORE.nodes:
            return
        node = STORE.nodes[node_id]
        total_items = len(STORE.collect_all_items(node_id))
        total_sub = len(node.get("children", []))
        confirm_kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "✅ بله، حذف شود",
                        callback_data=f"adm_del_yes:{node_id}",
                    ),
                    InlineKeyboardButton(
                        "❌ انصراف",
                        callback_data=f"adm_open:{node_id}",
                    ),
                ]
            ]
        )
        await safe_edit_message(
            query,
            f"⚠️ آیا مطمئن هستید که می‌خواهید دسته‌بندی «{node['title']}» را حذف کنید؟\n\n"
            f"این بخش دارای {total_sub} زیرشاخه مستقیم و {total_items} نمونه‌کار ثبت‌شده است.\n"
            f"(پیام‌های داخل گروه آرشیو پاک نمی‌شوند و فقط از منوی ربات حذف می‌گردند.)",
            confirm_kb,
        )

    elif action == "adm_del_yes":
        node_id = parts[1]
        if node_id == "root" or node_id not in STORE.nodes:
            return
        parent_id = STORE.parents.get(node_id, "root")
        parent = STORE.nodes[parent_id]
        parent["children"] = [c for c in parent.get("children", []) if c["id"] != node_id]
        ok, status_text = await STORE.save()
        text, markup = build_admin_panel(parent_id)
        await safe_edit_message(query, f"🗑 دسته‌بندی حذف شد.\n{status_text}\n\n{text}", markup)


# ==================== دریافت پیام‌های متنی و رسانه‌ای در پی‌وی ====================


async def private_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """مدیریت کلیک دکمه‌های ثابت پایین صفحه و ورودی‌های پنل مدیریت ادمین."""
    if not update.message:
        return

    user_id = update.effective_user.id if update.effective_user else None
    text_in = (update.message.text or "").strip()

    # اولویت اول: دکمه‌های ثابت پایین صفحه
    if text_in == BTN_PORTFOLIO:
        await portfolio_command(update, context)
        return

    if text_in == BTN_ADMIN and is_admin(user_id):
        await admin_command(update, context)
        return

    # اگر کاربر ادمین نیست یا در حالت ورود اطلاعات پنل مدیریت نیست، نادیده بگیر
    if not is_admin(user_id):
        return

    state = context.user_data.get("admin_state")
    if not state:
        return

    action = state["action"]

    # ۱. ثبت عنوان زیرشاخه جدید
    if action == "add_cat_title":
        if not text_in:
            await update.message.reply_text("لطفاً یک عنوان متنی معتبر ارسال کنید.")
            return
        parent_id = state["parent_id"]
        parent = STORE.nodes.get(parent_id)
        if not parent:
            context.user_data.pop("admin_state", None)
            return

        new_id = f"c_{uuid.uuid4().hex[:6]}"
        new_node = {
            "id": new_id,
            "title": text_in,
            "description": f"📂 بخش «{text_in}» — لطفاً گزینه مورد نظر را انتخاب کنید:",
            "items": [],
            "children": [],
        }
        parent.setdefault("children", []).append(new_node)
        context.user_data.pop("admin_state", None)

        _, status_text = await STORE.save()
        panel_text, markup = build_admin_panel(new_id)
        await update.message.reply_text(
            text=f"✅ زیرشاخه «{text_in}» ساخته شد.\n{status_text}\n\n{panel_text}",
            reply_markup=markup,
        )

    # ۲. ویرایش عنوان دسته
    elif action == "edit_title":
        if not text_in:
            await update.message.reply_text("لطفاً یک عنوان متنی معتبر ارسال کنید.")
            return
        node_id = state["node_id"]
        node = STORE.nodes.get(node_id)
        if not node:
            context.user_data.pop("admin_state", None)
            return

        node["title"] = text_in
        context.user_data.pop("admin_state", None)

        _, status_text = await STORE.save()
        panel_text, markup = build_admin_panel(node_id)
        await update.message.reply_text(
            text=f"✅ عنوان به «{text_in}» تغییر یافت.\n{status_text}\n\n{panel_text}",
            reply_markup=markup,
        )

    # ۳. ویرایش متن توضیحات دسته
    elif action == "edit_desc":
        if not text_in:
            await update.message.reply_text("لطفاً متن توضیحات را به‌صورت متنی ارسال کنید.")
            return
        node_id = state["node_id"]
        node = STORE.nodes.get(node_id)
        if not node:
            context.user_data.pop("admin_state", None)
            return

        node["description"] = text_in
        context.user_data.pop("admin_state", None)

        _, status_text = await STORE.save()
        panel_text, markup = build_admin_panel(node_id)
        await update.message.reply_text(
            text=f"✅ متن توضیحات به‌روزرسانی شد.\n{status_text}\n\n{panel_text}",
            reply_markup=markup,
        )

    # ۴. افزودن نمونه‌کار (لینک/عدد یا ارسال مستقیم فایل)
    elif action == "add_items":
        node_id = state["node_id"]
        node = STORE.nodes.get(node_id)
        if not node:
            context.user_data.pop("admin_state", None)
            return

        done_kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "✅ اتمام و بازگشت به پنل",
                        callback_data=f"adm_open:{node_id}",
                    )
                ]
            ]
        )

        # حالت الف: پیام متنی حاوی لینک گروه تاپیک‌دار یا شماره پیام
        if update.message.text:
            ids = extract_message_ids(text_in)
            if not ids:
                await update.message.reply_text(
                    "⚠️ هیچ لینک پیام یا شماره معتبری در متن شما پیدا نشد.\n"
                    "لینک پیام (مثل https://t.me/c/6039556343/3/10) یا فایل نمونه‌کار را ارسال کنید.",
                    reply_markup=done_kb,
                )
                return

            added = []
            for mid in ids:
                if mid not in node["items"]:
                    node["items"].append(mid)
                    added.append(mid)

            if not added:
                await update.message.reply_text(
                    "ℹ️ این شماره‌ها قبلاً در این دسته‌بندی ثبت شده‌اند.",
                    reply_markup=done_kb,
                )
                return

            _, status_text = await STORE.save()
            await update.message.reply_text(
                f"✅ شماره پیام‌های {added} به «{node['title']}» اضافه شد.\n"
                f"{status_text}\n\nمی‌توانید مورد بعدی را بفرستید یا روی «اتمام» بزنید:",
                reply_markup=done_kb,
            )

        # حالت ب: ارسال مستقیم عکس، ویدیو، فایل یا پیام فورواردشده به پی‌وی ربات
        else:
            if ARCHIVE_CHANNEL_ID == 0:
                await update.message.reply_text(
                    "⚠️ شناسه گروه آرشیو تنظیم نشده است.",
                    reply_markup=done_kb,
                )
                return
            try:
                copied = await context.bot.copy_message(
                    chat_id=ARCHIVE_CHANNEL_ID,
                    from_chat_id=update.effective_chat.id,
                    message_id=update.message.message_id,
                )
                new_msg_id = copied.message_id
                if new_msg_id not in node["items"]:
                    node["items"].append(new_msg_id)
                _, status_text = await STORE.save()
                await update.message.reply_text(
                    f"✅ فایل شما با شماره #{new_msg_id} در گروه آرشیو و دسته‌بندی «{node['title']}» ثبت شد.\n"
                    f"{status_text}\n\nمی‌توانید مورد بعدی را بفرستید یا روی «اتمام» بزنید:",
                    reply_markup=done_kb,
                )
            except TelegramError as e:
                await update.message.reply_text(
                    f"❌ خطا در ذخیره فایل در گروه آرشیو:\n{e}",
                    reply_markup=done_kb,
                )


async def post_init(application: Application) -> None:
    """بارگذاری دیتابیس ابری و ثبت دکمه Menu تلگرام در لحظه شروع ربات."""
    await STORE.load()

    # ثبت دکمه Menu آبی کنار کادر تایپ برای همه کاربران
    user_commands = [
        BotCommand("start", "شروع و نمایش دکمه منو"),
        BotCommand("portfolio", "مشاهده دسته‌بندی نمونه‌کارها"),
    ]
    await application.bot.set_my_commands(user_commands)

    # ثبت دستور اضافه /admin در دکمه Menu فقط برای ادمین
    if ADMIN_ID:
        admin_commands = user_commands + [
            BotCommand("admin", "باز کردن پنل مدیریت ربات"),
            BotCommand("cancel", "لغو عملیات جاری مدیریت"),
        ]
        try:
            await application.bot.set_my_commands(
                admin_commands,
                scope=BotCommandScopeChat(chat_id=ADMIN_ID),
            )
        except TelegramError as e:
            logger.warning("ثبت منوی اختصاصی ادمین انجام نشد: %s", e)


def main() -> None:
    app = ApplicationBuilder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("portfolio", portfolio_command))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("cancel", cancel_command))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(
        MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, private_message_handler)
    )

    logger.info("ربات با پنل مدیریت ابری و کیبورد ثابت شروع به کار کرد...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
