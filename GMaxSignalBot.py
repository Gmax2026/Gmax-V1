"""
G MAX V1 — Signal Bot (Production Build)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Pure Python | Termux & PC compatible
pip install flask requests

Reads signals from Telegram channel → opens futures trades
on Binance, Bitget, Bybit, KuCoin, OKX via direct exchange APIs
(requests + hmac/hashlib — no ccxt).

Engineered by Paqu
Server Hosted by Paqu
Strategy by Paqu
2 Years Backtested by Paqu
"""

import json, time, logging, threading, re, socket, requests, math, traceback
from decimal import Decimal, ROUND_DOWN
from datetime import datetime, timedelta
from pathlib import Path
from collections import defaultdict
from flask import Flask, render_template_string, request, redirect, jsonify

BOT_VERSION  = "2026.12.03.1"   # bumped by Paqu on each release pushed to Gmax-V1 repo
BOT_DIR      = Path(__file__).parent
CONFIG_PATH  = BOT_DIR / "config.json"
HISTORY_PATH = BOT_DIR / "trade_history.json"
POSITIONS_PATH = BOT_DIR / "open_positions.json"

logging.basicConfig(level=logging.INFO,
    format='%(asctime)s | %(message)s', datefmt='%I:%M %p')
log = logging.getLogger(__name__)

SIGNAL_CHANNEL_ID  = -1003735136214
LICENSE_SERVER_URL = 'https://gmax-license.onrender.com'

# ── Integrity check ─────────────────────────────────────────
# Verifies this file's contents against the hash of the official release,
# held on the license server (which customers cannot edit). This runs
# alongside the normal license check, not standalone — a modified file
# can still start, but license_check() will refuse to validate it and
# the bot will show your Contact Us info instead of trading.
import hashlib as _hashlib

def _file_hash():
    try:
        with open(__file__, 'rb') as _f:
            return _hashlib.sha256(_f.read()).hexdigest()
    except Exception:
        return ''

# ── Exchange config ────────────────────────────────────────
EXCHANGES = ['binance', 'bitget', 'bybit', 'kucoin', 'okx']
EXCHANGE_LABELS = {
    'binance': 'Binance',
    'bitget' : 'Bitget',
    'bybit'  : 'Bybit',
    'kucoin' : 'KuCoin',
    'okx'    : 'OKX',
}

# ── Default Settings ───────────────────────────────────────
DEFAULT_SETTINGS = {
    'margin_usd'    : 10.0,
    'margin_percent': 2.0,
    'margin_mode'   : 'fixed',
    'leverage'      : 5,
    'margin_type'   : 'ISOLATED',
    'cooldown_min'  : 5,
    'theme'         : 'classic',
    'license_expiry': '',
    'license_valid' : False,
}
THEMES = ['classic','cyber','aurora','solar','matrix','sunset',
          'arceus_white','pikachu_strike','lucario','charizard']
THEME_LABELS = {
    'classic'       : '⬛ Classic',
    'cyber'         : '🟣 Neon Cyber',
    'aurora'        : '🌊 Aurora',
    'solar'         : '☀️ Solar (Light)',
    'matrix'        : '💚 Matrix',
    'sunset'        : '🌅 Sunset',
    'arceus_white'  : '⚪ Arceus White',
    'pikachu_strike': '⚡ Pikachu Strike',
    'lucario'       : '🔵 Lucario',
    'charizard'     : '🔥 Charizard',
}

# ── Config helpers ─────────────────────────────────────────
def load_config():
    if not CONFIG_PATH.exists(): return {}
    try:
        with open(CONFIG_PATH) as f: return json.load(f)
    except Exception: return {}

def save_config_data(data):
    existing = load_config()
    existing.update(data)
    with open(CONFIG_PATH, 'w') as f: json.dump(existing, f, indent=2)

def get_settings():
    cfg = load_config()
    return {k: cfg.get(k, DEFAULT_SETTINGS[k]) for k in DEFAULT_SETTINGS}

def current_theme():
    t = load_config().get('theme', 'classic')
    return t if t in THEMES else 'classic'

def is_configured():
    cfg = load_config()
    has_exchange = any(
        cfg.get(f'{ex}_key','') and cfg.get(f'{ex}_key','') not in ('','YOUR_KEY')
        for ex in EXCHANGES
    )
    has_tg = bool(cfg.get('tg_token','')) and bool(cfg.get('tg_chat_id',''))
    # Token IS the license — tg_token serves as both bot token and license identity
    return has_exchange and has_tg

def get_enabled_exchanges():
    cfg = load_config()
    result = []
    for ex in EXCHANGES:
        key    = cfg.get(f'{ex}_key','').strip()
        secret = cfg.get(f'{ex}_secret','').strip()
        enabled = cfg.get(f'{ex}_enabled', True)
        if key and secret and enabled:
            result.append(ex)
    return result

def exchange_has_credentials(ex):
    cfg = load_config()
    return bool(cfg.get(f'{ex}_key','').strip()) and bool(cfg.get(f'{ex}_secret','').strip())

# ── Time helpers ───────────────────────────────────────────
def _t():  return datetime.now().astimezone().strftime('%I:%M %p')
def _dt(): return datetime.now().astimezone().strftime('%b %d %I:%M %p')
def _date(): return datetime.now().astimezone().strftime('%Y-%m-%d')

# ── State ──────────────────────────────────────────────────
state = {
    'open_positions' : {},
    'trades'         : [],
    'total_pnl'      : 0.0,
    'today_pnl'      : 0.0,
    'wins'           : 0,
    'losses'         : 0,
    'last_signal'    : None,
    'exchange_status': {},
    'balance_cache'  : {},
    'start_time'     : datetime.now().astimezone().strftime('%b %d %I:%M %p'),
    'running'        : False,
    'signal_count'   : 0,
    'tg_poll_offset' : 0,
    'last_error'     : '',
}

# ── License & Device ──────────────────────────────────────
import platform, hashlib as _hl, os as _os

def _device_id():
    """
    Multi-factor device fingerprint.
    Combines hostname + CPU arch + OS + Python path + install dir.
    Hard to fake all at once. Works on Android/Termux and PC.
    """
    try:
        node     = platform.node()         or 'unknown'
        machine  = platform.machine()      or 'unknown'
        system   = platform.system()       or 'unknown'
        release  = platform.release()      or 'unknown'
        py_path  = _os.path.dirname(_os.path.abspath(__file__))
        # Try to get CPU count as extra factor
        try:    cpu = str(_os.cpu_count() or 1)
        except: cpu = '1'
        raw = f"{node}|{machine}|{system}|{release}|{cpu}|{py_path}"
        return _hl.sha256(raw.encode()).hexdigest()[:24]
    except Exception:
        # Fallback — at least use hostname
        return _hl.sha256(platform.node().encode()).hexdigest()[:24]

def _device_name():
    try:
        system = platform.system()
        node   = platform.node()
        machine= platform.machine()
        if system == 'Linux' and 'ANDROID_ROOT' in _os.environ:
            label = node if node else _device_id()[:8]
            return f"Android/{label}"[:40]
        label = node if node else _device_id()[:8]
        return f"{system} {label} ({machine})"[:40]
    except Exception:
        return f"Unknown ({_device_id()[:8]})"

def _update_command():
    """Same one-line command customers used to install the bot the first
    time — running it again re-downloads the latest GMaxSignalBot.py and
    is safe to run while the bot is stopped or running."""
    try:
        if platform.system() == 'Linux' and 'ANDROID_ROOT' in _os.environ:
            return ('pkg install curl -y && curl -fsSL '
                    'https://raw.githubusercontent.com/Gmax2026/Gmax-V1/main/setup_mobile.sh | bash')
    except Exception:
        pass
    return ('curl -fsSL '
            'https://raw.githubusercontent.com/Gmax2026/Gmax-V1/main/setup_pc.sh | bash')

_license_cache = {'valid': False, 'checked_at': 0, 'expiry': ''}
_contact_cache = {'contacts': [], 'checked_at': 0}

def _fetch_contact_info():
    """Fetch Contact Us info (Telegram/FB/WhatsApp/Email) from the license server.
    Cached for 10 minutes so we don't hit the server on every page load, and falls
    back to the last known-good copy if the server is briefly unreachable."""
    global _contact_cache
    if time.time() - _contact_cache['checked_at'] < 600 and _contact_cache['contacts']:
        return _contact_cache['contacts']
    try:
        r = requests.get(f"{LICENSE_SERVER_URL}/contact-info", timeout=10)
        data = r.json()
        contacts = data.get('contacts', [])
        if contacts:
            _contact_cache = {'contacts': contacts, 'checked_at': time.time()}
        return contacts
    except Exception as e:
        log.info(f"contact info fetch error: {e}")
        return _contact_cache['contacts']


_pending_update = {'version': None, 'whats_new': ''}

def license_check(force=False):
    global _license_cache
    now = time.time()
    if not force and (now - _license_cache.get('checked_at', 0)) < 1800:
        return _license_cache.get('valid', False)

    cfg = load_config()
    token = cfg.get('tg_token', '').strip()
    if not token:
        _license_cache = {'valid': False, 'checked_at': now, 'reason': 'no_token'}
        return False

    # Get real stats
    try:
        ov = _overall_stats()
    except Exception:
        ov = {'total_pnl': 0.0, 'today_pnl': 0.0}

    # Get open positions and trade count
    try:
        open_pos    = len(state.get('open_positions', {}))
        total_trades= len(state.get('trades', []))
    except Exception:
        open_pos = 0; total_trades = 0

    for attempt in range(2):
        try:
            r = requests.post(f"{LICENSE_SERVER_URL}/validate", json={
                'token'         : token,
                'device_id'     : _device_id(),
                'file_hash'     : _file_hash(),
                'bot_version'   : BOT_VERSION,
                'pnl_today'     : round(float(ov.get('today_pnl', 0)), 4),
                'pnl_total'     : round(float(ov.get('total_pnl', 0)), 4),
                'open_positions': open_pos,
                'total_trades'  : total_trades,
            }, timeout=60)
            if not r.text or not r.text.strip():
                raise Exception("Empty response")
            try:
                d = r.json()
            except ValueError:
                # Server returned something that isn't JSON (HTML error page,
                # proxy timeout page, etc). Log enough to diagnose without
                # spamming the whole page body every 30s.
                raise Exception(f"Non-JSON response (status {r.status_code}): {r.text[:120]!r}")
            valid = d.get('valid', False)
            _license_cache = {
                'valid'     : valid,
                'checked_at': now,
                'expiry'    : d.get('expiry', ''),
                'days'      : d.get('days_remaining', 0),
                'reason'    : d.get('reason', ''),
                'message'   : d.get('message', ''),
            }
            # Update notice — server tells us a newer version has been
            # released. This never auto-downloads or restarts anything —
            # it only shows a persistent "please update" notice on the
            # dashboard and in Telegram until the customer runs the update
            # command themselves. Trading and everything else keeps working
            # normally in the meantime.
            if d.get('update_available') and d.get('latest_version'):
                _pending_update['version'] = d['latest_version']
                _pending_update['whats_new'] = d.get('whats_new', '')
            else:
                _pending_update['version'] = None
                _pending_update['whats_new'] = ''
            save_config_data({
                'license_valid'  : valid,
                'license_expiry' : d.get('expiry', ''),
                'token_status'   : 'active' if valid else 'pending',
            })
            if valid:
                log.info(f"✅ Bot token validated — expires {d.get('expiry','lifetime')}")
            else:
                log.info(f"⏳ Token not yet approved — checking again in 30s")
            return valid
        except Exception as e:
            log.info(f"License check attempt {attempt+1}/2: {e}")
            if attempt == 0:
                time.sleep(10)

    # Grace period — use cached state if server unreachable
    old_valid = cfg.get('license_valid', False)
    _license_cache = {'valid': old_valid, 'checked_at': now, 'reason': 'server_unreachable'}
    return old_valid


def license_activate(token):
    """Validate token with server — token IS the identity now."""
    for attempt in range(3):
        try:
            r = requests.post(f"{LICENSE_SERVER_URL}/validate", json={
                'token'      : token.strip(),
                'device_id'  : _device_id(),
                'device_name': _device_name(),
                'file_hash'  : _file_hash(),
                'pnl_today'  : 0.0,
                'pnl_total'  : 0.0,
                'open_positions': 0,
                'total_trades'  : 0,
            }, timeout=65)
            if not r.text or not r.text.strip():
                raise Exception("Empty response — server waking up")
            return r.json()
        except Exception as e:
            log.info(f"Token validate attempt {attempt+1}/3: {e}")
            if attempt < 2:
                time.sleep(20)
    return {'valid': False, 'message': '⏳ Server is waking up. Please wait 1 minute and try again.'}


def _send_status_report():
    cfg = load_config()
    token   = cfg.get('tg_token','')
    chat_id = cfg.get('tg_chat_id','')
    if not token or not chat_id: return
    try:
        ov = _overall_stats()
        bals = _fetch_balances()
        total_bal = sum(bals.values())
        w = ov['wins']; l = ov['losses']; tot = w+l
        wr = f'{w/tot*100:.0f}%' if tot else '--'
        report = (
            '\U0001f4ca <b>G MAX V1 Status Report</b>\n'
            '\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n'
            f'\U0001f4b0 Balance: <code>${total_bal:.2f}</code>\n'
            f'\U0001f4c8 PnL Today: <code>${ov["today_pnl"]:+.2f}</code>\n'
            f'\U0001f4c8 PnL Total: <code>${ov["total_pnl"]:+.2f}</code>\n'
            f'\U0001f3af Win Rate: {wr} ({w}W/{l}L)\n'
            f'\U0001f4bc Open Positions: {len(state["open_positions"])}\n'
            f'\U0001f4ca Total Trades: {len(state["trades"])}\n'
            f'\U0001f550 {_dt()}'
        )
        requests.post(
            f'https://api.telegram.org/bot{token}/sendMessage',
            data={'chat_id': chat_id, 'text': report, 'parse_mode': 'HTML'},
            timeout=10
        )
        log.info('Status report sent')
    except Exception as e:
        log.info(f'Status report error: {e}')

def _send_data_channel_report():
    """Sends current stats to the license server, which creates (once) or
    edits (every time after) this customer's post in the private data channel.
    Used for backtesting, performance review, and fair billing (don't charge
    a customer who's currently in a loss)."""
    cfg = load_config()
    token = cfg.get('tg_token', '').strip()
    if not token: return
    try:
        ov  = _overall_stats()
        adv = _advanced_stats()
        bals = _fetch_balances()
        total_bal = sum(bals.values())
        open_coins = sorted({display_name(p['symbol']) for p in state['open_positions'].values()})
        closed = [t for t in state['trades'] if t.get('status') == 'closed']
        recent = closed[-10:][::-1]
        history = [{
            'coin'  : display_name(t['symbol']),
            'result': 'tp' if t['pnl'] > 0 else ('sl' if t['pnl'] < 0 else 'be'),
            'pnl'   : round(t['pnl'], 4),
        } for t in recent]

        rr = requests.post(f"{LICENSE_SERVER_URL}/report-stats", json={
            'token'          : token,
            'daily_pnl'      : round(ov.get('today_pnl', 0), 4),
            'total_pnl'      : round(ov.get('total_pnl', 0), 4),
            'total_loss'     : round(sum(t['pnl'] for t in closed if t['pnl'] < 0), 4),
            'total_profit'   : round(sum(t['pnl'] for t in closed if t['pnl'] > 0), 4),
            'winrate'        : round(ov.get('wr', 0), 1),
            'profit_factor'  : (None if ov.get('pf') == float('inf') else round(ov.get('pf', 0), 2)),
            'drawdown'       : round(adv.get('max_drawdown_pct', 0), 2),
            'total_balance'  : round(total_bal, 2),
            'open_positions' : open_coins,
            'trade_history'  : history,
            'bot_version'    : BOT_VERSION,
        }, timeout=20)
        if rr.status_code != 200:
            log.info(f"data channel report rejected: HTTP {rr.status_code} {rr.text[:100]!r}")
    except Exception as e:
        log.info(f"data channel report error: {e}")

REPORT_INTERVAL      = 3600   # customer's own Telegram status report — every 1 hour (was 6 h)
DATA_REPORT_INTERVAL = 3600   # admin data-channel refresh — every 1 hour (was 2 h)

def license_check_loop():
    time.sleep(5)
    last_lic = 0.0
    last_report = 0.0
    last_data_report = 0.0
    while state.get('running', True):
        now = time.time()
        lic_interval = 1800 if load_config().get('token_status') == 'active' else 30
        if now - last_lic >= lic_interval:
            try: license_check(force=True)
            except Exception as e: log.info(f'license check error: {e}')
            last_lic = time.time()
        if now - last_report >= REPORT_INTERVAL:
            try: _send_status_report()
            except Exception as e: log.info(f'report error: {e}')
            last_report = time.time()
        if now - last_data_report >= DATA_REPORT_INTERVAL:
            try: _send_data_channel_report()
            except Exception as e: log.info(f'data report error: {e}')
            last_data_report = time.time()
        time.sleep(20)


def _fetch_balances(max_wait=12):
    """Balances for all enabled exchanges, fetched IN PARALLEL and time-boxed, so
    one slow/unreachable exchange can never freeze the dashboard for minutes.
    Falls back to the last known value for any exchange that doesn't answer."""
    from concurrent.futures import ThreadPoolExecutor, wait as _wait
    totals = {}
    todo = []
    for ex in get_enabled_exchanges():
        cached = state['balance_cache'].get(ex, {})
        if cached and (time.time() - cached.get('ts', 0)) < 60:
            totals[ex] = cached['bal']
        else:
            todo.append(ex)
    if todo:
        def one(ex):
            key, secret, pp = _get_creds(ex)
            bal = _ex_balance(ex, key, secret, pp)
            old = state['balance_cache'].get(ex, {}).get('bal', 0.0)
            if bal == 0.0 and old > 0: bal = old      # a failed call returns 0.0 — keep last good value
            state['balance_cache'][ex] = {'bal': bal, 'ts': time.time()}
            return bal
        pool = ThreadPoolExecutor(max_workers=len(todo))
        futs = {ex: pool.submit(one, ex) for ex in todo}
        _wait(list(futs.values()), timeout=max_wait)
        for ex, f in futs.items():
            stale = state['balance_cache'].get(ex, {}).get('bal', 0.0)
            try:
                totals[ex] = f.result(timeout=0) if f.done() else stale
            except Exception as e:
                log.info(f"balance fetch {ex}: {e}")
                totals[ex] = stale
        pool.shutdown(wait=False)
    return totals

def _total_balance():
    return sum(_fetch_balances().values())

# ── Trade record hygiene ───────────────────────────────────
def _clean_trade(t):
    """Returns a repaired copy of a trade record, or None if it is unusable
    (e.g. a leftover 'pending' lock placeholder that has no symbol). Every
    stats/dashboard function assumes closed trades have symbol, side, pnl."""
    if not isinstance(t, dict): return None
    sym = t.get('symbol')
    if not sym or not isinstance(sym, str): return None
    try:
        pnl = float(t.get('pnl', 0) or 0)
    except (TypeError, ValueError):
        return None
    if pnl != pnl or pnl in (float('inf'), float('-inf')): return None
    t = dict(t)
    t['pnl'] = pnl
    t.setdefault('status', 'closed')
    t.setdefault('side', 'buy')
    t.setdefault('exchange', '')
    t.setdefault('entry', 0)
    t.setdefault('exit', 0)
    t.setdefault('closed', '')
    t.setdefault('reason', '')
    return t

def _sanitize_trades(trades):
    out = []
    for t in trades or []:
        c = _clean_trade(t)
        if c is not None: out.append(c)
    return out

def _append_trade(trade):
    c = _clean_trade(trade)
    if c is None:
        log.info(f"skipped malformed trade record: {str(trade)[:120]}")
        return None
    state['trades'].append(c)
    return c

# ── History ────────────────────────────────────────────────
def load_history():
    if HISTORY_PATH.exists():
        try:
            with open(HISTORY_PATH) as f:
                d = json.load(f)
                raw = d.get('trades', [])
                clean = _sanitize_trades(raw)
                if len(clean) != len(raw):
                    log.info(f"history: dropped {len(raw)-len(clean)} malformed trade record(s)")
                state['trades'] = clean
                # Totals are always rebuilt from the trade list itself, so the
                # dashboard, admin panel and data channel can never disagree
                # with (or drift away from) the trades that are actually shown.
                closed = [t for t in clean if t.get('status') == 'closed']
                state['total_pnl'] = round(sum(t['pnl'] for t in closed), 6)
                state['wins']      = sum(1 for t in closed if t['pnl'] > 0)
                state['losses']    = sum(1 for t in closed if t['pnl'] < 0)
                if len(clean) != len(raw):
                    save_history()
        except Exception as e:
            log.info(f"history load failed: {e}")

def save_history():
    try:
        with open(HISTORY_PATH, 'w') as f:
            json.dump({
                'trades'   : state['trades'][-5000:],
                'total_pnl': state['total_pnl'],
                'wins'     : state['wins'],
                'losses'   : state['losses'],
            }, f)
    except Exception as e:
        log.info(f"history save failed: {e}")

# ── Display helpers ────────────────────────────────────────
def display_name(sym):
    return sym.replace('USDT','').replace('/USDT','').replace(':USDT','').replace('1000000','').replace('1000','')

def _today_str():
    return datetime.now().astimezone().strftime('%Y-%m-%d')

# ── Pure Python Exchange Engine (no ccxt / no Rust) ──────
# ── Pure Python Exchange Engine (no ccxt, no Rust) ────────
import hmac, hashlib, base64, urllib.parse

def _ts():
    return str(int(time.time() * 1000))

def _get_creds(ex):
    cfg = load_config()
    key = cfg.get(f'{ex}_key','').strip()
    sec = cfg.get(f'{ex}_secret','').strip()
    pp  = cfg.get(f'{ex}_passphrase','').strip()
    return key, sec, pp

# ── BINANCE FUTURES ──────────────────────────────
def _binance_sign(secret, params):
    qs = urllib.parse.urlencode(params)
    sig = hmac.new(secret.encode(), qs.encode(), hashlib.sha256).hexdigest()
    return qs + '&signature=' + sig

def _binance_get(path, params, key, secret):
    params['timestamp'] = _ts()
    qs = _binance_sign(secret, params)
    r = requests.get(f'https://fapi.binance.com{path}?{qs}',
                     headers={'X-MBX-APIKEY': key}, timeout=10)
    return r.json()

def _binance_post(path, params, key, secret):
    params['timestamp'] = _ts()
    qs = _binance_sign(secret, params)
    r = requests.post(f'https://fapi.binance.com{path}',
                      data=qs, headers={'X-MBX-APIKEY': key,
                      'Content-Type':'application/x-www-form-urlencoded'}, timeout=10)
    return r.json()

def binance_balance(key, secret):
    d = _binance_get('/fapi/v2/balance', {}, key, secret)
    if isinstance(d, list):
        for asset in d:
            if isinstance(asset, dict) and asset.get('asset') == 'USDT':
                return float(asset.get('availableBalance', 0))
    return 0.0

def binance_price(symbol):
    r = requests.get('https://fapi.binance.com/fapi/v1/ticker/price',
                     params={'symbol': symbol}, timeout=10)
    return float(r.json().get('price', 0))

def binance_listed(symbol):
    r = requests.get('https://fapi.binance.com/fapi/v1/exchangeInfo', timeout=10)
    syms = [s['symbol'] for s in r.json().get('symbols', [])]
    return symbol in syms

def binance_set_leverage(symbol, lev, key, secret):
    try: _binance_post('/fapi/v1/leverage', {'symbol':symbol,'leverage':lev}, key, secret)
    except Exception: pass

