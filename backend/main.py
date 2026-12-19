import sys
import os
import socket
import logging
from dotenv import load_dotenv

# Ensure environment variables are loaded from backend/.env explicitly
_backend_dir = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(_backend_dir, ".env"))
load_dotenv()

# Force IPv4 socket connections to bypass broken ISP/NAT64 IPv6 routes causing 30s timeouts
_orig_getaddrinfo = socket.getaddrinfo
def _getaddrinfo_ipv4_first(host, port, family=0, type=0, proto=0, flags=0):
    if family == 0:
        family = socket.AF_INET
    return _orig_getaddrinfo(host, port, family, type, proto, flags)
socket.getaddrinfo = _getaddrinfo_ipv4_first

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")

sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from app.services.pii_scrubber import attach_pii_filter
attach_pii_filter()

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from voice_router import (
    router as voice_router, telegram_router, agents_router, telephony_audio_stream, 
    handle_exotel_voice_webhook, handle_twilio_voice_webhook, handle_twilio_voice_status,
    handle_twilio_voice_recording, handle_sarvam_voice_webhook, upload_call_recording, serve_call_recording
)
from telemetry_router import router as telemetry_router
from knowledge_router import router as knowledge_router
from telephony_router import router as telephony_router, numbers_router
from app.routers.campaign_router import router as campaign_router
from app.routers.dnd_router import router as dnd_router
from app.routers.analytics_router import router as analytics_router
from app.routers.integration_router import router as integration_router
from app.routers.usage_router import router as usage_router
from app.routers.blog_ai_router import router as blog_ai_router
from app.routers.revenue_router import router as revenue_router
from app.routers.caller_rights_router import router as caller_rights_router
from app.routers.retention_router import router as retention_router
from app.routers.admin_auth_router import admin_auth_router
from app.routers.wallet_router import wallet_router, webhook_router
from app.routers.invoice_router import invoice_router
from app.routers.number_lifecycle_router import number_lifecycle_router
from app.routers.byon_router import byon_router
from app.routers.support_ticket_router import support_ticket_router
from app.routers.kyc_router import kyc_router
from app.routers.admin_operations_router import router as admin_operations_router
from app.routers.compliance_router import compliance_router
from app.routers.observability_router import observability_router
from app.routers.backup_router import backup_router
from app.routers.load_benchmark_router import load_benchmark_router
from app.routers.whatsapp_webhook_router import router as whatsapp_webhook_router
from app.services.observability_service import ObservabilityService

app = FastAPI(title="Vaakriti API")

