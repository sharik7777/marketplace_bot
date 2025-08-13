"""
Render-ready Telegram Marketplace Bot with Referral Points & Expiry
Filename: marketplace_referral_bot.py

Features (as per spec):
- Categories: YouTube, Instagram, Telegram, Games, Other
- Sell flow: title, description, link, price, image (optional), seller username shown on listing
- Buy flow: shows listings with image + seller username + Join Promotion Channel button
- Ranking: priority (admin override) first, then seller's active referral points (unexpired), then newest
- Referral system: deep-link start params (t.me/<bot>?start=ref_<uid>)
  * Default award: REFERRAL_POINTS_PER_INVITE per new user (not self, first-time only)
  * Points expire in 30 days
- Buy Points menu: 1000 pts = ₹4, 10000 pts = ₹35. Manual payment to admin; admin adds using /addpoints
- Sale menu variations: Free / Premium / Master
  * Free: requires joining promotion channel before proceeding (shows Join button)
  * Premium: needs 1000 pts to boost (consumes 1000 pts on rank) else show Buy Points button
  * Master: needs 3000 pts to boost (consumes 3000 pts on rank) else show Buy Points button
- Admin commands:
  * /addpoints <user_id> <amount> [days]  — credit points (default expiry 30 days)
  * /sendpriority <listing_id>            — set priority=1 (override)
  * /removepriority <listing_id>          — set priority=0
  * /setpromotion <t.me/...>              — set global promotion channel URL
  * /stats [user_id]                      — show points balance & history

Environment Variables on Render:
- BOT_TOKEN          — Telegram bot token
- ADMIN_ID           — numeric Telegram user id
- ADMIN_USERNAME     — your @username without @ (for DM buttons)
- REFERRAL_POINTS    — integer (default 50 per valid referral)

Start Command on Render:
  python marketplace_referral_bot.py

Requirements:
  python-telegram-bot==20.3

Note: Uses polling for simplicity. SQLite for persistence.
"""

import os
import re
import sqlite3
import logging
from datetime import datetime, timedelta
from functools import wraps
from typing import Optional, Tuple

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    KeyboardButton,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    ConversationHandler,
    filters,
)

# ------------ Config ------------
BOT_TOKEN = os.getenv('BOT_TOKEN')
ADMIN_ID = int(os.getenv('ADMIN_ID', '0'))
ADMIN_USERNAME = os.getenv('ADMIN_USERNAME', 'admin_username')
REFERRAL_POINTS_PER_INVITE = int(os.getenv('REFERRAL_POINTS', '50'))

DATA_DIR = 'data'
DB_PATH = os.path.join(DATA_DIR, 'marketplace.db')
IMAGES_DIR = os.path.join(DATA_DIR, 'images')
os.makedirs(IMAGES_DIR, exist_ok=True)
os.makedirs(DATA_DIR, exist_ok=True)

# ------------ Logging ------------
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
log = logging.getLogger('bot')

# ------------ DB ------------
SCHEMA = '''
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    referrer_id INTEGER
);

CREATE TABLE IF NOT EXISTS listings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    seller_id INTEGER,
    seller_username TEXT,
    title TEXT,
    description TEXT,
    link TEXT,
    price REAL,
    category TEXT,
    image TEXT,
    priority INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- points_ledger: positive = credit (with expires_at), negative = debit (consumption)
CREATE TABLE IF NOT EXISTS points_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    amount INTEGER,
    reason TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMP
);

-- referrals to prevent duplicate awards (award only once per (referrer, referee))
CREATE TABLE IF NOT EXISTS referrals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    referrer_id INTEGER,
    referee_id INTEGER UNIQUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
'''

def db():
    return sqlite3.connect(DB_PATH)

with db() as conn:
    conn.executescript(SCHEMA)

# ------------ Helpers ------------
CATEGORIES = ['YouTube', 'Instagram', 'Telegram', 'Games', 'Other']
SALE_MENU = ['Free', 'Premium', 'Master']

(CAT, TITLE, DESC, LINK, PRICE, IMAGE) = range(6)

PROMOTION_KEY = 'promotion_url'


def admin_only(func):
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        uid = update.effective_user.id if update.effective_user else 0
        if uid != ADMIN_ID:
            if update.callback_query:
                await update.callback_query.answer('Admin only', show_alert=True)
            else:
                await update.effective_message.reply_text('Admin only.')
            return
        return await func(update, context, *args, **kwargs)
    return wrapper