def binance_set_margin(symbol, mt, key, secret):
    mtype = 'CROSSED' if mt == 'CROSSED' else 'ISOLATED'
    try: _binance_post('/fapi/v1/marginType', {'symbol':symbol,'marginType':mtype}, key, secret)
    except Exception: pass

def _binance_delete(path, params, key, secret):
    params['timestamp'] = _ts()
    qs = _binance_sign(secret, params)
    r = requests.delete(f'https://fapi.binance.com{path}?{qs}',
                        headers={'X-MBX-APIKEY': key}, timeout=10)
    return r.json()

_binance_mode_cache = {}
def _binance_hedge(key, secret):
    """True if the account uses Hedge Mode (positionSide LONG/SHORT required)."""
    ck = key[-10:]
    c = _binance_mode_cache.get(ck)
    if c and time.time() - c[0] < 600: return c[1]
    try:
        d = _binance_get('/fapi/v1/positionSide/dual', {}, key, secret)
        if isinstance(d, dict) and 'dualSidePosition' in d:
            h = str(d['dualSidePosition']).lower() == 'true'
            _binance_mode_cache[ck] = (time.time(), h)
            return h
    except Exception as e:
        log.info(f"Binance position-mode check: {e}")
    return False

def binance_order(symbol, side, qty, key, secret, close=False):
    """qty is already rounded to the symbol's stepSize (string). close=True
    makes it a reduce-only close so it can never open a fresh opposite position."""
    p = {'symbol':symbol,'side':side.upper(),'type':'MARKET','quantity':str(qty)}
    if _binance_hedge(key, secret):
        if close: p['positionSide'] = 'LONG' if side == 'sell' else 'SHORT'
        else:     p['positionSide'] = 'LONG' if side == 'buy'  else 'SHORT'
    elif close:
        p['reduceOnly'] = 'true'
    return _binance_post('/fapi/v1/order', p, key, secret)

def _binance_algo(symbol, close_side, otype, trigger, key, secret, pos_side=None):
    # Since 2025-12-09 Binance rejects STOP_MARKET / TAKE_PROFIT_MARKET on
    # /fapi/v1/order (error -4120). Conditional orders MUST go to the Algo
    # endpoint, and the price field is 'triggerPrice' (not 'stopPrice').
    p = {'algoType':'CONDITIONAL','symbol':symbol,'side':close_side,'type':otype,
         'triggerPrice':str(trigger),'closePosition':'true','workingType':'MARK_PRICE'}
    if pos_side: p['positionSide'] = pos_side
    return _binance_post('/fapi/v1/algoOrder', p, key, secret)

def binance_tp_sl(symbol, side, qty, tp, sl, key, secret):
    """Returns (ok, message). ok only if BOTH legs were accepted by Binance."""
    close_side = 'SELL' if side == 'buy' else 'BUY'
    pos_side = None
    if _binance_hedge(key, secret):
        pos_side = 'LONG' if side == 'buy' else 'SHORT'
    tp_s = _fmt_price('binance', symbol, tp)
    sl_s = _fmt_price('binance', symbol, sl)
    problems = []
    for label, otype, trig in (('TP','TAKE_PROFIT_MARKET',tp_s), ('SL','STOP_MARKET',sl_s)):
        ok = False; err = ''
        for attempt in range(3):
            try:
                res = _binance_algo(symbol, close_side, otype, trig, key, secret, pos_side)
                if isinstance(res, dict) and res.get('algoId'):
                    log.info(f"✅ Binance {label} set @ {trig}")
                    ok = True; break
                err = (res.get('msg') if isinstance(res, dict) else '') or str(res)[:120]
            except Exception as e:
                err = str(e)[:120]
            time.sleep(1.5)
        if not ok:
            log.info(f"⚠️ Binance {label} FAILED: {err}")
            problems.append(f"{label}: {err}")
    return (not problems), '; '.join(problems)

def binance_cancel_conditionals(symbol, key, secret):
    """Removes leftover TP/SL algo orders after a position closes, so an old
    closePosition order can't fire on the NEXT trade of the same coin."""
    try:
        _binance_delete('/fapi/v1/algoOpenOrders', {'symbol':symbol}, key, secret)
    except Exception as e:
        log.info(f"Binance cancel leftovers {symbol}: {e}")

def binance_pos_size(symbol, key, secret):
    """Returns (size, ok). ok=False means the API call failed — caller must NOT
    treat that as 'position closed', or a transient error will falsely unlock the coin."""
    try:
        d = _binance_get('/fapi/v2/positionRisk', {'symbol':symbol}, key, secret)
    except Exception as e:
        log.info(f"Binance pos_size error: {e}")
        return 0.0, False
    if isinstance(d, list):
        for p in d:
            if p.get('symbol') == symbol:
                return abs(float(p.get('positionAmt', 0))), True
        return 0.0, True  # symbol not in list = genuinely no position
    log.info(f"Binance pos_size unexpected response: {str(d)[:150]}")
    return 0.0, False

# ── BYBIT FUTURES ────────────────────────────────
def bybit_balance(key, secret):
    ts = _ts(); recv = '5000'
    qs = 'accountType=UNIFIED'
    pre = ts + key + recv + qs
    sig = hmac.new(secret.encode(), pre.encode(), hashlib.sha256).hexdigest()
    h = {'X-BAPI-API-KEY':key,'X-BAPI-TIMESTAMP':ts,
         'X-BAPI-RECV-WINDOW':recv,'X-BAPI-SIGN':sig}
    r = requests.get('https://api.bybit.com/v5/account/wallet-balance',
                     params={'accountType':'UNIFIED'}, headers=h, timeout=10)
    try:
        coins = r.json()['result']['list'][0]['coin']
        for c in coins:
            if c['coin'] == 'USDT':
                return float(c.get('availableToWithdraw') or c.get('walletBalance') or 0)
    except Exception: pass
    return 0.0

def bybit_price(symbol):
    r = requests.get('https://api.bybit.com/v5/market/tickers',
                     params={'category':'linear','symbol':symbol}, timeout=10)
    try: return float(r.json()['result']['list'][0]['lastPrice'])
    except Exception: return 0.0

def bybit_listed(symbol):
    r = requests.get('https://api.bybit.com/v5/market/instruments-info',
                     params={'category':'linear','symbol':symbol}, timeout=10)
    try: return len(r.json()['result']['list']) > 0
    except Exception: return False

def _bybit_lot_size(symbol):
    """Get minimum lot size and qty step for symbol from Bybit."""
    try:
        r = requests.get('https://api.bybit.com/v5/market/instruments-info',
                         params={'category':'linear','symbol':symbol}, timeout=10)
        info = r.json()['result']['list'][0]
        lot  = info['lotSizeFilter']
        step = float(lot.get('qtyStep','0.001'))
        minq = float(lot.get('minOrderQty','0.001'))
        return step, minq
    except Exception:
        return 0.001, 0.001

def _bybit_round_qty(symbol, qty):
    """Round qty to valid Bybit lot size step."""
    step, minq = _bybit_lot_size(symbol)
    # Round to step precision
    if step >= 1:
        qty = max(minq, round(qty / step) * step)
        return str(int(qty))
    else:
        decimals = len(str(step).rstrip('0').split('.')[-1]) if '.' in str(step) else 0
        qty = max(minq, round(round(qty / step) * step, decimals))
        return f"{qty:.{decimals}f}"

def bybit_order(symbol, side, qty, key, secret, close=False):
    ts = _ts(); recv = '5000'
    qty_str = str(qty) if isinstance(qty, str) else _bybit_round_qty(symbol, qty)
    payload = {
        'category'   : 'linear',
        'symbol'     : symbol,
        'side'       : side.capitalize(),
        'orderType'  : 'Market',
        'qty'        : qty_str,
        'positionIdx': 0,
    }
    if close: payload['reduceOnly'] = True
    body = json.dumps(payload)
    pre  = ts + key + recv + body
    sig  = hmac.new(secret.encode(), pre.encode(), hashlib.sha256).hexdigest()
    h = {'X-BAPI-API-KEY':key,'X-BAPI-TIMESTAMP':ts,
         'X-BAPI-RECV-WINDOW':recv,'X-BAPI-SIGN':sig,'Content-Type':'application/json'}
    r = requests.post('https://api.bybit.com/v5/order/create',
                      data=body, headers=h, timeout=10)
    return r.json()

def bybit_tp_sl(symbol, side, qty, tp, sl, key, secret):
    """Set TP/SL on Bybit using trading-stop. Returns (ok, message)."""
    tp_s = _fmt_price('bybit', symbol, tp)
    sl_s = _fmt_price('bybit', symbol, sl)
    err = ''
    for attempt in range(3):
        ts = _ts(); recv = '5000'
        payload = {
            'category'   : 'linear',
            'symbol'     : symbol,
            'takeProfit' : tp_s,
            'stopLoss'   : sl_s,
            'tpTriggerBy': 'LastPrice',
            'slTriggerBy': 'LastPrice',
            'tpslMode'   : 'Full',
            'positionIdx': 0,
        }
        body = json.dumps(payload)
        pre  = ts + key + recv + body
        sig  = hmac.new(secret.encode(), pre.encode(), hashlib.sha256).hexdigest()
        h = {'X-BAPI-API-KEY':key,'X-BAPI-TIMESTAMP':ts,
             'X-BAPI-RECV-WINDOW':recv,'X-BAPI-SIGN':sig,'Content-Type':'application/json'}
        try:
            r = requests.post('https://api.bybit.com/v5/position/trading-stop',
                              data=body, headers=h, timeout=10)
            res = r.json()
            # 34040 = "not modified" (already set to these values) — that is success
            if res.get('retCode') in (0, 34040):
                log.info(f"✅ Bybit TP/SL set: TP={tp_s} SL={sl_s}")
                return True, ''
            err = res.get('retMsg', str(res)[:120])
        except Exception as e:
            err = str(e)[:120]
        time.sleep(1.5)
    log.info(f"⚠️ Bybit TP/SL FAILED: {err}")
    return False, err

def _bybit_get(path, params, key, secret):
    ts = _ts(); recv = '5000'
    qs = urllib.parse.urlencode(params)
    sig = hmac.new(secret.encode(), (ts + key + recv + qs).encode(), hashlib.sha256).hexdigest()
    h = {'X-BAPI-API-KEY':key,'X-BAPI-TIMESTAMP':ts,'X-BAPI-RECV-WINDOW':recv,'X-BAPI-SIGN':sig}
    return requests.get(f'https://api.bybit.com{path}?{qs}', headers=h, timeout=10).json()

def bybit_pos_size(symbol, key, secret):
    """Returns (size, ok). ok=False means the API call failed."""
    ts = _ts(); recv = '5000'
    qs = f'category=linear&symbol={symbol}'
    pre = ts + key + recv + qs
    sig = hmac.new(secret.encode(), pre.encode(), hashlib.sha256).hexdigest()
    h = {'X-BAPI-API-KEY':key,'X-BAPI-TIMESTAMP':ts,
         'X-BAPI-RECV-WINDOW':recv,'X-BAPI-SIGN':sig}
    try:
        r = requests.get('https://api.bybit.com/v5/position/list',
                         params={'category':'linear','symbol':symbol}, headers=h, timeout=10)
        data = r.json()
        if data.get('retCode') != 0:
            log.info(f"Bybit pos_size error: {data.get('retMsg','')}")
            return 0.0, False
        for p in data['result']['list']:
            sz = float(p.get('size',0))
            if sz > 0: return sz, True
        return 0.0, True
    except Exception as e:
        log.info(f"Bybit pos_size error: {e}")
        return 0.0, False

# ── BITGET FUTURES ───────────────────────────────
def _bitget_sign(secret, ts, method, path, body=''):
    pre = ts + method.upper() + path + body
    return base64.b64encode(
        hmac.new(secret.encode(), pre.encode(), hashlib.sha256).digest()
    ).decode()

def _bitget_h(key, secret, pp, method, path, body=''):
    ts = _ts()
    sig = _bitget_sign(secret, ts, method, path, body)
    return {'ACCESS-KEY':key,'ACCESS-SIGN':sig,'ACCESS-TIMESTAMP':ts,
            'ACCESS-PASSPHRASE':pp,'Content-Type':'application/json','locale':'en-US'}

def bitget_balance(key, secret, pp):
    # 1) accounts list (no symbol needed)
    try:
        path = '/api/v2/mix/account/accounts?productType=USDT-FUTURES'
        r = requests.get(f'https://api.bitget.com{path}',
                         headers=_bitget_h(key,secret,pp,'GET',path), timeout=10)
        d = r.json()
        if d.get('code') == '00000':
            for a in d.get('data') or []:
                if str(a.get('marginCoin','')).upper() == 'USDT':
                    return float(a.get('available') or a.get('crossedMaxAvailable') or 0)
        else:
            log.info(f"Bitget balance (accounts): {d.get('msg','')}")
    except Exception as e:
        log.info(f"Bitget balance (accounts): {e}")
    # 2) single account — `symbol` is a required parameter on this endpoint
    try:
        path = '/api/v2/mix/account/account?symbol=BTCUSDT&productType=USDT-FUTURES&marginCoin=USDT'
        r = requests.get(f'https://api.bitget.com{path}',
                         headers=_bitget_h(key,secret,pp,'GET',path), timeout=10)
        d = r.json()
        if d.get('code') == '00000':
            return float(d['data'].get('available') or 0)
        log.info(f"Bitget balance (single): {d.get('msg','')}")
    except Exception as e:
        log.info(f"Bitget balance (single): {e}")
    return 0.0

_bitget_mode_cache = {}
def _bitget_hedge(key, secret, pp):
    """True = hedge mode (tradeSide required), False = one-way mode
    (tradeSide ignored, reduceOnly used to close)."""
    ck = key[-10:]
    c = _bitget_mode_cache.get(ck)
    if c and time.time() - c[0] < 600: return c[1]
    try:
        path = '/api/v2/mix/account/account?symbol=BTCUSDT&productType=USDT-FUTURES&marginCoin=USDT'
        r = requests.get(f'https://api.bitget.com{path}',
                         headers=_bitget_h(key,secret,pp,'GET',path), timeout=10)
        d = r.json()
        if d.get('code') == '00000':
            pm = str(d['data'].get('posMode','')).lower()
            if pm in ('hedge_mode', 'one_way_mode'):
                h = (pm == 'hedge_mode')
                _bitget_mode_cache[ck] = (time.time(), h)
                return h
    except Exception as e:
        log.info(f"Bitget position-mode check: {e}")
    return True   # Bitget's default for new accounts

def bitget_price(symbol):
    sym = symbol if symbol.endswith('USDT') else symbol+'USDT'
    r = requests.get('https://api.bitget.com/api/v2/mix/market/ticker',
                     params={'productType':'USDT-FUTURES','symbol':sym}, timeout=10)
    try: return float(r.json()['data'][0]['lastPr'])
    except Exception: return 0.0

def bitget_listed(symbol):
    r = requests.get('https://api.bitget.com/api/v2/mix/market/contracts',
                     params={'productType':'USDT-FUTURES'}, timeout=10)
    try:
        sym = symbol if symbol.endswith('USDT') else symbol+'USDT'
        syms = [s['symbol'] for s in r.json().get('data',[])]
        return sym in syms
    except Exception: return False

def bitget_order(symbol, side, qty, key, secret, pp, mt='CROSSED', close=False,
                 tp=None, sl=None):
    """Market order. Open orders carry the TP/SL as presetStopSurplusPrice /
    presetStopLossPrice, so protection is attached atomically to the fill.
    qty is already rounded to the contract's size step (string)."""
    path = '/api/v2/mix/order/place-order'
    sym = symbol if symbol.endswith('USDT') else symbol+'USDT'
    margin_mode = 'crossed' if mt == 'CROSSED' else 'isolated'
    hedge = _bitget_hedge(key, secret, pp)
    body = {'symbol':sym,'productType':'USDT-FUTURES','marginMode':margin_mode,
            'marginCoin':'USDT','size':str(qty),'orderType':'market'}
    if close:
        if hedge:
            # hedge mode: `side` is the POSITION direction. To close a long: buy + close.
            body['side'] = 'buy' if side == 'sell' else 'sell'
            body['tradeSide'] = 'close'
        else:
            body['side'] = side
            body['reduceOnly'] = 'YES'
    else:
        body['side'] = side
        if hedge: body['tradeSide'] = 'open'
        if tp is not None: body['presetStopSurplusPrice'] = _fmt_price('bitget', symbol, tp)
        if sl is not None: body['presetStopLossPrice']    = _fmt_price('bitget', symbol, sl)
    body = json.dumps(body)
    r = requests.post(f'https://api.bitget.com{path}', data=body,
                      headers=_bitget_h(key,secret,pp,'POST',path,body), timeout=10)
    return r.json()

def bitget_pos_size(symbol, key, secret, pp):
    """Returns (size, ok). ok=False means the API call failed."""
    sym = symbol if symbol.endswith('USDT') else symbol+'USDT'
    path = f'/api/v2/mix/position/single-position?productType=USDT-FUTURES&symbol={sym}&marginCoin=USDT'
    try:
        r = requests.get(f'https://api.bitget.com{path}',
                         headers=_bitget_h(key,secret,pp,'GET',path), timeout=10)
        data = r.json()
        if data.get('code') != '00000':
            log.info(f"Bitget pos_size error: {data.get('msg','')}")
            return 0.0, False
        for p in data.get('data',[]):
            sz = float(p.get('total',0))
            if sz > 0: return sz, True
        return 0.0, True
    except Exception as e:
        log.info(f"Bitget pos_size error: {e}")
        return 0.0, False

# ── OKX FUTURES ─────────────────────────────────
def _okx_sign(secret, ts, method, path, body=''):
    pre = ts + method.upper() + path + body
    return base64.b64encode(
        hmac.new(secret.encode(), pre.encode(), hashlib.sha256).digest()
    ).decode()

def _okx_h(key, secret, pp, method, path, body=''):
    ts = datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%S.000Z')
    sig = _okx_sign(secret, ts, method, path, body)
    return {'OK-ACCESS-KEY':key,'OK-ACCESS-SIGN':sig,'OK-ACCESS-TIMESTAMP':ts,
            'OK-ACCESS-PASSPHRASE':pp,'Content-Type':'application/json'}

def okx_balance(key, secret, pp):
    path = '/api/v5/account/balance?ccy=USDT'
    r = requests.get(f'https://www.okx.com{path}',
                     headers=_okx_h(key,secret,pp,'GET',path), timeout=10)
    try:
        for d in r.json()['data'][0]['details']:
            if d['ccy'] == 'USDT':
                return float(d.get('availEq') or d.get('eq') or 0)
    except Exception: pass
    return 0.0

def okx_price(symbol):
    inst = symbol.replace('USDT','') + '-USDT-SWAP'
    r = requests.get('https://www.okx.com/api/v5/market/ticker',
                     params={'instId':inst}, timeout=10)
    try: return float(r.json()['data'][0]['last'])
    except Exception: return 0.0

def okx_listed(symbol):
    inst = symbol.replace('USDT','') + '-USDT-SWAP'
    r = requests.get('https://www.okx.com/api/v5/public/instruments',
                     params={'instType':'SWAP','instId':inst}, timeout=10)
    try: return len(r.json().get('data',[])) > 0
    except Exception: return False

_okx_mode_cache = {}
def _okx_long_short(key, secret, pp):
    """True = long/short (hedge) mode: posSide required. False = net mode: posSide must be omitted."""
    ck = key[-10:]
    c = _okx_mode_cache.get(ck)
    if c and time.time() - c[0] < 600: return c[1]
    try:
        path = '/api/v5/account/config'
        r = requests.get(f'https://www.okx.com{path}',
                         headers=_okx_h(key,secret,pp,'GET',path), timeout=10)
        d = r.json()
        if d.get('code') == '0' and d.get('data'):
            pm = d['data'][0].get('posMode','')
            h = (pm == 'long_short_mode')
            _okx_mode_cache[ck] = (time.time(), h)
            return h
    except Exception as e:
        log.info(f"OKX position-mode check: {e}")
    return True

def okx_order(symbol, side, qty, key, secret, pp, mt='CROSSED', close=False):
    """qty is a CONTRACT count (string, already converted using the instrument's
    ctVal and rounded to lotSz) — the old code sent coin quantity as contracts,
    which oversizes positions massively on coins with a large contract value."""
    inst = symbol.replace('USDT','') + '-USDT-SWAP'
    td_mode = 'cross' if mt == 'CROSSED' else 'isolated'
    body = {'instId':inst,'tdMode':td_mode,'side':side,'ordType':'market','sz':str(qty)}
    if _okx_long_short(key, secret, pp):
        # posSide is the position direction; a close order is on the opposite `side`
        if close: body['posSide'] = 'long' if side == 'sell' else 'short'
        else:     body['posSide'] = 'long' if side == 'buy' else 'short'
    elif close:
        body['reduceOnly'] = True
    body = json.dumps(body)
    path = '/api/v5/trade/order'
    r = requests.post(f'https://www.okx.com{path}', data=body,
                      headers=_okx_h(key,secret,pp,'POST',path,body), timeout=10)
    return r.json()

def okx_pos_size(symbol, key, secret, pp):
    """Returns (size, ok). ok=False means the API call failed."""
    inst = symbol.replace('USDT','') + '-USDT-SWAP'
    path = f'/api/v5/account/positions?instId={inst}'
    try:
        r = requests.get(f'https://www.okx.com{path}',
                         headers=_okx_h(key,secret,pp,'GET',path), timeout=10)
        data = r.json()
        if data.get('code') != '0':
            log.info(f"OKX pos_size error: {data.get('msg','')}")
            return 0.0, False
        for p in data.get('data',[]):
            sz = float(p.get('pos',0))
            if sz != 0: return abs(sz), True
        return 0.0, True
    except Exception as e:
        log.info(f"OKX pos_size error: {e}")
        return 0.0, False

# ── KUCOIN FUTURES ───────────────────────────────
def _kucoin_sign(secret, ts, method, path, body=''):
    pre = ts + method.upper() + path + body
    return base64.b64encode(
        hmac.new(secret.encode(), pre.encode(), hashlib.sha256).digest()
    ).decode()

def _kucoin_h(key, secret, pp, method, path, body=''):
    ts = _ts()
    sig = _kucoin_sign(secret, ts, method, path, body)
    pp_sig = base64.b64encode(
        hmac.new('2'.encode(), pp.encode(), hashlib.sha256).digest()
    ).decode() if pp else pp
    return {'KC-API-KEY':key,'KC-API-SIGN':sig,'KC-API-TIMESTAMP':ts,
            'KC-API-PASSPHRASE':pp_sig,'KC-API-KEY-VERSION':'2',
            'Content-Type':'application/json'}

def kucoin_balance(key, secret, pp):
    path = '/api/v1/account-overview?currency=USDT'
    r = requests.get(f'https://api-futures.kucoin.com{path}',
                     headers=_kucoin_h(key,secret,pp,'GET',path), timeout=10)
    try: return float(r.json()['data'].get('availableBalance',0))
    except Exception: return 0.0

def kucoin_price(symbol):
    sym = symbol.replace('USDT','USDTM')
    r = requests.get('https://api-futures.kucoin.com/api/v1/ticker',
                     params={'symbol':sym}, timeout=10)
    try: return float(r.json()['data']['price'])
    except Exception: return 0.0

def kucoin_listed(symbol):
    r = requests.get('https://api-futures.kucoin.com/api/v1/contracts/active', timeout=10)
    try:
        syms = [s['symbol'] for s in r.json().get('data',[])]
        return symbol.replace('USDT','USDTM') in syms
    except Exception: return False

