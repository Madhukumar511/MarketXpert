import os
import time
import threading
import logging
import sqlite3
import psycopg2
import telebot
import yfinance as yf
from google import genai
from telebot import types
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
from flask import Flask
from datetime import datetime
import requests
from waitress import serve  # 👈 Added Waitress for production deployment

# ==========================================
# 1. CONFIGURATION & STRICT LOGGING
# ==========================================
BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
GEMINI_KEY = os.environ.get("GEMINI_API_KEY")
DATABASE_URL = os.environ.get("DATABASE_URL")

# COMMUNITY CHANNEL SETUP
REQUIRED_CHANNEL = "@Market_Xpert_Community"

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

bot = telebot.TeleBot(BOT_TOKEN, threaded=True)

# Strict AI Initialization
if GEMINI_KEY:
    ai_client = genai.Client()
else:
    logger.error("FATAL: GEMINI_API_KEY is missing. AI features will fail.")
    ai_client = None

app = Flask(__name__)

@app.route('/')
def home():
    return "MarketXpert v9.5 (Gatekeeper Active) System Online", 200

def run_flask():
    port = int(os.environ.get("PORT", 10000))
    # 👈 Replaced Flask app.run() with Waitress for production
    serve(app, host="0.0.0.0", port=port)

# ==========================================
# 2. DATABASE ARCHITECTURE
# ==========================================
def get_db_connection():
    try:
        if DATABASE_URL:
            return psycopg2.connect(DATABASE_URL, sslmode='require')
        return sqlite3.connect('market_data.db', check_same_thread=False)
    except Exception as e:
        logger.error(f"Database Connection Error: {e}")
        return None

def init_db():
    conn = get_db_connection()
    if not conn: return
    try:
        cur = conn.cursor()
        if DATABASE_URL:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS trades (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT,
                    symbol TEXT,
                    buy_price REAL,
                    quantity INTEGER,
                    timestamp TEXT
                );
            """)
        else:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    symbol TEXT,
                    buy_price REAL,
                    quantity INTEGER,
                    timestamp TEXT
                );
            """)
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        logger.error(f"Table Creation Error: {e}")

# ==========================================
# 3. CORE UTILS & SAFETY GATEKEEPERS
# ==========================================
def is_subscribed(user_id):
    """Checks if the user is a member of the required community."""
    try:
        status = bot.get_chat_member(REQUIRED_CHANNEL, user_id).status
        return status in ['member', 'administrator', 'creator']
    except Exception as e:
        logger.error(f"Error checking channel membership: {e}")
        return False

def check_sub(m):
    """Used by main menus to verify subscription without clearing states."""
    if not is_subscribed(m.from_user.id):
        bot.reply_to(m, "🛑 Ladies and Gentlemen You have left the community! You must join back to use the bot.Type /start to see the link.")
        return False
    return True

def is_command_interrupt(m):
    """Used ONLY in step-handlers to prevent getting stuck if a user clicks a menu button."""
    if not check_sub(m): 
        bot.clear_step_handler_by_chat_id(chat_id=m.chat.id)
        return True

    if not m.text: return False
    
    menu_emojis = ['💼', '🧠', '➕', '🔎', '⚙️', '📈', '🏦', '📊', '📰', '🚀', '📚', '💡']
    if m.text.startswith('/') or any(emoji in m.text for emoji in menu_emojis):
        bot.reply_to(m, "🛑 **State Cleared.** You selected a new menu option. Please click it one more time to proceed.", parse_mode="Markdown")
        bot.clear_step_handler_by_chat_id(chat_id=m.chat.id)
        return True
    return False

def get_live_price(symbol):
    try:
        if not symbol.endswith(".NS") and not symbol.endswith(".BO"):
            symbol += ".NS"
        ticker = yf.Ticker(symbol)
        return float(ticker.fast_info['last_price'])
    except Exception as e:
        return None

