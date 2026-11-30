import streamlit as st
import pandas as pd
import numpy as np
from scipy.stats import norm
import plotly.graph_objects as go
import time
import math
import requests
from datetime import datetime, date
import json
import os
from fyers_apiv3 import fyersModel

# ==============================================================================
# 0. PAGE CONFIGURATION & SESSION STATE INITIALIZATION
# ==============================================================================
st.set_page_config(page_title="Nifty Institutional Options Desk", layout="wide", initial_sidebar_state="expanded")
st.title("🎯 Nifty Institutional Desk: IV Skew, Live GEX & OI Radar (FYERS)")

# --- Session States for OI Dashboard ---
if 'morning_anchor' not in st.session_state:
    st.session_state.morning_anchor = None
    if os.path.exists("anchor_data.csv") and os.path.exists("anchor_date.txt"):
        with open("anchor_date.txt", "r") as f:
            saved_date = f.read().strip()
        if saved_date == datetime.now().strftime("%Y-%m-%d"):
            st.session_state.morning_anchor = pd.read_csv("anchor_data.csv")

if 'live_df' not in st.session_state:
    st.session_state.live_df = None
if 'fyers_access_token' not in st.session_state:
    st.session_state.fyers_access_token = None
if 'fetch_now' not in st.session_state:
    st.session_state.fetch_now = False
if 'set_anchor_flag' not in st.session_state:
    st.session_state.set_anchor_flag = False
if 'data_generated' not in st.session_state:
    st.session_state.data_generated = False


# ==============================================================================
# 1. PERMANENT MEMORY STORAGE FOR IV SKEW
# ==============================================================================
ANCHOR_FILE = "daily_anchor.json"

def get_persisted_state():
    today = datetime.now().strftime("%Y-%m-%d")
    if os.path.exists(ANCHOR_FILE):
        with open(ANCHOR_FILE, "r") as f:
            try:
                data = json.load(f)
                if data.get("date") == today:
                    return data.get("morning_skew"), data.get("prev_skew")
            except:
                pass
    return None, None

def save_persisted_state(morning_skew, prev_skew):
    today = datetime.now().strftime("%Y-%m-%d")
    with open(ANCHOR_FILE, "w") as f:
        json.dump({"date": today, "morning_skew": morning_skew, "prev_skew": prev_skew}, f)


# ==============================================================================
# 2. DATA FETCHERS (IV SURFACE + GEX FETCHER & OI RADAR FETCHER)
# ==============================================================================
@st.cache_data(ttl=60)
def fetch_fyers_iv_surface(client_id, access_token, symbol="NSE:NIFTY50-INDEX", strikecount=50):
    fyers = fyersModel.FyersModel(client_id=client_id, is_async=False, token=access_token, log_path="")
    response = fyers.optionchain(data={"symbol": symbol, "strikecount": strikecount, "greeks": 1})
    
    if response.get('s') != 'ok':
        st.error(f"Fyers API Error: {response.get('message', 'Unknown Error')}")
        return pd.DataFrame(), pd.DataFrame(), 0
        
    spot_price = response['data']['optionsChain'][0]['ltp']
    expiries = response['data']['expiryData']
    surface_data, gex_records, today = [], [], datetime.now()
    
    for exp in expiries[:5]:
        exp_timestamp = int(exp['expiry'])
        exp_date_str = exp.get('date', str(exp_timestamp))
        dte = max((datetime.fromtimestamp(exp_timestamp) - today).days, 0.01)
        T_years = max((datetime.fromtimestamp(exp_timestamp) - today).total_seconds() / (365.0 * 24.0 * 3600.0), 1 / (365.0 * 24.0))
        
        chain_res = fyers.optionchain(data={"symbol": symbol, "strikecount": strikecount, "greeks": 1, "timestamp": str(exp_timestamp)})
        
        if chain_res.get('s') == 'ok':
            strike_map = {}
            for item in chain_res['data']['optionsChain']:
                if item.get('strike_price') == -1: continue 
                strike = item['strike_price']
                opt_type = item['option_type']
                iv = item.get('greeks', {}).get('iv', 0)
                volume = item.get('volume', 0)
                oi = float(item.get('oi', 0))
                chgoi = float(item.get('chgoi', 0))
                
                if abs(strike - spot_price) <= 1500 and opt_type in ['CE', 'PE']:
                    if strike not in strike_map:
                        strike_map[strike] = {
                            'Strike': float(strike), 'Expiry': exp_date_str, 
                            'DTE': dte, 'T': T_years,
                            'ce_iv': 0.0, 'pe_iv': 0.0, 
                            'ce_oi': 0.0, 'pe_oi': 0.0, 
                            'ce_chgoi': 0.0, 'pe_chgoi': 0.0
                        }
                    prefix = 'ce_' if opt_type == 'CE' else 'pe_'
                    strike_map[strike][f'{prefix}iv'] = float(iv)
                    strike_map[strike][f'{prefix}oi'] = oi
                    strike_map[strike][f'{prefix}chgoi'] = chgoi

                if dte > 15 and strike % 100 != 0:
                    continue
                
                if 0 < iv <= 150 and volume > 0 and abs(strike - spot_price) <= 1500:
                    if (strike < spot_price and opt_type == 'PE') or (strike >= spot_price and opt_type == 'CE'):
                        surface_data.append({'Strike': strike, 'DTE': dte, 'IV': iv})
                        
            gex_records.extend(strike_map.values())
        time.sleep(0.3) 
        
    return pd.DataFrame(surface_data), pd.DataFrame(gex_records), spot_price