def kucoin_order(symbol, side, qty, key, secret, pp, lev=5, close=False):
    """qty = LOT count (string; already converted with the contract multiplier).
    Uses the customer's real leverage setting (was hard-coded to 5)."""
    sym = symbol.replace('USDT','USDTM')
    path = '/api/v1/orders'
    b = {'clientOid':_ts(),'side':side,'symbol':sym,'type':'market',
         'size':int(float(qty)),'leverage':str(lev)}
    if close: b['reduceOnly'] = True
    body = json.dumps(b)
    r = requests.post(f'https://api-futures.kucoin.com{path}', data=body,
                      headers=_kucoin_h(key,secret,pp,'POST',path,body), timeout=10)
    return r.json()

def kucoin_pos_size(symbol, key, secret, pp):
    """Returns (size, ok). ok=False means the API call failed."""
    sym = symbol.replace('USDT','USDTM')
    path = f'/api/v1/position?symbol={sym}'
    try:
        r = requests.get(f'https://api-futures.kucoin.com{path}',
                         headers=_kucoin_h(key,secret,pp,'GET',path), timeout=10)
        data = r.json()
        if data.get('code') != '200000':
            log.info(f"KuCoin pos_size error: {data.get('msg','')}")
            return 0.0, False
        return abs(float(data.get('data',{}).get('currentQty',0))), True
    except Exception as e:
        log.info(f"KuCoin pos_size error: {e}")
        return 0.0, False

def _bitget_tpsl_pending(sym, key, secret, pp):
    """Returns (has_tp, has_sl) for pending TP/SL plan orders, or None if unknown."""
    try:
        path = f'/api/v2/mix/order/orders-plan-pending?productType=USDT-FUTURES&planType=profit_loss&symbol={sym}'
        r = requests.get(f'https://api.bitget.com{path}',
                         headers=_bitget_h(key,secret,pp,'GET',path), timeout=10)
        d = r.json()
        if d.get('code') != '00000': return None
        data = d.get('data') or {}
        lst = (data.get('entrustedList') if isinstance(data, dict) else data) or []
        types = [str(x.get('planType','')).lower() for x in lst if isinstance(x, dict)]
        has_tp = any(t in ('profit_plan','pos_profit') for t in types)
        has_sl = any(t in ('loss_plan','pos_loss') for t in types)
        if not types and lst: has_tp = has_sl = len(lst) >= 2   # unknown shape: fall back to count
        return has_tp, has_sl
    except Exception as e:
        log.info(f"Bitget tpsl pending check: {e}")
        return None

def _bitget_tp_sl(symbol, side, qty, tp, sl, key, secret, pp, mt='CROSSED'):
    """The TP/SL was attached to the entry order (preset). Here we VERIFY it is
    really on the exchange and, if not, place position-level TP/SL plans.
    Returns (ok, message)."""
    sym = symbol if symbol.endswith('USDT') else symbol+'USDT'
    time.sleep(1.5)
    chk = _bitget_tpsl_pending(sym, key, secret, pp)
    if chk is None:
        # could not verify — do not risk stacking duplicates; treat as placed
        return True, ''
    has_tp, has_sl = chk
    if has_tp and has_sl:
        log.info("✅ Bitget TP/SL verified on exchange")
        return True, ''
    log.info(f"⚠️ Bitget TP/SL missing on exchange (TP={has_tp} SL={has_sl}) — placing position TP/SL")
    hedge = _bitget_hedge(key, secret, pp)
    hold = ('long' if side == 'buy' else 'short') if hedge else ('buy' if side == 'buy' else 'sell')
    problems = []
    legs = []
    if not has_tp: legs.append(('TP','pos_profit',tp))
    if not has_sl: legs.append(('SL','pos_loss',sl))
    for label, ptype, price in legs:
        px = _fmt_price('bitget', symbol, price)
        ok = False; err = ''
        for attempt in range(3):
            try:
                path = '/api/v2/mix/order/place-tpsl-order'
                body = json.dumps({
                    'marginCoin':'USDT','productType':'USDT-FUTURES','symbol':sym,
                    'planType':ptype,'triggerPrice':px,'triggerType':'mark_price',
                    'executePrice':'0','holdSide':hold,
                })
                r = requests.post(f'https://api.bitget.com{path}', data=body,
                                  headers=_bitget_h(key,secret,pp,'POST',path,body), timeout=10)
                d = r.json()
                if d.get('code') == '00000':
                    ok = True; log.info(f"✅ Bitget {label} plan set @ {px}"); break
                err = d.get('msg', str(d)[:120])
            except Exception as e:
                err = str(e)[:120]
            time.sleep(1.5)
        if not ok: problems.append(f"{label}: {err}")
    return (not problems), '; '.join(problems)

def _okx_tp_sl(symbol, side, qty, tp, sl, key, secret, pp, mt='CROSSED'):
    """One OCO algo order (TP + SL together): when one side fires the other is
    cancelled automatically, so no orphan order is left to hit a later trade.
    qty = contract count string. Returns (ok, message)."""
    inst = symbol.replace('USDT','') + '-USDT-SWAP'
    close_side = 'sell' if side=='buy' else 'buy'
    td_mode    = 'cross' if mt == 'CROSSED' else 'isolated'
    tp_s = _fmt_price('okx', symbol, tp)
    sl_s = _fmt_price('okx', symbol, sl)
    ls = _okx_long_short(key, secret, pp)
    err = ''
    for attempt in range(3):
        try:
            b = {'instId':inst,'tdMode':td_mode,'side':close_side,'ordType':'oco',
                 'sz':str(qty),'reduceOnly':True,
                 'tpTriggerPx':tp_s,'tpOrdPx':'-1','tpTriggerPxType':'last',
                 'slTriggerPx':sl_s,'slOrdPx':'-1','slTriggerPxType':'last'}
            if ls: b['posSide'] = 'long' if side=='buy' else 'short'
            body = json.dumps(b)
            path = '/api/v5/trade/order-algo'
            r = requests.post(f'https://www.okx.com{path}', data=body,
                              headers=_okx_h(key,secret,pp,'POST',path,body), timeout=10)
            d = r.json()
            if d.get('code') == '0' and d.get('data') and d['data'][0].get('sCode') in ('0', None, ''):
                log.info(f"✅ OKX TP/SL (OCO) set: TP={tp_s} SL={sl_s}")
                return True, ''
            err = (d['data'][0].get('sMsg') if d.get('data') else '') or d.get('msg', str(d)[:120])
        except Exception as e:
            err = str(e)[:120]
        time.sleep(1.5)
    log.info(f"⚠️ OKX TP/SL FAILED: {err}")
    return False, err

def _kucoin_delete(path, key, secret, pp):
    return requests.delete(f'https://api-futures.kucoin.com{path}',
                           headers=_kucoin_h(key,secret,pp,'DELETE',path), timeout=10).json()

def kucoin_cancel_leftovers(symbol, key, secret, pp):
    """After a close, cancel the surviving TP limit / SL stop order."""
    sym = symbol.replace('USDT','USDTM')
    for path in (f'/api/v1/orders?symbol={sym}', f'/api/v1/stopOrders?symbol={sym}'):
        try: _kucoin_delete(path, key, secret, pp)
        except Exception as e: log.info(f"KuCoin cancel leftovers {symbol}: {e}")

def _kucoin_tp_sl(symbol, side, qty, tp, sl, key, secret, pp):
    """TP (reduce-only limit) + SL (stop-market). qty = lot count. Each leg is
    checked; returns (ok, message)."""
    sym = symbol.replace('USDT','USDTM')
    close_side = 'sell' if side=='buy' else 'buy'
    size = int(float(qty))
    tp_s = _fmt_price('kucoin', symbol, tp)
    sl_s = _fmt_price('kucoin', symbol, sl)
    problems = []
    legs = (
        ('TP', '/api/v1/orders', {'clientOid': _ts()+'tp','side':close_side,'symbol':sym,
            'type':'limit','size':size,'price':tp_s,'reduceOnly':True}),
        ('SL', '/api/v1/st-orders', {'clientOid': _ts()+'sl','side':close_side,'symbol':sym,
            'type':'market','size':size,'stop':'down' if side=='buy' else 'up',
            'stopPrice':sl_s,'stopPriceType':'TP','reduceOnly':True}),
    )
    for label, path, payload in legs:
        ok = False; err = ''
        for attempt in range(3):
            try:
                payload['clientOid'] = _ts() + label.lower() + str(attempt)
                body = json.dumps(payload)
                r = requests.post(f'https://api-futures.kucoin.com{path}', data=body,
                                  headers=_kucoin_h(key,secret,pp,'POST',path,body), timeout=10)
                d = r.json()
                if d.get('code') == '200000':
                    ok = True; log.info(f"✅ KuCoin {label} set"); break
                err = d.get('msg', str(d)[:120])
            except Exception as e:
                err = str(e)[:120]
            time.sleep(1.5)
        if not ok: problems.append(f"{label}: {err}")
    return (not problems), '; '.join(problems)

# ── Leverage / margin-mode setters ───────────────
def _bybit_set_margin_mode(symbol, mt, key, secret):
    """mt: 'CROSSED' or 'ISOLATED'. Bybit switch-isolated: 0=cross-margin, 1=isolated-margin."""
    try:
        trade_mode = 0 if mt == 'CROSSED' else 1
        ts = _ts(); recv = '5000'
        body = json.dumps({'category':'linear','symbol':symbol,
                           'tradeMode':trade_mode,
                           'buyLeverage':'20', 'sellLeverage':'20'})
        pre  = ts + key + recv + body
        sig  = hmac.new(secret.encode(), pre.encode(), hashlib.sha256).hexdigest()
        h = {'X-BAPI-API-KEY':key,'X-BAPI-TIMESTAMP':ts,
             'X-BAPI-RECV-WINDOW':recv,'X-BAPI-SIGN':sig,'Content-Type':'application/json'}
        r = requests.post('https://api.bybit.com/v5/position/switch-isolated',
                          data=body, headers=h, timeout=10)
        res = r.json()
        # retCode 0 = success, 110026 = "already in this mode" — both are fine, not real errors
        if res.get('retCode') not in (0, 110026):
            log.info(f"Bybit set margin mode: {res.get('retMsg','')}")
    except Exception as e:
        log.info(f"Bybit set margin mode: {e}")

def _bybit_set_leverage(symbol, lev, key, secret):
    try:
        ts = _ts(); recv = '5000'
        body = json.dumps({'category':'linear','symbol':symbol,
                           'buyLeverage':str(lev),'sellLeverage':str(lev)})
        pre  = ts + key + recv + body
        sig  = hmac.new(secret.encode(), pre.encode(), hashlib.sha256).hexdigest()
        h = {'X-BAPI-API-KEY':key,'X-BAPI-TIMESTAMP':ts,
             'X-BAPI-RECV-WINDOW':recv,'X-BAPI-SIGN':sig,'Content-Type':'application/json'}
        requests.post('https://api.bybit.com/v5/position/set-leverage',
                      data=body, headers=h, timeout=10)
    except Exception as e:
        log.info(f"Bybit set leverage: {e}")

def _bitget_set_margin_mode(symbol, mt, key, secret, pp):
    """mt: 'CROSSED' or 'ISOLATED'."""
    try:
        path = '/api/v2/mix/account/set-margin-mode'
        sym  = symbol if symbol.endswith('USDT') else symbol + 'USDT'
        mode = 'crossed' if mt == 'CROSSED' else 'isolated'
        body = json.dumps({'symbol':sym,'productType':'USDT-FUTURES',
                           'marginCoin':'USDT','marginMode':mode})
        r = requests.post(f'https://api.bitget.com{path}', data=body,
                          headers=_bitget_h(key,secret,pp,'POST',path,body), timeout=10)
        d = r.json()
        # code 40872/45117-type "cannot change with open position" are expected, only log others
        if d.get('code') != '00000':
            log.info(f"Bitget set margin mode: {d.get('msg','')}")
    except Exception as e:
        log.info(f"Bitget set margin mode: {e}")

def _bitget_set_leverage(symbol, lev, key, secret, pp):
    try:
        path = '/api/v2/mix/account/set-leverage'
        sym  = symbol if symbol.endswith('USDT') else symbol + 'USDT'
        body = json.dumps({'symbol':sym,'productType':'USDT-FUTURES',
                           'marginCoin':'USDT','leverage':str(lev)})
        r = requests.post(f'https://api.bitget.com{path}', data=body,
                          headers=_bitget_h(key,secret,pp,'POST',path,body), timeout=10)
        d = r.json()
        if d.get('code') != '00000':
            log.info(f"Bitget set leverage: {d.get('msg','')}")
    except Exception as e:
        log.info(f"Bitget set leverage: {e}")

def _okx_set_leverage(symbol, lev, key, secret, pp, mt='CROSSED'):
    try:
        inst = symbol.replace('USDT','') + '-USDT-SWAP'
        mgn_mode = 'cross' if mt == 'CROSSED' else 'isolated'
        body = json.dumps({'instId':inst,'lever':str(lev),'mgnMode':mgn_mode})
        path = '/api/v5/account/set-leverage'
        requests.post(f'https://www.okx.com{path}', data=body,
                      headers=_okx_h(key,secret,pp,'POST',path,body), timeout=10)
    except Exception as e:
        log.info(f"OKX set leverage: {e}")

def _kucoin_set_margin_mode(symbol, mt, key, secret, pp):
    """mt: 'CROSSED' or 'ISOLATED'. KuCoin position-mode: 'CROSS' or 'ISOLATED'."""
    try:
        sym = symbol.replace('USDT','USDTM')
        path = '/api/v2/position/changeMarginMode'
        mode = 'CROSS' if mt == 'CROSSED' else 'ISOLATED'
        body = json.dumps({'symbol':sym,'marginMode':mode})
        requests.post(f'https://api-futures.kucoin.com{path}', data=body,
                      headers=_kucoin_h(key,secret,pp,'POST',path,body), timeout=10)
    except Exception as e:
        log.info(f"KuCoin set margin mode: {e}")

# ── Symbol rules: lot size / tick size / contract size ─────
# Every exchange rejects orders whose quantity or price doesn't sit on its
# step grid. These helpers look the rules up (cached 1h) so quantities are
# rounded DOWN to the step and TP/SL prices to the tick — and so OKX/KuCoin
# contract counts are converted from coins correctly.
_rules_cache = {}
_binance_info = {'ts': 0, 'map': {}}
_rules_lock = threading.Lock()

def _dec(x): return Decimal(str(x))

def _floor_step(v, step):
    v = _dec(v); st = _dec(step)
    if st <= 0: return v
    return (v / st).to_integral_value(rounding=ROUND_DOWN) * st

def _round_step(v, step):
    v = _dec(v); st = _dec(step)
    if st <= 0: return v
    return (v / st).to_integral_value() * st

def _fmt_dec(d):
    t = format(d, 'f')
    if '.' in t: t = t.rstrip('0').rstrip('.')
    return t or '0'

def _load_rules(ex, symbol):
    Z = Decimal(0)
    if ex == 'binance':
        with _rules_lock:
            if time.time() - _binance_info['ts'] > 3600 or not _binance_info['map']:
                r = requests.get('https://fapi.binance.com/fapi/v1/exchangeInfo', timeout=15).json()
                m = {}
                for sy in r.get('symbols', []):
                    f = {x.get('filterType'): x for x in sy.get('filters', [])}
                    lot = f.get('LOT_SIZE', {}); mlot = f.get('MARKET_LOT_SIZE', {})
                    step = _dec(mlot.get('stepSize') or lot.get('stepSize') or '0')
                    if step <= 0: step = _dec(lot.get('stepSize') or '0.001')
                    m[sy['symbol']] = {
                        'step': step,
                        'min': max(_dec(lot.get('minQty', '0')), _dec(mlot.get('minQty', '0'))),
                        'tick': _dec(f.get('PRICE_FILTER', {}).get('tickSize', '0')),
                        'ct': Decimal(1),
                        'min_notional': _dec((f.get('MIN_NOTIONAL') or {}).get('notional', '0')),
                    }
                if m: _binance_info.update(ts=time.time(), map=m)
            return _binance_info['map'].get(symbol)
    if ex == 'bybit':
        r = requests.get('https://api.bybit.com/v5/market/instruments-info',
                         params={'category':'linear','symbol':symbol}, timeout=10).json()
        info = r['result']['list'][0]
        lot = info['lotSizeFilter']
        return {'step': _dec(lot.get('qtyStep', '0.001')), 'min': _dec(lot.get('minOrderQty', '0.001')),
                'tick': _dec(info.get('priceFilter', {}).get('tickSize', '0')), 'ct': Decimal(1),
                'min_notional': _dec(lot.get('minNotionalValue') or '0')}
    if ex == 'bitget':
        sym = symbol if symbol.endswith('USDT') else symbol + 'USDT'
        r = requests.get('https://api.bitget.com/api/v2/mix/market/contracts',
                         params={'productType':'USDT-FUTURES','symbol':sym}, timeout=10).json()
        d = r['data'][0]
        vp = int(d.get('volumePlace', 3)); pp_ = int(d.get('pricePlace', 4))
        step = _dec(d.get('sizeMultiplier') or (Decimal(10) ** -vp))
        end = _dec(d.get('priceEndStep') or '1')
        return {'step': step, 'min': _dec(d.get('minTradeNum', '0') or '0'),
                'tick': end * (Decimal(10) ** -pp_), 'ct': Decimal(1),
                'min_notional': _dec(d.get('minTradeUSDT') or '0')}
    if ex == 'okx':
        inst = symbol.replace('USDT', '') + '-USDT-SWAP'
        r = requests.get('https://www.okx.com/api/v5/public/instruments',
                         params={'instType':'SWAP','instId':inst}, timeout=10).json()
        d = r['data'][0]
        return {'step': _dec(d.get('lotSz') or '1'), 'min': _dec(d.get('minSz') or '1'),
                'tick': _dec(d.get('tickSz') or '0'), 'ct': _dec(d.get('ctVal') or '1') * _dec(d.get('ctMult') or '1'),
                'min_notional': Z}
    if ex == 'kucoin':
        sym = symbol.replace('USDT', 'USDTM')
        r = requests.get('https://api-futures.kucoin.com/api/v1/contracts/active', timeout=15).json()
        for d in r.get('data', []):
            if d.get('symbol') == sym:
                lot = _dec(d.get('lotSize') or '1')
                return {'step': lot, 'min': lot, 'tick': _dec(d.get('tickSize') or '0'),
                        'ct': abs(_dec(d.get('multiplier') or '1')), 'min_notional': Z}
    return None

def _get_rules(ex, symbol):
    ck = (ex, symbol); c = _rules_cache.get(ck)
    if c and time.time() - c[0] < 3600: return c[1]
    rules = None
    try: rules = _load_rules(ex, symbol)
    except Exception as e: log.info(f"rules lookup {ex}:{symbol}: {e}")
    if rules:
        _rules_cache[ck] = (time.time(), rules)
        return rules
    return c[1] if c else None

def _fmt_price(ex, symbol, price):
    """Price rounded to the exchange tick size, as a plain string."""
    try:
        r = _get_rules(ex, symbol)
        if r and r['tick'] > 0:
            return _fmt_dec(_round_step(price, r['tick']))
    except Exception as e:
        log.info(f"fmt_price {ex}:{symbol}: {e}")
    return str(price)

def _plan_size(ex, symbol, qty_coins, price):
    """Converts a wanted coin quantity into the exchange-native order size.
    Returns (size_string, real_coin_qty). Raises ValueError with a customer-readable
    reason if the order can't be placed (below minimum, specs unavailable)."""
    rules = _get_rules(ex, symbol)
    if not rules:
        if ex in ('okx', 'kucoin'):
            raise ValueError(f"could not load {EXCHANGE_LABELS[ex]} contract specs for {display_name(symbol)} — skipped to avoid a wrongly-sized order")
        q = round(qty_coins, 3)
        if q <= 0: raise ValueError("calculated quantity is 0")
        return str(q), q
    units = _floor_step(_dec(qty_coins) / rules['ct'], rules['step'])
    if units <= 0 or units < rules['min']:
        need = rules['min'] * rules['ct'] * _dec(price)
        raise ValueError(f"margin too small for {display_name(symbol)} on {EXCHANGE_LABELS[ex]} — minimum order is about ${float(need):.2f} notional")
    real = float(units * rules['ct'])
    if rules['min_notional'] > 0 and real * price < float(rules['min_notional']):
        raise ValueError(f"order value ${real*price:.2f} is below {EXCHANGE_LABELS[ex]}'s minimum (${float(rules['min_notional']):.2f}) for {display_name(symbol)}")
    return _fmt_dec(units), real

def _order_ok(ex, res):
    """(ok, error_message) for an order-placement response, per exchange."""
    if not res: return False, 'No response'
    try:
        if ex == 'binance': return (True, '') if res.get('orderId') else (False, res.get('msg', str(res)[:100]))
        if ex == 'bybit':   return (True, '') if res.get('retCode') == 0 else (False, res.get('retMsg', str(res)[:100]))
        if ex == 'bitget':  return (True, '') if res.get('code') == '00000' else (False, res.get('msg', str(res)[:100]))
        if ex == 'okx':
            if res.get('data') and res['data'][0].get('sCode') == '0': return True, ''
            return False, (res['data'][0].get('sMsg', '') if res.get('data') else '') or str(res)[:100]
        if ex == 'kucoin': return (True, '') if res.get('code') == '200000' else (False, res.get('msg', str(res)[:100]))
    except Exception:
        pass
    return False, str(res)[:100]

def close_position_market(ex, symbol, pos, k, sec, pp):
    """Reduce-only market close of a tracked position. Returns (ok, message)."""
    try:
        size = pos.get('size')
        if not size:
            size, _ = _plan_size(ex, symbol, pos['qty'], pos.get('entry') or _ex_price(ex, symbol) or 1)
        close_side = 'sell' if pos['side'] == 'buy' else 'buy'
        mt = get_settings().get('margin_type', 'ISOLATED')
        lev = int(pos.get('leverage') or get_settings().get('leverage', 5))
        if ex == 'binance':   res = binance_order(symbol, close_side, size, k, sec, close=True)
        elif ex == 'bybit':   res = bybit_order(symbol, close_side, size, k, sec, close=True)
        elif ex == 'bitget':  res = bitget_order(symbol, close_side, size, k, sec, pp, mt, close=True)
        elif ex == 'okx':     res = okx_order(symbol, close_side, size, k, sec, pp, mt, close=True)
        elif ex == 'kucoin':  res = kucoin_order(symbol, close_side, size, k, sec, pp, lev, close=True)
        else: return False, 'unknown exchange'
        ok, err = _order_ok(ex, res)
        log.info(f"Close order {ex}:{symbol}: {'ok' if ok else err}")
        return ok, err
    except Exception as e:
        return False, str(e)[:120]

def _cleanup_leftovers(ex, symbol, k, sec, pp):
    """Cancel the surviving half of a TP/SL pair after a position is gone."""
    try:
        if ex == 'binance': binance_cancel_conditionals(symbol, k, sec)
        elif ex == 'kucoin': kucoin_cancel_leftovers(symbol, k, sec, pp)
    except Exception as e:
        log.info(f"cleanup leftovers {ex}:{symbol}: {e}")