# 🛡️ SAFETY MECHANISM: CIRCUIT BREAKER
def check_circuit_breaker(user_id):
    """Calculates portfolio drawdown to act as a Risk Gatekeeper."""
    conn = get_db_connection()
    if not conn: return False, 0
    
    cur = conn.cursor()
    cur.execute("SELECT symbol, buy_price, quantity FROM trades WHERE user_id = %s", (user_id,))
    trades = cur.fetchall()
    conn.close()

    if not trades: return False, 0

    total_invested = 0
    total_current = 0
    price_cache = {}

    for sym, buy_price, qty in trades:
        invested = buy_price * qty
        total_invested += invested
        
        if sym not in price_cache:
            price_cache[sym] = get_live_price(sym)
            
        live_price = price_cache[sym]
        if live_price:
            total_current += live_price * qty
        else:
            total_current += invested # Fallback if API fails

    if total_invested > 0:
        drawdown_pct = ((total_current - total_invested) / total_invested) * 100
        # Circuit Breaker Limit: If down more than 2%
        if drawdown_pct <= -2.0:
            return True, drawdown_pct
            
    return False, 0

def call_ai(prompt):
    if not ai_client:
        return "🛑 **SYSTEM ERROR:** `GEMINI_API_KEY` is missing."
    try:
        response = ai_client.models.generate_content(
            model='gemini-2.5-flash',
            contents=prompt,
            config={"tools": [{"google_search": {}}]}
        )
        return response.text
    except Exception as e:
        logger.error(f"AI API Failure: {e}")
        return f"⚠️ **API Error:** {str(e)}"

# ==========================================
# 4. PORTFOLIO GENERATION
# ==========================================
def get_portfolio_text(user_id):
    conn = get_db_connection()
    if not conn: return "⚠️ Database offline.", False
    
    cur = conn.cursor()
    cur.execute("SELECT id, symbol, buy_price, quantity FROM trades WHERE user_id = %s", (user_id,))
    trades = cur.fetchall()
    conn.close()

    if not trades:
        return "📭 **Portfolio Empty.** Tap ➕ Add Trade.", None

    fetch_time = datetime.now().strftime("%H:%M:%S IST")
    report = f"💼 **PORTFOLIO STATEMENT**\n_Data fetched at {fetch_time}_\n\n"
    
    total_invested = total_current = 0
    price_cache = {}

    for t in trades:
        trade_id, sym, buy_price, qty = t
        if sym not in price_cache:
            price_cache[sym] = get_live_price(sym)
        live_price = price_cache[sym]

        invested = buy_price * qty
        total_invested += invested
        
        if live_price:
            current_val = live_price * qty
            total_current += current_val
            pnl = current_val - invested
            pnl_percent = (pnl / invested) * 100
            icon = "🟢" if pnl >= 0 else "🔴"
            report += (f"🆔 **ID: {trade_id}** | {icon} **{sym}**\n"
                       f"   Qty: {qty} | Buy: ₹{buy_price} | CMP: ₹{live_price:.2f}\n"
                       f"   P/L: ₹{pnl:.2f} ({pnl_percent:.2f}%)\n"
                       f"   ------------------------\n")
        else:
            report += f"🆔 **ID: {trade_id}** | ⚠️ **{sym}**: API Unavailable\n   ------------------------\n"

    total_pnl = total_current - total_invested
    net_icon = "📈" if total_pnl >= 0 else "📉"
    report += (f"\n💰 **Invested:** ₹{total_invested:,.2f}\n"
               f"🏦 **Current:** ₹{total_current:,.2f}\n"
               f"{net_icon} **NET P/L:** ₹{total_pnl:,.2f}")
    return report, True

def generate_portfolio_keyboard():
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton("🔄 Refresh", callback_data="port_refresh"),
        InlineKeyboardButton("🧠 Analyze", callback_data="port_analyze")
    )
    markup.add(
        InlineKeyboardButton("➕ Add", callback_data="port_add"),
        InlineKeyboardButton("❌ Remove", callback_data="port_remove")
    )
    return markup

