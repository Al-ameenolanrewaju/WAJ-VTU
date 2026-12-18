from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import MetaData, text
from datetime import datetime, timezone
import os

database_url = os.getenv("DATABASE_URL", "")
default_schema = "public" if database_url.startswith(("postgres://", "postgresql://")) else None
db = SQLAlchemy(metadata=MetaData(schema=default_schema))


def utc_now():
    """Returns timezone-aware UTC datetime for timestamp fields."""
    return datetime.now(timezone.utc)


class User(db.Model):
    __tablename__ = 'users'

    id = db.Column(db.Integer, primary_key=True)
    whatsapp_id = db.Column(db.String(50), unique=True, nullable=False, index=True)
    phone = db.Column(db.String(20), nullable=False, index=True)
    name = db.Column(db.String(100), default="User")
    wallet_balance = db.Column(db.Numeric(10, 2), default=0.00, nullable=False)

    # Website login (same wallet/user record as the WhatsApp bot)
    email = db.Column(db.String(120), unique=True, nullable=True, index=True)
    password_hash = db.Column(db.String(255), nullable=True)

    # Referral system
    referral_code = db.Column(db.String(30), unique=True, nullable=True, index=True)
    referred_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True, index=True)

    # User Flow & State Management
    current_state = db.Column(db.String(50), default="IDLE", nullable=False)
    state_data = db.Column(db.JSON, default=dict)
    is_escalated = db.Column(db.Boolean, default=False, nullable=False)

    # Legacy Paystack virtual-account fields retained for historical account records; no longer used for new payments.
    paystack_customer_code = db.Column(db.String(100), nullable=True)
    dva_account_number = db.Column(db.String(20), nullable=True)
    dva_bank_name = db.Column(db.String(50), nullable=True)

    # Notification & Marketing Preferences (default ON)
    push_notifications_enabled = db.Column(db.Boolean, default=True, server_default=text("true"), nullable=False)

    # Social Campaign & Marketing Attribution
    utm_source = db.Column(db.String(50), nullable=True, index=True)
    utm_medium = db.Column(db.String(50), nullable=True)
    utm_campaign = db.Column(db.String(100), nullable=True)

    # Concurrency control to prevent balance race conditions
    version_id = db.Column(db.Integer, nullable=False, default=1)

    created_at = db.Column(db.DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)

    transactions = db.relationship('Transaction', backref='user', lazy=True, cascade="all, delete-orphan")

    __mapper_args__ = {
        "version_id_col": version_id
    }

    def __repr__(self):
        return f"<User {self.phone} - Balance: NGN {self.wallet_balance}>"


class Transaction(db.Model):
    __tablename__ = 'transactions'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    reference = db.Column(db.String(100), unique=True, nullable=False, index=True)

    # AIRTIME, DATA, CABLE, ELECTRICITY, BETTING, EDU, DEPOSIT
    type = db.Column(db.String(50), nullable=False, index=True)
    amount = db.Column(db.Numeric(10, 2), nullable=False)
    recipient = db.Column(db.String(50), nullable=True)
    provider_name = db.Column(db.String(30), nullable=True, index=True)
    provider_reference = db.Column(db.String(100), nullable=True, index=True)

    # PENDING, SUCCESS, FAILED
    status = db.Column(db.String(20), default='PENDING', nullable=False, index=True)
    description = db.Column(db.String(255), nullable=True)

    # Metadata for storing provider API responses (tokens, PINs, request IDs)
    meta_data = db.Column(db.JSON, default=dict)

    created_at = db.Column(db.DateTime(timezone=True), default=utc_now, nullable=False)

    def __repr__(self):
        return f"<Transaction {self.reference} - {self.type} - {self.status}>"


class InboundMessage(db.Model):
    __tablename__ = "inbound_messages"

    id = db.Column(db.Integer, primary_key=True)
    provider = db.Column(db.String(30), nullable=False, default="whatsapp")
    message_id = db.Column(db.String(200), nullable=False)
    sender = db.Column(db.String(50), nullable=True)
    status = db.Column(db.String(20), nullable=False, default="PROCESSING")
    created_at = db.Column(db.DateTime(timezone=True), default=utc_now, nullable=False)
    processed_at = db.Column(db.DateTime(timezone=True), nullable=True)

    __table_args__ = (
        db.UniqueConstraint("provider", "message_id", name="uq_inbound_provider_message"),
    )


class SavedService(db.Model):
    __tablename__ = 'saved_services'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    service_type = db.Column(db.String(20), nullable=False, index=True)
    label = db.Column(db.String(100), nullable=False)
    provider = db.Column(db.String(50), nullable=True)
    identifier = db.Column(db.String(100), nullable=False)
    service_metadata = db.Column(db.JSON, default=dict)
    created_at = db.Column(db.DateTime(timezone=True), default=utc_now, nullable=False)

    def __repr__(self):
        return f"<SavedService {self.service_type} - {self.label}>"


