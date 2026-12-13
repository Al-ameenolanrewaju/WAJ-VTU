from io import BytesIO
import os
import json
import uuid
import hashlib
import hmac
import secrets
import requests
import threading
from dotenv import load_dotenv
from urllib.parse import quote, urlsplit
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from markupsafe import escape
from sqlalchemy import inspect, text, func, or_
from flask import Flask, request, jsonify, render_template_string, redirect, url_for, session, abort, Response, send_from_directory
from werkzeug.middleware.proxy_fix import ProxyFix

from models import (
    db, User, Transaction, InboundMessage, SavedService, ServiceMarkup, PaymentFeeTier, AdminAuditLog,
    Referral, ReferralReward, MarketingContent, MarketingCampaign, MarketingMessage, MarketingSetting,
    SupportTicket, VisitorLog, PushSubscription, UserNotification, SocialTrafficClick, PlanPriceOverride
)
from wallet_service import generate_payment_link, get_payment_fee_percentage

# Import provider functions from the ClubKonnect adapter.
from provider import (
    fetch_data_variations,
    process_data_purchase,
    process_airtime_purchase,
    fetch_cable_plans,
    verify_smartcard,
    process_cable_tv,
    verify_meter,
    process_electricity_payment,
    verify_betting_account,
    process_betting_topup,
    fetch_education_packages,
    process_education_pin,
    fetch_account_balance,
    fetch_swiftbills_balance,
)
load_dotenv()
app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
# Registered near the bottom of this file (after `db.init_app(app)` and the
# startup block below) to avoid a circular import — web.py imports `app`
# from this module, so it must exist before web.py is imported.
secret_key = os.getenv("SECRET_KEY")
if not secret_key:
    raise RuntimeError("SECRET_KEY environment variable is required for secure sessions")
app.config['SECRET_KEY'] = secret_key
app.config['DEBUG'] = os.getenv('FLASK_ENV', '').strip().lower() == 'development'
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = os.getenv('FLASK_ENV', '').strip().lower() == 'production' or os.getenv('APP_BASE_URL', '').lower().startswith('https://')
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)
app.config['PREFERRED_URL_SCHEME'] = 'https'

# --- CONFIGURATION ---
DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL environment variable is required")
is_testing = os.getenv("IS_TESTING") == "true"
is_development = os.getenv("FLASK_ENV", "").strip().lower() == "development"
if is_testing and DATABASE_URL.startswith(("postgres://", "postgresql://")):
    raise RuntimeError("Tests cannot run against PostgreSQL; use a local SQLite DATABASE_URL")
if is_development and not is_testing:
    DATABASE_URL = "sqlite:///local.db"
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)
if not DATABASE_URL.startswith(("postgresql://", "sqlite://")):
    raise RuntimeError("DATABASE_URL must use PostgreSQL in production or SQLite during local development/tests")
app.config['SQLALCHEMY_DATABASE_URI'] = DATABASE_URL
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
    'pool_pre_ping': True,
    'pool_recycle': 300,
}
if DATABASE_URL.startswith("postgresql://"):
    # Supabase/Render pooler connections can reject reused prepared statements.
    # In Psycopg 3 the valid way to disable statement preparation is with
    # prepare_threshold=None, not prepared_statement_cache_size.
    app.config['SQLALCHEMY_ENGINE_OPTIONS']['connect_args'] = {
        'options': '-csearch_path=public',
        'prepare_threshold': None,
    }
ALLOW_DB_MUTATIONS = os.getenv("ALLOW_DB_MUTATIONS", "false").strip().lower() in {"1", "true", "yes", "on"}
BRIDGE_BASE_URL = os.getenv("BRIDGE_URL") or os.getenv(
    "NODE_BRIDGE_URL", "http://localhost:3000"
)
BRIDGE_URL = (
    BRIDGE_BASE_URL
    if BRIDGE_BASE_URL.rstrip("/").endswith("/api/sendText")
    else f"{BRIDGE_BASE_URL.rstrip('/')}/api/sendText"
)
BRIDGE_API_TOKEN = os.getenv("BRIDGE_API_TOKEN", "")
FLUTTERWAVE_SECRET_KEY = os.getenv("FLW_SECRET_KEY", "")
APP_BASE_URL = (os.getenv("APP_BASE_URL") or os.getenv("PUBLIC_BASE_URL") or "http://localhost:5000").rstrip("/")
FLUTTERWAVE_CALLBACK_URL = os.getenv("FLUTTERWAVE_CALLBACK_URL") or f"{APP_BASE_URL}/payments/flutterwave/callback"
META_API_TOKEN = os.getenv("META_API_TOKEN", "").strip()
META_PHONE_NUMBER_ID = os.getenv("META_PHONE_NUMBER_ID", "").strip()
META_API_VERSION = os.getenv("META_API_VERSION", "v20.0").strip()
META_VERIFY_TOKEN = os.getenv("META_VERIFY_TOKEN", "").strip()
WHATSAPP_BOT_PHONE = os.getenv("WHATSAPP_BOT_PHONE", "2348102314725").strip()
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", ADMIN_USERNAME).strip().lower()
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "").strip()
RESEND_FROM_EMAIL = os.getenv("RESEND_FROM_EMAIL", "").strip()
app.config['ADMIN_EMAIL'] = ADMIN_EMAIL
app.config['RESEND_API_KEY'] = RESEND_API_KEY
app.config['RESEND_FROM_EMAIL'] = RESEND_FROM_EMAIL

# 2. Bind the single db instance from models.py to app
db.init_app(app)

# Temporary read-only verification route for two allowlisted sandbox references.
from flutterwave_reconciliation import verify_pending_flutterwave_references  # noqa: E402,F401

from auth import auth_bp  # noqa: E402
app.register_blueprint(auth_bp)
# web.py imports `app` from this module, so it must be imported after `app`
# is defined above (deferred import avoids a circular-import error).
def _register_web_blueprint():
    from web import web_bp
    app.register_blueprint(web_bp)
_register_web_blueprint()

def _register_marketing_blueprint():
    from admin_marketing import marketing_admin_bp
    app.register_blueprint(marketing_admin_bp)
_register_marketing_blueprint()
try:
    from services.push_service import start_daily_push_background_worker
    start_daily_push_background_worker(app)
except Exception as _push_init_exc:
    app.logger.warning(f"Could not initialize daily push background worker: {_push_init_exc}")


@app.context_processor
def inject_global_analytics():
    from services.push_service import get_vapid_public_key
    return {
        "ga_measurement_id": os.getenv("GA_MEASUREMENT_ID", "").strip(),
        "vapid_public_key": get_vapid_public_key(),
    }