# ==========================================
# 5. UI MEGA-MENU & BOT INTRO
# ==========================================
@bot.message_handler(commands=['start', 'menu'])
def send_welcome(m):
    if not is_subscribed(m.from_user.id):
        markup = InlineKeyboardMarkup()
        markup.add(InlineKeyboardButton("📢 Join Our Community", url=f"https://t.me/{REQUIRED_CHANNEL.replace('@', '')}"))
        markup.add(InlineKeyboardButton("✅ I have joined!", callback_data="check_sub"))
        bot.send_message(
            m.chat.id, 
            "🛑 **Access Denied!**\n\nLadies and Gentlemen,to use MarketXpert,you must be a member of our official community channel.Please join to unlock all features.", 
            parse_mode="Markdown", 
            reply_markup=markup
        )
        return

    intro_text = (
        "👋 **Welcome to MarketXpert v1.356!** 🚀\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "🕉️ कर्मण्येवाधिकारस्ते मा फलेषु कदाचन । \n"
        "मा कर्मफलहेतुर्भूर्मा ते सङ्गोऽस्त्वकर्मणि ॥\n"
        "Your intelligent, AI-powered Indian Stock Market assistant. "
        "Whether you're a beginner learning the ropes or a seasoned trader analyzing setups, "
        "I provide pure data, actionable insights, and probability-based verdicts—no fluff!\n\n"
        "🌟 **HIGHLIGHTED FEATURES:**\n"
        "💡 **Match Portfolio Help:** Enter a budget and get 5 custom, long-term portfolio suggestions.\n"
        "🧠 **Analyze Portfolio:** Let AI review your entire portfolio for risk and sector diversification.\n"
        "🎯 **Deep ML Analysis:** Get immediate Support/Resistance levels and Buy/Wait verdicts for any stock.\n"
        "💼 **Live Portfolio Tracker:** Paper-trade your ideas! Add stocks and monitor your Net P&L in real-time.\n"
        "⚙️ **Trade Matching:** Custom AI signals for *Delivery*, *MTF*, or *Intraday* strategies.\n"
        "💰 **Smart SIP Engines:** Enter your budget, and the AI finds the mathematically 'Best Fit' asset.\n\n"
        "⚠️ *Disclaimer: AI outputs are predictive models for educational tracking and do NOT constitute SEBI-registered financial advice.*\n\n"
        "Referal Link:\n"
        "Angel One\n"
        "Open your Trading & Investment account with Angel One for FREE \n"
        "You will get:\n"
        "✅ All trades in Rs.20 💹\n"
        "✅ Quick SIP in Direct MF ⚡\n"
        "✅ 1Lac MTF @ 0% interest 💰\n"
        "Download only using my referral link to get Free Demat Account⬇\n"
        "https://angel-one.onelink.me/Wjgr/z8xozoo9\n"
        "link may expire within 48hrs\n"
        "Get upto ₹200 cashback coupon\n\n"
        "Groww\n"
        "Hey! Ready to start your investment journey? \n"
        "I use Groww for all my investing and trading needs.\n"
        "You can open a free demat account today using my referral\n"
        "code :DDRTC9 or \n"
        "simply click the link below: https://app.groww.in/v3cO/uuny33aa\n\n"
        "Get upto ₹100 cashback coupon\n\n"
        "👇 **Choose an option from the menu below to get started!**\n\n"
    )
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    markup.add("💼 Portfolio", "🧠 Analyze Portfolio")
    markup.add("💡 Match Portfolio Help", "➕ Add Trade")
    markup.add("🔎 Analyze Stock", "📈 SIP Stock")
    markup.add("⚙️ Match Delivery", "⚙️ Match MTF")
    markup.add("⚙️ Match Intraday", "🏦 SIP Mutual Fund")
    markup.add("📊 Fundamental Peers", "📊 Volatility Peers")
    markup.add("📰 Fact Check News", "🚀 IPO Calendar")
    markup.add("📚 Help Delivery", "📚 Help MTF", "📚 Help Intraday")
    
    bot.send_message(m.chat.id, intro_text, parse_mode="Markdown", reply_markup=markup, disable_web_page_preview=True)

@bot.callback_query_handler(func=lambda call: call.data == "check_sub")
def verify_subscription(call):
    if is_subscribed(call.from_user.id):
        bot.delete_message(call.message.chat.id, call.message.message_id)
        send_welcome(call.message)
    else:
        bot.answer_callback_query(call.id, "⚠️ Ladies and Gentlemen.You still not joined our community channel yet!.Please join first.", show_alert=True)

