"""
Post-Call Transcript Analysis, Lead/Appointment/Callback Persistence & Revenue Sync
(Extracted from backend/agent.py).
"""
import os
import re
import sys
import json
import httpx
import asyncio
import logging
from datetime import datetime, timedelta
from database import supabase_admin as _default_supabase_admin

logger = logging.getLogger("voice-agent")


def _get_supabase():
    agent_mod = sys.modules.get("agent")
    if agent_mod is not None and hasattr(agent_mod, "supabase_admin"):
        return agent_mod.supabase_admin
    return _default_supabase_admin


def _parse_datetime_to_iso(dt_str: str, default_tz: str = "Asia/Kolkata") -> str:
    agent_mod = sys.modules.get("agent")
    if agent_mod is not None and hasattr(agent_mod, "parse_datetime_to_iso"):
        return agent_mod.parse_datetime_to_iso(dt_str, default_tz=default_tz)
    from agent import parse_datetime_to_iso
    return parse_datetime_to_iso(dt_str, default_tz=default_tz)


async def extract_and_save_lead(transcript: str, agent_id: str, user_id: str, organization_id: str, duration_seconds: int = 0, call_sid: str | None = None, contact_id: str | None = None, room_name: str | None = None):
    """Extract lead information and callbacks from call transcript and save to DB"""
    if not transcript or not transcript.strip():
        logger.warning("[extract_and_save_lead] Called with empty transcript, skipping.")
        return

    logger.info(f"[extract_and_save_lead] Saving call ({duration_seconds}s) for room={room_name}, call_sid={call_sid}, contact={contact_id} with transcript length {len(transcript)}...")

    # 1. ALWAYS save voice_call record FIRST with transcript so call logs are never lost
    original_call_id = None
    existing_call = None

    # Step A: Look up by room_name first (most deterministic link to the active call session)
    if room_name:
        try:
            res_room = await asyncio.to_thread(
                _get_supabase().table("voice_calls").select("id, user_id, agent_id, organization_id, caller_phone, caller_name, metadata")
                .filter("metadata->>room_name", "eq", room_name)
                .order("created_at", desc=True)
                .limit(1)
                .execute
            )
            if res_room.data and len(res_room.data) > 0:
                existing_call = res_room.data[0]
                logger.info(f"[extract_and_save_lead] Matched existing voice_call {existing_call['id']} by room_name '{room_name}'")
        except Exception as e:
            logger.warning(f"Failed to lookup existing call by room_name {room_name}: {e}")

    # Step B: Fallback to call_sid
    if not existing_call and call_sid:
        try:
            res = await asyncio.to_thread(
                _get_supabase().table("voice_calls").select("id, user_id, agent_id, organization_id, caller_phone, caller_name, metadata")
                .or_(f"metadata->>provider_call_id.eq.{call_sid},metadata->>session_id.eq.{call_sid},id.eq.{call_sid}")
                .order("created_at", desc=True)
                .limit(1).execute
            )
            if res.data and len(res.data) > 0:
                existing_call = res.data[0]
                logger.info(f"[extract_and_save_lead] Matched existing voice_call {existing_call['id']} by call_sid '{call_sid}'")
        except Exception as e:
            logger.error(f"Failed to lookup existing call by call_sid {call_sid}: {e}")

    # Resolve user_id and agent_id if missing to guarantee post-call notification delivery
    if not user_id and existing_call and existing_call.get("user_id"):
        user_id = existing_call.get("user_id")
    if not agent_id and existing_call and existing_call.get("agent_id"):
        agent_id = existing_call.get("agent_id")
    b_name_extracted = "Vaakriti AI"
    if agent_id:
        try:
            ag_lookup = await asyncio.to_thread(
                _get_supabase().table("agents").select("user_id, organization_id, business_name, company_name, name").eq("id", agent_id).maybe_single().execute
            )
            if ag_lookup and ag_lookup.data:
                if not user_id:
                    user_id = ag_lookup.data.get("user_id")
                if not organization_id:
                    organization_id = ag_lookup.data.get("organization_id")
                b_name_extracted = ag_lookup.data.get("business_name") or ag_lookup.data.get("company_name") or ag_lookup.data.get("name") or "Vaakriti AI"
        except Exception as lookup_err:
            logger.warning(f"[extract_and_save_lead] Failed to lookup user_id and business_name from agents table: {lookup_err}")

    # Resolve contact_id from existing metadata if not already passed
    if not contact_id and existing_call and existing_call.get("metadata"):
        contact_id = existing_call["metadata"].get("contact_id")

    try:
        if existing_call:
            logger.info(f"Updating existing voice_call record {existing_call['id']} with transcript ({duration_seconds}s)")
            call_res = await asyncio.to_thread(
                _get_supabase().table("voice_calls").update({
                    "transcript": transcript,
                    "status": "completed",
                    "duration_seconds": duration_seconds
                }).eq("id", existing_call["id"]).execute
            )
            original_call_id = existing_call["id"]
        else:
            logger.info(f"Inserting new voice_call record with transcript for room {room_name or 'unknown'}")
            new_meta = {}
            if room_name: new_meta["room_name"] = room_name
            if call_sid: new_meta["provider_call_id"] = call_sid; new_meta["session_id"] = call_sid
            if contact_id: new_meta["contact_id"] = contact_id
            call_res = await asyncio.to_thread(
                _get_supabase().table("voice_calls").insert({
                    "user_id": user_id,
                    "agent_id": agent_id,
                    "organization_id": organization_id,
                    "transcript": transcript,
                    "sentiment": "neutral",
                    "status": "completed",
                    "duration_seconds": duration_seconds,
                    "metadata": new_meta
                }).execute
            )
            if call_res.data:
                original_call_id = call_res.data[0].get("id")
    except Exception as e:
        logger.error(f"Failed to save initial voice call record: {e}")

    # 2. Extract Lead, Callback, and Sentiment using Gemini Flash (or Groq fallback)
    gemini_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    
    # Detect caller country and timezone from caller_phone or room metadata
    initial_phone = (existing_call.get("caller_phone") if existing_call else "") or (call_sid or "") or ""
    phone_check = str(initial_phone)
    clean_digits = re.sub(r'\D', '', phone_check)
    if phone_check.startswith("+91") or phone_check.startswith("91") or (len(clean_digits) == 10 and clean_digits[0] in '6789'):
        caller_tz = "Asia/Kolkata"
        tz_label = "IST (UTC+05:30)"
    elif phone_check.startswith("+44"):
        caller_tz = "Europe/London"
        tz_label = "BST/GMT (UTC+00:00/+01:00)"
    elif phone_check.startswith("+1"):
        caller_tz = "America/New_York"
        tz_label = "US Eastern (UTC-04:00/05:00)"
    else:
        caller_tz = "Asia/Kolkata"
        tz_label = "IST (UTC+05:30)"

    import zoneinfo
    try:
        caller_local_now = datetime.now(zoneinfo.ZoneInfo(caller_tz)).strftime('%Y-%m-%d %I:%M %p')
    except Exception:
        caller_local_now = datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')

    current_time_str = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S UTC')

    prompt = f"""Analyze this sales call transcript and extract lead and callback information.
    
Transcript:
{transcript[:4000]}

Current UTC time is {current_time_str}.
Caller's local timezone is {caller_tz} ({tz_label}).
Caller's current local time is {caller_local_now}.

IMPORTANT TIMEZONE DIRECTIVE:
If the caller requested a callback (e.g. "kal 10 baje", "shaam 5 baje", "call tomorrow morning at 10 AM", "call in 2 hours"):
Interpret their requested time in their LOCAL timezone ({caller_tz}), and convert that exact time to UTC ISO-8601 ending in 'Z' for callback_time_iso.

Return a JSON object with:
- is_lead: boolean. MUST BE TRUE IF the caller showed genuine commercial interest in purchasing products/services, asked about pricing/features, or agreed to a sales demo/consultation/callback for buying. MUST BE FALSE IF the call was an existing customer checking status/appointment, customer support issue, billing inquiry, greeting-only, or no commercial buying intent.
- appointment_booked: boolean. MUST BE TRUE ONLY IF a NEW appointment, meeting, or demo was scheduled/booked during this call. MUST BE FALSE IF the caller was merely checking an existing appointment, verifying status, or asking about a previous booking.
- is_appointment_check: boolean. MUST BE TRUE if the caller called to check, verify, or inquire about an existing appointment without booking a new commercial sales demo.
- appointment_time_iso: a guess of the ISO-8601 datetime for the appointment (in UTC), based on the day/time mentioned (e.g. 5 PM, 10 AM, kal, parso). Format as "YYYY-MM-DDTHH:MM:SSZ". Null if appointment_booked is false.
- contact_name: the caller's name if mentioned (e.g. Raghav, Ketan)
- contact_phone: the caller's phone if mentioned (e.g. 9876543210)
- contact_email: the caller's email if mentioned (e.g. ketan24475@gmail.com)
- company: the caller's company if mentioned
- interest_level: "low", "medium", "high", or "hot"
- budget_range: any budget mentioned
- timeline: when they want to buy (immediate, 1_month, 3_months, exploring)
- call_summary: 2-sentence summary of the conversation
- extracted_data: object with any other useful fields
- sentiment: "positive", "neutral", or "negative". MUST be "positive" if the caller engaged, accepted a sample/WhatsApp/callback/appointment, or expressed interest. MUST be "negative" if annoyed, rude, or rejected. Otherwise "neutral".
- callback_scheduled: true if the caller requested a callback OR if the target prospect was absent / not available (e.g. someone else answered saying he/she is not here, out of office, phone left behind, busy, or agreed to a later callback). false otherwise.
- callback_time_iso: a guess of the ISO-8601 datetime for the callback (in UTC), based on any raw text mentioned. If prospect was absent and callback was agreed/rescheduled, default to 3 hours after current time unless a specific time was requested. Format as "YYYY-MM-DDTHH:MM:SSZ". Null if callback_scheduled is false.
- callback_reason: the context or reason for callback if callback_scheduled is true (e.g. "Prospect absent: out of office / phone at home; message left with third party" or user's requested time).
- callback_name: the prospect's name to use for the callback if callback_scheduled is true.

Only return valid JSON."""

    lead_data = {}
    if groq_key:
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                res = await client.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"},
                    json={
                        "model": os.getenv("GROQ_LLM_MODEL", "openai/gpt-oss-120b"),
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.1,
                        "max_completion_tokens": 600,
                        "response_format": {"type": "json_object"}
                    }
                )
                if res.status_code == 200:
                    data = res.json()
                    lead_data = json.loads(data["choices"][0]["message"]["content"])
                    logger.info(f"[extract_and_save_lead] Groq lead extraction succeeded: is_lead={lead_data.get('is_lead')}, callback={lead_data.get('callback_scheduled')}")
        except Exception as groq_err:
            logger.warning(f"[extract_and_save_lead] Groq extraction failed, trying Gemini fallback: {groq_err}")

    if not lead_data and gemini_key:
        try:
            from google import genai
            g_client = genai.Client(api_key=gemini_key)
            g_res = await asyncio.to_thread(
                g_client.models.generate_content,
                model="gemini-2.0-flash",
                contents=prompt,
                config={"response_mime_type": "application/json"}
            )
            if g_res and g_res.text:
                lead_data = json.loads(g_res.text)
                logger.info(f"[extract_and_save_lead] Gemini lead extraction succeeded: is_lead={lead_data.get('is_lead')}, callback={lead_data.get('callback_scheduled')}")
        except Exception as g_err:
            logger.warning(f"[extract_and_save_lead] Gemini extraction failed: {g_err}")

    # Check if this call was an appointment check / inquiry vs a confirmation / new booking
    t_lower = transcript.lower()
    has_check_phrase = any(term in t_lower for term in [
        "check karna", "check karni", "check kijiye", "check kar", "appointment check",
        "status dekhna", "check my appointment", "mujhe check karna", "check my booking"
    ]) or bool(lead_data.get("is_appointment_check"))

    # Verify explicit customer appointment intent to avoid false positives (e.g. trial activation is a lead, not an appointment)
    cust_turns = [l.replace("customer:", "").strip().lower() for l in transcript.split("\n") if l.strip().lower().startswith("customer:")]
    cust_combined = " ".join(cust_turns)
    has_customer_booking_intent = any(w in cust_combined for w in ["appointment", "meeting", "demo", "baje", "kal", "tarikh", "time", "timing", "schedule", "slot", "milte"])

    has_confirm_intent = any(term in t_lower for term in [
        "confirm karte hain", "confirm kar do", "confirm kijiye",
        "appointment confirm", "confirm hai", "naya appointment",
        "new appointment", "book kar do", "book kar dijiye", "appointment book", "demo book", "meeting book"
    ]) or (bool(lead_data.get("appointment_booked")) and has_customer_booking_intent)

    if has_confirm_intent and has_customer_booking_intent and any(k in t_lower for k in ["baje", "am", "pm", "kal", "tarikh", "date", "time", "schedule", "slot"]):
        lead_data["appointment_booked"] = True
        is_check_inquiry = False
        computed_outcome = "Appointment Booked"
        if lead_data.get("sentiment") != "negative":
            lead_data["sentiment"] = "positive"
    elif has_check_phrase:
        is_check_inquiry = True
        lead_data["appointment_booked"] = False
        computed_outcome = "Appointment Checked"
        if not lead_data.get("sentiment") or lead_data.get("sentiment") not in ("negative", "positive"):
            lead_data["sentiment"] = "positive" if any(w in t_lower for w in ["dhanyavaad", "thank", "theek", "shukriya", "accha", "goodbye"]) else "neutral"
    else:
        is_check_inquiry = False
        lead_data["appointment_booked"] = False

    # Fallback regex extraction for contact_email, contact_phone, and contact_name if omitted by LLM
    if not lead_data.get("contact_email"):
        email_match = re.search(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b', transcript)
        if email_match:
            lead_data["contact_email"] = email_match.group(0)

    if not lead_data.get("contact_phone"):
        phone_match = re.search(r'\b(?:(?:\+?91|0)?[6-9]\d{7,10})\b', transcript)
        if not phone_match:
            phone_match = re.search(r'(?:phone|number|mobile|contact|no\.?)\s*(?:hai|is|:)?\s*(\+?\d[\d\s-]{6,14}\d)', transcript, re.IGNORECASE)
        if phone_match:
            raw_matched = phone_match.group(1) if phone_match.lastindex else phone_match.group(0)
            cleaned_p = re.sub(r'[^\d+]', '', raw_matched)
            if len(cleaned_p) >= 7:
                lead_data["contact_phone"] = cleaned_p

    if not lead_data.get("contact_name") or lead_data.get("contact_name") in ("Prospect", "Unknown", "Caller", "None"):
        cust_text = "\n".join([l.replace("customer:", "").strip() for l in transcript.split("\n") if l.strip().startswith("customer:")])
        name_match = re.search(r'(?:mera naam|my name is|naam hai|naam)\s*(?:hai|is|:)?\s*([A-Za-z\u0900-\u097f]+)', cust_text, re.IGNORECASE)
        if name_match:
            candidate_n = name_match.group(1).strip()
            name_stopwords = {"aur", "kya", "bata", "bataiye", "hai", "hain", "pehle", "kaunsa", "nahi", "kar", "sir", "madam", "ji", "to", "bhi", "tha", "thi", "the", "and", "the", "is", "for", "with", "from", "right", "mere", "mera", "naam"}
            if candidate_n.lower() not in name_stopwords and len(candidate_n) >= 2:
                lead_data["contact_name"] = candidate_n.capitalize()

    # Programmatic failsafe for third-party pickup & absent prospect auto-rescheduling
    absent_patterns = [
        r'\b(?:wo\s+)?(?:abhi\s+)?(?:yahan\s+)?nahi\s+(?:hai|hain)\b',
        r'\b(?:bahar|office|kaam\s+pe)\s+gaye\s+(?:hai|hain)\b',
        r'\bphone\s+ghar\s+pe\s+(?:hai|chhod)\b',
        r'\bnot\s+(?:here|available)\b',
        r'\b(?:baad\s+me|baad\s+mein)\s+(?:call|baat)\b',
        r'\bunhe\s+bata\s+denge\b'
    ]
    is_absent_pickup = any(re.search(pat, transcript, re.IGNORECASE) for pat in absent_patterns)
    if is_absent_pickup and not lead_data.get("callback_scheduled"):
        from datetime import timedelta
        lead_data["callback_scheduled"] = True
        lead_data["callback_time_iso"] = (datetime.utcnow() + timedelta(hours=3)).replace(microsecond=0).isoformat() + "Z"
        lead_data["callback_reason"] = "Prospect absent during call; phone answered by third party; rescheduled for +3 hours."
        lead_data["is_lead"] = False

    # Code-level qualification guard: If customer spoke fewer than 6 words or only greeting words, force is_lead to False
    customer_turns = [l.replace("customer:", "").strip() for l in transcript.split("\n") if l.strip().startswith("customer:")]
    total_customer_words = sum(len(t.split()) for t in customer_turns)
    if total_customer_words < 6 and not lead_data.get("callback_scheduled") and not lead_data.get("appointment_booked"):
        lead_data["is_lead"] = False
        lead_data["interest_level"] = "low"

    # Import IntegrationExecutor dynamically
    try:
        from app.services.integration_executor import IntegrationExecutor
        executor = IntegrationExecutor()
    except Exception as exec_err:
        logger.error(f"Failed to initialize IntegrationExecutor: {exec_err}")
        executor = None

    # Calculate computed outcome
    if is_check_inquiry:
        computed_outcome = "Appointment Checked"
        lead_data["is_lead"] = False
    elif lead_data.get("appointment_booked"):
        computed_outcome = "Appointment Booked"
        lead_data["is_lead"] = True
    elif lead_data.get("callback_scheduled"):
        computed_outcome = "Callback Scheduled"
    elif lead_data.get("is_lead"):
        computed_outcome = "Lead Captured"
    elif lead_data.get("sentiment") == "negative":
        computed_outcome = "Not Interested"
    else:
        computed_outcome = lead_data.get("outcome") or "Completed"

    # Fallback phone and name resolution
    fb_phone = (existing_call.get("caller_phone") if existing_call else None)
    fb_name = (existing_call.get("caller_name") if existing_call else None)

    if not fb_phone and room_name:
        for p in re.split(r'[-_]', room_name):
            cleaned = re.sub(r'[^\d+]', '', p)
            if len(cleaned) >= 10:
                if len(cleaned) == 11 and cleaned.startswith('0'):
                    cleaned = cleaned[1:]
                elif len(cleaned) == 12 and cleaned.startswith('91'):
                    cleaned = cleaned[2:]
                fb_phone = cleaned
                break

    if organization_id and (not fb_phone or not fb_name or fb_name in ("Unknown", "Prospect")):
        try:
            from app.services.caller_lookup import CallerLookupService
            c_svc = CallerLookupService(_get_supabase())
            if fb_phone:
                matched_cust = await c_svc.lookup_caller(organization_id, fb_phone)
                if matched_cust and (not fb_name or fb_name in ("Unknown", "Prospect")):
                    fb_name = matched_cust.get("full_name")
            else:
                c_list = await asyncio.to_thread(
                    _get_supabase().table("customer_contacts")
                    .select("phone_number, full_name")
                    .eq("organization_id", organization_id)
                    .limit(2)
                    .execute
                )
                if c_list.data and len(c_list.data) == 1:
                    fb_phone = c_list.data[0].get("phone_number")
                    fb_name = c_list.data[0].get("full_name")
        except Exception:
            pass

    resolved_phone = lead_data.get("contact_phone") or fb_phone or "Unknown"
    resolved_name = lead_data.get("contact_name") or fb_name or "Prospect"
    if resolved_name in ("Unknown", "None", ""):
        resolved_name = fb_name or "Prospect"

    # Update voice_calls with extracted sentiment, outcome, caller_phone, caller_name and call summary
    if original_call_id:
        try:
            raw_sentiment = str(lead_data.get("sentiment", "neutral")).lower().strip()
            if (computed_outcome in ("Lead Captured", "Callback Scheduled", "Appointment Booked") or lead_data.get("is_lead")) and raw_sentiment != "negative":
                sentiment_val = "positive"
            else:
                sentiment_val = raw_sentiment if raw_sentiment in ("positive", "neutral", "negative") else "neutral"

            update_data = {
                "sentiment": sentiment_val,
                "call_summary": lead_data.get("call_summary", ""),
                "outcome": computed_outcome
            }
            if resolved_phone and resolved_phone != "Unknown":
                update_data["caller_phone"] = resolved_phone
            if resolved_name and resolved_name != "Prospect":
                update_data["caller_name"] = resolved_name

            await asyncio.to_thread(
                _get_supabase().table("voice_calls").update(update_data).eq("id", original_call_id).execute
            )
            logger.info(f"[extract_and_save_lead] Updated voice_calls with sentiment '{sentiment_val}' and outcome '{computed_outcome}' (call_id: {original_call_id})")
        except Exception as e:
            logger.error(f"Failed to update voice_call with extracted sentiment: {e}")

        from app.services.integration_executor import IntegrationExecutor
        from app.services.notification_service import NotificationService
        executor = IntegrationExecutor()

        # 2. Insert into leads
        lead_id = None
        if lead_data.get("is_lead"):
            try:
                interest_level_val = str(lead_data.get("interest_level", "medium")).lower()
                initial_stage = (
                    "hot" if interest_level_val == "hot"
                    else "qualified" if interest_level_val == "high"
                    else "new"
                )

                lead_payload = {
                    "user_id": user_id,
                    "agent_id": agent_id,
                    "full_name": resolved_name,
                    "phone": resolved_phone if resolved_phone != "Unknown" else None,
                    "email": lead_data.get("contact_email"),
                    "company_name": lead_data.get("company"),
                    "interest_level": lead_data.get("interest_level", "medium"),
                    "budget_range": lead_data.get("budget_range"),
                    "timeline": lead_data.get("timeline"),
                    "call_summary": lead_data.get("call_summary"),
                    "extracted_data": lead_data.get("extracted_data", {}),
                    "status": initial_stage,
                    "stage": initial_stage,
                    "source": "voice_demo"
                }
                if original_call_id:
                    lead_payload["call_id"] = original_call_id

                for attempt in range(3):
                    try:
                        lead_res = await asyncio.to_thread(
                            _get_supabase().table("leads").insert(lead_payload).execute
                        )
                        if lead_res.data:
                            lead_id = lead_res.data[0].get("id")
                            logger.info(f"[extract_and_save_lead] Successfully inserted lead {lead_id} for user {user_id}")
                            break
                    except Exception as ins_err:
                        logger.warning(f"[extract_and_save_lead] Lead insert attempt {attempt+1} failed: {ins_err}")
                        if attempt < 2:
                            await asyncio.sleep(0.5)
                        else:
                            raise ins_err

                # Update voice_calls with lead_id
                if lead_id and original_call_id:
                    try:
                        await asyncio.to_thread(
                            _get_supabase().table("voice_calls").update({"lead_id": lead_id}).eq("id", original_call_id).execute
                        )
                    except Exception as v_err:
                        logger.warning(f"Failed to link lead_id to voice_call: {v_err}")

                # Trigger Lead Captured event on connected integrations
                if lead_id:
                    try:
                        asyncio.create_task(executor.on_lead_captured(agent_id, {
                            "lead_id": lead_id,
                            "agent_id": agent_id,
                            "user_id": user_id,
                            "organization_id": organization_id,
                            "contact_name": resolved_name,
                            "contact_phone": resolved_phone,
                            "contact_email": lead_data.get("contact_email", ""),
                            "company_name": lead_data.get("company", ""),
                            "interest_level": lead_data.get("interest_level", "medium"),
                            "budget_range": lead_data.get("budget_range", ""),
                            "timeline": lead_data.get("timeline", ""),
                            "call_summary": lead_data.get("call_summary", ""),
                            "extracted_data": lead_data.get("extracted_data", {})
                        }))
                    except Exception as e:
                        logger.error(f"Error triggering on_lead_captured: {e}")

                # Task 4.3: Dispatch Real-time Qualified Lead Alert (Telegram + In-App Dashboard Notification Bell)
                if user_id and lead_id:
                    try:
                        lead_int = str(lead_data.get("interest_level", "warm")).capitalize()
                        c_disp = f"{resolved_name} ({resolved_phone})" if (resolved_name and resolved_name != "Unknown" and resolved_phone and resolved_phone != "Unknown") else (resolved_phone if resolved_phone != "Unknown" else resolved_name)
                        company_disp = lead_data.get("company") or "Direct Prospect"
                        lead_notif_title = f"🎯 New {lead_int} Lead: {resolved_name or 'Prospect'}"
                        lead_notif_body = (
                            f"👤 *Contact:* {c_disp}\n"
                            f"🏢 *Company:* {company_disp}\n"
                            f"🔥 *Interest Level:* {lead_int}\n"
                            f"💰 *Budget:* {lead_data.get('budget_range') or 'Flexible'} | ⏱️ *Timeline:* {lead_data.get('timeline') or 'Immediate'}\n"
                            f"📝 *Summary:* {lead_data.get('call_summary') or 'Captured from voice conversation'}"
                        )
                        asyncio.create_task(NotificationService.dispatch(
                            user_id=user_id,
                            event_type="new_lead",
                            title=lead_notif_title,
                            message=lead_notif_body,
                            payload={
                                "lead_id": lead_id,
                                "agent_id": agent_id,
                                "call_id": original_call_id,
                                "contact_name": resolved_name,
                                "contact_phone": resolved_phone,
                                "interest_level": lead_data.get("interest_level", "medium"),
                                "budget_range": lead_data.get("budget_range", ""),
                                "timeline": lead_data.get("timeline", "")
                            }
                        ))
                        logger.info(f"[extract_and_save_lead] Dispatched real-time new_lead notification for lead {lead_id}")
                    except Exception as notif_l_err:
                        logger.warning(f"[extract_and_save_lead] Failed to dispatch new_lead notification: {notif_l_err}")

                # Task 4.2: Automated Welcome & Next-Step Message to Interested Prospect via WhatsApp/SMS/Email (Rule 52, 53)
                prospect_email = lead_data.get("contact_email") or ""
                if (resolved_phone and resolved_phone != "Unknown") or prospect_email:
                    try:
                        asyncio.create_task(executor.dispatch_interested_followup(
                            agent_id=agent_id,
                            prospect_data={
                                "contact_name": resolved_name,
                                "contact_phone": resolved_phone if resolved_phone != "Unknown" else "",
                                "contact_email": prospect_email,
                                "business_name": b_name_extracted,
                                "organization_id": organization_id,
                                "user_id": user_id,
                                "call_summary": lead_data.get("call_summary", ""),
                                "callback_scheduled": lead_data.get("callback_scheduled", False),
                                "callback_time_iso": lead_data.get("callback_time_iso"),
                                "interest_level": lead_data.get("interest_level", "medium")
                            }
                        ))
                        logger.info(f"[extract_and_save_lead] Dispatched automated welcome/fulfillment task for phone={resolved_phone}, email={prospect_email}")
                    except Exception as fol_err:
                        logger.warning(f"[extract_and_save_lead] Failed to dispatch interested followup: {fol_err}")

            except Exception as e:
                logger.error(f"Failed to save lead: {e}")

        # 2b. Handle Appointment Booking (deduplicated against mid-call book_appointment_slot tool)
        appointment_id = None
        if lead_data.get("appointment_booked") or computed_outcome == "Appointment Booked":
            try:
                existing_apt_id = None
                if original_call_id:
                    try:
                        dup_chk = await asyncio.to_thread(
                            _get_supabase().table("appointments")
                            .select("id")
                            .eq("voice_call_id", original_call_id)
                            .limit(1)
                            .execute
                        )
                        if dup_chk and dup_chk.data and len(dup_chk.data) > 0:
                            existing_apt_id = dup_chk.data[0].get("id")
                            appointment_id = existing_apt_id
                            logger.info(f"[extract_and_save_lead] Appointment {existing_apt_id} already created mid-call for voice_call_id={original_call_id}; skipping duplicate insert.")
                    except Exception as dup_err:
                        logger.warning(f"[extract_and_save_lead] Duplicate appointment check warning: {dup_err}")

                if not existing_apt_id:
                    apt_time = lead_data.get("appointment_time_iso")
                    if not apt_time:
                        from datetime import timedelta
                        apt_time = (datetime.utcnow() + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0).isoformat() + "Z"

                    prospect_email = lead_data.get("contact_email") or ""
                    apt_payload = {
                        "user_id": user_id,
                        "agent_id": agent_id,
                        "contact_name": resolved_name if resolved_name not in ("Prospect", "Unknown") else "Client",
                        "contact_phone": resolved_phone if resolved_phone != "Unknown" else "",
                        "contact_email": prospect_email or None,
                        "scheduled_at": apt_time,
                        "duration_minutes": 30,
                        "status": "scheduled",
                        "booked_via": "voice",
                        "meeting_type": "Appointment / Demo",
                        "notes": lead_data.get("call_summary") or "Booked via voice agent conversation.",
                        "extracted_data": lead_data.get("extracted_data") or {},
                        "voice_call_id": original_call_id,
                        "metadata": {
                            "source": "voice_sandbox" if "sandbox" in str(room_name or "") else "voice_call",
                            "room_name": room_name or ""
                        }
                    }
                    if organization_id:
                        apt_payload["organization_id"] = organization_id
                    for apt_attempt in range(3):
                        try:
                            apt_res = await asyncio.to_thread(
                                _get_supabase().table("appointments").insert(apt_payload).execute
                            )
                            if apt_res.data and len(apt_res.data) > 0:
                                appointment_id = apt_res.data[0].get("id")
                                logger.info(f"[extract_and_save_lead] Successfully inserted appointment {appointment_id} for user {user_id}")
                                break
                        except Exception as ins_apt_err:
                            logger.warning(f"[extract_and_save_lead] Appointment insert attempt {apt_attempt+1} failed: {ins_apt_err}")
                            if apt_attempt < 2:
                                await asyncio.sleep(0.5)
                            else:
                                raise ins_apt_err

                if appointment_id:
                    if original_call_id:
                        try:
                            await asyncio.to_thread(
                                _get_supabase().table("voice_calls").update({"appointment_id": appointment_id}).eq("id", original_call_id).execute
                            )
                        except Exception as apt_link_err:
                            logger.warning(f"Failed to link appointment_id to voice_call: {apt_link_err}")

                    # Dispatch real-time appointment notification
                    if user_id:
                        try:
                            asyncio.create_task(NotificationService.dispatch(
                                user_id=user_id,
                                event_type="appointment_scheduled",
                                title=f"📅 New Appointment: {resolved_name}",
                                message=(
                                    f"👤 Contact: {resolved_name} ({resolved_phone})\n"
                                    f"⏰ Slot: {apt_time}\n"
                                    f"📝 Details: {lead_data.get('call_summary') or 'Appointment booked via voice agent'}"
                                ),
                                payload={
                                    "appointment_id": appointment_id,
                                    "agent_id": agent_id,
                                    "call_id": original_call_id,
                                    "contact_name": resolved_name,
                                    "contact_phone": resolved_phone,
                                    "scheduled_at": apt_time
                                }
                            ))
                        except Exception as apt_notif_err:
                            logger.warning(f"Failed to dispatch appointment notification: {apt_notif_err}")
            except Exception as apt_err:
                logger.error(f"[extract_and_save_lead] Failed to insert appointment: {apt_err}")

        # Sync to customer_contacts table:
        # EVERY caller who gave their name, phone, or inquired should be synced for future recognition.
        try:
            if not organization_id and user_id:
                try:
                    prof_org = await asyncio.to_thread(
                        _get_supabase().table("profiles").select("organization_id").eq("id", user_id).maybe_single().execute
                    )
                    if prof_org and prof_org.data:
                        organization_id = prof_org.data.get("organization_id")
                except Exception as org_f_err:
                    logger.warning(f"Could not resolve organization_id from user_id: {org_f_err}")

            if not organization_id and agent_id:
                try:
                    ag_org = await asyncio.to_thread(
                        _get_supabase().table("agents").select("organization_id").eq("id", agent_id).maybe_single().execute
                    )
                    if ag_org and ag_org.data:
                        organization_id = ag_org.data.get("organization_id")
                except Exception:
                    pass

            if not organization_id and existing_call and existing_call.get("organization_id"):
                organization_id = existing_call.get("organization_id")

            if not organization_id:
                logger.warning(f"[extract_and_save_lead] Missing organization_id for call={original_call_id}, user={user_id}, agent={agent_id}; skipping org-scoped customer_contacts sync to prevent cross-tenant leak.")

            is_outbound = bool(contact_id) or (existing_call and (existing_call.get("direction") == "outbound" or existing_call.get("metadata", {}).get("direction") == "outbound"))
            has_positive_interest = bool(
                lead_id or
                (lead_data and (
                    lead_data.get("is_lead") or 
                    lead_data.get("callback_scheduled") or 
                    lead_data.get("callback_requested") or 
                    lead_data.get("sentiment") in ("positive", "interested") or
                    lead_data.get("interest_level") in ("medium", "high", "hot")
                ))
            )
            has_caller_info = bool(resolved_name and resolved_name != "Prospect") or bool(lead_data and (lead_data.get("contact_phone") or lead_data.get("contact_email")))

            if is_outbound and not has_positive_interest and not has_caller_info:
                logger.info(f"[extract_and_save_lead] Outbound call to prospect did not result in a positive lead/callback or contact name. Skipping customer_contacts sync to keep CRM clean.")
            else:
                contact_phone_to_sync = (
                    (resolved_phone if resolved_phone not in ("Unknown", "Browser Sandbox") else None) or
                    (existing_call.get("caller_phone") if existing_call and existing_call.get("caller_phone") not in ("Unknown", "Browser Sandbox") else None) or 
                    (existing_call.get("metadata", {}).get("to_number") if existing_call else None) or
                    (lead_data.get("contact_phone") if lead_data else None)
                )
                if not contact_phone_to_sync and original_call_id:
                    try:
                        call_rec = await asyncio.to_thread(
                            _get_supabase().table("voice_calls").select("caller_phone").eq("id", original_call_id).single().execute
                        )
                        if call_rec.data and call_rec.data.get("caller_phone") not in ("Unknown", "Browser Sandbox"):
                            contact_phone_to_sync = call_rec.data.get("caller_phone")
                    except Exception:
                        pass

                if (not contact_phone_to_sync or contact_phone_to_sync in ("Browser Sandbox", "Unknown")) and user_id:
                    try:
                        u_p = await asyncio.to_thread(_get_supabase().table("profiles").select("phone, full_name").eq("id", user_id).maybe_single().execute)
                        if u_p and u_p.data and u_p.data.get("phone"):
                            contact_phone_to_sync = u_p.data.get("phone")
                            if not resolved_name or resolved_name in ("Prospect", "Caller"):
                                resolved_name = u_p.data.get("full_name") or "Tester"
                    except Exception:
                        pass

                if contact_phone_to_sync and contact_phone_to_sync != "Unknown" and organization_id:
                    from app.services.caller_lookup import CallerLookupService
                    c_svc = CallerLookupService(_get_supabase())
                    sync_tags = []
                    if lead_data and lead_data.get("is_lead"):
                        sync_tags.append("lead")
                    if is_check_inquiry or lead_data.get("appointment_booked"):
                        sync_tags.append("appointment")
                    if not sync_tags:
                        sync_tags.append("outbound" if is_outbound else "inbound")

                    await c_svc.upsert_from_call(
                        organization_id=organization_id,
                        phone_number=contact_phone_to_sync,
                        caller_name=resolved_name if resolved_name != "Prospect" else None,
                        email=lead_data.get("contact_email") if lead_data else None,
                        company=lead_data.get("company") if lead_data else None,
                        call_summary=lead_data.get("call_summary") if lead_data else None,
                        direction="outbound" if is_outbound else "inbound",
                        tags=sync_tags
                    )
                    logger.info(f"[extract_and_save_lead] Synced caller {contact_phone_to_sync} to customer_contacts (is_outbound={is_outbound}, tags={sync_tags})")
        except Exception as c_sync_err:
            logger.warning(f"[extract_and_save_lead] Customer contacts sync failed: {c_sync_err}")

        # 3. Handle Callbacks
        if lead_data.get("callback_scheduled"):
            try:
                cb_phone = lead_data.get("contact_phone") or (resolved_phone if resolved_phone != "Unknown" else None) or "Unknown"
                cb_name = lead_data.get("callback_name") or lead_data.get("contact_name") or (resolved_name if resolved_name != "Prospect" else None) or "Unknown"

                # Parse the ISO time
                callback_time = lead_data.get("callback_time_iso")
                if not callback_time:
                    # Default: 2 hours from now UTC
                    from datetime import timedelta
                    callback_time = (datetime.utcnow() + timedelta(hours=2)).replace(microsecond=0).isoformat() + "Z"

                # If lead_id was not just created, try searching for existing lead by phone
                if not lead_id and cb_phone != "Unknown":
                    try:
                        existing_lead = await asyncio.to_thread(
                            _get_supabase().table("leads").select("id").eq("phone", cb_phone).eq("user_id", user_id).limit(1).execute
                        )
                        if existing_lead.data:
                            lead_id = existing_lead.data[0].get("id")
                    except Exception as e:
                        logger.error(f"Failed to lookup existing lead: {e}")

                await asyncio.to_thread(
                    _get_supabase().table("callbacks").insert({
                        "organization_id": organization_id,
                        "agent_id": agent_id,
                        "lead_id": lead_id,
                        "original_call_id": original_call_id,
                        "prospect_name": cb_name,
                        "prospect_phone": cb_phone,
                        "scheduled_at": callback_time,
                        "timezone": caller_tz if 'caller_tz' in locals() else "Asia/Kolkata",
                        "notes": lead_data.get("callback_reason") or "Callback requested by prospect during call.",
                        "status": "scheduled",
                        "priority": "normal"
                    }).execute
                )
                logger.info(f"Callback successfully detected and scheduled for prospect {cb_name} ({cb_phone}) at {callback_time}")

                # Trigger Callback Scheduled event
                if executor:
                    try:
                        asyncio.create_task(executor.on_callback_scheduled(agent_id, {
                            "agent_id": agent_id,
                            "user_id": user_id,
                            "organization_id": organization_id,
                            "prospect_name": lead_data.get("callback_name") or lead_data.get("contact_name") or "Unknown",
                            "prospect_phone": cb_phone,
                            "scheduled_at": callback_time,
                            "notes": lead_data.get("callback_reason") or "Callback requested by prospect during call."
                        }))
                    except Exception as e:
                        logger.error(f"Error triggering on_callback_scheduled: {e}")

            except Exception as e:
                logger.error(f"Failed to schedule callback: {e}")
        # Resolve contact_id from metadata or room_name if not explicitly passed
        if not contact_id and original_call_id:
            try:
                call_res = await asyncio.to_thread(
                    _get_supabase().table("voice_calls").select("metadata").eq("id", original_call_id).maybe_single().execute
                )
                if call_res.data and call_res.data.get("metadata"):
                    contact_id = call_res.data["metadata"].get("contact_id")
            except Exception as e:
                logger.error(f"Failed to resolve contact_id from voice_calls metadata in extract_and_save_lead: {e}")

        if not contact_id and call_sid:
            try:
                call_res = await asyncio.to_thread(
                    _get_supabase().table("voice_calls").select("metadata").or_(f"metadata->>provider_call_id.eq.{call_sid},metadata->>session_id.eq.{call_sid}").order("created_at", desc=True).limit(1).execute
                )
                if call_res.data and len(call_res.data) > 0 and call_res.data[0].get("metadata"):
                    contact_id = call_res.data[0]["metadata"].get("contact_id")
            except Exception as e:
                logger.error(f"Failed to resolve contact_id from voice_calls metadata by call_sid in extract_and_save_lead: {e}")

        if not contact_id and room_name and "--" in room_name:
            p = room_name.split("--")
            if len(p) >= 3:
                try:
                    import uuid as _uuid
                    _uuid.UUID(str(p[2]))
                    contact_id = p[2]
                except Exception:
                    pass

        # 4. Update Campaign Stats and dispositions if outbound campaign call
        if contact_id:
            try:
                contact_res = await asyncio.to_thread(
                    _get_supabase().table("campaign_contacts").select("campaign_id").eq("id", contact_id).single().execute
                )
                if contact_res.data:
                    campaign_id = contact_res.data["campaign_id"]
                    
                    # Update contact status
                    update_fields = {"call_status": "answered"}
                    if original_call_id:
                        update_fields["call_id"] = original_call_id
                    if lead_id:
                        update_fields["lead_id"] = lead_id
                    
                    await asyncio.to_thread(
                        _get_supabase().table("campaign_contacts").update(update_fields).eq("id", contact_id).execute
                    )
                    logger.info(f"[Campaign Update] Updated campaign_contact {contact_id} call_status=answered, call_id={original_call_id}, lead_id={lead_id}")
                    
                    # Increment leads count on campaigns table
                    if lead_id and campaign_id:
                        camp_res = await asyncio.to_thread(
                            _get_supabase().table("campaigns").select("leads_generated").eq("id", campaign_id).single().execute
                        )
                        if camp_res.data:
                            current_leads = camp_res.data.get("leads_generated", 0) or 0
                            await asyncio.to_thread(
                                _get_supabase().table("campaigns").update({
                                    "leads_generated": current_leads + 1
                                }).eq("id", campaign_id).execute
                            )
                            logger.info(f"[Campaign Update] Incremented leads_generated for campaign {campaign_id}")
            except Exception as campaign_err:
                logger.error(f"Failed to update campaign/contact statistics: {campaign_err}")

        # 5.5 Extract and record structured revenue events behind feature flag
        rev_event = None
        if user_id:
            try:
                from app.services.revenue_service import RevenueService
                det_source = "campaign" if campaign_id else ("callback" if lead_data.get("callback_scheduled") else "inbound")
                rev_event = await RevenueService.process_call_revenue(
                    business_id=user_id,
                    call_id=original_call_id,
                    lead_id=lead_id,
                    transcript=transcript,
                    summary=lead_data.get("call_summary", ""),
                    caller_phone=resolved_phone if resolved_phone != "Unknown" else None,
                    source=det_source,
                    groq_api_key=groq_key,
                    gemini_api_key=gemini_key
                )
            except Exception as rev_err:
                logger.warning(f"[extract_and_save_lead] Revenue event processing warning: {rev_err}")

        # 6. Dispatch post-call summary alert to Dashboard & Telegram
        if user_id:
            try:
                from app.services.notification_service import NotificationService
                c_name = lead_data.get("contact_name") or "Caller"
                c_phone = (
                    lead_data.get("contact_phone")
                    or (existing_call.get("caller_number") if existing_call else None)
                    or (existing_call.get("caller_phone") if existing_call else None)
                    or (existing_call.get("metadata", {}).get("from_number") if existing_call else None)
                    or (existing_call.get("metadata", {}).get("caller_number") if existing_call else None)
                    or (existing_call.get("metadata", {}).get("to_number") if existing_call else None)
                    or ""
                )
                is_sandbox_room = bool(room_name and "sandbox" in str(room_name).lower())
                c_dir_raw = (
                    (existing_call.get("metadata", {}).get("direction") if existing_call else None)
                    or (existing_call.get("direction") if existing_call else None)
                    or ("sandbox" if is_sandbox_room else "Inbound")
                )
                raw_dir_lower = str(c_dir_raw).lower()
                if is_sandbox_room or any(k in raw_dir_lower for k in ("sandbox", "web", "console", "browser", "demo")):
                    c_dir_str = "Web Console"
                elif "out" in raw_dir_lower:
                    c_dir_str = "Outbound"
                else:
                    c_dir_str = "Inbound"
                c_summary = lead_data.get("call_summary") or "Conversation completed."
                c_sentiment = str(lead_data.get("sentiment", "neutral")).capitalize()
                
                # Format clean title without artifacts like "Caller ()"
                if c_name and c_name != "Caller":
                    notif_title = f"📞 {c_dir_str} Call: {c_name}" + (f" ({c_phone})" if c_phone else "")
                elif c_phone:
                    notif_title = f"📞 {c_dir_str} Call: {c_phone}"
                else:
                    notif_title = f"📞 {c_dir_str} Call"

                contact_display = f"{c_name} ({c_phone})" if (c_name != "Caller" and c_phone) else (c_phone or c_name if c_name != "Caller" else "Customer")

                notif_body = (
                    f"• Type: {c_dir_str} Call\n"
                    f"• Contact: {contact_display}\n"
                    f"• Duration: {duration_seconds}s | Sentiment: {c_sentiment}\n"
                    f"• Summary: {c_summary}"
                )
                if lead_data.get("is_lead"):
                    notif_body += f"\n• 🎯 Qualified Lead: {str(lead_data.get('interest_level', 'medium')).upper()}"
                if lead_data.get("callback_scheduled"):
                    notif_body += f"\n• ⏰ Callback Scheduled: {lead_data.get('callback_time_iso') or 'Later'}"

                notif_payload = {
                    "call_id": original_call_id,
                    "agent_id": agent_id,
                    "duration": duration_seconds,
                    "phone": c_phone,
                    "contact_name": c_name if c_name != "Caller" else None,
                    "summary": c_summary,
                    "sentiment": c_sentiment,
                    "direction": c_dir_str.lower()
                }

                # Add Revenue Quote & Single-Use Action Buttons if quote detected
                if rev_event and rev_event.get("quoted_amount"):
                    from app.services.revenue_service import RevenueService
                    q_amt = rev_event["quoted_amount"]
                    q_cur = rev_event.get("currency", "INR")
                    app_base = os.getenv("NEXT_PUBLIC_APP_URL", "https://vaakriti.com").rstrip("/")
                    won_token = RevenueService.generate_action_token(rev_event["id"], user_id, "won")
                    lost_token = RevenueService.generate_action_token(rev_event["id"], user_id, "lost")
                    won_url = f"{app_base}/api/revenue/action?token={won_token}"
                    lost_url = f"{app_base}/api/revenue/action?token={lost_token}"

                    notif_body += (
                        f"\n\n💰 *Quote Discussed:* {q_cur} {q_amt:,.2f}\n"
                        f"👉 [Mark Won ({q_cur} {q_amt:,.2f})]({won_url})\n"
                        f"❌ [Mark Lost]({lost_url})"
                    )
                    notif_payload["revenue_event_id"] = rev_event["id"]
                    notif_payload["quoted_amount"] = q_amt
                    notif_payload["won_url"] = won_url
                    notif_payload["lost_url"] = lost_url

                await NotificationService.dispatch(
                    user_id=user_id,
                    event_type="call_completed",
                    title=notif_title,
                    message=notif_body,
                    payload=notif_payload
                )
                logger.info(f"[extract_and_save_lead] Dispatched call_completed notification for user {user_id}")
            except Exception as notif_err:
                logger.warning(f"[extract_and_save_lead] Failed to dispatch notification: {notif_err}")

        # 6.5 Write to activity_log for real-time dashboard feed (Rule 49 & 60)
        if user_id:
            try:
                act_type = "lead_captured" if lead_data.get("is_lead") else ("appointment_booked" if lead_data.get("callback_scheduled") else "call_ended")
                act_title = (
                    f"Lead Captured: {resolved_name}" if lead_data.get("is_lead")
                    else (f"Callback Scheduled: {resolved_name}" if lead_data.get("callback_scheduled")
                    else f"Call Completed ({c_dir_str})")
                )
                act_desc = lead_data.get("call_summary") or f"{duration_seconds}s call completed with {c_sentiment} sentiment."
                act_payload = {
                    "user_id": user_id,
                    "title": act_title,
                    "description": act_desc,
                    "activity_type": act_type
                }
                if organization_id:
                    act_payload["organization_id"] = organization_id
                
                try:
                    await asyncio.to_thread(
                        _get_supabase().table("activity_log").insert(act_payload).execute
                    )
                except Exception:
                    await asyncio.to_thread(
                        _get_supabase().table("activity_log").insert({
                            "user_id": user_id,
                            "title": act_title,
                            "description": act_desc,
                            "activity_type": act_type
                        }).execute
                    )
                logger.info(f"[extract_and_save_lead] Logged activity_log item '{act_title}' ({act_type}) for user {user_id}")
            except Exception as act_err:
                logger.warning(f"[extract_and_save_lead] Failed to write activity_log: {act_err}")

        # 7. Trigger Call Completed event on connected agent integrations
        if executor:
            try:
                call_payload = {
                    "agent_id": agent_id,
                    "user_id": user_id,
                    "organization_id": organization_id,
                    "transcript": transcript,
                    "duration_seconds": duration_seconds,
                    "call_summary": lead_data.get("call_summary", ""),
                    "sentiment": lead_data.get("sentiment", "neutral"),
                    "contact_name": (lead_data.get("contact_name") if lead_data.get("contact_name") not in ("Unknown", "Caller", "Prospect", None, "") else c_name) or "Customer",
                    "contact_phone": lead_data.get("contact_phone") or c_phone or "",
                    "contact_email": lead_data.get("contact_email", ""),
                    "lead_id": lead_id
                }
                asyncio.create_task(executor.on_call_completed(agent_id, call_payload))
            except Exception as e:
                logger.error(f"Error triggering on_call_completed: {e}")

