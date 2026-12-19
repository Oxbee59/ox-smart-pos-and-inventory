import re
from flask import Flask, render_template, request, redirect, url_for, jsonify, send_file, session
from functools import wraps
from services.product_service import get_all_products as get_all_products_service
import os
import uuid
import threading
from flask import send_from_directory
from google import genai

# ---------- IMPORT PURCHASE SERVICES ----------
from services.purchase_service import (
    add_purchase,
    get_all_purchases,
    get_purchases_by_date_range,
    get_product_suggestions,
    get_category_suggestions,
    update_product,
    get_batch_update_history,   # <-- ADD THIS
    search_products_by_name_or_brand   # <-- ADD THIS
)

# ---------- IMPORT DASHBOARD SERVICES ----------
from services.dashboard_service import (
    get_today_sales,
    get_today_profit,
    get_total_products,
    get_low_stock_products,
    get_top_products,
    get_sales_history,
    get_total_batches
)

# ---------- IMPORT PRODUCT DELETION SERVICES ----------
from services.product_service import (
    delete_product_keep_history,
    delete_product_clean_all,
    delete_batch,
    delete_batch_clean_all
)

# ---------- IMPORT SALES SERVICES ----------
from services.sales_service import (
    get_products_for_sale,
    get_batches_for_product,
    get_batch_by_id,
    create_multi_sale,
    update_product_stock,
    import_sale_bulk
)

# ---------- IMPORT RECEIPT SERVICE ----------
from services.receipt_service import generate_receipt_multi

# ---------- IMPORT AUTH SERVICES ----------
from services.auth_service import (
    login_user,
    create_user,
    admin_exists,
    count_admins,
    get_all_users,
    update_user_role,
    delete_user,
    logout_user,
    get_user_by_id,
    is_protected_user,
    get_user_logs,
    update_user_password  # ← ADD THIS
)

# ---------- IMPORT ARCHIVE SERVICES ----------
from services.product_service import get_deleted_products, restore_archive

# ---------- DATABASE CONNECTION ----------
from database.db import get_connection
try:
    from database.db import DATABASE_URL
except ImportError:
    DATABASE_URL = os.getenv("DATABASE_URL")

# ---------- PDF GENERATION ----------
import io
from datetime import datetime, date, timedelta, timezone
from reportlab.lib.pagesizes import landscape, A4
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib import colors
from reportlab.lib.units import cm

# ---------- DATE PARSING HELPERS (for sales import) ----------
try:
    from dateutil import parser as date_parser
    HAS_DATEUTIL = True
except ImportError:
    HAS_DATEUTIL = False

def parse_date_cell(value):
    """
    Parse an Excel/CSV cell into a datetime.

    Handles:
      - datetime / date objects (openpyxl)
      - Excel serial numbers
      - ISO 8601 (T-separator or space-separator) — tried FIRST
      - common DD/MM/YYYY and MM/DD/YYYY string formats
      - dateutil fallback (auto-detect; NO forced dayfirst, so ISO is respected)

    Returns a datetime or None.
    """
    if value is None:
        return None

    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time())

    # Excel serial number
    if isinstance(value, (int, float)):
        try:
            dt = datetime(1899, 12, 30) + timedelta(days=float(value))
            if 2000 <= dt.year <= 2050:
                return dt
        except Exception:
            pass
        return None

    s = str(value).strip()
    if not s:
        return None

    # ── 1. ISO 8601 native (Python 3.7+) ──
    #     Handles 'YYYY-MM-DDTHH:MM:SS', 'YYYY-MM-DD HH:MM:SS', 'YYYY-MM-DD'
    for candidate in (s, s[:19], s[:10]):
        try:
            dt = datetime.fromisoformat(candidate)
            if 2000 <= dt.year <= 2050:
                return dt
        except (ValueError, TypeError):
            continue

    # ── 2. Explicit strptime — YEAR-FIRST formats before day-first ──
    date_formats = [
        '%Y-%m-%d',
        '%Y/%m/%d',
        '%Y%m%d',
        '%d/%m/%Y',
        '%d/%m/%y',
        '%d-%m-%Y',
        '%d-%m-%y',
        '%d.%m.%Y',
        '%d.%m.%y',
        '%d %b %Y',
        '%d %B %Y',
        '%d/%m/%Y %H:%M:%S',
        '%d-%m-%Y %H:%M:%S',
        '%m/%d/%Y',
        '%m/%d/%y',
        '%m-%d-%Y',
        '%m-%d-%y',
        '%b %d, %Y',
        '%B %d, %Y',
    ]
    for fmt in date_formats:
        try:
            dt = datetime.strptime(s, fmt)
            if 2000 <= dt.year <= 2050:
                return dt
        except (ValueError, TypeError):
            continue

    # ── 3. dateutil — NO dayfirst. Let ISO stay ISO, else auto-detect ──
    if HAS_DATEUTIL:
        try:
            dt = date_parser.parse(s, fuzzy=False)
            if 2000 <= dt.year <= 2050:
                return dt
        except Exception:
            pass

    return None


# ===================== CREATE APP =====================
# ===================== CREATE APP =====================
# ===================== CREATE APP =====================
app = Flask(__name__)
# ALL_WRITE_SITES_NOTIFY_V1
app.secret_key = os.getenv("SECRET_KEY", "temporary-dev-key")

# ✅ App version / environment — exposed to templates + /settings page
app.config['APP_VERSION'] = '10.5.6'  # v10.5.6 — Landing page + offline-first release

# ============================================================
#  GEMINI AI CLIENT
#  Initialized once at import time. Reads GEMINI_API_KEY from
#  the environment (already set on Render).
#  If the key is missing the app still boots; /api/ai/chat
#  just returns a graceful "AI not configured" error.
# ============================================================
try:
    _gemini_key = os.getenv("GEMINI_API_KEY")
    if not _gemini_key:
        raise RuntimeError("GEMINI_API_KEY is not set in the environment")
    ai_client = genai.Client(api_key=_gemini_key)
    print("✅ Gemini AI client initialized.")
except Exception as _ai_err:
    print(f"⚠️  Gemini AI client failed to initialize: {_ai_err}")
    ai_client = None
# Pre-compute production flag now; will be re-affirmed below when
# IS_PRODUCTION is resolved. Default is 'development'.
app.config['APP_ENV'] = 'production' if (os.getenv("FLASK_ENV") == "production" or os.getenv("RENDER")) else 'development'

# ✅ Session lifetime (24h) - aligned with _enforce_session_expiry
from datetime import timedelta
app.permanent_session_lifetime = timedelta(hours=24)
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=24)
app.config['SESSION_COOKIE_HTTPONLY'] = True

# ✅ Auto-detect production (Render) vs local dev
IS_PRODUCTION = os.getenv("FLASK_ENV") == "production" or os.getenv("RENDER")
app.config['SESSION_COOKIE_SAMESITE'] = 'None' if IS_PRODUCTION else 'Lax'
app.config['SESSION_COOKIE_SECURE'] = True if IS_PRODUCTION else False

# ============================================================
#  CORS + BEARER TOKEN AUTH
#  Added for the bundled APK shell, which lives at
#  https://localhost and cannot reliably send cross-origin
#  session cookies in Android WebView.
# ============================================================
import secrets
from datetime import datetime, timezone

# In-memory token store. Survives until process restart.
# Move to a Postgres table later if you want tokens to outlive deploys.
_API_TOKENS = {}
_TOKEN_TTL = timedelta(hours=24)  # SESSION_TTL_V1 — offline shell

_ALLOWED_CORS_ORIGINS = {
    'https://localhost',
    'capacitor://localhost',
    'http://localhost',
    'https://ox-smart-pos-release-version.onrender.com',
    # Local dev origins — lets the browser-served shell talk to the
    # local Flask server when testing /offline/ at 127.0.0.1:5000.
    'http://127.0.0.1:5000',
    'http://127.0.0.1:8000',
    'http://localhost:5000',
    'http://localhost:8000',
}


@app.before_request
def _handle_cors_preflight():
    if request.method == 'OPTIONS':
        return ('', 204)


@app.after_request
def _add_cors_headers(response):
    origin = request.headers.get('Origin', '')
    if origin in _ALLOWED_CORS_ORIGINS:
        response.headers['Access-Control-Allow-Origin'] = origin
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS, HEAD'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, X-Requested-With'
        response.headers['Access-Control-Max-Age'] = '86400'
    return response


@app.before_request
def _check_bearer_token():
    """If a valid bearer token is present, populate session from it so all
    existing @login_required endpoints work unchanged."""
    if 'user_id' in session:
        return
    auth = request.headers.get('Authorization', '')
    if not auth.startswith('Bearer '):
        return
    token = auth[7:].strip()
    data = _API_TOKENS.get(token)
    if not data:
        return
    if data['expires_at'] < datetime.now(timezone.utc):
        _API_TOKENS.pop(token, None)
        return
    session['user_id'] = data['user_id']
    session['username'] = data['username']
    session['role'] = data['role']
    session.permanent = True


@app.route('/api/auth/login-token', methods=['POST'])
def api_auth_login_token():
    """Same credentials as /api/auth/login, but returns a bearer token.
    Used by the bundled APK shell."""
    data = request.json or {}
    username = data.get('username')
    password = data.get('password')
    if not username or not password:
        return jsonify({'success': False, 'error': 'Missing credentials'}), 400

    ip_address = request.headers.get('X-Forwarded-For', request.remote_addr)
    user_agent = request.headers.get('User-Agent')

    user = login_user(username, password, ip_address, user_agent)
    if not user:
        return jsonify({'success': False, 'error': 'Invalid credentials'}), 401

    token = secrets.token_urlsafe(32)
    _API_TOKENS[token] = {
        'user_id': user['id'],
        'username': user['username'],
        'role': user['role'],
        'expires_at': datetime.now(timezone.utc) + _TOKEN_TTL,
    }
    return jsonify({
        'success': True,
        'token': token,
        'user': user,
        'expires_in': int(_TOKEN_TTL.total_seconds()),
    })


@app.route('/api/auth/revoke-token', methods=['POST'])
def api_auth_revoke_token():
    auth = request.headers.get('Authorization', '')
    if auth.startswith('Bearer '):
        _API_TOKENS.pop(auth[7:].strip(), None)
    return jsonify({'success': True})

@app.route('/api/auth/shell-token', methods=['POST'])
def api_auth_shell_token():
    """SHELL_TOKEN_ENDPOINT_V1 — mint a bearer token from an existing
    cookie session. Used by the shell's auto-login when arriving from
    the web sidebar's "Offline" link."""
    if 'user_id' not in session:
        return jsonify({'success': False, 'error': 'Not logged in'}), 401
    token = secrets.token_urlsafe(32)
    _API_TOKENS[token] = {
        'user_id': session.get('user_id'),
        'username': session.get('username'),
        'role': session.get('role'),
        'expires_at': datetime.now(timezone.utc) + _TOKEN_TTL,
    }
    return jsonify({
        'success': True,
        'token': token,
        'user': {
            'id': session.get('user_id'),
            'username': session.get('username'),
            'role': session.get('role'),
        },
        'expires_in': int(_TOKEN_TTL.total_seconds()),
    })

# SESSION_TTL_V1 — enforce absolute session expiry on every request.
# Runs after bearer-token resolution so shell tokens are unaffected
# (they carry their own expires_at in _API_TOKENS).
@app.before_request
def _enforce_session_expiry():
    if 'user_id' not in session:
        return
    exp = session.get('expires_at')
    if not exp:
        return  # legacy session without the field — leave alone
    try:
        exp_dt = datetime.fromisoformat(exp)
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) >= exp_dt:
            session.clear()
            if request.path.startswith('/api/'):
                return jsonify({'error': 'Session expired'}), 401
            return redirect('/login?expired=1')
    except Exception:
        pass


@app.route('/sw.js')
def service_worker():
    resp = send_from_directory('static', 'sw.js')
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    resp.headers['Service-Worker-Allowed'] = '/'
    return resp

# ===================== CLAIM SERVICES (imported after app created) =====================
from services.claim_service import (
    create_claim,
    get_all_claims,
    get_claims_by_product,
    get_claim_by_id,
    update_claim,
    delete_claim,
    resolve_claim,
    search_products_for_claims,
    get_product_batches_for_claim
)

# ===================== LICENSE / TRIAL SYSTEM =====================
import json
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LICENSE_FILE = os.path.join(BASE_DIR, "license.json")
TRIAL_DAYS = 3
MASTER_KEY = "OXSMART-1234-KEY"

# ===================== TRIAL END TIME =====================
def get_trial_end_time():
    now = datetime.now()
    tomorrow = now + timedelta(days=1)
    end_time = datetime(tomorrow.year, tomorrow.month, tomorrow.day, 5, 0, 0)
    return end_time