# =========================================
# 6. PORTFOLIO LOGIC
# ==========================================
@bot.message_handler(func=lambda m: m.text == "💼 Portfolio")
def show_portfolio(m):
    if not check_sub(m): return 
    msg = bot.reply_to(m, "🔄 Querying external exchanges...")
    text, has_trades = get_portfolio_text(m.from_user.id)
    bot.edit_message_text(text, chat_id=m.chat.id, message_id=msg.message_id, parse_mode="Markdown", reply_markup=generate_portfolio_keyboard() if has_trades else None)

@bot.callback_query_handler(func=lambda call: call.data.startswith('port_'))
def portfolio_callbacks(call):
    if not is_subscribed(call.from_user.id):
        bot.answer_callback_query(call.id, "🛑 You left the community! You must join back.", show_alert=True)
        return

    bot.answer_callback_query(call.id)
    if call.data == "port_refresh":
        text, has_trades = get_portfolio_text(call.from_user.id)
        bot.edit_message_text(text, chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="Markdown", reply_markup=generate_portfolio_keyboard() if has_trades else None)
    elif call.data == "port_add":
        msg = bot.send_message(call.message.chat.id, "✍️ Enter the Stock name to add (e.g., TCS):")
        bot.register_next_step_handler(msg, add_trade_step2)
    elif call.data == "port_remove":
        msg = bot.send_message(call.message.chat.id, "🗑️ Reply with the exact **ID number** of the trade to delete:")
        bot.register_next_step_handler(msg, remove_trade_process)
    elif call.data == "port_analyze":
        execute_portfolio_analysis(call.message, call.from_user.id)

def remove_trade_process(m):
    if is_command_interrupt(m): return 
    try:
        trade_id = int(m.text)
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("DELETE FROM trades WHERE id = %s AND user_id = %s", (trade_id, m.from_user.id))
        conn.commit()
        deleted = cur.rowcount
        conn.close()
        if deleted > 0: bot.reply_to(m, f"✅ Trade ID {trade_id} purged. Check 💼 Portfolio.")
        else: bot.reply_to(m, "⚠️ Authentication failed or ID does not exist.")
    except ValueError:
        bot.reply_to(m, "⚠️ Type error: ID must be an integer.")

@bot.message_handler(func=lambda m: m.text == "➕ Add Trade")
def add_trade_step1(m):
    if not check_sub(m): return 
    
    # 🛡️ SAFETY MECHANISM: TRIPPING THE CIRCUIT BREAKER
    bot.send_chat_action(m.chat.id, 'typing')
    is_tripped, drawdown = check_circuit_breaker(m.from_user.id)
    if is_tripped:
        bot.send_message(
            m.chat.id, 
            f"🛑 **CIRCUIT BREAKER TRIPPED!** 🛑\n\n"
            f"Your virtual portfolio has a severe drawdown of **{drawdown:.2f}%**.\n"
            f"The **Gatekeeper Risk System** strongly advises halting trading to prevent further losses.\n\n"
            f"*(You may still proceed manually, but caution is advised)*", 
            parse_mode="Markdown"
        )
    
    msg = bot.reply_to(m, "✍️ Enter the Stock name (e.g., TCS):")
    bot.register_next_step_handler(msg, add_trade_step2)

def add_trade_step2(m):
    if is_command_interrupt(m): return
    symbol = m.text.upper().replace(" ", "")
    msg = bot.reply_to(m, f"🔢 Enter Share Quantity for {symbol}:")
    bot.register_next_step_handler(msg, add_trade_step3, symbol)

def add_trade_step3(m, symbol):
    if is_command_interrupt(m): return
    try:
        qty = int(m.text)
        msg = bot.reply_to(m, f"💰 Enter your executed Buy Price for {symbol}:")
        bot.register_next_step_handler(msg, add_trade_step4, symbol, qty)
    except ValueError:
        bot.reply_to(m, "⚠️ Format error: Quantity must be a whole number. Aborting.")

def add_trade_step4(m, symbol, qty):
    if is_command_interrupt(m): return
    try:
        price = float(m.text)
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("INSERT INTO trades (user_id, symbol, buy_price, quantity, timestamp) VALUES (%s, %s, %s, %s, %s)", 
                    (m.from_user.id, symbol, price, qty, datetime.now().isoformat()))
        conn.commit()
        conn.close()
        bot.reply_to(m, f"✅ **Execution Logged:** {qty} x {symbol} @ ₹{price}")
    except ValueError:
        bot.reply_to(m, "⚠️ Format error: Price must be a number/decimal. Aborting.")

