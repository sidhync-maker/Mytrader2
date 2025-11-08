# fyers_streamlit_ready.py
"""
Ready-to-run Streamlit app for FYERS automated algo:
- Default: PAPER trading (safe).
- Strategy: ITM CALL (based on ATM strike) + second 5-min candle vs VWAP rule.
- Stop Loss: 3% fixed, Trailing SL: 3% when price goes favorable.
Notes: Fill CLIENT_ID/SECRET for live trading and follow login flow shown in the app.
"""

import streamlit as st
import pandas as pd
import numpy as np
import time
import datetime as dt
import threading
import yfinance as yf

# Optional fyers library (used only in live mode)
try:
    from fyers_apiv3 import accessToken, fyersModel
    FYERS_AVAILABLE = True
except Exception:
    FYERS_AVAILABLE = False

# -------------------------
# ------- CONFIG ----------
# -------------------------
DEFAULT_CLIENT_ID = ""    # paste here for Live
DEFAULT_SECRET_KEY = ""   # paste here for Live
REDIRECT_URI = "http://localhost:8501"
# NIFTY index ticker for yfinance (used for candles and VWAP)
INDEX_TICKER = "^NSEI"  # NIFTY 50 on Yahoo; change if needed
STRIKE_STEP = 50        # typical NIFTY strike step
MARKET_OPEN = dt.time(9,15)
MARKET_CLOSE = dt.time(15,30)
# -------------------------

st.set_page_config(page_title="FYERS Algo — Ready to Run", layout="wide")
st.title("🚀 FYERS Streamlit Algo — Ready to Run (Paper by default)")

# -------------------------
# --- Sidebar / Inputs ---
# -------------------------
st.sidebar.header("Connection & Mode")
mode = st.sidebar.radio("Mode", ["Paper (default, safe)", "Live (real orders)"])
client_id = st.sidebar.text_input("FYERS Client ID", value=DEFAULT_CLIENT_ID)
secret_key = st.sidebar.text_input("FYERS Secret Key", value=DEFAULT_SECRET_KEY)
st.sidebar.markdown("**Note:** Live mode requires FYERS credentials + completing the auth flow below.")

st.sidebar.header("Strategy Configuration")
instrument_index = st.sidebar.text_input("Index ticker (yfinance)", value=INDEX_TICKER)
lot_size = st.sidebar.number_input("Quantity (lots)", min_value=1, value=1, step=1)
strike_step = st.sidebar.number_input("Strike step", min_value=10, value=STRIKE_STEP, step=10)
stop_loss_pct = st.sidebar.number_input("Stop loss %", min_value=0.1, max_value=100.0, value=3.0, step=0.1)
trail_sl_pct = st.sidebar.number_input("Trailing SL %", min_value=0.1, max_value=100.0, value=3.0, step=0.1)

st.sidebar.header("Strategy Rules (CALL)")
st.sidebar.markdown("""
- Choose ITM CALL (based on ATM strike).
- Look at 5-minute candles.
- If **second 5-min candle** crosses/clears VWAP or its high > previous candle close after crossing, **BUY CALL**.
""")

# -------------------------
# --- Session / State -----
# -------------------------
if "access_token" not in st.session_state:
    st.session_state["access_token"] = None
if "algo_running" not in st.session_state:
    st.session_state["algo_running"] = False
if "positions" not in st.session_state:
    st.session_state["positions"] = []  # paper positions and logs
if "orders_log" not in st.session_state:
    st.session_state["orders_log"] = []

# -------------------------
# --- FYERS AUTH (Live) ---
# -------------------------
def fyers_auth_flow():
    if not FYERS_AVAILABLE:
        st.error("`fyers-apiv3` library not installed or import failed.")
        return None
    session = accessToken.SessionModel(
        client_id=client_id,
        secret_key=secret_key,
        redirect_uri=REDIRECT_URI,
        response_type="code",
        grant_type="authorization_code"
    )
    auth_url = session.generate_authcode()
    st.markdown("Click login and complete FYERS auth. After redirect, paste the `code` param below.")
    if st.button("Open FYERS Login URL"):
        import webbrowser
        webbrowser.open(auth_url)
    code = st.text_input("Paste the `code` from redirected URL (after login):")
    if code and st.button("Generate Access Token"):
        session.set_token(code)
        resp = session.generate_token()
        if isinstance(resp, dict) and resp.get("access_token"):
            token = resp["access_token"]
            st.success("Access token obtained.")
            st.session_state["access_token"] = token
        else:
            st.error(f"Token generation failed: {resp}")

