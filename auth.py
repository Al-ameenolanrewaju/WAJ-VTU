"""
Web authentication for WAJ VTU.

Reuses the existing `users` table (models.User) instead of creating a
separate web-user table, so a wallet is shared between WhatsApp and the
website. Signup links to an existing WhatsApp account by phone number
when one exists; otherwise it creates a fresh user with a placeholder
whatsapp_id (a real one is attached automatically if/when they message
the bot with a matching phone number, if you add that lookup on the
webhook side).
"""
import re
import uuid
import requests
from functools import wraps
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from flask import Blueprint, current_app, request, session, redirect, url_for, render_template, flash
from werkzeug.security import generate_password_hash, check_password_hash
from sqlalchemy.exc import IntegrityError

from models import db, User

auth_bp = Blueprint("auth", __name__)

PHONE_RE = re.compile(r"^\+?[0-9]{10,14}$")


def normalize_phone(raw):
    """
    Store/compare phone numbers in the exact same format the WhatsApp
    webhook uses, so account-linking by phone always matches.
    """
    if raw is None:
        return ""
    normalized = str(raw).strip().replace(" ", "")
    normalized = normalized.split("@", 1)[0].replace("+", "")
    if normalized.startswith("00"):
        normalized = normalized[2:]
    if normalized.startswith("234"):
        return normalized
    if normalized.startswith("0") and len(normalized) == 11:
        return "234" + normalized[1:]
    return normalized


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user_id") or current_user() is None:
            session.pop("user_id", None)
            session.pop("is_admin", None)
            return redirect(url_for("auth.login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def current_user():
    user_id = session.get("user_id")
    if not user_id:
        return None
    return db.session.get(User, user_id)


def start_user_session(user, email):
    session.permanent = True
    session["user_id"] = user.id
    session["is_admin"] = bool(
        current_app.config.get("ADMIN_EMAIL")
        and email == current_app.config["ADMIN_EMAIL"]
    )


def reset_serializer():
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="waj-vtu-password-reset")


def send_password_reset_email(user, reset_url):
    api_key = current_app.config.get("RESEND_API_KEY", "").strip()
    from_email = current_app.config.get("RESEND_FROM_EMAIL", "").strip()
    if not api_key or not from_email:
        current_app.logger.error("Password reset email is not configured: set RESEND_API_KEY and RESEND_FROM_EMAIL")
        return False

    html = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
    </head>
    <body style="font-family: 'Segoe UI', Inter, Arial, sans-serif; background-color: #f4f7f6; margin: 0; padding: 0;">
        <table width="100%" cellpadding="0" cellspacing="0" style="background-color: #f4f7f6; padding: 40px 0;">
            <tr>
                <td align="center">
                    <table width="100%" cellpadding="0" cellspacing="0" style="max-width: 600px; background-color: #ffffff; border-radius: 12px; box-shadow: 0 4px 16px rgba(0,0,0,0.05); overflow: hidden;">
                        <tr>
                            <td style="padding: 40px; text-align: center; background-color: #1a1a1a;">
                                <h1 style="color: #ffffff; margin: 0; font-size: 28px; font-weight: 800; letter-spacing: 1px;">WAJ VTU</h1>
                            </td>
                        </tr>
                        <tr>
                            <td style="padding: 40px 40px 20px;">
                                <h2 style="color: #333333; margin-top: 0; font-size: 22px; font-weight: 600;">Password Reset Request</h2>
                                <p style="color: #555555; font-size: 16px; line-height: 1.6; margin: 0 0 24px;">
                                    Hello there,<br><br>
                                    We received a request to reset the password for your WAJ VTU account. If you made this request, please click the button below to set a new password.
                                </p>
                                <table width="100%" cellpadding="0" cellspacing="0">
                                    <tr>
                                        <td align="center">
                                            <a href="{reset_url}" style="display: inline-block; background: linear-gradient(135deg, #FFC400, #F39C12); color: #000000; padding: 14px 32px; text-decoration: none; font-weight: 700; font-size: 16px; border-radius: 8px; box-shadow: 0 4px 10px rgba(243, 156, 18, 0.3); transition: background 0.3s;">Reset Password</a>
                                        </td>
                                    </tr>
                                </table>
                                <p style="color: #777777; font-size: 14px; line-height: 1.6; margin: 32px 0 0;">
                                    <em>This link will expire in 1 hour.</em><br>
                                    If you did not request a password reset, you can safely ignore this email. Your password will remain unchanged.
                                </p>
                            </td>
                        </tr>
                        <tr>
                            <td style="background-color: #f9fafb; padding: 24px; text-align: center; border-top: 1px solid #eeeeee;">
                                <p style="color: #aaaaaa; font-size: 12px; margin: 0;">
                                    &copy; WAJ VTU. All rights reserved.<br>
                                    Need help? Contact our support team.
                                </p>
                            </td>
                        </tr>
                    </table>
                </td>
            </tr>
        </table>
    </body>
    </html>
    """
    try:
        response = requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "from": from_email,
                "to": [user.email],
                "subject": "Reset your WAJ VTU password",
                "html": html,
            },
            timeout=15,
        )
        if response.ok:
            return True
        current_app.logger.error("Resend rejected password reset email: status=%s response=%s", response.status_code, response.text[:300])
    except requests.RequestException:
        current_app.logger.exception("Unable to send password reset email through Resend")
    return False


def send_receipt_email(user, transactions):
    api_key = current_app.config.get("RESEND_API_KEY", "").strip()
    from_email = current_app.config.get("RESEND_FROM_EMAIL", "").strip()
    if not api_key or not from_email:
        current_app.logger.error("Receipt email is not configured: set RESEND_API_KEY and RESEND_FROM_EMAIL")
        return False

    multiple = len(transactions) > 1
    subject = "WAJ VTU Transaction History" if multiple else f"WAJ VTU Receipt: {transactions[0].reference}"
    
    rows_html = ""
    for tx in transactions:
        status_color = "#2F9E44" if tx.status == "SUCCESS" else "#E46152" if tx.status == "FAILED" else "#FFC400"
        date_str = tx.created_at.strftime('%Y-%m-%d %H:%M')
        
        desc = tx.description or ""
        import re
        desc = re.sub(r'(?i)swiftbills|clubconnect', '', desc).strip()
        
        rows_html += f"""
        <tr>
            <td style="padding: 12px; border-bottom: 1px solid #E4E4E0; font-size: 13px; color: #626262;">{date_str}</td>
            <td style="padding: 12px; border-bottom: 1px solid #E4E4E0; font-size: 13px; color: #090909; font-weight: 600;">{tx.reference}</td>
            <td style="padding: 12px; border-bottom: 1px solid #E4E4E0; font-size: 13px; color: #626262;">{tx.type}</td>
            <td style="padding: 12px; border-bottom: 1px solid #E4E4E0; font-size: 13px; color: #626262;">{desc}</td>
            <td style="padding: 12px; border-bottom: 1px solid #E4E4E0; font-size: 13px; color: #090909; text-align: right; font-weight: 700;">₦{float(tx.amount):,.2f}</td>
            <td style="padding: 12px; border-bottom: 1px solid #E4E4E0; font-size: 13px; text-align: right;"><span style="color: {status_color}; font-weight: 700; font-size: 12px;">{tx.status}</span></td>
        </tr>
        """

    base_url = ""
    try:
        from flask import request
        base_url = request.url_root.rstrip('/')
    except Exception:
        pass
        
    logo_img = f'<img src="{base_url}/static/images/waj-vtu-logo.jpeg" alt="WAJ VTU" style="height: 40px; border-radius: 6px;">' if base_url else '<span style="color: #FFC400;">WAJ</span> VTU'

    html = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
    </head>
    <body style="font-family: 'Inter', Arial, sans-serif; background-color: #F5F5F2; margin: 0; padding: 0;">
        <table width="100%" cellpadding="0" cellspacing="0" style="background-color: #F5F5F2; padding: 40px 0;">
            <tr>
                <td align="center">
                    <table width="100%" cellpadding="0" cellspacing="0" style="max-width: 800px; background-color: #ffffff; border-radius: 18px; box-shadow: 0 12px 30px rgba(0,0,0,0.06); overflow: hidden; margin: 0 20px;">
                        <tr>
                            <td style="padding: 30px 40px; text-align: center; background-color: #090909; font-family: 'Space Grotesk', sans-serif;">
                                <h1 style="color: #ffffff; margin: 0; font-size: 24px; font-weight: 700; letter-spacing: 0.5px;">{logo_img}</h1>
                            </td>
                        </tr>
                        <tr>
                            <td style="padding: 40px;">
                                <h2 style="color: #090909; margin-top: 0; font-size: 20px; font-weight: 600; text-align: center; margin-bottom: 24px;">Transaction Receipt</h2>
                                
                                <div style="overflow-x: auto;">
                                    <table width="100%" cellpadding="0" cellspacing="0" style="border-collapse: collapse; min-width: 600px;">
                                        <thead>
                                            <tr>
                                                <th style="padding: 12px; border-bottom: 2px solid #E4E4E0; font-size: 12px; color: #626262; text-align: left; text-transform: uppercase;">Date</th>
                                                <th style="padding: 12px; border-bottom: 2px solid #E4E4E0; font-size: 12px; color: #626262; text-align: left; text-transform: uppercase;">Ref</th>
                                                <th style="padding: 12px; border-bottom: 2px solid #E4E4E0; font-size: 12px; color: #626262; text-align: left; text-transform: uppercase;">Type</th>
                                                <th style="padding: 12px; border-bottom: 2px solid #E4E4E0; font-size: 12px; color: #626262; text-align: left; text-transform: uppercase;">Description</th>
                                                <th style="padding: 12px; border-bottom: 2px solid #E4E4E0; font-size: 12px; color: #626262; text-align: right; text-transform: uppercase;">Amount</th>
                                                <th style="padding: 12px; border-bottom: 2px solid #E4E4E0; font-size: 12px; color: #626262; text-align: right; text-transform: uppercase;">Status</th>
                                            </tr>
                                        </thead>
                                        <tbody>
                                            {rows_html}
                                        </tbody>
                                    </table>
                                </div>
                            </td>
                        </tr>
                        <tr>
                            <td style="background-color: #F5F5F2; padding: 24px; text-align: center; border-top: 1px solid #E4E4E0;">
                                <p style="color: #969696; font-size: 12px; margin: 0;">
                                    &copy; WAJ VTU. All rights reserved.<br>
                                    Need help? Contact our support team.
                                </p>
                            </td>
                        </tr>
                    </table>
                </td>
            </tr>
        </table>
    </body>
    </html>
    """
    try:
        response = requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "from": from_email,
                "to": [user.email],
                "subject": subject,
                "html": html,
            },
            timeout=15,
        )
        if response.ok:
            return True
        current_app.logger.error("Resend rejected receipt email: status=%s response=%s", response.status_code, response.text[:300])
    except requests.RequestException:
        current_app.logger.exception("Unable to send receipt email through Resend")
    return False