@st.cache_data(ttl=60)
def fetch_fyers_oc(client_id, access_token):
    fyers = fyersModel.FyersModel(client_id=client_id, token=access_token, is_async=False, log_path="")
    try:
        req_data = {"symbol": "NSE:NIFTY50-INDEX", "strikecount": 15, "greeks": 1}
        resp = fyers.optionchain(req_data)
        
        if resp.get('s') != 'ok' or 'data' not in resp:
            st.error(f"API Error: {resp.get('message', 'Unknown Error')}")
            return None
            
        chain_data = resp['data'].get('optionsChain', [])
        records = []
        for opt in chain_data:
            opt_type = opt.get('option_type')
            if opt_type not in ['CE', 'PE']: continue
                
            current_oi = opt.get('oi', 0)
            prev_oi = opt.get('prev_oi', current_oi)
            iv_val = opt.get('iv', 0) or opt.get('greeks', {}).get('iv', 0)
            
            records.append({
                'STRIKE': int(opt.get('strike_price', 0)),
                'TYPE': opt_type,
                'OI': current_oi / 100000.0,
                'CHG_OI': (current_oi - prev_oi) / 100000.0,
                'LTP': opt.get('ltp', 0),
                'IV': iv_val
            })
            
        if not records:
            return None
            
        df_raw = pd.DataFrame(records)
        ce_df = df_raw[df_raw['TYPE'] == 'CE'].rename(columns={'OI': 'CE_OI', 'CHG_OI': 'CE_CHG_OI', 'LTP': 'CE_LTP', 'IV': 'CE_IV'}).drop('TYPE', axis=1)
        pe_df = df_raw[df_raw['TYPE'] == 'PE'].rename(columns={'OI': 'PE_OI', 'CHG_OI': 'PE_CHG_OI', 'LTP': 'PE_LTP', 'IV': 'PE_IV'}).drop('TYPE', axis=1)
        
        return pd.merge(ce_df, pe_df, on='STRIKE', how='outer').fillna(0).sort_values('STRIKE').reset_index(drop=True)
    except Exception as e:
        st.error(f"Fyers Option Chain Error: {e}")
        return None


# ==============================================================================
# 3. IV SKEW & HUD METRICS FUNCTIONS
# ==============================================================================
def plot_iv_skew(df, spot):
    fig = go.Figure()
    dtes = sorted(df['DTE'].unique())
    for dte in dtes:
        subset = df[df['DTE'] == dte].sort_values(by='Strike')
        if not subset.empty:
            fig.add_trace(go.Scatter(x=subset['Strike'], y=subset['IV'], mode='lines+markers', name=f'{int(dte)} Days', marker=dict(size=4)))
    fig.add_vline(x=spot, line_dash="dash", line_color="red", annotation_text=f"Live Spot: {spot:.1f}", annotation_position="top left")
    fig.update_layout(title="Nifty Volatility Skew", xaxis_title="Strike Price", yaxis_title="Implied Volatility (%)", template="plotly_dark", hovermode="x unified", legend_title="Time to Expiration")
    st.plotly_chart(fig, use_container_width=True)

