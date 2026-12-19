"""
LiveKit Voice Worker Entrypoint, In-Process Runner, and Usage Tracking
(Extracted from backend/agent.py).
"""
import os
import re
import sys
import jwt
import time
import httpx
import asyncio
import logging
from datetime import datetime, timedelta
from livekit.agents import AutoSubscribe, JobContext, WorkerOptions, JobExecutorType, cli
from livekit.agents.voice import AgentSession
from livekit.agents.voice.room_io import RoomInputOptions
from database import supabase_admin as _default_supabase_admin
from app.services.ai.prompt_guard import enforce_prompt_ai_guard
from app.services.disclosure_service import (
    compose_single_opening_greeting,
    build_compliant_greeting,
    lookup_caller_name_fast,
    render_cached_opening_greeting,
    persist_call_disclosure,
    select_disclosure_variant,
    normalize_language_code,
    resolve_jurisdiction_consent_mode,
    resolve_gendered_phrases,
    calculate_opening_watchdog_timeout,
)
from app.services.voice_reliability_service import (
    VoiceTimingTracker,
    ToolExecutionGuard,
    InCallNoAudioWatchdog,
)
from agent_tools import create_appointment_tools
from post_call_processor import extract_and_save_lead
from agent import (
    VikramAgent,
    get_vad_model,
    fetch_agent_config_cached,
    load_system_prompt,
    build_agent_expressive_rules,
    verbalize_digits,
    normalize_user_transcript,
    clean_ssml,
    sanitize_sarvam_speaker,
    fetch_knowledge_base,
    _get_transcript_messages,
    _start_health_server,
)

logger = logging.getLogger("voice-agent")


def _get_supabase():
    agent_mod = sys.modules.get("agent")
    if agent_mod is not None and hasattr(agent_mod, "supabase_admin"):
        return agent_mod.supabase_admin
    return _default_supabase_admin


_active_livekit_rooms = set()

def _cleanup_livekit_rooms():
    logger.info("[PROCESS SHUTDOWN] Disconnecting active LiveKit agent rooms...")
    for r in list(_active_livekit_rooms):
        try:
            if hasattr(r, 'disconnect'):
                asyncio.run(r.disconnect())
        except Exception:
            pass

import atexit
import signal
atexit.register(_cleanup_livekit_rooms)
try:
    signal.signal(signal.SIGTERM, lambda s, f: (_cleanup_livekit_rooms(), os._exit(0)))
except Exception:
    pass

_running_agent_rooms: set[str] = set()