# ===================== IMPORT JOB TRACKING =====================
def init_import_jobs_table():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS import_jobs (
            job_id UUID PRIMARY KEY,
            status TEXT NOT NULL,
            total INTEGER DEFAULT 0,
            processed INTEGER DEFAULT 0,
            errors JSONB DEFAULT '[]',
            result JSONB,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    try:
        cursor.execute("ALTER TABLE import_jobs ALTER COLUMN result TYPE JSONB USING result::jsonb")
    except Exception as e:
        pass
    conn.commit()
    conn.close()
    print("✅ import_jobs table ensured.")

def update_job_progress(job_id, **kwargs):
    conn = get_connection()
    cursor = conn.cursor()
    set_parts = []
    params = []
    for key, value in kwargs.items():
        if key in ('errors', 'result'):
            set_parts.append(f"{key} = %s::jsonb")
            params.append(json.dumps(value))
        else:
            set_parts.append(f"{key} = %s")
            params.append(value)
    params.append(job_id)
    query = f"""
        UPDATE import_jobs
        SET {', '.join(set_parts)}, updated_at = CURRENT_TIMESTAMP
        WHERE job_id = %s
    """
    cursor.execute(query, params)
    conn.commit()
    conn.close()

init_import_jobs_table()

# ---------- LICENSE FUNCTIONS ----------
def load_license_data():
    try:
        if os.path.exists(LICENSE_FILE):
            with open(LICENSE_FILE, "r") as f:
                return json.load(f)
    except Exception as e:
        print(f"Error loading license file: {e}")
    return {"trial_start": None, "licensed": False, "key": None}

def save_license_data(data):
    try:
        with open(LICENSE_FILE, "w") as f:
            json.dump(data, f, indent=2)
        return True
    except Exception as e:
        print(f"Error saving license file: {e}")
        return False

def get_trial_start():
    data = load_license_data()
    start = data.get("trial_start")
    if start:
        try:
            return datetime.fromisoformat(start)
        except:
            return None
    return None

def get_trial_end():
    return get_trial_end_time()

def get_remaining_trial():
    data = load_license_data()
    if data.get("licensed", False):
        return None
    
    end = get_trial_end()
    if not end:
        return None
    
    now = datetime.now()
    if now >= end:
        return timedelta(0)
    return end - now

def is_trial_active():
    if load_license_data().get("licensed", False):
        return True
    rem = get_remaining_trial()
    return rem is not None and rem.total_seconds() > 0

# ---------------------- CONTEXT PROCESSOR ----------------------
@app.context_processor
def inject_user():
    if 'user_id' in session:
        return {
            'current_user': {
                'username': session.get('username'),
                'role': session.get('role')
            }
        }
    return {'current_user': None}

# ---------------------- LOGIN REQUIRED DECORATOR ----------------------
def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            if request.path.startswith('/api/'):
                return jsonify({'error': 'Unauthorized', 'message': 'Please log in'}), 401
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function

def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        if session.get('role') != 'admin':
            return render_template("error.html", message="Admin access required"), 403
        return f(*args, **kwargs)
    return decorated_function

# ===================== PUBLIC ROUTES =====================
@app.route("/landing")
def landing():
    if 'user_id' in session:
        return redirect('/')
    return render_template("landing.html")

@app.route("/login")
def login():
    if request.args.get('logged_out') == '1':
        session.clear()
    # SESSION_TTL_V1 — remember the short-session flag across the login POST.
    # Shell's "Use App Online" opens /?web_session=1day, which redirects here.
    try:
        if (request.args.get('web_session') or '').lower() in ('1day', '24h', 'short'):
            session['web_short_session'] = True
        elif (request.args.get('web_session') or '').lower() in ('0', 'off', 'full'):
            session.pop('web_short_session', None)
    except Exception:
        pass
    if 'user_id' in session:
        return redirect(url_for('dashboard'))
    return render_template("login.html")

@app.route("/signup")
def signup():
    if request.args.get('logged_out') == '1':
        session.clear()
    if 'user_id' in session:
        return redirect(url_for('dashboard'))
    return render_template("signup.html")

# ===================== PROTECTED ROUTES =====================
@app.route("/update")
@login_required
def update_page():
    return render_template("update.html")


@app.route("/")
def dashboard():
    # SESSION_TTL_V1 — if unauthenticated, forward the short-session flag
    # to /login so the 24h window is applied on the subsequent POST.
    if 'user_id' not in session:
        qs = ''
        try:
            ws = request.args.get('web_session')
            if ws:
                qs = '?web_session=' + str(ws)
        except Exception:
            pass
        return redirect('/landing' + qs)
    # Dashboard is admin-only in the sidebar but accessible to any
    # logged-in user via direct URL — keep the existing behavior.
    return render_template("dashboard.html")

@app.route("/products")
@login_required
def products():
    return render_template("products.html")

@app.route("/products/screens")
@login_required
def products_screen():
    return render_template("products_screen.html")

@app.route("/products/add", methods=["POST"])
@login_required
def add_product():
    return redirect(url_for("products"))

# ===================== SALES ROUTES =====================
# ===================== SALES ROUTES =====================
@app.route("/sales")
@login_required
def sales():
    return render_template("sales.html")

@app.route("/sales/screens")
@login_required
def sales_screen():
    return render_template("sales_screen.html")

@app.route("/purchases")
@login_required
def purchases():
    return render_template("purchases.html")

@app.route("/purchases/screens")
@login_required
def purchases_screen():
    return render_template("purchases_screen.html")

@app.route("/analytics")
@login_required
def analytics():
    return render_template("analytics.html")

@app.route("/today-sales")
@login_required
def today_sales():
    return render_template("today_sales.html")

@app.route("/today-sales/screens")
@login_required
def today_sales_screen():
    return render_template("today_sales_screen.html")

@app.route("/archive")
@login_required
def archive():
    return render_template("archive.html")

@app.route("/admin/users")
@admin_required
def admin_users():
    return render_template("admin_users.html")

# ============================================================
#  OFFLINE SHELL  —  serves the bundled APK shell (www/)
#  Public on purpose: the offline shell must load without a session.
#  /offline/  → www/index.html
#  /offline/* → any asset (dexie.min.js, db.js, sync.js, views/…)
# ============================================================
@app.route('/offline')
def offline_root():
    return redirect('/offline/')

@app.route('/offline/')
def offline_shell():
    """
    Serve the shell with the current user's settings + i18n dict
    pre-injected, so it paints translated on first load with no
    client-side fetch and no race condition.
    """
    import json as _json, os as _os

    settings_dict = {}
    i18n_dict = {}

    user_id = session.get('user_id')
    if user_id:
        try:
            from services.settings_service import get_user_settings
            from services.i18n import translations_for
            settings_dict = get_user_settings(user_id) or {}
            lang = settings_dict.get('language', 'en')
            i18n_dict = translations_for(lang) or {}
        except Exception as e:
            import traceback
            traceback.print_exc()
            print(f"⚠️ /offline/ inject failed: {e}")

    here = _os.path.dirname(_os.path.abspath(__file__))
    path = _os.path.join(here, 'www', 'index.html')
    with open(path, 'r', encoding='utf-8') as f:
        html = f.read()

    inject = (
        '<script>\n'
        'window.OX_SERVER_SETTINGS = ' + _json.dumps(settings_dict, ensure_ascii=False) + ';\n'
        'window.OX_SERVER_I18N = ' + _json.dumps(i18n_dict, ensure_ascii=False) + ';\n'
        '</script>\n'
    )

    if '</head>' in html:
        html = html.replace('</head>', inject + '</head>', 1)
    else:
        html = inject + html

    return html

@app.route('/offline/<path:filename>')
def offline_asset(filename):
    return send_from_directory('www', filename)

# ===================== CLAIMS ROUTES =====================
@app.route('/claims')
@login_required
def claims_page():
    """Claims management page"""
    return render_template('claims.html')

# ===================== CLAIMS API =====================
@app.route('/api/claims', methods=['GET'])
@login_required
def api_get_claims():
    try:
        claims = get_all_claims()
        return jsonify({'success': True, 'claims': claims})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/claims/search', methods=['GET'])
@login_required
def api_search_products_for_claims():
    keyword = request.args.get('q', '')
    if not keyword or len(keyword) < 2:
        return jsonify({'success': True, 'products': []})
    
    try:
        products = search_products_for_claims(keyword)
        return jsonify({'success': True, 'products': products})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/claims/product/<int:product_id>/batches', methods=['GET'])
@login_required
def api_get_product_batches_for_claim(product_id):
    try:
        batches = get_product_batches_for_claim(product_id)
        return jsonify({'success': True, 'batches': batches})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/claims', methods=['POST'])
@login_required
def api_create_claim():
    data = request.json
    try:
        claim_id = create_claim(
            product_id=data['product_id'],
            batch_id=data['batch_id'],
            product_name=data['product_name'],
            brand=data.get('brand', ''),
            category=data.get('category', ''),
            issue_type=data['issue_type'],
            description=data.get('description', ''),
            quantity=int(data['quantity'])
        )
        try:
            add_notification("claim_created", "[!] Claim #" + str(claim_id),
                str(data.get("product_name", "")) + " | qty " + str(data.get("quantity", 0)) + " | " + str(data.get("issue_type", "")),
                {"claim_id": claim_id, "product_id": data.get("product_id"), "batch_id": data.get("batch_id")},
                user_id=session.get("user_id"))
        except Exception as _ne:
            print(f"[claim_created-notify] {_ne}")
        return jsonify({'success': True, 'claim_id': claim_id})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400

@app.route('/api/claims/<int:claim_id>', methods=['PUT'])

# CLAIM CREATED NOTIFICATION (insertion marker)

@login_required
def api_update_claim(claim_id):
    data = request.json
    try:
        success = update_claim(
            claim_id=claim_id,
            issue_type=data['issue_type'],
            description=data.get('description', ''),
            quantity=int(data['quantity'])
        )
        return jsonify({'success': success})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400

@app.route('/api/claims/<int:claim_id>', methods=['DELETE'])
@login_required
def api_delete_claim(claim_id):
    try:
        success = delete_claim(claim_id)
        return jsonify({'success': success})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400

@app.route('/api/claims/<int:claim_id>/resolve', methods=['POST'])
@login_required
def api_resolve_claim(claim_id):
    try:
        success = resolve_claim(claim_id)
        return jsonify({'success': success})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400

# ===================== LICENSE API =====================
@app.route('/api/license/status', methods=['GET'])
def api_license_status():
    data = load_license_data()
    if not data.get("trial_start"):
        data["trial_start"] = datetime.now().isoformat()
        save_license_data(data)
        data = load_license_data()
    rem = get_remaining_trial()
    remaining_seconds = int(rem.total_seconds()) if rem else 0
    return jsonify({
        "licensed": data.get("licensed", False),
        "trial_active": is_trial_active(),
        "remaining_seconds": remaining_seconds,
        "trial_days": TRIAL_DAYS
    })

@app.route('/api/license/activate', methods=['POST'])
def api_license_activate():
    req = request.json
    key = req.get("key", "").strip()
    if key == MASTER_KEY:
        data = load_license_data()
        data["licensed"] = True
        data["key"] = key
        save_license_data(data)
        return jsonify({"success": True})
    else:
        return jsonify({"success": False, "error": "Invalid license key"}), 400

# ===================== AUTH API =====================
@app.route('/api/auth/login', methods=['POST'])
def api_auth_login():
    data = request.json
    username = data.get('username')
    password = data.get('password')
    
    ip_address = request.headers.get('X-Forwarded-For', request.remote_addr)
    user_agent = request.headers.get('User-Agent')
    
    # ✅ Clear any existing session first
    session.clear()
    
    user = login_user(username, password, ip_address, user_agent)
    if user:
        session['user_id'] = user['id']
        session['username'] = user['username']
        session['role'] = user['role']
        session.permanent = True  # ✅ Make session permanent

        # SESSION_TTL_V1 — absolute expiry timestamp on the session itself.
        # Default is 7 days; the shell's "Use App Online" flow appends
        # ?web_session=1day, which the /login route stores in session and
        # this reads back to apply a 24-hour window instead.
        _ttl_hours = 24
        session['expires_at'] = (datetime.now(timezone.utc)
                                 + timedelta(hours=_ttl_hours)).isoformat()

        return jsonify({
            'success': True, 
            'user': user,
            'session_token': str(uuid.uuid4()),
            'expires_in_hours': _ttl_hours,
        })
    else:
        return jsonify({'success': False, 'error': 'Invalid credentials'}), 401

@app.route('/api/auth/logout', methods=['POST'])
@login_required
def api_auth_logout():
    user_id = session.get('user_id')
    username = session.get('username')
    
    ip_address = request.headers.get('X-Forwarded-For', request.remote_addr)
    user_agent = request.headers.get('User-Agent')
    logout_user(user_id, username, ip_address, user_agent)
    
    session.clear()
    return jsonify({'success': True})

@app.route('/api/auth/signup', methods=['POST'])
def api_auth_signup():
    data = request.json
    username = data.get('username')
    password = data.get('password')
    requested_role = data.get('role', 'user')
    
    current_admin_count = count_admins()
    
    if current_admin_count >= 2:
        role = 'user'
        print(f"⚠️ Already {current_admin_count} admins (max 2) - forcing role 'user' for {username}")
    else:
        if requested_role == 'admin':
            role = 'admin'
            print(f"✅ Admin {username} created. ({current_admin_count + 1}/2)")
        else:
            role = 'user'
            print(f"✅ Regular user {username} created.")
    
    success = create_user(username, password, role)
    if success:
        return jsonify({'success': True})
    else:
        return jsonify({'success': False, 'error': 'Username already exists'}), 400

@app.route('/api/auth/check', methods=['GET'])
def api_auth_check():
    if 'user_id' in session:
        return jsonify({
            'logged_in': True,
            'id': session.get('user_id'),  # ← ADD THIS
            'username': session.get('username'),
            'role': session.get('role')
        })
    else:
        return jsonify({'logged_in': False})

@app.route('/api/auth/admin_exists', methods=['GET'])
def api_auth_admin_exists():
    exists = admin_exists()
    return jsonify({'admin_exists': exists})

@app.route('/api/auth/admin_count', methods=['GET'])
def api_auth_admin_count():
    count = count_admins()
    return jsonify({'admin_count': count})

@app.route("/admin/users/<int:user_id>/edit")
@admin_required
def admin_edit_user(user_id):
    from services.auth_service import get_user_by_id, is_protected_user

    user = get_user_by_id(user_id)
    if not user:
        return render_template("error.html", message="User not found"), 404

    is_oxbee = is_protected_user(user_id)
    is_self  = (session.get('user_id') == user_id)

    return render_template(
        "edit_user.html",
        user_id=user_id,
        is_oxbee=is_oxbee,
        is_self=is_self,
    )

# ===================== USER LOGS API (OXBEE ONLY) =====================
# ===================== USER LOGS API (UPDATED - Hides oxbee logs from other admins) =====================
@app.route('/api/user/logs', methods=['GET'])
@login_required
def api_user_logs():
    """Get user logs - oxbee sees all, other admins see all except oxbee logs"""
    current_username = session.get('username')
    current_user_role = session.get('role')
    
    # Only admins can view logs
    if current_user_role != 'admin':
        return jsonify({'success': False, 'error': 'Unauthorized - Admin access required'}), 403
    
    conn = get_connection()
    cursor = conn.cursor()

    # ATTACH is SQLite-only. Postgres uses the same schema for all tables.
    _AUTH_TABLE_LOGS = _auth_users_table()
    if not _pg_backend():
        try:
            from database.db import AUTH_DB_PATH
            cursor.execute("ATTACH DATABASE ? AS auth", (AUTH_DB_PATH,))
        except Exception as _attach_err:
            print(f'[user_logs] ATTACH auth.db: {_attach_err}')
            try: conn.rollback()
            except Exception: pass

    try:
        # Get the oxbee user ID
        cursor.execute(f"SELECT id FROM {_AUTH_TABLE_LOGS} WHERE username = 'oxbee'")
        oxbee_row = cursor.fetchone()
        OXBEE_USER_ID = oxbee_row[0] if oxbee_row else 1
        
        user_id = request.args.get('user_id', type=int)
        action = request.args.get('action')
        limit = request.args.get('limit', 50, type=int)
        offset = request.args.get('offset', 0, type=int)
        
        # Build the query
        query = """
            SELECT 
                id,
                user_id,
                action,
                ip_address,
                user_agent,
                timestamp
            FROM user_logs
            WHERE 1=1
        """
        params = []
        conditions = []
        
        # ✅ If current user is NOT oxbee, exclude oxbee logs
        if current_username.lower() != 'oxbee':
            conditions.append("user_id != %s")
            params.append(OXBEE_USER_ID)
        
        if user_id:
            # If user is not oxbee and trying to view oxbee's logs, block it
            if current_username.lower() != 'oxbee' and user_id == OXBEE_USER_ID:
                conn.close()
                return jsonify({
                    'success': False, 
                    'error': 'Unauthorized - Cannot view system administrator logs'
                }), 403
            conditions.append("user_id = %s")
            params.append(user_id)
        if action:
            conditions.append("action = %s")
            params.append(action)
        
        if conditions:
            query += " AND " + " AND ".join(conditions)
        
        # Get total count
        count_query = query.replace(
            "SELECT id, user_id, action, ip_address, user_agent, timestamp FROM user_logs WHERE 1=1",
            "SELECT COUNT(*) FROM user_logs WHERE 1=1"
        )
        if conditions:
            # Rebuild count query properly
            count_query = "SELECT COUNT(*) FROM user_logs"
            count_params = []
            count_conditions = []
            
            if current_username.lower() != 'oxbee':
                count_conditions.append("user_id != %s")
                count_params.append(OXBEE_USER_ID)
            
            if user_id and not (current_username.lower() != 'oxbee' and user_id == OXBEE_USER_ID):
                count_conditions.append("user_id = %s")
                count_params.append(user_id)
            if action:
                count_conditions.append("action = %s")
                count_params.append(action)
            
            if count_conditions:
                count_query += " WHERE " + " AND ".join(count_conditions)
            
            cursor.execute(count_query, count_params)
        else:
            cursor.execute(count_query)
        total = cursor.fetchone()[0]
        
        # Get paginated logs
        query += " ORDER BY timestamp DESC LIMIT %s OFFSET %s"
        params.extend([limit, offset])
        cursor.execute(query, params)
        logs = cursor.fetchall()
        
        # Format logs with usernames
        result = []
        for log in logs:
            log_dict = {
                'id': log[0],
                'user_id': log[1],
                'action': log[2],
                'ip_address': log[3],
                'user_agent': log[4],
                'timestamp': log[5].isoformat() if log[5] else None
            }
            # Get username
            if log[1]:
                cursor.execute(f"SELECT username FROM {_AUTH_TABLE_LOGS} WHERE id = %s", (log[1],))
                user_row = cursor.fetchone()
                log_dict['username'] = user_row[0] if user_row else 'Unknown'
            result.append(log_dict)
        
        conn.close()
        
        return jsonify({
            'success': True,
            'logs': result,
            'total': total,
            'limit': limit,
            'offset': offset
        })
    except Exception as e:
        print(f"❌ Error in api_user_logs: {str(e)}")
        conn.close()
        return jsonify({'success': False, 'error': str(e)}), 500


# ===================== LOGS PAGE =====================
# ===================== LOGS PAGE =====================
@app.route("/logs")
@login_required
def logs():
    current_username = session.get('username')
    current_user_role = session.get('role')
    
    # Only admins can access logs page
    if current_user_role != 'admin':
        return render_template("error.html", message="Unauthorized - Admin access required"), 403
    
    # Pass is_oxbee to the template (current_user is injected by context processor)
    return render_template("logs.html", is_oxbee=(current_username.lower() == 'oxbee'))

# ===================== GET SINGLE USER (Admin) =====================
@app.route('/api/admin/users/<int:user_id>', methods=['GET'])
@admin_required
def api_admin_get_user(user_id):
    user = get_user_by_id(user_id)
    if not user:
        return jsonify({'success': False, 'error': 'User not found'}), 404

    return jsonify({'success': True, 'user': user})

# ===================== UPDATE USER PASSWORD (Admin) =====================
# Self-password-change is allowed even for protected accounts (oxbee).
# Everyone else is blocked from touching protected accounts.
@app.route('/api/admin/users/<int:user_id>/password', methods=['PUT'])
@admin_required
def api_admin_update_user_password(user_id):
    is_self = (session.get('user_id') == user_id)

    if is_protected_user(user_id) and not is_self:
        return jsonify({
            'success': False,
            'error': 'Cannot modify the system administrator (oxbee)'
        }), 403

    data = request.json or {}
    new_password = data.get('password')

    if not new_password or len(new_password) < 4:
        return jsonify({
            'success': False,
            'error': 'Password must be at least 4 characters'
        }), 400

    success = update_user_password(user_id, new_password)
    if success:
        return jsonify({'success': True})
    else:
        return jsonify({'success': False, 'error': 'Update failed'}), 400

# ===================== ADMIN USER MANAGEMENT API =====================
@app.route('/api/admin/users', methods=['GET'])
@admin_required
def api_admin_get_users():
    users = get_all_users()
    return jsonify(users)

@app.route('/api/admin/users', methods=['POST'])
@admin_required
def api_admin_create_user():
    data = request.json or {}
    username = data.get('username')
    password = data.get('password')
    role = data.get('role', 'user')
    if not username or not password:
        return jsonify({'success': False, 'error': 'Username and password required'}), 400
    success = create_user(username, password, role)
    if success:
        return jsonify({'success': True})
    else:
        return jsonify({'success': False, 'error': 'Username already exists'}), 400

@app.route('/api/admin/users/<int:user_id>', methods=['DELETE'])

# USER CREATE NOTIFICATION (marker)

@admin_required
def api_admin_delete_user(user_id):
    # Block deleting yourself
    if user_id == session.get('user_id'):
        return jsonify({
            'success': False,
            'error': 'Cannot delete your own account.'
        }), 400

    # Block deleting protected accounts (oxbee) — no exceptions
    if is_protected_user(user_id):
        return jsonify({
            'success': False,
            'error': 'Cannot delete the system administrator (oxbee).'
        }), 400

    result = delete_user(user_id)
    if result['success']:
        return jsonify({'success': True})
    else:
        return jsonify({'success': False, 'error': result['error']}), 400

@app.route('/api/admin/users/<int:user_id>/role', methods=['PUT'])
@admin_required
def api_admin_update_role(user_id):
    # Block changing your own role
    if user_id == session.get('user_id'):
        return jsonify({
            'success': False,
            'error': 'Cannot change your own role.'
        }), 400

    # Block changing oxbee's role — no exceptions
    if is_protected_user(user_id):
        return jsonify({
            'success': False,
            'error': 'Cannot modify the system administrator (oxbee).'
        }), 400

    data = request.json or {}
    new_role = data.get('role')
    if new_role not in ['admin', 'user']:
        return jsonify({'success': False, 'error': 'Invalid role'}), 400

    success = update_user_role(user_id, new_role)
    if success:
        return jsonify({'success': True})
    else:
        return jsonify({'success': False, 'error': 'Update failed'}), 400
# ===================== DASHBOARD API =====================
@app.route('/api/dashboard/summary', methods=['GET'])
@login_required
def api_dashboard_summary():
    selected_date_str = request.args.get('date')
    start_datetime = request.args.get('start_datetime')
    end_datetime = request.args.get('end_datetime')
    
    selected_date = None
    if selected_date_str:
        try:
            selected_date = datetime.strptime(selected_date_str, '%Y-%m-%d').date()
        except:
            selected_date = None
    
    # Resolve the user's low-stock threshold (admin-set in Settings).
    from services.settings_service import get_low_stock_threshold
    _threshold = get_low_stock_threshold(session.get('user_id'))

    sales = get_today_sales(selected_date, start_datetime, end_datetime)
    profit = get_today_profit(selected_date, start_datetime, end_datetime)
    total_products = get_total_products()
    total_batches = get_total_batches()
    low_stock_products = get_low_stock_products(threshold=_threshold)
    low_stock_count = len(low_stock_products)
    
    return jsonify({
        'sales': sales,
        'profit': profit,
        'total_products': total_products,
        'total_batches': total_batches,
        'low_stock_count': low_stock_count,
        'low_stock_products': low_stock_products
    })

@app.route('/api/dashboard/top_products', methods=['GET'])
@login_required
def api_dashboard_top_products():
    selected_date_str = request.args.get('date')
    start_datetime = request.args.get('start_datetime')
    end_datetime = request.args.get('end_datetime')
    limit = int(request.args.get('limit', 10))
    
    selected_date = None
    if selected_date_str:
        try:
            selected_date = datetime.strptime(selected_date_str, '%Y-%m-%d').date()
        except:
            selected_date = None
    
    top = get_top_products(selected_date, limit, start_datetime, end_datetime)
    result = [{'name': row[0], 'brand': row[1] or '', 'category': row[2] or '', 'qty': int(row[3])} for row in top]
    return jsonify(result)

@app.route('/api/dashboard/sales_history', methods=['GET'])
@login_required
def api_dashboard_sales_history():
    selected_date_str = request.args.get('date')
    start_datetime = request.args.get('start_datetime')
    end_datetime = request.args.get('end_datetime')
    
    selected_date = None
    if selected_date_str:
        try:
            selected_date = datetime.strptime(selected_date_str, '%Y-%m-%d').date()
        except:
            selected_date = None
    
    history = get_sales_history(selected_date, start_datetime, end_datetime)
    result = []
    for row in history:
        date_str = row[0].isoformat() if hasattr(row[0], 'isoformat') else str(row[0])
        result.append({
            'date': date_str,
            'total_sales': float(row[1]),
            'profit': float(row[2]),
            'discount': float(row[3])
        })
    return jsonify(result)

# ===================== PURCHASES API (with category filter) =====================
def serialize_purchase(p):
    p_copy = p.copy()
    if 'date' in p_copy and p_copy['date']:
        if hasattr(p_copy['date'], 'isoformat'):
            p_copy['date'] = p_copy['date'].isoformat()
        else:
            p_copy['date'] = str(p_copy['date'])
    # Normalize badges: parse JSON, or derive from legacy action
    _b = p_copy.get('badges')
    if _b:
        try:
            _b = json.loads(_b) if isinstance(_b, str) else _b
        except Exception:
            _b = []
        if not isinstance(_b, list):
            _b = []
    else:
        _act = (p_copy.get('action') or '').lower()
        _map = {
            'added_from_excel':   ['excel_add'],
            'updated_from_excel': ['excel_update'],
            'added_from_import':  ['import_add'],
            'updated_from_import':['import_update'],
        }
        _b = _map.get(_act, [])
    p_copy['badges'] = _b
    # updated_at: fall back to date
    if 'updated_at' in p_copy and p_copy['updated_at']:
        if hasattr(p_copy['updated_at'], 'isoformat'):
            p_copy['updated_at'] = p_copy['updated_at'].isoformat()
        else:
            p_copy['updated_at'] = str(p_copy['updated_at'])
    else:
        p_copy['updated_at'] = p_copy.get('date')
    return p_copy

@app.route('/api/purchases', methods=['GET'])
@login_required
def api_get_purchases():
    category = request.args.get('category')
    exclude_category = request.args.get('exclude_category')
    show_updated_only = request.args.get('show_updated_only', 'false').lower() == 'true'

    purchases = get_all_purchases()

    if category:
        purchases = [p for p in purchases if p.get('category') == category]
    if exclude_category:
        purchases = [p for p in purchases if p.get('category') != exclude_category]
    if show_updated_only:
        purchases = [p for p in purchases if p.get('action') != 'added']

    return jsonify([serialize_purchase(p) for p in purchases])
@app.route('/api/purchases/filter', methods=['GET'])
@login_required
def api_filter_purchases():
    start = request.args.get('start_date')
    end = request.args.get('end_date')
    category = request.args.get('category')
    exclude_category = request.args.get('exclude_category')
    date_type = request.args.get('date_type', 'original')               # NEW
    show_updated_only = request.args.get('show_updated_only', 'false').lower() == 'true'   # NEW

    if not start or not end:
        return jsonify([])

    # Pass the extra parameters to the service
    purchases = get_purchases_by_date_range(
        start, end,
        date_type=date_type,
        show_updated_only=show_updated_only
    )

    if category:
        purchases = [p for p in purchases if p.get('category') == category]
    if exclude_category:
        purchases = [p for p in purchases if p.get('category') != exclude_category]

    return jsonify([serialize_purchase(p) for p in purchases])

@app.route('/api/purchases/suggestions/name', methods=['GET'])
@login_required
def api_suggest_name():
    q = request.args.get('q', '')
    category = request.args.get('category')
    exclude_category = request.args.get('exclude_category')
    if not q:
        return jsonify([])
    suggestions = get_product_suggestions(q)
    if category:
        suggestions = [s for s in suggestions if s.get('category') == category]
    if exclude_category:
        suggestions = [s for s in suggestions if s.get('category') != exclude_category]
    return jsonify(suggestions)

@app.route('/api/purchases/suggestions/category', methods=['GET'])
@login_required
def api_suggest_category():
    q = request.args.get('q', '')
    category = request.args.get('category')
    exclude_category = request.args.get('exclude_category')
    if not q:
        return jsonify([])
    suggestions = get_category_suggestions(q)
    if category:
        suggestions = [s for s in suggestions if s.get('category') == category]
    if exclude_category:
        suggestions = [s for s in suggestions if s.get('category') != exclude_category]
    return jsonify(suggestions)

@app.route('/api/purchases/pdf', methods=['POST'])
@login_required
def api_purchases_pdf():
    try:
        data = request.json
        purchases = data.get('purchases', [])
        from_date = data.get('from_date', '')
        to_date = data.get('to_date', '')
        totals = data.get('totals', {})

        buffer = io.BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=landscape(A4),
                                rightMargin=12, leftMargin=12,
                                topMargin=20, bottomMargin=20)
        styles = getSampleStyleSheet()
        elements = []

        elements.append(Paragraph("📦 Purchases Report", styles["Title"]))
        elements.append(Spacer(1, 6))
        elements.append(Paragraph(f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", styles["Normal"]))
        if from_date and to_date:
            elements.append(Paragraph(f"Date Range: {from_date} → {to_date}", styles["Normal"]))
        elements.append(Spacer(1, 12))

        # ---------- Column widths in cm – enough for long names ----------
        col_widths = [
            0.8 * cm,   # ID
            4.5 * cm,   # Name  (generous for long screen names)
            2.8 * cm,   # Brand
            0.8 * cm,   # Qty
            0.8 * cm,   # Remaining
            0.8 * cm,   # Sold
            0.8 * cm,   # Claimed
            1.2 * cm,   # Cost
            1.2 * cm,   # Discount
            1.8 * cm,   # Total
            1.8 * cm,   # Selling
            1.8 * cm,   # Source
            1.8 * cm    # Date/Time
        ]
        # Sum ≈ 20.8 cm → safe within landscape A4 (≈ 27.5 cm usable)

        from reportlab.lib.styles import ParagraphStyle
        from reportlab.lib.enums import TA_LEFT

        cell_style = ParagraphStyle(
            'CellStyle',
            fontName='Helvetica',
            fontSize=6,
            leading=7,
            alignment=TA_LEFT,
            wordWrap='LTR'
        )
        header_style = ParagraphStyle(
            'HeaderStyle',
            fontName='Helvetica-Bold',
            fontSize=7,
            leading=8,
            alignment=TA_LEFT,
            wordWrap='LTR'
        )

        headers = [
            "ID", "Name", "Brand", "Qty", "Remaining",
            "Sold", "Claimed", "Cost", "Discount", "Total",
            "Selling", "Source", "Date/Time"
        ]
        header_cells = [Paragraph(h, header_style) for h in headers]

        table_data = [header_cells]
        total_qty = total_cost = total_discount = total_selling = total_claimed = total_claimed_cost = total_sold_summary = 0

        for p in purchases:
            date_str = p.get('date', '')
            if date_str:
                try:
                    if isinstance(date_str, str):
                        dt = datetime.fromisoformat(date_str.replace('Z', '+00:00'))
                        date_str = dt.strftime("%Y-%m-%d %H:%M")
                    else:
                        date_str = str(date_str)[:16]
                except:
                    date_str = str(date_str)[:16]

            qty = p.get("quantity", 0)
            remaining = p.get("remaining_quantity", 0)
            claimed = p.get("claimed_quantity", 0)
            sold = qty - remaining
            cost = p.get("cost_price", 0)

            # Ensure all are strings; None becomes ''
            row = [
                Paragraph(str(p.get("batch_id", '') or ''), cell_style),
                Paragraph(str(p.get("name", '') or ''), cell_style),
                Paragraph(str(p.get("brand", '') or ''), cell_style),
                Paragraph(str(qty), cell_style),
                Paragraph(str(remaining), cell_style),
                Paragraph(str(sold), cell_style),
                Paragraph(str(claimed), cell_style),
                Paragraph(f"₵{cost:.2f}", cell_style),
                Paragraph(f"₵{p.get('discount', 0):.2f}", cell_style),
                Paragraph(f"₵{p.get('total_cost', 0):.2f}", cell_style),
                Paragraph(f"₵{p.get('selling_price', 0):.2f}", cell_style),
                Paragraph(str(p.get('source', 'Unknown') or ''), cell_style),
                Paragraph(date_str, cell_style)
            ]
            table_data.append(row)

            total_qty += qty
            total_cost += p.get("total_cost", 0)
            total_discount += p.get("discount", 0)
            total_selling += p.get("selling_price", 0) * qty
            total_claimed += claimed
            total_claimed_cost += claimed * cost
            total_sold_summary += sold

        table = Table(table_data, repeatRows=1, splitByRow=1, hAlign='LEFT', colWidths=col_widths)
        style = TableStyle([
            ('BACKGROUND', (0,0), (-1,0), colors.HexColor("#00CFCF")),
            ('TEXTCOLOR', (0,0), (-1,0), colors.whitesmoke),
            ('ALIGN', (3,1), (-2,-1), 'CENTER'),
            ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
            ('GRID', (0,0), (-1,-1), 0.3, colors.black),
            ('FONTSIZE', (0,0), (-1,-1), 6),
            ('LEFTPADDING', (0,0), (-1,-1), 1),
            ('RIGHTPADDING', (0,0), (-1,-1), 1),
        ])
        for i in range(1, len(table_data)):
            style.add('BACKGROUND', (0,i), (-1,i), colors.whitesmoke if i%2==0 else colors.lightgrey)
        table.setStyle(style)
        elements.append(table)
        elements.append(Spacer(1, 12))

        # ---------- Summary section (with safe numeric handling) ----------
        elements.append(Paragraph("📊 Summary", styles["Heading2"]))
        elements.append(Spacer(1, 6))

        total_batches = len(purchases)
        total_remaining = total_qty - total_sold_summary
        total_sold = total_sold_summary

        adjusted_capital = totals.get('adjusted_capital')
        if adjusted_capital is None:
            adjusted_capital = total_cost - total_claimed_cost
        else:
            adjusted_capital = float(adjusted_capital)

        total_profit = totals.get('total_profit')
        if total_profit is None:
            total_profit = total_selling - (total_cost - total_discount)
        else:
            total_profit = float(total_profit)

        total_good = total_remaining - total_claimed
        sold_percentage = (total_sold / total_qty * 100) if total_qty > 0 else 0

        summary_data = [
            ["Metric", "Value"],
            ["📦 Total Batches", str(total_batches)],
            ["🧾 Total Quantity", str(total_qty)],
            ["📦 Remaining Stock", str(total_remaining)],
            ["📊 Sold", str(total_sold)],
            ["⚠️ Claimed", str(total_claimed)],
            ["✅ Good Stock", str(max(total_good, 0))],
            ["💰 Total Cost", f"₵{total_cost:.2f}"],
            ["📉 Claimed Cost", f"₵{total_claimed_cost:.2f}"],
            ["💰 Capital (Adjusted)", f"₵{adjusted_capital:.2f}"],
            ["📈 Total Selling Price", f"₵{total_selling:.2f}"],
            ["📉 Total Discount", f"₵{total_discount:.2f}"],
            ["💎 Total Profit", f"₵{total_profit:.2f}"],
            ["📊 Sold %", f"{sold_percentage:.1f}%"]
        ]

        summary_table = Table(summary_data, colWidths=[6*cm, 6*cm], hAlign='CENTER')
        summary_table.setStyle(TableStyle([
            ('BACKGROUND', (0,0), (-1,0), colors.HexColor("#1E3A5F")),
            ('TEXTCOLOR', (0,0), (-1,0), colors.whitesmoke),
            ('FONTNAME', (0,0), (-1,0), 'Helvetica-Bold'),
            ('FONTSIZE', (0,0), (-1,-1), 9),
            ('ALIGN', (0,0), (-1,-1), 'CENTER'),
            ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
            ('GRID', (0,0), (-1,-1), 0.5, colors.black),
            ('BACKGROUND', (1,1), (1,-1), colors.lightgrey),
            ('TEXTCOLOR', (1,1), (1,-1), colors.black),
            ('BACKGROUND', (0,1), (0,-1), colors.whitesmoke),
        ]))
        elements.append(summary_table)

        profit_color = colors.green if total_profit >= 0 else colors.red
        profit_status = "📈 PROFIT" if total_profit >= 0 else "📉 LOSS"
        elements.append(Spacer(1, 6))
        elements.append(Paragraph(
            f"<font color='{profit_color}' size='14'><b>{profit_status}: ₵{total_profit:.2f}</b></font>",
            styles["Normal"]
        ))

        doc.build(elements)
        buffer.seek(0)
        return send_file(buffer, as_attachment=True,
                         download_name=f"Purchases_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf",
                         mimetype='application/pdf')

    
    except Exception as e:
        print(f"❌ PDF generation error: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500
# ===================== PURCHASE HISTORY API =====================
@app.route('/api/purchases/<int:batch_id>/history', methods=['GET'])
@login_required
def api_purchase_history(batch_id):
    """Get purchase history for a batch including update history"""
    try:
        from services.purchase_service import get_purchase_history, get_sold_history, get_batch_update_history
        history = get_purchase_history(batch_id)
        sold_history = get_sold_history(batch_id)
        update_history = get_batch_update_history(batch_id)   # NEW

        if not history:
            return jsonify({'success': False, 'error': 'Batch not found'}), 404

        return jsonify({
            'success': True,
            'purchase': history,
            'sold_items': sold_history,
            'total_sold': sum(item['quantity'] for item in sold_history),
            'update_history': update_history          # <-- INCLUDE IT
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

# ===================== UPDATE PURCHASE (PUT) =====================
@app.route('/api/purchases/<int:batch_id>', methods=['PUT'])
@login_required
def api_update_purchase(batch_id):
    """
    In-place update of an existing purchase batch.

    Body:
      - name, brand, category, quantity, cost_price, discount,
        selling_price, source
      - update_mode: 'update' | 'create' | 'auto'  (default 'auto')
      - keep_sold_with_old: bool (default True)

    Modes:
      - 'update'  → force in-place edit (no new batch, ever)
      - 'create'  → force new batch creation if price/identity changed
      - 'auto'    → original behaviour (may create a new batch)
    """
    data = request.json or {}

    try:
        print(f"🔄 Updating batch #{batch_id}: {data}")

        update_mode = data.get('update_mode', 'auto')
        keep_sold_with_old = data.get('keep_sold_with_old', True)

        new_batch_id = update_product(
            batch_id=batch_id,
            name=data['name'],
            brand=data['brand'],
            category=data.get('category', 'Accessory'),
            quantity=int(data['quantity']),
            cost_price=float(data['cost_price']),
            discount=float(data.get('discount', 0) or 0),
            selling_price=float(data['selling_price']),
            source=data.get('source', 'Unknown'),
            update_mode=update_mode,
            keep_sold_with_old=keep_sold_with_old,
            user_id=session.get('user_id'),
            username=session.get('username'),
        )

        # Capture OLD values for the notification diff (before edit)
        _old_snapshot = {}
        try:
            _c = get_connection()
            _cur = _c.cursor()
            _cur.execute("""
                SELECT pb.quantity, pb.cost_price, pb.selling_price, pb.discount,
                       p.name, p.brand
                FROM purchase_batches pb
                JOIN products p ON p.id = pb.product_id
                WHERE pb.id = %s
            """, (batch_id,))
            _r = _cur.fetchone()
            if _r:
                _old_snapshot = {
                    'quantity':      float(_r[0] or 0),
                    'cost_price':    float(_r[1] or 0),
                    'selling_price': float(_r[2] or 0),
                    'discount':      float(_r[3] or 0),
                    'name':          _r[4] or '',
                    'brand':         _r[5] or '',
                }
            _c.close()
        except Exception as _e:
            print(f"[page_update-snap] {_e}")

        # Mark the resulting batch as edited on this page
        try:
            _append_batch_badge(new_batch_id, 'page_update')
        except Exception:
            pass

        # Fire notification with a compact change summary
        try:
            def _fnum(v):
                try: return float(v or 0)
                except Exception: return 0.0
            _nd = data.get('name', '') or ''
            _nb = data.get('brand', '') or ''
            _nq = _fnum(data.get('quantity'))
            _nc = _fnum(data.get('cost_price'))
            _ns = _fnum(data.get('selling_price'))
            _nd2 = _fnum(data.get('discount'))

            _bits = []
            if _old_snapshot:
                if _fnum(_old_snapshot.get('quantity')) != _nq:
                    _bits.append(f"qty {int(_old_snapshot['quantity'])}->{int(_nq)}")
                if _fnum(_old_snapshot.get('cost_price')) != _nc:
                    _bits.append(f"cost {_old_snapshot['cost_price']:.2f}->{_nc:.2f}")
                if _fnum(_old_snapshot.get('selling_price')) != _ns:
                    _bits.append(f"sell {_old_snapshot['selling_price']:.2f}->{_ns:.2f}")
                if _fnum(_old_snapshot.get('discount')) != _nd2:
                    _bits.append(f"disc {_old_snapshot['discount']:.2f}->{_nd2:.2f}")
                if (_old_snapshot.get('name') or '') != _nd or (_old_snapshot.get('brand') or '') != _nb:
                    _bits.append(f"renamed to {_nd} ({_nb})")

            _summary = ' · '.join(_bits) if _bits else 'values updated'
            add_notification(
                'batch_updated',
                f'✏️ Batch #{new_batch_id} updated',
                f'{_nd} ({_nb}) · {_summary}',
                {'batch_id': new_batch_id, 'changes': _bits},
                user_id=session.get('user_id'),
            )
        except Exception as _ne:
            print(f"[page_update-notify] {_ne}")

        return jsonify({'success': True, 'new_batch_id': new_batch_id})

    except ValueError as e:
        # legitimate "batch not found" / guard-rail errors → 400
        print(f"❌ Validation error updating batch #{batch_id}: {e}")
        return jsonify({'success': False, 'error': str(e)}), 400
    except KeyError as e:
        print(f"❌ Missing field in request: {e}")
        return jsonify({'success': False, 'error': f'Missing field: {e}'}), 400
    except Exception as e:
        print(f"❌ Unexpected error updating batch #{batch_id}: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/purchases', methods=['POST'])
@login_required
def api_add_purchase():
    data = request.json

    # ============================================================
    #  ✅ HARD GUARD: a POST must never touch an existing batch.
    #
    #  Background: the client's sync engine is supposed to route
    #  "update same batch" through PUT /api/purchases/<id>. But if
    #  a stale queued op ever reaches this endpoint with a numeric
    #  batch_id on the payload, calling add_purchase() would insert
    #  a brand-new batch and duplicate inventory.
    #
    #  This guard catches that case and re-routes the request
    #  through the update handler, forcing in-place semantics.
    #  Even the update_mode='auto' default is safe here because
    #  'update' forces the in-place branch unconditionally.
    # ============================================================
    incoming_batch_id = data.get('batch_id')
    if incoming_batch_id not in (None, '', 0, '0'):
        try:
            incoming_batch_id = int(incoming_batch_id)
        except (TypeError, ValueError):
            incoming_batch_id = None

        if incoming_batch_id:
            conn = get_connection()
            try:
                cur = conn.cursor()
                cur.execute(
                    "SELECT 1 FROM purchase_batches WHERE id = %s",
                    (incoming_batch_id,)
                )
                exists = cur.fetchone() is not None
            finally:
                conn.close()

            if exists:
                # Force in-place update regardless of what the client sent.
                # We reuse the PUT handler so behaviour stays consistent
                # (it already validates fields and reads update_mode).
                data['update_mode'] = 'update'
                # keep_sold_with_old is irrelevant for update mode but be explicit
                data['keep_sold_with_old'] = data.get('keep_sold_with_old', True)
                return api_update_purchase(incoming_batch_id)

    try:
        batch_id = add_purchase(
            name=data['name'],
            brand=data['brand'],
            category=data['category'],
            quantity=int(data['quantity']),
            cost_price=float(data['cost_price']),
            discount=float(data.get('discount', 0)),
            selling_price=float(data['selling_price']),
            source=data.get('source', 'Unknown')
        )

        # Return product_id for temp-id swap (offline sync client)
        product_id = None
        try:
            _c = get_connection()
            _cur = _c.cursor()
            _cur.execute("SELECT product_id FROM purchase_batches WHERE id = %s", (batch_id,))
            _row = _cur.fetchone()
            if _row:
                product_id = _row[0]
            _c.close()
        except Exception as _e:
            print(f"⚠️ Could not resolve product_id for batch {batch_id}: {_e}")

        # Page adds get no badge, but we stamp updated_at for consistency
        try:
            _set_batch_updated_at(batch_id)
        except Exception:
            pass

        try:
            add_notification(
                'purchase_added',
                '📦 Purchase added',
                f"{data.get('name','')} ({data.get('brand','')}) · qty {data.get('quantity',0)}",
                {'batch_id': batch_id, 'product_id': product_id},
                user_id=session.get('user_id'),
            )
        except Exception:
            pass
        return jsonify({'success': True, 'batch_id': batch_id, 'product_id': product_id})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400
@app.route('/api/purchases/suggestions/source', methods=['GET']) 
@login_required
def api_suggest_source():
    q = request.args.get('q', '')
    if not q:
        return jsonify([])
    from services.purchase_service import get_source_suggestions
    suggestions = get_source_suggestions(q)
    return jsonify(suggestions)

@app.route('/api/purchases/suggestions/product', methods=['GET'])
@login_required
def api_suggest_product():
    q = request.args.get('q', '').strip()
    category = request.args.get('category', '').strip()
    exclude_category = request.args.get('exclude_category', '').strip()
    if not q:
        return jsonify([])
    from services.purchase_service import search_products_by_name_or_brand
    results = search_products_by_name_or_brand(
        keyword=q,
        category=category if category else None,
        exclude_category=exclude_category if exclude_category else None
    )
    return jsonify(results)
# ===================== PRODUCT API =====================
# ---------- IMPORT ----------
from services.low_stock_service import get_low_stock_split

# ---------- ROUTE ----------
@app.route('/api/low_stock/split', methods=['GET'])
@login_required
def api_low_stock_split():
    """
    Returns both batch-level and product-level low/out-of-stock data.
    Query params:
        category  = 'Screen' | 'Accessory' | 'all' (default 'all')
        threshold = override for the user's saved low-stock threshold
    """
    category = request.args.get('category')

    # Resolve threshold: query-string override beats user setting beats 10.
    _qs = request.args.get('threshold')
    threshold = None
    if _qs is not None:
        try:
            threshold = int(_qs)
        except (TypeError, ValueError):
            threshold = None
    if threshold is None:
        try:
            from services.settings_service import get_low_stock_threshold
            threshold = get_low_stock_threshold(session.get('user_id'))
        except Exception:
            threshold = 10

    try:
        # New signature first; fall back to old if the service hasn't been
        # updated yet (so this endpoint doesn't 500 during rollout).
        try:
            data = get_low_stock_split(category, threshold=threshold)
        except TypeError:
            data = get_low_stock_split(category)
        return jsonify({'success': True, 'threshold': threshold, **data})
    except Exception as e:
        print(f"❌ Error in api_low_stock_split: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500

# ===================== PRODUCT API =====================

@app.route('/api/products', methods=['GET'])
@login_required
def api_get_products():
    """Get products grouped by case‑insensitive name+brand, merging all batches."""
    from services.product_service import get_all_products as get_all_products_service

    category = request.args.get('category')
    exclude_category = request.args.get('exclude_category')

    # Step 1: Fetch all products using the existing service (which is optimized)
    data = get_all_products_service()
    products = data.get('products', [])

    # Step 2: Filter by category if needed
    filtered = []
    for p in products:
        p_cat = p.get('category', '')
        if category and p_cat.lower() != category.lower():
            continue
        if exclude_category and p_cat.lower() == exclude_category.lower():
            continue
        filtered.append(p)

    # Step 3: Group by (name, brand) case‑insensitively
    groups = {}
    for p in filtered:
        key = (p['name'].lower(), p['brand'].lower())
        if key not in groups:
            groups[key] = {
                'product_id': p['product_id'],
                'name': p['name'],
                'brand': p['brand'],
                'category': p['category'],
                'cost_price': p['cost_price'],
                'selling_price': p['selling_price'],
                'discount': p['discount'],
                'stock': 0,
                'batches': []
            }
        # Merge batches
        if p.get('batches'):
            groups[key]['batches'].extend(p['batches'])
        # Update stock from merged batches (recalculate later)
        groups[key]['stock'] += p.get('stock', 0)

    # Step 4: Recalculate stock from merged batches (to avoid double counting)
    # But also ensure we don't duplicate batches: if a product_id appears in multiple groups? Shouldn't.
    # However, we need to deduplicate batches by batch_id because the same batch could be associated with multiple product_ids
    # (if we merged products incorrectly). We'll deduplicate.
    result = []
    total_batches = 0
    for group in groups.values():
        # Deduplicate batches by batch_id
        seen_batch_ids = set()
        unique_batches = []
        for batch in group['batches']:
            batch_id = batch.get('batch_id')
            if batch_id and batch_id not in seen_batch_ids:
                seen_batch_ids.add(batch_id)
                unique_batches.append(batch)
        group['batches'] = unique_batches
        # Recalculate stock from batches
        total_stock = sum(b.get('remaining_quantity', 0) for b in unique_batches)
        group['stock'] = total_stock
        # Count total batches
        total_batches += len(unique_batches)
        result.append(group)

    # Return in the same format expected by frontend
    return jsonify({
        'products': result,
        'total_products': len(result),
        'total_batches': total_batches
    })

@app.route('/api/products', methods=['POST'])
@login_required
def api_add_product():
    data = request.json

    # Same guard as api_add_purchase — refuse to POST when the payload
    # carries a real batch id; redirect to in-place update.
    incoming_batch_id = data.get('batch_id')
    if incoming_batch_id not in (None, '', 0, '0'):
        try:
            incoming_batch_id = int(incoming_batch_id)
        except (TypeError, ValueError):
            incoming_batch_id = None

        if incoming_batch_id:
            conn = get_connection()
            try:
                cur = conn.cursor()
                cur.execute(
                    "SELECT 1 FROM purchase_batches WHERE id = %s",
                    (incoming_batch_id,)
                )
                exists = cur.fetchone() is not None
            finally:
                conn.close()

            if exists:
                data['update_mode'] = 'update'
                data['keep_sold_with_old'] = data.get('keep_sold_with_old', True)
                # category may be missing on /api/products payloads
                data.setdefault('category', 'Accessory')
                data.setdefault('source', 'Unknown')
                return api_update_purchase(incoming_batch_id)

    try:
        batch_id = add_purchase(
            name=data['name'],
            brand=data['brand'],
            category=data.get('category', ''),
            quantity=int(data['quantity']),
            cost_price=float(data['cost_price']),
            discount=float(data.get('discount', 0)),
            selling_price=float(data['selling_price'])
        )
        _add_product_resp = jsonify({'success': True, 'batch_id': batch_id})

        # PRODUCT ADD NOTIFICATION
        try:
            add_notification(
                'product_added',
                f'\U0001F4E6 Product added \u00b7 {data["name"]}',
                f'{data.get("brand","")} \u00b7 qty {data.get("quantity",0)}',
                {'batch_id': batch_id, 'name': data.get('name','')},
                user_id=session.get('user_id'),
            )
        except Exception as _ne:
            print(f"[product_added-notify] {_ne}")
        return _add_product_resp

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400

@app.route('/api/products/<int:product_id>', methods=['DELETE'])
@login_required
def api_delete_product(product_id):
    delete_type = request.args.get('type', 'keep')
    try:
        if delete_type == 'clean':
            delete_product_clean_all(product_id)
        else:
            delete_product_keep_history(product_id)
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400

@app.route('/api/products/low_stock', methods=['GET'])
@login_required
def api_low_stock():
    category = request.args.get('category')
    exclude_category = request.args.get('exclude_category')

    # Query-string override wins; otherwise use the user's saved threshold.
    _qs = request.args.get('threshold')
    threshold = None
    if _qs is not None:
        try:
            threshold = int(_qs)
        except (TypeError, ValueError):
            threshold = None
    if threshold is None:
        from services.settings_service import get_low_stock_threshold
        threshold = get_low_stock_threshold(session.get('user_id'))
    
    low_stock = get_low_stock_products(threshold)
    
    filtered = []
    for p in low_stock:
        cat = p[2] or ''          # handle None / empty
        if category and cat.lower() != category.lower():
            continue
        if exclude_category and cat.lower() == exclude_category.lower():
            continue
        filtered.append(p)
    
    result = [
        {
            'name': p[0],
            'brand': p[1],
            'category': p[2] or '',
            'stock': p[3],
            'batch_ids': p[4]
        }
        for p in filtered
    ]
    return jsonify(result)

@app.route('/api/batches/<int:batch_id>', methods=['DELETE'])
@login_required
def api_delete_batch(batch_id):
    delete_type = request.args.get('type', 'keep')
    _info = {}
    try:
        # Snapshot the batch details for the notification
        try:
            _c = get_connection()
            _cur = _c.cursor()
            _cur.execute("""
                SELECT pb.quantity, COALESCE(p.name,''), COALESCE(p.brand,''),
                       COALESCE(p.category,'')
                FROM purchase_batches pb
                JOIN products p ON p.id = pb.product_id
                WHERE pb.id = %s
            """, (batch_id,))
            _r = _cur.fetchone()
            if _r:
                _info = {'quantity': int(_r[0] or 0), 'name': _r[1],
                         'brand': _r[2], 'category': _r[3]}
            _c.close()
        except Exception as _e:
            print(f"[delete-snapshot] {_e}")

        if delete_type == 'clean':
            delete_batch_clean_all(batch_id)
        else:
            delete_batch(batch_id)

        # Fire notification so the bell reflects the delete
        try:
            _nm = _info.get('name', '') or 'Unknown'
            _br = _info.get('brand', '') or ''
            add_notification(
                'batch_archived',
                f'🗑 Batch #{batch_id} archived',
                f"{_nm} ({_br}) · qty {_info.get('quantity', 0)} · {delete_type}",
                {'batch_id': batch_id, 'name': _nm, 'brand': _br,
                 'quantity': _info.get('quantity', 0),
                 'delete_type': delete_type},
                user_id=session.get('user_id'),
            )
        except Exception as _ne:
            print(f"[delete-notify] {_ne}")

        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400

# ===================== SALES API =====================
@app.route('/api/sales/products', methods=['GET'])
@login_required
def api_sales_products():
    category = request.args.get('category')
    exclude_category = request.args.get('exclude_category')
    
    conn = get_connection()
    cursor = conn.cursor()
    
    try:
        # Fetch products with their batches in one query
        query = """
            SELECT 
                p.id as product_id,
                p.name,
                p.brand,
                p.category,
                p.cost_price,
                p.selling_price,
                p.discount,
                p.stock,
                pb.id as batch_id,
                pb.remaining_quantity,
                pb.cost_price as batch_cost,
                pb.selling_price as batch_selling,
                pb.discount as batch_discount,
                pb.date as batch_date,
                pb.claimed_quantity,
                pb.is_faulty,
                pb.quantity as batch_quantity
            FROM products p
            LEFT JOIN purchase_batches pb ON p.id = pb.product_id AND pb.remaining_quantity > 0
            WHERE p.stock > 0
            AND NOT EXISTS (
                SELECT 1 FROM deleted_products dp 
                WHERE dp.product_id = p.id 
                AND dp.action = 'PERMANENTLY DELETED' 
                AND dp.source = 'product'
            )
        """
        params = []
        
        if category:
            query += " AND p.category = %s"
            params.append(category)
        if exclude_category:
            query += " AND p.category != %s"
            params.append(exclude_category)
        
        query += " ORDER BY p.name ASC, pb.date ASC"
        
        cursor.execute(query, params)
        rows = cursor.fetchall()
        
        # Group by product
        product_map = {}
        for row in rows:
            product_id = row[0]
            if product_id not in product_map:
                product_map[product_id] = {
                    'product_id': product_id,
                    'name': row[1],
                    'brand': row[2] or '',
                    'category': row[3] or '',
                    'cost_price': float(row[4] or 0),
                    'selling_price': float(row[5] or 0),
                    'discount': float(row[6] or 0),
                    'stock': 0,
                    'batches': []
                }
            # Add batch if exists
            if row[8] is not None:  # batch_id exists
                product_map[product_id]['batches'].append({
                    'batch_id': row[8],
                    'remaining_quantity': int(row[9] or 0),
                    'cost_price': float(row[10] or 0),
                    'selling_price': float(row[11] or 0),
                    'discount': float(row[12] or 0),
                    'date': row[13].isoformat() if row[13] else None,
                    'claimed_quantity': int(row[14] or 0),
                    'is_faulty': row[15] or False,
                    'batch_quantity': int(row[16] or 0)
                })
                # Accumulate stock from batches
                product_map[product_id]['stock'] += int(row[9] or 0)
        
        result = list(product_map.values())
        
        # Also include products with stock but no batches (legacy)
        # They will have stock > 0 but no batches – the frontend will create a fallback
        return jsonify(result)
        
    except Exception as e:
        print(f"❌ Error in api_sales_products: {str(e)}")
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()
@app.route('/api/sales/batches/<int:product_id>', methods=['GET'])
@login_required
def api_sales_batches(product_id):
    batches = get_batches_for_product(product_id)
    return jsonify(batches)

@app.route('/api/sales/batches/by_name', methods=['GET'])
@login_required
def api_sales_batches_by_name():
    name = request.args.get('name')
    brand = request.args.get('brand', '')
    
    if not name:
        return jsonify([])
    
    conn = get_connection()
    cursor = conn.cursor()
    
    try:
        if brand:
            cursor.execute("""
                SELECT pb.id, pb.product_id, pb.quantity, pb.remaining_quantity, 
                       pb.cost_price, pb.selling_price, pb.discount, pb.date,
                       pb.is_faulty, pb.claimed_quantity,
                       p.name, p.brand
                FROM purchase_batches pb
                JOIN products p ON p.id = pb.product_id
                WHERE p.name = %s AND p.brand = %s
                AND pb.remaining_quantity > 0
                AND NOT EXISTS (
                    SELECT 1 FROM deleted_products dp 
                    WHERE dp.product_id = p.id 
                    AND dp.action IN ('PERMANENTLY DELETED', 'PRODUCT DELETED')
                    AND dp.source = 'product'
                )
                ORDER BY pb.date ASC
            """, (name, brand))
        else:
            cursor.execute("""
                SELECT pb.id, pb.product_id, pb.quantity, pb.remaining_quantity, 
                       pb.cost_price, pb.selling_price, pb.discount, pb.date,
                       pb.is_faulty, pb.claimed_quantity,
                       p.name, p.brand
                FROM purchase_batches pb
                JOIN products p ON p.id = pb.product_id
                WHERE p.name = %s
                AND pb.remaining_quantity > 0
                AND NOT EXISTS (
                    SELECT 1 FROM deleted_products dp 
                    WHERE dp.product_id = p.id 
                    AND dp.action IN ('PERMANENTLY DELETED', 'PRODUCT DELETED')
                    AND dp.source = 'product'
                )
                ORDER BY pb.date ASC
            """, (name,))
        
        rows = cursor.fetchall()
        
        result = []
        for r in rows:
            result.append({
                'batch_id': r[0],
                'product_id': r[1],
                'batch_quantity': r[2],
                'remaining_quantity': r[3],
                'cost_price': float(r[4]),
                'selling_price': float(r[5]),
                'discount': float(r[6]),
                'date': r[7].isoformat() if r[7] else None,
                'is_faulty': r[8] or False,
                'claimed_quantity': r[9] or 0,
                'product_name': r[10],
                'product_brand': r[11]
            })
        
        return jsonify(result)
        
    except Exception as e:
        print(f"❌ Error fetching batches by name: {str(e)}")
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@app.route('/api/sales/complete', methods=['POST'])
@login_required
def api_sales_complete():
    data = request.json
    cart_items = data.get('cart_items', [])
    sale_datetime = data.get('sale_datetime')
    selected_batches = data.get('selected_batches', [])
    payment_method = data.get('payment_method', 'cash')
    cheque_number = data.get('cheque_number')
    
    user_id = session.get('user_id')

    # ============================================================
    #  CLAIMED_STOCK_GUARD
    #  Verify every selected batch has enough GOOD stock
    #  (remaining - claimed) before we touch the DB.
    #  Without this, a client can sell a claimed/faulty unit and
    #  corrupt every downstream number on that batch.
    # ============================================================
    try:
        _guard_conn = get_connection()
        _guard_cur = _guard_conn.cursor()
        for sb in selected_batches:
            bid = sb.get('batch_id')
            qty = int(sb.get('qty', 0) or 0)
            if not bid or qty <= 0:
                continue
            _guard_cur.execute(
                "SELECT remaining_quantity, claimed_quantity FROM purchase_batches WHERE id = %s",
                (bid,)
            )
            _grow = _guard_cur.fetchone()
            if not _grow:
                _guard_conn.close()
                return jsonify({
                    'success': False,
                    'error': f'Batch #{bid} not found'
                }), 400
            _remaining, _claimed = int(_grow[0] or 0), int(_grow[1] or 0)
            _good = max(_remaining - _claimed, 0)
            if qty > _good:
                _guard_conn.close()
                return jsonify({
                    'success': False,
                    'error': (
                        f'Batch #{bid} only has {_good} good unit(s) available '
                        f'(remaining {_remaining}, claimed {_claimed}). '
                        f'Cannot sell {qty}.'
                    )
                }), 400
        _guard_conn.close()
    except Exception as _guard_err:
        try: _guard_conn.close()
        except: pass
        return jsonify({
            'success': False,
            'error': f'Stock check failed: {_guard_err}'
        }), 500

    try:
        result = create_multi_sale(
            cart_items, 
            sale_datetime, 
            selected_batches,
            payment_method,
            cheque_number,
            user_id=user_id
        )
        
        receipt_cart = []
        # SALE COMPLETE NOTIFICATION
        try:
            _items_cnt = len(cart_items)
            _tot = result.get('total', 0)
            add_notification(
                'sale_completed',
                f'\U0001F4B0 Sale #{result["sale_id"]}',
                f'{_items_cnt} item(s) \u00b7 \u20b5{_tot:.2f} \u00b7 {payment_method}',
                {'sale_id': result['sale_id'], 'total': float(_tot),
                 'payment_method': payment_method},
                user_id=session.get('user_id'),
            )
        except Exception as _ne:
            print(f"[sale_completed-notify] {_ne}")

        for idx, item in enumerate(cart_items):
            product_batches = []
            # ✅ FIX: Get product_id from the product object
            product_id_from_item = item['product'].get('product_id') or item['product'].get('id')
            
            for sb in selected_batches:
                # ✅ Compare with product_id_from_item
                if sb.get('product_id') == product_id_from_item:
                    batch_info = get_batch_by_id(sb['batch_id'])
                    if batch_info:
                        product_batches.append({
                            'batch_id': sb['batch_id'],
                            'qty': sb['qty'],
                            'batch': batch_info
                        })
            receipt_cart.append({
                'product': item['product'],
                'qty': item['qty'],
                'discount': item['discount'],
                'selected_batches': product_batches
            })
        
        receipt_file, receipt_text = generate_receipt_multi(
            receipt_cart, 
            result['total'],
            payment_method,
            cheque_number
        )
        
        return jsonify({
            'success': True,
            'sale_id': result['sale_id'],
            'total': result['total'],
            'date': result['date'],
            'receipt_text': receipt_text,
            'receipt_file': receipt_file,
            'payment_method': payment_method,
            'cheque_number': cheque_number
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400
# ===================== REVERSE SALE API =====================
@app.route('/api/sales/reverse/<int:sale_id>', methods=['POST'])
@login_required
def api_reverse_sale(sale_id):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT reversed FROM sales WHERE id = %s", (sale_id,))
        row = cursor.fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'Sale not found'}), 404
        if row[0] == 1:
            return jsonify({'success': False, 'error': 'Sale already reversed'}), 400
        cursor.execute("""
            SELECT product_id, batch_id, quantity, cost_price, selling_price, profit
            FROM sales_items
            WHERE sale_id = %s
        """, (sale_id,))
        items = cursor.fetchall()
        if not items:
            return jsonify({'success': False, 'error': 'No items found for this sale'}), 400
        for item in items:
            product_id, batch_id, qty, cost_price, selling_price, profit = item
            cursor.execute("""
                UPDATE purchase_batches
                SET remaining_quantity = remaining_quantity + %s
                WHERE id = %s
            """, (qty, batch_id))
            update_product_stock(cursor, product_id)
        cursor.execute("UPDATE sales SET reversed = 1 WHERE id = %s", (sale_id,))
        conn.commit()
        try:
            add_notification(
                'sale_reversed',
                f'↺ Sale #{sale_id} reversed',
                f'{len(items)} item(s) restored',
                {'sale_id': sale_id},
                user_id=session.get('user_id'),
            )
        except Exception:
            pass
        return jsonify({'success': True})
    except Exception as e:
        conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()

@app.route('/api/sales/reverse_items', methods=['POST'])
@login_required
def api_reverse_sale_items():
    import traceback
    data = request.json
    sale_id = data.get('sale_id')
    items_to_reverse = data.get('items', [])
    if not sale_id or not items_to_reverse:
        return jsonify({'success': False, 'error': 'Missing sale_id or items'}), 400
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT reversed, subtotal, discount, total, profit FROM sales WHERE id = %s", (sale_id,))
        row = cursor.fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'Sale not found'}), 404
        if row[0] == 1:
            return jsonify({'success': False, 'error': 'Sale already fully reversed'}), 400
        original_subtotal = row[1]
        original_discount = row[2]
        original_net_profit = row[4]
        reversed_subtotal = 0
        reversed_profit_gross = 0
        for item in items_to_reverse:
            batch_id = item['batch_id']
            qty = item['quantity']
            cursor.execute("SELECT product_id, selling_price FROM purchase_batches WHERE id = %s", (batch_id,))
            batch_row = cursor.fetchone()
            if not batch_row:
                raise ValueError(f"Batch {batch_id} not found")
            product_id = batch_row[0]
            selling_price = batch_row[1]
            cursor.execute("SELECT cost_price, profit FROM sales_items WHERE sale_id = %s AND batch_id = %s", (sale_id, batch_id))
            item_row = cursor.fetchone()
            if not item_row:
                raise ValueError(f"Sales item for batch {batch_id} not found")
            cost_price = item_row[0]
            item_gross_profit = item_row[1]
            item_subtotal = selling_price * qty
            reversed_subtotal += item_subtotal
            reversed_profit_gross += item_gross_profit
            cursor.execute("UPDATE purchase_batches SET remaining_quantity = remaining_quantity + %s WHERE id = %s", (qty, batch_id))
            cursor.execute("DELETE FROM sales_items WHERE sale_id = %s AND batch_id = %s", (sale_id, batch_id))
            update_product_stock(cursor, product_id)
        new_subtotal = original_subtotal - reversed_subtotal
        new_gross_profit = original_net_profit + original_discount - reversed_profit_gross
        if original_subtotal > 0:
            new_discount = original_discount * (new_subtotal / original_subtotal)
        else:
            new_discount = 0
        new_net_profit = new_gross_profit - new_discount
        new_total = new_subtotal - new_discount
        if new_total < 0:
            new_total = 0
        if new_subtotal == 0:
            cursor.execute("UPDATE sales SET reversed = 1 WHERE id = %s", (sale_id,))
        else:
            cursor.execute("""
                UPDATE sales
                SET subtotal = %s, discount = %s, total = %s, profit = %s
                WHERE id = %s
            """, (new_subtotal, new_discount, new_total, new_net_profit, sale_id))
        conn.commit()
        return jsonify({'success': True})
    except Exception as e:
        conn.rollback()
        print("ERROR in reverse_items:")
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()

# ===================== TODAY'S SALES API =====================
@app.route('/api/today_sales', methods=['GET'])
@login_required
def api_today_sales():
    period = request.args.get('period', 'daily')
    start_date = request.args.get('start_date')
    end_date = request.args.get('end_date')
    category = request.args.get('category')
    exclude_category = request.args.get('exclude_category')
    batch_id = request.args.get('batch_id', type=int)   # ✅ NEW

    conn = get_connection()
    cursor = conn.cursor()

    # ATTACH is SQLite-only. On Postgres the users table lives in the
    # same schema, so we use the plain name.
    _AUTH_TABLE = _auth_users_table()
    if not _pg_backend():
        try:
            from database.db import AUTH_DB_PATH
            cursor.execute("ATTACH DATABASE ? AS auth", (AUTH_DB_PATH,))
        except Exception as _attach_err:
            print(f'[today_sales] ATTACH auth.db: {_attach_err}')
            try: conn.rollback()
            except Exception: pass

    try:
        select_clause = """
            SELECT 
                sales.id, 
                products.name, 
                products.brand, 
                products.category,
                sales_items.quantity, 
                sales_items.selling_price,
                sales_items.quantity * sales_items.selling_price AS subtotal,
                sales.discount, 
                sales.total, 
                COALESCE(sales_items.profit, 0) as profit,
                COALESCE(purchase_batches.id, -1) as batch_id,
                COALESCE(purchase_batches.cost_price, sales_items.cost_price, 0) as cost_price,
                sales.date,
                CASE
                    WHEN sales_items.batch_id IS NULL THEN 2
                    WHEN purchase_batches.id IS NULL THEN 1
                    ELSE 0
                END as batch_state,
                COALESCE(sales.profit, 0) as net_profit,
                COALESCE(sales.payment_method, 'cash') as payment_method,
                sales.cheque_number,
                u.username
        """
        from_clause = f"""
            FROM sales
            JOIN sales_items ON sales.id = sales_items.sale_id
            JOIN products ON products.id = sales_items.product_id
            LEFT JOIN purchase_batches ON purchase_batches.id = sales_items.batch_id
            LEFT JOIN {_AUTH_TABLE} u ON sales.user_id = u.id
        """
        # ✅ Use integer comparison (reversed = 0)
        where_conditions = ["sales.reversed = 0"]
        params = []

        _is_pg = _pg_backend()
        if start_date and end_date:
            where_conditions.append(
                "CAST(sales.date AS date) BETWEEN CAST(%s AS date) AND CAST(%s AS date)"
                if _is_pg else
                "DATE(sales.date) BETWEEN DATE(%s) AND DATE(%s)"
            )
            params.extend([start_date, end_date])
        else:
            if period == 'daily':
                where_conditions.append(
                    "CAST(sales.date AS date) = CURRENT_DATE"
                    if _is_pg else
                    "DATE(sales.date) = DATE('now')"
                )
            elif period == 'weekly':
                where_conditions.append(
                    "CAST(sales.date AS date) >= CURRENT_DATE - INTERVAL '6 days'"
                    if _is_pg else
                    "DATE(sales.date) >= DATE('now', '-6 days')"
                )
            elif period == 'monthly':
                where_conditions.append(
                    "to_char(sales.date, 'YYYY-MM') = to_char(CURRENT_DATE, 'YYYY-MM')"
                    if _is_pg else
                    "strftime('%Y-%m', sales.date) = strftime('%Y-%m', 'now')"
                )
            elif period == 'yearly':
                where_conditions.append(
                    "to_char(sales.date, 'YYYY') = to_char(CURRENT_DATE, 'YYYY')"
                    if _is_pg else
                    "strftime('%Y', sales.date) = strftime('%Y', 'now')"
                )
            # 'all' – no date filter

        if category:
            where_conditions.append("products.category = %s")
            params.append(category)
        if exclude_category:
            where_conditions.append("products.category != %s")
            params.append(exclude_category)
        if batch_id:   # ✅ NEW
            where_conditions.append("sales_items.batch_id = %s")
            params.append(batch_id)

        where_clause = " AND ".join(where_conditions)
        query = f"{select_clause} {from_clause} WHERE {where_clause} ORDER BY sales.date DESC"

        cursor.execute(query, params)
        rows = cursor.fetchall()
        sales_data = []
        for r in rows:
            sales_data.append({
                'sale_id': r[0],
                'name': r[1],
                'brand': r[2] or '',
                'category': r[3] or '',
                'quantity': r[4],
                'selling_price': float(r[5]),
                'subtotal': float(r[6]),
                'discount': float(r[7]),
                'total': float(r[8]),
                'profit': float(r[9]),
                'batch_id': r[10],
                'cost_price': float(r[11]) if r[11] is not None else 0,
                'sale_date': r[12].isoformat() if hasattr(r[12], 'isoformat') else str(r[12]),
                'batch_state': int(r[13] or 0),   # 0=normal, 1=batch deleted, 2=no batch
                'is_deleted_batch': (int(r[13] or 0) == 1),
                'net_profit': float(r[14]) if r[14] is not None else 0,
                'payment_method': r[15] if len(r) > 15 else 'cash',
                'cheque_number': r[16] if len(r) > 16 else None,
                'username': r[17] if len(r) > 17 else 'Unknown'
            })
        return jsonify(sales_data)

    except Exception as e:
        app.logger.error(f"Error in today_sales API: {str(e)}")
        try: conn.rollback()
        except Exception: pass
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500
    finally:
        try:
            try: conn.rollback()
            except Exception: pass
            conn.close()
        except Exception: pass
@app.route('/api/today_sales/pdf', methods=['POST'])
@login_required
def api_today_sales_pdf():
    data = request.json
    sales_data = data.get('sales_data', [])
    period_text = data.get('period_text', 'Sales Report')
    summary = data.get('summary', '')
    is_admin = data.get('is_admin', False)

    if not sales_data:
        return jsonify({'error': 'No data to export'}), 400

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4),
                            rightMargin=12, leftMargin=12,
                            topMargin=20, bottomMargin=20)
    styles = getSampleStyleSheet()
    elements = []

    elements.append(Paragraph("Sales Report", styles['Title']))
    elements.append(Spacer(1, 0.2*cm))
    elements.append(Paragraph(period_text, styles['Normal']))
    elements.append(Spacer(1, 0.2*cm))

    # ---------- Compute totals with safe conversion ----------
    seen_sales = set()
    total_sales = 0.0
    total_discount = 0.0
    total_profit = 0.0
    total_items = 0
    cash_total = 0.0
    momo_total = 0.0
    cheque_total = 0.0

    for sale in sales_data:
        sale_id = sale.get('sale_id')
        if sale_id not in seen_sales:
            total_sales += float(sale.get('total', 0) or 0)
            total_discount += float(sale.get('discount', 0) or 0)
            total_profit += float(sale.get('net_profit', 0) or 0)
            seen_sales.add(sale_id)
            method = (sale.get('payment_method', 'cash') or 'cash').lower()
            sale_total = float(sale.get('total', 0) or 0)
            if method == 'cash' or method == '':
                cash_total += sale_total
            elif method == 'momo':
                momo_total += sale_total
            elif method == 'cheque':
                cheque_total += sale_total
            else:
                cash_total += sale_total
        total_items += int(sale.get('quantity', 0) or 0)

    # ---------- Prepare table with text wrapping ----------
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.enums import TA_LEFT

    # Smaller font, tighter layout
    cell_style = ParagraphStyle(
        'CellStyle',
        fontName='Helvetica',
        fontSize=6,
        leading=7,
        alignment=TA_LEFT,
        wordWrap='LTR'
    )
    header_style = ParagraphStyle(
        'HeaderStyle',
        fontName='Helvetica-Bold',
        fontSize=7,
        leading=8,
        alignment=TA_LEFT,
        wordWrap='LTR'
    )

    # ---------- Column widths in cm – enough for long names, with padding ----------
    if is_admin:
        headers = ["Name", "Brand", "Category", "Qty", "Price", "Subtotal",
                   "Discount", "Total", "Profit", "Batch", "Cost", "Sale Date",
                   "Payment", "Status", "User"]
        col_widths = [
            3.5 * cm,   # Name
            2.5 * cm,   # Brand
            2.0 * cm,   # Category
            1.0 * cm,   # Qty
            1.5 * cm,   # Price
            2.0 * cm,   # Subtotal
            1.5 * cm,   # Discount
            2.0 * cm,   # Total
            1.5 * cm,   # Profit
            1.5 * cm,   # Batch
            1.5 * cm,   # Cost
            2.5 * cm,   # Sale Date
            2.0 * cm,   # Payment
            1.5 * cm,   # Status
            2.0 * cm    # User
        ]
    else:
        headers = ["Name", "Brand", "Category", "Qty", "Price", "Subtotal",
                   "Discount", "Total", "Batch", "Sale Date", "Payment", "Status", "User"]
        col_widths = [
            4.0 * cm,   # Name
            3.0 * cm,   # Brand
            2.0 * cm,   # Category
            1.0 * cm,   # Qty
            1.5 * cm,   # Price
            2.0 * cm,   # Subtotal
            1.5 * cm,   # Discount
            2.0 * cm,   # Total
            1.5 * cm,   # Batch
            3.0 * cm,   # Sale Date
            2.0 * cm,   # Payment
            1.5 * cm,   # Status
            2.0 * cm    # User
        ]

    header_cells = [Paragraph(h, header_style) for h in headers]
    table_data = [header_cells]

    for sale in sales_data:
        selling_price = float(sale.get('selling_price', 0) or 0)
        cost_price = float(sale.get('cost_price', 0) or 0)
        quantity = int(sale.get('quantity', 0) or 0)
        subtotal = float(sale.get('subtotal', 0) or 0)
        discount = float(sale.get('discount', 0) or 0)
        total = float(sale.get('total', 0) or 0)
        item_profit = (selling_price - cost_price) * quantity if is_admin else 0

        status = "Deleted Batch" if sale.get('is_deleted_batch') else "Active"
        payment_display = sale.get('payment_method', 'cash').upper()
        if sale.get('cheque_number'):
            payment_display += f" #{sale['cheque_number']}"

        row = [
            Paragraph(str(sale.get('name', '') or ''), cell_style),
            Paragraph(str(sale.get('brand', '') or ''), cell_style),
            Paragraph(str(sale.get('category', '') or ''), cell_style),
            Paragraph(str(quantity), cell_style),
            Paragraph(f"₵{selling_price:.2f}", cell_style),
            Paragraph(f"₵{subtotal:.2f}", cell_style),
            Paragraph(f"₵{discount:.2f}", cell_style),
            Paragraph(f"₵{total:.2f}", cell_style),
        ]

        if is_admin:
            row.append(Paragraph(f"₵{item_profit:.2f}", cell_style))
            batch_id = sale.get('batch_id', -1)
            row.append(Paragraph(str(batch_id if batch_id != -1 else 'DELETED'), cell_style))
            row.append(Paragraph(f"₵{cost_price:.2f}", cell_style))
        else:
            batch_id = sale.get('batch_id', -1)
            row.append(Paragraph(str(batch_id if batch_id != -1 else 'DELETED'), cell_style))

        row.extend([
            Paragraph(str(sale.get('sale_date', '') or ''), cell_style),
            Paragraph(payment_display, cell_style),
            Paragraph(status, cell_style),
            Paragraph(str(sale.get('username', 'Unknown') or ''), cell_style)
        ])

        table_data.append(row)

    # ---------- Build table with minimal padding and splitByRow ----------
    table = Table(table_data, repeatRows=1, splitByRow=1, hAlign='LEFT', colWidths=col_widths)
    style = TableStyle([
        ('BACKGROUND', (0,0), (-1,0), colors.HexColor("#1E3A5F")),
        ('TEXTCOLOR', (0,0), (-1,0), colors.whitesmoke),
        ('GRID', (0,0), (-1,-1), 0.4, colors.black),
        ('FONTSIZE', (0,0), (-1,-1), 6),
        ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
        ('ALIGN', (3,1), (-1,-1), 'CENTER'),
        ('LEFTPADDING', (0,0), (-1,-1), 1),
        ('RIGHTPADDING', (0,0), (-1,-1), 1),
    ])
    for i in range(1, len(table_data)):
        bg = colors.whitesmoke if i % 2 == 0 else colors.lightgrey
        style.add('BACKGROUND', (0,i), (-1,i), bg)
    table.setStyle(style)
    elements.append(table)

    # ---------- Summary section ----------
    elements.append(Spacer(1, 0.5*cm))
    elements.append(Paragraph("📊 Summary", styles["Heading2"]))
    elements.append(Spacer(1, 0.2*cm))

    summary_data = [
        ["Metric", "Value"],
        ["🧾 Total Sales", f"₵{total_sales:.2f}"],
        ["📦 Total Items", str(total_items)],
        ["📉 Total Discount", f"₵{total_discount:.2f}"],
        ["💵 Cash Payments", f"₵{cash_total:.2f}"],
        ["📱 MoMo Payments", f"₵{momo_total:.2f}"],
        ["📝 Cheque Payments", f"₵{cheque_total:.2f}"]
    ]
    if is_admin:
        # total_profit is a float from the loop
        summary_data.insert(4, ["📈 Net Profit", f"₵{total_profit:.2f}"])

    summary_table = Table(summary_data, colWidths=[6*cm, 6*cm], hAlign='CENTER')
    summary_table.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,0), colors.HexColor("#1E3A5F")),
        ('TEXTCOLOR', (0,0), (-1,0), colors.whitesmoke),
        ('FONTNAME', (0,0), (-1,0), 'Helvetica-Bold'),
        ('FONTSIZE', (0,0), (-1,-1), 9),
        ('ALIGN', (0,0), (-1,-1), 'CENTER'),
        ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
        ('GRID', (0,0), (-1,-1), 0.5, colors.black),
        ('BACKGROUND', (1,1), (1,-1), colors.lightgrey),
        ('TEXTCOLOR', (1,1), (1,-1), colors.black),
        ('BACKGROUND', (0,1), (0,-1), colors.whitesmoke),
    ]))
    elements.append(summary_table)

    try:
        doc.build(elements)
    except Exception as e:
        # If anything still fails, return a clear error
        print(f"❌ PDF build error: {str(e)}")
        raise

    buffer.seek(0)
    return send_file(buffer, as_attachment=True,
                     download_name=f"SalesReport_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf",
                     mimetype='application/pdf')