def display_iv_metrics(df, spot):
    morning_skew, prev_skew = get_persisted_state()
    dtes = sorted(df['DTE'].unique())
    front_dte = dtes[0]
    next_dte = dtes[1] if len(dtes) > 1 else front_dte

    front_df = df[df['DTE'] == front_dte]
    next_df = df[df['DTE'] == next_dte]

    try:
        atm_front_row = front_df.iloc[(front_df['Strike'] - spot).abs().argsort()[:1]]
        atm_iv = atm_front_row['IV'].values[0]
        atm_strike = int(atm_front_row['Strike'].values[0])

        atm_next_row = next_df.iloc[(next_df['Strike'] - spot).abs().argsort()[:1]]
        next_atm_iv = atm_next_row['IV'].values[0]
        term_diff = atm_iv - next_atm_iv

        put_target = spot - 500
        call_target = spot + 500
        put_iv = front_df.iloc[(front_df['Strike'] - put_target).abs().argsort()[:1]]['IV'].values[0]
        call_iv = front_df.iloc[(front_df['Strike'] - call_target).abs().argsort()[:1]]['IV'].values[0]
        current_skew = put_iv - call_iv

        if morning_skew is None: morning_skew = current_skew
        morning_change = current_skew - morning_skew
        prev_change = 0.0 if prev_skew is None else current_skew - prev_skew
            
        save_persisted_state(morning_skew, current_skew)

        if term_diff > 1.0: regime, advice = "🔴 SELL PREMIUM (Front IV High)", f"Front DTE ({int(front_dte)}d) is +{term_diff:.1f}% overpriced. Sell Credit Spreads."
        elif term_diff < -0.5: regime, advice = "🟢 BUY OPTIONS (Front IV Cheap)", f"Front DTE ({int(front_dte)}d) is cheap ({term_diff:.1f}%). Favorable for buying ATM/ITM options."
        else: regime, advice = "🟡 NEUTRAL IV (Use Vertical Spreads)", "Term structure is flat. Use Debit or Credit Spreads based on Order Flow."

        col1, col2, col3, col4 = st.columns(4)
        col1.metric("Nifty Spot (ATM)", f"{spot:.1f}", f"ATM Strike: {atm_strike}", delta_color="off")
        col2.metric(f"Front ATM IV ({int(front_dte)}d)", f"{atm_iv:.2f}%", f"{term_diff:+.2f}% vs {int(next_dte)}d", delta_color="inverse")
        col3.metric(label="500-Pt Put Skew", value=f"{current_skew:+.2f}%", delta=f"{prev_change:+.2f}% (Tick)", delta_color="inverse")
        col3.caption(f"Since Morning Anchor: **{morning_change:+.2f}%**")
        col4.metric("IV Regime", "Sell Front" if term_diff > 1.0 else ("Buy Front" if term_diff < -0.5 else "Spreads"), f"Next ATM: {next_atm_iv:.2f}%", delta_color="off")

        st.info(f"**{regime}** — {advice}")
    except Exception as e:
        st.warning("Gathering sufficient live market data for HUD metrics...")


# ==============================================================================
# 4. LIVE DEALER GEX ENGINE & CHART (UPDATED NET GEX WALLS)
# ==============================================================================
def bs_gamma(S, K, T, r, sigma_pct):
    T_safe = np.maximum(T, 1 / (365.0 * 24.0))
    sigma = np.where((sigma_pct > 0) & (sigma_pct <= 150), sigma_pct / 100.0, 0.12)
    d1 = (np.log(S / K) + (r + 0.5 * sigma ** 2) * T_safe) / (sigma * np.sqrt(T_safe))
    return norm.pdf(d1) / (S * sigma * np.sqrt(T_safe))