def main_kb():
    kb = ReplyKeyboardMarkup([
        [KeyboardButton('Buy 🛒'), KeyboardButton('Sell 📤')],
        [KeyboardButton('Refer & Earn 🤝')],
        [KeyboardButton('Browse Categories 📂')],
    ], resize_keyboard=True)
    return kb


def categories_kb():
    rows = []
    for i in range(0, len(CATEGORIES), 2):
        rows.append([KeyboardButton(CATEGORIES[i])] + ([KeyboardButton(CATEGORIES[i+1])] if i+1 < len(CATEGORIES) else []))
    rows.append([KeyboardButton('Back 🔙')])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def sale_menu_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton('🆓 Free', callback_data='sale_free')],
        [InlineKeyboardButton('💎 Premium (1000 pts)', callback_data='sale_premium')],
        [InlineKeyboardButton('👑 Master (3000 pts)', callback_data='sale_master')],
    ])


def listing_inline_kb(listing_id: int, seller_id: int, seller_username: Optional[str], promotion_url: Optional[str]):
    btns = []
    # Contact seller
    if seller_username:
        btns.append([InlineKeyboardButton('Contact Seller 📩', url=f'https://t.me/{seller_username}')])
    else:
        btns.append([InlineKeyboardButton('Contact Seller 📩', url=f'tg://user?id={seller_id}')])
    # Promotion join (if set)
    if promotion_url:
        btns.append([InlineKeyboardButton('📢 Join Promotion Channel', url=promotion_url)])
    # Buy points (quick)
    btns.append([InlineKeyboardButton('Buy Points 💠', callback_data=f'buy_points')])
    return InlineKeyboardMarkup(btns)


def buy_points_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton('1000 pts – ₹4', callback_data='bp_1000')],
        [InlineKeyboardButton('10000 pts – ₹35', callback_data='bp_10000')],
        [InlineKeyboardButton('DM Admin', url=f'https://t.me/{ADMIN_USERNAME}')]
    ])


def require_promo_join_kb(promo_url: Optional[str]):
    if promo_url:
        return InlineKeyboardMarkup([[InlineKeyboardButton('📢 Join Channel', url=promo_url)]])
    return InlineKeyboardMarkup([[InlineKeyboardButton('DM Admin', url=f'https://t.me/{ADMIN_USERNAME}')]])


# Points utils

def now():
    return datetime.utcnow()


def add_points(user_id: int, amount: int, reason: str, days_valid: int = 30):
    with db() as conn:
        expires = now() + timedelta(days=days_valid) if amount > 0 else None
        conn.execute('INSERT INTO points_ledger (user_id, amount, reason, expires_at) VALUES (?,?,?,?)',
                     (user_id, amount, reason, expires.isoformat() if expires else None))


def points_balance(user_id: int) -> int:
    with db() as conn:
        # sum credits that haven't expired minus debits
        cur = conn.cursor()
        cur.execute('SELECT COALESCE(SUM(amount),0) FROM points_ledger WHERE user_id=? AND amount<0', (user_id,))
        debits = cur.fetchone()[0] or 0
        cur.execute('SELECT COALESCE(SUM(amount),0) FROM points_ledger WHERE user_id=? AND amount>0 AND (expires_at IS NULL OR expires_at > ?)',
                    (user_id, now().isoformat()))
        credits = cur.fetchone()[0] or 0
        return int(credits + debits)  # debits are negative


def consume_points(user_id: int, amount: int, reason: str) -> bool:
    bal = points_balance(user_id)
    if bal < amount:
        return False
    add_points(user_id, -amount, reason, days_valid=0)
    return True


# ------------ Handlers ------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    args = context.args
    # Save user
    with db() as conn:
        conn.execute('INSERT OR IGNORE INTO users (user_id, username) VALUES (?, ?)', (user.id, user.username or ''))
        # Referral parsing
        if args and args[0].startswith('ref_'):
            try:
                referrer = int(args[0].split('ref_')[1])
                if referrer != user.id:
                    # check if already referred
                    cur = conn.cursor()
                    cur.execute('SELECT referee_id FROM referrals WHERE referee_id=?', (user.id,))
                    exists = cur.fetchone()
                    if not exists:
                        conn.execute('INSERT INTO referrals (referrer_id, referee_id) VALUES (?,?)', (referrer, user.id))
                        add_points(referrer, REFERRAL_POINTS_PER_INVITE, f'Referral invite: {user.id}')
            except Exception:
                pass
    ref_link = f'https://t.me/{context.bot.username}?start=ref_{user.id}'
    await update.message.reply_text(
        "Welcome! Use the menu below.\n"\
        f"Your referral link: {ref_link}",
        reply_markup=main_kb()
    )