# ===================== ANALYTICS API =====================
@app.route('/api/analytics/summary', methods=['GET'])
@login_required
def api_analytics_summary():
    period = request.args.get('period', 'daily')
    start_date = request.args.get('start_date')
    end_date = request.args.get('end_date')

    conn = get_connection()
    cursor = conn.cursor()

    if start_date and end_date:
        cursor.execute("""
            SELECT 
                COALESCE(SUM(s.total), 0),
                COALESCE(SUM(s.discount), 0),
                COALESCE(SUM(s.profit), 0),
                COALESCE(SUM(si.quantity), 0)
            FROM sales s
            LEFT JOIN sales_items si ON s.id = si.sale_id
            WHERE DATE(s.date) BETWEEN DATE(%s) AND DATE(%s)
            AND s.reversed = 0
        """, (start_date, end_date))
    elif period == 'weekly':
        cursor.execute("""
            SELECT 
                COALESCE(SUM(s.total), 0),
                COALESCE(SUM(s.discount), 0),
                COALESCE(SUM(s.profit), 0),
                COALESCE(SUM(si.quantity), 0)
            FROM sales s
            LEFT JOIN sales_items si ON s.id = si.sale_id
            WHERE DATE(s.date) >= DATE('now', '-6 days')
            AND s.reversed = 0
        """)
    elif period == 'monthly':
        cursor.execute("""
            SELECT 
                COALESCE(SUM(s.total), 0),
                COALESCE(SUM(s.discount), 0),
                COALESCE(SUM(s.profit), 0),
                COALESCE(SUM(si.quantity), 0)
            FROM sales s
            LEFT JOIN sales_items si ON s.id = si.sale_id
            WHERE strftime('%Y-%m', s.date) = strftime('%Y-%m', 'now')
            AND s.reversed = 0
        """)
    elif period == 'yearly':
        cursor.execute("""
            SELECT 
                COALESCE(SUM(s.total), 0),
                COALESCE(SUM(s.discount), 0),
                COALESCE(SUM(s.profit), 0),
                COALESCE(SUM(si.quantity), 0)
            FROM sales s
            LEFT JOIN sales_items si ON s.id = si.sale_id
            WHERE strftime('%Y', s.date) = strftime('%Y', 'now')
            AND s.reversed = 0
        """)
    elif period == 'all':
        cursor.execute("""
            SELECT 
                COALESCE(SUM(s.total), 0),
                COALESCE(SUM(s.discount), 0),
                COALESCE(SUM(s.profit), 0),
                COALESCE(SUM(si.quantity), 0)
            FROM sales s
            LEFT JOIN sales_items si ON s.id = si.sale_id
            WHERE s.reversed = 0
        """)
    else:
        cursor.execute("""
            SELECT 
                COALESCE(SUM(s.total), 0),
                COALESCE(SUM(s.discount), 0),
                COALESCE(SUM(s.profit), 0),
                COALESCE(SUM(si.quantity), 0)
            FROM sales s
            LEFT JOIN sales_items si ON s.id = si.sale_id
            WHERE DATE(s.date) = DATE('now')
            AND s.reversed = 0
        """)

    result = cursor.fetchone()
    conn.close()

    return jsonify({
        'items_sold': int(result[3] or 0),
        'subtotal': float(result[0] or 0),
        'discount': float(result[1] or 0),
        'total': float(result[0] or 0),
        'profit': float(result[2] or 0)
    })

