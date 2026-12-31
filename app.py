from io import BytesIO
from PIL import Image, ImageDraw, ImageFont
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
PAYSTACK_SECRET_KEY = os.getenv("PAYSTACK_SECRET_KEY", "").strip()
PAYSTACK_CALLBACK_URL = os.getenv("PAYSTACK_CALLBACK_URL") or f"{APP_BASE_URL}/payments/paystack/callback"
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

# Owner-only Telegram alerts are sent after database commits and never
# participate in payment or vending transaction success/failure decisions.
from services.owner_telegram import register_owner_telegram_notifications
register_owner_telegram_notifications()

# Private owner-only Telegram commands (stats/help) are handled via a verified webhook.
from services.owner_telegram_commands import owner_telegram_commands_bp
app.register_blueprint(owner_telegram_commands_bp)

# Temporary read-only Flutterwave verification route; sandbox-only guard is enforced in handler.
from flutterwave_reconciliation import register_reconciliation_route  # noqa: E402
register_reconciliation_route(app, db, Transaction)

# Temporary read-only Flutterwave verification for allowlisted sandbox references.
import flutterwave_reconciliation  # noqa: E402,F401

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


def detect_traffic_source(req):
    """
    Determines the visitor traffic source from UTM parameters or HTTP Referer.
    """
    utm_source = (req.args.get("utm_source") or req.args.get("source") or "").strip().lower()
    if utm_source:
        name_map = {
            "whatsapp_status": "WhatsApp Status",
            "whatsapp_group": "WhatsApp Group",
            "whatsapp": "WhatsApp",
            "wa": "WhatsApp",
            "facebook": "Facebook",
            "fb": "Facebook",
            "instagram": "Instagram",
            "ig": "Instagram",
            "twitter": "X (Twitter)",
            "x": "X (Twitter)",
            "web_push": "Web Push Notification",
            "tiktok": "TikTok",
            "google": "Google Ads / Campaign",
            "linkedin": "LinkedIn",
            "youtube": "YouTube",
            "telegram": "Telegram",
            "email": "Email Campaign",
            "sms": "SMS Campaign",
        }
        return name_map.get(utm_source, utm_source.title())

    referrer = req.referrer
    if not referrer:
        return "Direct"

    try:
        parsed = urlsplit(referrer)
        domain = (parsed.netloc or "").lower()
        if req.host and (domain == req.host.lower() or domain.endswith("." + req.host.lower())):
            return "Internal"

        if any(w in domain for w in ["whatsapp", "l.wl.co", "wa.me"]):
            return "WhatsApp"
        if any(f in domain for f in ["facebook.com", "fb.me", "l.facebook.com", "m.facebook.com"]):
            return "Facebook"
        if any(i in domain for i in ["instagram.com", "l.instagram.com"]):
            return "Instagram"
        if any(t in domain for t in ["twitter.com", "t.co", "x.com"]):
            return "X (Twitter)"
        if "google." in domain:
            return "Google Search"
        if "bing." in domain:
            return "Bing Search"
        if "tiktok.com" in domain:
            return "TikTok"
        if any(y in domain for y in ["youtube.com", "youtu.be"]):
            return "YouTube"
        if any(tel in domain for tel in ["t.me", "telegram.org"]):
            return "Telegram"
        if "linkedin.com" in domain:
            return "LinkedIn"
        if "nairaland.com" in domain:
            return "Nairaland"

        if domain.startswith("www."):
            domain = domain[4:]
        return domain or "Referral"
    except Exception:
        return "Referral"


@app.before_request
def track_visitor_traffic():
    if request.method != "GET":
        return

    path = request.path
    ignored_prefixes = (
        "/static/",
        "/favicon.ico",
        "/robots.txt",
        "/sitemap.xml",
        "/manifest.webmanifest",
        "/health",
        "/webhook",
        "/payments/flutterwave/webhook",
        "/payments/flutterwave/callback",
        "/payments/paystack/webhook",
        "/payments/paystack/callback",
        "/api/",
        "/admin",
    )
    if any(path.startswith(prefix) for prefix in ignored_prefixes):
        return

    user_agent_str = (request.headers.get("User-Agent") or "").lower()
    bot_markers = ("bot", "spider", "crawler", "curl", "wget", "headless", "uptime", "python-requests", "render-ping")
    if any(marker in user_agent_str for marker in bot_markers):
        return

    try:
        visitor_id = session.get("visitor_id")
        if not visitor_id:
            visitor_id = secrets.token_hex(16)
            session["visitor_id"] = visitor_id

        last_logged_time = session.get("_v_last_time")
        last_logged_path = session.get("_v_last_path")
        now_ts = datetime.now(timezone.utc).timestamp()
        if last_logged_path == path and last_logged_time and (now_ts - last_logged_time < 30):
            return

        source = detect_traffic_source(request)
        if source == "Internal":
            source = session.get("_v_initial_source", "Direct")
        else:
            session["_v_initial_source"] = source

        session["_v_last_time"] = now_ts
        session["_v_last_path"] = path

        user_id = session.get("user_id")

        req_utm_source = (request.args.get("utm_source") or "").strip().lower()
        if req_utm_source:
            session["utm_source"] = req_utm_source[:50]
            session["utm_medium"] = (request.args.get("utm_medium") or "social").strip()[:50]
            session["utm_campaign"] = (request.args.get("utm_campaign") or "").strip()[:100]
            try:
                import hashlib
                client_ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()
                ip_hash = hashlib.sha256(client_ip.encode("utf-8")).hexdigest()[:16] if client_ip else None
                s_click = SocialTrafficClick(
                    utm_source=req_utm_source[:50],
                    utm_medium=session["utm_medium"],
                    utm_campaign=session["utm_campaign"],
                    landing_path=path[:250],
                    ip_hash=ip_hash,
                    user_id=user_id,
                )
                db.session.add(s_click)
            except Exception:
                pass

        visit = VisitorLog(
            visitor_id=visitor_id,
            user_id=user_id,
            path=path[:250],
            source=source[:100],
            referrer=(request.referrer or "")[:500] if request.referrer else None,
            utm_source=(request.args.get("utm_source") or "")[:100] or None,
            utm_medium=(request.args.get("utm_medium") or "")[:100] or None,
            utm_campaign=(request.args.get("utm_campaign") or "")[:100] or None,
            user_agent=user_agent_str[:250] if user_agent_str else None,
        )
        db.session.add(visit)
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        app.logger.debug(f"[visitor_log] Could not record visit: {exc}")




# --- IN-APP USER NOTIFICATION API ROUTES ---
@app.route("/api/notifications", methods=["GET"])
def api_get_notifications():
    user_id = session.get("user_id")
    if not user_id:
        return jsonify({"unread_count": 0, "notifications": []})
    from services.user_notification_service import get_user_notifications
    return jsonify(get_user_notifications(user_id=user_id, limit=20))


@app.route("/api/notifications/read/<int:notification_id>", methods=["POST"])
def api_mark_notification_read(notification_id):
    user_id = session.get("user_id")
    if not user_id:
        return jsonify({"status": "error", "message": "Login required"}), 401
    from services.user_notification_service import mark_notification_as_read
    success = mark_notification_as_read(notification_id=notification_id, user_id=user_id)
    return jsonify({"status": "success" if success else "error"})


@app.route("/api/notifications/read-all", methods=["POST"])
def api_mark_all_notifications_read():
    user_id = session.get("user_id")
    if not user_id:
        return jsonify({"status": "error", "message": "Login required"}), 401
    from services.user_notification_service import mark_all_notifications_as_read
    mark_all_notifications_as_read(user_id=user_id)
    return jsonify({"status": "success"})

# --- WEB PUSH API ROUTES ---

@app.route("/service-worker.js")
def service_worker_root():
    response = send_from_directory("static", "service-worker.js", mimetype="application/javascript")
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response

@app.route("/api/push/vapid-public-key", methods=["GET"])
def api_push_vapid_key():
    from services.push_service import get_vapid_public_key
    return jsonify({"success": True, "publicKey": get_vapid_public_key()})


@app.route("/api/push/subscribe", methods=["POST"])
def api_push_subscribe():
    from services.push_service import save_subscription
    sub_data = request.get_json(silent=True) or {}
    user_id = session.get("user_id")
    user_agent = request.headers.get("User-Agent")
    sub, err = save_subscription(sub_data, user_id=user_id, user_agent=user_agent)
    if not sub:
        return jsonify({"status": "error", "message": err}), 400
    return jsonify({"status": "success", "message": "Subscribed to push notifications"})


@app.route("/api/push/unsubscribe", methods=["POST"])
def api_push_unsubscribe():
    from services.push_service import remove_subscription
    sub_data = request.get_json(silent=True) or {}
    endpoint = sub_data.get("endpoint")
    user_id = session.get("user_id")
    remove_subscription(endpoint=endpoint, user_id=user_id if not endpoint else None)
    return jsonify({"status": "success", "message": "Unsubscribed"})


@app.route("/api/push/status", methods=["GET"])
def api_push_status():
    from models import PushSubscription
    user_id = session.get("user_id")
    endpoint = request.args.get("endpoint")
    user_pref = True
    if user_id:
        u = db.session.get(User, user_id)
        if u is not None:
            user_pref = getattr(u, "push_notifications_enabled", True)

    is_sub = False
    if endpoint:
        sub = PushSubscription.query.filter_by(endpoint=endpoint.strip()).first()
        is_sub = sub is not None
    elif user_id:
        sub = PushSubscription.query.filter_by(user_id=user_id).first()
        is_sub = sub is not None

    return jsonify({
        "subscribed": is_sub and user_pref,
        "device_subscribed": is_sub,
        "user_preference_enabled": user_pref,
    })


@app.route("/api/push/toggle-preference", methods=["POST"])
def api_push_toggle_preference():
    user_id = session.get("user_id")
    if not user_id:
        return jsonify({"status": "error", "message": "Login required"}), 401

    user = db.session.get(User, user_id)
    if not user:
        return jsonify({"status": "error", "message": "User not found"}), 404

    data = request.get_json(silent=True) or {}
    if "enabled" in data:
        user.push_notifications_enabled = bool(data["enabled"])
    else:
        user.push_notifications_enabled = not user.push_notifications_enabled

    db.session.commit()
    return jsonify({
        "status": "success",
        "push_notifications_enabled": user.push_notifications_enabled
    })


@app.route("/sitemap.xml")
def sitemap():
    """Expose public pages to search engines without indexing private screens."""
    public_endpoints = ("web.home", "auth.login", "auth.signup", "auth.forgot_password")
    base_url = APP_BASE_URL
    urls = []
    for endpoint in public_endpoints:
        urls.append(f"  <url><loc>{escape(f'{base_url}{url_for(endpoint)}')}</loc></url>")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(urls)
        + "\n</urlset>\n"
    )
    return Response(xml, mimetype="application/xml")


@app.route("/robots.txt")
def robots():
    return Response(
        f"User-agent: *\nAllow: /\nDisallow: /dashboard\nDisallow: /admin\nSitemap: {APP_BASE_URL}/sitemap.xml\n",
        mimetype="text/plain",
    )


@app.route("/manifest.webmanifest")
@app.route("/static/manifest.webmanifest")
def manifest():
    manifest_path = os.path.join(app.static_folder, "manifest.webmanifest")
    with open(manifest_path, "r", encoding="utf-8") as handle:
        return jsonify(json.load(handle))


def ensure_database_schema():
    """Add model columns to existing deployments that predate the current schema."""
    inspector = inspect(db.engine)
    existing_tables = set(inspector.get_table_names())
    if "admin_audit_logs" not in existing_tables:
        AdminAuditLog.__table__.create(bind=db.engine)
    if "visitor_logs" not in existing_tables:
        VisitorLog.__table__.create(bind=db.engine)
    if "push_subscriptions" not in existing_tables:
        PushSubscription.__table__.create(bind=db.engine)
    if "user_notifications" not in existing_tables:
        UserNotification.__table__.create(bind=db.engine)
    if "social_traffic_clicks" not in existing_tables:
        SocialTrafficClick.__table__.create(bind=db.engine)
    if "plan_price_overrides" not in existing_tables:
        PlanPriceOverride.__table__.create(bind=db.engine)
    else:
        columns = {col["name"] for col in inspector.get_columns("plan_price_overrides")}
        if "custom_cost" not in columns:
            db.session.execute(text("ALTER TABLE plan_price_overrides ADD COLUMN custom_cost NUMERIC(10, 2)"))
            db.session.commit()

    marketing_table_map = {
        "referrals": Referral,
        "referral_rewards": ReferralReward,
        "marketing_content": MarketingContent,
        "marketing_campaigns": MarketingCampaign,
        "marketing_messages": MarketingMessage,
        "marketing_settings": MarketingSetting,
    }
    for tbl_name, tbl_model in marketing_table_map.items():
        if tbl_name not in existing_tables:
            tbl_model.__table__.create(bind=db.engine)

    # Add tiered data-markup columns to existing databases without requiring a destructive migration.
    if "service_markups" in existing_tables:
        markup_columns = {column["name"] for column in inspector.get_columns("service_markups")}
        tier_columns = {
            "tier_1_pct": "NUMERIC(5, 2) NOT NULL DEFAULT 5.00",
            "tier_2_pct": "NUMERIC(5, 2) NOT NULL DEFAULT 3.00",
            "tier_3_pct": "NUMERIC(5, 2) NOT NULL DEFAULT 2.00",
            "tier_4_pct": "NUMERIC(5, 2) NOT NULL DEFAULT 1.00",
            "max_markup": "NUMERIC(10, 2) NOT NULL DEFAULT 1000.00",
        }
        for column_name, column_type in tier_columns.items():
            if column_name not in markup_columns:
                db.session.execute(text(
                    f'ALTER TABLE "service_markups" ADD COLUMN "{column_name}" {column_type}'
                ))
        db.session.commit()

    dialect = db.engine.dialect.name
    json_type = "JSONB" if dialect == "postgresql" else "JSON"
    required_columns = {
        "users": {
            "paystack_customer_code": "VARCHAR(100)",
            "dva_account_number": "VARCHAR(20)",
            "dva_bank_name": "VARCHAR(50)",
            "version_id": "INTEGER NOT NULL DEFAULT 1",
            "email": "VARCHAR(120)",
            "password_hash": "VARCHAR(255)",
            "referral_code": "VARCHAR(30)",
            "referred_by_id": "INTEGER",
            "push_notifications_enabled": "BOOLEAN NOT NULL DEFAULT TRUE",
            "utm_source": "VARCHAR(50)",
            "utm_medium": "VARCHAR(50)",
            "utm_campaign": "VARCHAR(100)",
        },
        "transactions": {
            "meta_data": json_type,
            "provider_name": "VARCHAR(30)",
            "provider_reference": "VARCHAR(100)",
        },
    }

    for table_name, columns in required_columns.items():
        if table_name not in existing_tables:
            continue
        existing = {column["name"] for column in inspector.get_columns(table_name)}
        for column_name, column_type in columns.items():
            if column_name not in existing:
                db.session.execute(
                    text(f'ALTER TABLE "{table_name}" ADD COLUMN "{column_name}" {column_type}')
                )
    db.session.commit()

    # ORM-level unique=True on User.email doesn't add a DB constraint when the
    # column is added via ALTER TABLE above, so create the unique index
    # explicitly (partial index skips NULLs, since most users have no email).
    existing_indexes = {idx["name"] for idx in inspector.get_indexes("users")} if "users" in existing_tables else set()
    if "users" in existing_tables and "ix_users_email_unique" not in existing_indexes:
        where_clause = "WHERE email IS NOT NULL" if dialect == "postgresql" else ""
        db.session.execute(
            text(f'CREATE UNIQUE INDEX IF NOT EXISTS ix_users_email_unique ON "users" (email) {where_clause}')
        )
        db.session.commit()

    if "users" in existing_tables and "ix_users_referral_code" not in existing_indexes:
        where_clause = "WHERE referral_code IS NOT NULL" if dialect == "postgresql" else ""
        db.session.execute(
            text(f'CREATE UNIQUE INDEX IF NOT EXISTS ix_users_referral_code ON "users" (referral_code) {where_clause}')
        )
        db.session.commit()


SERVICE_TYPES = ("DATA_MTN", "DATA_AIRTEL", "DATA_GLO", "DATA_9MOBILE", "AIRTIME", "CABLE", "ELECTRICITY", "BETTING", "EDU")


def seed_service_markups():
    defaults = {
        "DATA_MTN": Decimal("5.00"), 
        "DATA_AIRTEL": Decimal("5.00"), 
        "DATA_GLO": Decimal("5.00"), 
        "DATA_9MOBILE": Decimal("5.00"), 
        "AIRTIME": Decimal("2.00"), 
        "CABLE": Decimal("2.00"), 
        "ELECTRICITY": Decimal("2.00"), 
        "BETTING": Decimal("2.00"), 
        "EDU": Decimal("5.00")
    }
    for service_type, markup_amount in defaults.items():
        if not ServiceMarkup.query.filter_by(service_type=service_type).first():
            db.session.add(ServiceMarkup(service_type=service_type, markup_amount=markup_amount))
    db.session.commit()


def seed_payment_fee_tiers():
    defaults = [
        {"label": "BELOW_1000", "min_amount": Decimal("0.00"), "max_amount": Decimal("999.99"), "fee_percentage": Decimal("2.50")},
        {"label": "1000_TO_20000", "min_amount": Decimal("1000.00"), "max_amount": Decimal("19999.99"), "fee_percentage": Decimal("1.50")},
        {"label": "ABOVE_20000", "min_amount": Decimal("20000.00"), "max_amount": None, "fee_percentage": Decimal("1.00")},
    ]
    for tier_data in defaults:
        if not PaymentFeeTier.query.filter_by(label=tier_data["label"]).first():
            db.session.add(PaymentFeeTier(**tier_data))
    db.session.commit()


def _masked_database_target():
    """Returns a safe-to-log description of the DB engine/host, no credentials."""
    try:
        url = db.engine.url
        host_part = f"{url.host}:{url.port}" if url.host else "(no host - likely SQLite/local file)"
        return f"driver={url.drivername} database={url.database} host={host_part}"
    except Exception as exc:
        return f"(unable to inspect database URL: {exc})"


with app.app_context():
    print(f"[startup] Connecting to database -> {_masked_database_target()}")

if ALLOW_DB_MUTATIONS:
    with app.app_context():
        # Create every currently declared model, including tables added after
        # the original deployment (such as scheduled_tasks and saved_services).
        db.create_all()
        ensure_database_schema()
        seed_service_markups()
        seed_payment_fee_tiers()
        try:
            from services.marketing_settings import seed_default_marketing_settings
            from services.referral_service import generate_unique_referral_code
            seed_default_marketing_settings()
            users_without_code = User.query.filter(
                (User.referral_code == None) | (User.referral_code == "")  # noqa: E711
            ).all()
            if users_without_code:
                for u in users_without_code:
                    u.referral_code = generate_unique_referral_code()
                db.session.commit()
        except Exception as seed_err:
            print(f"[startup] Marketing seeding warning: {seed_err}")
        existing_user_count = User.query.count()
        print(f"[startup] Existing users in database after create_all(): {existing_user_count}")

# --- STATE DEFINITIONS ---
STATES = {
    "IDLE": "IDLE",
    # Data Bundle Flow
    "AWAITING_DATA_NETWORK": "AWAITING_DATA_NETWORK",
    "AWAITING_DATA_CATEGORY": "AWAITING_DATA_CATEGORY",
    "AWAITING_DATA_PLAN": "AWAITING_DATA_PLAN",
    "AWAITING_DATA_NUMBER": "AWAITING_DATA_NUMBER",
    # Airtime Flow
    "AWAITING_AIRTIME_NETWORK": "AWAITING_AIRTIME_NETWORK",
    "AWAITING_AIRTIME_AMOUNT": "AWAITING_AIRTIME_AMOUNT",
    "AWAITING_AIRTIME_NUMBER": "AWAITING_AIRTIME_NUMBER",
    # Cable TV Flow
    "AWAITING_CABLE_PROVIDER": "AWAITING_CABLE_PROVIDER",
    "AWAITING_CABLE_CARD": "AWAITING_CABLE_CARD",
    "AWAITING_CABLE_PLAN": "AWAITING_CABLE_PLAN",
    # Electricity Flow
    "AWAITING_ELECTRICITY_DISCO": "AWAITING_ELECTRICITY_DISCO",
    "AWAITING_ELECTRICITY_METER_TYPE": "AWAITING_ELECTRICITY_METER_TYPE",
    "AWAITING_ELECTRICITY_METER": "AWAITING_ELECTRICITY_METER",
    "AWAITING_ELECTRICITY_AMOUNT": "AWAITING_ELECTRICITY_AMOUNT",
    # Betting Flow
    "AWAITING_BETTING_PLATFORM": "AWAITING_BETTING_PLATFORM",
    "AWAITING_BETTING_ACCOUNT": "AWAITING_BETTING_ACCOUNT",
    "AWAITING_BETTING_AMOUNT": "AWAITING_BETTING_AMOUNT",
    # Education Flow
    "AWAITING_EDUCATION_PACKAGE": "AWAITING_EDUCATION_PACKAGE",
    "AWAITING_EDUCATION_QUANTITY": "AWAITING_EDUCATION_QUANTITY",
    # Wallet funding flow
    "AWAITING_TOPUP_AMOUNT": "AWAITING_TOPUP_AMOUNT",
    "AWAITING_TOPUP_EMAIL": "AWAITING_TOPUP_EMAIL",
}


# --- HELPER UTILITIES ---
def normalize_phone_number(phone_number):
    if phone_number is None:
        return ""
    normalized = str(phone_number).strip().replace(" ", "")
    normalized = normalized.split("@", 1)[0].replace("+", "")
    if normalized.startswith("00"):
        normalized = normalized[2:]
    if normalized.startswith("234"):
        return normalized
    if normalized.startswith("0") and len(normalized) == 11:
        return "234" + normalized[1:]
    return normalized


def merge_user_accounts(primary_user, secondary_user):
    if primary_user is None or secondary_user is None or primary_user.id == secondary_user.id:
        return primary_user or secondary_user

    if primary_user.wallet_balance is None:
        primary_user.wallet_balance = Decimal("0.00")
    if secondary_user.wallet_balance is None:
        secondary_user.wallet_balance = Decimal("0.00")

    primary_user.wallet_balance += secondary_user.wallet_balance
    if not primary_user.email and secondary_user.email:
        primary_user.email = secondary_user.email
    if not primary_user.password_hash and secondary_user.password_hash:
        primary_user.password_hash = secondary_user.password_hash
    if not primary_user.name and secondary_user.name:
        primary_user.name = secondary_user.name

    if not primary_user.phone:
        primary_user.phone = secondary_user.phone
    preferred_phone = normalize_phone_number(primary_user.phone) or normalize_phone_number(secondary_user.phone)
    if preferred_phone:
        primary_user.phone = preferred_phone

    Transaction.query.filter_by(user_id=secondary_user.id).update({"user_id": primary_user.id})
    db.session.delete(secondary_user)
    db.session.flush()

    if not primary_user.whatsapp_id or str(primary_user.whatsapp_id).startswith("web_"):
        primary_user.whatsapp_id = normalize_phone_number(secondary_user.whatsapp_id) or normalize_phone_number(primary_user.phone) or primary_user.whatsapp_id
    else:
        primary_user.whatsapp_id = normalize_phone_number(primary_user.whatsapp_id) or primary_user.whatsapp_id

    db.session.commit()
    return primary_user


INJECTION_PATTERNS = (
    "<script",
    "</script",
    "<iframe",
    "<object",
    "<embed",
    "<svg",
    "<img",
    "javascript:",
    "vbscript:",
    "data:text/html",
    "onerror=",
    "onload=",
    "srcdoc",
    "alert(",
    "document.cookie",
    "eval(",
    "expression(",
)


def contains_injection_pattern(value):
    if value is None:
        return False
    text = str(value)
    if len(text) > 2048:
        return True
    if "\x00" in text:
        return True
    if any(ord(ch) < 32 and ch not in "\r\n\t" for ch in text):
        return True
    lowered = text.lower()
    return any(pattern in lowered for pattern in INJECTION_PATTERNS)


def validate_request_tree(value, path="request"):
    if isinstance(value, dict):
        for key, item in value.items():
            validate_request_tree(item, f"{path}.{key}")
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            validate_request_tree(item, f"{path}[{index}]")
        return
    if isinstance(value, str) and contains_injection_pattern(value):
        raise ValueError(f"Suspicious input detected at {path}")


@app.before_request
def reject_malicious_payloads():
    if request.method == "OPTIONS":
        return None

    try:
        if request.args:
            validate_request_tree(request.args.to_dict(flat=False), "query")
        if request.form:
            validate_request_tree(request.form.to_dict(flat=False), "form")
        if request.is_json:
            payload = request.get_json(silent=True)
            if payload is not None:
                validate_request_tree(payload, "json")
    except ValueError as exc:
        return jsonify({"status": "rejected", "reason": str(exc)}), 400

    return None


