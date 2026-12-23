"""
sol.lptracker — Orca Whirlpool position tracker for Solana.

Separate stack from vfat-tracker/snuggle-tracker by necessity: no EVM,
no Web3.py, raw Solana JSON-RPC + manual account parsing instead of
ABI calls. See solana_adapter.py for the actual on-chain logic and its
extensive verification notes.

Known gap, on purpose: uncollected/live fee calculation isn't included
yet — a real bug in that math was found but not fully resolved (see
solana_adapter.py's module docstring). Shipping accurate value/range
tracking now rather than holding it back for a fee number that might
be wrong; fees show as "not yet available", not a guessed number.
"""
import os
import time
import json
import fcntl
import base64
import hashlib
import hmac
import logging
import threading
from urllib.parse import urlencode

from flask import Flask, jsonify, request, Response, redirect, make_response
from flask_cors import CORS
from dotenv import load_dotenv

import solana_adapter as sa

load_dotenv()

app = Flask(__name__, static_folder="static")
CORS(app)
logging.basicConfig(level=logging.INFO)

# ── Auth (HTML form + session cookie; Basic Auth still accepted) ───────────
# Password-only gate (username ignored), matching the previous Basic Auth
# check. Browser visitors get an HTML /login page + 30-day signed cookie so
# Chrome/iOS Passwords can autofill; scripts keep using Authorization: Basic.
_PASSWORD = os.environ.get("PASSWORD", "")
_USERNAME = os.environ.get("USERNAME", "")  # optional; when set, form login checks it
_SESSION_COOKIE = "sol_session"
_SESSION_MAX_AGE = 30 * 24 * 60 * 60  # 30 days
_AUTH_PUBLIC_ENDPOINTS = {"login_get", "login_post"}

DEFAULT_WALLET = os.environ.get("DEFAULT_WALLET", "").strip()

HISTORY_DIR = os.environ.get("HISTORY_DIR", "/data")
os.makedirs(HISTORY_DIR, exist_ok=True)
_history_lock = threading.Lock()
SNAPSHOT_INTERVAL = 3600  # 1 hour


def _session_signing_key() -> bytes:
    """HMAC key for the session cookie. Prefer SESSION_SECRET; otherwise
    derive a stable key from PASSWORD so no new env var is required."""
    explicit = os.environ.get("SESSION_SECRET", "")
    if explicit:
        return hashlib.sha256(explicit.encode("utf-8")).digest()
    return hashlib.sha256(b"sol-tracker-session-v1\0" + _PASSWORD.encode("utf-8")).digest()


def _password_ok(password: str) -> bool:
    if not _PASSWORD:
        return True
    return hmac.compare_digest(password or "", _PASSWORD)


def _username_ok(username: str) -> bool:
    """When USERNAME env is unset, any username is accepted (same as the
    old Basic Auth path, which discarded the username). When set, form
    login must match — Basic Auth still only checks the password so
    existing scripts keep working unchanged."""
    if not _USERNAME:
        return True
    return hmac.compare_digest(username or "", _USERNAME)


def _check_basic_auth() -> bool:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(auth[6:]).decode("utf-8")
        _, pw = decoded.split(":", 1)
        return _password_ok(pw)
    except Exception:
        return False