# ==========================================
# 6.5 DEEP PORTFOLIO ANALYSIS
# ==========================================
@bot.message_handler(commands=['analyzeportfolio'])
@bot.message_handler(func=lambda m: m.text == "🧠 Analyze Portfolio")
def handle_portfolio_analysis(m):
    if not check_sub(m): return 
    execute_portfolio_analysis(m, m.from_user.id)

def execute_portfolio_analysis(message, user_id):
    bot.send_chat_action(message.chat.id, 'typing')
    
    conn = get_db_connection()
    if not conn:
        bot.send_message(message.chat.id, "⚠️ Database offline.")
        return
        
    cur = conn.cursor()
    cur.execute("SELECT symbol, buy_price, quantity FROM trades WHERE user_id = %s", (user_id,))
    trades = cur.fetchall()
    conn.close()

    if not trades:
        bot.send_message(message.chat.id, "📭 **Portfolio Empty.** Add trades before running an analysis!")
        return

    portfolio_details = ", ".join([f"{t[2]} shares of {t[0]} at ₹{t[1]}" for t in trades])
    
    prompt = (
        f"Act as a strict quantitative portfolio manager. Evaluate this Indian stock portfolio: {portfolio_details}. "
        f"Search live market context for these assets. Provide a brutal, quantitative assessment using exactly this format:\n\n"
        f"🛡️ Risk Profile: [1 short sentence on overall risk based on the assets]\n"
        f"🥧 Sector Exposure: [1 sentence identifying heavy sector concentration or good spread]\n"
        f"⚖️ Diversification Verdict: [Poor / Fair / Excellent] - [1 sentence explaining why]\n"
        f"🎯 Actionable Insight: [1 strict recommendation on what sector to add or reduce]"
    )
    
    bot.send_message(message.chat.id, f"🧠 **Deep Portfolio Analysis:**\n\n{call_ai(prompt)}", parse_mode="Markdown")

# ==========================================
# 7. MATCH PORTFOLIO HELP (LONG-TERM ALLOCATOR)
# ==========================================
@bot.message_handler(commands=['matchportfoliohelp'])
@bot.message_handler(func=lambda m: m.text == "💡 Match Portfolio Help")
def match_portfolio_help_step1(m):
    if not check_sub(m): return 
    msg = bot.reply_to(m, "💡 **Match Portfolio Help (Long-Term Strategy)**\n\nLet's build a customized, long-term portfolio for you. Enter your total intended investment budget (in ₹):", parse_mode="Markdown")
    bot.register_next_step_handler(msg, process_portfolio_help)

def process_portfolio_help(m):
    if is_command_interrupt(m): return
    budget_str = m.text.strip().replace(',', '')
    
    if not budget_str.isdigit() or int(budget_str) <= 0:
        bot.reply_to(m, "⚠️ Format error: Budget must be a positive number. Please click the menu button to try again.")
        return

    budget = int(budget_str)
    bot.send_chat_action(m.chat.id, 'typing')

    # 🛡️ SAFETY MECHANISM: CONFIDENCE-WEIGHTED SIZING INJECTED
    prompt = (
        f"Act as an expert quantitative wealth manager specializing in the Indian Stock Market. "
        f"A user wants to invest exactly ₹{budget} for LONG-TERM wealth creation. "
        f"Create EXACTLY 5 distinct portfolio strategy suggestions (e.g., Blue-Chip, High-Growth, Dividend Yield). "
        f"For each suggestion, select between 2 to 10 high-quality Indian stocks. "
        f"🛡️ SAFETY MECHANISM (Confidence-Weighted Sizing): Allocate heavier capital (larger quantities) to highly confident/safe stocks, and micro-allocations to volatile/risky ones. "
        f"You MUST calculate the approximate quantity of each stock to buy so the total equals roughly ₹{budget}. "
        f"Format EXACTLY like this:\n\n"
        f"📌 **Suggestion 1: [Theme/Strategy Name]**\n"
        f"• [Stock Name] : [Quantity] shares @ ~₹[Price] each\n"
        f"• [Stock Name] : [Quantity] shares @ ~₹[Price] each\n"
        f"*(Total: ~₹[Calculated Total])*\n\n"
        f"...and so on for all 5 suggestions. Keep explanations extremely brief. Do NOT use complex markdown tables."
    )
    
    response_text = call_ai(prompt)
    
    try:
        bot.reply_to(m, f"⏳ **Analyzing Budget: ₹{budget:,.2f}**\n_Target: Long-Term Profit_\n\n{response_text}", parse_mode="Markdown")
    except Exception as e:
        logger.error(f"Markdown Error in Match Portfolio Help: {e}")
        bot.reply_to(m, f"⏳ Analyzing Budget: ₹{budget:,.2f}\nTarget: Long-Term Profit\n\n{response_text}")