@app.route('/api/analytics/trend', methods=['GET'])
@login_required
def api_analytics_trend():
    period = request.args.get('period', 'daily')
    start_date = request.args.get('start_date')
    end_date = request.args.get('end_date')

    conn = get_connection()
    cursor = conn.cursor()

    if start_date and end_date:
        cursor.execute("""
            SELECT 
                DATE(s.date) as label,
                COALESCE(SUM(s.total), 0) as sales_total,
                COALESCE(SUM(s.profit), 0) as profit_total
            FROM sales s
            WHERE DATE(s.date) BETWEEN DATE(%s) AND DATE(%s)
            AND s.reversed = 0
            GROUP BY DATE(s.date)
            ORDER BY label ASC
        """, (start_date, end_date))
    elif period == 'weekly':
        cursor.execute("""
            SELECT 
                DATE(s.date) as label,
                COALESCE(SUM(s.total), 0) as sales_total,
                COALESCE(SUM(s.profit), 0) as profit_total
            FROM sales s
            WHERE DATE(s.date) >= DATE('now', '-6 days')
            AND s.reversed = 0
            GROUP BY DATE(s.date)
            ORDER BY label ASC
        """)
    elif period == 'monthly':
        cursor.execute("""
            SELECT 
                DATE(s.date) as label,
                COALESCE(SUM(s.total), 0) as sales_total,
                COALESCE(SUM(s.profit), 0) as profit_total
            FROM sales s
            WHERE strftime('%Y-%m', s.date) = strftime('%Y-%m', 'now')
            AND s.reversed = 0
            GROUP BY DATE(s.date)
            ORDER BY label ASC
        """)
    elif period == 'yearly':
        cursor.execute("""
            SELECT 
                DATE_TRUNC('month', s.date) as label,
                COALESCE(SUM(s.total), 0) as sales_total,
                COALESCE(SUM(s.profit), 0) as profit_total
            FROM sales s
            WHERE strftime('%Y', s.date) = strftime('%Y', 'now')
            AND s.reversed = 0
            GROUP BY DATE_TRUNC('month', s.date)
            ORDER BY label ASC
        """)
    elif period == 'all':
        cursor.execute("""
            SELECT 
                DATE_TRUNC('month', s.date) as label,
                COALESCE(SUM(s.total), 0) as sales_total,
                COALESCE(SUM(s.profit), 0) as profit_total
            FROM sales s
            WHERE s.reversed = 0
            GROUP BY DATE_TRUNC('month', s.date)
            ORDER BY label ASC
            LIMIT 24
        """)
    else:
        cursor.execute("""
            SELECT 
                DATE(s.date) as label,
                COALESCE(SUM(s.total), 0) as sales_total,
                COALESCE(SUM(s.profit), 0) as profit_total
            FROM sales s
            WHERE DATE(s.date) = DATE('now')
            AND s.reversed = 0
            GROUP BY DATE(s.date)
            ORDER BY label ASC
        """)

    rows = cursor.fetchall()
    conn.close()

    result = []
    for row in rows:
        label = row[0]
        if period in ['yearly', 'all']:
            if hasattr(label, 'strftime'):
                label = label.strftime('%b %Y')
            else:
                label = str(label)
        else:
            if hasattr(label, 'strftime'):
                label = label.strftime('%Y-%m-%d')
            else:
                label = str(label)

        result.append({
            'label': str(label),
            'sales': float(row[1]),
            'profit': float(row[2])
        })

    return jsonify(result)

@app.route('/api/analytics/top_products', methods=['GET'])
@login_required
def api_analytics_top_products():
    period = request.args.get('period', 'daily')
    limit = int(request.args.get('limit', 10))
    start_date = request.args.get('start_date')
    end_date = request.args.get('end_date')

    conn = get_connection()
    cursor = conn.cursor()

    if start_date and end_date:
        cursor.execute("""
            SELECT 
                p.name, 
                COALESCE(p.brand, '') as brand, 
                COALESCE(p.category, '') as category, 
                COALESCE(SUM(si.quantity), 0) as qty
            FROM sales_items si
            JOIN sales s ON si.sale_id = s.id
            JOIN products p ON p.id = si.product_id
            WHERE DATE(s.date) BETWEEN DATE(%s) AND DATE(%s)
            AND s.reversed = 0
            AND NOT EXISTS (
                SELECT 1 FROM deleted_products dp 
                WHERE dp.product_id = p.id 
                AND dp.action = 'PERMANENTLY DELETED' 
                AND dp.source = 'product'
            )
            GROUP BY si.product_id, p.name, p.brand, p.category
            ORDER BY qty DESC
            LIMIT %s
        """, (start_date, end_date, limit))
    elif period == 'weekly':
        cursor.execute("""
            SELECT 
                p.name, 
                COALESCE(p.brand, '') as brand, 
                COALESCE(p.category, '') as category, 
                COALESCE(SUM(si.quantity), 0) as qty
            FROM sales_items si
            JOIN sales s ON si.sale_id = s.id
            JOIN products p ON p.id = si.product_id
            WHERE DATE(s.date) >= DATE('now', '-6 days')
            AND s.reversed = 0
            AND NOT EXISTS (
                SELECT 1 FROM deleted_products dp 
                WHERE dp.product_id = p.id 
                AND dp.action = 'PERMANENTLY DELETED' 
                AND dp.source = 'product'
            )
            GROUP BY si.product_id, p.name, p.brand, p.category
            ORDER BY qty DESC
            LIMIT %s
        """, (limit,))
    elif period == 'monthly':
        cursor.execute("""
            SELECT 
                p.name, 
                COALESCE(p.brand, '') as brand, 
                COALESCE(p.category, '') as category, 
                COALESCE(SUM(si.quantity), 0) as qty
            FROM sales_items si
            JOIN sales s ON si.sale_id = s.id
            JOIN products p ON p.id = si.product_id
            WHERE strftime('%Y-%m', s.date) = strftime('%Y-%m', 'now')
            AND s.reversed = 0
            AND NOT EXISTS (
                SELECT 1 FROM deleted_products dp 
                WHERE dp.product_id = p.id 
                AND dp.action = 'PERMANENTLY DELETED' 
                AND dp.source = 'product'
            )
            GROUP BY si.product_id, p.name, p.brand, p.category
            ORDER BY qty DESC
            LIMIT %s
        """, (limit,))
    elif period == 'yearly':
        cursor.execute("""
            SELECT 
                p.name, 
                COALESCE(p.brand, '') as brand, 
                COALESCE(p.category, '') as category, 
                COALESCE(SUM(si.quantity), 0) as qty
            FROM sales_items si
            JOIN sales s ON si.sale_id = s.id
            JOIN products p ON p.id = si.product_id
            WHERE strftime('%Y', s.date) = strftime('%Y', 'now')
            AND s.reversed = 0
            AND NOT EXISTS (
                SELECT 1 FROM deleted_products dp 
                WHERE dp.product_id = p.id 
                AND dp.action = 'PERMANENTLY DELETED' 
                AND dp.source = 'product'
            )
            GROUP BY si.product_id, p.name, p.brand, p.category
            ORDER BY qty DESC
            LIMIT %s
        """, (limit,))
    elif period == 'all':
        cursor.execute("""
            SELECT 
                p.name, 
                COALESCE(p.brand, '') as brand, 
                COALESCE(p.category, '') as category, 
                COALESCE(SUM(si.quantity), 0) as qty
            FROM sales_items si
            JOIN sales s ON si.sale_id = s.id
            JOIN products p ON p.id = si.product_id
            WHERE s.reversed = 0
            AND NOT EXISTS (
                SELECT 1 FROM deleted_products dp 
                WHERE dp.product_id = p.id 
                AND dp.action = 'PERMANENTLY DELETED' 
                AND dp.source = 'product'
            )
            GROUP BY si.product_id, p.name, p.brand, p.category
            ORDER BY qty DESC
            LIMIT %s
        """, (limit,))
    else:
        cursor.execute("""
            SELECT 
                p.name, 
                COALESCE(p.brand, '') as brand, 
                COALESCE(p.category, '') as category, 
                COALESCE(SUM(si.quantity), 0) as qty
            FROM sales_items si
            JOIN sales s ON si.sale_id = s.id
            JOIN products p ON p.id = si.product_id
            WHERE DATE(s.date) = DATE('now')
            AND s.reversed = 0
            AND NOT EXISTS (
                SELECT 1 FROM deleted_products dp 
                WHERE dp.product_id = p.id 
                AND dp.action = 'PERMANENTLY DELETED' 
                AND dp.source = 'product'
            )
            GROUP BY si.product_id, p.name, p.brand, p.category
            ORDER BY qty DESC
            LIMIT %s
        """, (limit,))

    rows = cursor.fetchall()
    conn.close()

    result = [{'name': r[0], 'brand': r[1] or '', 'category': r[2] or '', 'quantity': int(r[3])} for r in rows]
    return jsonify(result)

   # ===================== SETTINGS API =====================
from services.settings_service import (
    get_user_settings,
    update_user_settings,
    format_currency,
    format_date,
    init_app_settings_table,
    get_app_settings,
    update_app_settings,
    APP_SETTINGS_COLUMNS,
)

@app.route('/settings', methods=['GET'])
@login_required
def settings_page():
    return render_template('settings.html')