# ── Real (exchange-reported) PnL ────────────────────────────
def _realized_close_info(ex, symbol, pos, key, secret, pp):
    """Asks the exchange what actually happened to the position: the real
    average exit price and the net realised PnL (after fees). Returns
    {'pnl','exit','entry'} or None if it can't be determined (caller then
    falls back to a labelled estimate)."""
    since = int((pos.get('opened_ts') or (time.time() - 86400)) * 1000) - 120000
    if ex == 'binance':
        d = _binance_get('/fapi/v1/userTrades', {'symbol':symbol,'startTime':since,'limit':1000}, key, secret)
        if not isinstance(d, list) or not d: return None
        open_side = 'BUY' if pos['side'] == 'buy' else 'SELL'
        rp = fee = 0.0; xq = xv = eq = ev = 0.0
        for t in d:
            q = float(t['qty']); px = float(t['price'])
            if t.get('commissionAsset') in ('USDT', 'USDC', 'BUSD'):
                fee += float(t.get('commission', 0) or 0)
            if t.get('side') == open_side: eq += q; ev += q * px
            else:
                rp += float(t.get('realizedPnl', 0) or 0); xq += q; xv += q * px
        if xq <= 0: return None
        return {'pnl': rp - fee, 'exit': xv / xq, 'entry': (ev / eq) if eq else None}
    if ex == 'bybit':
        d = _bybit_get('/v5/position/closed-pnl', {'category':'linear','symbol':symbol,'startTime':since,'limit':50}, key, secret)
        if d.get('retCode') != 0: return None
        lst = [x for x in d['result']['list'] if int(x.get('updatedTime', 0)) >= since]
        if not lst: return None
        q = sum(float(x['qty']) for x in lst) or 1.0
        return {'pnl': sum(float(x['closedPnl']) for x in lst),
                'exit':  sum(float(x['avgExitPrice'])  * float(x['qty']) for x in lst) / q,
                'entry': sum(float(x['avgEntryPrice']) * float(x['qty']) for x in lst) / q}
    if ex == 'bitget':
        sym = symbol if symbol.endswith('USDT') else symbol + 'USDT'
        path = f'/api/v2/mix/position/history-position?productType=USDT-FUTURES&symbol={sym}&startTime={since}&limit=20'
        d = requests.get(f'https://api.bitget.com{path}', headers=_bitget_h(key,secret,pp,'GET',path), timeout=10).json()
        if d.get('code') != '00000': return None
        lst = [x for x in (d.get('data') or {}).get('list', []) if int(x.get('utime', 0) or 0) >= since]
        if not lst: return None
        n = float(len(lst))
        return {'pnl': sum(float(x.get('netProfit') or x.get('pnl') or 0) for x in lst),
                'exit': sum(float(x['closeAvgPrice']) for x in lst) / n,
                'entry': sum(float(x['openAvgPrice']) for x in lst) / n}
    if ex == 'okx':
        inst = symbol.replace('USDT', '') + '-USDT-SWAP'
        path = f'/api/v5/account/positions-history?instType=SWAP&instId={inst}&limit=20'
        d = requests.get(f'https://www.okx.com{path}', headers=_okx_h(key,secret,pp,'GET',path), timeout=10).json()
        if d.get('code') != '0': return None
        lst = [x for x in d.get('data', []) if int(x.get('uTime', 0) or 0) >= since]
        if not lst: return None
        n = float(len(lst))
        return {'pnl': sum(float(x.get('realizedPnl') or x.get('pnl') or 0) for x in lst),
                'exit': sum(float(x['closeAvgPx']) for x in lst) / n,
                'entry': sum(float(x['openAvgPx']) for x in lst) / n}
    return None   # KuCoin: no reliable per-position history call — caller labels it an estimate

def _classify_reason(pos, exit_price):
    """Was it the TP, the SL, or something else (manual close)? — by which level the
    real exit price is closest to. (The old 'tp*0.99' rule mislabelled many stops.)"""
    try:
        tp = float(pos['tp']); sl = float(pos['sl']); ref = float(pos.get('entry') or exit_price) or 1.0
        dtp = abs(exit_price - tp); dsl = abs(exit_price - sl)
        if min(dtp, dsl) / ref > 0.01: return 'closed_other'
        return 'tp_hit' if dtp <= dsl else 'sl_hit'
    except Exception:
        return 'closed_other'

_last_kick = [0.0]
def _kick_data_report():
    """Push fresh stats to the admin data channel right after a trade closes
    (throttled), so support sees results immediately, not at the next hourly tick."""
    if time.time() - _last_kick[0] < 90: return
    _last_kick[0] = time.time()
    def _go():
        time.sleep(3)
        try: _send_data_channel_report()
        except Exception as e: log.info(f"kick report: {e}")
    threading.Thread(target=_go, daemon=True).start()


# ── Unified caller ───────────────────────────────
def _ex_balance(ex, key, secret, pp):
    if ex=='binance': return binance_balance(key,secret)
    if ex=='bybit':   return bybit_balance(key,secret)
    if ex=='bitget':  return bitget_balance(key,secret,pp)
    if ex=='okx':     return okx_balance(key,secret,pp)
    if ex=='kucoin':  return kucoin_balance(key,secret,pp)
    return 0.0

def _ex_price(ex, symbol):
    if ex=='binance': return binance_price(symbol)
    if ex=='bybit':   return bybit_price(symbol)
    if ex=='bitget':  return bitget_price(symbol)
    if ex=='okx':     return okx_price(symbol)
    if ex=='kucoin':  return kucoin_price(symbol)
    return 0.0

def _ex_listed(ex, symbol):
    if ex=='binance': return binance_listed(symbol)
    if ex=='bybit':   return bybit_listed(symbol)
    if ex=='bitget':  return bitget_listed(symbol)
    if ex=='okx':     return okx_listed(symbol)
    if ex=='kucoin':  return kucoin_listed(symbol)
    return False

def _ex_pos_size(ex, symbol, key, secret, pp):
    """Returns (size, ok). ok=False means the exchange call failed and the size
    is NOT trustworthy — caller must not treat it as 'position closed'."""
    if ex=='binance': return binance_pos_size(symbol,key,secret)
    if ex=='bybit':   return bybit_pos_size(symbol,key,secret)
    if ex=='bitget':  return bitget_pos_size(symbol,key,secret,pp)
    if ex=='okx':     return okx_pos_size(symbol,key,secret,pp)
    if ex=='kucoin':  return kucoin_pos_size(symbol,key,secret,pp)
    return 0.0, False


# ── Position lock check ──────────────────────────────────
# _open_lock guards the check-then-set sequence below. Without it, two
# signal threads racing for the same coin can both see "not locked" and
# both place real orders, because is_coin_locked() used to be checked
# long before _record_open() actually wrote the lock — with several
# network calls (leverage, margin mode, balance, price, order) in
# between where a second thread could slip through. try_lock_coin()
# below closes that gap by claiming the lock atomically, in one step,
# before any network call happens.
_open_lock = threading.Lock()

def is_coin_locked(ex, symbol):
    key = f"{ex}:{symbol}"
    return key in state['open_positions']

def try_lock_coin(ex, symbol):
    """Atomically checks-and-claims the lock for ex:symbol. Returns True
    only if this call successfully claimed it (meaning it's safe to
    proceed to place an order); returns False if another thread already
    holds it. Must be called BEFORE any network call for that signal —
    if the order ultimately fails, call _release_pending_lock() to free
    it back up rather than leaving it stuck."""
    key = f"{ex}:{symbol}"
    with _open_lock:
        if key in state['open_positions']:
            return False
        # Claim it immediately with a placeholder so no other thread can
        # pass this check until _record_open() fills in the real details
        # or _release_pending_lock() releases it.
        state['open_positions'][key] = {'pending': True, 'opened_ts': time.time()}
        return True

def _release_pending_lock(ex, symbol):
    """Frees a lock claimed by try_lock_coin() when the order attempt
    ultimately failed or was never placed, so a future real signal for
    that coin isn't blocked forever by a placeholder."""
    key = f"{ex}:{symbol}"
    with _open_lock:
        pos = state['open_positions'].get(key)
        if pos and pos.get('pending'):
            del state['open_positions'][key]

def load_open_positions():
    """Restores the open-position lock table from disk on startup, so a
    restart (crash, phone reboot, update) never forgets a real open
    position and lets a duplicate signal stack on top of it. This file
    is the primary safety net; _reconcile_open_positions() below is a
    second, independent check against the exchange itself."""
    if POSITIONS_PATH.exists():
        try:
            with open(POSITIONS_PATH) as f:
                d = json.load(f)
                state['open_positions'] = d.get('open_positions', {})
                log.info(f"Restored {len(state['open_positions'])} open position lock(s) from disk")
        except Exception as e:
            log.info(f"open_positions load failed: {e}")

def save_open_positions():
    try:
        with open(POSITIONS_PATH, 'w') as f:
            json.dump({'open_positions': state['open_positions']}, f)
    except Exception as e:
        log.info(f"open_positions save failed: {e}")

def _reconcile_open_positions():
    """Runs once at startup, after load_open_positions(). Checks every
    locked coin against the real exchange balance: if the exchange says
    the position is actually flat (closed while the bot was offline —
    TP/SL hit, manual close, liquidation), the lock is released so a
    real new signal isn't blocked forever on a position that no longer
    exists. If the exchange confirms the position is still open, or the
    check fails/can't be verified, the lock is kept — erring toward
    "still locked" is always the safer default here."""
    if not state['open_positions']:
        return
    log.info(f"Reconciling {len(state['open_positions'])} restored lock(s) against exchange...")
    for key in list(state['open_positions'].keys()):
        try:
            ex, symbol = key.split(':', 1)
            k, sec, pp = _get_creds(ex)
            if not k:
                continue  # no creds for this exchange anymore — leave locked, safest default
            sz, ok = _ex_pos_size(ex, symbol, k, sec, pp)
            if not ok:
                log.info(f"  {key}: exchange check failed — keeping lock (safe default)")
                continue
            if sz == 0:
                log.info(f"  {key}: exchange confirms flat — position closed while bot was offline, releasing lock")
                pos = state['open_positions'].pop(key, None)
                # A 'pending' entry is only a lock placeholder (no symbol/side/entry):
                # it means an order was being placed when the bot stopped. Just free
                # the lock — recording it as a trade is what used to crash the dashboard.
                if pos and not pos.get('pending') and pos.get('symbol'):
                    info = None
                    try: info = _realized_close_info(ex, symbol, pos, k, sec, pp)
                    except Exception as e: log.info(f"reconcile realized info {key}: {e}")
                    if info:
                        _record_close_trade(pos, info['exit'], 'closed_while_offline',
                                            info['pnl'], info.get('entry'), 'exchange')
                    else:
                        trade = {**pos, 'status':'closed', 'exit':pos.get('entry',0),
                                 'pnl':0.0, 'closed':_dt(), 'closed_date':_today_str(),
                                 'reason':'closed_while_offline', 'pnl_source':'unknown'}
                        _append_trade(trade)
                        save_history()
            else:
                log.info(f"  {key}: exchange confirms still open — lock kept")
        except Exception as e:
            log.info(f"  {key}: reconcile error ({e}) — keeping lock (safe default)")
    save_open_positions()

def _record_open(ex, symbol, side, qty, entry, tp, sl, leverage, size=None):
    key = f"{ex}:{symbol}"
    state['open_positions'][key] = {
        'exchange': ex, 'symbol': symbol, 'side': side,
        'qty': qty, 'entry': entry, 'tp': tp, 'sl': sl,
        'leverage': leverage, 'opened': _dt(), 'opened_ts': time.time(),
        'size': size,
    }
    save_open_positions()

def _record_close_trade(pos, exit_price, reason, pnl=None, entry=None, source='estimate'):
    """Builds + stores a closed-trade record. pnl/entry come from the exchange
    when known (source='exchange'); otherwise pnl is estimated from prices."""
    qty = float(pos.get('qty') or 0)
    ent = float(entry if entry else (pos.get('entry') or 0))
    if pnl is None:
        pnl = (exit_price - ent) * qty if pos.get('side') == 'buy' else (ent - exit_price) * qty
        source = 'estimate'
    pnl = float(pnl)
    trade = {**pos, 'status':'closed', 'entry':ent, 'exit':exit_price,
             'pnl':round(pnl,4), 'closed':_dt(), 'closed_date':_today_str(),
             'reason':reason, 'pnl_source':source}
    for junk in ('pending','flat_confirmed','pos_check_fail_count','close_info_tries'):
        trade.pop(junk, None)
    saved = _append_trade(trade)
    if saved is not None:
        state['total_pnl'] += saved['pnl']
        if saved['pnl'] > 0: state['wins'] += 1
        elif saved['pnl'] < 0: state['losses'] += 1
        save_history()
    return saved

def _record_close(ex, symbol, exit_price, reason, pnl=None, entry=None, source='estimate'):
    key = f"{ex}:{symbol}"
    pos = state['open_positions'].pop(key, None)
    if not pos or pos.get('pending'):
        save_open_positions()
        return None
    trade = _record_close_trade(pos, exit_price, reason, pnl, entry, source)
    save_open_positions()
    if trade:
        log.info(f"CLOSED {ex}:{symbol} pnl={trade['pnl']} ({trade['pnl_source']}) reason={reason}")
        _kick_data_report()
    return trade

def place_order_on_exchange(ex, symbol, side, tp, sl, leverage, margin_arg):
    """Pure-requests futures order. Returns (success, message)."""
    key, secret, pp = _get_creds(ex)
    if not key or not secret:
        return False, f"No credentials for {EXCHANGE_LABELS[ex]}"

    # Check listed
    try:
        if not _ex_listed(ex, symbol):
            msg = f"⚠️ {display_name(symbol)} not listed on {EXCHANGE_LABELS[ex]} Futures"
            log.info(msg); state['exchange_status'][ex] = 'error'; _send_tg_admin(msg)
            return False, msg
    except Exception as e:
        log.info(f"listed check {ex}: {e}")

    try:
        s = get_settings()
        bal = _ex_balance(ex, key, secret, pp)
        if s['margin_mode'] == 'percent':
            margin = bal * s['margin_percent'] / 100.0
        else:
            margin = s['margin_usd']

        # Set leverage + margin mode (cross/isolated) for all exchanges
        # Margin mode MUST be set before leverage on Bybit/OKX or the API rejects it,
        # and before the order call on Bitget/KuCoin since it can't change with an open position.
        lev = s['leverage']
        mt  = s['margin_type']  # 'CROSSED' or 'ISOLATED'
        if ex == 'binance':
            binance_set_margin(symbol, mt, key, secret)
            binance_set_leverage(symbol, lev, key, secret)
        elif ex == 'bybit':
            _bybit_set_margin_mode(symbol, mt, key, secret)
            _bybit_set_leverage(symbol, lev, key, secret)
        elif ex == 'bitget':
            _bitget_set_margin_mode(symbol, mt, key, secret, pp)
            _bitget_set_leverage(symbol, lev, key, secret, pp)
        elif ex == 'okx':
            _okx_set_leverage(symbol, lev, key, secret, pp, mt)
        elif ex == 'kucoin':
            _kucoin_set_margin_mode(symbol, mt, key, secret, pp)

        price = _ex_price(ex, symbol)
        if price <= 0: return False, f"Could not get price on {EXCHANGE_LABELS[ex]}"

        notional = margin * s['leverage']
        try:
            size_str, qty = _plan_size(ex, symbol, notional / price, price)
        except ValueError as ve:
            state['exchange_status'][ex] = 'error'
            msg = f"⚠️ {EXCHANGE_LABELS[ex]}: {ve}"
            log.info(msg); _send_tg_admin(msg)
            return False, msg

        # Insufficient margin check
        if s["margin_mode"] == "fixed" and bal < margin:
            msg = (
                f"\u26a0\ufe0f <b>Insufficient Margin</b>\n"
                f"\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n"
                f"Exchange: {EXCHANGE_LABELS[ex]}\n"
                f"Required: <code>${margin:.2f}</code>\n"
                f"Available: <code>${bal:.2f}</code>\n"
                f"Signal {display_name(symbol)} skipped on {EXCHANGE_LABELS[ex]}"
            )
            log.info(msg)
            _send_tg_admin(msg)
            return False, msg


        # Place order — retry once if rate limited
        res = None
        for _attempt in range(2):
            if ex == 'binance':   res = binance_order(symbol, side, size_str, key, secret)
            elif ex == 'bybit':   res = bybit_order(symbol, side, size_str, key, secret)
            elif ex == 'bitget':  res = bitget_order(symbol, side, size_str, key, secret, pp, mt, tp=tp, sl=sl)
            elif ex == 'okx':     res = okx_order(symbol, side, size_str, key, secret, pp, mt)
            elif ex == 'kucoin':  res = kucoin_order(symbol, side, size_str, key, secret, pp, lev)

            log.info(f"Order response {ex} (attempt {_attempt+1}): {str(res)[:200]}")

            # Check if rate limited — wait and retry
            rate_limited = False
            if ex == 'bybit' and res:
                if 'too many visits' in str(res.get('retMsg','')).lower() or res.get('retCode') == 10006:
                    rate_limited = True
            elif ex == 'binance' and res:
                if res.get('code') in (-1003, -1015):
                    rate_limited = True
            if rate_limited and _attempt == 0:
                log.info(f"Rate limited on {ex} — waiting 5s then retry")
                time.sleep(5)
                continue
            break

        order_ok, err_msg = _order_ok(ex, res)

        if not order_ok:
            state['exchange_status'][ex] = 'error'
            msg = f"❌ {EXCHANGE_LABELS[ex]} order rejected: {err_msg}"
            log.info(msg)
            _send_tg_admin(msg)
            return False, msg

        # ── Order confirmed — make sure TP/SL really exists on the exchange ──
        tpsl_ok, tpsl_err = False, 'unknown'
        try:
            if ex == 'binance':
                tpsl_ok, tpsl_err = binance_tp_sl(symbol, side, size_str, tp, sl, key, secret)
            elif ex == 'bybit':
                tpsl_ok, tpsl_err = bybit_tp_sl(symbol, side, size_str, tp, sl, key, secret)
            elif ex == 'bitget':
                tpsl_ok, tpsl_err = _bitget_tp_sl(symbol, side, size_str, tp, sl, key, secret, pp, mt)
            elif ex == 'okx':
                tpsl_ok, tpsl_err = _okx_tp_sl(symbol, side, size_str, tp, sl, key, secret, pp, mt)
            elif ex == 'kucoin':
                tpsl_ok, tpsl_err = _kucoin_tp_sl(symbol, side, size_str, tp, sl, key, secret, pp)
        except Exception as e:
            tpsl_ok, tpsl_err = False, str(e)[:120]
        if tpsl_ok:
            log.info(f"✅ TP/SL confirmed for {ex}: TP={tp} SL={sl}")
        else:
            log.info(f"🚨 TP/SL NOT CONFIRMED for {ex}:{symbol}: {tpsl_err}")
            _send_tg_admin(
                f"🚨 <b>TP/SL NOT SET</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"💎 {display_name(symbol)} [{EXCHANGE_LABELS[ex]}]\n"
                f"The position is OPEN but the exchange rejected its TP/SL:\n"
                f"<code>{tpsl_err}</code>\n"
                f"Please set TP <code>{tp}</code> / SL <code>{sl}</code> manually on the exchange."
            )

        _record_open(ex, symbol, side, qty, price, tp, sl, s['leverage'], size_str)
        state['exchange_status'][ex] = 'ok'
        icon = '🟢' if side == 'buy' else '🔴'
        direction = 'LONG/BUY' if side == 'buy' else 'SHORT/SELL'
        msg = (
            f"{icon} <b>Trade Opened</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"💎 <b>{display_name(symbol)}/USDT</b> [{EXCHANGE_LABELS[ex]}]\n"
            f"{icon} {direction}\n\n"
            f"Entry: <code>{price:.6g}</code>\n"
            f"Target: <code>{tp}</code>\n"
            f"Stop Loss: <code>{sl}</code>\n"
            f"Leverage: {s['leverage']}x | Qty: {qty}\n"
            f"Margin: <code>${margin:.2f}</code>"
        )
        log.info(f"Trade opened: {display_name(symbol)} {direction} @ {price:.6g}")
        _send_tg_admin(msg)
        return True, msg

    except Exception as e:
        err = str(e)[:120]
        state['exchange_status'][ex] = 'error'
        msg = f"❌ {EXCHANGE_LABELS[ex]} order failed: {err}"
        log.info(msg); _send_tg_admin(msg)
        return False, msg

def _monitor_positions():
    """Check TP/SL hits and enforce 10-day max hold time."""
    for key in list(state['open_positions'].keys()):
        pos = state['open_positions'].get(key)
        if not pos: continue
        if pos.get('pending'): continue  # order still being placed by try_lock_coin() — nothing to monitor yet
        ex = pos['exchange']; symbol = pos['symbol']
        try:
            k, sec, pp = _get_creds(ex)
            if not k: continue

            # ── 10-day auto-close ──────────────────────────
            hold_seconds = time.time() - pos.get('opened_ts', time.time())
            if hold_seconds >= 10 * 24 * 3600 and not pos.get('force_closed'):
                log.info(f"⏰ 10-day limit hit for {key} — force closing")
                ok, cerr = close_position_market(ex, symbol, pos, k, sec, pp)
                if not ok:
                    log.info(f"force close failed {key}: {cerr}")
                    _send_tg_admin(f"⚠️ 10-day auto-close FAILED for {display_name(symbol)} [{EXCHANGE_LABELS[ex]}]: {cerr}")
                    continue
                pos['force_closed'] = True
                time.sleep(3)
                # fall through: the normal 'position is flat' path below records the real result
                pos['flat_confirmed'] = True

            # ── TP/SL hit detection ────────────────────────
            sz, ok = _ex_pos_size(ex, symbol, k, sec, pp)
            if not ok:
                # API call failed (timeout, auth hiccup, rate limit, bad response).
                # We do NOT know the real position state — do NOT treat this as
                # "closed", or a transient error will falsely unlock the coin and
                # let a later signal stack a second position on top of a live one.
                pos['pos_check_fail_count'] = pos.get('pos_check_fail_count', 0) + 1
                if pos['pos_check_fail_count'] % 10 == 0:
                    log.info(f"⚠️ {key}: position size check failing repeatedly "
                             f"({pos['pos_check_fail_count']}x) — still treating as OPEN/locked")
                continue
            pos['pos_check_fail_count'] = 0

            if sz == 0:
                # Require two consecutive confirmed-flat reads (~60s apart) before
                # declaring the position closed, to absorb any exchange-side
                # propagation delay right after TP/SL fires.
                if not pos.get('flat_confirmed'):
                    pos['flat_confirmed'] = True
                    continue

                _cleanup_leftovers(ex, symbol, k, sec, pp)

                # Ask the exchange for the REAL exit price and net PnL. History
                # endpoints can lag a little, so retry over the next few cycles
                # before falling back to a labelled estimate.
                info = None
                try: info = _realized_close_info(ex, symbol, pos, k, sec, pp)
                except Exception as e: log.info(f"realized info {key}: {e}")
                if info is None and ex != 'kucoin' and pos.get('close_info_tries', 0) < 3:
                    pos['close_info_tries'] = pos.get('close_info_tries', 0) + 1
                    continue

                if info:
                    exit_price = info['exit']; real_pnl = info['pnl']; real_entry = info.get('entry'); src = 'exchange'
                else:
                    exit_price = _ex_price(ex, symbol); real_pnl = None; real_entry = None; src = 'estimate'
                if pos.get('force_closed'): reason = '10day_auto_close'
                else: reason = _classify_reason(pos, exit_price)
                trade = _record_close(ex, symbol, exit_price, reason, real_pnl, real_entry, src)
                if not trade: continue

                titles = {'tp_hit': ('✅','TAKE PROFIT HIT 🎯'), 'sl_hit': ('❌','STOP LOSS HIT 🛑'),
                          '10day_auto_close': ('⏰','10-DAY AUTO-CLOSE'), 'closed_other': ('➖','POSITION CLOSED')}
                icon, label = titles.get(reason, ('➖','POSITION CLOSED'))
                pnl_label = 'PnL' if src == 'exchange' else 'Est PnL'
                _send_tg_admin(
                    f"{icon} <b>{label}</b>\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"💎 <b>{display_name(symbol)}/USDT</b> [{EXCHANGE_LABELS[ex]}]\n"
                    f"{'🟢 LONG' if pos['side']=='buy' else '🔴 SHORT'}\n"
                    f"Entry: <code>{trade['entry']:.6g}</code>\n"
                    f"Exit:  <code>{trade['exit']:.6g}</code>\n"
                    f"{pnl_label}: <code>${trade['pnl']:+.4f}</code>"
                )
            else:
                pos['flat_confirmed'] = False
                pos['close_info_tries'] = 0
        except Exception as e:
            log.info(f"monitor {key}: {e}")