@app.before_request
def enforce_https_redirect():
    if app.testing:
        return None
    proto = request.headers.get("X-Forwarded-Proto", "")
    if proto.lower() == "http" and request.url.startswith("http://"):
        redirect_url = request.url.replace("http://", "https://", 1)
        return redirect(redirect_url, code=301)
    return None


@app.after_request
def add_security_headers(response):
    is_form_popup = request.path.startswith("/support/form")
    response.headers['X-Frame-Options'] = 'SAMEORIGIN' if is_form_popup else 'DENY'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    response.headers['Permissions-Policy'] = 'geolocation=(), camera=(), microphone=()'
    response.headers['X-XSS-Protection'] = '1; mode=block'
    frame_ancestor = "'self'" if is_form_popup else "'none'"
    response.headers['Content-Security-Policy'] = (
        "default-src 'self'; "
        "worker-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://www.googletagmanager.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data: https://www.google-analytics.com https://www.googletagmanager.com; "
        "connect-src 'self' https://fonts.googleapis.com https://fonts.gstatic.com https://cdn.jsdelivr.net https://*.google-analytics.com https://*.analytics.google.com https://*.googletagmanager.com; "
        "frame-src 'self' https://lookerstudio.google.com https://datastudio.google.com; "
        "object-src 'none'; "
        "base-uri 'self'; "
        f"frame-ancestors {frame_ancestor}; "
        "form-action 'self' https://wajvtu.com.ng https://checkout.flutterwave.com https://checkout-v2.dev-flutterwave.com https://checkout.paystack.com; "
        "upgrade-insecure-requests"
    )
    if request.path.endswith("service-worker.js"):
        response.headers['Service-Worker-Allowed'] = '/'
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


def generate_whatsapp_link_token(user):
    """Create a signed, time-limited link token for binding a WhatsApp number to a user account."""
    if user is None or getattr(user, "id", None) is None:
        return ""

    user_id = int(user.id)
    expiry = int((datetime.now(timezone.utc) + timedelta(minutes=30)).timestamp())
    nonce = secrets.token_urlsafe(18)
    payload = f"{user_id}:{expiry}:{nonce}"
    signature = hmac.new(
        app.config["SECRET_KEY"].encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload}:{signature}"


def claim_whatsapp_link_token(phone_number, token):
    """Verify a link token and attach the supplied WhatsApp number to the user account."""
    normalized_phone = normalize_phone_number(phone_number)
    if not normalized_phone or not token:
        return False

    try:
        user_id_raw, expiry_raw, nonce, signature = str(token).strip().split(":", 3)
        user_id = int(user_id_raw)
        expiry = int(expiry_raw)
    except (TypeError, ValueError):
        return False

    now = int(datetime.now(timezone.utc).timestamp())
    if expiry < now:
        return False

    payload = f"{user_id}:{expiry}:{nonce}"
    expected_signature = hmac.new(
        app.config["SECRET_KEY"].encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected_signature, signature):
        return False

    user = db.session.get(User, user_id)
    if user is None:
        return False

    conflicting_user = User.query.filter_by(whatsapp_id=normalized_phone).first()
    if conflicting_user and conflicting_user.id != user.id:
        user = merge_user_accounts(user, conflicting_user)

    user.phone = normalize_phone_number(user.phone) or normalized_phone
    user.whatsapp_id = normalized_phone
    db.session.commit()
    return True


def get_or_create_user(phone_number):
    normalized_phone = normalize_phone_number(phone_number)
    if not normalized_phone:
        return None

    user = (
        User.query.filter_by(whatsapp_id=normalized_phone).first()
        or User.query.filter_by(phone=normalized_phone).first()
        or User.query.filter(User.whatsapp_id == str(phone_number).split("@", 1)[0]).first()
    )

    if not user:
        if not ALLOW_DB_MUTATIONS:
            return None
        user = User(phone=normalized_phone, whatsapp_id=normalized_phone, wallet_balance=Decimal("0.00"))
        db.session.add(user)
        db.session.commit()
    else:
        if user.phone != normalized_phone:
            user.phone = normalized_phone
        if user.whatsapp_id != normalized_phone:
            user.whatsapp_id = normalized_phone
        db.session.commit()

    duplicate_matches = User.query.filter(User.id != user.id).filter(
        (User.phone == normalized_phone) | (User.whatsapp_id == normalized_phone) | (User.whatsapp_id == str(phone_number).split("@", 1)[0])
    ).all()
    for duplicate in duplicate_matches:
        user = merge_user_accounts(user, duplicate)

    return user


from services.pricing_service import (
    get_markups_map,
    get_markup,
    get_plan_overrides_map,
    resolve_plan_price,
)



def set_user_session(user, state, data):
    user.current_state = state
    user.state_data = json.loads(json.dumps(data))
    db.session.commit()


def get_user_session_data(user):
    try:
        data = user.state_data or {}
        return json.loads(json.dumps(data)) if isinstance(data, dict) else json.loads(data)
    except Exception:
        return {}


def settle_transaction(user, result, amount, transaction_type, recipient, description, meta_data=None):
    """Persist a successful provider result or refund the reserved wallet amount."""
    amount = Decimal(str(amount))
    provider = result.get("provider") or (result.get("data") or {}).get("provider") or "unknown"
    provider_reference = result.get("provider_reference") or (result.get("data") or {}).get("provider_reference")
    if result.get("status") == "SUCCESS":
        tx = Transaction(
            user_id=user.id,
            reference=result["reference"],
            amount=amount,
            type=transaction_type,
            recipient=recipient,
            provider_name=str(provider).lower()[:30],
            provider_reference=(provider_reference or result.get("reference") or "")[:100],
            status="SUCCESS",
            description=description,
            meta_data={**result.get("data", {}), **(meta_data or {})},
        )
        db.session.add(tx)
        db.session.commit()
        try:
            amount_text = f"₦{amount:,.2f}"
            recipient_text = str(recipient or "N/A").strip()
            transaction_summary = str(description or transaction_type.replace("_", " ").title()).strip()
            from services.user_notification_service import create_user_notification
            create_user_notification(
                user.id,
                "Transaction completed successfully",
                f"{transaction_summary} completed successfully.\\n"
                f"Amount: {amount_text}\\n"
                f"Recipient: {recipient_text}\\n"
                f"Reference: {tx.reference}",
                "TRANSACTION",
                "/transactions",
            )
        except Exception:
            app.logger.exception("Could not create transaction notification for %s", tx.reference)
        try:
            from services.referral_service import process_referral_reward_for_transaction
            process_referral_reward_for_transaction(tx)
        except Exception as ref_err:
            app.logger.error(f"Error checking referral reward for tx {tx.reference}: {ref_err}")
        return True

    user.wallet_balance += amount
    db.session.commit()
    return False


def reconcile_deposit_transaction(transaction):
    """Credit a successful deposit exactly once and mark it as reconciled."""
    if transaction is None or transaction.type != "DEPOSIT" or transaction.status != "SUCCESS":
        return False

    user = transaction.user
    if user is None:
        return False

    meta = transaction.meta_data or {}
    if meta.get("credited") is True:
        return False

    amount = Decimal(str(transaction.amount or "0.00")).quantize(Decimal("0.01"))
    user.wallet_balance += amount
    meta["credited"] = True
    meta["credited_at"] = datetime.now(timezone.utc).isoformat()
    transaction.meta_data = meta
    db.session.commit()
    return True