@app.route('/api/i18n/<lang>', methods=['GET'])
def api_i18n(lang):
    """
    Return the merged i18n dict for a language code (falls back to English).

    Public + defensive:
      - No @login_required so the shell can always fetch the dict even
        when its bearer token was invalidated by a server restart.
      - Wrapped in try/except and using json.dumps so a dict value that
        isn't JSON-serializable can't 500 the endpoint.
    """
    import json as _json
    try:
        from services.i18n import translations_for
        data = translations_for(lang)
        return app.response_class(
            _json.dumps(data, ensure_ascii=False),
            mimetype='application/json'
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        return app.response_class(
            _json.dumps({'error': str(e)}),
            status=500,
            mimetype='application/json'
        )


@app.route('/api/settings', methods=['GET'])
@login_required
def api_get_settings():
    user_id = session.get('user_id')
    try:
        settings = get_user_settings(user_id)
        return jsonify({'success': True, 'settings': settings})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/settings', methods=['POST'])
@login_required
def api_update_settings():
    user_id = session.get('user_id')
    data = request.json or {}

    # ============================================================
    #  BACKEND ROLE GUARD
    #  The /settings front-end already hides admin-only fields for
    #  non-admins, but that's cosmetic. This guard stops a devtools
    #  user from POSTing admin fields (currency, language, threshold)
    #  directly. Any field outside the caller's whitelist is dropped
    #  silently — we never reject the whole request, we just strip.
    # ============================================================
    is_admin = (
        session.get('role') == 'admin'
        or str(session.get('username') or '').lower() == 'oxbee'
    )

    USER_FIELDS = {'theme', 'font_size', 'font_family', 'font_weight'}
    ADMIN_FIELDS = {
        'currency_symbol', 'currency_code', 'language',
        'date_format', 'low_stock_threshold',
    }

    allowed = (USER_FIELDS | ADMIN_FIELDS) if is_admin else USER_FIELDS

    # Only keep fields the caller is allowed to touch
    filtered = {k: v for k, v in data.items() if k in allowed}

    if not filtered:
        return jsonify({
            'success': False,
            'error': 'No permitted settings to update'
        }), 400

    # Merge with existing so partial payloads (theme only) don't wipe
    # other columns when the service writes a full row.
    try:
        existing = get_user_settings(user_id) or {}
        merged = {**existing, **filtered}
        success = update_user_settings(user_id, merged)
        if success:
            return jsonify({'success': True, 'updated': list(filtered.keys())})
        else:
            return jsonify({'success': False, 'error': 'No settings to update'}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


def _default_settings():
    """Full default settings dict — used when no user is logged in
    (login page) so base.html's `settings.X` references never
    resolve to Undefined (which breaks the JS APP_SETTINGS object)."""
    return {
        'theme': 'auto',
        'currency_symbol': '₵',
        'currency_code': 'GHS',
        'language': 'en',
        'date_format': 'DD/MM/YYYY',
        'font_size': 'medium',
        'font_family': 'system',
        'font_weight': 'regular',
        'low_stock_threshold': 10,
    }


@app.route('/api/app_settings', methods=['GET'])
@login_required
def api_get_app_settings():
    return jsonify({'success': True, 'settings': get_app_settings()})


@app.route('/api/app_settings', methods=['POST'])
@login_required
def api_update_app_settings():
    is_admin = (
        session.get('role') == 'admin'
        or str(session.get('username') or '').lower() == 'oxbee'
    )
    if not is_admin:
        return jsonify({'success': False, 'error': 'Admin access required'}), 403
    data = request.json or {}
    # Developer credit: system admin (oxbee) only  [OX_DEV_GATE_V1]
    if str(session.get('username') or '').lower() != 'oxbee':
        data.pop('receipt_dev_name', None)
        data.pop('receipt_dev_contact', None)
    ok, keys, err = update_app_settings(data)
    if not ok:
        return jsonify({'success': False, 'error': err or 'Update failed'}), 400
    return jsonify({'success': True, 'updated': keys, 'settings': get_app_settings()})


@app.after_request
def _swap_cat_labels_html(response):
    """Swap Accessories/Accessory/Screens/Screen in visible text with
    admin-configured labels. Skips <script>, <style>, and comments."""
    try:
        ct = (response.content_type or "").lower()
        if "text/html" not in ct:
            return response
        body = response.get_data(as_text=True)
        if not any(w in body for w in ("Accessories","Accessory","Screens","Screen")):
            return response
        try:
            from services.i18n import _get_cat_labels, _apply_cat_labels
        except Exception:
            return response
        al, sl = _get_cat_labels()
        if al == "Accessories" and sl == "Screens":
            return response
        preserved = []
        def _stash(m):
            preserved.append(m.group(0))
            return "LCSTASH" + str(len(preserved) - 1) + "ENDSTASH"
        body = re.sub(r"<script\b[^>]*>.*?</script>", _stash, body, flags=re.DOTALL | re.IGNORECASE)
        body = re.sub(r"<style\b[^>]*>.*?</style>",   _stash, body, flags=re.DOTALL | re.IGNORECASE)
        body = re.sub(r"<!--.*?-->", _stash, body, flags=re.DOTALL)
        body = re.sub(r">([^<]*)<",
                      lambda m: ">" + _apply_cat_labels(m.group(1)) + "<",
                      body)
        # Swap display-only attributes (never value=, so form data stays raw)
        for attr in ("placeholder", "title", "aria-label"):
            pat = re.compile(r'(?<![-\w])' + attr + r'=(["\'])(.*?)\1', flags=re.DOTALL)
            body = pat.sub(lambda m: attr + '=' + m.group(1) + _apply_cat_labels(m.group(2)) + m.group(1), body)

        body = re.sub(r"LCSTASH(\d+)ENDSTASH",
                      lambda m: preserved[int(m.group(1))], body)
        response.set_data(body)
    except Exception as e:
        try: print("[cat-label] after_request: " + str(e))
        except Exception: pass
    return response

@app.context_processor
def inject_app_version():
    return {'app_version': app.config.get('APP_VERSION', '9.4')}

@app.context_processor
def inject_app_settings():
    """Expose app_settings to all templates so base.html can read labels
    + sidebar toggles without a separate fetch."""
    try:
        return {'app_settings': get_app_settings()}
    except Exception:
        return {'app_settings': {}}


@app.context_processor
def inject_settings():
    if 'user_id' in session:
        try:
            from services.settings_service import get_user_settings, format_currency, format_date
            settings = get_user_settings(session.get('user_id'))
            return {
                'settings': settings,
                'format_currency': lambda amount: format_currency(amount, session.get('user_id')),
                'format_date': lambda dt: format_date(dt, session.get('user_id'))
            }
        except:
            return {'settings': _default_settings()}
    return {'settings': _default_settings()}


# ===================== I18N CONTEXT PROCESSOR =====================
@app.context_processor
def inject_i18n():
    """
    Inject a language-bound `t()` into every template, plus the current
    language code and a serialised dict for JS.

    Usage in templates:
        {{ t('nav.dashboard') }}
        {{ t('settings.low_stock.preset', n=5) }}
    """
    try:
        from services.i18n import make_translator, translations_for, DEFAULT_LANG
    except Exception:
        # i18n module missing — return a no-op t() so templates never crash
        def _noop(key, **kw):
            return key
        return {'t': _noop, 'current_language': 'en', 'i18n_dict': {}}

    lang = 'en'
    user_id = session.get('user_id')
    if user_id:
        try:
            from services.settings_service import get_language
            lang = get_language(user_id) or DEFAULT_LANG
        except Exception:
            lang = DEFAULT_LANG

    # For anonymous users (login page), still translate — the EN dict
    # is the fallback, so login screen shows proper labels, not raw keys.
    if user_id:
        _translator = make_translator(user_id)
    else:
        try:
            _en = translations_for('en')
            def _translator(key, **kw):
                s = _en.get(key, key)
                if kw and isinstance(s, str):
                    for _k, _v in kw.items():
                        s = s.replace('{' + str(_k) + '}', str(_v))
                return s
        except Exception:
            _translator = lambda k, **kw: k

    return {
        't': _translator,
        'current_language': lang,
        'i18n_dict': translations_for(lang),
    }


# ===================== ARCHIVE API =====================
@app.route('/api/archive', methods=['GET'])
@login_required
def api_archive():
    status_filter = request.args.get('status', 'ALL')
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 50, type=int)
    search = request.args.get('search', '').strip()
    
    print(f"📁 Archive API called with status: {status_filter}, page: {page}, per_page: {per_page}")
    
    conn = get_connection()
    cursor = conn.cursor()
    
    try:
        conn.rollback()
        
        offset = (page - 1) * per_page
        search_pattern = f"%{search}%" if search else None
        
        # -------------------- GET ACTIVE PRODUCTS (only when status_filter is ALL or ACTIVE) --------------------
        active_items = []
        active_count = 0
        
        if status_filter == 'ALL' or status_filter == 'ACTIVE':
            active_query = """
                SELECT 
                    id,
                    name,
                    brand,
                    category,
                    cost_price,
                    selling_price,
                    stock,
                    discount
                FROM products
                WHERE NOT EXISTS (
                    SELECT 1 FROM deleted_products dp 
                    WHERE dp.product_id = products.id 
                    AND dp.action = 'PERMANENTLY DELETED' 
                    AND dp.source = 'product'
                )
            """
            active_params = []
            
            if search:
                active_query += " AND (LOWER(COALESCE(name,'')) LIKE LOWER(%s) OR LOWER(COALESCE(brand,'')) LIKE LOWER(%s))"
                active_params.extend([search_pattern, search_pattern])
            
            # Get count
            count_query = f"SELECT COUNT(*) FROM ({active_query}) sub"
            cursor.execute(count_query, active_params)
            active_count = cursor.fetchone()[0]
            
            # Get paginated active products
            active_query += f" ORDER BY name ASC LIMIT {per_page} OFFSET {offset}"
            cursor.execute(active_query, active_params)
            active_rows = cursor.fetchall()
            
            print(f"✅ Found {active_count} active products, showing {len(active_rows)}")
            
            # Process active items
            for r in active_rows:
                product_id = r[0]
                
                # Get claims for this product (limited to 5 per product for performance)
                claims_data = []
                try:
                    cursor.execute("""
                        SELECT 
                            c.id,
                            c.batch_id,
                            c.issue_type,
                            c.description,
                            c.quantity,
                            c.status,
                            c.created_at
                        FROM claims c
                        WHERE c.product_id = %s AND c.status = 'active'
                        ORDER BY c.created_at DESC
                        LIMIT 5
                    """, (product_id,))
                    claims = cursor.fetchall()
                    for claim in claims:
                        claims_data.append({
                            "claim_id": claim[0],
                            "batch_id": claim[1],
                            "issue_type": claim[2],
                            "description": claim[3],
                            "quantity": claim[4],
                            "status": claim[5],
                            "created_at": claim[6]
                        })
                except Exception as claim_err:
                    print(f"⚠️ Could not fetch claims for product {product_id}: {str(claim_err)}")
                    conn.rollback()
                
                active_items.append({
                    'id': None,
                    'name': r[1],
                    'brand': r[2] or '',
                    'category': r[3] or '',
                    'cost': float(r[4] or 0),
                    'price': float(r[5] or 0),
                    'stock': int(r[6] or 0),
                    'discount': float(r[7] or 0),
                    'action': 'ACTIVE',
                    'date': '',
                    'source': 'active',
                    'is_permanent': False,
                    'batch_id': None,
                    'batch_quantity': None,
                    'batch_remaining': None,
                    'product_id': r[0],
                    'claims': claims_data,
                    'has_claims': len(claims_data) > 0,
                    'total_claimed': sum(c['quantity'] for c in claims_data) if claims_data else 0
                })
        
        # -------------------- GET DELETED RECORDS (only when status_filter is ALL or a specific status) --------------------
        deleted_items = []
        deleted_count = 0
        
        # Show deleted records for ALL status or specific statuses
        show_deleted = status_filter == 'ALL' or status_filter in ['DELETED', 'PRODUCT DELETED', 'BATCH DELETED', 'PERMANENTLY DELETED', 'UPDATED']
        
        if show_deleted:
            deleted_query = """
                SELECT 
                    id, name, brand, cost_price, selling_price, stock, 
                    category, discount, action, deleted_at, batch_id, 
                    batch_quantity, batch_remaining, product_id, source
                FROM deleted_products
                WHERE 1=1
            """
            deleted_params = []
            
            if search:
                deleted_query += " AND (LOWER(COALESCE(name,'')) LIKE LOWER(%s) OR LOWER(COALESCE(brand,'')) LIKE LOWER(%s))"
                deleted_params.extend([search_pattern, search_pattern])
            
            # ✅ Fix: Only apply status filter if not 'ALL'
            if status_filter != 'ALL':
                deleted_query += " AND action = %s"
                deleted_params.append(status_filter)
            
            # Get count
            count_deleted_query = f"SELECT COUNT(*) FROM ({deleted_query}) sub"
            cursor.execute(count_deleted_query, deleted_params)
            deleted_count = cursor.fetchone()[0]
            
            # Get paginated deleted records
            deleted_query += " ORDER BY deleted_at DESC LIMIT %s OFFSET %s"
            deleted_params.extend([per_page, offset])
            cursor.execute(deleted_query, deleted_params)
            deleted_rows = cursor.fetchall()
            
            print(f"✅ Found {deleted_count} deleted records, showing {len(deleted_rows)}")
            
            # Process deleted items
            for r in deleted_rows:
                action = str(r[8]).upper() if len(r) > 8 and r[8] else 'UNKNOWN'
                is_permanent = action == 'PERMANENTLY DELETED'
                
                claims_data = []
                product_id = r[13] if len(r) > 13 else None
                if product_id:
                    try:
                        cursor.execute("""
                            SELECT 
                                c.id,
                                c.batch_id,
                                c.issue_type,
                                c.description,
                                c.quantity,
                                c.status,
                                c.created_at
                            FROM claims c
                            WHERE c.product_id = %s
                            ORDER BY c.created_at DESC
                            LIMIT 5
                        """, (product_id,))
                        claims = cursor.fetchall()
                        for claim in claims:
                            claims_data.append({
                                "claim_id": claim[0],
                                "batch_id": claim[1],
                                "issue_type": claim[2],
                                "description": claim[3],
                                "quantity": claim[4],
                                "status": claim[5],
                                "created_at": claim[6]
                            })
                    except Exception as claim_err:
                        print(f"⚠️ Could not fetch claims for deleted product {product_id}: {str(claim_err)}")
                        conn.rollback()
                
                deleted_items.append({
                    'id': r[0],
                    'name': r[1] if r[1] else '-',
                    'brand': r[2] if r[2] else '-',
                    'category': r[6] if r[6] else '-',
                    'cost': float(r[3] or 0),
                    'price': float(r[4] or 0),
                    'stock': int(r[5] or 0),
                    'discount': float(r[7] or 0),
                    'action': action,
                    'date': r[9].isoformat() if hasattr(r[9], 'isoformat') else str(r[9]) if r[9] else '',
                    'source': r[14] if len(r) > 14 and r[14] else 'product',
                    'is_permanent': is_permanent,
                    'batch_id': r[10] if len(r) > 10 else None,
                    'batch_quantity': r[11] if len(r) > 11 else None,
                    'batch_remaining': r[12] if len(r) > 12 else None,
                    'product_id': r[13] if len(r) > 13 else None,
                    'claims': claims_data,
                    'has_claims': len(claims_data) > 0,
                    'total_claimed': sum(c['quantity'] for c in claims_data) if claims_data else 0
                })
        
        # -------------------- COMBINE RESULTS --------------------
        # Calculate total
        total = active_count + deleted_count
        
        # If no results, return empty
        if total == 0:
            return jsonify({
                'items': [],
                'total': 0,
                'page': page,
                'per_page': per_page,
                'total_pages': 1,
                'has_more': False
            })
        
        # Combine and sort for current page
        combined = active_items + deleted_items
        
        # Sort by date (active items first, then deleted by date)
        def sort_key(item):
            if item['action'] == 'ACTIVE':
                return (datetime.max.replace(tzinfo=timezone.utc), item['name'])
            else:
                try:
                    date_obj = datetime.fromisoformat(str(item['date'])) if item['date'] else datetime.min.replace(tzinfo=timezone.utc)
                    if date_obj.tzinfo is None:
                        date_obj = date_obj.replace(tzinfo=timezone.utc)
                except:
                    date_obj = datetime.min.replace(tzinfo=timezone.utc)
                return (date_obj, item['name'])
        
        combined.sort(key=sort_key, reverse=True)
        
        # Calculate total pages
        total_pages = (total + per_page - 1) // per_page if total > 0 else 1
        has_more = offset + len(combined) < total
        
        print(f"📦 Returning {len(combined)} items of {total} total (page {page}/{total_pages})")
        
        return jsonify({
            'items': combined,
            'total': total,
            'page': page,
            'per_page': per_page,
            'total_pages': total_pages,
            'has_more': has_more
        })
        
    except Exception as e:
        print(f"❌ Error in archive API: {str(e)}")
        import traceback
        traceback.print_exc()
        conn.rollback()
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()
@app.route('/api/archive/restore', methods=['POST'])
@login_required
def api_archive_restore():
    data = request.json
    archive_id = data.get('archive_id')
    if not archive_id:
        return jsonify({'success': False, 'error': 'Missing archive_id'}), 400
    _name = ''
    _bid = None
    try:
        try:
            _c = get_connection()
            _cur = _c.cursor()
            _cur.execute("SELECT name, batch_id FROM deleted_products WHERE id = %s",
                         (archive_id,))
            _r = _cur.fetchone()
            if _r:
                _name = _r[0] or ''
                _bid = _r[1]
            _c.close()
        except Exception:
            pass

        restore_archive(archive_id)

        try:
            add_notification(
                'batch_restored',
                f'♻️ Restored {_name}' + (f' (batch #{_bid})' if _bid else ''),
                'Restored from Archive back to active inventory.',
                {'archive_id': archive_id, 'batch_id': _bid, 'name': _name},
                user_id=session.get('user_id'),
            )
        except Exception:
            pass

        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400

@app.route('/api/archive/batches', methods=['GET'])
@login_required
def api_archive_batches():
    name = request.args.get('name')
    brand = request.args.get('brand')
    if not name or not brand:
        return jsonify([])
    purchases = get_all_purchases()
    batches = [b for b in purchases if b['name'] == name and b['brand'] == brand]
    return jsonify(batches)

def _iso(v):
    if not v:
        return None
    return v.isoformat() if hasattr(v, 'isoformat') else str(v).replace(' ', 'T', 1)

@app.route('/api/sync/all', methods=['GET'])
@login_required
def api_sync_all():
    """Return all data needed for offline sync: products, batches, sales, claims."""
    conn = get_connection()
    cursor = conn.cursor()
    if not _pg_backend():
        # SQLite keeps users and user_logs in auth.db
        from database.db import AUTH_DB_PATH
        cursor.execute("ATTACH DATABASE ? AS auth", (AUTH_DB_PATH,))
    try:
        # 1. Products (active, not permanently deleted)
        cursor.execute("""
            SELECT id, name, brand, category, cost_price, selling_price, stock, discount
            FROM products
            WHERE NOT EXISTS (
                SELECT 1 FROM deleted_products dp
                WHERE dp.product_id = products.id
                AND dp.action = 'PERMANENTLY DELETED'
                AND dp.source = 'product'
            )
        """)
        products = cursor.fetchall()
        product_list = [
            {
                "id": r[0],
                "name": r[1],
                "brand": r[2] or '',
                "category": r[3] or '',
                "cost_price": float(r[4] or 0),
                "selling_price": float(r[5] or 0),
                "stock": int(r[6] or 0),
                "discount": float(r[7] or 0)
            }
            for r in products
        ]

        # 2. Batches (purchase_batches) – all batches, even those with remaining_quantity=0
        cursor.execute("""
            SELECT id, product_id, quantity, remaining_quantity, cost_price,
                   selling_price, discount, date, action, source,
                   original_quantity, original_date, original_cost_price,
                   original_selling_price, original_discount, claimed_quantity
            FROM purchase_batches
            ORDER BY id
        """)
        batches = cursor.fetchall()
        batch_list = [
            {
                "id": r[0],
                "product_id": r[1],
                "quantity": r[2],
                "remaining_quantity": r[3],
                "cost_price": float(r[4] or 0),
                "selling_price": float(r[5] or 0),
                "discount": float(r[6] or 0),
                "date": _iso(r[7]),
                "action": r[8] or '',
                "source": r[9] or '',
                "original_quantity": r[10],
                "original_date": _iso(r[11]),
                "original_cost_price": float(r[12]) if r[12] else 0,
                "original_selling_price": float(r[13]) if r[13] else 0,
                "original_discount": float(r[14]) if r[14] else 0,
                "claimed_quantity": r[15] or 0
            }
            for r in batches
        ]

        # 3. Sales (only non‑reversed)
        # PHASE 1.5 — Join users to get the actual username
        cursor.execute("""
            SELECT s.id, s.date, s.subtotal, s.discount, s.total, s.profit,
                   s.reversed, s.payment_method, s.cheque_number, s.user_id,
                   COALESCE(u.username, 'Unknown') AS username, s.sync_id
            FROM sales s
            LEFT JOIN users u ON s.user_id = u.id
            WHERE s.reversed = 0
        """)
        sales = cursor.fetchall()
        sales_list = [
            {
                "id": r[0],
                "date": _iso(r[1]),
                "subtotal": float(r[2] or 0),
                "discount": float(r[3] or 0),
                "total": float(r[4] or 0),
                "profit": float(r[5] or 0),
                "reversed": r[6],
                "payment_method": r[7] or 'cash',
                "cheque_number": r[8],
                "user_id": r[9],
                "username": r[10],
                "sync_id": r[11] if len(r) > 11 else None
            }
            for r in sales
        ]

        # 4. Sales items
        cursor.execute("""
            SELECT id, sale_id, product_id, batch_id, quantity,
                   selling_price, cost_price, profit
            FROM sales_items
        """)
        items = cursor.fetchall()
        sales_items_list = [
            {
                "id": r[0],
                "sale_id": r[1],
                "product_id": r[2],
                "batch_id": r[3],
                "quantity": r[4],
                "selling_price": float(r[5] or 0),
                "cost_price": float(r[6] or 0),
                "profit": float(r[7] or 0)
            }
            for r in items
        ]

        # 5. Claims (active and resolved? include all)
        cursor.execute("""
            SELECT id, product_id, batch_id, product_name, brand,
                   category, issue_type, description, quantity, status,
                   created_at, updated_at
            FROM claims
        """)
        claims = cursor.fetchall()
        claims_list = [
            {
                "id": r[0],
                "product_id": r[1],
                "batch_id": r[2],
                "product_name": r[3],
                "brand": r[4] or '',
                "category": r[5] or '',
                "issue_type": r[6],
                "description": r[7] or '',
                "quantity": r[8],
                "status": r[9] or 'active',
                "created_at": _iso(r[10]),
                "updated_at": _iso(r[11])
            }
            for r in claims
        ]

        # 6. Deleted products (for archive – optional but useful)
        cursor.execute("""
            SELECT id, name, brand, category, cost_price, selling_price,
                   stock, discount, action, deleted_at, batch_id,
                   batch_quantity, batch_remaining, product_id, source
            FROM deleted_products
            ORDER BY deleted_at DESC
        """)
        deleted = cursor.fetchall()
        deleted_list = [
            {
                "id": r[0],
                "name": r[1],
                "brand": r[2] or '',
                "category": r[3] or '',
                "cost_price": float(r[4]) if r[4] else 0,
                "selling_price": float(r[5]) if r[5] else 0,
                "stock": r[6] or 0,
                "discount": float(r[7]) if r[7] else 0,
                "action": r[8] or '',
                "deleted_at": _iso(r[9]),
                "batch_id": r[10],
                "batch_quantity": r[11],
                "batch_remaining": r[12],
                "product_id": r[13],
                "source": r[14] or ''
            }
            for r in deleted
        ]

        # PHASE-A -- users, user_logs, sync broadcasts (for offline views)
        users_list = []
        try:
            _AUTH = _auth_users_table()
            cursor.execute(f"SELECT id, username, role, created_at FROM {_AUTH} ORDER BY id")
            for r in cursor.fetchall():
                users_list.append({
                    "id": r[0], "username": r[1], "role": r[2],
                    "created_at": r[3].isoformat() if hasattr(r[3], 'isoformat') else (str(r[3]) if r[3] else None),
                })
        except Exception as _e:
            print(f"[sync-all] users: {_e}")

        user_logs_list = []
        try:
            cursor.execute("SELECT id, user_id, username, action, ip_address, user_agent, timestamp FROM user_logs ORDER BY timestamp DESC LIMIT 500")
            for r in cursor.fetchall():
                user_logs_list.append({
                    "id": r[0], "user_id": r[1], "username": r[2] or "",
                    "action": r[3], "ip_address": r[4], "user_agent": r[5],
                    "timestamp": r[6].isoformat() if hasattr(r[6], 'isoformat') else (str(r[6]) if r[6] else None),
                })
        except Exception as _e:
            print(f"[sync-all] user_logs: {_e}")

        sync_broadcasts_list = []
        try:
            cursor.execute("SELECT id, kind, title, message, meta, created_at FROM notifications WHERE dismissed_at IS NULL AND user_id IS NULL ORDER BY created_at DESC LIMIT 20")
            for r in cursor.fetchall():
                _meta = {}
                if r[4]:
                    try:
                        _meta = json.loads(r[4]) if isinstance(r[4], str) else r[4]
                    except Exception:
                        _meta = {}
                sync_broadcasts_list.append({
                    "id": r[0], "kind": r[1], "title": r[2], "message": r[3] or "",
                    "meta": _meta,
                    "created_at": r[5].isoformat() if hasattr(r[5], 'isoformat') else (str(r[5]) if r[5] else None),
                })
        except Exception as _e:
            print(f"[sync-all] broadcasts: {_e}")

        return jsonify({
            "products": product_list,
            "batches": batch_list,
            "sales": sales_list,
            "sales_items": sales_items_list,
            "claims": claims_list,
            "deleted_products": deleted_list,
            "users": users_list,
            "user_logs": user_logs_list,
            "sync_broadcasts": sync_broadcasts_list
        })

    except Exception as e:
        app.logger.error(f"Sync all error: {str(e)}")
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()

# ===================== IMPORT ENDPOINTS =====================
import openpyxl
from openpyxl import load_workbook
from werkzeug.utils import secure_filename
import psycopg2
from psycopg2 import sql

ALLOWED_EXTENSIONS = {'xlsx', 'xls'}

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

@app.route('/inventory/import', methods=['GET'])
@admin_required
def import_inventory_page():
    return render_template('import_inventory.html')

cancel_flags = {}

# ========== INVENTORY IMPORT ==========
def run_inventory_import(job_id, file_stream, target_category, mode='append'):
    """
    Import purchases from Excel. Aligned with preview_service.PURCHASE_COLUMNS.

    Modes:
      append   → add every row as new
      replace  → wipe category first, then add every row
      merge    → match on (name_lower, brand_lower, date);
                 update existing batch, insert if no match

    Recognized headers (case-insensitive):
      Name/Item/Product/Details | Brand | Category | Quantity/Qty |
      Remaining/Remaining Quantity | Claimed/Claimed Quantity |
      Cost/Cost Price/Unit Cost/Rate | Selling Price/Price/Unit Price |
      Discount | Date/Purchase Date | Source
    """
    try:
        wb = load_workbook(file_stream, data_only=True)
        ws = wb.active
    except Exception as e:
        update_job_progress(job_id, status='error', errors=[f"Unable to read workbook: {str(e)}"])
        return

    # ── 1. Find header row ──
    header_row_idx = None
    header_row = None
    for i, row in enumerate(ws.iter_rows(min_row=1, max_row=20, values_only=True)):
        if row and any(cell and isinstance(cell, str) and
                       ('name' in cell.lower() or 'item' in cell.lower()
                        or 'qty' in cell.lower() or 'rate' in cell.lower())
                       for cell in row):
            header_row_idx = i + 1
            header_row = row
            break

    if header_row_idx is None:
        update_job_progress(job_id, status='error', errors=['Could not find header row'])
        return

    # ── 2. Header map ──
    header_map = {}
    for idx, cell in enumerate(header_row):
        if cell:
            key = str(cell).strip().lower().replace('_', ' ')
            if key in ('name', 'item', 'product', 'details'):
                header_map['name'] = idx
            elif key == 'brand':
                header_map['brand'] = idx
            elif key == 'category':
                header_map['category'] = idx
            elif key in ('quantity', 'qty'):
                header_map['quantity'] = idx
            elif key in ('remaining', 'remaining quantity', 'remaining qty'):
                header_map['remaining_quantity'] = idx
            elif key in ('claimed', 'claimed quantity', 'claimed qty'):
                header_map['claimed_quantity'] = idx
            elif key in ('cost', 'cost price', 'unit cost', 'rate'):
                header_map['cost_price'] = idx
            elif key in ('selling price', 'price', 'unit price', 'selling'):
                header_map['selling_price'] = idx
            elif key == 'discount':
                header_map['discount'] = idx
            elif key in ('date', 'purchase date'):
                header_map['date'] = idx
            elif key == 'source':
                header_map['source'] = idx
            elif key in ('amount', 'total cost'):
                header_map['total_cost'] = idx

    if 'name' not in header_map:
        update_job_progress(job_id, status='error',
                            errors=['Missing required column: Name (or Item/Product)'])
        return

    # ── 3. Detect canonical category string for new products ──
    _canonical_category = 'Screen' if target_category == 'Screen' else 'accessories'
    try:
        _cc = get_connection()
        _ccur = _cc.cursor()
        if target_category != 'Screen':
            _ccur.execute("""
                SELECT category, COUNT(*) AS n FROM products
                WHERE LOWER(COALESCE(category, '')) != 'screen'
                  AND category IS NOT NULL AND category != ''
                GROUP BY category ORDER BY n DESC LIMIT 1
            """)
            _row = _ccur.fetchone()
            if _row:
                _canonical_category = _row[0]
        _cc.close()
    except Exception as e:
        print(f"[import] category detection: {e}")

    # ── 4. Parse rows ──
    rows_to_process = []
    skipped_rows = []
    warning_rows = []
    seen_keys = set()

    for row_idx, row in enumerate(ws.iter_rows(min_row=header_row_idx + 1, values_only=True),
                                  start=header_row_idx + 1):
        if not any(row):
            continue
        try:
            name = str(row[header_map['name']]).strip() if row[header_map['name']] else ''
            if not name:
                skipped_rows.append({
                    'row': row_idx,
                    'data': {'name': None},
                    'reason': 'Product name is empty'
                })
                continue

            brand = ''
            if 'brand' in header_map and row[header_map['brand']] is not None:
                brand = str(row[header_map['brand']]).strip()

            file_category = ''
            if 'category' in header_map and row[header_map['category']] is not None:
                file_category = str(row[header_map['category']]).strip()

            if target_category == 'Screen':
                category = 'Screen'
            else:
                if file_category.lower() == 'screen':
                    skipped_rows.append({
                        'row': row_idx,
                        'data': {'name': name, 'category': file_category},
                        'reason': 'Row is a Screen product — cannot import into Accessories'
                    })
                    continue
                category = file_category or _canonical_category

            try:
                quantity = float(row[header_map['quantity']]) if 'quantity' in header_map and row[header_map['quantity']] is not None else 0
                if quantity < 0:
                    quantity = 0
                    warning_rows.append(f"Row {row_idx}: Quantity was negative, set to 0")
            except Exception:
                quantity = 0
                warning_rows.append(f"Row {row_idx}: Invalid quantity, set to 0")

            try:
                remaining = float(row[header_map['remaining_quantity']]) if 'remaining_quantity' in header_map and row[header_map['remaining_quantity']] is not None else quantity
            except Exception:
                remaining = quantity
            try:
                claimed = float(row[header_map['claimed_quantity']]) if 'claimed_quantity' in header_map and row[header_map['claimed_quantity']] is not None else 0
            except Exception:
                claimed = 0

            cost_price = 0.0
            if 'cost_price' in header_map and row[header_map['cost_price']] is not None:
                try:
                    cost_price = float(row[header_map['cost_price']])
                    if cost_price < 0:
                        cost_price = 0
                except Exception:
                    cost_price = 0

            if 'total_cost' in header_map and row[header_map['total_cost']] is not None:
                try:
                    _tc = float(row[header_map['total_cost']])
                    if quantity > 0 and _tc > 0:
                        cost_price = _tc / quantity
                except Exception:
                    pass

            selling_price = 0.0
            if 'selling_price' in header_map and row[header_map['selling_price']] is not None:
                try:
                    selling_price = float(row[header_map['selling_price']])
                    if selling_price < 0:
                        selling_price = 0
                except Exception:
                    selling_price = 0
            if selling_price == 0 and quantity > 0 and cost_price > 0:
                selling_price = cost_price * 1.3

            try:
                discount = float(row[header_map['discount']]) if 'discount' in header_map and row[header_map['discount']] is not None else 0
                if discount < 0:
                    discount = 0
            except Exception:
                discount = 0

            purchase_date = None
            if 'date' in header_map and row[header_map['date']] is not None:
                try:
                    purchase_date = parse_date_cell(row[header_map['date']])
                except Exception:
                    purchase_date = None
                if purchase_date is None:
                    purchase_date = datetime.now()
                    warning_rows.append(f"Row {row_idx}: Could not parse date, using now()")
                elif purchase_date > datetime.now() + timedelta(days=1):
                    purchase_date = datetime.now()
                    warning_rows.append(f"Row {row_idx}: Date in future — auto-corrected to now")
            else:
                purchase_date = datetime.now()

            source = ''
            if 'source' in header_map and row[header_map['source']] is not None:
                source = str(row[header_map['source']]).strip()

            # Dedupe within file
            key = (name.lower(), brand.lower(), purchase_date.isoformat()[:19])
            if key in seen_keys:
                warning_rows.append(f"Row {row_idx}: Duplicate within file — skipped")
                continue
            seen_keys.add(key)

            rows_to_process.append({
                'row_idx': row_idx,
                'name': name,
                'brand': brand,
                'category': category,
                'quantity': int(quantity),
                'remaining_quantity': int(remaining),
                'claimed_quantity': int(claimed),
                'cost_price': cost_price,
                'selling_price': selling_price,
                'discount': discount,
                'purchase_date': purchase_date,
                'source': source,
            })
        except Exception as e:
            skipped_rows.append({
                'row': row_idx,
                'data': {'name': str(row[header_map.get('name')] or '') if 'name' in header_map else None},
                'reason': f'Fatal error: {str(e)}'
            })

    total_rows = len(rows_to_process)
    update_job_progress(
        job_id,
        total=total_rows,
        processed=0,
        status='processing',
        errors=warning_rows,
        result={
            'imported': 0,
            'inserted': 0,
            'updated': 0,
            'matched': 0,
            'skipped': skipped_rows,
            'warnings': warning_rows,
            'message': 'Parsing completed',
        },
    )

    if total_rows == 0:
        update_job_progress(job_id, status='done', result={
            'imported': 0, 'inserted': 0, 'updated': 0, 'matched': 0,
            'skipped': skipped_rows, 'warnings': warning_rows,
            'message': 'No valid rows to import',
        })
        return

    # ── 5. DB writes ──
    inserted_count = 0
    updated_count = 0
    matched_count = 0
    overall_errors = list(warning_rows)
    conn = None

    try:
        conn = get_connection()
        cur = conn.cursor()

        if mode == 'replace':
            if target_category == 'Screen':
                cat_where = "LOWER(COALESCE(p.category, '')) = 'screen'"
            else:
                cat_where = "LOWER(COALESCE(p.category, '')) != 'screen'"
            cur.execute(f"""
                UPDATE sales_items SET batch_id = NULL
                WHERE batch_id IN (
                    SELECT pb.id FROM purchase_batches pb
                    JOIN products p ON p.id = pb.product_id
                    WHERE {cat_where}
                )
            """)
            cur.execute(f"""
                DELETE FROM purchase_batches
                WHERE product_id IN (
                    SELECT id FROM products p WHERE {cat_where}
                )
            """)
            cur.execute(f"DELETE FROM products p WHERE {cat_where}")

        for item in rows_to_process:
            try:
                # Find or create product
                cur.execute("""
                    SELECT id FROM products
                    WHERE LOWER(name) = LOWER(%s)
                      AND LOWER(COALESCE(brand, '')) = LOWER(%s)
                    LIMIT 1
                """, (item['name'], item['brand']))
                prow = cur.fetchone()
                if prow:
                    product_id = prow[0]
                    cur.execute("""
                        UPDATE products SET cost_price = %s, selling_price = %s, category = %s
                        WHERE id = %s
                    """, (item['cost_price'], item['selling_price'], item['category'], product_id))
                else:
                    cur.execute("""
                        INSERT INTO products
                        (name, brand, category, cost_price, selling_price, stock, discount)
                        VALUES (%s, %s, %s, %s, %s, 0, 0)
                    """, (item['name'], item['brand'], item['category'],
                          item['cost_price'], item['selling_price']))
                    cur.execute("SELECT last_insert_rowid()")
                    product_id = cur.fetchone()[0]

                existing_batch_id = None
                if mode == 'merge':
                    cur.execute("""
                        SELECT pb.id FROM purchase_batches pb
                        JOIN products p ON p.id = pb.product_id
                        WHERE LOWER(p.name) = LOWER(%s)
                          AND LOWER(COALESCE(p.brand, '')) = LOWER(%s)
                          AND DATE(pb.date) = DATE(%s)
                        LIMIT 1
                    """, (item['name'], item['brand'], item['purchase_date']))
                    br = cur.fetchone()
                    if br:
                        existing_batch_id = br[0]

                if existing_batch_id:
                    # Snapshot old row for history
                    _old_imp = {}
                    try:
                        cur.execute("""
                            SELECT quantity, remaining_quantity, claimed_quantity,
                                   cost_price, selling_price, discount, COALESCE(source,'')
                            FROM purchase_batches WHERE id = %s
                        """, (existing_batch_id,))
                        _r = cur.fetchone()
                        if _r:
                            _old_imp = {
                                'quantity':           _r[0],
                                'remaining_quantity': _r[1],
                                'claimed_quantity':   _r[2],
                                'cost_price':         _r[3],
                                'selling_price':      _r[4],
                                'discount':           _r[5],
                                'source':             _r[6],
                            }
                    except Exception:
                        pass

                    cur.execute("""
                        UPDATE purchase_batches
                        SET quantity = %s, remaining_quantity = %s, claimed_quantity = %s,
                            cost_price = %s, selling_price = %s, discount = %s,
                            source = %s, action = 'updated_from_import',
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s
                    """, (item['quantity'], item['remaining_quantity'], item['claimed_quantity'],
                          item['cost_price'], item['selling_price'], item['discount'],
                          item['source'], existing_batch_id))

                    # Log with source='import'
                    try:
                        _log_batch_update_inline(cur, existing_batch_id, _old_imp, {
                            'quantity':           item['quantity'],
                            'remaining_quantity': item['remaining_quantity'],
                            'claimed_quantity':   item['claimed_quantity'],
                            'cost_price':         item['cost_price'],
                            'selling_price':      item['selling_price'],
                            'discount':           item['discount'],
                            'source':             item['source'],
                        }, source='import', user_id=None, username=None)
                    except Exception:
                        pass
                    # Merge badge
                    try:
                        cur.execute("SELECT COALESCE(badges, '[]') FROM purchase_batches WHERE id = %s", (existing_batch_id,))
                        _r = cur.fetchone()
                        _arr = json.loads(_r[0]) if (_r and _r[0]) else []
                        if not isinstance(_arr, list): _arr = []
                        if 'import_update' not in _arr:
                            _arr.append('import_update')
                            cur.execute("UPDATE purchase_batches SET badges = %s WHERE id = %s",
                                        (json.dumps(_arr), existing_batch_id))
                    except Exception:
                        pass
                    updated_count += 1
                    matched_count += 1
                else:
                    cur.execute("""
                        INSERT INTO purchase_batches
                        (product_id, quantity, remaining_quantity, claimed_quantity,
                         cost_price, selling_price, discount, date, action, source,
                         badges, updated_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'added_from_import', %s,
                                %s, CURRENT_TIMESTAMP)
                    """, (product_id, item['quantity'], item['remaining_quantity'],
                          item['claimed_quantity'], item['cost_price'], item['selling_price'],
                          item['discount'], item['purchase_date'], item['source'],
                          json.dumps(['import_add'])))
                    if item['remaining_quantity'] != 0:
                        cur.execute("""
                            UPDATE products SET stock = COALESCE(stock, 0) + %s WHERE id = %s
                        """, (item['remaining_quantity'], product_id))
                    inserted_count += 1

                if (inserted_count + updated_count) % 50 == 0:
                    update_job_progress(
                        job_id,
                        processed=inserted_count + updated_count,
                        result={
                            'imported': inserted_count + updated_count,
                            'inserted': inserted_count,
                            'updated': updated_count,
                            'matched': matched_count,
                            'skipped': skipped_rows,
                            'warnings': warning_rows,
                            'message': 'Processing...',
                        },
                    )
                if cancel_flags.get(job_id):
                    raise Exception("CANCELLED_BY_USER")
            except Exception as e:
                skipped_rows.append({
                    'row': item['row_idx'],
                    'data': {'name': item['name']},
                    'reason': f'Row error: {str(e)}'
                })

        conn.commit()
        cancel_flags.pop(job_id, None)

        message = f'{inserted_count} added'
        if mode == 'merge':
            message += f', {updated_count} updated (matched)'
        if skipped_rows:
            message += f', {len(skipped_rows)} skipped'
        if warning_rows:
            message += f', {len(warning_rows)} warnings'

        update_job_progress(job_id, status='done', result={
            'imported': inserted_count + updated_count,
            'inserted': inserted_count,
            'updated': updated_count,
            'matched': matched_count,
            'skipped': skipped_rows,
            'warnings': warning_rows,
            'message': message,
        })

        # Fire inventory_import notification
        try:
            _cat_label = 'Screens' if target_category == 'Screen' else 'Accessories'
            add_notification(
                'inventory_import',
                f'📥 Imported · {_cat_label}',
                f'{inserted_count} added, {updated_count} updated'
                  + (f' · {len(skipped_rows)} skipped' if skipped_rows else ''),
                {'job_id': job_id, 'category': target_category, 'mode': mode,
                 'inserted': inserted_count, 'updated': updated_count,
                 'skipped': len(skipped_rows)},
                user_id=session.get('user_id'),
            )
        except Exception as _ne:
            print(f"[inventory_import-notify] {_ne}")

    except Exception as e:
        if conn:
            conn.rollback()
        if str(e) == "CANCELLED_BY_USER":
            update_job_progress(job_id, status='cancelled', result={
                'imported': 0,
                'inserted': inserted_count,
                'updated': updated_count,
                'matched': matched_count,
                'skipped': skipped_rows,
                'warnings': warning_rows,
                'message': 'Import cancelled — no data was committed',
            })
        else:
            overall_errors.append(str(e))
            update_job_progress(job_id, status='error', errors=overall_errors)
    finally:
        if conn:
            conn.close()
        cancel_flags.pop(job_id, None)


# ========== SALES IMPORT ==========
def run_sales_import(job_id, file_stream, target_category, mode='append', user_id=None):
    """
    Import sales from Excel. SQLite-native. Aligned with preview sales columns.

    Modes:
      append   → add every row as a new sale (FIFO deducts from batches)
      replace  → wipe category sales first, then add
      merge    → rows with a valid Sale ID update that record; rows without
                 are inserted as new sales (FIFO deducts)
    """
    try:
        wb = load_workbook(file_stream, data_only=True)
        ws = wb.active
    except Exception as e:
        update_job_progress(job_id, status='error', errors=[f"Unable to read workbook: {str(e)}"])
        return

    header_row_idx = None
    header_row = None
    for i, row in enumerate(ws.iter_rows(min_row=1, max_row=20, values_only=True)):
        if row and any(cell and isinstance(cell, str) and
                       ('item' in cell.lower() or 'qty' in cell.lower()
                        or 'rate' in cell.lower() or 'price' in cell.lower())
                       for cell in row):
            header_row_idx = i + 1
            header_row = row
            break

    if header_row_idx is None:
        update_job_progress(job_id, status='error', errors=['Could not find header row'])
        return

    header_map = {}
    for idx, cell in enumerate(header_row):
        if cell:
            key = str(cell).strip().lower().replace('_', ' ')
            if key in ('item', 'product', 'name', 'details'):
                header_map['name'] = idx
            elif key in ('qty', 'quantity'):
                header_map['quantity'] = idx
            elif key in ('rate', 'selling price', 'unit price', 'price'):
                header_map['selling_price'] = idx
            elif key in ('cost', 'cost price', 'unit cost'):
                header_map['cost_price'] = idx
            elif key == 'discount':
                header_map['discount'] = idx
            elif key in ('date', 'sale date', 'sale datetime'):
                header_map['date'] = idx
            elif key == 'brand':
                header_map['brand'] = idx
            elif key in ('sale id', 'sale_id'):
                header_map['sale_id'] = idx
            elif key in ('payment', 'payment method'):
                header_map['payment_method'] = idx
            elif key in ('cheque', 'cheque number', 'cheque #'):
                header_map['cheque_number'] = idx

    missing = []
    if 'name' not in header_map: missing.append('Item/Name')
    if 'quantity' not in header_map: missing.append('Qty/Quantity')
    if 'selling_price' not in header_map: missing.append('Rate/Selling Price')
    if missing:
        update_job_progress(job_id, status='error',
                            errors=[f'Missing required columns: {", ".join(missing)}'])
        return

    rows_to_process = []
    skipped_rows = []
    warning_rows = []
    seen_keys = set()

    for row_idx, row in enumerate(ws.iter_rows(min_row=header_row_idx + 1, values_only=True),
                                  start=header_row_idx + 1):
        if not any(row):
            continue
        try:
            name = str(row[header_map['name']]).strip() if row[header_map['name']] else ''
            if not name:
                skipped_rows.append({'row': row_idx, 'data': {'name': None},
                                     'reason': 'Product name is empty'})
                continue

            try:
                qty = int(float(row[header_map['quantity']])) if row[header_map['quantity']] is not None else 0
            except Exception:
                qty = 0
            if qty <= 0:
                skipped_rows.append({'row': row_idx, 'data': {'name': name, 'qty': qty},
                                     'reason': 'Quantity must be > 0'})
                continue

            try:
                rate = float(row[header_map['selling_price']]) if row[header_map['selling_price']] is not None else 0
            except Exception:
                rate = 0
            if rate < 0:
                skipped_rows.append({'row': row_idx, 'data': {'name': name, 'rate': rate},
                                     'reason': 'Rate cannot be negative'})
                continue

            cost = 0.0
            if 'cost_price' in header_map and row[header_map['cost_price']] is not None:
                try: cost = float(row[header_map['cost_price']])
                except Exception: pass

            discount = 0.0
            if 'discount' in header_map and row[header_map['discount']] is not None:
                try: discount = float(row[header_map['discount']])
                except Exception: pass

            brand = ''
            if 'brand' in header_map and row[header_map['brand']] is not None:
                brand = str(row[header_map['brand']]).strip()

            sale_date = datetime.now()
            if 'date' in header_map and row[header_map['date']] is not None:
                parsed = parse_date_cell(row[header_map['date']])
                if parsed:
                    if parsed.year < 2000 or parsed > datetime.now() + timedelta(days=1):
                        warning_rows.append(f"Row {row_idx}: date out of range — using now()")
                    else:
                        sale_date = parsed
                else:
                    warning_rows.append(f"Row {row_idx}: could not parse date — using now()")

            sale_id = None
            if 'sale_id' in header_map and row[header_map['sale_id']] is not None:
                try:
                    sid = int(float(row[header_map['sale_id']]))
                    if sid > 0: sale_id = sid
                except Exception:
                    pass

            payment = 'cash'
            if 'payment_method' in header_map and row[header_map['payment_method']] is not None:
                p = str(row[header_map['payment_method']]).strip().lower()
                if p in ('cash', 'momo', 'cheque'):
                    payment = p

            cheque = ''
            if 'cheque_number' in header_map and row[header_map['cheque_number']] is not None:
                cheque = str(row[header_map['cheque_number']]).strip()

            key = (name.lower(), sale_date.isoformat()[:19], qty)
            if key in seen_keys:
                warning_rows.append(f"Row {row_idx}: duplicate within file — skipped")
                continue
            seen_keys.add(key)

            rows_to_process.append({
                'row_idx': row_idx, 'name': name, 'brand': brand,
                'quantity': qty, 'selling_price': rate, 'cost_price': cost,
                'discount': discount, 'sale_date': sale_date, 'sale_id': sale_id,
                'payment_method': payment, 'cheque_number': cheque,
            })
        except Exception as e:
            skipped_rows.append({
                'row': row_idx,
                'data': {'name': (str(row[header_map['name']]) if 'name' in header_map and row[header_map['name']] else None)},
                'reason': f'Fatal error: {str(e)}'
            })

    total_rows = len(rows_to_process)
    update_job_progress(job_id, total=total_rows, processed=0, status='processing',
                        errors=warning_rows,
                        result={'imported': 0, 'inserted': 0, 'updated': 0, 'matched': 0,
                                'skipped': skipped_rows, 'warnings': warning_rows,
                                'message': 'Parsing completed'})

    if total_rows == 0:
        update_job_progress(job_id, status='done',
                            result={'imported': 0, 'inserted': 0, 'updated': 0, 'matched': 0,
                                    'skipped': skipped_rows, 'warnings': warning_rows,
                                    'message': 'No valid rows to import'})
        return

    inserted_count = 0
    updated_count = 0
    matched_count = 0
    overall_errors = list(warning_rows)
    conn = None

    def _fifo_deduct(cur, product_id, qty, sale_id, rate, discount_total):
        """FIFO deduct `qty` from the product's batches. Inserts one
        sales_items row per batch slice with the real cost_price. Returns
        (units_deducted, total_profit)."""
        cur.execute("""
            SELECT id, remaining_quantity, cost_price
            FROM purchase_batches
            WHERE product_id = %s AND remaining_quantity > 0
            ORDER BY date ASC, id ASC
        """, (product_id,))
        batches = cur.fetchall()
        remaining = qty
        deducted = 0
        total_profit = 0.0
        for bid, b_rem, b_cost in batches:
            if remaining <= 0: break
            take = min(int(b_rem or 0), remaining)
            if take <= 0: continue
            cur.execute("UPDATE purchase_batches SET remaining_quantity = remaining_quantity - %s, "
                        "updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                        (take, bid))
            share = (discount_total or 0) * (take / qty) if qty else 0
            item_profit = (rate - float(b_cost or 0)) * take - share
            cur.execute("""
                INSERT INTO sales_items
                (sale_id, product_id, batch_id, quantity, selling_price, cost_price, profit)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (sale_id, product_id, bid, take, rate, float(b_cost or 0), item_profit))
            deducted += take
            total_profit += item_profit
            remaining -= take
        return deducted, total_profit

    try:
        conn = get_connection()
        cur = conn.cursor()

        # Ensure sales.action column exists (added by preview feature)
        try:
            cur.execute("ALTER TABLE sales ADD COLUMN action TEXT DEFAULT 'sale'")
        except Exception:
            pass

        if mode == 'replace':
            if target_category == 'Screen':
                cat_where = "LOWER(COALESCE(p.category, '')) = 'screen'"
            else:
                cat_where = "LOWER(COALESCE(p.category, '')) != 'screen'"
            # Restore batch remaining BEFORE deleting sales_items, or the
            # batches stay permanently depleted by the rows we're wiping.
            cur.execute(f"""
                SELECT si.batch_id, SUM(si.quantity)
                FROM sales_items si
                JOIN products p ON p.id = si.product_id
                WHERE si.batch_id IS NOT NULL AND {cat_where}
                GROUP BY si.batch_id
            """)
            for _bid, _q in cur.fetchall():
                if _bid is None or not _q:
                    continue
                cur.execute(
                    "UPDATE purchase_batches SET remaining_quantity = remaining_quantity + %s, "
                    "updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                    (int(_q), _bid)
                )
            cur.execute(f"""
                DELETE FROM sales_items
                WHERE product_id IN (SELECT id FROM products p WHERE {cat_where})
            """)
            cur.execute("DELETE FROM sales WHERE id NOT IN (SELECT DISTINCT sale_id FROM sales_items)")

        prod_cache = {}
        def _find_product(name, brand):
            key = (name.lower(), (brand or '').lower())
            if key in prod_cache:
                return prod_cache[key]
            cur.execute("SELECT id FROM products WHERE LOWER(name) = LOWER(%s) LIMIT 1", (name,))
            r = cur.fetchone()
            pid = r[0] if r else None
            if not pid and brand:
                cur.execute("""
                    SELECT id FROM products
                    WHERE LOWER(name) = LOWER(%s)
                      AND LOWER(COALESCE(brand, '')) = LOWER(%s)
                    LIMIT 1
                """, (name, brand))
                r = cur.fetchone()
                pid = r[0] if r else None
            prod_cache[key] = pid
            return pid

        for item in rows_to_process:
            try:
                product_id = _find_product(item['name'], item['brand'])
                if not product_id:
                    skipped_rows.append({
                        'row': item['row_idx'],
                        'data': {'name': item['name']},
                        'reason': f"Product '{item['name']}' not found in inventory"
                    })
                    continue

                existing_sale_id = None
                if mode == 'merge' and item['sale_id']:
                    cur.execute("SELECT id FROM sales WHERE id = %s", (item['sale_id'],))
                    r = cur.fetchone()
                    if r:
                        existing_sale_id = r[0]

                subtotal = item['quantity'] * item['selling_price']
                total = subtotal - item['discount']

                if existing_sale_id:
                    # (a) Restore the old sale's batch deductions so FIFO can
                    #     re-run cleanly against fresh stock.
                    cur.execute("""
                        SELECT batch_id, SUM(quantity) FROM sales_items
                        WHERE sale_id = %s AND batch_id IS NOT NULL
                        GROUP BY batch_id
                    """, (existing_sale_id,))
                    for _bid, _q in cur.fetchall():
                        if _bid is None or not _q:
                            continue
                        cur.execute(
                            "UPDATE purchase_batches SET remaining_quantity = remaining_quantity + %s, "
                            "updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                            (int(_q), _bid)
                        )
                    # (b) Drop the old line items for this product.
                    cur.execute("DELETE FROM sales_items WHERE sale_id = %s AND product_id = %s",
                                (existing_sale_id, product_id))
                    # (c) Update the sale header.
                    cur.execute("""
                        UPDATE sales
                        SET date = %s, subtotal = %s, discount = %s, total = %s,
                            payment_method = %s, cheque_number = %s,
                            action = 'updated_from_import'
                        WHERE id = %s
                    """, (item['sale_date'], subtotal, item['discount'], total,
                          item['payment_method'], item['cheque_number'] or None,
                          existing_sale_id))
                    # (d) Re-FIFO against fresh stock, linked to real batches.
                    _ded, _profit = _fifo_deduct(
                        cur, product_id, item['quantity'],
                        existing_sale_id, item['selling_price'], item['discount']
                    )
                    # (e) Shortfall — carry sheet cost_price so profit isn't lost.
                    if _ded < item['quantity']:
                        _short = item['quantity'] - _ded
                        _share = (item['discount'] * (_short / item['quantity'])) if item['quantity'] else 0
                        _sp = (item['selling_price'] - item['cost_price']) * _short - _share
                        cur.execute("""
                            INSERT INTO sales_items
                            (sale_id, product_id, batch_id, quantity, selling_price, cost_price, profit)
                            VALUES (%s, %s, NULL, %s, %s, %s, %s)
                        """, (existing_sale_id, product_id, _short,
                              item['selling_price'], item['cost_price'], _sp))
                        _profit += _sp
                        overall_errors.append(
                            f"Row {item['row_idx']}: only {_ded}/{item['quantity']} units had batch stock"
                        )
                    cur.execute("UPDATE sales SET profit = %s WHERE id = %s", (_profit, existing_sale_id))
                    cur.execute("""
                        UPDATE products SET stock = COALESCE((
                            SELECT SUM(remaining_quantity) FROM purchase_batches
                            WHERE product_id = products.id
                        ), 0) WHERE id = %s
                    """, (product_id,))
                    updated_count += 1
                    matched_count += 1
                else:
                    cur.execute("""
                        INSERT INTO sales
                        (date, subtotal, discount, total, profit, reversed,
                         payment_method, cheque_number, user_id, action)
                        VALUES (%s, %s, %s, %s, %s, 0, %s, %s, %s, 'added_from_import')
                    """, (item['sale_date'], subtotal, item['discount'], total, 0,
                          item['payment_method'], item['cheque_number'] or None,
                          user_id))
                    cur.execute("SELECT last_insert_rowid()")
                    new_sale_id = cur.fetchone()[0]

                    deducted, total_profit = _fifo_deduct(cur, product_id, item['quantity'],
                                                          new_sale_id, item['selling_price'],
                                                          item['discount'])

                    if deducted < item['quantity']:
                        short = item['quantity'] - deducted
                        _share = (item['discount'] * (short / item['quantity'])) if item['quantity'] else 0
                        _sp = (item['selling_price'] - item['cost_price']) * short - _share
                        cur.execute("""
                            INSERT INTO sales_items
                            (sale_id, product_id, batch_id, quantity, selling_price, cost_price, profit)
                            VALUES (%s, %s, NULL, %s, %s, %s, %s)
                        """, (new_sale_id, product_id, short,
                              item['selling_price'], item['cost_price'], _sp))
                        total_profit += _sp
                        overall_errors.append(
                            f"Row {item['row_idx']}: only {deducted}/{item['quantity']} units had batch stock"
                        )

                    cur.execute("""
                        UPDATE products
                        SET stock = COALESCE((
                            SELECT SUM(remaining_quantity) FROM purchase_batches
                            WHERE product_id = products.id
                        ), 0)
                        WHERE id = %s
                    """, (product_id,))
                    cur.execute("UPDATE sales SET profit = %s WHERE id = %s", (total_profit, new_sale_id))
                    inserted_count += 1

                if (inserted_count + updated_count) % 50 == 0:
                    update_job_progress(job_id, processed=inserted_count + updated_count,
                                        result={'imported': inserted_count + updated_count,
                                                'inserted': inserted_count, 'updated': updated_count,
                                                'matched': matched_count,
                                                'skipped': skipped_rows,
                                                'warnings': warning_rows,
                                                'message': 'Processing...'})

                if cancel_flags.get(job_id):
                    raise Exception("CANCELLED_BY_USER")
            except Exception as e:
                skipped_rows.append({
                    'row': item['row_idx'],
                    'data': {'name': item['name']},
                    'reason': f'Row error: {str(e)}'
                })

        conn.commit()
        cancel_flags.pop(job_id, None)

        message = f'{inserted_count} sale(s) added'
        if mode == 'merge' and updated_count:
            message += f', {updated_count} updated'
        if skipped_rows:
            message += f', {len(skipped_rows)} skipped'
        if warning_rows:
            message += f', {len(warning_rows)} warnings'

        # SALE IMPORT NOTIFICATION
        try:
            _cat_label = 'Screens' if target_category == 'Screen' else 'Accessories'
            add_notification(
                'sale_imported',
                f'\U0001F4E5 Sales import \u00b7 {_cat_label}',
                f'{inserted_count} added, {updated_count} updated'
                  + (f' \u00b7 {len(skipped_rows)} skipped' if skipped_rows else ''),
                {'job_id': job_id, 'category': target_category, 'mode': mode,
                 'inserted': inserted_count, 'updated': updated_count,
                 'skipped': len(skipped_rows)},
                user_id=user_id,
            )
        except Exception as _ne:
            print(f"[sale_imported-notify] {_ne}")

        update_job_progress(job_id, status='done',
                            result={'imported': inserted_count + updated_count,
                                    'inserted': inserted_count, 'updated': updated_count,
                                    'matched': matched_count,
                                    'skipped': skipped_rows, 'warnings': warning_rows,
                                    'message': message})

    except Exception as e:
        if conn:
            conn.rollback()
        if str(e) == "CANCELLED_BY_USER":
            update_job_progress(job_id, status='cancelled',
                                result={'imported': 0,
                                        'inserted': inserted_count, 'updated': updated_count,
                                        'matched': matched_count,
                                        'skipped': skipped_rows, 'warnings': warning_rows,
                                        'message': 'Import cancelled — no data was committed'})
        else:
            overall_errors.append(str(e))
            update_job_progress(job_id, status='error', errors=overall_errors)
    finally:
        if conn:
            conn.close()
        cancel_flags.pop(job_id, None)


# ----- INVENTORY IMPORT ENDPOINT -----
@app.route('/api/inventory/import', methods=['POST'])
@admin_required
def api_import_inventory():
    if 'file' not in request.files:
        return jsonify({'success': False, 'error': 'No file uploaded'}), 400

    file = request.files['file']
    if file.filename == '':
        return jsonify({'success': False, 'error': 'No file selected'}), 400

    if not allowed_file(file.filename):
        return jsonify({'success': False, 'error': 'File type not allowed'}), 400

    target_category = request.form.get('target_category', 'Accessory')
    if target_category not in ['Accessory', 'Screen']:
        return jsonify({'success': False, 'error': 'Invalid target category'}), 400

    mode = request.form.get('mode', 'append')
    if mode not in ['append', 'replace', 'merge']:
        return jsonify({'success': False, 'error': 'Invalid mode'}), 400

    file_content = file.read()
    file_stream = io.BytesIO(file_content)

    job_id = str(uuid.uuid4())

    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO import_jobs (job_id, status, total, processed, errors, result)
        VALUES (%s, %s, %s, %s, %s, %s)
    """, (job_id, 'pending', 0, 0, '[]', None))
    conn.commit()
    conn.close()

    thread = threading.Thread(
        target=run_inventory_import,
        args=(job_id, file_stream, target_category, mode)
    )
    thread.daemon = True
    thread.start()

    return jsonify({'success': True, 'job_id': job_id})

# ----- SALES IMPORT ENDPOINT -----
@app.route('/api/sales/import', methods=['POST'])
@admin_required
def api_import_sales():
    if 'file' not in request.files:
        return jsonify({'success': False, 'error': 'No file uploaded'}), 400

    file = request.files['file']
    if file.filename == '':
        return jsonify({'success': False, 'error': 'No file selected'}), 400

    if not allowed_file(file.filename):
        return jsonify({'success': False, 'error': 'File type not allowed'}), 400

    target_category = request.form.get('target_category', 'All')
    if target_category not in ['Accessory', 'Screen', 'All']:
        return jsonify({'success': False, 'error': 'Invalid target category'}), 400

    mode = request.form.get('mode', 'append')
    if mode not in ['append', 'replace', 'merge']:
        return jsonify({'success': False, 'error': 'Invalid mode'}), 400

    file_content = file.read()
    file_stream = io.BytesIO(file_content)

    job_id = str(uuid.uuid4())

    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO import_jobs (job_id, status, total, processed, errors, result)
        VALUES (%s, %s, %s, %s, %s, %s)
    """, (job_id, 'pending', 0, 0, '[]', None))
    conn.commit()
    conn.close()

    user_id = session.get('user_id')

    thread = threading.Thread(
        target=run_sales_import,
        args=(job_id, file_stream, target_category, mode, user_id)
    )
    thread.daemon = True
    thread.start()

    return jsonify({'success': True, 'job_id': job_id})

# ===================== PROGRESS POLLING ENDPOINT =====================
@app.route('/api/import/progress/<job_id>', methods=['GET'])
@login_required
def api_import_progress(job_id):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT status, total, processed, errors, result, updated_at
        FROM import_jobs
        WHERE job_id = %s
    """, (job_id,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        return jsonify({'success': False, 'error': 'Job not found'}), 404

    result_data = row[4]
    if result_data and isinstance(result_data, str):
        try:
            result_data = json.loads(result_data)
        except Exception:
            result_data = {}
    if not isinstance(result_data, dict):
        result_data = {}

    errors_data = row[3]
    if errors_data and isinstance(errors_data, str):
        try:
            errors_data = json.loads(errors_data)
        except Exception:
            errors_data = []
    if not isinstance(errors_data, list):
        errors_data = []

    return jsonify({
        'success': True,
        'status': row[0],
        'total': row[1],
        'processed': row[2],
        'errors': errors_data,
        'result': result_data,
        'updated_at': row[5].isoformat() if row[5] else None
    })

# ===================== IMPORT CANCELLATION ENDPOINT =====================
@app.route('/api/import/cancel/<job_id>', methods=['POST'])
@login_required
def api_import_cancel(job_id):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT status FROM import_jobs WHERE job_id = %s", (job_id,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        return jsonify({'success': False, 'error': 'Job not found'}), 404
    status = row[0]
    if status in ('done', 'error', 'cancelled'):
        return jsonify({'success': False, 'error': f'Job already {status}'}), 400

    cancel_flags[job_id] = True
    update_job_progress(job_id, status='cancelling')
    return jsonify({'success': True, 'message': 'Cancellation requested'})

# ===================== FAILED REPORT PDF =====================
@app.route('/api/import/failed-report/<job_id>', methods=['GET'])
@login_required
def api_import_failed_report(job_id):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT result FROM import_jobs WHERE job_id = %s", (job_id,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        return jsonify({'success': False, 'error': 'Job not found'}), 404

    result = row[0]
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except:
            pass

    if not result or not result.get('skipped'):
        return jsonify({'success': False, 'error': 'No skipped rows to report'}), 400

    skipped = result['skipped']
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=30, leftMargin=30, topMargin=30, bottomMargin=30)
    styles = getSampleStyleSheet()
    elements = []

    elements.append(Paragraph("📋 Import Failed Items Report", styles["Title"]))
    elements.append(Spacer(1, 6))
    elements.append(Paragraph(f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", styles["Normal"]))
    elements.append(Spacer(1, 12))

    table_data = [["Row", "Name/Item", "Qty", "Rate", "Reason"]]
    for s in skipped:
        table_data.append([
            str(s.get('row', '')),
            s.get('data', {}).get('name') or s.get('data', {}).get('item') or '-',
            str(s.get('data', {}).get('qty', '')),
            str(s.get('data', {}).get('rate', '')),
            s.get('reason', '')
        ])

    table = Table(table_data, repeatRows=1, colWidths=[50, 150, 50, 50, 200])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,0), colors.HexColor("#1E3A5F")),
        ('TEXTCOLOR', (0,0), (-1,0), colors.whitesmoke),
        ('GRID', (0,0), (-1,-1), 0.5, colors.black),
        ('FONTNAME', (0,0), (-1,0), 'Helvetica-Bold'),
        ('ALIGN', (0,0), (-1,-1), 'CENTER'),
        ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
        ('FONTSIZE', (0,0), (-1,-1), 8),
    ]))
    elements.append(table)

    doc.build(elements)
    buffer.seek(0)
    return send_file(buffer, as_attachment=True,
                     download_name=f"failed_import_{job_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf",
                     mimetype='application/pdf')