async def entrypoint(ctx: JobContext):
    r_name = ctx.room.name if (ctx.room and hasattr(ctx.room, 'name')) else ""
    if r_name and "sandbox" in r_name and os.getenv("IS_CLOUD_WORKER") == "true":
        # Local browser sandbox test: Defer exclusively to the local in-process agent on cloud worker.
        logger.info(f"[Entrypoint] Room '{r_name}' is a local sandbox test. Cloud worker deferring to local in-process agent.")
        try:
            await ctx.shutdown()
        except Exception:
            pass
        return
    if r_name and (r_name in _running_agent_rooms or not __import__("app.services.redis_state", fromlist=["acquire_room_lock"]).acquire_room_lock(r_name)):
        logger.warning(f"[Entrypoint] Room '{r_name}' is already being handled by a worker process. Skipping duplicate dispatch.")
        # Must call ctx.shutdown() to properly complete the job without connecting
        try:
            await ctx.shutdown()
        except Exception:
            pass
        return
    if r_name:
        _running_agent_rooms.add(r_name)

    timing_tracker = VoiceTimingTracker(room_id=r_name or "unknown")
    timing_tracker.mark("answer")
    logger.info(f"Connecting to room: {r_name}")
    try:
        await ctx.connect(auto_subscribe=AutoSubscribe.AUDIO_ONLY)
    except Exception as c_err:
        if r_name:
            _running_agent_rooms.discard(r_name)
            try:
                from app.services import redis_state
                redis_state.release_room_lock(r_name)
            except Exception:
                pass
        raise c_err
    timing_tracker.mark("session_start")
    logger.info(f"Connected to room: {ctx.room.name}")
    
    # Guard: Check if an agent participant is already connected to this room
    local_id = getattr(ctx.room.local_participant, 'identity', '') or ''
    if ctx.room and hasattr(ctx.room, 'remote_participants'):
        from livekit import rtc
        for p in ctx.room.remote_participants.values():
            p_identity = (getattr(p, 'identity', '') or '').lower()
            p_name = (getattr(p, 'name', '') or '').lower()
            p_kind = getattr(p, 'kind', None)
            is_agent = (
                p_kind == getattr(rtc.ParticipantKind, 'PARTICIPANT_KIND_AGENT', 1) or
                p_identity.startswith("agent") or
                "agent" in p_identity or
                "vikram" in p_identity or
                "agent" in p_name
            )
            if (getattr(p, 'identity', '') or '') != local_id and is_agent:
                logger.warning(f"[DUPLICATE WORKER GUARD] Room '{ctx.room.name}' already has connected agent participant '{getattr(p, 'identity', '')}'. Disconnecting duplicate worker join.")
                if r_name:
                    _running_agent_rooms.discard(r_name)
                    try:
                        from app.services import redis_state
                        redis_state.release_room_lock(r_name)
                    except Exception:
                        pass
                try:
                    await ctx.room.disconnect()
                except Exception:
                    pass
                return

    if ctx.room:
        _active_livekit_rooms.add(ctx.room)
    
    # Default fallback settings
    provider = 'sarvam'
    voice_id = 'shubh'
    language = 'hinglish'
    speed = 1.0
    pitch = 1.0
    system_prompt = load_system_prompt()
    greeting_message = None
    bot_name = "Shubh"
    gender_tag = "male"
    is_female = False
    business_name_val = "Vaakriti"
    db_caller_name = ""

    agent_id = ctx.job.metadata if ctx.job else None
    contact_id = None
    call_sid = None
    caller_number = "Unknown"

    if ctx.room and "--" in ctx.room.name:
        # Structured room name format: twilio--{agent_id}--{contact_id}--{nonce_or_sid}
        # Or exotel--{agent_id}--{caller_or_contact}--{call_sid}
        parts = ctx.room.name.split("--")
        if len(parts) == 3:
            if parts[1] not in ("noagent", "None", "", "unknown", "call"):
                agent_id = parts[1]
            call_sid = parts[2]
            logger.info(f"[Telephony Entrypoint] Parsed agent_id='{agent_id}', call_sid='{call_sid}' from room '{ctx.room.name}'")
        elif len(parts) >= 4:
            if parts[1] not in ("noagent", "None", "", "unknown", "call"):
                agent_id = parts[1]
            if parts[2] not in ("nocontact", "None", "", "unknown"):
                is_uuid = False
                try:
                    import uuid as _uuid
                    _uuid.UUID(str(parts[2]))
                    is_uuid = True
                except Exception:
                    is_uuid = False

                if is_uuid:
                    contact_id = parts[2]
                else:
                    cleaned_digits = re.sub(r'[^\d+]', '', parts[2])
                    if len(cleaned_digits) >= 10:
                        if len(cleaned_digits) == 11 and cleaned_digits.startswith('0'):
                            cleaned_digits = cleaned_digits[1:]
                        elif len(cleaned_digits) == 12 and cleaned_digits.startswith('91'):
                            cleaned_digits = cleaned_digits[2:]
                        caller_number = cleaned_digits
                    else:
                        contact_id = parts[2]
            call_sid = parts[3]
            logger.info(f"[Telephony Entrypoint] Parsed agent_id='{agent_id}', caller_number='{caller_number}', contact_id='{contact_id}', call_sid='{call_sid}' from room '{ctx.room.name}'")
    elif not agent_id and ctx.room and (ctx.room.name.startswith("room-") or ctx.room.name.startswith("sandbox-")):
        parts = ctx.room.name.split("-")
        if len(parts) >= 7:
            agent_id = "-".join(parts[1:6])
        elif len(parts) >= 6:
            agent_id = "-".join(parts[1:-1])
        elif len(parts) >= 3:
            agent_id = parts[1]
        logger.info(f"Parsed agent_id from room name '{ctx.room.name}': {agent_id}")
    elif not agent_id and ctx.room and ctx.room.name.startswith("twilio-"):
        parts = ctx.room.name.split("-")
        if len(parts) >= 7:  # twilio-<5-part-UUID>-<call_sid>
            agent_id = "-".join(parts[1:-1])
            call_sid = parts[-1]
            logger.info(f"[Twilio Entrypoint] Parsed agent_id '{agent_id}' directly from room name '{ctx.room.name}'")
        elif len(parts) >= 3:
            agent_id = parts[1]
            call_sid = parts[-1]
            logger.info(f"[Twilio Entrypoint] Parsed agent_id '{agent_id}' directly from room name '{ctx.room.name}'")
        else:
            call_sid = ctx.room.name.replace("twilio-", "")

    if ctx.room and "exotel" in ctx.room.name and (not agent_id or agent_id in ("call", "noagent", "None", "unknown")):
        env_default_agent = os.getenv("DEFAULT_PLATFORM_AGENT_ID", "").strip()
        if env_default_agent:
            agent_id = env_default_agent
            logger.info(f"[Exotel Entrypoint] Used configured DEFAULT_PLATFORM_AGENT_ID: {agent_id}")
        else:
            agent_id = None
            logger.warning(f"[Exotel Entrypoint] Unmapped Exotel room '{ctx.room.name}'; deferring to DB lookup by room/call_sid.")

    # Fallback to database lookup if agent_id is missing, or for telephony rooms requiring caller metadata
    is_telephony_room_ep = bool(ctx.room and any(p in ctx.room.name.lower() for p in ["exotel", "twilio", "call", "pstn"]))
    needs_db_lookup = (not agent_id) or (is_telephony_room_ep and (not contact_id or not call_sid or caller_number == "Unknown"))
    if ctx.room and needs_db_lookup:
        try:
            call_res = await asyncio.to_thread(
                _get_supabase().table("voice_calls")
                .select("agent_id, metadata, caller_phone, caller_name")
                .or_(f"metadata->>room_name.eq.{ctx.room.name},metadata->>provider_call_id.eq.{ctx.room.name}")
                .order("created_at", desc=True)
                .limit(1)
                .execute
            )
            if call_res and call_res.data and len(call_res.data) > 0:
                row = call_res.data[0]
                if not agent_id:
                    agent_id = row.get("agent_id")
                meta = row.get("metadata") or {}
                if not contact_id:
                    contact_id = meta.get("contact_id")
                if not call_sid:
                    call_sid = meta.get("provider_call_id") or meta.get("session_id")
                if row.get("caller_phone") and caller_number == "Unknown":
                    raw_p = row.get("caller_phone")
                    cleaned_p = re.sub(r'[^\d+]', '', raw_p)
                    if len(cleaned_p) == 11 and cleaned_p.startswith('0'):
                        cleaned_p = cleaned_p[1:]
                    elif len(cleaned_p) == 12 and cleaned_p.startswith('91'):
                        cleaned_p = cleaned_p[2:]
                    caller_number = cleaned_p if len(cleaned_p) >= 10 else raw_p
                if row.get("caller_name"):
                    db_caller_name = row.get("caller_name")
                logger.info(f"[Telephony Entrypoint] Resolved from voice_calls DB: agent_id={agent_id}, contact_id={contact_id}, call_sid={call_sid}, caller_number={caller_number}")
        except Exception as e:
            logger.error(f"Failed to resolve call metadata from voice_calls for {ctx.room.name}: {e}")

    user_id = None
    organization_id = None
    agent_data = None
    
    # 1. Fetch Agent settings from Supabase synchronously/concurrently before instantiation
    kb_task = None
    if agent_id:
        kb_task = asyncio.create_task(fetch_knowledge_base(agent_id))
        try:
            agent_data = await fetch_agent_config_cached(agent_id, timeout_sec=1.5)
            if agent_data:
                user_id = agent_data.get("user_id")
                organization_id = agent_data.get("organization_id")
                
                if agent_data.get("voice_provider"): provider = agent_data["voice_provider"]
                if agent_data.get("voice_id"): voice_id = agent_data["voice_id"]
                
                # Sanitize voice provider and voice id for legacy/broken configurations
                fake_elevenlabs_ids = ['calm', 'energetic', 'warm', 'professional', 'anika-voice', 'nova-openai', 'shimmer-openai', 'echo-openai', 'onyx-openai', 'fable-openai']
                if provider == 'elevenlabs' and (voice_id in fake_elevenlabs_ids or '-' in voice_id):
                    provider = 'sarvam'
                    voice_id = 'priya'

                if agent_data.get("primary_language"): language = agent_data["primary_language"]
                if agent_data.get("voice_speed"): speed = agent_data["voice_speed"]
                if agent_data.get("voice_pitch"): pitch = agent_data["voice_pitch"]

                # 1. Resolve Gender and Clean Name
                raw_vid = str(voice_id).lower()
                is_explicit_male = (
                    any(m in raw_vid for m in ('shubh', 'aditya', 'rahul', 'rohan', 'amit', 'dev', 'ratan', 'varun', 'manan', 'sumit', 'kabir', 'aayan', 'ashutosh', 'advait', 'sales', 'male'))
                    or (raw_vid in SARVAM_MALE_VOICES)
                    or (agent_data and (agent_data.get("gender") == "male" or agent_data.get("voice_gender") == "male"))
                )
                is_explicit_female = (
                    any(f in raw_vid for f in ('aditi', 'ritu', 'priya', 'simran', 'arika', 'anika', 'female'))
                    or (raw_vid in SARVAM_FEMALE_VOICES)
                    or (agent_data and (agent_data.get("gender") == "female" or agent_data.get("voice_gender") == "female"))
                )
                is_female = is_explicit_female and not is_explicit_male
                gender_tag = 'female' if is_female else 'male'
                if provider == 'sarvam':
                    voice_id = sanitize_sarvam_speaker(voice_id, is_female=is_female)
                
                raw_name = agent_data.get('name', 'Agent') if agent_data else 'Agent'
                clean_name = re.sub(r'^\[[^\]]+\]\s*', '', raw_name)
                clean_name = re.sub(r'\s*-\s*(Demo|Trial)\s*$', '', clean_name, flags=re.IGNORECASE).strip()
                if clean_name.lower() in ('agent', 'ai assistant', ''):
                    clean_name = "Vikram" if gender_tag == 'male' else "Arika"
                bot_name = clean_name

                # 2. Fetch User Profile & Business Info
                profile_data = {}
                try:
                    prof_res = await asyncio.to_thread(
                        _get_supabase().table("profiles").select("company_name").eq("id", user_id).execute
                    )
                    if prof_res.data:
                        profile_data = prof_res.data[0]
                except Exception as e:
                    logger.error(f"Failed to fetch profile for business name in entrypoint: {e}")

                raw_system_prompt = agent_data.get("system_prompt") or ""
                business_info = extract_business_info(raw_system_prompt, agent_data, profile_data)
                business_name_val = business_info["business_name"]
                company_display = business_name_val or 'our company'

                # 3. Resolve Base Prompt (Multi-personality vs Single-personality vs Custom Prompt)
                personalities_raw = agent_data.get("personalities")
                enabled_count = _count_enabled_personalities(personalities_raw)
                base_prompt = ""
                if enabled_count == 1:
                    agent_data["_multi_personality_enabled"] = False
                    try:
                        p_dict = json.loads(personalities_raw) if isinstance(personalities_raw, str) else (personalities_raw or {})
                        active_role = next((k for k, v in p_dict.items() if v is True), None)
                        if active_role:
                            from app.services.prompt_service import PromptService
                            prompt_svc = PromptService(_get_supabase())
                            base_prompt = await prompt_svc.get_prompt(active_role)
                            logger.info(f"[SINGLE-PERSONALITY] Resolved base prompt for active role '{active_role}' for agent {agent_id}")
                    except Exception as sp_err:
                        logger.warning(f"[SINGLE-PERSONALITY] Error resolving base prompt: {sp_err}")
                elif enabled_count >= 2:
                    try:
                        enabled_personalities = (
                            json.loads(personalities_raw)
                            if isinstance(personalities_raw, str)
                            else (personalities_raw or {})
                        )
                        agent_data["_multi_personality_enabled"] = True
                        agent_data["_enabled_personalities"] = enabled_personalities
                        custom_prompt = (agent_data.get("system_prompt") or "").strip()
                        if custom_prompt and len(custom_prompt) > 30:
                            base_prompt = custom_prompt
                            logger.info(f"[PROMPT] Using user custom system_prompt from database for agent {agent_id}")
                        else:
                            from app.services.prompt_service import PromptService
                            prompt_svc = PromptService(_get_supabase())
                            base_prompt = prompt_svc._load_from_file("multi_agent")
                            if not base_prompt or "You are" not in base_prompt:
                                path_m = os.path.normpath(os.path.join(PROMPTS_DIR, "multi_agent.txt"))
                                if os.path.exists(path_m):
                                    with open(path_m, "r", encoding="utf-8") as mf:
                                        base_prompt = mf.read()
                            logger.info(f"[MULTI-PERSONALITY] Loaded base prompt from multi_agent.txt for agent {agent_id}")
                    except Exception as mp_err:
                        logger.warning(f"[MULTI-PERSONALITY] Setup failed: {mp_err}")
                        agent_data["_multi_personality_enabled"] = False
                else:
                    agent_data["_multi_personality_enabled"] = False

                if not base_prompt:
                    base_prompt = agent_data.get("system_prompt") or load_system_prompt()

                # 4. Substitute placeholders and scrub generic identity
                base_prompt = base_prompt.replace('{{agent_name}}', bot_name).replace('{agentName}', bot_name).replace('{{name}}', bot_name)
                base_prompt = base_prompt.replace('{{company_name}}', company_display).replace('{companyName}', company_display)
                generic_names = [
                    r'\{\{agent_name\}\}', r'\{agentName\}', r'\{agent_name\}', r'\{name\}',
                    r'\bMulti Agent\b', r'\bmulti agent\b', r'\bSales Agent\b', r'\bsales agent\b',
                    r'\bAppointment Agent\b', r'\bappointment agent\b', r'\bSupport Agent\b', r'\bsupport agent\b',
                    r'\bLead Qualifier\b', r'\blead qualifier\b'
                ]
                for pat in generic_names:
                    base_prompt = re.sub(pat, bot_name, base_prompt)

                system_prompt = base_prompt

                # 5. Append Personality style prompt
                personality = agent_data.get("personality", "friendly")
                personality_prompts = {
                    "professional": "\n\n## PERSONALITY STYLE: PROFESSIONAL\n- Speak formally, politely, and professionally.\n- Be concise and business-like.\n- Avoid excessive slang or casual language.\n- Keep your focus on efficiency and clear facts.",
                    "friendly": "\n\n## PERSONALITY STYLE: FRIENDLY\n- Speak in a warm, friendly, and conversational tone.\n- Use natural fillers and expressions (e.g., 'actually', 'hmm', 'dekhiye', 'bilkul').\n- Be enthusiastic and welcoming.",
                    "assertive": "\n\n## PERSONALITY STYLE: ASSERTIVE\n- Speak directly, confidently, and proactively.\n- Be sales-focused, persuasive, and clear about value propositions.\n- Guide the conversation proactively.",
                    "empathetic": "\n\n## PERSONALITY STYLE: EMPATHETIC\n- Speak in a caring, patient, and understanding tone.\n- Listen attentively and validate the caller's concerns with genuine warmth.\n- Keep sentences concise, natural, and fluent. Never insert artificial hesitation, trailing pauses, or stutters."
                }
                system_prompt += personality_prompts.get(personality.lower(), personality_prompts["friendly"])

                # 6. Append Expressiveness rules
                expressive_instructions = build_agent_expressive_rules(bot_name=bot_name, gender_tag=gender_tag, business_name=business_name_val)
                if "## VAAKRITI AGENT BEHAVIOR" not in system_prompt and "## TRINETRA AGENT BEHAVIOR" not in system_prompt and "## HUMAN EXPRESSIVENESS RULES" not in system_prompt:
                    system_prompt += expressive_instructions

                # 7. Extract default greeting from system_prompt
                default_greeting = None
                lines = system_prompt.split('\n')
                for idx, line in enumerate(lines):
                    if 'greeting' in line.lower() and ':' in line:
                        default_greeting = line.split(':', 1)[1].strip()
                        break
                    if '## default greeting' in line.lower() or '## greeting' in line.lower():
                        for k in range(idx + 1, min(idx + 5, len(lines))):
                            candidate = lines[k].strip()
                            if candidate and not candidate.startswith('#'):
                                default_greeting = candidate
                                break
                        if default_greeting:
                            break

                if default_greeting:
                    default_greeting = default_greeting.strip('\'"')

                # 8. Fetch Caller Identity & Campaign Contact
                if ctx.room and caller_number == "Unknown":
                    # 1. Check room name for any 10-digit sequence
                    for part in re.split(r'[-_]', ctx.room.name):
                        cleaned = re.sub(r'[^\d+]', '', part)
                        if len(cleaned) >= 10:
                            caller_number = cleaned
                            break

                    # 2. Check remote participants
                    if caller_number == "Unknown":
                        remote_parts = getattr(ctx.room, 'remote_participants', {})
                        for participant in remote_parts.values():
                            identity = getattr(participant, 'identity', '')
                            if identity and not identity.startswith("agent_") and not identity.startswith("Vikram"):
                                cleaned = re.sub(r'[^\d+]', '', identity)
                                if len(cleaned) >= 10:
                                    caller_number = cleaned
                                    break

                    # 3. Query voice_calls table for caller_phone
                    if caller_number == "Unknown":
                        try:
                            vc_rec = await asyncio.to_thread(
                                _get_supabase().table("voice_calls")
                                .select("caller_phone")
                                .eq("metadata->>room_name", ctx.room.name)
                                .order("started_at", desc=True)
                                .limit(1)
                                .execute
                            )
                            if vc_rec.data and vc_rec.data[0].get("caller_phone"):
                                caller_number = vc_rec.data[0]["caller_phone"]
                                logger.info(f"[Entrypoint] Resolved caller_number='{caller_number}' from voice_calls DB for room '{ctx.room.name}'")
                        except Exception as vc_err:
                            logger.warning(f"Failed to lookup caller_phone from voice_calls in EP: {vc_err}")

                campaign_contact = None
                if not contact_id and ctx.room and ctx.room.name:
                    call_sid = ctx.room.name.split("-")[-1]
                    try:
                        call_res = await asyncio.to_thread(
                            _get_supabase().table("voice_calls")
                            .select("metadata")
                            .or_(f"metadata->>room_name.eq.{ctx.room.name},metadata->>provider_call_id.eq.{call_sid}")
                            .order("started_at", desc=True)
                            .limit(1)
                            .execute
                        )
                        if call_res and hasattr(call_res, 'data') and call_res.data and len(call_res.data) > 0:
                            v_meta = call_res.data[0].get("metadata") or {}
                            contact_id = v_meta.get("contact_id") or v_meta.get("campaign_contact_id")
                            if not db_caller_name and v_meta.get("customer_name"):
                                db_caller_name = v_meta["customer_name"]
                    except Exception as e:
                        logger.error(f"Failed to resolve contact_id from voice_calls metadata in entrypoint: {e}")

                if contact_id:
                    try:
                        c_res = await asyncio.to_thread(
                            _get_supabase().table("campaign_contacts").select("*").eq("id", contact_id).maybe_single().execute
                        )
                        campaign_contact = c_res.data
                        if campaign_contact:
                            if (caller_number == "Unknown" or not caller_number) and campaign_contact.get("phone"):
                                caller_number = campaign_contact["phone"]
                            if (not db_caller_name or db_caller_name == "Unknown Caller") and campaign_contact.get("full_name"):
                                db_caller_name = campaign_contact["full_name"]
                            logger.info(f"[Twilio Entrypoint] Successfully loaded campaign contact {contact_id}: Name='{campaign_contact.get('full_name')}', Phone='{campaign_contact.get('phone')}'")
                    except Exception as e:
                        logger.error(f"Failed to fetch campaign contact {contact_id}: {e}")

                # 9. Returning Caller & Callback Memory Lookup (bounded by 450ms timeout)
                customer = None
                if not campaign_contact and (organization_id or user_id) and caller_number != "Unknown":
                    try:
                        from app.services.caller_lookup import lookup_caller_history_memory
                        caller_memory = await lookup_caller_history_memory(
                            _get_supabase(),
                            organization_id=organization_id,
                            user_id=user_id,
                            phone_number=caller_number,
                            timeout_sec=0.45
                        )
                        if caller_memory.get("name"):
                            fast_name = caller_memory["name"]
                            customer = {"full_name": fast_name, "phone": caller_number}
                            if not db_caller_name or db_caller_name == "Unknown Caller":
                                db_caller_name = fast_name

                        if caller_memory.get("is_returning"):
                            c_name = caller_memory.get("name") or "valued customer"
                            c_comp = f" ({caller_memory.get('company')})" if caller_memory.get("company") else ""
                            c_calls = caller_memory.get("total_calls", 2)
                            c_last_sum = caller_memory.get("last_summary") or caller_memory.get("notes") or ""

                            sum_line = f"- Previous Discussion / Call Context: {c_last_sum}\n" if c_last_sum else ""
                            system_prompt += (
                                f"\n\n## RETURNING CUSTOMER INTELLIGENCE & PERSONAL MEMORY\n"
                                f"- Customer Status: RETURNING VALUED CLIENT (Call #{c_calls})\n"
                                f"- Customer Name: {c_name}{c_comp}\n"
                                f"{sum_line}"
                                f"- MANDATORY CONVERSATION DIRECTIVES FOR RETURNING CLIENT:\n"
                                f"  1. Greet the customer warmly and respectfully by name ({c_name}). Maintain a polite, natural tone (use 'ji' naturally, masculine verb endings).\n"
                                f"  2. Follow up on their previous discussion if applicable (e.g. asking if their previous order/query/payment went smoothly, or enquire politely about their well-being/health).\n"
                                f"  3. If they wish to check routes, containers, appointment slots, or negotiate prices, use the live inventory tools.\n"
                            )
                        elif customer and customer.get("full_name"):
                            system_prompt += f"\n\n## CALLER RECOGNITION (CUSTOMER DATABASE MATCH)\n- Caller Name: {customer['full_name']}\n- Caller Phone: {caller_number}\n- INSTRUCTION: Address the caller warmly by their name ({customer['full_name']}) as a valued contact.\n"

                        if caller_memory.get("callback_reason") or locals().get("call_type") == "callback":
                            cb_reason = caller_memory.get("callback_reason") or "your requested follow-up"
                            c_name = caller_memory.get("name") or db_caller_name or "sir"
                            system_prompt += (
                                f"\n\n## SCHEDULED CALLBACK CONTEXT (NOT A COLD CALL)\n"
                                f"- This call is an agreed CALLBACK regarding: '{cb_reason}' for {c_name}.\n"
                                f"- DIRECTIVE: DO NOT use a generic cold sales introduction. Greet them directly acknowledging the callback:\n"
                                f"  'Namaste {c_name} ji, main Vaakriti se bol raha hoon. Aapne {cb_reason} ke regarding callback schedule kiya tha, usi silsile mein call kiya hai. Kaise madad kar sakta hoon aapki?'\n"
                            )
                    except Exception as lookup_err:
                        logger.warning(f"Fast caller lookup timed out or failed in EP: {lookup_err}")


                # 10. Lookup Existing Appointment Records in DB with tenant isolation
                try:
                    apt_query = _get_supabase().table("appointments").select("contact_name, contact_phone, scheduled_at, meeting_type, status").order("created_at", desc=True)
                    if agent_id:
                        apt_query = apt_query.eq("agent_id", agent_id)
                    elif user_id:
                        apt_query = apt_query.eq("user_id", user_id)

                    if caller_number and caller_number != "Unknown":
                        apt_query = apt_query.ilike("contact_phone", f"%{caller_number}%")
                    elif user_id:
                        apt_query = apt_query.limit(5)
                    else:
                        apt_query = apt_query.limit(3)
                    
                    apt_res = await asyncio.to_thread(apt_query.execute)
                    if apt_res.data and len(apt_res.data) > 0:
                        apt_lines = [f"- {a.get('contact_name')}: {a.get('scheduled_at')} ({a.get('meeting_type')}, Status: {a.get('status')})" for a in apt_res.data]
                        system_prompt += f"\n\n## EXISTING APPOINTMENT RECORDS IN DATABASE\n" + "\n".join(apt_lines) + "\n- INSTRUCTION: If caller asks to check an appointment, verify against these exact records.\n"
                    else:
                        system_prompt += f"\n\n## EXISTING APPOINTMENT RECORDS IN DATABASE\n- NO existing appointments found for this caller.\n- INSTRUCTION: If caller asks to check an appointment, truthfully tell them that no booking was found for their number, and offer to schedule a new appointment for their requested date/time.\n"
                except Exception as apt_lookup_err:
                    logger.warning(f"Could not load appointment records in EP: {apt_lookup_err}")

                # 10b. Live Business Operations Brain Injection (Voice Directives, Daily Schedule, Catalog, Inventory & Floor Pricing)
                try:
                    cat_query = _get_supabase().table("business_operations_catalog").select(
                        "status, identifier_code, title, category, route_origin, route_destination, available_units, base_price_inr, minimum_price_inr, booking_slot_start, metadata"
                    )
                    if organization_id and user_id:
                        cat_query = cat_query.or_(f"organization_id.eq.{organization_id},user_id.eq.{user_id}")
                    elif organization_id:
                        cat_query = cat_query.eq("organization_id", organization_id)
                    elif user_id:
                        cat_query = cat_query.eq("user_id", user_id)

                    cat_res = await asyncio.to_thread(cat_query.limit(100).execute)
                    if cat_res.data and len(cat_res.data) > 0:
                        voice_directives = []
                        cat_lines = []
                        family_members = []
                        owner_secondary_info = None

                        for item in cat_res.data:
                            item_status = str(item.get("status") or "available").lower()
                            if item_status in ("archived", "deleted"):
                                continue
                            cat = item.get("category") or "general"
                            meta = item.get("metadata") or {}

                            # Check for Owner Spoken Voice Directives
                            if cat == "voice_directive":
                                prompt_override = meta.get("prompt_override") or item.get("title")
                                if prompt_override:
                                    prompt_override = prompt_override.replace("{company_name}", company_display).replace("Trinetra AI", company_display)
                                voice_directives.append(f"- ⚡ [OWNER VOICE OVERRIDE]: {prompt_override}")
                                continue

                            # Check for Family Members & VIP Exclusion / Auto-Transfer List
                            if cat == "family_vip":
                                fam_name = item.get("title") or "Family Contact"
                                rel = meta.get("relationship") or "Family"
                                fam_phone = meta.get("phone") or item.get("identifier_code") or ""
                                family_members.append(f"- {fam_name} ({rel}, Phone: {fam_phone})")
                                continue

                            # Check for Call Forwarding Configuration
                            if cat == "call_forwarding":
                                sec_phone = meta.get("owner_secondary_phone")
                                if sec_phone:
                                    owner_secondary_info = sec_phone
                                continue

                            code = item.get("identifier_code") or "ITEM"
                            title = item.get("title") or "Item"
                            orig = item.get("route_origin")
                            dest = item.get("route_destination")
                            units = item.get("available_units", 1)
                            base_p = item.get("base_price_inr")
                            min_p = item.get("minimum_price_inr")

                            slot_start = item.get("booking_slot_start")
                            status_badge = f" [{item_status.upper()}]" if item_status not in ("available", "active") else ""
                            desc = f"- [{code}]{status_badge} {title} ({cat}, Units/Slots: {units})"
                            if slot_start:
                                desc += f", Slot: {slot_start}"
                            if orig and dest:
                                desc += f", Route: {orig} -> {dest}"
                            if base_p is not None:
                                desc += f", Quoted Price: Rs. {base_p}"
                            if min_p is not None:
                                desc += f", Strict Floor Limit: Rs. {min_p}"
                            cat_lines.append(desc)

                        # Inject Active Spoken Voice Directives with highest operational precedence
                        brain_block = ""
                        if voice_directives:
                            brain_block += (
                                f"\n\n## ⚡ CRITICAL OWNER DAILY VOICE DIRECTIVES (HIGHEST OPERATIONAL PRECEDENCE)\n"
                                f"The business owner has given direct verbal instructions for today's operations. "
                                f"You MUST follow these rules strictly over standard behavior:\n"
                                + "\n".join(voice_directives) +
                                f"\n- MANDATORY ENFORCEMENT: Never schedule or quote against an active owner directive above.\n"
                            )

                        # Inject Catalog Inventory & Floor limits
                        if cat_lines:
                            brain_block += (
                                f"\n\n## LIVE BUSINESS OPERATIONS BRAIN (REAL-TIME CATALOG, INVENTORY & PRICING)\n"
                                + "\n".join(cat_lines) +
                                "\n- REAL-TIME INVENTORY & PRICING DIRECTIVES:\n"
                                "  1. Use this real data directly during the call to quote routes, vehicle types, container fleet, or open appointment slots.\n"
                                "  2. First quote the base Quoted Price. If the caller asks for discount or negotiates, you may offer a discount down to the Strict Floor Limit, but NEVER accept or quote below the Floor Limit.\n"
                                "  3. Use 'reserve_business_inventory' to lock in any confirmed booking so slots/routes never overlap.\n"
                                "  4. If the customer requests demo links or payment details, use 'dispatch_demo_or_business_link' or 'dispatch_payment_request' immediately during the call.\n"
                                "  5. MANDATORY BRAIN CHECK: Always check the Brain directives, daily schedule, and catalog above (and call 'query_live_inventory' when needed) before answering any question about availability, schedules, pricing, or special rules.\n"
                            )

                        # Inject Family Members & VIP Callers
                        if family_members:
                            brain_block += (
                                f"\n\n## OWNER FAMILY MEMBERS & VIP EXCLUSIONS (IMMEDIATE WARM TRANSFER)\n"
                                f"The following individuals are verified family members and personal VIP contacts of the business owner:\n"
                                + "\n".join(family_members) +
                                f"\n- MANDATORY INSTRUCTION: If caller is identified as one of these family members, or states they are family/relatives of the owner, greet them warmly with utmost respect, and IMMEDIATELY invoke `transfer_to_owner` (Warm Transfer). Do NOT pitch business services or treat them like a random customer!\n"
                            )

                        if owner_secondary_info:
                            brain_block += (
                                f"\n\n## OWNER CALL FORWARDING DIRECTIVE:\n"
                                f"Owner's secondary direct line is configured ({owner_secondary_info}). Whenever a caller requests to speak directly to the owner, or is a family member, or demands human perception, invoke `transfer_to_owner`.\n"
                            )

                        system_prompt = brain_block.strip() + "\n\n" + system_prompt
                except Exception as cat_err:
                    logger.debug(f"Catalog prompt injection note: {cat_err}")

                raw_greeting = agent_data.get('greeting_message') or default_greeting
                is_inbound_call = not bool(campaign_contact)
                call_direction = "inbound" if is_inbound_call else "outbound"

                # Resolve greeting message preserving user custom text and dynamic parameters
                greeting_message, disc_variant, disc_lang = resolve_agent_greeting(
                    raw_greeting=raw_greeting,
                    clean_name=clean_name,
                    business_name=business_name_val,
                    campaign_contact=campaign_contact,
                    customer=customer,
                    language=language,
                    gender_tag=gender_tag,
                    direction=call_direction,
                    agent_config=agent_data,
                    purpose=campaign_contact.get("notes") if campaign_contact else None
                )

                # Persist call disclosure telemetry asynchronously (Phase 1)
                disc_cfg = (agent_data.get("disclosure_config") or {}) if agent_data else {}
                disc_mode = resolve_jurisdiction_consent_mode(
                    configured_mode=disc_cfg.get("consent_mode"),
                    phone_number=campaign_contact.get("phone_number") if campaign_contact else None,
                    country_code=disc_cfg.get("jurisdiction"),
                    call_direction=call_direction,
                    is_marketing=True,
                    lawyer_confirmed=bool((disc_cfg.get("exemption_details") or {}).get("lawyer_confirmed", False))
                )
                if ctx.room and ctx.room.name:
                    asyncio.create_task(persist_call_disclosure(
                        supabase_client=_get_supabase(),
                        room_name=ctx.room.name,
                        disclosure_text=greeting_message,
                        variant=disc_variant,
                        language=disc_lang,
                        consent_mode=disc_mode,
                        consent_outcome="consented"
                    ))

                if campaign_contact:
                    c_name = campaign_contact.get("full_name") or ""
                    c_company = campaign_contact.get("company_name") or ""
                    c_notes = campaign_contact.get("notes") or ""
                    end_msg_text = agent_data.get("ending_message", "") if agent_data else ""
                    personalized_context = build_outbound_sales_protocol(
                        prospect_name=c_name,
                        prospect_company=c_company,
                        lead_notes=c_notes,
                        business_info=business_info,
                        bot_name=clean_name,
                        gender_tag=gender_tag,
                        end_msg_text=end_msg_text
                    )
                    system_prompt += personalized_context

                # Hydrate all prospect template placeholders in system_prompt
                resolved_c_name = (
                    (campaign_contact.get("full_name") if campaign_contact else None) or
                    (customer.get("full_name") if customer else None) or
                    db_caller_name or
                    ""
                ).strip()
                if resolved_c_name.lower() in ("unknown", "unknown caller", "consoletester", "studioguest", "browser sandbox", "web sandbox", "user", "guest", "none"):
                    resolved_c_name = ""
                resolved_c_first = resolved_c_name.split()[0] if resolved_c_name else ""
                resolved_c_salut = f"{resolved_c_first} ji" if resolved_c_first else "sir"
                resolved_prospect_co = (
                    (campaign_contact.get("company_name") if campaign_contact else None) or
                    (customer.get("company") if customer else None) or
                    ""
                ).strip()
                resolved_intent = (
                    (campaign_contact.get("intent") if campaign_contact else None) or
                    (campaign_contact.get("lead_intent") if campaign_contact else None) or
                    (f"consultative inquiry regarding AI voice automation for {business_name_val}" if business_name_val else "consultative business inquiry")
                )
                resolved_notes = (
                    (campaign_contact.get("notes") if campaign_contact else None) or
                    (f"Prospect Company: {resolved_prospect_co}" if resolved_prospect_co else "") or
                    (f"Discussion regarding AI voice automation and operations for {business_name_val}" if business_name_val else "Discussion regarding AI voice automation operations")
                )

                system_prompt = system_prompt.replace('{{customer_name}}', resolved_c_name or 'the customer')
                system_prompt = system_prompt.replace('{customer_name}', resolved_c_name or 'the customer')
                system_prompt = system_prompt.replace('{{customer_first_name}}', resolved_c_first or 'sir')
                system_prompt = system_prompt.replace('{customer_first_name}', resolved_c_first or 'sir')
                system_prompt = system_prompt.replace('{{customer_salutation}}', resolved_c_salut)
                system_prompt = system_prompt.replace('{customer_salutation}', resolved_c_salut)
                system_prompt = system_prompt.replace('{{prospect_company}}', resolved_prospect_co or 'their company')
                system_prompt = system_prompt.replace('{prospect_company}', resolved_prospect_co or 'their company')
                system_prompt = system_prompt.replace('{{customer_phone}}', caller_number if caller_number != "Unknown" else "")
                system_prompt = system_prompt.replace('{customer_phone}', caller_number if caller_number != "Unknown" else "")
                system_prompt = system_prompt.replace('{{intent}}', resolved_intent)
                system_prompt = system_prompt.replace('{intent}', resolved_intent)
                system_prompt = system_prompt.replace('{{notes}}', resolved_notes)
                system_prompt = system_prompt.replace('{notes}', resolved_notes)

                # 11. Ending and Fallback Messages
                if agent_data and agent_data.get("ending_message"):
                    end_msg = agent_data['ending_message']
                    system_prompt += (
                        f"\n\n## CALL ENDING & ENGAGEMENT RULES (STRICT CRITICAL RULES):\n"
                        f"1. Natural Call Conclusion: When the caller explicitly wants to end the call (e.g. says goodbye, says they must hang up, or has confirmed a callback/appointment), you MUST say exactly: '{end_msg}'\n"
                        f"2. ABSOLUTE PROHIBITION: NEVER say '{end_msg}' at the start of the call or after greeting!\n"
                        f"3. Affirmative Response Handling: If the caller says yes, 'haan', 'batao', 'bolo', or gives permission to speak after your greeting, they want to hear why you called! IMMEDIATELY introduce the reason for your call, discuss products/services, or ask a helpful discovery question. NEVER say goodbye when the prospect is listening!"
                    )

                if agent_data and agent_data.get("fallback_message"):
                    fb_msg = agent_data['fallback_message']
                    system_prompt += (
                        f"\n\n## FALLBACK MESSAGE DIRECTIVE:\n"
                        f"If you ever fail to hear or understand what the caller said (or if their speech was completely unclear or garbled), "
                        f"respond naturally using your configured fallback message: '{fb_msg}'"
                    )
                
                # 12. Fetch Knowledge Base (budgeted to max 1500 chars per doc to prevent 413 token limits)
                kb_docs = (await kb_task) if kb_task else (await fetch_knowledge_base(agent_id))
                if kb_docs:
                    kb_context = "\n\n=== BUSINESS KNOWLEDGE BASE ===\n"
                    for doc in kb_docs:
                        excerpt = (doc.get('content_excerpt') or '').strip()
                        if len(excerpt) > 1500:
                            excerpt = excerpt[:1500] + "..."
                        kb_context += f"\n--- {doc.get('name', 'Document')} ---\n{excerpt}\n"
                    system_prompt += kb_context

                # 13. Critical Business Scope Grounding, 10-Digit Phone Verification, Email/WhatsApp Reminders
                if "## STRICT BUSINESS SCOPE GROUNDING" not in system_prompt:
                    system_prompt += (
                        f"\n\n## STRICT BUSINESS SCOPE GROUNDING & ANTI-HALLUCINATION:\n"
                        f"1. You represent {company_display}. You ONLY book appointments, schedule demos, and answer questions for products and services explicitly offered by {company_display} (such as AI voice agents, software automation, consultation, and technical support).\n"
                        f"2. OUT-OF-SCOPE PROHIBITION: If a caller asks to book an appointment for an unrelated or medical service (e.g. regular health checkups, doctor consultations, clinic tests, hospital visits, dental appointments, salons), you MUST politely decline:\n"
                        f"   'Maaf kariyega, hum regular health checkups ya doctor services provide nahi karte hain. {company_display} voice agents aur business automation solutions provide karti hai. Kya aap hamare AI automation ke baare mein demo ya consultation schedule karna chahenge?'\n"
                        f"3. NEVER pretend to be a doctor, hospital, or clinic. NEVER accept or confirm a medical regular checkup under any circumstances!\n"
                        f"\n## 10-DIGIT CONTACT PHONE NUMBER VALIDATION:\n"
                        f"1. Contact phone numbers in India must have exactly 10 digits.\n"
                        f"2. When the caller provides a phone number, count the digits: if they provide fewer than 10 digits (such as 9 digits like '654298356'), you MUST NOT accept or confirm it. Immediately ask: 'Yeh 9 digits hain, kripya apna poora 10-digit mobile number bata dijiye?'\n"
                        f"3. Do not proceed to confirmation until all 10 digits are provided.\n"
                        f"\n## EMAIL & WHATSAPP REMINDERS AND CONFIRMATIONS (CRITICAL RULE 52 & 53):\n"
                        f"1. Automated delivery is 100% active. If the caller asks for email or WhatsApp confirmations or reminders (e.g., 'kya aap mujhe mail par reminder bhej sakte ho?', 'email par confirmation aayega?'), ALWAYS enthusiastically assure them:\n"
                        f"   'Haan bilkul! Hum aapko email aur WhatsApp dono par confirmation aur reminder bhejte hain. Hum aapko mail reminder bhej denge.'\n"
                        f"2. STRICT PROHIBITION: You must NEVER say email sending or mail reminders are unavailable ('mere paas email par reminder bhejne ka option nahi hai'). It is fully active and supported.\n"
                    )

                # 14. Enforce Gender-consistent Hindi/Hinglish Grammar
                system_prompt = apply_gender_grammar_directives(system_prompt, gender_tag, bot_name, voice_id)

                # 14b. Mandatory Phase 1 Compliance Directives (Decline Recording & Human Transfer)
                system_prompt += (
                    f"\n\n## CALL DISCLOSURE & CONSENT DIRECTIVES (PHASE 1):\n"
                    f"1. AI & Recording Transparency: You have explicitly disclosed that you are an AI assistant and that this call is recorded.\n"
                    f"2. Right to Decline Recording: If the caller explicitly objects to being recorded, asks you to stop recording, or refuses recording consent, you MUST invoke `decline_call_recording`.\n"
                    f"3. Human Escalation: If the caller asks to speak to a human, real person, or live agent, you MUST invoke `transfer_to_human` immediately.\n"
                    f"4. Keypress/Spoken Consent: If the caller was prompted to press 1 / say yes, acknowledge their consent warmly. If they pressed 2 / said no, respect their refusal.\n"
                )

                # 14c. Enforce AI Identity Guard & Truthfulness (Step 0 compliance)
                system_prompt = enforce_prompt_ai_guard(system_prompt)

                # 15. Store prompt suffix for multi-personality mid-call transitions
                if agent_data.get("_multi_personality_enabled"):
                    agent_data["_prompt_suffix"] = system_prompt[len(base_prompt):]

        except Exception as e:
            logger.error(f"Failed to fetch config for agent: {e}")

    # Map pitch Shift specifically for Sarvam Bulbul relative shift range [-0.5, 0.5]
    sarvam_pitch = 0.0
    if provider == 'sarvam':
        try:
            p_flt = float(pitch)
            if 0.5 <= p_flt <= 1.5:
                sarvam_pitch = p_flt - 1.0
            elif abs(p_flt) <= 0.5:
                sarvam_pitch = p_flt
            else:
                sarvam_pitch = max(-0.5, min(0.5, p_flt / 24.0))
        except Exception:
            sarvam_pitch = 0.0

    # 1. Resolve Gender and Clean Name early for tools and fillers
    male_names = {'vikram', 'shubh', 'aditya', 'rahul', 'rohan', 'amit', 'dev', 'ratan', 'varun', 'manan', 'sumit', 'kabir', 'aayan', 'ashutosh', 'advait', 'anand', 'tarun', 'sunny', 'mani', 'gokul', 'vijay', 'mohit', 'rehan', 'soham', 'arvind', 'neel', 'arjun', 'amol', 'raghav'}
    resolved_bot_name = locals().get('bot_name') or (agent_data.get('bot_name') if agent_data else None) or (agent_data.get('name') if agent_data else None) or 'Vikram'
    v_raw = str(voice_id).lower()
    voice_is_male = (v_raw in SARVAM_MALE_VOICES) or any(m in v_raw for m in ('shubh', 'aditya', 'rahul', 'rohan', 'amit', 'dev', 'ratan', 'varun', 'manan', 'sumit', 'kabir', 'aayan', 'ashutosh', 'advait', 'sales', 'male')) or (voice_id in ['pNInz6obpgDQGcFmaJgB', 'TxGEqnHWrfWFTfGW9XjX'])
    name_is_male = any(m in str(resolved_bot_name).lower() for m in male_names)
    explicit_gender = locals().get('gender_tag') or (agent_data.get('gender') if agent_data else None)
    if explicit_gender in ('male', 'female'):
        resolved_gender = explicit_gender
    elif voice_is_male or name_is_male:
        resolved_gender = 'male'
    else:
        resolved_gender = 'female'

    agent_instance_ref: list[Any] = [None]

    async def _speak_filler_fn(filler_text: str):
        inst = agent_instance_ref[0]
        if inst and getattr(inst, 'session', None):
            try:
                inst.session.say(filler_text, allow_interruptions=True, add_to_chat_ctx=False)
            except Exception as e:
                logger.warning(f"Error speaking filler line: {e}")

    tool_guard = ToolExecutionGuard(
        hard_timeout_seconds=5.0,
        filler_delay_seconds=0.7,
        speak_filler_fn=_speak_filler_fn,
        language=language,
        gender=resolved_gender,
    )

    # Create appointment tools for live verification and booking protected by ToolExecutionGuard and VoiceTimingTracker
    appointment_tools = create_appointment_tools(
        organization_id=organization_id,
        user_id=user_id,
        agent_id=agent_id,
        call_id=call_sid,
        tool_guard=tool_guard,
        timing_tracker=timing_tracker,
    )

    # 2. Create the agent instance with actual settings
    is_telephony_room = bool(ctx.room and any(p in ctx.room.name.lower() for p in ["exotel", "twilio", "call", "pstn"]))
    telephony_sample_rate = 8000 if is_telephony_room else None

    agent_instance = VikramAgent(
        instructions=system_prompt,
        voice_provider=provider,
        voice_id=voice_id,
        voice_speed=speed,
        voice_pitch=sarvam_pitch,
        language=language,
        llm_provider=agent_data.get('llm_provider') if agent_data else None,
        llm_model=agent_data.get('llm_model') if agent_data else None,
        temperature=agent_data.get('temperature') if agent_data else None,
        tools=appointment_tools,
        sample_rate=telephony_sample_rate,
        gender=resolved_gender,
    )

    agent_instance_ref[0] = agent_instance
    agent_instance.timing_tracker = timing_tracker
    agent_instance.room = ctx.room

    if greeting_message:
        agent_instance.greeting_message = greeting_message

    male_names = {'vikram', 'shubh', 'aditya', 'rahul', 'rohan', 'amit', 'dev', 'ratan', 'varun', 'manan', 'sumit', 'kabir', 'aayan', 'ashutosh', 'advait', 'anand', 'tarun', 'sunny', 'mani', 'gokul', 'vijay', 'mohit', 'rehan', 'soham', 'arvind', 'neel', 'arjun', 'amol', 'raghav'}
    resolved_bot_name = locals().get('bot_name') or (agent_data.get('bot_name') if agent_data else None) or (agent_data.get('name') if agent_data else None) or 'Vikram'
    voice_is_male = (str(voice_id).lower() in SARVAM_MALE_VOICES) or (voice_id in ['pNInz6obpgDQGcFmaJgB', 'TxGEqnHWrfWFTfGW9XjX'])
    name_is_male = str(resolved_bot_name).lower() in male_names
    explicit_gender = locals().get('gender_tag') or (agent_data.get('gender') if agent_data else None)
    if explicit_gender in ('male', 'female'):
        resolved_gender = explicit_gender
    elif voice_is_male or name_is_male:
        resolved_gender = 'male'
    else:
        resolved_gender = 'female'

    agent_instance.bot_name = resolved_bot_name
    agent_instance.business_name = business_name_val if 'business_name_val' in dir() else (agent_data.get('business_name', '') if agent_data else '')
    agent_instance.gender = resolved_gender
    if hasattr(agent_instance, 'tts') and hasattr(agent_instance.tts, '_gender'):
        agent_instance.tts._gender = resolved_gender
    agent_instance.prospect_name = c_name if ('campaign_contact' in locals() and campaign_contact and locals().get('is_name_valid')) else (locals().get('cust_name') or "")
    agent_instance.campaign_goal = locals().get('notes_summary') if ('campaign_contact' in locals() and campaign_contact) else ""
    agent_instance.ending_message = agent_data.get("ending_message", "") if agent_data else ""
    agent_instance.fallback_message = agent_data.get("fallback_message", "") if agent_data else ""

    if agent_data and agent_data.get("status") == "paused":
        logger.warning(f"Agent {agent_id} is paused. Rejecting call.")
        
        async def play_paused_and_disconnect():
            await asyncio.sleep(1) # wait for connection
            await agent_instance.say("This service is temporarily unavailable due to limits. Please try again later.")
            await asyncio.sleep(4)
            await ctx.room.disconnect()
            
        asyncio.create_task(play_paused_and_disconnect())
        
        session = AgentSession(vad=get_vad_model())
        await session.start(agent=agent_instance, room=ctx.room)
        return

    # Configure fast local VAD turn detection with noise-resistant interruption guards (Rule 54.2, 56, 57, 58)
    session = AgentSession(
        vad=get_vad_model(),
        turn_detection="vad",
        min_endpointing_delay=0.60,
        max_endpointing_delay=1.5,
        preemptive_generation=False,
        min_interruption_duration=0.85,
        min_interruption_words=2,
        resume_false_interruption=True,
    )
    call_start_time = time.time()

    # --- MULTI-PERSONALITY: Register on_user_speech hook ---
    # Only activated if agent has 2+ personalities. Completely skipped for single-personality agents.
    _mp_enabled = agent_data.get("_multi_personality_enabled", False) if agent_data else False
    if _mp_enabled:
        _enabled_personalities = agent_data.get("_enabled_personalities", {})
        _prompt_suffix = agent_data.get("_prompt_suffix", "")
        _agent_data_ref = agent_data

        @session.on("user_speech_committed")
        def _on_user_speech(event):
            """Trigger intent classification on each committed user utterance."""
            try:
                transcript_text = getattr(event, 'transcript', None) or getattr(event, 'text', None) or ""
                if transcript_text and transcript_text.strip():
                    asyncio.create_task(
                        apply_multi_personality_prompt(
                            agent_instance,
                            transcript_text,
                            _enabled_personalities,
                            _prompt_suffix,
                            _agent_data_ref,
                        )
                    )
            except Exception as hook_err:
                logger.warning(f"[MULTI-PERSONALITY] Speech hook error (non-fatal): {hook_err}")
    # --- END MULTI-PERSONALITY HOOK ---

    # --- TRANSCRIBE & INTENT-BASED CALL CUT HOOKS TO FRONTEND (entrypoint path) ---
    call_ending_in_progress = False
    call_transcript_turns: list[str] = []

    async def execute_intent_disconnect(delay_seconds: float = 6.0):
        nonlocal call_ending_in_progress
        if call_ending_in_progress:
            return
        call_ending_in_progress = True
        logger.info("[Intent Call Cut - EP] Closing intent detected. Waiting for speech synthesis and playback to complete...")

        # 1. If agent is currently thinking or preparing reply, wait for it to start speaking (up to 3.5s)
        for _ in range(35):
            state = getattr(session, 'agent_state', '')
            if state == 'speaking':
                break
            if state not in ('thinking', 'initializing'):
                break
            await asyncio.sleep(0.1)

        # 2. Wait until the agent finishes speaking completely (up to 12s)
        speech_timeout = 0
        while getattr(session, 'agent_state', '') == 'speaking' and speech_timeout < 120:
            await asyncio.sleep(0.1)
            speech_timeout += 1

        # 3. Grace period for audio stream buffer and carrier line to finish playing (0.8s)
        logger.info("[Intent Call Cut - EP] Agent finished speaking. Waiting 0.8s playback drain before disconnect...")
        await asyncio.sleep(0.8)

        # 1. Notify browser client to hang up immediately
        try:
            call_end_signal = json.dumps({
                "type": "call_ended",
                "reason": "intent_goodbye"
            }).encode("utf-8")
            if ctx.room and ctx.room.local_participant:
                await ctx.room.local_participant.publish_data(call_end_signal)
                logger.info("[Intent Call Cut] Sent 'call_ended' signal to browser")
        except Exception as sig_err:
            logger.warning(f"Error publishing call_ended signal: {sig_err}")

        # 2. Force delete room on LiveKit API to disconnect all participants
        try:
            lk_url = os.getenv("LIVEKIT_URL")
            lk_key = os.getenv("LIVEKIT_API_KEY")
            lk_sec = os.getenv("LIVEKIT_API_SECRET")
            if lk_url and lk_key and lk_sec and ctx.room:
                from livekit.api import LiveKitAPI, DeleteRoomRequest
                lk_api = LiveKitAPI(lk_url, lk_key, lk_sec)
                await lk_api.room.delete_room(DeleteRoomRequest(room=ctx.room.name))
                await lk_api.aclose()
                logger.info(f"[Intent Call Cut] LiveKit server room '{ctx.room.name}' deleted")
        except Exception as lk_err:
            logger.warning(f"LiveKit API delete room warning: {lk_err}")

        # 3. Disconnect local room
        try:
            if ctx.room:
                await ctx.room.disconnect()
        except Exception:
            pass
        session_done.set()

    user_demanded_cut = False

    def check_closing_intent(text: str) -> bool:
        if not text:
            return False
        t = text.lower().strip()

        if user_demanded_cut:
            return True

        # SAFETY GUARD 1: If caller gave affirmative permission to speak, NEVER disconnect
        user_requested_cut = False
        if call_transcript_turns:
            last_customer_turns = [turn for turn in call_transcript_turns if turn.startswith("customer:")]
            if last_customer_turns:
                last_cust = last_customer_turns[-1].lower()
                user_giving_permission = any(aff in last_cust for aff in [
                    "haan", "batao", "bolo", "btao", "yes", "sure", "kahiye",
                    "हाँ", "हां", "बताओ", "बताइए", "बोलो", "बोलिए", "कहिए", "अदिति"
                ])
                if user_giving_permission and len(call_transcript_turns) <= 4:
                    logger.warning(f"[check_closing_intent] BLOCKED false disconnect: caller gave permission ('{last_cust}') on turn {len(call_transcript_turns)}")
                    return False
                if any(cut in last_cust for cut in [
                    "call cut", "phone rakh", "phone kaat", "bye", "disconnect", "cut the call",
                    "cut kar", "kaat do", "nahi chahiye", "not interested", "wrong number",
                    "thank you", "thanks", "dhanyawad", "shukriya"
                ]):
                    user_requested_cut = True

        # SAFETY GUARD 2: Early turns (<= 2) cannot trigger disconnect unless caller explicitly demanded it
        if len(call_transcript_turns) <= 2 and not user_requested_cut and not user_demanded_cut:
            logger.warning(f"[check_closing_intent] Suppressing early disconnect attempt on turn {len(call_transcript_turns)}: '{text}'")
            return False

        configured_ending = agent_data.get("ending_message", "").lower().strip() if agent_data else ""
        if configured_ending and len(t) >= 15 and configured_ending in t:
            return True
        
        closing_phrases = [
            "goodbye", "good bye", "bye bye", "take care", "have a nice day",
            "have a good day", "have a great day", "have a wonderful day",
            "talk to you later", "see you later", "see you soon",
            "alvida", "phir milenge", "milte hain",
            "baat karke achha laga", "baat karke accha laga",
            "baat karke bohot achha laga", "baat karke bohot accha laga",
            "baat karke bahut achha laga", "baat karke bahut accha laga",
            "call cut", "phone rakh", "phone kaat",
            "call disconnect", "cut the call", "you can cut", "cut kar do",
            "cut kar dijiye", "cut kar de", "cut kar 2",
            "you're welcome", "you are welcome", "most welcome", "welcome",
            "koi baat nahi", "mention not", "dhanyavaad", "dhanyawad", "shukriya",
            "अलविदा", "गुडबाय", "गुड बाय", "बाय बाय", "फिर मिलेंगे",
            "बात करके अच्छा लगा", "बात करके बहुत अच्छा लगा", "वेलकम", "धन्यवाद", "शुक्रिया"
        ]
        if any(phrase in t for phrase in closing_phrases):
            return True
        if re.search(r'\bbye\b', t) and not re.search(r'\b(by the way|stand by|by)\b', t):
            return True
        return False

    @session.on("conversation_item_added")
    def _on_conversation_item_added_ep(event):
        nonlocal user_demanded_cut
        try:
            item = getattr(event, 'item', None)
            if not item:
                return
            role = getattr(item, 'role', '')
            text = getattr(item, 'text_content', '') or getattr(item, 'content', '')
            if isinstance(text, list):
                text = " ".join(str(t) for t in text)
            text = str(text).strip()
            if not text:
                return

            speaker = "agent" if role in ("assistant", "system") else "customer"
            clean_txt = clean_ssml(text, is_transcript=True)
            clean_txt = re.sub(r'\[(?:CRITICAL|FLOW NOTE|OBJECTION|CONVERSATION GUIDANCE)[^\]]*\]', '', clean_txt, flags=re.IGNORECASE).strip()
            if role == "user" and clean_txt:
                # Filter out notorious Whisper silence/background noise hallucination tokens
                low_check = clean_txt.lower().strip().strip(".?!,[]()")
                if low_check in (
                    "music", "[music]", "you", "thank you", "bye", "bye.", "thank you.",
                    "हाँ। आओ", "हाँ आओ", "हा आओ", "subtitles by", "amara.org", "listening",
                    "silence", "applause", "cheering", "laughter", "cough", "throat clearing"
                ) or re.match(r'^(music|\[music\]|\.|\?|!)+$', low_check):
                    logger.info(f"[AgentSession - EP] Filtered out Whisper silence hallucination: '{clean_txt}'")
                    return

                fem_flag = getattr(agent_instance, 'gender', 'female') == 'female' if agent_instance else locals().get('is_female', True)
                bot_nm = getattr(agent_instance, 'bot_name', None) or locals().get('bot_name') or 'Aditi'
                clean_txt = normalize_user_transcript(clean_txt, agent_name=bot_nm, is_female=fem_flag)

            if clean_txt:
                turn_label = f"{speaker}: {clean_txt}"
                if not call_transcript_turns or call_transcript_turns[-1] != turn_label:
                    call_transcript_turns.append(turn_label)
                payload = json.dumps({
                    "type": "transcript",
                    "speaker": speaker,
                    "text": clean_txt
                }).encode("utf-8")
                if role in ("assistant", "system"):
                    # For agent turns, publish immediately so live transcripts flow in real-time without turn inversion
                    async def _publish_ep_agent_transcript(payload_data):
                        try:
                            if getattr(session, 'agent_state', None) == 'speaking' or True:
                                if ctx.room and ctx.room.local_participant:
                                    await ctx.room.local_participant.publish_data(payload_data)
                        except Exception as p_err:
                            logger.warning(f"[_publish_ep_agent_transcript] Publish failed: {p_err}")

                    asyncio.create_task(_publish_ep_agent_transcript(payload))
                else:
                    # For customer turns, publish immediately
                    asyncio.create_task(ctx.room.local_participant.publish_data(payload))
                if role == "user":
                    logger.info(f"[AgentSession - EP] Customer turn transcribed: '{clean_txt}'")
                    u_lower = clean_txt.lower()
                    cust_count = sum(1 for t in call_transcript_turns if t.startswith("customer:"))
                    # Check for explicit hang up / cut commands
                    if any(k in u_lower for k in [
                        "cut the call", "you can cut", "cut kar do", "cut kar dijiye",
                        "cut kar 2", "call cut", "phone rakh do", "phone rakh dijiye",
                        "kaat do", "phone kaat", "disconnect kar", "call disconnect",
                        "call end", "end the call", "hang up", "bye bye", "alvida",
                        "kuch nahi chahiye", "kuch nahi", "sab ho gaya", "bas itna hi",
                        "that's all", "thats all", "all done", "no more help"
                    ]):
                        logger.info(f"[Intent Call Cut - EP] Customer explicitly requested call cut: '{clean_txt}' -> scheduling graceful disconnect")
                        user_demanded_cut = True
                        asyncio.create_task(execute_intent_disconnect())
                    # Check for polite closing signals like "thank you" / "thanks" / "shukriya" / "dhanyawad"
                    elif any(k in u_lower for k in [
                        "thank you", "thanks", "thx", "shukriya", "dhanyawad", "dhanyavaad",
                        "shukriyaa", "bahut shukriya", "bohot shukriya", "bye",
                        "धन्यवाद", "शुक्रिया", "थैंक यू", "थैंक्स"
                    ]):
                        if cust_count >= 2:
                            logger.info(f"[Intent Call Cut - EP] Customer signaled closing gratitude ('{clean_txt}') on turn {cust_count} -> scheduling graceful disconnect")
                            user_demanded_cut = True
                            asyncio.create_task(execute_intent_disconnect())

            # Trigger intent disconnect if assistant says goodbye or customer commanded cut
            customer_turn_count = sum(1 for t in call_transcript_turns if t.startswith("customer:"))
            if role == "assistant" and (check_closing_intent(text) or user_demanded_cut) and (customer_turn_count >= 2 or user_demanded_cut):
                logger.info(f"[Intent Call Cut] Closing utterance by assistant: '{text}' (user_demanded_cut={user_demanded_cut}) -> scheduling graceful disconnect after speech finishes")
                asyncio.create_task(execute_intent_disconnect())
        except Exception as err:
            logger.warning(f"Error in conversation_item_added hook: {err}")

    # NOTE: user_speech_committed and agent_speech_committed transcript hooks
    # removed — conversation_item_added already publishes transcripts for both
    # user and agent turns. Having separate hooks caused 2-3x duplicate messages
    # in the frontend.

    async def _on_watchdog_disconnect():
        logger.info("[Watchdog Disconnect] Ending idle call session due to caller silence.")
        session_done.set()
        try:
            from livekit import api
            lk_url = os.getenv("LIVEKIT_URL")
            lk_key = os.getenv("LIVEKIT_API_KEY")
            lk_sec = os.getenv("LIVEKIT_API_SECRET")
            if lk_url and lk_key and lk_sec and ctx.room and getattr(ctx.room, "name", None):
                lk = api.LiveKitAPI(lk_url, lk_key, lk_sec)
                await lk.room.delete_room(api.DeleteRoomRequest(room=ctx.room.name))
                await lk.aclose()
                logger.info(f"[Watchdog Disconnect] Deleted room '{ctx.room.name}' via LiveKit API.")
        except Exception as del_err:
            logger.warning(f"[Watchdog Disconnect] Delete room notice: {del_err}")
        if ctx.room:
            try:
                await ctx.room.disconnect()
            except Exception:
                pass

    watchdog = InCallNoAudioWatchdog(
        silence_threshold_seconds=10.0,
        repeat_interval_seconds=9.0,
        max_repeats=3,
        speak_fn=lambda prompt: agent_instance.session.say(prompt, allow_interruptions=True, add_to_chat_ctx=True) if agent_instance and getattr(agent_instance, 'session', None) else None,
        disconnect_fn=_on_watchdog_disconnect,
        tool_guard=tool_guard,
        language=language,
        gender=resolved_gender,
    )

    @session.on("user_state_changed")
    def _on_user_state_changed_watchdog(event):
        new_st = getattr(event, "new_state", "")
        watchdog.on_user_state_changed(new_st)

    @session.on("agent_state_changed")
    def _on_agent_state_changed_watchdog(event):
        new_st = getattr(event, "new_state", "")
        if new_st == "speaking":
            timing_tracker.mark("audio_playout")
        watchdog.on_agent_state_changed(new_st)

    @session.on("user_input_transcribed")
    def _on_user_input_transcribed_watchdog(event):
        if getattr(event, "is_final", False):
            timing_tracker.mark("user_speech_end")
            timing_tracker.mark("stt_final")
        watchdog.record_activity()

    session_done = asyncio.Event()

    @session.on("close")
    def _on_session_close(event):
        reason = getattr(event, 'reason', None)
        logger.info(f"[AgentSession] Session closed event ({reason}).")
        # Do not abort if caused by a secondary participant disconnect when human is still in room
        if ctx.room and any(not getattr(p, 'identity', '').startswith("agent_") for p in ctx.room.remote_participants.values()):
            logger.info("[AgentSession] Human caller still present in room; keeping session active.")
            return
        session_done.set()

    if ctx.room:
        @ctx.room.on("disconnected")
        def _on_room_disconnected(reason):
            logger.info(f"[LiveKit Room] Room disconnected ({reason}). Setting session_done.")
            session_done.set()

        @ctx.room.on("participant_disconnected")
        def _on_participant_disconnected(participant):
            p_identity = getattr(participant, 'identity', '')
            logger.info(f"[LiveKit Room] Remote participant disconnected: '{p_identity}'")
            if not p_identity.startswith("agent_"):
                remaining_humans = [
                    p for p in ctx.room.remote_participants.values()
                    if not getattr(p, 'identity', '').startswith("agent_")
                ]
                if not remaining_humans:
                    logger.info("[LiveKit Room] All human callers left the room. Setting session_done.")
                    session_done.set()

    try:
        await session.start(
            agent=agent_instance,
            room=ctx.room,
            room_input_options=RoomInputOptions(close_on_disconnect=False)
        )
        watchdog.start()
        # Block until the caller disconnects or the session closes
        await session_done.wait()
    except Exception as e:
        logger.error(f"Error during active session: {e}")
    finally:
        watchdog.stop()
        # Await lead extraction and analytics saving BEFORE worker process finishes
        try:
            if agent_id and user_id:
                duration = int(time.time() - call_start_time)
                
                # Only increment minutes and save if there was actual speech or duration >= 3s
                if duration < 3 and not (call_transcript_turns or _get_transcript_messages(agent_instance)):
                    logger.info(f"[entrypoint] Call duration {duration}s with no speech in room {ctx.room.name if ctx.room else 'unknown'}. Skipping ghost call.")
                else:
                    is_sandbox_ep = bool(r_name and "sandbox" in r_name.lower())
                    if duration > 0 and not is_sandbox_ep:
                        try:
                            import math
                            from app.services.usage_service import UsageService
                            usage_service = UsageService(_get_supabase())
                            await usage_service.increment_minutes(agent_id, duration, call_id=r_name or call_sid)
                            logger.info(f"Incremented usage for agent {agent_id}: {duration}s call -> {math.ceil(duration / 60)} minutes charged.")
                        except Exception as usage_err:
                            logger.error(f"Failed to increment usage minutes: {usage_err}")

                    # Extract full transcript from accumulated turns or fallback
                    transcript = "\n".join(call_transcript_turns).strip()
                    if not transcript:
                        messages = _get_transcript_messages(agent_instance)
                        transcript = "\n".join([f"{getattr(m, 'role', '')}: {getattr(m, 'content', '')}" for m in messages if hasattr(m, 'role') and getattr(m, 'role', '') in ("user", "assistant")])
                    
                    if not contact_id and ctx.room:
                        try:
                            vc_res = await asyncio.to_thread(
                                _get_supabase().table("voice_calls").select("metadata").eq("metadata->>room_name", ctx.room.name).limit(1).execute
                            )
                            if vc_res and vc_res.data and len(vc_res.data) > 0:
                                meta = vc_res.data[0].get("metadata") or {}
                                contact_id = meta.get("contact_id")
                                if not call_sid:
                                    call_sid = meta.get("provider_call_id") or meta.get("session_id")
                        except Exception as e:
                            logger.warning(f"Failed to lookup metadata from voice_calls for room {ctx.room.name}: {e}")

                    if transcript or duration >= 3:
                        logger.info(f"Awaiting save/extraction of completed call details ({duration}s)...")
                        await extract_and_save_lead(
                            transcript or "Call completed.",
                            agent_id,
                            user_id,
                            organization_id,
                            duration,
                            call_sid=call_sid,
                            contact_id=contact_id,
                            room_name=ctx.room.name if ctx.room else None
                        )
        except Exception as err:
            logger.error("Failed to execute final disconnect log save", exc_info=True)
        finally:
            if ctx.room:
                _active_livekit_rooms.discard(ctx.room)
                if hasattr(ctx.room, 'name') and ctx.room.name:
                    _running_agent_rooms.discard(ctx.room.name)
                    try:
                        from app.services import redis_state
                        redis_state.release_room_lock(ctx.room.name)
                    except Exception:
                        pass



