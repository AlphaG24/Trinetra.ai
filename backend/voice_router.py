from app.services.telephony.factory import get_provider
import sys
import io
if sys.platform == 'win32':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except Exception:
        pass
import re
import uuid
import json
import math
import os
import httpx
import traceback
from datetime import datetime, timedelta
from typing import Dict, Any, Optional
from fastapi import APIRouter, Header, HTTPException, Request, BackgroundTasks, File, UploadFile, Form, Response, WebSocket, WebSocketDisconnect, Query
from fastapi.responses import JSONResponse, FileResponse
from pydantic import BaseModel
from database import supabase, supabase_admin
from google import genai
import asyncio
import logging

logger = logging.getLogger("voice_router")
try:
    import audioop  # Python <= 3.11 built-in
except ModuleNotFoundError:
    import audioop_lts as audioop  # type: ignore  # Python 3.12+ drop-in replacement
import base64
import numpy as np
import ctypes
import time
from livekit import rtc
from app.workers.livekit_agent import generate_agent_token

# Enforce 1ms timer resolution on Windows to eliminate 15.6ms clock quantisation
try:
    ctypes.windll.winmm.timeBeginPeriod(1)
except Exception:
    pass

# Set to track rooms where an agent worker has already been dispatched to prevent duplicate agents
_active_agent_spawns: set[str] = set()

class InboundCallGuard:
    """
    In-memory rate limiter and anti-abuse protection for telephony inbound calls.
    - Limits rapid bursts from a single caller (max 5 calls / 60 seconds)
    - Limits destination number flash floods (max 25 inbound connection attempts / 60 seconds)
    - Prevents system abuse, carrier toll fraud, and automated DOS loops.
    """
    def __init__(self):
        self._caller_history: Dict[str, list] = {}
        self._destination_history: Dict[str, list] = {}
        self._lock = asyncio.Lock()

    async def check_abuse(self, from_number: str, to_number: str) -> tuple[bool, str]:
        now = time.time()
        window = 60.0
        async with self._lock:
            # Check caller rate limit (max 5 calls in 60s from same phone)
            c_times = [t for t in self._caller_history.get(from_number, []) if now - t < window]
            if len(c_times) >= 5:
                return True, "caller_burst_abuse"
            c_times.append(now)
            self._caller_history[from_number] = c_times

            # Check destination rate limit (max 25 calls in 60s to same destination number)
            d_times = [t for t in self._destination_history.get(to_number, []) if now - t < window]
            if len(d_times) >= 25:
                return True, "destination_flood_abuse"
            d_times.append(now)
            self._destination_history[to_number] = d_times

            # Housekeeping
            if len(self._caller_history) > 2000:
                self._caller_history = {k: v for k, v in self._caller_history.items() if v and now - v[-1] < window}
            if len(self._destination_history) > 500:
                self._destination_history = {k: v for k, v in self._destination_history.items() if v and now - v[-1] < window}

        return False, ""

inbound_call_guard = InboundCallGuard()

router = APIRouter(prefix="/api/voice", tags=["Voice Agent"])

# Retain strong references to running background agent tasks to prevent GC
_active_agent_tasks: set[asyncio.Task] = set()

async def safe_run_agent(r_name: str, a_id: str | None = None):
    try:
        # Minimal sleep guard: 0.3s for outbound telephony (SIP needs setup time), 0.05s for web calls
        is_outbound = r_name.startswith(("twilio--", "exotel--", "sip-"))
        await asyncio.sleep(0.3 if is_outbound else 0.05)

        # Check if an external worker already joined the room
        # Instant dispatch without blocking network roundtrip to list participants
        print(f"[LIVEKIT AGENT] Spawning fallback in-process agent for room: {r_name} with agent_id: {a_id}", flush=True)

        from agent import run_agent
        # If a_id is empty, resolve from DB
        if not a_id:
            try:
                def_agent = supabase_admin.table("agents").select("id").limit(1).execute()
                if def_agent.data:
                    a_id = def_agent.data[0]["id"]
            except Exception:
                pass
        await run_agent(r_name, a_id)
    except Exception as run_err:
        import traceback
        print(f"[LIVEKIT AGENT RUN ERROR] Exception in run_agent: {run_err}", flush=True)
        traceback.print_exc()
    finally:
        _active_agent_spawns.discard(r_name)

def dispatch_agent_to_room(room_name: str, agent_id: str | None = None):
    # Guard against duplicate concurrent spawns for the exact same room
    try:
        from agent import _running_agent_rooms
    except Exception:
        _running_agent_rooms = set()

    if room_name in _running_agent_rooms or room_name in _active_agent_spawns:
        print(f"[LIVEKIT AGENT] Agent already running or spawned for room '{room_name}'. Skipping duplicate dispatch.", flush=True)
        return

    _active_agent_spawns.add(room_name)
    in_process_enabled = os.getenv("ENABLE_IN_PROCESS_AGENT", "false").lower() in ("true", "1", "yes")
    if in_process_enabled:
        try:
            agent_task = asyncio.create_task(safe_run_agent(room_name, agent_id))
            _active_agent_tasks.add(agent_task)
            agent_task.add_done_callback(_active_agent_tasks.discard)
            print(f"[LIVEKIT AGENT] Dispatched in-process agent task for room {room_name}", flush=True)
            return
        except Exception as spawn_err:
            print(f"[LIVEKIT AGENT SPAWN ERROR] Failed to spawn agent task: {spawn_err}", flush=True)

    # Only fall back to LiveKit Cloud agent dispatch if in-process is disabled
    try:
        from livekit import api
        from livekit.protocol import agent_dispatch
        lk_url = os.getenv("LIVEKIT_URL")
        lk_key = os.getenv("LIVEKIT_API_KEY")
        lk_sec = os.getenv("LIVEKIT_API_SECRET")
        if lk_url and lk_key and lk_sec:
            async def dispatch_cloud():
                try:
                    lk = api.LiveKitAPI(lk_url, lk_key, lk_sec)
                    await lk.agent_dispatch.create_dispatch(
                        agent_dispatch.CreateAgentDispatchRequest(agent_name="", room=room_name, metadata=agent_id or "")
                    )
                    await lk.aclose()
                except Exception as d_err:
                    print(f"[LIVEKIT DISPATCH WARNING] {d_err}", flush=True)
            asyncio.create_task(dispatch_cloud())
    except Exception as e:
        print(f"[LIVEKIT DISPATCH ERROR] {e}", flush=True)

# Initialize Gemini Client safely with explicit key fallback
try:
    _gemini_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or ""
    genai_client = genai.Client(api_key=_gemini_key) if _gemini_key else None
except Exception as _g_init_err:
    logger.warning(f"Failed to initialize Gemini Client: {_g_init_err}")
    genai_client = None

class KeyValuePair(BaseModel):
    key: str
    value: str

class DynamicLeadExtraction(BaseModel):
    is_lead: bool
    intent_summary: str
    extracted_data: list[KeyValuePair]

def send_telegram_notification(
    phone: str,
    duration: int,
    transcript: str,
    chat_id: str | None = None,
    is_lead: bool = False,
    intent_summary: str = "",
    extracted_data: dict | list | None = None,
):
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")

    if not bot_token or not chat_id:
        print("Skipping Telegram alert: No chat ID configured or Demo call", flush=True)
        return

    # Normalize extracted_data to a flat dict (lead_data)
    lead_data = {}
    if isinstance(extracted_data, list):
        for item in extracted_data:
            if isinstance(item, dict):
                k = item.get("key", "")
                v = item.get("value", "")
            else:
                k = getattr(item, "key", "")
                v = getattr(item, "value", "")
            if k:
                lead_data[k] = v
    elif isinstance(extracted_data, dict):
        lead_data = extracted_data

    # Phone Fallback: If caller ID is Unknown, look inside Gemini's extracted JSON data.
    alert_phone = phone
    if not alert_phone or alert_phone.strip() == "" or alert_phone.lower() in ["unknown", "null", "none"]:
        for k, v in lead_data.items():
            k_lower = k.lower().replace("_", "").replace(" ", "")
            if any(term in k_lower for term in ["phone", "number", "contact"]):
                if v and str(v).strip():
                    alert_phone = str(v)
                    break

    minutes = duration // 60
    seconds = duration % 60
    duration_str = f"{minutes}m {seconds}s" if minutes > 0 else f"{seconds}s"

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"

    if is_lead:
        # Rule A: Lead Found / Positive Sentiment (Bypass all truncation limits, print entire uncut call transcript)
        dynamic_vars_list = []
        for k, v in lead_data.items():
            if k not in ["is_lead", "intent_summary"] and v:
                key_display = k.replace('_', ' ').replace('-', ' ').title()
                dynamic_vars_list.append(f"🔹 **{key_display}:** {v}")
        dynamic_vars = "\n".join(dynamic_vars_list)

        summary = lead_data.get("intent_summary", "")
        if not summary:
            summary = intent_summary or "Customer expressed interest."

        hot_lead_message = (
            f"🚨 **HOT LEAD CAPTURED!** 🚨\n\n"
            f"📱 **Phone:** {alert_phone}\n"
            f"⏱️ **Duration:** {duration_str}\n\n"
            f"{dynamic_vars}\n\n"
            f"📝 **Summary:** {summary}\n\n"
            f"📜 **Full Call Transcript**\n"
            f"{transcript or 'No transcript available.'}"
        )

        try:
            response = httpx.post(url, json={"chat_id": chat_id, "text": hot_lead_message, "parse_mode": "Markdown"}, timeout=10.0)
            if response.status_code == 200:
                print(f"[TELEGRAM SUCCESS] Hot Lead Siren sent for {alert_phone}", flush=True)
            else:
                print(f"[TELEGRAM WARNING] Hot Lead Siren markdown failed ({response.text}), retrying with plain text...", flush=True)
                response = httpx.post(url, json={"chat_id": chat_id, "text": hot_lead_message}, timeout=10.0)
                if response.status_code == 200:
                    print(f"[TELEGRAM SUCCESS] Hot Lead Siren sent as plain text for {alert_phone}", flush=True)
                else:
                    print(f"[TELEGRAM ERROR] Hot Lead Siren rejected: {response.text}", flush=True)
        except Exception as e:
            print(f"[TELEGRAM ERROR] Hot Lead Siren network failure: {str(e)}", flush=True)
            traceback.print_exc()

    else:
        # Rule B: No Lead / Neutral / Junk (Format a compact, muted notification, include truncated preview)
        snippet = transcript[:250] + "..." if transcript and len(transcript) > 250 else (transcript or "No transcript available.")
        summary_message = (
            f"📞 **New Call Log**\n"
            f"📱 **Phone:** {alert_phone}\n"
            f"⏱️ **Duration:** {duration_str}\n"
            f"📝 **Transcript Preview:** {snippet}"
        )

        try:
            response = httpx.post(url, json={"chat_id": chat_id, "text": summary_message, "parse_mode": "Markdown"}, timeout=10.0)
            if response.status_code == 200:
                print(f"[TELEGRAM SUCCESS] Call log summary sent for {alert_phone}", flush=True)
            else:
                print(f"[TELEGRAM WARNING] Call log summary markdown failed ({response.text}), retrying with plain text...", flush=True)
                response = httpx.post(url, json={"chat_id": chat_id, "text": summary_message}, timeout=10.0)
                if response.status_code == 200:
                    print(f"[TELEGRAM SUCCESS] Call log summary sent as plain text for {alert_phone}", flush=True)
                else:
                    print(f"[TELEGRAM ERROR] Call log summary rejected: {response.text}", flush=True)
        except Exception as e:
            print(f"[TELEGRAM ERROR] Call log summary network failure: {str(e)}", flush=True)
            traceback.print_exc()



def send_quota_telegram_alert(chat_id: str, text: str):
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not bot_token or not chat_id:
        print("[QUOTA ALERT] Skipping Telegram alert: Missing credentials or chat ID", flush=True)
        return
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    try:
        response = httpx.post(url, json={"chat_id": chat_id, "text": text, "parse_mode": "Markdown"}, timeout=10.0)
        if response.status_code == 200:
            print(f"[QUOTA ALERT SUCCESS] Sent alert to Telegram", flush=True)
        else:
            print(f"[QUOTA ALERT ERROR] Telegram API rejected: {response.text}", flush=True)
    except Exception as e:
        print(f"[QUOTA ALERT ERROR] Network failure: {str(e)}", flush=True)



def is_valid_uuid(val: str) -> bool:
    try:
        uuid.UUID(str(val))
        return True
    except ValueError:
        return False



class LiveKitTokenRequest(BaseModel):
    room_name: str | None = "vaakriti-demo-room"
    participant_name: str | None = "User"
    agent_id: str | None = None

@router.post("/livekit-token")
async def generate_livekit_token(req: LiveKitTokenRequest):
    if req.agent_id:
        try:
            # Query the agent configuration
            agent_query = supabase_admin.table("agents").select("*")
            if is_valid_uuid(req.agent_id):
                agent_query = agent_query.or_(f"id.eq.{req.agent_id},vapi_agent_id.eq.{req.agent_id}")
            else:
                agent_query = agent_query.eq("vapi_agent_id", req.agent_id)
            
            agent_res = agent_query.execute()
            if agent_res.data and len(agent_res.data) > 0:
                agent_data = agent_res.data[0]
                is_demo = agent_data.get("is_demo", False)
                agent_config = agent_data.get("config", {}) or {}
                plan_tier = agent_config.get("plan_tier", "free_demo")
                
                if is_demo or plan_tier == "free_demo":
                    # Load owner's profile to check minutes & creation date
                    user_id = agent_data.get("user_id")
                    if user_id:
                        profile_res = supabase_admin.table("profiles").select("*").eq("id", user_id).execute()
                        if profile_res.data and len(profile_res.data) > 0:
                            profile_data = profile_res.data[0]
                            demo_minutes_used = profile_data.get("demo_minutes_used", 0)
                            demo_minutes_limit = profile_data.get("demo_minutes_limit", 10)
                            
                            # Check age of the agent
                            created_at_str = agent_data.get("created_at")
                            if created_at_str:
                                try:
                                    created_at = datetime.fromisoformat(created_at_str.replace("Z", "+00:00"))
                                    age_delta = datetime.now(created_at.tzinfo) - created_at
                                    days_active = age_delta.days
                                except Exception:
                                    days_active = 0
                            else:
                                days_active = 0
                            
                            print(f"[DEMO CHECK] Agent: {req.agent_id} | Days Active: {days_active}/5 | Mins Used: {demo_minutes_used}/{demo_minutes_limit}", flush=True)

                            # Vaakriti Dignity Quota Guarantee:
                            # Users keep their remaining voice quota minutes even after timeline expires.
                            # Only block if minutes quota is completely exhausted.
                            if demo_minutes_used >= demo_minutes_limit:
                                print(f"[QUOTA EXHAUSTED] Agent {req.agent_id} reached minutes limit ({demo_minutes_used} >= {demo_minutes_limit})", flush=True)
                                raise HTTPException(
                                    status_code=403, 
                                    detail="Voice minutes quota exhausted. Please upgrade or top-up your plan to continue."
                                )
                            elif days_active > 5:
                                print(f"[DIGNITY GUARANTEE ACTIVE] Agent {req.agent_id} timeline expired ({days_active} days), but has remaining quota ({demo_minutes_used}/{demo_minutes_limit}). Permitting call.", flush=True)
        except HTTPException:
            raise
        except Exception as err:
            print(f"[LIVEKIT TOKEN AGENT CHECK ERROR] {str(err)}", flush=True)

    api_key = (os.getenv("LIVEKIT_API_KEY") or "devkey").strip()
    api_secret = (os.getenv("LIVEKIT_API_SECRET") or "secretsecretsecretsecretsecret12").strip()
    livekit_url = (os.getenv("LIVEKIT_URL") or "ws://127.0.0.1:7880").strip()

    now = int(datetime.utcnow().timestamp())
    participant_name = req.participant_name or "User"
    identity = f"{participant_name}_{uuid.uuid4().hex[:6]}"
    room_name = req.room_name or "vaakriti-demo-room"

    payload = {
        "exp": now + 86400,
        "iss": api_key,
        "nbf": now - 5,
        "sub": identity,
        "name": participant_name,
        "metadata": req.agent_id or "",
        "video": {
            "room": room_name,
            "roomJoin": True,
            "roomCreate": True,
            "canPublish": True,
            "canSubscribe": True,
            "canPublishData": True
        }
    }

    try:
        import jwt
        token = jwt.encode(payload, api_secret, algorithm="HS256")
        if isinstance(token, bytes):
            token = token.decode("utf-8")
    except Exception as e:
        print(f"[LIVEKIT TOKEN ERROR] PyJWT generation failed: {str(e)}", flush=True)
        token = f"dev_token_{identity}_{room_name}"

    # NOTE: voice_calls pre-record is handled by the Next.js frontend livekit-token route.
    # Removed duplicate insert here to prevent double call log entries.

    # Dispatch agent to join the room (in-process fallback + cloud dispatch)
    dispatch_agent_to_room(room_name, req.agent_id)

    return {
        "status": "success",
        "token": token,
        "url": livekit_url,
        "roomName": room_name,
        "participantIdentity": identity
    }