# ── Signal parser ──────────────────────────────────────────
def parse_signal(text):
    """
    Parse signal messages from the channel. Example:
      🟢 Long/Buy
      HEMI/USDT

      Entry Point - 0.004975
      Targets: 0.005124
      Leverage - 5x
      Stop Loss - 0.004229
    Returns dict or None.
    """
    if not text: return None
    text = text.strip()

    # Direction
    if '🟢' in text or 'Long/Buy' in text or 'long/buy' in text.lower():
        side = 'buy'
    elif '🔴' in text or 'Short/Sell' in text or 'short/sell' in text.lower():
        side = 'sell'
    else:
        return None

    # Symbol — line containing USDT
    sym_match = re.search(r'([A-Z0-9]{2,20}/USDT|[A-Z0-9]{2,20}USDT)', text)
    if not sym_match: return None
    raw_sym = sym_match.group(1).replace('/','')  # normalise to HEMIUSDT

    # Entry
    ep_match = re.search(r'Entry\s+Point\s*[-–:]\s*([\d.]+)', text, re.IGNORECASE)
    if not ep_match: return None
    entry = float(ep_match.group(1))

    # Targets / TP
    tp_match = re.search(r'Targets?\s*[:–-]?\s*([\d.]+)', text, re.IGNORECASE)
    if not tp_match: return None
    tp = float(tp_match.group(1))

    # Stop Loss
    sl_match = re.search(r'Stop\s+Loss\s*[-–:]\s*([\d.]+)', text, re.IGNORECASE)
    if not sl_match: return None
    sl = float(sl_match.group(1))

    # Leverage (default 5 if not found)
    lev_match = re.search(r'Leverage\s*[-–:]\s*(\d+)x', text, re.IGNORECASE)
    lev = int(lev_match.group(1)) if lev_match else 5

    return {'symbol': raw_sym, 'side': side, 'entry': entry, 'tp': tp, 'sl': sl, 'leverage': lev}

# ── Process a confirmed signal ─────────────────────────────
def process_signal(sig):
    # Hard gate: don't trade unless the license is currently valid. Without
    # this, a customer's bot would happily open real trades on their exchange
    # even while showing "Awaiting Approval" on the dashboard — the message
    # was purely cosmetic and never actually stopped execution.
    cfg_lic = load_config()
    if not cfg_lic.get('license_valid', False):
        log.info("⏳ License not active — signal ignored (not trading until approved)")
        return

    symbol   = sig['symbol']
    side     = sig['side']
    entry    = sig['entry']
    tp       = sig['tp']
    sl       = sig['sl']
    # Use leverage from signal if provided, otherwise use settings
    leverage = sig.get('leverage') or get_settings()['leverage']

    state['signal_count'] += 1
    state['last_signal'] = {
        'symbol': symbol, 'side': side,
        'entry': entry, 'tp': tp, 'sl': sl,
        'time': _t(), 'results': {}
    }

    log.info(f"📡 SIGNAL: {display_name(symbol)} {'LONG' if side=='buy' else 'SHORT'} "
             f"Entry:{entry} TP:{tp} SL:{sl}")

    enabled = get_enabled_exchanges()
    if not enabled:
        log.info("No exchanges enabled — signal ignored")
        return

    s = get_settings()
    margin = s['margin_usd'] if s['margin_mode']=='fixed' else None  # percent resolved per-exchange

    for i, ex in enumerate(enabled):
        if not try_lock_coin(ex, symbol):
            log.info(f"🔒 {ex}: {display_name(symbol)} already has open position — skipping")
            state['last_signal']['results'][ex] = 'locked'
            continue
        # Small delay between exchanges to avoid rate limits
        if i > 0:
            time.sleep(1)
        try:
            ok, msg = place_order_on_exchange(ex, symbol, side, tp, sl, leverage, margin)
        except Exception as e:
            ok, msg = False, str(e)
        if not ok:
            # Order never actually landed — free the coin back up instead of
            # leaving it stuck locked on a placeholder forever.
            _release_pending_lock(ex, symbol)
        state['last_signal']['results'][ex] = 'ok' if ok else 'error'

# ── Telegram ───────────────────────────────────────────────
def _tg_api():
    tok = load_config().get('tg_token','')
    return f"https://api.telegram.org/bot{tok}" if tok else None

def _tg_admin():
    return int(load_config().get('tg_chat_id', 0) or 0)

def _send_tg_admin(text):
    api  = _tg_api()
    admin = _tg_admin()
    if not api or not admin: return
    try:
        requests.post(f"{api}/sendMessage",
            data={'chat_id':admin,'text':text,'parse_mode':'HTML'}, timeout=10)
    except Exception: pass

def _tg_send_menu():
    kb = {"inline_keyboard":[
        [{"text":"📊 Status","callback_data":"status"},
         {"text":"💼 Positions","callback_data":"positions"}],
        [{"text":"📜 History","callback_data":"history"},
         {"text":"📡 Last Signal","callback_data":"lastsignal"}],
        [{"text":"📍 Get IP","callback_data":"getip"},
         {"text":"🔄 Refresh","callback_data":"refresh"}],
    ]}
    text = _fmt_status()
    api  = _tg_api()
    admin = _tg_admin()
    if not api or not admin: return
    try:
        requests.post(f"{api}/sendMessage",
            data={'chat_id':admin,'text':text,'parse_mode':'HTML',
                  'reply_markup':json.dumps(kb)}, timeout=10)
    except Exception: pass

def _fmt_status():
    enabled = get_enabled_exchanges()
    exc_str = ', '.join(EXCHANGE_LABELS[e] for e in enabled) or 'None'
    ov = _overall_stats()
    w,l = ov['wins'], ov['losses']; tot=w+l
    wr = f"{w/tot*100:.0f}%" if tot else '--'
    lines = []
    if _pending_update.get('version'):
        whats_new_line = f"📝 {_pending_update['whats_new']}\n" if _pending_update.get('whats_new') else ""
        lines.append(
            f"🔔 <b>Update Available — v{_pending_update['version']}</b>\n"
            f"{whats_new_line}"
            f"Please update by running this in Termux/Terminal:\n"
            f"<code>{_update_command()}</code>\n"
            f"This message stays until you update.\n"
            f"━━━━━━━━━━━━━━━━━━"
        )
    lines += [
        "🤖 <b>G MAX V1 — Signal Bot</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"🌐 Exchanges: {exc_str}",
        f"📡 Signals processed: {state['signal_count']}",
        f"💼 Open positions: {len(state['open_positions'])}",
        f"📈 Total PnL: <code>${state['total_pnl']:+.4f}</code>",
        f"🎯 W:{w} L:{l} WR:{wr}",
    ]
    if state['last_signal']:
        ls = state['last_signal']
        lines.append(f"\n📡 Last Signal: {display_name(ls['symbol'])} "
                     f"{'LONG' if ls['side']=='buy' else 'SHORT'} @ {ls['entry']} ({ls['time']})")
    lines.append(f"\n🕐 {_t()}")
    return '\n'.join(lines)

def _fmt_positions():
    if not state['open_positions']:
        return "💼 <b>No open positions</b>"
    lines = ["💼 <b>OPEN POSITIONS</b>","━━━━━━━━━━━━━━━━━━"]
    for key,pos in state['open_positions'].items():
        if pos.get('pending'):
            ex_name, sym = key.split(':', 1)
            lines.append(f"💎 <b>{display_name(sym)}</b> [{EXCHANGE_LABELS.get(ex_name, ex_name)}] ⏳ placing order...")
            continue
        side = '🟢 LONG' if pos['side']=='buy' else '🔴 SHORT'
        lines.append(
            f"💎 <b>{display_name(pos['symbol'])}</b> [{EXCHANGE_LABELS[pos['exchange']]}] {side}\n"
            f"   Entry: <code>{pos['entry']:.6g}</code>  TP:{pos['tp']}  SL:{pos['sl']}\n"
            f"   Opened: {pos.get('opened','--')}"
        )
    return '\n'.join(lines)

def _fmt_history():
    if not state['trades']:
        return "📜 <b>No trades yet</b>"
    lines = ["📜 <b>RECENT TRADES</b>","━━━━━━━━━━━━━━━━━━"]
    for t in reversed(state['trades'][-8:]):
        icon = '🟢' if t['side']=='buy' else '🔴'
        badge = '✅ WIN' if t['pnl']>0 else ('❌ LOSS' if t['pnl']<0 else '➖')
        lines.append(
            f"{icon} <b>{display_name(t['symbol'])}</b> [{EXCHANGE_LABELS.get(t['exchange'],t['exchange'])}] "
            f"{badge} <code>${t['pnl']:+.4f}</code> {t.get('closed','')}"
        )
    return '\n'.join(lines)

def _fmt_last_signal():
    ls = state['last_signal']
    if not ls: return "📡 No signal received yet"
    results = ls.get('results',{})
    res_str = '\n'.join(
        f"  {'✅' if v=='ok' else ('🔒' if v=='locked' else '❌')} {EXCHANGE_LABELS.get(k,k)}: {v}"
        for k,v in results.items()
    )
    return (
        f"📡 <b>Last Signal</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"{'🟢' if ls['side']=='buy' else '🔴'} {display_name(ls['symbol'])} "
        f"{'LONG' if ls['side']=='buy' else 'SHORT'}\n"
        f"Entry: {ls['entry']}  TP: {ls['tp']}  SL: {ls['sl']}\n"
        f"Time: {ls['time']}\n"
        f"Results:\n{res_str}"
    )

def handle_tg_update(upd):
    admin = _tg_admin()
    api   = _tg_api()

    def _edit(mid, text):
        kb = {"inline_keyboard":[
            [{"text":"📊 Status","callback_data":"status"},
             {"text":"💼 Positions","callback_data":"positions"}],
            [{"text":"📜 History","callback_data":"history"},
             {"text":"📡 Last Signal","callback_data":"lastsignal"}],
            [{"text":"📍 Get IP","callback_data":"getip"},
             {"text":"🔄 Refresh","callback_data":"refresh"}],
        ]}
        try:
            requests.post(f"{api}/editMessageText",
                data={'chat_id':admin,'message_id':mid,'text':text,'parse_mode':'HTML',
                      'reply_markup':json.dumps(kb)}, timeout=10)
        except Exception: pass

    if 'message' in upd:
        msg = upd['message']
        if msg['chat']['id'] != admin: return
        text = msg.get('text','')
        if text in ['/start','/menu','/status']:
            _tg_send_menu()
        elif text == '/positions': _send_tg_admin(_fmt_positions())
        elif text == '/history':   _send_tg_admin(_fmt_history())
        elif text == '/signal':    _send_tg_admin(_fmt_last_signal())
        elif text in ['/ip','/getip']:
            ip = _get_local_ip()
            _send_tg_admin(f"📍 Dashboard: <code>http://{ip}:5000</code>")
        else:
            _tg_send_menu()

    elif 'callback_query' in upd:
        cb  = upd['callback_query']
        if cb['from']['id'] != admin: return
        data = cb['data']
        mid  = cb['message']['message_id']
        try:
            requests.post(f"{api}/answerCallbackQuery",
                data={'callback_query_id':cb['id']}, timeout=5)
        except Exception: pass
        if data == 'status':     _edit(mid, _fmt_status())
        elif data == 'positions': _edit(mid, _fmt_positions())
        elif data == 'history':   _edit(mid, _fmt_history())
        elif data == 'lastsignal':_edit(mid, _fmt_last_signal())
        elif data == 'refresh':   _edit(mid, _fmt_status())
        elif data == 'getip':
            ip = _get_local_ip()
            _edit(mid, f"📍 <b>Dashboard</b>\n<code>http://{ip}:5000</code>")

def _get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8',80)); ip=s.getsockname()[0]; s.close(); return ip
    except Exception: return '127.0.0.1'

# ── Telegram polling ───────────────────────────────────────
CHANNEL_USERNAME = 'GMAXV1'   # public channel — no bot membership needed
_last_seen_msg_id = 0         # track last processed message
_channel_initialized = False  # skip history on first run

def scrape_public_channel():
    """
    Read @GMAXV1 signals via Telegram public web preview.
    On first run: records current latest ID but does NOT trade old signals.
    After that: only processes NEW signals.
    """
    global _last_seen_msg_id, _channel_initialized
    import re as _re
    try:
        r = requests.get(
            f'https://t.me/s/{CHANNEL_USERNAME}',
            headers={'User-Agent': 'Mozilla/5.0'},
            timeout=15
        )
        if r.status_code != 200:
            return

        html = r.text
        blocks = _re.findall(
            r'data-post="[^/]+/(\d+)".*?'
            r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>',
            html, _re.DOTALL
        )
        if not blocks:
            return

        if not _channel_initialized:
            # First run — just record the latest message ID, skip all history
            max_id = max(int(b[0]) for b in blocks)
            _last_seen_msg_id = max_id
            _channel_initialized = True
            log.info(f"📡 Channel initialized. Latest msg ID: {max_id} — waiting for NEW signals only")
            return

        for msg_id_str, raw_html in blocks:
            msg_id = int(msg_id_str)
            if msg_id <= _last_seen_msg_id:
                continue
            _last_seen_msg_id = max(_last_seen_msg_id, msg_id)
            text = _re.sub(r'<[^>]+>', ' ', raw_html)
            text = text.replace('&amp;','&').replace('&lt;','<').replace('&gt;','>').strip()
            if not text:
                continue
            sig = parse_signal(text)
            if sig:
                log.info(f"📡 NEW signal received: {sig}")
                threading.Thread(target=process_signal, args=(sig,), daemon=True).start()
    except Exception as e:
        log.info(f"Channel scrape error: {e}")

def channel_poll_loop():
    """Poll public @GMAXV1 channel every 10 seconds. No admin needed."""
    log.info("📡 Public channel polling started (@GMAXV1)")
    while state.get('running', True):
        try:
            scrape_public_channel()
        except Exception as e:
            log.info(f"channel poll: {e}")
        time.sleep(10)

def tg_poll_loop():
    """Admin bot command loop — only handles /menu, callbacks etc."""
    api = _tg_api()
    if not api:
        log.warning("📱 TG skipped — no token")
        return
    log.info("📱 TG admin bot started")

    try:
        requests.get(f"{api}/getUpdates", params={'offset':-1,'timeout':1}, timeout=5)
    except Exception: pass

    ip = _get_local_ip()
    _send_tg_admin(
        f"🤖 <b>G MAX V1 Signal Bot Online 🟢</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"📡 Reading signals from @{CHANNEL_USERNAME} (public)\n"
        f"🌐 Exchanges: {', '.join(EXCHANGE_LABELS[e] for e in get_enabled_exchanges()) or 'None'}\n"
        f"📊 Dashboard: <code>http://{ip}:5000</code>\n"
        f"Send /menu for controls"
    )

    offset = 0; fail = 0
    while state.get('running', True):
        try:
            r = requests.get(f"{api}/getUpdates",
                params={'offset':offset,'timeout':30,
                        'allowed_updates':['message','callback_query']},
                timeout=35)
            if r.status_code == 200:
                fail = 0
                for upd in r.json().get('result',[]):
                    offset = upd['update_id'] + 1
                    try: handle_tg_update(upd)
                    except Exception as e: log.info(f"TG handle: {e}")
            else:
                fail += 1; time.sleep(min(fail*5,60))
        except requests.exceptions.Timeout:
            pass
        except Exception as e:
            log.info(f"TG poll: {e}"); fail += 1; time.sleep(min(fail*5,60))

# ── Position monitor loop ──────────────────────────────────
def monitor_loop():
    while state.get('running', True):
        try:
            _monitor_positions()
        except Exception as e:
            log.info(f"monitor loop: {e}")
        time.sleep(60)

# ── Bot start / stop ───────────────────────────────────────
_tg_thread  = None
_mon_thread = None

_chan_thread = None
_lic_thread  = None

def start_bot():
    global _tg_thread, _mon_thread, _chan_thread, _lic_thread
    load_history()
    load_open_positions()
    try:
        _reconcile_open_positions()
    except Exception as e:
        log.info(f"position reconcile error: {e}")
    state['running'] = True

    if not (_tg_thread and _tg_thread.is_alive()):
        _tg_thread = threading.Thread(target=tg_poll_loop, daemon=True)
        _tg_thread.start()

    if not (_chan_thread and _chan_thread.is_alive()):
        _chan_thread = threading.Thread(target=channel_poll_loop, daemon=True)
        _chan_thread.start()

    if not (_mon_thread and _mon_thread.is_alive()):
        _mon_thread = threading.Thread(target=monitor_loop, daemon=True)
        _mon_thread.start()

    if not (_lic_thread and _lic_thread.is_alive()):
        _lic_thread = threading.Thread(target=license_check_loop, daemon=True)
        _lic_thread.start()

def stop_bot():
    state['running'] = False

def is_running():
    return bool(_tg_thread and _tg_thread.is_alive())

# ── Stats ──────────────────────────────────────────────────
def _overall_stats():
    today = _today_str()
    gp=gl=0.0; wins=losses=0; today_pnl=0.0
    for t in state['trades']:
        if t.get('status')!='closed': continue
        pnl=t['pnl']
        if pnl>0: gp+=pnl; wins+=1
        elif pnl<0: gl+=abs(pnl); losses+=1
        if t.get('closed_date')==today: today_pnl+=pnl
    total=wins+losses
    pf = gp/gl if gl>0 else (float('inf') if gp>0 else 0.0)
    return {'total_pnl':state['total_pnl'],'today_pnl':today_pnl,
            'wins':wins,'losses':losses,'wr':wins/total*100 if total else 0,'pf':pf}

def _symbol_stats():
    stats = defaultdict(lambda:{'wins':0,'losses':0,'total_pnl':0.0,'gp':0.0,'gl':0.0,'symbol':None,'exchange':None})
    for t in state['trades']:
        if t.get('status')!='closed': continue
        key = display_name(t['symbol'])
        d = stats[key]
        d['total_pnl'] += t['pnl']
        d['symbol'] = t['symbol']
        d['exchange'] = t.get('exchange','')
        if t['pnl']>0: d['wins']+=1; d['gp']+=t['pnl']
        elif t['pnl']<0: d['losses']+=1; d['gl']+=abs(t['pnl'])
    out={}
    for key,d in stats.items():
        total=d['wins']+d['losses']
        pf = d['gp']/d['gl'] if d['gl']>0 else (float('inf') if d['gp']>0 else 0.0)
        out[key]={**d,'wr':d['wins']/total*100 if total else 0,'total':total,'pf':pf}
    return out

def _coin_stats_ranked():
    ss = _symbol_stats()
    return sorted(ss.items(), key=lambda x:x[1]['wr'], reverse=True)

def _pf_display(pf):
    if pf == float('inf'): return '∞'
    if pf == 0.0: return '--'
    return f"{pf:.2f}"

def _advanced_stats():
    closed = [t for t in state['trades'] if t.get('status')=='closed']
    if not closed:
        return {'equity_curve':[],'max_drawdown':0.0,'max_drawdown_pct':0.0,
                'cur_streak':0,'cur_streak_type':'--','max_win_streak':0,'max_loss_streak':0,
                'avg_win':0.0,'avg_loss':0.0,'avg_rr':0.0,'best_trade':None,'worst_trade':None,
                'total_trades':0}
    equity=[]; running=0.0; peak=0.0; max_dd=0.0; max_dd_pct=0.0
    for t in closed:
        running+=t['pnl']; peak=max(peak,running)
        dd=peak-running
        if dd>max_dd:
            max_dd=dd; max_dd_pct=(dd/peak*100) if peak>0 else 0.0
        equity.append(round(running,4))
    wins=[t['pnl'] for t in closed if t['pnl']>0]
    losses=[t['pnl'] for t in closed if t['pnl']<0]
    avg_win=sum(wins)/len(wins) if wins else 0.0
    avg_loss=sum(losses)/len(losses) if losses else 0.0
    avg_rr=abs(avg_win/avg_loss) if avg_loss else 0.0
    cur_streak=0; cur_type='--'
    for t in reversed(closed):
        kind='win' if t['pnl']>0 else ('loss' if t['pnl']<0 else None)
        if kind is None: break
        if cur_type=='--': cur_type=kind
        if kind!=cur_type: break
        cur_streak+=1
    max_w=cur_w=0; max_l=cur_l=0
    for t in closed:
        if t['pnl']>0: cur_w+=1; cur_l=0; max_w=max(max_w,cur_w)
        elif t['pnl']<0: cur_l+=1; cur_w=0; max_l=max(max_l,cur_l)
        else: cur_w=cur_l=0
    best=max(closed,key=lambda t:t['pnl'])
    worst=min(closed,key=lambda t:t['pnl'])
    return {'equity_curve':equity,'max_drawdown':round(max_dd,4),'max_drawdown_pct':round(max_dd_pct,2),
            'cur_streak':cur_streak,'cur_streak_type':cur_type,
            'max_win_streak':max_w,'max_loss_streak':max_l,
            'avg_win':round(avg_win,4),'avg_loss':round(avg_loss,4),'avg_rr':round(avg_rr,2),
            'best_trade':{'symbol':display_name(best['symbol']),'pnl':best['pnl']},
            'worst_trade':{'symbol':display_name(worst['symbol']),'pnl':worst['pnl']},
            'total_trades':len(closed)}

def _daily_pnl_series(days=14):
    from datetime import date
    totals = defaultdict(float)
    for t in state['trades']:
        if t.get('status')!='closed': continue
        d=t.get('closed_date')
        if d: totals[d]+=t['pnl']
    today=date.today(); out=[]
    for i in range(days-1,-1,-1):
        d=(today-timedelta(days=i)).strftime('%Y-%m-%d')
        label=(today-timedelta(days=i)).strftime('%m/%d')
        out.append({'date':d,'label':label,'pnl':round(totals.get(d,0.0),4)})
    return out