class ScheduledTask(db.Model):
    __tablename__ = 'scheduled_tasks'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    
    # frequency: e.g. "daily", "weekly", "monthly"
    frequency = db.Column(db.String(20), nullable=False)
    next_run = db.Column(db.DateTime(timezone=True), nullable=False)
    
    # JSON data for the agent's execute_tool
    tool_name = db.Column(db.String(50), nullable=False)
    tool_kwargs = db.Column(db.JSON, nullable=False)
    
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=utc_now, nullable=False)
    
    def __repr__(self):
        return f"<ScheduledTask {self.tool_name} ({self.frequency}) for User {self.user_id}>"


class ServiceMarkup(db.Model):
    __tablename__ = 'service_markups'

    id = db.Column(db.Integer, primary_key=True)
    service_type = db.Column(db.String(20), unique=True, nullable=False, index=True)
    markup_amount = db.Column(db.Numeric(10, 2), default=0.00, nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)


class AdminAuditLog(db.Model):
    __tablename__ = 'admin_audit_logs'

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(100), nullable=False, index=True)
    action = db.Column(db.String(100), nullable=False, index=True)
    success = db.Column(db.Boolean, default=False, nullable=False, index=True)
    reason = db.Column(db.String(255), nullable=True)
    ip_address = db.Column(db.String(45), nullable=True, index=True)
    user_agent = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=utc_now, nullable=False, index=True)

    def __repr__(self):
        return f"<AdminAuditLog {self.username} - {self.action} - {'SUCCESS' if self.success else 'FAILURE'}>"


class PaymentFeeTier(db.Model):
    __tablename__ = 'payment_fee_tiers'

    id = db.Column(db.Integer, primary_key=True)
    label = db.Column(db.String(50), unique=True, nullable=False, index=True)
    min_amount = db.Column(db.Numeric(10, 2), default=0.00, nullable=False)
    max_amount = db.Column(db.Numeric(10, 2), nullable=True)
    fee_percentage = db.Column(db.Numeric(5, 2), default=0.00, nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)


class Referral(db.Model):
    __tablename__ = 'referrals'

    id = db.Column(db.Integer, primary_key=True)
    referrer_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    referred_user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, unique=True, index=True)
    referral_code = db.Column(db.String(30), nullable=False, index=True)
    # PENDING: registered, waiting for first qualifying transaction
    # QUALIFIED: completed qualifying transaction
    # REWARDED: wallet credited
    status = db.Column(db.String(20), default='PENDING', nullable=False, index=True)
    created_at = db.Column(db.DateTime(timezone=True), default=utc_now, nullable=False)
    rewarded_at = db.Column(db.DateTime(timezone=True), nullable=True)

    referrer = db.relationship('User', foreign_keys=[referrer_id], backref=db.backref('referrals_made', lazy=True))
    referred_user = db.relationship('User', foreign_keys=[referred_user_id], backref=db.backref('referral_record', uselist=False))
    reward = db.relationship('ReferralReward', backref='referral', uselist=False, cascade="all, delete-orphan")

    def __repr__(self):
        return f"<Referral {self.referral_code} - Referrer {self.referrer_id} -> Referred {self.referred_user_id} ({self.status})>"


class ReferralReward(db.Model):
    __tablename__ = 'referral_rewards'

    id = db.Column(db.Integer, primary_key=True)
    referral_id = db.Column(db.Integer, db.ForeignKey('referrals.id'), nullable=False, unique=True, index=True)
    referrer_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    referred_user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, unique=True, index=True)
    transaction_id = db.Column(db.Integer, db.ForeignKey('transactions.id'), nullable=True, index=True)
    amount = db.Column(db.Numeric(10, 2), nullable=False)
    status = db.Column(db.String(20), default='CREDITED', nullable=False, index=True)
    created_at = db.Column(db.DateTime(timezone=True), default=utc_now, nullable=False)

    referrer = db.relationship('User', foreign_keys=[referrer_id], backref=db.backref('rewards_received', lazy=True))
    referred_user = db.relationship('User', foreign_keys=[referred_user_id])
    transaction = db.relationship('Transaction', backref=db.backref('referral_reward_earned', uselist=False))

    def __repr__(self):
        return f"<ReferralReward NGN {self.amount} for Referrer {self.referrer_id} (Tx: {self.transaction_id})>"