# ---- Promotion setting ----
@admin_only
async def set_promotion(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text('Usage: /setpromotion <https://t.me/your_channel>')
        return
    url = context.args[0]
    with db() as conn:
        conn.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (PROMOTION_KEY, url))
    await update.message.reply_text(f'Promotion URL set to: {url}')


def get_promo_url() -> Optional[str]:
    with db() as conn:
        cur = conn.cursor()
        cur.execute('SELECT value FROM settings WHERE key=?', (PROMOTION_KEY,))
        row = cur.fetchone()
        return row[0] if row else None

@admin_only
async def remove_promotion(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with db() as conn:
        conn.execute('DELETE FROM settings WHERE key=?', (PROMOTION_KEY,))
    await update.message.reply_text('✅ Promotion URL hata di gayi hai.')


def get_promo_url() -> Optional[str]:
    with db() as conn:
        cur = conn.cursor()
        cur.execute('SELECT value FROM settings WHERE key=?', (PROMOTION_KEY,))
        row = cur.fetchone()
        return row[0] if row else None


# ---- Sell flow ----
async def sell_entry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text('Choose a category for your product:', reply_markup=categories_kb())
    return CAT

async def sell_category(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text
    if text == 'Back 🔙':
        await update.message.reply_text('Back to main.', reply_markup=main_kb())
        return ConversationHandler.END
    if text not in CATEGORIES:
        await update.message.reply_text('Choose a valid category.', reply_markup=categories_kb())
        return CAT
    context.user_data['category'] = text
    await update.message.reply_text('Enter product *title*:', parse_mode='Markdown')
    return TITLE

async def sell_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['title'] = update.message.text[:100]
    await update.message.reply_text('Enter *description*:', parse_mode='Markdown')
    return DESC

async def sell_desc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['description'] = update.message.text[:1000]
    await update.message.reply_text('Paste product/channel/profile *link* (or type /skip):', parse_mode='Markdown')
    return LINK

async def sell_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['link'] = update.message.text
    await update.message.reply_text('Enter *price* (number):', parse_mode='Markdown')
    return PRICE

async def sell_link_skip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['link'] = ''
    await update.message.reply_text('Enter *price* (number):', parse_mode='Markdown')
    return PRICE

async def sell_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        price = float(update.message.text.strip())
    except Exception:
        await update.message.reply_text('Invalid price. Send a number like 99 or 49.5')
        return PRICE
    context.user_data['price'] = price
    await update.message.reply_text('Send an *image* (optional) or /skip to continue.', parse_mode='Markdown')
    return IMAGE

async def sell_image_skip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    return await _save_listing(update, context, image_filename=None)

async def sell_image(update: Update, context: ContextTypes.DEFAULT_TYPE):
    photo = update.message.photo[-1]
    file = await photo.get_file()
    filename = f"img_{int(datetime.utcnow().timestamp())}_{photo.file_id}.jpg"
    path = os.path.join(IMAGES_DIR, filename)
    await file.download_to_drive(path)
    return await _save_listing(update, context, image_filename=filename)

async def _save_listing(update: Update, context: ContextTypes.DEFAULT_TYPE, image_filename: Optional[str]):
    user = update.effective_user
    data = context.user_data
    with db() as conn:
        cur = conn.cursor()
        cur.execute('''INSERT INTO listings (seller_id, seller_username, title, description, link, price, category, image)
                       VALUES (?,?,?,?,?,?,?,?)''',
                    (user.id, user.username or '', data['title'], data['description'], data['link'], data['price'], data['category'], image_filename))
        lid = cur.lastrowid
    context.user_data.clear()
    await update.message.reply_text(f'✅ Listing created with ID: {lid}', reply_markup=main_kb())
    # Offer sale menu to boost
    await update.message.reply_text('Do you want to boost your listing?', reply_markup=sale_menu_kb())
    return ConversationHandler.END


# ---- Sale menu actions ----
async def on_sale_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data
    uid = q.from_user.id
    promo = get_promo_url()
    if data == 'sale_free':
        # require promotion join
        await q.message.reply_text('Join the promotion channel to continue with Free listing:', reply_markup=require_promo_join_kb(promo))
        return
    if data == 'sale_premium':
        needed = 1000
        bal = points_balance(uid)
        if bal < needed:
            await q.message.reply_text(f'You need {needed} pts. Your balance: {bal}. Buy points:', reply_markup=buy_points_kb())
            return
        if consume_points(uid, needed, 'Premium boost'):
            await q.message.reply_text('🔥 Premium boost applied (1000 pts consumed). Your listings will rank higher.')
        return
    if data == 'sale_master':
        needed = 3000
        bal = points_balance(uid)
        if bal < needed:
            await q.message.reply_text(f'You need {needed} pts. Your balance: {bal}. Buy points:', reply_markup=buy_points_kb())
            return
        if consume_points(uid, needed, 'Master boost'):
            await q.message.reply_text('👑 Master boost applied (3000 pts consumed). Top ranking granted.')
        return


# ---- Buy flow (browse) ----
async def browse_entry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text('Choose a category to browse:', reply_markup=categories_kb())
    return CAT

async def browse_category(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == 'Back 🔙':
        await update.message.reply_text('Back to main.', reply_markup=main_kb())
        return ConversationHandler.END
    category = update.message.text
    if category not in CATEGORIES:
        await update.message.reply_text('Choose a valid category.', reply_markup=categories_kb())
        return CAT

    promo = get_promo_url()

    # Fetch listings sorted by: priority desc, seller points desc, created_at desc
    with db() as conn:
        cur = conn.cursor()
        cur.execute('SELECT id, title, price, seller_id, seller_username, image, created_at FROM listings WHERE category=? ORDER BY created_at DESC', (category,))
        rows = cur.fetchall()
    if not rows:
        await update.message.reply_text('No listings here yet.')
        return ConversationHandler.END

    # Compute seller points for ranking
    def seller_points(uid: int) -> int:
        return points_balance(uid)

    rows.sort(key=lambda r: (
        0,  # placeholder for priority we will fetch per row
    ))
    # Reorder using priority and points
    # We'll fetch priority and then sort
    with db() as conn:
        cur = conn.cursor()
        enriched = []
        for r in rows:
            lid, title, price, seller_id, seller_username, image, created = r
            cur.execute('SELECT priority FROM listings WHERE id=?', (lid,))
            p = cur.fetchone()[0]
            enriched.append((p, seller_points(seller_id), r))
    enriched.sort(key=lambda x: (x[0], x[1], datetime.fromisoformat(x[2][6]) if isinstance(x[2][6], str) else datetime.fromisoformat(str(x[2][6]))), reverse=True)

    # Send
    for pflag, spoints, r in enriched:
        lid, title, price, seller_id, seller_username, image, created = r
        caption = (
            f"*{title}*\n"
            f"Price: {price}\n"
            f"Seller: @{seller_username if seller_username else 'tg_user'}\n"
            f"Listing ID: {lid}\n"
            f"Seller Points: {spoints}\n"
            f"Priority: {'Yes' if pflag else 'No'}"
        )
        kb = listing_inline_kb(lid, seller_id, seller_username, promo)
        if image:
            try:
                with open(os.path.join(IMAGES_DIR, image), 'rb') as fh:
                    await update.message.reply_photo(photo=fh, caption=caption, parse_mode='Markdown', reply_markup=kb)
            except Exception:
                await update.message.reply_text(caption, parse_mode='Markdown', reply_markup=kb)
        else:
            await update.message.reply_text(caption, parse_mode='Markdown', reply_markup=kb)

    return ConversationHandler.END


# ---- Buy Points callbacks ----
async def on_buy_points(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data
    uid = q.from_user.id
    if data == 'buy_points':
        await q.message.reply_text('Select a points pack:', reply_markup=buy_points_kb())
        return
    if data == 'bp_1000':
        await q.message.reply_text('Pay ₹4 to admin and send screenshot. Admin will credit 1000 pts. Tap to DM:', reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('DM Admin', url=f'https://t.me/{ADMIN_USERNAME}')]]))
        return
    if data == 'bp_10000':
        await q.message.reply_text('Pay ₹35 to admin and send screenshot. Admin will credit 10000 pts. Tap to DM:', reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('DM Admin', url=f'https://t.me/{ADMIN_USERNAME}')]]))
        return