# ==========================================
# 8. ML SHORT-FORMAT TRADING SIGNALS
# ==========================================
@bot.message_handler(commands=['matchdelivery', 'matchmtf', 'matchintraday'])
@bot.message_handler(func=lambda m: m.text in ["⚙️ Match Delivery", "⚙️ Match MTF", "⚙️ Match Intraday"])
def match_trading(m):
    if not check_sub(m): return 
    command = m.text.replace('/', '').replace('⚙️ ', '').lower()
    mode = command.replace('match', '').strip().upper()
    msg = bot.reply_to(m, f"🔍 Enter the Stock name to compute a predictive **{mode}** ML signal:")
    bot.register_next_step_handler(msg, lambda step_msg: process_trading_match(step_msg, mode))

def process_trading_match(m, mode):
    if is_command_interrupt(m): return
    stock = m.text.strip()
    bot.send_chat_action(m.chat.id, 'typing')
    
    # 🛡️ SAFETY MECHANISM: GATEKEEPER CONFIDENCE SCORE INJECTED
    prompt = (
        f"Act as a quantitative predictive ML model and strict risk manager. Search live data for the Indian stock '{stock}'. "
        f"Apply a best-fit algorithm to evaluate it purely for a {mode} trade based on historical patterns and current momentum. "
        f"DO NOT write paragraphs. Output EXACTLY in this short format:\n\n"
        f"📉 1D Status: [X]% | 📅 1W Status: [X]% | 🗓️ 1M Status: [X]%\n"
        f"📊 52W H/L: ₹[High] / ₹[Low]\n"
        f"💰 Financial Context: [1 short sentence on latest news/volume driving the model's score]\n"
        f"🎯 Best-Fit Decision: [Strictly choose ONE: STRONG BUY / BUY / WAIT (Target: ₹X) / AVOID]\n"
        f"🛡️ Gatekeeper Confidence: [0.0 to 1.0 score based on risk parameters]\n"
        f"🎲 Win Probability: [X]%"
    )
    bot.reply_to(m, f"⚙️ **{mode} ML Signal: {stock.upper()}**\n\n{call_ai(prompt)}", parse_mode="Markdown")

@bot.message_handler(commands=['analyze'])
@bot.message_handler(func=lambda m: m.text == "🔎 Analyze Stock")
def request_analysis(m):
    if not check_sub(m): return 
    msg = bot.reply_to(m, "🔎 Enter the Stock name to run a deep ML calculation:")
    bot.register_next_step_handler(msg, process_analysis)

def process_analysis(m):
    if is_command_interrupt(m): return
    stock = m.text.strip()
    bot.send_chat_action(m.chat.id, 'typing')
    
    # 🛡️ SAFETY MECHANISM: GATEKEEPER STATUS INJECTED
    prompt = (
        f"Act as a Best-Fit Machine Learning financial model and strict Gatekeeper. Search live data for Indian stock '{stock}'. "
        f"Compute the highest probability support/resistance vectors and output a brutal, quantitative summary. "
        f"Use ONLY this strict format:\n\n"
        f"📝 Algorithmic Overview: [1 sentence on fundamental/technical health vector]\n"
        f"📈 Key ML Levels: Support ₹[X] | Resistance ₹[Y]\n"
        f"🎯 Best-Fit Verdict: [STRONG BUY / BUY / WAIT (Target: ₹X) / AVOID]\n"
        f"🛡️ Gatekeeper Confidence: [0.0 to 1.0]\n"
        f"🛑 Safety Status: [APPROVED / REJECTED - State reason briefly]\n"
        f"🎲 ML Win Probability: [X]%"
    )
    bot.reply_to(m, f"🔎 **Deep ML Analysis: {stock.upper()}**\n\n{call_ai(prompt)}", parse_mode="Markdown")