def find_gamma_flip(gex_df, spot, r=0.07, use_chgoi=False):
    price_grid = np.linspace(spot * 0.96, spot * 1.04, 80)
    c_oi = gex_df['ce_chgoi'].values if use_chgoi else gex_df['ce_oi'].values
    p_oi = gex_df['pe_chgoi'].values if use_chgoi else gex_df['pe_oi'].values
    K = gex_df['Strike'].values
    T = gex_df['T'].values
    ce_iv = gex_df['ce_iv'].values
    pe_iv = gex_df['pe_iv'].values
    
    net_curve = []
    for s_sim in price_grid:
        c_gam = bs_gamma(s_sim, K, T, r, ce_iv)
        p_gam = bs_gamma(s_sim, K, T, r, pe_iv)
        factor = (s_sim ** 2) * 0.01 / 1e7
        net_curve.append(np.sum((c_gam * c_oi - p_gam * p_oi) * factor))
        
    net_curve = np.array(net_curve)
    crossings = np.where(np.diff(np.sign(net_curve)))[0]
    if len(crossings) > 0:
        best_idx = crossings[np.argmin(np.abs(price_grid[crossings] - spot))]
        p1, p2 = price_grid[best_idx], price_grid[best_idx + 1]
        g1, g2 = net_curve[best_idx], net_curve[best_idx + 1]
        return round(float(p1 - g1 * (p2 - p1) / (g2 - g1)), 1)
    return None

def display_gex_dashboard(gex_df, spot):
    if gex_df.empty:
        st.warning("No GEX data available.")
        return

    c1, c2, c3 = st.columns([1.4, 1.8, 1.2])
    expiries_list = list(gex_df['Expiry'].unique())
    with c1:
        selected_exp = st.selectbox("Select Expiry", ["Front Expiry (" + expiries_list[0] + ")", "All 5 Expiries Combined"] + expiries_list[1:])
    with c2:
        gex_mode = st.radio("GEX Mode", ["Total OI (Structural Walls)", "Today's Change in OI (Intraday Flow)"], horizontal=True)
    with c3:
        view_mode = st.radio("Bar View", ["Net GEX", "Split Call / Put"], horizontal=True)

    if selected_exp.startswith("Front Expiry"): sub_df = gex_df[gex_df['Expiry'] == expiries_list[0]].copy()
    elif selected_exp == "All 5 Expiries Combined": sub_df = gex_df.copy()
    else: sub_df = gex_df[gex_df['Expiry'] == selected_exp].copy()

    use_chgoi = "Change in OI" in gex_mode
    c_oi_col = 'ce_chgoi' if use_chgoi else 'ce_oi'
    p_oi_col = 'pe_chgoi' if use_chgoi else 'pe_oi'

    r = 0.07
    sub_df['call_gamma'] = bs_gamma(spot, sub_df['Strike'], sub_df['T'], r, sub_df['ce_iv'])
    sub_df['put_gamma'] = bs_gamma(spot, sub_df['Strike'], sub_df['T'], r, sub_df['pe_iv'])
    
    spot_factor = (spot ** 2) * 0.01 / 1e7
    sub_df['call_gex'] = sub_df['call_gamma'] * sub_df[c_oi_col] * spot_factor
    sub_df['put_gex'] = -1.0 * sub_df['put_gamma'] * sub_df[p_oi_col] * spot_factor
    sub_df['net_gex'] = sub_df['call_gex'] + sub_df['put_gex']

    strike_gex = sub_df.groupby('Strike', as_index=False)[['call_gex', 'put_gex', 'net_gex']].sum()
    strike_gex = strike_gex[(strike_gex['Strike'] >= spot - 800) & (strike_gex['Strike'] <= spot + 800)].reset_index(drop=True)

    if strike_gex.empty:
        st.warning("No strikes within +/- 800 points of Spot.")
        return

    # UPDATED TRUE WALL LOGIC (Highest Positive & Lowest Negative NET GEX)
    max_pos_row = strike_gex.loc[strike_gex['net_gex'].idxmax()]
    min_neg_row = strike_gex.loc[strike_gex['net_gex'].idxmin()]
    
    call_wall = int(max_pos_row['Strike']) if max_pos_row['net_gex'] > 0 else None
    put_wall = int(min_neg_row['Strike']) if min_neg_row['net_gex'] < 0 else None
    total_net_gex = strike_gex['net_gex'].sum()
    gamma_flip = find_gamma_flip(sub_df, spot, r, use_chgoi=use_chgoi)

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Net Dealer GEX", f"₹{total_net_gex:+.1f} Cr", "Positive (Mean Revert / Pin)" if total_net_gex >= 0 else "Negative (Trend / Squeeze)", delta_color="normal" if total_net_gex >= 0 else "inverse")
    m2.metric("Zero Gamma Flip", f"{gamma_flip:.1f}" if gamma_flip else "Out of Range", "Above = Calm | Below = Volatile", delta_color="off")
    m3.metric("Call Wall (Max +Net GEX)", f"{call_wall}" if call_wall else "None", f"{call_wall - spot:+.0f} pts | ₹{max_pos_row['net_gex']:+.1f} Cr" if call_wall else "No Net +GEX", delta_color="off")
    m4.metric("Put Wall (Max -Net GEX)", f"{put_wall}" if put_wall else "None", f"{put_wall - spot:+.0f} pts | ₹{min_neg_row['net_gex']:+.1f} Cr" if put_wall else "No Net -GEX", delta_color="off")

    fig_gex = go.Figure()
    if view_mode == "Net GEX":
        colors = ['#00E676' if v >= 0 else '#FF1744' for v in strike_gex['net_gex']]
        fig_gex.add_trace(go.Bar(y=strike_gex['Strike'], x=strike_gex['net_gex'], orientation='h', marker_color=colors, name='Net GEX (₹ Cr)'))
    else:
        fig_gex.add_trace(go.Bar(y=strike_gex['Strike'], x=strike_gex['call_gex'], orientation='h', marker_color='#00E676', name='Call GEX (+)'))
        fig_gex.add_trace(go.Bar(y=strike_gex['Strike'], x=strike_gex['put_gex'], orientation='h', marker_color='#FF5252', name='Put GEX (-)'))

    fig_gex.add_hline(y=spot, line_dash="dash", line_color="yellow", annotation_text=f"Live Spot: {spot:.1f}", annotation_position="top right")
    if gamma_flip and (spot - 800 <= gamma_flip <= spot + 800):
        fig_gex.add_hline(y=gamma_flip, line_dash="dot", line_color="cyan", annotation_text=f"Gamma Flip: {gamma_flip:.1f}", annotation_position="bottom right")
    if call_wall:
        fig_gex.add_hline(y=call_wall, line_dash="dash", line_color="#00E676", annotation_text=f"Call Wall: {call_wall}", annotation_position="top left")
    if put_wall:
        fig_gex.add_hline(y=put_wall, line_dash="dash", line_color="#FF5252", annotation_text=f"Put Wall: {put_wall}", annotation_position="bottom left")

    fig_gex.update_layout(title=f"Nifty Dealer Gamma Exposure ({selected_exp} | {gex_mode})", xaxis_title="Dealer Gamma Exposure (₹ Crores per 1% Move)", yaxis_title="Strike Price", template="plotly_dark", barmode="relative", height=650)
    st.plotly_chart(fig_gex, use_container_width=True)