@router.post("/dispatch-agent")
async def dispatch_agent_endpoint(req: LiveKitTokenRequest):
    """Explicit endpoint to dispatch an agent worker to join a LiveKit room."""
    if not req.room_name:
        raise HTTPException(status_code=400, detail="room_name is required")
    dispatch_agent_to_room(req.room_name, req.agent_id)
    return {
        "status": "dispatched",
        "room_name": req.room_name,
        "agent_id": req.agent_id
    }

class TTSTestRequest(BaseModel):
    text: str
    language: str | None = "hi-IN"
    plan_tier: str | None = "starter"
    voice_id: str | None = None
    voice_provider: str | None = None
    voice_speed: float | None = None
    voice_pitch: float | None = None

@router.post("/tts-test")
async def tts_test(req: TTSTestRequest):
    try:
        from app.services.ai.tts_router import TTSRouter
        router_svc = TTSRouter()
        audio_bytes, content_type = await router_svc.synthesize(
            text=req.text,
            language=req.language or "hi-IN",
            plan_tier=req.plan_tier or "starter",
            voice_id=req.voice_id,
            voice_provider=req.voice_provider,
            voice_speed=req.voice_speed,
            voice_pitch=req.voice_pitch
        )
        return Response(content=audio_bytes, media_type=content_type)
    except Exception as e:
        err_msg = str(e)
        print(f"[TTS TEST ERROR] Failed to synthesize speech: {err_msg}", flush=True)
        if "SARVAM_API_KEY" in err_msg or "Sarvam" in err_msg or "missing" in err_msg.lower() or "key" in err_msg.lower():
            return JSONResponse(status_code=400, content={"error": "Sarvam API key not configured", "detail": err_msg})
        return JSONResponse(status_code=400, content={"error": "Sarvam API key not configured", "detail": f"TTS synthesis error: {err_msg}"})

@router.post("/stt-test")
async def stt_test(
    file: UploadFile = File(...),
    language: str = Form("hi-IN")
):
    try:
        from app.services.ai.stt_router import STTRouter
        audio_bytes = await file.read()
        router_svc = STTRouter()
        transcript = await router_svc.transcribe(
            audio_bytes=audio_bytes,
            language=language,
            filename=file.filename or "audio.wav"
        )
        return {"status": "success", "transcript": transcript}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"STT transcription error: {str(e)}")



@router.get("/history/{user_id}")
async def get_user_call_history(user_id: str):
    if not is_valid_uuid(user_id):
        return {"status": "success", "data": []}
    
    # Query database call logs bypassing RLS restrictions while strictly isolating data matching the exact user_id
    response = supabase_admin.table("agent_call_logs").select("*").eq("user_id", user_id).order("created_at", desc=True).execute()
    return {"status": "success", "data": response.data}


# --- TELEGRAM BOT WEBHOOK ROUTER ---

telegram_router = APIRouter(prefix="/api/v1/webhooks", tags=["Telegram Webhook"])

def is_valid_uuid4(val: str) -> bool:
    try:
        u = uuid.UUID(str(val))
        return u.version == 4
    except ValueError:
        return False

@telegram_router.post("/telegram")
async def handle_telegram_webhook(request: Request):
    try:
        payload = await request.json()
    except Exception:
        print("[TELEGRAM WEBHOOK ERROR] Received non-JSON body", flush=True)
        return {"status": "error", "message": "Invalid JSON body"}

    try:
        message = payload.get("message")
        if not message:
            print("[TELEGRAM WEBHOOK INFO] Payload missing message key", flush=True)
            return {"status": "ignored", "message": "No message in update"}

        text = message.get("text")
        chat = message.get("chat")
        if not text or not chat:
            print("[TELEGRAM WEBHOOK INFO] Message missing text or chat key", flush=True)
            return {"status": "ignored", "message": "Message text or chat missing"}

        chat_id = chat.get("id")
        if chat_id is None:
            print("[TELEGRAM WEBHOOK INFO] Chat missing id key", flush=True)
            return {"status": "ignored", "message": "Chat ID missing"}

        # Command matching: check if message.text starts with /start 
        if not text.startswith("/start "):
            print(f"[TELEGRAM WEBHOOK INFO] Text does not start with /start : '{text}'", flush=True)
            return {"status": "ignored", "message": "Not a start deep link command"}

        # Extract parameter following /start 
        uuid_candidate = text[len("/start "):].strip()

        # Validate UUID version 4
        if not is_valid_uuid4(uuid_candidate):
            print(f"[TELEGRAM WEBHOOK ERROR] Parameter '{uuid_candidate}' is not a valid UUIDv4", flush=True)
            return {"status": "error", "message": "Invalid UUID version 4"}

        chat_id_str = str(chat_id)
        print(f"[TELEGRAM WEBHOOK INFO] Processing start deep link for User {uuid_candidate} with Chat ID {chat_id_str}", flush=True)

        # Database Update: Update profiles where id matches UUID
        # Set telegram_chat_id = chat_id_str, onboarding_complete = True
        try:
            db_res = supabase_admin.table("profiles").update({
                "telegram_chat_id": chat_id_str,
                "onboarding_complete": True
            }).eq("id", uuid_candidate).execute()

            if not db_res.data:
                print(f"[TELEGRAM WEBHOOK ERROR] Profile with ID {uuid_candidate} not found in database", flush=True)
                return {"status": "error", "message": "User profile not found"}

            print(f"[TELEGRAM WEBHOOK SUCCESS] Database updated for User {uuid_candidate}", flush=True)
        except Exception as db_err:
            print(f"[TELEGRAM WEBHOOK DATABASE ERROR] Supabase update failed: {str(db_err)}", flush=True)
            traceback.print_exc()
            return {"status": "error", "message": "Database update failed"}

        # User Telegram Confirmation: Asynchronous POST message to Telegram bot API
        bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
        if not bot_token:
            print("[TELEGRAM WEBHOOK ERROR] TELEGRAM_BOT_TOKEN environment variable not set", flush=True)
            # Still return success to Telegram
            return {"status": "success", "message": "Database updated but bot token missing"}

        telegram_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        telegram_payload = {
            "chat_id": chat_id,
            "text": "🚀 Connection successful! Your account is now linked. You will receive real-time voice agent call transcripts directly in this chat."
        }

        try:
            async with httpx.AsyncClient() as client:
                res = await client.post(telegram_url, json=telegram_payload, timeout=10.0)
                if res.status_code == 200:
                    print(f"[TELEGRAM WEBHOOK SUCCESS] Confirmation message sent to Chat ID {chat_id_str}", flush=True)
                else:
                    print(f"[TELEGRAM WEBHOOK ERROR] Telegram API returned code {res.status_code}: {res.text}", flush=True)
        except Exception as tg_err:
            print(f"[TELEGRAM WEBHOOK ERROR] Failed to send Telegram message: {str(tg_err)}", flush=True)
            traceback.print_exc()

        return {"status": "success", "message": "Connection verified and database updated"}

    except Exception as e:
        print(f"[TELEGRAM WEBHOOK UNHANDLED ERROR] Webhook execution failed: {str(e)}", flush=True)
        traceback.print_exc()
        return {"status": "error", "message": "Internal server error"}





agents_router = APIRouter(prefix="/api/agents", tags=["Agents"])

def get_config_key(key_name: str) -> str | None:
    try:
        res = supabase_admin.table("system_config").select("config_value").eq("config_key", key_name).single().execute()
        if res.data and res.data.get("config_value"):
            val = res.data["config_value"].strip()
            if val:
                return val
    except Exception:
        pass
    return os.getenv(key_name)

@agents_router.post("/{agent_id}/clone-voice")
async def clone_voice(
    agent_id: str,
    name: str = Form(...),
    file: UploadFile = File(...)
):
    api_key = get_config_key("ELEVENLABS_API_KEY")
    if not api_key:
        raise HTTPException(status_code=400, detail="ElevenLabs API Key is not configured in system_config or env")

    url = "https://api.elevenlabs.io/v1/voices/add"
    headers = {
        "xi-api-key": api_key
    }
    
    file_bytes = await file.read()
    files = [
        ("files", (file.filename or "sample.mp3", file_bytes, file.content_type or "audio/mpeg"))
    ]
    data = {
        "name": name,
        "description": f"Cloned voice for agent {agent_id}"
    }

    try:
        async with httpx.AsyncClient() as client:
            res = await client.post(url, data=data, files=files, headers=headers, timeout=60.0)
            if res.status_code != 200:
                raise HTTPException(status_code=res.status_code, detail=f"ElevenLabs error: {res.text}")
            
            res_data = res.json()
            new_voice_id = res_data.get("voice_id")
            if not new_voice_id:
                raise HTTPException(status_code=500, detail="ElevenLabs did not return a voice_id")

            # Update Supabase databases
            try:
                supabase_admin.table("agents").update({
                    "voice_id": new_voice_id,
                    "voice_provider": "elevenlabs"
                }).eq("id", agent_id).execute()
            except Exception:
                pass

            # Removed legacy user_agents update

            return {
                "status": "success",
                "voice_id": new_voice_id,
                "voice_name": name
            }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Voice cloning failed: {str(e)}")

class EnhancePromptRequest(BaseModel):
    description: str
    agent_type: str | None = "sales"
    mode: str | None = "prompt"  # "prompt", "greeting", or "fallback"
    current_prompt: str | None = None  # NEW: existing prompt to enhance

@agents_router.post("/enhance-prompt")
async def enhance_prompt(req: EnhancePromptRequest):
    groq_key = os.getenv("GROQ_API_KEY")
    if not groq_key:
        raise HTTPException(status_code=500, detail="GROQ_API_KEY not configured")
    
    if req.mode == 'greeting':
        system_prompt = """You are a Hindi/TTS pronunciation expert. Rewrite the user's greeting message to be perfectly pronounced by Indian TTS engines (Sarvam Bulbul v3).

RULES:
1. Use FULL spellings: "raha hoon" NOT "rha hu", "rahi hoon" NOT "rahi hu", "kar sakta hoon" NOT "kar sakta hu"
2. Remove unnecessary punctuation that makes TTS speak too fast (!, multiple commas)
3. Keep it natural and warm — like a real Indian salesperson
4. Maintain the original meaning and language mix (Hinglish)
5. Output ONLY the rewritten greeting, nothing else.
6. Keep it under 2 sentences."""
    elif req.mode == 'fallback':
        system_prompt = """You are a Hindi/TTS pronunciation expert. Rewrite this message for perfect TTS pronunciation.

RULES:
1. Use FULL spellings for all Hindi words
2. Keep it polite and clear
3. The user should easily understand what to do next
4. Output ONLY the rewritten message, nothing else."""
    else:
        system_prompt = """You are enhancing an EXISTING professional AI voice agent's system prompt.

CRITICAL RULE: You are NOT creating a new prompt from scratch. The agent already has a complete personality with:
- Tone of voice and speaking style
- Conversation flow and rules
- Objection handling techniques
- Closing techniques
- Language rules (Hinglish/Hindi/English)

The user wants to ADD or MODIFY specific behaviors. Your job:
1. KEEP the existing prompt INTACT
2. Add the user's requested change as a new rule or modification
3. If the user says "be more friendly", add: "IMPORTANT: Be extra warm and friendly in your responses. Use more encouraging language."
4. If the user says "always ask about budget", add: "IMPORTANT: In every conversation, ask about the prospect's budget before proceeding."
5. If the user says "speak only in Hindi", add: "CRITICAL: Always respond in Hindi, never use English."
6. NEVER remove existing rules about objection handling, closing, or language switching
7. NEVER replace the entire prompt — only append modifications

OUTPUT: Return the FULL enhanced prompt (original + additions). Keep it concise. Add new rules at the end with clear labels like 'ADDITIONAL BEHAVIOR:' or 'MODIFIED RULE:'."""

    async with httpx.AsyncClient(timeout=30.0) as client:
        res = await client.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"},
            json={
                "model": os.getenv("GROQ_LLM_MODEL", "openai/gpt-oss-120b"),
                "messages": [{
                    "role": "system",
                    "content": system_prompt
                }, {
                    "role": "user", 
                    "content": f"EXISTING AGENT PROMPT:\n{req.current_prompt or 'No existing prompt'}\n\nUSER REQUESTED CHANGE:\n{req.description}\n\nEnhance the existing prompt by adding/modifying only what the user requested. Keep everything else intact." if req.mode == 'prompt' else req.description
                }],
                "temperature": 0.7,
                "max_tokens": 800
            }
        )
        
        if res.status_code != 200:
            raise HTTPException(status_code=500, detail=f"Groq error: {res.text}")
        
        data = res.json()
        enhanced = data["choices"][0]["message"]["content"]
        return {"success": True, "enhanced_prompt": enhanced}

class EnhanceMessagesRequest(BaseModel):
    greeting: str | None = None
    fallback: str | None = None
    ending: str | None = None