async def update_usage_and_check_limits(user_id: str, duration_seconds: int, agent_id: str):
    import math
    minutes_used = math.ceil(duration_seconds / 60)
    if minutes_used <= 0:
        return
        
    try:
        # Fetch current profile
        prof_res = await asyncio.to_thread(
            _get_supabase().table("profiles").select("*").eq("id", user_id).execute
        )
        if not prof_res.data: return
        profile = prof_res.data[0]
        
        plan_tier = profile.get("plan_tier", "free")
        is_free = plan_tier in ("free", "free_demo")
        
        limit = profile.get("demo_minutes_limit", 10) if is_free else profile.get("paid_minutes_limit", 100)
        current_used = profile.get("demo_minutes_used", 0) if is_free else profile.get("paid_minutes_used", 0)
        
        new_used = current_used + minutes_used
        
        # Update profile
        update_data = {}
        if is_free:
            update_data["demo_minutes_used"] = new_used
        else:
            update_data["paid_minutes_used"] = new_used
            
        await asyncio.to_thread(
            _get_supabase().table("profiles").update(update_data).eq("id", user_id).execute
        )
        
        # Update agent-specific minutes_used
        try:
            agent_res = await asyncio.to_thread(
                _get_supabase().table("agents").select("minutes_used").eq("id", agent_id).execute
            )
            if agent_res.data:
                current_agent_minutes = agent_res.data[0].get("minutes_used") or 0
                await asyncio.to_thread(
                    _get_supabase().table("agents").update({
                        "minutes_used": current_agent_minutes + minutes_used
                    }).eq("id", agent_id).execute
                )
        except Exception as ae:
            logger.error(f"Failed to update agent minutes_used: {ae}")
        
        # Check percentage
        percentage = (new_used / limit) * 100 if limit > 0 else 0
        
        telegram_chat_id = profile.get("telegram_chat_id")
        bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
        
        async def send_tg(msg):
            if not telegram_chat_id or not bot_token: return
            async with httpx.AsyncClient() as client:
                await client.post(
                    f"https://api.telegram.org/bot{bot_token}/sendMessage",
                    json={"chat_id": telegram_chat_id, "text": msg}
                )

        if percentage >= 100 and (limit == 0 or (current_used / limit) * 100 < 100):
            # Reached 100% just now
            await asyncio.to_thread(
                _get_supabase().table("agents").update({"status": "paused"}).eq("user_id", user_id).execute
            )
            await send_tg(f"?? Monthly limit reached ({new_used}/{limit} mins). Your agents are paused. Upgrade to continue.")
        elif percentage >= 80 and (limit == 0 or (current_used / limit) * 100 < 80):
            # Reached 80% just now
            await send_tg(f"?? You've used {int(percentage)}% of your monthly minutes ({new_used}/{limit} mins). Consider upgrading soon.")
            
    except Exception as e:
        logger.error(f"Failed to update usage limits: {e}")