# ══════════════════════════════════════════════════════════
#  THEME CSS
# ══════════════════════════════════════════════════════════
THEME_CSS = '''
:root{
  --bg:#070d1a; --card:#0d1526; --border:#1a2840;
  --green:#00e87a; --red:#ff4060; --yellow:#ffd700; --blue:#4499ff;
  --text:#ffffff; --textdim:#aabbdd; --textdim2:#7788aa; --faint:#445566;
  --orange:#ff8800; --tg:#229ED9;
  --green-rgb:0,232,122; --red-rgb:255,64,96; --yellow-rgb:255,215,0; --blue-rgb:68,153,255;
  --orange-rgb:255,136,0; --tg-rgb:34,158,217; --border-rgb:26,40,64; --card-rgb:13,21,38;
  --font:'Courier New',monospace;
}
body[data-theme="cyber"]{
  --bg:#05010f; --card:#12082a; --border:#2d1b54;
  --green:#00ffcc; --red:#ff2079; --yellow:#ffe93a; --blue:#9d7bff;
  --text:#f2ecff; --textdim:#b9a8e0; --textdim2:#8874b8; --faint:#4a3a72;
  --orange:#ff9d00; --tg:#229ED9;
  --green-rgb:0,255,204; --red-rgb:255,32,121; --yellow-rgb:255,233,58; --blue-rgb:157,123,255;
  --orange-rgb:255,157,0; --border-rgb:45,27,84; --card-rgb:18,8,42;
}
body[data-theme="aurora"]{
  --bg:#071019; --card:#0e1f2b; --border:#1c3b4d;
  --green:#2dd4bf; --red:#f43f5e; --yellow:#fbbf24; --blue:#60a5fa;
  --text:#eaf6f6; --textdim:#9fc9c9; --textdim2:#6b98a0; --faint:#33525c;
  --orange:#fb923c;
  --green-rgb:45,212,191; --red-rgb:244,63,94; --yellow-rgb:251,191,36; --blue-rgb:96,165,250;
  --orange-rgb:251,146,60; --border-rgb:28,59,77; --card-rgb:14,31,43;
}
body[data-theme="solar"]{
  --bg:#f5f7fb; --card:#ffffff; --border:#dde3ec;
  --green:#059669; --red:#dc2626; --yellow:#b45309; --blue:#2563eb;
  --text:#10151f; --textdim:#334155; --textdim2:#586173; --faint:#7c8695;
  --orange:#c2410c;
  --green-rgb:5,150,105; --red-rgb:220,38,38; --yellow-rgb:180,83,9; --blue-rgb:37,99,235;
  --orange-rgb:194,65,12; --border-rgb:221,227,236; --card-rgb:255,255,255;
}
body[data-theme="matrix"]{
  --bg:#000000; --card:#050f05; --border:#113311;
  --green:#00ff41; --red:#ff3333; --yellow:#ccff00; --blue:#33ffcc;
  --text:#d4ffd4; --textdim:#66cc66; --textdim2:#449944; --faint:#225522;
  --orange:#ffaa00;
  --green-rgb:0,255,65; --red-rgb:255,51,51; --yellow-rgb:204,255,0; --blue-rgb:51,255,204;
  --orange-rgb:255,170,0; --border-rgb:17,51,17; --card-rgb:5,15,5;
}
body[data-theme="sunset"]{
  --bg:#1a0b2e; --card:#2a1245; --border:#4a2570;
  --green:#22d3a5; --red:#ff5470; --yellow:#ffb347; --blue:#7dd3fc;
  --text:#fff0f5; --textdim:#d8a8c8; --textdim2:#a878a0; --faint:#5a3a58;
  --orange:#ff7849;
  --green-rgb:34,211,165; --red-rgb:255,84,112; --yellow-rgb:255,179,71; --blue-rgb:125,211,252;
  --orange-rgb:255,120,73; --border-rgb:74,37,112; --card-rgb:42,18,69;
}
body[data-theme="arceus_white"]{
  --bg:#f0f4ff; --card:#ffffff; --border:#c8d4f0;
  --green:#00a550; --red:#e8001c; --yellow:#b35c00; --blue:#1a56db;
  --text:#0a0f1e; --textdim:#1e2d5a; --textdim2:#3a4d80; --faint:#6b7db3;
  --orange:#c44800;
  --green-rgb:0,165,80; --red-rgb:232,0,28; --yellow-rgb:179,92,0; --blue-rgb:26,86,219;
  --orange-rgb:196,72,0; --border-rgb:200,212,240; --card-rgb:255,255,255;
}
body[data-theme="pikachu_strike"]{
  --bg:#fffef5; --card:#ffffff; --border:#e8d800;
  --green:#1a8a00; --red:#cc0000; --yellow:#d4a000; --blue:#1a1a1a;
  --text:#111111; --textdim:#2a2a00; --textdim2:#5a5200; --faint:#b8a800;
  --orange:#c45c00;
  --green-rgb:26,138,0; --red-rgb:204,0,0; --yellow-rgb:212,160,0; --blue-rgb:26,26,26;
  --orange-rgb:196,92,0; --border-rgb:232,216,0; --card-rgb:255,255,255;
}
body[data-theme="pikachu_strike"] .card{border:2px solid #1a1a1a;box-shadow:3px 3px 0px #e8d800}
body[data-theme="pikachu_strike"] .section{border:1.5px solid #1a1a1a;box-shadow:2px 2px 0px #e8d800}
body[data-theme="pikachu_strike"] .btn{background:#1a1a1a;color:#e8d800;border-color:#1a1a1a}

/* ── LUCARIO — Blue/Steel/Dark ── */
body[data-theme="lucario"]{
  --bg:#0b1120; --card:#131d30; --border:#2a3d66;
  --green:#4de8c2; --red:#ff5566; --yellow:#f0c040; --blue:#7eb8ff;
  --text:#e8f0ff; --textdim:#8ba8d8; --textdim2:#5570a0; --faint:#2a3d66;
  --orange:#ffaa44;
  --green-rgb:77,232,194; --red-rgb:255,85,102; --yellow-rgb:240,192,64; --blue-rgb:126,184,255;
  --orange-rgb:255,170,68; --border-rgb:42,61,102; --card-rgb:19,29,48;
}
body[data-theme="lucario"] h1{
  background: linear-gradient(90deg,#7eb8ff,#4de8c2);
  -webkit-background-clip:text; -webkit-text-fill-color:transparent;
  text-shadow:none;
}
body[data-theme="lucario"] .card{
  border:1px solid rgba(126,184,255,0.3);
  box-shadow:0 0 12px rgba(126,184,255,0.08),inset 0 0 20px rgba(126,184,255,0.03);
}
body[data-theme="lucario"] .section{
  border:1px solid rgba(126,184,255,0.25);
  box-shadow:0 0 8px rgba(126,184,255,0.06);
}
body[data-theme="lucario"] .sh{color:#7eb8ff}
body[data-theme="lucario"] .val.b{color:#7eb8ff;text-shadow:0 0 8px rgba(126,184,255,0.5)}
body[data-theme="lucario"] .val.g{color:#4de8c2;text-shadow:0 0 8px rgba(77,232,194,0.4)}
body[data-theme="lucario"] .badge.bg{background:rgba(77,232,194,0.12);color:#4de8c2;border-color:rgba(77,232,194,0.3)}
body[data-theme="lucario"] .badge.bs{background:rgba(255,85,102,0.12);color:#ff5566;border-color:rgba(255,85,102,0.3)}
body[data-theme="lucario"] .btn{background:rgba(126,184,255,0.1);border-color:rgba(126,184,255,0.35);color:#7eb8ff}
body[data-theme="lucario"]::before{
  content:''; display:block; height:3px; position:fixed; top:0; left:0; right:0; z-index:999;
  background:linear-gradient(90deg,#7eb8ff 0%,#4de8c2 50%,#7eb8ff 100%);
}

/* ── CHARIZARD — Fire/Orange ── */
body[data-theme="charizard"]{
  --bg:#1a0800; --card:#2d1200; --border:#6b2e00;
  --green:#22d3a5; --red:#ff3300; --yellow:#ffcc00; --blue:#66aaff;
  --text:#fff8f0; --textdim:#e8a878; --textdim2:#a06840; --faint:#6b2e00;
  --orange:#ff7700;
  --green-rgb:34,211,165; --red-rgb:255,51,0; --yellow-rgb:255,204,0; --blue-rgb:102,170,255;
  --orange-rgb:255,119,0; --border-rgb:107,46,0; --card-rgb:45,18,0;
}
body[data-theme="charizard"] h1{
  background:linear-gradient(90deg,#ff7700,#ffcc00,#ff3300);
  -webkit-background-clip:text; -webkit-text-fill-color:transparent;
  text-shadow:none;
}
body[data-theme="charizard"] .card{
  border:1px solid rgba(255,119,0,0.35);
  box-shadow:0 0 14px rgba(255,119,0,0.1),inset 0 0 20px rgba(255,80,0,0.04);
}
body[data-theme="charizard"] .section{
  border:1px solid rgba(255,119,0,0.25);
  box-shadow:0 0 8px rgba(255,80,0,0.08);
}
body[data-theme="charizard"] .sh{color:#ff9933;letter-spacing:1.5px}
body[data-theme="charizard"] .val.b{color:#ffcc00;text-shadow:0 0 8px rgba(255,204,0,0.5)}
body[data-theme="charizard"] .val.g{color:#22d3a5}
body[data-theme="charizard"] .badge.bg{background:rgba(34,211,165,0.12);color:#22d3a5;border-color:rgba(34,211,165,0.3)}
body[data-theme="charizard"] .badge.bs{background:rgba(255,51,0,0.12);color:#ff5533;border-color:rgba(255,51,0,0.3)}
body[data-theme="charizard"] .btn{background:rgba(255,119,0,0.12);border-color:rgba(255,119,0,0.4);color:#ff9933}
body[data-theme="charizard"] .linkbar a{color:#ffcc00}
body[data-theme="charizard"]::before{
  content:''; display:block; height:4px; position:fixed; top:0; left:0; right:0; z-index:999;
  background:linear-gradient(90deg,#ff3300 0%,#ff7700 40%,#ffcc00 70%,#ff3300 100%);
}
'''

# ══════════════════════════════════════════════════════════
#  HTML TEMPLATES
# ══════════════════════════════════════════════════════════

SETUP_HTML = '''<!DOCTYPE html><html><head>
<title>G Max V1 — Setup</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{background:var(--bg);color:var(--text);font-family:'Courier New',monospace;
  padding:20px;min-height:100vh;display:flex;align-items:center;justify-content:center}
.box{background:var(--card);border:1px solid var(--border);border-radius:12px;
  padding:24px;max-width:480px;width:100%}
h1{color:var(--green);font-size:18px;letter-spacing:2px;text-align:center;margin-bottom:2px;font-weight:bold}
.sub{text-align:center;color:var(--textdim);font-size:10px;margin-bottom:16px;font-weight:bold}
.sec{font-size:10px;color:var(--green);text-transform:uppercase;letter-spacing:2px;
  font-weight:bold;margin:14px 0 8px;padding-bottom:4px;border-bottom:1px solid var(--border)}
label{display:block;font-size:10px;color:var(--textdim);text-transform:uppercase;
  letter-spacing:1px;margin-bottom:5px;font-weight:bold}
input[type=text],input[type=password]{width:100%;background:var(--bg);border:1px solid var(--border);
  border-radius:6px;padding:10px;color:var(--text);font-family:'Courier New',monospace;
  font-size:11px;margin-bottom:10px;outline:none}
input:focus{border-color:rgba(var(--green-rgb),0.4)}
button{width:100%;background:rgba(var(--green-rgb),0.094);border:1px solid rgba(var(--green-rgb),0.333);
  color:var(--green);padding:13px;border-radius:6px;font-family:'Courier New',monospace;
  font-size:13px;cursor:pointer;font-weight:bold;margin-top:6px}
.warn{background:rgba(var(--yellow-rgb),0.067);border:1px solid rgba(var(--yellow-rgb),0.267);
  border-radius:6px;padding:9px;font-size:11px;color:var(--yellow);margin-bottom:10px;line-height:1.8;font-weight:bold}
.safe{background:rgba(var(--green-rgb),0.067);border:1px solid rgba(var(--green-rgb),0.2);
  border-radius:8px;padding:11px;font-size:11px;color:var(--green);margin-bottom:14px;line-height:2}
.err{background:rgba(var(--red-rgb),0.067);border:1px solid rgba(var(--red-rgb),0.267);
  border-radius:6px;padding:10px;font-size:12px;color:var(--red);margin-bottom:14px;font-weight:bold}
.opt{color:var(--faint);font-size:9px;text-transform:none;font-weight:normal}
.req{color:var(--red);font-size:9px}
.tgi input{border-color:rgba(var(--tg-rgb,34,158,217),0.2)}
.row2{display:grid;grid-template-columns:1fr 1fr;gap:8px}
</style></head><body><div class="box">
<h1>🤖 G MAX V1</h1>
<div class="sub">Signal Bot — Engineered by Paqu</div>

<div class="safe">
🔒 <b>Your API Keys Are Safe</b><br>
✅ All keys stored locally on YOUR device only<br>
✅ We have NO access to your API keys or funds<br>
✅ Enable <b>Futures trading only</b> — never Withdrawals<br>
✅ Use IP-restricted API keys for extra security
</div>

{% if error %}<div class="err">❌ {{error}}</div>{% endif %}

<form method="POST" action="/setup">

<div class="sec">📊 Exchange APIs <span class="req">* at least one required</span></div>
<div class="warn">⚠️ Enable Futures only · Never enable Withdrawals · Restrict to your IP</div>

{% for ex, label in exchanges %}
<div class="sec" style="color:var(--blue)">{{label}}</div>
<label>{{label}} API Key <span class="opt">(leave blank to skip)</span></label>
<input type="text" name="{{ex}}_key" placeholder="{{label}} API key" autocomplete="off" spellcheck="false">
<label>{{label}} Secret Key</label>
<input type="password" name="{{ex}}_secret" placeholder="{{label}} Secret key">
{% if ex in ('kucoin','okx','bitget') %}
<label>Passphrase <span class="opt">(required for {{label}})</span></label>
<input type="text" name="{{ex}}_passphrase" placeholder="Trading passphrase">
{% endif %}
{% endfor %}

<div class="sec">📱 Telegram <span class="req">* required</span></div>
<label>Bot Token</label>
<input type="text" name="tg_token" placeholder="1234567890:ABCdef..." class="tgi">
<label>Your Admin User ID</label>
<input type="text" name="tg_chat_id" placeholder="e.g. 6783713687" class="tgi">

<div class="sec">🔑 License</div>
<div class="safe">
✅ Your bot token IS your license<br>
✅ Enter your bot token above — Paqu Trading will activate it<br>
✅ Contact support if not activated yet
</div>
<button type="submit">✅ SAVE &amp; START BOT</button>
</form>

<div style="text-align:center;color:var(--faint);font-size:9px;margin-top:16px;line-height:2">
Engineered by Paqu · Server Hosted by Paqu<br>
Strategy by Paqu · 2 Years Backtested by Paqu
</div>
</div></body></html>'''


DASH_HTML = '''<!DOCTYPE html><html><head>
<title>G Max V1</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="30">
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{background:var(--bg);color:var(--text);font-family:'Courier New',monospace;padding:10px;font-size:12px}
h1{color:var(--green);font-size:15px;letter-spacing:2px;text-align:center;padding:8px 0 2px;font-weight:bold}
.sub{text-align:center;color:var(--textdim);font-size:10px;margin-bottom:5px;font-weight:bold}
.refresh{text-align:center;background:rgba(var(--green-rgb),0.06);border:1px solid rgba(var(--green-rgb),0.2);
  border-radius:6px;padding:5px;font-size:11px;color:var(--green);font-weight:bold;margin-bottom:6px}
.grid{display:grid;grid-template-columns:1fr 1fr 1fr;gap:5px;margin-bottom:7px}
.card{background:var(--card);border:1px solid var(--border);border-radius:7px;padding:8px 6px;text-align:center}
.lbl{font-size:9px;color:var(--textdim);text-transform:uppercase;letter-spacing:1px;font-weight:bold}
.val{font-size:17px;font-weight:bold;margin-top:3px}
.g{color:var(--green)}.r{color:var(--red)}.y{color:var(--yellow)}.b{color:var(--blue)}
.section{background:var(--card);border:1px solid var(--border);border-radius:8px;padding:9px;margin-bottom:7px}
.sh{font-size:10px;color:var(--green);text-transform:uppercase;letter-spacing:1.5px;font-weight:bold;
  margin-bottom:7px;padding-bottom:5px;border-bottom:1px solid var(--border);
  display:flex;justify-content:space-between;align-items:center}
.pos-row,.trade-row{background:var(--bg);border:1px solid var(--border);border-radius:6px;
  padding:7px 8px;margin-bottom:5px;font-size:11px}
.row-top{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:4px}
.coin{font-weight:bold}
.coin a{color:var(--text);text-decoration:none;border-bottom:1px dotted var(--blue)}
.side-l{color:var(--green)}.side-s{color:var(--red)}
.small{font-size:9.5px;color:var(--textdim2);margin-top:3px}
.empty{text-align:center;color:var(--faint);padding:14px;font-size:11px}
.linkbar{display:flex;gap:6px;margin-bottom:7px}
.linkbar a{flex:1;text-align:center;background:var(--card);border:1px solid var(--border);
  border-radius:6px;padding:8px;color:var(--blue);text-decoration:none;font-size:10px;font-weight:bold}
.btn{background:var(--card);border:1px solid var(--border);border-radius:6px;padding:8px 4px;
  font-family:'Courier New',monospace;font-size:10px;font-weight:bold;cursor:pointer;
  text-align:center;color:var(--text);width:100%}
.tag{background:var(--border);border-radius:4px;padding:1px 5px;font-size:8.5px;color:var(--blue);margin-left:4px}
.exch-tag{padding:1px 6px;border-radius:3px;font-size:8.5px;font-weight:bold;margin-left:4px;
  background:rgba(var(--blue-rgb),0.15);color:var(--blue);border:1px solid rgba(var(--blue-rgb),0.3)}
.badge{padding:2px 6px;border-radius:3px;font-size:9px;font-weight:bold}
.bg{background:rgba(var(--green-rgb),0.133);color:var(--green);border:1px solid rgba(var(--green-rgb),0.333)}
.bs{background:rgba(var(--red-rgb),0.133);color:var(--red);border:1px solid rgba(var(--red-rgb),0.333)}
.bw{background:var(--border);color:var(--textdim);border:1px solid var(--border)}
.b-close{background:rgba(var(--red-rgb),0.094);border:1px solid rgba(var(--red-rgb),0.333);
  color:var(--red);border-radius:4px;padding:3px 8px;font-size:9px;font-weight:bold;cursor:pointer}

/* Exchange status bar */
.exc-bar{background:var(--card);border:1px solid var(--border);border-radius:8px;
  padding:8px 10px;margin-bottom:7px}
.exc-bar-title{font-size:9px;color:var(--textdim2);font-weight:bold;text-transform:uppercase;
  letter-spacing:1px;margin-bottom:6px}
.exc-row{display:flex;gap:6px;flex-wrap:wrap}
.exc-chip{display:flex;align-items:center;gap:4px;padding:4px 8px;border-radius:5px;
  font-size:10px;font-weight:bold;border:1px solid var(--border)}
.exc-chip.ok{border-color:rgba(var(--green-rgb),0.3);background:rgba(var(--green-rgb),0.07);color:var(--green)}
.exc-chip.err{border-color:rgba(var(--red-rgb),0.3);background:rgba(var(--red-rgb),0.07);color:var(--red)}
.exc-chip.off{border-color:var(--border);color:var(--faint)}
.exc-dot{width:6px;height:6px;border-radius:50%}
.exc-dot.ok{background:var(--green);box-shadow:0 0 5px rgba(var(--green-rgb),0.7)}
.exc-dot.err{background:var(--red)}
.exc-dot.off{background:var(--faint)}

/* Signal status box */
.signal-box{background:var(--card);border:1px solid var(--border);border-radius:8px;
  padding:8px 10px;margin-bottom:7px}
.sig-header{font-size:10px;font-weight:bold;letter-spacing:1px;text-transform:uppercase;
  color:var(--textdim2);margin-bottom:5px}
.sig-main{font-size:12px;font-weight:bold}
.sig-meta{font-size:9.5px;color:var(--textdim2);margin-top:3px}
.sig-results{display:flex;flex-wrap:wrap;gap:5px;margin-top:5px}
.sig-r{padding:2px 7px;border-radius:4px;font-size:9px;font-weight:bold}
.sig-r.ok{background:rgba(var(--green-rgb),0.1);color:var(--green);border:1px solid rgba(var(--green-rgb),0.3)}
.sig-r.err{background:rgba(var(--red-rgb),0.1);color:var(--red);border:1px solid rgba(var(--red-rgb),0.3)}
.sig-r.locked{background:rgba(var(--yellow-rgb),0.1);color:var(--yellow);border:1px solid rgba(var(--yellow-rgb),0.3)}

/* Warning banners */
.warn-box{background:rgba(var(--yellow-rgb),0.06);border:1px solid rgba(var(--yellow-rgb),0.3);
  border-radius:6px;padding:7px 10px;font-size:10px;color:var(--yellow);margin-bottom:6px;font-weight:bold}
</style>
</head><body>
<h1>🤖 G MAX V1</h1>
<div class="sub">Signal Bot · Engineered by Paqu</div>
<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
  <div class="refresh" style="flex:1;margin:0">🔄 Auto-refresh 30s | {{now}}</div>
  <a href="/contact" style="position:relative;text-decoration:none;margin-left:8px;
     background:var(--card);border:1px solid var(--border);border-radius:8px;
     padding:6px 10px;font-size:13px">
    💬 Contact Us
  </a>
</div>

<!-- Exchange Status Bar -->
<div class="exc-bar">
  <div class="exc-bar-title">🌐 Connected Exchanges</div>
  <div class="exc-row">
  {% for ex, label, status in exchange_chips %}
  <div class="exc-chip {{status}}">
    <div class="exc-dot {{status}}"></div>
    {{label}}
  </div>
  {% endfor %}
  {% if not exchange_chips %}
  <span style="color:var(--red);font-size:10px;font-weight:bold">⚠️ No exchanges configured</span>
  {% endif %}
  </div>
</div>

<!-- Latest Signal -->
{% if last_signal %}
<div class="signal-box">
  <div class="sig-header">📡 Latest Signal</div>
  <div class="sig-main">
    {{'🟢' if last_signal.side=='buy' else '🔴'}}
    <span class="{{'g' if last_signal.side=='buy' else 'r'}}">
      {{'Long/Buy' if last_signal.side=='buy' else 'Short/Sell'}}
    </span>
    <b>{{display_name(last_signal.symbol)}}/USDT</b>
  </div>
  <div class="sig-meta">
    Entry: {{last_signal.entry}} · TP: {{last_signal.tp}} · SL: {{last_signal.sl}} · {{last_signal.time}}
  </div>
  {% if last_signal.results %}
  <div class="sig-results">
  {% for ex, res in last_signal.results.items() %}
    <span class="sig-r {{res}}">{{exchange_labels[ex]}}: {{'✅ Opened' if res=='ok' else ('🔒 Locked' if res=='locked' else '❌ Failed')}}</span>
  {% endfor %}
  </div>
  {% endif %}
</div>
{% endif %}

{% if token_status == 'pending' %}
<div style="background:rgba(255,215,0,0.08);border:1px solid rgba(255,215,0,0.4);
  border-radius:8px;padding:9px 12px;margin-bottom:7px;font-size:11px;color:#ffd700;font-weight:bold">
  ⏳ <b>Awaiting Approval</b> — Bot is running and receiving signals.
  Trades will open once Paqu Trading approves your bot token.
  <span style="font-size:9px;opacity:0.7">(checking every 30s)</span>
</div>
{% elif token_status == 'active' %}
<div style="background:rgba(0,232,122,0.08);border:1px solid rgba(0,232,122,0.3);
  border-radius:8px;padding:7px 12px;margin-bottom:7px;font-size:11px;color:#00e87a;font-weight:bold">
  ✅ <b>Bot Token Connected</b> — Signals active · Expires: {{license_expiry}}
</div>
{% endif %}

{% if update_available %}
<div style="background:rgba(255,140,0,0.1);border:1px solid rgba(255,140,0,0.45);
  border-radius:8px;padding:9px 12px;margin-bottom:7px;font-size:11px;color:#ff8c00;font-weight:bold">
  🔔 <b>Update Available — v{{latest_version}}</b><br>
  {% if whats_new %}
  <span style="font-weight:normal">📝 {{whats_new}}</span><br>
  {% endif %}
  <span style="font-weight:normal">Please update to the latest version. Run this in Termux/Terminal:</span>
  <div style="background:rgba(0,0,0,0.25);border-radius:6px;padding:6px 8px;margin-top:5px;
    font-family:monospace;font-size:10px;word-break:break-all;font-weight:normal">
    {{update_command}}
  </div>
  <span style="font-size:9px;opacity:0.7;font-weight:normal">This message stays until you update — everything else keeps working normally.</span>
</div>
{% endif %}

{% for w in warnings %}
<div class="warn-box">⚠️ {{w}}</div>
{% endfor %}

<!-- Balance Card -->
<div class="section" style="margin-bottom:7px">
<div class="sh"><span>💰 Account Balance</span><span class="g">${{'{:.2f}'.format(total_balance)}}</span></div>
{% if balance_items %}
{% for label, bal in balance_items %}
<div class="small" style="display:flex;justify-content:space-between;padding:3px 0;border-bottom:1px solid var(--border)">
  <span>{{label}}</span><span class="g" style="font-weight:bold">${{'%.2f'|format(bal)}} USDT</span>
</div>
{% endfor %}
{% else %}
<div class="empty">Fetching balance...</div>
{% endif %}
</div>

<!-- Stats Grid -->
<div class="grid">
<div class="card"><div class="lbl">Today PnL</div>
  <div class="val {{'g' if today_pnl>=0 else 'r'}}">${{'%+.3f'|format(today_pnl)}}</div></div>
<div class="card"><div class="lbl">Total PnL</div>
  <div class="val {{'g' if total_pnl>=0 else 'r'}}">${{'%+.3f'|format(total_pnl)}}</div></div>
<div class="card"><div class="lbl">Win Rate</div><div class="val y">{{wr}}</div></div>
<div class="card"><div class="lbl">Profit Factor</div><div class="val y">{{pf_display}}</div></div>
<div class="card"><div class="lbl">Open Trades</div><div class="val b">{{pos_count}}</div></div>
<div class="card"><div class="lbl">Total Trades</div><div class="val b">{{trade_count}}</div></div>
</div>

<a href="/data" style="display:block;text-align:center;background:var(--card);border:1px solid var(--border);
border-radius:8px;padding:10px;color:var(--blue);text-decoration:none;font-size:11px;font-weight:900;
margin-bottom:7px;letter-spacing:0.5px">📊 DATA CENTER — P&L chart, drawdown, top performers ›</a>

<div class="linkbar">
  <a href="/history">📜 Full History</a>
  <a href="/settings">⚙️ Settings</a>
</div>

<!-- Open Positions -->
<div class="section">
<div class="sh"><span>💼 Open Positions</span><span>{{pos_count}}</span></div>
{% if positions %}
{% for p in positions %}
<div class="pos-row">
  <div class="row-top">
    <span class="coin"><a href="/coin/{{p.symbol}}">{{p.name}}</a>
      <span class="exch-tag">{{p.exchange_label}}</span></span>
    <span class="{{'side-l' if p.side=='buy' else 'side-s'}}">
      {{'🟢 LONG' if p.side=='buy' else '🔴 SHORT'}}</span>
    <form method="POST" action="/close/{{p.exchange}}/{{p.symbol}}" style="display:inline">
      <button type="submit" class="b-close" onclick="return confirm('Close {{p.name}} on {{p.exchange_label}}?')">✕ Close</button>
    </form>
  </div>
  <div class="small">Entry ${{p.entry}} · TP {{p.tp}} · SL {{p.sl}} · Lev {{p.leverage}}x · {{p.opened}}</div>
</div>
{% endfor %}
{% else %}<div class="empty">No open positions — waiting for signals</div>{% endif %}
</div>

<!-- Top Coins -->
<div class="section">
<div class="sh"><span>🏆 Top Coins</span></div>
{% if top_coins %}
{% for tc in top_coins %}
<div class="small">{{loop.index}}.
  <a href="/coin/{{tc.symbol}}" style="color:var(--text);font-weight:900;text-decoration:none;border-bottom:1px dotted var(--blue)">{{tc.name}}</a>
  — {{'%.0f'|format(tc.wr)}}% WR ({{tc.wins}}W/{{tc.losses}}L) <span class="{{'g' if tc.pnl>=0 else 'r'}}">${{'%+.3f'|format(tc.pnl)}}</span>
</div>
{% endfor %}
{% else %}<div class="empty">No completed trades yet</div>{% endif %}
</div>

<!-- Recent Trades (20 shown) -->
<div class="section">
<div class="sh"><span>📜 Recent Trades</span><span>{{trade_count}} total</span></div>
{% if recent_trades %}
{% for t in recent_trades %}
<div class="trade-row">
  <div class="row-top">
    <span class="coin"><a href="/coin/{{t.symbol}}">{{t.name}}</a>
      <span class="exch-tag">{{t.exchange_label}}</span></span>
    <span class="{{'g' if t.pnl>=0 else 'r'}}">{{'✅' if t.pnl>0 else ('❌' if t.pnl<0 else '➖')}} ${{'%+.3f'|format(t.pnl)}}</span>
  </div>
  <div class="small">{{'LONG' if t.side=='buy' else 'SHORT'}} · {{t.closed}} · {{t.reason}}</div>
</div>
{% endfor %}
<a href="/history" style="display:block;text-align:center;margin-top:8px;color:var(--blue);
  font-size:11px;text-decoration:none;padding:6px;border:1px solid var(--border);border-radius:6px">
  📜 View All {{trade_count}} Trades →</a>
{% else %}<div class="empty">No trades yet — waiting for first signal</div>{% endif %}
</div>

<div style="text-align:center;color:var(--faint);font-size:9px;padding:10px 0 4px;line-height:2">
  Started {{start_time}}<br>
  Engineered by Paqu · Server Hosted by Paqu<br>
  Strategy by Paqu · 2 Years Backtested by Paqu
</div>
</body></html>'''