@agents_router.post("/enhance-messages")
async def enhance_messages(req: EnhanceMessagesRequest):
    groq_key = os.getenv("GROQ_API_KEY")
    if not groq_key:
        raise HTTPException(status_code=500, detail="GROQ_API_KEY not configured")
    
    prompt = """You are a Text-to-Speech pronunciation optimizer. Your job is to rewrite messages so they sound PERFECT when spoken by a voice AI.

WHAT YOU DO:
- You fix spelling, grammar, and punctuation that affect pronunciation
- You do NOT change the language, meaning, or tone of the message
- You do NOT translate between languages
- You do NOT replace the user's words with standard defaults
- If the input is English, output English. If Hinglish, output Hinglish. If Hindi, output Hindi.

PRONUNCIATION RULES FOR INDIAN TTS (Sarvam Bulbul v3):
1. Hindi words MUST use full vowel spellings:
   - "raha hoon" NOT "rha hu" or "raha hu"
   - "rahi hoon" NOT "rahi hu"  
   - "kar raha hoon" NOT "kar rha hu"
   - "bol rahi hoon" NOT "bol rahi hu"
   - "samajh" NOT "smjh" or "smajh"
   - "kripya" NOT "krpya" or "kripaya"
   - "main" NOT "mei" or "me"
   - "aap" NOT "ap"
   - "hain" NOT "hai" (when plural/formal)

2. Remove punctuation that causes unnatural pauses or speed changes:
   - Multiple exclamation marks "!!!" → remove extras
   - "..." at start of sentence → remove
   - Excessive commas → keep only grammatically necessary ones

3. Add natural pauses with a single period or comma where a human would breathe.

4. For Hinglish: Hindi words get full spellings. English words stay unchanged.

5. If the input is already perfect, return it unchanged.

OUTPUT FORMAT:
Return ONLY valid JSON with exactly these keys:
- enhanced_greeting
- enhanced_fallback  
- enhanced_ending

If a field is empty in the input, return empty string for that field.

DO NOT add any explanation. DO NOT wrap in markdown. ONLY return the valid JSON object."""

    messages_text = f"""Enhance these messages for perfect TTS pronunciation and return in JSON format:

GREETING: {req.greeting or '(empty)'}
FALLBACK: {req.fallback or '(empty)'}
ENDING: {req.ending or '(empty)'}"""

    fallback_result = {
        "enhanced_greeting": req.greeting or "",
        "enhanced_fallback": req.fallback or "",
        "enhanced_ending": req.ending or ""
    }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            res = await client.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"},
                json={
                    "model": os.getenv("GROQ_LLM_MODEL", "qwen/qwen3.8-27b"),
                    "messages": [
                        {"role": "system", "content": prompt},
                        {"role": "user", "content": messages_text}
                    ],
                    "temperature": 0.1,
                    "max_tokens": 1500,
                    "response_format": {"type": "json_object"}
                }
            )
            
            if res.status_code != 200:
                print(f"[Enhance Messages] Groq returned status {res.status_code}: {res.text}", flush=True)
                return fallback_result
                
            data = res.json()
            raw_content = data.get("choices", [{}])[0].get("message", {}).get("content", "{}")
            enhanced = json.loads(raw_content)
            return {
                "enhanced_greeting": enhanced.get("enhanced_greeting") or req.greeting or "",
                "enhanced_fallback": enhanced.get("enhanced_fallback") or req.fallback or "",
                "enhanced_ending": enhanced.get("enhanced_ending") or req.ending or ""
            }
    except Exception as err:
        print(f"[Enhance Messages] Exception during enhance: {err}", flush=True)
        return fallback_result

class LiveDemoReplyRequest(BaseModel):
    agent_id: Optional[str] = None
    agent_name: Optional[str] = "Vaakriti"
    personality: Optional[str] = "Warm & Consultative"
    system_prompt: Optional[str] = None
    language: Optional[str] = "hi-IN"
    user_message: str
    conversation_history: Optional[list] = None

@agents_router.post("/live-demo-reply")
async def live_demo_reply(req: LiveDemoReplyRequest):
    """
    Generate conversational reply for the homepage live demo call using the agent's real personality and instructions.
    """
    groq_key = os.getenv("GROQ_API_KEY")
    prompt = req.system_prompt
    
    # If no system prompt provided, pull from agents table if agent_id given
    if not prompt and req.agent_id:
        try:
            db_res = supabase_admin.table("agents").select("system_prompt, personality, name").eq("id", req.agent_id).limit(1).execute()
            if db_res.data and len(db_res.data) > 0:
                agent_row = db_res.data[0]
                prompt = agent_row.get("system_prompt")
                if not req.personality and agent_row.get("personality"):
                    req.personality = agent_row.get("personality")
        except Exception as e:
            print(f"[LiveDemoReply] Agent prompt fetch notice: {e}", flush=True)

    if not prompt:
        prompt = f"""You are {req.agent_name}, an autonomous Indian AI voice agent with personality: {req.personality}.
You speak natural Indian conversational language (fluent Hinglish or Hindi/English).
Keep responses concise, natural, conversational, and direct (1-2 sentences maximum) suitable for low-latency live telephone speech.
Do not use markdown, emojis, asterisks, or bullet points."""
    else:
        # Augment with spoken voice constraints
        prompt += f"\n\nVOICE CALL CONSTRAINTS: You are on a live voice call. Keep responses concise (1 to 2 sentences), natural, conversational, and direct for speech synthesis. Do NOT output markdown, bullet points, asterisks, or emojis."

    messages = [{"role": "system", "content": prompt}]
    
    if req.conversation_history and isinstance(req.conversation_history, list):
        for msg in req.conversation_history[-6:]:
            role = "assistant" if msg.get("speaker") != "You" else "user"
            messages.append({"role": role, "content": msg.get("text", "")})
            
    messages.append({"role": "user", "content": req.user_message})

    # Call LLM via Groq or fallback
    if groq_key:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"},
                    json={
                        "model": os.getenv("GROQ_LLM_MODEL", "llama-3.3-70b-versatile"),
                        "messages": messages,
                        "temperature": 0.6,
                        "max_tokens": 120
                    }
                )
                if res.status_code == 200:
                    data = res.json()
                    reply_text = data.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
                    # Clean any asterisks or formatting
                    reply_text = reply_text.replace("*", "").replace("#", "").strip()
                    if reply_text:
                        return {"success": True, "reply": reply_text}
        except Exception as err:
            print(f"[LiveDemoReply] Groq exception: {err}", flush=True)

    # Clean default conversational fallback
    fallback_reply = f"Thank you for sharing that. As {req.agent_name}, I am fully calibrated to handle complex enterprise inquiries with real-time Indian conversational precision."
    return {"success": True, "reply": fallback_reply}

# --- EXOTEL INBOUND & OUTBOUND VOICE WEBHOOKS ---

@router.api_route("/webhooks/voice/exotel/{organization_id}", methods=["GET", "POST"])
@router.api_route("/webhooks/voice/exotel", methods=["GET", "POST"])
async def handle_exotel_voice_webhook(
    request: Request,
    organization_id: Optional[str] = "default"
):
    """
    Handle incoming & outbound Exotel voice webhooks and status callbacks.
    Exotel sends parameters via Form or Query parameters (CallSid, From, To, Status, RecordingUrl, etc.).
    """
    try:
        form_data = {}
        content_type = request.headers.get("content-type", "")
        if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
            form = await request.form()
            form_data = dict(form)
        else:
            try:
                form_data = await request.json()
            except Exception:
                form_data = dict(request.query_params)

        call_sid = form_data.get("CallSid") or form_data.get("call_sid") or request.query_params.get("CallSid") or str(uuid.uuid4())
        from_number = form_data.get("CallFrom") or form_data.get("From") or form_data.get("from") or request.query_params.get("From") or request.query_params.get("CallFrom") or "Unknown"
        to_number = form_data.get("CallTo") or form_data.get("To") or form_data.get("to") or form_data.get("DialWhomNumber") or request.query_params.get("To") or request.query_params.get("CallTo") or "Unknown"
        call_status = form_data.get("Status") or form_data.get("CallStatus") or request.query_params.get("Status") or "in-progress"
        duration = int(form_data.get("DialCallDuration") or form_data.get("Legs[0][Duration]") or form_data.get("Duration") or 0)
        recording_url = form_data.get("RecordingUrl") or form_data.get("recording_url") or request.query_params.get("RecordingUrl")

        agent_id = request.query_params.get("agent_id") or form_data.get("CustomField")
        contact_id = request.query_params.get("contact_id")
        matched_org_id = None

        # Resolve assigned agent and organization from destination phone number for inbound calls
        if not agent_id and to_number != "Unknown":
            try:
                clean_to = to_number.replace("+", "").strip()
                def _find_exotel_agent():
                    p_res = supabase_admin.table("phone_numbers")\
                        .select("id, assigned_agent_id, organization_id, assigned_org_id")\
                        .or_(f"phone_number.eq.{to_number},phone_number.eq.+{clean_to},phone_number.eq.{clean_to}")\
                        .limit(1)\
                        .execute()
                    if p_res.data and len(p_res.data) > 0:
                        row = p_res.data[0]
                        f_org = row.get("assigned_org_id") or row.get("organization_id")
                        if row.get("assigned_agent_id"):
                            a_res = supabase_admin.table("agents").select("*").eq("id", row["assigned_agent_id"]).maybe_single().execute()
                            if a_res.data:
                                return a_res.data, f_org
                        m_res = supabase_admin.table("agent_phone_numbers").select("agent_id").eq("phone_number_id", row["id"]).limit(1).execute()
                        if m_res.data and len(m_res.data) > 0:
                            a_res = supabase_admin.table("agents").select("*").eq("id", m_res.data[0]["agent_id"]).maybe_single().execute()
                            if a_res.data:
                                return a_res.data, f_org
                    lookup = supabase_admin.table("agents").select("*").or_(f"phone_number.eq.{to_number},phone_number.eq.+{clean_to},phone_number.eq.{clean_to}").limit(1).execute()
                    if lookup.data and len(lookup.data) > 0:
                        return lookup.data[0], lookup.data[0].get("organization_id")
                    return None, None

                exo_agent, matched_org = await asyncio.to_thread(_find_exotel_agent)
                if exo_agent:
                    agent_id = exo_agent.get("id")
                    matched_org_id = matched_org
            except Exception as e:
                print(f"[Exotel Lookup Error] {e}", flush=True)

        target_org_id = organization_id if (organization_id and organization_id != "default") else matched_org_id

        # Rate Limiting & Concurrency Guard: Limit to 10 concurrent calls per organization & prevent abuse
        is_inbound = not request.query_params.get("agent_id") and not contact_id
        if is_inbound:
            # 1. Abuse prevention: protect against rapid-fire caller spam and destination floods
            is_abusive, abuse_reason = await inbound_call_guard.check_abuse(from_number, to_number)
            if is_abusive:
                print(f"[Exotel Webhook] Inbound call blocked for abuse ({abuse_reason}): From {from_number} -> To {to_number}", flush=True)
                def _log_abuse_exotel():
                    supabase_admin.table("voice_calls").insert({
                        "agent_id": agent_id,
                        "organization_id": target_org_id if target_org_id != "default" else None,
                        "caller_phone": from_number,
                        "status": "rejected",
                        "started_at": datetime.utcnow().isoformat(),
                        "ended_at": datetime.utcnow().isoformat(),
                        "duration_seconds": 0,
                        "metadata": {
                            "provider_call_id": call_sid,
                            "direction": "inbound",
                            "from_number": from_number,
                            "to_number": to_number,
                            "rejection_reason": abuse_reason
                        }
                    }).execute()
                asyncio.create_task(asyncio.to_thread(_log_abuse_exotel))

                abuse_exoml = """<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say>We are experiencing an unusually high volume of calls. Please try again later.</Say>
    <Hangup/>
</Response>"""
                return Response(content=abuse_exoml.strip(), media_type="application/xml")

            # 2. Concurrency limit: max 10 concurrent calls per organization (or per destination line)
            try:
                def _check_exotel_concurrency():
                    active_window = (datetime.utcnow() - timedelta(hours=2)).isoformat()
                    query = supabase_admin.table("voice_calls")\
                        .select("id", count="exact")\
                        .eq("status", "in_progress")\
                        .gte("started_at", active_window)
                    if target_org_id and target_org_id != "default":
                        query = query.eq("organization_id", target_org_id)
                    else:
                        query = query.or_(f"agent_number.eq.{to_number},metadata->>to_number.eq.{to_number}")
                    res = query.execute()
                    return res.count or 0

                active_count = await asyncio.to_thread(_check_exotel_concurrency)
                if active_count >= 10:
                    print(f"[Exotel Webhook] Inbound call queued/rejected: Concurrency limit reached ({active_count}/10) for org {target_org_id or to_number}", flush=True)
                    def _log_busy_exotel():
                        supabase_admin.table("voice_calls").insert({
                            "agent_id": agent_id,
                            "organization_id": target_org_id if target_org_id != "default" else None,
                            "caller_phone": from_number,
                            "status": "busy",
                            "started_at": datetime.utcnow().isoformat(),
                            "ended_at": datetime.utcnow().isoformat(),
                            "duration_seconds": 0,
                            "metadata": {
                                "provider_call_id": call_sid,
                                "direction": "inbound",
                                "from_number": from_number,
                                "to_number": to_number,
                                "rejection_reason": "concurrency_limit_exceeded",
                                "active_calls_count": active_count
                            }
                        }).execute()
                    asyncio.create_task(asyncio.to_thread(_log_busy_exotel))

                    busy_exoml = """<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say>All agents are busy. Please hold while we connect you.</Say>
    <Pause length="4"/>
    <Say>All agents are currently busy assisting other callers. Please try again in a few moments.</Say>
    <Hangup/>
</Response>"""
                    return Response(content=busy_exoml.strip(), media_type="application/xml")
            except Exception as conc_err:
                print(f"[Exotel Concurrency Check Error] {conc_err}", flush=True)

        room_name = request.query_params.get("room_name") or (f"exotel--{agent_id or 'noagent'}--{call_sid}" if is_inbound else f"exotel--{call_sid}")

        print(f"[Exotel Webhook] Call: {call_sid} | From: {from_number} -> To: {to_number} | Status: {call_status} | Org: {target_org_id or organization_id}", flush=True)

        async def _async_record_exotel():
            try:
                # Upsert to voice_calls
                supabase_admin.table("voice_calls").upsert({
                    "organization_id": target_org_id if target_org_id != "default" else None,
                    "provider_call_id": call_sid,
                    "caller_number": from_number,
                    "agent_number": to_number,
                    "direction": "inbound" if is_inbound else "outbound",
                    "status": "completed" if call_status.lower() in ["completed", "terminated"] else call_status.lower(),
                    "duration_seconds": duration,
                    "recording_url": recording_url,
                    "metadata": {
                        "provider": "exotel",
                        "agent_id": agent_id,
                        "contact_id": contact_id,
                        "room_name": room_name,
                        "raw_status": call_status
                    }
                }, on_conflict="provider_call_id").execute()

                # Proactive fallback: fetch Exotel recording directly if call completed/terminated and recording_url is missing
                if call_status.lower() in ["completed", "terminated"] and not recording_url and call_sid:
                    async def _fetch_exotel_recording_bg(exo_csid: str):
                        await asyncio.sleep(4)
                        try:
                            from app.services.telephony.exotel_adapter import ExotelProvider
                            exo_adapter = ExotelProvider()
                            exo_rec = await exo_adapter.get_recording(exo_csid)
                            if exo_rec:
                                supabase_admin.table("voice_calls").update({"recording_url": exo_rec}).filter("metadata->>provider_call_id", "eq", exo_csid).execute()
                                print(f"[Exotel Webhook] Proactively fetched & stored recording for {exo_csid}: {exo_rec}", flush=True)
                        except Exception as ex_rec_err:
                            print(f"[Exotel Webhook] Proactive recording fetch notice for {exo_csid}: {ex_rec_err}", flush=True)
                    asyncio.create_task(_fetch_exotel_recording_bg(call_sid))

                if contact_id and call_status.lower() in ["completed", "in-progress", "busy", "no-answer", "failed"]:
                    stat_map = {
                        "completed": "answered",
                        "in-progress": "answered",
                        "busy": "busy",
                        "no-answer": "no_answer",
                        "failed": "failed"
                    }
                    updated_stat = stat_map.get(call_status.lower(), "answered")
                    supabase_admin.table("campaign_contacts").update({
                        "call_status": updated_stat,
                        "last_attempt_at": datetime.utcnow().isoformat()
                    }).eq("id", contact_id).execute()

                    # Check if campaign has finished all contacts
                    try:
                        cc_row = supabase_admin.table("campaign_contacts").select("campaign_id").eq("id", contact_id).limit(1).execute()
                        if cc_row.data and cc_row.data[0].get("campaign_id"):
                            ex_camp_id = cc_row.data[0]["campaign_id"]
                            rem = supabase_admin.table("campaign_contacts").select("id").eq("campaign_id", ex_camp_id).in_("call_status", ["pending", "dialing"]).limit(1).execute()
                            if not rem.data:
                                supabase_admin.table("campaigns").update({
                                    "status": "completed",
                                    "completed_at": datetime.utcnow().isoformat()
                                }).eq("id", ex_camp_id).execute()
                                print(f"[Exotel Webhook] Campaign {ex_camp_id} marked completed, dispatching report...", flush=True)
                                from app.services.campaign_service import CampaignService
                                asyncio.create_task(CampaignService.dispatch_campaign_report(ex_camp_id))
                    except Exception as comp_err:
                        print(f"[Exotel Webhook] Campaign completion check error: {comp_err}", flush=True)
            except Exception as e:
                print(f"[Exotel Webhook DB Error] {e}", flush=True)

        asyncio.create_task(_async_record_exotel())

        # Return ExoML Response
        exoml_response = """<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say>Thank you for connecting with Vaakriti AI.</Say>
    <Pause length="10" />
</Response>"""
        return Response(content=exoml_response.strip(), media_type="application/xml")
    except Exception as e:
        print(f"[Exotel Webhook Error] {e}", flush=True)
        fallback = """<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say>Thank you for connecting with Vaakriti AI.</Say>
</Response>"""
        return Response(content=fallback, media_type="application/xml")