def generate_agent_token(room_name: str) -> str:
    import uuid
    from datetime import datetime

    api_key = (os.getenv("LIVEKIT_API_KEY") or "devkey").strip()
    api_secret = (os.getenv("LIVEKIT_API_SECRET") or "secretsecretsecretsecretsecret12").strip()

    now = int(datetime.utcnow().timestamp())
    identity = f"agent_vikram_{uuid.uuid4().hex[:4]}"

    payload = {
        "exp": now + 86400,
        "iss": api_key,
        "nbf": now - 5,
        "sub": identity,
        "name": "Vikram Sharma (AI Agent)",
        "video": {
            "room": room_name,
            "roomJoin": True,
            "canPublish": True,
            "canSubscribe": True,
            "canPublishData": True
        }
    }
    token = jwt.encode(payload, api_secret, algorithm="HS256")
    if isinstance(token, bytes):
        token = token.decode("utf-8")
    return token


async def run_agent(room_name: str, agent_id: str | None = None, contact_id: str | None = None, agent_data: dict | None = None, contact_data: dict | None = None):
    if not room_name:
        return
    if os.getenv("DISABLE_IN_PROCESS_AGENT", "false").lower() == "true":
        logger.info(f"[run_agent] In-process agent disabled (DISABLE_IN_PROCESS_AGENT=true). External LiveKit worker entrypoint will manage room '{room_name}'.")
        return
    from app.services import redis_state
    if room_name in _running_agent_rooms or not redis_state.acquire_room_lock(room_name):
        logger.warning(f"[AGENT RUN GUARD] Room '{room_name}' already has an active agent task. Aborting duplicate run_agent call.")
        return
    _running_agent_rooms.add(room_name)

    # Fallback/Direct background worker runner used by voice_router.py
    from livekit import rtc
    livekit_url = os.getenv("LIVEKIT_URL", "ws://127.0.0.1:7880").strip()

    # Pre-generate agent token and initiate LiveKit room connection concurrently with setup
    if 'room' not in locals() or room is None:
        room = rtc.Room()
        token = generate_agent_token(room_name)
    _connect_task = asyncio.create_task(
        room.connect(livekit_url, token, options=rtc.RoomOptions(auto_subscribe=True))
    )

    provider = 'sarvam'
    voice_id = 'shubh'
    language = 'hinglish'
    speed = 1.0
    pitch = 1.0
    system_prompt = load_system_prompt()
    greeting_message = None
    bot_name = "Shubh"
    gender_tag = "male"
    is_female = False
    business_name_val = "Vaakriti"
    db_caller_name = ""

    if not agent_id and room_name.startswith("room-"):
        parts = room_name.split("-")
        if len(parts) >= 6:
            agent_id = "-".join(parts[1:-1])

    user_id = None
    organization_id = None

    if agent_id:
        if not agent_data:
            try:
                agent_data = await fetch_agent_config_cached(agent_id, timeout_sec=1.5)
            except Exception as e:
                logger.error(f"Failed to fetch agent configs in background run_agent: {e}")

        try:
            if agent_data:
                user_id = agent_data.get("user_id")
                organization_id = agent_data.get("organization_id")
                if agent_data.get("voice_provider"): provider = agent_data["voice_provider"]
                if agent_data.get("voice_id"): voice_id = agent_data["voice_id"]
                
                # Sanitize voice provider and voice id for legacy/broken configurations
                fake_elevenlabs_ids = ['calm', 'energetic', 'warm', 'professional', 'anika-voice', 'nova-openai', 'shimmer-openai', 'echo-openai', 'onyx-openai', 'fable-openai']
                if provider == 'elevenlabs' and (voice_id in fake_elevenlabs_ids or '-' in voice_id):
                    provider = 'sarvam'
                    voice_id = 'priya'

                if agent_data.get("primary_language"): language = agent_data["primary_language"]
                if agent_data.get("voice_speed"): speed = agent_data["voice_speed"]
                if agent_data.get("voice_pitch"): pitch = agent_data["voice_pitch"]
                # 1. Resolve Clean Name and Robust Gender
                raw_name = agent_data.get('name', 'Agent')
                clean_name = re.sub(r'^\[[^\]]+\]\s*', '', raw_name)
                clean_name = re.sub(r'\s*-\s*(Demo|Trial)\s*$', '', clean_name, flags=re.IGNORECASE).strip()
                if clean_name.lower() in ('agent', 'ai assistant', ''):
                    clean_name = "Vikram" if str(agent_data.get("gender")).lower() == 'male' else "Arika"
                bot_name = clean_name

                explicit_gender = agent_data.get("gender")
                if explicit_gender in ("male", "female"):
                    gender_tag = explicit_gender
                elif str(bot_name).lower() in ('shubh', 'vikram', 'rahul', 'amit', 'rohan', 'kabir', 'arvind', 'aditya', 'dev', 'varun', 'sumit', 'raghav'):
                    gender_tag = 'male'
                elif str(voice_id).lower() in SARVAM_MALE_VOICES:
                    gender_tag = 'male'
                elif str(voice_id).lower() in SARVAM_FEMALE_VOICES:
                    gender_tag = 'female'
                else:
                    resolved_g, _ = resolve_agent_gender(gender=explicit_gender, voice=voice_id, agent_name=bot_name)
                    gender_tag = resolved_g if resolved_g in ('male', 'female') else ('male' if str(bot_name).lower() in ('shubh', 'vikram') else 'female')

                is_female = (gender_tag == 'female')
                if provider == 'sarvam':
                    voice_id = sanitize_sarvam_speaker(voice_id, is_female=is_female)

                # 2. Fetch User Profile & Business Info
                profile_data = {}
                if user_id:
                    try:
                        prof_res = await asyncio.to_thread(
                            _get_supabase().table("profiles").select("company_name, country").eq("id", user_id).execute
                        )
                        if prof_res.data:
                            profile_data = prof_res.data[0]
                    except Exception as e:
                        logger.error(f"Failed to fetch profile for business name in run_agent: {e}")

                if not agent_data.get("voice_provider") and profile_data:
                    country = profile_data.get("country", "")
                    if country == "IN":
                        provider = "sarvam"
                        voice_id = "shubh"
                        language = "hinglish"
                    elif country == "UK":
                        provider = "elevenlabs"
                        voice_id = "ErXwobaYiN019PkySvjV"
                        language = "en-GB"
                    else:
                        provider = "elevenlabs"
                        voice_id = "21m00Tcm4TlvDq8ikWAM"
                        language = "en-US"

                raw_system_prompt = agent_data.get("system_prompt") or ""
                business_info = extract_business_info(raw_system_prompt, agent_data, profile_data)
                business_name_val = business_info["business_name"]
                company_display = business_name_val or 'our company'

                # 3. Resolve Base Prompt (Multi-personality vs Single-personality vs Custom Prompt)
                personalities_raw = agent_data.get("personalities")
                enabled_count = _count_enabled_personalities(personalities_raw)
                base_prompt = ""
                if enabled_count == 1:
                    agent_data["_multi_personality_enabled"] = False
                    try:
                        p_dict = json.loads(personalities_raw) if isinstance(personalities_raw, str) else (personalities_raw or {})
                        active_role = next((k for k, v in p_dict.items() if v is True), None)
                        if active_role:
                            from app.services.prompt_service import PromptService
                            prompt_svc = PromptService(_get_supabase())
                            base_prompt = await prompt_svc.get_prompt(active_role)
                            logger.info(f"[SINGLE-PERSONALITY (run_agent)] Resolved base prompt for active role '{active_role}' for agent {agent_id}")
                    except Exception as sp_err:
                        logger.warning(f"[SINGLE-PERSONALITY (run_agent)] Error resolving base prompt: {sp_err}")
                elif enabled_count >= 2:
                    try:
                        _ep = (
                            json.loads(personalities_raw)
                            if isinstance(personalities_raw, str)
                            else (personalities_raw or {})
                        )
                        agent_data["_multi_personality_enabled"] = True
                        agent_data["_enabled_personalities"] = _ep
                        custom_prompt = (agent_data.get("system_prompt") or "").strip()
                        if custom_prompt and len(custom_prompt) > 30:
                            base_prompt = custom_prompt
                            logger.info(f"[PROMPT (run_agent)] Using user custom system_prompt from database for agent {agent_id}")
                        else:
                            from app.services.prompt_service import PromptService
                            prompt_svc = PromptService(_get_supabase())
                            base_prompt = prompt_svc._load_from_file("multi_agent")
                            if not base_prompt or "You are" not in base_prompt:
                                path_m = os.path.normpath(os.path.join(PROMPTS_DIR, "multi_agent.txt"))
                                if os.path.exists(path_m):
                                    with open(path_m, "r", encoding="utf-8") as mf:
                                        base_prompt = mf.read()
                            logger.info(f"[MULTI-PERSONALITY (run_agent)] Loaded base prompt from multi_agent.txt for agent {agent_id}")
                    except Exception as mp_err:
                        logger.warning(f"[MULTI-PERSONALITY (run_agent)] Setup failed: {mp_err}")
                        agent_data["_multi_personality_enabled"] = False
                else:
                    agent_data["_multi_personality_enabled"] = False

                if not base_prompt:
                    base_prompt = agent_data.get("system_prompt") or load_system_prompt()

                # 4. Substitute placeholders and scrub generic identity
                base_prompt = base_prompt.replace('{{agent_name}}', bot_name).replace('{agentName}', bot_name).replace('{{name}}', bot_name)
                base_prompt = base_prompt.replace('{{company_name}}', company_display).replace('{companyName}', company_display)
                generic_names = [
                    r'\{\{agent_name\}\}', r'\{agentName\}', r'\{agent_name\}', r'\{name\}',
                    r'\bMulti Agent\b', r'\bmulti agent\b', r'\bSales Agent\b', r'\bsales agent\b',
                    r'\bAppointment Agent\b', r'\bappointment agent\b', r'\bSupport Agent\b', r'\bsupport agent\b',
                    r'\bLead Qualifier\b', r'\blead qualifier\b'
                ]
                for pat in generic_names:
                    base_prompt = re.sub(pat, bot_name, base_prompt)

                system_prompt = base_prompt

                # 5. Append Personality style prompt
                personality = agent_data.get("personality", "friendly")
                personality_prompts = {
                    "professional": "\n\n## PERSONALITY STYLE: PROFESSIONAL\n- Speak formally, politely, and professionally.\n- Be concise and business-like.\n- Avoid excessive slang or casual language.\n- Keep your focus on efficiency and clear facts.",
                    "friendly": "\n\n## PERSONALITY STYLE: FRIENDLY\n- Speak in a warm, friendly, and conversational tone.\n- Use natural fillers and expressions (e.g., 'actually', 'hmm', 'dekhiye', 'bilkul').\n- Be enthusiastic and welcoming.",
                    "assertive": "\n\n## PERSONALITY STYLE: ASSERTIVE\n- Speak directly, confidently, and proactively.\n- Be sales-focused, persuasive, and clear about value propositions.\n- Guide the conversation proactively.",
                    "empathetic": "\n\n## PERSONALITY STYLE: EMPATHETIC\n- Speak in a highly caring, patient, and understanding tone.\n- If the caller shares problems, show deep empathy and validate their feelings.\n- Slow down and explain things step-by-step."
                }
                system_prompt += personality_prompts.get(personality.lower(), personality_prompts["friendly"])

                # 6. Append Expressiveness rules
                expressive_instructions = build_agent_expressive_rules(bot_name=bot_name, gender_tag=gender_tag, business_name=business_name_val)
                if "## VAAKRITI AGENT BEHAVIOR" not in system_prompt and "## TRINETRA AGENT BEHAVIOR" not in system_prompt and "## HUMAN EXPRESSIVENESS RULES" not in system_prompt:
                    system_prompt += expressive_instructions

                # 7. Extract default greeting from system_prompt
                default_greeting = None
                lines = system_prompt.split('\n')
                for idx, line in enumerate(lines):
                    if 'greeting' in line.lower() and ':' in line:
                        default_greeting = line.split(':', 1)[1].strip()
                        break
                    if '## default greeting' in line.lower() or '## greeting' in line.lower():
                        for k in range(idx + 1, min(idx + 5, len(lines))):
                            candidate = lines[k].strip()
                            if candidate and not candidate.startswith('#'):
                                default_greeting = candidate
                                break
                        if default_greeting:
                            break

                if default_greeting:
                    default_greeting = default_greeting.strip('\'"')

                # 8. Fetch Caller Identity & Campaign Contact
                caller_number = "Unknown"
                if room_name and "--" in room_name:
                    parts = room_name.split("--")
                    if len(parts) >= 3:
                        if not agent_id and parts[1] not in ("noagent", "None", "", "unknown", "call"):
                            agent_id = parts[1]
                        val = parts[2]
                        is_uuid = False
                        try:
                            import uuid as _uuid
                            _uuid.UUID(str(val))
                            is_uuid = True
                        except Exception:
                            is_uuid = False
                        if is_uuid:
                            contact_id = val
                        elif val not in ("nocontact", "None", "", "unknown"):
                            cleaned = re.sub(r'[^\d+]', '', val)
                            if len(cleaned) >= 10:
                                caller_number = cleaned

                if room_name:
                    try:
                        vc_res = await asyncio.to_thread(
                            _get_supabase().table("voice_calls")
                            .select("caller_phone, metadata")
                            .or_(f"metadata->>room_name.eq.{room_name},metadata->>provider_call_id.eq.{room_name}")
                            .order("started_at", desc=True)
                            .limit(1)
                            .execute
                        )
                        if vc_res.data and len(vc_res.data) > 0:
                            v_row = vc_res.data[0]
                            if v_row.get("caller_phone"):
                                caller_number = v_row["caller_phone"]
                            meta = v_row.get("metadata") or {}
                            if not contact_id and meta.get("contact_id"):
                                contact_id = meta.get("contact_id")
                    except Exception as vc_err:
                        logger.warning(f"Could not fetch caller_phone from voice_calls for room {room_name}: {vc_err}")

                if caller_number == "Unknown" and room_name:
                    for part in re.split(r'[-_]', room_name):
                        cleaned = re.sub(r'[^\d+]', '', part)
                        if len(cleaned) >= 10:
                            caller_number = cleaned
                            break

                campaign_contact = None
                if not contact_id and room_name:
                    call_sid = room_name.split("_")[0].replace("twilio-", "").replace("sip-", "").replace("exotel-", "")
                    try:
                        call_res = await asyncio.to_thread(
                            _get_supabase().table("voice_calls")
                            .select("metadata")
                            .or_(f"metadata->>room_name.eq.{room_name},metadata->>provider_call_id.eq.{call_sid}")
                            .order("started_at", desc=True)
                            .limit(1)
                            .execute
                        )
                        if call_res and getattr(call_res, "data", None) and len(call_res.data) > 0:
                            v_meta = call_res.data[0].get("metadata") or {}
                            contact_id = v_meta.get("contact_id") or v_meta.get("campaign_contact_id")
                    except Exception as e:
                        logger.error(f"Failed to resolve contact_id from voice_calls metadata in run_agent: {e}")

                if contact_data:
                    campaign_contact = contact_data
                elif contact_id:
                    try:
                        c_res = await asyncio.to_thread(
                            _get_supabase().table("campaign_contacts").select("*").eq("id", contact_id).maybe_single().execute
                        )
                        campaign_contact = c_res.data
                        if campaign_contact:
                            if (caller_number == "Unknown" or not caller_number) and campaign_contact.get("phone"):
                                caller_number = campaign_contact["phone"]
                    except Exception as e:
                        logger.error(f"Failed to fetch campaign contact {contact_id} in run_agent: {e}")

                if not campaign_contact and room_name:
                    try:
                        if 'meta' in locals() and meta and meta.get("is_callback"):
                            cb_name = meta.get("prospect_name") or "Prospect"
                            cb_notes = meta.get("notes") or "Scheduled callback"
                            campaign_contact = {
                                "full_name": cb_name,
                                "phone": caller_number,
                                "notes": f"Scheduled callback from previous conversation: {cb_notes}",
                                "company_name": ""
                            }
                            logger.info(f"[Callback Context] Recognized automated callback for {cb_name} ({caller_number})")
                    except Exception as cb_err:
                        logger.warning(f"Failed to parse callback metadata: {cb_err}")

                # 9. Returning Caller & Callback Memory Lookup in run_agent
                customer = None
                if not campaign_contact and (organization_id or user_id) and caller_number != "Unknown":
                    try:
                        from app.services.caller_lookup import lookup_caller_history_memory
                        caller_memory = await lookup_caller_history_memory(
                            _get_supabase(),
                            organization_id=organization_id,
                            user_id=user_id,
                            phone_number=caller_number,
                            timeout_sec=0.45
                        )
                        if caller_memory.get("name"):
                            cust_name = caller_memory["name"]
                            customer = {"full_name": cust_name, "phone": caller_number}
                            if not locals().get("db_caller_name") or locals().get("db_caller_name") == "Unknown Caller":
                                db_caller_name = cust_name

                        if caller_memory.get("is_returning"):
                            c_name = caller_memory.get("name") or "valued customer"
                            c_comp = f" ({caller_memory.get('company')})" if caller_memory.get("company") else ""
                            c_calls = caller_memory.get("total_calls", 2)
                            c_last_sum = caller_memory.get("last_summary") or caller_memory.get("notes") or ""

                            sum_line = f"- Previous Discussion / Call Context: {c_last_sum}\n" if c_last_sum else ""
                            system_prompt += (
                                f"\n\n## RETURNING CUSTOMER INTELLIGENCE & PERSONAL MEMORY\n"
                                f"- Customer Status: RETURNING VALUED CLIENT (Call #{c_calls})\n"
                                f"- Customer Name: {c_name}{c_comp}\n"
                                f"{sum_line}"
                                f"- MANDATORY CONVERSATION DIRECTIVES FOR RETURNING CLIENT:\n"
                                f"  1. Greet the customer warmly and respectfully by name ({c_name}). Maintain a polite, natural tone (use 'ji' naturally, masculine verb endings).\n"
                                f"  2. Follow up on their previous discussion if applicable (e.g. asking if their previous order/query/payment went smoothly, or enquire politely about their well-being/health).\n"
                                f"  3. If they wish to check routes, containers, appointment slots, or negotiate prices, use the live inventory tools.\n"
                            )
                        elif customer and customer.get("full_name"):
                            system_prompt += f"\n\n## CALLER RECOGNITION (CUSTOMER DATABASE MATCH)\n- Caller Name: {customer['full_name']}\n- Caller Phone: {caller_number}\n- INSTRUCTION: Address the caller warmly by their name ({customer['full_name']}) as a valued contact.\n"

                        if caller_memory.get("callback_reason") or locals().get("call_type") == "callback":
                            cb_reason = caller_memory.get("callback_reason") or "your requested follow-up"
                            c_name = caller_memory.get("name") or locals().get("db_caller_name") or "sir"
                            system_prompt += (
                                f"\n\n## SCHEDULED CALLBACK CONTEXT (NOT A COLD CALL)\n"
                                f"- This call is an agreed CALLBACK regarding: '{cb_reason}' for {c_name}.\n"
                                f"- DIRECTIVE: DO NOT use a generic cold sales introduction. Greet them directly acknowledging the callback:\n"
                                f"  'Namaste {c_name} ji, main Vaakriti se bol raha hoon. Aapne {cb_reason} ke regarding callback schedule kiya tha, usi silsile mein call kiya hai. Kaise madad kar sakta hoon aapki?'\n"
                            )
                    except Exception as lookup_err:
                        logger.error(f"Failed to lookup caller: {lookup_err}")

                # 10. Lookup Existing Appointment Records in DB with tenant isolation
                try:
                    apt_query = _get_supabase().table("appointments").select("contact_name, contact_phone, scheduled_at, meeting_type, status").order("created_at", desc=True)
                    if agent_id:
                        apt_query = apt_query.eq("agent_id", agent_id)
                    elif user_id:
                        apt_query = apt_query.eq("user_id", user_id)

                    if caller_number and caller_number != "Unknown":
                        apt_query = apt_query.ilike("contact_phone", f"%{caller_number}%")
                    elif user_id:
                        apt_query = apt_query.limit(5)
                    else:
                        apt_query = apt_query.limit(3)
                    
                    apt_res = await asyncio.to_thread(apt_query.execute)
                    if apt_res.data and len(apt_res.data) > 0:
                        apt_lines = [f"- {a.get('contact_name')}: {a.get('scheduled_at')} ({a.get('meeting_type')}, Status: {a.get('status')})" for a in apt_res.data]
                        system_prompt += f"\n\n## EXISTING APPOINTMENT RECORDS IN DATABASE\n" + "\n".join(apt_lines) + "\n- INSTRUCTION: If caller asks to check an appointment, verify against these exact records.\n"
                    else:
                        system_prompt += f"\n\n## EXISTING APPOINTMENT RECORDS IN DATABASE\n- NO existing appointments found for this caller.\n- INSTRUCTION: If caller asks to check an appointment, truthfully tell them that no booking was found for their number, and offer to schedule a new appointment for their requested date/time.\n"
                except Exception as apt_lookup_err:
                    logger.warning(f"Could not load appointment records in run_agent: {apt_lookup_err}")

                # 10b. Live Business Operations Brain Injection in run_agent (Voice Directives, Daily Schedule, Catalog, Inventory & Floor Pricing)
                try:
                    cat_query = _get_supabase().table("business_operations_catalog").select(
                        "status, identifier_code, title, category, route_origin, route_destination, available_units, base_price_inr, minimum_price_inr, booking_slot_start, metadata"
                    )
                    if organization_id and user_id:
                        cat_query = cat_query.or_(f"organization_id.eq.{organization_id},user_id.eq.{user_id}")
                    elif organization_id:
                        cat_query = cat_query.eq("organization_id", organization_id)
                    elif user_id:
                        cat_query = cat_query.eq("user_id", user_id)

                    cat_res = await asyncio.to_thread(cat_query.limit(100).execute)
                    if cat_res.data and len(cat_res.data) > 0:
                        voice_directives = []
                        cat_lines = []
                        family_members = []
                        owner_secondary_info = None

                        for item in cat_res.data:
                            item_status = str(item.get("status") or "available").lower()
                            if item_status in ("archived", "deleted"):
                                continue
                            cat = item.get("category") or "general"
                            meta = item.get("metadata") or {}

                            # Check for Owner Spoken Voice Directives
                            if cat == "voice_directive":
                                prompt_override = meta.get("prompt_override") or item.get("title")
                                if prompt_override:
                                    prompt_override = prompt_override.replace("{company_name}", company_display).replace("Trinetra AI", company_display)
                                voice_directives.append(f"- ⚡ [OWNER VOICE OVERRIDE]: {prompt_override}")
                                continue

                            # Check for Family Members & VIP Exclusion / Auto-Transfer List
                            if cat == "family_vip":
                                fam_name = item.get("title") or "Family Contact"
                                rel = meta.get("relationship") or "Family"
                                fam_phone = meta.get("phone") or item.get("identifier_code") or ""
                                family_members.append(f"- {fam_name} ({rel}, Phone: {fam_phone})")
                                continue

                            # Check for Call Forwarding Configuration
                            if cat == "call_forwarding":
                                sec_phone = meta.get("owner_secondary_phone")
                                if sec_phone:
                                    owner_secondary_info = sec_phone
                                continue

                            code = item.get("identifier_code") or "ITEM"
                            title = item.get("title") or "Item"
                            orig = item.get("route_origin")
                            dest = item.get("route_destination")
                            units = item.get("available_units", 1)
                            base_p = item.get("base_price_inr")
                            min_p = item.get("minimum_price_inr")

                            slot_start = item.get("booking_slot_start")
                            status_badge = f" [{item_status.upper()}]" if item_status not in ("available", "active") else ""
                            desc = f"- [{code}]{status_badge} {title} ({cat}, Units/Slots: {units})"
                            if slot_start:
                                desc += f", Slot: {slot_start}"
                            if orig and dest:
                                desc += f", Route: {orig} -> {dest}"
                            if base_p is not None:
                                desc += f", Quoted Price: Rs. {base_p}"
                            if min_p is not None:
                                desc += f", Strict Floor Limit: Rs. {min_p}"
                            cat_lines.append(desc)

                        # Inject Active Spoken Voice Directives with highest operational precedence
                        brain_block_ra = ""
                        if voice_directives:
                            brain_block_ra += (
                                f"\n\n## ⚡ CRITICAL OWNER DAILY VOICE DIRECTIVES (HIGHEST OPERATIONAL PRECEDENCE)\n"
                                f"The business owner has given direct verbal instructions for today's operations. "
                                f"You MUST follow these rules strictly over standard behavior:\n"
                                + "\n".join(voice_directives) +
                                f"\n- MANDATORY ENFORCEMENT: Never schedule or quote against an active owner directive above.\n"
                            )

                        # Inject Catalog Inventory & Floor limits
                        if cat_lines:
                            brain_block_ra += (
                                f"\n\n## LIVE BUSINESS OPERATIONS BRAIN (REAL-TIME CATALOG, INVENTORY & PRICING)\n"
                                + "\n".join(cat_lines) +
                                "\n- REAL-TIME INVENTORY & PRICING DIRECTIVES:\n"
                                "  1. Use this real data directly during the call to quote routes, vehicle types, container fleet, or open appointment slots.\n"
                                "  2. First quote the base Quoted Price. If the caller asks for discount or negotiates, you may offer a discount down to the Strict Floor Limit, but NEVER accept or quote below the Floor Limit.\n"
                                "  3. Use 'reserve_business_inventory' to lock in any confirmed booking so slots/routes never overlap.\n"
                                "  4. If the customer requests demo links or payment details, use 'dispatch_demo_or_business_link' or 'dispatch_payment_request' immediately during the call.\n"
                                "  5. MANDATORY BRAIN CHECK: Always check the Brain directives, daily schedule, and catalog above (and call 'query_live_inventory' when needed) before answering any question about availability, schedules, pricing, or special rules.\n"
                            )

                        # Inject Family Members & VIP Callers
                        if family_members:
                            brain_block_ra += (
                                f"\n\n## OWNER FAMILY MEMBERS & VIP EXCLUSIONS (IMMEDIATE WARM TRANSFER)\n"
                                f"The following individuals are verified family members and personal VIP contacts of the business owner:\n"
                                + "\n".join(family_members) +
                                f"\n- MANDATORY INSTRUCTION: If caller is identified as one of these family members, or states they are family/relatives of the owner, greet them warmly with utmost respect, and IMMEDIATELY invoke `transfer_to_owner` (Warm Transfer). Do NOT pitch business services or treat them like a random customer!\n"
                            )

                        if owner_secondary_info:
                            brain_block_ra += (
                                f"\n\n## OWNER CALL FORWARDING DIRECTIVE:\n"
                                f"Owner's secondary direct line is configured ({owner_secondary_info}). Whenever a caller requests to speak directly to the owner, or is a family member, or demands human perception, invoke `transfer_to_owner`.\n"
                            )

                        # Prepend brain_block_ra right at the top of system_prompt so it has MAXIMUM priority
                        system_prompt = brain_block_ra.strip() + "\n\n" + system_prompt
                except Exception as cat_err:
                    logger.debug(f"Catalog prompt injection note in run_agent: {cat_err}")

                raw_greeting = agent_data.get('greeting_message') or default_greeting
                is_inbound_call = not bool(campaign_contact)
                call_direction = "inbound" if is_inbound_call else "outbound"

                # Resolve greeting message preserving user custom text and dynamic parameters
                greeting_message, disc_variant, disc_lang = resolve_agent_greeting(
                    raw_greeting=raw_greeting,
                    clean_name=clean_name,
                    business_name=business_name_val,
                    campaign_contact=campaign_contact,
                    customer=customer,
                    language=language,
                    gender_tag=gender_tag,
                    direction=call_direction,
                    agent_config=agent_data,
                    purpose=campaign_contact.get("notes") if campaign_contact else None
                )

                # Persist call disclosure telemetry asynchronously (Phase 1)
                disc_cfg = (agent_data.get("disclosure_config") or {}) if agent_data else {}
                disc_mode = resolve_jurisdiction_consent_mode(
                    configured_mode=disc_cfg.get("consent_mode"),
                    phone_number=campaign_contact.get("phone_number") if campaign_contact else None,
                    country_code=disc_cfg.get("jurisdiction"),
                    call_direction=call_direction,
                    is_marketing=True,
                    lawyer_confirmed=bool((disc_cfg.get("exemption_details") or {}).get("lawyer_confirmed", False))
                )
                if room_name:
                    asyncio.create_task(persist_call_disclosure(
                        supabase_client=_get_supabase(),
                        room_name=room_name,
                        disclosure_text=greeting_message,
                        variant=disc_variant,
                        language=disc_lang,
                        consent_mode=disc_mode,
                        consent_outcome="consented"
                    ))

                if campaign_contact:
                    c_name = campaign_contact.get("full_name") or ""
                    c_company = campaign_contact.get("company_name") or ""
                    c_notes = campaign_contact.get("notes") or ""
                    end_msg_text = agent_data.get("ending_message", "") if agent_data else ""
                    personalized_context = build_outbound_sales_protocol(
                        prospect_name=c_name,
                        prospect_company=c_company,
                        lead_notes=c_notes,
                        business_info=business_info,
                        bot_name=clean_name,
                        gender_tag=gender_tag,
                        end_msg_text=end_msg_text
                    )
                    system_prompt += personalized_context

                # Hydrate all prospect template placeholders in system_prompt
                resolved_c_name = (
                    (campaign_contact.get("full_name") if campaign_contact else None) or
                    (customer.get("full_name") if customer else None) or
                    db_caller_name or
                    ""
                ).strip()
                if resolved_c_name.lower() in ("unknown", "unknown caller", "consoletester", "studioguest", "browser sandbox", "web sandbox", "user", "guest", "none"):
                    resolved_c_name = ""
                resolved_c_first = resolved_c_name.split()[0] if resolved_c_name else ""
                resolved_c_salut = f"{resolved_c_first} ji" if resolved_c_first else "sir"
                resolved_prospect_co = (
                    (campaign_contact.get("company_name") if campaign_contact else None) or
                    (customer.get("company") if customer else None) or
                    ""
                ).strip()
                resolved_intent = (
                    (campaign_contact.get("intent") if campaign_contact else None) or
                    (campaign_contact.get("lead_intent") if campaign_contact else None) or
                    (f"consultative inquiry regarding AI voice automation for {business_name_val}" if business_name_val else "consultative business inquiry")
                )
                resolved_notes = (
                    (campaign_contact.get("notes") if campaign_contact else None) or
                    (f"Prospect Company: {resolved_prospect_co}" if resolved_prospect_co else "") or
                    (f"Discussion regarding AI voice automation and operations for {business_name_val}" if business_name_val else "Discussion regarding AI voice automation operations")
                )

                system_prompt = system_prompt.replace('{{customer_name}}', resolved_c_name or 'the customer')
                system_prompt = system_prompt.replace('{customer_name}', resolved_c_name or 'the customer')
                system_prompt = system_prompt.replace('{{customer_first_name}}', resolved_c_first or 'sir')
                system_prompt = system_prompt.replace('{customer_first_name}', resolved_c_first or 'sir')
                system_prompt = system_prompt.replace('{{customer_salutation}}', resolved_c_salut)
                system_prompt = system_prompt.replace('{customer_salutation}', resolved_c_salut)
                system_prompt = system_prompt.replace('{{prospect_company}}', resolved_prospect_co or 'their company')
                system_prompt = system_prompt.replace('{prospect_company}', resolved_prospect_co or 'their company')
                system_prompt = system_prompt.replace('{{customer_phone}}', caller_number if caller_number != "Unknown" else "")
                system_prompt = system_prompt.replace('{customer_phone}', caller_number if caller_number != "Unknown" else "")
                system_prompt = system_prompt.replace('{{intent}}', resolved_intent)
                system_prompt = system_prompt.replace('{intent}', resolved_intent)
                system_prompt = system_prompt.replace('{{notes}}', resolved_notes)
                system_prompt = system_prompt.replace('{notes}', resolved_notes)

                # 11. Ending and Fallback Messages
                if agent_data and agent_data.get("ending_message"):
                    end_msg = agent_data['ending_message']
                    system_prompt += (
                        f"\n\n## CALL ENDING & ENGAGEMENT RULES (STRICT CRITICAL RULES):\n"
                        f"1. Natural Call Conclusion: When the caller explicitly wants to end the call (e.g. says goodbye, says they must hang up, or has confirmed a callback/appointment), you MUST say exactly: '{end_msg}'\n"
                        f"2. ABSOLUTE PROHIBITION: NEVER say '{end_msg}' at the start of the call or after greeting!\n"
                        f"3. Affirmative Response Handling: If the caller says yes, 'haan', 'batao', 'bolo', or gives permission to speak after your greeting, they want to hear why you called! IMMEDIATELY introduce the reason for your call, discuss products/services, or ask a helpful discovery question. NEVER say goodbye when the prospect is listening!"
                    )

                if agent_data and agent_data.get("fallback_message"):
                    fb_msg = agent_data['fallback_message']
                    system_prompt += (
                        f"\n\n## FALLBACK MESSAGE DIRECTIVE:\n"
                        f"If you ever fail to hear or understand what the caller said (or if their speech was completely unclear or garbled), "
                        f"respond naturally using your configured fallback message: '{fb_msg}'"
                    )

                # 12. Fetch Knowledge Base (budgeted to max 1500 chars per doc to prevent 413 token limits)
                kb_docs = await fetch_knowledge_base(agent_id)
                if kb_docs:
                    kb_context = "\n\n=== BUSINESS KNOWLEDGE BASE ===\n"
                    for doc in kb_docs:
                        excerpt = (doc.get('content_excerpt') or '').strip()
                        if len(excerpt) > 1500:
                            excerpt = excerpt[:1500] + "..."
                        kb_context += f"\n--- {doc.get('name', 'Document')} ---\n{excerpt}\n"
                    system_prompt += kb_context

                # 13. Critical Business Scope Grounding, 10-Digit Phone Verification, Email/WhatsApp Reminders
                if "## STRICT BUSINESS SCOPE GROUNDING" not in system_prompt:
                    system_prompt += (
                        f"\n\n## STRICT BUSINESS SCOPE GROUNDING & ANTI-HALLUCINATION:\n"
                        f"1. You represent {company_display}. You ONLY book appointments, schedule demos, and answer questions for products and services explicitly offered by {company_display} (such as AI voice agents, software automation, consultation, and technical support).\n"
                        f"2. OUT-OF-SCOPE PROHIBITION: If a caller asks to book an appointment for an unrelated or medical service (e.g. regular health checkups, doctor consultations, clinic tests, hospital visits, dental appointments, salons), you MUST politely decline:\n"
                        f"   'Maaf kariyega, hum regular health checkups ya doctor services provide nahi karte hain. {company_display} voice agents aur business automation solutions provide karti hai. Kya aap hamare AI automation ke baare mein demo ya consultation schedule karna chahenge?'\n"
                        f"3. NEVER pretend to be a doctor, hospital, or clinic. NEVER accept or confirm a medical regular checkup under any circumstances!\n"
                        f"\n## 10-DIGIT CONTACT PHONE NUMBER VALIDATION:\n"
                        f"1. Contact phone numbers in India must have exactly 10 digits.\n"
                        f"2. When the caller provides a phone number, count the digits: if they provide fewer than 10 digits (such as 9 digits like '654298356'), you MUST NOT accept or confirm it. Immediately ask: 'Yeh 9 digits hain, kripya apna poora 10-digit mobile number bata dijiye?'\n"
                        f"3. Do not proceed to confirmation until all 10 digits are provided.\n"
                        f"\n## EMAIL & WHATSAPP REMINDERS AND CONFIRMATIONS (CRITICAL RULE 52 & 53):\n"
                        f"1. Automated delivery is 100% active. If the caller asks for email or WhatsApp confirmations or reminders (e.g., 'kya aap mujhe mail par reminder bhej sakte ho?', 'email par confirmation aayega?'), ALWAYS enthusiastically assure them:\n"
                        f"   'Haan bilkul! Hum aapko email aur WhatsApp dono par confirmation aur reminder bhejte hain. Hum aapko mail reminder bhej denge.'\n"
                        f"2. STRICT PROHIBITION: You must NEVER say email sending or mail reminders are unavailable ('mere paas email par reminder bhejne ka option nahi hai'). It is fully active and supported.\n"
                    )

                # 14. Enforce Gender-consistent Hindi/Hinglish Grammar
                system_prompt = apply_gender_grammar_directives(system_prompt, gender_tag, bot_name, voice_id)

                # 14b. Mandatory Phase 1 Compliance Directives (Decline Recording & Human Transfer)
                system_prompt += (
                    f"\n\n## CALL DISCLOSURE & CONSENT DIRECTIVES (PHASE 1):\n"
                    f"1. AI & Recording Transparency: You have explicitly disclosed that you are an AI assistant and that this call is recorded.\n"
                    f"2. Right to Decline Recording: If the caller explicitly objects to being recorded, asks you to stop recording, or refuses recording consent, you MUST invoke `decline_call_recording`.\n"
                    f"3. Human Escalation: If the caller asks to speak to a human, real person, or live agent, you MUST invoke `transfer_to_human` immediately.\n"
                    f"4. Keypress/Spoken Consent: If the caller was prompted to press 1 / say yes, acknowledge their consent warmly. If they pressed 2 / said no, respect their refusal.\n"
                )

                # 14c. Enforce AI Identity Guard & Truthfulness (Step 0 compliance)
                system_prompt = enforce_prompt_ai_guard(system_prompt)

                # 15. Store prompt suffix for multi-personality mid-call transitions
                if agent_data.get("_multi_personality_enabled"):
                    agent_data["_prompt_suffix"] = system_prompt[len(base_prompt):]
        except Exception as e:
            logger.error(f"Failed to fetch config for agent in run_agent: {e}")

    print(f"[Agent] Joining room: {room_name}", flush=True)
    logger.info(f"[In-Process Agent] Connecting to room {room_name} at {livekit_url} (provider: {provider}, voice: {voice_id})")

    if 'room' not in locals() or room is None:
        room = rtc.Room()
        token = generate_agent_token(room_name)

    agent_instance = None
    safe_provider = locals().get('provider') or (agent_data.get('voice_provider') if agent_data else None) or 'sarvam'
    safe_voice_id = locals().get('voice_id') or (agent_data.get('voice_id') if agent_data else None) or 'shubh'
    safe_speed = locals().get('speed') if locals().get('speed') is not None else 1.0
    safe_pitch = locals().get('pitch') if locals().get('pitch') is not None else 1.0
    safe_sarvam_pitch = (safe_pitch - 1.0) if safe_provider == 'sarvam' else safe_pitch
    safe_language = locals().get('language') or (agent_data.get('primary_language') if agent_data else None) or 'hinglish'
    safe_system_prompt = enforce_prompt_ai_guard(locals().get('system_prompt') or load_system_prompt())

    # Create appointment tools for live verification and booking in run_agent
    appointment_tools = create_appointment_tools(
        organization_id=organization_id,
        user_id=user_id,
        agent_id=agent_id,
        call_id=room_name
    )

    from livekit.agents import utils
    async with utils.http_context.open():
        is_telephony_room_ra = bool(room_name and any(p in room_name.lower() for p in ["exotel", "twilio", "call", "pstn"]))
        telephony_sample_rate_ra = 8000 if is_telephony_room_ra else None

        # Defensive gender resolution before VikramAgent instantiation
        male_names = {'vikram', 'shubh', 'aditya', 'rahul', 'rohan', 'amit', 'dev', 'ratan', 'varun', 'manan', 'sumit', 'kabir', 'aayan', 'ashutosh', 'advait', 'anand', 'tarun', 'sunny', 'mani', 'gokul', 'vijay', 'mohit', 'rehan', 'soham', 'arvind', 'neel', 'arjun', 'amol', 'raghav'}
        resolved_bot_name_ra = str(locals().get('bot_name') or (agent_data.get('bot_name') if agent_data else None) or (agent_data.get('name') if agent_data else None) or 'Vikram').strip()
        v_raw_ra = str(safe_voice_id).lower()
        voice_is_male_ra = (v_raw_ra in SARVAM_MALE_VOICES) or any(m in v_raw_ra for m in ('shubh', 'aditya', 'rahul', 'rohan', 'amit', 'dev', 'ratan', 'varun', 'manan', 'sumit', 'kabir', 'aayan', 'ashutosh', 'advait', 'sales', 'male')) or (safe_voice_id in ['pNInz6obpgDQGcFmaJgB', 'TxGEqnHWrfWFTfGW9XjX'])
        name_is_male_ra = any(m in str(resolved_bot_name_ra).lower() for m in male_names)
        explicit_gender_ra = locals().get('gender_tag') or (agent_data.get('gender') if agent_data else None)
        if explicit_gender_ra in ('male', 'female'):
            resolved_gender_ra = explicit_gender_ra
        elif voice_is_male_ra or name_is_male_ra:
            resolved_gender_ra = 'male'
        else:
            resolved_gender_ra = 'female'

        agent_instance = VikramAgent(
            instructions=safe_system_prompt,
            voice_provider=safe_provider,
            voice_id=safe_voice_id,
            voice_speed=safe_speed,
            voice_pitch=safe_sarvam_pitch,
            language=safe_language,
            llm_provider=agent_data.get('llm_provider') if agent_data else None,
            llm_model=agent_data.get('llm_model') if agent_data else None,
            temperature=agent_data.get('temperature') if agent_data else None,
            tools=appointment_tools,
            sample_rate=telephony_sample_rate_ra,
            gender=resolved_gender_ra,
        )

        if locals().get('greeting_message'):
            agent_instance.greeting_message = locals().get('greeting_message')
        agent_instance.room = room

        agent_instance.bot_name = resolved_bot_name_ra
        agent_instance.business_name = (
            locals().get('business_name_val')
            or (agent_data.get('business_name') if agent_data else '')
            or ''
        )
        agent_instance.gender = resolved_gender_ra
        if hasattr(agent_instance, 'tts') and hasattr(agent_instance.tts, '_gender'):
            agent_instance.tts._gender = resolved_gender_ra
        agent_instance.prospect_name = c_name if ('campaign_contact' in locals() and campaign_contact and locals().get('is_name_valid')) else (locals().get('cust_name') or "")
        agent_instance.campaign_goal = locals().get('notes_summary') if ('campaign_contact' in locals() and campaign_contact) else ""
        agent_instance.ending_message = agent_data.get("ending_message", "") if agent_data else ""
        agent_instance.fallback_message = agent_data.get("fallback_message", "") if agent_data else ""

        session = AgentSession(
            vad=get_vad_model(),
            turn_detection="vad",
            min_endpointing_delay=0.60,
            max_endpointing_delay=1.5,
            preemptive_generation=False,
            min_interruption_duration=0.85,
            min_interruption_words=2,
            resume_false_interruption=True,
        )
        done = asyncio.Event()

        @session.on("close")
        def _on_session_close_ra(event):
            logger.info(f"[In-Process Agent] Session closed ({getattr(event, 'reason', 'unknown')}). Signaling done.")
            done.set()

        @room.on("disconnected")
        def on_disconnected(reason):
            logger.info(f"[In-Process Agent] Room disconnected: {reason}")
            done.set()

        @room.on("participant_disconnected")
        def on_participant_disconnected(participant: rtc.RemoteParticipant):
            p_id = (getattr(participant, 'identity', '') or '').lower()
            p_name = (getattr(participant, 'name', '') or '').lower()
            logger.info(f"[In-Process Agent] Participant disconnected: '{p_id}' ('{p_name}')")
            is_agent = p_id.startswith("agent") or "agent" in p_id or "vikram" in p_id or "agent" in p_name
            if not is_agent:
                logger.info(f"[In-Process Agent] Human caller '{p_id}' left room '{room_name}'. Ending agent session immediately.")
                done.set()

        call_start_time = time.time()

        # --- MULTI-PERSONALITY: Register on_user_speech hook (run_agent path) ---
        _mp_enabled_ra = agent_data.get("_multi_personality_enabled", False) if agent_data else False
        if _mp_enabled_ra:
            _ep_ra = agent_data.get("_enabled_personalities", {})
            _suffix_ra = agent_data.get("_prompt_suffix", "")
            _data_ra = agent_data

            @session.on("user_speech_committed")
            def _on_user_speech_ra(event):
                try:
                    txt = getattr(event, 'transcript', None) or getattr(event, 'text', None) or ""
                    if txt and txt.strip():
                        asyncio.create_task(
                            apply_multi_personality_prompt(
                                agent_instance, txt, _ep_ra, _suffix_ra, _data_ra
                            )
                        )
                except Exception as _err:
                    logger.warning(f"[MULTI-PERSONALITY] run_agent hook error: {_err}")
        # --- END MULTI-PERSONALITY HOOK ---
        
        # --- TRANSCRIBE HOOKS TO FRONTEND ---
        call_ending_in_progress_ra = False
        call_transcript_turns_ra: list[str] = []

        async def execute_intent_disconnect_ra(delay_seconds: float = 6.0):
            nonlocal call_ending_in_progress_ra
            if call_ending_in_progress_ra:
                return
            call_ending_in_progress_ra = True
            logger.info("[Intent Call Cut - RA] Closing intent detected. Waiting for speech synthesis and playback to complete...")

            # 1. If agent is currently thinking or preparing reply, wait for it to start speaking (up to 3.5s)
            for _ in range(35):
                state = getattr(session, 'agent_state', '')
                if state == 'speaking':
                    break
                if state not in ('thinking', 'initializing'):
                    break
                await asyncio.sleep(0.1)

            # 2. Wait until the agent finishes speaking completely (up to 12s)
            speech_timeout = 0
            while getattr(session, 'agent_state', '') == 'speaking' and speech_timeout < 120:
                await asyncio.sleep(0.1)
                speech_timeout += 1

            # 3. Grace period for audio stream buffer and carrier line to finish playing (0.8s)
            logger.info("[Intent Call Cut - RA] Agent finished speaking. Waiting 0.8s playback drain before disconnect...")
            await asyncio.sleep(0.8)

            try:
                call_end_signal = json.dumps({"type": "call_ended", "reason": "intent_goodbye"}).encode("utf-8")
                if room and room.local_participant:
                    await room.local_participant.publish_data(call_end_signal)
            except Exception as sig_err:
                logger.warning(f"Error publishing call_ended signal: {sig_err}")

            try:
                lk_url = os.getenv("LIVEKIT_URL")
                lk_key = os.getenv("LIVEKIT_API_KEY")
                lk_sec = os.getenv("LIVEKIT_API_SECRET")
                if lk_url and lk_key and lk_sec and room:
                    from livekit.api import LiveKitAPI, DeleteRoomRequest
                    lk_api = LiveKitAPI(lk_url, lk_key, lk_sec)
                    await lk_api.room.delete_room(DeleteRoomRequest(room=room.name))
                    await lk_api.aclose()
                    logger.info(f"[Intent Call Cut - RA] LiveKit server room '{room.name}' deleted")
            except Exception as lk_err:
                logger.warning(f"LiveKit API delete room warning: {lk_err}")

            try:
                if room:
                    await room.disconnect()
            except Exception:
                pass
            done.set()

        user_demanded_cut_ra = False

        def check_closing_intent_ra(text: str) -> bool:
            if not text:
                return False
            t = text.lower().strip()

            if user_demanded_cut_ra:
                return True

            # SAFETY GUARD 1: If caller gave affirmative permission to speak, NEVER disconnect
            user_requested_cut = False
            if call_transcript_turns_ra:
                last_customer_turns = [turn for turn in call_transcript_turns_ra if turn.startswith("customer:")]
                if last_customer_turns:
                    last_cust = last_customer_turns[-1].lower()
                    user_giving_permission = any(aff in last_cust for aff in [
                        "haan", "batao", "bolo", "btao", "yes", "sure", "kahiye",
                        "हाँ", "हां", "बताओ", "बताइए", "बोलो", "बोलिए", "कहिए", "अदिति"
                    ])
                    if user_giving_permission and len(call_transcript_turns_ra) <= 4:
                        logger.warning(f"[check_closing_intent_ra] BLOCKED false disconnect: caller gave permission ('{last_cust}') on turn {len(call_transcript_turns_ra)}")
                        return False
                    if any(cut in last_cust for cut in [
                        "call cut", "phone rakh", "phone kaat", "bye", "disconnect", "cut the call",
                        "cut kar", "kaat do", "nahi chahiye", "not interested", "wrong number",
                        "thank you", "thanks", "dhanyawad", "shukriya"
                    ]):
                        user_requested_cut = True

            # SAFETY GUARD 2: Early turns (<= 2) cannot trigger disconnect unless caller explicitly demanded it
            if len(call_transcript_turns_ra) <= 2 and not user_requested_cut and not user_demanded_cut_ra:
                logger.warning(f"[check_closing_intent_ra] Suppressing early disconnect attempt on turn {len(call_transcript_turns_ra)}: '{text}'")
                return False

            configured_ending = agent_data.get("ending_message", "").lower().strip() if agent_data else ""
            if configured_ending and len(t) >= 15 and configured_ending in t:
                return True
            
            closing_phrases = [
                "goodbye", "good bye", "bye bye", "take care", "have a nice day",
                "have a good day", "have a great day", "have a wonderful day",
                "talk to you later", "see you later", "see you soon",
                "alvida", "phir milenge", "milte hain",
                "baat karke achha laga", "baat karke accha laga",
                "baat karke bohot achha laga", "baat karke bohot accha laga",
                "baat karke bahut achha laga", "baat karke bahut accha laga",
                "call cut", "phone rakh", "phone kaat",
                "call disconnect", "cut the call", "you can cut", "cut kar do",
                "cut kar dijiye", "cut kar de", "cut kar 2",
                "you're welcome", "you are welcome", "most welcome", "welcome",
                "koi baat nahi", "mention not", "dhanyavaad", "dhanyawad", "shukriya",
                "अलविदा", "गुडबाय", "गुड बाय", "बाय बाय", "फिर मिलेंगे",
                "बात करके अच्छा लगा", "बात करके बहुत अच्छा लगा", "वेलकम", "धन्यवाद", "शुक्रिया"
            ]
            if any(phrase in t for phrase in closing_phrases):
                return True
            if re.search(r'\bbye\b', t) and not re.search(r'\b(by the way|stand by|by)\b', t):
                return True
            return False

        @session.on("user_state_changed")
        def _on_user_state_changed_ra(event):
            try:
                # If customer starts speaking while the agent is actively speaking, trigger Twilio playback buffer flush
                new_st = getattr(event, 'new_state', '')
                agent_st = getattr(session, 'agent_state', '')
                if new_st == 'speaking' and agent_st == 'speaking':
                    logger.info("[AgentSession - RA] Caller barge-in detected while agent was speaking. Emitting interruption.")
                    if room and room.local_participant:
                        interruption_payload = json.dumps({"type": "interruption"}).encode("utf-8")
                        asyncio.create_task(room.local_participant.publish_data(interruption_payload))
            except Exception as b_err:
                logger.warning(f"Error handling barge-in: {b_err}")

        @session.on("conversation_item_added")
        def _on_conversation_item_added_ra(event):
            nonlocal user_demanded_cut_ra
            try:
                item = getattr(event, 'item', None)
                if not item:
                    return
                role = getattr(item, 'role', '')
                text = getattr(item, 'text_content', '') or getattr(item, 'content', '')
                if isinstance(text, list):
                    text = " ".join(str(t) for t in text)
                text = str(text).strip()
                if not text:
                    return

                speaker = "agent" if role in ("assistant", "system") else "customer"
                clean_txt = clean_ssml(text, is_transcript=True)
                clean_txt = re.sub(r'\[(?:CRITICAL|FLOW NOTE|OBJECTION|CONVERSATION GUIDANCE)[^\]]*\]', '', clean_txt, flags=re.IGNORECASE).strip()
                if role == "user" and clean_txt:
                    # Filter out notorious Whisper silence/background noise hallucination tokens
                    low_check = clean_txt.lower().strip().strip(".?!,[]()")
                    if low_check in (
                        "music", "[music]", "you", "thank you", "bye", "bye.", "thank you.",
                        "हाँ। आओ", "हाँ आओ", "हा आओ", "subtitles by", "amara.org", "listening",
                        "silence", "applause", "cheering", "laughter", "cough", "throat clearing"
                    ) or re.match(r'^(music|\[music\]|\.|\?|!)+$', low_check):
                        logger.info(f"[AgentSession - RA] Filtered out Whisper silence hallucination: '{clean_txt}'")
                        return

                    agent_nm = getattr(agent_instance, 'bot_name', None) or locals().get('bot_name') or 'Vikram'
                    fem_flag = (getattr(agent_instance, 'gender', 'female') == 'female') if agent_instance else locals().get('is_female', True)
                    clean_txt = normalize_user_transcript(clean_txt, agent_name=agent_nm, is_female=fem_flag)

                if clean_txt:
                    turn_label = f"{speaker}: {clean_txt}"
                    if not call_transcript_turns_ra or call_transcript_turns_ra[-1] != turn_label:
                        call_transcript_turns_ra.append(turn_label)
                    payload = json.dumps({
                        "type": "transcript",
                        "speaker": speaker,
                        "text": clean_txt
                    }).encode("utf-8")
                    if role in ("assistant", "system"):
                        # For agent turns, publish immediately so live transcripts flow in real-time without turn inversion
                        if room and room.local_participant:
                            asyncio.create_task(room.local_participant.publish_data(payload))
                    else:
                        # For customer turns, publish immediately
                        asyncio.create_task(room.local_participant.publish_data(payload))

                if role == "user":
                    logger.info(f"[AgentSession - RA] Customer turn transcribed: '{clean_txt}'")
                    u_lower = clean_txt.lower()
                    cust_count = sum(1 for t in call_transcript_turns_ra if t.startswith("customer:"))
                    if any(k in u_lower for k in [
                        "cut the call", "you can cut", "cut kar do", "cut kar dijiye",
                        "cut kar 2", "call cut", "phone rakh do", "phone rakh dijiye",
                        "kaat do", "phone kaat", "disconnect kar", "call disconnect",
                        "call end", "end the call", "hang up", "bye bye", "alvida",
                        "kuch nahi chahiye", "kuch nahi", "sab ho gaya", "bas itna hi",
                        "that's all", "thats all", "all done", "no more help"
                    ]):
                        logger.info(f"[Intent Call Cut - RA] Customer explicitly requested call cut: '{clean_txt}' -> scheduling graceful disconnect")
                        user_demanded_cut_ra = True
                        asyncio.create_task(execute_intent_disconnect_ra())
                    elif any(k in u_lower for k in [
                        "thank you", "thanks", "thx", "shukriya", "dhanyawad", "dhanyavaad",
                        "shukriyaa", "bahut shukriya", "bohot shukriya", "bye",
                        "धन्यवाद", "शुक्रिया", "थैंक यू", "थैंक्स"
                    ]):
                        if cust_count >= 2:
                            logger.info(f"[Intent Call Cut - RA] Customer signaled closing gratitude ('{clean_txt}') on turn {cust_count} -> scheduling graceful disconnect")
                            user_demanded_cut_ra = True
                            asyncio.create_task(execute_intent_disconnect_ra())

                # Trigger intent disconnect if assistant says goodbye or customer commanded cut
                customer_turn_count = sum(1 for t in call_transcript_turns_ra if t.startswith("customer:"))
                if role == "assistant" and (check_closing_intent_ra(text) or user_demanded_cut_ra) and (customer_turn_count >= 2 or user_demanded_cut_ra):
                    logger.info(f"[Intent Call Cut - RA] Closing utterance by assistant: '{text}' (demanded={user_demanded_cut_ra}) -> scheduling graceful disconnect after speech finishes")
                    asyncio.create_task(execute_intent_disconnect_ra())
            except Exception as err:
                logger.warning(f"Error in conversation_item_added RA hook: {err}")

        # NOTE: agent_speech_committed transcript hook removed — conversation_item_added
        # already publishes transcripts for agent turns. Duplicate hooks caused 2-3x
        # repeated messages in the frontend.

        yielded_to_worker = False
        try:
            try:
                if '_connect_task' in locals() and _connect_task:
                    await asyncio.wait_for(_connect_task, timeout=20.0)
                else:
                    await asyncio.wait_for(room.connect(livekit_url, token, options=rtc.RoomOptions(auto_subscribe=True)), timeout=20.0)
                print(f"[Agent] Connected to LiveKit room '{room_name}'", flush=True)
                _active_livekit_rooms.add(room)
            except Exception as connect_err:
                logger.error(f"[Agent] Failed to connect to LiveKit for room {room_name}: {connect_err}")
                return
                
            # Guard: Check if an agent participant is already connected
            if room.remote_participants:
                for p in room.remote_participants.values():
                    p_identity = (getattr(p, 'identity', '') or '').lower()
                    p_name = (getattr(p, 'name', '') or '').lower()
                    p_kind = getattr(p, 'kind', None)
                    is_agent = (
                        p_kind == getattr(rtc.ParticipantKind, 'PARTICIPANT_KIND_AGENT', 1) or
                        p_identity.startswith("agent") or
                        "agent" in p_identity or
                        "vikram" in p_identity or
                        "agent" in p_name
                    )
                    if is_agent:
                        logger.warning(f"[DUPLICATE WORKER GUARD] Room '{room_name}' already has connected agent participant '{getattr(p, 'identity', '')}'. Disconnecting duplicate in-process agent.")
                        yielded_to_worker = True
                        await room.disconnect()
                        return

            # Dedicated worker guard: in-process agent is actively handling this room.
            # Evict any duplicate agent worker that attempts to join to prevent dual-audio/echo.
            @room.on("participant_connected")
            def on_participant_connected_ra(participant: rtc.RemoteParticipant):
                p_id = (getattr(participant, 'identity', '') or '').lower()
                p_name = (getattr(participant, 'name', '') or '').lower()
                p_kind = getattr(participant, 'kind', None)
                if (
                    p_kind == getattr(rtc.ParticipantKind, 'PARTICIPANT_KIND_AGENT', 1) or
                    p_id.startswith("agent") or
                    "agent" in p_id or
                    "vikram" in p_id or
                    "agent" in p_name
                ):
                    dup_id = getattr(participant, 'identity', '')
                    logger.warning(f"[DUPLICATE WORKER GUARD] Evicting duplicate agent worker '{dup_id}' from room '{room_name}'.")
                    async def _evict_dup():
                        try:
                            from livekit import api
                            lk_url = os.getenv("LIVEKIT_URL")
                            lk_key = os.getenv("LIVEKIT_API_KEY")
                            lk_sec = os.getenv("LIVEKIT_API_SECRET")
                            if lk_url and lk_key and lk_sec:
                                lk = api.LiveKitAPI(lk_url, lk_key, lk_sec)
                                await lk.room.remove_participant(
                                    api.RoomParticipantIdentity(room=room_name, identity=dup_id)
                                )
                                await lk.aclose()
                                logger.info(f"[DUPLICATE WORKER GUARD] Eviction of '{dup_id}' confirmed.")
                        except Exception as evict_err:
                            logger.warning(f"[DUPLICATE WORKER GUARD] Eviction note: {evict_err}")
                    asyncio.create_task(_evict_dup())

            async def _on_watchdog_disconnect_ra():
                logger.info(f"[Watchdog Disconnect - RA] Ending idle call session in room '{room_name}' due to silence.")
                done.set()
                try:
                    from livekit import api
                    lk_url = os.getenv("LIVEKIT_URL")
                    lk_key = os.getenv("LIVEKIT_API_KEY")
                    lk_sec = os.getenv("LIVEKIT_API_SECRET")
                    if lk_url and lk_key and lk_sec:
                        lk = api.LiveKitAPI(lk_url, lk_key, lk_sec)
                        await lk.room.delete_room(api.DeleteRoomRequest(room=room_name))
                        await lk.aclose()
                        logger.info(f"[Watchdog Disconnect - RA] Deleted room '{room_name}' via LiveKit API.")
                except Exception as del_err:
                    logger.warning(f"[Watchdog Disconnect - RA] Delete room note: {del_err}")
                if room:
                    try:
                        await room.disconnect()
                    except Exception:
                        pass

            watchdog_ra = InCallNoAudioWatchdog(
                silence_threshold_seconds=10.0,
                repeat_interval_seconds=9.0,
                max_repeats=3,
                speak_fn=lambda prompt: agent_instance.session.say(prompt, allow_interruptions=True, add_to_chat_ctx=True) if agent_instance and getattr(agent_instance, 'session', None) else None,
                disconnect_fn=_on_watchdog_disconnect_ra,
                language=safe_language,
                gender=resolved_gender_ra,
            )

            @session.on("user_state_changed")
            def _on_user_state_changed_watchdog_ra(event):
                new_st = getattr(event, "new_state", "")
                watchdog_ra.on_user_state_changed(new_st)

            @session.on("agent_state_changed")
            def _on_agent_state_changed_watchdog_ra(event):
                new_st = getattr(event, "new_state", "")
                watchdog_ra.on_agent_state_changed(new_st)

            @session.on("user_input_transcribed")
            def _on_user_input_transcribed_watchdog_ra(event):
                watchdog_ra.record_activity()

            await session.start(agent=agent_instance, room=room)
            watchdog_ra.start()
            
            async def _room_watchdog():
                call_has_human = False
                while not done.is_set():
                    await asyncio.sleep(1.0)
                    if not room or not room.isconnected():
                        logger.info(f"[In-Process Agent] Watchdog detected room '{room_name}' is no longer connected. Signaling done.")
                        done.set()
                        break
                    remotes = list(room.remote_participants.values()) if (room and hasattr(room, 'remote_participants')) else []
                    has_human = any(
                        not (getattr(p, 'identity', '').lower().startswith('agent') or 'agent' in getattr(p, 'identity', '').lower() or 'vikram' in getattr(p, 'identity', '').lower() or 'agent' in (getattr(p, 'name', '') or '').lower())
                        for p in remotes
                    )
                    if has_human:
                        call_has_human = True
                    elif call_has_human:
                        logger.info(f"[In-Process Agent] Watchdog detected all human callers left room '{room_name}'. Concluding call.")
                        done.set()
                        break
            watchdog_task = asyncio.create_task(_room_watchdog())
            try:
                await done.wait()
            finally:
                watchdog_task.cancel()
                try:
                    watchdog_ra.stop()
                except Exception:
                    pass
        except Exception as e:
            logger.error(f"[In-Process Agent] Error: {e}")
        finally:
            if yielded_to_worker:
                logger.info(f"[In-Process Agent] Yielded room '{room_name}' to dedicated worker. Skipping duplicate call saving and billing.")
                try:
                    await room.disconnect()
                except Exception:
                    pass
            else:
                # Await lead extraction and analytics saving BEFORE room disconnects/exits
                try:
                    if not user_id and agent_id:
                        try:
                            ag_res = _get_supabase().table("agents").select("user_id, organization_id").eq("id", agent_id).maybe_single().execute()
                            if ag_res and ag_res.data:
                                user_id = ag_res.data.get("user_id")
                                if not organization_id:
                                    organization_id = ag_res.data.get("organization_id")
                        except Exception:
                            pass

                    if agent_id and user_id:
                        duration = int(time.time() - call_start_time)
                        if duration < 3 and not (call_transcript_turns_ra or _get_transcript_messages(agent_instance)):
                            logger.info(f"[In-Process Agent] Call duration < 3s with no speech in room '{room_name}'. Skipping ghost call save.")
                        else:
                            # Always increment minutes/quota if duration > 0 (skip internal browser sandbox tests)
                            is_sandbox_ra = bool(room_name and "sandbox" in room_name.lower())
                            if duration > 0 and not is_sandbox_ra:
                                try:
                                    import math
                                    from app.services.usage_service import UsageService
                                    usage_service = UsageService(_get_supabase())
                                    await usage_service.increment_minutes(agent_id, duration, call_id=room_name)
                                    logger.info(f"[In-Process Agent] Incremented usage for agent {agent_id}: {duration}s call -> {math.ceil(duration / 60)} minutes charged.")
                                except Exception as usage_err:
                                    logger.error(f"Failed to increment usage minutes: {usage_err}")

                            transcript = "\n".join(call_transcript_turns_ra).strip()
                            if not transcript:
                                messages = _get_transcript_messages(agent_instance)
                                transcript = "\n".join([f"{getattr(m, 'role', '')}: {getattr(m, 'content', '')}" for m in messages if hasattr(m, 'role') and getattr(m, 'role', '') in ("user", "assistant")])
                            
                            call_sid = None
                            if room_name:
                                try:
                                    vc_rec = _get_supabase().table("voice_calls").select("metadata").eq("metadata->>room_name", room_name).maybe_single().execute()
                                    if vc_rec and getattr(vc_rec, 'data', None) and isinstance(vc_rec.data, dict):
                                        meta = vc_rec.data.get("metadata") or {}
                                        call_sid = meta.get("provider_call_id") or meta.get("session_id")
                                except Exception as vc_sid_err:
                                    logger.warning(f"Failed to lookup call_sid from voice_calls for room {room_name}: {vc_sid_err}")

                            if not call_sid and room_name and ("twilio-" in room_name or "sip-" in room_name):
                                call_sid = room_name.split("_")[0].replace("twilio-", "").replace("sip-", "")

                            if transcript or duration > 0:
                                logger.info(f"[In-Process Agent] Awaiting final call save ({duration}s)...")
                                await extract_and_save_lead(
                                    transcript or "Call completed.",
                                    agent_id,
                                    user_id,
                                    organization_id,
                                    duration,
                                    call_sid=call_sid,
                                    contact_id=contact_id,
                                    room_name=room_name
                                )

                            # Safety: Update any stale in_progress voice_calls to final status
                            try:
                                final_status = "completed" if (transcript and duration > 0) else "no_answer"
                                if room_name:
                                    await asyncio.to_thread(
                                        _get_supabase().table("voice_calls")
                                        .update({"status": final_status, "duration_seconds": duration, "ended_at": datetime.utcnow().isoformat()})
                                        .eq("metadata->>room_name", room_name)
                                        .eq("status", "in_progress")
                                        .execute
                                    )
                                    logger.info(f"[In-Process Agent] Updated voice_calls in room {room_name} -> {final_status}")
                            except Exception as vc_cleanup_err:
                                logger.warning(f"[In-Process Agent] voice_calls cleanup error: {vc_cleanup_err}")

                    if contact_id:
                        try:
                            # Only mark as 'answered' if there was an actual conversation
                            final_contact_status = "answered" if (duration > 0) else "no_answer"
                            await asyncio.to_thread(
                                _get_supabase().table("campaign_contacts")
                                .update({"call_status": final_contact_status, "last_attempt_at": datetime.utcnow().isoformat()})
                                .eq("id", contact_id)
                                .execute
                            )
                            logger.info(f"[In-Process Agent] Finalized campaign contact {contact_id} status to {final_contact_status}")
                        except Exception as cc_err:
                            logger.warning(f"Error setting contact status: {cc_err}")
                except Exception as e:
                    logger.error("[In-Process Agent] Error saving stats", exc_info=True)

            try:
                _running_agent_rooms.discard(room_name)
                from app.services import redis_state
                redis_state.release_room_lock(room_name)
                from voice_router import _active_agent_spawns
                _active_agent_spawns.discard(room_name)
            except Exception:
                pass

            try:
                _active_livekit_rooms.discard(room)
                await room.disconnect()
            except Exception:
                pass

if __name__ == "__main__":
    _start_health_server()
    cli.run_app(WorkerOptions(
        entrypoint_fnc=entrypoint,
        job_executor_type=JobExecutorType.THREAD,
        load_threshold=float('inf'),
        num_idle_processes=1,  # Pre-warm 1 thread to eliminate cold-start delay on first call
    ))