# ==========================================
# 9. ML SIP ENGINES
# ==========================================
@bot.message_handler(commands=['sipstock', 'sipmutualfund'])
@bot.message_handler(func=lambda m: m.text in ["📈 SIP Stock", "🏦 SIP Mutual Fund"])
def sip_routing(m):
    if not check_sub(m): return 
    mode = "Stock" if "Stock" in m.text or "sipstock" in m.text.lower() else "Mutual Fund"
    msg = bot.reply_to(m, f"💸 Let's compute the algorithmic best fit. Enter your intended **Monthly SIP Amount** for {mode} (in ₹):")
    bot.register_next_step_handler(msg, lambda step_msg: ask_sip_months(step_msg, mode))

def ask_sip_months(m, mode):
    if is_command_interrupt(m): return
    amount = m.text.strip()
    if not amount.isdigit():
        bot.reply_to(m, "⚠️ Format error: Amount must be a number. Use the menu to try again.")
        return
    
    msg = bot.reply_to(m, f"⏱️ For how many **Months** do you plan to run this ₹{amount} investment?\n"
                          f"_(Tip: Enter **0** if this is a ONE-TIME / Lumpsum investment)_")
    bot.register_next_step_handler(msg, lambda step_msg: process_sip(step_msg, mode, amount))

def process_sip(m, mode, amount):
    if is_command_interrupt(m): return
    months = m.text.strip()
    if not months.isdigit():
        bot.reply_to(m, "⚠️ Format error: Months must be a number. Use the menu to try again.")
        return
    
    bot.send_chat_action(m.chat.id, 'typing')
    
    asset_type = "high-conviction Indian stock" if mode == "Stock" else "high-conviction Indian Mutual Fund"
    
    if months == '0':
        prompt = (
            f"Act as an advanced predictive ML algorithm. Search live data. Based on a ONE-TIME lumpsum budget of ₹{amount}, "
            f"suggest exactly ONE {asset_type} that represents the absolute 'Best Fit' mathematically and fundamentally for a long-term one-time investment. "
            f"Format strictly:\n\n"
            f"🏆 Best One-Time Fit Asset: [Name]\n"
            f"📈 ML Expected CAGR: [X]%\n"
            f"💡 Model Rationale: [1 short sentence on why the algorithm selected this for lumpsum over alternatives.]\n"
            f"🎯 Verdict: HIGH PROBABILITY BUY FOR LUMPSUM"
        )
        title = f"🎯 **Best Fit ML One-Time Investment ({mode}):**"
        
    else:
        prompt = (
            f"Act as an advanced predictive ML algorithm. Search live data. Based on a monthly SIP budget of ₹{amount} for {months} months, "
            f"suggest exactly ONE {asset_type} that represents the absolute 'Best Fit' mathematically and fundamentally for these parameters. "
            f"Format strictly:\n\n"
            f"🏆 Best Fit Asset: [Name]\n"
            f"📈 ML Expected CAGR: [X]%\n"
            f"💡 Model Rationale: [1 short sentence on why the algorithm selected this over alternatives.]\n"
            f"🎯 Verdict: HIGH PROBABILITY BUY FOR SIP"
        )
        title = f"🎯 **Best Fit ML SIP ({mode}):**"
        
    try:
        bot.reply_to(m, f"{title}\n\n{call_ai(prompt)}", parse_mode="Markdown")
    except Exception as e:
        logger.error(f"Markdown Error in SIP/Lumpsum: {e}")
        bot.reply_to(m, f"{title}\n\n{call_ai(prompt)}")