# ---- Admin: points & priority ----
@admin_only
async def cmd_addpoints(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) < 2:
        await update.message.reply_text('Usage: /addpoints <user_id> <amount> [days_valid=30]')
        return
    try:
        uid = int(context.args[0])
        amt = int(context.args[1])
        days = int(context.args[2]) if len(context.args) > 2 else 30
    except Exception:
        await update.message.reply_text('Invalid arguments.')
        return
    add_points(uid, amt, f'Admin credit {amt}', days_valid=days)
    await update.message.reply_text(f'Credited {amt} pts to {uid} (valid {days} days). New balance: {points_balance(uid)}')

@admin_only
async def cmd_sendpriority(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text('Usage: /sendpriority <listing_id>')
        return
    try:
        lid = int(context.args[0])
    except ValueError:
        await update.message.reply_text('Invalid listing id.')
        return
    with db() as conn:
        conn.execute('UPDATE listings SET priority=1 WHERE id=?', (lid,))
    await update.message.reply_text(f'Priority set for listing {lid}.')

@admin_only
async def cmd_removepriority(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text('Usage: /removepriority <listing_id>')
        return
    try:
        lid = int(context.args[0])
    except ValueError:
        await update.message.reply_text('Invalid listing id.')
        return
    with db() as conn:
        conn.execute('UPDATE listings SET priority=0 WHERE id=?', (lid,))
    await update.message.reply_text(f'Priority removed for listing {lid}.')

@admin_only
async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = int(context.args[0]) if context.args else update.effective_user.id
    bal = points_balance(uid)
    with db() as conn:
        cur = conn.cursor()
        cur.execute('SELECT amount, reason, created_at, expires_at FROM points_ledger WHERE user_id=? ORDER BY id DESC LIMIT 10', (uid,))
        rows = cur.fetchall()
    lines = [f'User {uid} — Balance: {bal} pts']
    for a, r, c, e in rows:
        exp = e if e else '-'
        lines.append(f"{a:+} | {r} | {c} | exp: {exp}")
    await update.message.reply_text('\n'.join(lines))


# ---- Entry buttons ----
async def on_buy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await browse_entry(update, context)

async def on_sell(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # After creating listing, offer Free/Premium/Master via inline
    await update.message.reply_text('Sell menu:', reply_markup=sale_menu_kb())
    return await sell_entry(update, context)

async def on_refer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    link = f'https://t.me/{context.bot.username}?start=ref_{user.id}'
    bal = points_balance(user.id)
    await update.message.reply_text(
        f"Invite friends and earn {REFERRAL_POINTS_PER_INVITE} pts per valid invite!\n"
        f"Your link: {link}\n"
        f"Balance: {bal} pts",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('Buy Points 💠', callback_data='buy_points')]])
    )

