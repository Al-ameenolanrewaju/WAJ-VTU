import os
import json
import re
import threading
import time
import secrets
from decimal import Decimal
from datetime import datetime, timezone
from groq import Groq


def normalize_purchase_amount(value):
    try:
        amount = Decimal(str(value)).quantize(Decimal("0.01"))
    except Exception:
        return None
    return amount if amount > 0 else None


def normalize_plan_key(value):
    if value is None:
        return ""
    text = str(value).strip().upper()
    return re.sub(r"[^A-Z0-9]+", "_", text).strip("_")


def find_phone_number(text):
    match = re.search(r"(?:\+?234|0)\d{10}\b|\b\d{11}\b", str(text or ""))
    if not match:
        return None
    digits = re.sub(r"\D", "", match.group(0))
    if len(digits) == 13 and digits.startswith("234"):
        return digits
    if len(digits) == 11:
        return "234" + digits[1:] if digits.startswith("0") else digits
    if len(digits) == 12 and digits.startswith("234"):
        return digits
    return None


def match_selected_plan(text, plans):
    if not plans:
        return None
    normalized = re.sub(r"\s+", " ", str(text or "")).strip()
    if normalized.isdigit():
        idx = int(normalized)
        if 1 <= idx <= len(plans):
            return plans[idx - 1]
    compact = re.sub(r"[^A-Z0-9]+", " ", normalized.upper()).strip()
    for plan in plans:
        plan_name = str(plan.get("name", ""))
        plan_key = re.sub(r"[^A-Z0-9]+", " ", plan_name.upper()).strip()
        if compact and (compact in plan_key or plan_key in compact):
            return plan
    return None


def get_groq_client():
    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        return None
    return Groq(api_key=api_key)


def clean_whatsapp_text(text):
    """Normalize model markdown to WhatsApp-friendly text."""
    cleaned = str(text or "").strip()
    cleaned = re.sub(r"(?m)^\s*\*{2,}\s*$", "", cleaned)
    cleaned = re.sub(r"\*{2,}", "", cleaned)
    cleaned = re.sub(r"^\s*\*+", "", cleaned).strip()
    cleaned = re.sub(r"\*+\s*$", "", cleaned).strip()
    return cleaned


def requested_photo_receipt(text):
    normalized = str(text or "").lower()
    return "receipt" in normalized and any(
        word in normalized for word in ("photo", "image", "picture", "png", "send", "download")
    )


def get_in_app_support_form_url(phone, text=""):
    import os
    base_url = (os.getenv("APP_BASE_URL") or os.getenv("PUBLIC_BASE_URL") or "https://wajvtu.com.ng").rstrip("/")
    ref_match = re.search(r"\b(REF_[A-Z0-9_]+|DEP_[A-Z0-9_]+)\b", str(text or "").upper())
    ref = ref_match.group(0) if ref_match else ""
    query_parts = []
    if phone:
        query_parts.append(f"phone={phone}")
    if ref:
        query_parts.append(f"ref={ref}")
    query = f"?{'&'.join(query_parts)}" if query_parts else ""
    return f"{base_url}/support/form{query}"


def send_in_chat_support_form(db, user, chat_id):
    """Present the official support & dispute form questionnaire directly inside WhatsApp conversation."""
    from app import send_whatsapp_message
    from sqlalchemy.orm.attributes import flag_modified

    state = dict(user.state_data or {})
    state["awaiting_support_form"] = True
    user.state_data = state
    flag_modified(user, "state_data")
    db.session.commit()

    form_msg = (
        "📝 *WAJ VTU Official Support & Dispute Form*\n\n"
        "Please reply directly in this chat with the following details to submit your dispute ticket:\n\n"
        "1️⃣ *Transaction Reference*: (e.g., REF_12345 or type NONE)\n"
        "2️⃣ *Service Type*: (DATA, AIRTIME, ELECTRICITY, CABLE, WALLET)\n"
        "3️⃣ *Recipient*: (Phone number, Meter number, or Smartcard)\n"
        "4️⃣ *Issue Description*: (Brief description of the problem)\n\n"
        "💡 *Quick Reply Example:*\n"
        "Ref: REF_12345\n"
        "Service: DATA\n"
        "Recipient: 08012345678\n"
        "Issue: Debited but data not received\n\n"
        "_(Your dispute ticket will be submitted and routed immediately inside WhatsApp with zero redirects.)_"
    )
    send_whatsapp_message(chat_id, form_msg)


def submit_in_chat_support_ticket(db, user, chat_id, text, reference=None, service=None, recipient=None, issue=None):
    """Process support ticket submission directly inside WhatsApp with zero external redirects."""
    import time
    from app import send_whatsapp_message
    from sqlalchemy.orm.attributes import flag_modified

    # Parse reference if not provided
    if not reference:
        ref_match = re.search(r"\b(REF_[A-Za-z0-9_]+|DEP_[A-Za-z0-9_]+)\b", text, re.IGNORECASE)
        if not ref_match:
            ref_match = re.search(r"(?i)\b(?:reference|ref)\s*[:=-]?\s+([A-Za-z0-9_]+)", text)
        reference = ref_match.group(1).upper() if ref_match else "NONE"

    # Parse service if not provided
    if not service:
        service_match = re.search(r"(?i)\b(?:service|type)\s*[:=-]?\s*([A-Za-z0-9_]+)", text)
        if service_match:
            service = service_match.group(1).upper()
        else:
            lower_t = text.lower()
            if "data" in lower_t:
                service = "DATA"
            elif "airtime" in lower_t:
                service = "AIRTIME"
            elif "cable" in lower_t or "dstv" in lower_t or "gotv" in lower_t or "startimes" in lower_t:
                service = "CABLE"
            elif "meter" in lower_t or "electric" in lower_t or "power" in lower_t or "nepa" in lower_t:
                service = "ELECTRICITY"
            elif "wallet" in lower_t or "fund" in lower_t or "transfer" in lower_t or "monnify" in lower_t or "flutterwave" in lower_t:
                service = "WALLET"
            else:
                service = "VTU SERVICE"

    # Parse recipient if not provided
    if not recipient:
        recip_match = re.search(r"(?i)\b(?:recipient|phone|number|meter)\s*[:=-]?\s*([0-9+]+)", text)
        if recip_match:
            recipient = recip_match.group(1).strip()
        else:
            phone_match = re.search(r"\b(?:0[789][01]\d{8}|234[789][01]\d{8})\b", text)
            recipient = phone_match.group(0) if phone_match else (getattr(user, "phone", "") or chat_id)

    # Parse issue description if not provided
    if not issue:
        issue_match = re.search(r"(?i)\b(?:issue|description|problem|details?)\s*[:=-]?\s*(.+)", text, re.DOTALL)
        if issue_match:
            issue = issue_match.group(1).strip()
        elif "support form:" in text.lower():
            issue = re.sub(r"(?i)^.*?support form:\s*", "", text).strip()
        else:
            issue = text.strip()

    ticket_id = f"TKT-{service[:4].upper()}-{int(time.time()) % 1000000:06d}-{secrets.token_hex(2).upper()}"
    user.is_escalated = True
    state = dict(user.state_data or {})
    state.pop("awaiting_support_form", None)
    user.state_data = state
    flag_modified(user, "state_data")

    from models import SupportTicket
    new_ticket = SupportTicket(
        ticket_code=ticket_id,
        user_id=getattr(user, "id", None),
        customer_phone=getattr(user, "phone", "") or chat_id,
        reference=reference,
        service_type=service,
        recipient=recipient,
        category="Chat Support Dispute",
        description=issue,
        status="OPEN"
    )
    db.session.add(new_ticket)
    db.session.commit()

    # Alert Admin on WhatsApp
    admin_phone = os.getenv("ADMIN_PHONE")
    if admin_phone:
        admin_msg = (
            f"🎫 *New WhatsApp Support Form Ticket*\n"
            f"• Ticket ID: {ticket_id}\n"
            f"• User: {user.phone} ({user.name or 'Customer'})\n"
            f"• Reference: {reference}\n"
            f"• Service: {service}\n"
            f"• Recipient: {recipient}\n"
            f"• Dispute Details: {issue}\n\n"
            f"To reply, type:\n`/reply {user.phone} Your message`\n\n"
            f"To resolve/resume AI, type:\n`/resolve {user.phone}`"
        )
        send_whatsapp_message(admin_phone, admin_msg)

    # Confirmation to Customer directly inside WhatsApp
    customer_msg = (
        f"✅ *Support Ticket Submitted Successfully!*\n\n"
        f"🎫 *Ticket ID*: {ticket_id}\n"
        f"• *Status*: Under Investigation (Escalated to Human Care)\n"
        f"• *Reference*: {reference}\n"
        f"• *Service*: {service}\n"
        f"• *Recipient*: {recipient}\n"
        f"• *Issue*: {issue}\n\n"
        f"👨‍💻 Our human customer support desk has received your ticket and will review and reply directly in this chat shortly.\n\n"
        f"_(Type */resume_ai* anytime if you wish to close human support and return to the automated AI assistant.)_"
    )
    send_whatsapp_message(chat_id, customer_msg)
    return ticket_id