def record_admin_audit(username, action, success, reason=None):
    username = (username or "unknown").strip()[:100]
    reason = (reason or ("Successful admin action" if success else "Admin action failed")).strip()[:255]
    ip_address = request.headers.get("X-Forwarded-For", request.remote_addr or "unknown")
    ip_address = ip_address.split(",", 1)[0].strip() or "unknown"
    user_agent = (request.user_agent.string or "unknown")[:255]
    entry = AdminAuditLog(
        username=username,
        action=action,
        success=bool(success),
        reason=reason,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    db.session.add(entry)
    db.session.commit()


def require_admin_auth():
    website_user_id = session.get("user_id")
    if not website_user_id:
        return redirect(url_for("auth.login", next=request.path))

    website_user = db.session.get(User, website_user_id)
    if website_user and ADMIN_EMAIL and (website_user.email or "").strip().lower() == ADMIN_EMAIL:
        record_admin_audit(website_user.email, "login", True, "Successful website admin login")
        return None
    record_admin_audit(
        website_user.email if website_user else "unknown",
        "login",
        False,
        "Website user is not an administrator",
    )
    return jsonify({"status": "error", "reason": "Administrator access required"}), 403


def get_csrf_token():
    token = session.get("admin_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["admin_csrf_token"] = token
    return token


def normalize_datetime(value):
    """Return a timezone-aware UTC datetime for comparisons and display."""
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    try:
        return value.astimezone(timezone.utc)
    except Exception:
        return value


def format_admin_datetime(value):
    """Return a compact, human-readable timestamp suitable for admin tables."""
    value = normalize_datetime(value)
    if value is None:
        return "—"
    return value.strftime("%Y-%m-%d %H:%M:%S UTC")


def validate_csrf_token():
    submitted_token = request.form.get("csrf_token", "")
    expected_token = session.get("admin_csrf_token", "")
    if not expected_token or not submitted_token or not hmac.compare_digest(submitted_token, expected_token):
        record_admin_audit(ADMIN_USERNAME or "unknown", "csrf_failure", False, "Invalid admin CSRF token")
        abort(403)


def verify_flutterwave_transaction(reference):
    """Fetch the authoritative Flutterwave transaction by our unique tx_ref."""
    secret = os.getenv("FLW_SECRET_KEY", "").strip()
    if not secret:
        app.logger.error("Flutterwave verification unavailable: FLW_SECRET_KEY is not configured.")
        return None
    try:
        response = requests.get(
            "https://api.flutterwave.com/v3/transactions/verify_by_reference",
            params={"tx_ref": reference},
            headers={"Authorization": f"Bearer {secret}", "Accept": "application/json"},
            timeout=20,
        )
        payload = response.json()
        data = payload.get("data") or {}
        if response.status_code == 200 and payload.get("status") == "success":
            return data
        app.logger.warning("Flutterwave verification failed for tx_ref=%s: %s", reference, payload.get("message"))
    except (requests.RequestException, ValueError) as exc:
        app.logger.error("Flutterwave verification error for tx_ref=%s: %s", reference, exc)
    return None


def _handle_flutterwave_payment(data):
    """Credit a pending wallet deposit only after authoritative provider verification."""
    reference = str(data.get("tx_ref") or "").strip()
    if not reference:
        return jsonify({"status": "error", "reason": "Missing transaction reference"}), 400

    tx = Transaction.query.filter_by(reference=reference).with_for_update().first()
    if tx is None:
        app.logger.warning("Flutterwave payment has no matching pending WAJ transaction: %s", reference)
        return jsonify({"status": "error", "reason": "Unknown payment reference"}), 404

    metadata = dict(tx.meta_data or {})
    payment_meta = dict(metadata.get("flutterwave") or {})
    if metadata.get("payment_provider") != "flutterwave" or not payment_meta:
        return jsonify({"status": "error", "reason": "Payment reference is not a Flutterwave wallet deposit"}), 400

    if tx.status == "SUCCESS" and metadata.get("credited") is True:
        return jsonify({"status": "ok", "duplicate": True, "credited_amount": str(tx.amount)}), 200

    # A verified provider event must never revive a locally failed or unrelated
    # transaction. Only a pending deposit created by this checkout flow is creditable.
    if tx.type != "DEPOSIT" or tx.status != "PENDING":
        app.logger.warning(
            "Flutterwave payment rejected for non-pending deposit %s (type=%s status=%s)",
            reference, tx.type, tx.status,
        )
        return jsonify({"status": "error", "reason": "Payment reference is not an eligible pending deposit"}), 409

    if str(data.get("status") or "").lower() != "successful":
        return jsonify({"status": "pending", "reason": "Flutterwave has not confirmed a successful payment"}), 202

    if str(data.get("tx_ref") or "") != reference or str(data.get("currency") or "").upper() != "NGN":
        return jsonify({"status": "error", "reason": "Payment reference or currency does not match"}), 400

    try:
        paid_amount = Decimal(str(data.get("amount", "0"))).quantize(Decimal("0.01"))
        expected_gross = Decimal(str(payment_meta.get("gross_amount", "0"))).quantize(Decimal("0.01"))
        net_credit = Decimal(str(payment_meta.get("net_credit_amount", "0"))).quantize(Decimal("0.01"))
    except Exception:
        return jsonify({"status": "error", "reason": "Invalid verified payment amount"}), 400

    if paid_amount != expected_gross or expected_gross <= 0 or net_credit <= 0 or net_credit > expected_gross:
        app.logger.warning("Flutterwave amount mismatch for %s: paid=%s expected=%s", reference, paid_amount, expected_gross)
        return jsonify({"status": "error", "reason": "Verified payment amount does not match the pending deposit"}), 400

    user = db.session.get(User, tx.user_id)
    if user is None:
        return jsonify({"status": "error", "reason": "Wallet owner could not be found"}), 404

    user.wallet_balance += net_credit
    metadata.update({
        "payment_provider": "flutterwave",
        "flutterwave": {**payment_meta, "verified_transaction": data},
        "gross_amount": str(paid_amount),
        "net_amount": str(net_credit),
        "credited": True,
        "credited_at": datetime.now(timezone.utc).isoformat(),
    })
    tx.amount = net_credit
    tx.status = "SUCCESS"
    tx.description = f"Flutterwave wallet deposit; gross paid NGN {paid_amount:,.2f}"
    tx.meta_data = metadata
    # Commit the financial state before attempting any best-effort notification.
    # The notification helper commits/rolls back the shared SQLAlchemy session;
    # it must never be able to roll back a wallet credit after we report success.
    db.session.commit()
    try:
        from services.user_notification_service import create_user_notification
        create_user_notification(
            user.id,
            "Wallet Credited Successfully 💰",
            f"₦{net_credit:,.2f} has been added to your wallet via Flutterwave.",
            "WALLET_CREDIT",
            "/transactions"
        )
    except Exception:
        app.logger.exception("Could not create wallet-credit notification for %s", reference)
    return jsonify({"status": "ok", "credited_amount": str(net_credit)}), 200


@app.route("/payments/initialize", methods=["POST"])
def initialize_payment():
    payload = request.get_json(silent=True) or {}
    phone = str(payload.get("phone", "")).strip()
    email = str(payload.get("email", "")).strip()
    try:
        amount = Decimal(str(payload.get("amount", "0")))
    except Exception:
        amount = Decimal("0")
    if not phone or not email or not amount.is_finite() or amount <= 0:
        return jsonify({"status": "FAILED", "reason": "phone, email, and a positive amount are required"}), 400

    user = get_or_create_user(phone)
    if user is None:
        return jsonify({"status": "FAILED", "reason": "A valid WAJ VTU wallet could not be found for this phone number."}), 400
    result = generate_payment_link(email, amount, user.phone, pass_fee_to_user=True)
    if result.get("status") != "SUCCESS":
        return jsonify(result), 502
    return jsonify(result), 200


@app.route("/payments/flutterwave/callback", methods=["GET"])
def flutterwave_callback():
    reference = str(request.args.get("tx_ref") or "").strip()
    if not reference:
        return render_template_string("<h2>Payment status unavailable</h2><p>The payment callback did not include a valid reference.</p>")

    verified_data = verify_flutterwave_transaction(reference)
    if verified_data:
        _handle_flutterwave_payment(verified_data)

    transaction = Transaction.query.filter_by(reference=reference).first()
    if transaction and transaction.status == "SUCCESS":
        payment_meta = (transaction.meta_data or {}).get("flutterwave") or {}
        if payment_meta.get("payment_source") == "website":
            return redirect(url_for("web.dashboard"), code=302)
        user_phone = normalize_phone_number(transaction.recipient or (transaction.user.phone if transaction.user else ""))
        tx_meta = dict(transaction.meta_data or {})
        if user_phone and not tx_meta.get("whatsapp_return_notified"):
            send_whatsapp_message(user_phone, f"✅ Wallet funding successful. NGN {transaction.amount:,.2f} has been added to your WAJ VTU wallet.")
            tx_meta["whatsapp_return_notified"] = True
            transaction.meta_data = tx_meta
            db.session.commit()
        bot_phone = normalize_phone_number(WHATSAPP_BOT_PHONE)
        return redirect(
            f"https://wa.me/{bot_phone}?text={quote('Wallet funded successfully. You can continue your purchase here.')}",
            code=302,
        )
    return render_template_string("<h2>Payment is being processed</h2><p>Your transaction is awaiting Flutterwave confirmation. You can safely return to WAJ VTU.</p><a href=\"/\">Return home</a>")


@app.route("/payments/flutterwave/webhook", methods=["POST"])
def flutterwave_webhook():
    expected_hash = os.getenv("FLW_WEBHOOK_SECRET_HASH", "").strip()
    received_hash = request.headers.get("verif-hash", "").strip()
    if not expected_hash or not received_hash or not hmac.compare_digest(expected_hash, received_hash):
        return jsonify({"status": "error", "reason": "Invalid webhook signature"}), 401

    event = request.get_json(silent=True) or {}
    data = event.get("data") or {}
    reference = str(data.get("tx_ref") or "").strip()
    if not reference:
        return jsonify({"status": "ignored", "reason": "No transaction reference"}), 200

    verified_data = verify_flutterwave_transaction(reference)
    if not verified_data:
        # Temporary provider/network failures should be retried by Flutterwave.
        return jsonify({"status": "pending", "reason": "Could not verify payment with Flutterwave"}), 503

    result = _handle_flutterwave_payment(verified_data)
    response, status_code = result
    if 400 <= status_code < 500:
        # The webhook was authenticated and the transaction was independently
        # verified. These are terminal business rejections (unknown reference,
        # amount/currency mismatch, or ineligible local transaction), not
        # transient delivery failures. Acknowledge them to prevent endless
        # provider retries while preserving the rejection reason in the body.
        rejection = response.get_json(silent=True) or {}
        app.logger.warning(
            "Acknowledging rejected Flutterwave webhook for %s: %s",
            reference, rejection.get("reason", "terminal payment rejection"),
        )
        return jsonify({
            "status": "rejected",
            "reference": reference,
            "reason": rejection.get("reason", "Payment event was rejected"),
        }), 200
    return result


def verify_paystack_signature(raw_body, signature):
    """Validate Paystack's SHA-512 webhook signature using the configured secret."""
    if not PAYSTACK_SECRET_KEY or not signature:
        return False
    expected = hmac.new(PAYSTACK_SECRET_KEY.encode("utf-8"), raw_body, hashlib.sha512).hexdigest()
    return hmac.compare_digest(expected, signature)


def verify_paystack_transaction(reference):
    """Fetch the authoritative Paystack transaction for a callback or webhook."""
    if not PAYSTACK_SECRET_KEY:
        app.logger.error("Paystack verification unavailable: PAYSTACK_SECRET_KEY is not configured.")
        return None
    try:
        response = requests.get(
            f"https://api.paystack.co/transaction/verify/{quote(reference, safe='')}",
            headers={"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}", "Accept": "application/json"},
            timeout=20,
        )
        payload = response.json()
        data = payload.get("data") or {}
        if response.status_code == 200 and payload.get("status") is True and data.get("status") == "success":
            return data
        app.logger.warning("Paystack verification failed for reference=%s: %s", reference, payload.get("message"))
    except (requests.RequestException, ValueError) as exc:
        app.logger.error("Paystack verification error for reference=%s: %s", reference, type(exc).__name__)
    return None


def _handle_paystack_payment(data):
    """Credit only an existing pending Paystack deposit after authoritative verification."""
    reference = str(data.get("reference") or "").strip()
    if not reference:
        return jsonify({"status": "error", "reason": "Missing transaction reference"}), 400

    tx = Transaction.query.filter_by(reference=reference).with_for_update().first()
    if tx is None:
        return jsonify({"status": "error", "reason": "Unknown payment reference"}), 404
    metadata = dict(tx.meta_data or {})
    payment_meta = dict(metadata.get("paystack") or {})
    if metadata.get("payment_provider") != "paystack" or not payment_meta or tx.provider_name != "paystack":
        return jsonify({"status": "error", "reason": "Payment reference is not a Paystack wallet deposit"}), 400
    if tx.status == "SUCCESS" and metadata.get("credited") is True:
        return jsonify({"status": "ok", "duplicate": True, "credited_amount": str(tx.amount)}), 200
    if tx.type != "DEPOSIT" or tx.status != "PENDING":
        return jsonify({"status": "error", "reason": "Payment reference is not an eligible pending deposit"}), 409
    if str(data.get("status") or "").lower() != "success":
        return jsonify({"status": "pending", "reason": "Paystack has not confirmed a successful payment"}), 202
    if str(data.get("reference") or "") != reference or str(data.get("currency") or "").upper() != "NGN":
        return jsonify({"status": "error", "reason": "Payment reference or currency does not match"}), 400

    try:
        paid_gross = (Decimal(str(data.get("amount", "0"))) / Decimal("100")).quantize(Decimal("0.01"))
        expected_gross = Decimal(str(payment_meta.get("gross_amount", "0"))).quantize(Decimal("0.01"))
        net_credit = Decimal(str(payment_meta.get("net_credit_amount", "0"))).quantize(Decimal("0.01"))

        # Paystack may add its transaction fee on top of the amount WAJ requested.
        # In that case, amount is the customer-paid total while requested_amount
        # remains the original checkout amount. Only accept this when Paystack's
        # own fee breakdown exactly reconciles the difference.
        requested_minor = data.get("requested_amount")
        fees_minor = data.get("fees")
        if requested_minor is not None:
            requested_gross = (Decimal(str(requested_minor)) / Decimal("100")).quantize(Decimal("0.01"))
            paystack_fee = (
                (Decimal(str(fees_minor)) / Decimal("100")).quantize(Decimal("0.01"))
                if fees_minor is not None else Decimal("0.00")
            )
            amount_matches = (
                requested_gross == expected_gross
                and paid_gross == requested_gross + paystack_fee
            )
        else:
            # If requested_amount is omitted, retain strict equality. Never
            # infer a Paystack fee from an unexplained surplus.
            amount_matches = paid_gross == expected_gross
    except Exception:
        return jsonify({"status": "error", "reason": "Invalid verified payment amount"}), 400
    if not amount_matches or expected_gross <= 0 or net_credit <= 0 or net_credit > expected_gross:
        app.logger.warning(
            "Paystack amount mismatch for %s: paid=%s expected=%s requested=%s fees=%s",
            reference, paid_gross, expected_gross, data.get("requested_amount"), data.get("fees"),
        )
        return jsonify({"status": "error", "reason": "Verified payment amount does not match the pending deposit"}), 400

    user = db.session.get(User, tx.user_id)
    if user is None:
        return jsonify({"status": "error", "reason": "Wallet owner could not be found"}), 404
    user.wallet_balance += net_credit
    metadata.update({
        "payment_provider": "paystack",
        "paystack": {**payment_meta, "verified_transaction": data},
        "gross_amount": str(paid_gross),
        "net_amount": str(net_credit),
        "credited": True,
        "credited_at": datetime.now(timezone.utc).isoformat(),
    })
    tx.amount = net_credit
    tx.status = "SUCCESS"
    tx.description = f"Paystack wallet deposit; gross paid NGN {paid_gross:,.2f}"
    tx.meta_data = metadata
    db.session.commit()
    try:
        from services.user_notification_service import create_user_notification
        create_user_notification(
            user.id,
            "Wallet Credited Successfully 💰",
            f"₦{net_credit:,.2f} has been added to your wallet via Paystack.",
            "WALLET_CREDIT",
            "/transactions",
        )
    except Exception:
        app.logger.exception("Could not create Paystack wallet-credit notification for %s", reference)
    return jsonify({"status": "ok", "credited_amount": str(net_credit)}), 200


@app.route("/payments/paystack/callback", methods=["GET"])
def paystack_callback():
    reference = str(request.args.get("reference") or request.args.get("trxref") or "").strip()
    if not reference:
        return render_template_string("<h2>Payment status unavailable</h2><p>The Paystack callback did not include a valid reference.</p>")
    verified_data = verify_paystack_transaction(reference)
    if verified_data:
        _handle_paystack_payment(verified_data)
    transaction = Transaction.query.filter_by(reference=reference).first()
    if transaction and transaction.status == "SUCCESS":
        payment_meta = (transaction.meta_data or {}).get("paystack") or {}
        if payment_meta.get("payment_source") == "website":
            return redirect(url_for("web.dashboard"), code=302)
        user_phone = normalize_phone_number(transaction.recipient or (transaction.user.phone if transaction.user else ""))
        tx_meta = dict(transaction.meta_data or {})
        if user_phone and not tx_meta.get("whatsapp_return_notified"):
            send_whatsapp_message(user_phone, f"✅ Wallet funding successful. NGN {transaction.amount:,.2f} has been added to your WAJ VTU wallet.")
            tx_meta["whatsapp_return_notified"] = True
            transaction.meta_data = tx_meta
            db.session.commit()
        bot_phone = normalize_phone_number(WHATSAPP_BOT_PHONE)
        return redirect(f"https://wa.me/{bot_phone}?text={quote('Wallet funded successfully. You can continue your purchase here.')}", code=302)
    return render_template_string("<h2>Payment is being processed</h2><p>Your transaction is awaiting Paystack confirmation. You can safely return to WAJ VTU.</p><a href=\"/\">Return home</a>")


@app.route("/payments/paystack/webhook", methods=["POST"])
def paystack_webhook():
    raw_body = request.get_data()
    signature = request.headers.get("x-paystack-signature", "")
    if not verify_paystack_signature(raw_body, signature):
        return jsonify({"status": "error", "reason": "Invalid signature"}), 401
    event = request.get_json(silent=True) or {}
    if event.get("event") != "charge.success":
        return jsonify({"status": "ignored"}), 200
    event_data = event.get("data") or {}
    reference = str(event_data.get("reference") or "").strip()
    if not reference:
        return jsonify({"status": "ignored", "reason": "No transaction reference"}), 200
    verified_data = verify_paystack_transaction(reference)
    if not verified_data:
        return jsonify({"status": "pending", "reason": "Could not verify payment with Paystack"}), 503
    return _handle_paystack_payment(verified_data)


def _format_meta_recipient(recipient):
    """Normalize Nigerian local numbers and bridge JIDs to an E.164 recipient."""
    value = str(recipient or "").split("@", 1)[0].strip()
    digits = "".join(character for character in value if character in "0123456789")
    if len(digits) == 11 and digits.startswith("0"):
        digits = "234" + digits[1:]
    elif len(digits) == 10 and digits[0] in "789":
        digits = "234" + digits
    if not 8 <= len(digits) <= 15 or digits.startswith("0"):
        return ""
    return f"+{digits}"


def send_whatsapp_message(recipient, text):
    """
    Sends outgoing WhatsApp messages through the official Meta Cloud API when configured,
    otherwise falls back to the local bridge service.
    """
    try:
        meta_api_token = os.getenv("META_API_TOKEN", META_API_TOKEN).strip()
        meta_phone_number_id = os.getenv("META_PHONE_NUMBER_ID", META_PHONE_NUMBER_ID).strip()
        meta_api_version = os.getenv("META_API_VERSION", META_API_VERSION).strip()

        if meta_api_token and meta_phone_number_id:
            meta_url = f"https://graph.facebook.com/{meta_api_version}/{meta_phone_number_id}/messages"
            meta_recipient = _format_meta_recipient(recipient)
            if not meta_recipient:
                print("Meta API message not sent: recipient is not a valid phone number")
                return False
            payload = {
                "messaging_product": "whatsapp",
                "to": meta_recipient,
                "type": "text",
                "text": {"body": text}
            }
            headers = {
                "Authorization": f"Bearer {meta_api_token}",
                "Content-Type": "application/json",
            }
            response = requests.post(meta_url, json=payload, headers=headers, timeout=20)
            if not response.ok:
                err_detail = f"Meta API HTTP Error ({response.status_code}): {response.text}"
                print(err_detail)
                app.logger.error(err_detail)
            return response.ok

        payload = {
            "chatId": recipient,
            "text": text
        }
        headers = {}
        if BRIDGE_API_TOKEN:
            headers["Authorization"] = f"Bearer {BRIDGE_API_TOKEN}"

        response = requests.post(BRIDGE_URL, json=payload, headers=headers, timeout=10)

        if not response.ok:
            print(f"Bridge HTTP Error ({response.status_code}): {response.text}")

        return response.ok
    except Exception as e:
        print(f"Failed to deliver WhatsApp message: {e}")
        return False


def send_whatsapp_interactive_url(recipient, body_text, button_title, url, header_text="WAJ VTU Support"):
    """
    Sends a WhatsApp message with an interactive CTA URL button (which triggers
    the native in-app browser popup inside WhatsApp), falling back to a formatted link.
    """
    try:
        meta_api_token = os.getenv("META_API_TOKEN", META_API_TOKEN).strip()
        meta_phone_number_id = os.getenv("META_PHONE_NUMBER_ID", META_PHONE_NUMBER_ID).strip()
        meta_api_version = os.getenv("META_API_VERSION", META_API_VERSION).strip()

        if meta_api_token and meta_phone_number_id:
            meta_url = f"https://graph.facebook.com/{meta_api_version}/{meta_phone_number_id}/messages"
            meta_recipient = _format_meta_recipient(recipient)
            if not meta_recipient:
                print("Meta CTA message not sent: recipient is not a valid phone number")
                return False
            payload = {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": meta_recipient,
                "type": "interactive",
                "interactive": {
                    "type": "cta_url",
                    "header": {"type": "text", "text": header_text},
                    "body": {"text": body_text},
                    "action": {
                        "name": "cta_url",
                        "parameters": {
                            "display_text": button_title[:20],
                            "url": url
                        }
                    }
                }
            }
            headers = {
                "Authorization": f"Bearer {meta_api_token}",
                "Content-Type": "application/json",
            }
            response = requests.post(meta_url, json=payload, headers=headers, timeout=20)
            if response.ok:
                return True
            print(f"Meta CTA API HTTP Error ({response.status_code}): {response.text}")

        fallback_text = (
            f"*{header_text}*\n\n"
            f"{body_text}\n\n"
            f"👉 {url}\n\n"
            f"_(Tap the link to open the Support Form popup inside WhatsApp)_"
        )
        return send_whatsapp_message(recipient, fallback_text)
    except Exception as e:
        print(f"Failed to send interactive WhatsApp message: {e}")
        fallback_text = f"*{header_text}*\n\n{body_text}\n\n👉 {url}"
        return send_whatsapp_message(recipient, fallback_text)


def generate_receipt_png(transaction):
    """Render a successful transaction as a PNG image."""
    image = Image.new("RGB", (900, 650), "#f7f4ec")
    draw = ImageDraw.Draw(image)
    title_font = ImageFont.load_default(size=42)
    heading_font = ImageFont.load_default(size=28)
    body_font = ImageFont.load_default(size=24)
    small_font = ImageFont.load_default(size=20)
    draw.rectangle((40, 40, 860, 610), fill="#ffffff", outline="#d8c9a5", width=3)
    draw.text((80, 80), "WAJ VTU", fill="#1c2148", font=title_font)
    draw.text((80, 145), "PAYMENT RECEIPT", fill="#b7791f", font=heading_font)
    draw.line((80, 195, 820, 195), fill="#d8c9a5", width=2)

    rows = [
        ("Service", transaction.type),
        ("Amount", f"NGN {Decimal(str(transaction.amount)):,.2f}"),
        ("Recipient", transaction.recipient or "-"),
        ("Reference", transaction.reference),
        ("Status", transaction.status),
        ("Date", transaction.created_at.strftime("%Y-%m-%d %H:%M UTC")),
    ]
    y_position = 235
    for label, value in rows:
        draw.text((80, y_position), label, fill="#687080", font=body_font)
        draw.text((350, y_position), str(value)[:34], fill="#1c2148", font=body_font)
        y_position += 52
    draw.text((80, 565), "Thank you for using WAJ VTU", fill="#687080", font=small_font)

    image_buffer = BytesIO()
    image.save(image_buffer, format="PNG")
    image_buffer.seek(0)
    return image_buffer


def send_whatsapp_receipt(recipient, reference):
    """Generate and send a PNG receipt for a completed transaction."""
    meta_api_token = os.getenv("META_API_TOKEN", META_API_TOKEN).strip()
    meta_phone_number_id = os.getenv("META_PHONE_NUMBER_ID", META_PHONE_NUMBER_ID).strip()
    if not meta_api_token or not meta_phone_number_id:
        return False

    transaction = Transaction.query.filter_by(reference=reference, status="SUCCESS").first()
    if transaction is None:
        return False
    meta_recipient = _format_meta_recipient(recipient)
    if not meta_recipient:
        print("WhatsApp receipt not sent: recipient is not a valid phone number")
        return False
    image_buffer = generate_receipt_png(transaction)
    api_version = os.getenv("META_API_VERSION", META_API_VERSION).strip()
    base_url = f"https://graph.facebook.com/{api_version}/{meta_phone_number_id}"
    headers = {"Authorization": f"Bearer {meta_api_token}"}
    try:
        upload = requests.post(
            f"{base_url}/media",
            files={"file": ("waj-vtu-receipt.png", image_buffer, "image/png")},
            data={"messaging_product": "whatsapp", "type": "image/png"},
            headers=headers,
            timeout=20,
        )
        upload_data = upload.json()
        media_id = upload_data.get("id")
        if not upload.ok or not media_id:
            print(f"WhatsApp receipt upload failed: {upload.text}")
            return False

        response = requests.post(
            f"{base_url}/messages",
            json={
                "messaging_product": "whatsapp",
                "to": meta_recipient,
                "type": "image",
                "image": {"id": media_id, "caption": f"Receipt: {transaction.reference}"},
            },
            headers={**headers, "Content-Type": "application/json"},
            timeout=20,
        )
        if not response.ok:
            print(f"WhatsApp receipt send failed: {response.text}")
        return response.ok
    except (requests.RequestException, ValueError) as exc:
        print(f"WhatsApp receipt error: {exc}")
        return False


def categorize_data_plans(plans):
    categorized = {
        "DAILY": [],
        "TWO_DAYS": [],
        "WEEKLY": [],
        "MONTHLY": [],
        "AWOOF": [],
        "OTHERS": []
    }

    for plan in plans:
        name = plan.get("name", "").upper()

        if any(k in name for k in ["AWOOF", "PROMO", "NIGHT", "SOCIAL", "INSTAGRAM", "TIKTOK", "YOUTUBE"]):
            categorized["AWOOF"].append(plan)
        elif any(k in name for k in ["2 DAYS", "2DAY", "48HRS", "48 HRS", "2 DAYS VALIDITY"]):
            categorized["TWO_DAYS"].append(plan)
        elif any(k in name for k in ["1 DAY", "1DAY", "DAILY", "24HRS", "24 HRS", "1DAY VALIDITY", "DAY"]):
            categorized["DAILY"].append(plan)
        elif any(k in name for k in ["7 DAYS", "7DAYS", "WEEKLY", "14 DAYS", "14DAYS"]):
            categorized["WEEKLY"].append(plan)
        elif any(k in name for k in ["30 DAYS", "30DAYS", "MONTHLY", "SME", "CORPORATE", "CG"]):
            categorized["MONTHLY"].append(plan)
        else:
            categorized["OTHERS"].append(plan)

    return categorized


@app.route("/health", methods=["GET"])
def health_check():
    """Health check endpoint for Render monitoring."""
    return jsonify({
        "status": "online",
        "service": "WhatsApp VTU Platform",
        "build": "clubkonnect",
    }), 200


@app.route("/webhook", methods=["GET"])
def meta_webhook_verification():
    """Handle Facebook/Meta webhook verification requests."""
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")

    if mode == "subscribe" and token == META_VERIFY_TOKEN and challenge:
        return challenge, 200

    return jsonify({"status": "error", "reason": "Forbidden"}), 403


# --- MAIN WEBHOOK ENDPOINT ---
@app.route("/webhook", methods=["POST"])
def whatsapp_webhook():
    auth_header = request.headers.get("Authorization")
    if auth_header and BRIDGE_API_TOKEN and auth_header != f"Bearer {BRIDGE_API_TOKEN}":
        return jsonify({"status": "error", "reason": "Unauthorized"}), 401

    req_data = request.get_json() or {}

    if not isinstance(req_data, dict):
        return jsonify({"status": "ignored"}), 200

    has_message = False
    sender = None
    message_type = None
    has_status_event = False

    for entry in req_data.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            if "statuses" in value:
                has_status_event = True
                continue
            messages = value.get("messages") or []
            if not messages:
                continue
            has_message = True
            first_message = messages[0]
            sender = first_message.get("from") or first_message.get("sender")
            message_type = first_message.get("type")
            if sender:
                break
        if sender:
            break

    if not has_message:
        return jsonify({"status": "ignored"}), 200

    if message_type != "text":
        threading.Thread(
            target=send_whatsapp_message,
            args=(sender, "I can only process text messages. Please type your request."),
        ).start()
        return jsonify({"status": "ignored", "reason": "text_only"}), 200

    if not ALLOW_DB_MUTATIONS and get_or_create_user(sender) is None:
        return jsonify({"status": "ignored"}), 200

    # Spawn background thread for processing to avoid Meta timeout
    thread = threading.Thread(target=process_webhook_payload, args=(req_data,))
    thread.start()

    return jsonify({"status": "success"}), 200

def process_webhook_payload(req_data):
    with app.app_context():
        message_id = req_data.get("message_id") or req_data.get("id")
        if "entry" in req_data:
            for entry in req_data.get("entry", []):
                for change in entry.get("changes", []):
                    value = change.get("value", {})
                    messages = value.get("messages") or []
                    if not messages:
                        continue

                    first_message = messages[0]
                    m_type = first_message.get("type")
                    if m_type != "text":
                        return
                    message_id = first_message.get("id") or message_id
                    sender = first_message.get("from") or first_message.get("sender")
                    text = first_message.get("text", {}).get("body", "")
                    if sender:
                        req_data = {
                            **req_data,
                            "sender": sender,
                            "message": text,
                            "body": text,
                            "from": sender,
                            "text": text,
                        }
                        break
                if "sender" in req_data:
                    break

        chat_id = req_data.get("sender") or req_data.get("from") or req_data.get("phone")
        text = str(req_data.get("message") or req_data.get("text") or req_data.get("body") or "").strip()

        if not chat_id:
            # Check if this is just a status update (read/delivered/sent) before logging
            is_status = False
            for entry in req_data.get('entry', []):
                for change in entry.get('changes', []):
                    if 'statuses' in change.get('value', {}):
                        is_status = True
            
            if not is_status:
                print(f"[webhook] No sender extracted from payload: {req_data}", flush=True)
            return

        if message_id:
            existing_message = InboundMessage.query.filter_by(
                provider="whatsapp", message_id=str(message_id)
            ).first()
            if existing_message:
                return
            try:
                db.session.add(InboundMessage(
                    provider="whatsapp",
                    message_id=str(message_id),
                    sender=str(chat_id),
                ))
                db.session.commit()
            except Exception:
                db.session.rollback()
                if InboundMessage.query.filter_by(provider="whatsapp", message_id=str(message_id)).first():
                    return
                raise

        provider_phone = str(chat_id).split("@", 1)[0]

        user = get_or_create_user(chat_id)
        if user is None:
            return

        # Let the AI Chat Agent handle everything in a background thread!
        # This is CRITICAL so the webhook instantly returns 200 OK to WhatsApp
        import threading
        
        def run_agent_in_background(user_id, message_text, chat_id_str, provider_phone_str):
            with app.app_context():
                user_obj = db.session.get(User, user_id)
                if user_obj:
                    import chat_agent
                    chat_agent.handle_chat_message(app, db, user_obj, message_text, chat_id_str, provider_phone_str)
                    
        threading.Thread(target=run_agent_in_background, args=(user.id, text, chat_id, provider_phone)).start()

ADMIN_BASE_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta name="vapid-public-key" content="{{ vapid_public_key }}">
    <script defer src="/static/install.js"></script>
    <title>WAJ VTU Admin Control Center</title>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
    <style>
        :root {
            --admin-ink: #09090b;
            --admin-dark-bg: #111113;
            --admin-sidebar-border: #222226;
            --admin-amber: #ffc400;
            --admin-amber-hover: #e5b000;
            --admin-bg: #f8fafc;
            --admin-card: #ffffff;
            --admin-muted: #64748b;
            --admin-border: #e2e8f0;
            --admin-border-subtle: #f1f5f9;
            --admin-success: #16a34a;
            --admin-success-bg: #dcfce7;
            --admin-alert: #dc2626;
            --admin-alert-bg: #fee2e2;
            --admin-pending: #d97706;
            --admin-pending-bg: #fef3c7;
            --radius-sm: 8px;
            --radius-md: 12px;
            --radius-lg: 16px;
        }

        * { box-sizing: border-box; margin: 0; padding: 0; font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif; }
        html, body { width: 100%; min-width: 0; height: 100%; }
        body { background-color: var(--admin-bg); color: var(--admin-ink); -webkit-font-smoothing: antialiased; }

        a { color: inherit; text-decoration: none; }

        /* Admin App Shell */
        .admin-shell {
            display: flex;
            min-height: 100vh;
            width: 100%;
        }

        /* Fixed Sidebar */
        .admin-sidebar {
            width: 260px;
            background-color: var(--admin-ink);
            border-right: 1px solid var(--admin-sidebar-border);
            position: fixed;
            top: 0;
            bottom: 0;
            left: 0;
            z-index: 100;
            display: flex;
            flex-direction: column;
            overflow-y: auto;
            scrollbar-width: thin;
            scrollbar-color: #27272a transparent;
        }

        .sidebar-brand-box {
            padding: 22px 20px 18px;
            border-bottom: 1px solid var(--admin-sidebar-border);
            display: flex;
            align-items: center;
            justify-content: space-between;
        }

        .sidebar-brand {
            font-family: 'Space Grotesk', sans-serif;
            font-size: 18px;
            font-weight: 700;
            color: #ffffff;
            display: flex;
            align-items: center;
            gap: 10px;
        }

        .sidebar-brand-icon {
            width: 30px;
            height: 30px;
            border-radius: 8px;
            background: var(--admin-amber);
            color: var(--admin-ink);
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 15px;
            font-weight: 800;
        }

        .sidebar-brand span { color: var(--admin-amber); }

        .sidebar-brand-tag {
            font-size: 10px;
            font-weight: 700;
            padding: 2px 7px;
            border-radius: 999px;
            background: rgba(255, 196, 0, 0.15);
            color: var(--admin-amber);
            border: 1px solid rgba(255, 196, 0, 0.3);
            text-transform: uppercase;
        }

        .sidebar-menu {
            padding: 16px 12px;
            flex: 1;
            display: flex;
            flex-direction: column;
            gap: 18px;
        }

        .sidebar-group {
            display: flex;
            flex-direction: column;
            gap: 2px;
        }

        .sidebar-group-title {
            font-size: 10.5px;
            font-weight: 700;
            letter-spacing: 0.08em;
            color: #71717a;
            padding: 4px 12px 6px;
            text-transform: uppercase;
        }

        .sidebar-link {
            display: flex;
            align-items: center;
            gap: 10px;
            padding: 8px 12px;
            border-radius: var(--radius-sm);
            font-size: 13px;
            font-weight: 500;
            color: #a1a1aa;
            transition: all 0.15s ease;
        }

        .sidebar-link:hover {
            color: #ffffff;
            background: rgba(255, 255, 255, 0.06);
        }

        .sidebar-link.active {
            color: #09090b;
            background: var(--admin-amber);
            font-weight: 700;
        }

        .sidebar-link.active .sidebar-icon {
            color: #09090b;
        }

        .sidebar-icon {
            font-size: 15px;
            width: 20px;
            text-align: center;
            flex-shrink: 0;
        }

        .sidebar-footer {
            padding: 14px 16px;
            border-top: 1px solid var(--admin-sidebar-border);
            background: #050506;
            display: flex;
            align-items: center;
            justify-content: space-between;
        }

        .sidebar-user-pill {
            display: flex;
            align-items: center;
            gap: 8px;
            min-width: 0;
        }

        .sidebar-user-avatar {
            width: 28px;
            height: 28px;
            border-radius: 50%;
            background: #27272a;
            color: var(--admin-amber);
            font-size: 12px;
            font-weight: 700;
            display: flex;
            align-items: center;
            justify-content: center;
            flex-shrink: 0;
        }

        .sidebar-user-name {
            font-size: 12px;
            color: #d4d4d8;
            font-weight: 600;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
            max-width: 120px;
        }

        .sidebar-logout-btn {
            font-size: 12px;
            font-weight: 600;
            color: #f87171;
            padding: 4px 8px;
            border-radius: 6px;
            background: rgba(239, 68, 68, 0.12);
            transition: background 0.15s ease;
        }

        .sidebar-logout-btn:hover {
            background: rgba(239, 68, 68, 0.25);
        }

        /* Main Workspace Pane */
        .admin-main-wrap {
            margin-left: 260px;
            flex: 1;
            display: flex;
            flex-direction: column;
            min-height: 100vh;
            background: var(--admin-bg);
            width: calc(100% - 260px);
        }

        /* Top Header Bar */
        .admin-topbar {
            height: 64px;
            background: #ffffff;
            border-bottom: 1px solid var(--admin-border);
            padding: 0 32px;
            display: flex;
            align-items: center;
            justify-content: space-between;
            position: sticky;
            top: 0;
            z-index: 40;
        }

        .admin-topbar-left {
            display: flex;
            align-items: center;
            gap: 14px;
        }

        .admin-mobile-toggle {
            display: none;
            background: transparent;
            border: 1px solid var(--admin-border);
            border-radius: 6px;
            width: 36px;
            height: 36px;
            font-size: 18px;
            color: var(--admin-ink);
            align-items: center;
            justify-content: center;
            cursor: pointer;
        }

        .admin-topbar-title {
            font-family: 'Space Grotesk', sans-serif;
            font-size: 15px;
            font-weight: 700;
            color: var(--admin-ink);
            display: flex;
            align-items: center;
            gap: 8px;
        }

        .admin-status-badge {
            display: inline-flex;
            align-items: center;
            gap: 5px;
            padding: 3px 8px;
            border-radius: 999px;
            background: #ecfdf5;
            color: #059669;
            font-size: 11px;
            font-weight: 600;
            border: 1px solid #a7f3d0;
        }

        .admin-status-dot {
            width: 6px;
            height: 6px;
            border-radius: 50%;
            background: #10b981;
        }

        .admin-topbar-right {
            display: flex;
            align-items: center;
            gap: 12px;
        }

        .topbar-portal-link {
            font-size: 12px;
            font-weight: 600;
            color: var(--admin-muted);
            background: var(--admin-border-subtle);
            border: 1px solid var(--admin-border);
            padding: 6px 12px;
            border-radius: 6px;
            display: inline-flex;
            align-items: center;
            gap: 5px;
            transition: all 0.15s ease;
        }

        .topbar-portal-link:hover {
            color: var(--admin-ink);
            background: #e2e8f0;
        }

        /* Container & Content Elements */
        .admin-container {
            max-width: 1360px;
            margin: 0 auto;
            padding: 28px 32px 48px;
            width: 100%;
        }

        /* Page Headers */
        .admin-page-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 16px;
            margin-bottom: 24px;
        }

        .admin-page-title {
            font-family: 'Space Grotesk', sans-serif;
            font-size: 24px;
            font-weight: 700;
            color: var(--admin-ink);
            letter-spacing: -0.4px;
        }

        .admin-page-desc {
            font-size: 13px;
            color: var(--admin-muted);
            margin-top: 3px;
        }

        .admin-page-actions {
            display: flex;
            gap: 8px;
            flex-wrap: wrap;
        }

        .btn-admin-action {
            display: inline-flex;
            align-items: center;
            gap: 6px;
            padding: 8px 14px;
            border-radius: var(--radius-sm);
            font-size: 13px;
            font-weight: 600;
            background: #ffffff;
            color: var(--admin-ink);
            border: 1px solid var(--admin-border);
            cursor: pointer;
            transition: all 0.15s ease;
        }

        .btn-admin-action:hover {
            background: #f1f5f9;
            border-color: #cbd5e1;
        }

        .btn-admin-action.primary {
            background: var(--admin-amber);
            color: var(--admin-ink);
            border-color: var(--admin-amber);
            font-weight: 700;
        }

        .btn-admin-action.primary:hover {
            background: var(--admin-amber-hover);
        }

        /* Metric Grid & Cards */
        .admin-grid-4 {
            display: grid;
            grid-template-columns: repeat(4, 1fr);
            gap: 16px;
            margin-bottom: 24px;
        }

        .section-grid, .card-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
            gap: 16px;
            margin-bottom: 24px;
        }

        .admin-stat-card, .card {
            background: var(--admin-card);
            border: 1px solid var(--admin-border);
            border-radius: var(--radius-md);
            padding: 20px;
            box-shadow: 0 1px 3px rgba(0,0,0,0.03);
            display: flex;
            flex-direction: column;
            justify-content: space-between;
        }

        .stat-card-kicker, .card h3 {
            font-size: 11px;
            font-weight: 700;
            color: var(--admin-muted);
            text-transform: uppercase;
            letter-spacing: 0.06em;
            margin-bottom: 8px;
        }

        .stat-card-val, .card p {
            font-family: 'Space Grotesk', sans-serif;
            font-size: 26px;
            font-weight: 700;
            color: var(--admin-ink);
            letter-spacing: -0.4px;
        }

        .stat-card-sub, .card small {
            display: block;
            color: #94a3b8;
            font-size: 12px;
            margin-top: 8px;
            line-height: 1.4;
        }

        /* Two-Column Section */
        .admin-two-col {
            display: grid;
            grid-template-columns: 1.4fr 1fr;
            gap: 20px;
            margin-bottom: 24px;
            align-items: start;
        }

        .admin-panel-card {
            background: #ffffff;
            border: 1px solid var(--admin-border);
            border-radius: var(--radius-md);
            box-shadow: 0 1px 3px rgba(0,0,0,0.03);
            overflow: hidden;
        }

        .admin-panel-header {
            padding: 16px 20px;
            border-bottom: 1px solid var(--admin-border);
            display: flex;
            justify-content: space-between;
            align-items: center;
        }

        .admin-panel-title {
            font-family: 'Space Grotesk', sans-serif;
            font-size: 15px;
            font-weight: 700;
            color: var(--admin-ink);
        }

        .admin-panel-link {
            font-size: 12px;
            font-weight: 600;
            color: #2563eb;
        }

        .admin-panel-link:hover { text-decoration: underline; }

        .dashboard-heading {
            font-family: 'Space Grotesk', sans-serif;
            font-size: 17px;
            font-weight: 700;
            color: var(--admin-ink);
            margin: 28px 0 14px;
            display: flex;
            align-items: center;
            gap: 8px;
        }

        /* Tables */
        .table-wrap {
            width: 100%;
            overflow-x: auto;
            -webkit-overflow-scrolling: touch;
        }

        table {
            width: 100%;
            background: var(--admin-card);
            border-collapse: collapse;
            font-size: 13px;
            text-align: left;
        }

        th {
            background: #f8fafc;
            color: #475569;
            font-weight: 600;
            font-size: 11px;
            text-transform: uppercase;
            letter-spacing: 0.05em;
            padding: 12px 16px;
            border-bottom: 1px solid var(--admin-border);
            white-space: nowrap;
        }

        td {
            padding: 12px 16px;
            border-bottom: 1px solid var(--admin-border-subtle);
            color: var(--admin-ink);
            vertical-align: middle;
            font-size: 13px;
        }

        tr:last-child td { border-bottom: none; }
        tr:hover td { background-color: #fafafa; }

        /* Status & Badges */
        .badge-success { color: #16a34a; font-weight: 700; display: inline-block; padding: 2px 8px; background: #dcfce7; border-radius: 999px; font-size: 11px; }
        .badge-failed { color: #dc2626; font-weight: 700; display: inline-block; padding: 2px 8px; background: #fee2e2; border-radius: 999px; font-size: 11px; }
        .badge-pending { color: #d97706; font-weight: 700; display: inline-block; padding: 2px 8px; background: #fef3c7; border-radius: 999px; font-size: 11px; }

        .account-badge { display:inline-block; padding:3px 8px; border-radius:999px; font-size:11px; font-weight:700; }
        .account-badge.website { background:#fef3c7; color:#92400e; }
        .account-badge.whatsapp { background:#dcfce7; color:#166534; }
        .account-badge.linked { background:#dbeafe; color:#1e40af; }

        /* Form elements */
        input, select {
            padding: 9px 12px;
            border-radius: var(--radius-sm);
            border: 1px solid var(--admin-border);
            font-size: 13px;
            background: #ffffff;
            color: var(--admin-ink);
        }

        input:focus, select:focus {
            outline: none;
            border-color: var(--admin-amber);
            box-shadow: 0 0 0 3px rgba(255, 196, 0, 0.25);
        }

        button {
            padding: 9px 14px;
            border-radius: var(--radius-sm);
            border: none;
            background-color: var(--admin-amber);
            color: var(--admin-ink);
            font-weight: 700;
            font-size: 13px;
            cursor: pointer;
            transition: background 0.15s ease;
        }

        button:hover { background-color: var(--admin-amber-hover); }

        /* Clickable Marketing Overview Cards */
        .marketing-action-grid {
            display: grid;
            grid-template-columns: repeat(4, 1fr);
            gap: 16px;
            margin-bottom: 24px;
        }

        .mkt-card-tile {
            background: #ffffff;
            border: 1px solid var(--admin-border);
            border-radius: var(--radius-md);
            padding: 18px 20px;
            box-shadow: 0 1px 3px rgba(0,0,0,0.03);
            display: flex;
            flex-direction: column;
            justify-content: space-between;
            gap: 12px;
            transition: transform 0.15s ease, border-color 0.15s ease, box-shadow 0.15s ease;
            position: relative;
        }

        .mkt-card-tile:hover {
            transform: translateY(-2px);
            border-color: var(--admin-amber);
            box-shadow: 0 8px 16px rgba(0,0,0,0.06);
        }

        .mkt-tile-top {
            display: flex;
            align-items: center;
            gap: 10px;
        }

        .mkt-tile-icon {
            font-size: 20px;
        }

        .mkt-tile-title {
            font-size: 13px;
            font-weight: 700;
            color: var(--admin-ink);
        }

        .mkt-tile-metric {
            font-family: 'Space Grotesk', sans-serif;
            font-size: 20px;
            font-weight: 700;
            color: var(--admin-ink);
        }

        .mkt-tile-sub {
            font-size: 12px;
            color: var(--admin-muted);
            line-height: 1.4;
        }

        .mkt-tile-arrow {
            font-size: 12px;
            font-weight: 700;
            color: #b45309;
            display: inline-flex;
            align-items: center;
            gap: 4px;
        }

        /* Universal Mobile-Smooth Sub-Navbars, Action Bars, and Filter Bars */
        .admin-subnav-bar, .admin-action-bar, .admin-page-actions, .admin-filter-bar {
            display: flex;
            align-items: center;
            gap: 8px;
            overflow-x: auto;
            -webkit-overflow-scrolling: touch;
            scrollbar-width: none;
            white-space: nowrap;
            padding: 2px 2px 8px;
            margin-bottom: 20px;
            width: 100%;
        }

        .admin-subnav-bar::-webkit-scrollbar,
        .admin-action-bar::-webkit-scrollbar,
        .admin-page-actions::-webkit-scrollbar,
        .admin-filter-bar::-webkit-scrollbar {
            display: none;
        }

        .admin-subnav-item, .admin-action-pill, .btn-admin-action {
            flex-shrink: 0;
            display: inline-flex;
            align-items: center;
            gap: 6px;
            padding: 8px 14px;
            border-radius: 8px;
            font-size: 13px;
            font-weight: 600;
            background: #ffffff;
            color: var(--admin-ink);
            border: 1px solid var(--admin-border);
            text-decoration: none;
            transition: all 0.15s ease;
            white-space: nowrap;
        }

        .admin-subnav-item:hover, .admin-action-pill:hover, .btn-admin-action:hover {
            color: var(--admin-ink);
            border-color: #cbd5e1;
            background: #f8fafc;
        }

        .admin-subnav-item.active, .admin-action-pill.highlighted, .btn-admin-action.primary {
            background: var(--admin-amber);
            color: #09090b;
            border-color: var(--admin-amber);
            font-weight: 700;
            box-shadow: 0 2px 6px rgba(255, 196, 0, 0.25);
        }

        .admin-filter-pill {
            flex-shrink: 0;
            display: inline-flex;
            align-items: center;
            padding: 6px 12px;
            border-radius: 999px;
            font-size: 12px;
            font-weight: 600;
            text-decoration: none;
            background: #ffffff;
            color: var(--admin-muted);
            border: 1px solid var(--admin-border);
            transition: all 0.15s ease;
            white-space: nowrap;
        }

        .admin-filter-pill:hover {
            background: #f8fafc;
            color: var(--admin-ink);
        }

        .admin-filter-pill.active {
            background: #09090b;
            color: #ffffff;
            border-color: #09090b;
        }

        .sidebar-close-btn {
            display: none;
            background: rgba(255, 255, 255, 0.12);
            border: none;
            color: #ffffff;
            width: 30px;
            height: 30px;
            border-radius: 6px;
            font-size: 15px;
            cursor: pointer;
            align-items: center;
            justify-content: center;
            transition: background 0.15s ease;
        }
        .sidebar-close-btn:hover {
            background: rgba(255, 255, 255, 0.25);
        }

        /* Mobile Backdrop */
        .admin-sidebar-backdrop {
            display: none;
            position: fixed;
            inset: 0;
            background: rgba(0,0,0,0.5);
            z-index: 95;
        }

        /* Responsive Breakpoints */
        @media (max-width: 1024px) {
            .admin-grid-4, .marketing-action-grid { grid-template-columns: repeat(2, 1fr); }
            .admin-two-col { grid-template-columns: 1fr; }
        }

        @media (max-width: 768px) {
            .admin-sidebar {
                transform: translateX(-100%);
                transition: transform 0.25s cubic-bezier(0.4, 0, 0.2, 1);
                width: 280px;
                max-width: 85vw;
                box-shadow: 4px 0 24px rgba(0,0,0,0.4);
            }
            .admin-sidebar.open {
                transform: translateX(0);
            }
            .admin-sidebar-backdrop.open {
                display: block;
            }
            .sidebar-close-btn {
                display: inline-flex;
            }
            .admin-main-wrap {
                margin-left: 0;
                width: 100%;
                min-width: 0;
            }
            .admin-topbar {
                height: 56px;
                padding: 0 12px;
                gap: 8px;
            }
            .admin-topbar-left {
                gap: 8px;
                min-width: 0;
                flex: 1;
            }
            .admin-mobile-toggle {
                display: inline-flex;
                width: 36px;
                height: 36px;
                flex-shrink: 0;
            }
            .admin-topbar-title {
                font-size: 14px;
                min-width: 0;
            }
            .admin-brand-name {
                white-space: nowrap;
                overflow: hidden;
                text-overflow: ellipsis;
            }
            .status-badge-text {
                display: none;
            }
            .admin-status-badge {
                padding: 4px 6px;
                gap: 0;
            }
            .admin-topbar-right {
                gap: 6px;
                flex-shrink: 0;
            }
            .topbar-portal-link {
                padding: 5px 9px;
                font-size: 11.5px;
                white-space: nowrap;
                flex-shrink: 0;
            }
            .portal-link-text {
                display: none;
            }
            .admin-container {
                padding: 14px 12px 40px;
            }
            .admin-page-header {
                flex-direction: column;
                align-items: flex-start;
                gap: 12px;
                margin-bottom: 14px;
            }
            /* On mobile, navigation is handled exclusively via the toggle drawer navbar; hide duplicate main-page navbars */
            .admin-subnav-bar,
            .admin-action-bar,
            .admin-page-actions {
                display: none !important;
            }
            .admin-grid-4, .marketing-action-grid {
                grid-template-columns: 1fr;
            }
            .table-wrap, table {
                display: block;
                width: 100%;
                overflow-x: auto;
            }
            th, td {
                padding: 10px 12px;
                white-space: nowrap;
            }
        }
    </style>
</head>
<body>
    <div class="admin-shell">
        <div class="admin-sidebar-backdrop" id="admin-sidebar-backdrop" onclick="closeAdminSidebar()"></div>
        <aside class="admin-sidebar" id="admin-sidebar">
            <div class="sidebar-brand-box">
                <a href="/admin/dashboard" class="sidebar-brand">
                    <span class="sidebar-brand-icon">⚡</span>
                    WAJ <span>VTU</span>
                </a>
                <div style="display: flex; align-items: center; gap: 8px;">
                    <span class="sidebar-brand-tag">Admin</span>
                    <button class="sidebar-close-btn" type="button" aria-label="Close sidebar" onclick="closeAdminSidebar()">✕</button>
                </div>
            </div>

            <nav class="sidebar-menu">
                <!-- Group 1: MAIN -->
                <div class="sidebar-group">
                    <div class="sidebar-group-title">MAIN</div>
                    <a href="/admin/dashboard" class="sidebar-link {{ 'active' if active_page == 'dashboard' else '' }}">
                        <span class="sidebar-icon">📊</span> Dashboard
                    </a>
                    <a href="/admin/transactions" class="sidebar-link {{ 'active' if active_page == 'transactions' else '' }}">
                        <span class="sidebar-icon">💳</span> Transactions
                    </a>
                    <a href="/admin/users" class="sidebar-link {{ 'active' if active_page == 'users' else '' }}">
                        <span class="sidebar-icon">👥</span> Customers
                    </a>
                </div>

                <!-- Group 2: SERVICES -->
                <div class="sidebar-group">
                    <div class="sidebar-group-title">SERVICES</div>
                    <a href="/admin/services" class="sidebar-link {{ 'active' if active_page == 'services' else '' }}">
                        <span class="sidebar-icon">🛒</span> Services Overview
                    </a>
                    <a href="/admin/transactions?q=AIRTIME" class="sidebar-link">
                        <span class="sidebar-icon">📱</span> Airtime
                    </a>
                    <a href="/admin/transactions?q=DATA" class="sidebar-link">
                        <span class="sidebar-icon">📶</span> Data
                    </a>
                    <a href="/admin/transactions?q=CABLE" class="sidebar-link">
                        <span class="sidebar-icon">📺</span> Cable TV
                    </a>
                    <a href="/admin/transactions?q=ELECTRICITY" class="sidebar-link">
                        <span class="sidebar-icon">⚡</span> Electricity
                    </a>
                    <a href="/admin/transactions?q=EDU" class="sidebar-link">
                        <span class="sidebar-icon">🎓</span> Education
                    </a>
                </div>

                <!-- Group 3: MARKETING -->
                <div class="sidebar-group">
                    <div class="sidebar-group-title">MARKETING</div>
                    <a href="/admin/marketing" class="sidebar-link {{ 'active' if active_page == 'marketing' else '' }}">
                        <span class="sidebar-icon">🚀</span> Marketing Overview
                    </a>
                    <a href="/admin/marketing/referrals" class="sidebar-link">
                        <span class="sidebar-icon">🤝</span> Referrals
                    </a>
                    <a href="/admin/marketing/daily-deals" class="sidebar-link">
                        <span class="sidebar-icon">🏷️</span> Daily Deals
                    </a>
                    <a href="/admin/marketing/reengagement" class="sidebar-link">
                        <span class="sidebar-icon">🔁</span> Re-engagement
                    </a>
                    <a href="/admin/marketing/campaigns" class="sidebar-link">
                        <span class="sidebar-icon">📬</span> Campaigns
                    </a>
                    <a href="/admin/marketing/settings" class="sidebar-link">
                        <span class="sidebar-icon">⚙️</span> Marketing Settings
                    </a>
                </div>

                <!-- Group 4: FINANCE -->
                <div class="sidebar-group">
                    <div class="sidebar-group-title">FINANCE</div>
                    <a href="/admin/payments" class="sidebar-link {{ 'active' if active_page == 'payments' else '' }}">
                        <span class="sidebar-icon">💰</span> Wallet / Deposits
                    </a>
                    <a href="/admin/ledger" class="sidebar-link {{ 'active' if active_page == 'ledger' else '' }}">
                        <span class="sidebar-icon">📒</span> Wallet Ledger
                    </a>
                    <a href="/admin/pricing" class="sidebar-link {{ 'active' if active_page == 'pricing' else '' }}">
                        <span class="sidebar-icon">🏷️</span> Plan Pricing Overrides
                    </a>
                </div>

                <!-- Group 5: SYSTEM -->
                <div class="sidebar-group">
                    <div class="sidebar-group-title">SYSTEM</div>
                    <a href="/admin/whatsapp" class="sidebar-link {{ 'active' if active_page == 'whatsapp' else '' }}">
                        <span class="sidebar-icon">📱</span> WhatsApp Bot
                    </a>
                    <a href="/admin/settings" class="sidebar-link {{ 'active' if active_page == 'settings' else '' }}">
                        <span class="sidebar-icon">⚙️</span> Default Markups &amp; Tasks
                    </a>
                    <a href="/admin/transaction-control" class="sidebar-link {{ 'active' if active_page == 'transaction_control' else '' }}">
                        <span class="sidebar-icon">⏯️</span> Transaction Control
                    </a>
                    <a href="/admin/security" class="sidebar-link {{ 'active' if active_page == 'security' else '' }}">
                        <span class="sidebar-icon">🔐</span> Audit Logs
                    </a>
                    <a href="/admin/analytics" class="sidebar-link {{ 'active' if active_page == 'analytics' else '' }}">
                        <span class="sidebar-icon">📈</span> Analytics
                    </a>
                    <a href="/admin/providers" class="sidebar-link {{ 'active' if active_page == 'providers' else '' }}">
                        <span class="sidebar-icon">🔌</span> Providers
                    </a>
                    <a href="/admin/support" class="sidebar-link {{ 'active' if active_page == 'support' else '' }}">
                        <span class="sidebar-icon">🎟️</span> Support
                    </a>
                </div>
            </nav>

            <div class="sidebar-footer">
                <div class="sidebar-user-pill">
                    <span class="sidebar-user-avatar">⚙</span>
                    <span class="sidebar-user-name">Admin Portal</span>
                </div>
                <a href="/logout" class="sidebar-logout-btn" title="Log out">Logout</a>
            </div>
        </aside>

        <div class="admin-main-wrap">
            <header class="admin-topbar">
                <div class="admin-topbar-left">
                    <button class="admin-mobile-toggle" type="button" aria-label="Open sidebar" onclick="toggleAdminSidebar()">☰</button>
                    <div class="admin-topbar-title">
                        <span class="admin-brand-name">WAJ VTU Admin</span>
                        <span class="admin-status-badge" title="System operational"><span class="admin-status-dot"></span><span class="status-badge-text"> Operational</span></span>
                    </div>
                </div>
                <div class="admin-topbar-right">
                    <a href="/dashboard" class="topbar-portal-link" target="_blank" rel="noopener" title="Open Customer Site">
                        <span>↗</span> <span class="portal-link-text">Customer Site</span>
                    </a>
                    <a href="/logout" class="topbar-portal-link" style="color:#ef4444;" title="Log out">
                        Logout
                    </a>
                </div>
            </header>

            <main class="admin-container">
                {{ body_content | safe }}
            </main>
        </div>
    </div>

    <script>
        function toggleAdminSidebar() {
            const s = document.getElementById('admin-sidebar');
            const b = document.getElementById('admin-sidebar-backdrop');
            s.classList.toggle('open');
            b.classList.toggle('open');
        }
        function closeAdminSidebar() {
            document.getElementById('admin-sidebar')?.classList.remove('open');
            document.getElementById('admin-sidebar-backdrop')?.classList.remove('open');
        }
    </script>
</body>
</html>
"""


@app.route("/admin/dashboard")
def admin_dashboard():
    auth_error = require_admin_auth()
    if auth_error:
        return auth_error

    now = datetime.now(timezone.utc)
    start_of_day = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
    start_of_week = start_of_day - timedelta(days=now.weekday())
    start_of_month = datetime(now.year, now.month, 1, tzinfo=timezone.utc)

    total_users = User.query.count()
    total_transactions = Transaction.query.count()
    successful_transactions = Transaction.query.filter_by(status="SUCCESS").count()
    failed_transactions = Transaction.query.filter_by(status="FAILED").count()
    pending_transactions = Transaction.query.filter_by(status="PENDING").count()

    successful_txs = Transaction.query.filter_by(status="SUCCESS").all()
    total_inflow = sum((tx.amount for tx in successful_txs if tx.type == "DEPOSIT"), Decimal("0.00"))
    total_outflow = sum((tx.amount for tx in successful_txs if tx.type != "DEPOSIT"), Decimal("0.00"))
    
    markup_rates = {
        row.service_type: Decimal(str(row.markup_amount))
        for row in ServiceMarkup.query.all()
    }
    data_rates = [rate for service, rate in markup_rates.items() if service.startswith("DATA_")]
    default_data_rate = sum(data_rates, Decimal("0.00")) / len(data_rates) if data_rates else Decimal("0.00")

    def estimated_markup(tx):
        if tx.type == "DEPOSIT":
            return Decimal("0.00")
        stored_markup = (tx.meta_data or {}).get("markup_amount") if isinstance(tx.meta_data, dict) else None
        if stored_markup is not None:
            return Decimal(str(stored_markup))
        rate = markup_rates.get(tx.type, default_data_rate if tx.type == "DATA" else Decimal("0.00"))
        if rate <= 0:
            return Decimal("0.00")
        return (Decimal(str(tx.amount)) * rate / (Decimal("100.00") + rate)).quantize(Decimal("0.01"))

    def api_discount(tx):
        if not isinstance(tx.meta_data, dict):
            return Decimal("0.00")
        return Decimal(str(tx.meta_data.get("api_discount_amount", "0.00")))

    total_markup_earned = sum((estimated_markup(tx) for tx in successful_txs), Decimal("0.00"))
    total_api_discount = sum((api_discount(tx) for tx in successful_txs), Decimal("0.00"))
    today_markup_earned = sum(
        (
            estimated_markup(tx)
            for tx in successful_txs
            if normalize_datetime(tx.created_at) and normalize_datetime(tx.created_at) >= start_of_day
        ),
        Decimal("0.00"),
    )
    provider_balance_result = fetch_account_balance()
    provider_balance = provider_balance_result.get("balance")
    swiftbills_balance_result = fetch_swiftbills_balance()
    swiftbills_balance = swiftbills_balance_result.get("balance")
    
    today_inflow = sum(
        (
            tx.amount
            for tx in successful_txs
            if tx.type == "DEPOSIT" and normalize_datetime(tx.created_at) and normalize_datetime(tx.created_at) >= start_of_day
        ),
        Decimal("0.00"),
    )
    today_outflow = sum(
        (
            tx.amount
            for tx in successful_txs
            if tx.type != "DEPOSIT" and normalize_datetime(tx.created_at) and normalize_datetime(tx.created_at) >= start_of_day
        ),
        Decimal("0.00"),
    )
    today_tx_count = sum(
        1
        for tx in successful_txs
        if normalize_datetime(tx.created_at) and normalize_datetime(tx.created_at) >= start_of_day
    )
    total_user_balances = db.session.query(func.sum(User.wallet_balance)).scalar() or Decimal("0.00")

    active_customers = db.session.query(User.id).join(Transaction).group_by(User.id).count()
    new_customers_today = User.query.filter(User.created_at >= start_of_day).count()
    new_customers_week = User.query.filter(User.created_at >= start_of_week).count()
    new_customers_month = User.query.filter(User.created_at >= start_of_month).count()

    top_customers = (
        db.session.query(User.phone, func.sum(Transaction.amount).label("total_spent"))
        .join(Transaction)
        .filter(Transaction.type != "DEPOSIT", Transaction.status == "SUCCESS")
        .group_by(User.phone)
        .order_by(func.sum(Transaction.amount).desc())
        .limit(5)
        .all()
    )

    service_breakdown = (
        db.session.query(Transaction.type, func.count(Transaction.id).label("count"), func.sum(Transaction.amount).label("total_amount"))
        .filter(Transaction.type != "DEPOSIT", Transaction.status == "SUCCESS")
        .group_by(Transaction.type)
        .order_by(func.sum(Transaction.amount).desc())
        .limit(6)
        .all()
    )

    provider_summary = (
        db.session.query(
            Transaction.provider_name,
            func.count(Transaction.id).label("count"),
            func.sum(Transaction.amount).label("total_amount"),
        )
        .filter(Transaction.status == "SUCCESS")
        .group_by(Transaction.provider_name)
        .order_by(func.count(Transaction.id).desc())
        .all()
    )

    recent_transactions = Transaction.query.order_by(Transaction.id.desc()).limit(10).all()

    tx_rows = ""
    for tx in recent_transactions:
        status_cls = {
            "SUCCESS": "badge-success",
            "PENDING": "badge-pending",
        }.get(tx.status, "badge-failed")
        tx_rows += f"""
        <tr>
            <td><code>{escape(tx.reference)}</code></td>
            <td>{escape(tx.user.phone if tx.user else '')}</td>
            <td><strong>{escape(tx.type)}</strong></td>
            <td>₦{tx.amount:,.2f}</td>
            <td>{escape(tx.recipient or '—')}</td>
            <td><span class="{escape(status_cls)}">{escape(tx.status)}</span></td>
            <td>{escape(format_admin_datetime(tx.created_at))}</td>
        </tr>
        """

    customer_rows = ""
    for customer_phone, total_spent in top_customers:
        customer_rows += f"""
        <tr>
            <td><strong>{escape(customer_phone or 'Anonymous')}</strong></td>
            <td style="font-family:'Space Grotesk',sans-serif; font-weight:700;">₦{Decimal(total_spent or 0):,.2f}</td>
        </tr>
        """

    service_rows = ""
    for service_type, count, total_amount in service_breakdown:
        service_rows += f"""
        <tr>
            <td><strong>{escape(service_type)}</strong></td>
            <td>{count} sales</td>
            <td style="font-family:'Space Grotesk',sans-serif; font-weight:700;">₦{Decimal(total_amount or 0):,.2f}</td>
        </tr>
        """

    provider_cards = ""
    for provider_name, count, total_amount in provider_summary:
        display_name = (provider_name or "unknown").replace("_", " ").title()
        provider_cards += f"""
        <div class="card">
            <h3>{escape(display_name)}</h3>
            <p>{count}</p>
            <small>Successful sales · ₦{Decimal(total_amount or 0):,.2f}</small>
        </div>
        """
    if not provider_cards:
        provider_cards = '<div class="card"><h3>No Provider Data</h3><p>0</p><small>No successful provider transactions yet</small></div>'

    # Marketing metrics for dashboard overview cards
    from services.referral_service import get_admin_referral_metrics
    from services.deal_service import generate_daily_deal, get_lagos_today
    from services.reengagement_service import scan_inactive_segments

    ref_metrics = get_admin_referral_metrics()
    today_deal, _ = generate_daily_deal(target_date=get_lagos_today())
    deal_metric_str = f"₦{today_deal.price:,.0f}" if today_deal and getattr(today_deal, "price", None) is not None else "Active"
    deal_sub_str = f"{getattr(today_deal, 'network', '')} {getattr(today_deal, 'data_size', '')}".strip() if today_deal else "Daily special data discounts"
    if not deal_sub_str:
        deal_sub_str = "Daily special data discounts"
    seg_data = scan_inactive_segments()
    inactive_total = (
        seg_data.get("counts", {}).get("7_days", 0)
        + seg_data.get("counts", {}).get("14_days", 0)
        + seg_data.get("counts", {}).get("30_days", 0)
    )
    pending_marketing_actions = MarketingMessage.query.filter(
        MarketingMessage.status.in_(["DRAFT", "QUEUED"])
    ).count()

    content = f"""
    <!-- 1. TOP HEADER & ACTIONS -->
    <div class="admin-page-header">
        <div>
            <h1 class="admin-page-title">Admin Dashboard</h1>
            <p class="admin-page-desc">Comprehensive platform health, real-time volume, and operational control.</p>
        </div>
        <div class="admin-page-actions">
            <a href="/admin/transactions" class="btn-admin-action"><span>💳</span> Transactions</a>
            <a href="/admin/users" class="btn-admin-action"><span>👥</span> Customers</a>
            <a href="/admin/marketing" class="btn-admin-action primary"><span>🚀</span> Marketing Hub</a>
            <a href="/admin/settings" class="btn-admin-action"><span>⚙️</span> Settings</a>
        </div>
    </div>

    <!-- 2. STATISTICS: 4-CARD DESKTOP GRID -->
    <div class="admin-grid-4">
        <div class="admin-stat-card">
            <div class="stat-card-kicker">TOTAL CUSTOMERS</div>
            <div class="stat-card-val">{total_users:,}</div>
            <div class="stat-card-sub">{active_customers:,} active · {new_customers_today} joined today</div>
        </div>
        <div class="admin-stat-card">
            <div class="stat-card-kicker">TODAY'S TRANSACTIONS</div>
            <div class="stat-card-val">{today_tx_count:,}</div>
            <div class="stat-card-sub">{successful_transactions:,} successful · {pending_transactions} pending</div>
        </div>
        <div class="admin-stat-card">
            <div class="stat-card-kicker">TODAY'S REVENUE / INFLOW</div>
            <div class="stat-card-val">₦{today_inflow:,.2f}</div>
            <div class="stat-card-sub">Lifetime inflow: ₦{total_inflow:,.2f}</div>
        </div>
        <div class="admin-stat-card">
            <div class="stat-card-kicker">WALLET LIABILITIES & BALANCE</div>
            <div class="stat-card-val">₦{total_user_balances:,.2f}</div>
            <div class="stat-card-sub">User balances · Provider: {'₦{:,.2f}'.format(provider_balance) if provider_balance is not None else 'Live'}</div>
        </div>
    </div>

    <!-- 3. TWO-COLUMN LAYOUT: RECENT TRANSACTIONS + RECENT ACTIVITY -->
    <div class="admin-two-col">
        <!-- LEFT: Recent Transactions -->
        <div class="admin-panel-card">
            <div class="admin-panel-header">
                <span class="admin-panel-title">💳 Recent Transactions Stream</span>
                <a href="/admin/transactions" class="admin-panel-link">View all transactions →</a>
            </div>
            <div class="table-wrap">
                <table>
                    <thead>
                        <tr><th>Reference</th><th>Customer</th><th>Type</th><th>Amount</th><th>Recipient</th><th>Status</th><th>Timestamp</th></tr>
                    </thead>
                    <tbody>
                        {tx_rows if tx_rows else '<tr><td colspan="7" style="text-align:center;">No transactions logged yet</td></tr>'}
                    </tbody>
                </table>
            </div>
        </div>

        <!-- RIGHT: Recent Customers & Growth -->
        <div class="admin-panel-card">
            <div class="admin-panel-header">
                <span class="admin-panel-title">👥 Top Customers by Spend</span>
                <a href="/admin/users" class="admin-panel-link">Manage Users →</a>
            </div>
            <div class="table-wrap">
                <table>
                    <thead><tr><th>Customer Phone</th><th>Total Spent</th></tr></thead>
                    <tbody>{customer_rows if customer_rows else '<tr><td colspan="2" style="text-align:center;">No customer activity yet</td></tr>'}</tbody>
                </table>
            </div>
            <div style="padding: 16px 20px; border-top: 1px solid var(--admin-border); background: #fafafa;">
                <div style="font-size: 11px; font-weight: 700; color: var(--admin-muted); text-transform: uppercase; margin-bottom: 8px;">Customer Registration Growth</div>
                <div style="display: flex; justify-content: space-between; font-size: 12px; color: var(--admin-ink);">
                    <span>Today: <strong>{new_customers_today}</strong></span>
                    <span>This Week: <strong>{new_customers_week}</strong></span>
                    <span>This Month: <strong>{new_customers_month}</strong></span>
                </div>
            </div>
        </div>
    </div>

    <!-- 4. MARKETING OVERVIEW: COMPACT CLICKABLE CARDS -->
    <h2 class="dashboard-heading">🚀 Marketing Automation Overview</h2>
    <div class="marketing-action-grid">
        <a href="/admin/marketing/referrals" class="mkt-card-tile">
            <div class="mkt-tile-top">
                <span class="mkt-tile-icon">🤝</span>
                <span class="mkt-tile-title">Referral Program</span>
            </div>
            <div class="mkt-tile-metric">{ref_metrics['total_referrals']}</div>
            <div class="mkt-tile-sub">{ref_metrics['successful_referrals']} successful · ₦{ref_metrics['total_rewards_paid']:,.2f} rewards paid</div>
            <div class="mkt-tile-arrow">Manage Referrals →</div>
        </a>

        <a href="/admin/marketing/daily-deals" class="mkt-card-tile">
            <div class="mkt-tile-top">
                <span class="mkt-tile-icon">🏷️</span>
                <span class="mkt-tile-title">Today's Data Deal</span>
            </div>
            <div class="mkt-tile-metric">{deal_metric_str}</div>
            <div class="mkt-tile-sub">{deal_sub_str}</div>
            <div class="mkt-tile-arrow">View Daily Deals →</div>
        </a>

        <a href="/admin/marketing/reengagement" class="mkt-card-tile">
            <div class="mkt-tile-top">
                <span class="mkt-tile-icon">🔁</span>
                <span class="mkt-tile-title">Customer Re-engagement</span>
            </div>
            <div class="mkt-tile-metric">{inactive_total}</div>
            <div class="mkt-tile-sub">Inactive customers across 7d, 14d, 30d segments</div>
            <div class="mkt-tile-arrow">Launch Campaign →</div>
        </a>

        <a href="/admin/marketing/campaigns" class="mkt-card-tile">
            <div class="mkt-tile-top">
                <span class="mkt-tile-icon">📬</span>
                <span class="mkt-tile-title">Marketing Actions</span>
            </div>
            <div class="mkt-tile-metric">{pending_marketing_actions}</div>
            <div class="mkt-tile-sub">Pending / Draft messages awaiting dispatch</div>
            <div class="mkt-tile-arrow">Review Queue →</div>
        </a>
    </div>

    <!-- 5. BUSINESS & OPERATIONAL OVERVIEW -->
    <h2 class="dashboard-heading">💼 Business &amp; Provider Overview</h2>
    <div class="card-grid">
        <div class="card">
            <h3>ClubKonnect Balance</h3>
            <p>{'₦{:,.2f}'.format(provider_balance) if provider_balance is not None else 'Unavailable'}</p>
            <small>{escape(provider_balance_result.get('reason', 'Live provider balance'))}</small>
        </div>
        <div class="card">
            <h3>SwiftBills Balance</h3>
            <p>{'₦{:,.2f}'.format(swiftbills_balance) if swiftbills_balance is not None else 'Unavailable'}</p>
            <small>{escape(swiftbills_balance_result.get('reason', 'Live SwiftBills balance'))}</small>
        </div>
        <div class="card">
            <h3>Estimated Markup Earned</h3>
            <p>₦{total_markup_earned:,.2f}</p>
            <small>Total customer charges minus provider base costs</small>
        </div>
        <div class="card">
            <h3>API Discounts Saved</h3>
            <p>₦{total_api_discount:,.2f}</p>
            <small>Provider discounts captured on eligible plans</small>
        </div>
        <div class="card">
            <h3>Today's Markup Earned</h3>
            <p>₦{today_markup_earned:,.2f}</p>
            <small>Based on successful sales settled today</small>
        </div>
        <div class="card">
            <h3>Cash Flow Outflow</h3>
            <p>₦{today_outflow:,.2f}</p>
            <small>Today's service costs · Lifetime: ₦{total_outflow:,.2f}</small>
        </div>
    </div>
    <div style="display:grid; grid-template-columns: 1fr 1fr; gap: 20px; margin-top: 24px;">
        <div class="admin-panel-card">
            <div class="admin-panel-header">
                <span class="admin-panel-title">🛒 Service Sales Breakdown</span>
                <a href="/admin/services" class="admin-panel-link">All Services →</a>
            </div>
            <div class="table-wrap">
                <table>
                    <thead><tr><th>Service</th><th>Sales Count</th><th>Total Volume</th></tr></thead>
                    <tbody>{service_rows if service_rows else '<tr><td colspan="3" style="text-align:center;">No service sales yet</td></tr>'}</tbody>
                </table>
            </div>
        </div>

        <div class="admin-panel-card">
            <div class="admin-panel-header">
                <span class="admin-panel-title">🔌 Provider Volume Summary</span>
                <a href="/admin/providers" class="admin-panel-link">Manage Providers →</a>
            </div>
            <div class="card-grid" style="padding:16px; margin-bottom:0;">
                {provider_cards}
            </div>
        </div>
    </div>
    """

    return render_template_string(ADMIN_BASE_TEMPLATE, body_content=content, active_page="dashboard")


@app.route("/admin/users", methods=["GET"])
def admin_users():
    auth_error = require_admin_auth()
    if auth_error:
        return auth_error
    search_query = request.args.get("q", "").strip()
    csrf_token = get_csrf_token()
    if search_query:
        users = User.query.filter(User.phone.contains(search_query)).all()
    else:
        users = User.query.order_by(User.id.desc()).all()

    user_rows = ""
    for u in users:
        has_website_login = bool(u.email and u.password_hash)
        has_whatsapp_identity = bool(u.whatsapp_id and not str(u.whatsapp_id).startswith("web_"))
        if has_website_login and has_whatsapp_identity:
            account_type = "Linked"
            account_class = "linked"
        elif has_website_login:
            account_type = "Website"
            account_class = "website"
        else:
            account_type = "WhatsApp"
            account_class = "whatsapp"
        user_rows += f"""
        <tr>
            <td>#{escape(u.id)}</td>
            <td><b>{escape(u.phone)}</b></td>
            <td><span class="account-badge {account_class}">{account_type}</span><br><small>{escape(u.email or 'WhatsApp only')}</small></td>
            <td>{escape(format_admin_datetime(u.created_at))}</td>
            <td>₦{u.wallet_balance:,.2f}</td>
            <td><code>{escape(u.current_state)}</code></td>
            <td>
                <form method="POST" action="/admin/user/{u.id}/fund" style="display:flex; gap:6px;">
                    <input type="hidden" name="csrf_token" value="{escape(csrf_token)}">
                    <input type="number" step="0.01" name="amount" placeholder="Amount" required style="width:100px;">
                    <select name="action_type">
                        <option value="CREDIT">+ Credit</option>
                        <option value="DEBIT">- Debit</option>
                    </select>
                    <button type="submit">Update Wallet</button>
                </form>
            </td>
        </tr>
        """

    content = f"""
    <div style="display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap; margin-bottom:20px;">
        <h2 style="margin:0;">👥 User Directory & Wallet Control</h2>
        <form method="GET" action="/admin/users" style="display:flex; gap:8px; flex-wrap:wrap;">
            <input type="text" name="q" placeholder="Search phone number..." value="{escape(search_query)}">
            <button type="submit">Search</button>
        </form>
    </div>
    <div class="table-wrap">
        <table>
            <thead>
                <tr><th>User ID</th><th>Phone Number</th><th>Account Source</th><th>Joined</th><th>Wallet Balance</th><th>Bot State</th><th>Manual Wallet Top-up</th></tr>
            </thead>
            <tbody>
                {user_rows if user_rows else '<tr><td colspan="7" style="text-align:center;">No users found</td></tr>'}
            </tbody>
        </table>
    </div>
    """

    return render_template_string(ADMIN_BASE_TEMPLATE, body_content=content, active_page="users")


@app.route("/admin/payments")
def admin_payments():
    auth_error = require_admin_auth()
    if auth_error:
        return auth_error

    success_txs = Transaction.query.filter_by(status="SUCCESS").all()
    total_received = sum((tx.amount for tx in success_txs), Decimal("0.00"))
    wallet_adjustments = Transaction.query.filter_by(type="WALLET_ADJUSTMENT").order_by(Transaction.id.desc()).limit(10).all()

    payment_rows = ""
    for tx in wallet_adjustments:
        payment_rows += f"""
        <tr>
            <td><code>{escape(tx.reference)}</code></td>
            <td>{escape(tx.user.phone if tx.user else '')}</td>
            <td>₦{tx.amount:,.2f}</td>
            <td>{escape(tx.status)}</td>
            <td>{escape(format_admin_datetime(tx.created_at))}</td>
        </tr>
        """

    content = f"""
    <div class="section-grid">
        <div class="card"><h3>Total Received</h3><p>₦{total_received:,.2f}</p></div>
        <div class="card"><h3>Successful Payments</h3><p>{len(success_txs)}</p></div>
        <div class="card"><h3>Wallet Adjustments</h3><p>{Transaction.query.filter_by(type='WALLET_ADJUSTMENT').count()}</p></div>
        <div class="card"><h3>Pending</h3><p>{Transaction.query.filter_by(status='PENDING').count()}</p></div>
    </div>
    <h2 style="margin-bottom:15px;">💰 Payment Overview</h2>
    <table>
        <thead><tr><th>Reference</th><th>Customer</th><th>Amount</th><th>Status</th><th>Timestamp</th></tr></thead>
        <tbody>{payment_rows if payment_rows else '<tr><td colspan="5" style="text-align:center;">No payment activity found</td></tr>'}</tbody>
    </table>
    """
    return render_template_string(ADMIN_BASE_TEMPLATE, body_content=content, active_page="payments")


@app.route("/admin/whatsapp")
def admin_whatsapp():
    auth_error = require_admin_auth()
    if auth_error:
        return auth_error

    total_users = User.query.count()
    active_customers = db.session.query(User.id).join(Transaction).group_by(User.id).count()
    service_counts = db.session.query(Transaction.type, func.count(Transaction.id).label("count")).group_by(Transaction.type).order_by(func.count(Transaction.id).desc()).first()
    recent_users = User.query.order_by(User.created_at.desc()).limit(10).all()

    user_rows = ""
    for user in recent_users:
        user_rows += f"""
        <tr>
            <td>{escape(user.phone)}</td>
            <td>{escape(user.current_state)}</td>
            <td>{escape(format_admin_datetime(user.created_at))}</td>
        </tr>
        """

    content = f"""
    <div class="section-grid">
        <div class="card"><h3>Total WhatsApp Users</h3><p>{total_users}</p></div>
        <div class="card"><h3>Active Conversations</h3><p>{active_customers}</p></div>
        <div class="card"><h3>Completed Orders</h3><p>{Transaction.query.filter_by(status='SUCCESS').count()}</p></div>
        <div class="card"><h3>Most Requested</h3><p>{escape(service_counts[0]) if service_counts else 'N/A'}</p></div>
    </div>
    <h2 style="margin-bottom:15px;">📱 WhatsApp Customer Funnel</h2>
    <table>
        <thead><tr><th>Phone</th><th>Current State</th><th>Joined</th></tr></thead>
        <tbody>{user_rows if user_rows else '<tr><td colspan="3" style="text-align:center;">No WhatsApp users found</td></tr>'}</tbody>
    </table>
    """
    return render_template_string(ADMIN_BASE_TEMPLATE, body_content=content, active_page="whatsapp")


@app.route("/admin/services")
def admin_services():
    auth_error = require_admin_auth()
    if auth_error:
        return auth_error

    breakdown = (
        db.session.query(Transaction.type, func.count(Transaction.id).label("count"), func.sum(Transaction.amount).label("total_amount"))
        .group_by(Transaction.type)
        .order_by(func.sum(Transaction.amount).desc())
        .all()
    )

    service_rows = ""
    for service_type, count, total_amount in breakdown:
        service_rows += f"""
        <tr>
            <td>{escape(service_type)}</td>
            <td>{count}</td>
            <td>₦{Decimal(total_amount or 0):,.2f}</td>
        </tr>
        """

    content = f"""
    <h2 style="margin-bottom:15px;">🛒 Service Performance</h2>
    <table>
        <thead><tr><th>Service</th><th>Transactions</th><th>Total Value</th></tr></thead>
        <tbody>{service_rows if service_rows else '<tr><td colspan="3" style="text-align:center;">No service activity yet</td></tr>'}</tbody>
    </table>
    """
    return render_template_string(ADMIN_BASE_TEMPLATE, body_content=content, active_page="services")


@app.route("/admin/analytics")
def admin_analytics():
    auth_error = require_admin_auth()
    if auth_error:
        return auth_error

    now = datetime.now(timezone.utc)
    start_of_day = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
    total_revenue = sum((tx.amount for tx in Transaction.query.filter_by(status='SUCCESS').all()), Decimal('0.00'))
    today_sales = sum((tx.amount for tx in Transaction.query.filter_by(status='SUCCESS').all() if normalize_datetime(tx.created_at) and normalize_datetime(tx.created_at) >= start_of_day), Decimal('0.00'))
    failed = Transaction.query.filter_by(status='FAILED').count()
    pending = Transaction.query.filter_by(status='PENDING').count()
    active_customers = db.session.query(User.id).join(Transaction).group_by(User.id).count()

    top_customers = (
        db.session.query(User.phone, func.sum(Transaction.amount).label("total_spent"))
        .join(Transaction)
        .group_by(User.phone)
        .order_by(func.sum(Transaction.amount).desc())
        .limit(5)
        .all()
    )

    customer_rows = ""
    for phone, total_spent in top_customers:
        customer_rows += f"""
        <tr>
            <td>{escape(phone)}</td>
            <td>₦{Decimal(total_spent or 0):,.2f}</td>
        </tr>
        """

    # --- Website Visitor Tracking Metrics ---
    total_visits = VisitorLog.query.count()
    visits_today = VisitorLog.query.filter(VisitorLog.created_at >= start_of_day).count()
    unique_visitors_all = db.session.query(func.count(func.distinct(VisitorLog.visitor_id))).scalar() or 0
    unique_visitors_today = (
        db.session.query(func.count(func.distinct(VisitorLog.visitor_id)))
        .filter(VisitorLog.created_at >= start_of_day)
        .scalar() or 0
    )
    guest_visits = VisitorLog.query.filter(VisitorLog.user_id.is_(None)).count()
    guest_percent = round((guest_visits / total_visits * 100), 1) if total_visits else 0

    source_stats = (
        db.session.query(VisitorLog.source, func.count(VisitorLog.id).label("count"))
        .group_by(VisitorLog.source)
        .order_by(func.count(VisitorLog.id).desc())
        .limit(8)
        .all()
    )

    source_icons = {
        "WhatsApp": "💬",
        "Google Search": "🔍",
        "Google Ads / Campaign": "🎯",
        "Direct": "🌐",
        "Instagram": "📷",
        "Facebook": "👥",
        "X (Twitter)": "🐦",
        "TikTok": "🎵",
        "YouTube": "▶️",
        "Telegram": "✈️",
        "LinkedIn": "💼",
        "Nairaland": "🇳🇬",
        "Email Campaign": "📧",
        "SMS Campaign": "📱",
    }

    source_rows = ""
    for src_name, src_count in source_stats:
        pct = round((src_count / total_visits * 100), 1) if total_visits else 0
        icon = source_icons.get(src_name, "🔗")
        source_rows += f"""
        <tr>
            <td style="font-weight:600;"><span style="margin-right:8px;">{icon}</span>{escape(src_name)}</td>
            <td><strong>{src_count:,}</strong></td>
            <td>
                <div style="display:flex; align-items:center; gap:8px;">
                    <div style="flex:1; background:#e2e8f0; border-radius:999px; height:8px; max-width:120px; overflow:hidden;">
                        <div style="background:var(--admin-amber, #ffc400); width:{min(pct, 100)}%; height:100%;"></div>
                    </div>
                    <span style="font-size:12px; color:var(--admin-muted, #64748b);">{pct}%</span>
                </div>
            </td>
        </tr>
        """

    site_url = (request.host_url or APP_BASE_URL or "https://wajvtu.com.ng").rstrip("/")
    looker_url = (os.getenv("LOOKER_STUDIO_EMBED_URL") or "https://datastudio.google.com/embed/reporting/d8d7eb55-9665-40f0-9e60-e49503640e84/page/1y3CG").strip()
    if "/reporting/" in looker_url and "/embed/reporting/" not in looker_url:
        looker_embed_src = looker_url.replace("/reporting/", "/embed/reporting/")
    else:
        looker_embed_src = looker_url
    looker_view_url = looker_url.replace("/embed/reporting/", "/reporting/")

    recent_visits = VisitorLog.query.order_by(VisitorLog.created_at.desc()).limit(15).all()
    recent_visit_rows = ""
    for v in recent_visits:
        src_icon = source_icons.get(v.source, "🔗")
        if v.user_id:
            user_badge = f'<span style="background:#e0e7ff; color:#3730a3; padding:2px 8px; border-radius:12px; font-size:11px; font-weight:600;">👤 User #{v.user_id}</span>'
        else:
            user_badge = '<span style="background:#f1f5f9; color:#475569; padding:2px 8px; border-radius:12px; font-size:11px; font-weight:600;">👁️ Guest (Not Signed Up)</span>'

        meta_detail = ""
        if v.utm_source or v.utm_campaign:
            meta_detail = f'<span style="font-size:11px; color:#2563eb; font-weight:600;">UTM: {escape(v.utm_campaign or v.utm_source)}</span>'
        elif v.referrer and "http" in v.referrer:
            try:
                ref_host = urlsplit(v.referrer).netloc
                meta_detail = f'<span style="font-size:11px; color:#64748b;" title="{escape(v.referrer)}">{escape(ref_host)}</span>'
            except Exception:
                pass

        recent_visit_rows += f"""
        <tr>
            <td style="font-size:12px; white-space:nowrap;">{format_admin_datetime(v.created_at)}</td>
            <td><code style="background:#f1f5f9; padding:2px 6px; border-radius:4px; font-size:12px;">{escape(v.path)}</code></td>
            <td><span style="margin-right:4px;">{src_icon}</span><strong>{escape(v.source)}</strong></td>
            <td>{user_badge}</td>
            <td>{meta_detail if meta_detail else '<span style="color:#94a3b8; font-size:12px;">—</span>'}</td>
        </tr>
        """

    content = f"""
    <div style="margin-bottom:25px;">
        <h2 style="font-family:'Space Grotesk',sans-serif; font-size:24px; font-weight:700; margin-bottom:6px;">🌐 Website Traffic & Sources</h2>
        <p style="color:var(--admin-muted, #64748b); font-size:14px;">Real-time tracking of visits to your website, including visitors who have not signed up.</p>
    </div>

    <!-- Website Visitor Cards -->
    <div class="section-grid" style="margin-bottom:30px;">
        <div class="card">
            <h3>🌐 Total Visits</h3>
            <p>{total_visits:,}</p>
            <small style="color:#64748b;">All page views recorded</small>
        </div>
        <div class="card">
            <h3>📅 Visits Today</h3>
            <p style="color:#2563eb;">{visits_today:,}</p>
            <small style="color:#64748b;">Unique today: {unique_visitors_today:,}</small>
        </div>
        <div class="card">
            <h3>👤 Unique Visitors</h3>
            <p>{unique_visitors_all:,}</p>
            <small style="color:#64748b;">Distinct browser sessions</small>
        </div>
        <div class="card">
            <h3>👁️ Guests (No Sign Up)</h3>
            <p style="color:#16a34a;">{guest_visits:,}</p>
            <small style="color:#64748b;">{guest_percent}% of all site visits</small>
        </div>
    </div>

    <!-- Google Analytics Interactive Live Report -->
    <div class="card" style="padding:20px; margin-bottom:30px;">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:15px; flex-wrap:wrap; gap:10px;">
            <div>
                <h3 style="font-size:17px; font-weight:700; display:flex; align-items:center; gap:8px;">
                    <span>📊</span> Google Analytics Live Interactive Report
                </h3>
                <small style="color:var(--admin-muted, #64748b);">Real-time visitor counts, traffic sources, and geographical charts powered by Google</small>
            </div>
            <a href="{escape(looker_view_url)}" target="_blank" rel="noopener noreferrer" style="font-size:12px; font-weight:700; color:var(--admin-ink, #09090b); background:var(--admin-amber, #ffc400); padding:7px 14px; border-radius:6px; text-decoration:none; display:inline-flex; align-items:center; gap:6px;">
                Open Fullscreen ↗
            </a>
        </div>
        <div style="position:relative; width:100%; height:620px; border-radius:8px; overflow:hidden; border:1px solid #e2e8f0; background:#f8fafc;">
            <iframe
                src="{escape(looker_embed_src)}"
                frameborder="0"
                style="border:0; width:100%; height:100%; display:block;"
                allowfullscreen
                sandbox="allow-storage-access-by-user-activation allow-scripts allow-same-origin allow-popups allow-popups-to-escape-sandbox">
            </iframe>
        </div>
    </div>

    <!-- Revenue & Sales Section -->
    <div style="margin-bottom:20px;">
        <h2 style="font-family:'Space Grotesk',sans-serif; font-size:20px; font-weight:700; margin-bottom:6px;">💳 Financial & Transaction Metrics</h2>
    </div>
    <div class="section-grid" style="margin-bottom:30px;">
        <div class="card"><h3>Total Revenue</h3><p>₦{total_revenue:,.2f}</p></div>
        <div class="card"><h3>Today's Sales</h3><p>₦{today_sales:,.2f}</p></div>
        <div class="card"><h3>Failed</h3><p>{failed}</p></div>
        <div class="card"><h3>Pending</h3><p>{pending}</p></div>
        <div class="card"><h3>Active Customers</h3><p>{active_customers}</p></div>
        <div class="card"><h3>Total Transactions</h3><p>{Transaction.query.count()}</p></div>
    </div>

    <!-- Quick Marketing Campaign Link Generator -->
    <div class="card" style="padding:22px; margin-bottom:30px; border-left:4px solid var(--admin-amber, #ffc400); background:#ffffff;">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:14px; flex-wrap:wrap; gap:10px;">
            <div>
                <h3 style="font-size:17px; font-weight:700; margin-bottom:4px; display:flex; align-items:center; gap:8px;">
                    <span>🔗</span> Tracked Campaign Links (1-Click Copy)
                </h3>
                <small style="color:var(--admin-muted, #64748b);">Share these links on social media and broadcasts to automatically track visitor sources and conversions.</small>
            </div>
        </div>

        <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap:14px; margin-bottom:8px;">
            <!-- WhatsApp -->
            <div style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:10px; padding:12px 14px; display:flex; flex-direction:column; gap:6px;">
                <span style="font-size:13px; font-weight:700; color:#0f172a;">💬 WhatsApp Broadcast / Status</span>
                <div style="display:flex; gap:8px; align-items:center;">
                    <input type="text" readonly value="{site_url}/?utm_source=whatsapp&utm_campaign=promo" id="link-wa" style="flex:1; background:#ffffff; border:1px solid #cbd5e1; border-radius:6px; padding:7px 10px; font-size:12px; font-family:monospace; color:#334155;">
                    <button type="button" onclick="copyTrackedLink('link-wa', this)" style="background:var(--admin-amber, #ffc400); color:#09090b; border:none; border-radius:6px; padding:7px 14px; font-size:12px; font-weight:700; cursor:pointer; white-space:nowrap;">📋 Copy</button>
                </div>
            </div>

            <!-- Instagram -->
            <div style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:10px; padding:12px 14px; display:flex; flex-direction:column; gap:6px;">
                <span style="font-size:13px; font-weight:700; color:#0f172a;">📷 Instagram Bio / Stories</span>
                <div style="display:flex; gap:8px; align-items:center;">
                    <input type="text" readonly value="{site_url}/?utm_source=instagram" id="link-ig" style="flex:1; background:#ffffff; border:1px solid #cbd5e1; border-radius:6px; padding:7px 10px; font-size:12px; font-family:monospace; color:#334155;">
                    <button type="button" onclick="copyTrackedLink('link-ig', this)" style="background:var(--admin-amber, #ffc400); color:#09090b; border:none; border-radius:6px; padding:7px 14px; font-size:12px; font-weight:700; cursor:pointer; white-space:nowrap;">📋 Copy</button>
                </div>
            </div>

            <!-- Facebook -->
            <div style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:10px; padding:12px 14px; display:flex; flex-direction:column; gap:6px;">
                <span style="font-size:13px; font-weight:700; color:#0f172a;">👥 Facebook Post / Ad</span>
                <div style="display:flex; gap:8px; align-items:center;">
                    <input type="text" readonly value="{site_url}/?utm_source=facebook" id="link-fb" style="flex:1; background:#ffffff; border:1px solid #cbd5e1; border-radius:6px; padding:7px 10px; font-size:12px; font-family:monospace; color:#334155;">
                    <button type="button" onclick="copyTrackedLink('link-fb', this)" style="background:var(--admin-amber, #ffc400); color:#09090b; border:none; border-radius:6px; padding:7px 14px; font-size:12px; font-weight:700; cursor:pointer; white-space:nowrap;">📋 Copy</button>
                </div>
            </div>

            <!-- X (Twitter) -->
            <div style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:10px; padding:12px 14px; display:flex; flex-direction:column; gap:6px;">
                <span style="font-size:13px; font-weight:700; color:#0f172a;">🐦 X (Twitter)</span>
                <div style="display:flex; gap:8px; align-items:center;">
                    <input type="text" readonly value="{site_url}/?utm_source=twitter" id="link-tw" style="flex:1; background:#ffffff; border:1px solid #cbd5e1; border-radius:6px; padding:7px 10px; font-size:12px; font-family:monospace; color:#334155;">
                    <button type="button" onclick="copyTrackedLink('link-tw', this)" style="background:var(--admin-amber, #ffc400); color:#09090b; border:none; border-radius:6px; padding:7px 14px; font-size:12px; font-weight:700; cursor:pointer; white-space:nowrap;">📋 Copy</button>
                </div>
            </div>

            <!-- TikTok -->
            <div style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:10px; padding:12px 14px; display:flex; flex-direction:column; gap:6px;">
                <span style="font-size:13px; font-weight:700; color:#0f172a;">🎵 TikTok Bio</span>
                <div style="display:flex; gap:8px; align-items:center;">
                    <input type="text" readonly value="{site_url}/?utm_source=tiktok" id="link-tt" style="flex:1; background:#ffffff; border:1px solid #cbd5e1; border-radius:6px; padding:7px 10px; font-size:12px; font-family:monospace; color:#334155;">
                    <button type="button" onclick="copyTrackedLink('link-tt', this)" style="background:var(--admin-amber, #ffc400); color:#09090b; border:none; border-radius:6px; padding:7px 14px; font-size:12px; font-weight:700; cursor:pointer; white-space:nowrap;">📋 Copy</button>
                </div>
            </div>

            <!-- Custom Campaign Generator -->
            <div style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:10px; padding:12px 14px; display:flex; flex-direction:column; gap:6px;">
                <span style="font-size:13px; font-weight:700; color:#0f172a;">🎯 Custom Campaign Tag Builder</span>
                <div style="display:flex; gap:8px; align-items:center;">
                    <input type="text" placeholder="Type tag (e.g. weekend_promo)" id="custom-campaign-input" oninput="buildCustomLink()" style="flex:1; background:#ffffff; border:1px solid #cbd5e1; border-radius:6px; padding:7px 10px; font-size:12px; color:#334155;">
                    <input type="hidden" id="link-custom" value="{site_url}/?utm_source=whatsapp&utm_campaign=promo">
                    <button type="button" id="btn-custom-copy" onclick="copyCustomLink(this)" style="background:var(--admin-amber, #ffc400); color:#09090b; border:none; border-radius:6px; padding:7px 14px; font-size:12px; font-weight:700; cursor:pointer; white-space:nowrap;">📋 Copy</button>
                </div>
            </div>
        </div>
    </div>

    <script>
    function copyTrackedLink(inputId, btn) {{
        var copyText = document.getElementById(inputId);
        if (!copyText) return;
        copyText.select();
        copyText.setSelectionRange(0, 99999);
        navigator.clipboard.writeText(copyText.value).then(function() {{
            var oldText = btn.innerText;
            btn.innerText = "✓ Copied!";
            btn.style.background = "#16a34a";
            btn.style.color = "#ffffff";
            setTimeout(function() {{
                btn.innerText = oldText;
                btn.style.background = "var(--admin-amber, #ffc400)";
                btn.style.color = "#09090b";
            }}, 2000);
        }});
    }}

    function buildCustomLink() {{
        var input = document.getElementById('custom-campaign-input');
        var val = (input ? input.value : '').trim().toLowerCase().replace(/[^a-z0-9_-]/g, '_');
        var base = '{site_url}/?utm_source=whatsapp&utm_campaign=' + (val || 'promo');
        document.getElementById('link-custom').value = base;
    }}

    function copyCustomLink(btn) {{
        buildCustomLink();
        var link = document.getElementById('link-custom').value;
        navigator.clipboard.writeText(link).then(function() {{
            var oldText = btn.innerText;
            btn.innerText = "✓ Copied!";
            btn.style.background = "#16a34a";
            btn.style.color = "#ffffff";
            setTimeout(function() {{
                btn.innerText = oldText;
                btn.style.background = "var(--admin-amber, #ffc400)";
                btn.style.color = "#09090b";
            }}, 2000);
        }});
    }}
    </script>

    <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap:20px; margin-bottom:30px;">
        <!-- Traffic Sources Breakdown -->
        <div class="card" style="padding:20px;">
            <h3 style="margin-bottom:15px; font-size:16px;">📊 Top Traffic Sources</h3>
            <table>
                <thead>
                    <tr><th>Source</th><th>Visits</th><th>Share</th></tr>
                </thead>
                <tbody>{source_rows if source_rows else '<tr><td colspan="3" style="text-align:center; color:#94a3b8;">No traffic source data yet</td></tr>'}</tbody>
            </table>
        </div>

        <!-- Customer Value Tracker -->
        <div class="card" style="padding:20px;">
            <h3 style="margin-bottom:15px; font-size:16px;">📈 Top Customer Value Tracker</h3>
            <table>
                <thead><tr><th>Customer</th><th>Total Spent</th></tr></thead>
                <tbody>{customer_rows if customer_rows else '<tr><td colspan="2" style="text-align:center; color:#94a3b8;">No customer analytics yet</td></tr>'}</tbody>
            </table>
        </div>
    </div>

    <!-- Recent Visits Table -->
    <div class="card" style="padding:20px;">
        <h3 style="margin-bottom:15px; font-size:16px;">🕒 Recent Website Activity (Last 15 Visits)</h3>
        <table>
            <thead>
                <tr>
                    <th>Time</th>
                    <th>Page</th>
                    <th>Source</th>
                    <th>Visitor Type</th>
                    <th>Referrer / Campaign</th>
                </tr>
            </thead>
            <tbody>{recent_visit_rows if recent_visit_rows else '<tr><td colspan="5" style="text-align:center; color:#94a3b8;">No website visits recorded yet</td></tr>'}</tbody>
        </table>
    </div>
    """
    return render_template_string(ADMIN_BASE_TEMPLATE, body_content=content, active_page="analytics")


@app.route("/admin/providers")
def admin_providers():
    auth_error = require_admin_auth()
    if auth_error:
        return auth_error

    provider_rows = ""
    for service_type, count, total_amount in (
        db.session.query(Transaction.type, func.count(Transaction.id).label("count"), func.sum(Transaction.amount).label("total_amount"))
        .group_by(Transaction.type)
        .order_by(func.count(Transaction.id).desc())
        .all()
    ):
        provider_rows += f"""
        <tr>
            <td>{escape(service_type)}</td>
            <td>{count}</td>
            <td>₦{Decimal(total_amount or 0):,.2f}</td>
            <td>Healthy</td>
        </tr>
        """

    content = f"""
    <div class="section-grid">
        <div class="card"><h3>Provider Health</h3><p>Healthy</p></div>
        <div class="card"><h3>Successful Requests</h3><p>{Transaction.query.filter_by(status='SUCCESS').count()}</p></div>
        <div class="card"><h3>Failed Requests</h3><p>{Transaction.query.filter_by(status='FAILED').count()}</p></div>
        <div class="card"><h3>Pending Requests</h3><p>{Transaction.query.filter_by(status='PENDING').count()}</p></div>
    </div>
    <h2 style="margin-bottom:15px;">🔌 Provider / API Monitor</h2>
    <table>
        <thead><tr><th>Provider</th><th>Requests</th><th>Volume</th><th>Status</th></tr></thead>
        <tbody>{provider_rows if provider_rows else '<tr><td colspan="4" style="text-align:center;">No provider activity yet</td></tr>'}</tbody>
    </table>
    """
    return render_template_string(ADMIN_BASE_TEMPLATE, body_content=content, active_page="providers")


@app.route("/admin/pricing", methods=["GET", "POST"])
def admin_pricing():
    auth_error = require_admin_auth()
    if auth_error:
        return auth_error

    pricing_services = [
        ("DATA_MTN", "MTN Data", "🟡"),
        ("DATA_AIRTEL", "Airtel Data", "🔴"),
        ("DATA_GLO", "Glo Data", "🟢"),
        ("DATA_9MOBILE", "9mobile Data", "🟢"),
        ("CABLE_DSTV", "DStv", "📺"),
        ("CABLE_GOTV", "GOtv", "📺"),
        ("CABLE_STARTIMES", "StarTimes", "📺"),
        ("EDU", "Exam PINs", "🎓"),
    ]
    service_keys = [s[0] for s in pricing_services]
    service = request.args.get("service", "DATA_MTN").upper()
    if service not in service_keys:
        service = "DATA_MTN"

    if service.startswith("DATA_"):
        network = service.split("_")[1]
        db_service = service
        markup_key = service
        raw_plans = fetch_data_variations(network)
        plan_items = [
            {
                "name": p.get("name", "Data Plan"),
                "code": str(p.get("variation_code", "")),
                "plan_id": str(p.get("plan_id") or str(p.get("variation_code", "")).split(":")[-1]),
                "cost": Decimal(str(p.get("variation_amount", 0))),
            }
            for p in raw_plans
        ]
    elif service.startswith("CABLE_"):
        provider_name = service.split("_")[1]
        db_service = "CABLE"
        markup_key = "CABLE"
        raw_plans = fetch_cable_plans(provider_name)
        plan_items = [
            {
                "name": p.get("name", "Cable Plan"),
                "code": str(p.get("code", "")),
                "plan_id": str(p.get("plan_id") or str(p.get("code", "")).split(":")[-1]),
                "cost": Decimal(str(p.get("amount", 0))),
            }
            for p in raw_plans
        ]
    else:  # EDU
        db_service = "EDU"
        markup_key = "EDU"
        raw_plans = fetch_education_packages()
        plan_items = [
            {
                "name": p.get("name", "Exam PIN"),
                "code": str(p.get("code", "")),
                "plan_id": str(p.get("plan_id") or str(p.get("code", "")).split(":")[-1]),
                "cost": Decimal(str(p.get("amount", 0))),
            }
            for p in raw_plans
        ]

    if request.method == "POST":
        validate_csrf_token()
        action = request.form.get("action", "save")
        submitted_service = request.form.get("service", service)
        submitted_db_service = request.form.get("db_service", db_service)

        if action == "reset_all":
            overrides = PlanPriceOverride.query.filter_by(service_type=submitted_db_service).all()
            for ovr in overrides:
                ovr.custom_cost = None
                ovr.custom_price = None
            db.session.commit()
            try:
                from services.deal_service import sync_daily_deal_price
                sync_daily_deal_price()
            except Exception:
                pass
            record_admin_audit(ADMIN_USERNAME, "pricing_override_reset", True, f"Reset custom cost prices for {submitted_service} to auto API baseline")
            return redirect(url_for("admin_pricing", service=submitted_service, reset=1))

        hash_list = request.form.getlist("plan_hashes")
        for h in hash_list:
            p_code = request.form.get(f"code_{h}")
            p_name = request.form.get(f"name_{h}")
            cost_val = request.form.get(f"cost_{h}", "").strip()
            is_active = f"active_{h}" in request.form

            custom_cost = None
            if cost_val:
                try:
                    c = Decimal(cost_val).quantize(Decimal("0.01"))
                    if c > 0:
                        custom_cost = c
                except (InvalidOperation, ValueError):
                    custom_cost = None

            override = PlanPriceOverride.query.filter_by(service_type=submitted_db_service, plan_code=p_code).first()
            if not override:
                if custom_cost is not None or not is_active:
                    override = PlanPriceOverride(
                        service_type=submitted_db_service,
                        plan_code=p_code,
                        plan_name=p_name,
                        custom_cost=custom_cost,
                        custom_price=None,
                        is_active=is_active,
                    )
                    db.session.add(override)
            else:
                override.plan_name = p_name
                override.custom_cost = custom_cost
                override.custom_price = None
                override.is_active = is_active

        db.session.commit()
        try:
            from services.deal_service import sync_daily_deal_price
            sync_daily_deal_price()
        except Exception:
            pass
        record_admin_audit(ADMIN_USERNAME, "pricing_override_save", True, f"Saved custom cost prices for {submitted_service}")
        return redirect(url_for("admin_pricing", service=submitted_service, saved=1))

    csrf_token = get_csrf_token()
    existing_overrides = {
        row.plan_code: row
        for row in PlanPriceOverride.query.filter_by(service_type=db_service).all()
    }
    markup_setting = ServiceMarkup.query.filter_by(service_type=markup_key).first()
    is_data_pricing = db_service.startswith("DATA_")
    default_markup_pct = Decimal(str(markup_setting.markup_amount)) if markup_setting else Decimal("0.00")
    if is_data_pricing:
        tier_values = {
            "tier_1_pct": Decimal(str(getattr(markup_setting, "tier_1_pct", Decimal("5.00")) if markup_setting else "5.00")),
            "tier_2_pct": Decimal(str(getattr(markup_setting, "tier_2_pct", Decimal("3.00")) if markup_setting else "3.00")),
            "tier_3_pct": Decimal(str(getattr(markup_setting, "tier_3_pct", Decimal("2.00")) if markup_setting else "2.00")),
            "tier_4_pct": Decimal(str(getattr(markup_setting, "tier_4_pct", Decimal("1.00")) if markup_setting else "1.00")),
            "max_markup": Decimal(str(getattr(markup_setting, "max_markup", Decimal("1000.00")) if markup_setting else "1000.00")),
        }
        markup_label = (
            f"Tiered ({tier_values['tier_1_pct']:g}% / "
            f"{tier_values['tier_2_pct']:g}% / "
            f"{tier_values['tier_3_pct']:g}% / "
            f"{tier_values['tier_4_pct']:g}%, "
            f"cap ₦{tier_values['max_markup']:,.2f})"
        )
        markup_summary = f"Tiered · max ₦{tier_values['max_markup']:,.2f}"
    else:
        tier_values = {}
        markup_label = f"{default_markup_pct}%"
        markup_summary = f"+{default_markup_pct}%"

    saved_banner = ""
    if request.args.get("saved"):
        saved_banner = '<div style="background:#dcfce7; border:1px solid #86efac; color:#166534; padding:12px 16px; border-radius:10px; margin-bottom:20px; font-weight:600;">✓ Plan cost prices updated successfully. Selling prices have been recalculated automatically.</div>'
    elif request.args.get("reset"):
        saved_banner = '<div style="background:#fef3c7; border:1px solid #fde047; color:#854d0e; padding:12px 16px; border-radius:10px; margin-bottom:20px; font-weight:600;">ℹ All manual cost prices for this tab have been reset to the SwiftBills API wholesale cost.</div>'

    # Build navigation tabs
    tab_html = '<div style="display:flex; flex-wrap:wrap; gap:8px; margin-bottom:24px;">'
    for s_key, s_label, s_icon in pricing_services:
        is_active = (s_key == service)
        bg = "var(--admin-ink)" if is_active else "#ffffff"
        fg = "var(--admin-amber)" if is_active else "var(--admin-ink)"
        border = "var(--admin-ink)" if is_active else "var(--admin-border)"
        tab_html += f"""
        <a href="/admin/pricing?service={escape(s_key)}" style="
            display:inline-flex; align-items:center; gap:8px; padding:10px 16px; border-radius:10px;
            font-size:13px; font-weight:600; text-decoration:none; background:{bg}; color:{fg}; border:1px solid {border};
            box-shadow: 0 1px 2px rgba(0,0,0,0.05); transition: all 0.15s ease;
        ">
            <span>{s_icon}</span>
            <span>{escape(s_label)}</span>
        </a>
        """
    tab_html += '</div>'

    # Build plan table rows
    rows_html = ""
    import hashlib
    custom_cost_count = 0
    disabled_count = 0

    for item in plan_items:
        code = item["code"]
        name = item["name"]
        plan_id = str(item.get("plan_id", ""))
        api_cost = item["cost"]

        h = hashlib.md5(code.encode("utf-8")).hexdigest()[:12]
        ovr = existing_overrides.get(code)
        custom_cost = ovr.custom_cost if (ovr and ovr.custom_cost is not None and ovr.custom_cost > 0) else None
        is_active = ovr.is_active if ovr else True

        effective_cost = custom_cost if custom_cost is not None else api_cost
        if is_data_pricing:
            auto_markup = get_markup(db_service, effective_cost)
        else:
            auto_markup = (effective_cost * default_markup_pct / Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        selling_price = (effective_cost + auto_markup).quantize(Decimal("0.01"))

        margin = selling_price - effective_cost
        margin_pct = ((margin / effective_cost) * 100).quantize(Decimal("0.1")) if effective_cost > 0 else Decimal("0.0")

        if margin > 0:
            margin_text = f"+₦{margin:,.2f} ({margin_pct}%)"
            margin_color = "#16a34a"
            margin_bg = "#dcfce7"
        else:
            margin_text = "₦0.00 (0.0%)"
            margin_color = "#64748b"
            margin_bg = "#f1f5f9"

        cost_input_val = f"{custom_cost:.2f}" if custom_cost is not None else ""

        if custom_cost is not None:
            custom_cost_count += 1
            row_badge = '<span style="font-size:10px; font-weight:700; color:#7c3aed; background:#ede9fe; padding:2px 6px; border-radius:999px;">CUSTOM COST</span>'
        else:
            row_badge = '<span style="font-size:10px; font-weight:700; color:#64748b; background:#f1f5f9; padding:2px 6px; border-radius:999px;">API COST</span>'

        if not is_active:
            disabled_count += 1
            row_opacity = "opacity:0.5;"
        else:
            row_opacity = ""

        checked_attr = "checked" if is_active else ""

        rows_html += f"""
        <tr class="pricing-row" style="{row_opacity}" data-name="{escape(name.lower())}" data-code="{escape(code.lower())}" data-id="{escape(plan_id.lower())}">
            <td style="text-align:center; width:50px;">
                <input type="hidden" name="plan_hashes" value="{h}">
                <input type="hidden" name="code_{h}" value="{escape(code)}">
                <input type="hidden" name="name_{h}" value="{escape(name)}">
                <input type="checkbox" name="active_{h}" value="1" {checked_attr} style="width:18px; height:18px; cursor:pointer;" title="Toggle plan active/disabled">
            </td>
            <td style="text-align:center; width:80px;">
                <span style="font-family:monospace; font-size:13px; font-weight:800; color:#1e293b; background:#f1f5f9; border:1px solid #cbd5e1; padding:3px 8px; border-radius:6px;">#{escape(plan_id)}</span>
            </td>
            <td>
                <div style="font-weight:600; color:var(--admin-ink); margin-bottom:2px;">{escape(name)}</div>
                <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
                    <code style="font-size:11px; color:#64748b; background:#f1f5f9; padding:1px 5px; border-radius:4px;">{escape(code)}</code>
                    {row_badge}
                </div>
            </td>
            <td style="font-weight:600; color:#64748b; width:130px;">
                <div style="font-size:13px; color:#1e293b;">₦{api_cost:,.2f}</div>
                <small style="font-size:10px; color:#94a3b8;">SwiftBills API</small>
            </td>
            <td style="width:170px;">
                <div style="position:relative;">
                    <span style="position:absolute; left:9px; top:50%; transform:translateY(-50%); color:#94a3b8; font-weight:600; font-size:12px;">₦</span>
                    <input type="number" step="0.01" min="0" name="cost_{h}" id="cost_{h}"
                           value="{cost_input_val}"
                           placeholder="API (₦{api_cost:,.2f})"
                           data-api="{api_cost}"
                           data-markup="{default_markup_pct}"
                           data-tier-1="{tier_values.get("tier_1_pct", default_markup_pct)}"
                           data-tier-2="{tier_values.get("tier_2_pct", default_markup_pct)}"
                           data-tier-3="{tier_values.get("tier_3_pct", default_markup_pct)}"
                           data-tier-4="{tier_values.get("tier_4_pct", default_markup_pct)}"
                           data-markup-cap="{tier_values.get("max_markup", Decimal("1000.00") if is_data_pricing else Decimal("0.00"))}"
                           data-tiered="{str(is_data_pricing).lower()}"
                           oninput="updateRowMargin('{h}')"
                           style="width:100%; padding:7px 7px 7px 22px; border:1px solid #cbd5e1; border-radius:8px; font-weight:600; font-size:13px; outline:none; transition:border 0.15s;"
                           onfocus="this.style.borderColor='var(--admin-amber)';"
                           onblur="this.style.borderColor='#cbd5e1';">
                </div>
            </td>
            <td style="width:170px;">
                <div id="selling_{h}" style="font-weight:700; color:var(--admin-ink); font-size:14px;">₦{selling_price:,.2f}</div>
                <small style="color:#64748b; font-size:11px;">Cost + {markup_label}</small>
            </td>
            <td style="width:140px;">
                <span id="margin_{h}" style="font-size:12px; font-weight:700; padding:4px 8px; border-radius:6px; color:{margin_color}; background:{margin_bg};">
                    {margin_text}
                </span>
            </td>
        </tr>
        """

    content = f"""
    <div style="display:flex; justify-content:space-between; align-items:flex-start; margin-bottom:20px;">
        <div>
            <h1 style="font-size:24px; font-weight:700; margin-bottom:4px;">Plan Cost &amp; Auto-Pricing</h1>
            <p style="color:var(--admin-muted); font-size:14px;">
                Update your actual <b>Cost Price</b> below. Your configured markup (<b>{markup_label}</b>) is automatically added to it to determine customer selling prices.
            </p>
        </div>
        <div style="display:flex; gap:10px;">
            <a href="/admin/settings" class="btn" style="background:#ffffff; border:1px solid var(--admin-border); padding:8px 14px; border-radius:8px; font-size:13px; font-weight:600; text-decoration:none; color:var(--admin-ink);">
                ⚙️ Change Markup Rules
            </a>
        </div>
    </div>

    {saved_banner}
    {tab_html}

    <!-- Summary & Filter Bar -->
    <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; background:#ffffff; padding:16px 20px; border-radius:12px; border:1px solid var(--admin-border); margin-bottom:20px; box-shadow:0 1px 3px rgba(0,0,0,0.03);">
        <div style="display:flex; align-items:center; gap:20px; flex-wrap:wrap;">
            <div>
                <span style="font-size:12px; color:#64748b; font-weight:600; text-transform:uppercase;">Catalog Size</span>
                <div style="font-size:18px; font-weight:700;">{len(plan_items)} plans</div>
            </div>
            <div style="border-left:1px solid #e2e8f0; padding-left:20px;">
                <span style="font-size:12px; color:#64748b; font-weight:600; text-transform:uppercase;">Custom Costs Set</span>
                <div style="font-size:18px; font-weight:700; color:#7c3aed;">{custom_cost_count} plans</div>
            </div>
            <div style="border-left:1px solid #e2e8f0; padding-left:20px;">
                <span style="font-size:12px; color:#64748b; font-weight:600; text-transform:uppercase;">Markup Added</span>
                <div style="font-size:18px; font-weight:700; color:#16a34a;">{markup_summary}</div>
            </div>
        </div>

        <div style="flex:1; max-width:360px; min-width:220px;">
            <input type="text" id="pricingSearch" onkeyup="filterPricingTable()" placeholder="🔍 Search by SwiftBills Plan ID (e.g. 125) or name..." style="width:100%; padding:9px 12px; border:1px solid #cbd5e1; border-radius:8px; font-size:13px; outline:none;">
        </div>
    </div>

    <!-- Pricing Form -->
    <form method="POST" action="/admin/pricing">
        <input type="hidden" name="csrf_token" value="{escape(csrf_token)}">
        <input type="hidden" name="service" value="{escape(service)}">
        <input type="hidden" name="db_service" value="{escape(db_service)}">

        <div style="background:#ffffff; border-radius:12px; border:1px solid var(--admin-border); overflow:hidden; box-shadow:0 1px 3px rgba(0,0,0,0.03); margin-bottom:24px;">
            <table style="width:100%; border-collapse:collapse; text-align:left;">
                <thead>
                    <tr style="background:#f8fafc; border-bottom:1px solid #e2e8f0; font-size:12px; font-weight:700; color:#475569; text-transform:uppercase; letter-spacing:0.5px;">
                        <th style="padding:12px 14px; text-align:center;">Active</th>
                        <th style="padding:12px 14px; text-align:center; width:80px;">ID</th>
                        <th style="padding:12px 16px;">Plan Details</th>
                        <th style="padding:12px 16px;">API Cost</th>
                        <th style="padding:12px 16px;">My Cost Price</th>
                        <th style="padding:12px 16px;">Selling Price (Auto +{markup_label})</th>
                        <th style="padding:12px 16px;">Profit Margin</th>
                    </tr>
                </thead>
                <tbody id="pricingTableBody">
                    {rows_html if rows_html else '<tr><td colspan="7" style="padding:30px; text-align:center; color:#64748b;">No plans found for this service. Check provider credentials.</td></tr>'}
                </tbody>
            </table>
        </div>

        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; padding:12px 0 40px;">
            <div style="color:#64748b; font-size:13px; max-width:650px;">
                💡 <b>How it works:</b>
                <br>• <b>ID</b> displays the SwiftBills plan ID (e.g. #125) for direct reference with reseller community price updates.
                <br>• <b>API Cost</b> is displayed from SwiftBills for your reference.
                <br>• Just type your actual <b>Cost Price</b> into the box.
                <br>• The <b>Selling Price</b> and <b>Profit Margin</b> calculate automatically using your {markup_label} markup.
                <br>• Leaving a cost box empty automatically uses the API Cost.
            </div>
            <div style="display:flex; gap:10px;">
                <button type="submit" name="action" value="reset_all" onclick="return confirm('Reset all custom cost prices in this tab back to the SwiftBills API cost?');" style="padding:10px 18px; border-radius:8px; border:1px solid #cbd5e1; background:#ffffff; color:#64748b; font-weight:600; font-size:13px; cursor:pointer;">
                    🔄 Reset Tab to API Cost
                </button>
                <button type="submit" name="action" value="save" style="padding:10px 22px; border-radius:8px; border:none; background:var(--admin-amber); color:var(--admin-ink); font-weight:700; font-size:14px; cursor:pointer; box-shadow:0 2px 4px rgba(0,0,0,0.1);">
                    💾 Save Cost Prices
                </button>
            </div>
        </div>
    </form>

    <script>
    function updateRowMargin(hash) {{
        var costInput = document.getElementById('cost_' + hash);
        var sellingDiv = document.getElementById('selling_' + hash);
        var badge = document.getElementById('margin_' + hash);
        if (!costInput || !sellingDiv || !badge) return;

        var apiCost = parseFloat(costInput.dataset.api) || 0;
        var markupPct = parseFloat(costInput.dataset.markup) || 0;

        var enteredCost = parseFloat(costInput.value);
        var effectiveCost = (!isNaN(enteredCost) && enteredCost > 0) ? enteredCost : apiCost;

        var rawMarkup;
        var isTiered = costInput.dataset.tiered === "true";
        if (isTiered) {{
            var tierPct = effectiveCost < 5000
                ? (parseFloat(costInput.dataset.tier1) || 0)
                : effectiveCost < 20000
                    ? (parseFloat(costInput.dataset.tier2) || 0)
                    : effectiveCost < 50000
                        ? (parseFloat(costInput.dataset.tier3) || 0)
                        : (parseFloat(costInput.dataset.tier4) || 0);
            var markupCap = parseFloat(costInput.dataset.markupCap) || 0;
            rawMarkup = Math.round(effectiveCost + Math.min(effectiveCost * tierPct / 100, markupCap)) - effectiveCost;
        }} else {{
            rawMarkup = Math.round(effectiveCost * markupPct / 100);
        }}
        var sellingPrice = effectiveCost + rawMarkup;
        var margin = sellingPrice - effectiveCost;
        var pct = effectiveCost > 0 ? ((margin / effectiveCost) * 100).toFixed(1) : "0.0";

        sellingDiv.innerText = "₦" + sellingPrice.toLocaleString('en-US', {{minimumFractionDigits: 2, maximumFractionDigits: 2}});

        if (margin > 0) {{
            badge.innerText = "+₦" + margin.toFixed(2) + " (" + pct + "%)";
            badge.style.color = "#16a34a";
            badge.style.background = "#dcfce7";
        }} else {{
            badge.innerText = "₦0.00 (0.0%)";
            badge.style.color = "#64748b";
            badge.style.background = "#f1f5f9";
        }}
    }}

    function filterPricingTable() {{
        var q = document.getElementById('pricingSearch').value.toLowerCase().trim();
        var rows = document.querySelectorAll('.pricing-row');
        rows.forEach(function(row) {{
            var name = row.getAttribute('data-name') || '';
            var code = row.getAttribute('data-code') || '';
            var id = row.getAttribute('data-id') || '';
            if (name.indexOf(q) > -1 || code.indexOf(q) > -1 || id.indexOf(q) > -1) {{
                row.style.display = '';
            }} else {{
                row.style.display = 'none';
            }}
        }});
    }}
    </script>
    """
    return render_template_string(ADMIN_BASE_TEMPLATE, body_content=content, active_page="pricing")



@app.route("/admin/support")
def admin_support():
    auth_error = require_admin_auth()
    if auth_error:
        return auth_error

    csrf_token = get_csrf_token()
    status_filter = request.args.get("status", "ALL").strip().upper()
    search_query = request.args.get("q", "").strip()
    flash_msg = request.args.get("msg", "").strip()

    # Query metrics
    total_count = SupportTicket.query.count()
    open_count = SupportTicket.query.filter_by(status="OPEN").count()
    in_progress_count = SupportTicket.query.filter_by(status="IN_PROGRESS").count()
    resolved_count = SupportTicket.query.filter_by(status="RESOLVED").count()
    query = SupportTicket.query
    if status_filter in ["OPEN", "IN_PROGRESS", "RESOLVED"]:
        query = query.filter_by(status=status_filter)
    if search_query:
        search_pattern = f"%{search_query}%"
        query = query.filter(
            or_(
                SupportTicket.ticket_code.ilike(search_pattern),
                SupportTicket.customer_phone.ilike(search_pattern),
                SupportTicket.reference.ilike(search_pattern),
                SupportTicket.recipient.ilike(search_pattern),
                SupportTicket.description.ilike(search_pattern),
                SupportTicket.category.ilike(search_pattern),
            )
        )

    tickets = query.order_by(SupportTicket.created_at.desc()).limit(50).all()

    ticket_cards = ""
    for tkt in tickets:
        status_bg = "#fef3c7"
        status_color = "#b45309"
        status_border = "#fde68a"
        if tkt.status == "IN_PROGRESS":
            status_bg = "#e0f2fe"
            status_color = "#0369a1"
            status_border = "#bae6fd"
        elif tkt.status == "RESOLVED":
            status_bg = "#dcfce7"
            status_color = "#15803d"
            status_border = "#bbf7d0"

        # Customer account info
        user_info = "Guest / Unlinked"
        if tkt.user:
            user_info = f"{escape(tkt.user.name or 'User')} (Bal: ₦{tkt.user.wallet_balance:,.2f})"

        # Clean history notes rendering
        notes_html = ""
        if tkt.admin_notes:
            notes_lines = tkt.admin_notes.strip().split("\n\n")
            rendered_notes = "".join(
                f'<div style="background:#f8fafc; border-left:3px solid #0284c7; padding:6px 10px; margin-top:6px; border-radius:4px; font-size:12px; color:#334155;">{escape(note)}</div>'
                for note in notes_lines if note.strip()
            )
            notes_html = f"""
            <div style="margin-top:12px; border-top:1px dashed #e2e8f0; padding-top:10px;">
                <div style="font-size:11px; font-weight:700; color:#64748b; text-transform:uppercase;">Communication & Resolution History:</div>
                {rendered_notes}
            </div>
            """

        action_forms = ""
        if tkt.status != "RESOLVED":
            action_forms = f"""
            <div style="margin-top:14px; background:#fafafa; border:1px solid #e5e7eb; border-radius:8px; padding:12px;">
                <form method="POST" action="/admin/support/reply/{escape(tkt.ticket_code)}" style="display:flex; flex-direction:column; gap:8px;">
                    <input type="hidden" name="csrf_token" value="{escape(csrf_token)}">
                    <label style="font-size:12px; font-weight:700; color:#1f2937;">Send Official WhatsApp Response:</label>
                    <textarea name="reply_text" rows="2" placeholder="Type reply here... It lands directly in customer's WhatsApp chat" required style="width:100%; border:1px solid #d1d5db; border-radius:6px; padding:8px 10px; font-size:13px; font-family:inherit; resize:vertical;"></textarea>
                    <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
                        <button type="submit" style="background:#16a34a; color:#fff; border:none; padding:8px 14px; border-radius:6px; font-weight:600; font-size:12px; cursor:pointer;">
                            💬 Send to WhatsApp ↗
                        </button>
                    </div>
                </form>
                <div style="margin-top:10px; padding-top:8px; border-top:1px solid #f3f4f6; display:flex; justify-content:flex-end;">
                    <form method="POST" action="/admin/support/resolve/{escape(tkt.ticket_code)}">
                        <input type="hidden" name="csrf_token" value="{escape(csrf_token)}">
                        <button type="submit" onclick="return confirm('Resolve ticket and resume automated AI for this user?');" style="background:#0f172a; color:#f8fafc; border:1px solid #334155; padding:6px 12px; border-radius:6px; font-weight:600; font-size:12px; cursor:pointer;">
                            ✓ Mark Resolved & Resume AI
                        </button>
                    </form>
                </div>
            </div>
            """
        else:
            action_forms = f"""
            <div style="margin-top:12px; display:flex; align-items:center; justify-content:space-between; background:#f0fdf4; border:1px solid #bbf7d0; padding:8px 12px; border-radius:6px; font-size:12px; color:#166534;">
                <span><b>✓ Case Closed:</b> Resolved on {escape(format_admin_datetime(tkt.resolved_at))}</span>
                <span style="font-weight:700;">AI Bot Active</span>
            </div>
            """

        ticket_cards += f"""
        <div style="background:#ffffff; border:1px solid #e2e8f0; border-radius:10px; padding:16px; margin-bottom:16px; box-shadow:0 1px 3px rgba(0,0,0,0.03);">
            <div style="display:flex; justify-content:space-between; align-items:flex-start; flex-wrap:wrap; gap:10px; margin-bottom:10px;">
                <div>
                    <span style="font-family:'Space Grotesk',monospace; font-weight:700; font-size:15px; color:#0f172a;">{escape(tkt.ticket_code)}</span>
                    <span style="display:inline-block; margin-left:8px; padding:2px 8px; border-radius:4px; font-size:11px; font-weight:700; background:{status_bg}; color:{status_color}; border:1px solid {status_border};">{escape(tkt.status)}</span>
                    <div style="font-size:12px; color:#64748b; margin-top:2px;">Submitted: {escape(format_admin_datetime(tkt.created_at))}</div>
                </div>
                <div style="text-align:right;">
                    <div style="font-size:13px; font-weight:700; color:#0f172a;">📱 {escape(tkt.customer_phone)}</div>
                    <div style="font-size:11px; color:#64748b;">{user_info}</div>
                </div>
            </div>

            <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(180px, 1fr)); gap:10px; background:#f8fafc; border:1px solid #e2e8f0; border-radius:6px; padding:10px 12px; font-size:12px; margin-bottom:12px;">
                <div><b>Service:</b> <span style="text-transform:uppercase;">{escape(tkt.service_type or 'VTU')}</span></div>
                <div><b>Category:</b> {escape(tkt.category or 'Dispute')}</div>
                <div><b>Reference:</b> <code>{escape(tkt.reference or 'None')}</code></div>
                <div><b>Target / Recipient:</b> <code>{escape(tkt.recipient or 'None')}</code></div>
            </div>

            <div style="font-size:13px; color:#1e293b; line-height:1.5; background:#fff; border:1px solid #e5e7eb; border-radius:6px; padding:10px 12px;">
                <b>Customer Complaint:</b><br>
                {escape(tkt.description)}
            </div>

            {notes_html}
            {action_forms}
        </div>
        """

    flash_banner = ""
    if flash_msg:
        flash_banner = f"""
        <div style="background:#dcfce7; border:1px solid #86efac; color:#15803d; padding:12px 16px; border-radius:8px; margin-bottom:16px; font-size:13px; font-weight:600; display:flex; align-items:center; gap:8px;">
            <span>✓</span> {escape(flash_msg)}
        </div>
        """

    content = f"""
    {flash_banner}
    <div style="background: #0f172a; border: 1px solid #1e293b; border-radius: 12px; padding: 14px 18px; margin-bottom: 20px; display: flex; align-items: center; justify-content: space-between; gap: 16px; flex-wrap: wrap;">
        <div style="display: flex; align-items: center; gap: 12px;">
            <span style="font-size: 26px;">🛡️</span>
            <div>
                <div style="font-weight: 700; color: #f8fafc; font-size: 14px;">Official WhatsApp Support Desk Relay</div>
                <div style="color: #94a3b8; font-size: 12px;">Replies sent here are delivered straight to the user's WhatsApp from the official business line. Your personal phone number is never exposed.</div>
            </div>
        </div>
        <div>
            <span style="background: rgba(16, 185, 129, 0.15); color: #10b981; border: 1px solid rgba(16, 185, 129, 0.3); padding: 4px 10px; border-radius: 6px; font-size: 11px; font-weight: 700;">● Cloud API Active</span>
        </div>
    </div>

    <div class="section-grid" style="margin-bottom:20px;">
        <div class="card"><h3>Total Tickets</h3><p>{total_count}</p></div>
        <div class="card" style="border-top:3px solid #f59e0b;"><h3>Open / Action Required</h3><p style="color:#d97706;">{open_count}</p></div>
        <div class="card" style="border-top:3px solid #0284c7;"><h3>In Progress</h3><p style="color:#0284c7;">{in_progress_count}</p></div>
        <div class="card" style="border-top:3px solid #10b981;"><h3>Resolved</h3><p style="color:#10b981;">{resolved_count}</p></div>
    </div>

    <div style="display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap; margin-bottom:16px;">
        <div style="display:flex; gap:6px; flex-wrap:wrap;">
            <a href="/admin/support?status=ALL" style="padding:6px 12px; border-radius:6px; font-size:12px; font-weight:700; text-decoration:none; background:{'#0f172a' if status_filter == 'ALL' else '#f1f5f9'}; color:{'#fff' if status_filter == 'ALL' else '#475569'};">All ({total_count})</a>
            <a href="/admin/support?status=OPEN" style="padding:6px 12px; border-radius:6px; font-size:12px; font-weight:700; text-decoration:none; background:{'#0f172a' if status_filter == 'OPEN' else '#fef3c7'}; color:{'#fff' if status_filter == 'OPEN' else '#b45309'};">Open ({open_count})</a>
            <a href="/admin/support?status=IN_PROGRESS" style="padding:6px 12px; border-radius:6px; font-size:12px; font-weight:700; text-decoration:none; background:{'#0f172a' if status_filter == 'IN_PROGRESS' else '#e0f2fe'}; color:{'#fff' if status_filter == 'IN_PROGRESS' else '#0369a1'};">In Progress ({in_progress_count})</a>
            <a href="/admin/support?status=RESOLVED" style="padding:6px 12px; border-radius:6px; font-size:12px; font-weight:700; text-decoration:none; background:{'#0f172a' if status_filter == 'RESOLVED' else '#dcfce7'}; color:{'#fff' if status_filter == 'RESOLVED' else '#15803d'};">Resolved ({resolved_count})</a>
        </div>
        <form method="GET" action="/admin/support" style="display:flex; gap:8px;">
            <input type="hidden" name="status" value="{escape(status_filter)}">
            <input type="text" name="q" placeholder="Search phone, ticket, ref..." value="{escape(search_query)}" style="padding:6px 10px; border:1px solid #cbd5e1; border-radius:6px; font-size:12px; width:200px;">
            <button type="submit" style="padding:6px 12px; border-radius:6px; font-size:12px; font-weight:600; cursor:pointer;">Search</button>
        </form>
    </div>

    <div>
        {ticket_cards if ticket_cards else '<div style="background:#fff; border:1px solid #e2e8f0; border-radius:8px; padding:32px; text-align:center; color:#64748b;">No support tickets found for this filter.</div>'}
    </div>
    """

    return render_template_string(ADMIN_BASE_TEMPLATE, body_content=content, active_page="support")


@app.route("/admin/support/reply/<ticket_code>", methods=["POST"])
def admin_support_reply(ticket_code):
    auth_error = require_admin_auth()
    if auth_error:
        return auth_error

    validate_csrf_token()

    ticket = SupportTicket.query.filter_by(ticket_code=ticket_code).first()
    if not ticket:
        abort(404)

    reply_text = request.form.get("reply_text", "").strip()
    if not reply_text:
        return redirect(url_for("admin_support", msg="Reply text cannot be empty"))

    # Deliver directly to customer's WhatsApp chat
    wa_message = (
        f"🎫 *WAJ VTU Support Desk*\n"
        f"Ticket: *{ticket.ticket_code}*\n"
        f"Ref: {ticket.reference or 'N/A'}\n\n"
        f"{reply_text}\n\n"
        f"🛡️ *Security Reminder:* WAJ VTU staff will NEVER ask for your Transaction PIN, password, or bank OTP."
    )
    send_whatsapp_message(ticket.customer_phone, wa_message)

    # Record in ticket notes & set status to IN_PROGRESS
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    admin_name = session.get("username", "Admin")
    reply_entry = f"[{now_str} {admin_name}]: {reply_text}"
    ticket.admin_notes = (ticket.admin_notes + "\n\n" + reply_entry) if ticket.admin_notes else reply_entry
    ticket.status = "IN_PROGRESS"
    ticket.updated_at = datetime.now(timezone.utc)
    db.session.commit()

    record_admin_audit(admin_name, "support_reply", True, f"Sent WhatsApp reply to {ticket.customer_phone} for {ticket.ticket_code}")

    return redirect(url_for("admin_support", msg=f"Reply sent to {ticket.customer_phone} via WhatsApp successfully"))


@app.route("/admin/support/resolve/<ticket_code>", methods=["POST"])
def admin_support_resolve(ticket_code):
    auth_error = require_admin_auth()
    if auth_error:
        return auth_error

    validate_csrf_token()

    ticket = SupportTicket.query.filter_by(ticket_code=ticket_code).first()
    if not ticket:
        abort(404)

    ticket.status = "RESOLVED"
    ticket.resolved_at = datetime.now(timezone.utc)
    ticket.updated_at = datetime.now(timezone.utc)

    # Un-escalate customer user record so AI assistant resumes
    clean_phone = ticket.customer_phone.replace("+", "").strip()
    user = ticket.user
    if not user:
        user = User.query.filter((User.phone == clean_phone) | (User.whatsapp_id == clean_phone)).first()
        if not user and len(clean_phone) == 11 and clean_phone.startswith("0"):
            intl = "234" + clean_phone[1:]
            user = User.query.filter((User.phone == intl) | (User.whatsapp_id == intl)).first()
    if user:
        user.is_escalated = False

    # Notify customer on WhatsApp
    wa_message = (
        f"✅ *WAJ VTU Support — Issue Resolved*\n"
        f"Ticket: *{ticket.ticket_code}*\n\n"
        f"Your dispute has been marked as resolved by our administration team.\n"
        f"Your automated WhatsApp assistant is now fully active! If you need any further assistance, simply send us a message here.\n\n"
        f"Thank you for choosing WAJ VTU!"
    )
    send_whatsapp_message(ticket.customer_phone, wa_message)

    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    admin_name = session.get("username", "Admin")
    resolve_entry = f"[{now_str} {admin_name}]: Ticket marked as RESOLVED and AI un-escalated."
    ticket.admin_notes = (ticket.admin_notes + "\n\n" + resolve_entry) if ticket.admin_notes else resolve_entry
    db.session.commit()

    record_admin_audit(admin_name, "support_resolve", True, f"Resolved ticket {ticket.ticket_code} for {ticket.customer_phone}")

    return redirect(url_for("admin_support", msg=f"Ticket {ticket.ticket_code} marked as resolved and customer notified on WhatsApp"))


@app.route("/admin/security")
def admin_security():
    auth_error = require_admin_auth()
    if auth_error:
        return auth_error

    wallet_adjustments = Transaction.query.filter_by(type='WALLET_ADJUSTMENT').count()
    total_transactions = Transaction.query.count()
    recent_audits = AdminAuditLog.query.order_by(AdminAuditLog.created_at.desc()).limit(10).all()
    rows = f"""
    <tr><td>Admin login activity</td><td>{AdminAuditLog.query.filter_by(action='login').count()} recorded logins</td><td>Enabled</td></tr>
    <tr><td>Manual wallet adjustments</td><td>{wallet_adjustments}</td><td>Auditable</td></tr>
    <tr><td>Transaction status changes</td><td>{total_transactions}</td><td>Recorded</td></tr>
    <tr><td>Pricing updates</td><td>{ServiceMarkup.query.count()}</td><td>Controlled</td></tr>
    """
    audit_rows = "".join(
        f"""
        <tr>
            <td>{escape(log.username)}</td>
            <td>{escape(log.action)}</td>
            <td>{'Success' if log.success else 'Failure'}</td>
            <td>{escape(log.reason or '')}</td>
            <td>{escape(log.ip_address or '')}</td>
            <td>{escape(format_admin_datetime(log.created_at))}</td>
        </tr>
        """ for log in recent_audits
    )

    content = f"""
    <h2 style="margin-bottom:15px;">🔐 Security & Audit</h2>
    <table>
        <thead><tr><th>Audit Area</th><th>Count / Scope</th><th>Status</th></tr></thead>
        <tbody>{rows}</tbody>
    </table>

    <h3 style="margin:30px 0 12px;">Recent Admin Audit Trail</h3>
    <table>
        <thead><tr><th>Username</th><th>Action</th><th>Result</th><th>Reason</th><th>IP Address</th><th>Timestamp</th></tr></thead>
        <tbody>{audit_rows if audit_rows else '<tr><td colspan="6" style="text-align:center;">No admin activity logged yet</td></tr>'}</tbody>
    </table>
    """
    return render_template_string(ADMIN_BASE_TEMPLATE, body_content=content, active_page="security")


@app.route("/admin/transaction-control", methods=["GET", "POST"])
def admin_transaction_control():
    auth_error = require_admin_auth()
    if auth_error:
        return auth_error

    setting_key = "global_transactions_paused"
    setting = MarketingSetting.query.filter_by(key=setting_key).first()
    paused = bool(setting and str(setting.value).strip().lower() in {"1", "true", "yes", "on"})

    if request.method == "POST":
        validate_csrf_token()
        action = (request.form.get("action") or "").strip().lower()
        if action not in {"pause", "resume"}:
            abort(400)
        paused = action == "pause"
        if setting is None:
            setting = MarketingSetting(key=setting_key, value="true" if paused else "false")
            db.session.add(setting)
        else:
            setting.value = "true" if paused else "false"
        db.session.commit()
        record_admin_audit(
            ADMIN_USERNAME or "unknown",
            "global_transactions_paused" if paused else "global_transactions_resumed",
            True,
            "Wallet deposits, payment callbacks, refunds and reconciliation remain enabled."
        )
        return redirect(url_for("admin_transaction_control"))

    csrf_token = get_csrf_token()
    if paused:
        status_html = '<div style="padding:16px;border-radius:12px;background:#fff1f2;color:#9f1239;font-weight:700;">⏸ All VTU purchases are PAUSED.</div>'
        action_html = f'<button type="submit" name="action" value="resume" style="background:#15803d;">Resume All Transactions</button>'
    else:
        status_html = '<div style="padding:16px;border-radius:12px;background:#ecfdf5;color:#166534;font-weight:700;">✓ All VTU purchases are ACTIVE.</div>'
        action_html = f'<button type="submit" name="action" value="pause" style="background:#b91c1c;">Pause All Transactions</button>'

    content = f"""
    <h2 style="margin-bottom:12px;">Global Transaction Control</h2>
    <p style="color:var(--text-muted,#64748b);margin-bottom:18px;">
        Pause or resume customer purchases across the website and WhatsApp from one control.
    </p>
    {status_html}
    <div style="margin:18px 0;padding:16px;border:1px solid var(--border-color,#e2e8f0);border-radius:12px;">
        <h3 style="margin:0 0 10px;">Affected services</h3>
        <p>Airtime · Data · Cable TV · Electricity · Betting · Education PINs</p>
        <h3 style="margin:18px 0 8px;">Not affected</h3>
        <p>Wallet deposits, Paystack/Flutterwave callbacks, wallet funding reconciliation, automatic refunds, wallet balances, transaction history and admin access.</p>
    </div>
    <form method="POST" action="/admin/transaction-control" onsubmit="return confirm('{ 'Pause all new purchases?' if not paused else 'Resume all purchases?' }');">
        <input type="hidden" name="csrf_token" value="{escape(csrf_token)}">
        {action_html}
    </form>
    """
    return render_template_string(ADMIN_BASE_TEMPLATE, body_content=content, active_page="transaction_control")


@app.route("/admin/settings", methods=["GET", "POST"])
def admin_settings():
    auth_error = require_admin_auth()
    if auth_error:
        return auth_error

    if request.method == "POST":
        validate_csrf_token()

    errors = []
    if request.method == "POST" and request.form.get("pricing_section") == "data_markup":
        for service_type in ("DATA_MTN", "DATA_AIRTEL", "DATA_GLO", "DATA_9MOBILE"):
            markup = ServiceMarkup.query.filter_by(service_type=service_type).first()
            if markup is None:
                markup = ServiceMarkup(service_type=service_type)
                db.session.add(markup)
            for field in ("tier_1_pct", "tier_2_pct", "tier_3_pct", "tier_4_pct", "max_markup"):
                raw_value = request.form.get(f"{service_type}_{field}", "").strip()
                try:
                    value = Decimal(raw_value)
                    if not value.is_finite() or value < 0 or (field != "max_markup" and value > 100):
                        raise ValueError
                    setattr(markup, field, value.quantize(Decimal("0.01")))
                except (InvalidOperation, ValueError):
                    errors.append(f"{service_type} {field}: enter a valid non-negative value.")
        if errors:
            db.session.rollback()
            record_admin_audit(ADMIN_USERNAME, "data_markup_update", False, "; ".join(errors[:5]))
        else:
            db.session.commit()
            record_admin_audit(ADMIN_USERNAME, "data_markup_update", True, "Tiered data markup and caps updated")
        return redirect(url_for("admin_settings"))

    if request.method == "POST" and request.form.get("pricing_section") == "service_markup":
        for service_type in SERVICE_TYPES:
            if service_type in ("DATA_MTN", "DATA_AIRTEL", "DATA_GLO", "DATA_9MOBILE"):
                continue
            raw_value = request.form.get(service_type, "").strip()
            try:
                markup_amount = Decimal(raw_value)
                if not markup_amount.is_finite() or markup_amount < 0:
                    raise ValueError
                markup_amount = markup_amount.quantize(Decimal("0.01"))
            except (InvalidOperation, ValueError):
                errors.append(f"{service_type}: enter a non-negative number.")
                continue
            markup = ServiceMarkup.query.filter_by(service_type=service_type).first()
            if markup is None:
                markup = ServiceMarkup(service_type=service_type)
                db.session.add(markup)
            markup.markup_amount = markup_amount
        if errors:
            db.session.rollback()
            record_admin_audit(ADMIN_USERNAME, "pricing_update", False, "; ".join(errors[:5]))
        else:
            db.session.commit()
            record_admin_audit(ADMIN_USERNAME, "pricing_update", True, "Other service markups updated")
        return redirect(url_for("admin_settings"))

    if request.method == "POST" and request.form.get("pricing_section") == "payment_fee":
        payment_tiers = {
            "BELOW_1000": request.form.get("BELOW_1000", "").strip(),
            "1000_TO_20000": request.form.get("1000_TO_20000", "").strip(),
            "ABOVE_20000": request.form.get("ABOVE_20000", "").strip(),
        }
        for label, raw_value in payment_tiers.items():
            try:
                fee_pct = Decimal(raw_value)
                if not fee_pct.is_finite() or fee_pct < 0:
                    raise ValueError
                fee_pct = fee_pct.quantize(Decimal("0.01"))
            except (InvalidOperation, ValueError):
                errors.append(f"{label}: enter a non-negative percentage.")
                continue
            tier = PaymentFeeTier.query.filter_by(label=label).first()
            if tier is None:
                tier = PaymentFeeTier(label=label)
                db.session.add(tier)
            tier.fee_percentage = fee_pct
        if errors:
            db.session.rollback()
            record_admin_audit(ADMIN_USERNAME, "pricing_update", False, "; ".join(errors[:5]))
        else:
            db.session.commit()
            record_admin_audit(ADMIN_USERNAME, "pricing_update", True, "Flutterwave fee tiers updated")
        return redirect(url_for("admin_settings"))

    csrf_token = get_csrf_token()
    markups = {markup.service_type: markup.markup_amount for markup in ServiceMarkup.query.all()}
    payment_tiers = {tier.label: tier for tier in PaymentFeeTier.query.order_by(PaymentFeeTier.min_amount.asc()).all()}
    error_html = "".join(f"<p style=\"color:#dc2626; margin-bottom:8px;\">{escape(error)}</p>" for error in errors)
    rows = ""
    for service_type in SERVICE_TYPES:
        if service_type in ("DATA_MTN", "DATA_AIRTEL", "DATA_GLO", "DATA_9MOBILE"):
            continue
        value = escape(str(markups.get(service_type, Decimal("0.00"))))
        label = escape(service_type)
        rows += f"""
        <tr>
            <td><b>{label}</b></td>
            <td><input type="number" min="0" step="0.01" name="{label}" value="{value}" required></td>
        </tr>
        """

    fee_rows = ""
    preview_rows = ""
    fee_configs = [
        ("BELOW_1000", "Below 1000", "2.50", Decimal("500.00")),
        ("1000_TO_20000", "More than 1000", "1.50", Decimal("5000.00")),
        ("ABOVE_20000", "More than 20,000", "1.00", Decimal("25000.00")),
    ]
    for label, display_name, default_value, sample_amount in fee_configs:
        value = payment_tiers.get(label, PaymentFeeTier(label=label, fee_percentage=Decimal(default_value))).fee_percentage
        gross_amount = (sample_amount / (Decimal("1.00") - (value / Decimal("100")))).quantize(Decimal("0.01"))
        fee_rows += f"""
        <tr>
            <td><b>{escape(display_name)}</b></td>
            <td><input type="number" min="0" step="0.01" name="{label}" value="{escape(str(value))}" required></td>
        </tr>
        """
        preview_rows += f"""
        <tr>
            <td>{escape(display_name)}</td>
            <td>₦{sample_amount:,.2f}</td>
            <td>₦{gross_amount:,.2f}</td>
        </tr>
        """

    data_network_rows = ""
    data_markup_map = {row.service_type: row for row in ServiceMarkup.query.all()}
    for network in ("DATA_MTN", "DATA_AIRTEL", "DATA_GLO", "DATA_9MOBILE"):
        config = data_markup_map.get(network) or ServiceMarkup(service_type=network)
        data_network_rows += f"""
        <tr>
            <td><b>{escape(network.replace("DATA_", ""))}</b></td>
            <td><input type="number" min="0" max="100" step="0.01" name="{network}_tier_1_pct" value="{escape(str(getattr(config, "tier_1_pct", None) or Decimal("5.00")))}" required></td>
            <td><input type="number" min="0" max="100" step="0.01" name="{network}_tier_2_pct" value="{escape(str(getattr(config, "tier_2_pct", None) or Decimal("3.00")))}" required></td>
            <td><input type="number" min="0" max="100" step="0.01" name="{network}_tier_3_pct" value="{escape(str(getattr(config, "tier_3_pct", None) or Decimal("2.00")))}" required></td>
            <td><input type="number" min="0" max="100" step="0.01" name="{network}_tier_4_pct" value="{escape(str(getattr(config, "tier_4_pct", None) or Decimal("1.00")))}" required></td>
            <td><input type="number" min="0" step="0.01" name="{network}_max_markup" value="{escape(str(getattr(config, "max_markup", None) or Decimal("1000.00")))}" required></td>
        </tr>
        """

    content = f"""
    <h2 style="margin-bottom:20px;">Data Plan Markup Rules</h2>
    <p>Rates apply to provider cost: below ₦5,000 · ₦5,000–₦19,999 · ₦20,000–₦49,999 · ₦50,000 and above. The cap is the maximum markup per plan.</p>
    <form method="POST" action="/admin/settings">
        <input type="hidden" name="csrf_token" value="{escape(csrf_token)}">
        <input type="hidden" name="pricing_section" value="data_markup">
        <table>
            <thead><tr><th>Network</th><th>Below ₦5k %</th><th>₦5k–₦20k %</th><th>₦20k–₦50k %</th><th>₦50k+ %</th><th>Max ₦</th></tr></thead>
            <tbody>{data_network_rows}</tbody>
        </table>
        <button type="submit" style="margin-top:15px;">Save Data Markup Rules</button>
    </form>

    <h2 style="margin:30px 0 20px;">Other Service Markups</h2>
    {error_html}
    <form method="POST" action="/admin/settings">
        <input type="hidden" name="csrf_token" value="{escape(csrf_token)}">
        <input type="hidden" name="pricing_section" value="service_markup">
        <table>
            <thead><tr><th>Service</th><th>Markup (%)</th></tr></thead>
            <tbody>{rows}</tbody>
        </table>
        <button type="submit" style="margin-top:15px;">Save Markups</button>
    </form>

    <h2 style="margin:30px 0 20px;">Flutterwave Fee Tiers</h2>
    <form method="POST" action="/admin/settings">
        <input type="hidden" name="csrf_token" value="{escape(csrf_token)}">
        <input type="hidden" name="pricing_section" value="payment_fee">
        <table>
            <thead><tr><th>Tier</th><th>Fee %</th></tr></thead>
            <tbody>{fee_rows}</tbody>
        </table>
        <button type="submit" style="margin-top:15px;">Save Flutterwave Tiers</button>
    </form>

    <h3 style="margin:30px 0 12px;">Fee Preview</h3>
    <table>
        <thead><tr><th>Tier</th><th>Wallet Credit</th><th>Customer Pays</th></tr></thead>
        <tbody>{preview_rows}</tbody>
    </table>
    """
    return render_template_string(ADMIN_BASE_TEMPLATE, body_content=content, active_page="settings")


@app.route("/admin/user/<int:user_id>/fund", methods=["POST"])
def admin_fund_wallet(user_id):
    auth_error = require_admin_auth()
    if auth_error:
        return auth_error
    try:
        validate_csrf_token()
    except Exception:
        record_admin_audit(ADMIN_USERNAME or "unknown", "wallet_adjustment", False, "Invalid admin CSRF token for wallet adjustment")
        raise
    user = User.query.get_or_404(user_id)
    try:
        amount = Decimal(request.form.get("amount", "0"))
    except Exception:
        return redirect(url_for("admin_users"))
    action_type = request.form.get("action_type")

    if amount <= 0 or action_type not in {"CREDIT", "DEBIT"}:
        record_admin_audit(ADMIN_USERNAME, "wallet_adjustment", False, f"Invalid wallet adjustment request for user #{user.id}")
        return redirect(url_for("admin_users"))
    if action_type == "DEBIT" and user.wallet_balance < amount:
        record_admin_audit(ADMIN_USERNAME, "wallet_adjustment", False, f"Insufficient wallet balance for user #{user.id}")
        return redirect(url_for("admin_users"))

    if action_type == "CREDIT":
        user.wallet_balance += amount
        desc = f"Admin Deposit (+₦{amount:,.2f})"
    else:
        user.wallet_balance -= amount
        desc = f"Admin Deduction (-₦{amount:,.2f})"

    tx = Transaction(
        user_id=user.id,
        reference=f"ADM_{uuid.uuid4().hex[:8].upper()}",
        amount=amount,
        type="WALLET_ADJUSTMENT",
        recipient=user.phone,
        status="SUCCESS",
        description=desc
    )
    db.session.add(tx)
    db.session.commit()
    record_admin_audit(ADMIN_USERNAME, "wallet_adjustment", True, f"{action_type} wallet for user #{user.id} by {amount:,.2f}")

    return redirect(url_for("admin_users"))


@app.route("/admin/transactions")
def admin_transactions():
    auth_error = require_admin_auth()
    if auth_error:
        return auth_error

    status_filter = request.args.get("status", "ALL").upper()
    provider_filter = (request.args.get("provider", "ALL") or "ALL").strip().lower()
    search_query = request.args.get("q", "").strip()

    query = Transaction.query
    if status_filter in {"SUCCESS", "PENDING", "FAILED", "REVERSED"}:
        query = query.filter(Transaction.status == status_filter)
    if provider_filter and provider_filter != "all":
        query = query.filter(Transaction.provider_name == provider_filter)
    if search_query:
        term = f"%{search_query}%"
        query = query.join(User, Transaction.user_id == User.id, isouter=True).filter(
            or_(
                Transaction.reference.ilike(term),
                Transaction.type.ilike(term),
                Transaction.recipient.ilike(term),
                Transaction.description.ilike(term),
                Transaction.provider_name.ilike(term),
                Transaction.provider_reference.ilike(term),
                User.phone.ilike(term),
            )
        )

    transactions = query.order_by(Transaction.id.desc()).all()

    tx_rows = ""
    for tx in transactions:
        status_cls = {
            "SUCCESS": "badge-success",
            "PENDING": "badge-pending",
        }.get(tx.status, "badge-failed")
        tx_rows += f"""
        <tr>
            <td><code>{escape(tx.reference)}</code></td>
            <td>{escape(tx.user.phone if tx.user else f'#{tx.user_id}')}</td>
            <td>{escape(tx.type)}</td>
            <td>₦{tx.amount:,.2f}</td>
            <td>{escape(tx.recipient or '')}</td>
            <td>{escape(tx.provider_name or 'unknown')}</td>
            <td>{escape(tx.provider_reference or '')}</td>
            <td class="{escape(status_cls)}">{escape(tx.status)}</td>
            <td>{escape(format_admin_datetime(tx.created_at))}</td>
            <td><small>{escape(tx.description or '')}</small></td>
        </tr>
        """

    statuses = ["ALL", "SUCCESS", "PENDING", "FAILED", "REVERSED"]
    providers = ["ALL", "clubkonnect", "swiftbills", "mock"]
    q_param = quote(search_query)
    provider_param = quote(provider_filter)
    filter_buttons = "".join(
        f'<a href="/admin/transactions?status={status}&provider={provider_param}&q={q_param}" class="admin-filter-pill {"active" if status == status_filter else ""}">{status}</a>'
        for status in statuses
    )

    content = f"""
    <div style="display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap; margin-bottom:20px;">
        <h2 style="margin:0;">💳 System Transaction Ledger</h2>
        <form method="GET" action="/admin/transactions" style="display:flex; gap:8px; flex-wrap:wrap; align-items:center;">
            <input type="text" name="q" placeholder="Search phone, ref, service..." value="{escape(search_query)}" style="min-width:220px;">
            <select name="status">
                <option value="ALL" {'selected' if status_filter == 'ALL' else ''}>All</option>
                <option value="SUCCESS" {'selected' if status_filter == 'SUCCESS' else ''}>Successful</option>
                <option value="PENDING" {'selected' if status_filter == 'PENDING' else ''}>Pending</option>
                <option value="FAILED" {'selected' if status_filter == 'FAILED' else ''}>Failed</option>
                <option value="REVERSED" {'selected' if status_filter == 'REVERSED' else ''}>Reversed</option>
            </select>
            <select name="provider">
                <option value="ALL" {'selected' if provider_filter == 'all' else ''}>All providers</option>
                <option value="clubkonnect" {'selected' if provider_filter == 'clubkonnect' else ''}>ClubKonnect</option>
                <option value="swiftbills" {'selected' if provider_filter == 'swiftbills' else ''}>SwiftBills</option>
                <option value="mock" {'selected' if provider_filter == 'mock' else ''}>Mock</option>
            </select>
            <button type="submit">Apply</button>
        </form>
    </div>
    <div class="admin-filter-bar">{filter_buttons}</div>
    <div class="table-wrap">
        <table>
            <thead>
                <tr><th>Reference</th><th>Customer</th><th>Type</th><th>Amount</th><th>Recipient</th><th>Provider</th><th>Provider Ref</th><th>Status</th><th>Timestamp</th><th>Description</th></tr>
            </thead>
            <tbody>
                {tx_rows if tx_rows else '<tr><td colspan="10" style="text-align:center;">No transactions match the selected filter</td></tr>'}
            </tbody>
        </table>
    </div>
    """

    return render_template_string(ADMIN_BASE_TEMPLATE, body_content=content, active_page="transactions")


@app.route("/admin/ledger")
def admin_ledger():
    auth_error = require_admin_auth()
    if auth_error:
        return auth_error

    ledger_entries = Transaction.query.order_by(Transaction.id.desc()).all()
    ledger_rows = ""
    for tx in ledger_entries:
        direction = "+" if tx.status == "SUCCESS" else "-"
        ledger_rows += f"""
        <tr>
            <td><code>{escape(tx.reference)}</code></td>
            <td>{escape(tx.user.phone if tx.user else f'#{tx.user_id}')}</td>
            <td>{escape(tx.type)}</td>
            <td>{direction}₦{tx.amount:,.2f}</td>
            <td>{escape(tx.status)}</td>
            <td>{escape(tx.description or '')}</td>
            <td>{escape(format_admin_datetime(tx.created_at))}</td>
        </tr>
        """

    content = f"""
    <h2 style="margin-bottom:20px;">📒 Wallet & Ledger Activity</h2>
    <table>
        <thead>
            <tr><th>Reference</th><th>Customer</th><th>Type</th><th>Movement</th><th>Status</th><th>Note</th><th>Timestamp</th></tr>
        </thead>
        <tbody>
            {ledger_rows if ledger_rows else '<tr><td colspan="7" style="text-align:center;">No ledger activity yet</td></tr>'}
        </tbody>
    </table>
    """
    return render_template_string(ADMIN_BASE_TEMPLATE, body_content=content, active_page="ledger")



# ==============================================================================
# --- CRON ROUTES ---
# ==============================================================================

@app.route("/api/cron/run_scheduled_tasks", methods=["GET", "POST"])
def run_scheduled_tasks():
    from models import ScheduledTask
    from datetime import datetime, timedelta
    from chat_agent import execute_tool
    
    now = datetime.utcnow()
    tasks = ScheduledTask.query.filter(ScheduledTask.is_active == True, ScheduledTask.next_run <= now).all()
    
    executed = 0
    for task in tasks:
        user = db.session.get(User, task.user_id)
        if not user:
            continue
            
        provider_phone = "AdminCron"
        result = execute_tool(app, db, user, provider_phone, task.tool_name, task.tool_kwargs)
        
        # Send WhatsApp message
        message = f"🔄 *Scheduled Task Executed*\nTask: {task.tool_name}\nResult: {result.get('message', 'Processed')}"
        if result.get("status") != "success":
            message = f"⚠️ *Scheduled Task Failed*\nTask: {task.tool_name}\nReason: {result.get('message', 'Failed')}"
            
        send_whatsapp_message(user.whatsapp_id if "@" in user.whatsapp_id else f"{user.phone}@c.us", message)
        
        # Update next run
        if task.frequency == "daily":
            task.next_run = now + timedelta(days=1)
        elif task.frequency == "weekly":
            task.next_run = now + timedelta(days=7)
        else:
            task.next_run = now + timedelta(days=30)
            
        executed += 1
        
    db.session.commit()
    return jsonify({"status": "success", "executed_tasks": executed}), 200


@app.route("/api/cron/daily-deal", methods=["GET", "POST"])
def cron_daily_deal():
    """Generates today's deal of the day idempotently."""
    from services.deal_service import generate_daily_deal, get_lagos_today
    from services.marketing_settings import get_setting_bool
    if not get_setting_bool("DAILY_DEAL_ENABLED", True):
        return jsonify({"status": "disabled", "message": "Daily deals generator is disabled"}), 200

    deal, created = generate_daily_deal(target_date=get_lagos_today())
    return jsonify({
        "status": "success",
        "action": "created" if created else "already_exists",
        "deal_id": deal.id if deal else None,
        "network": deal.network if deal else None,
        "plan": deal.plan_name if deal else None,
        "price": str(deal.price) if deal else None,
    }), 200


@app.route("/api/cron/daily-deal-push", methods=["GET", "POST"])
def cron_daily_deal_push():
    """Generates today's deal and broadcasts it via Web Push to all active subscribers."""
    from services.push_service import send_daily_deal_push
    force = request.args.get("force") in ("1", "true", "True")
    result = send_daily_deal_push(force=force)
    return jsonify(result), 200


@app.route("/api/cron/daily-deal-linkedin", methods=["GET", "POST"])
def cron_daily_deal_linkedin():
    """Generates today's deal and posts it directly to LinkedIn. Idempotent unless force=1."""
    from services.linkedin_auto_service import send_daily_deal_linkedin
    force = request.args.get("force") in ("1", "true", "True")
    result = send_daily_deal_linkedin(force=force)
    return jsonify(result), 200


@app.route("/api/cron/reengagement-scan", methods=["GET", "POST"])
def cron_reengagement_scan():
    """Performs customer inactivity scan across 7, 14, and 30 day segments."""
    from services.reengagement_service import scan_inactive_segments
    summary = scan_inactive_segments()
    return jsonify({
        "status": "success",
        "counts": summary.get("counts", {})
    }), 200


if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=app.config['DEBUG'])