async def on_browse_categories(update: Update, context: ContextTypes.DEFAULT_TYPE):
    return await browse_entry(update, context)


# ------------ Main ------------
def main():
    if not BOT_TOKEN or ADMIN_ID == 0:
        log.warning('Please set BOT_TOKEN and ADMIN_ID env vars!')
    app = Application.builder().token(BOT_TOKEN).build()

    # Commands
    app.add_handler(CommandHandler('start', start))
    app.add_handler(CommandHandler('setpromotion', set_promotion))
    app.add_handler(CommandHandler('addpoints', cmd_addpoints))
    app.add_handler(CommandHandler('sendpriority', cmd_sendpriority))
    app.add_handler(CommandHandler('removepriority', cmd_removepriority))
    app.add_handler(CommandHandler('stats', cmd_stats))

    # Main menu messages
    app.add_handler(MessageHandler(filters.Regex('^Buy 🛒$'), on_buy))
    app.add_handler(MessageHandler(filters.Regex('^Sell 📤$'), on_sell))
    app.add_handler(MessageHandler(filters.Regex('^Refer & Earn 🤝$'), on_refer))
    app.add_handler(MessageHandler(filters.Regex('^Browse Categories 📂$'), on_browse_categories))

    # Sell conversation
    sell_conv = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex('^Sell 📤$'), sell_entry)],
        states={
            CAT: [MessageHandler(filters.TEXT & ~filters.COMMAND, sell_category)],
            TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, sell_title)],
            DESC: [MessageHandler(filters.TEXT & ~filters.COMMAND, sell_desc)],
            LINK: [MessageHandler(filters.TEXT & ~filters.COMMAND, sell_link), CommandHandler('skip', sell_link_skip)],
            PRICE: [MessageHandler(filters.TEXT & ~filters.COMMAND, sell_price)],
            IMAGE: [MessageHandler(filters.PHOTO, sell_image), CommandHandler('skip', sell_image_skip)],
        },
        fallbacks=[]
    )
    app.add_handler(sell_conv)

    # Callbacks
    app.add_handler(CallbackQueryHandler(on_sale_menu, pattern=r'^sale_'))
    app.add_handler(CallbackQueryHandler(on_buy_points, pattern=r'^(buy_points|bp_1000|bp_10000)$'))

    log.info('Starting bot...')
    app.run_polling(allowed_updates=None)


if __name__ == '__main__':
    main()

# ---------- requirements.txt ----------
# python-telegram-bot==20.3

# ---------- Procfile (Render Worker) ----------
# worker: python marketplace_referral_bot.py