class MarketingContent(db.Model):
    __tablename__ = 'marketing_content'

    id = db.Column(db.Integer, primary_key=True)
    content_type = db.Column(db.String(50), default='DAILY_DEAL', nullable=False, index=True)
    target_date = db.Column(db.Date, nullable=False, index=True)
    network = db.Column(db.String(30), nullable=False, index=True)
    plan_name = db.Column(db.String(150), nullable=False)
    plan_code = db.Column(db.String(100), nullable=False)
    data_size = db.Column(db.String(50), nullable=True)
    validity = db.Column(db.String(50), nullable=True)
    price = db.Column(db.Numeric(10, 2), nullable=False)
    headline = db.Column(db.String(255), nullable=True)
    caption = db.Column(db.Text, nullable=True)
    full_caption = db.Column(db.Text, nullable=False)
    # GENERATED, USED, ARCHIVED
    status = db.Column(db.String(20), default='GENERATED', nullable=False, index=True)
    created_at = db.Column(db.DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)

    __table_args__ = (
        db.UniqueConstraint("content_type", "target_date", name="uq_marketing_content_type_date"),
    )

    def __repr__(self):
        return f"<MarketingContent {self.content_type} {self.target_date} - {self.network} {self.data_size}>"


class MarketingCampaign(db.Model):
    __tablename__ = 'marketing_campaigns'

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(150), nullable=False)
    segment = db.Column(db.String(50), nullable=False, index=True)  # 7_DAYS, 14_DAYS, 30_DAYS, CUSTOM
    channel = db.Column(db.String(20), default='BOTH', nullable=False)  # EMAIL, WHATSAPP, BOTH
    template_body = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), default='DRAFT', nullable=False, index=True)  # DRAFT, QUEUED, APPROVED, COMPLETED, CANCELLED
    total_recipients = db.Column(db.Integer, default=0, nullable=False)
    sent_count = db.Column(db.Integer, default=0, nullable=False)
    failed_count = db.Column(db.Integer, default=0, nullable=False)
    scheduled_at = db.Column(db.DateTime(timezone=True), nullable=True, index=True)
    created_at = db.Column(db.DateTime(timezone=True), default=utc_now, nullable=False)

    messages = db.relationship('MarketingMessage', backref='campaign', lazy=True, cascade="all, delete-orphan")

    def __repr__(self):
        return f"<MarketingCampaign {self.title} ({self.segment}) - {self.status}>"


class MarketingMessage(db.Model):
    __tablename__ = 'marketing_messages'

    id = db.Column(db.Integer, primary_key=True)
    campaign_id = db.Column(db.Integer, db.ForeignKey('marketing_campaigns.id'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    channel = db.Column(db.String(20), nullable=False, index=True)  # EMAIL, WHATSAPP
    recipient = db.Column(db.String(120), nullable=False)
    subject = db.Column(db.String(255), nullable=True)
    message_body = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), default='DRAFT', nullable=False, index=True)  # DRAFT, QUEUED, APPROVED, SENT, FAILED, CANCELLED
    error_message = db.Column(db.String(255), nullable=True)
    sent_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=utc_now, nullable=False)

    user = db.relationship('User', backref=db.backref('marketing_messages', lazy=True))

    def __repr__(self):
        return f"<MarketingMessage {self.channel} -> {self.recipient} ({self.status})>"


class MarketingSetting(db.Model):
    __tablename__ = 'marketing_settings'

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(100), unique=True, nullable=False, index=True)
    value = db.Column(db.Text, nullable=False)
    description = db.Column(db.String(255), nullable=True)
    updated_at = db.Column(db.DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)

    def __repr__(self):
        return f"<MarketingSetting {self.key}={self.value}>"


class SupportTicket(db.Model):
    __tablename__ = 'support_tickets'

    id = db.Column(db.Integer, primary_key=True)
    ticket_code = db.Column(db.String(50), unique=True, nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True, index=True)
    customer_phone = db.Column(db.String(30), nullable=False, index=True)
    reference = db.Column(db.String(100), nullable=True, index=True)
    service_type = db.Column(db.String(50), nullable=False, default="VTU")
    recipient = db.Column(db.String(50), nullable=True)
    category = db.Column(db.String(100), nullable=True)
    description = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), nullable=False, default="OPEN", index=True)  # OPEN, IN_PROGRESS, RESOLVED
    admin_notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)
    resolved_at = db.Column(db.DateTime(timezone=True), nullable=True)

    user = db.relationship('User', backref=db.backref('support_tickets', lazy=True))

    def __repr__(self):
        return f"<SupportTicket {self.ticket_code} ({self.customer_phone}) - {self.status}>"


