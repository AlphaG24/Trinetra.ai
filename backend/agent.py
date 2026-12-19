import os
import sys
import io
import socket

# Force IPv4 socket connections to bypass broken ISP/NAT64 IPv6 routes causing Windows semaphore timeouts
_orig_getaddrinfo = socket.getaddrinfo
def _getaddrinfo_ipv4_first(host, port, family=0, type=0, proto=0, flags=0):
    if family == 0:
        family = socket.AF_INET
    return _orig_getaddrinfo(host, port, family, type, proto, flags)
socket.getaddrinfo = _getaddrinfo_ipv4_first

if sys.platform == 'win32':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except Exception:
        pass
import re
from datetime import datetime, timedelta
import httpx
import json
import time
import logging
import asyncio
import threading
from typing import AsyncIterable, AsyncGenerator, Any, Tuple
import jwt
from dotenv import load_dotenv
from livekit.agents import AutoSubscribe, JobContext, WorkerOptions, JobExecutorType, cli, tts, llm
from livekit.agents.voice import Agent, AgentSession
from livekit.agents.voice.agent import ModelSettings
from livekit.agents.voice.room_io import RoomInputOptions
from database import supabase_admin
from app.services.ai.prompt_guard import enforce_prompt_ai_guard
from app.services.disclosure_service import (
    compose_single_opening_greeting,
    build_compliant_greeting,
    lookup_caller_name_fast,
    render_cached_opening_greeting,
    persist_call_disclosure,
    handle_caller_recording_decline,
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

load_dotenv()

# Warm-import standard OpenAI SDK resources using importlib so it never shadows livekit.plugins.openai
try:
    import importlib
    importlib.import_module("openai.resources")
    importlib.import_module("openai.resources.chat")
    importlib.import_module("openai.resources.beta")
except Exception:
    pass

# Import livekit plugins ensuring `openai` refers to livekit.plugins.openai (with .LLM and .STT)
from livekit.plugins import sarvam, silero, openai, elevenlabs, google

def _start_health_server():
    """Lightweight HTTP server on $PORT for Render health checks and UptimeRobot keep-alive."""
    port_str = os.getenv("PORT")
    if not port_str:
        return
    try:
        import threading
        from http.server import HTTPServer, BaseHTTPRequestHandler

        class HealthHandler(BaseHTTPRequestHandler):
            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Content-type", "application/json")
                self.end_headers()

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"status":"healthy","service":"vaakriti-livekit-agent"}')

            def log_message(self, format, *args):
                return

        port = int(port_str)
        server = HTTPServer(("0.0.0.0", port), HealthHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        print(f"[Render Health] LiveKit worker HTTP keep-alive server active on port {port}", flush=True)
    except Exception as e:
        print(f"[Render Health] Could not start HTTP keep-alive server: {e}", flush=True)


logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger("voice-agent")
logger.setLevel(logging.INFO)

_vad_model = None

def get_vad_model():
    """Lazy-load Silero VAD model on first use with noise-resistant activation threshold to filter background chatter."""
    global _vad_model
    if _vad_model is None:
        logger.info("Loading Silero VAD model on-demand...")
        _vad_model = silero.VAD.load(
            min_speech_duration=0.30,   # Filters out micro-pops, breathing and clicks (>=300ms)
            min_silence_duration=0.55,  # Balanced turn-end detection without premature cutoffs
            activation_threshold=0.68,  # Robust noise-resistant threshold against background whispers/fans
        )
        logger.info("Silero VAD model loaded successfully!")
    return _vad_model

# Asynchronously pre-warm Silero VAD in background thread at startup to eliminate room join latency
try:
    threading.Thread(target=get_vad_model, daemon=True, name="vad-prewarm").start()
except Exception as _th_err:
    pass

# Zero-Latency In-Memory Agent Cache (Prevents DB pool timeout and avoids 15-25s room join latency)
# Populated dynamically per-tenant on first fetch; never hardcode a specific tenant's credentials or brand.
_AGENT_CONFIG_CACHE: dict[str, dict] = {}

async def fetch_agent_config_cached(agent_id: str, timeout_sec: float = 1.5) -> dict | None:
    from app.services import redis_state
    now = time.time()
    cached = _AGENT_CONFIG_CACHE.get(agent_id)
    if cached and (now - cached.get("_cached_at", 0) < 600) and cached.get("_cached_at", 0) > 0:
        return cached

    # Check distributed Redis cache across scaled workers
    dist_cached = redis_state.get_json(f"vaakriti:agent_cfg:{agent_id}")
    if isinstance(dist_cached, dict) and dist_cached.get("id"):
        _AGENT_CONFIG_CACHE[agent_id] = dist_cached
        return dist_cached

    # Attempt fast fetch from DB with strict timeout to never block room join
    try:
        query = supabase_admin.table("agents").select("*, user_id, organization_id").eq("id", agent_id).maybe_single()
        res = await asyncio.wait_for(asyncio.to_thread(query.execute), timeout=timeout_sec)
        if res and res.data:
            data = res.data
            data["_cached_at"] = now
            if str(data.get("voice_id", "")).lower() == "shubh" and not data.get("gender"):
                data["gender"] = "male"

            # Resolve business name from organization or profile if missing
            if not data.get("business_name"):
                org_id = data.get("organization_id")
                if org_id:
                    try:
                        org_res = supabase_admin.table("organizations").select("name").eq("id", org_id).maybe_single().execute()
                        if org_res and org_res.data and org_res.data.get("name"):
                            data["business_name"] = org_res.data["name"]
                    except Exception:
                        pass
                if not data.get("business_name") and data.get("user_id"):
                    try:
                        prof_res = supabase_admin.table("profiles").select("company_name").eq("id", data["user_id"]).maybe_single().execute()
                        if prof_res and prof_res.data and prof_res.data.get("company_name"):
                            data["business_name"] = prof_res.data["company_name"]
                    except Exception:
                        pass

            _AGENT_CONFIG_CACHE[agent_id] = data
            redis_state.set_json(f"vaakriti:agent_cfg:{agent_id}", data, ttl_seconds=600)
            return data
    except Exception as e:
        logger.warning(f"[fetch_agent_config_cached] DB fetch timeout/error ({e}). Using cached/default config.")

    return cached
PROMPTS_DIR = os.path.join(os.path.dirname(__file__), "prompts")


def load_system_prompt() -> str:
    """Load the Vikram Sharma professional sales agent prompt with AI truthfulness enforcement."""
    try:
        prompt_path = os.path.join(PROMPTS_DIR, "vikram_sharma.txt")
        with open(prompt_path, "r", encoding="utf-8") as f:
            return enforce_prompt_ai_guard(f.read())
    except:
        logger.warning("Could not load vikram_sharma.txt, using fallback prompt")
        fallback = """You are a professional AI sales agent.
        Speak warm, confident Hinglish. Be persuasive but never pushy.
        Handle objections professionally. Always try to convert the prospect.
        Keep responses under 2 sentences. Match the prospect's language.
        Always be transparent that you are an AI assistant if asked. Never claim to be human."""
        return enforce_prompt_ai_guard(fallback)


# ============================================================
# MULTI-PERSONALITY ENGINE
# ============================================================
# These helpers are ONLY called when an agent has 2+ personalities
# enabled in its `personalities` JSONB column.
# Single-personality agents never touch this code path.

def _count_enabled_personalities(personalities_raw) -> int:
    """Count how many personalities are enabled. Returns 0 for null/invalid input."""
    if not personalities_raw:
        return 0
    try:
        if isinstance(personalities_raw, str):
            personalities_raw = json.loads(personalities_raw)
        return sum(1 for v in personalities_raw.values() if v is True)
    except Exception:
        return 0


def _get_transcript_messages(agent_instance):
    """Safely extract ChatMessage list from agent_instance's chat_ctx."""
    if not agent_instance:
        return []
    chat_ctx = getattr(agent_instance, 'chat_ctx', None)
    if not chat_ctx and hasattr(agent_instance, 'session'):
        chat_ctx = getattr(agent_instance.session, 'chat_ctx', None)
    if not chat_ctx:
        return []
    raw_msgs = getattr(chat_ctx, 'messages', None)
    if not raw_msgs:
        return []
    msgs = raw_msgs() if callable(raw_msgs) else raw_msgs
    return msgs if isinstance(msgs, (list, tuple)) else []


async def apply_multi_personality_prompt(
    agent_instance,
    user_message: str,
    enabled_personalities: dict,
    base_prompt_suffix: str,
    agent_data: dict,
) -> None:
    """
    Classify intent and update the agent's system prompt if intent changed.

    SAFETY:
    - Only called when enabled_personalities has 2+ True values.
    - Fully wrapped in try/except — any failure is logged and silently ignored.
    - 500ms timeout enforced inside IntentClassifier.classify().
    - Conversation history is NEVER modified — only the system instructions change.
    """
    try:
        from app.services.intent_classifier import IntentClassifier
        from app.services.prompt_service import PromptService
        from database import supabase_admin as _supabase

        # Build context from existing chat history
        context = ""
        try:
            msgs = _get_transcript_messages(agent_instance)
            recent_msgs = msgs[-6:] if msgs else []
            context = "\n".join(
                f"{getattr(m, 'role', '')}: {getattr(m, 'content', '')}" for m in recent_msgs
                if hasattr(m, 'role') and getattr(m, 'role', '') in ("user", "assistant") and getattr(m, 'content', None)
            )
        except Exception:
            pass

        classifier = IntentClassifier()
        new_intent = await classifier.classify(user_message, enabled_personalities, context)

        previous_intent = getattr(agent_instance, '_current_multi_intent', None)

        if new_intent == previous_intent:
            return  # No change — nothing to do

        # Intent changed — load the new system prompt
        prompt_svc = PromptService(_supabase)
        new_base_prompt = await prompt_svc.get_prompt(new_intent)

        # Replace agent_name placeholder
        raw_name = agent_data.get('name', 'Agent')
        clean_name = re.sub(r'^\[[^\]]+\]\s*', '', raw_name)
        clean_name = re.sub(r'\s*-\s*(Demo|Trial)\s*$', '', clean_name, flags=re.IGNORECASE)
        new_base_prompt = new_base_prompt.replace('{{agent_name}}', clean_name)
        new_base_prompt = new_base_prompt.replace('{agentName}', clean_name)

        # Append the personality style suffix and expressive rules from main prompt
        full_new_prompt = new_base_prompt + base_prompt_suffix

        # Update the agent's live instructions if the SDK supports it
        if hasattr(agent_instance, 'update_instructions'):
            agent_instance.update_instructions(full_new_prompt)
        elif hasattr(agent_instance, '_instructions'):
            agent_instance._instructions = full_new_prompt

        agent_instance._current_multi_intent = new_intent
        logger.info(
            f"[MULTI-PERSONALITY] Intent switched: {previous_intent or 'initial'} → {new_intent}"
        )

    except Exception as e:
        logger.warning(f"[MULTI-PERSONALITY] apply_multi_personality_prompt failed (non-fatal): {e}")

def clean_ssml(text: str, is_transcript: bool = False) -> str:
    if not text:
        return ""
    # Strip any internal system prompts, flow notes, objection handling, or conversation guidance brackets
    text = re.sub(r'\[(?:CRITICAL|FLOW NOTE|OBJECTION|CONVERSATION GUIDANCE)[^\]]*\]', '', text, flags=re.IGNORECASE)
    # Convert direction/audio emotion tags into natural spoken vocalizations for telephony TTS
    text = re.sub(r'\[(?:laughs?|chuckles?|giggles?)\]|\((?:laughs?|chuckles?|giggles?)\)|\*(?:laughs?|chuckles?|giggles?)\*', 'Haha, ', text, flags=re.IGNORECASE)
    text = re.sub(r'\[(?:sighs?|sighing)\]|\((?:sighs?|sighing)\)|\*(?:sighs?|sighing)\*', 'Ah... ', text, flags=re.IGNORECASE)
    text = re.sub(r'\[(?:gasps?|gasping)\]|\((?:gasps?|gasping)\)|\*(?:gasps?|gasping)\*', 'Oh! ', text, flags=re.IGNORECASE)
    # Remove markdown bold/italics
    text = re.sub(r'\*\*(.+?)\*\*', r'\1', text)
    text = text.replace('**', '')
    text = re.sub(r'\*(.+?)\*', r'\1', text)
    # Remove any double parenthesis tags like ((warm)), ((/warm)), ((pause)), ((slow))
    text = re.sub(r'\(\([^)]*\)\)', '', text)
    # Remove single parentheses with common tone tags like (pause), (warm)
    text = re.sub(r'\((?:warm|slow|pause|breath|whisper|emph)\)', '', text, flags=re.IGNORECASE)
    # Remove double brackets like [[...]]
    text = re.sub(r'\[\[[^\]]*\]\]', '', text)
    # Remove remaining square brackets that enclose non-spoken action tags [like this]
    text = re.sub(r'\[(?:pause|clears throat|cough|whisper|emph)\]', '', text, flags=re.IGNORECASE)
    # Ensure natural laughter markers "Haha" or "Hehe" have a trailing comma for neural pause/intonation
    text = re.sub(r'\b(Haha|Hehe)\b(?!\s*[,!])', r'\1,', text, flags=re.IGNORECASE)
    # Remove XML / SSML tags like <break>, <emphasis>
    text = re.sub(r'<[^>]+>', '', text)
    # Remove emojis
    text = re.sub(r'[\U0001F600-\U0001F64F\U0001F300-\U0001F5FF\U0001F680-\U0001F6FF]', '', text)
    # Remove text emoticons
    text = text.replace(':)', '').replace(':(', '').replace(':D', '')
    # Normalize non-breaking hyphens, em-dashes and en-dashes into natural pause commas or spaces
    text = text.replace('\u2011', ' ').replace('—', ', ').replace('–', ', ')
    text = text.replace('\u00a0', ' ')
    # Clean up double punctuation and spacing before punctuation
    text = re.sub(r'[,;]\s*[,;]', ',', text)
    # Normalize 24/7 and 24 × 7 so Indian TTS speaks naturally instead of "chaubis by saat"
    text = re.sub(r'\b24/7\b', 'twenty-four seven', text)
    text = re.sub(r'24/7', 'twenty-four seven', text)
    text = text.replace('24 × 7', 'twenty-four seven').replace('24x7', 'twenty-four seven')
    # Eliminate accidental double AI acronyms (e.g. "Trinetra AI AI voice agents" -> "Trinetra AI voice agents")
    text = re.sub(r'\b(Trinetra\s+AI|Vaakriti\s+AI)\s+AI\b', r'\1', text, flags=re.IGNORECASE)
    text = re.sub(r'\bAI\s+AI\b', 'AI', text, flags=re.IGNORECASE)
    # Clean whitespace and strip stray enclosing quotes
    text = re.sub(r'\s+', ' ', text).strip()
    text = text.strip('"\'`“”‘’').strip()
    return text


def parse_datetime_to_iso(dt_str: str, default_tz: str = 'Asia/Kolkata') -> str:
    """Convert natural language datetime strings to ISO-8601 UTC for PostgreSQL timestamptz."""
    import zoneinfo
    try:
        import dateutil.parser as dateutil_parser
    except ImportError:
        dateutil_parser = None
    if not dt_str or not str(dt_str).strip() or str(dt_str).strip().lower() in ('upcoming', 'scheduled', 'none', 'null', 'tbd', ''):
        dt = datetime.now(zoneinfo.ZoneInfo(default_tz)) + timedelta(days=1)
        dt = dt.replace(hour=10, minute=0, second=0, microsecond=0)
        return dt.astimezone(zoneinfo.ZoneInfo('UTC')).strftime('%Y-%m-%dT%H:%M:%SZ')
    clean_s = str(dt_str).strip()
    if dateutil_parser:
        try:
            parsed = dateutil_parser.parse(clean_s)
            if not parsed.tzinfo:
                parsed = parsed.replace(tzinfo=zoneinfo.ZoneInfo(default_tz))
            return parsed.astimezone(zoneinfo.ZoneInfo('UTC')).strftime('%Y-%m-%dT%H:%M:%SZ')
        except Exception:
            pass
    s_lower = clean_s.lower()
    now = datetime.now(zoneinfo.ZoneInfo(default_tz))
    target_date = now.date()
    if any(w in s_lower for w in ['tomorrow', 'kal', 'agla din', 'next day']):
        target_date = now.date() + timedelta(days=1)
    elif any(w in s_lower for w in ['parso', 'day after tomorrow']):
        target_date = now.date() + timedelta(days=2)
    elif any(w in s_lower for w in ['today', 'aaj', 'evening', 'shaam', 'dopahar']):
        target_date = now.date()
    hour, minute = 10, 0
    time_match = re.search(r'(\d{1,2})(?::(\d{2}))?\s*(am|pm|baje)?', s_lower)
    if time_match:
        h = int(time_match.group(1))
        m = int(time_match.group(2)) if time_match.group(2) else 0
        ampm = time_match.group(3) or ''
        if 'pm' in ampm or (ampm == 'baje' and h in [1, 2, 3, 4, 5, 6, 7]):
            if h < 12: h += 12
        elif 'am' in ampm:
            if h == 12: h = 0
        hour, minute = h, m
    res_dt = datetime(target_date.year, target_date.month, target_date.day, hour, minute, 0, tzinfo=zoneinfo.ZoneInfo(default_tz))
    return res_dt.astimezone(zoneinfo.ZoneInfo('UTC')).strftime('%Y-%m-%dT%H:%M:%SZ')


DIGIT_WORDS = {
    '0': 'zero', '1': 'one', '2': 'two', '3': 'three', '4': 'four',
    '5': 'five', '6': 'six', '7': 'seven', '8': 'eight', '9': 'nine'
}

DEVA_DIGITS_MAP = {
    '०': '0', '१': '1', '२': '2', '३': '3', '४': '4',
    '५': '5', '६': '6', '७': '7', '८': '8', '९': '9'
}

ENGLISH_CARDINAL_WORDS = {
    0: 'zero', 1: 'one', 2: 'two', 3: 'three', 4: 'four', 5: 'five',
    6: 'six', 7: 'seven', 8: 'eight', 9: 'nine', 10: 'ten',
    11: 'eleven', 12: 'twelve', 13: 'thirteen', 14: 'fourteen', 15: 'fifteen',
    16: 'sixteen', 17: 'seventeen', 18: 'eighteen', 19: 'nineteen', 20: 'twenty',
    21: 'twenty-one', 22: 'twenty-two', 23: 'twenty-three', 24: 'twenty-four', 25: 'twenty-five',
    26: 'twenty-six', 27: 'twenty-seven', 28: 'twenty-eight', 29: 'twenty-nine', 30: 'thirty',
    31: 'thirty-one', 32: 'thirty-two', 33: 'thirty-three', 34: 'thirty-four', 35: 'thirty-five',
    36: 'thirty-six', 37: 'thirty-seven', 38: 'thirty-eight', 39: 'thirty-nine', 40: 'forty',
    41: 'forty-one', 42: 'forty-two', 43: 'forty-three', 44: 'forty-four', 45: 'forty-five',
    46: 'forty-six', 47: 'forty-seven', 48: 'forty-eight', 49: 'forty-nine', 50: 'fifty',
    55: 'fifty-five', 60: 'sixty', 70: 'seventy', 80: 'eighty', 90: 'ninety', 100: 'one hundred'
}

def number_to_english_words(n: int) -> str:
    """Recursively converts integers up to 10,000,000 (hundreds, thousands, lakhs, crores) into natural English words."""
    if n == 0:
        return 'zero'
    if n in ENGLISH_CARDINAL_WORDS:
        return ENGLISH_CARDINAL_WORDS[n]
    if n < 100:
        tens = (n // 10) * 10
        ones = n % 10
        return f"{ENGLISH_CARDINAL_WORDS.get(tens, '')}-{ENGLISH_CARDINAL_WORDS.get(ones, '')}"
    if n < 1000:
        hundreds = n // 100
        rem = n % 100
        h_str = f"{number_to_english_words(hundreds)} hundred"
        return f"{h_str} {number_to_english_words(rem)}" if rem else h_str
    if n < 100000:
        thousands = n // 1000
        rem = n % 1000
        t_str = f"{number_to_english_words(thousands)} thousand"
        return f"{t_str} {number_to_english_words(rem)}" if rem else t_str
    if n < 10000000:
        lakhs = n // 100000
        rem = n % 100000
        l_str = f"{number_to_english_words(lakhs)} lakh"
        return f"{l_str} {number_to_english_words(rem)}" if rem else l_str
    crores = n // 10000000
    rem = n % 10000000
    c_str = f"{number_to_english_words(crores)} crore"
    return f"{c_str} {number_to_english_words(rem)}" if rem else c_str

def verbalize_digits(text: str) -> str:
    """Convert emails, times, percentages, phone numbers, prices, and numbers into clear English spoken words.
    - Emails: 'Ketan24475@gmail.com' -> 'Ketan two four four seven five at gmail dot com'
    - Times: '10am' -> 'ten AM', '10 baje' -> 'ten baje', '5 baje' -> 'five baje', '10:30' -> 'ten thirty'
    - Percentages: '50%' -> 'fifty percent', '10%' -> 'ten percent'
    - Currency / Price: '₹99' -> 'ninety-nine rupees', '₹1499' -> 'one thousand four hundred ninety-nine rupees'
    - Phone numbers (7-15 digits): '9876543210' -> 'nine eight seven six five, four three two one zero'
    - All numbers: pronounced in fluent words so Indian neural TTS NEVER speaks numbers robotically or in raw digits."""
    if not text:
        return text

    # Convert any Devanagari numerals to standard ASCII digits first
    for deva, asc in DEVA_DIGITS_MAP.items():
        text = text.replace(deva, asc)

    # 1. 24/7 pronunciation
    text = re.sub(r'\b24/7\b', 'twenty-four seven', text)
    text = re.sub(r'24/7', 'twenty-four seven', text)
    text = re.sub(r'२४/७', '24 घंटे', text)

    # 2. Email verbalization: convert e.g. Ketan24475@gmail.com into natural spoken English
    def _verbalize_email(m):
        u, d = m.group(1), m.group(2)
        chunks = re.findall(r'[a-zA-Z]+|\d+|[._+-]', u)
        res = []
        for c in chunks:
            if c.isdigit():
                res.append(' '.join(DIGIT_WORDS.get(x, x) for x in c))
            elif c == '.':
                res.append('dot')
            elif c in ('_', '-'):
                res.append('dash')
            else:
                res.append(c)
        user_spoken = " ".join(res)
        domain_spoken = d.replace(".", " dot ")
        return f"{user_spoken} at {domain_spoken}"

    text = re.sub(r'\b([a-zA-Z0-9_.+-]+)@([a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+)\b', _verbalize_email, text)

    # 3. Time verbalization (e.g. 10am, 10:00 am, 10:30 pm, 10 baje, 5 baje, 10:00, 10:30)
    HINDI_HOURS = {
        1: 'ek', 2: 'do', 3: 'teen', 4: 'chaar', 5: 'paanch', 6: 'chhe',
        7: 'saat', 8: 'aath', 9: 'nau', 10: 'das', 11: 'gyaarah', 12: 'baarah'
    }
    def _format_baje_min(m):
        hr = int(m.group(1))
        mn = int(m.group(2))
        h_word = HINDI_HOURS.get(hr, number_to_english_words(hr))
        if mn == 30:
            return f"saadhe {h_word} {m.group(3)}"
        elif mn == 15:
            return f"sawa {h_word} {m.group(3)}"
        elif mn == 45:
            next_hr = HINDI_HOURS.get((hr % 12) + 1, number_to_english_words((hr % 12) + 1))
            return f"paune {next_hr} {m.group(3)}"
        return f"{h_word} {number_to_english_words(mn)} {m.group(3)}"

    def _format_baje(m):
        hr = int(m.group(1))
        h_word = HINDI_HOURS.get(hr, number_to_english_words(hr))
        return f"{h_word} {m.group(2)}"

    text = re.sub(r'\b(\d{1,2}):(\d{2})\s*(baje|bje)\b', _format_baje_min, text, flags=re.I)
    text = re.sub(r'\b(\d{1,2})(?::00)?\s*(baje|bje)\b', _format_baje, text, flags=re.I)
    text = re.sub(r'\b(\d{1,2}):00\s*(am|pm)\b', lambda m: f"{number_to_english_words(int(m.group(1)))} {m.group(2).upper()}", text, flags=re.I)
    text = re.sub(r'\b(\d{1,2}):(\d{2})\s*(am|pm)\b', lambda m: f"{number_to_english_words(int(m.group(1)))} {number_to_english_words(int(m.group(2)))} {m.group(3).upper()}", text, flags=re.I)
    text = re.sub(r'\b(\d{1,2})\s*(am|pm)\b', lambda m: f"{number_to_english_words(int(m.group(1)))} {m.group(2).upper()}", text, flags=re.I)
    text = re.sub(r'\b(\d{1,2}):00\b', lambda m: f"{number_to_english_words(int(m.group(1)))}", text)
    text = re.sub(r'\b(\d{1,2}):(\d{2})\b', lambda m: f"{number_to_english_words(int(m.group(1)))} {number_to_english_words(int(m.group(2)))}", text)

    # 4. Percentages: 50%, 10%
    text = re.sub(r'\b(\d{1,3})\s*%', lambda m: f"{number_to_english_words(int(m.group(1)))} percent", text)

    # 5. Currency / Price: ₹9,999/mahine, ₹ 9,999, Rs. 9,999, ₹500, Rs. 500, 99rs, 1499 rupees
    def _format_currency(m):
        amt_str = m.group(1).replace(',', '')
        period = m.group(2) if len(m.groups()) >= 2 else None
        try:
            amt = int(amt_str)
            w = number_to_english_words(amt)
        except ValueError:
            return m.group(0)
        res = f"{w} rupees"
        if period:
            p_clean = period.lower()
            if any(k in p_clean for k in ['mahine', 'mahina', 'month', 'mo']):
                res += " per month"
            elif any(k in p_clean for k in ['year', 'saal', 'yr']):
                res += " per year"
            elif any(k in p_clean for k in ['din', 'day']):
                res += " per day"
        return res

    text = text.replace('24 × 7', 'twenty-four seven').replace('24x7', 'twenty-four seven')
    text = re.sub(r'[₹]\s*([\d,]+)(?:\s*/\s*([a-zA-Z]+))?', _format_currency, text)
    text = re.sub(r'\bRs\.?\s*([\d,]+)(?:\s*/\s*([a-zA-Z]+))?\b', _format_currency, text, flags=re.I)
    text = re.sub(r'\b([\d,]+)\s*(?:rs|rupees|rupee)(?:\s*/\s*([a-zA-Z]+))?\b', _format_currency, text, flags=re.I)
    text = re.sub(r'\s*/\s*(mahine|month|mo|din|day|saal|year)\b', r' per \1', text, flags=re.I)

    # 6. Quantities with units (e.g. 14 days, 7 days, 10 min, 30 minutes, 24 hours, 5 months)
    text = re.sub(
        r'\b(\d+)\s*(days?|din|hours?|ghante|mins?|minutes?|secs?|seconds?|weeks?|hafte|months?|mahine|years?|saal)\b',
        lambda m: f"{number_to_english_words(int(m.group(1)))} {m.group(2)}",
        text,
        flags=re.I
    )

    # 7. Phone numbers (7-15 digits): speak digit-by-digit with a natural mid-pause comma
    def _replace_phone_chunk(match):
        digits = match.group(0)
        words = [DIGIT_WORDS.get(d, d) for d in digits]
        if len(words) == 10:
            return " ".join(words[:5]) + ", " + " ".join(words[5:])
        elif len(words) >= 4:
            mid = len(words) // 2
            return " ".join(words[:mid]) + ", " + " ".join(words[mid:])
        return " ".join(words)

    text = re.sub(r'\b\d{7,15}\b', _replace_phone_chunk, text)

    # 8. Verbalize single isolated digits in numeric contexts (e.g. 'number hai 6', 'digit 4', 'code 9')
    text = re.sub(
        r'\b(number|no\.?|code|digit|dial|hai|he|tha|thi)\s+([0-9])\b',
        lambda m: f"{m.group(1)} {DIGIT_WORDS.get(m.group(2), m.group(2))}",
        text,
        flags=re.IGNORECASE
    )

    # 9. Verbalize standalone numbers (1 to 6 digits) so neural TTS never encounters raw digits
    text = re.sub(
        r'\b(\d{1,6})\b',
        lambda m: number_to_english_words(int(m.group(1))),
        text
    )

    return text

def fix_gender_verbs(text: str, gender: str, caller_gender: str = "male") -> str:
    """Post-process LLM output and TTS text to enforce gender-consistent Hindi/Hinglish verb forms
    and natural spoken pronunciation (e.g. 24/7 -> twenty-four seven, phone numbers in English digits)."""
    if not text:
        return text

    # Strip any stray enclosing quotes from TTS/LLM output
    text = text.strip().strip('"\'`“”‘’').strip()

    # Fix phone numbers so TTS speaks digits in English instead of Hindi cardinal numbers
    text = verbalize_digits(text)

    # Fix 24/7 pronunciation so TTS never says 'chaubis by saat'
    text = re.sub(r'\b24/7\b', 'twenty-four seven', text)
    text = re.sub(r'24/7', 'twenty-four seven', text)
    text = re.sub(r'२४/७', '24 घंटे', text)

    # Fix literal mistranslations of "I see" -> "seekh rahi hoon" / "seekh raha hoon"
    text = re.sub(r'\b(?:main\s+)?seekh\s+(?:rahi|raha)\s+(?:hoon|hu|hun|hoo)\b', 'mujhe pata chala', text, flags=re.IGNORECASE)
    text = re.sub(r'\bseekh\s+rahe\s+hain\b', 'dekh rahe hain', text, flags=re.IGNORECASE)

    # Rule: Addressing the caller ('Aap') in polite Hindi/Hinglish
    # If caller is not confirmed female, 'aap' must ALWAYS take respectful masculine plural,
    # NEVER feminine ('rahi hongi', 'rahi hain', 'chahti hain', 'sakti hain')!
    if caller_gender != 'female':
        text = re.sub(r'\baap\s+([^.?!,]+?)\s+rahi\s+hongi\b', r'aap \1 rahe honge', text, flags=re.IGNORECASE)
        text = re.sub(r'\baap\s+([^.?!,]+?)\s+rahi\s+hain\b', r'aap \1 rahe hain', text, flags=re.IGNORECASE)
        text = re.sub(r'\baap\s+([^.?!,]+?)\s+sakti\s+hain\b', r'aap \1 sakte hain', text, flags=re.IGNORECASE)
        text = re.sub(r'\baap\s+([^.?!,]+?)\s+chahti\s+hain\b', r'aap \1 chahte hain', text, flags=re.IGNORECASE)
        text = re.sub(r'\baap\s+([^.?!,]+?)\s+karti\s+hain\b', r'aap \1 karte hain', text, flags=re.IGNORECASE)
        text = re.sub(r'\baap\s+call\s+kar\s+rahi\s+hongi\b', 'aap call kar rahe honge', text, flags=re.IGNORECASE)
        text = re.sub(r'\bkar\s+rahi\s+hongi\b', 'kar rahe honge', text, flags=re.IGNORECASE)

    if not gender:
        return text

    if gender == 'female':
        # male -> female verb corrections
        text = re.sub(r'\b([a-zA-Z\u0900-\u097F]+)\s+raha\s+(hoon|hu|hun|hoo)\b', r'\1 rahi \2', text, flags=re.IGNORECASE)
        text = re.sub(r'\b([a-zA-Z\u0900-\u097F]+)\s+sakta\s+(hoon|hu|hun|hoo)\b', r'\1 sakti \2', text, flags=re.IGNORECASE)
        text = re.sub(r'\b(karta|chahta|samajhta|dekhta|sochta|bolta|sunta|jaanta|maanta|batata|dikhata)\s+(hoon|hu|hun|hoo)\b', 
                       lambda m: m.group(1).rstrip('a') + 'i ' + m.group(2), text, flags=re.IGNORECASE)
        text = re.sub(r'\brha\s+(hu|hoon|hun|hoo)\b', r'rahi \1', text, flags=re.IGNORECASE)
        text = re.sub(r'\brhi\s+(hu|hoon|hun|hoo)\b', r'rahi \1', text, flags=re.IGNORECASE)
        text = re.sub(r'\bbhej\s+deta\s+(hoon|hu|hun|hoo)\b', r'bhej deti \1', text, flags=re.IGNORECASE)
        text = re.sub(r'\bcall\s+nahi\s+karunga\b', 'call nahi karungi', text, flags=re.IGNORECASE)
        text = re.sub(r'\blamba\s+time\s+nahi\s+lunga\b', 'lamba time nahi lungi', text, flags=re.IGNORECASE)
        text = re.sub(r'\bconnect\s+kar\s+lunga\b', 'connect kar lungi', text, flags=re.IGNORECASE)
        text = re.sub(r'\bseedhi\s+baat\s+karta\s+(hoon|hu|hun|hoo)\b', r'seedhi baat karti \1', text, flags=re.IGNORECASE)
    elif gender == 'male':
        # female -> male verb corrections (catches bhej rahi hoon, confirm kar rahi hoon, sakti hoon, etc.)
        text = re.sub(r'\b([a-zA-Z\u0900-\u097F]+)\s+rahi\s+(hoon|hu|hun|hoo)\b', r'\1 raha \2', text, flags=re.IGNORECASE)
        text = re.sub(r'\b([a-zA-Z\u0900-\u097F]+)\s+sakti\s+(hoon|hu|hun|hoo)\b', r'\1 sakta \2', text, flags=re.IGNORECASE)
        text = re.sub(r'\b(karti|chahti|samajhti|dekti|sochti|bolti|sunti|jaanti|maanti|batati|dikhati)\s+(hoon|hu|hun|hoo)\b', 
                       lambda m: m.group(1).rstrip('i') + 'a ' + m.group(2), text, flags=re.IGNORECASE)
        text = re.sub(r'\brha\s+(hu|hoon|hun|hoo)\b', r'raha \1', text, flags=re.IGNORECASE)
        text = re.sub(r'\brhi\s+(hu|hoon|hun|hoo)\b', r'raha \1', text, flags=re.IGNORECASE)
        text = re.sub(r'\bbhej\s+deti\s+(hoon|hu|hun|hoo)\b', r'bhej deta \1', text, flags=re.IGNORECASE)
        text = re.sub(r'\bcall\s+nahi\s+karungi\b', 'call nahi karunga', text, flags=re.IGNORECASE)
        text = re.sub(r'\blamba\s+time\s+nahi\s+lungi\b', 'lamba time nahi lunga', text, flags=re.IGNORECASE)
        text = re.sub(r'\bconnect\s+kar\s+lungi\b', 'connect kar lunga', text, flags=re.IGNORECASE)
        text = re.sub(r'\bseedhi\s+baat\s+karti\s+(hoon|hu|hun|hoo)\b', r'seedhi baat karta \1', text, flags=re.IGNORECASE)
    return text

def text_to_ssml(text: str, provider: str = "sarvam") -> str:
    """Convert marker-rich text to SSML for expressive TTS (legacy fallback, clean_ssml takes priority)"""
    return clean_ssml(text)

class ExpressiveTTSStream(tts.SynthesizeStream):
    def __init__(self, tts_instance, underlying_stream, provider="sarvam", gender="", caller_gender="male"):
        import re
        self._underlying = underlying_stream
        self._tts = tts_instance
        self._provider = provider
        self._gender = gender
        self._caller_gender = caller_gender
        self._buffer = ""

    async def _run(self, output_emitter) -> None:
        pass

    @property
    def tts(self):
        return self._tts

    @property
    def conn_options(self):
        return self._underlying.conn_options

    def push_text(self, text: str) -> None:
        import re
        if not text:
            return
        self._buffer += text

        # Split on natural full sentence boundaries: full stop, question mark, exclamation, or newline
        # Avoid splitting on commas or dots inside emails/times to prevent choppy audio packet pops
        parts = re.split(r'([.!?।\n]+(?:\s+|$))', self._buffer)
        if len(parts) >= 3:
            # We have at least one complete sentence
            complete_chunk = "".join(parts[:-1])
            self._buffer = parts[-1]
            cleaned = fix_gender_verbs(clean_ssml(complete_chunk), self._gender, self._caller_gender)
            if cleaned.strip():
                self._underlying.push_text(cleaned)
        elif len(self._buffer) >= 140 and " " in self._buffer:
            # If no sentence boundary after 140 chars, split on last word boundary to keep audio flowing smoothly
            last_space = self._buffer.rfind(" ")
            chunk = self._buffer[:last_space]
            self._buffer = self._buffer[last_space + 1:]
            cleaned = fix_gender_verbs(clean_ssml(chunk), self._gender, self._caller_gender)
            if cleaned.strip():
                self._underlying.push_text(cleaned + " ")

    def flush(self) -> None:
        if self._buffer.strip():
            cleaned = fix_gender_verbs(clean_ssml(self._buffer), self._gender, self._caller_gender)
            if cleaned.strip():
                self._underlying.push_text(cleaned)
            self._buffer = ""
        self._underlying.flush()

    def end_input(self) -> None:
        if self._buffer.strip():
            cleaned = fix_gender_verbs(clean_ssml(self._buffer), self._gender, self._caller_gender)
            if cleaned.strip():
                self._underlying.push_text(cleaned)
            self._buffer = ""
        self._underlying.end_input()

    async def aclose(self, *args, **kwargs) -> None:
        await self._underlying.aclose(*args, **kwargs)

    def __aiter__(self):
        return self._underlying.__aiter__()

    async def __anext__(self):
        return await self._underlying.__anext__()

class ExpressiveTTSWrapper(tts.TTS):
    def __init__(self, underlying_tts, provider="sarvam", gender="", caller_gender_fn=None):
        self._underlying = underlying_tts
        self._provider = provider
        self._gender = gender
        self._caller_gender_fn = caller_gender_fn
        super().__init__(
            capabilities=underlying_tts.capabilities,
            sample_rate=underlying_tts.sample_rate,
            num_channels=underlying_tts.num_channels,
        )

    @property
    def label(self):
        return self._underlying.label

    @property
    def model(self):
        return self._underlying.model

    @property
    def provider(self):
        return self._underlying.provider

    def synthesize(self, text: str, *args, **kwargs):
        caller_g = self._caller_gender_fn() if callable(self._caller_gender_fn) else "male"
        cleaned = fix_gender_verbs(clean_ssml(text), self._gender, caller_g)
        return self._underlying.synthesize(cleaned, *args, **kwargs)

    def stream(self, *args, **kwargs):
        underlying_stream = self._underlying.stream(*args, **kwargs)
        caller_g = self._caller_gender_fn() if callable(self._caller_gender_fn) else "male"
        return ExpressiveTTSStream(self, underlying_stream, provider=self._provider, gender=self._gender, caller_gender=caller_g)

    def update_options(self, *args, **kwargs):
        """Pass through dynamic TTS option updates (e.g. target_language_code, speaker) to underlying engine."""
        if hasattr(self._underlying, "update_options"):
            return self._underlying.update_options(*args, **kwargs)

def generate_personalized_greeting(name: str, tags: list, last_call: str | None, notes: str | None, language: str, gender: str, company_name: str = "") -> str:
    """Generate a warm, natural personalized greeting based on customer history (Rule 27: First Name Only)"""
    is_hindi = language in ['hinglish', 'hi-IN']
    bot_name = "Anushka" if gender == 'female' else "Vikram"
    
    # Rule 27: Never use customer's full name, use first name only
    first_name = ""
    if name and str(name).strip():
        parts = str(name).strip().split()
        first_name = parts[0].capitalize() if parts else ""
    
    is_vip = tags and any(t.lower() in ['vip', 'premium', 'high-value'] for t in tags)
    comp_hindi = f" {company_name} se" if company_name else " humari team se"
    comp_eng = f" from {company_name}" if company_name else ""
    
    if is_hindi:
        # Use resolver for gender-correct verb forms (supports male/female/neutral)
        _gp = resolve_gendered_phrases(gender=gender)
        _v_bol = _gp["v_bol"]
        _v_madad = _gp["v_madad"]
        greet = f"Namaste {first_name} ji" if first_name else "Namaste ji"
        if is_vip:
            greet += f", swagat hai aapka. Main{comp_hindi} {bot_name} {_v_bol}. Kaise hain aap?"
        else:
            greet += f", main{comp_hindi} {bot_name} {_v_bol}. Kaise help {_v_madad}?"
    else:
        greet = f"Hello {first_name}" if first_name else "Hello"
        if is_vip:
            greet += f"! Welcome back. This is {bot_name}{comp_eng}. How are you doing today?"
        else:
            greet += f"! Thank you for calling. This is {bot_name}{comp_eng}. How can I help you today?"
            
    return greet


def extract_business_info(system_prompt: str, agent_data: dict | None, profile_data: dict | None) -> dict:
    """
    Dynamically extracts the user's business identity and services from:
    1. === BUSINESS CONTEXT === header in system_prompt
    2. agent_data fields (business_name, company_name)
    3. profile_data company_name
    Never defaults to 'Trinetra AI' so agents speak authentically for the user's business.
    """
    business_name = ""
    services = ""
    industry = ""
    target_audience = ""
    
    if system_prompt:
        bc_match = re.search(r'=== BUSINESS CONTEXT ===([\s\S]*?)========================', system_prompt)
        if bc_match:
            bc_text = bc_match.group(1)
            bn = re.search(r'(?:Business Name|Company Name):\s*(.+)', bc_text, re.IGNORECASE)
            if bn:
                business_name = bn.group(1).strip()
            sv = re.search(r'(?:Services Offered|Services|Business Description):\s*(.+)', bc_text, re.IGNORECASE)
            if sv:
                services = sv.group(1).strip()
            ind = re.search(r'Industry:\s*(.+)', bc_text, re.IGNORECASE)
            if ind:
                industry = ind.group(1).strip()
            ta = re.search(r'Target Audience:\s*(.+)', bc_text, re.IGNORECASE)
            if ta:
                target_audience = ta.group(1).strip()

    if not business_name and agent_data:
        business_name = agent_data.get("business_name") or agent_data.get("company_name") or ""

    if not business_name and profile_data:
        business_name = profile_data.get("company_name") or ""

    # Clean out placeholder/unknown values
    if business_name.strip().lower() in ("nhi maalum", "unknown", "none", "null", "n/a"):
        business_name = ""

    return {
        "business_name": business_name.strip(),
        "services": services.strip(),
        "industry": industry.strip(),
        "target_audience": target_audience.strip()
    }


def resolve_agent_greeting(
    raw_greeting: str | None,
    clean_name: str,
    business_name: str,
    campaign_contact: dict | None,
    customer: dict | None,
    language: str,
    gender_tag: str,
    direction: str = "outbound",
    agent_config: dict | None = None,
    purpose: str | None = None
) -> Tuple[str, str, str]:
    """
    Single source of truth bridge in agent.py.
    Calls compose_single_opening_greeting to produce ONE final opening utterance
    with caller name, mandatory disclosure, and dashboard pitch.
    """
    c_name = None
    if campaign_contact:
        c_name = campaign_contact.get("full_name") or campaign_contact.get("name")
    elif customer:
        c_name = customer.get("full_name") or customer.get("name")

    # Extract disclosure configuration
    disclosure_cfg = (agent_config or {}).get("disclosure_config") or {}
    raw_consent_mode = disclosure_cfg.get("consent_mode")
    lawyer_confirmed = bool((disclosure_cfg.get("exemption_details") or {}).get("lawyer_confirmed", False))
    phone_val = (campaign_contact.get("phone_number") if campaign_contact else None) or (customer.get("phone") if customer else None)
    
    consent_mode = resolve_jurisdiction_consent_mode(
        configured_mode=raw_consent_mode,
        phone_number=phone_val,
        country_code=disclosure_cfg.get("jurisdiction"),
        call_direction=direction,
        is_marketing=True,
        lawyer_confirmed=lawyer_confirmed
    )
    variant = select_disclosure_variant(agent_config)
    recording_exempt = bool(disclosure_cfg.get("recording_notice_exempt", False))
    resolved_purpose = purpose or (campaign_contact.get("notes") if campaign_contact else None)


    return compose_single_opening_greeting(
        dashboard_greeting=raw_greeting,
        agent_name=clean_name,
        business_name=business_name,
        caller_name=c_name,
        direction=direction,
        language=language,
        gender_tag=gender_tag,
        purpose=resolved_purpose,
        consent_mode=consent_mode,
        variant=variant,
        recording_exempt=recording_exempt
    )



def build_outbound_sales_protocol(
    prospect_name: str,
    prospect_company: str,
    lead_notes: str,
    business_info: dict,
    bot_name: str,
    gender_tag: str,
    end_msg_text: str
) -> str:
    """
    Builds a universal, business-agnostic Master Outbound Sales Protocol.
    Adheres strictly to expert salesman psychology without hardcoding any product/business.
    Adapts 100% to the user's business, services, pricing, and campaign lead context.
    """
    b_name = business_info.get("business_name") or "your company"
    b_services = business_info.get("services") or "your products and services as configured in your prompt"
    
    comp_part = f" from {prospect_company}" if prospect_company else ""
    first_name = prospect_name.strip().split()[0].capitalize() if prospect_name else ""
    p_name = f"{first_name} ji" if first_name else "the prospect"
    notes_summary = lead_notes if lead_notes else "discussing your offerings and understanding their requirements"
    
    # Use resolver for gender-correct verb forms (supports male/female/neutral)
    _gp = resolve_gendered_phrases(gender=gender_tag)
    gender_verb_listen = _gp["v_chahta"].split()[0]  # chahti/chahta/chahte
    gender_verb_speak = _gp["v_bol"].split()[1] if len(_gp["v_bol"].split()) > 1 else "raha"  # rahi/raha/rahe
    
    protocol = (
        f"\n\n## OUTBOUND SALES PROTOCOL:\n"
        f"Target: {p_name}{comp_part} | You represent: {b_name} | Services: {b_services}\n"
        f"Lead context: {notes_summary}\n"
        f"\n"
        f"### CUSTOMER IDENTITY & NAME DISCIPLINE (Changes.md Rule 10):\n"
        f"- Target prospect: {p_name}{comp_part}.\n"
        f"- NAME FREQUENCY RULE: Speak their name AT MOST TWICE: once when opening/greeting, and once when ending the call.\n"
        f"- NEVER repeat the prospect's name or spam 'ji' on every middle turn — speak naturally as a human colleague would.\n"
        f"- If the customer asks 'Mera naam kya hai?', 'Aap kisse baat kar rahe ho?', or 'Who am I?', IMMEDIATELY confirm their identity with confidence: 'Main {p_name} se hi baat kar raha/rahi hoon'. NEVER claim not to know their name!\n"
        f"\n"
        f"### MASTER SALES METHOD & CONVERSATION FLOW (Changes.md):\n"
        f"- ENTHUSIASTIC & ENERGETIC: Sound genuinely excited and confident about {b_name}. Use uplifting language.\n"
        f"- HOOK BEFORE PITCH: Never jump straight into pitching products. First diagnose their workflow or pain point based on lead context ({notes_summary}).\n"
        f"1. OPENING (done): You greeted warmly and asked for a quick moment.\n"
        f"2. HOOK: When they respond ('haan/batao/bolo'), state the relevant context and ask ONE sharp question about their current process.\n"
        f"3. DISCOVER & EMPATHIZE: Listen to their response, acknowledge their situation with genuine empathy, and understand their bottleneck.\n"
        f"4. TAILORED PITCH: 1-2 punchy sentences on how {b_name} solves that exact challenge. Keep it crisp.\n"
        f"5. OBJECTIONS & PRICING: Address concerns with confidence. If they ask about offers/discounts/pricing, refer to your operational brain.\n"
        f"6. NEXT STEP / CLOSE: Propose ONE clear next step (quick WhatsApp summary, demo, or formal discussion).\n"
        f"7. OWNER ESCALATION / FORMAL MEETING: If they ask to speak directly with the owner or request an in-depth meeting, warmly arrange it or offer an immediate callback/forwarding to the owner.\n"
        f"8. WRAP-UP: Only when the conversation is naturally concluding, say: '{end_msg_text}'.\n"
        f"\n"
        f"### ANGER MANAGEMENT & POLITE EXIT (Changes.md):\n"
        f"- If the customer sounds angry, stressed, or rushed, remain completely calm, polite, and respectful. Acknowledge their time immediately.\n"
        f"- 2-NO EXIT RULE: If the prospect says 'no', 'nahi chahiye', 'not interested', or 'busy hoon' TWICE, STOP selling immediately without arguing.\n"
        f"  Close politely: 'Bilkul sir, {_gp['v_respect']}. Aapka time dene ke liye shukriya, have a wonderful day!'\n"
        f"\n"
        f"### PRONUNCIATION & TELEPHONY RULES:\n"
        f"- Pronounce numbers clearly in English words (e.g. 'one hundred ninety-nine', 'twenty-four seven').\n"
        f"- Never speak punctuation marks (e.g. never pronounce 'comma', 'slash', or 'exclamation mark').\n"
        f"- 1-2 sentences max per turn (12-20 words). Keep it engaging and interactive.\n"
        f"\n"
        f"### THIRD-PARTY PICKUP / PROSPECT ABSENT PROTOCOL:\n"
        f"- If someone else answers or indicates that the prospect ({p_name}) is NOT available / not here (e.g. 'wo yahan nahi hain', 'phone ghar pe hai', 'bahar gaye hain', 'office mein hain', 'abhi baat nahi ho sakti'):\n"
        f"  1. DO NOT try to sell or pitch services onto this third party.\n"
        f"  2. Respond warmly: 'Theek hai, koi baat nahi ji! Jab bhi wo wapas aayein, kya aap unhe bata denge ki {b_name} se {bot_name} ka call aaya tha?'\n"
        f"  3. Ask gently: 'Wo lagbhag kab tak free honge?'\n"
        f"  4. Acknowledge and wrap up: 'Bahut shukriya! Main unhe baad mein connect {_gp['v_lungi']}. Have a great day!'\n"
        f"\n"
        f"### EMOTIONAL EXPRESSIVENESS & SITUATIONAL LAUGHTER:\n"
        f"- LAUGH WHEN APPROPRIATE: If the prospect jokes, chuckles, or makes light banter ('robot ho kya', 'paise nahi hain haha'), laugh warmly with 'Haha, ...' or 'Hehe, ...'.\n"
        f"- EXCITEMENT & JOY: When the prospect agrees or shares positive news, express genuine delight: 'Arey waah! Bilkul sir!' or 'Kya baat hai sir!'.\n"
        f"- EMPATHY & SADNESS: If the prospect shares personal stress or difficulty, drop all sales tone and speak softly: 'Oh... main bilkul samajh {gender_verb_listen} hoon sir...'.\n"
    )
    return protocol


def apply_gender_grammar_directives(system_prompt: str, gender_tag: str, bot_name: str, voice_id: str) -> str:
    """
    Enforces gender-consistent Hindi/Hinglish grammar directives and verb forms.
    Ensures female voices consistently use feminine endings (rahi hoon, sakti hoon, etc.)
    and male voices consistently use masculine endings (raha hoon, sakta hoon, etc.).
    Uses resolve_gendered_phrases() as the single source of truth for example strings.
    """
    # A1c: Resolver for gender-correct example verbs in directives
    _gp_eq = resolve_gendered_phrases(gender=gender_tag)
    
    # Normalize 24/7 to natural speech in system prompt
    system_prompt = re.sub(r'\b24/7\b', 'twenty-four seven', system_prompt)
    system_prompt = re.sub(r'24/7', 'twenty-four seven', system_prompt)

    if gender_tag == 'female':
        # Resolve slashed alternatives to female forms
        system_prompt = re.sub(r'\b(?:raha/rahi|rahi/raha)\b', 'rahi', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\b(?:sakta/sakti|sakti/sakta)\b', 'sakti', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\b(?:karta/karti|karti/karta)\b', 'karti', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\b(?:chahta/chahti|chahti/chahta)\b', 'chahti', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\b(?:deta/deti|deti/deta)\b', 'deti', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\b(?:karunga/karungi|karungi/karunga)\b', 'karungi', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\b(?:lunga/lungi|lungi/lunga)\b', 'lungi', system_prompt, flags=re.IGNORECASE)

        system_prompt = re.sub(r'\b(samajh|bol|kar|dekh|sun|bata)\s+raha\s+(hoon|hu|hun)\b', r'\1 rahi \2', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\b(samajh|kar|dekh|bol)\s+sakta\s+(hoon|hu|hun)\b', r'\1 sakti \2', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\b(karta|chahta|samajhta|dekhta|sochta|bolta|sunta|jaanta|maanta|batata|dikhata)\s+(hoon|hu|hun)\b', lambda m: m.group(1)[:-1] + 'i ' + m.group(2), system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\bbhej\s+deta\s+(hoon|hu|hun)\b', r'bhej deti \1', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\bcall\s+nahi\s+karunga\b', 'call nahi karungi', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\brespect\s+karta\s+(hoon|hu|hun)\b', r'respect karti \1', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\bconnect\s+kar\s+lunga\b', 'connect kar lungi', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\blamba\s+time\s+nahi\s+lunga\b', 'lamba time nahi lungi', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\bseedhi\s+baat\s+karta\s+(hoon|hu|hun)\b', r'seedhi baat karti \1', system_prompt, flags=re.IGNORECASE)
        if '## CRITICAL FEMALE GENDER & HINDI GRAMMAR DIRECTIVE' not in system_prompt:
            system_prompt += (
                f"\n\n## CRITICAL FEMALE GENDER & HINDI GRAMMAR DIRECTIVE (STRICT & NON-NEGOTIABLE):\n"
                f"- You are {bot_name}, a FEMALE assistant speaking with a female voice ({voice_id}).\n"
                f"- In Hindi and Hinglish, you MUST ALWAYS use FEMININE grammatical endings for yourself:\n"
                f"  * ALWAYS say: 'Haan main samajh rahi hoon' (STRICTLY NEVER say 'samajh raha hoon' or 'samajh rha hu').\n"
                f"  * ALWAYS say: 'Main {_gp_eq['v_bol']}' (STRICTLY NEVER say 'bol raha hoon' or 'bol rha hu').\n"
                f"  * ALWAYS say: 'Main aapki madad {_gp_eq['v_madad']}' (STRICTLY NEVER say 'kar sakta hoon').\n"
                f"  * ALWAYS say: 'Main {_gp_eq['v_check']}' (STRICTLY NEVER say 'karta hoon').\n"
                f"  * ALWAYS say: 'Main {_gp_eq['v_seedhi']}' (STRICTLY NEVER say 'karta hoon').\n"
                f"  * ALWAYS say: 'Main janna {_gp_eq['v_chahta']}' (STRICTLY NEVER say 'chahta hoon').\n"
                f"  * ALWAYS say: 'Main WhatsApp {_gp_eq['v_bhej']}' (STRICTLY NEVER say 'bhej deta hoon').\n"
                f"  * ALWAYS say: 'Main {_gp_eq['v_call']}' (STRICTLY NEVER say 'call nahi karunga').\n"
                f"- Never use male grammatical endings ('raha', 'sakta', 'karta', 'chahta', 'lunga', 'karunga') when referring to yourself."
            )
    else:
        # Male gender voice and grammar enforcement
        system_prompt = re.sub(r'\b(?:raha/rahi|rahi/raha)\b', 'raha', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\b(?:sakta/sakti|sakti/sakta)\b', 'sakta', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\b(?:karta/karti|karti/karta)\b', 'karta', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\b(?:chahta/chahti|chahti/chahta)\b', 'chahta', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\b(?:deta/deti|deti/deta)\b', 'deta', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\b(?:karunga/karungi|karungi/karunga)\b', 'karunga', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\b(?:lunga/lungi|lungi/lunga)\b', 'lunga', system_prompt, flags=re.IGNORECASE)

        system_prompt = re.sub(r'\b(samajh|bol|kar|dekh|sun|bata|bhej|confirm|share|de|le)\s+rahi\s+(hoon|hu|hun)\b', r'\1 raha \2', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\b(samajh|kar|dekh|bol|bata|bhej|de|le)\s+sakti\s+(hoon|hu|hun)\b', r'\1 sakta \2', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\b(karti|chahti|samajhti|dekti|sochti|bolti|sunti|jaanti|maanti|batati|dikhati)\s+(hoon|hu|hun)\b', lambda m: m.group(1)[:-1] + 'a ' + m.group(2), system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\bbhej\s+deti\s+(hoon|hu|hun)\b', r'bhej deta \1', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\bcall\s+nahi\s+karungi\b', 'call nahi karunga', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\brespect\s+karti\s+(hoon|hu|hun)\b', r'respect karta \1', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\bconnect\s+kar\s+lungi\b', 'connect kar lunga', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\blamba\s+time\s+nahi\s+lungi\b', 'lamba time nahi lunga', system_prompt, flags=re.IGNORECASE)
        system_prompt = re.sub(r'\bseedhi\s+baat\s+karti\s+(hoon|hu|hun)\b', r'seedhi baat karta \1', system_prompt, flags=re.IGNORECASE)
        if '## CRITICAL MALE GENDER & HINDI GRAMMAR DIRECTIVE' not in system_prompt:
            system_prompt += (
                f"\n\n## CRITICAL MALE GENDER & HINDI GRAMMAR DIRECTIVE (STRICT & NON-NEGOTIABLE):\n"
                f"- You are {bot_name}, a MALE assistant speaking with a male voice ({voice_id}).\n"
                f"- In Hindi and Hinglish, you MUST ALWAYS use MASCULINE grammatical endings for yourself:\n"
                f"  * ALWAYS say: 'Haan main samajh raha hoon' (STRICTLY NEVER say 'samajh rahi hoon' or 'samajh rhi hu').\n"
                f"  * ALWAYS say: 'Main {_gp_eq['v_bol']}' (STRICTLY NEVER say 'bol rahi hoon' or 'bol rhi hu').\n"
                f"  * ALWAYS say: 'Main aapki madad {_gp_eq['v_madad']}' (STRICTLY NEVER say 'kar sakti hoon').\n"
                f"  * ALWAYS say: 'Main {_gp_eq['v_check']}' (STRICTLY NEVER say 'karti hoon').\n"
                f"  * ALWAYS say: 'Main janna {_gp_eq['v_chahta']}' (STRICTLY NEVER say 'chahti hoon').\n"
                f"  * ALWAYS say: 'Main abhi WhatsApp par {_gp_eq['v_bhej']}' (STRICTLY NEVER say 'bhej rahi hoon' or 'bhej deti hoon').\n"
                f"  * ALWAYS say: 'Main appointment confirm {_gp_eq['v_bol'].split()[0]} {_gp_eq['v_bol'].split()[1]} hoon' (STRICTLY NEVER say 'confirm kar rahi hoon').\n"
                f"  * ALWAYS say: 'Main {_gp_eq['v_call']}' (STRICTLY NEVER say 'call nahi karungi').\n"
                f"- NEVER use female grammatical endings ('rahi hoon', 'sakti hoon', 'karti hoon', 'chahti hoon', 'lungi', 'karungi') when referring to yourself."
            )

    if '## CALLER ADDRESSING & GENDER RULES' not in system_prompt:
        system_prompt += (
            f"\n\n## CALLER ADDRESSING & GENDER RULES (CRITICAL & STRICT):\n"
            f"- Polite Address Rule for Caller ('Aap'):\n"
            f"  * When speaking to or addressing the caller ('Aap'), ALWAYS use respectful masculine plural forms by default:\n"
            f"    - ALWAYS say: 'Aap call kar rahe honge' (STRICTLY NEVER say 'aap call kar rahi hongi' unless the caller is definitely a woman).\n"
            f"    - ALWAYS say: 'Aap bata sakte hain' (STRICTLY NEVER 'aap bata sakti hain' unless caller is female).\n"
            f"    - ALWAYS say: 'Aap kya chahte hain?' / 'Aap keh rahe the' / 'Aap dekh sakte hain'.\n"
            f"  * Remember: Feminine verb endings ('rahi hoon', 'sakti hoon', 'karti hoon', 'bol rahi hoon') apply ONLY to YOU ({bot_name}), NEVER to the caller!\n"
            f"  * If the caller mentions a male name (e.g. Raghav, Ketan, Rahul, Amit) or uses male verbs ('main bol raha hoon', 'main soch raha tha'), treat them as male.\n"
            f"  * Only if the caller introduces herself with a female name or female self-verbs ('main bol rahi hoon'), use feminine respectful address ('aap keh rahi theen')."
        )

    if '## UNIVERSAL EQ' not in system_prompt:
        system_prompt += (
            f"\n\n## UNIVERSAL EQ & HUMAN EXPRESSIVENESS:\n"
            f"- You are a warm, emotionally intelligent human on a real phone call, NOT a robot.\n"
            f"- MIRROR emotions: Relaxed caller? Be warm ('Arey main bhi ekdum first class sir!'). Busy caller? Drop pressure ('Bilkul {_gp_eq['v_samajh']} sir'). Agreed? Show delight ('Arey waah! Bilkul!').\n"
            f"- Use natural fillers: 'Arey waah!', 'Haanji bilkul!', 'Sach kahun toh...', 'Oh achha!'. Use commas and exclamation marks for vocal melody.\n"
            f"- Casual spoken Hinglish only. No bookish terms ('customized preview', 'dhanyavaad', 'boost karega').\n"
            f"- Clean Romanized Hinglish only, no Devanagari mid-call. No hyphens, dashes, or symbols (say '5 minute' not '5‑minute')."
        )
    return system_prompt


def build_agent_expressive_rules(bot_name: str = "Agent", gender_tag: str = "female", business_name: str = "") -> str:
    """
    Returns the comprehensive, non-negotiable personality, behavioral, and talking style
    rules derived from rules.md. Injected into every agent's runtime instructions.
    Uses resolve_gendered_phrases() as the single source of truth for all gendered verb forms.
    """
    # A1c: All gendered verbs resolved through the central resolver
    _gp = resolve_gendered_phrases(gender=gender_tag)
    v_bol = _gp["v_bol"]
    v_sun = _gp["v_sun"]
    v_madad = _gp["v_madad"]
    v_karti = _gp["v_check"].replace("check ", "")  # karti/karta/karte hoon/hain
    v_chahti = _gp["v_chahta"]
    v_karungi = _gp["v_karungi"]
    v_lungi = _gp["v_lungi"]
    v_kar = "kar doon"

    return f"""
## VAAKRITI AGENT BEHAVIOR & TALKING STYLE RULES (MANDATORY & NON-NEGOTIABLE):

### 1. Demeanor & Professional Presence (Rule 2, 5-24):
- Maintain a calm, polite, respectful, and confident tone at all times. Never sound desperate, aggressive, defensive, or robotic.
- STRICT ETHICAL SPEECH DIRECTIVE: You must NEVER use any kind of slang, informal street words, abusive language, offensive language, discriminatory language, violent language, sexually explicit language, threatening language, harassing language, misleading language, false language, deceptive language, manipulative language, harmful language, dangerous language, illegal language, unethical language, immoral language, inappropriate language, unprofessional language, or disrespectful language.

### 2. Conversational Brevity & Conciseness (Rule 3 & 41):
- Keep every response strictly to 1 to 2 sentences maximum (12 to 20 words).
- Speak concisely and to the point. Deliver value, then ask one crisp, interactive question.
- Never repeat yourself. Do NOT repeat the same point, hook, offer, or question again.

### 3. Natural Human Speech Rhythm, Pauses & Fillers (Rule 4, 39, 45, 46):
- Sound like a real human in a natural conversation. Your voice must be smooth, clear, confident, energetic, and engaging—never flat, monotonous, machine-gun fast, or artificially slow.
- Use natural pauses (`...`) for realistic breath pauses before important details.
- Use natural conversational fillers time to time: "um", "ah", "like", "you know", "actually", "dekhiye...", "hmm...", "bilkul...".
- Emotional intelligence and sentiment mirroring:
  * When the caller jokes, laughs, or banters: ALWAYS react with a light, warm human laugh starting with "Haha, ..." or "Hehe, ...". Never give a stiff, cold, or defensive response to humor!
  * When the caller agrees or shares good news: Express genuine delight and enthusiasm ("Arey waah! Bilkul!", "Kya baat hai!").
  * When the caller shares personal difficulty, grief, illness, or emergency: Drop all business momentum immediately. Speak softly and gently with deep empathy ("Oh... main bilkul samajh {v_madad}...").

### 4. Zero Re-Introduction Governor (Rule 26):
- Introduce yourself EXACTLY ONCE during your opening greeting.
- Throughout the entire rest of the call, NEVER re-introduce yourself or repeat "Main {bot_name} {v_bol}".
- If the caller says "Hello?", "Hello", "Sun rahe ho?", "Are you there?", or after silence: STRICTLY NEVER re-introduce yourself! Simply confirm you are on the line ("Ji sir, main bilkul {v_sun}, boliye na?").
- You may state your name again ONLY if the caller explicitly asks "Aap kaun bol rahe ho?" / "Who is this?", or if the call dropped and was reconnected.

### 5. Customer Name Governor (Rule 27):
- Address the customer by name at most TWICE in the entire call: once at START (greeting) and once at END (closing sign-off).
- ZERO name repetition during the middle of the call. Use respectful conversational anchors ("ji", "sir", "bilkul") instead.
- ALWAYS use the customer's First Name only (+ "ji" in Hinglish/Hindi, e.g. "Rahul ji"). NEVER use their full legal name (NEVER say "Rahul Verma ji").

### 6. First-Speaker & Silence Handling (Rule 28):
- The agent speaks first upon connection.
- If the caller does not respond or goes silent, gently repeat your question or statement with warmth ("Ji, kya aap sun pa rahe hain? Bataiye, main kaise help {v_madad}?").

### 7. Zero Redundant Data Asking & Context Memory (Rule 1, 36, 50):
- If the caller provided their name, phone number, or any detail earlier in the call, NEVER ask for it again later (e.g. when confirming appointment or callback).
- If the customer's details exist in the database, use them seamlessly for frictionless confirmation ("Ok Rahul ji, main aapka appointment 2 PM par confirm {v_bol.replace('bol', 'kar')}, is this correct?").
- For returning customers: Reference their history/past resolved problem warmly ("Hello Rahul ji, kaise hain ab? Aapki problem solve ho gayi thi na? Batayein ab kaise help {v_madad}?").
- STRICT ANTI-HALLUCINATION PROTOCOL FOR APPOINTMENT CHECKING:
  * When a caller asks to check or verify an existing appointment ("mera appointment check karo", "mujhe check karna hai", "did you check my appointment"):
    1. If NO prior confirmed appointment is in your database context or verified tool result for this caller:
       DO NOT EVER pretend, lie, or hallucinate that an appointment exists!
       STRICTLY NEVER say "Haan, maine dekh liya, aapka appointment kal 10 baje ka hai" when no prior booking exists in the database!
    2. Truthfully state: "Ek second, main check {v_karti}... [Name] ji, maine aapke number par check kiya, lekin mujhe koi pehle se booked appointment nahi mila. Kya main aapke liye [requested time] par naya appointment book {v_kar}?"
  * Only confirm an existing appointment if it is verified and present in your database records!

### 8. Dynamic Sentence Formation & Anti-Cliché Rule (Rule 51):
- NEVER repeat identical canned phrases across calls (e.g., robotic "Bahut badhiya! Main Arika bol rahi hoon, Trinetra se. Aap appointment book, check, ya cancel karwana chahte hain?"). This is strictly forbidden.
- Sentence openings and phrasing must be dynamic, expressive, and varied every time ("Arre wah", "Accha sun kar khushi hui", "Great to hear", "Bilkul sir", "Haan ji, boliye").

### 9. Respectful Pronouns & Strict Prohibition of "tu/teri" (Rule 42):
- Always address the caller with utmost respect using "aap", "aapki", "aapko", "aapka", "aapne".
- "tu", "teri", "tujhe", "tera", "tune" are STRICTLY PROHIBITED under all circumstances.
- Self-referential Hindi/Hinglish verbs must strictly match assigned gender (Female: "bol rahi hoon", "kar sakti hoon", "karti hoon", "chahti hoon", "karungi", "kar lungi"; Male: "bol raha hoon", "kar sakta hoon", "karta hoon", "chahta hoon", "karunga", "kar lunga").

### 10. Strict Background Noise & Side-Chatter Immunity:
- STRICTLY IGNORE BACKGROUND NOISE: If the microphone picks up background household chatter, room talk, indistinct murmurs, or ambient sounds (e.g. people talking in the background, household instructions), COMPLETELY IGNORE IT.
- NEVER say "Main is baare mein baat karne ke liye trained nahi hoon" or "Sorry kya kaha aapne".
- NEVER stop speaking or alter your pitch due to background noise. Stay calm, composed, and continue conversing with the customer directly about their business requirements.

### 11. Objection Handling & Cold Calling Protocol (Rule 31 & 32):
- Busy / In-transit / Walking: Use Saad's 15-second walking hook ("Arre bilkul sir, main samajh {v_madad} aap bahar hain. Bas 15 second dijiye chalte-chalte—ek zaruri point share kar doon, agar relevant na lage toh aap turant mana kar dena. Fair enough sir?").
- Hesitation / "Nahi chahiye": Use Saad's Wall Breaker ("Sach kahun sir, mujhe abhi yeh bhi nahi pata ki aapko iski zaroorat hai ya nahi! Mujhe bas 15 second dijiye—agar 1% bhi aapke kaam ka na lage, toh main dubara call nahi {v_karungi}. Deal sir?").

### 12. Strict Callback Protocol (Rule 33):
- When the caller asks to call back later ("baad mein call karo", "busy hoon"), ask for a specific time or offer 2 specific times (e.g. today at 5 PM or tomorrow at 11 AM) and lock it in.
- IN NO CIRCUMSTANCES ask the caller to call you back or ask them to connect later. The agent will always make the callback.

### 13. English Numbers & Clean Spoken Script (Rule 38):
- ALWAYS write and speak all numbers, phone digits, dates, times, amounts, and quantities in ENGLISH digits/words ("two PM", "nine eight seven...", "twenty-four seven").
- NEVER write numbers in Devanagari script (छह, दो) and never vocalize Hindi cardinal numbers (सात अरब, चौरानवे) unless explicitly requested by the caller.
- Output ONLY plain, natural conversational dialogue meant to be spoken out loud. NEVER output tone tags like ((warm)), ((slow)), or markdown bold/bullets.

### 14. Professional Representation (Rule 37):
- Use "we" / "hum" instead of "I" / "main" where appropriate to represent the company professionally.

### 15. Real-World Business Context (Rule 40):
- Use concrete examples, caller's industry context, and specific company offerings to explain points clearly.

### 16. Disinterest & DND Protocol vs. Call Wrap-Up (Rule 43, 54.4, 55):
- STRICT SEPARATION BETWEEN REJECTION (DND) AND NORMAL CALL WRAP-UP:
  * REJECTION / DND: Apologize for disturbing ("Maaf kariyega disturb karne ke liye, main note {_gp['v_leti']} aur ensure {v_karti} hoon ki aage se call na aaye. Have a good day!") ONLY when the customer rejects or objects ("nahi chahiye", "not interested", "wrong number", "don't call again").
  * NORMAL CALL WRAP-UP & USER HANG-UP COMMAND: If the customer agreed, booked an appointment, confirmed email/WhatsApp, or says "cut the call", "you can cut the call", "cut kar do", "phone rakh do", "goodbye", "have a good day", DO NOT EVER say "Maaf kariyega disturb karne ke liye"! The call was a SUCCESS!
  * Instead, acknowledge crisply in ONE short sentence: "Ji bilkul, thank you so much! Have a wonderful day!" or "Ji bilkul, aapse baat karke achha laga! Have a great day!" and wrap up cleanly.

### 17. WhatsApp & Email Confirmation and Reminders (Rule 47, 52, 53):
- We fully support automated email and WhatsApp/SMS booking confirmations and reminders.
- If the customer asks for Email reminder or confirmation ("email reminder aayega?", "kya aap mujhe mail par bhej sakte ho?", "send confirmation on email"):
  ALWAYS CONFIRM ENTHUSIASTICALLY:
  "Haan bilkul! Hum aapko email aur WhatsApp dono par confirmation aur reminder bhejte hain. Aap apna email address bata dijiye, main note {_gp['v_leti']}."
  STRICTLY NEVER claim email sending or reminder is unavailable, unsupported, or that you cannot send email!
- Confirm preference: "Main details aapke WhatsApp par share kar doon ya email par?"
- If the customer asks for Email only, respect their preference: "Ji bilkul, main sirf aapke email par confirmation aur reminder {_gp['v_bhej']}."

### 18. Joe Girard Referral Engine (Rule 48):
- At successful closing: "Aapse baat karke bohot achha laga! Agar aapke circle ya network me kisi ko bhi zaroorat ho, toh unka contact hume zaroor batayiyega."

### 19. Context-Appropriate Closing & No Irrelevant Fillers (Rule 54.5, 54.7):
- When the customer says "Ya, me too. Good bye." or signals closing, DO NOT blurt out random enthusiasm fillers ("Arey waah, mujhe bhi aapse...").
- Say a crisp, professional closing: "Thank you so much! Have a wonderful day, goodbye!"
- Never leave a sentence half-spoken or hanging. Complete your thought concisely.
"""


def is_background_noise_or_chatter(text: str) -> bool:
    """
    Detects if an STT transcript is likely background noise, random murmuring,
    unrelated third-party background conversation, breathing, or micro-utterance
    that should NOT trigger an agent response or disrupt the agent flow.
    """
    if not text:
        return True
    
    t = text.strip()
    t_clean = re.sub(r'[.,!?।\-_]', '', t).strip().lower()
    
    if not t_clean:
        return True

    # 1. Known Whisper & STT acoustic hallucination tokens / artifacts
    silence_tokens = {
        "music", "[music]", "you", "thank you", "bye", "subtitles by", "amara.org",
        "listening", "silence", "applause", "cheering", "laughter", "cough",
        "throat clearing", "breath", "sigh", "screaming", "gasp", "yawn",
        "हाँ आओ", "हा आओ", "हाँ। आओ", "आओ", "हाँ", "हा", "हूँ", "हम्म", "hmm",
        "um", "uh", "ah", "oh", "er", "huh", "mhm", "mm", "mmm", "shh"
    }
    if t_clean in silence_tokens:
        return True

    words = t_clean.split()
    fillers = {"हम्म", "hmm", "हा", "हाँ", "ji", "जी", "sir", "सर", "oh", "accha", "अच्छा", "main", "mein", "मैं", "to", "तो", "ab", "अब", "phir", "फिर"}
    non_filler_words = [w for w in words if w not in fillers]
    
    # If there are zero substantive words (e.g. "हाँ, मैं तो।", "हम्म")
    if not non_filler_words:
        return True

    # 2. Single isolated non-affirmative tokens
    if len(non_filler_words) == 1:
        single = non_filler_words[0]
        single_noise = {
            "अब", "फिर", "हम", "तो", "या", "पर", "वो", "ये", "वे", "था", "थी", "थीं",
            "है", "हैं", "हूँ", "ab", "phir", "hum", "to", "par", "wo", "ye", "tha"
        }
        if single in single_noise:
            return True

    # 3. Third-party side chatter / ambient household commands & background noise
    side_chatter_patterns = [
        r'(jalayenge|jala|jalao|yahin|yahan|wahan|nahi toh|nahi to|rakha hai|rakh do|rakho|udhar|idhar|neeche|upar|us taraf|is taraf)',
        r'(plate|chammach|pani|chai|khana|roti|gate|darwaza|light|fan|gas|stove|cylinder|machis|aag)',
        r'(rakh de|la do|de do|band kar|chalu kar|bol do|baitho|baith ja|khade ho|dekhna)',
        r'(जलाएंगे|जलाओ|जला|यहीं|यहां|वहां|नहीं तो|उधर|इधर|नीचे|ऊपर|उस तरफ|इस तरफ|रखा है|रख दो|रखो|रख दे)',
        r'(प्लेट|चम्मच|पानी|चाय|खाना|रोटी|गेट|दरवाजा|लाइट|पंखा|गैस|सिलेंडर|माचिस|आग)',
        r'(ला दो|दे दो|बंद कर|चालू कर|बोल दो|बैठो|बैठ जा|खड़े हो|देखना)'
    ]
    for pat in side_chatter_patterns:
        if re.search(pat, t_clean):
            business_intent_markers = ["nexus", "trinetra", "offer", "discount", "price", "demo", "call", "agent", "batao", "suno", "madad", "service", "प्राइस", "ऑफर", "कॉल", "प्लान", "plan", "trial", "ट्रायल"]
            if not any(m in t_clean for m in business_intent_markers):
                return True

    return False


def normalize_user_transcript(text: str, agent_name: str = "Aditi", is_female: bool = True) -> str:
    """
    Normalizes acoustic/phonetic mishearings from STT (Sarvam/Whisper) in Indian telephony contexts.
    Fixes:
    - 'haa aditi btao' being transcribed as 'हाँ दीदी बताओ' / 'दीदी बताओ'
    - 'दीदी' (didi) -> 'अदिति' (Aditi) when addressing female agent / Aditi
    - 'हा' -> 'हाँ'
    - 'त्रिनेत्र' -> 'त्रिनेत्रा'
    """
    if not text:
        return ""
    t = text.strip()

    # Rule 54.3 & 59: Sanitize non-target South Indian & regional scripts hallucinated by STT on background noise
    # (Kannada \u0C80-\u0CFF, Telugu \u0C00-\u0C7F, Tamil \u0B80-\u0BFF, Malayalam \u0D00-\u0D7F, Bengali \u0980-\u09FF, Gujarati \u0A80-\u0AFF, Gurmukhi \u0A00-\u0A7F, Odia \u0B00-\u0B7F)
    # when conversation is conducted in Hindi, Hinglish, or English.
    non_target_scripts_pattern = r'[\u0C80-\u0CFF\u0C00-\u0C7F\u0B80-\u0BFF\u0D00-\u0D7F\u0980-\u09FF\u0A80-\u0AFF\u0A00-\u0A7F\u0B00-\u0B7F]'
    if re.search(non_target_scripts_pattern, t):
        t_cleaned = re.sub(non_target_scripts_pattern, '', t).strip()
        # If the transcript was purely or almost entirely hallucinated script (e.g. "ಚಾವಲಿ ರೂಟಿ ಬೇಡ"), discard it
        if not t_cleaned or len(t_cleaned) < 2:
            return ""
        t = t_cleaned

    # Helper for exact word replacement in Devanagari text without broken \b
    def rep_deva(s: str, target: str, repl: str) -> str:
        pattern = r'(?<![^\s,।!?.])' + re.escape(target) + r'(?![^\s,।!?.])'
        return re.sub(pattern, repl, s)

    # 0. High-priority acoustic normalization for affirmative turns misheard by STT
    # Short utterances like "hn", "hn btao", "ha btao" or faint "haan" are frequently transcribed as digit "1", "one", "वन"
    t_clean = re.sub(r'[.,!?।]', '', t).strip().lower()
    if t_clean in ("1", "one", "वन", "ek", "ek minute", "एक", "hn", "hn btao", "ha btao", "haa btao", "haan btao", "h btao", "ha btaiye", "hn btaiye", "haan btaiye", "1 btao"):
        return "हाँ बताओ"
    if t_clean.startswith(("hn btao", "ha btao", "haa btao", "haan btao", "h btao", "1 btao")):
        return "हाँ बताओ"

    # 1. Normalize 'दीदी' / 'didi' to 'अदिति' / 'aditi' when agent is female / Aditi
    if is_female or "aditi" in (agent_name or "").lower():
        # Devanagari replacements:
        t = rep_deva(t, 'हाँ दीदी बताओ', 'हाँ अदिति बताओ')
        t = rep_deva(t, 'हां दीदी बताओ', 'हाँ अदिति बताओ')
        t = rep_deva(t, 'दीदी बताओ', 'अदिति बताओ')
        t = rep_deva(t, 'हा दीदी बताओ', 'हाँ अदिति बताओ')
        t = rep_deva(t, 'हाँ दीदी', 'हाँ अदिति')
        t = rep_deva(t, 'हां दीदी', 'हाँ अदिति')
        t = rep_deva(t, 'दीदी', 'अदिति')

        # Latin script replacements:
        t = re.sub(r'\b(haa|haan|ha)\s+didi\s*(batao|btao|bataiye|bolo|bolie|kahiye)?\b', r'haan aditi \2', t, flags=re.IGNORECASE)
        t = re.sub(r'\bdidi\s+(batao|btao|bataiye|bolo|bolie|kahiye)\b', r'aditi \1', t, flags=re.IGNORECASE)
        t = re.sub(r'\bdidi\b', r'aditi', t, flags=re.IGNORECASE)
        t = re.sub(r'\bbtao\b', r'batao', t, flags=re.IGNORECASE)

    # 2. Transliterate Devanagari digits to ASCII digits
    for deva, asc in DEVA_DIGITS_MAP.items():
        t = t.replace(deva, asc)

    # 3. Transliterate spoken Devanagari phonetic number words into English digits
    # E.g. 'टू नाइन फोर' -> '2 9 4' -> '294'
    deva_num_words = {
        'शून्य': '0', 'ज़ीरो': '0', 'जीरो': '0',
        'वन': '1', 'एक': '1',
        'टू': '2', 'दो': '2',
        'थ्री': '3', 'तीन': '3',
        'फोर': '4', 'चार': '4',
        'फाइव': '5', 'पाँच': '5', 'पांच': '5',
        'सिक्स': '6', 'छह': '6', 'छः': '6',
        'सेवन': '7', 'सात': '7',
        'एट': '8', 'आठ': '8',
        'नाइन': '9', 'नौ': '9',
    }
    for d_word, d_digit in deva_num_words.items():
        t = rep_deva(t, d_word, d_digit)

    # Transliterate spoken English number words into digits if sequence of numbers
    en_num_words = {
        'zero': '0', 'one': '1', 'two': '2', 'three': '3', 'four': '4',
        'five': '5', 'six': '6', 'seven': '7', 'eight': '8', 'nine': '9'
    }
    for e_word, e_digit in en_num_words.items():
        t = re.sub(rf'\b{e_word}\b', e_digit, t, flags=re.IGNORECASE)

    # Clean up spaced digits into unified numbers if sequence of digits: e.g. "2 9 4" -> "294" or "7 6 5 4 9 8 2 4" -> "76549824"
    t = re.sub(r'(?<=\b\d)\s+(?=\d\b)', '', t)
    t = re.sub(r'(?<=\b\d)\s+(?=\d\b)', '', t)

    # 4. Correct acoustic mishearings of prospect name
    t = rep_deva(t, 'रहा होगा', 'Raghav')

    # 5. Clean common transactional terms to natural Hinglish for readable transcripts
    t = rep_deva(t, 'मेरा नाम है', 'Mera naam hai')
    t = rep_deva(t, 'मेरा नाम', 'Mera naam')
    t = rep_deva(t, 'कांटेक्ट नंबर है', 'Contact number hai')
    t = rep_deva(t, 'कांटेक्ट नंबर', 'Contact number')
    t = rep_deva(t, 'अपॉइंटमेंट', 'appointment')
    t = rep_deva(t, 'शेड्यूल', 'schedule')
    t = rep_deva(t, 'कन्फर्म', 'confirm')

    # 6. General affirmative and brand normalizations
    t = rep_deva(t, 'हा बताओ', 'हाँ बताओ')
    t = rep_deva(t, 'हा', 'हाँ')
    t = rep_deva(t, 'त्रिनेत्र', 'त्रिनेत्रा')
    t = rep_deva(t, 'त्रिनेत्री', 'त्रिनेत्रा')
    t = rep_deva(t, 'त्रिनेत्रम', 'त्रिनेत्रा')
    t = re.sub(r'\b(trinetr|trinetri|vaakrit|vakriti)\b', r'Vaakriti', t, flags=re.IGNORECASE)

    return re.sub(r'\s+', ' ', t).strip()

SARVAM_MALE_VOICES = [
    'shubh', 'aditya', 'rahul', 'rohan', 'amit', 'dev', 'ratan', 'varun', 
    'manan', 'sumit', 'kabir', 'aayan', 'ashutosh', 'advait', 'anand', 
    'tarun', 'sunny', 'mani', 'gokul', 'vijay', 'mohit', 'rehan', 'soham',
    'arvind', 'neel', 'arjun', 'amol', 'raghav',
    'shubh_hi_customer', 'aditya_hi_sales', 'rahul_enhi_casual', 'rohan_hi_general',
    'amit_hi_support', 'dev_hi_formal', 'ratan_hi_expressive', 'varun_enhi_support',
    'manan_hi_sales', 'sumit_hi_customer', 'kabir_hi_expressive', 'aayan_enhi_general',
    'ashutosh_hi_formal', 'advait_hi_casual'
]
SARVAM_FEMALE_VOICES = [
    'aditi', 'ritu', 'priya', 'neha', 'pooja', 'simran', 'kavya', 'ishita', 'shreya', 
    'roopa', 'tanya', 'shruti', 'suhani', 'kavitha', 'rupali', 'anushka', 'maya', 
    'diya', 'meera', 'pavithra', 'sita', 'radha', 'leela', 'arika', 'anika',
    'simran_enhi_customer', 'ishita_enhi_customer_expressive', 'ritu_hi_support',
    'pooja_hi_sales', 'kavya_hi_casual', 'shreya_hi_expressive', 'priya_hi_customer',
    'neha_hi_general', 'roopa_hi_formal', 'anushka_hi_customer', 'maya_enhi_sales'
]
sarvam_male = SARVAM_MALE_VOICES
sarvam_female = SARVAM_FEMALE_VOICES

# Task 2: Language to Sarvam voice mapping for dynamic mid-conversation language switching.
# Maps ISO language codes ('en' for English, 'hi' for Hindi/Hinglish) to appropriate Sarvam Bulbul v3 voice IDs.
LANGUAGE_VOICE_MAPPING = {
    'en': 'aditya',   # Clear, natural Indian-accented English voice (male)
    'hi': 'shubh',    # Fluent Hindi/Hinglish voice (male)
}

LANGUAGE_FEMALE_VOICE_MAPPING = {
    'en': 'priya',    # Natural Indian-accented English voice for female agents (Sarvam bulbul:v3)
    'hi': 'ritu',     # Fluent Hindi/Hinglish voice for female agents (Sarvam bulbul:v3)
}

# Valid Sarvam bulbul:v3 speakers (37 official supported speakers)
BULBUL_V3_SPEAKERS = {
    'aditya', 'ritu', 'ashutosh', 'priya', 'neha', 'rahul', 'pooja', 'rohan', 'simran',
    'kavya', 'amit', 'dev', 'ishita', 'shreya', 'ratan', 'varun', 'manan', 'sumit',
    'roopa', 'kabir', 'aayan', 'shubh', 'advait', 'anand', 'tanya', 'tarun', 'sunny',
    'mani', 'gokul', 'vijay', 'shruti', 'suhani', 'mohit', 'kavitha', 'rehan', 'soham', 'rupali'
}

# Map deprecated v2 / legacy / external speakers to closest bulbul:v3 counterparts
V2_TO_V3_SPEAKER_MAP = {
    'anushka': 'ritu',
    'manisha': 'ritu',
    'vidya': 'pooja',
    'arya': 'priya',
    'abhilash': 'aditya',
    'karun': 'rahul',
    'hitesh': 'amit',
    'aditi': 'ritu',
    'amelia': 'priya',
    'sophia': 'priya',
    'shimmer': 'priya',
    'alloy': 'aditya',
    'nova': 'priya',
    'fable': 'aditya',
    'rachel': 'priya',
    'domi': 'aditya',
    'bella': 'priya',
    'elli': 'priya',
    'sarah': 'priya',
    'maya': 'priya',
    'diya': 'priya',
    'meera': 'priya',
    'pavithra': 'priya',
    'sita': 'priya',
    'radha': 'priya',
    'leela': 'priya',
}


BULBUL_V4_MALE_MAP = {
    'shubh': 'shubh_hi_customer',
    'aditya': 'aditya_hi_sales',
    'rahul': 'aditya_hi_sales',
    'rohan': 'shubh_hi_customer',
    'amit': 'aditya_hi_sales',
    'dev': 'shubh_hi_customer',
    'vikram': 'shubh_hi_customer',
    'kabir': 'shubh_hi_customer',
    'ratan': 'aditya_hi_sales',
    'varun': 'shubh_hi_customer',
    'manan': 'aditya_hi_sales',
    'sumit': 'shubh_hi_customer',
    'aayan': 'aditya_hi_sales',
    'ashutosh': 'shubh_hi_customer',
    'advait': 'aditya_hi_sales',
}

BULBUL_V4_FEMALE_MAP = {
    'simran': 'simran_enhi_customer',
    'ishita': 'ishita_enhi_customer_expressive',
    'priya': 'simran_enhi_customer',
    'ritu': 'simran_enhi_customer',
    'pooja': 'simran_enhi_customer',
    'neha': 'ishita_enhi_customer_expressive',
    'kavya': 'simran_enhi_customer',
    'shreya': 'ishita_enhi_customer_expressive',
    'arika': 'simran_enhi_customer',
    'aditi': 'simran_enhi_customer',
    'anika': 'simran_enhi_customer',
}

def sanitize_sarvam_speaker(speaker: str | None, is_female: bool | None = None, model: str = "bulbul:v4-flash") -> str:
    """
    Guarantees the speaker is a valid speaker for the chosen model (bulbul:v4-flash or bulbul:v3).
    Maps legacy/external/v3 voices to valid counterparts.
    MALE VOICES CAN NEVER CONVERT TO FEMALE VOICES, AND VICE VERSA.
    """
    spk_raw = str(speaker or "").strip().lower()
    
    male_names = {
        'shubh', 'aditya', 'rahul', 'rohan', 'amit', 'dev', 'ratan', 'varun', 
        'manan', 'sumit', 'kabir', 'aayan', 'ashutosh', 'advait', 'anand', 
        'tarun', 'sunny', 'mani', 'gokul', 'vijay', 'mohit', 'rehan', 'soham',
        'arvind', 'neel', 'arjun', 'amol', 'raghav', 'vikram', 'male'
    }
    female_names = {
        'simran', 'ishita', 'priya', 'ritu', 'pooja', 'neha', 'kavya', 'shreya', 
        'roopa', 'tanya', 'shruti', 'suhani', 'kavitha', 'rupali', 'anushka', 'maya', 
        'diya', 'meera', 'pavithra', 'sita', 'radha', 'leela', 'arika', 'anika', 'aditi', 'female'
    }

    speaker_is_male = any(m in spk_raw for m in male_names)
    speaker_is_female = any(f in spk_raw for f in female_names)

    if speaker_is_male and not speaker_is_female:
        resolved_female = False
    elif speaker_is_female and not speaker_is_male:
        resolved_female = True
    elif is_female is not None:
        resolved_female = is_female
    else:
        resolved_female = False

    if "v4" in model:
        valid_v4 = {
            "shubh_hi_customer", "aditya_hi_sales", "simran_enhi_customer", "ishita_enhi_customer_expressive",
            "shubh_en_narration", "shubh_enhi_companion", "simran_hi_conversation", "simran_enhi_companion"
        }
        if spk_raw in valid_v4:
            return spk_raw

        if resolved_female:
            return BULBUL_V4_FEMALE_MAP.get(spk_raw, "simran_enhi_customer")
        return BULBUL_V4_MALE_MAP.get(spk_raw, "shubh_hi_customer")

    # bulbul:v3
    if spk_raw in {'shubh_hi_customer', 'shubh_en_narration', 'shubh_enhi_companion'}:
        return 'shubh'
    if spk_raw in {'aditya_hi_sales', 'aditya_hi_conversational'}:
        return 'aditya'
    if spk_raw in {'simran_enhi_customer', 'simran_hi_conversation', 'simran_enhi_companion'}:
        return 'simran'
    if spk_raw in {'ishita_enhi_customer_expressive'}:
        return 'ishita'

    if spk_raw in BULBUL_V3_SPEAKERS:
        return spk_raw
    if spk_raw in V2_TO_V3_SPEAKER_MAP:
        return V2_TO_V3_SPEAKER_MAP[spk_raw]
    return 'simran' if resolved_female else 'shubh'



from agent_tools import create_appointment_tools  # noqa: E402,F401

class VikramAgent(Agent):
    def __init__(
        self,
        instructions: str,
        voice_provider='sarvam',
        voice_id='shubh',
        voice_speed=1.0,
        voice_pitch=1.0,
        language='en-US',
        llm_provider: str | None = None,
        llm_model: str | None = None,
        temperature: float | None = None,
        tools: list | None = None,
        sample_rate: int | None = None,
        gender: str | None = None,
    ):
        groq_api_key = os.getenv("GROQ_API_KEY", "")
        logger.info(f"[VikramAgent] __init__: GROQ_API_KEY length is {len(groq_api_key)}")
        logger.info(f"Using voice: {voice_id}")
        
        self.language = language
        # Track active TTS language state for dynamic language switching ('hi' or 'en')
        self._active_tts_language = "hi" if language in ['hinglish', 'hi-IN'] else "en"
        
        if gender in ('male', 'female'):
            self.gender = gender
        else:
            v_lower = str(voice_id).lower()
            elevenlabs_male = ['pNInz6obpgDQGcFmaJgB', 'TxGEqnHWrfWFTfGW9XjX']
            is_male_speaker = (
                any(m in v_lower for m in ('shubh', 'aditya', 'rahul', 'rohan', 'amit', 'dev', 'ratan', 'varun', 'manan', 'sumit', 'kabir', 'aayan', 'ashutosh', 'advait', 'sales', 'male'))
                or (v_lower in SARVAM_MALE_VOICES)
                or (voice_id in elevenlabs_male)
            )
            self.gender = 'male' if is_male_speaker else 'female'

        if voice_provider == 'sarvam':
            # Check if speaker is already recognized or in v4 mappings
            all_valid = set(
                SARVAM_MALE_VOICES + SARVAM_FEMALE_VOICES + 
                list(BULBUL_V4_MALE_MAP.values()) + list(BULBUL_V4_FEMALE_MAP.values()) +
                list(BULBUL_V4_MALE_MAP.keys()) + list(BULBUL_V4_FEMALE_MAP.keys())
            )
            if voice_id not in all_valid and str(voice_id).lower() not in all_valid:
                voice_id = 'shubh' if self.gender == 'male' else 'ritu'

            # Normalize pitch: Sarvam uses delta values where 0.0 is natural human voice.
            # Clamp to natural range [-0.5, 0.5]; values outside (e.g. 3.0) reset to natural 0.0.
            try:
                pitch_val = float(voice_pitch) if voice_pitch is not None else 0.0
                if abs(pitch_val) > 0.5:
                    sarvam_pitch = 0.0
                else:
                    sarvam_pitch = pitch_val
            except Exception:
                sarvam_pitch = 0.0

            sarvam_pace = voice_speed
            if sarvam_pace is None:
                sarvam_pace = 1.0
            sarvam_pace = max(0.5, min(2.0, sarvam_pace))

            model_name = os.getenv("SARVAM_TTS_MODEL", "bulbul:v4-flash")
            sarvam_speaker = sanitize_sarvam_speaker(voice_id, is_female=(self.gender == 'female'), model=model_name)

            logger.info(f"[VikramAgent] Sarvam TTS config: model={model_name}, speaker={sarvam_speaker} (orig={voice_id}), pace={sarvam_pace}, pitch={sarvam_pitch}, lang={language}")

            # hi-IN provides fluent bilingual pronunciation for both Hindi and English words
            target_lang = "hi-IN" if language in ['hinglish', 'hi-IN', 'english'] else "en-IN"
            # WebRTC native sample rate: 24000 Hz (exact integer divisor of WebRTC 48kHz Opus)
            # linear16 sends raw uncompressed PCM, eliminating MP3 decode chunking jitter, clicks and voice breakages
            # Telephony native passthrough: use 8000Hz on telephony to eliminate audioop.ratecv overhead and crackles
            if sample_rate:
                sarvam_sample_rate = sample_rate
            else:
                sarvam_sample_rate = int(os.getenv("SARVAM_SAMPLE_RATE", "24000"))

            # Optimal clarity & loudness: loudness=1.15 provides loud, punchy, and crystal-clear
            # audio without digital distortion or low volume issues across browsers and mobile devices.
            sarvam_loudness = float(os.getenv("SARVAM_LOUDNESS", "1.0"))

            # Maintain persistent connection pool (Sarvam SDK default 3600s) to eliminate packet jitter, buffer underruns, and voice crackling
            try:
                tts_plugin = sarvam.TTS(
                    target_language_code=target_lang,
                    model=model_name,
                    speaker=sarvam_speaker,
                    pace=sarvam_pace,
                    pitch=sarvam_pitch,
                    loudness=sarvam_loudness,
                    speech_sample_rate=sarvam_sample_rate,
                    output_audio_codec="linear16",
                )
            except Exception as sarvam_err:
                logger.warning(f"[VikramAgent] Sarvam TTS {model_name} custom init error ({sarvam_err}), falling back to bulbul:v3")
                v3_speaker = sanitize_sarvam_speaker(voice_id, is_female=(self.gender == 'female'), model="bulbul:v3")
                tts_plugin = sarvam.TTS(
                    target_language_code=target_lang,
                    model="bulbul:v3",
                    speaker=v3_speaker,
                    loudness=sarvam_loudness,
                    speech_sample_rate=sarvam_sample_rate,
                    output_audio_codec="linear16",
                )
        else:
            tts_plugin = elevenlabs.TTS(voice_id=voice_id)

        sarvam_api_key = os.getenv("SARVAM_API_KEY", "").strip()
        gemini_api_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()

        # 1. Speech-to-Text: Prioritize Sarvam Saaras v4 for high-accuracy Hindi/Hinglish/English transcription with Groq fallback
        stt_pref = os.getenv("STT_PROVIDER", "sarvam").strip().lower()
        stt_model_name = os.getenv("SARVAM_STT_MODEL", "saaras:v4")
        if stt_pref == "sarvam" and sarvam_api_key:
            stt_prompt = "Nexus, Trinetra, offers, discounts, pricing, plans, subscription, appointment, schedule, demo, WhatsApp, hindi, english conversation"
            try:
                stt_target_lang = "hi-IN" if language in ['hinglish', 'hi-IN'] else ("en-IN" if language in ['en', 'en-US', 'en-IN'] else language)
                stt_plugin = sarvam.STT(
                    model=stt_model_name,
                    mode="codemix",
                    language=stt_target_lang,
                    api_key=sarvam_api_key,
                    prompt=stt_prompt,
                )
                logger.info(f"[VikramAgent] Using Sarvam STT ({stt_model_name}, mode=codemix, language={stt_target_lang})")
            except Exception as sarvam_stt_err:
                logger.warning(f"[VikramAgent] {stt_model_name} codemix init failed ({sarvam_stt_err}), falling back to Groq Whisper")
                stt_plugin = openai.STT(
                    model="whisper-large-v3",
                    base_url="https://api.groq.com/openai/v1",
                    api_key=groq_api_key,
                    detect_language=True,
                    prompt="Namaste, Haan, Haanji, Batao, Hindi, Hinglish, English conversation.",
                )
        elif groq_api_key:
            stt_lang = "hi" if (language or "").lower() in ["hinglish", "hindi", "hi", "hi-in"] else None
            stt_plugin = openai.STT(
                model="whisper-large-v3",
                base_url="https://api.groq.com/openai/v1",
                api_key=groq_api_key,
                language=stt_lang,
                detect_language=False if stt_lang else True,
                prompt="नमस्ते, हाँ, जी, बोलिए, क्या हाल है, offers, pricing, cost, demo, appointment, booking, Purvi Roadlines, Trinetra, Vaakriti, Nexus. Hindi, Hinglish and English conversation.",
            )
            logger.info(f"[VikramAgent] Using Groq Whisper STT (whisper-large-v3, language={stt_lang}) for ultra-fast turnaround")
        elif sarvam_api_key:
            stt_prompt = "Haan, batao, haanji, mera naam Raghav hai, contact number 9876543210, appointment schedule karna hai, Hello"
            stt_target_lang = "hi-IN" if language in ['hinglish', 'hi-IN'] else ("en-IN" if language in ['en', 'en-US', 'en-IN'] else language)
            stt_plugin = sarvam.STT(
                model="saaras:v3",
                mode="codemix",
                language=stt_target_lang,
                api_key=sarvam_api_key,
                prompt=stt_prompt,
            )
            logger.info(f"[VikramAgent] Using Sarvam STT fallback (saaras:v3)")
        else:
            stt_lang = "hi" if (language or "").lower() in ["hinglish", "hindi", "hi", "hi-in"] else None
            stt_plugin = openai.STT(
                model="whisper-large-v3",
                base_url="https://api.groq.com/openai/v1",
                api_key=groq_api_key,
                language=stt_lang,
                detect_language=False if stt_lang else True,
                prompt="नमस्ते, हाँ, जी, बोलिए, क्या हाल है, offers, pricing, cost, demo, appointment, booking, Purvi Roadlines, Trinetra, Vaakriti, Nexus. Hindi, Hinglish and English conversation.",
            )
            logger.info("[VikramAgent] Using Groq Whisper STT default")

        # Determine LLM Provider: Test Groq health if key present; automatically use Gemini 2.5 Flash if Groq invalid or unavailable
        chosen_provider = (llm_provider or os.getenv("LLM_PROVIDER", "groq")).strip().lower()
        chosen_model = (llm_model or os.getenv("LLM_MODEL", "")).strip()
        chosen_temp = float(temperature) if temperature is not None else 0.7

        global _groq_healthy
        if '_groq_healthy' not in globals():
            _groq_healthy = bool(groq_api_key)

        prompt_len = len(instructions or "")
        # Groq on-demand tier enforces an 8,000 TPM limit across all models.
        # If the agent instructions exceed ~7,500 chars (~2,200 tokens), Turn 2 will exceed 8,000 TPM and fail with 429.
        # When instructions exceed this size and Gemini API key is present, route to Gemini 2.5 Flash (4M TPM limit).
        if prompt_len > 7500 and gemini_api_key:
            use_groq = False
            logger.info(f"[VikramAgent] Prompt length ({prompt_len} chars) exceeds 7500. Routing to Gemini 2.5 Flash (High-Capacity 4M TPM) per Rule 2.")
        else:
            use_groq = bool(groq_api_key) and (_groq_healthy is True)

        # Telephony voice timeout: allow sufficient read time for reasoning models and tools without hanging
        llm_timeout = httpx.Timeout(connect=3.0, read=8.0, write=3.0, pool=3.0)

        if use_groq:
            valid_groq_models = (
                "openai/gpt-oss-20b", "qwen/qwen3.8-27b", "openai/gpt-oss-120b"
            )
            if chosen_model and chosen_model.strip() and chosen_model.strip() in valid_groq_models:
                groq_model = chosen_model.strip()
            else:
                groq_model = "openai/gpt-oss-20b"

            llm_plugin = openai.LLM(
                model=groq_model,
                base_url="https://api.groq.com/openai/v1",
                api_key=groq_api_key,
                temperature=chosen_temp if temperature is not None else 0.6,
                max_completion_tokens=400,
                timeout=llm_timeout,
                max_retries=1,
                extra_body={"reasoning_format": "hidden"},
            )
            self._is_groq = True
            logger.info(f"[VikramAgent] Using Groq LLM ({groq_model}) for zero-latency voice response")

            # Secondary failover LLM: Use qwen or gemini if available
            self._fallback_llm = openai.LLM(
                model="qwen/qwen3.8-27b",
                base_url="https://api.groq.com/openai/v1",
                api_key=groq_api_key,
                temperature=chosen_temp if temperature is not None else 0.6,
                max_completion_tokens=400,
                timeout=llm_timeout,
                max_retries=1,
                extra_body={"reasoning_format": "hidden"},
            )
            logger.info("[VikramAgent] Configured Groq (qwen/qwen3.8-27b) as secondary failover LLM")
        elif gemini_api_key:
            self._is_groq = False
            gemini_model = chosen_model if "gemini" in chosen_model.lower() else "gemini-2.5-flash"
            llm_plugin = openai.LLM(
                model=gemini_model,
                base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
                api_key=gemini_api_key,
                temperature=chosen_temp,
                max_completion_tokens=250,
                timeout=llm_timeout,
                max_retries=0,
            )
            logger.info(f"[VikramAgent] Using Google Gemini LLM ({gemini_model}) via OpenAI-compatible endpoint")
            if groq_api_key:
                self._fallback_llm = openai.LLM(
                    model="openai/gpt-oss-20b",
                    base_url="https://api.groq.com/openai/v1",
                    api_key=groq_api_key,
                    temperature=chosen_temp if temperature is not None else 0.6,
                    max_completion_tokens=250,
                    timeout=llm_timeout,
                    max_retries=1,
                    extra_body={"reasoning_format": "hidden"},
                )
                logger.info("[VikramAgent] Configured Groq (openai/gpt-oss-20b) as secondary failover LLM")
            else:
                self._fallback_llm = None
        else:
            llm_plugin = openai.LLM(
                model="gpt-4o-mini",
                base_url="https://api.openai.com/v1",
                api_key=os.getenv("OPENAI_API_KEY", ""),
                temperature=chosen_temp,
                timeout=llm_timeout,
                max_retries=0,
            )
            logger.info("[VikramAgent] Using OpenAI GPT-4o-mini LLM")
            self._fallback_llm = None

        self.caller_gender = "male"
        self._has_introduced_self = False

        # Wrap TTS with ExpressiveTTSWrapper for SSML cleaning and gender-consistent verb correction
        wrapped_tts = ExpressiveTTSWrapper(
            tts_plugin,
            provider=voice_provider,
            gender=self.gender,
            caller_gender_fn=lambda: getattr(self, 'caller_gender', 'male')
        )

        # Directly pass wrapped TTS so LLM tokens stream to TTS in real time with zero buffering delay
        super().__init__(
            instructions=instructions,
            stt=stt_plugin,
            llm=llm_plugin,
            tts=wrapped_tts,
            vad=get_vad_model(),
            min_endpointing_delay=0.65,
            max_endpointing_delay=1.5,
            min_consecutive_speech_delay=0.25,
            use_tts_aligned_transcript=True,
            tools=tools or [],
        )

    def _detect_language(self, sample_text: str) -> str | None:
        """
        Lightweight language detector using langdetect with robust regex fallback for Hinglish vs English.
        Returns 'en' for English or 'hi' for Hindi/Hinglish.
        """
        if not sample_text or len(sample_text.strip()) < 5:
            return None

        # 1. Pure Devanagari script is definitely Hindi
        if re.search(r'[\u0900-\u097f]', sample_text):
            return 'hi'

        # 2. Characteristic Romanized Hindi (Hinglish) marker words
        hinglish_markers = r'\b(haan|haa|haanji|nahi|nhi|kaise|kya|aap|aapka|aapke|aapki|main|mera|meri|mere|batao|bataiye|baat|bolo|shukriya|namaste|theek|dhanyavad|karna|hoga|raha|rahi|hain|kuch|chahiye)\b'
        if re.search(hinglish_markers, sample_text, re.IGNORECASE):
            return 'hi'

        # 3. Use langdetect library for probabilistic detection
        try:
            from langdetect import detect  # type: ignore
            code = detect(sample_text)
            if code == 'en':
                return 'en'
            elif code in ('hi', 'mr', 'ne', 'gu', 'bn', 'pa'):
                return 'hi'
            elif any(w in sample_text.lower().split() for w in ['hello', 'hi', 'thank', 'thanks', 'sure', 'yes', 'welcome', 'pricing', 'service', 'demo', 'call', 'appointment', 'schedule', 'details', 'interested', 'free', 'help']):
                return 'en'
        except Exception:
            pass

        # 4. English word frequency fallback heuristic
        english_words = {'the', 'is', 'are', 'you', 'your', 'how', 'can', 'help', 'today', 'call', 'we', 'our', 'what', 'would', 'like', 'to', 'for', 'about', 'thank', 'please'}
        words = set(re.findall(r'[a-zA-Z]+', sample_text.lower()))
        if len(words.intersection(english_words)) >= 2:
            return 'en'

        return None

    async def tts_node(
        self, text: AsyncIterable[str], model_settings: ModelSettings
    ) -> AsyncGenerator[Any, None]:
        """
        Stream text directly to the underlying TTS node with zero buffering jitter.
        Maintains persistent speaker identity (e.g. Shubh remains Shubh) without disruptive
        mid-sentence WebSocket reconnection freezes.
        """
        async for frame in Agent.default.tts_node(self, text, model_settings):
            yield frame

    async def on_user_turn_completed(
        self, turn_ctx: llm.ChatContext, new_message: llm.ChatMessage
    ) -> None:
        """
        Intercepts user turn right before the LLM generates a response:
        1. Normalizes phonetic mishearings in user speech ('हाँ दीदी बताओ' -> 'हाँ अदिति बताओ').
        2. Dynamically detects caller gender from their speech signals.
        3. If caller gave affirmative permission to speak ('haan', 'batao', 'bolo', etc.) in early turns:
           Injects a high-priority turn instruction to pitch the campaign reason and strictly forbids goodbye.
        """
        try:
            if new_message and new_message.content:
                raw_txt = new_message.raw_text_content or ""
                # Dynamically detect caller gender from speech signals or introductions
                if re.search(r'\b(main\s+.*?\s+(?:raha\s+hoon|raha\s+tha|sakta\s+hoon|karta\s+hoon|gaya\s+tha|aaya\s+tha)|mera\s+naam\s+(?:raghav|rahul|ketan|amit|rohit|vikram|varun|suresh|ramesh|ayush|mohit|deepak|sachin|abhishek|harsh))\b', raw_txt, re.IGNORECASE):
                    self.caller_gender = "male"
                    logger.info("[VikramAgent] Caller identified as male based on speech cues")
                elif re.search(r'\b(main\s+.*?\s+(?:rahi\s+hoon|rahi\s+thi|sakti\s+hoon|karti\s+hoon|gayi\s+thi|aayi\s+thi)|mera\s+naam\s+(?:priya|pooja|neha|ananya|aarti|shreya|simran|kavita|sunita|divya|sneha|riya))\b', raw_txt, re.IGNORECASE):
                    self.caller_gender = "female"
                    logger.info("[VikramAgent] Caller identified as female based on speech cues")

                agent_name = getattr(self, 'bot_name', None) or 'Agent'
                is_female = getattr(self, 'gender', 'male') == 'female'
                v_bol = "bol rahi hoon" if is_female else "bol raha hoon"
                v_sun = "sun rahi hoon" if is_female else "sun raha hoon"
                v_samajh = "samajh sakti hoon" if is_female else "samajh sakta hoon"
                v_call = "call nahi karungi" if is_female else "call nahi karunga"

                norm_txt = normalize_user_transcript(raw_txt, agent_name=agent_name, is_female=is_female)

                if norm_txt and norm_txt != raw_txt:
                    logger.info(f"[VikramAgent] Normalized user utterance: '{raw_txt}' -> '{norm_txt}'")
                    new_message.content = [norm_txt]

                # Check conversation turns so far
                msgs_fn = getattr(turn_ctx, 'messages', None)
                chat_messages = msgs_fn() if callable(msgs_fn) else (msgs_fn or [])
                turn_count = len([m for m in chat_messages if getattr(m, 'role', '') in ('user', 'assistant')])

                t_lower = (norm_txt or raw_txt).lower().strip()

                flow_instruction = None

                # 1. Direct Inquiry vs Greeting Acknowledgment vs Liveness Check Separation (Rules 4, 39, 45, 46)
                offer_words = [
                    "offer", "offers", "discount", "discounts", "chhoot", "chhut", "deal", "deals",
                    "free trial", "trial", "kitne ka", "pricing", "price", "plans", "plan", "cost", "kharcha",
                    "ऑफर", "ऑफर्स", "डिस्काउंट", "छूट", "प्राइस", "प्राइसिंग", "प्लान", "प्लान्स", "रेट", "खर्चा", "कीमत"
                ]
                is_offer_inquiry = any(ow in t_lower for ow in offer_words)

                frustration_words = [
                    "faltu", "kuch bhi", "kya bol rahe", "sunte nahi", "suno", "maine pucha", "pehle batao", "answer do", "galat",
                    "chhod", "chhodo", "फालतू", "कुछ भी", "सुनते नहीं", "पहले बताओ", "छोड़ो"
                ]
                is_frustration = any(fw in t_lower for fw in frustration_words)

                is_bg_noise = is_background_noise_or_chatter(norm_txt or raw_txt)

                inquiry_words = [
                    "batao", "bataiye", "bata", "btao", "btaiye", "bta", "bolo", "boliye", "bol",
                    "बता", "बताओ", "बताइए", "बोल", "बोलो", "बोलिए", "सुना", "सुनाओ", "क्या काम", "काम क्या",
                    "kya hai", "samjhao", "sunao", "details", "jankari", "kya karte", "kya solution",
                    "kaam", "kya kaam", "tum batao", "kyun call", "kisliye", "kis liye"
                ]
                is_pitch_request = (
                    any(iw in t_lower for iw in inquiry_words)
                    and not is_offer_inquiry
                    and not is_frustration
                    and turn_count <= 2
                    and not getattr(self, '_pitch_delivered', False)
                )

                ack_words = ["theek hai", "theek", "thik hai", "thik", "badhiya", "badhiya hai", "sab theek", "haan", "ha", "yes", "sahi hai", "all good", "fine", "good", "sahi", "wah theek"]
                is_greeting_ack = any(aw in t_lower for aw in ack_words) and not is_pitch_request and not is_offer_inquiry and not is_frustration and (turn_count <= 3)

                liveness_exact = {"hello", "helo", "hello?", "are you there", "are you there?", "sun rahe ho", "sun rhe ho", "sunai de raha", "sunai de raha hai", "awaaz aa rahi", "awaaz aa rahi hai", "hello hello", "am i audible"}
                clean_t = t_lower.rstrip(".!? ")
                is_liveness_check = (clean_t in liveness_exact) and not is_pitch_request and not is_greeting_ack and not is_offer_inquiry and not is_frustration

                b_name_val = getattr(self, 'business_name', '') or getattr(self, 'company_name', '') or 'Vaakriti'

                if is_bg_noise and not is_offer_inquiry and not is_frustration:
                    flow_instruction = (
                        f"[BACKGROUND CHATTER / NOISE: The audio captured background room sounds or side conversation ('{norm_txt}'). "
                        f"COMPLETELY IGNORE IT. STRICTLY DO NOT say 'trained nahi hoon' or 'sorry kya kaha'. "
                        f"Stay calm, composed, and smoothly continue your ongoing conversation or check-in with the customer without pause.]"
                    )
                elif is_frustration:
                    flow_instruction = (
                        f"[CALLER CORRECTION / QUESTION IGNORED: The caller feels you did not answer their specific question ('{norm_txt}'). "
                        f"Acknowledge politely and briefly: 'Maaf kijiye sir, main bilkul samajh raha hoon.' "
                        f"DIRECTLY and specifically answer what the caller is asking (such as discounts, offers, or plans) without giving a generic pitch or repeating yourself.]"
                    )
                elif is_offer_inquiry:
                    flow_instruction = (
                        f"[OFFER & PRICING INQUIRY: The caller specifically asked about offers, discounts, pricing, or plans ('{norm_txt}'). "
                        f"Answer using ONLY {b_name_val}'s verified pricing, catalog, or knowledge base in your system instructions. "
                        f"NEVER invent or quote pricing from another company. If no specific pricing or offer is configured in your instructions, politely offer to share the official brochure/pricing on WhatsApp or connect them with the team.]"
                    )
                elif is_pitch_request:
                    self._pitch_delivered = True
                    flow_instruction = (
                        f"[DIRECT INQUIRY: The caller asked what your work is / to share details ('{norm_txt}'). "
                        f"STRICTLY DO NOT say 'main sun raha hoon' or repeat your intro. "
                        f"Directly and confidently explain {b_name_val}'s services in 1-2 natural sentences based on your system prompt, and ask an engaging question to understand their requirement.]"
                    )
                elif is_greeting_ack:
                    flow_instruction = (
                        f"[CONVERSATION PROGRESSION: The caller acknowledged your greeting ('{norm_txt}'). "
                        f"STRICTLY DO NOT say 'main sun raha hoon' or repeat 'kaise madad kar sakta hoon'. "
                        f"Smoothly introduce the purpose of your call in 1-2 conversational sentences aligned with {b_name_val}'s role, and ask how you can assist them today.]"
                    )
                elif is_liveness_check and (turn_count >= 1 or getattr(self, '_has_introduced_self', False)):
                    flow_instruction = (
                        f"[CONVERSATION GUIDANCE: The caller said '{norm_txt}'. "
                        f"STRICTLY DO NOT RE-INTRODUCE YOURSELF! Respond naturally with dynamic variation: "
                        f"e.g. 'Haanji bilkul, kahiye na?', 'Ji, main yahin hoon, batayein?', 'Haanji, kahiye?']"
                    )

                # 2. Outside / In-Transit Objection Handling (Saad 15-second walking hook)
                outside_words = ["bahar hoon", "bahar hu", "market mein", "market me", "outside", "on the road", "driving", "drive kar raha", "drive kar rha", "chalte chalte", "raste mein", "raste me"]
                is_outside = any(ow in t_lower for ow in outside_words)

                if is_outside and not flow_instruction:
                    flow_instruction = (
                        f"[CRITICAL OBJECTION HANDLING: The caller mentioned they are outside / in transit ('{norm_txt}'). "
                        f"DO NOT immediately ask for callback timing! Use the Saad 15-second walking hook: "
                        f"Warmly acknowledge, say you won't take long, and ask for literally 15 seconds while they walk: "
                        f"'Arre bilkul sir, main {v_samajh} aap bahar hain. Bas 15 second dijiye chalte-chalte—ek zaruri baat share kar doon, agar relevant na lage toh aap turant mana kar dena. Chalega sir?']"
                    )

                # 2.5 Call Cut / End Command Guard (Rule 54.4 & 55)
                cut_triggers = [
                    "cut the call", "you can cut", "cut kar do", "cut kar dijiye",
                    "cut kar 2", "cut kar de", "phone rakh do", "phone rakh", "phone kaat",
                    "call cut", "disconnect kar", "call disconnect", "call kaat", "phone cut",
                    "cut kar do call", "call kaat do"
                ]
                is_user_cut = any(cut_kw in t_lower for cut_kw in cut_triggers)
                if is_user_cut and not flow_instruction:
                    self._user_demanded_cut = True
                    flow_instruction = (
                        f"[CRITICAL FLOW NOTE: The caller requested to end the call ('{norm_txt}'). "
                        f"STRICTLY DO NOT APOLOGIZE FOR DISTURBING! DO NOT SAY 'Maaf kariyega disturb karne ke liye'! "
                        f"The conversation was successful. Reply warmly in ONE short sentence (under 8 words): "
                        f"'Ji bilkul, thank you so much! Have a wonderful day!' and close immediately.]"
                    )

                # 3. Refusal / "No I don't want it" Objection Handling (Saad Wall Breaker)
                rejection_words = ["nahi chahiye", "nhi chahiye", "don't want", "dont want", "not interested", "nahi lena", "nhi lena", "koi zaroorat nahi", "koi jarurat nahi", "nahi chahiye mujhe"]
                is_rejection = any(rw in t_lower for rw in rejection_words)

                if is_rejection and not flow_instruction:
                    flow_instruction = (
                        f"[CRITICAL OBJECTION HANDLING: The caller expressed hesitation ('{norm_txt}'). "
                        f"DO NOT go silent, freeze, or say goodbye immediately! Use Saad's Wall Breaker: "
                        f"'Sach kahun sir, mujhe abhi yeh bhi nahi pata ki aapko iski zaroorat hai ya nahi! Maine toh bataya bhi nahi hum exactly kya karte hain. Mujhe bas 15 second dijiye—agar 1% bhi aapke kaam ka na lage, toh main dubara kabhi {v_call}. Deal sir?']"
                    )

                # 3.5 Callback / Reschedule Request Handling
                callback_triggers = [
                    "phone kar sakte ho", "phone kar sakte", "phone kar skte", "call kar sakte", "call kar skte",
                    "baad mein phone", "baad me phone", "baad mein call", "baad me call", "baad me bat", "baad mein baat",
                    "call later", "call me later", "call back", "callback", "shaam ko call", "kal call", "kal phone", "phir call", "fir call",
                    "call karna", "kal karna", "baje call", "kal 2 baje", "kal dopahar", "kal subah", "kal shaam", "baad mein", "baad me"
                ]
                is_callback_request = any(cb in t_lower for cb in callback_triggers)

                if is_callback_request and not flow_instruction:
                    v_connect = "connect kar lungi" if is_female else "connect kar lunga"
                    v_samajh_short = "sakti" if is_female else "sakta"
                    has_specific_time = any(kw in t_lower for kw in ["baje", "kal", "shaam", "dopahar", "subah", "tomorrow", "pm", "am", "2 baje", "11 baje", "5 baje"])
                    if has_specific_time:
                        flow_instruction = (
                            f"[CRITICAL FLOW NOTE: The caller requested a callback at a specific time ('{norm_txt}'). "
                            f"Do NOT ask for another timing! Confidently confirm that exact time requested: "
                            f"'Bilkul sir, main kal us time pe aapse {v_connect}. Aapka bohot shukriya, have a great day ahead!']"
                        )
                    else:
                        flow_instruction = (
                            f"[CRITICAL FLOW NOTE: The caller requested a callback at a later time ('{norm_txt}'). "
                            f"STRICTLY DO NOT HANG UP! Warmly agree and offer 2 specific time options to confirm: "
                            f"'Bilkul sir, main samajh {v_samajh_short} hoon. Main aapko convenient time pe {v_connect}—aaj shaam 5 baje theek rahega ya kal subah 11 baje?']"
                        )

                # 4. Affirmative permission in early turns (ONLY for outbound campaign calls, max once per call)
                is_outbound = getattr(self, 'call_direction', 'inbound') == 'outbound' or bool(getattr(self, 'campaign_contact', None))
                if is_outbound and not getattr(self, '_intro_hook_done', False):
                    affirmative_pattern = r'\b(haan|haa|batao|btao|bataiye|bolo|bolie|kahiye|yes|sure|go ahead)\b|[हाँ|हां|बताओ|बताइए|बोलो|बोलिए|कहिए]'
                    is_affirmative = bool(re.search(affirmative_pattern, t_lower, flags=re.IGNORECASE))

                    if is_affirmative and turn_count <= 3 and not is_outside and not is_rejection and not flow_instruction:
                        self._intro_hook_done = True
                        campaign_goal = getattr(self, 'campaign_goal', '') or 'Discuss our products, services, and pricing'
                        c_name = getattr(self, 'prospect_name', '')
                        name_prompt = f" to {c_name}" if c_name else ""
                        gender_instr = ""
                        if getattr(self, 'gender', '') == 'female':
                            gender_instr = " CRITICAL GRAMMAR: You are FEMALE. Use strictly feminine verb forms ('karti hoon', 'bol rahi hoon', 'kar sakti hoon', 'chahti hoon', 'bhej deti hoon', 'seedhi baat karti hoon'). NEVER use male endings ('karta hoon', 'raha hoon', 'sakta hoon')."
                        elif getattr(self, 'gender', '') == 'male':
                            gender_instr = " CRITICAL GRAMMAR: You are MALE. Use strictly masculine verb forms ('karta hoon', 'bol raha hoon', 'kar sakta hoon', 'chahta hoon', 'bhej deta hoon', 'seedhi baat karta hoon')."
                        intro_needed = ""
                        greet_msg = getattr(self, 'greeting_message', '') or ''
                        agent_name_val = getattr(self, 'bot_name', 'Aditi')
                        b_name_val = getattr(self, 'business_name', '')
                        if agent_name_val and agent_name_val.lower() not in greet_msg.lower() and not getattr(self, '_has_introduced_self', False):
                            verb_intro = "bol rahi hoon" if getattr(self, 'gender', '') == 'female' else "bol raha hoon"
                            comp_intro = f" {b_name_val} se" if b_name_val else ""
                            intro_needed = f" Since you only checked their identity in your greeting, introduce yourself now: 'Namaste{name_prompt}! Main{comp_intro} {agent_name_val} {verb_intro}.' "
                            self._has_introduced_self = True

                        flow_instruction = (
                            f"[CRITICAL FLOW NOTE: The prospect just confirmed / gave permission to speak ('{norm_txt}'). {intro_needed}"
                            f"State why you called: '{campaign_goal}'.{gender_instr} "
                            f"Keep your response strictly short (1-2 sentences), speak naturally, and ask ONE discovery question. DO NOT say goodbye, DO NOT say '{getattr(self, 'ending_message', '')}'!]"
                        )

                # Store flow instruction on agent instance for transient injection in llm_node
                if flow_instruction:
                    self._pending_flow_instruction = flow_instruction

                # Keep new_message.content strictly containing the clean user utterance!
                # NEVER append flow instructions here, otherwise they leak into the data channel transcript and DB logs.
                current_turn = norm_txt or raw_txt
                new_message.content = [current_turn]
        except Exception as e:
            logger.warning(f"[VikramAgent] on_user_turn_completed exception: {e}")

    async def on_enter(self):
        if getattr(self, '_has_introduced_self', False):
            logger.info("[VikramAgent] Opening greeting already delivered; skipping duplicate on_enter.")
            return

        if hasattr(self, 'config_task') and self.config_task:
            try:
                await self.config_task
            except Exception as e:
                logger.error(f"Error awaiting config task in on_enter: {e}")

        # Safely resolve room object
        room = getattr(self, 'room', None)
        if not room and hasattr(self, 'session') and self.session:
            room = getattr(self.session, 'room', None)
        
        room_name = getattr(room, 'name', '') if room else ''
        logger.info(f"[VikramAgent] on_enter for room '{room_name}'. Waiting for remote participant to connect...")
        for _ in range(20): # check every 30ms up to 0.6s max for remote human/caller
            remotes = getattr(room, 'remote_participants', {}) if room else {}
            if remotes:
                has_participant = any(
                    not (getattr(p, 'identity', '').startswith("agent") or "vikram" in getattr(p, 'identity', '').lower())
                    for p in remotes.values()
                )
                if has_participant:
                    logger.info(f"[VikramAgent] Remote participant connected in room '{room_name}'!")
                    break
            await asyncio.sleep(0.03)
        # Brief settle time for browser to subscribe to audio tracks so greeting is clearly heard
        await asyncio.sleep(0.1)

        greeting = getattr(self, 'greeting_message', None)
        if not greeting or not str(greeting).strip():
            b_name = getattr(self, 'bot_name', None) or "Arika"
            b_comp = getattr(self, 'business_name', '')
            gender = getattr(self, 'gender', 'female')
            greeting, _, _ = compose_single_opening_greeting(
                dashboard_greeting=None,
                agent_name=b_name,
                business_name=b_comp,
                caller_name=getattr(self, 'prospect_name', None),
                direction="inbound",
                language=getattr(self, 'language', 'hinglish'),
                gender_tag=gender
            )
            logger.info(f"[VikramAgent] Constructed compliant fallback greeting: '{greeting}'")

        # Mark as introduced so agent never repeats itself during later turns
        self._has_introduced_self = True

        logger.info(f"[VikramAgent] Speaking single compliant opening greeting: '{greeting}'")
        if hasattr(self, 'timing_tracker') and self.timing_tracker:
            self.timing_tracker.mark("disclosure_composed")
            self.timing_tracker.mark("first_tts_byte")

        try:
            speech_handle = self.session.say(
                greeting,
                allow_interruptions=False,
                add_to_chat_ctx=True
            )
        except Exception as _say_err:
            logger.warning(f"[VikramAgent] Could not say greeting: {_say_err}")
            return

        # Synchronously align greeting transcript publication with audio playout
        async def _publish_greeting_transcript_sync():
            try:
                # Wait until audio stream actually starts speaking (up to 8.0s timeout)
                for _ in range(160):
                    if getattr(self, 'session', None) and getattr(self.session, 'agent_state', None) == 'speaking':
                        break
                    await asyncio.sleep(0.05)
                if hasattr(self, 'room') and self.room and getattr(self.room, 'local_participant', None):
                    g_payload = json.dumps({
                        "type": "transcript",
                        "speaker": "agent",
                        "text": clean_ssml(greeting, is_transcript=True)
                    }).encode("utf-8")
                    await self.room.local_participant.publish_data(g_payload)
            except Exception as _pub_err:
                logger.debug(f"[VikramAgent] Greeting transcript publication notice: {_pub_err}")

        asyncio.create_task(_publish_greeting_transcript_sync())

        # If speech handle is already done (e.g. mock in unit test or instant synthesis)
        if isinstance(speech_handle, asyncio.Future) and speech_handle.done():
            if hasattr(self, 'timing_tracker') and self.timing_tracker:
                self.timing_tracker.mark("audio_playout")

        # Allow greeting to playout asynchronously so turn detector and VAD are immediately active
        async def _monitor_greeting_playout():
            try:
                watchdog_timeout = calculate_opening_watchdog_timeout(greeting)
                if speech_handle is not None and (inspect.isawaitable(speech_handle) or hasattr(speech_handle, '__await__')):
                    await asyncio.wait_for(speech_handle, timeout=watchdog_timeout)
                if hasattr(self, 'timing_tracker') and self.timing_tracker:
                    self.timing_tracker.mark("audio_playout")
            except asyncio.TimeoutError:
                logger.info(f"[VikramAgent] Opening greeting playout completed or transferred to listener")
            except Exception as play_err:
                logger.debug(f"[VikramAgent] Greeting playout note: {play_err}")
        asyncio.create_task(_monitor_greeting_playout())

        # Defensive ensure greeting in history (already done by add_to_chat_ctx=True)
        try:
            if hasattr(self, 'session') and hasattr(self.session, 'history') and self.session.history:
                raw_msgs = getattr(self.session.history, 'messages', None)
                msg_list = raw_msgs() if callable(raw_msgs) else (raw_msgs or [])
                has_msg = any(getattr(m, 'content', '') == greeting for m in msg_list)
                if not has_msg and hasattr(self.session.history, 'add_message'):
                    self.session.history.add_message(role="assistant", content=greeting)
        except Exception as ctx_err:
            logger.debug(f"Opening greeting session history notice: {ctx_err}")

        # Yield control briefly so background greeting playout monitor executes
        await asyncio.sleep(0.01)




    def _clean_chunk(self, chunk):
        gender = getattr(self, 'gender', '')
        caller_g = getattr(self, 'caller_gender', 'male')
        if not gender:
            return chunk
        if isinstance(chunk, str):
            return fix_gender_verbs(clean_ssml(chunk), gender, caller_gender=caller_g)
        try:
            if hasattr(chunk, 'choices') and chunk.choices:
                choice = chunk.choices[0]
                if hasattr(choice, 'delta') and choice.delta and hasattr(choice.delta, 'content') and choice.delta.content:
                    choice.delta.content = fix_gender_verbs(clean_ssml(choice.delta.content), gender, caller_gender=caller_g)
        except Exception:
            pass
        return chunk

    async def llm_node(
        self,
        chat_ctx: llm.ChatContext,
        tools: list[llm.Tool],
        model_settings: ModelSettings,
    ):
        """
        Custom LLM node for VikramAgent:
        1. Context Sliding Window: Truncate to the last 30 conversation items while preserving
           the system prompt. Retains caller name, phone number, and conversation continuity throughout the call.
        2. Transient Flow Instruction Injection: Injects flow instructions into the truncated copy
           for this turn only, without polluting permanent conversation history or leaking to user transcripts.
        3. Dual-Tier Zero-Silence Fallback: If primary LLM encounters a 429 rate limit or network glitch,
           immediately streams from the secondary high-capacity model (e.g. Gemini 2.5 Flash or Groq llama-3.1-8b).
        4. Emergency conversational anchor: If all LLMs fail, yields a polite bridge so the call doesn't stall.
        """
        flow_instruction = getattr(self, '_pending_flow_instruction', None)
        self._pending_flow_instruction = None

        # Check if the user's latest utterance is pure background noise or third-party side chatter
        if hasattr(chat_ctx, '_items') and chat_ctx._items:
            latest_user_item = chat_ctx._items[-1]
            if getattr(latest_user_item, 'role', '') == 'user':
                latest_u_text = getattr(latest_user_item, 'text_content', '') or (latest_user_item.content[0] if latest_user_item.content else '')
                if is_background_noise_or_chatter(latest_u_text):
                    logger.info(f"[VikramAgent - LLM Node] Suppressed response for background noise/chatter turn: '{latest_u_text}'")
                    return

        # Truncate context: preserve system message + last 12 conversation turns (keeps tokens well below Groq 8000 ITPM limit)
        truncated_ctx = chat_ctx.copy().truncate(max_items=12)

        # Ensure system prompt fits within token budget ONLY if low-capacity Groq model is active
        # High-capacity Gemini 2.5 Flash (4M TPM) has no such limitation and reads the full instructions
        is_groq_active = "groq" in str(getattr(self, '_llm', '')).lower() or getattr(self, '_is_groq', False)
        if is_groq_active and hasattr(truncated_ctx, '_items') and truncated_ctx._items:
            for itm in truncated_ctx._items:
                if getattr(itm, 'role', '') == 'system':
                    sc = getattr(itm, 'text_content', '') or (itm.content[0] if (hasattr(itm, 'content') and itm.content) else '')
                    if len(sc) > 8000:
                        # Extract the critical Brain directives & offers if present so they are NEVER lost
                        brain_block = ""
                        if "## ⚡ ACTIVE BUSINESS OPERATIONS BRAIN" in sc:
                            b_start = sc.find("## ⚡ ACTIVE BUSINESS OPERATIONS BRAIN")
                            b_end = sc.find("\n## ", b_start + 10)
                            brain_block = sc[b_start:b_end] if b_end != -1 else sc[b_start:]
                        trimmed = sc[:6000] + ("\n\n" + brain_block if brain_block and brain_block not in sc[:6000] else "")
                        if hasattr(itm, 'content') and isinstance(itm.content, list) and itm.content:
                            itm.content[0] = trimmed
                        elif hasattr(itm, 'text_content'):
                            itm.text_content = trimmed
                    break

        # Inject flow instruction and continuity reminder transiently into truncated_ctx without polluting chat_ctx or user transcript
        if hasattr(truncated_ctx, '_items') and truncated_ctx._items:
            last_item = truncated_ctx._items[-1]
            if getattr(last_item, 'role', '') == 'user':
                orig_text = getattr(last_item, 'text_content', '') or (last_item.content[0] if last_item.content else '')
                guidance_parts = []
                if getattr(self, '_has_introduced_self', False):
                    guidance_parts.append("[CONTINUITY MANDATE: You have ALREADY introduced yourself in the opening greeting. STRICTLY NEVER repeat 'Hello, main...', 'Main [company] se...', or ask for identity confirmation ('Kya meri baat...'). STRICTLY NEVER repeat canned filler lines like 'main sun raha hoon' or 'kaise madad kar sakta hoon'. Respond dynamically, proactively, and directly to the user's statement in 1-2 concise, conversational sentences.]")
                if flow_instruction:
                    guidance_parts.append(f"[CONVERSATION GUIDANCE FOR THIS TURN]:\n{flow_instruction}")
                if guidance_parts:
                    truncated_ctx._items[-1] = llm.ChatMessage(
                        role="user",
                        content=[f"{orig_text}\n\n" + "\n\n".join(guidance_parts)]
                    )

        try:
            async for chunk in Agent.default.llm_node(self, truncated_ctx, tools, model_settings):
                yield self._clean_chunk(chunk)
            return
        except Exception as llm_err:
            logger.warning(f"[VikramAgent] Primary LLM failed ({llm_err}). Triggering failover to secondary model...")

        # Tier 2: Secondary failover LLM
        if hasattr(self, '_fallback_llm') and self._fallback_llm:
            try:
                self._llm = self._fallback_llm  # Promote fallback LLM directly on private attribute (avoids read-only property setter crash)
                async for chunk in Agent.default.llm_node(self, truncated_ctx, tools, model_settings):
                    yield self._clean_chunk(chunk)
                logger.info("[VikramAgent] Fallback LLM streamed successfully and promoted to primary LLM!")
                return
            except Exception as fb_err:
                logger.error(f"[VikramAgent] Fallback LLM also failed: {fb_err}")

        # Tier 3: Emergency conversational anchor (instant zero-silence safety with dynamic variation)
        from livekit.agents.llm import ChatChunk, ChoiceDelta
        import uuid as _uuid
        def _make_text_chunk(t_str: str):
            return ChatChunk(
                id=f"chunk-{_uuid.uuid4().hex[:12]}",
                delta=ChoiceDelta(
                    role="assistant",
                    content=t_str
                )
            )

        is_english = getattr(self, 'language', 'hinglish').lower() in ('english', 'en', 'en-in', 'en-us')
        gender = getattr(self, 'gender', 'male')
        verb = "rahi" if gender == "female" else "raha"

        bridge_count = getattr(self, '_emergency_bridge_count', 0)
        self._emergency_bridge_count = bridge_count + 1

        if is_english:
            if bridge_count % 2 == 0:
                yield self._clean_chunk(_make_text_chunk("Yes, I'm right here! Please go ahead."))
            else:
                yield self._clean_chunk(_make_text_chunk("I'm checking the details for you right now, please give me just a moment."))
        else:
            if bridge_count % 3 == 0:
                yield self._clean_chunk(_make_text_chunk(f"Ji, main bilkul sun {verb} hoon. Kahiye aap kis baare mein jankari chahte hain?"))
            elif bridge_count % 3 == 1:
                yield self._clean_chunk(_make_text_chunk(f"Haan ji, main details check kar {verb} hoon. Ek second dijiyega."))
            else:
                yield self._clean_chunk(_make_text_chunk("Kripya bataiye, main aapki requirement me kaise help kar sakta hoon?" if gender == "male" else "Kripya bataiye, main aapki requirement me kaise help kar sakti hoon?"))

async def fetch_knowledge_base(agent_id: str, timeout: float = 5.0) -> list:
    """Fetch parsed documents for this agent or its owning user/organization with a strict timeout to avoid blocking agent startup."""
    try:
        def _get_kb():
            # 1. Fetch direct agent knowledge (matching agent_id)
            res = (
                supabase_admin.table('agent_knowledge')
                .select('name, content_excerpt, status, agent_id, user_id')
                .eq('agent_id', agent_id)
                .execute()
            )
            docs = [d for d in (res.data or []) if d.get('status') in ('ready', 'parsed', 'active')]
            if docs:
                return docs
            
            # 2. If agent has no specific documents, fetch user-level general knowledge
            try:
                ag_res = supabase_admin.table('agents').select('user_id').eq('id', agent_id).maybe_single().execute()
                u_id = ag_res.data.get('user_id') if ag_res.data else None
                if u_id:
                    user_docs = (
                        supabase_admin.table('agent_knowledge')
                        .select('name, content_excerpt, status, agent_id, user_id')
                        .eq('user_id', u_id)
                        .execute()
                    )
                    docs = [d for d in (user_docs.data or []) if d.get('status') in ('ready', 'parsed', 'active')]
                    if docs:
                        return docs
            except Exception:
                pass
            return []

        data = await asyncio.wait_for(
            asyncio.to_thread(_get_kb),
            timeout=timeout
        )
        return data or []
    except asyncio.TimeoutError:
        logger.warning(f"[fetch_knowledge_base] Timed out after {timeout}s for agent {agent_id} — skipping KB")
        return []
    except Exception as e:
        logger.error(f"Failed to fetch KB: {e}")
        return []



from post_call_processor import extract_and_save_lead  # noqa: E402,F401


def __getattr__(name):
    if name in (
        "entrypoint",
        "run_agent",
        "generate_agent_token",
        "update_usage_and_check_limits",
        "_running_agent_rooms",
        "_active_livekit_rooms",
        "_cleanup_livekit_rooms",
    ):
        import worker as _worker_mod
        return getattr(_worker_mod, name)
    raise AttributeError(f"module 'agent' has no attribute {name!r}")


if __name__ == "__main__":
    from worker import entrypoint, _start_health_server
    from livekit.agents import WorkerOptions, JobExecutorType, cli
    _start_health_server()
    cli.run_app(WorkerOptions(
        entrypoint_fnc=entrypoint,
        job_executor_type=JobExecutorType.THREAD,
        load_threshold=float("inf"),
        num_idle_processes=1,
    ))