@auth_bp.route("/register", methods=["GET", "POST"])
@auth_bp.route("/signup", methods=["GET", "POST"])
def signup():
    ref_param = (request.args.get("ref") or request.form.get("ref") or session.get("referral_code") or "").strip().upper()
    if request.method == "GET":
        if ref_param:
            session["referral_code"] = ref_param
        return render_template("web/signup.html", ref_code=ref_param)

    email = (request.form.get("email") or "").strip().lower()
    password = request.form.get("password") or ""
    phone = normalize_phone(request.form.get("phone") or "")
    name = (request.form.get("name") or "User").strip()
    ref_code = (request.form.get("ref") or session.get("referral_code") or "").strip().upper()

    if not email or "@" not in email:
        flash("Enter a valid email address.", "error")
        return redirect(url_for("auth.signup", ref=ref_code) if ref_code else url_for("auth.signup"))
    if len(password) < 8:
        flash("Password must be at least 8 characters.", "error")
        return redirect(url_for("auth.signup", ref=ref_code) if ref_code else url_for("auth.signup"))
    if not PHONE_RE.match(phone):
        flash("Enter a valid phone number.", "error")
        return redirect(url_for("auth.signup", ref=ref_code) if ref_code else url_for("auth.signup"))

    if User.query.filter_by(email=email).first():
        flash("An account with that email already exists. Log in instead.", "error")
        return redirect(url_for("auth.login"))

    from services.referral_service import generate_unique_referral_code, ensure_user_referral_code, attach_referral

    # Link to an existing WhatsApp-created account with the same phone number,
    # rather than creating a second wallet for the same person.
    existing = User.query.filter_by(phone=phone).first()
    if not existing:
        existing = User.query.filter_by(email=email).first()
    if existing:
        if existing.email and existing.email != email:
            flash("That phone number is already linked to an account. Log in or reset your password.", "error")
            return redirect(url_for("auth.login"))
        existing.email = email
        existing.password_hash = generate_password_hash(password)
        if name:
            existing.name = name
        if not getattr(existing, "utm_source", None) and session.get("utm_source"):
            existing.utm_source = session.get("utm_source")
            existing.utm_medium = session.get("utm_medium")
            existing.utm_campaign = session.get("utm_campaign")
        ensure_user_referral_code(existing)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash("That email or phone number is already in use. Log in instead.", "error")
            return redirect(url_for("auth.login"))

        if ref_code and not existing.referred_by_id:
            attach_referral(existing, ref_code)
        session.pop("referral_code", None)

        start_user_session(existing, email)
        flash("Your existing wallet has been linked to this website login.", "success")
        return redirect(url_for("web.dashboard"))

    try:
        user = User(
            whatsapp_id=f"web_{uuid.uuid4().hex}",  # placeholder until they use the bot
            phone=phone,
            name=name,
            email=email,
            password_hash=generate_password_hash(password),
            referral_code=generate_unique_referral_code(),
            utm_source=session.get("utm_source"),
            utm_medium=session.get("utm_medium"),
            utm_campaign=session.get("utm_campaign"),
        )
        db.session.add(user)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash("That email is already in use. Log in instead.", "error")
            return redirect(url_for("auth.login"))

        if ref_code:
            attach_referral(user, ref_code)
        session.pop("referral_code", None)

        start_user_session(user, email)
        return redirect(url_for("web.dashboard"))
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise e


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        return render_template("web/login.html")

    email = (request.form.get("email") or "").strip().lower()
    password = request.form.get("password") or ""
    admin_email = (current_app.config.get("ADMIN_EMAIL") or "").strip().lower()

    user = User.query.filter_by(email=email).first()
    is_admin_email = bool(admin_email and email == admin_email)
    password_valid = user and user.password_hash and check_password_hash(user.password_hash, password)
    if not user or (not is_admin_email and not password_valid):
        flash("Incorrect email or password.", "error")
        return redirect(url_for("auth.login"))

    start_user_session(user, email)
    from services.owner_telegram import notify_auth_activity
    notify_auth_activity("LOGIN", user_id=user.id, success=True)
    flash("Login successful. Welcome back to WAJ VTU.", "success")
    next_url = request.args.get("next")
    return redirect(next_url or url_for("web.dashboard"))


