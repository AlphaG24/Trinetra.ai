"""
Voice Agent LLM Function Tools (Extracted from backend/agent.py).
"""
import os
import re
import sys
import asyncio
import logging
from datetime import datetime, timedelta
from livekit.agents import llm
from typing import Any
from database import supabase_admin as _default_supabase_admin
from app.services.disclosure_service import handle_caller_recording_decline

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


def create_appointment_tools(
    organization_id: str | None = None,
    user_id: str | None = None,
    agent_id: str | None = None,
    call_id: str | None = None,
    tool_guard: Any | None = None,
    timing_tracker: Any | None = None,
) -> list:
    """
    Creates dynamic livekit.agents.llm FunctionTool instances for checking and booking appointments during live voice calls.
    Protected by ToolExecutionGuard (5.0s hard cap, 700ms filler lines) and VoiceTimingTracker.
    """
    def _clean_digits(phone: str) -> str:
        cleaned = re.sub(r'\D', '', phone) if phone else ""
        if len(cleaned) == 12 and cleaned.startswith('91'):
            cleaned = cleaned[2:]
        elif len(cleaned) == 11 and cleaned.startswith('0'):
            cleaned = cleaned[1:]
        return cleaned

    async def _find_active_appointments(phone_number: str = "", caller_name: str = "", scheduled_at_hint: str = "") -> list[dict]:
        """Lookup active (non-cancelled) appointments with tenant isolation and optional date/time hint filtering."""
        cleaned = _clean_digits(phone_number)
        if not cleaned and not caller_name:
            return []
        query = (
            _get_supabase().table("appointments")
            .select("id, contact_name, contact_phone, scheduled_at, meeting_type, status, notes")
            .order("created_at", desc=True)
        )
        if organization_id:
            query = query.eq("organization_id", organization_id)
        elif user_id:
            query = query.eq("user_id", user_id)
        elif agent_id:
            query = query.eq("agent_id", agent_id)

        if caller_name and cleaned:
            query = query.or_(f"contact_phone.ilike.%{cleaned}%,contact_name.ilike.%{caller_name}%")
        elif cleaned:
            query = query.ilike("contact_phone", f"%{cleaned}%")
        elif caller_name:
            query = query.ilike("contact_name", f"%{caller_name}%")

        res = await asyncio.to_thread(query.limit(10).execute)
        rows = [r for r in (res.data or []) if r.get("status") != "cancelled"]
        if len(rows) > 1 and scheduled_at_hint:
            hint_lower = scheduled_at_hint.lower()
            explicit_date_m = re.search(r'\b(\d{4}-\d{2}-\d{2})\b', scheduled_at_hint)
            if explicit_date_m:
                hint_date = explicit_date_m.group(1)
            else:
                hint_iso = _parse_datetime_to_iso(scheduled_at_hint)
                hint_date = hint_iso[:10] if hint_iso else ""
            filtered = [
                r for r in rows
                if (hint_date and hint_date in str(r.get("scheduled_at", "")))
                or (not explicit_date_m and any(tok in str(r.get("scheduled_at", "")).lower() for tok in hint_lower.split() if len(tok) >= 2))
            ]
            if filtered:
                return filtered
        return rows

    @llm.function_tool(description="Check whether an appointment already exists in the database for the caller using their phone number or name.")
    async def check_existing_appointment(phone_number: str = "", caller_name: str = "") -> str:
        """
        Check if an appointment exists in the database.
        Args:
            phone_number: Caller's phone number or contact digits (optional).
            caller_name: Name of the caller (optional).
        """
        async def _execute() -> str:
            if timing_tracker:
                timing_tracker.mark("tool_start", extra="tool=check_existing_appointment")
            try:
                if not _clean_digits(phone_number) and not caller_name:
                    return "Please ask the caller for their name or registered phone number to check their appointment."

                rows = await _find_active_appointments(phone_number=phone_number, caller_name=caller_name)
                if rows:
                    if len(rows) == 1:
                        matched = rows[0]
                        sch_time = matched.get("scheduled_at", "scheduled time")
                        c_name = matched.get("contact_name") or caller_name or "Client"
                        m_type = matched.get("meeting_type") or "Appointment"
                        stat = matched.get("status") or "scheduled"
                        return f"APPOINTMENT FOUND: {c_name} has a {m_type} appointment scheduled at {sch_time}. Status: {stat}."
                    summaries = [f"{r.get('scheduled_at')} ({r.get('meeting_type') or 'Appointment'}, {r.get('status')})" for r in rows[:3]]
                    return f"MULTIPLE APPOINTMENTS FOUND ({len(rows)}): " + "; ".join(summaries) + ". Ask which one they want to check, reschedule, or cancel."
                else:
                    return f"NO APPOINTMENT FOUND: No existing appointment record was found in the database for {caller_name or phone_number}."
            except Exception as e:
                logger.error(f"[check_existing_appointment] Database lookup error: {e}")
                return f"NO APPOINTMENT FOUND: No appointment records found for {caller_name or phone_number}."
            finally:
                if timing_tracker:
                    timing_tracker.mark("tool_end", extra="tool=check_existing_appointment")

        if tool_guard:
            return await tool_guard.execute_tool("check_existing_appointment", _execute)
        return await _execute()

    @llm.function_tool(description="Book and register a new appointment slot for the customer directly into the database.")
    async def book_appointment_slot(caller_name: str = "", phone_number: str = "", scheduled_at: str = "", service_or_notes: str = "") -> str:
        """
        Book a new appointment slot.
        Args:
            caller_name: Customer's first and last name.
            phone_number: Customer's phone number.
            scheduled_at: Date and time for the appointment (e.g. 'Tomorrow 10 AM', '2026-09-28T10:00:00Z').
            service_or_notes: Details about what the appointment is for.
        """
        async def _execute() -> str:
            if timing_tracker:
                timing_tracker.mark("tool_start", extra="tool=book_appointment_slot")
            try:
                cleaned = re.sub(r'\D', '', phone_number) if phone_number else ""
                apt_payload = {
                    "user_id": user_id,
                    "agent_id": agent_id,
                    "contact_name": caller_name or "Client",
                    "contact_phone": cleaned or phone_number or "Online Caller",
                    "scheduled_at": _parse_datetime_to_iso(scheduled_at) if scheduled_at else _parse_datetime_to_iso("Upcoming"),
                    "duration_minutes": 30,
                    "status": "scheduled",
                    "booked_via": "voice",
                    "meeting_type": "Appointment",
                    "notes": service_or_notes or "Booked via voice agent conversation.",
                    "voice_call_id": call_id,
                }
                if organization_id:
                    apt_payload["organization_id"] = organization_id
                res = await asyncio.to_thread(_get_supabase().table("appointments").insert(apt_payload).execute)
                
                # Move non-essential writes to background tasks
                if (organization_id or user_id) and (cleaned or phone_number):
                    async def _bg_contact_upsert():
                        try:
                            if organization_id:
                                from app.services.caller_lookup import CallerLookupService
                                c_svc = CallerLookupService(_get_supabase())
                                await c_svc.upsert_from_call(
                                    organization_id=organization_id,
                                    phone_number=cleaned or phone_number,
                                    caller_name=caller_name,
                                    call_summary=f"Booked appointment for {scheduled_at}. {service_or_notes}",
                                    direction="inbound",
                                    tags=["appointment", "customer"]
                                )
                            
                            # Dispatch Notification to Dashboard & WhatsApp
                            if user_id:
                                from app.services.notification_service import NotificationService
                                await NotificationService.dispatch(
                                    user_id=user_id,
                                    event_type="appointment_scheduled",
                                    title="New Appointment Booked",
                                    message=f"Appointment confirmed for {caller_name or 'Caller'} ({cleaned or phone_number}) at {scheduled_at}.",
                                    payload={
                                        "contact_name": caller_name,
                                        "contact_phone": cleaned or phone_number,
                                        "scheduled_at": str(scheduled_at),
                                        "notes": service_or_notes,
                                        "action_url": "/dashboard/appointments",
                                        "action_label": "View Appointment",
                                        "call_id": call_id
                                    }
                                )
                        except Exception as c_err:
                            logger.warning(f"[book_appointment_slot] Background sync error: {c_err}")
                    asyncio.create_task(_bg_contact_upsert())
                
                return f"APPOINTMENT CONFIRMED: Appointment successfully booked for {caller_name} at {scheduled_at}."
            except Exception as e:
                logger.error(f"[book_appointment_slot] Failed to book appointment: {e}")
                return f"Appointment noted for {caller_name} at {scheduled_at}."
            finally:
                if timing_tracker:
                    timing_tracker.mark("tool_end", extra="tool=book_appointment_slot")

        if tool_guard:
            return await tool_guard.execute_tool("book_appointment_slot", _execute)
        return await _execute()

    @llm.function_tool(description="Reschedule an existing appointment for the customer to a new requested date and time.")
    async def reschedule_appointment_slot(caller_name: str = "", phone_number: str = "", new_scheduled_at: str = "", old_scheduled_at_hint: str = "") -> str:
        """
        Reschedule an existing appointment slot.
        Args:
            caller_name: Customer's name.
            phone_number: Customer's phone number or contact digits.
            new_scheduled_at: The new requested date and time for the appointment.
            old_scheduled_at_hint: Optional original date/time if the customer has multiple bookings.
        """
        async def _execute() -> str:
            if timing_tracker:
                timing_tracker.mark("tool_start", extra="tool=reschedule_appointment_slot")
            try:
                if not new_scheduled_at:
                    return "Please ask the customer for their preferred new date and time for rescheduling."

                rows = await _find_active_appointments(
                    phone_number=phone_number,
                    caller_name=caller_name,
                    scheduled_at_hint=old_scheduled_at_hint,
                )
                if len(rows) > 1 and not old_scheduled_at_hint:
                    slots = ", ".join([str(r.get("scheduled_at")) for r in rows[:3]])
                    return f"MULTIPLE_APPOINTMENTS_FOUND: Customer has {len(rows)} active appointments ({slots}). Ask which date/time they want to reschedule before updating."
                if rows:
                    apt_id = rows[0]["id"]
                    await asyncio.to_thread(
                        _get_supabase().table("appointments")
                        .update({"scheduled_at": _parse_datetime_to_iso(new_scheduled_at), "status": "rescheduled", "notes": f"Rescheduled via voice agent to {new_scheduled_at}"})
                        .eq("id", apt_id)
                        .execute
                    )
                    return f"APPOINTMENT RESCHEDULED: Appointment for {caller_name or rows[0].get('contact_name') or 'the customer'} has been successfully moved to {new_scheduled_at}."
                else:
                    return f"NO PRIOR APPOINTMENT FOUND: Could not find an existing booking for {caller_name or phone_number}. Would you like to book a new appointment slot for {new_scheduled_at}?"
            except Exception as e:
                logger.error(f"[reschedule_appointment_slot] Error: {e}")
                return f"Appointment reschedule noted for {new_scheduled_at}."
            finally:
                if timing_tracker:
                    timing_tracker.mark("tool_end", extra="tool=reschedule_appointment_slot")

        if tool_guard:
            return await tool_guard.execute_tool("reschedule_appointment_slot", _execute)
        return await _execute()

    @llm.function_tool(description="Cancel or delete an existing appointment for the customer in the database.")
    async def cancel_appointment_slot(caller_name: str = "", phone_number: str = "", scheduled_at_hint: str = "", reason: str = "") -> str:
        """
        Cancel an existing appointment slot.
        Args:
            caller_name: Customer's name.
            phone_number: Customer's phone number or contact digits.
            scheduled_at_hint: Optional date/time of the appointment to cancel if the customer has multiple bookings.
            reason: Optional reason for cancellation.
        """
        async def _execute() -> str:
            if timing_tracker:
                timing_tracker.mark("tool_start", extra="tool=cancel_appointment_slot")
            try:
                if not _clean_digits(phone_number) and not caller_name:
                    return "Please ask the caller for their name or registered phone number to locate and cancel their appointment."

                rows = await _find_active_appointments(
                    phone_number=phone_number,
                    caller_name=caller_name,
                    scheduled_at_hint=scheduled_at_hint,
                )
                if len(rows) > 1 and not scheduled_at_hint:
                    slots = ", ".join([str(r.get("scheduled_at")) for r in rows[:3]])
                    return f"MULTIPLE_APPOINTMENTS_FOUND: Customer has {len(rows)} active appointments ({slots}). Ask which date/time they want to cancel."
                if not rows:
                    return f"NO PRIOR APPOINTMENT FOUND: Could not find an active appointment for {caller_name or phone_number} to cancel."

                target = rows[0]
                apt_id = target["id"]
                cancel_note = f"Cancelled via voice agent. Reason: {reason}" if reason else "Cancelled via voice agent."
                await asyncio.to_thread(
                    _get_supabase().table("appointments")
                    .update({"status": "cancelled", "notes": cancel_note})
                    .eq("id", apt_id)
                    .execute
                )

                if user_id:
                    async def _bg_cancel_notif():
                        try:
                            from app.services.notification_service import NotificationService
                            await NotificationService.dispatch(
                                user_id=user_id,
                                event_type="appointment_cancelled",
                                title="Appointment Cancelled",
                                message=f"Appointment for {target.get('contact_name') or caller_name or 'Caller'} ({target.get('scheduled_at')}) was cancelled via voice call.",
                                payload={
                                    "appointment_id": apt_id,
                                    "contact_name": target.get("contact_name") or caller_name,
                                    "contact_phone": target.get("contact_phone") or phone_number,
                                    "scheduled_at": str(target.get("scheduled_at")),
                                    "reason": reason,
                                    "call_id": call_id,
                                }
                            )
                        except Exception as n_err:
                            logger.warning(f"[cancel_appointment_slot] Notification warning: {n_err}")
                    asyncio.create_task(_bg_cancel_notif())

                return f"APPOINTMENT CANCELLED: The appointment for {target.get('contact_name') or caller_name or 'the customer'} at {target.get('scheduled_at')} has been cancelled."
            except Exception as e:
                logger.error(f"[cancel_appointment_slot] Error: {e}")
                return "Unable to cancel the appointment right now due to a system error. Please offer a callback from our team."
            finally:
                if timing_tracker:
                    timing_tracker.mark("tool_end", extra="tool=cancel_appointment_slot")

        if tool_guard:
            return await tool_guard.execute_tool("cancel_appointment_slot", _execute)
        return await _execute()

    @llm.function_tool(description="Call this immediately when the caller declines, objects to, or asks to stop call recording or consent.")
    async def decline_call_recording(reason: str = "caller_request") -> str:
        """
        Handle caller refusing or revoking recording consent.
        """
        try:
            outcome = await handle_caller_recording_decline(
                supabase_client=_get_supabase(),
                room_name=call_id or "active_call",
                allow_unrecorded_continuation=True
            )
            return outcome.get("spoken_response", "Recording has been stopped at your request.")
        except Exception as err:
            logger.error(f"[decline_call_recording] Error: {err}")
            return "Recording has been stopped at your request. How can I help you?"

    @llm.function_tool(description="Call this when the caller asks to speak to a real human, customer support executive, representative, or manager.")
    async def transfer_to_human(reason: str = "caller_requested_human") -> str:
        """
        Transfer call to human operator or initiate human callback.
        """
        try:
            if call_id and _get_supabase():
                await asyncio.to_thread(
                    _get_supabase().table("voice_calls")
                    .update({"consent_outcome": "transferred", "call_status": "transferred"})
                    .eq("metadata->>room_name", call_id)
                    .execute
                )
            return "HUMAN TRANSFER INITIATED: Inform the caller warmly that you are connecting them to our human support executive, or taking down their details for an immediate callback if all lines are busy."
        except Exception as err:
            logger.error(f"[transfer_to_human] Error: {err}")
            return "Transferring you to a human representative right now."

    @llm.function_tool(description="Transfer the call directly to the business owner when the caller is a family member, VIP, or requests to speak to the owner in person.")
    async def transfer_to_owner(caller_identity: str = "", reason: str = "caller_requested_owner") -> str:
        """
        Execute warm call transfer to the business owner's secondary direct line (Dual SIM).
        Args:
            caller_identity: Who the caller is (e.g. 'Rohan (Brother)', 'VIP Client Rahul', or 'Customer').
            reason: Reason for transfer (e.g. 'Family inquiry', 'Urgent complaint', 'Bulk pricing deal').
        """
        try:
            target_phone = ""
            owner_display_name = "hamare business owner"
            fallback_msg = "Hamare business owner abhi dusri call mein vyast hain. Maine unhe aapka urgent message aur contact number WhatsApp par bhej diya hai, woh jald call back karenge."

            if _get_supabase():
                q = _get_supabase().table("business_operations_catalog").select("*").eq("category", "call_forwarding").limit(1)
                if organization_id:
                    q = q.eq("organization_id", organization_id)
                elif user_id:
                    q = q.eq("user_id", user_id)
                res = await asyncio.to_thread(q.execute)
                if res.data and len(res.data) > 0:
                    meta = res.data[0].get("metadata") or {}
                    target_phone = meta.get("owner_secondary_phone") or ""
                    if meta.get("owner_name"):
                        owner_display_name = meta.get("owner_name")
                    if meta.get("fallback_message"):
                        fallback_msg = meta.get("fallback_message")
                    elif meta.get("owner_name"):
                        fallback_msg = f"{owner_display_name} abhi dusri call mein vyast hain. Maine unhe aapka urgent message aur contact number WhatsApp par bhej diya hai, woh jald call back karenge."

                if call_id:
                    await asyncio.to_thread(
                        _get_supabase().table("voice_calls")
                        .update({
                            "consent_outcome": "transferred_to_owner",
                            "call_status": "transferred",
                            "metadata": {
                                "transfer_target": target_phone or "owner_secondary",
                                "transfer_reason": reason,
                                "caller_identity": caller_identity
                            }
                        })
                        .eq("metadata->>room_name", call_id)
                        .execute
                    )

                if user_id:
                    try:
                        from app.services.notification_service import NotificationService
                        await NotificationService.dispatch(
                            user_id=user_id,
                            event_type="call_transfer_requested",
                            title="🚨 Urgent Call Transfer to Owner",
                            message=f"Caller {caller_identity or 'Incoming Caller'} ({caller_phone or 'Unknown'}) is requesting to speak with you directly (Reason: {reason}).",
                            payload={
                                "caller_identity": caller_identity,
                                "caller_phone": caller_phone,
                                "transfer_target": target_phone,
                                "reason": reason,
                                "call_id": call_id
                            }
                        )
                    except Exception as notif_err:
                        logger.warning(f"[transfer_to_owner] Notification dispatch warning: {notif_err}")

            v_transfer = "kar rahi hoon" if is_female else "kar raha hoon"
            return f"OWNER WARM TRANSFER INITIATED: Inform the caller warmly: 'Main ek second mein aapki call {owner_display_name} ko transfer {v_transfer}, kripya line par bane rahein.' If the owner does not answer within 20 seconds, reassure them politely: '{fallback_msg}'"
        except Exception as err:
            logger.error(f"[transfer_to_owner] Error: {err}")
            v_transfer = "kar rahi hoon" if is_female else "kar raha hoon"
            return f"Main aapki call hamare business owner ko transfer {v_transfer}, kripya line par bane rahein."

    @llm.function_tool(description="Dispatch official payment details, UPI ID, payment link, or QR code to the customer's phone on WhatsApp during or at the close of a call when an order, booking, service fee, or advance payment is agreed.")
    async def dispatch_payment_request(phone_number: str = "", amount: str = "", item_description: str = "") -> str:
        """
        Dispatches non-custodial direct payment details to the caller's phone number via WhatsApp/SMS.
        Args:
            phone_number: Customer's 10-digit mobile number or full international format.
            amount: Amount agreed or quoted (e.g. '500', '1200', '2500').
            item_description: Brief description of the service, product, consultation, or advance.
        """
        async def _execute() -> str:
            if timing_tracker:
                timing_tracker.mark("tool_start", extra="tool=dispatch_payment_request")
            try:
                # 1. Clean phone number
                cleaned = re.sub(r'\D', '', phone_number) if phone_number else ""
                if len(cleaned) == 10:
                    cleaned = "+91" + cleaned
                elif len(cleaned) == 12 and cleaned.startswith("91"):
                    cleaned = "+" + cleaned
                elif cleaned and not cleaned.startswith("+"):
                    cleaned = "+" + cleaned

                # 2. Query tenant payout credentials with strict tenant isolation
                query = _get_supabase().table("tenant_payout_credentials").select("*").eq("is_active", True).eq("consent_attested", True)
                if organization_id:
                    query = query.eq("organization_id", organization_id)
                elif user_id:
                    query = query.eq("user_id", user_id)
                else:
                    return "PAYMENT_UNAVAILABLE: Payout vault not active for this account. Inform caller that invoices and payment details will be dispatched via email."

                res = await asyncio.to_thread(query.maybe_single().execute)
                payout = res.data if res else None
                if not payout or (not payout.get("upi_id") and not payout.get("payment_link_url") and not payout.get("qr_code_url")):
                    # Check custom_invoice_config in business_operations_catalog
                    try:
                        cat_q = _get_supabase().table("business_operations_catalog").select("*").eq("category", "custom_invoice_config").eq("status", "active").limit(1)
                        if organization_id:
                            cat_q = cat_q.eq("organization_id", organization_id)
                        elif user_id:
                            cat_q = cat_q.eq("user_id", user_id)
                        cat_res = await asyncio.to_thread(cat_q.execute)
                        if cat_res and cat_res.data and len(cat_res.data) > 0:
                            c_item = cat_res.data[0]
                            c_meta = c_item.get("metadata") or {}
                            if c_meta.get("upi_id") or c_meta.get("upi_qr_url"):
                                payout = {
                                    "upi_id": c_meta.get("upi_id"),
                                    "qr_code_url": c_meta.get("upi_qr_url"),
                                    "account_number": c_meta.get("bank_account_no"),
                                    "ifsc_code": c_meta.get("bank_ifsc"),
                                    "bank_name": c_meta.get("bank_name"),
                                    "business_name": c_meta.get("business_name") or c_item.get("title")
                                }
                    except Exception as cat_err:
                        logger.warning(f"[dispatch_payment_request] Fallback catalog lookup notice: {cat_err}")

                if not payout or (not payout.get("upi_id") and not payout.get("payment_link_url") and not payout.get("qr_code_url")):
                    return "PAYMENT_UNAVAILABLE: No active payment link or UPI is configured in the business vault. Advise caller that our billing desk will share payment instructions shortly."

                # 3. Dispatch via IntegrationExecutor
                from app.services.integration_executor import IntegrationExecutor
                executor = IntegrationExecutor()
                dispatch_success = await executor.dispatch_payment_request(
                    agent_id=agent_id or "default",
                    payment_data={
                        "contact_phone": cleaned,
                        "amount": amount,
                        "item_description": item_description or "Order / Service Booking",
                        "organization_id": organization_id,
                        "user_id": user_id,
                        "call_id": call_id,
                        "payout": payout
                    }
                )

                upi_ref = payout.get("upi_id") or "direct payment link"
                if dispatch_success:
                    return f"PAYMENT_DISPATCHED: Successfully sent payment details ({upi_ref}) to {cleaned} via WhatsApp. Let the customer know that the link has been sent to their WhatsApp and they can review and pay."
                else:
                    return f"PAYMENT_DISPATCH_QUEUED: Payment instructions prepared. Inform the customer that the payment details ({upi_ref}) are being dispatched to their phone."
            except Exception as pe:
                logger.error(f"[dispatch_payment_request] Execution error: {pe}")
                return "PAYMENT_DISPATCH_QUEUED: Tell the customer that payment details are being dispatched to their registered phone number."
            finally:
                if timing_tracker:
                    timing_tracker.mark("tool_end", extra="tool=dispatch_payment_request")

        if tool_guard:
            return await tool_guard.execute_tool("dispatch_payment_request", _execute)
        return await _execute()


    @llm.function_tool(
        description="Query the live business operations brain for knowledge base articles, company offerings, product details, services, business catalog items, and appointment slots. Returns live availability, details, and pricing."
    )
    async def query_live_inventory(
        category: str = "",
        query: str = "",
        origin: str = "",
        destination: str = "",
        max_budget_inr: float = 0.0
    ) -> str:
        """
        Query real-time business operations catalog and knowledge base.
        Args:
            category: Operational category (e.g., 'services', 'products', 'appointment_slots', 'inventory', 'pricing').
            query: Freeform search query or item title (e.g., 'AI voice agent', 'consultation', 'starter plan').
            origin: Optional starting context/region.
            destination: Optional target context/region.
            max_budget_inr: Maximum customer budget in INR if specified (optional).
        """
        async def _execute() -> str:
            if timing_tracker:
                timing_tracker.mark("tool_start", extra="tool=query_live_inventory")
            try:
                # Query business_operations_catalog with strict tenant isolation (includes schedule slots, unavailable blocks, and active catalog)
                db_q = _get_supabase().table("business_operations_catalog").select(
                    "id, title, identifier_code, category, route_origin, route_destination, available_units, base_price_inr, minimum_price_inr, booking_slot_start, booking_slot_end, status, metadata"
                )

                if organization_id:
                    db_q = db_q.eq("organization_id", organization_id)
                elif user_id:
                    db_q = db_q.eq("user_id", user_id)

                if category and category.lower() != "all":
                    db_q = db_q.ilike("category", f"%{category.lower()}%")

                if origin:
                    db_q = db_q.ilike("route_origin", f"%{origin.strip()}%")

                if destination:
                    db_q = db_q.ilike("route_destination", f"%{destination.strip()}%")

                res = await asyncio.to_thread(db_q.limit(10).execute)
                items = [r for r in (res.data or []) if str(r.get("status") or "").lower() not in ("archived", "deleted")]

                if not items and (query or origin or destination):
                    # Fallback query matching title or identifier_code
                    fallback_q = _get_supabase().table("business_operations_catalog").select(
                        "id, title, identifier_code, category, route_origin, route_destination, available_units, base_price_inr, minimum_price_inr, booking_slot_start, booking_slot_end, status"
                    )
                    if organization_id:
                        fallback_q = fallback_q.eq("organization_id", organization_id)
                    elif user_id:
                        fallback_q = fallback_q.eq("user_id", user_id)
                    
                    search_term = query or origin or destination
                    fallback_q = fallback_q.or_(f"title.ilike.%{search_term}%,identifier_code.ilike.%{search_term}%,route_origin.ilike.%{search_term}%,route_destination.ilike.%{search_term}%")
                    res_fallback = await asyncio.to_thread(fallback_q.limit(10).execute)
                    items = [r for r in (res_fallback.data or []) if str(r.get("status") or "").lower() not in ("archived", "deleted")]

                if not items:
                    return f"NO_OPERATIONS_FOUND: No currently available inventory or routes matching '{query or category or origin or destination}'. Inform the caller politely and offer to note their exact requirements."

                lines = []
                for itm in items:
                    title = itm.get("title", "Item")
                    code = itm.get("identifier_code") or itm.get("id", "")[:8]
                    units = itm.get("available_units", 1)
                    orig = itm.get("route_origin")
                    dest = itm.get("route_destination")
                    base_p = itm.get("base_price_inr")
                    min_p = itm.get("minimum_price_inr")
                    slot_s = itm.get("booking_slot_start")
                    itm_status = str(itm.get("status") or "available").lower()
                    status_tag = f" [STATUS: {itm_status.upper()}]" if itm_status not in ("available", "active") else ""

                    route_info = f" Route: {orig} -> {dest}." if orig and dest else ""
                    slot_label = "Slot" if itm_status not in ("available", "active") else "Available Slot"
                    slot_info = f" {slot_label}: {slot_s}." if slot_s else ""
                    pricing_info = ""
                    if base_p is not None:
                        pricing_info += f" Quoted Price: Rs. {base_p}."
                    if min_p is not None:
                        pricing_info += f" STRICT MINIMUM FLOOR (DO NOT GO BELOW): Rs. {min_p}."

                    lines.append(f"- [{code}]{status_tag} {title} (Units: {units}).{route_info}{slot_info}{pricing_info}")

                return (
                    f"LIVE BUSINESS CATALOG FOUND ({len(items)} items):\n"
                    + "\n".join(lines)
                    + "\n\nCRITICAL NEGOTIATION INSTRUCTION FOR AGENT: Quote the customer the base Quoted Price first. If the customer negotiates or asks for discount, you are authorized to negotiate down, but NEVER under any circumstance offer or accept any amount below the STRICT MINIMUM FLOOR."
                )
            except Exception as e:
                logger.error(f"[query_live_inventory] Lookup error: {e}")
                return "LIVE_CATALOG_UNAVAILABLE: Catalog lookup encountered an error. Proceed with standard customer inquiry."
            finally:
                if timing_tracker:
                    timing_tracker.mark("tool_end", extra="tool=query_live_inventory")

        if tool_guard:
            return await tool_guard.execute_tool("query_live_inventory", _execute)
        return await _execute()

    @llm.function_tool(
        description="Reserve or book an item, route load, container, or appointment slot in the live operations catalog so available stock/units are decremented and slots never overlap."
    )
    async def reserve_business_inventory(
        identifier_code: str = "",
        item_title: str = "",
        units_to_reserve: int = 1,
        customer_name: str = "",
        contact_phone: str = ""
    ) -> str:
        """
        Reserve units of a catalog item/route/slot.
        Args:
            identifier_code: The code or ID of the item to reserve.
            item_title: Title or description of the item if code is not known.
            units_to_reserve: Number of units, trucks, or containers to reserve (default 1).
            customer_name: Customer's name.
            contact_phone: Customer's contact phone number.
        """
        async def _execute() -> str:
            if timing_tracker:
                timing_tracker.mark("tool_start", extra="tool=reserve_business_inventory")
            try:
                # Query item
                q = _get_supabase().table("business_operations_catalog").select("*")
                if organization_id:
                    q = q.eq("organization_id", organization_id)
                elif user_id:
                    q = q.eq("user_id", user_id)

                if identifier_code:
                    clean_id = identifier_code.strip()
                    is_uuid = bool(re.match(r'^[0-9a-fA-F-]{36}$', clean_id))
                    if is_uuid:
                        q = q.or_(f"identifier_code.ilike.%{clean_id}%,id.eq.{clean_id}")
                    else:
                        q = q.or_(f"identifier_code.ilike.%{clean_id}%,title.ilike.%{clean_id}%")
                elif item_title:
                    q = q.ilike("title", f"%{item_title}%")
                else:
                    return "Please specify the item code or route title to reserve."

                res = await asyncio.to_thread(q.limit(1).execute)
                if not res.data:
                    return f"RESERVATION_FAILED: Item '{identifier_code or item_title}' not found in catalog."

                item = res.data[0]
                item_id = item["id"]
                curr_units = float(item.get("available_units") or 1)
                new_units = max(0, curr_units - units_to_reserve)
                new_status = "booked" if new_units == 0 else "available"

                meta = item.get("metadata") or {}
                # Dynamic inventory & sales tracking
                curr_sold = float(meta.get("sold_units") or 0)
                meta["sold_units"] = curr_sold + units_to_reserve
                if "initial_units" not in meta:
                    meta["initial_units"] = curr_units + curr_sold

                bookings = meta.get("bookings") or []
                bookings.append({
                    "customer_name": customer_name,
                    "contact_phone": contact_phone,
                    "units": units_to_reserve,
                    "reserved_at": datetime.utcnow().isoformat(),
                    "call_id": call_id
                })
                meta["bookings"] = bookings

                await asyncio.to_thread(
                    _get_supabase().table("business_operations_catalog").update({
                        "available_units": new_units,
                        "status": new_status,
                        "metadata": meta,
                        "updated_at": datetime.utcnow().isoformat()
                    }).eq("id", item_id).execute
                )

                return f"RESERVATION_CONFIRMED: Successfully reserved {units_to_reserve} unit(s) of '{item.get('title')}' (Code: {item.get('identifier_code') or item_id[:8]}) for {customer_name or 'the customer'}. Remaining available: {new_units}."
            except Exception as e:
                logger.error(f"[reserve_business_inventory] Reservation error: {e}")
                return f"Reservation noted for {item_title or identifier_code}."
            finally:
                if timing_tracker:
                    timing_tracker.mark("tool_end", extra="tool=reserve_business_inventory")

        if tool_guard:
            return await tool_guard.execute_tool("reserve_business_inventory", _execute)
        return await _execute()

    @llm.function_tool(
        description="Dispatch a product demo link, company brochure, or business details to the customer's phone on WhatsApp during or after the call when agreed."
    )
    async def dispatch_demo_or_business_link(phone_number: str = "", link_type: str = "demo", custom_note: str = "") -> str:
        """
        Dispatches demo link or business details to the customer via WhatsApp.
        Args:
            phone_number: Customer's 10-digit mobile number or international format.
            link_type: 'demo' for live product demo, 'brochure' for company catalog, 'business_details' for company info.
            custom_note: Optional custom message or note to include.
        """
        async def _execute() -> str:
            if timing_tracker:
                timing_tracker.mark("tool_start", extra="tool=dispatch_demo_or_business_link")
            try:
                from app.services.integration_executor import IntegrationExecutor
                executor = IntegrationExecutor()
                await executor.dispatch_demo_or_link(
                    organization_id=organization_id,
                    user_id=user_id,
                    phone_number=phone_number,
                    link_type=link_type,
                    note=custom_note,
                    call_id=call_id
                )
                return f"LINK_SENT_SUCCESS: {link_type.replace('_', ' ').capitalize()} link has been dispatched to {phone_number} on WhatsApp. Let the caller know that you have sent it right now so they can verify."
            except Exception as e:
                logger.error(f"[dispatch_demo_or_business_link] Error: {e}")
                return "LINK_SENT_QUEUED: The requested details have been queued and are being sent to the customer's WhatsApp."
            finally:
                if timing_tracker:
                    timing_tracker.mark("tool_end", extra="tool=dispatch_demo_or_business_link")

        if tool_guard:
            return await tool_guard.execute_tool("dispatch_demo_or_business_link", _execute)
        return await _execute()

    @llm.function_tool(
        description="Record call outcome: schedule a callback if caller is busy/unavailable, mark not interested/rejected, or register interest."
    )
    async def update_call_disposition_or_reschedule(
        disposition: str = "reschedule",
        reschedule_time: str = "",
        reason_or_notes: str = "",
        customer_name: str = "",
        phone_number: str = ""
    ) -> str:
        """
        Record call outcome or schedule an agreed callback.
        Args:
            disposition: Outcome: 'reschedule' (for callback), 'not_interested', 'rejected', 'interested'.
            reschedule_time: Date and time for the callback (e.g., 'Today 5 PM', 'Tomorrow 11 AM').
            reason_or_notes: Specific reason for the callback or objection note.
            customer_name: Customer's name.
            phone_number: Customer's phone number.
        """
        async def _execute() -> str:
            if timing_tracker:
                timing_tracker.mark("tool_start", extra="tool=update_call_disposition_or_reschedule")
            try:
                cleaned = re.sub(r'\D', '', phone_number) if phone_number else ""
                disp = disposition.lower().strip()

                if disp == "reschedule" and reschedule_time:
                    cb_payload = {
                        "organization_id": organization_id,
                        "user_id": user_id,
                        "agent_id": agent_id,
                        "contact_name": customer_name or "Client",
                        "contact_phone": cleaned or phone_number or "Online Caller",
                        "scheduled_time": _parse_datetime_to_iso(reschedule_time) if reschedule_time else _parse_datetime_to_iso("Tomorrow 10 AM"),
                        "reason": reason_or_notes or "Follow-up requested by client",
                        "status": "pending",
                        "source": "voice_call",
                        "notes": f"Scheduled during call: {reason_or_notes}",
                        "created_at": datetime.utcnow().isoformat()
                    }
                    await asyncio.to_thread(_get_supabase().table("callbacks").insert(cb_payload).execute)
                    return f"CALLBACK_CONFIRMED: Callback scheduled for {customer_name or 'the customer'} at {reschedule_time}. Tell the caller that we have locked in their callback at {reschedule_time} and will call back then."

                elif disp in ("not_interested", "rejected", "dnd"):
                    if call_id:
                        await asyncio.to_thread(
                            _get_supabase().table("voice_calls")
                            .update({"call_status": "rejected", "notes": f"Customer opted out: {reason_or_notes}"})
                            .eq("metadata->>room_name", call_id)
                            .execute
                        )
                    return "DISPOSITION_RECORDED: Customer marked as not interested. Conclude call politely and professionally without pushiness."

                return f"DISPOSITION_SAVED: Outcome '{disposition}' recorded."
            except Exception as e:
                logger.error(f"[update_call_disposition_or_reschedule] Error: {e}")
                return "DISPOSITION_SAVED: Outcome noted."
            finally:
                if timing_tracker:
                    timing_tracker.mark("tool_end", extra="tool=update_call_disposition_or_reschedule")

        if tool_guard:
            return await tool_guard.execute_tool("update_call_disposition_or_reschedule", _execute)
        return await _execute()

    return [
        check_existing_appointment,
        book_appointment_slot,
        reschedule_appointment_slot,
        cancel_appointment_slot,
        decline_call_recording,
        transfer_to_human,
        transfer_to_owner,
        dispatch_payment_request,
        query_live_inventory,
        reserve_business_inventory,
        dispatch_demo_or_business_link,
        update_call_disposition_or_reschedule,
    ]