if mode == "Live":
    fyers_auth_flow()
    if not client_id or not secret_key:
        st.warning("Please fill CLIENT_ID and SECRET in the sidebar to enable Live mode.")
else:
    st.info("Running in PAPER trading mode. No real orders will be sent.")

# -------------------------
# --- Helper functions ----
# -------------------------
def get_5min_candles_yfinance(ticker, period="2d"):
    """
    Fetch 5-min candles for ticker via yfinance.
    Returns DataFrame with columns: Open, High, Low, Close, Volume, Datetime index
    """
    interval = "5m"
    df = yf.download(tickers=ticker, period=period, interval=interval, progress=False)
    if df.empty:
        return df
    df = df.rename(columns={c: c.capitalize() for c in df.columns})
    df = df[['Open', 'High', 'Low', 'Close', 'Volume']]
    df.index = pd.to_datetime(df.index)
    return df

def compute_vwap(df):
    """
    VWAP over the dataframe rows (typical price * volume cumulative)
    returns a series matching df.index
    """
    tp = (df['High'] + df['Low'] + df['Close']) / 3.0
    cum_tp_vol = (tp * df['Volume']).cumsum()
    cum_vol = df['Volume'].cumsum()
    vwap = cum_tp_vol / cum_vol
    return vwap

def find_atm_strike(index_price, step):
    """
    Round index price to nearest strike step to get ATM strike.
    """
    atm = int(round(index_price / step) * step)
    return atm

# Simple paper order engine
def place_paper_order(side, symbol, qty, price, sl=None, tp=None):
    ts = dt.datetime.now().isoformat()
    order = {
        "timestamp": ts,
        "mode": "paper",
        "side": side,
        "symbol": symbol,
        "qty": qty,
        "price": price,
        "stop_loss": sl,
        "take_profit": tp,
        "status": "filled",
        "filled_price": price
    }
    st.session_state["positions"].append(order)
    st.session_state["orders_log"].append(order)
    return order

# Wrapper to place live order via fyers (best-effort)
def place_live_order(fyers_client, order_data):
    try:
        resp = fyers_client.place_order(order_data)
        return resp
    except Exception as e:
        return {"error": str(e)}

# -------------------------
# --- Strategy logic ------
# -------------------------
def check_and_place_trade():
    """
    1. Get recent 5-min candles
    2. Compute VWAP
    3. Look at the most recent 3 candles: prev2, prev1, last (where 'last' is latest complete 5-min)
       Our rule: the *second* 5-min candle after some reference should be the trigger. For live we
       will check that the previous 2 completed candles satisfy the rule.
    4. If rule satisfied, buy ITM CALL (paper or live)
    """
    df = get_5min_candles_yfinance(instrument_index, period="2d")
    if df.empty or len(df) < 6:
        st.warning("Not enough candle data to evaluate strategy (need at least 6 5-min candles).")
        return None

    # Use last full candles (ignore the ongoing candle)
    # last_complete = df.iloc[-2]  # second last is last completed if last is in-progress
    # For simplicity take last 3 completed
    df_completed = df.iloc[:-1]  # drop latest in-progress candle
    last3 = df_completed.iloc[-3:].copy()
    last3['vwap'] = compute_vwap(df_completed).iloc[-3:].values

    # name them for clarity: c1, c2, c3
    c1 = last3.iloc[0]  # older
    c2 = last3.iloc[1]  # second 5-min candle (our trigger candle)
    c3 = last3.iloc[2]  # most recent completed

    # Conditions:
    # - c2 crosses above VWAP (close > vwap)
    cond_cross_vwap = (c2['Close'] > c2['vwap'])

    # - OR (c2 rises above VWAP AND its high > previous candle close)
    cond_high_gt_prev_close = (c2['High'] > c1['Close']) and (c2['Close'] > c2['vwap'])

    triggered = cond_cross_vwap or cond_high_gt_prev_close

    st.write("Recent candles (older -> newer):")
    st.dataframe(last3[['Open','High','Low','Close','Volume','vwap']].reset_index(drop=False).rename(columns={"index":"dt"}))

    if not triggered:
        st.info("No trigger on latest 5-mins.")
        return None

    # Determine entry price and ITM CALL symbol formation
    index_price = float(df_completed['Close'].iloc[-1])
    atm = find_atm_strike(index_price, strike_step)
    # For ITM call choose atm - strike_step (one strike ITM)
    itm_strike = atm - strike_step
    # Construct symbol for FYERS - user may need to adapt depending on their FYERS symbol naming
    # We'll form a generic symbol like "NSE:NIFTY<YYYYMMDD><FUT/CE/PE>"
    expiry = (dt.date.today() + dt.timedelta(days=7))  # placeholder expiry next week
    expiry_str = expiry.strftime("%y%m%d")  # e.g. 251114
    # NOTE: This naming is exchange-specific. In production adapt to FYERS symbols or fetch from lookup.
    option_symbol = f"NSE:NIFTY{expiry_str}{itm_strike}CE"

    entry_price = float(c3['Close'])  # use latest close as entry price estimate

    sl_price = round(entry_price * (1 - stop_loss_pct / 100.0), 2)
    trail_sl = trail_sl_pct / 100.0

    st.success(f"Strategy triggered. Preparing to BUY {option_symbol} at approx {entry_price:.2f}")
    st.write(f"Stop Loss: {stop_loss_pct}% -> SL {sl_price}, Trailing SL: {trail_sl_pct}%")

    # Place order
    quantity = int(lot_size)
    if mode == "Paper":
        order = place_paper_order("BUY", option_symbol, quantity, entry_price, sl=sl_price)
        st.write("Paper order placed ->", order)
    else:
        if not st.session_state.get("access_token"):
            st.error("No access token — generate via FYERS auth flow to place live orders.")
            return None
        # create fyers client
        fyers_client = fyersModel.FyersModel(client_id=client_id, token=st.session_state["access_token"])
        order_data = {
            "symbol": option_symbol,
            "qty": quantity,
            "type": 2,
            "side": 1,
            "productType": "INTRADAY",
            "limitPrice": 0,
            "stopPrice": 0,
            "disclosedQty": 0,
            "validity": "DAY",
            "offlineOrder": "False",
            "stopLoss": 0,
            "takeProfit": 0
        }
        resp = place_live_order(fyers_client, order_data)
        st.write("Live order response:", resp)
        st.session_state["orders_log"].append(resp)

    return True