SETTINGS_HTML = '''<!DOCTYPE html><html><head>
<title>Settings — G Max V1</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{background:var(--bg);color:var(--text);font-family:'Courier New',monospace;padding:16px;font-size:12px}
.box{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:18px;max-width:480px;margin:0 auto}
h1{color:var(--green);font-size:15px;text-align:center;margin-bottom:14px;letter-spacing:1.5px}
label{display:block;font-size:10px;color:var(--textdim);text-transform:uppercase;letter-spacing:1px;margin-bottom:5px;font-weight:bold}
input[type=text],input[type=password],input[type=number]{width:100%;background:var(--bg);border:1px solid var(--border);
  border-radius:6px;padding:10px;color:var(--text);font-family:'Courier New',monospace;font-size:12px;margin-bottom:12px}
button[type=submit]{width:100%;background:rgba(var(--green-rgb),0.094);border:1px solid rgba(var(--green-rgb),0.333);
  color:var(--green);padding:12px;border-radius:6px;font-family:'Courier New',monospace;
  font-size:13px;font-weight:bold;cursor:pointer}
a.back{display:block;text-align:center;color:var(--blue);margin-top:12px;font-size:11px;text-decoration:none}
.sec{font-size:10px;color:var(--green);text-transform:uppercase;letter-spacing:2px;
  font-weight:bold;margin:14px 0 8px;padding-bottom:4px;border-bottom:1px solid var(--border)}
.ok{background:rgba(var(--green-rgb),0.067);border:1px solid rgba(var(--green-rgb),0.267);color:var(--green);
  border-radius:6px;padding:8px;text-align:center;margin-bottom:14px;font-weight:bold;font-size:11px}
.opt{color:var(--faint);font-size:9px;text-transform:none;font-weight:normal}
.theme-grid{display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-bottom:14px}
.theme-opt{position:relative}
.theme-opt input{position:absolute;opacity:0;width:100%;height:100%;margin:0;cursor:pointer}
.theme-opt label{background:var(--bg);border:1px solid var(--border);border-radius:6px;
  padding:9px 6px;text-align:center;font-size:10px;font-weight:bold;margin:0;cursor:pointer;
  text-transform:none;letter-spacing:0}
.theme-opt input:checked + label{border-color:var(--green);color:var(--green);background:rgba(var(--green-rgb),0.094)}
.radio-row{display:flex;gap:6px;margin-bottom:12px}
.radio-opt{flex:1;position:relative}
.radio-opt input{position:absolute;opacity:0;width:100%;height:100%;margin:0;cursor:pointer}
.radio-opt label{display:block;background:var(--bg);border:1px solid var(--border);border-radius:6px;
  padding:9px 6px;text-align:center;font-size:10px;font-weight:bold;margin:0;cursor:pointer;text-transform:none;letter-spacing:0}
.radio-opt input:checked + label{border-color:var(--blue);color:var(--blue);background:rgba(var(--blue-rgb),0.094)}
.locked-box{background:rgba(var(--orange-rgb),0.06);border:1px solid rgba(var(--orange-rgb),0.3);
  border-radius:8px;padding:10px;margin-bottom:14px}
.locked-label{font-size:10px;color:var(--orange);font-weight:bold;margin-bottom:5px;text-transform:uppercase;letter-spacing:1px}
.locked-val{font-size:18px;font-weight:bold;color:var(--yellow)}
.locked-note{font-size:9px;color:var(--orange);margin-top:4px;line-height:1.6}
.warn2{background:rgba(var(--orange-rgb),0.094);border:1px solid rgba(var(--orange-rgb),0.333);
  border-radius:6px;padding:9px;font-size:10px;color:var(--orange);margin-bottom:12px;line-height:1.6}
.exc-toggle{display:flex;align-items:center;justify-content:space-between;padding:8px 10px;
  background:var(--bg);border:1px solid var(--border);border-radius:6px;margin-bottom:6px}
.exc-name{font-size:11px;font-weight:bold;color:var(--text)}
.exc-status{font-size:9.5px;color:var(--textdim2)}
.toggle-row{display:flex;gap:5px}
.t-btn{padding:4px 10px;border-radius:4px;font-size:9px;font-weight:bold;cursor:pointer;
  font-family:'Courier New',monospace;border:1px solid}
.t-on{background:rgba(var(--green-rgb),0.1);border-color:var(--green);color:var(--green)}
.t-off{background:rgba(var(--red-rgb),0.1);border-color:var(--red);color:var(--red)}
</style></head><body><div class="box">
<h1>⚙️ SETTINGS</h1>
{% if saved %}<div class="ok">✅ Saved!</div>{% endif %}
<form method="POST" action="/settings">

<div class="sec">🎨 Theme</div>
<div class="theme-grid">
{% for t in themes %}
<div class="theme-opt">
  <input type="radio" name="theme" id="theme_{{t}}" value="{{t}}" {{'checked' if s_theme==t}} onchange="this.form.submit()">
  <label for="theme_{{t}}">{{theme_labels[t]}}</label>
</div>
{% endfor %}
</div>

<div class="sec">📊 Exchange APIs</div>
{% for ex, label in exchanges %}
<div class="exc-toggle">
  <div>
    <div class="exc-name">{{label}}</div>
    <div class="exc-status">{{'✅ Credentials set' if has_creds[ex] else '❌ Not configured'}}</div>
  </div>
  <div class="toggle-row">
    <input type="radio" name="{{ex}}_enabled" id="{{ex}}_on" value="on" style="display:none" {{'checked' if exc_enabled[ex]}}>
    <label for="{{ex}}_on" class="t-btn t-on" onclick="document.getElementById('{{ex}}_on').checked=true">🟢 ON</label>
    <input type="radio" name="{{ex}}_enabled" id="{{ex}}_off" value="off" style="display:none" {{'checked' if not exc_enabled[ex]}}>
    <label for="{{ex}}_off" class="t-btn t-off" onclick="document.getElementById('{{ex}}_off').checked=true">⚪ OFF</label>
  </div>
</div>
<label>{{label}} API Key <span class="opt">(blank = keep current)</span></label>
<input type="text" name="{{ex}}_key" placeholder="{{'••••'+api_keys[ex][-4:] if api_keys[ex] else 'Not set'}}" autocomplete="off" spellcheck="false">
<label>{{label}} Secret</label>
<input type="password" name="{{ex}}_secret" placeholder="{{'Currently set' if api_keys[ex] else 'Not set'}}">
{% if ex in ('kucoin','okx','bitget') %}
<label>{{label}} Passphrase</label>
<input type="text" name="{{ex}}_passphrase" placeholder="{{'Currently set' if passphrases[ex] else 'Not required'}}">
{% endif %}
{% endfor %}

<div class="sec">📱 Telegram</div>
<label>Bot Token <span class="opt">(blank = keep current)</span></label>
<input type="text" name="tg_token" placeholder="{{'••••'+tg_token[-6:] if tg_token else 'Not set'}}">
<label>Admin User ID <span class="opt">(blank = keep current)</span></label>
<input type="text" name="tg_chat_id" placeholder="{{tg_chat_id if tg_chat_id else 'Not set'}}">

<div class="sec">💵 Margin Sizing</div>
<div class="radio-row">
  <div class="radio-opt">
    <input type="radio" name="margin_mode" id="mm_fixed" value="fixed" {{'checked' if s_margin_mode=='fixed'}}>
    <label for="mm_fixed">Fixed $</label>
  </div>
  <div class="radio-opt">
    <input type="radio" name="margin_mode" id="mm_pct" value="percent" {{'checked' if s_margin_mode=='percent'}}>
    <label for="mm_pct">% of Balance</label>
  </div>
</div>
<label>Fixed margin per trade (USD)</label>
<input type="number" step="0.01" min="0.01" name="margin_usd" value="{{s_margin_usd}}">
<label>Margin as % of balance</label>
<input type="number" step="0.01" min="1.00" max="100.00" name="margin_percent" value="{{s_margin_percent}}">

<div class="sec">🔒 Dev-Only Settings</div>
<div class="locked-box">
  <div class="locked-label">⚡ Leverage</div>
  <div class="locked-val">{{s_leverage}}x</div>
  <div class="locked-note">🔒 This setting is only available for developers and cannot be changed here.<br>
  Strategy is backtested and optimised for {{s_leverage}}x leverage.</div>
</div>
<div class="locked-box">
  <div class="locked-label">🛡 Margin Mode</div>
  <div class="locked-val">Isolated Only</div>
  <div class="locked-note">🔒 Margin mode is locked to Isolated and cannot be changed here.<br>
  Isolated caps loss to position margin so one losing trade can't drain your whole balance.</div>
</div>
<div class="locked-box">
  <div class="locked-label">⏱ Coin Cooldown</div>
  <div class="locked-val">{{s_cooldown_min}} min</div>
  <div class="locked-note">🔒 Cooldown per coin after a position closes is locked by the developer.<br>
  Changing this affects strategy performance.</div>
</div>

<button type="submit">💾 SAVE SETTINGS</button>
</form>
<a class="back" href="/">← Back to dashboard</a>
</div></body></html>'''


HISTORY_HTML = '''<!DOCTYPE html><html><head>
<title>Trade History — G Max V1</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{background:var(--bg);color:var(--text);font-family:'Courier New',monospace;padding:10px;font-size:12px}
h1{color:var(--green);font-size:15px;text-align:center;padding:8px 0;letter-spacing:1.5px}
.trade-row{background:var(--card);border:1px solid var(--border);border-radius:6px;padding:8px;margin-bottom:5px}
.row-top{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:3px}
.coin{font-weight:bold}
.coin a{color:var(--text);text-decoration:none;border-bottom:1px dotted var(--blue)}
.g{color:var(--green)}.r{color:var(--red)}
.small{font-size:9.5px;color:var(--textdim2);margin-top:2px}
.tag{background:var(--border);border-radius:4px;padding:1px 5px;font-size:8.5px;color:var(--blue);margin-left:4px}
a.back{display:block;text-align:center;color:var(--blue);margin:12px 0;font-size:11px;text-decoration:none}
.empty{text-align:center;color:var(--faint);padding:20px}
.pager{display:flex;gap:6px;margin:10px 0}
.pager a{flex:1;text-align:center;padding:8px;background:var(--card);border:1px solid var(--border);
  border-radius:6px;color:var(--blue);text-decoration:none;font-size:11px;font-weight:bold}
.pager a.active{border-color:var(--green);color:var(--green);background:rgba(var(--green-rgb),0.07)}
.page-info{text-align:center;color:var(--textdim2);font-size:10px;margin-bottom:8px}
</style></head><body>
<h1>📜 TRADE HISTORY</h1>
<a class="back" href="/">← Back to dashboard</a>
<div class="page-info">Showing {{start+1}}–{{end}} of {{total}} trades</div>
<div class="pager">
  {% if page > 1 %}<a href="/history?page={{page-1}}">← Newer</a>{% endif %}
  {% if has_more %}<a href="/history?page={{page+1}}">Older →</a>{% endif %}
</div>
{% if trades %}
{% for t in trades %}
<div class="trade-row">
  <div class="row-top">
    <span class="coin"><a href="/coin/{{t.symbol}}">{{t.name}}</a>
      <span class="tag">{{t.exchange_label}}</span></span>
    <span class="{{'g' if t.pnl>=0 else 'r'}}">{{'✅' if t.pnl>0 else ('❌' if t.pnl<0 else '➖')}} ${{'%+.3f'|format(t.pnl)}}</span>
  </div>
  <div class="small">{{'LONG' if t.side=='buy' else 'SHORT'}} · entry {{t.entry}} → exit {{t.exit}} · {{t.closed}} · {{t.reason}}</div>
</div>
{% endfor %}
{% else %}<div class="empty">No trades yet</div>{% endif %}
<div class="pager">
  {% if page > 1 %}<a href="/history?page={{page-1}}">← Newer</a>{% endif %}
  {% if has_more %}<a href="/history?page={{page+1}}">Older →</a>{% endif %}
</div>
</body></html>'''

COIN_HTML = '''<!DOCTYPE html><html><head>
<title>{{coin}} — G Max V1</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{background:var(--bg);color:var(--text);font-family:'Courier New',monospace;padding:10px;font-size:12px}
h1{color:var(--green);font-size:18px;text-align:center;padding:10px 0 4px;font-weight:900;letter-spacing:1px}
a.back{display:block;text-align:center;color:var(--blue);margin-bottom:10px;font-size:11px;text-decoration:none}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:5px;margin-bottom:8px}
.card{background:var(--card);border:1px solid var(--border);border-radius:7px;padding:8px 6px;text-align:center}
.lbl{font-size:9px;color:var(--textdim2);text-transform:uppercase;letter-spacing:1px;font-weight:900}
.val{font-size:16px;font-weight:900;margin-top:3px}
.g{color:var(--green)}.r{color:var(--red)}.y{color:var(--yellow)}.b{color:var(--blue)}
.section{background:var(--card);border:1px solid var(--border);border-radius:8px;padding:9px;margin-bottom:8px}
.sh{font-size:10px;color:var(--green);text-transform:uppercase;letter-spacing:1.5px;font-weight:900;
  margin-bottom:7px;padding-bottom:5px;border-bottom:1px solid var(--border)}
.trade-row{background:var(--bg);border:1px solid var(--border);border-radius:6px;padding:7px 8px;margin-bottom:5px;font-size:11px}
.row-top{display:flex;justify-content:space-between;align-items:center}
.small{font-size:9.5px;color:var(--textdim2);margin-top:2px}
.empty{text-align:center;color:var(--faint);padding:14px;font-size:11px}
.tag{background:var(--border);border-radius:4px;padding:2px 6px;font-size:9.5px;color:var(--blue);font-weight:900}
</style></head><body>
<h1>💎 {{coin}}/USDT</h1>
<a class="back" href="/">← Back to dashboard</a>
<div class="section">
<div class="sh">📊 Stats — {{coin}}</div>
<div class="grid">
<div class="card"><div class="lbl">Today PnL</div>
  <div class="val {{'g' if stats.today_pnl>=0 else 'r'}}">${{'%+.3f'|format(stats.today_pnl)}}</div></div>
<div class="card"><div class="lbl">Total PnL</div>
  <div class="val {{'g' if stats.total_pnl>=0 else 'r'}}">${{'%+.3f'|format(stats.total_pnl)}}</div></div>
<div class="card"><div class="lbl">Win Rate</div>
  <div class="val y">{{'%.0f'|format(stats.wr) if stats.total>0 else '--'}}{{'%' if stats.total>0}}</div></div>
<div class="card"><div class="lbl">Total Trades</div><div class="val b">{{stats.total}}</div></div>
</div>
</div>
<div class="section">
<div class="sh">📜 Trade History — {{coin}}</div>
{% if trades %}
{% for t in trades %}
<div class="trade-row">
  <div class="row-top">
    <span><b>{{'LONG' if t.side=='buy' else 'SHORT'}}</b> <span class="tag">{{t.exchange_label}}</span></span>
    <span class="{{'g' if t.pnl>=0 else 'r'}}">{{'✅' if t.pnl>0 else ('❌' if t.pnl<0 else '➖')}} ${{'%+.3f'|format(t.pnl)}}</span>
  </div>
  <div class="small">entry {{t.entry}} → exit {{t.exit}} · {{t.closed}} · {{t.reason}}</div>
</div>
{% endfor %}
{% else %}<div class="empty">No trades for this coin yet</div>{% endif %}
</div>
</body></html>'''

DATA_HTML = '''<!DOCTYPE html><html><head>
<title>Data Center — G Max V1</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{background:var(--bg);color:var(--text);font-family:'Courier New',monospace;padding:10px;font-size:12px}
h1{color:var(--green);font-size:16px;text-align:center;padding:8px 0 4px;font-weight:900;letter-spacing:1px}
a.back{display:block;text-align:center;color:var(--blue);margin-bottom:10px;font-size:11px;text-decoration:none}
.grid{display:grid;grid-template-columns:1fr 1fr 1fr;gap:5px;margin-bottom:8px}
.card{background:var(--card);border:1px solid var(--border);border-radius:7px;padding:8px 6px;text-align:center}
.lbl{font-size:8.5px;color:var(--textdim2);text-transform:uppercase;letter-spacing:0.5px;font-weight:900}
.val{font-size:14px;font-weight:900;margin-top:3px}
.g{color:var(--green)}.r{color:var(--red)}.y{color:var(--yellow)}.b{color:var(--blue)}
.section{background:var(--card);border:1px solid var(--border);border-radius:8px;padding:10px;margin-bottom:8px}
.sh{font-size:10px;color:var(--green);text-transform:uppercase;letter-spacing:1.5px;font-weight:900;
  margin-bottom:8px;padding-bottom:5px;border-bottom:1px solid var(--border)}
.dc-row{display:flex;align-items:flex-end;gap:3px;height:80px;margin-bottom:4px;overflow-x:auto}
.dc-col{flex:1;min-width:16px;display:flex;flex-direction:column;align-items:center;justify-content:flex-end;height:100%}
.dc-bar{width:70%;border-radius:2px 2px 0 0;min-height:2px}
.dc-lbl{font-size:6.5px;color:var(--faint);text-align:center}
.eq-row{display:flex;align-items:flex-end;gap:1px;height:60px;margin-bottom:4px}
.eq-bar{flex:1;min-width:2px;border-radius:1px 1px 0 0}
.gl-row{display:flex;align-items:center;gap:6px;padding:4px 0;font-size:10px}
.gl-name{min-width:44px;font-weight:900}
.gl-name a{color:var(--text);text-decoration:none}
.gl-track{flex:1;background:var(--bg);border-radius:3px;height:12px;overflow:hidden}
.gl-fill{height:100%;border-radius:3px}
.gl-fill.g{background:rgba(var(--green-rgb),0.4)}
.gl-fill.r{background:rgba(var(--red-rgb),0.4)}
.gl-val{min-width:52px;text-align:right;font-size:9.5px;font-weight:900}
.stat-row{display:flex;justify-content:space-between;padding:5px 0;border-bottom:1px solid var(--border);font-size:11px}
.stat-row:last-child{border:none}
.empty{text-align:center;color:var(--faint);padding:14px;font-size:11px}
</style></head><body>
<h1>📊 DATA CENTER</h1>
<a class="back" href="/">← Back to dashboard</a>
<div class="grid">
<div class="card"><div class="lbl">Total Trades</div><div class="val b">{{a.total_trades}}</div></div>
<div class="card"><div class="lbl">Max Drawdown</div><div class="val r">${{'%.2f'|format(a.max_drawdown)}}</div></div>
<div class="card"><div class="lbl">Drawdown %</div><div class="val r">{{'%.1f'|format(a.max_drawdown_pct)}}%</div></div>
<div class="card"><div class="lbl">Avg Win</div><div class="val g">${{'%.2f'|format(a.avg_win)}}</div></div>
<div class="card"><div class="lbl">Avg Loss</div><div class="val r">${{'%.2f'|format(a.avg_loss)}}</div></div>
<div class="card"><div class="lbl">Avg R:R</div><div class="val y">{{a.avg_rr}}</div></div>
<div class="card"><div class="lbl">Max Win Streak</div><div class="val g">{{a.max_win_streak}}</div></div>
<div class="card"><div class="lbl">Max Loss Streak</div><div class="val r">{{a.max_loss_streak}}</div></div>
<div class="card"><div class="lbl">Cur Streak</div>
  <div class="val {{'g' if a.cur_streak_type=='win' else 'r'}}">{{a.cur_streak}} {{a.cur_streak_type}}</div></div>
</div>
<div class="section">
<div class="sh">🏆 Best / Worst Trade</div>
{% if a.best_trade %}
<div class="stat-row"><span>Best — {{a.best_trade.symbol}}</span><b class="g">${{'%+.3f'|format(a.best_trade.pnl)}}</b></div>
<div class="stat-row"><span>Worst — {{a.worst_trade.symbol}}</span><b class="r">${{'%+.3f'|format(a.worst_trade.pnl)}}</b></div>
{% else %}<div class="empty">No trades yet</div>{% endif %}
</div>
<div class="section">
<div class="sh">📈 Equity Curve</div>
{% if eq_bars %}
<div class="eq-row">
{% for b in eq_bars %}
<div class="eq-bar" style="height:{{b.pct}}%;background:{{'var(--green)' if b.val>=0 else 'var(--red)'}}"></div>
{% endfor %}
</div>
<div class="stat-row"><span>Running total</span>
  <b class="{{'g' if a.equity_curve[-1]>=0 else 'r'}}">${{'%+.3f'|format(a.equity_curve[-1])}}</b></div>
{% else %}<div class="empty">No trades yet</div>{% endif %}
</div>
<div class="section">
<div class="sh">📆 Daily P&L — last 14 days</div>
<div class="dc-row">
{% for d in daily_pnl %}
<div class="dc-col">
  <div class="dc-bar" style="height:{{d.bar_pct}}%;background:{{'var(--green)' if d.pnl>=0 else 'var(--red)'}}"></div>
</div>
{% endfor %}
</div>
<div style="display:flex;gap:3px">
{% for d in daily_pnl %}<div class="dc-lbl" style="flex:1;min-width:16px">{{d.label}}</div>{% endfor %}
</div>
</div>
<div class="section">
<div class="sh">🟢 Top 10 Profitable Coins</div>
{% if top_gainers %}
{% for g in top_gainers %}
<div class="gl-row">
  <span class="gl-name"><a href="/coin/{{g.symbol}}">{{g.name}}</a></span>
  <div class="gl-track"><div class="gl-fill g" style="width:{{g.bar_pct}}%"></div></div>
  <span class="gl-val g">${{'%+.2f'|format(g.pnl)}}</span>
</div>
{% endfor %}
{% else %}<div class="empty">No profitable coins yet</div>{% endif %}
</div>
<div class="section">
<div class="sh">🔴 Top 10 Losing Coins</div>
{% if top_losers %}
{% for l in top_losers %}
<div class="gl-row">
  <span class="gl-name"><a href="/coin/{{l.symbol}}">{{l.name}}</a></span>
  <div class="gl-track"><div class="gl-fill r" style="width:{{l.bar_pct}}%"></div></div>
  <span class="gl-val r">${{'%+.2f'|format(l.pnl)}}</span>
</div>
{% endfor %}
{% else %}<div class="empty">No losing coins yet</div>{% endif %}
</div>
</body></html>'''