class SupportMessage(db.Model):
    """Durable two-way WhatsApp support transcript, linked to a ticket when one exists."""
    __tablename__ = "support_messages"

    id = db.Column(db.Integer, primary_key=True)
    ticket_id = db.Column(db.Integer, db.ForeignKey("support_tickets.id"), nullable=True, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    customer_phone = db.Column(db.String(30), nullable=False, index=True)
    direction = db.Column(db.String(12), nullable=False)  # INBOUND or OUTBOUND
    body = db.Column(db.Text, nullable=False)
    provider_message_id = db.Column(db.String(200), unique=True, nullable=True, index=True)
    delivery_status = db.Column(db.String(20), nullable=False, default="RECEIVED")
    created_at = db.Column(db.DateTime(timezone=True), default=utc_now, nullable=False, index=True)

    ticket = db.relationship("SupportTicket", backref=db.backref("messages", lazy=True, order_by="SupportMessage.created_at"))
    user = db.relationship("User", backref=db.backref("support_messages", lazy=True))

    def __repr__(self):
        return f"<SupportMessage {self.direction} {self.customer_phone}>"


class VisitorLog(db.Model):
    __tablename__ = 'visitor_logs'

    id = db.Column(db.Integer, primary_key=True)
    visitor_id = db.Column(db.String(64), nullable=False, index=True)  # Anonymous unique visitor session token
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True, index=True)  # Null if not signed up
    path = db.Column(db.String(255), nullable=False)
    source = db.Column(db.String(100), nullable=False, default="Direct", index=True)  # e.g. WhatsApp, Google, Instagram, Direct
    referrer = db.Column(db.String(500), nullable=True)
    utm_source = db.Column(db.String(100), nullable=True)
    utm_medium = db.Column(db.String(100), nullable=True)
    utm_campaign = db.Column(db.String(100), nullable=True)
    user_agent = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=utc_now, nullable=False, index=True)

    user = db.relationship('User', backref=db.backref('visit_logs', lazy=True))

    def __repr__(self):
        auth_status = f"User #{self.user_id}" if self.user_id else "Guest"
        return f"<VisitorLog {self.path} from {self.source} ({auth_status})>"

class PushSubscription(db.Model):
    __tablename__ = 'push_subscriptions'

    id = db.Column(db.Integer, primary_key=True)
    endpoint = db.Column(db.Text, unique=True, nullable=False, index=True)
    p256dh = db.Column(db.String(255), nullable=False)
    auth = db.Column(db.String(255), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True, index=True)
    user_agent = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=utc_now, nullable=False)

    user = db.relationship('User', backref=db.backref('push_subscriptions', lazy=True))

    def __repr__(self):
        auth_status = f"User #{self.user_id}" if self.user_id else "Guest"
        return f"<PushSubscription {self.endpoint[:30]}... ({auth_status})>"

class UserNotification(db.Model):
    __tablename__ = 'user_notifications'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    title = db.Column(db.String(150), nullable=False)
    message = db.Column(db.Text, nullable=False)
    notification_type = db.Column(db.String(40), default="SYSTEM", nullable=False)
    link_url = db.Column(db.String(255), nullable=True)
    is_read = db.Column(db.Boolean, default=False, nullable=False, index=True)
    created_at = db.Column(db.DateTime(timezone=True), default=utc_now, nullable=False, index=True)

    user = db.relationship('User', backref=db.backref('notifications', lazy='dynamic', cascade='all, delete-orphan'))

    def __repr__(self):
        return f"<UserNotification #{self.id} for User #{self.user_id}: {self.title}>"


class SocialTrafficClick(db.Model):
    __tablename__ = 'social_traffic_clicks'

    id = db.Column(db.Integer, primary_key=True)
    utm_source = db.Column(db.String(50), nullable=False, index=True)
    utm_medium = db.Column(db.String(50), default="social")
    utm_campaign = db.Column(db.String(100), nullable=True, index=True)
    landing_path = db.Column(db.String(255), default="/")
    ip_hash = db.Column(db.String(64), nullable=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=utc_now, nullable=False, index=True)

    def __repr__(self):
        return f"<SocialTrafficClick #{self.id}: {self.utm_source} -> {self.landing_path}>"


class PlanPriceOverride(db.Model):
    __tablename__ = 'plan_price_overrides'

    id = db.Column(db.Integer, primary_key=True)
    service_type = db.Column(db.String(30), nullable=False, index=True)
    plan_code = db.Column(db.String(100), nullable=False, index=True)
    plan_name = db.Column(db.String(255), nullable=True)
    custom_cost = db.Column(db.Numeric(10, 2), nullable=True)
    custom_price = db.Column(db.Numeric(10, 2), nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)

    __table_args__ = (
        db.UniqueConstraint('service_type', 'plan_code', name='uq_service_plan_override'),
    )

    def __repr__(self):
        return f"<PlanPriceOverride {self.service_type}:{self.plan_code} cost=₦{self.custom_cost} sell=₦{self.custom_price}>"