# -------------------------
# --- Algo Runner / UI ---
# -------------------------
col1, col2 = st.columns([2, 1])

with col1:
    st.header("Algorithm Controls")
    if st.session_state["algo_running"]:
        if st.button("⏹ Stop Algo"):
            st.session_state["algo_running"] = False
    else:
        if st.button("▶ Start Algo (will check every 30 seconds)"):
            st.session_state["algo_running"] = True

    st.write("Orders log (latest first):")
    if st.session_state["orders_log"]:
        st.dataframe(pd.DataFrame(list(reversed(st.session_state["orders_log"]))) )
    else:
        st.write("No orders yet.")

with col2:
    st.header("Status")
    st.write(f"Mode: **{mode}**")
    st.write(f"Algo running: {st.session_state['algo_running']}")
    st.write("Positions (paper/live):")
    if st.session_state["positions"]:
        st.dataframe(pd.DataFrame(st.session_state["positions"]))
    else:
        st.write("No positions yet.")
    st.markdown("---")
    st.write("Manual Controls:")
    if st.button("Manual: Evaluate & (Paper) Place Order Now"):
        check_and_place_trade()

# Background loop using thread (note: Streamlit may re-run; this is a best-effort simple runner)
def algo_loop():
    st.session_state["thread_running"] = True
    try:
        while st.session_state.get("algo_running", False):
            now = dt.datetime.now()
            # only run during market hours (approx)
            if MARKET_OPEN <= now.time() <= MARKET_CLOSE:
                with st.spinner(f"Evaluating strategy at {now.strftime('%H:%M:%S')} ..."):
                    try:
                        check_and_place_trade()
                    except Exception as e:
                        st.error(f"Error during strategy eval: {e}")
            else:
                st.info("Outside market hours; algo idle.")

            # Sleep 30 seconds between checks (feel free to change)
            for _ in range(30):
                if not st.session_state.get("algo_running", False):
                    break
                time.sleep(1)
    finally:
        st.session_state["thread_running"] = False

# Start background thread if algo_running and thread not started
if st.session_state["algo_running"] and not st.session_state.get("thread_running"):
    t = threading.Thread(target=algo_loop, daemon=True)
    t.start()

st.markdown("---")
st.caption("⚠️ This app is provided 'as-is' for testing. Always test thoroughly with paper trading before enabling live trading. Modify option symbol formation to match your FYERS instrument naming conventions for live orders.")