# ===================== IMPORT REPORT PDF =====================
@app.route('/api/import/report/<job_id>', methods=['GET'])
@login_required
def api_import_report_pdf(job_id):
    """Generate a PDF report from an import job."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT status, total, processed, errors, result, updated_at FROM import_jobs WHERE job_id = %s",
        (job_id,)
    )
    row = cursor.fetchone()
    conn.close()
    if not row:
        return jsonify({'success': False, 'error': 'Job not found'}), 404

    status, total, processed, errors_raw, result_raw, updated_at = row
    result = result_raw
    if isinstance(result, str):
        try: result = json.loads(result)
        except Exception: result = {}
    if not isinstance(result, dict):
        result = {}
    errors = errors_raw
    if isinstance(errors, str):
        try: errors = json.loads(errors)
        except Exception: errors = []
    if not isinstance(errors, list):
        errors = []

    inserted = int(result.get('inserted', 0) or 0)
    updated  = int(result.get('updated', 0) or 0)
    matched  = int(result.get('matched', updated) or 0)
    skipped  = result.get('skipped') or []
    warnings = result.get('warnings') or []
    if not isinstance(skipped, list):   skipped  = []
    if not isinstance(warnings, list):  warnings = []
    message  = result.get('message', '')

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4,
                            rightMargin=30, leftMargin=30,
                            topMargin=30, bottomMargin=30)
    styles = getSampleStyleSheet()
    elements = []

    elements.append(Paragraph("📥 Import Report", styles["Title"]))
    elements.append(Spacer(1, 6))
    elements.append(Paragraph(f"Job ID: {job_id}", styles["Normal"]))
    if updated_at:
        elements.append(Paragraph(f"Completed: {updated_at}", styles["Normal"]))
    elements.append(Paragraph(f"Status: {status}", styles["Normal"]))
    elements.append(Spacer(1, 12))

    summary = [
        ["Metric", "Count"],
        ["Total Processed", str(processed or total or 0)],
        ["✅ Inserted (new)", str(inserted)],
        ["🔄 Updated (matched existing)", str(updated)],
        ["⚠️ Skipped", str(len(skipped))],
        ["ℹ️ Warnings", str(len(warnings) + len(errors))],
    ]
    t = Table(summary, colWidths=[8*cm, 4*cm], hAlign='CENTER')
    t.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,0), colors.HexColor("#1E3A5F")),
        ('TEXTCOLOR', (0,0), (-1,0), colors.whitesmoke),
        ('FONTNAME', (0,0), (-1,0), 'Helvetica-Bold'),
        ('FONTSIZE', (0,0), (-1,-1), 10),
        ('GRID', (0,0), (-1,-1), 0.5, colors.black),
        ('ALIGN', (1,1), (1,-1), 'CENTER'),
        ('BACKGROUND', (1,1), (1,-1), colors.lightgrey),
    ]))
    elements.append(t)
    elements.append(Spacer(1, 12))

    if message:
        elements.append(Paragraph(f"Summary: {message}", styles["Normal"]))
        elements.append(Spacer(1, 12))

    if skipped:
        elements.append(Paragraph(f"⚠️ Skipped Rows ({len(skipped)})", styles["Heading2"]))
        skip_data = [["Row", "Name", "Reason"]]
        for s in skipped[:100]:
            skip_data.append([
                str(s.get('row', '')),
                str((s.get('data') or {}).get('name') or '-')[:40],
                str(s.get('reason', ''))[:80],
            ])
        t2 = Table(skip_data, repeatRows=1, colWidths=[1.5*cm, 5*cm, 10*cm])
        t2.setStyle(TableStyle([
            ('BACKGROUND', (0,0), (-1,0), colors.HexColor("#7F1D1D")),
            ('TEXTCOLOR', (0,0), (-1,0), colors.whitesmoke),
            ('FONTSIZE', (0,0), (-1,-1), 8),
            ('GRID', (0,0), (-1,-1), 0.3, colors.black),
            ('VALIGN', (0,0), (-1,-1), 'TOP'),
        ]))
        elements.append(t2)
        elements.append(Spacer(1, 12))

    all_warnings = warnings + errors
    if all_warnings:
        elements.append(Paragraph(f"ℹ️ Warnings ({len(all_warnings)})", styles["Heading2"]))
        for w in all_warnings[:80]:
            elements.append(Paragraph(f"• {str(w)[:200]}", styles["Normal"]))

    doc.build(elements)
    buffer.seek(0)
    return send_file(
        buffer,
        as_attachment=True,
        download_name=f"import_report_{job_id[:8]}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf",
        mimetype='application/pdf',
    )


# ===================== IMPORT VERIFICATION =====================
def verify_import(job_id, file_stream, target_category):
    # VERIFY_BACKEND_AGNOSTIC — works on both SQLite and Postgres.
    try:
        wb = load_workbook(file_stream, data_only=True)
        ws = wb.active
    except Exception as e:
        return {'error': f"Unable to read workbook: {str(e)}"}

    header_row_idx = None
    header_row = None
    for i, row in enumerate(ws.iter_rows(min_row=1, max_row=20, values_only=True)):
        if row and any(cell and isinstance(cell, str) and
                       ('item' in cell.lower() or 'qty' in cell.lower() or 'rate' in cell.lower()) for cell in row):
            header_row_idx = i + 1
            header_row = row
            break

    if header_row_idx is None:
        return {'error': 'Could not find header row'}

    header_map = {}
    for idx, cell in enumerate(header_row):
        if cell:
            cell_lower = str(cell).strip().lower()
            if cell_lower in ['item', 'product', 'name', 'details']:
                header_map['name'] = idx
            elif cell_lower in ['qty', 'quantity']:
                header_map['quantity'] = idx
            elif cell_lower in ['rate', 'cost', 'cost price', 'unit cost']:
                header_map['cost_price'] = idx
            elif cell_lower in ['amount', 'total cost']:
                header_map['total_cost'] = idx
            elif cell_lower in ['selling price', 'price', 'unit price']:
                header_map['selling_price'] = idx
            elif cell_lower in ['discount']:
                header_map['discount'] = idx

    required = ['name']
    missing = [f for f in required if f not in header_map]
    if missing:
        return {'error': f'Missing column: {", ".join(missing)} (only Name is required)'}

    mismatches = []
    skipped = []
    matched = 0
    total_rows = 0

    conn = None
    cursor = None
    try:
        import time
        time.sleep(0.2)
        conn = get_connection()
        cursor = conn.cursor()

        for row_idx, row in enumerate(ws.iter_rows(min_row=header_row_idx + 1, values_only=True), start=header_row_idx + 1):
            if not any(row):
                continue
            total_rows += 1

            name = str(row[header_map['name']]).strip() if row[header_map['name']] else ''
            if not name:
                skipped.append({'row': row_idx, 'reason': 'Product name is empty'})
                continue

            try:
                quantity = float(row[header_map['quantity']]) if header_map.get('quantity') is not None and row[header_map['quantity']] is not None else 0
            except:
                quantity = 0
            try:
                cost_price = float(row[header_map['cost_price']]) if header_map.get('cost_price') is not None and row[header_map['cost_price']] is not None else 0
            except:
                cost_price = 0
            try:
                total_cost = float(row[header_map['total_cost']]) if header_map.get('total_cost') is not None and row[header_map['total_cost']] is not None else 0
            except:
                total_cost = 0
            if total_cost == 0 and cost_price > 0 and quantity > 0:
                total_cost = cost_price * quantity
            selling_price = total_cost / quantity if quantity > 0 else 0
            try:
                discount = float(row[header_map.get('discount')]) if header_map.get('discount') is not None and row[header_map['discount']] is not None else 0
            except:
                discount = 0

            cursor.execute("""
                SELECT p.id, p.stock, p.cost_price, p.selling_price, p.discount
                FROM products p
                WHERE p.name = %s AND p.category = %s
                AND NOT EXISTS (
                    SELECT 1 FROM deleted_products dp
                    WHERE dp.product_id = p.id
                    AND dp.action IN ('PERMANENTLY DELETED', 'PRODUCT DELETED')
                    AND dp.source = 'product'
                )
            """, (name, target_category))
            product = cursor.fetchone()

            if not product:
                mismatches.append({
                    'row': row_idx,
                    'reason': 'Product not found in database',
                    'expected': {'name': name, 'qty': quantity, 'cost': cost_price, 'selling': selling_price, 'discount': discount}
                })
                continue

            product_id, db_stock, db_cost, db_selling, db_discount = product

            def compare_float(a, b, tolerance=0.001):
                return abs(a - b) <= tolerance

            issues = []
            if not compare_float(float(db_stock), float(quantity)):
                issues.append(f"stock: expected {quantity}, got {db_stock}")
            if not compare_float(float(db_cost), float(cost_price)):
                issues.append(f"cost: expected {cost_price:.2f}, got {db_cost:.2f}")
            if not compare_float(float(db_selling), float(selling_price)):
                issues.append(f"selling price: expected {selling_price:.2f}, got {db_selling:.2f}")
            if not compare_float(float(db_discount), float(discount)):
                issues.append(f"discount: expected {discount:.2f}, got {db_discount:.2f}")

            if issues:
                mismatches.append({
                    'row': row_idx,
                    'reason': '; '.join(issues),
                    'expected': {'name': name, 'qty': quantity, 'cost': cost_price, 'selling': selling_price, 'discount': discount},
                    'actual': {'stock': db_stock, 'cost': db_cost, 'selling': db_selling, 'discount': db_discount}
                })
            else:
                matched += 1

        return {
            'total_rows': total_rows,
            'matched': matched,
            'mismatches': mismatches,
            'skipped': skipped,
            'message': f"Verified {total_rows} rows: {matched} matched, {len(mismatches)} mismatches, {len(skipped)} skipped"
        }
    except Exception as e:
        return {'error': f"Verification failed: {str(e)}"}
    finally:
        if cursor:
            cursor.close()
        if conn:
            conn.close()

@app.route('/api/import/verify/<job_id>', methods=['POST'])
@admin_required
def api_import_verify(job_id):
    if 'file' not in request.files:
        return jsonify({'success': False, 'error': 'No file uploaded'}), 400

    file = request.files['file']
    if file.filename == '':
        return jsonify({'success': False, 'error': 'No file selected'}), 400

    if not allowed_file(file.filename):
        return jsonify({'success': False, 'error': 'File type not allowed'}), 400

    target_category = request.form.get('target_category', 'Accessory')
    if target_category not in ['Accessory', 'Screen']:
        return jsonify({'success': False, 'error': 'Invalid target category'}), 400

    file_content = file.read()
    file_stream = io.BytesIO(file_content)

    result = verify_import(job_id, file_stream, target_category)
    if 'error' in result:
        return jsonify({'success': False, 'error': result['error']}), 400

    return jsonify({'success': True, 'result': result})

# ===================== USER ACTIVITY SUMMARY =====================

@app.route('/activities')
@login_required
def activities():
    # Only admins can access
    if session.get('role') != 'admin':
        return render_template("error.html", message="Admin access required"), 403
    return render_template('activities.html')

@app.route('/api/user/activity-summary')
@login_required
def api_user_activity_summary():
    """Return aggregated activity stats per user (admins only)."""
    if session.get('role') != 'admin':
        return jsonify({'success': False, 'error': 'Unauthorized'}), 403

    current_username = session.get('username')
    conn = get_connection()
    cursor = conn.cursor()

    # Get oxbee user ID to exclude if needed
    cursor.execute("SELECT id FROM users WHERE username = 'oxbee'")
    oxbee_row = cursor.fetchone()
    OXBEE_USER_ID = oxbee_row[0] if oxbee_row else 1

    query = """
        SELECT 
            u.id, u.username, u.role,
            COUNT(l.id) as total_logs,
            SUM(CASE WHEN l.action = 'login' THEN 1 ELSE 0 END) as login_count,
            SUM(CASE WHEN l.action = 'logout' THEN 1 ELSE 0 END) as logout_count,
            SUM(CASE WHEN l.action = 'login_failed' THEN 1 ELSE 0 END) as failed_login_count,
            MAX(l.timestamp) as last_activity
        FROM users u
        LEFT JOIN user_logs l ON u.id = l.user_id
        WHERE 1=1
    """
    params = []
    # Exclude oxbee if current user is not oxbee (security)
    if current_username.lower() != 'oxbee':
        query += " AND u.id != %s"
        params.append(OXBEE_USER_ID)

    query += " GROUP BY u.id, u.username, u.role ORDER BY last_activity DESC NULLS LAST"
    cursor.execute(query, params)
    rows = cursor.fetchall()
    conn.close()

    result = []
    for row in rows:
        result.append({
            'user_id': row[0],
            'username': row[1],
            'role': row[2],
            'total_logs': row[3],
            'login_count': row[4],
            'logout_count': row[5],
            'failed_login_count': row[6],
            'last_activity': row[7].isoformat() if row[7] else None
        })
    return jsonify({'success': True, 'data': result})    

# ===================== INITIALIZE CLAIMS TABLE =====================
def init_claims_table():
    """Create the claims table if it doesn't exist"""
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS claims (
                id SERIAL PRIMARY KEY,
                product_id INTEGER NOT NULL,
                batch_id INTEGER NOT NULL,
                product_name VARCHAR(255) NOT NULL,
                brand VARCHAR(100) DEFAULT '',
                category VARCHAR(100) DEFAULT '',
                issue_type VARCHAR(100) NOT NULL,
                description TEXT DEFAULT '',
                quantity INTEGER NOT NULL DEFAULT 0,
                remaining_good INTEGER DEFAULT 0,
                status VARCHAR(20) DEFAULT 'active',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        # Create indexes
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_claims_product_id ON claims(product_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_claims_batch_id ON claims(batch_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_claims_status ON claims(status)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_claims_created_at ON claims(created_at)")
        
        conn.commit()
        print("✅ Claims table initialized successfully!")
    except Exception as e:
        print(f"❌ Error initializing claims table: {str(e)}")
        conn.rollback()
    finally:
        conn.close()

# ===================== CALL THE FUNCTION =====================
init_claims_table()

# ===================== NOTIFICATIONS TABLE + API =====================

# ── Postgres vs SQLite detection ──
_pg_backend_cache = None
def _pg_backend():
    """Detect whether we're talking to Postgres (vs SQLite).
    Cached after first call. Never raises."""
    global _pg_backend_cache
    if _pg_backend_cache is not None:
        return _pg_backend_cache
    import os
    url = os.getenv('DATABASE_URL', '')
    if url.startswith('postgres://') or url.startswith('postgresql://'):
        _pg_backend_cache = True
        return True
    # Fall back to introspecting an actual connection
    try:
        conn = get_connection()
        modname = (type(conn).__module__ or '').lower()
        is_pg = 'psycopg' in modname
        try: conn.close()
        except Exception: pass
        _pg_backend_cache = is_pg
    except Exception:
        _pg_backend_cache = False
    return _pg_backend_cache


def _auth_users_table():
    """Return the right qualified name for the users table."""
    return 'users' if _pg_backend() else 'auth.users'


# ── Purchase badges: schema, migration, and append helpers ──
_BADGE_CODES = ('excel_add','import_add','excel_update','import_update','page_update')


def _log_batch_update_inline(cur, batch_id, old_data, new_data,
                              source='import', user_id=None, username=None):
    """Record a batch edit in batch_update_history. Self-contained;
    app.py already imports preview_service but a local copy avoids
    circular-import risk during background import threads."""
    import json as _json
    diff = {}
    for key in old_data:
        if old_data.get(key) != new_data.get(key):
            diff[key] = {"old": old_data.get(key), "new": new_data.get(key)}
    if not diff:
        return
    try:
        cur.execute("""
            INSERT INTO batch_update_history
            (batch_id, changed_fields, source, user_id, username, updated_at)
            VALUES (%s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
        """, (batch_id, _json.dumps(diff), source, user_id, username))
        return
    except Exception:
        pass
    try:
        cur.execute("""
            INSERT INTO batch_update_history (batch_id, changed_fields, updated_at)
            VALUES (%s, %s, CURRENT_TIMESTAMP)
        """, (batch_id, _json.dumps(diff)))
    except Exception:
        pass


def init_batch_update_history():
    """Create batch_update_history if missing. Idempotent."""
    conn = get_connection()
    cur = conn.cursor()
    try:
        if _pg_backend():
            cur.execute("""
                CREATE TABLE IF NOT EXISTS batch_update_history (
                    id SERIAL PRIMARY KEY,
                    batch_id INTEGER NOT NULL,
                    changed_fields TEXT,
                    source TEXT,
                    user_id INTEGER,
                    username TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
        else:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS batch_update_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    batch_id INTEGER NOT NULL,
                    changed_fields TEXT,
                    source TEXT,
                    user_id INTEGER,
                    username TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
        # Idempotent column adds for existing installs
        for _ddl in (
            "ALTER TABLE batch_update_history ADD COLUMN source TEXT",
            "ALTER TABLE batch_update_history ADD COLUMN user_id INTEGER",
            "ALTER TABLE batch_update_history ADD COLUMN username TEXT",
        ):
            try:
                cur.execute(_ddl)
                conn.commit()
            except Exception:
                try: conn.rollback()
                except Exception: pass
        cur.execute("CREATE INDEX IF NOT EXISTS idx_buh_batch ON batch_update_history(batch_id)")
        conn.commit()
        print("OK batch_update_history ready.")
    except Exception as e:
        try: conn.rollback()
        except Exception: pass
        print("WARN batch_update_history: %s" % e)
    finally:
        try: conn.close()
        except Exception: pass


def init_purchase_badges():
    """Add badges + updated_at to purchase_batches if missing, and backfill
    badges from the legacy action column. Safe to run on every boot."""
    conn = get_connection()
    cur = conn.cursor()
    try:
        for ddl in (
            "ALTER TABLE purchase_batches ADD COLUMN badges TEXT",
            "ALTER TABLE purchase_batches ADD COLUMN updated_at TIMESTAMP",
        ):
            try:
                cur.execute(ddl)
                conn.commit()
            except Exception:
                try: conn.rollback()
                except Exception: pass
        # Backfill badges from action (only where badges is empty)
        cur.execute("""
            UPDATE purchase_batches
            SET badges = CASE
                WHEN COALESCE(action,'') = 'added_from_excel'   THEN '["excel_add"]'
                WHEN COALESCE(action,'') = 'updated_from_excel' THEN '["excel_update"]'
                WHEN COALESCE(action,'') = 'added_from_import'  THEN '["import_add"]'
                WHEN COALESCE(action,'') = 'updated_from_import' THEN '["import_update"]'
                ELSE COALESCE(badges, '[]')
            END
            WHERE badges IS NULL OR badges = '' OR badges = 'null'
        """)
        # Backfill updated_at from the business date (best guess)
        try:
            cur.execute("""
                UPDATE purchase_batches
                SET updated_at = date
                WHERE updated_at IS NULL
            """)
        except Exception:
            pass
        conn.commit()
        print("✅ purchase_batches badges + updated_at ready.")
    except Exception as e:
        try: conn.rollback()
        except Exception: pass
        print(f"⚠️  purchase_badges migration: {e}")
    finally:
        try: conn.close()
        except Exception: pass


def _set_batch_updated_at(batch_id):
    """Bump updated_at on a batch. Never raises."""
    try:
        conn = get_connection()
        cur = conn.cursor()
        cur.execute("UPDATE purchase_batches SET updated_at = CURRENT_TIMESTAMP WHERE id = %s", (batch_id,))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[badge-set-ua] {batch_id}: {e}")


def _append_batch_badge(batch_id, code):
    """Append `code` to a batch's badges JSON (dedup). Bumps updated_at.
    Never raises."""
    if code not in _BADGE_CODES:
        return
    try:
        conn = get_connection()
        cur = conn.cursor()
        cur.execute("SELECT COALESCE(badges, '[]') FROM purchase_batches WHERE id = %s", (batch_id,))
        r = cur.fetchone()
        if not r:
            conn.close()
            return
        try:
            arr = json.loads(r[0]) if r[0] else []
        except Exception:
            arr = []
        if not isinstance(arr, list):
            arr = []
        if code not in arr:
            arr.append(code)
            cur.execute("UPDATE purchase_batches SET badges = %s WHERE id = %s",
                        (json.dumps(arr), batch_id))
        cur.execute("UPDATE purchase_batches SET updated_at = CURRENT_TIMESTAMP WHERE id = %s", (batch_id,))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[badge-append] {batch_id} {code}: {e}")


def init_notifications_table():
    conn = get_connection()
    cur = conn.cursor()
    _url = os.getenv("DATABASE_URL", "") or ""
    _is_pg = _url.startswith("postgres")
    _id_col = "BIGSERIAL PRIMARY KEY" if _is_pg else "INTEGER PRIMARY KEY AUTOINCREMENT"
    try:
        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS notifications (
                id {_id_col},
                user_id INTEGER,
                kind TEXT NOT NULL,
                title TEXT NOT NULL,
                message TEXT,
                meta TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                dismissed_at TIMESTAMP
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications(user_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_notifications_dismissed ON notifications(dismissed_at)")

        # Auto-dismiss stale rows: anything dismissed, or older than 7 days.
        # Python-side cutoff so this works on both SQLite and Postgres.
        try:
            from datetime import datetime as _dt, timedelta as _td
            _is_pg_gc = False
            try:
                modname = (type(conn).__module__ or '').lower()
                _is_pg_gc = 'psycopg' in modname
            except Exception: pass
            if _is_pg_gc:
                cur.execute("SELECT pg_try_advisory_lock(20260101)")
                _got_lock = cur.fetchone()
                _got_lock = bool(_got_lock and _got_lock[0])
            else:
                _got_lock = True
            if _got_lock:
                try:
                    cutoff = (_dt.now() - _td(days=7)).isoformat(sep=' ')
                    cur.execute(
                        "DELETE FROM notifications "
                        "WHERE dismissed_at IS NOT NULL OR created_at < %s",
                        (cutoff,)
                    )
                finally:
                    if _is_pg_gc:
                        try: cur.execute("SELECT pg_advisory_unlock(20260101)")
                        except Exception: pass
            else:
                print('[notif-gc] skipped — another worker holds the lock')
        except Exception as _e:
            try: conn.rollback()
            except Exception: pass
            print(f"[notif-gc] {_e}")

        conn.commit()
        print("✅ notifications table ensured.")
    except Exception as e:
        print(f"❌ init_notifications_table: {e}")
        conn.rollback()
    finally:
        conn.close()


def add_notification(kind, title, message='', meta=None, user_id=None):
    """Insert a notification. Never raises — safe to call from any route."""
    try:
        conn = get_connection()
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO notifications (user_id, kind, title, message, meta)
            VALUES (%s, %s, %s, %s, %s)
        """, (user_id, kind, title, message, json.dumps(meta) if meta else None))
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        try:
            if 'conn' in locals(): conn.rollback()
        except Exception: pass
        print(f"[notify] insert failed: {e}")
        return False
    finally:
        try:
            if 'conn' in locals():
                try: conn.rollback()
                except Exception: pass
                conn.close()
        except Exception: pass


init_notifications_table()


init_purchase_badges()
init_batch_update_history()
init_app_settings_table()
@app.route('/api/notifications', methods=['GET'])
@login_required
def api_list_notifications():
    uid = session.get('user_id')
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT id, kind, title, message, meta, created_at
            FROM notifications
            WHERE dismissed_at IS NULL
              AND (user_id = %s OR user_id IS NULL)
            ORDER BY created_at DESC
            LIMIT 100
        """, (uid,))
        rows = cur.fetchall()
        items = []
        for r in rows:
            meta = {}
            if r[4]:
                try: meta = json.loads(r[4])
                except Exception: meta = {}
            items.append({
                'id': r[0], 'kind': r[1], 'title': r[2],
                'message': r[3] or '', 'meta': meta,
                'created_at': r[5].isoformat() if hasattr(r[5], 'isoformat') else str(r[5]),
            })
        return jsonify({'success': True, 'items': items})
    except Exception as e:
        try: conn.rollback()
        except Exception: pass
        print(f"[notifications] list failed: {e}")
        return jsonify({'success': True, 'items': []})
    finally:
        try:
            try: conn.rollback()
            except Exception: pass
            conn.close()
        except Exception: pass


@app.route('/api/notifications/<int:nid>/dismiss', methods=['POST'])
@login_required
def api_dismiss_notification(nid):
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute("""
            UPDATE notifications SET dismissed_at = CURRENT_TIMESTAMP
            WHERE id = %s AND (user_id = %s OR user_id IS NULL)
        """, (nid, session.get('user_id')))
        conn.commit()
        return jsonify({'success': True})
    finally:
        conn.close()


@app.route('/api/notifications/clear', methods=['POST'])
@login_required
def api_clear_notifications():
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute("""
            UPDATE notifications SET dismissed_at = CURRENT_TIMESTAMP
            WHERE dismissed_at IS NULL AND (user_id = %s OR user_id IS NULL)
        """, (session.get('user_id'),))
        conn.commit()
        return jsonify({'success': True})
    finally:
        conn.close()


# ===================== PING =====================
@app.route('/api/sync/broadcast', methods=['POST'])
@login_required
def api_sync_broadcast():
    """PHASE5 — when a shell user pushes changes, notify OTHER online users
    so they can refresh their view. Broadcast (user_id=NULL) + deduped per
    actor within 10 minutes to avoid notification spam."""
    from datetime import datetime as _dt, timezone as _tz
    try:
        data = request.json or {}
        summary = str(data.get('summary') or '').strip()
        action_count = int(data.get('action_count') or 0)
        if not summary or action_count <= 0:
            return jsonify({'success': True, 'skipped': 'no_changes'})

        actor = session.get('username') or 'a user'
        title = '\U0001F504 New data from @' + actor
        message = summary + ' \u2014 tap Sync Now to refresh your view.'

        conn = get_connection()
        cur = conn.cursor()

        # Dedupe: any existing un-dismissed broadcast from this actor
        # within the last 10 minutes gets updated instead of duplicated.
        existing_id = None
        try:
            cur.execute("""
                SELECT id, created_at FROM notifications
                WHERE kind = 'sync_broadcast'
                  AND user_id IS NULL
                  AND dismissed_at IS NULL
                ORDER BY created_at DESC
                LIMIT 1
            """)
            row = cur.fetchone()
            if row:
                created_at = row[1]
                # Python-side age comparison so it works on both PG & SQLite
                age_seconds = 99999
                try:
                    if hasattr(created_at, 'timestamp') or hasattr(created_at, 'tzinfo'):
                        now = _dt.now(_tz.utc)
                        ca = created_at if created_at.tzinfo else created_at.replace(tzinfo=_tz.utc)
                        age_seconds = (now - ca).total_seconds()
                    else:
                        from datetime import datetime as _dt2
                        ca = _dt2.fromisoformat(str(created_at))
                        if ca.tzinfo is None:
                            ca = ca.replace(tzinfo=_tz.utc)
                        age_seconds = (_dt.now(_tz.utc) - ca).total_seconds()
                except Exception:
                    age_seconds = 99999
                if age_seconds < 600:
                    existing_id = row[0]
        except Exception:
            pass

        if existing_id:
            cur.execute("""
                UPDATE notifications
                SET title = %s, message = %s, created_at = CURRENT_TIMESTAMP
                WHERE id = %s
            """, (title, message, existing_id))
        else:
            cur.execute("""
                INSERT INTO notifications (user_id, kind, title, message, meta)
                VALUES (NULL, 'sync_broadcast', %s, %s, %s)
            """, (title, message, json.dumps({
                'actor': actor, 'summary': summary, 'count': action_count
            })))
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'deduped': bool(existing_id)})
    except Exception as e:
        print(f'[sync_broadcast] {e}')
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/ping', methods=['GET'])
def ping():
    return jsonify({"status": "ok", "message": "Deployed version is current"})




# ===================== AI CHAT (GEMINI) =====================
def _build_inventory_context_block(ctx):
    """PHASE4 — compact inventory snapshot for the Gemini prompt."""
    if not ctx:
        return ''
    lines = []

    summary = ctx.get('summary') or {}
    if summary:
        lines.append('== LIVE SYSTEM SNAPSHOT ==')
        lines.append('Total products: ' + str(summary.get('total_products', 0)))
        lines.append('Total batches: ' + str(summary.get('total_batches', 0)))
        lines.append('Total sales (all time): ' + str(summary.get('total_sales', 0)))
        lines.append('Total revenue (all time): GHS ' + format(float(summary.get('total_revenue', 0)), '.2f'))
        lines.append('--- TODAY ---')
        lines.append('Sales today: ' + str(summary.get('today_sales_count', 0)))
        lines.append('Revenue today: GHS ' + format(float(summary.get('today_revenue', 0)), '.2f'))
        lines.append('Profit today: GHS ' + format(float(summary.get('today_profit', 0)), '.2f'))
        lines.append('Purchases today: ' + str(summary.get('today_purchases_count', 0)))
        lines.append('Claims today: ' + str(summary.get('today_claims_count', 0)))
        _today_items = summary.get('today_items', [])
        if _today_items:
            _ti_str = ', '.join([str(i.get('name')) + ' (' + str(i.get('qty')) + ')' for i in _today_items])
            lines.append('Items sold today: ' + _ti_str)
        else:
            lines.append('Items sold today: none yet')
        lines.append('-----------')

    products = ctx.get('products') or []
    if products:
        lines.append('')
        lines.append('== INVENTORY (showing ' + str(len(products)) + ' products) ==')
        for p in products:
            try:
                lines.append(
                    '- ' + str(p.get('name','?')) +
                    ' (brand: ' + str(p.get('brand','?')) +
                    ', cat: ' + str(p.get('category','?')) + '): ' +
                    'stock=' + str(p.get('stock',0)) +
                    ', selling_price=' + format(float(p.get('selling_price',0)), '.2f') +
                    ', cost_price=' + format(float(p.get('cost_price',0)), '.2f')
                )
            except Exception:
                pass

    batch_aggs = ctx.get('batch_aggregates') or []
    if batch_aggs:
        lines.append('')
        lines.append('== BATCH AGGREGATES (' + str(len(batch_aggs)) + ' products) ==')
        prod_by_id = {str(p.get('id')): p for p in products}
        for ba in batch_aggs:
            pid = str(ba.get('product_id'))
            p = prod_by_id.get(pid)
            name = p.get('name','?') if p else ('#' + pid)
            lines.append(
                '- ' + name + ': ' + str(ba.get('batch_count',0)) + ' batches, ' +
                'remaining=' + str(ba.get('total_remaining',0)) + ', ' +
                'claimed=' + str(ba.get('total_claimed',0))
            )

    top_sellers = ctx.get('top_sellers') or []
    if top_sellers:
        lines.append('')
        lines.append('== TOP SELLERS ==')
        for i, ts in enumerate(top_sellers, 1):
            lines.append(str(i) + '. ' + str(ts.get('name','?')) + ': ' + str(ts.get('qty',0)) + ' units')

    return '\n'.join(lines)

@app.route('/api/ai/chat', methods=['POST'])
def ai_chat():
    """
    Server-side proxy to Google Gemini.
    The API key never leaves the server — the frontend only talks
    to this endpoint.
    """
    if not ai_client:
        return jsonify({
            "success": False,
            "reply": "AI is not configured on the server. Please set GEMINI_API_KEY."
        }), 500

    try:
        data = request.get_json() or {}
        user_message = (data.get('message') or '').strip()
        if not user_message:
            return jsonify({
                "success": False,
                "reply": "Please type a message."
            }), 400

        # PHASE4 — client-supplied inventory snapshot for precise answers
        inventory_context = data.get('context') or {}

        # ── System prompt: teaches the AI how to behave inside OX Smart ──
                # ── System prompt: teaches the AI how to behave inside OX Smart ──
        # ── System prompt: teaches the AI how to behave inside OX Smart ──
        system_prompt = (
            "You are the OX Smart POS Assistant. You are an expert on the OX Smart Inventory & POS System, "
            "but you also possess vast general knowledge as an AI (Gemini).\n\n"
            "IMPORTANT RULES:\n"
            "1. Prioritize your internal knowledge of the OX Smart POS system when answering questions about the app.\n"
            "2. Provide precise, direct answers. DO NOT tell the user to 'go to this page and find it yourself'. "
            "If you know the answer or can calculate it, state it clearly.\n"
            "3. You can answer questions about business management, inventory logic, math, and general life matters.\n\n"
            "SYSTEM FEATURES KNOWLEDGE:\n"
            "- Products: Manage inventory (Accessories/Screens). View batches, edit prices.\n"
            "- Sales: Process transactions using FIFO (First-In-First-Out).\n"
            "- Purchases: Add stock/batches. Use 'Excel Preview' for bulk edits.\n"
            "- Claims: Track faulty items (reduces available stock).\n"
            "- Excel Preview: Spreadsheet-like interface for quick data editing.\n"
            "- Offline Mode: Works without internet. Saves to Dexie (local DB) and syncs later.\n"
            "- Import: Bulk import via Excel.\n"
            "- Low Stock: Alerts when items fall below threshold.\n\n"
            "NAVIGATION RULES:\n"
            "If the user explicitly asks to go to a page, output [NAVIGATE:page_name] on its own line.\n"
            "Valid pages: dashboard, products, sales, purchases, claims, settings, today-sales, analytics, archive, activities, logs, admin/users."
        )

        # PHASE4 — append live inventory snapshot if provided
        _ctx_block = _build_inventory_context_block(inventory_context)
        if _ctx_block:
            system_prompt = (
                system_prompt
                + "\n\n" + _ctx_block
                + "\n\nIMPORTANT: The LIVE SYSTEM SNAPSHOT above reflects "
                "the user's ACTUAL inventory and sales data right now. "
                "When they ask 'how many products/batches/sales do I have', "
                "'what is my top seller', 'what is the price of X', or any "
                "data question — answer DIRECTLY from this snapshot with exact "
                "numbers. DO NOT invent figures. DO NOT say 'check your dashboard'. "
                "If the question involves data not in the snapshot, say so clearly."
            )

        full_prompt = f"{system_prompt}\n\nUser: {user_message}\nAssistant:"

        # ── Call Gemini with model fallback + 503 retry ──
        import time as _time
        response = None
        last_err = None
        tried = []
        _models = ["gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-flash-latest"]
        for _model in _models:
            for _attempt in range(3):  # 3 tries per model on 503 only
                try:
                    response = ai_client.models.generate_content(
                        model=_model,
                        contents=full_prompt,
                    )
                    print(f"[ai-chat] OK model={_model} attempt={_attempt+1}")
                    break
                except Exception as _me:
                    last_err = _me
                    _err_str = str(_me)
                    _is_503 = ("503" in _err_str or "UNAVAILABLE" in _err_str or "ServerError" in type(_me).__name__)
                    if _is_503 and _attempt < 2:
                        _wait = 2 ** _attempt  # 1s, 2s
                        print(f"[ai-chat] model={_model} 503, retrying in {_wait}s (attempt {_attempt+1}/3)")
                        _time.sleep(_wait)
                        continue
                    tried.append(f"{_model}: {type(_me).__name__}")
                    print(f"[ai-chat] model={_model} FAILED: {type(_me).__name__}: {_me}")
                    break
            if response is not None:
                break

        if response is None:
            raise RuntimeError(f"All models failed. Tried: {', '.join(tried)}. Last: {type(last_err).__name__}: {last_err}")

        try:
            reply = (response.text or "").strip()
        except Exception as _te:
            raise RuntimeError(f"response.text raised {type(_te).__name__}: {_te}")

        if not reply:
            reply = "I couldn't generate a response. Please try again."

        return jsonify({"success": True, "reply": reply})

    except Exception as e:
        print(f"\u274c Gemini API Error: {type(e).__name__}: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({
            "success": False,
            "reply": "I'm having trouble connecting to my brain right now. Please try again.",
            "debug_error": f"{type(e).__name__}: {str(e)[:400]}"
        }), 500


@app.route('/api/ai/health', methods=['GET'])
def ai_health():
    """Quick check — used by the frontend to know if AI is wired up."""
    return jsonify({
        "success": True,
        "configured": ai_client is not None,
        "provider": "google-gemini",
        "model": "gemini-flash-latest (fallback: 3.6, 3.8, 4-argon)",
    })
# ============================================================
#  PREVIEW & EDIT DATA (Excel-like)
# ============================================================
from services.preview_service import (
    get_purchase_rows, get_sales_rows,
    save_purchases, save_sales,
    rows_to_csv,
    get_product_suggestions,
    PURCHASE_COLUMNS, SALES_COLUMNS,
)

@app.route('/preview-data')
@login_required
def preview_data_page():
    return render_template('preview_data.html')


@app.route('/api/preview/<kind>/<category>', methods=['GET'])
@login_required
def api_preview_rows(kind, category):
    if kind not in ('purchases', 'sales'):
        return jsonify({'success': False, 'error': 'Invalid kind'}), 400
    if category not in ('Accessory', 'Screen'):
        return jsonify({'success': False, 'error': 'Invalid category'}), 400
    try:
        rows = get_purchase_rows(category) if kind == 'purchases' else get_sales_rows(category)

        # Optionally append archived purchase rows (red-rows-on-reload)
        try:
            _inc = (request.args.get('include_deleted') or '').lower() in ('1','true','yes')
        except Exception:
            _inc = False
        if _inc and kind == 'purchases':
            try:
                from services.preview_service import get_archived_purchase_rows
                _arch = get_archived_purchase_rows(category)
                # Drop any archived rows whose batch_id already appears live
                _live_ids = set(str(r.get('batch_id') or '') for r in rows)
                for _a in _arch:
                    if str(_a.get('batch_id') or '') in _live_ids:
                        continue
                    rows.append(_a)
            except Exception as _e:
                print(f"[api_preview_rows] archived merge failed: {_e}")

        cols = PURCHASE_COLUMNS if kind == 'purchases' else SALES_COLUMNS
        return jsonify({
            'success': True,
            'kind': kind,
            'category': category,
            'columns': [{'key': c[0], 'header': c[1], 'type': c[2], 'editable': c[3]} for c in cols],
            'rows': rows,
            'count': len(rows),
        })
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/preview/<kind>/<category>', methods=['POST'])
@login_required
def api_preview_save(kind, category):
    if kind not in ('purchases', 'sales'):
        return jsonify({'success': False, 'error': 'Invalid kind'}), 400
    if category not in ('Accessory', 'Screen'):
        return jsonify({'success': False, 'error': 'Invalid category'}), 400

    # Only admins can modify data
    is_admin = (session.get('role') == 'admin'
                or str(session.get('username') or '').lower() == 'oxbee')
    if not is_admin:
        return jsonify({'success': False, 'error': 'Admin access required'}), 403

    data = request.json or {}
    rows = data.get('rows', [])
    deleted_ids = data.get('deleted_ids', []) or []
    dirty_ids = data.get('dirty_ids', None)
    update_mode = (data.get('update_mode') or 'auto').lower()
    if update_mode not in ('auto', 'update', 'create'):
        update_mode = 'auto'
    mode = (data.get('mode') or 'merge').lower()
    if mode not in ('replace', 'append', 'merge'):
        return jsonify({'success': False, 'error': 'Invalid mode'}), 400

    print(f"[api-preview-save] kind={kind} cat={category} mode={mode} rows={len(rows)} "
          f"deleted_ids={deleted_ids!r} dirty_ids={dirty_ids!r} update_mode={update_mode}")

    try:
        if kind == 'purchases':
            stats = save_purchases(rows, category, mode,
                                   deleted_ids=deleted_ids,
                                   dirty_ids=dirty_ids)
        else:
            stats = save_sales(rows, category, mode, deleted_ids=deleted_ids,
                               user_id=session.get('user_id'))
        try:
            ins = stats.get('inserted', 0); upd = stats.get('updated', 0); dlt = stats.get('deleted', 0)
            bits = []
            if ins: bits.append(f'{ins} added')
            if upd: bits.append(f'{upd} updated')
            if dlt: bits.append(f'{dlt} deleted')
            if bits:
                _badge_hint = []
                if ins: _badge_hint.append('excel_add')
                if upd: _badge_hint.append('excel_update')
                add_notification(
                    'preview_save',
                    f'📊 {kind.title()} saved ({category})',
                    ', '.join(bits) + (' · badges: ' + ', '.join(_badge_hint) if _badge_hint else ''),
                    {'kind': kind, 'category': category, 'mode': mode,
                     'inserted': ins, 'updated': upd, 'deleted': dlt,
                     'badges': _badge_hint},
                    user_id=session.get('user_id'),
                )
        except Exception as _ne:
            print(f"[notify] preview hook: {_ne}")
        return jsonify({'success': True, 'mode': mode, 'stats': stats})
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/preview/suggestions/<category>', methods=['GET'])
@login_required
def api_preview_suggestions(category):
    if category not in ('Accessory', 'Screen'):
        return jsonify({'success': False, 'error': 'Invalid category'}), 400
    try:
        data = get_product_suggestions(category)
        return jsonify({'success': True, **data})
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/preview/<kind>/<category>/export.csv', methods=['GET'])
@login_required
def api_preview_export_csv(kind, category):
    if kind not in ('purchases', 'sales'):
        return jsonify({'success': False, 'error': 'Invalid kind'}), 400
    if category not in ('Accessory', 'Screen'):
        return jsonify({'success': False, 'error': 'Invalid category'}), 400
    rows = get_purchase_rows(category) if kind == 'purchases' else get_sales_rows(category)
    csv_data = rows_to_csv(rows, kind)
    from flask import Response
    fname = f"{kind}_{category}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return Response(
        csv_data,
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename="{fname}"'},
    )


# ---------------------- RUN THE APP ----------------------
# ───── non-admin sensitive-field strip (phase 11a) ─────
_PATH_KEY_MAP = {
    '/api/dashboard/summary':       {'profit'},
    '/api/today_sales':             {'profit', 'cost_price', 'net_profit'},
    '/api/sales/products':          {'cost_price'},
    '/api/purchases':               {'cost_price', 'total_cost', 'discount', 'sold_quantity'},
    '/api/analytics/summary':       {'profit'},
    '/api/analytics/top_products':  {'profit'},
}
_HISTORY_KEYS = {'original_cost_price', 'current_cost_price', 'profit', 'cost_price'}


def _is_admin_session():
    """Admin = role 'admin' OR username 'oxbee' (case-insensitive)."""
    try:
        role = (session.get('role') or '').strip().lower()
        user = (session.get('username') or '').strip().lower()
        return role == 'admin' or user == 'oxbee'
    except Exception:
        return False


def _strip_sensitive(obj, keys):
    """Recursively drop `keys` from dicts (and dicts inside lists)."""
    if isinstance(obj, dict):
        return {k: _strip_sensitive(v, keys) for k, v in obj.items() if k not in keys}
    if isinstance(obj, list):
        return [_strip_sensitive(v, keys) for v in obj]
    return obj


@app.after_request
def _strip_sensitive_for_non_admin(response):
    try:
        if _is_admin_session():
            return response
        path = (request.path or '').rstrip('/')
        if path.startswith('/api/purchases/') and path.endswith('/history'):
            keys = _HISTORY_KEYS
        else:
            keys = _PATH_KEY_MAP.get(path)
        if not keys:
            return response
        if response.mimetype != 'application/json':
            return response
        data = response.get_json(silent=True)
        if data is None:
            return response
        cleaned = _strip_sensitive(data, keys)
        response.set_data(json.dumps(cleaned))
        response.content_length = len(response.get_data())
    except Exception:
        # never 500 on a strip failure
        pass
    return response
# ───── end non-admin sensitive-field strip ─────



# ===================== Phase 2 — Sale sync_id idempotency =====================
def init_sales_sync_id():
    """Add sales.sync_id column + index for offline sale idempotency."""
    conn = get_connection()
    cur = conn.cursor()
    try:
        try:
            cur.execute("ALTER TABLE sales ADD COLUMN sync_id TEXT")
            conn.commit()
        except Exception:
            try: conn.rollback()
            except Exception: pass
        try:
            cur.execute("CREATE INDEX IF NOT EXISTS idx_sales_sync_id ON sales(sync_id)")
            conn.commit()
        except Exception:
            try: conn.rollback()
            except Exception: pass
        print("OK sales.sync_id ready.")
    except Exception as e:
        print("WARN init_sales_sync_id: " + str(e))
    finally:
        try: conn.close()
        except Exception: pass


@app.before_request
def _sales_sync_id_dedup_guard():
    """Phase 2: short-circuit a replayed offline sale POST by sync_id."""
    if request.path == '/api/sales/complete' and request.method == 'POST':
        if 'user_id' not in session:
            return None
        data = request.get_json(silent=True) or {}
        sync_id = (data.get('sync_id') or '').strip() if data.get('sync_id') else ''
        if sync_id:
            try:
                _c = get_connection()
                _cur = _c.cursor()
                _cur.execute("SELECT id FROM sales WHERE sync_id = %s", (sync_id,))
                _existing = _cur.fetchone()
                _c.close()
                if _existing:
                    print("[sales-dedup] sync_id=" + sync_id + " already -> sale " + str(_existing[0]))
                    return jsonify({
                        'success': True,
                        'sale_id': _existing[0],
                        'already_synced': True,
                        'total': 0,
                        'date': None,
                        'receipt_text': 'Already synced',
                        'receipt_file': None,
                        'payment_method': data.get('payment_method', 'cash'),
                        'cheque_number': data.get('cheque_number'),
                    })
            except Exception as _e:
                print("[sales-dedup] check failed: " + str(_e))
    return None


@app.after_request
def _sales_sync_id_stamp(response):
    """Phase 2: stamp sync_id onto the newly created sale row."""
    try:
        if request.path == '/api/sales/complete' and request.method == 'POST':
            if response.status_code == 200:
                try:
                    data = request.get_json(silent=True) or {}
                    body = response.get_json(silent=True) or {}
                except Exception:
                    return response
                sync_id = (data.get('sync_id') or '').strip() if data.get('sync_id') else ''
                if sync_id and not body.get('already_synced'):
                    new_sale_id = body.get('sale_id')
                    if new_sale_id:
                        try:
                            _c = get_connection()
                            _cur = _c.cursor()
                            _cur.execute("UPDATE sales SET sync_id = %s WHERE id = %s",
                                         (sync_id, new_sale_id))
                            _c.commit()
                            _c.close()
                        except Exception as _e:
                            print("[sales-stamp] " + str(_e))
    except Exception:
        pass
    return response


init_sales_sync_id()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)