def _sign_session(expiry: int) -> str:
    payload = str(int(expiry))
    sig = hmac.new(_session_signing_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _session_valid(token: str) -> bool:
    if not token or "." not in token:
        return False
    payload, sig = token.rsplit(".", 1)
    expected = hmac.new(
        _session_signing_key(), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return False
    try:
        expiry = int(payload)
    except ValueError:
        return False
    return expiry >= int(time.time())


def _request_is_authenticated() -> bool:
    if _check_basic_auth():
        return True
    return _session_valid(request.cookies.get(_SESSION_COOKIE, ""))


def _wants_html_challenge() -> bool:
    """Browser page loads → redirect to /login. API/JSON clients → 401 JSON.
    Never send WWW-Authenticate: Basic (avoids the native browser popup)."""
    if request.path.startswith("/api/"):
        return False
    accept = (request.headers.get("Accept") or "").lower()
    if "text/html" in accept:
        return True
    if "application/json" in accept:
        return False
    # Default for non-API routes (e.g. `/` with */*): treat as a page load.
    return True


def _safe_next_path(raw: str | None) -> str:
    """Only allow same-origin relative paths (no open redirects)."""
    if not raw or not isinstance(raw, str):
        return "/"
    candidate = raw.strip()
    if not candidate.startswith("/") or candidate.startswith("//"):
        return "/"
    if "://" in candidate or "\\" in candidate or "\n" in candidate or "\r" in candidate:
        return "/"
    return candidate


def _cookie_secure() -> bool:
    if request.is_secure:
        return True
    proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    return proto == "https"


def _unauthorized_response():
    if _wants_html_challenge():
        # Flask's full_path always ends with `?` even with no query string.
        raw_next = request.full_path
        if raw_next.endswith("?"):
            raw_next = raw_next[:-1]
        next_path = _safe_next_path(raw_next or request.path)
        return redirect("/login?" + urlencode({"next": next_path}))
    return jsonify({"error": "Unauthorized"}), 401


@app.before_request
def require_auth():
    if not _PASSWORD:
        return
    if request.endpoint in _AUTH_PUBLIC_ENDPOINTS:
        return
    if _request_is_authenticated():
        return
    return _unauthorized_response()


_LOGIN_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Sign in · Solana Tracker</title>
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><rect width='32' height='32' rx='6' fill='%230a0d12'/><text y='24' x='4' font-size='22' fill='%2314f195'>&#9670;</text></svg>">
<style>
  :root {{
    --bg: #0a0d12; --surface: #0f1318; --border: #1d2330; --border2: #2a3142;
    --text: #e8ecf1; --muted: #7a8899; --green: #14f195;
    --red: #f4545c; --red-dim: rgba(244,84,92,0.12); --purple: #9945ff;
    --mono: 'IBM Plex Mono', 'SF Mono', Consolas, monospace;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
    background: radial-gradient(ellipse 80% 60% at 50% -10%, #1a1028 0%, var(--bg) 55%);
    color: var(--text); font-family: var(--mono); padding: 24px;
  }}
  .login {{
    width: 100%; max-width: 420px; background: var(--surface);
    border: 1px solid var(--border); border-radius: 12px; padding: 36px 32px 32px;
  }}
  .brand {{ font-size: 22px; font-weight: 600; margin-bottom: 6px; }}
  .brand span {{ color: var(--green); }}
  .sub {{ color: var(--muted); font-size: 14px; margin-bottom: 28px; line-height: 1.45; }}
  label {{ display: block; font-size: 13px; color: var(--muted); text-transform: uppercase;
    letter-spacing: 0.06em; margin-bottom: 8px; }}
  input {{
    width: 100%; background: var(--bg); border: 1px solid var(--border2); color: var(--text);
    font-family: var(--mono); font-size: 18px; padding: 14px 16px; border-radius: 8px;
    margin-bottom: 20px;
  }}
  input:focus {{ outline: none; border-color: var(--purple); }}
  button {{
    width: 100%; background: var(--purple); color: #fff; border: none; font-family: var(--mono);
    font-size: 16px; font-weight: 600; padding: 14px 16px; border-radius: 8px; cursor: pointer;
  }}
  button:hover {{ filter: brightness(1.08); }}
  .error {{
    background: var(--red-dim); border: 1px solid rgba(244,84,92,0.35); color: var(--red);
    border-radius: 8px; padding: 12px 14px; font-size: 14px; margin-bottom: 20px;
  }}
</style>
</head>
<body>
  <div class="login">
    <div class="brand"><span>◈</span> Solana Tracker</div>
    <div class="sub">Sign in to continue. Saved passwords autofill on this page.</div>
    {error_html}
    <form method="POST" action="/login" autocomplete="on">
      <input type="hidden" name="next" value="{next_path}">
      <label for="username">Username</label>
      <input id="username" name="username" type="text" autocomplete="username"
             autocapitalize="off" autocorrect="off" spellcheck="false" required autofocus>
      <label for="password">Password</label>
      <input id="password" name="password" type="password" autocomplete="current-password" required>
      <button type="submit">Sign in</button>
    </form>
  </div>
</body>
</html>
"""


def _render_login_page(next_path: str = "/", error: str | None = None) -> Response:
    error_html = f'<div class="error" role="alert">{error}</div>' if error else ""
    # Escape for HTML attribute / body — next_path is already validated.
    safe_next = (
        next_path.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    html = _LOGIN_PAGE.format(error_html=error_html, next_path=safe_next)
    return Response(html, 200, {"Content-Type": "text/html; charset=utf-8"})


@app.route("/login", methods=["GET"])
def login_get():
    next_path = _safe_next_path(request.args.get("next"))
    if _PASSWORD and _request_is_authenticated():
        return redirect(next_path)
    return _render_login_page(next_path=next_path)


@app.route("/login", methods=["POST"])
def login_post():
    next_path = _safe_next_path(request.form.get("next") or request.args.get("next"))
    if not _PASSWORD:
        return redirect(next_path)

    username = request.form.get("username", "")
    password = request.form.get("password", "")
    if not (_username_ok(username) and _password_ok(password)):
        return _render_login_page(next_path=next_path, error="Invalid username or password.")

    expiry = int(time.time()) + _SESSION_MAX_AGE
    resp = make_response(redirect(next_path))
    resp.set_cookie(
        _SESSION_COOKIE,
        _sign_session(expiry),
        max_age=_SESSION_MAX_AGE,
        expires=expiry,
        httponly=True,
        samesite="Lax",
        secure=_cookie_secure(),
        path="/",
    )
    return resp


def _read_json_locked(path: str, default):
    try:
        with open(path, "r") as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            try:
                return json.load(f)
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _write_json_locked(path: str, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            json.dump(data, f)
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _history_file_path(name: str) -> str:
    return os.path.join(HISTORY_DIR, f"history_{name}.json")


def _closed_positions_file_path() -> str:
    return os.path.join(HISTORY_DIR, "closed_positions.json")


def _known_positions_file_path() -> str:
    return os.path.join(HISTORY_DIR, "known_positions.json")


def append_history_snapshot(name: str, snapshot: dict):
    path = _history_file_path(name)
    with _history_lock:
        history = _read_json_locked(path, [])
        history.append(snapshot)
        _write_json_locked(path, history)


def load_history(name: str) -> list:
    return _read_json_locked(_history_file_path(name), [])


# ── GeckoTerminal pricing (Solana network) ──────────────────────────────
import requests

_GECKOTERMINAL_TOKEN_PRICE_URL = "https://api.geckoterminal.com/api/v2/simple/networks/solana/token_price/{}"


def get_token_prices_usd(addresses: list) -> dict:
    """Solana addresses are base58 and case-sensitive — unlike Ethereum's
    case-insensitive hex addresses, lowercasing here corrupts them into a
    different, nonexistent string. Confirmed directly: this exact bug
    (copied from the EVM trackers' pattern) was why pricing silently
    returned nothing — the raw API call works perfectly with correct
    casing preserved throughout."""
    if not addresses:
        return {}
    unique = sorted(set(addresses))
    url = _GECKOTERMINAL_TOKEN_PRICE_URL.format(",".join(unique))
    try:
        resp = requests.get(url, timeout=8)
        resp.raise_for_status()
        data = resp.json()
        token_prices = data.get("data", {}).get("attributes", {}).get("token_prices", {})
        return {addr: float(price) for addr, price in token_prices.items()}
    except Exception as e:
        app.logger.warning("GeckoTerminal price fetch failed: %s", e)
        return {}


def enrich_with_usd(positions: list) -> list:
    all_addresses = []
    for p in positions:
        all_addresses.append(p["token0"]["address"])
        all_addresses.append(p["token1"]["address"])
    prices = get_token_prices_usd(all_addresses)

    for p in positions:
        price0 = prices.get(p["token0"]["address"])
        price1 = prices.get(p["token1"]["address"])
        position_value_usd = None
        if price0 is not None and price1 is not None:
            position_value_usd = p["amount0"] * price0 + p["amount1"] * price1
        p["position_value_usd"] = position_value_usd

        fees_usd = None
        if p.get("fees_available") and price0 is not None and price1 is not None:
            fees_usd = p["uncollected_fees0"] * price0 + p["uncollected_fees1"] * price1
        p["uncollected_fees_usd"] = fees_usd

        # Range-bar support fields, same convention as vfat-tracker.
        cp, pl, pu = p.get("current_price"), p.get("price_lower"), p.get("price_upper")
        pct_from_lower = pct_from_upper = None
        if cp and pl is not None and pu is not None and cp > 0:
            pct_from_lower = (cp - pl) / cp * 100.0
            pct_from_upper = (pu - cp) / cp * 100.0
        p["pct_from_lower"] = pct_from_lower
        p["pct_from_upper"] = pct_from_upper

        if pl and pu and pl > 0:
            p["range_width_pct"] = (pu - pl) / pl * 100.0
        else:
            p["range_width_pct"] = None
    return positions


def compute_portfolio_summary(positions: list) -> dict:
    total_value_usd = sum(p["position_value_usd"] for p in positions if p["position_value_usd"] is not None)
    return {
        "total_value_usd": total_value_usd,
        "position_count": len(positions),
        "out_of_range_count": sum(1 for p in positions if not p["in_range"]),
    }


# ── Fetch all positions for a wallet ────────────────────────────────────
_cache = {}
_stale_cache = {}
CACHE_TTL = 90


def fetch_all_positions(wallet: str):
    discovered = sa.discover_orca_position_mints(wallet)
    positions = []
    for d in discovered:
        try:
            p = sa.fetch_orca_position(d["mint"])
            positions.append(p)
        except Exception as e:
            app.logger.warning("Failed to fetch position %s: %s", d["mint"], e)
    return positions


def attach_estimated_apr(positions: list) -> list:
    """Instant APR estimate from current pool activity — same approach
    as vfat-tracker tonight: most recent day's volume × fee rate × your
    share of the pool's active liquidity. Doesn't need history/baseline
    tracking, unlike a true 'since deposited' APR."""
    volume_cache = {}
    for p in positions:
        if not p["in_range"]:
            p["estimated_apr_pct"] = 0.0
            continue
        if not p.get("pool_liquidity") or not p.get("position_value_usd"):
            p["estimated_apr_pct"] = None
            continue

        pool_addr = p["whirlpool_address"]
        if pool_addr not in volume_cache:
            try:
                # Reuse the SAME cached get_pool_volume_usd() the volume
                # bars use (defined below), not a separate uncached
                # call — this was the actual bug: every position load
                # hit GeckoTerminal fresh for the APR estimate
                # specifically, unlike vfat-tracker's version which
                # already shared its cache. Confirmed as the cause
                # directly (real position showed '—' for estimated APR
                # while the cached volume-bar chart, a separate call,
                # loaded fine).
                candles = get_pool_volume_usd(pool_addr, 1)
                volume_cache[pool_addr] = candles[-1]["volume_usd"] if candles else None
            except Exception as e:
                app.logger.warning("Pool volume fetch failed for estimated APR (%s): %s", pool_addr, e)
                volume_cache[pool_addr] = None

        daily_volume_usd = volume_cache[pool_addr]
        if daily_volume_usd is None:
            p["estimated_apr_pct"] = None
            continue

        fee_fraction = p["fee_tier"] / 1_000_000
        daily_pool_fees_usd = daily_volume_usd * fee_fraction
        share = p["liquidity"] / p["pool_liquidity"]
        your_daily_fees_usd = daily_pool_fees_usd * share
        p["estimated_apr_pct"] = (your_daily_fees_usd / p["position_value_usd"]) * 365 * 100
    return positions


def capture_snapshot():
    """Runs hourly. Records a baseline (value + uncollected-fees, both
    USD) for any position that doesn't have one yet — same self-healing
    approach as vfat-tracker: never overwrites an existing baseline,
    and resets it on a detected deposit/withdrawal (liquidity change)
    so P&L doesn't count your own capital moves as gains or losses."""
    if not DEFAULT_WALLET:
        return
    try:
        positions = fetch_all_positions(DEFAULT_WALLET)
        positions = enrich_with_usd(positions)
    except Exception as e:
        app.logger.warning("Snapshot capture failed: %s", e)
        return

    now = time.time()
    with _history_lock:
        known = _read_json_locked(_known_positions_file_path(), {})
        current_keys = {p["position_mint"] for p in positions}
        closed_now = [k for k in known if k not in current_keys]

        if closed_now:
            closed_list = _read_json_locked(_closed_positions_file_path(), [])
            for key in closed_now:
                last_known = known[key]
                closed_list.append({
                    "key": key,
                    "pool": last_known.get("pool"),
                    "closed_at": now,
                    "last_value_usd": last_known.get("last_value_usd"),
                })
                _append_closed_marker(key, now)
            _write_json_locked(_closed_positions_file_path(), closed_list)

        for p in positions:
            key = p["position_mint"]
            prior = known.get(key, {})
            baseline_value_usd = prior.get("baseline_value_usd")
            baseline_fees_usd = prior.get("baseline_fees_usd")
            baseline_ts = prior.get("baseline_ts")

            prior_liquidity = prior.get("last_liquidity")
            liquidity_changed = prior_liquidity is not None and p["liquidity"] != prior_liquidity

            if (baseline_value_usd is None or liquidity_changed) and p["position_value_usd"] is not None:
                baseline_value_usd = p["position_value_usd"]
                baseline_fees_usd = p["uncollected_fees_usd"] or 0.0
                baseline_ts = now
            known[key] = {
                "pool": f"{p['token0']['symbol']}/{p['token1']['symbol']}",
                "whirlpool_address": p["whirlpool_address"],
                "last_liquidity": p["liquidity"],
                "baseline_value_usd": baseline_value_usd,
                "baseline_fees_usd": baseline_fees_usd,
                "baseline_ts": baseline_ts,
                "last_value_usd": p["position_value_usd"],
                "last_seen": now,
            }
        _write_json_locked(_known_positions_file_path(), known)

    portfolio = compute_portfolio_summary(positions)
    append_history_snapshot("portfolio", {
        "ts": now,
        "total_value_usd": portfolio["total_value_usd"],
        "position_count": portfolio["position_count"],
        "out_of_range_count": portfolio["out_of_range_count"],
    })

    for p in positions:
        append_history_snapshot(f"pos_{p['position_mint']}", {
            "ts": now,
            "value_usd": p["position_value_usd"],
            "fees_usd": p["uncollected_fees_usd"],
            "in_range": p["in_range"],
        })


def _append_closed_marker(key: str, ts: float):
    path = _history_file_path(f"pos_{key}")
    history = _read_json_locked(path, [])
    history.append({"ts": ts, "key": key, "closed": True})
    _write_json_locked(path, history)


def _snapshot_loop():
    while True:
        try:
            capture_snapshot()
        except Exception as e:
            app.logger.error("Snapshot loop error: %s", e)
        time.sleep(SNAPSHOT_INTERVAL)


def attach_pnl_and_apr(positions: list) -> list:
    """Same approach as vfat-tracker: P&L and APR are 'since we started
    tracking,' not true lifetime figures (no cumulative-fee counter
    exists on-chain for a raw position). Read-only — the background
    snapshot loop is the sole writer of known_positions.json."""
    known = _read_json_locked(_known_positions_file_path(), {})
    now = time.time()
    for p in positions:
        entry = known.get(p["position_mint"])
        baseline_value = entry.get("baseline_value_usd") if entry else None
        baseline_fees = entry.get("baseline_fees_usd") if entry else None
        baseline_ts = entry.get("baseline_ts") if entry else None

        pnl_usd = pnl_pct = apr_pct = None
        if baseline_value is not None and baseline_value > 0 and p["position_value_usd"] is not None:
            pnl_usd = p["position_value_usd"] - baseline_value
            pnl_pct = pnl_usd / baseline_value * 100.0

        if not p["in_range"]:
            apr_pct = 0.0
        elif (baseline_fees is not None and baseline_ts is not None
                and p["uncollected_fees_usd"] is not None and p["position_value_usd"]):
            days_tracked = (now - baseline_ts) / 86400.0
            fees_earned = max(0.0, p["uncollected_fees_usd"] - baseline_fees)
            if days_tracked > 0.5 and p["position_value_usd"] > 0:
                apr_pct = fees_earned / p["position_value_usd"] * (365.0 / days_tracked) * 100.0

        p["baseline_value_usd"] = baseline_value
        p["pnl_usd"] = pnl_usd
        p["pnl_pct"] = pnl_pct
        p["apr_pct"] = apr_pct
    return positions


@app.route("/")
def index():
    return app.send_static_file("index.html")


@app.route("/api/positions")
def api_positions():
    wallet = request.args.get("wallet", "").strip() or DEFAULT_WALLET
    if not wallet:
        return jsonify({"error": "No wallet specified and no default wallet configured"}), 400

    cache_key = f"positions:{wallet}"
    bust = request.args.get("bust", "0") == "1"
    cached = _cache.get(cache_key)
    if not bust and cached and time.time() - cached["fetched_at"] < CACHE_TTL:
        return jsonify({**cached, "cached": True})

    try:
        positions = fetch_all_positions(wallet)
        positions = enrich_with_usd(positions)
        positions = attach_estimated_apr(positions)
        positions = attach_pnl_and_apr(positions)
    except Exception as e:
        app.logger.error("Position fetch failed for %s: %s", wallet, e)
        stale = _stale_cache.get(cache_key)
        if stale:
            return jsonify({**stale, "cached": True, "stale": True})
        return jsonify({"error": str(e)}), 500

    portfolio = compute_portfolio_summary(positions)
    result = {
        "positions": positions,
        "portfolio": portfolio,
        "fetched_at": time.time(),
    }
    _cache[cache_key] = result
    _stale_cache[cache_key] = result
    return jsonify({**result, "cached": False})


@app.route("/api/health")
def health():
    return jsonify({"ok": True})


_RANGE_TO_SECONDS = {"7d": 7 * 86400, "30d": 30 * 86400, "90d": 90 * 86400, "all": None}
_VOLUME_RANGE_DAYS = {"7d": 7, "30d": 30, "60d": 60, "90d": 90, "180d": 180}
_POOL_VOLUME_CACHE = {}
_POOL_VOLUME_CACHE_TTL = 1800


def get_pool_volume_usd(pool_address: str, days: int) -> list:
    cache_key = f"{pool_address}:{days}"
    cached = _POOL_VOLUME_CACHE.get(cache_key)
    if cached and time.time() - cached["fetched_at"] < _POOL_VOLUME_CACHE_TTL:
        return cached["candles"]
    candles = sa.get_pool_volume_candles(pool_address, days)
    _POOL_VOLUME_CACHE[cache_key] = {"candles": candles, "fetched_at": time.time()}
    return candles


@app.route("/api/history")
def api_history():
    range_key = request.args.get("range", "30d")
    if range_key not in _RANGE_TO_SECONDS:
        return jsonify({"error": "range must be one of: 7d, 30d, 90d, all"}), 400
    history = load_history("portfolio")
    window_seconds = _RANGE_TO_SECONDS[range_key]
    if window_seconds is not None:
        cutoff = time.time() - window_seconds
        history = [s for s in history if s["ts"] >= cutoff]
    return jsonify({"snapshots": history, "range": range_key})


@app.route("/api/history/<mint>")
def api_position_history(mint):
    range_key = request.args.get("range", "30d")
    if range_key not in _RANGE_TO_SECONDS:
        return jsonify({"error": "range must be one of: 7d, 30d, 90d, all"}), 400
    history = load_history(f"pos_{mint}")
    window_seconds = _RANGE_TO_SECONDS[range_key]
    if window_seconds is not None:
        cutoff = time.time() - window_seconds
        history = [s for s in history if s["ts"] >= cutoff]
    return jsonify({"snapshots": history, "range": range_key, "mint": mint})


@app.route("/api/closed")
def api_closed_positions():
    closed = _read_json_locked(_closed_positions_file_path(), [])
    closed_sorted = sorted(closed, key=lambda c: c["closed_at"], reverse=True)
    return jsonify({"closed": closed_sorted})


@app.route("/api/pool-volume/<mint>")
def api_pool_volume(mint):
    range_key = request.args.get("range", "30d")
    if range_key not in _VOLUME_RANGE_DAYS:
        return jsonify({"error": "range must be one of: 7d, 30d, 60d, 90d, 180d"}), 400

    known = _read_json_locked(_known_positions_file_path(), {})
    entry = known.get(mint)
    pool_address = entry.get("whirlpool_address") if entry else None
    if not pool_address:
        return jsonify({"error": "Pool address not yet known for this position — "
                                  "check back after the next snapshot cycle."}), 404
    try:
        candles = get_pool_volume_usd(pool_address, _VOLUME_RANGE_DAYS[range_key])
    except Exception as e:
        app.logger.warning("Pool volume fetch failed for %s: %s", pool_address, e)
        return jsonify({"error": "Volume data unavailable right now"}), 502
    return jsonify({"candles": candles, "range": range_key, "mint": mint})


_snapshot_thread = threading.Thread(target=_snapshot_loop, daemon=True)
_snapshot_thread.start()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), debug=True)