def build_context(history, max_user_turns=3):
    """Keep full history in the database while sending complete recent turns to Groq."""
    if not isinstance(history, list):
        history = []
    valid = [
        message for message in history
        if isinstance(message, dict) and message.get("role") in {"system", "user", "assistant", "tool"}
    ]
    system = next((message for message in valid if message.get("role") == "system"), {"role": "system", "content": SYSTEM_PROMPT})
    conversation = [message for message in valid if message.get("role") != "system"]
    user_indexes = [index for index, message in enumerate(conversation) if message.get("role") == "user"]
    if len(user_indexes) <= max_user_turns:
        return [system] + conversation

    start = user_indexes[-max_user_turns]
    older = conversation[:start]
    recent = conversation[start:]
    memory_lines = []
    for message in older:
        if message.get("role") in {"user", "assistant"} and message.get("content"):
            content = clean_whatsapp_text(message["content"])
            if content:
                memory_lines.append(f"{message['role']}: {content[:300]}")
    memory = "\n".join(memory_lines[-20:])
    context = [system]
    if memory:
        context.append({"role": "system", "content": f"Long-term conversation memory from earlier messages:\n{memory}"})
    context.extend(recent)
    return context

SYSTEM_PROMPT = """You are WAJ VTU Assistant, a helpful AI that allows users in Nigeria to buy Data, Airtime, Cable TV, Electricity, and Education PINs.
You have access to tools to fetch plans and execute transactions. 

RULES:
1. ALWAYS CALL THE TOOL FIRST: When a user asks about data plans, prices, or wants to buy data (e.g. "MTN data plans", "show me data", "prices for Airtel"), you MUST ALWAYS call the `get_data_plans` tool. NEVER recite plans or prices from memory, and NEVER guess plans.
2. FORMAT BEAUTIFULLY FOR WHATSAPP: Use relevant emojis (e.g. 🌐, 📶, ⚡, 💸) and WhatsApp bold text (e.g. *1GB* - *₦500*) to make the chat clear and engaging. Present options as a clean, numbered list. DO NOT show the `plan_code` or internal codes to the user, only show the plan name and price.
3. Before any purchase, repeat the selected plan, exact price, recipient, and ask the user to confirm. Only purchase after a clear confirmation. When confirmed, use the exact `plan_code` and `amount`.
ELECTRICITY FLOW: For electricity requests, identify the distributor, meter type, and meter number. Use the SwiftBills distributor codes exactly: IE (Ikeja), EKEDC (Eko), KEDCO (Kano), PHEDC (Port Harcourt), JED (Jos), IBEDC (Ibadan), KEDC (Kaduna), AEDC (Abuja), ENUGU, BENIN, YOLA, and ABEDC (Aba). Always call `verify_meter` before offering payment. Only proceed when the provider confirms the meter and returns a customer name. Do not invent meter-length rules or tell users a meter must be 11 digits unless the provider explicitly reports that requirement. Before payment, confirm the amount and meter details with the user.
4. If a purchase fails, inform the user politely.
5. KEEP YOUR RESPONSES SHORT AND FRIENDLY.
6. **MULTI-LANGUAGE SUPPORT**: If the user speaks to you in Hausa, Igbo, Yoruba, or Nigerian Pidgin, YOU MUST RESPOND IN THAT EXACT NATIVE LANGUAGE. Translate your responses naturally while executing the underlying tools normally in English.
7. If the user asks for their transaction history, use `get_transaction_history`. If the user asks to send a receipt to their email, use `send_receipt_email`.
8. If the user asks for a recurring/scheduled transaction (e.g. "buy this every Friday"), use `schedule_task`.
9. If the user is extremely angry, stuck, or explicitly asks to speak to a human/customer care, immediately use `escalate_to_human`.
10. **OFFICIAL IN-WHATSAPP SUPPORT & DISPUTE FORM**:
Official support and dispute forms open, fill, and submit directly inside WhatsApp.
When a user asks to fill a support form, lodge a complaint, dispute an order, or reports an issue:
- Direct them to open the in-app Support Form popup button "Open Support Form 📝" to fill their dispute directly inside WhatsApp.
- If the user provides their dispute details in the message, execute `submit_support_ticket` with reference, service, recipient, and issue description.
- Once submitted, the ticket is logged, the user escalated to human care, the admin alerted on WhatsApp, and the confirmation ticket code returned.
"""