# --- SARVAM INBOUND & OUTBOUND VOICE WEBHOOKS ---

@router.api_route("/webhooks/voice/sarvam/{organization_id}", methods=["GET", "POST"])
@router.api_route("/webhooks/voice/sarvam", methods=["GET", "POST"])
async def handle_sarvam_voice_webhook(
    request: Request,
    organization_id: Optional[str] = "default"
):
    """
    Handle incoming & outbound Sarvam AI voice webhooks, event updates, and call recordings.
    Supports both JSON payloads and Form submissions.
    """
    try:
        data = {}
        content_type = request.headers.get("content-type", "")
        if "application/json" in content_type:
            try:
                data = await request.json()
            except Exception:
                data = dict(request.query_params)
        elif "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
            try:
                form = await request.form()
                data = dict(form)
            except Exception:
                data = dict(request.query_params)
        else:
            try:
                data = await request.json()
            except Exception:
                data = dict(request.query_params)

        agent_vars = data.get("agent_variables") or {}
        transcript_raw = data.get("transcript") or data.get("full_transcript") or data.get("messages")
        transcript_text = ""
        if isinstance(transcript_raw, list):
            transcript_text = "\n".join([
                f"{m.get('role', 'user').capitalize()}: {m.get('content', '')}"
                for m in transcript_raw if isinstance(m, dict)
            ])
        elif isinstance(transcript_raw, str):
            transcript_text = transcript_raw

        call_summary = (
            data.get("call_summary")
            or data.get("summary")
            or agent_vars.get("call_summary")
            or "Outbound call completed via Shubh"
        )
        caller_name = (
            agent_vars.get("user_name")
            or data.get("user_name")
            or data.get("contact_name")
            or data.get("caller_name")
            or "Contact"
        )

        call_id = data.get("call_id") or data.get("CallSid") or data.get("attempt_id") or data.get("id") or str(uuid.uuid4())
        from_number = (
            data.get("from")
            or data.get("caller")
            or data.get("From")
            or data.get("user_contact")
            or data.get("caller_phone")
            or request.query_params.get("from")
            or "Unknown"
        )
        to_number = data.get("to") or data.get("callee") or data.get("To") or request.query_params.get("to") or "+917965481258"
        call_status = data.get("status") or data.get("event") or data.get("CallStatus") or "completed"
        duration = int(float(data.get("duration") or data.get("duration_in_seconds") or data.get("duration_seconds") or 0))
        recording_url = data.get("recording_url") or data.get("audio_url")

        agent_id = request.query_params.get("agent_id") or data.get("agent_id")
        contact_id = request.query_params.get("contact_id") or data.get("contact_id")
        matched_org_id = None
        matched_user_id = None

        print(f"[Sarvam Webhook] Received call: {call_id} | From: {from_number} -> To: {to_number} | Status: {call_status}", flush=True)

        clean_to = to_number.replace("+", "").strip()
        last10_to = clean_to[-10:] if len(clean_to) >= 10 else clean_to
        clean_from = from_number.replace("+", "").strip()
        last10_from = clean_from[-10:] if len(clean_from) >= 10 else clean_from

        if not agent_id:
            try:
                def _find_sarvam_agent():
                    # 1. Match inbound destination number
                    p_res = supabase_admin.table("phone_numbers")\
                        .select("id, assigned_agent_id, organization_id, assigned_org_id, phone_number")\
                        .or_(f"phone_number.eq.{to_number},phone_number.eq.+{clean_to},phone_number.eq.{clean_to},phone_number.eq.{last10_to}")\
                        .limit(1)\
                        .execute()
                    if p_res.data and len(p_res.data) > 0:
                        row = p_res.data[0]
                        f_org = row.get("assigned_org_id") or row.get("organization_id")
                        if row.get("assigned_agent_id"):
                            a_res = supabase_admin.table("agents").select("id, organization_id, user_id, name").eq("id", row["assigned_agent_id"]).maybe_single().execute()
                            if a_res.data:
                                return a_res.data, f_org, a_res.data.get("user_id")
                        m_res = supabase_admin.table("agent_phone_numbers").select("agent_id").eq("phone_number_id", row["id"]).limit(1).execute()
                        if m_res.data and len(m_res.data) > 0:
                            a_res = supabase_admin.table("agents").select("id, organization_id, user_id, name").eq("id", m_res.data[0]["agent_id"]).maybe_single().execute()
                            if a_res.data:
                                return a_res.data, f_org, a_res.data.get("user_id")

                    # 2. Check agents table phone_number column
                    lookup = supabase_admin.table("agents").select("id, organization_id, user_id, name").or_(f"phone_number.eq.{to_number},phone_number.eq.+{clean_to},phone_number.eq.{clean_to},phone_number.eq.{last10_to}").limit(1).execute()
                    if lookup.data and len(lookup.data) > 0:
                        return lookup.data[0], lookup.data[0].get("organization_id"), lookup.data[0].get("user_id")

                    # 3. If outbound call, match from_number
                    if from_number and from_number != "Unknown":
                        p_from = supabase_admin.table("phone_numbers")\
                            .select("id, assigned_agent_id, organization_id, assigned_org_id, phone_number")\
                            .or_(f"phone_number.eq.{from_number},phone_number.eq.+{clean_from},phone_number.eq.{clean_from},phone_number.eq.{last10_from}")\
                            .limit(1)\
                            .execute()
                        if p_from.data and len(p_from.data) > 0:
                            f_row = p_from.data[0]
                            f_org = f_row.get("assigned_org_id") or f_row.get("organization_id")
                            if f_row.get("assigned_agent_id"):
                                a_res = supabase_admin.table("agents").select("id, organization_id, user_id, name").eq("id", f_row["assigned_agent_id"]).maybe_single().execute()
                                if a_res.data:
                                    return a_res.data, f_org, a_res.data.get("user_id")

                    return None, None, None

                srv_agent, matched_org, matched_user = await asyncio.to_thread(_find_sarvam_agent)
                if srv_agent:
                    agent_id = srv_agent.get("id")
                    matched_org_id = matched_org or srv_agent.get("organization_id")
                    matched_user_id = matched_user or srv_agent.get("user_id")
            except Exception as e:
                print(f"[Sarvam Lookup Error] {e}", flush=True)
        else:
            # agent_id is provided, resolve organization and user directly from agent
            try:
                def _get_agent_info():
                    res = supabase_admin.table("agents").select("id, organization_id, user_id, name").eq("id", agent_id).maybe_single().execute()
                    return res.data if res else None
                a_info = await asyncio.to_thread(_get_agent_info)
                if a_info:
                    matched_org_id = a_info.get("organization_id")
                    matched_user_id = a_info.get("user_id")
            except Exception as e:
                print(f"[Sarvam Agent Lookup Error] {e}", flush=True)

        target_org = (organization_id if (organization_id and organization_id != "default") else None) or matched_org_id
        target_user = matched_user_id
        if not target_user and target_org:
            try:
                def _get_org_owner():
                    u_res = supabase_admin.table("profiles").select("id").eq("organization_id", target_org).limit(1).execute()
                    return u_res.data[0]["id"] if (u_res.data and len(u_res.data) > 0) else None
                target_user = await asyncio.to_thread(_get_org_owner)
            except Exception:
                pass

        async def _async_record_sarvam():
            try:
                stat_normalized = "completed" if call_status.lower() in ["completed", "terminated", "ended"] else "in_progress" if call_status.lower() in ["in-progress", "connected", "answered"] else call_status.lower()
                
                # Resolve call direction and phone assignments:
                # If from_number is one of our system/agent numbers or contact_id is provided, it is an OUTBOUND call
                system_numbers = ["+917965481258", "917965481258", "7965481258", "+917965481738", "917965481738", "7965481738"]
                is_outbound_call = bool(contact_id) or any(sn in str(from_number).replace(" ", "") for sn in system_numbers)
                
                final_caller_phone = to_number if is_outbound_call else from_number
                final_agent_phone = from_number if is_outbound_call else to_number
                final_direction = "outbound" if is_outbound_call else "inbound"

                # 1. Upsert voice_calls
                call_upsert_res = supabase_admin.table("voice_calls").upsert({
                    "user_id": target_user,
                    "organization_id": target_org if target_org != "default" else None,
                    "agent_id": agent_id,
                    "provider_call_id": call_id,
                    "session_id": call_id,
                    "caller_name": caller_name,
                    "caller_phone": final_caller_phone,
                    "agent_number": final_agent_phone,
                    "direction": final_direction,
                    "status": stat_normalized,
                    "duration_seconds": duration,
                    "recording_url": recording_url,
                    "transcript": transcript_text,
                    "call_summary": call_summary,
                    "metadata": {
                        "provider": "sarvam",
                        "agent_id": agent_id,
                        "contact_id": contact_id,
                        "raw_status": call_status,
                        "agent_variables": agent_vars
                    }
                }, on_conflict="provider_call_id").execute()

                saved_call_id = call_upsert_res.data[0]["id"] if (call_upsert_res.data and len(call_upsert_res.data) > 0) else None

                # 2. Upsert leads
                if from_number and from_number != "Unknown":
                    lead_payload = {
                        "user_id": target_user,
                        "organization_id": target_org if target_org != "default" else None,
                        "agent_id": agent_id,
                        "full_name": caller_name,
                        "phone": from_number,
                        "status": "qualified",
                        "stage": "contacted",
                        "interest_level": "high",
                        "source": "voice_demo",
                        "notes": call_summary,
                        "call_summary": call_summary,
                        "call_id": saved_call_id
                    }
                    lead_query = supabase_admin.table("leads").select("id").eq("phone", from_number)
                    if target_user:
                        lead_query = lead_query.eq("user_id", target_user)
                    exist_lead = lead_query.execute()
                    if exist_lead.data:
                        supabase_admin.table("leads").update(lead_payload).eq("id", exist_lead.data[0]["id"]).execute()
                    else:
                        supabase_admin.table("leads").insert(lead_payload).execute()

                    # 3. Upsert customer_contacts
                    cust_payload = {
                        "organization_id": target_org,
                        "full_name": caller_name,
                        "phone_number": from_number,
                        "total_calls": 1,
                        "notes": call_summary,
                        "tags": ["sarvam_outbound", "preview_requested"]
                    }
                    cust_query = supabase_admin.table("customer_contacts").select("id").eq("phone_number", from_number)
                    if target_org and target_org != "default":
                        cust_query = cust_query.eq("organization_id", target_org)
                    exist_cust = cust_query.execute()
                    if exist_cust.data:
                        supabase_admin.table("customer_contacts").update(cust_payload).eq("id", exist_cust.data[0]["id"]).execute()
                    else:
                        supabase_admin.table("customer_contacts").insert(cust_payload).execute()

                # 4. Update campaign_contacts (Check contact_id, to_number, and from_number)
                stat_map = {
                    "completed": "answered",
                    "ended": "answered",
                    "answered": "answered",
                    "in-progress": "answered",
                    "connected": "answered",
                    "busy": "busy",
                    "failed": "failed",
                    "no-answer": "no_answer"
                }
                target_status = stat_map.get(call_status.lower(), "answered")
                camp_data_update = {
                    "call_status": target_status,
                    "call_id": saved_call_id,
                    "last_attempt_at": datetime.utcnow().isoformat()
                }

                clean_to_digits = re.sub(r"\D", "", str(to_number or ""))
                clean_to_10 = clean_to_digits[-10:] if len(clean_to_digits) >= 10 else clean_to_digits
                clean_from_digits = re.sub(r"\D", "", str(from_number or ""))
                clean_from_10 = clean_from_digits[-10:] if len(clean_from_digits) >= 10 else clean_from_digits

                matched_campaign_id = None
                if contact_id:
                    supabase_admin.table("campaign_contacts").update(camp_data_update).eq("id", contact_id).execute()
                    c_lookup = supabase_admin.table("campaign_contacts").select("campaign_id").eq("id", contact_id).limit(1).execute()
                    if c_lookup.data and len(c_lookup.data) > 0:
                        matched_campaign_id = c_lookup.data[0].get("campaign_id")
                elif clean_to_10:
                    supabase_admin.table("campaign_contacts").update(camp_data_update).ilike("phone", f"%{clean_to_10}%").execute()
                    c_lookup = supabase_admin.table("campaign_contacts").select("campaign_id").ilike("phone", f"%{clean_to_10}%").order("last_attempt_at", desc=True).limit(1).execute()
                    if c_lookup.data and len(c_lookup.data) > 0:
                        matched_campaign_id = c_lookup.data[0].get("campaign_id")
                elif clean_from_10:
                    supabase_admin.table("campaign_contacts").update(camp_data_update).ilike("phone", f"%{clean_from_10}%").execute()
                    c_lookup = supabase_admin.table("campaign_contacts").select("campaign_id").ilike("phone", f"%{clean_from_10}%").order("last_attempt_at", desc=True).limit(1).execute()
                    if c_lookup.data and len(c_lookup.data) > 0:
                        matched_campaign_id = c_lookup.data[0].get("campaign_id")

                    if matched_campaign_id:
                        try:
                            contacts_all = supabase_admin.table("campaign_contacts").select("call_status").eq("campaign_id", matched_campaign_id).execute()
                            rows = contacts_all.data or []
                            num_called = sum(1 for r in rows if r.get("call_status") != "pending")
                            num_connected = sum(1 for r in rows if r.get("call_status") in ("answered", "completed"))
                            supabase_admin.table("campaigns").update({
                                "contacts_called": num_called,
                                "contacts_connected": num_connected,
                                "leads_generated": num_connected
                            }).eq("id", matched_campaign_id).execute()
                        except Exception as c_stat_err:
                            print(f"[Sarvam Webhook] Failed to update campaign stats: {c_stat_err}", flush=True)

                # 5. WhatsApp Auto-Bridge & In-Call Payment Closing (Call-to-Cash Phase 2)
                # If caller asked for WhatsApp / preview or if duration > 10s:
                if from_number and from_number.startswith("+"):
                    try:
                        from app.services.integration_executor import IntegrationExecutor
                        executor = IntegrationExecutor()

                        # Check if tenant has active payout credentials (UPI / payment link / QR)
                        payout_row = None
                        org_check = target_org if target_org != "default" else None
                        if org_check or target_user:
                            p_query = supabase_admin.table("tenant_payout_credentials").select("*").eq("is_active", True).eq("consent_attested", True)
                            if org_check:
                                p_query = p_query.eq("organization_id", org_check)
                            elif target_user:
                                p_query = p_query.eq("user_id", target_user)
                            p_res = p_query.maybe_single().execute()
                            payout_row = p_res.data if p_res else None

                        # Check if payment details were explicitly requested by customer
                        text_to_check = ((transcript_text or "") + " " + (call_summary or "")).lower()
                        explicit_payment_requests = [
                            "payment link", "upi link", "qr code", "advance payment", "pay now",
                            "send payment", "send upi", "payment bhej do", "upi bhej do", "link bhej do payment",
                            "advance bhej do", "payment kar deta", "payment kar doon"
                        ]
                        payment_discussed = any(w in text_to_check for w in explicit_payment_requests)

                        if payout_row and payment_discussed:
                            amt_match = re.search(r'(?:rs\.?|inr|₹)\s*([\d,]+)', text_to_check)
                            amount_val = amt_match.group(1).replace(",", "") if amt_match else ""

                            asyncio.create_task(
                                executor.dispatch_payment_request(
                                    agent_id=agent_id or "default",
                                    payment_data={
                                        "contact_phone": from_number,
                                        "amount": amount_val,
                                        "item_description": (call_summary[:100] if call_summary else "Order / Booking Confirmation"),
                                        "organization_id": org_check,
                                        "user_id": target_user,
                                        "call_id": saved_call_id or call_id,
                                        "payout": payout_row
                                    }
                                )
                            )
                            print(f"[Sarvam Webhook] Dispatched Call-to-Cash payment details to {from_number}", flush=True)
                        else:
                            preview_msg = (
                                f"Namaste {caller_name} ji! Thank you for speaking with our AI assistant on call. "
                                f"Here is your Vaakriti AI product preview and consultation link: https://vaakriti.com/demo. "
                                f"Feel free to reply here if you'd like to schedule your team onboarding."
                            )
                            asyncio.create_task(
                                executor._send_whatsapp(
                                    config={},
                                    message=preview_msg,
                                    data={
                                        "contact_phone": from_number,
                                        "event_type": "post_call_followup",
                                        "recipient_type": "customer",
                                        "whatsapp_opt_in": True
                                    }
                                )
                            )
                            print(f"[Sarvam Webhook] Dispatched post-call WhatsApp follow-up to {from_number}", flush=True)
                    except Exception as wa_err:
                        print(f"[Sarvam Webhook WhatsApp Error] {wa_err}", flush=True)

            except Exception as e:
                print(f"[Sarvam Webhook DB Error] {e}", flush=True)

        asyncio.create_task(_async_record_sarvam())

        return JSONResponse(content={
            "status": "success",
            "provider": "sarvam",
            "call_id": call_id,
            "message": "Call handled by Vaakriti AI voice pipeline"
        })
    except Exception as e:
        print(f"[Sarvam Webhook Error] {e}", flush=True)
        return JSONResponse(status_code=500, content={"error": str(e)})