# ==========================================
# 10. UTILITIES & HELP
# ==========================================
@bot.message_handler(commands=['helpdelivery', 'helpmtf', 'helpintraday'])
@bot.message_handler(func=lambda m: m.text in ["📚 Help Delivery", "📚 Help MTF", "📚 Help Intraday"])
def trading_help(m):
    if not check_sub(m): return 
    command = m.text.replace('/', '').replace('📚 ', '').lower()
    bot.send_chat_action(m.chat.id, 'typing')
    
    if 'delivery' in command:
        prompt = "Define Delivery equity trading in India. Output EXACTLY 3 short, 1-sentence bullet points. Avoid using complex markdown formatting."
        title = "📦 Delivery"
    elif 'mtf' in command:
        prompt = "Define MTF (Margin Trading) in India. Output EXACTLY 3 short, 1-sentence bullet points covering leverage and interest. Avoid using complex markdown formatting."
        title = "⚖️ MTF"
    else:
        prompt = "Define Intraday trading in India. Output EXACTLY 3 short, 1-sentence bullet points covering margin and strict stop-loss. Avoid using complex markdown formatting."
        title = "⚡ Intraday"
        
    response_text = call_ai(prompt)
    try:
        bot.reply_to(m, f"📚 **{title} Basics:**\n\n{response_text}", parse_mode="Markdown")
    except Exception as e:
        logger.error(f"Markdown Error in Help: {e}")
        bot.reply_to(m, f"📚 {title} Basics:\n\n{response_text}")

@bot.message_handler(func=lambda m: m.text in ["📊 Fundamental Peers", "📊 Volatility Peers"])
def match_routing(m):
    if not check_sub(m): return 
    mode = "Fundamental" if "Fundamental" in m.text else "Volatility"
    msg = bot.reply_to(m, f"🔍 Enter the Stock name to retrieve {mode.lower()} peer data:")
    bot.register_next_step_handler(msg, lambda step_msg: process_peer_match(step_msg, mode))

def process_peer_match(m, mode):
    if is_command_interrupt(m): return
    stock = m.text.strip()
    bot.send_chat_action(m.chat.id, 'typing')
    prompt = f"Act as a quantitative analyst. Provide 3 companies in the Indian market similar to {stock}. List ONLY their Name and 1 key metric ({mode}). Format strictly as a short list. Avoid complex markdown."
    
    response_text = call_ai(prompt)
    try:
        bot.reply_to(m, f"⚙️ **{mode} Peers:**\n\n{response_text}", parse_mode="Markdown")
    except:
        bot.reply_to(m, f"⚙️ {mode} Peers:\n\n{response_text}")

@bot.message_handler(func=lambda m: m.text in ["📰 Fact Check News", "🚀 IPO Calendar"])
def fetch_news_ipo(m):
    if not check_sub(m): return 
    bot.send_chat_action(m.chat.id, 'typing')
    
    if "News" in m.text:
        prompt = "Search live news. Give 3 bullet points of major market-moving Indian financial news happening right now. Extremely short. Do not use special formatting."
        title = "📰 Macro Briefing"
    else:
        prompt = (
            "Act as a strict quantitative IPO analyst. Search live data for currently open Mainboard Indian IPOs. "
            "For each open IPO, evaluate its Grey Market Premium (GMP), valuation, and subscription demand. "
            "Output EXACTLY in this format for each IPO:\n\n"
            "🚀 **[IPO Name]** | Band: ₹[Price]\n"
            "💡 Analysis: [1 short sentence on current GMP and market demand]\n"
            "🎯 Verdict: [Strictly choose ONE: STRONG BUY / BUY / NEUTRAL / AVOID]\n\n"
            "If there are no open Mainboard IPOs right now, state 'No active mainboard IPOs currently open for bidding.' Do not use complex markdown tables."
        )
        title = "📋 Live IPO Analysis & Verdicts"
        
    response_text = call_ai(prompt)
    
    try:
        bot.reply_to(m, f"{title}\n\n{response_text}", parse_mode="Markdown")
    except Exception as e:
        logger.error(f"Markdown Error in Utilities: {e}")
        bot.reply_to(m, f"{title}\n\n{response_text}")

# ==========================================
# 11. IMMORTAL DAEMON
# ==========================================
if __name__ == "__main__":
    init_db()
    t = threading.Thread(target=run_flask, daemon=True)
    t.start()
    
    while True:
        try:
            bot.infinity_polling(timeout=10, long_polling_timeout=5, logger_level=logging.ERROR)
        except requests.exceptions.ReadTimeout:
            time.sleep(5)
        except requests.exceptions.ConnectionError:
            time.sleep(10)
        except Exception as e:
            time.sleep(15)