CONTACT_HTML = '''<!DOCTYPE html><html><head>
<title>Contact Us — G Max V1</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{background:var(--bg);color:var(--text);font-family:'Courier New',monospace;
  display:flex;flex-direction:column;min-height:100vh}
.header{background:var(--card);border-bottom:1px solid var(--border);
  padding:10px 12px;display:flex;align-items:center;gap:10px;flex-shrink:0}
.header a{color:var(--blue);text-decoration:none;font-size:11px}
.header-title{flex:1;font-size:13px;font-weight:bold;color:var(--text)}
.header-sub{font-size:9px;color:var(--textdim2)}
.wrap{flex:1;padding:16px 12px;display:flex;flex-direction:column;gap:10px}
.intro{font-size:11px;color:var(--textdim);line-height:1.6;margin-bottom:6px;text-align:center}
.contact-card{background:var(--card);border:1px solid var(--border);border-radius:10px;
  padding:14px;display:flex;align-items:center;gap:12px;text-decoration:none;color:var(--text)}
.contact-icon{font-size:22px;width:36px;text-align:center;flex-shrink:0}
.contact-info{flex:1;min-width:0}
.contact-platform{font-size:12px;font-weight:bold;color:var(--text)}
.contact-handle{font-size:10.5px;color:var(--blue);word-break:break-all;margin-top:2px}
.contact-arrow{color:var(--faint);font-size:14px;flex-shrink:0}
.empty{text-align:center;color:var(--faint);padding:40px 20px;font-size:11px}
</style></head>
<body data-theme="{{theme}}">
<div class="header">
  <a href="/">← Back</a>
  <div>
    <div class="header-title">💬 Contact Us</div>
    <div class="header-sub">Paqu Trading · G MAX V1</div>
  </div>
</div>

<div class="wrap">
  <div class="intro">Need help? Reach us directly on any of these — we usually reply fast.</div>

  {% if not contacts %}
  <div class="empty">No contact info set up yet.<br>Please check back soon.</div>
  {% else %}
    {% for c in contacts %}
    <a class="contact-card" href="{{c.link}}" target="_blank" rel="noopener">
      <div class="contact-icon">{{c.icon}}</div>
      <div class="contact-info">
        <div class="contact-platform">{{c.platform}}</div>
        <div class="contact-handle">{{c.handle}}</div>
      </div>
      <div class="contact-arrow">›</div>
    </a>
    {% endfor %}
  {% endif %}
</div>

</body></html>'''

# ── Inject theme CSS + data-theme into all templates ──────
for _tpl_name in ('SETUP_HTML','DASH_HTML','SETTINGS_HTML','HISTORY_HTML','COIN_HTML','DATA_HTML','CONTACT_HTML'):
    _tpl = globals()[_tpl_name]
    _tpl = _tpl.replace('<style>', '<style>' + THEME_CSS, 1)
    _tpl = _tpl.replace('<body>', '<body data-theme="{{theme}}">', 1)
    globals()[_tpl_name] = _tpl

# ══════════════════════════════════════════════════════════
#  FLASK APP
# ══════════════════════════════════════════════════════════
app = Flask(__name__)

LBLOCK = ('<!DOCTYPE html><html><head>''<meta name="viewport" content="width=device-width,initial-scale=1">''<style>*{margin:0;padding:0;box-sizing:border-box}''body{background:#070d1a;color:#fff;font-family:Courier New,monospace;''display:flex;align-items:center;justify-content:center;min-height:100vh;padding:20px}''div.box{background:#0d1526;border:1px solid #ff4060;border-radius:12px;padding:24px;max-width:400px;text-align:center}''h1{color:#ff4060;font-size:16px;margin-bottom:12px}''p{color:#aabbdd;font-size:12px;line-height:2;margin-bottom:16px}''a{color:#4499ff;text-decoration:none;display:block;margin-top:6px}''</style></head><body><div class="box">''<h1>🔒 G MAX V1 — License Invalid</h1>''<p>{msg}</p>''<p>Signals stopped. Bot locked.</p>''{contact_links}''</div></body></html>'
)

def _contact_links_html():
    """Renders each configured Contact Us entry as a link for the lock screen."""
    contacts = _fetch_contact_info()
    if not contacts:
        return '<a href="https://t.me/PaquTrading">📱 Contact support</a>'
    return ''.join(
        f'<a href="{c.get("link","#")}">{c.get("icon","💬")} {c.get("platform","Contact")}</a>'
        for c in contacts
    )

@app.route('/')
def dashboard():
    if not is_configured():
        return redirect('/setup')

    # Token check — only block on revoked/expired/device_locked/code_modified
    cfg_lic = load_config()
    token_status = cfg_lic.get('token_status', 'pending')
    license_expiry = cfg_lic.get('license_expiry', '')
    reason = _license_cache.get('reason','')
    if reason in ('expired','revoked','device_locked','code_modified'):
        msgs = {
            'expired'       : '\u23f0 Your license has expired. Contact support to renew.',
            'revoked'       : '\u274c Access revoked. Contact support.',
            'device_locked' : '\U0001f512 Bot already running on another device. Contact support to reset.',
            'code_modified' : '\u26a0\ufe0f Code has been modified. Please contact customer service below.',
        }
        msg = msgs.get(reason, '\u274c License invalid. Contact support.')
        return LBLOCK.format(msg=msg, contact_links=_contact_links_html()), 403



    cfg = load_config()
    ov  = _overall_stats()

    # Exchange status chips
    exchange_chips = []
    for ex in EXCHANGES:
        has_k = exchange_has_credentials(ex)
        enabled = cfg.get(f'{ex}_enabled', True)
        if not has_k:
            continue
        st = 'off' if not enabled else state['exchange_status'].get(ex, 'ok')
        exchange_chips.append((ex, EXCHANGE_LABELS[ex], st))

    # Warnings
    warnings = []
    for key, pos in state['open_positions'].items():
        if pos.get('pending'): continue
        ex = pos['exchange']
        sym = pos['symbol']
        # (warnings about unlisted coins come from place_order_on_exchange at trade time)

    # Positions
    positions = []
    for key, pos in state['open_positions'].items():
        if pos.get('pending'): continue
        positions.append({
            'symbol'       : pos['symbol'],
            'name'         : display_name(pos['symbol']),
            'exchange'     : pos['exchange'],
            'exchange_label': EXCHANGE_LABELS.get(pos['exchange'], pos['exchange']),
            'side'         : pos['side'],
            'entry'        : pos['entry'],
            'tp'           : pos['tp'],
            'sl'           : pos['sl'],
            'leverage'     : pos['leverage'],
            'opened'       : pos.get('opened','--'),
        })

    # Top coins
    top_coins = []
    for name, d in _coin_stats_ranked()[:10]:
        top_coins.append({'name':name,'symbol':d.get('symbol') or name,
                          'wr':d['wr'],'wins':d['wins'],'losses':d['losses'],'pnl':d['total_pnl']})

    # Recent trades (20)
    recent_trades = []
    for t in reversed(state['trades'][-20:]):
        recent_trades.append({
            'symbol'       : t['symbol'],
            'name'         : display_name(t['symbol']),
            'exchange_label': EXCHANGE_LABELS.get(t.get('exchange',''), t.get('exchange','')),
            'side'         : t['side'],
            'pnl'          : t['pnl'],
            'closed'       : t.get('closed',''),
            'reason'       : t.get('reason',''),
        })

    wr = f"{ov['wr']:.0f}%" if (ov['wins']+ov['losses']) else '--'
    pf_disp = _pf_display(ov['pf'])

    # Fetch balances per exchange (cached 60s)
    bals = _fetch_balances()
    balance_items = [(EXCHANGE_LABELS.get(ex, ex), round(bal, 2)) for ex, bal in bals.items() if bal > 0]
    total_bal = round(sum(bals.values()), 2)

    return render_template_string(DASH_HTML,
        exchange_chips=exchange_chips,
        exchange_labels=EXCHANGE_LABELS,
        last_signal=state['last_signal'],
        display_name=display_name,
        warnings=warnings,
        today_pnl=ov['today_pnl'], total_pnl=ov['total_pnl'],
        wr=wr, pf_display=pf_disp,
        pos_count=len(positions), trade_count=len(state['trades']),
        positions=positions, top_coins=top_coins,
        recent_trades=recent_trades,
        signal_count=state['signal_count'],
        start_time=state['start_time'], now=_dt(),
        total_balance=total_bal, balance_items=balance_items,
        token_status=token_status,
        license_expiry=license_expiry,
        update_available=bool(_pending_update.get('version')),
        latest_version=_pending_update.get('version', ''),
        update_command=_update_command(),
        whats_new=_pending_update.get('whats_new', ''),
        theme=current_theme())

@app.route('/setup', methods=['GET','POST'])
def setup():
    if request.method == 'GET':
        return render_template_string(SETUP_HTML,
            exchanges=[(ex, EXCHANGE_LABELS[ex]) for ex in EXCHANGES],
            error=None, theme=current_theme())

    data = {}
    for ex in EXCHANGES:
        key    = request.form.get(f'{ex}_key','').strip()
        secret = request.form.get(f'{ex}_secret','').strip()
        pp     = request.form.get(f'{ex}_passphrase','').strip()
        if key:    data[f'{ex}_key'] = key
        if secret: data[f'{ex}_secret'] = secret
        if pp:     data[f'{ex}_passphrase'] = pp
        data[f'{ex}_enabled'] = True

    tg_token    = request.form.get('tg_token','').strip()
    tg_token   = request.form.get('tg_token','').strip()
    tg_chat_id = request.form.get('tg_chat_id','').strip()

    # Validation
    has_exchange = any(request.form.get(f'{ex}_key','').strip() for ex in EXCHANGES)
    if not has_exchange:
        return render_template_string(SETUP_HTML,
            exchanges=[(ex, EXCHANGE_LABELS[ex]) for ex in EXCHANGES],
            error="At least one Exchange API key is required", theme=current_theme())
    if not tg_token or not tg_chat_id:
        return render_template_string(SETUP_HTML,
            exchanges=[(ex, EXCHANGE_LABELS[ex]) for ex in EXCHANGES],
            error="Telegram Bot Token and Admin User ID are required", theme=current_theme())

    if tg_token:   data['tg_token']   = tg_token
    if tg_chat_id: data['tg_chat_id'] = tg_chat_id
    # Save everything locally immediately — no server wait
    save_config_data(data)
    save_config_data({'license_valid': False, 'license_expiry': '', 'token_status': 'pending'})
    # Start bot right away — validation happens in background
    start_bot()
    return redirect('/')

@app.route('/settings', methods=['GET','POST'])
def settings_page():
    if request.method == 'POST':
        data = {}
        # Theme
        theme = request.form.get('theme','classic')
        if theme in THEMES: data['theme'] = theme

        # Exchange toggles + credentials
        for ex in EXCHANGES:
            data[f'{ex}_enabled'] = request.form.get(f'{ex}_enabled','off') == 'on'
            key    = request.form.get(f'{ex}_key','').strip()
            secret = request.form.get(f'{ex}_secret','').strip()
            pp     = request.form.get(f'{ex}_passphrase','').strip()
            if key:    data[f'{ex}_key']        = key
            if secret: data[f'{ex}_secret']     = secret
            if pp:     data[f'{ex}_passphrase'] = pp

        # Telegram
        tg_token   = request.form.get('tg_token','').strip()
        tg_chat_id = request.form.get('tg_chat_id','').strip()
        if tg_token:   data['tg_token']   = tg_token
        if tg_chat_id: data['tg_chat_id'] = tg_chat_id

        # Margin
        try:
            margin_usd = float(request.form.get('margin_usd', 10.0))
            data['margin_usd'] = round(max(margin_usd, 0.01), 2)

            margin_percent = float(request.form.get('margin_percent', 2.0))
            data['margin_percent'] = round(min(max(margin_percent, 1.0), 100.0), 2)

            data['margin_mode']    = request.form.get('margin_mode','fixed')
            if data['margin_mode'] not in ('fixed','percent'): data['margin_mode']='fixed'
            # margin_type is dev-locked to ISOLATED (see DEFAULT_SETTINGS) and is
            # intentionally never read from request.form here, the same way
            # 'leverage' is handled, so no POST body can change it.
            data['margin_type'] = 'ISOLATED'
        except (ValueError, TypeError): pass

        save_config_data(data)
        return redirect('/settings?saved=1')

    cfg = load_config()
    s   = get_settings()
    return render_template_string(SETTINGS_HTML,
        s_theme=current_theme(),
        s_leverage=s['leverage'],
        s_cooldown_min=s['cooldown_min'],
        s_margin_mode=s['margin_mode'],
        s_margin_usd=s['margin_usd'],
        s_margin_percent=s['margin_percent'],
        s_margin_type=s['margin_type'],
        themes=THEMES, theme_labels=THEME_LABELS,
        exchanges=[(ex, EXCHANGE_LABELS[ex]) for ex in EXCHANGES],
        has_creds={ex: exchange_has_credentials(ex) for ex in EXCHANGES},
        exc_enabled={ex: cfg.get(f'{ex}_enabled', True) for ex in EXCHANGES},
        api_keys={ex: cfg.get(f'{ex}_key','') for ex in EXCHANGES},
        passphrases={ex: cfg.get(f'{ex}_passphrase','') for ex in EXCHANGES},
        tg_token=cfg.get('tg_token',''),
        tg_chat_id=cfg.get('tg_chat_id',''),
        saved=request.args.get('saved')=='1',
        theme=current_theme())

@app.route('/history')
def history_page():
    PAGE_SIZE = 50
    page = int(request.args.get('page', 1))
    all_trades = list(reversed(state['trades']))
    total = len(all_trades)
    start = (page-1)*PAGE_SIZE
    end   = min(start+PAGE_SIZE, total)
    page_trades = all_trades[start:end]

    trades = []
    for t in page_trades:
        trades.append({
            'symbol'       : t['symbol'],
            'name'         : display_name(t['symbol']),
            'exchange_label': EXCHANGE_LABELS.get(t.get('exchange',''), t.get('exchange','')),
            'side'         : t['side'],
            'pnl'          : t['pnl'],
            'entry'        : t.get('entry',''),
            'exit'         : t.get('exit',''),
            'closed'       : t.get('closed',''),
            'reason'       : t.get('reason',''),
        })
    return render_template_string(HISTORY_HTML,
        trades=trades, page=page, total=total,
        start=start, end=end, has_more=end<total,
        theme=current_theme())

@app.route('/coin/<symbol>')
def coin_detail(symbol):
    symbol = symbol.upper()
    ss  = _symbol_stats()
    key = display_name(symbol)
    d   = ss.get(key, {'wins':0,'losses':0,'total_pnl':0.0,'today_pnl':0.0,'wr':0,'total':0})

    today = _today_str()
    today_pnl = sum(t['pnl'] for t in state['trades']
                    if t.get('status')=='closed' and t['symbol']==symbol
                    and t.get('closed_date')==today)
    d['today_pnl'] = today_pnl

    trades = []
    for t in reversed(state['trades']):
        if t['symbol'] != symbol: continue
        trades.append({
            'side'         : t['side'],
            'pnl'          : t['pnl'],
            'entry'        : t.get('entry',''),
            'exit'         : t.get('exit',''),
            'closed'       : t.get('closed',''),
            'reason'       : t.get('reason',''),
            'exchange_label': EXCHANGE_LABELS.get(t.get('exchange',''), t.get('exchange','')),
        })
    return render_template_string(COIN_HTML,
        coin=display_name(symbol), symbol=symbol,
        stats=type('S',(),d)(), trades=trades,
        theme=current_theme())

@app.route('/data')
def data_center():
    a = _advanced_stats()
    eq_bars = []
    if a['equity_curve']:
        max_abs = max(abs(v) for v in a['equity_curve']) or 1
        for v in a['equity_curve']:
            eq_bars.append({'val':v,'pct':max(2,round(abs(v)/max_abs*100))})

    daily = _daily_pnl_series(14)
    max_abs_day = max((abs(d['pnl']) for d in daily), default=1) or 1
    for d in daily:
        d['bar_pct'] = min(100, round(abs(d['pnl'])/max_abs_day*100))

    ss = _symbol_stats()
    ranked = sorted(ss.items(), key=lambda x:x[1]['total_pnl'], reverse=True)
    gainers = [r for r in ranked if r[1]['total_pnl']>0][:10]
    losers  = [r for r in ranked if r[1]['total_pnl']<0][-10:][::-1]
    max_gain = max((d['total_pnl'] for _,d in gainers), default=1) or 1
    max_loss = max((abs(d['total_pnl']) for _,d in losers), default=1) or 1

    top_gainers=[{'symbol':sym,'name':display_name(sym),'pnl':d['total_pnl'],
                  'bar_pct':min(100,round(d['total_pnl']/max_gain*100))} for sym,d in gainers]
    top_losers=[{'symbol':sym,'name':display_name(sym),'pnl':d['total_pnl'],
                 'bar_pct':min(100,round(abs(d['total_pnl'])/max_loss*100))} for sym,d in losers]

    return render_template_string(DATA_HTML,
        a=type('A',(),a)(), eq_bars=eq_bars, daily_pnl=daily,
        top_gainers=top_gainers, top_losers=top_losers,
        theme=current_theme())

@app.route('/close/<ex>/<symbol>', methods=['POST'])
def close_route(ex, symbol):
    symbol = symbol.upper()
    key = f"{ex}:{symbol}"
    pos = state['open_positions'].get(key)
    if pos and not pos.get('pending'):
        try:
            k, sec, pp = _get_creds(ex)
            ok, err = close_position_market(ex, symbol, pos, k, sec, pp)
            if not ok:
                log.info(f"Manual close failed {key}: {err}")
                _send_tg_admin(f"⚠️ Manual close FAILED for {display_name(symbol)} [{EXCHANGE_LABELS.get(ex, ex)}]: {err}")
            else:
                time.sleep(3)
                _cleanup_leftovers(ex, symbol, k, sec, pp)
                info = None
                try: info = _realized_close_info(ex, symbol, pos, k, sec, pp)
                except Exception as e: log.info(f"manual close info: {e}")
                if info:
                    _record_close(ex, symbol, info['exit'], 'manual_close', info['pnl'], info.get('entry'), 'exchange')
                else:
                    _record_close(ex, symbol, _ex_price(ex, symbol), 'manual_close')
        except Exception as e:
            log.info(f"Manual close error: {e}")
    return redirect('/')

@app.route('/api/state')
def api_state():
    ov = _overall_stats()
    return jsonify({
        'signal_count'   : state['signal_count'],
        'open_positions' : len(state['open_positions']),
        'total_pnl'      : state['total_pnl'],
        'wins'           : ov['wins'],
        'losses'         : ov['losses'],
        'last_signal'    : state['last_signal'],
        'exchange_status': state['exchange_status'],
    })

@app.route('/contact')
def contact_page():
    if not is_configured(): return redirect('/setup')
    if not license_check():
        return redirect('/')
    contacts = _fetch_contact_info()
    return render_template_string(CONTACT_HTML,
        contacts=contacts,
        theme=current_theme())

@app.errorhandler(Exception)
def _handle_any_error(e):
    """A bug in one page must never look like a dead bot: log the full traceback
    (so support can see it in `viewg`) and show a readable page with a retry link."""
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException): return e
    log.info("Dashboard error on %s: %s\n%s" % (request.path, e, traceback.format_exc()))
    return ("<html><body style='font-family:sans-serif;background:#111;color:#eee;padding:24px'>"
            "<h3>⚠️ Something went wrong loading this page</h3>"
            "<p>Your bot is still running and trading normally. "
            "Please <a style='color:#6cf' href='/'>reload</a>. "
            "If it keeps happening, send support your <code>viewg</code> log.</p>"
            f"<p style='color:#888;font-size:12px'>{type(e).__name__}: {str(e)[:160]}</p>"
            "</body></html>"), 500

def _port_free(port):
    s_ = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s_.bind(('0.0.0.0', port)); return True
    except OSError:
        return False
    finally:
        s_.close()

# ── Main ────────────────────────────────────────────────────
if __name__ == '__main__':
    if is_configured():
        start_bot()
    port = 5000
    if not _port_free(port):
        for alt in (5001, 5002, 5003):
            if _port_free(alt):
                log.info(f"⚠️ Port 5000 is busy (an old copy of the bot is probably still running). "
                         f"Dashboard is on http://localhost:{alt} instead — run `stopg` then `startg` to get back to 5000.")
                port = alt; break
    app.run(host='0.0.0.0', port=port, debug=False, use_reloader=False, threaded=True)