# --- TWILIO INBOUND & OUTBOUND VOICE WEBHOOKS ---

@router.api_route("/webhooks/voice/twilio/{organization_id}", methods=["GET", "POST"])
@router.api_route("/webhooks/voice/twilio", methods=["GET", "POST"])
@router.api_route("/twiml/inbound", methods=["GET", "POST"])
@router.api_route("/twiml/outbound/{organization_id}", methods=["GET", "POST"])
async def handle_twilio_voice_webhook(
    request: Request,
    organization_id: Optional[str] = "default"
):
    """
    Handle incoming & outbound Twilio voice webhooks.
    Logs call in voice_calls table, spawns AI agent, and returns TwiML instructions.
    """
    if organization_id == "recording":
        return await handle_twilio_voice_recording(request, "default")
    if organization_id == "status":
        return await handle_twilio_voice_status(request, "default")

    try:
        form_data = {}
        content_type = request.headers.get("content-type", "")
        if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
            form = await request.form()
            form_data = dict(form)
        else:
            try:
                form_data = await request.json()
            except Exception:
                form_data = dict(request.query_params)

        call_sid = form_data.get("CallSid") or form_data.get("call_sid") or str(uuid.uuid4())
        from_number = form_data.get("From") or form_data.get("from") or "Unknown"
        to_number = form_data.get("To") or form_data.get("to") or "+12282950908"
        direction = form_data.get("Direction") or "inbound"
        call_status = form_data.get("CallStatus") or "in-progress"

        print(f"[Twilio Webhook] Received call: {call_sid} | From: {from_number} -> To: {to_number} | Direction: {direction} | Status: {call_status}", flush=True)

        # Task 12: Check if dialed number is in grace_period or hold_period (Master Plan Section 18.7)
        if direction == "inbound":
            try:
                from app.services.number_lifecycle_service import NumberLifecycleService
                lifecycle_service = NumberLifecycleService()
                is_lifecycle, neutral_twiml, _ = lifecycle_service.check_inbound_call_lifecycle(to_number, from_number)
                if is_lifecycle:
                    print(f"[Twilio Webhook] Inbound call intercepted by Number Lifecycle ({to_number} is in grace/hold period). Playing neutral message.", flush=True)
                    return Response(content=neutral_twiml, media_type="application/xml")
            except Exception as nl_err:
                print(f"[Twilio Webhook] Number lifecycle check error: {nl_err}", flush=True)

        # 1. Fast path: Extract agent_id & contact_id from query params
        agent_id = request.query_params.get("agent_id")
        contact_id = request.query_params.get("contact_id")
        requested_room = request.query_params.get("room_name") or form_data.get("room_name")
        agent_data = None

        matched_phone_org = None
        if not agent_id:
            # Fallback: Inbound call lookup (must be non-blocking)
            try:
                clean_to = to_number.replace("+", "").strip()
                def _find_agent():
                    nonlocal matched_phone_org
                    phone_res = supabase_admin.table("phone_numbers")\
                        .select("id, assigned_agent_id, organization_id, assigned_org_id")\
                        .or_(f"phone_number.eq.{to_number},phone_number.eq.+{clean_to},phone_number.eq.{clean_to}")\
                        .limit(1)\
                        .execute()
                    if phone_res.data and len(phone_res.data) > 0:
                        row = phone_res.data[0]
                        matched_phone_org = row.get("assigned_org_id") or row.get("organization_id")
                        if row.get("assigned_agent_id"):
                            a_res = supabase_admin.table("agents").select("*").eq("id", row["assigned_agent_id"]).maybe_single().execute()
                            if a_res.data:
                                return a_res.data
                        p_id = row["id"]
                        m_res = supabase_admin.table("agent_phone_numbers").select("agent_id").eq("phone_number_id", p_id).limit(1).execute()
                        if m_res.data and len(m_res.data) > 0:
                            a_res = supabase_admin.table("agents").select("*").eq("id", m_res.data[0]["agent_id"]).maybe_single().execute()
                            if a_res.data:
                                return a_res.data

                    lookup = supabase_admin.table("agents").select("*").or_(f"phone_number.eq.{to_number},phone_number.eq.+{clean_to},phone_number.eq.{clean_to}").limit(1).execute()
                    if lookup.data and len(lookup.data) > 0:
                        return lookup.data[0]
                    any_agent = supabase_admin.table("agents").select("*").limit(1).execute()
                    return any_agent.data[0] if any_agent.data else None

                agent_data = await asyncio.to_thread(_find_agent)
                if agent_data:
                    agent_id = agent_data.get("id")
            except Exception as e:
                print(f"[Twilio Lookup Error] {e}", flush=True)

        target_org = organization_id if (organization_id and organization_id != "default") else (agent_data.get("organization_id") if agent_data else matched_phone_org)

        # Rate Limiting & Concurrency Guard: Limit to 10 concurrent calls per organization & prevent abuse
        if direction == "inbound":
            # 1. Abuse prevention: protect against rapid-fire caller spam and destination floods
            is_abusive, abuse_reason = await inbound_call_guard.check_abuse(from_number, to_number)
            if is_abusive:
                print(f"[Twilio Webhook] Inbound call blocked for abuse ({abuse_reason}): From {from_number} -> To {to_number}", flush=True)
                def _log_abuse_twilio():
                    supabase_admin.table("voice_calls").insert({
                        "agent_id": agent_id,
                        "organization_id": target_org,
                        "caller_phone": from_number,
                        "provider_call_id": call_sid,
                        "session_id": call_sid,
                        "status": "rejected",
                        "started_at": datetime.utcnow().isoformat(),
                        "ended_at": datetime.utcnow().isoformat(),
                        "duration_seconds": 0,
                        "metadata": {
                            "provider_call_id": call_sid,
                            "direction": "inbound",
                            "from_number": from_number,
                            "to_number": to_number,
                            "rejection_reason": abuse_reason
                        }
                    }).execute()
                asyncio.create_task(asyncio.to_thread(_log_abuse_twilio))

                abuse_twiml = """<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say voice="Polly.Aditi">We are experiencing an unusually high volume of calls. Please try again later.</Say>
    <Hangup/>
</Response>"""
                return Response(content=abuse_twiml.strip(), media_type="application/xml")

            # 2. Concurrency limit: max 10 concurrent calls per organization (or per destination line)
            try:
                def _check_twilio_concurrency():
                    active_window = (datetime.utcnow() - timedelta(hours=2)).isoformat()
                    query = supabase_admin.table("voice_calls")\
                        .select("id", count="exact")\
                        .eq("status", "in_progress")\
                        .gte("started_at", active_window)
                    if target_org:
                        query = query.eq("organization_id", target_org)
                    else:
                        query = query.or_(f"caller_phone.eq.{to_number},metadata->>to_number.eq.{to_number}")
                    res = query.execute()
                    return res.count or 0

                active_count = await asyncio.to_thread(_check_twilio_concurrency)
                if active_count >= 10:
                    print(f"[Twilio Webhook] Inbound call queued/rejected: Concurrency limit reached ({active_count}/10) for org {target_org or to_number}", flush=True)
                    def _log_busy_twilio():
                        supabase_admin.table("voice_calls").insert({
                            "agent_id": agent_id,
                            "organization_id": target_org,
                            "caller_phone": from_number,
                            "provider_call_id": call_sid,
                            "session_id": call_sid,
                            "status": "busy",
                            "started_at": datetime.utcnow().isoformat(),
                            "ended_at": datetime.utcnow().isoformat(),
                            "duration_seconds": 0,
                            "metadata": {
                                "provider_call_id": call_sid,
                                "direction": "inbound",
                                "from_number": from_number,
                                "to_number": to_number,
                                "rejection_reason": "concurrency_limit_exceeded",
                                "active_calls_count": active_count
                            }
                        }).execute()
                    asyncio.create_task(asyncio.to_thread(_log_busy_twilio))

                    busy_twiml = """<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say voice="Polly.Aditi">All agents are busy. Please hold while we connect you.</Say>
    <Pause length="4"/>
    <Say voice="Polly.Aditi">All agents are currently busy assisting other callers. Please try again in a few moments.</Say>
    <Hangup/>
</Response>"""
                    return Response(content=busy_twiml.strip(), media_type="application/xml")
            except Exception as conc_err:
                print(f"[Twilio Concurrency Check Error] {conc_err}", flush=True)

        # Enforce Capabilities Matrix check for inbound calls
        if agent_data and direction == "inbound":
            agent_type = agent_data.get("agent_type", "voice")
            if agent_type == "lead_qualifier":
                print(f"[Twilio Webhook] Inbound call rejected for agent {agent_id} (type: {agent_type})", flush=True)
                rejection_twiml = """<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say voice="Polly.Joanna">Thank you for calling. This assistant is configured for outbound campaigns and callbacks only. Goodbye.</Say>
    <Hangup/>
</Response>"""
                return Response(content=rejection_twiml.strip(), media_type="application/xml")

        # 3. Create unique room name embedding agent_id & contact_id so workers know without DB race conditions
        if requested_room:
            room_name = requested_room
        elif agent_id:
            room_name = f"twilio--{agent_id}--{contact_id or 'nocontact'}--{call_sid}"
        else:
            room_name = f"twilio--noagent--nocontact--{call_sid}"

        # 2. Asynchronously log call record in background
        async def _async_setup_call():
            try:
                u_id = None
                o_id = organization_id if organization_id and organization_id != "default" else None
                if agent_id:
                    try:
                        a_res = await asyncio.to_thread(
                            supabase_admin.table("agents").select("user_id, organization_id").eq("id", agent_id).maybe_single().execute
                        )
                        if a_res.data:
                            u_id = a_res.data.get("user_id")
                            if not o_id:
                                o_id = a_res.data.get("organization_id")
                    except Exception:
                        pass

                existing = await asyncio.to_thread(
                    supabase_admin.table("voice_calls").select("id, metadata").eq("metadata->>provider_call_id", call_sid).limit(1).execute
                )
                if not existing.data:
                    call_record = {
                        "agent_id": agent_id,
                        "user_id": u_id,
                        "organization_id": o_id,
                        "caller_phone": to_number if direction == "outbound-api" else from_number,
                        "provider_call_id": call_sid,
                        "session_id": call_sid,
                        "status": "in_progress",
                        "started_at": datetime.utcnow().isoformat(),
                        "transcript": "",
                        "language_detected": "english",
                        "metadata": {
                            "provider_call_id": call_sid,
                            "session_id": call_sid,
                            "room_name": room_name,
                            "direction": direction,
                            "from_number": from_number,
                            "to_number": to_number,
                            "contact_id": contact_id
                        }
                    }
                    await asyncio.to_thread(supabase_admin.table("voice_calls").insert(call_record).execute)
                    print(f"[Twilio Voice] Logged call record: {call_sid} (room: {room_name})", flush=True)
                else:
                    existing_row = existing.data[0]
                    existing_meta = existing_row.get("metadata") or {}
                    if contact_id:
                        existing_meta["contact_id"] = contact_id
                    existing_meta["room_name"] = room_name
                    existing_meta["provider_call_id"] = call_sid
                    existing_meta["session_id"] = call_sid
                    await asyncio.to_thread(
                        supabase_admin.table("voice_calls").update({
                            "metadata": existing_meta
                        }).eq("id", existing_row["id"]).execute
                    )
                    print(f"[Twilio Voice] Updated existing call record: {call_sid} (room: {room_name})", flush=True)
                
                # When webhook fires (call answered by user), update campaign contact status to answered
                if contact_id:
                    try:
                        await asyncio.to_thread(
                            supabase_admin.table("campaign_contacts").update({
                                "call_status": "answered",
                                "last_attempt_at": datetime.utcnow().isoformat()
                            }).eq("id", contact_id).execute
                        )
                        print(f"[Twilio Voice] Marked contact {contact_id} as answered", flush=True)
                    except Exception as cc_ans_err:
                        print(f"[Twilio Voice] Failed to mark contact answered: {cc_ans_err}", flush=True)

                # For inbound calls, initiate real-time call recording for compliance & QA
                if direction == "inbound" and call_sid and not call_sid.startswith("mock") and not call_sid.startswith("test"):
                    try:
                        from app.services.telephony.twilio import TwilioProvider
                        tw_svc = TwilioProvider()
                        if getattr(tw_svc, "client", None):
                            wh_base = (os.getenv("TRINETRA_WEBHOOK_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "https://trinetra-ai-1-6f2n.onrender.com").strip()
                            rec_cb = f"{wh_base}/api/voice/webhooks/voice/twilio/recording/{target_org or 'default'}"
                            if "ngrok" in rec_cb:
                                rec_cb += "?ngrok-skip-browser-warning=true"
                            def _start_twilio_recording():
                                tw_svc.client.calls(call_sid).recordings.create(
                                    recording_status_callback=rec_cb,
                                    recording_status_callback_method="POST"
                                )
                            await asyncio.to_thread(_start_twilio_recording)
                            print(f"[Twilio Voice] Inbound call recording initiated for {call_sid}", flush=True)
                    except Exception as tw_rec_err:
                        print(f"[Twilio Voice] Inbound recording trigger info: {tw_rec_err}", flush=True)
            except Exception as db_err:
                print(f"[Twilio Voice DB Error] {db_err}", flush=True)

        asyncio.create_task(_async_setup_call())

        # 4. LiveKit AgentServer handles agent connection via entrypoint()
        print(f"[Twilio Webhook] Room: {room_name} | Agent: {agent_id}. LiveKit worker will connect agent via entrypoint.", flush=True)

        # 6. Return TwiML with Twilio Media Stream WebSocket Bridge
        webhook_base = (os.getenv("TRINETRA_WEBHOOK_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "https://trinetra-ai-1-6f2n.onrender.com").strip()
        ws_base = webhook_base.replace("https://", "wss://").replace("http://", "ws://")
        stream_url = f"{ws_base}/api/voice/webhooks/voice/twilio/stream/{room_name}"
        print(f"[Twilio Webhook] Returning TwiML pointing to Media Stream: {stream_url}", flush=True)

        
        twiml_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Connect>
        <Stream url="{stream_url}">
            <Parameter name="room_name" value="{room_name}" />
        </Stream>
    </Connect>
    <Pause length="3600" />
</Response>"""

        return Response(content=twiml_response.strip(), media_type="application/xml")
    except Exception as e:
        print(f"[Twilio Webhook Error] {e}\n{traceback.format_exc()}", flush=True)
        fallback = """<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say>Thank you for calling. Your call is connected to Vaakriti AI.</Say>
</Response>"""
        return Response(content=fallback, media_type="application/xml")


@router.api_route("/webhooks/voice/twilio/status/{organization_id}", methods=["GET", "POST"])
@router.api_route("/webhooks/voice/twilio/status", methods=["GET", "POST"])
async def handle_twilio_voice_status(
    request: Request,
    organization_id: Optional[str] = "default"
):
    """
    Handle Twilio call status callback (ringing, answered, completed).
    Updates voice_calls record with duration and final status.
    """
    try:
        form_data = {}
        content_type = request.headers.get("content-type", "")
        if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
            form = await request.form()
            form_data = dict(form)
        else:
            try:
                form_data = await request.json()
            except Exception:
                form_data = dict(request.query_params)

        call_sid = form_data.get("CallSid") or form_data.get("call_sid")
        call_status = form_data.get("CallStatus") or form_data.get("status") or "completed"
        duration = int(form_data.get("CallDuration") or form_data.get("duration") or 0)
        recording_url = form_data.get("RecordingUrl")

        print(f"[Twilio Status Webhook] Call: {call_sid} | Status: {call_status} | Duration: {duration}s", flush=True)

        if call_sid:
            if call_status in ["in-progress", "in_progress", "answered"]:
                final_voice_status = "in_progress"
            elif call_status == "completed":
                final_voice_status = "completed" if duration > 0 else "no_answer"
            elif call_status in ["no-answer", "no_answer"]:
                final_voice_status = "no_answer"
            elif call_status == "busy":
                final_voice_status = "busy"
            else:
                final_voice_status = "failed"

            update_payload = {
                "status": final_voice_status,
                "duration_seconds": duration,
                "ended_at": datetime.utcnow().isoformat()
            }
            if recording_url:
                if not recording_url.endswith(".mp3") and "twilio.com" in recording_url:
                    recording_url = f"{recording_url}.mp3"
                update_payload["recording_url"] = recording_url

            res = supabase_admin.table("voice_calls").update(update_payload).eq("metadata->>provider_call_id", call_sid).execute()
            if not getattr(res, "data", None):
                res = supabase_admin.table("voice_calls").update(update_payload).eq("metadata->>session_id", call_sid).execute()

            # Proactive fallback: fetch recording directly from Twilio REST API if not yet received via webhook
            if call_status == "completed" and not recording_url and call_sid and not call_sid.startswith("mock"):
                async def _fetch_twilio_recording_fallback(sid: str):
                    try:
                        await asyncio.sleep(4)
                        from app.services.telephony.twilio import TwilioProvider
                        tw_svc = TwilioProvider()
                        if getattr(tw_svc, "client", None):
                            recordings = await asyncio.to_thread(lambda: tw_svc.client.calls(sid).recordings.list())
                            if recordings and len(recordings) > 0:
                                rec = recordings[0]
                                rec_sid = getattr(rec, "sid", "") or ""
                                if not rec_sid and getattr(rec, "uri", ""):
                                    rec_sid = rec.uri.split("/")[-1].replace(".json", "")
                                if rec_sid:
                                    rec_url = f"/api/recordings/twilio/{rec_sid}.mp3"
                                    # Cache recording file locally
                                    try:
                                        rec_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "recordings")
                                        os.makedirs(rec_dir, exist_ok=True)
                                        rec_file = os.path.join(rec_dir, f"{rec_sid}.mp3")
                                        if not os.path.exists(rec_file):
                                            async with httpx.AsyncClient(timeout=30.0) as dl_client:
                                                tw_url = f"https://api.twilio.com/2010-04-01/Accounts/{tw_svc.account_sid}/Recordings/{rec_sid}.mp3"
                                                tw_resp = await dl_client.get(tw_url, auth=(tw_svc.account_sid, tw_svc.auth_token), follow_redirects=True)
                                                if tw_resp.status_code == 200 and len(tw_resp.content) > 500:
                                                    with open(rec_file, "wb") as rf:
                                                        rf.write(tw_resp.content)
                                    except Exception as dl_err:
                                        print(f"[Twilio Audio Download Notice] {dl_err}", flush=True)

                                    supabase_admin.table("voice_calls").update({"recording_url": rec_url}).eq("metadata->>provider_call_id", sid).execute()
                                    supabase_admin.table("voice_calls").update({"recording_url": rec_url}).eq("metadata->>session_id", sid).execute()
                                    try:
                                        supabase_admin.table("calls").update({"recording_url": rec_url}).eq("session_id", sid).execute()
                                    except Exception:
                                        pass
                                    print(f"[Twilio Status Webhook] Proactively fetched & stored recording for {sid}: {rec_url}", flush=True)
                    except Exception as f_err:
                        print(f"[Twilio Status Webhook] Proactive recording fetch notice for {sid}: {f_err}", flush=True)
                asyncio.create_task(_fetch_twilio_recording_fallback(call_sid))

            # Query call record to update campaign_contacts and dispatch notifications
            try:
                vc = supabase_admin.table("voice_calls").select("id, user_id, organization_id, agent_id, caller_phone, metadata").eq("metadata->>provider_call_id", call_sid).limit(1).execute()
                if not getattr(vc, "data", None):
                    vc = supabase_admin.table("voice_calls").select("id, user_id, organization_id, agent_id, caller_phone, metadata").eq("metadata->>session_id", call_sid).limit(1).execute()

                # Dispatch missed call notification if call was unanswered, busy, or failed
                if final_voice_status in ["no_answer", "busy", "failed"]:
                    try:
                        row_data = (vc.data[0] if (vc and getattr(vc, "data", None) and len(vc.data) > 0) else {})
                        target_uid = row_data.get("user_id")
                        target_aid = row_data.get("agent_id")
                        c_phone = (
                            row_data.get("caller_phone")
                            or form_data.get("From")
                            or form_data.get("Caller")
                            or "Unknown"
                        )
                        if not target_uid and target_aid:
                            ag_res = supabase_admin.table("agents").select("user_id").eq("id", target_aid).maybe_single().execute()
                            if ag_res and ag_res.data:
                                target_uid = ag_res.data.get("user_id")

                        if target_uid:
                            status_labels = {
                                "no_answer": "No answer / Ringing timed out",
                                "busy": "Line busy / Declined",
                                "failed": "Call connection failed"
                            }
                            desc = status_labels.get(final_voice_status, final_voice_status)
                            from app.services.notification_service import NotificationService
                            asyncio.create_task(
                                NotificationService.dispatch(
                                    user_id=target_uid,
                                    event_type="missed_call",
                                    title="📞 Missed Inbound Call",
                                    message=f"Missed incoming call from {c_phone}. Status: {desc}.",
                                    payload={
                                        "caller_phone": c_phone,
                                        "call_sid": call_sid,
                                        "status": final_voice_status,
                                        "action_url": "/dashboard/calls",
                                        "action_label": "View Call Details"
                                    }
                                )
                            )
                            print(f"[Twilio Status Webhook] Dispatched missed_call alert for {call_sid} to user {target_uid}", flush=True)
                    except Exception as mc_err:
                        print(f"[Twilio Status Webhook] Missed call notification notice: {mc_err}", flush=True)
                if vc and getattr(vc, "data", None) and len(vc.data) > 0 and isinstance(vc.data[0], dict) and vc.data[0].get("metadata"):
                    cid = vc.data[0]["metadata"].get("contact_id")
                    camp_id = vc.data[0]["metadata"].get("campaign_id")
                    if cid:
                        if call_status in ["in-progress", "in_progress", "answered"]:
                            final_contact_status = "answered"
                        elif call_status == "completed":
                            final_contact_status = "answered" if duration > 0 else "no_answer"
                        elif call_status in ["no-answer", "no_answer"]:
                            final_contact_status = "no_answer"
                        elif call_status == "busy":
                            final_contact_status = "busy"
                        else:
                            final_contact_status = "failed"

                        supabase_admin.table("campaign_contacts").update({
                            "call_status": final_contact_status,
                            "call_id": vc.data[0].get("id"),
                            "last_attempt_at": datetime.utcnow().isoformat()
                        }).eq("id", cid).execute()
                        print(f"[Twilio Status Webhook] Updated campaign_contact {cid} to {final_contact_status}", flush=True)

                    if camp_id:
                        rem = supabase_admin.table("campaign_contacts").select("id").eq("campaign_id", camp_id).in_("call_status", ["pending", "dialing"]).limit(1).execute()
                        if not rem.data:
                            supabase_admin.table("campaigns").update({
                                "status": "completed",
                                "completed_at": datetime.utcnow().isoformat()
                            }).eq("id", camp_id).execute()
                            print(f"[Twilio Status Webhook] Campaign {camp_id} marked completed, dispatching report...", flush=True)
                            try:
                                from app.services.campaign_service import CampaignService
                                asyncio.create_task(CampaignService.dispatch_campaign_report(camp_id))
                            except Exception as rep_err:
                                print(f"[Twilio Status Webhook] Failed to trigger campaign report: {rep_err}", flush=True)
            except Exception as cc_err:
                print(f"[Twilio Status Webhook] Failed to update campaign_contact: {cc_err}", flush=True)

        return {"status": "ok"}
    except Exception as e:
        print(f"[Twilio Status Error] {e}", flush=True)
        return {"status": "error", "message": str(e)}


# --- TWILIO RECORDING WEBHOOK ---

@router.api_route("/webhooks/voice/twilio/recording/{organization_id}", methods=["GET", "POST"])
@router.api_route("/webhooks/voice/twilio/recording", methods=["GET", "POST"])
async def handle_twilio_voice_recording(
    request: Request,
    organization_id: Optional[str] = "default"
):
    """
    Twilio Recording Status Callback.
    Stores recording_url in voice_calls.recording_url for compliance and quality monitoring.
    """
    try:
        form_data = {}
        content_type = request.headers.get("content-type", "")
        if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
            form = await request.form()
            form_data = dict(form)
        else:
            try:
                form_data = await request.json()
            except Exception:
                form_data = dict(request.query_params)

        call_sid = form_data.get("CallSid") or form_data.get("call_sid")
        recording_url = form_data.get("RecordingUrl") or form_data.get("recording_url")
        recording_sid = form_data.get("RecordingSid") or form_data.get("recording_sid")

        print(f"[Twilio Recording Webhook] Call: {call_sid} | RecSid: {recording_sid} | URL: {recording_url}", flush=True)

        if call_sid and (recording_url or recording_sid):
            rec_sid = recording_sid
            if not rec_sid and recording_url:
                rec_sid = recording_url.split("/")[-1].replace(".json", "").replace(".mp3", "")
            
            stored_url = f"/api/recordings/twilio/{rec_sid}.mp3" if rec_sid else recording_url

            update_payload = {"recording_url": stored_url}
            supabase_admin.table("voice_calls").update(update_payload).eq("metadata->>provider_call_id", call_sid).execute()
            supabase_admin.table("voice_calls").update(update_payload).eq("metadata->>session_id", call_sid).execute()
            try:
                supabase_admin.table("calls").update({"recording_url": stored_url}).eq("session_id", call_sid).execute()
            except Exception:
                pass
            print(f"[Twilio Recording Webhook] Successfully stored recording_url {stored_url} for call {call_sid} in voice_calls", flush=True)

        return Response(content="<Response/>", media_type="application/xml")
    except Exception as e:
        print(f"[Twilio Recording Webhook Error] {e}", flush=True)
        return Response(content="<Response/>", media_type="application/xml")


@router.post("/recordings/upload")
@router.post("/webhooks/voice/recordings/upload")
async def upload_call_recording(
    file: UploadFile = File(...),
    room_name: str = Form(...),
    agent_id: Optional[str] = Form(None),
    duration_seconds: Optional[int] = Form(0),
    transcript: Optional[str] = Form(None),
):
    """
    Accepts browser web call audio recordings, saves them to persistent disk storage and Supabase storage,
    and links the recording URL to the corresponding voice_calls record.
    """
    try:
        recordings_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "recordings")
        os.makedirs(recordings_dir, exist_ok=True)

        ext = ".webm"
        if file.filename and "." in file.filename:
            ext = os.path.splitext(file.filename)[1] or ".webm"

        safe_room = re.sub(r'[^a-zA-Z0-9_-]', '_', room_name)
        filename = f"{safe_room}_{int(time.time())}{ext}"
        local_filepath = os.path.join(recordings_dir, filename)

        content = await file.read()
        with open(local_filepath, "wb") as f:
            f.write(content)

        # Determine public URL: attempt Supabase Storage bucket first
        public_url = None
        supabase_url = os.getenv("SUPABASE_URL", "").rstrip("/")
        try:
            storage_path = f"recordings/{filename}"
            content_type = file.content_type or "audio/webm"
            await asyncio.to_thread(
                supabase_admin.storage.from_("call-recordings").upload,
                path=storage_path,
                file=content,
                file_options={"content-type": content_type}
            )
            if supabase_url:
                public_url = f"{supabase_url}/storage/v1/object/public/call-recordings/{storage_path}"
        except Exception as storage_err:
            print(f"[Recording Upload] Supabase storage notice: {storage_err}", flush=True)

        # Fallback to backend direct audio streaming endpoint
        if not public_url:
            backend_url = (os.getenv("TRINETRA_WEBHOOK_BASE_URL") or os.getenv("BACKEND_URL") or os.getenv("NEXT_PUBLIC_BACKEND_URL") or "https://trinetra-ai-1-6f2n.onrender.com").rstrip("/")
            public_url = f"{backend_url}/api/voice/recordings/{filename}"

        print(f"[Recording Upload] Stored recording for room {room_name}: {public_url}", flush=True)

        # Update voice_calls table
        update_data = {
            "recording_url": public_url,
            "status": "completed",
            "ended_at": datetime.utcnow().isoformat()
        }
        if duration_seconds and duration_seconds > 0:
            update_data["duration_seconds"] = duration_seconds
        if transcript and transcript.strip():
            update_data["transcript"] = transcript.strip()

        # Match record with retries to handle post-call summarization delay (agent.py LLM run)
        updated = False
        for attempt in range(3):
            # 1. PostgREST filter on metadata->>room_name (primary reliable index for sandbox & telephony rooms)
            try:
                res = supabase_admin.table("voice_calls").update(update_data).filter("metadata->>room_name", "eq", room_name).execute()
                if getattr(res, "data", None) and len(res.data) > 0:
                    updated = True
                    print(f"[Recording Upload] Successfully linked recording to voice_call record by room_name: {room_name}", flush=True)
                    break
            except Exception as e:
                print(f"[Recording Upload] Notice querying metadata->>room_name: {e}", flush=True)

            # 2. Fallback check on metadata->>provider_call_id or session_id
            if not updated:
                try:
                    res = supabase_admin.table("voice_calls").update(update_data).filter("metadata->>provider_call_id", "eq", room_name).execute()
                    if getattr(res, "data", None) and len(res.data) > 0:
                        updated = True
                        break
                except Exception as e:
                    print(f"[Recording Upload] Notice querying metadata->>provider_call_id: {e}", flush=True)

            if not updated and attempt < 2:
                await asyncio.sleep(1.0)

        # If not found after retries, create a dedicated row for this room session
        if not updated:
            try:
                call_uid = None
                call_oid = None
                if agent_id:
                    ag_data = supabase_admin.table("agents").select("user_id, organization_id").eq("id", agent_id).limit(1).execute()
                    if ag_data and ag_data.data:
                        call_uid = ag_data.data[0].get("user_id")
                        call_oid = ag_data.data[0].get("organization_id")
                new_row = {
                    "agent_id": agent_id,
                    "user_id": call_uid,
                    "organization_id": call_oid,
                    "caller_name": "Web Sandbox User",
                    "caller_phone": "Browser Sandbox",
                    "status": "completed",
                    "started_at": datetime.utcnow().isoformat(),
                    "ended_at": datetime.utcnow().isoformat(),
                    "duration_seconds": duration_seconds or 0,
                    "recording_url": public_url,
                    "transcript": transcript.strip() if (transcript and transcript.strip()) else None,
                    "metadata": {
                        "room_name": room_name,
                        "provider_call_id": room_name,
                        "session_id": room_name,
                        "direction": "sandbox"
                    }
                }
                supabase_admin.table("voice_calls").insert(new_row).execute()
                print(f"[Recording Upload] Created new voice_calls record for room {room_name} with recording_url: {public_url}", flush=True)
                updated = True
            except Exception as e:
                print(f"[Recording Upload] Error creating fallback row for room {room_name}: {e}", flush=True)

        return {"status": "success", "recording_url": public_url}
    except Exception as exc:
        print(f"[Recording Upload Error] {exc}", flush=True)
        return JSONResponse({"error": str(exc)}, status_code=500)


@router.get("/api/voice/recordings/{filename}")
@router.get("/recordings/{filename}")
async def serve_call_recording(filename: str):
    """
    Direct audio stream endpoint for recorded calls with HTTP Range header support.
    """
    recordings_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "recordings")
    safe_filename = os.path.basename(filename)
    filepath = os.path.join(recordings_dir, safe_filename)

    if not os.path.exists(filepath):
        raise HTTPException(status_code=404, detail="Call recording not found")

    media_type = "audio/webm"
    if safe_filename.endswith(".mp3"):
        media_type = "audio/mpeg"
    elif safe_filename.endswith(".wav"):
        media_type = "audio/wav"

    return FileResponse(filepath, media_type=media_type)


@router.get("/api/voice/recordings/twilio/{recording_sid}.mp3")
@router.get("/recordings/twilio/{recording_sid}.mp3")
async def proxy_twilio_recording(recording_sid: str):
    """
    Streams Twilio recording MP3 audio authenticated with Twilio AccountSid & AuthToken.
    Supports HTTP Range requests for in-browser seeking and scrubbing.
    Caches the audio file locally in recordings/ directory for instant repeat playback.
    """
    recordings_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "recordings")
    os.makedirs(recordings_dir, exist_ok=True)
    safe_sid = re.sub(r'[^a-zA-Z0-9_-]', '', recording_sid.replace('.mp3', ''))
    local_file = os.path.join(recordings_dir, f"{safe_sid}.mp3")

    if os.path.exists(local_file) and os.path.getsize(local_file) > 1000:
        return FileResponse(local_file, media_type="audio/mpeg")

    from app.services.config_service import ConfigService
    account_sid = ConfigService.get("TWILIO_ACCOUNT_SID") or os.getenv("TWILIO_ACCOUNT_SID")
    auth_token = ConfigService.get("TWILIO_AUTH_TOKEN") or os.getenv("TWILIO_AUTH_TOKEN")
    if not account_sid or not auth_token:
        raise HTTPException(status_code=500, detail="Twilio credentials not configured")

    twilio_url = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Recordings/{safe_sid}.mp3"

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(twilio_url, auth=(account_sid, auth_token), follow_redirects=True)
            if resp.status_code == 200 and len(resp.content) > 500:
                with open(local_file, "wb") as f:
                    f.write(resp.content)
                return FileResponse(local_file, media_type="audio/mpeg")
            else:
                print(f"[Twilio Audio Proxy] Twilio returned status {resp.status_code} for {safe_sid}", flush=True)
                raise HTTPException(status_code=resp.status_code, detail="Twilio recording not accessible")
    except HTTPException:
        raise
    except Exception as e:
        print(f"[Twilio Audio Proxy] Error fetching recording {safe_sid}: {e}", flush=True)
        raise HTTPException(status_code=502, detail=f"Failed to fetch Twilio audio: {str(e)}")


# --- TWILIO BI-DIRECTIONAL WEBSOCKET AUDIO BRIDGE ---

def generate_caller_token(room_name: str, caller_phone: Optional[str] = None) -> str:
    import uuid
    import jwt
    api_key = (os.getenv("LIVEKIT_API_KEY") or "devkey").strip()
    api_secret = (os.getenv("LIVEKIT_API_SECRET") or "secretsecretsecretsecretsecret12").strip()
    now = int(datetime.utcnow().timestamp())
    clean_digits = re.sub(r'[^\d+]', '', caller_phone or '')
    if clean_digits and len(clean_digits) >= 10:
        identity = f"caller_{clean_digits}"
        name = f"Caller {clean_digits}"
    else:
        identity = f"caller_{uuid.uuid4().hex[:6]}"
        name = "Phone Caller"
    payload = {
        "exp": now + 86400,
        "iss": api_key,
        "nbf": now - 5,
        "sub": identity,
        "name": name,
        "video": {
            "room": room_name,
            "roomJoin": True,
            "canPublish": True,
            "canSubscribe": True,
            "canPublishData": True
        }
    }
    token = jwt.encode(payload, api_secret, algorithm="HS256")
    return token.decode("utf-8") if isinstance(token, bytes) else token

@router.websocket("/webhooks/voice/exotel")
@router.websocket("/webhooks/voice/exotel/{room_name}")
@router.websocket("/webhooks/voice/exotel/stream")
@router.websocket("/webhooks/voice/exotel/stream/{room_name}")
@router.websocket("/webhooks/voice/twilio/stream/{room_name}")
async def telephony_audio_stream(websocket: WebSocket, room_name: Optional[str] = None):
    await websocket.accept()

    # Extract caller phone number from WebSocket query params or headers
    caller_phone = None
    for q_key in ["From", "from", "CallFrom", "call_from", "Caller", "caller", "CustomerNumber", "customer_number", "phone", "mobile"]:
        val = websocket.query_params.get(q_key)
        if val and str(val).strip():
            caller_phone = str(val).strip()
            break

    if not caller_phone:
        for h_key in ["x-call-from", "x-exotel-from", "x-from", "x-caller-id"]:
            val = websocket.headers.get(h_key)
            if val and str(val).strip():
                caller_phone = str(val).strip()
                break

    buffered_msgs = []
    call_sid = uuid.uuid4().hex[:8]
    stream_sid = None

    # Wait for initial setup messages from carrier (Twilio sends 'connected' then 'start', Exotel sends 'connected' then 'start')
    start_deadline = time.perf_counter() + 2.0
    while time.perf_counter() < start_deadline:
        try:
            timeout_remaining = max(0.05, start_deadline - time.perf_counter())
            raw = await asyncio.wait_for(websocket.receive_text(), timeout=timeout_remaining)
            msg_obj = json.loads(raw)
            buffered_msgs.append(msg_obj)

            start_dict = msg_obj.get("start", {}) if isinstance(msg_obj.get("start"), dict) else {}

            # Separate stream_sid (stream identifier) from call_sid (call identifier)
            ext_stream = (
                msg_obj.get("streamSid") or 
                start_dict.get("streamSid") or 
                msg_obj.get("stream_sid") or 
                start_dict.get("stream_sid")
            )
            if ext_stream:
                stream_sid = str(ext_stream).strip()

            ext_call = (
                start_dict.get("callSid") or 
                start_dict.get("call_sid") or 
                msg_obj.get("callSid") or 
                msg_obj.get("CallSid") or 
                msg_obj.get("call_sid")
            )
            if ext_call:
                call_sid = str(ext_call).strip()

            if not caller_phone:
                custom_p = start_dict.get("customParameters", {}) if isinstance(start_dict.get("customParameters"), dict) else {}
                inferred = (
                    custom_p.get("From") or custom_p.get("from") or custom_p.get("CallFrom") or
                    start_dict.get("from") or start_dict.get("From") or start_dict.get("caller") or
                    msg_obj.get("From") or msg_obj.get("from") or msg_obj.get("CallFrom") or msg_obj.get("caller")
                )
                if inferred:
                    caller_phone = str(inferred).strip()

            if msg_obj.get("event") in ("start", "media"):
                break
        except (asyncio.TimeoutError, Exception):
            break

    clean_caller = re.sub(r'[^\d+]', '', str(caller_phone or ''))
    if len(clean_caller) == 11 and clean_caller.startswith('0'):
        clean_caller = clean_caller[1:]
    elif len(clean_caller) == 12 and clean_caller.startswith('91'):
        clean_caller = clean_caller[2:]
    caller_tag = clean_caller if len(clean_caller) >= 10 else "nocontact"

    if not room_name:
        # Route to India Sales Agent assigned to 09513886363
        room_name = f"exotel--dd4da4c1-9deb-4047-8927-5e12402e6b1f--{caller_tag}--{call_sid}"

    is_exotel = ("exotel" in str(websocket.url.path)) or (room_name is not None and "exotel" in room_name)
    provider_name = "exotel" if is_exotel else "twilio"
    print(f"[{provider_name.upper()} WebSocket] Caller ({caller_phone or clean_caller or 'Unknown'}) connected to room: {room_name} (call_sid={call_sid}, stream_sid={stream_sid})", flush=True)

    # Lookup caller name from customer_contacts if available
    caller_name = None
    if clean_caller and len(clean_caller) >= 10:
        try:
            from app.services.caller_lookup import CallerLookupService
            c_svc = CallerLookupService(supabase_admin)
            matched_cust = await c_svc.lookup_caller("b1ddf1e9-abc1-4ff4-90f5-3ac66913738a", clean_caller)
            if matched_cust:
                caller_name = matched_cust.get("full_name")
        except Exception:
            pass

    # Pre-record or link voice_calls entry without creating duplicate records for outbound calls
    async def _pre_record_telephony_call():
        try:
            # Check if an outbound call record already exists for this room
            existing = await asyncio.to_thread(
                supabase_admin.table("voice_calls")
                .select("id, metadata")
                .eq("metadata->>room_name", room_name)
                .limit(1)
                .execute
            )
            if existing.data:
                ex_id = existing.data[0]["id"]
                ex_meta = existing.data[0].get("metadata") or {}
                ex_meta["provider_call_id"] = call_sid
                ex_meta["session_id"] = call_sid
                if stream_sid:
                    ex_meta["stream_sid"] = stream_sid
                ex_meta["provider"] = provider_name
                await asyncio.to_thread(
                    supabase_admin.table("voice_calls")
                    .update({
                        "status": "in_progress",
                        "metadata": ex_meta
                    })
                    .eq("id", ex_id)
                    .execute
                )
                print(f"[Telephony WebSocket] Linked existing outbound voice_call {ex_id} for room {room_name}", flush=True)
                return

            # Inbound call: create fresh voice_call entry
            await asyncio.to_thread(
                supabase_admin.table("voice_calls").insert({
                    "user_id": "9363a829-8d11-42ae-bfff-d8ea5c17a71b",
                    "agent_id": agent_to_run,
                    "organization_id": "b1ddf1e9-abc1-4ff4-90f5-3ac66913738a",
                    "caller_phone": clean_caller or caller_phone or "Unknown",
                    "caller_name": caller_name,
                    "status": "in_progress",
                    "metadata": {
                        "room_name": room_name,
                        "provider_call_id": call_sid,
                        "session_id": call_sid,
                        "stream_sid": stream_sid,
                        "provider": provider_name
                    }
                }).execute
            )
        except Exception as vc_err:
            print(f"[Pre-record Call Warning] {vc_err}", flush=True)
    asyncio.create_task(_pre_record_telephony_call())

    # 1. Connect to LiveKit room cleanly (without asyncio.wait_for to prevent Rust FFI panics on cancellation)
    room = rtc.Room()
    token = generate_caller_token(room_name, caller_phone=caller_phone)
    livekit_url = (os.getenv("LIVEKIT_URL") or "ws://127.0.0.1:7880").strip()

    try:
        await room.connect(livekit_url, token)
        print(f"[Telephony WebSocket] Connected to LiveKit room: {room_name}", flush=True)
    except Exception as conn_err:
        print(f"[Telephony WebSocket] LiveKit connection failed for {room_name}: {conn_err}", flush=True)
        try:
            await room.close()
        except Exception:
            pass
        await websocket.close()
        return

    # 2. Setup Audio Source & Track with explicit Microphone source (48kHz standard WebRTC)
    audio_source = rtc.AudioSource(sample_rate=48000, num_channels=1)
    audio_track = rtc.LocalAudioTrack.create_audio_track("twilio-inbound", audio_source)
    await room.local_participant.publish_track(
        audio_track,
        options=rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
    )
    print(f"[Twilio WebSocket] Inbound microphone audio track published to room: {room_name} (48kHz)", flush=True)

    # 2.5 Agent presence: Ensure agent joins room to converse with caller
    agent_to_run = "dd4da4c1-9deb-4047-8927-5e12402e6b1f"  # Default India Sales Agent
    if room_name and "--" in room_name:
        parts = room_name.split("--")
        if len(parts) >= 2 and parts[1] not in ("noagent", "None", "", "unknown", "call"):
            agent_to_run = parts[1]

    async def _dispatch_agent():
        try:
            # 1. Check if external worker joins within 2.5s (LiveKit dispatch takes ~1-2s on Render)
            for _ in range(25):
                remotes = getattr(room, 'remote_participants', {}) if room else {}
                for p in remotes.values():
                    p_id = getattr(p, 'identity', '') or ''
                    if p_id.startswith("agent_") or "vikram" in p_id.lower() or p_id.startswith("agent-"):
                        print(f"[Telephony WebSocket] External LiveKit worker '{p_id}' active in room {room_name}. Skipping in-process agent.", flush=True)
                        return
                await asyncio.sleep(0.1)

            # 2. If no external worker has claimed the room, ALWAYS fall back to in-process agent so the caller is never left in silence
            print(f"[Telephony WebSocket] No external worker detected in room {room_name}; launching guaranteed in-process agent for: {agent_to_run}", flush=True)
            from agent import run_agent
            await run_agent(room_name, agent_id=agent_to_run)
        except Exception as ag_err:
            print(f"[Telephony WebSocket] Agent spawn warning: {ag_err}", flush=True)

    asyncio.create_task(_dispatch_agent())

    audio_queue = asyncio.Queue()
    track_tasks = {}
    is_ws_closed = False

    async def read_track(track: rtc.RemoteAudioTrack):
        print(f"[Twilio WebSocket] Started reading audio track: {track.sid}", flush=True)
        while not is_ws_closed:
            try:
                # Request LiveKit WebRTC engine to deliver track at 8000Hz mono natively
                audio_stream = rtc.AudioStream(track, sample_rate=8000, num_channels=1)
                async for event in audio_stream:
                    if is_ws_closed:
                        break
                    await audio_queue.put(event.frame)
            except asyncio.CancelledError:
                break
            except Exception as read_err:
                print(f"[Twilio WebSocket] Error in read_track ({track.sid}): {read_err}", flush=True)
            await asyncio.sleep(0.1)
        print(f"[Twilio WebSocket] Stopped reading audio track: {track.sid}", flush=True)

    @room.on("track_subscribed")
    def on_track_subscribed(track: rtc.RemoteAudioTrack, publication: rtc.RemoteTrackPublication, participant: rtc.RemoteParticipant):
        print(f"[Twilio WebSocket] Track subscribed: {track.sid} from {participant.identity} (kind: {track.kind})", flush=True)
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            if track.sid not in track_tasks or track_tasks[track.sid].done():
                task = asyncio.create_task(read_track(track))
                track_tasks[track.sid] = task

    @room.on("track_unsubscribed")
    def on_track_unsubscribed(track: rtc.RemoteAudioTrack, publication: rtc.RemoteTrackPublication, participant: rtc.RemoteParticipant):
        print(f"[Twilio WebSocket] Track unsubscribed: {track.sid}", flush=True)
        if track.sid in track_tasks:
            track_tasks[track.sid].cancel()
            del track_tasks[track.sid]

    @room.on("participant_connected")
    def on_participant_connected(participant: rtc.RemoteParticipant):
        print(f"[Twilio WebSocket] Participant connected: {participant.identity}", flush=True)
        for pub in participant.track_publications.values():
            if pub.track and pub.track.kind == rtc.TrackKind.KIND_AUDIO:
                if pub.track.sid not in track_tasks or track_tasks[pub.track.sid].done():
                    track_tasks[pub.track.sid] = asyncio.create_task(read_track(pub.track))

    async def safe_close_ws():
        nonlocal is_ws_closed
        if not is_ws_closed:
            # Drain remaining audio in buffer (up to 1.5s) so the last sentence isn't clipped
            for _ in range(15):
                async with buffer_lock:
                    remaining = len(pcm_buffer)
                if remaining < 320:
                    break
                await asyncio.sleep(0.1)
            is_ws_closed = True
            try:
                await websocket.close()
            except Exception:
                pass

    @room.on("disconnected")
    def on_room_disconnected(reason):
        print(f"[Twilio WebSocket] LiveKit room disconnected ({reason}). Hanging up Twilio call.", flush=True)
        asyncio.create_task(safe_close_ws())

    # Handle existing remote tracks already in room
    for p in room.remote_participants.values():
        for pub in p.track_publications.values():
            if pub.track and pub.track.kind == rtc.TrackKind.KIND_AUDIO:
                if pub.track.sid not in track_tasks or track_tasks[pub.track.sid].done():
                    task = asyncio.create_task(read_track(pub.track))
                    track_tasks[pub.track.sid] = task

    pcm_buffer = bytearray()
    buffer_lock = asyncio.Lock()
    buffering = True

    # Interruption / data event listener from LiveKit agent
    @room.on("data_received")
    def on_data_received(data_packet: rtc.DataPacket):
        nonlocal stream_sid, is_ws_closed, buffering
        try:
            msg_obj = json.loads(data_packet.data.decode("utf-8"))
            ev_type = msg_obj.get("type")
            if ev_type in ("interruption", "clear"):
                print("[Twilio WebSocket] Caller barge-in detected. Clearing audio buffer and flushing Twilio playback queue.", flush=True)
                buffering = True
                async def flush_twilio():
                    async with buffer_lock:
                        pcm_buffer.clear()
                    if stream_sid and not is_ws_closed:
                        try:
                            if is_exotel:
                                await websocket.send_json({
                                    "event": "clear",
                                    "stream_sid": stream_sid
                                })
                            else:
                                await websocket.send_json({
                                    "event": "clear",
                                    "streamSid": stream_sid
                                })
                        except Exception:
                            pass
                asyncio.create_task(flush_twilio())
        except Exception:
            pass

    ratecv_state = None

    async def ingest_audio():
        nonlocal stream_sid, ratecv_state
        ingest_count = 0
        try:
            while not is_ws_closed:
                frame = await audio_queue.get()
                raw_bytes = bytes(frame.data)
                sr = frame.sample_rate
                ingest_count += 1

                # If sample rate matches 8kHz natively (e.g. Sarvam TTS @ 8000Hz), passthrough with 0 conversion loss
                if sr == 8000:
                    pcm_8k = raw_bytes
                else:
                    # High-fidelity band-limited rate conversion with continuous state across audio frames
                    pcm_8k, ratecv_state = audioop.ratecv(raw_bytes, 2, 1, sr, 8000, ratecv_state)

                async with buffer_lock:
                    pcm_buffer.extend(pcm_8k)
                    # Maintain generous buffer capacity (100 seconds = 1.6MB @ 8kHz 16-bit mono) so synthesized sentences are never truncated
                    if len(pcm_buffer) > 1600000:
                        del pcm_buffer[:len(pcm_buffer) - 1600000]

                if ingest_count % 150 == 1:
                    print(f"[Twilio WebSocket] Outbound audio: {len(raw_bytes)}B from LiveKit {sr}Hz -> {len(pcm_8k)}B 8kHz PCM (frames ingested: {ingest_count})", flush=True)
        except asyncio.CancelledError:
            pass
        except Exception as ingest_err:
            print(f"[Twilio WebSocket] Ingest task error: {ingest_err}", flush=True)

    is_playing = False

    is_exotel = ("exotel" in str(websocket.url.path)) or (room_name is not None and "exotel" in room_name)
    # Exotel requires audio chunks in exact multiples of 320 bytes (640 bytes = 40ms of 16-bit 8kHz linear PCM mono).
    # Twilio uses 160 samples (20ms at 8kHz 16-bit mono -> converted to 160 bytes mu-law).
    frame_size = 640 if is_exotel else 320
    pacing_interval = 0.040 if is_exotel else 0.020
    max_silence_ticks = 15 if is_exotel else 25
    min_prebuffer_bytes = frame_size  # Zero-latency playout on first audio chunk (40ms Exotel, 20ms Twilio)

    async def send_to_twilio():
        nonlocal stream_sid, is_ws_closed, is_playing
        speech_frames_sent = 0
        next_send_time = time.perf_counter()
        empty_ticks = 0

        try:
            while not is_ws_closed:
                if not stream_sid:
                    await asyncio.sleep(0.010)
                    next_send_time = time.perf_counter()
                    is_playing = False
                    continue

                chunk = None
                is_silence_fill = False

                async with buffer_lock:
                    buf_len = len(pcm_buffer)
                    if not is_playing:
                        if buf_len >= min_prebuffer_bytes:
                            is_playing = True
                            empty_ticks = 0
                            next_send_time = time.perf_counter()

                    if is_playing:
                        if buf_len >= frame_size:
                            chunk = bytes(pcm_buffer[:frame_size])
                            del pcm_buffer[:frame_size]
                            empty_ticks = 0
                        else:
                            empty_ticks += 1
                            if empty_ticks <= max_silence_ticks:
                                # Preserve partial bytes in pcm_buffer while filling temporary jitter gap with silence
                                is_silence_fill = True
                            else:
                                # Speech turn completed; flush any remaining partial bytes with padding
                                if buf_len > 0:
                                    chunk = bytes(pcm_buffer) + b"\x00" * (frame_size - buf_len)
                                    pcm_buffer.clear()
                                is_playing = False
                                empty_ticks = 0

                # Keep continuous silence frames flowing during listening pauses
                # so the carrier media gateway (Twilio, Exotel, mobile operators) never mutes or drops the line
                if speech_frames_sent > 0 and not chunk and not is_silence_fill:
                    is_silence_fill = True

                if not is_playing and not chunk and not is_silence_fill:
                    await asyncio.sleep(0.010)
                    continue

                if chunk:
                    if is_exotel:
                        out_payload = base64.b64encode(chunk).decode("utf-8")
                    else:
                        mulaw_data = audioop.lin2ulaw(chunk, 2)
                        out_payload = base64.b64encode(mulaw_data).decode("utf-8")
                elif is_silence_fill:
                    if is_exotel:
                        silence_pcm = b"\x00" * frame_size
                        out_payload = base64.b64encode(silence_pcm).decode("utf-8")
                    else:
                        mulaw_data = b"\xff" * 160
                        out_payload = base64.b64encode(mulaw_data).decode("utf-8")
                else:
                    await asyncio.sleep(0.010)
                    continue

                speech_frames_sent += 1

                if is_exotel:
                    msg_out = {
                        "event": "media",
                        "stream_sid": stream_sid,
                        "media": {
                            "payload": out_payload
                        }
                    }
                else:
                    if not stream_sid:
                        # Twilio strictly requires streamSid; do not send media packet without it
                        continue
                    msg_out = {
                        "event": "media",
                        "streamSid": stream_sid,
                        "media": {
                            "payload": out_payload
                        }
                    }
                await websocket.send_json(msg_out)

                if speech_frames_sent % (30 if is_exotel else 150) == 1:
                    carrier_tag = "Exotel PCM" if is_exotel else "Twilio mu-law"
                    print(f"[{carrier_tag} WebSocket] Streaming frame #{speech_frames_sent} (buffer: {len(pcm_buffer)}B)", flush=True)

                next_send_time += pacing_interval
                now = time.perf_counter()
                delay = next_send_time - now
                if delay > 0.002:
                    await asyncio.sleep(delay)
                elif now - next_send_time > 0.060:
                    next_send_time = now
        except asyncio.CancelledError:
            pass
        except Exception as send_err:
            print(f"[Telephony WebSocket] Send task error: {send_err}", flush=True)

    ingest_task = asyncio.create_task(ingest_audio())
    send_task = asyncio.create_task(send_to_twilio())

    inbound_frames = 0
    try:
        while True:
            if buffered_msgs:
                msg = buffered_msgs.pop(0)
            else:
                data = await websocket.receive_text()
                msg = json.loads(data)
            event = msg.get("event")

            if event in ("start", "connected"):
                start_data = msg.get("start", {}) if isinstance(msg.get("start"), dict) else {}
                custom_p = start_data.get("customParameters", {}) if isinstance(start_data.get("customParameters"), dict) else {}
                ext_stream = (
                    start_data.get("streamSid") or 
                    start_data.get("stream_sid") or 
                    msg.get("streamSid") or 
                    msg.get("stream_sid")
                )
                if ext_stream:
                    stream_sid = str(ext_stream).strip()

                ext_call = (
                    start_data.get("callSid") or 
                    start_data.get("call_sid") or 
                    msg.get("callSid") or 
                    msg.get("call_sid")
                )
                if ext_call:
                    call_sid = str(ext_call).strip()

                inferred_phone = (
                    custom_p.get("From") or custom_p.get("from") or custom_p.get("CallFrom") or
                    start_data.get("from") or start_data.get("From") or start_data.get("caller") or
                    msg.get("From") or msg.get("from") or msg.get("CallFrom") or msg.get("caller")
                )
                if inferred_phone and not caller_phone:
                    caller_phone = str(inferred_phone).strip()
                    print(f"[Telephony WebSocket] Resolved caller_phone from start event: {caller_phone}", flush=True)
                    async def _update_vc():
                        try:
                            await asyncio.to_thread(
                                supabase_admin.table("voice_calls")
                                .update({"caller_phone": caller_phone})
                                .eq("metadata->>room_name", room_name)
                                .execute
                            )
                        except Exception:
                            pass
                    asyncio.create_task(_update_vc())
                print(f"[Telephony WebSocket] Media stream active: stream_sid={stream_sid}, call_sid={call_sid}", flush=True)

            elif event == "media":
                if not stream_sid:
                    media_sid = msg.get("streamSid") or msg.get("stream_sid")
                    if media_sid:
                        stream_sid = str(media_sid).strip()
                media = msg.get("media", {})
                payload_b64 = media.get("payload")
                if payload_b64:
                    raw_data = base64.b64decode(payload_b64)
                    if is_exotel:
                        pcm_8k = raw_data
                    else:
                        try:
                            pcm_8k = audioop.ulaw2lin(raw_data, 2)
                        except Exception:
                            pcm_8k = raw_data
                    inbound_frames += 1

                    samples_8k = np.frombuffer(pcm_8k, dtype=np.int16)
                    n_in = len(samples_8k)
                    if n_in > 0:
                        n_out = n_in * 6
                        x_in = np.arange(n_in)
                        x_out = np.linspace(0, n_in - 1, n_out)
                        samples_48k = np.interp(x_out, x_in, samples_8k).astype(np.int16)
                        pcm_48k = samples_48k.tobytes()

                        frame = rtc.AudioFrame(
                            data=pcm_48k,
                            sample_rate=48000,
                            num_channels=1,
                            samples_per_channel=n_out
                        )
                        await audio_source.capture_frame(frame)

                    if inbound_frames % 150 == 1:
                        print(f"[Telephony WebSocket] Inbound audio: {len(raw_data)}B -> {len(pcm_48k)}B PCM (48kHz) (inbound #{inbound_frames})", flush=True)

            elif event == "clear":
                # Caller interruption/barge-in from carrier
                is_playing = False
                async with buffer_lock:
                    pcm_buffer.clear()

            elif event == "mark":
                # Carrier playback acknowledgment - do NOT clear audio buffer!
                mark_info = msg.get("mark", {})
                mark_name = mark_info.get("name", "") if isinstance(mark_info, dict) else ""
                if mark_name:
                    print(f"[Telephony WebSocket] Carrier mark reached: {mark_name}", flush=True)

            elif event == "dtmf":
                dtmf_data = msg.get("dtmf", {})
                digit = dtmf_data.get("digit")
                print(f"[Telephony WebSocket] DTMF digit received: {digit}", flush=True)

            elif event == "stop":
                print("[Telephony WebSocket] Media stream stopped by carrier", flush=True)
                break
            else:
                print(f"[Telephony WebSocket] Event received: {event}", flush=True)
    except WebSocketDisconnect:
        print("[Twilio WebSocket] Phone caller disconnected", flush=True)
    except Exception as e:
        print(f"[Twilio WebSocket] Bridge exception: {e}", flush=True)
    finally:
        is_ws_closed = True
        if 'ingest_task' in locals() and ingest_task:
            ingest_task.cancel()
        if 'send_task' in locals() and send_task:
            send_task.cancel()
        if 'track_tasks' in locals() and track_tasks:
            for t in track_tasks.values():
                t.cancel()
        try:
            await room.disconnect()
        except Exception:
            pass
        print(f"[Telephony WebSocket] Connection for room {room_name} closed & cleaned up", flush=True)


class SarvamAgentCreateRequest(BaseModel):
    agent_id: Optional[str] = None
    name: str
    prompt: str
    greeting: Optional[str] = None
    voice: str = "meera"
    language: str = "hi-IN"

@router.post("/sarvam-agent")
async def create_sarvam_agent_endpoint(req: SarvamAgentCreateRequest):
    """
    Creates a new Sarvam Voice Agent or registers sarvam_agent_id on an existing agent.
    """
    from app.services.sarvam_voice_service import SarvamVoiceService
    sarvam = SarvamVoiceService()
    
    res = await sarvam.create_agent(
        name=req.name,
        prompt=req.prompt,
        greeting=req.greeting,
        voice=req.voice,
        language=req.language
    )
    
    sarvam_agent_id = res.get("agent_id")
    
    # Store sarvam_agent_id in agents table if agent_id supplied
    if req.agent_id and sarvam_agent_id:
        try:
            supabase_admin.table("agents").update({
                "sarvam_agent_id": sarvam_agent_id
            }).eq("id", req.agent_id).execute()
        except Exception as db_err:
            print(f"[Sarvam Agent DB Update Error] {db_err}", flush=True)

    return {
        "status": "success",
        "sarvam_agent_id": sarvam_agent_id,
        "details": res
    }