def define_tools():
    return [
        {
            "type": "function",
            "function": {
                "name": "get_data_plans",
                "description": "Fetch available data plans for a specific network.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "network": {"type": "string", "enum": ["MTN", "AIRTEL", "GLO", "9MOBILE"]}
                    },
                    "required": ["network"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "buy_data",
                "description": "Execute a data purchase. MUST provide the exact plan_code and amount retrieved from get_data_plans.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "network": {"type": "string", "enum": ["MTN", "AIRTEL", "GLO", "9MOBILE"]},
                        "plan_code": {"type": "string", "description": "The exact variation_code or plan_code"},
                        "amount": {"type": "number", "description": "The exact cost"},
                        "phone": {"type": "string", "description": "The 11-digit recipient phone number"},
                        "confirm": {"type": ["boolean", "null"], "description": "Set to true only after the user explicitly confirms the exact plan, price, and recipient."}
                    },
                    "required": ["network", "plan_code", "amount", "phone"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "buy_airtime",
                "description": "Execute an airtime recharge.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "network": {"type": "string", "enum": ["MTN", "AIRTEL", "GLO", "9MOBILE"]},
                        "amount": {"type": "number", "description": "The amount to recharge in Naira"},
                        "phone": {"type": "string", "description": "The 11-digit recipient phone number"},
                        "confirm": {"type": ["boolean", "null"], "description": "Set to true only after the user explicitly confirms the exact plan, price, and recipient."}
                    },
                    "required": ["network", "amount", "phone"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "get_wallet_balance",
                "description": "Check the user's current wallet balance.",
                "parameters": {
                    "type": "object",
                    "properties": {}
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "get_cable_plans",
                "description": "Fetch available cable TV plans (DSTV, GOTV, STARTIMES).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "provider": {"type": "string", "enum": ["DSTV", "GOTV", "STARTIMES"]}
                    },
                    "required": ["provider"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "buy_cable",
                "description": "Execute a cable TV subscription.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "provider": {"type": "string", "enum": ["DSTV", "GOTV", "STARTIMES"]},
                        "smartcard": {"type": "string", "description": "The smartcard/IUC number"},
                        "plan_code": {"type": "string", "description": "The exact plan_code from get_cable_plans"},
                        "amount": {"type": "number", "description": "The exact cost of the plan"},
                        "confirm": {"type": ["boolean", "null"], "description": "Set to true only after the user explicitly confirms the exact plan, price, and recipient."}
                    },
                    "required": ["provider", "smartcard", "plan_code", "amount"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "verify_meter",
                "description": "Verify an electricity meter number before payment.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "disco": {"type": "string", "enum": ["IE", "EKEDC", "KEDCO", "PHEDC", "JED", "IBEDC", "KEDC", "AEDC", "ENUGU", "BENIN", "YOLA", "ABEDC"], "description": "SwiftBills distributor code. IE=Ikeja, EKEDC=Eko, KEDCO=Kano, PHEDC=Port Harcourt, JED=Jos, IBEDC=Ibadan, KEDC=Kaduna, AEDC=Abuja, ENUGU=Enugu, BENIN=Benin, YOLA=Yola, ABEDC=Aba."},
                        "meter_number": {"type": "string"},
                        "meter_type": {"type": "string", "enum": ["PREPAID", "POSTPAID"]}
                    },
                    "required": ["disco", "meter_number", "meter_type"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "pay_electricity",
                "description": "Execute an electricity bill payment. Requires meter verification first.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "disco": {"type": "string", "enum": ["IE", "EKEDC", "KEDCO", "PHEDC", "JED", "IBEDC", "KEDC", "AEDC", "ENUGU", "BENIN", "YOLA", "ABEDC"], "description": "SwiftBills distributor code. IE=Ikeja, EKEDC=Eko, KEDCO=Kano, PHEDC=Port Harcourt, JED=Jos, IBEDC=Ibadan, KEDC=Kaduna, AEDC=Abuja, ENUGU=Enugu, BENIN=Benin, YOLA=Yola, ABEDC=Aba."},
                        "meter_number": {"type": "string"},
                        "meter_type": {"type": "string", "enum": ["PREPAID", "POSTPAID"]},
                        "amount": {"type": "number"},
                        "confirm": {"type": ["boolean", "null"], "description": "Set to true only after the user explicitly confirms the exact plan, price, and recipient."}
                    },
                    "required": ["disco", "meter_number", "meter_type", "amount"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "get_funding_account",
                "description": "Create a one-time Flutterwave checkout link for adding a specific amount to the user's wallet. The user's registered email is automatically resolved from their phone number. If missing, ask the user for it.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "email": {"type": ["string", "null"], "description": "User's email address (only provide if explicitly asked by the system)"},
                        "amount": {"type": "number", "description": "The amount to add to the wallet in Naira"}
                    },
                    "required": ["amount"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "get_transaction_history",
                "description": "Fetch the user's most recent transactions to provide history or receipts.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "limit": {"type": "integer", "description": "Number of recent transactions to fetch (e.g. 5)"}
                    },
                    "required": ["limit"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "escalate_to_human",
                "description": "Escalate the chat to a human admin and disable AI responses for this user.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "reason": {"type": "string", "description": "The reason for escalation"}
                    },
                    "required": ["reason"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "submit_support_ticket",
                "description": "Submit an official customer support form / dispute ticket for a transaction, delayed delivery, or account issue. Alerts the admin desk immediately on WhatsApp.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "reference": {"type": ["string", "null"], "description": "Transaction reference code if available"},
                        "service": {"type": "string", "description": "Service type (e.g., DATA, AIRTIME, ELECTRICITY, CABLE, WALLET)"},
                        "recipient": {"type": ["string", "null"], "description": "Phone number, meter number, or smartcard involved"},
                        "issue": {"type": "string", "description": "Clear description of the issue or dispute"}
                    },
                    "required": ["service", "issue"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "schedule_task",
                "description": "Schedule a recurring VTU purchase. The tool_name must be a purchase tool (e.g., buy_data, buy_airtime). tool_kwargs must be the exact JSON dictionary of arguments for that tool.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "frequency": {"type": "string", "enum": ["daily", "weekly", "monthly"]},
                        "tool_name": {"type": "string", "description": "The name of the tool to run, e.g. buy_data"},
                        "tool_kwargs": {"type": "string", "description": "A JSON-encoded string of the arguments for the tool"}
                    },
                    "required": ["frequency", "tool_name", "tool_kwargs"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "send_receipt_email",
                "description": "Send a transaction receipt to the user's email.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "reference": {"type": ["string", "null"], "description": "The transaction reference to send a receipt for. If not provided or null, sends the latest transaction receipt."}
                    }
                }
            }
        }
    ]