# ==============================================================================
# 5. HISTORICAL BACKTEST ENGINE (CAVEAT-SAFE)
# ==============================================================================
def safe_bs_gamma(S, K, T_years, r=0.07, iv_pct=None, raw_gamma=None):
    if raw_gamma is not None:
        try:
            g_val = float(raw_gamma)
            if not math.isnan(g_val) and g_val > 0: return g_val
        except: pass
    try:
        S_f, K_f = float(S), float(K)
        if S_f <= 0 or K_f <= 0: return 0.0
    except: return 0.0

    T_safe = max(float(T_years), 1.0 / (365.0 * 24.0))
    sigma = 0.13
    if iv_pct is not None:
        try:
            iv_f = float(iv_pct)
            if not math.isnan(iv_f) and 0.5 < iv_f <= 150.0: sigma = iv_f / 100.0
        except: pass

    d1 = (math.log(S_f / K_f) + (r + 0.5 * sigma * sigma) * T_safe) / (sigma * math.sqrt(T_safe))
    pdf_d1 = math.exp(-0.5 * d1 * d1) / math.sqrt(2.0 * math.pi)
    return pdf_d1 / (S_f * sigma * math.sqrt(T_safe))

class FyersHistoricalGEXEngine:
    BASE_URL = "https://api-t1.fyers.in/data"
    def __init__(self, client_id, access_token):
        self.client_id = client_id
        self.access_token = access_token
        self.auth_header = {"Authorization": f"{client_id}:{access_token}"}
        self.fyers = fyersModel.FyersModel(client_id=client_id, token=access_token, is_async=False, log_path="")

    def get_expired_expiry_dates(self, underlying="NSE:NIFTY50-INDEX"):
        url = f"{self.BASE_URL}/history/fno/expired/expiry-dates"
        resp = requests.get(url, headers=self.auth_header, params={"symbol": underlying}, timeout=10)
        return resp.json().get("data", {}).get("expiryData", [])