# Configure CORS so Next.js can talk to this backend securely (never wildcard '*' with credentials)
_allowed_origins_raw = os.getenv(
    "ALLOWED_ORIGINS",
    "https://vaakriti.com,https://www.vaakriti.com,https://trinetraedu-ai.com,https://www.trinetraedu-ai.com,http://localhost:3000"
)
_allowed_origins = [o.strip() for o in _allowed_origins_raw.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

app.include_router(voice_router)
# Support root-level HTTP & WebSocket routes for Exotel configured with or without /api/voice prefix
app.api_route("/webhooks/voice/exotel", methods=["GET", "POST"])(handle_exotel_voice_webhook)
app.api_route("/webhooks/voice/exotel/{organization_id}", methods=["GET", "POST"])(handle_exotel_voice_webhook)
app.websocket("/webhooks/voice/exotel")(telephony_audio_stream)
app.websocket("/webhooks/voice/exotel/{room_name}")(telephony_audio_stream)
app.websocket("/webhooks/voice/exotel/stream")(telephony_audio_stream)
app.websocket("/webhooks/voice/exotel/stream/{room_name}")(telephony_audio_stream)

# Support root-level HTTP & WebSocket routes for Twilio configured with or without /api/voice prefix
app.api_route("/webhooks/voice/twilio", methods=["GET", "POST"])(handle_twilio_voice_webhook)
app.api_route("/webhooks/voice/twilio/{organization_id}", methods=["GET", "POST"])(handle_twilio_voice_webhook)
app.api_route("/webhooks/voice/twilio/status", methods=["GET", "POST"])(handle_twilio_voice_status)
app.api_route("/webhooks/voice/twilio/status/{organization_id}", methods=["GET", "POST"])(handle_twilio_voice_status)
app.api_route("/webhooks/voice/twilio/recording", methods=["GET", "POST"])(handle_twilio_voice_recording)
app.api_route("/webhooks/voice/twilio/recording/{organization_id}", methods=["GET", "POST"])(handle_twilio_voice_recording)
app.api_route("/api/voice/webhooks/voice/twilio/recording", methods=["GET", "POST"])(handle_twilio_voice_recording)
app.api_route("/api/voice/webhooks/voice/twilio/recording/{organization_id}", methods=["GET", "POST"])(handle_twilio_voice_recording)
app.api_route("/webhooks/voice/exotel/recording", methods=["GET", "POST"])(handle_exotel_voice_webhook)
app.api_route("/webhooks/voice/exotel/recording/{organization_id}", methods=["GET", "POST"])(handle_exotel_voice_webhook)
app.api_route("/api/voice/webhooks/voice/exotel/recording", methods=["GET", "POST"])(handle_exotel_voice_webhook)
app.websocket("/webhooks/voice/twilio/stream/{room_name}")(telephony_audio_stream)

# Support root-level HTTP routes for Sarvam AI telephony configured with or without /api/voice prefix
app.api_route("/webhooks/voice/sarvam", methods=["GET", "POST"])(handle_sarvam_voice_webhook)
app.api_route("/webhooks/voice/sarvam/{organization_id}", methods=["GET", "POST"])(handle_sarvam_voice_webhook)
app.api_route("/api/voice/webhooks/voice/sarvam", methods=["GET", "POST"])(handle_sarvam_voice_webhook)
app.api_route("/api/voice/webhooks/voice/sarvam/{organization_id}", methods=["GET", "POST"])(handle_sarvam_voice_webhook)
# Explicit routes for call recording upload and audio playback to support all client URL configurations
app.api_route("/api/voice/recordings/upload", methods=["POST"])(upload_call_recording)
app.api_route("/api/voice/webhooks/voice/recordings/upload", methods=["POST"])(upload_call_recording)
app.api_route("/webhooks/voice/recordings/upload", methods=["POST"])(upload_call_recording)
app.api_route("/recordings/upload", methods=["POST"])(upload_call_recording)
app.api_route("/api/voice/recordings/{filename}", methods=["GET"])(serve_call_recording)
app.api_route("/recordings/{filename}", methods=["GET"])(serve_call_recording)
app.include_router(telegram_router)
app.include_router(telemetry_router)
app.include_router(knowledge_router)
app.include_router(telephony_router, prefix="/api/telephony", tags=["telephony"])
app.include_router(telephony_router, prefix="/api/sarvam", tags=["sarvam"])
app.include_router(numbers_router)
app.include_router(campaign_router)
app.include_router(dnd_router)
app.include_router(analytics_router)
app.include_router(integration_router)
app.include_router(usage_router)
app.include_router(blog_ai_router)
app.include_router(revenue_router)
app.include_router(caller_rights_router)
app.include_router(retention_router)
app.include_router(admin_auth_router)
app.include_router(wallet_router)
app.include_router(webhook_router)
app.include_router(invoice_router)
app.include_router(number_lifecycle_router)
app.include_router(byon_router)
app.include_router(support_ticket_router)
app.include_router(kyc_router)
app.include_router(admin_operations_router)
app.include_router(compliance_router)
app.include_router(observability_router)
app.include_router(backup_router)
app.include_router(load_benchmark_router)
app.include_router(whatsapp_webhook_router)

@app.on_event("startup")
async def app_startup():
    try:
        ObservabilityService.init_sentry()
    except Exception as e:
        print(f"[Startup] Observability Sentry init warning: {e}", flush=True)

    try:
        if os.getenv("ENABLE_INPROCESS_AGENT", "false").lower() == "true":
            from agent import run_agent
            print("[Startup] Agent runner pre-warmed successfully.", flush=True)
        else:
            print("[Startup] Standalone voice worker mode active; agent pre-warming deferred.", flush=True)
    except Exception as e:
        print(f"[Startup] Pre-warm agent warning: {e}", flush=True)

    try:
        from app.services.callback_scheduler import CallbackSchedulerService
        CallbackSchedulerService.start_worker()
        print("[Startup] Automated Callback Scheduler Service initiated.", flush=True)
    except Exception as e:
        print(f"[Startup] Callback Scheduler Service start warning: {e}", flush=True)

    try:
        from app.services.number_lifecycle_service import NumberLifecycleService
        NumberLifecycleService.start_worker()
        print("[Startup] Automated Number Lifecycle Worker initiated.", flush=True)
    except Exception as e:
        print(f"[Startup] Number Lifecycle Service start warning: {e}", flush=True)

@app.on_event("shutdown")
async def app_shutdown():
    try:
        from app.services.callback_scheduler import CallbackSchedulerService
        CallbackSchedulerService.stop_worker()
    except Exception as e:
        print(f"[Shutdown] Callback Scheduler Service stop warning: {e}", flush=True)

    try:
        from app.services.number_lifecycle_service import NumberLifecycleService
        NumberLifecycleService.stop_worker()
    except Exception as e:
        print(f"[Shutdown] Number Lifecycle Service stop warning: {e}", flush=True)

@app.api_route("/", methods=["GET", "HEAD"])
def read_root():
    return {"message": "Vaakriti Voice AI Backend is Active"}


@app.get("/api/debug-env")
def debug_env(x_internal_secret: str | None = Header(default=None)):
    expected = os.getenv("INTERNAL_ADMIN_SECRET", "").strip()
    if not expected or x_internal_secret != expected:
        raise HTTPException(status_code=403, detail="Forbidden")
    return {
        "status": "ok",
        "groq_configured": bool(os.environ.get("GROQ_API_KEY")),
        "sarvam_configured": bool(os.environ.get("SARVAM_API_KEY")),
        "google_configured": bool(os.environ.get("GOOGLE_API_KEY")),
        "livekit_configured": bool(os.environ.get("LIVEKIT_API_KEY")),
    }