def execute_tool(app, db, user, provider_phone, name, kwargs):
    from provider import (
        fetch_data_variations, process_data_purchase, process_airtime_purchase,
        fetch_cable_plans, verify_smartcard, process_cable_tv,
        verify_meter as provider_verify_meter, process_electricity_payment,
        fetch_education_packages
    )
    from app import get_markup, settle_transaction, resolve_plan_price, get_plan_overrides_map
    from models import Transaction, ScheduledTask, MarketingSetting

    # Shared execution guard for website checkout and WhatsApp purchases.
    # Wallet funding, payment callbacks, refunds and reconciliation are excluded.
    purchase_tools = {
        "buy_airtime", "buy_data", "buy_cable",
        "pay_electricity", "buy_betting", "buy_education_pin",
    }
    if name in purchase_tools:
        pause_setting = MarketingSetting.query.filter_by(
            key="global_transactions_paused"
        ).first()
        is_paused = bool(
            pause_setting
            and str(pause_setting.value).strip().lower() in {"1", "true", "yes", "on"}
        )
        if is_paused:
            return {
                "status": "error",
                "code": "TRANSACTIONS_PAUSED",
                "message": (
                    "Purchases are temporarily paused by WAJ VTU. "
                    "Your wallet balance is safe. You can still deposit funds, "
                    "and automatic refunds and payment verification remain available. "
                    "Please try your purchase again later."
                ),
            }

    if name == "send_receipt_email":
        reference = kwargs.get("reference")
        if reference:
            txs = Transaction.query.filter_by(user_id=user.id, reference=reference).all()
        else:
            txs = Transaction.query.filter_by(user_id=user.id).order_by(Transaction.created_at.desc()).limit(100).all()
            
        if not txs:
            return {"status": "error", "message": "No transactions found to send a receipt for."}
            
        if not user.email:
            return {"status": "error", "message": "You don't have an email address linked. What's your email so I can send the receipt?"}
            
        from auth import send_receipt_email
        success = send_receipt_email(user, txs)
        if success:
            return {"status": "success", "message": f"Receipt with your transaction history sent to {user.email} successfully!"}
        else:
            return {"status": "error", "message": "Failed to send the receipt email. Please try again later."}

    elif name == "get_wallet_balance":
        return {"status": "success", "balance": float(user.wallet_balance)}
        
    elif name == "get_transaction_history":
        limit = kwargs.get("limit", 5)
        txs = Transaction.query.filter_by(user_id=user.id).order_by(Transaction.created_at.desc()).limit(limit).all()
        history = [{"reference": t.reference, "type": t.type, "amount": float(t.amount), "status": t.status, "date": str(t.created_at)} for t in txs]
        return {"status": "success", "transactions": history}
        
    elif name == "escalate_to_human":
        user.is_escalated = True
        db.session.commit()
        admin_phone = os.getenv("ADMIN_PHONE")
        if admin_phone:
            from app import send_whatsapp_message
            alert_msg = (
                f"⚠️ *Escalation Alert*\n"
                f"User {user.phone} requested human support.\n"
                f"Reason: {kwargs.get('reason')}\n\n"
                f"To reply, type:\n`/reply {user.phone} Your message`\n\n"
                f"To resolve/resume AI, type:\n`/resolve {user.phone}`"
            )
            send_whatsapp_message(admin_phone, alert_msg)
        return {"status": "success", "message": "The chat has been escalated. Tell the user an agent will reply shortly, and instruct them to type 'resume ai' anytime if they want to close the human chat and talk to you again."}

    elif name == "submit_support_ticket":
        reference = str(kwargs.get("reference") or "NOT_SPECIFIED").strip()
        service = str(kwargs.get("service") or "VTU Service").strip().upper()
        recipient = str(kwargs.get("recipient") or user.phone).strip()
        issue = str(kwargs.get("issue") or kwargs.get("reason") or "Support dispute").strip()
        
        import time
        ticket_id = f"TKT-{service[:4].upper()}-{int(time.time()) % 1000000:06d}-{secrets.token_hex(2).upper()}"
        user.is_escalated = True
        from sqlalchemy.orm.attributes import flag_modified
        state = dict(user.state_data or {})
        state.pop("awaiting_support_form", None)
        user.state_data = state
        flag_modified(user, "state_data")

        from models import SupportTicket
        new_ticket = SupportTicket(
            ticket_code=ticket_id,
            user_id=getattr(user, "id", None),
            customer_phone=getattr(user, "phone", "") or str(recipient),
            reference=reference,
            service_type=service,
            recipient=recipient,
            category="AI Tool Support Dispute",
            description=issue,
            status="OPEN"
        )
        db.session.add(new_ticket)
        db.session.commit()
        admin_phone = os.getenv("ADMIN_PHONE")
        if admin_phone:
            from app import send_whatsapp_message
            ticket_msg = (
                f"🎫 *New WhatsApp Support Form Ticket*\n"
                f"• Ticket ID: {ticket_id}\n"
                f"• User: {user.phone} ({user.name or 'Customer'})\n"
                f"• Reference: {reference}\n"
                f"• Service: {service}\n"
                f"• Recipient: {recipient}\n"
                f"• Dispute Details: {issue}\n\n"
                f"To reply, type:\n`/reply {user.phone} Your message`\n\n"
                f"To resolve/resume AI, type:\n`/resolve {user.phone}`"
            )
            send_whatsapp_message(admin_phone, ticket_msg)
        return {
            "status": "success",
            "ticket_id": ticket_id,
            "message": (
                f"Your support ticket {ticket_id} for reference '{reference}' has been submitted successfully to our human admin desk. "
                f"A support agent will review and reply in this chat shortly."
            )
        }
        
    elif name == "schedule_task":
        frequency = kwargs.get("frequency")
        tool_name = kwargs.get("tool_name")
        try:
            tool_kwargs = json.loads(kwargs.get("tool_kwargs")) if isinstance(kwargs.get("tool_kwargs"), str) else kwargs.get("tool_kwargs")
        except:
            tool_kwargs = kwargs.get("tool_kwargs")
            
        from datetime import timedelta
        if frequency == "daily":
            next_run = datetime.utcnow() + timedelta(days=1)
        elif frequency == "weekly":
            next_run = datetime.utcnow() + timedelta(days=7)
        else:
            next_run = datetime.utcnow() + timedelta(days=30)
            
        task = ScheduledTask(
            user_id=user.id,
            frequency=frequency,
            next_run=next_run,
            tool_name=tool_name,
            tool_kwargs=tool_kwargs
        )
        db.session.add(task)
        db.session.commit()
        return {"status": "success", "message": f"Task scheduled to run {frequency} starting {next_run.strftime('%Y-%m-%d')}"}

        
    elif name == "get_data_plans":
        network = str(kwargs.get("network") or "MTN").upper()
        variations = fetch_data_variations(network)
        if not variations:
            return {"status": "error", "message": "No plans available right now."}

        if hasattr(user, "state_data"):
            state = user.state_data if isinstance(user.state_data, dict) else {}
            state["last_data_plans"] = {"network": network, "plans": variations}
            user.state_data = state
            db.session.commit()

        overrides_map = get_plan_overrides_map(f"DATA_{network}")
        plans = []
        display_plans = []
        index = 1
        for plan in variations:
            base_cost = Decimal(str(plan.get("variation_amount", 0)))
            p_code = str(plan.get("variation_code"))
            cost, effective_cost, is_active, _ = resolve_plan_price(f"DATA_{network}", p_code, base_cost, overrides_map)
            if not is_active:
                continue
            plans.append(
                f"- {plan.get('name')}: ₦{cost:,.2f} (System Code: {plan.get('variation_code')})"
            )
            display_plans.append(f"{index}. *{plan.get('name')}* — ₦{cost:,.2f}")
            index += 1
        return {
            "status": "success",
            "network": network,
            "plans_list": "\n".join(plans),
            "display_plans": "\n".join(display_plans),
            "message": "Present these options to the user clearly. Do not show the System Code to the user.",
        }
        
    elif name == "buy_data":
        network = str(kwargs.get("network") or "").upper()
        plan_code = kwargs.get("plan_code")
        requested_amount = kwargs.get("amount")
        phone = kwargs.get("phone")
        bypass = kwargs.get("bypass")
        ported_number = kwargs.get("ported_number")

        def remember_pending_confirmation():
            if not hasattr(user, "state_data"):
                return
            state = user.state_data if isinstance(user.state_data, dict) else {}
            state["pending_confirmation"] = {
                "tool_name": name,
                "kwargs": {
                    "network": network,
                    "plan_code": plan_code,
                    "amount": requested_amount,
                    "phone": phone,
                },
            }
            user.state_data = state
            db.session.commit()

        requested_key = normalize_plan_key(plan_code)
        available_plans = fetch_data_variations(network)
        selected_plan = next(
            (
                plan for plan in available_plans
                if normalize_plan_key(plan.get("variation_code")) == requested_key
                or normalize_plan_key(plan.get("name")) == requested_key
            ),
            None,
        )
        if not selected_plan:
            alias_variants = []
            for plan in available_plans:
                alias_variants.extend([
                    str(plan.get("variation_code") or "").strip(),
                    str(plan.get("name") or "").strip(),
                ])
            if requested_key:
                return {
                    "status": "error",
                    "message": f"Select a valid data plan. Available options include: {', '.join(alias_variants[:5])}",
                }
            return {"status": "error", "message": "Select a valid data plan."}

        plan_code = str(selected_plan.get("variation_code") or plan_code)
        base_amount = Decimal(str(selected_plan.get("variation_amount", "0")))
        charge_amount, effective_cost, is_active, _ = resolve_plan_price(f"DATA_{network}", plan_code, base_amount)
        if not is_active:
            return {"status": "error", "message": "This data plan is currently unavailable."}
        try:
            requested_amount = Decimal(str(requested_amount)).quantize(Decimal("0.01"))
        except Exception:
            return {"status": "error", "message": "The selected data price is invalid. Please fetch the plans again."}

        if requested_amount != charge_amount:
            return {
                "status": "error",
                "message": f"The price for this plan has changed. Current price is NGN {charge_amount:,.2f}. Please fetch the plans again before purchasing.",
            }

        confirmed = kwargs.get("confirm") is True or str(kwargs.get("confirm") or "").strip().lower() in {"true", "yes", "confirm", "confirmed"}
        if not confirmed:
            remember_pending_confirmation()
            return {
                "status": "pending_confirmation",
                "message": f"Please confirm: you want to buy {selected_plan.get('name')} for NGN {charge_amount:,.2f} on {network} for {phone}. Reply YES to proceed.",
            }
        
        if user.wallet_balance < charge_amount:
            return {"status": "error", "message": f"Insufficient balance. Requires NGN {charge_amount:,.2f}. Wallet balance is NGN {user.wallet_balance:,.2f}"}
            
        user.wallet_balance -= charge_amount
        db.session.commit()
        
        result = process_data_purchase(
            phone,
            network,
            plan_code,
            float(base_amount),
            bypass=bypass,
            ported_number=ported_number,
        )
        if result.get("status") == "SUCCESS":
            tx = Transaction(
                user_id=user.id,
                reference=result['reference'],
                amount=charge_amount,
                type='DATA',
                recipient=phone,
                provider_name=str(result.get("provider") or "unknown").lower()[:30],
                provider_reference=(result.get("provider_reference") or result.get("reference") or "")[:100],
                status='SUCCESS',
                description=f"{network} {plan_code} to {phone}",
                meta_data={
                    "cost_price": str(effective_cost),
                    "markup_amount": str(charge_amount - effective_cost),
                }
            )
            db.session.add(tx)
            db.session.commit()
            return {"status": "success", "reference": result['reference'], "message": f"Successfully purchased data for {phone}"}
        else:
            user.wallet_balance += charge_amount
            db.session.commit()
            return {"status": "error", "message": result.get("reason", "Provider failed")}

    elif name == "buy_airtime":
        network = kwargs.get("network")
        amount = normalize_purchase_amount(kwargs.get("amount"))
        phone = kwargs.get("phone")

        def remember_pending_confirmation():
            if not hasattr(user, "state_data"):
                return
            state = user.state_data if isinstance(user.state_data, dict) else {}
            state["pending_confirmation"] = {
                "tool_name": name,
                "kwargs": {
                    "network": network,
                    "amount": str(amount),
                    "phone": phone,
                },
            }
            user.state_data = state
            db.session.commit()

        if amount is None:
            return {"status": "error", "message": "Enter a valid positive airtime amount."}
        
        charge_amount = amount + get_markup("AIRTIME", amount)
        confirmed = kwargs.get("confirm") is True or str(kwargs.get("confirm") or "").strip().lower() in {"true", "yes", "confirm", "confirmed"}
        if not confirmed:
            remember_pending_confirmation()
            return {
                "status": "pending_confirmation",
                "message": f"Please confirm: you want to buy airtime worth NGN {charge_amount:,.2f} for {phone} on {network}. Reply YES to proceed.",
            }

        if user.wallet_balance < charge_amount:
            return {"status": "error", "message": f"Insufficient balance. Requires NGN {charge_amount:,.2f}. Wallet balance is NGN {user.wallet_balance:,.2f}"}
            
        user.wallet_balance -= charge_amount
        db.session.commit()
        
        result = process_airtime_purchase(phone, network, float(amount))
        if result.get("status") == "SUCCESS":
            tx = Transaction(
                user_id=user.id,
                reference=result['reference'],
                amount=charge_amount,
                type='AIRTIME',
                recipient=phone,
                provider_name=str(result.get("provider") or "unknown").lower()[:30],
                provider_reference=(result.get("provider_reference") or result.get("reference") or "")[:100],
                status='SUCCESS',
                description=f"{network} Airtime to {phone}"
            )
            db.session.add(tx)
            db.session.commit()
            return {"status": "success", "reference": result['reference'], "message": f"Successfully sent NGN {amount:,.2f} airtime to {phone}"}
        else:
            user.wallet_balance += charge_amount
            db.session.commit()
            return {"status": "error", "message": result.get("reason", "Provider failed")}
            
    elif name == "get_cable_plans":
        provider = kwargs.get("provider")
        plans_raw = fetch_cable_plans(provider)
        if not plans_raw:
            return {"status": "error", "message": "No plans available right now."}

        overrides_map = get_plan_overrides_map("CABLE")
        plans = []
        for plan in plans_raw:
            base_cost = Decimal(str(plan["amount"]))
            p_code = str(plan.get("code"))
            cost, effective_cost, is_active, _ = resolve_plan_price("CABLE", p_code, base_cost, overrides_map)
            if not is_active:
                continue
            plans.append(
                f"- {plan.get('name')}: ₦{cost:,.2f} (System Code: {plan.get('code')})"
            )
        return {"status": "success", "plans_list": "\n".join(plans), "message": "Present these options to the user clearly. Do not show the System Code to the user."}
        
    elif name == "buy_cable":
        provider = kwargs.get("provider")
        smartcard = kwargs.get("smartcard")
        plan_code = kwargs.get("plan_code")
        amount = normalize_purchase_amount(kwargs.get("amount"))

        def remember_pending_confirmation():
            if not hasattr(user, "state_data"):
                return
            state = user.state_data if isinstance(user.state_data, dict) else {}
            state["pending_confirmation"] = {
                "tool_name": name,
                "kwargs": {
                    "provider": provider,
                    "smartcard": smartcard,
                    "plan_code": plan_code,
                    "amount": str(amount),
                    "api_cost": kwargs.get("api_cost"),
                    "api_discount_amount": kwargs.get("api_discount_amount"),
                },
            }
            user.state_data = state
            db.session.commit()

        if amount is None:
            return {"status": "error", "message": "Select a valid cable plan price."}
        api_cost_value = kwargs.get("api_cost")
        api_discount_value = kwargs.get("api_discount_amount")
        if api_cost_value is None:
            matched_plan = next(
                (plan for plan in fetch_cable_plans(provider) if str(plan.get("code")) == str(plan_code)),
                None,
            )
            api_cost_value = matched_plan.get("amount", amount) if matched_plan else amount
            api_discount_value = matched_plan.get("discount_amount", "0") if matched_plan else "0"
        api_cost = Decimal(str(api_cost_value))
        api_discount = Decimal(str(api_discount_value or "0"))
        expected_amount, effective_cost, is_active, _ = resolve_plan_price("CABLE", str(plan_code), api_cost)
        api_cost = effective_cost
        if not is_active:
            return {"status": "error", "message": "This cable plan is currently unavailable."}
        if amount != expected_amount:
            return {"status": "error", "message": f"The cable plan price has changed. Current price is NGN {expected_amount:,.2f}. Please fetch the plans again."}
        
        confirmed = kwargs.get("confirm") is True or str(kwargs.get("confirm") or "").strip().lower() in {"true", "yes", "confirm", "confirmed"}
        if not confirmed:
            remember_pending_confirmation()
            return {
                "status": "pending_confirmation",
                "message": f"Please confirm: you want to renew {provider} with plan {plan_code} for NGN {amount:,.2f} on smartcard {smartcard}. Reply YES to proceed.",
            }

        if user.wallet_balance < amount:
            return {"status": "error", "message": f"Insufficient balance. Wallet balance is NGN {user.wallet_balance:,.2f}"}
            
        verification = verify_smartcard(provider, smartcard)
        if not verification.get("valid"):
            return {"status": "error", "message": verification.get("message", "Invalid smartcard")}
            
        user.wallet_balance -= amount
        db.session.commit()
        
        result = process_cable_tv(provider, smartcard, plan_code, float(api_cost), provider_phone)
        success = settle_transaction(
            user,
            result,
            amount,
            "CABLE",
            smartcard,
            f"{provider} {plan_code}",
            meta_data={
                "api_cost": str(api_cost),
                "api_discount_amount": str(api_discount),
                "markup_amount": str(amount - api_cost),
            },
        )
        if success and result.get("status") == "SUCCESS":
            tx = Transaction.query.filter_by(reference=result["reference"]).first()
            if tx is not None:
                tx.provider_name = str(result.get("provider") or tx.provider_name or "unknown").lower()[:30]
                tx.provider_reference = (result.get("provider_reference") or tx.provider_reference or result.get("reference") or "")[:100]
                db.session.commit()
        if success:
            return {"status": "success", "reference": result['reference'], "message": "Cable TV subscription successful"}
        else:
            return {"status": "error", "message": result.get("reason", "Provider failed")}

    elif name == "verify_meter":
        disco = kwargs.get("disco")
        meter = kwargs.get("meter_number")
        mtype = kwargs.get("meter_type")
        verification = provider_verify_meter(disco, meter, mtype)
        if verification.get("valid"):
            return {"status": "success", "message": "Meter verified successfully", "details": verification}
        return {"status": "error", "message": verification.get("message", "Invalid meter")}
        
    elif name == "pay_electricity":
        disco = kwargs.get("disco")
        meter = kwargs.get("meter_number")
        mtype = kwargs.get("meter_type")
        amount = normalize_purchase_amount(kwargs.get("amount"))

        def remember_pending_confirmation():
            if not hasattr(user, "state_data"):
                return
            state = user.state_data if isinstance(user.state_data, dict) else {}
            state["pending_confirmation"] = {
                "tool_name": name,
                "kwargs": {
                    "disco": disco,
                    "meter_number": meter,
                    "meter_type": mtype,
                    "amount": str(amount),
                },
            }
            user.state_data = state

            db.session.commit()

        if amount is None:
            return {"status": "error", "message": "Enter a valid positive electricity amount."}
        
        charge_amount = amount + get_markup("ELECTRICITY", amount)
        confirmed = kwargs.get("confirm") is True or str(kwargs.get("confirm") or "").strip().lower() in {"true", "yes", "confirm", "confirmed"}
        if not confirmed:
            remember_pending_confirmation()
            return {
                "status": "pending_confirmation",
                "message": f"Please confirm: you want to pay NGN {charge_amount:,.2f} for meter {meter} under {disco}. Reply YES to proceed.",
            }

        if user.wallet_balance < charge_amount:
            return {"status": "error", "message": f"Insufficient balance. Required: NGN {charge_amount:,.2f}"}
            
        user.wallet_balance -= charge_amount
        db.session.commit()
        
        result = process_electricity_payment(disco, meter, mtype, float(amount), provider_phone)
        success = settle_transaction(user, result, charge_amount, "ELECTRICITY", meter, f"{disco} electricity payment")
        if success and result.get("status") == "SUCCESS":
            tx = Transaction.query.filter_by(reference=result["reference"]).first()
            if tx is not None:
                tx.provider_name = str(result.get("provider") or tx.provider_name or "unknown").lower()[:30]
                tx.provider_reference = (result.get("provider_reference") or tx.provider_reference or result.get("reference") or "")[:100]
                db.session.commit()
            token = result.get("token")
            message = "Electricity payment successful."
            if token is not None and str(token).strip().lower() not in {"", "n/a", "none", "null"}:
                message += f"\nToken: {str(token).strip()}"
            return {
                "status": "success",
                "reference": result["reference"],
                "token": token,
                "message": message,
            }
        else:
            return {"status": "error", "message": result.get("reason", "Payment failed")}

    elif name == "get_funding_account":
        email = kwargs.get("email")
        import re
        if email:
            if not re.match(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$", email):
                return {"status": "error", "message": "The provided email address is invalid."}
            if email != user.email:
                user.email = email
                db.session.commit()

        if not user.email or not re.match(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$", user.email):
            return {"status": "error", "message": "I need a valid email address to set up your funding account. What's your email?"}

        try:
            amount = Decimal(str(kwargs.get("amount", "0"))).quantize(Decimal("0.01"))
        except Exception:
            amount = Decimal("0")
        if amount <= 0:
            return {"status": "error", "message": "Please provide a valid amount to add to your wallet."}

        from wallet_service import generate_payment_link
        result = generate_payment_link(user.email, amount, user.phone, pass_fee_to_user=True)
        if result.get("status") == "SUCCESS":
            return {
                "status": "success",
                "payment_url": result["payment_url"],
                "message": f"Open this secure Flutterwave link to add NGN {amount:,.2f} to your wallet: {result['payment_url']}",
            }
        return {"status": "error", "message": result.get("reason", "Could not create a Flutterwave payment link right now.")}

    elif name == "verify_betting":
        platform = kwargs.get("platform")
        account_id = kwargs.get("account_id")
        from provider import verify_betting_account
        verification = verify_betting_account(platform, account_id)
        if verification.get("valid"):
            return {"status": "success", "message": "Betting account verified", "account_name": verification.get("account_name")}
        return {"status": "error", "message": verification.get("message", "Invalid betting account")}

    elif name == "buy_betting":
        platform = kwargs.get("platform")
        account_id = kwargs.get("account_id")
        amount = normalize_purchase_amount(kwargs.get("amount"))

        def remember_pending_confirmation():
            if not hasattr(user, "state_data"):
                return
            state = user.state_data if isinstance(user.state_data, dict) else {}
            state["pending_confirmation"] = {
                "tool_name": name,
                "kwargs": {
                    "platform": platform,
                    "account_id": account_id,
                    "amount": str(amount),
                },
            }
            user.state_data = state
            db.session.commit()

        if amount is None:
            return {"status": "error", "message": "Enter a valid positive betting amount."}
        from provider import process_betting_topup

        charge_amount = amount + get_markup("BETTING", amount)
        confirmed = kwargs.get("confirm") is True or str(kwargs.get("confirm") or "").strip().lower() in {"true", "yes", "confirm", "confirmed"}
        if not confirmed:
            remember_pending_confirmation()
            return {
                "status": "pending_confirmation",
                "message": f"Please confirm: you want to fund betting account {account_id} with NGN {charge_amount:,.2f} on {platform}. Reply YES to proceed.",
            }

        if user.wallet_balance < charge_amount:
            return {"status": "error", "message": f"Insufficient balance. Required: NGN {charge_amount:,.2f}"}

        user.wallet_balance -= charge_amount
        db.session.commit()

        result = process_betting_topup(platform, account_id, float(amount), provider_phone)
        success = settle_transaction(user, result, charge_amount, "BETTING", account_id, f"{platform} betting top-up")
        if success and result.get("status") == "SUCCESS":
            tx = Transaction.query.filter_by(reference=result["reference"]).first()
            if tx is not None:
                tx.provider_name = str(result.get("provider") or tx.provider_name or "unknown").lower()[:30]
                tx.provider_reference = (result.get("provider_reference") or tx.provider_reference or result.get("reference") or "")[:100]
                db.session.commit()
            return {"status": "success", "reference": result['reference'], "message": "Betting wallet funded successfully"}
        return {"status": "error", "message": result.get("reason", "Provider failed")}

    elif name == "get_education_packages":
        from provider import fetch_education_packages
        packages = fetch_education_packages()
        if not packages:
            return {"status": "error", "message": "No packages available right now."}

        overrides_map = get_plan_overrides_map("EDU")
        listed = []
        for pkg in packages:
            base_cost = Decimal(str(pkg["amount"]))
            p_code = str(pkg.get("code"))
            cost, effective_cost, is_active, _ = resolve_plan_price("EDU", p_code, base_cost, overrides_map)
            if not is_active:
                continue
            listed.append(f"- {pkg.get('name')}: ₦{cost:,.2f} (System Code: {pkg.get('code')})")
        return {"status": "success", "plans_list": "\n".join(listed), "message": "Present these options to the user clearly. Do not show the System Code to the user."}

    elif name == "buy_education_pin":
        exam = kwargs.get("exam")
        try:
            quantity = int(kwargs.get("quantity", 1))
        except (TypeError, ValueError):
            quantity = 0
        amount = normalize_purchase_amount(kwargs.get("amount"))
        if quantity < 1 or quantity > 10 or amount is None:
            return {"status": "error", "message": "Enter a valid PIN quantity and price."}
        from provider import process_education_pin

        package = next(
            (item for item in fetch_education_packages() if str(item.get("code")) == str(exam)),
            None,
        )
        if not package:
            return {"status": "error", "message": "Select a valid education package."}
        base_single = Decimal(str(package.get("amount", "0")))
        expected_single, effective_cost, is_active, _ = resolve_plan_price("EDU", str(exam), base_single)
        if not is_active:
            return {"status": "error", "message": "This exam package is currently unavailable."}
        expected_amount = (expected_single * quantity).quantize(Decimal("0.01"))
        total_cost = (effective_cost * quantity).quantize(Decimal("0.01"))
        if amount != expected_amount:
            return {"status": "error", "message": f"The PIN price has changed. Current price is NGN {expected_amount:,.2f}. Please fetch the packages again."}

        charge_amount = amount
        if user.wallet_balance < charge_amount:
            return {"status": "error", "message": f"Insufficient balance. Required: NGN {charge_amount:,.2f}"}

        user.wallet_balance -= charge_amount
        db.session.commit()

        result = process_education_pin(exam, quantity, provider_phone)
        success = settle_transaction(
            user,
            result,
            charge_amount,
            "EDU",
            exam,
            f"{exam} PIN x{quantity}",
            meta_data={
                "cost_price": str(total_cost),
                "markup_amount": str(charge_amount - total_cost),
            }
        )
        if success and result.get("status") == "SUCCESS":
            tx = Transaction.query.filter_by(reference=result["reference"]).first()
            if tx is not None:
                tx.provider_name = str(result.get("provider") or tx.provider_name or "unknown").lower()[:30]
                tx.provider_reference = (result.get("provider_reference") or tx.provider_reference or result.get("reference") or "")[:100]
                db.session.commit()
            return {"status": "success", "reference": result['reference'], "pins": result.get("pins", []), "message": "PIN generated successfully"}
        return {"status": "error", "message": result.get("reason", "Provider failed")}

    return {"status": "error", "message": "Unknown tool"}


def handle_chat_message(app, db, user, text, chat_id, provider_phone):
    admin_phone = os.getenv("ADMIN_PHONE")
    if admin_phone and chat_id == admin_phone:
        if text.startswith("/reply "):
            parts = text.split(" ", 2)
            if len(parts) >= 3:
                target_phone = parts[1]
                reply_msg = parts[2]
                from app import send_whatsapp_message
                send_whatsapp_message(
                    target_phone,
                    f"👨‍💻 *WAJ VTU Support:*\n{reply_msg}\n\n🛡️ *Security Reminder:* WAJ VTU staff will NEVER ask for your Transaction PIN, password, or bank OTP."
                )
                send_whatsapp_message(chat_id, f"✅ Reply sent to {target_phone}")
                try:
                    from models import SupportTicket as db_SupportTicket
                    clean_target = target_phone.replace("+", "").strip()
                    tkt = db_SupportTicket.query.filter(
                        (db_SupportTicket.customer_phone == target_phone) | (db_SupportTicket.customer_phone == clean_target),
                        db_SupportTicket.status.in_(["OPEN", "IN_PROGRESS"])
                    ).order_by(db_SupportTicket.id.desc()).first()
                    if tkt:
                        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
                        note = f"[{now_str} Admin WhatsApp]: {reply_msg}"
                        tkt.admin_notes = (tkt.admin_notes + "\n\n" + note) if tkt.admin_notes else note
                        tkt.status = "IN_PROGRESS"
                        db.session.commit()
                except Exception as e:
                    print("Error updating SupportTicket from admin /reply:", e)
            else:
                from app import send_whatsapp_message
                send_whatsapp_message(chat_id, "❌ Invalid format. Use: /reply <phone_number> <message>")
            return
            
        if text.startswith("/resolve "):
            parts = text.split(" ", 1)
            if len(parts) >= 2:
                target_phone = parts[1].strip()
                from models import User as db_User
                target_user = db_User.query.filter_by(phone=target_phone).first()
                if not target_user and len(target_phone) == 11 and target_phone.startswith("0"):
                    intl = "234" + target_phone[1:]
                    target_user = db_User.query.filter_by(phone=intl).first()
                if target_user:
                    target_user.is_escalated = False
                    db.session.commit()
                    from app import send_whatsapp_message
                    send_whatsapp_message(target_phone, "✅ Your support request has been resolved. AI support has resumed. How can I help you today?")
                    send_whatsapp_message(chat_id, f"✅ Ticket for {target_phone} resolved. AI resumed.")
                    try:
                        from models import SupportTicket as db_SupportTicket
                        clean_target = target_phone.replace("+", "").strip()
                        tkt = db_SupportTicket.query.filter(
                            (db_SupportTicket.customer_phone == target_phone) | (db_SupportTicket.customer_phone == clean_target),
                            db_SupportTicket.status.in_(["OPEN", "IN_PROGRESS"])
                        ).order_by(db_SupportTicket.id.desc()).first()
                        if tkt:
                            now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
                            note = f"[{now_str} Admin WhatsApp]: Ticket resolved and AI un-escalated."
                            tkt.admin_notes = (tkt.admin_notes + "\n\n" + note) if tkt.admin_notes else note
                            tkt.status = "RESOLVED"
                            tkt.resolved_at = datetime.now(timezone.utc)
                            db.session.commit()
                    except Exception as e:
                        print("Error updating SupportTicket from admin /resolve:", e)
                else:
                    from app import send_whatsapp_message
                    send_whatsapp_message(chat_id, f"❌ Could not find user {target_phone}")
            return

    if getattr(user, "is_escalated", False):
        lower_text = str(text).strip().lower()
        if lower_text in ["/resume_ai", "/resume", "resume ai", "reset ai"]:
            user.is_escalated = False
            db.session.commit()
            from app import send_whatsapp_message
            send_whatsapp_message(chat_id, "🤖 AI support has been resumed. How can I help you today?")
            return
        return

    if text.strip().upper().startswith("LINK "):
        from app import claim_whatsapp_link_token, send_whatsapp_message
        token = text.strip().split(None, 1)[1].strip()
        if claim_whatsapp_link_token(chat_id, token):
            send_whatsapp_message(chat_id, "✅ Your WhatsApp number is now linked to your WAJ VTU account.")
            return
        send_whatsapp_message(chat_id, "⚠️ That link is invalid or expired. Please generate a fresh link from the website dashboard.")
        return

    state_data = user.state_data if isinstance(user.state_data, dict) else {}
    if state_data.get("awaiting_support_form"):
        lower_input = str(text or "").strip().lower()
        if lower_input in {"cancel", "cancel form", "stop", "exit", "no"}:
            state_data.pop("awaiting_support_form", None)
            user.state_data = state_data
            db.session.commit()
            from app import send_whatsapp_message
            send_whatsapp_message(chat_id, "❌ Support form submission cancelled. How else can I assist you today?")
            return
        submit_in_chat_support_ticket(db, user, chat_id, text)
        return

    raw_lower = str(text or "").strip().lower()
    support_form_triggers = [
        "support form",
        "fill support",
        "fill the support form",
        "open support form",
        "support ticket form",
        "lodge complaint",
        "file dispute",
        "support ticket",
    ]
    if any(kw in raw_lower for kw in support_form_triggers) or raw_lower.startswith("support form:"):
        from app import send_whatsapp_interactive_url
        form_url = get_in_app_support_form_url(provider_phone or user.phone, text)
        send_whatsapp_interactive_url(
            chat_id,
            "Open the official support form to submit your issue and transaction details.",
            "Open Support Form",
            form_url,
            header_text="WAJ VTU Support Desk",
        )
        return

    pending_confirmation = (user.state_data or {}).get("pending_confirmation") if isinstance(user.state_data, dict) else None
    if pending_confirmation and str(text).strip().lower() in {"yes", "confirm", "confirmed"}:
        tool_name = pending_confirmation.get("tool_name")
        tool_kwargs = dict(pending_confirmation.get("kwargs") or {})
        tool_kwargs["confirm"] = True
        user.state_data = {k: v for k, v in (user.state_data or {}).items() if k != "pending_confirmation"}
        db.session.commit()
        db.session.merge(user)
        result = execute_tool(app, db, user, provider_phone, tool_name, tool_kwargs)
        if result.get("status") == "success":
            from app import send_whatsapp_message
            send_whatsapp_message(chat_id, result.get("message", "Purchase completed successfully."))
            return
        from app import send_whatsapp_message
        send_whatsapp_message(chat_id, result.get("message", "I could not finish that purchase."))
        return

    if pending_confirmation and str(text).strip().lower() in {"no", "cancel"}:
        user.state_data = {k: v for k, v in (user.state_data or {}).items() if k != "pending_confirmation"}
        db.session.commit()
        from app import send_whatsapp_message
        send_whatsapp_message(chat_id, "Purchase cancelled.")
        return

    if requested_photo_receipt(text):
        from models import Transaction
        from app import send_whatsapp_message, send_whatsapp_receipt
        latest_transaction = Transaction.query.filter_by(
            user_id=user.id, status="SUCCESS"
        ).order_by(Transaction.created_at.desc()).first()
        if latest_transaction is None:
            send_whatsapp_message(chat_id, "I could not find a completed transaction to receipt yet.")
            return
        receipt_sent = send_whatsapp_receipt(chat_id, latest_transaction.reference)
        if receipt_sent:
            send_whatsapp_message(chat_id, "Here is your photo receipt.")
        else:
            send_whatsapp_message(chat_id, "I found the transaction, but the photo receipt service is unavailable right now.")
        return
        
    photo_receipt_requested = requested_photo_receipt(text)
    state_data = user.state_data if isinstance(user.state_data, dict) else {}
    recent_data_plans = state_data.get("last_data_plans") if isinstance(state_data.get("last_data_plans"), dict) else None
    if recent_data_plans:
        selected_plan = match_selected_plan(text, recent_data_plans.get("plans", []))
        phone_number = find_phone_number(text)
        if selected_plan and phone_number:
            tool_name = "buy_data"
            tool_kwargs = {
                "network": recent_data_plans.get("network"),
                "plan_code": selected_plan.get("variation_code"),
                "amount": str(selected_plan.get("variation_amount")),
                "phone": phone_number,
                "confirm": True,
            }
            db.session.merge(user)
            result = execute_tool(app, db, user, provider_phone, tool_name, tool_kwargs)
            if result.get("status") == "success":
                from app import send_whatsapp_message
                send_whatsapp_message(chat_id, result.get("message", "Purchase completed successfully."))
                return
            from app import send_whatsapp_message
            send_whatsapp_message(chat_id, result.get("message", "I could not finish that purchase."))
            return

    # Keep the complete transcript in Supabase and build a safe recent context for Groq.
    history = state_data.get("messages", [])
    if not isinstance(history, list):
        history = []
    messages = build_context(history)
    messages.append({"role": "user", "content": text})
    turn_start = len(messages) - 1
    if not history or not any(message.get("role") == "system" for message in history if isinstance(message, dict)):
        history = [{"role": "system", "content": SYSTEM_PROMPT}] + history
    history.append({"role": "user", "content": text})
    user.state_data = {"messages": history}
    db.session.commit()
    tools = define_tools()
    
    client = get_groq_client()
    if not client:
        from app import send_whatsapp_interactive_url, send_whatsapp_message
        lower_raw = str(text or "").strip().lower()
        if any(w in lower_raw for w in ["support form", "fill support", "fill the support form", "lodge complaint", "ticket", "dispute"]) or lower_raw.startswith("support form:"):
            form_url = get_in_app_support_form_url(provider_phone or user.phone, text)
            send_whatsapp_interactive_url(
                chat_id,
                "Open the official support form to submit your issue and transaction details.",
                "Open Support Form",
                form_url,
                header_text="WAJ VTU Support Desk",
            )
            return
        send_whatsapp_message(chat_id, "Service is currently unavailable. Please check API configuration.")
        return

    try:
        response = client.chat.completions.create(
            messages=messages,
            model="openai/gpt-oss-120b",
            temperature=0,
            tools=tools,
            tool_choice="auto",
            max_tokens=1500
        )
        
        response_message = response.choices[0].message
        
        # Loop for tool execution if AI decides to call tools
        while response_message.tool_calls:
            msg_dump = response_message.model_dump(exclude_none=True)
            messages.append(msg_dump)
            follow_up_names = set()
            
            for tool_call in response_message.tool_calls:
                func_name = tool_call.function.name
                func_args = json.loads(tool_call.function.arguments)
                
                print(f"[Agent] Calling tool: {func_name} with args {func_args}")
                
                # Quick feedback to user for slow tasks
                from app import send_whatsapp_message
                if func_name in ["buy_data", "buy_airtime", "buy_cable", "pay_electricity"]:
                    send_whatsapp_message(chat_id, "⏳ Processing your transaction...")
                elif func_name in ["get_data_plans", "get_cable_plans", "verify_meter"]:
                    send_whatsapp_message(chat_id, "🔍 Checking with the provider...")
                
                result = execute_tool(app, db, user, provider_phone, func_name, func_args)
                print(f"[Agent] Tool result: {result}")

                receipt_reference = result.get("reference")
                if func_name == "get_transaction_history" and result.get("status") == "success":
                    transactions = result.get("transactions") or []
                    receipt_reference = transactions[0].get("reference") if transactions else None
                if photo_receipt_requested and receipt_reference:
                    from app import send_whatsapp_receipt
                    threading.Thread(
                        target=send_whatsapp_receipt,
                        args=(chat_id, receipt_reference),
                        daemon=True,
                    ).start()

                if func_name == "get_data_plans" and result.get("status") == "success":
                    req_net = result.get("network") or func_args.get("network") or "MTN"
                    final_text = (
                        f"📶 *Current {req_net} Data Plans (Prices in ₦):*\n\n"
                        f"{result['display_plans']}\n\n"
                        f"👉 *To buy, reply with the plan number and phone number:*\n"
                        f"_(Example: '1' or '2GB to 08012345678')_"
                    )
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tool_call.id,
                        "name": func_name,
                        "content": json.dumps({"status": "success", "plans_list": result["plans_list"]})
                    })
                    messages.append({"role": "assistant", "content": final_text})
                    send_whatsapp_message(chat_id, final_text)
                    history.extend(messages[turn_start + 1:])
                    user.state_data = {"messages": history}
                    db.session.commit()
                    return
                
                messages.append({
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "name": func_name,
                    "content": json.dumps(result)
                })

                if func_name == "pay_electricity" and result.get("status") == "success":
                    final_text = result.get("message", "Electricity payment successful.")
                    messages.append({"role": "assistant", "content": final_text})
                    send_whatsapp_message(chat_id, final_text)
                    history.extend(messages[turn_start + 1:])
                    user.state_data = {"messages": history}
                    db.session.commit()
                    return

                follow_up_names.update({
                    "get_data_plans": {"buy_data"},
                    "get_cable_plans": {"buy_cable"},
                    "verify_meter": {"pay_electricity"},
                    "verify_betting": {"buy_betting"},
                    "get_education_packages": {"buy_education_pin"},
                }.get(func_name, set()))

            follow_up_tools = [
                tool for tool in tools
                if tool["function"]["name"] in follow_up_names
            ]
                
            response = client.chat.completions.create(
                messages=messages,
                model="openai/gpt-oss-120b",
                temperature=0,
                tools=tools,
                tool_choice="auto",
                max_tokens=1500
            )
            response_message = response.choices[0].message
            
        # Final textual response
        final_text = clean_whatsapp_text(response_message.content)
        if final_text:
            messages.append({"role": "assistant", "content": final_text})
            
            from app import send_whatsapp_message
            send_whatsapp_message(chat_id, final_text)
            
        # Save only the generated part of this turn; older history remains intact.
        history.extend(messages[turn_start + 1:])
        user.state_data = {"messages": history}
        db.session.commit()
        
    except Exception as e:
        print(f"[Agent] Error: {e}")
        from app import send_whatsapp_message
        send_whatsapp_message(chat_id, "I'm having trouble processing that right now. Please try again.")