# ==============================================================================
# 6. SIDEBAR: UNIFIED AUTHENTICATION & CONTROLS
# ==============================================================================
# --- PERSONAL USE LOCK ---
app_pass = st.secrets.get("APP_PASSWORD", "")
if app_pass:
    st.sidebar.header("🔒 Secure Access")
    entered_pass = st.sidebar.text_input("Enter Personal PIN", type="password")
    if entered_pass != app_pass:
        st.warning("🔒 App locked for personal use. Enter your PIN in the sidebar.")
        st.stop()

st.sidebar.header("1. FYERS Authentication")
client_id = st.secrets.get("FYERS_CLIENT_ID", "")
secret_key = st.secrets.get("FYERS_SECRET_KEY", "")
redirect_uri = "https://nifty-iv-surface-vdfuj8nv2kpgxfkwvk7unh.streamlit.app"

if "access_token" not in st.session_state: st.session_state.access_token = st.secrets.get("FYERS_ACCESS_TOKEN", "")

if client_id and secret_key:
    session_model = fyersModel.SessionModel(client_id=client_id, secret_key=secret_key, redirect_uri=redirect_uri, response_type="code", grant_type="authorization_code")
    
    if "auth_code" in st.query_params and not st.session_state.access_token:
        auth_code = st.query_params["auth_code"]
        session_model.set_token(auth_code)
        res = session_model.generate_token()
        if res.get('s') == 'ok':
            st.session_state.access_token = res['access_token']
            st.session_state.fyers_access_token = res['access_token']
            st.query_params.clear() 
            st.rerun()
        else:
            st.sidebar.error("Auto-login failed. Please try again.")

    if not st.session_state.access_token:
        auth_link = session_model.generate_authcode()
        st.sidebar.markdown(f"**[👉 1-Tap Login to FYERS]({auth_link})**")
    else:
        st.sidebar.success("✅ Connected to FYERS Live Data")
        if not st.session_state.fyers_access_token:
            st.session_state.fyers_access_token = st.session_state.access_token
        if st.sidebar.button("Logout"):
            st.session_state.access_token = ""
            st.session_state.fyers_access_token = None
            st.session_state.data_generated = False
            st.rerun()
else:
    st.sidebar.warning("Please add FYERS_CLIENT_ID and FYERS_SECRET_KEY to your Streamlit Secrets.")

with st.sidebar.expander("🔌 Optional: Separate OI App Credentials"):
    st.caption("Leave blank to use your main 1-Tap Login automatically, or enter your 2nd App ID if desired.")
    app_id_override = st.text_input("OI App ID", value="BJ5M8T24YW-200")
    secret_id_override = st.text_input("OI Secret ID", type="password")
    if app_id_override and secret_id_override:
        oi_session = fyersModel.SessionModel(client_id=app_id_override, secret_key=secret_id_override, redirect_uri=redirect_uri, response_type='code', grant_type='authorization_code')
        st.markdown(f"**[👉 Login with 2nd App ID]({oi_session.generate_authcode()})**")

active_oi_client_id = client_id if st.session_state.access_token else app_id_override
active_oi_token = st.session_state.access_token or st.session_state.fyers_access_token

st.sidebar.divider()
st.sidebar.header("2. Generate Surface, GEX & OI")
symbol = st.sidebar.text_input("Index Symbol", value="NSE:NIFTY50-INDEX")

if st.sidebar.button("🚀 Generate All Live Data (IV + GEX + OI)", use_container_width=True):
    st.session_state.data_generated = True
    st.session_state.fetch_now = True

st.sidebar.markdown("---")
st.sidebar.header("⏱️ OI Session Comparison")
if st.sidebar.button("📸 Set Current Data as Morning Anchor"): st.session_state.set_anchor_flag = True
else: st.session_state.set_anchor_flag = False
    
if st.session_state.morning_anchor is not None:
    st.sidebar.success("Morning anchor saved! Comparison active.")
    if st.sidebar.button("Clear Anchor"):
        st.session_state.morning_anchor = None
        if os.path.exists("anchor_data.csv"): os.remove("anchor_data.csv")
        if os.path.exists("anchor_date.txt"): os.remove("anchor_date.txt")
        st.rerun()


#