@auth_bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        user = User.query.filter_by(email=email).first() if email else None
        if user:
            token = reset_serializer().dumps({"user_id": user.id, "email": user.email})
            reset_url = url_for("auth.reset_password", token=token, _external=True)
            send_password_reset_email(user, reset_url)
        flash("If that email has a WAJ VTU account, a reset link has been sent.", "message")
    return render_template("web/forgot_password.html")


@auth_bp.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    try:
        payload = reset_serializer().loads(token, max_age=3600)
    except (BadSignature, SignatureExpired):
        flash("That password reset link is invalid or has expired.", "error")
        return redirect(url_for("auth.forgot_password"))

    user = User.query.filter_by(id=payload.get("user_id"), email=payload.get("email")).first()
    if not user:
        flash("That password reset link is invalid.", "error")
        return redirect(url_for("auth.forgot_password"))

    if request.method == "POST":
        password = request.form.get("password") or ""
        confirmation = request.form.get("password_confirmation") or ""
        if len(password) < 8:
            flash("Password must be at least 8 characters.", "error")
        elif password != confirmation:
            flash("Passwords do not match.", "error")
        else:
            user.password_hash = generate_password_hash(password)
            db.session.commit()
            flash("Your password has been reset. You can now log in.", "success")
            return redirect(url_for("auth.login"))
    return render_template("web/reset_password.html")


@auth_bp.route("/logout")
def logout():
    user_id = session.get("user_id")
    if user_id:
        from services.owner_telegram import notify_auth_activity
        notify_auth_activity("LOGOUT", user_id=user_id, success=True)
    session.clear()
    return redirect(url_for("auth.login"))
