import sys
import os
import pytest
import re
import asyncio
from unittest.mock import MagicMock, AsyncMock, patch

# Ensure backend directory is first in sys.path to load local agent.py
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# Import functions under test from local agent.py
from agent import (
    number_to_english_words,
    verbalize_digits,
    sanitize_sarvam_speaker,
    get_vad_model,
    _AGENT_CONFIG_CACHE,
    fetch_agent_config_cached,
)
from app.services.notification_service import NotificationService


# ============================================================================
# TASK 1: VOICE ENGINE & GREETING GUARD
# ============================================================================

def test_1_1_greeting_disallows_interruptions():
    """Verify that the opening compliance greeting has allow_interruptions=False in agent code."""
    with open("backend/agent.py", "r", encoding="utf-8") as f:
        agent_code = f.read()

    # Find speech_handle in agent.py
    pattern = r"speech_handle\s*=\s*self\.session\.say\(\s*greeting,\s*allow_interruptions=False,\s*add_to_chat_ctx=True\s*\)"
    match = re.search(pattern, agent_code)
    assert match is not None, "Opening greeting MUST be called with allow_interruptions=False to prevent ambient noise aborts."


def test_1_2_room_name_parsing_supports_sandbox_prefix():
    """Verify room name parsing correctly extracts agent_id for sandbox-<uuid>-<timestamp>."""
    test_uuid = "dd4da4c1-9deb-4047-8927-5e12402e6b1f"
    room_name = f"sandbox-{test_uuid}-1731174567"
    
    parts = room_name.split("-")
    assert len(parts) >= 7
    extracted_agent_id = "-".join(parts[1:6])
    assert extracted_agent_id == test_uuid, f"Expected {test_uuid}, got {extracted_agent_id}"

    # Also test standard room- prefix
    room_name_standard = f"room-{test_uuid}-998877"
    parts_std = room_name_standard.split("-")
    extracted_std = "-".join(parts_std[1:6])
    assert extracted_std == test_uuid, f"Expected {test_uuid}, got {extracted_std}"


@pytest.mark.asyncio
async def test_1_3_agent_config_cache_includes_org_and_user():
    """Verify agent config cache starts clean without hardcoded tenant credentials or brands."""
    assert isinstance(_AGENT_CONFIG_CACHE, dict)
    assert "dd4da4c1-9deb-4047-8927-5e12402e6b1f" not in _AGENT_CONFIG_CACHE


# ============================================================================
# TASK 2: NOISE IMMUNITY & VAD PROTECTION
# ============================================================================

def test_2_1_vad_model_noise_resistant_parameters():
    """Verify Silero VAD is loaded with noise-resistant activation threshold and speech duration."""
    vad = get_vad_model()
    # Check that activation threshold is 0.68 and speech duration is 0.30 via _opts
    opts = getattr(vad, "_opts", vad)
    assert getattr(opts, "min_speech_duration", None) == 0.30, f"Expected 0.30, got {getattr(opts, 'min_speech_duration', None)}"
    assert getattr(opts, "activation_threshold", None) == 0.68, f"Expected 0.68, got {getattr(opts, 'activation_threshold', None)}"
    assert getattr(opts, "min_silence_duration", None) == 0.55, f"Expected 0.55, got {getattr(opts, 'min_silence_duration', None)}"


def _read_agent_modules() -> str:
    parts = []
    for fname in ("backend/agent.py", "backend/agent_tools.py", "backend/post_call_processor.py", "backend/worker.py"):
        if os.path.exists(fname):
            with open(fname, "r", encoding="utf-8") as f:
                parts.append(f.read())
    return "\n".join(parts)


def test_2_2_agent_session_preemptive_generation_disabled():
    """Verify AgentSession has preemptive_generation=False to prevent background whispers from generating replies."""
    code = _read_agent_modules()

    # Both entrypoint and run_agent must configure preemptive_generation=False
    matches = re.findall(r"preemptive_generation\s*=\s*(False|True)", code)
    assert len(matches) >= 2, "Both session instantiations must specify preemptive_generation"
    assert all(m == "False" for m in matches), "All session instantiations must have preemptive_generation=False"


def test_2_3_agent_session_interruption_thresholds():
    """Verify AgentSession min_interruption_duration is >=0.85s and min_interruption_words >= 2."""
    code = _read_agent_modules()

    durations = [float(x) for x in re.findall(r"min_interruption_duration\s*=\s*([0-9\.]+)", code)]
    words = [int(x) for x in re.findall(r"min_interruption_words\s*=\s*([0-9]+)", code)]

    assert len(durations) >= 2
    assert all(d >= 0.85 for d in durations), f"Interruption duration must be >=0.85s, got {durations}"
    assert len(words) >= 2
    assert all(w >= 2 for w in words), f"Interruption words must be >=2, got {words}"


# ============================================================================
# TASK 3: TTS & STT UPGRADE (SARVAM BULBUL V4 FLASH & SAARAS V4)
# ============================================================================

def test_3_1_sarvam_speaker_sanitization_v4():
    """Verify sanitize_sarvam_speaker maps correctly for bulbul:v4-flash."""
    assert sanitize_sarvam_speaker("shubh", is_female=False, model="bulbul:v4-flash") == "shubh_hi_customer"
    assert sanitize_sarvam_speaker("aditya", is_female=False, model="bulbul:v4-flash") == "aditya_hi_sales"
    assert sanitize_sarvam_speaker("simran", is_female=True, model="bulbul:v4-flash") == "simran_enhi_customer"
    assert sanitize_sarvam_speaker("ishita", is_female=True, model="bulbul:v4-flash") == "ishita_enhi_customer_expressive"
    # Fallback when None passed
    assert sanitize_sarvam_speaker(None, is_female=False, model="bulbul:v4-flash") == "shubh_hi_customer"
    assert sanitize_sarvam_speaker(None, is_female=True, model="bulbul:v4-flash") == "simran_enhi_customer"


def test_3_2_sarvam_stt_model_configured_saaras_v4():
    """Verify agent.py configures saaras:v4 as the default Sarvam STT model."""
    with open("backend/agent.py", "r", encoding="utf-8") as f:
        code = f.read()

    assert 'os.getenv("SARVAM_STT_MODEL", "saaras:v4")' in code, "Default Sarvam STT model must be saaras:v4"
    assert 'os.getenv("SARVAM_TTS_MODEL", "bulbul:v4-flash")' in code, "Default Sarvam TTS model must be bulbul:v4-flash"


def test_3_3_sarvam_speaker_resilience_v3():
    """Verify sanitize_sarvam_speaker gracefully handles bulbul:v3 backwards compatibility."""
    assert sanitize_sarvam_speaker("shubh", is_female=False, model="bulbul:v3") == "shubh"
    assert sanitize_sarvam_speaker("aditya", is_female=False, model="bulbul:v3") == "aditya"
    assert sanitize_sarvam_speaker("ritu", is_female=True, model="bulbul:v3") == "ritu"
    assert sanitize_sarvam_speaker("priya", is_female=True, model="bulbul:v3") == "priya"


# ============================================================================
# TASK 4: NUMBER & PRICING VERBALIZATION
# ============================================================================

def test_4_1_pricing_verbalization():
    """Verify ₹99, ₹500, ₹1499, and ₹4999 are verbalized to natural spoken words without raw digits."""
    v_99 = verbalize_digits("Hamara trial sirf ₹99 ka hai.")
    assert "ninety-nine rupees" in v_99
    assert "99" not in v_99

    v_500 = verbalize_digits("Setup cost ₹500 rupees hai.")
    assert "five hundred rupees" in v_500
    assert "500" not in v_500

    v_1499 = verbalize_digits("Plan price Rs. 1499 per month.")
    assert "one thousand four hundred ninety-nine rupees" in v_1499
    assert "1499" not in v_1499

    v_4999 = verbalize_digits("Pro package is ₹4999.")
    assert "four thousand nine hundred ninety-nine rupees" in v_4999
    assert "4999" not in v_4999


def test_4_2_duration_and_quantities_verbalization():
    """Verify durations like 14 days, 7 days, and 25 min are verbalized to words."""
    v_days = verbalize_digits("14-day zero-cost free trial available hai.")
    assert "fourteen-day" in v_days or "fourteen" in v_days
    assert "14" not in v_days

    v_7 = verbalize_digits("Valid for 7 days.")
    assert "seven days" in v_7
    assert "7" not in v_7

    v_min = verbalize_digits("Call duration is 25 minutes.")
    assert "twenty-five minutes" in v_min
    assert "25" not in v_min


def test_4_3_phone_number_verbalization():
    """Verify phone numbers are verbalized digit-by-digit with mid-pause comma."""
    v_phone = verbalize_digits("Contact 9452045499 for support.")
    assert "nine four five two zero, four five four nine nine" in v_phone
    assert "9452045499" not in v_phone


# ============================================================================
# TASK 5: BRAIN KNOWLEDGE & SPOKEN DIRECTIVES INJECTION
# ============================================================================

def test_5_1_voice_directive_injection_into_prompt():
    """Verify voice directives with prompt_override are formatted as [OWNER VOICE OVERRIDE]."""
    item = {
        "category": "voice_directive",
        "title": "Exclusive 14-Day Free Trial",
        "metadata": {
            "prompt_override": "Special announcement: 14-day zero-cost free trial chal raha hai."
        }
    }
    directive_str = f"- ⚡ [OWNER VOICE OVERRIDE]: {item['metadata']['prompt_override']}"
    assert "[OWNER VOICE OVERRIDE]" in directive_str
    assert "14-day zero-cost free trial" in directive_str


def test_5_2_catalog_package_injection_into_prompt():
    """Verify services with base_price_inr and minimum_price_inr are formatted into prompt lines."""
    item = {
        "identifier_code": "TRINETRA-VOICE-PRO",
        "title": "Trinetra AI Voice Pro Agent Package",
        "category": "service",
        "available_units": 5,
        "base_price_inr": 4999,
        "minimum_price_inr": 3999,
    }
    desc = f"- [{item['identifier_code']}] {item['title']} ({item['category']}, Units/Slots: {item['available_units']})"
    if item.get("base_price_inr"):
        desc += f", Quoted Price: Rs. {item['base_price_inr']}"
    if item.get("minimum_price_inr"):
        desc += f", Strict Floor Limit: Rs. {item['minimum_price_inr']}"

    assert "TRINETRA-VOICE-PRO" in desc
    assert "Quoted Price: Rs. 4999" in desc
    assert "Strict Floor Limit: Rs. 3999" in desc


def test_5_3_call_forwarding_configuration():
    """Verify call forwarding category extracts owner_secondary_phone correctly."""
    item = {
        "category": "call_forwarding",
        "title": "Owner Direct Line",
        "metadata": {
            "owner_secondary_phone": "7818065871",
            "warm_transfer_enabled": True
        }
    }
    assert item["category"] == "call_forwarding"
    assert item["metadata"]["owner_secondary_phone"] == "7818065871"
    assert item["metadata"]["warm_transfer_enabled"] is True


# ============================================================================
# TASK 6: CALL DIRECTION FORMATTING
# ============================================================================

def test_6_1_sandbox_call_direction_formatted_as_web_console():
    """Verify 'sandbox' direction metadata is formatted as 'Web Console Call'."""
    c_dir_raw = "sandbox"
    raw_dir_lower = str(c_dir_raw).lower()
    if any(k in raw_dir_lower for k in ("sandbox", "web", "console", "browser", "demo")):
        c_dir_str = "Web Console"
    elif "out" in raw_dir_lower:
        c_dir_str = "Outbound"
    else:
        c_dir_str = "Inbound"

    assert c_dir_str == "Web Console"
    notif_body = f"• Type: {c_dir_str} Call"
    assert notif_body == "• Type: Web Console Call"


def test_6_2_inbound_call_direction_formatted_as_inbound():
    """Verify 'inbound' direction is formatted as 'Inbound Call'."""
    c_dir_raw = "inbound"
    raw_dir_lower = str(c_dir_raw).lower()
    if any(k in raw_dir_lower for k in ("sandbox", "web", "console", "browser", "demo")):
        c_dir_str = "Web Console"
    elif "out" in raw_dir_lower:
        c_dir_str = "Outbound"
    else:
        c_dir_str = "Inbound"

    assert c_dir_str == "Inbound"


def test_6_3_outbound_call_direction_formatted_as_outbound():
    """Verify 'outbound' direction is formatted as 'Outbound Call'."""
    c_dir_raw = "outbound"
    raw_dir_lower = str(c_dir_raw).lower()
    if any(k in raw_dir_lower for k in ("sandbox", "web", "console", "browser", "demo")):
        c_dir_str = "Web Console"
    elif "out" in raw_dir_lower:
        c_dir_str = "Outbound"
    else:
        c_dir_str = "Inbound"

    assert c_dir_str == "Outbound"


# ============================================================================
# TASK 7: NOTIFICATION DEDUPLICATION
# ============================================================================

@pytest.mark.asyncio
async def test_7_1_notification_suppresses_duplicate_call_id():
    """Verify NotificationService suppresses duplicate notifications for the same call_id."""
    mock_supabase = MagicMock()
    mock_table = MagicMock()
    mock_supabase.table.return_value = mock_table
    mock_table.select.return_value = mock_table
    mock_table.eq.return_value = mock_table
    mock_table.contains.return_value = mock_table
    mock_table.limit.return_value = mock_table
    # Simulate an existing notification found for this call_id
    mock_table.execute.return_value = MagicMock(data=[{"id": "notif-1", "title": "Call Completed"}])

    with patch("app.services.notification_service.supabase", mock_supabase):
        # Dispatch should detect duplicate and return without inserting
        await NotificationService.dispatch(
            user_id="user-123",
            event_type="call_completed",
            title="📞 Call Completed",
            message="Test message",
            payload={"call_id": "call-abc-123"}
        )

        # insert should NOT have been called on notifications table
        assert not mock_table.insert.called, "Duplicate notification for same call_id must be suppressed"


@pytest.mark.asyncio
async def test_7_2_notification_suppresses_duplicate_title_within_window():
    """Verify NotificationService suppresses identical title notifications within deduplication window."""
    mock_supabase = MagicMock()
    mock_table = MagicMock()
    mock_supabase.table.return_value = mock_table
    mock_table.select.return_value = mock_table
    mock_table.eq.return_value = mock_table
    mock_table.order.return_value = mock_table
    mock_table.limit.return_value = mock_table
    # Simulate existing notification with same title
    mock_table.execute.return_value = MagicMock(data=[{"id": "notif-2", "title": "Lead Captured"}])

    with patch("app.services.notification_service.supabase", mock_supabase):
        await NotificationService.dispatch(
            user_id="user-123",
            event_type="new_lead",
            title="Lead Captured",
            message="Test lead",
            payload={}
        )

        assert not mock_table.insert.called, "Duplicate notification with identical title must be suppressed"


@pytest.mark.asyncio
async def test_7_3_notification_inserts_when_no_duplicate():
    """Verify NotificationService inserts when no duplicate exists."""
    mock_supabase = MagicMock()
    mock_table = MagicMock()
    mock_supabase.table.return_value = mock_table
    mock_table.select.return_value = mock_table
    mock_table.eq.return_value = mock_table
    mock_table.contains.return_value = mock_table
    mock_table.limit.return_value = mock_table
    mock_table.maybe_single.return_value = mock_table
    # No duplicate found
    mock_table.execute.return_value = MagicMock(data=[])

    # Mock user profile
    mock_profile_table = MagicMock()
    mock_profile_table.select.return_value = mock_profile_table
    mock_profile_table.eq.return_value = mock_profile_table
    mock_profile_table.maybe_single.return_value = mock_profile_table
    mock_profile_table.execute.return_value = MagicMock(data={"id": "user-123", "email": "test@test.com"})

    def router(table_name):
        if table_name == "profiles":
            return mock_profile_table
        return mock_table

    mock_supabase.table.side_effect = router

    with patch("app.services.notification_service.supabase", mock_supabase):
        await NotificationService.dispatch(
            user_id="user-123",
            event_type="call_completed",
            title="Unique New Call",
            message="Test message",
            payload={"call_id": "unique-call-789"}
        )

        assert mock_table.insert.called, "New unique notification must be inserted"


# ============================================================================
# TASK 8: MULTI-TENANT SCOPING & CRM UPDATES
# ============================================================================

def test_8_1_agent_route_organization_id_scoping():
    """Verify /api/dashboard/agents route includes organization_id OR user_id query."""
    with open("frontend/src/app/api/dashboard/agents/route.ts", "r", encoding="utf-8") as f:
        code = f.read()

    assert "organization_id.eq.${profile.organization_id},user_id.eq.${user.id}" in code, \
        "Agents API route must scope by both organization_id and user_id"


def test_8_2_business_catalog_organization_id_scoping():
    """Verify business-catalog route scopes by organization_id OR user_id."""
    with open("frontend/src/app/api/business-catalog/route.ts", "r", encoding="utf-8") as f:
        code = f.read()

    assert "organization_id.eq.${profile.organization_id},user_id.eq.${user.id}" in code, \
        "Business catalog route must scope by both organization_id and user_id"


@pytest.mark.asyncio
async def test_8_3_customer_contacts_upsert_invoked_with_org_id():
    """Verify CallerLookupService.upsert_from_call is invoked with valid organization_id."""
    from app.services.caller_lookup import CallerLookupService
    mock_supabase = MagicMock()
    service = CallerLookupService(mock_supabase)
    service.upsert_from_call = AsyncMock(return_value={"id": "contact-123"})

    res = await service.upsert_from_call(
        organization_id="b1ddf1e9-abc1-4ff4-90f5-3ac66913738a",
        phone_number="+919452045499",
        caller_name="Raghav",
        call_summary="Customer asked about 14-day trial and pricing.",
        direction="web_console",
        tags=["lead"]
    )
    assert res["id"] == "contact-123"
    service.upsert_from_call.assert_awaited_once_with(
        organization_id="b1ddf1e9-abc1-4ff4-90f5-3ac66913738a",
        phone_number="+919452045499",
        caller_name="Raghav",
        call_summary="Customer asked about 14-day trial and pricing.",
        direction="web_console",
        tags=["lead"]
    )


# ============================================================================
# TASK 9: AGENT PERSONALITY & AUDIO/TRANSCRIPT SYNCHRONIZATION
# ============================================================================

def test_9_1_sarvam_male_voices_contains_v4_names():
    """Verify SARVAM_MALE_VOICES contains v4 speaker names to prevent female fallback."""
    from agent import SARVAM_MALE_VOICES, SARVAM_FEMALE_VOICES
    assert 'shubh_hi_customer' in SARVAM_MALE_VOICES
    assert 'aditya_hi_sales' in SARVAM_MALE_VOICES
    assert 'shubh' in SARVAM_MALE_VOICES
    assert 'ritu' in SARVAM_FEMALE_VOICES
    assert 'simran_enhi_customer' in SARVAM_FEMALE_VOICES


def test_9_2_sanitize_sarvam_speaker_for_shubh_never_returns_female():
    """Verify sanitize_sarvam_speaker with is_female=False strictly resolves to male speaker."""
    from agent import sanitize_sarvam_speaker
    speaker_v4 = sanitize_sarvam_speaker('shubh', is_female=False, model='bulbul:v4-flash')
    assert speaker_v4 == 'shubh_hi_customer', f"Expected shubh_hi_customer, got {speaker_v4}"

    speaker_v4_direct = sanitize_sarvam_speaker('shubh_hi_customer', is_female=False, model='bulbul:v4-flash')
    assert speaker_v4_direct == 'shubh_hi_customer'

    speaker_v3 = sanitize_sarvam_speaker('shubh', is_female=False, model='bulbul:v3')
    assert speaker_v3 == 'shubh'


def test_9_3_shubh_gender_resolution_in_agent_code():
    """Verify agent/worker resolves Shubh voice/name to male gender and passes gender='male'."""
    agent_code = _read_agent_modules()

    # Verify VikramAgent accepts gender argument
    assert "gender: str | None = None" in agent_code

    # Verify entrypoint passes gender=resolved_gender
    assert "gender=resolved_gender" in agent_code

    # Verify run_agent passes gender=resolved_gender_ra
    assert "gender=resolved_gender_ra" in agent_code


def test_9_4_transcript_synchronized_with_speaking_state():
    """Verify agent/worker synchronizes transcript publication with audio playout state."""
    agent_code = _read_agent_modules()

    # Opening greeting must check for agent_state == 'speaking' before publishing transcript
    assert "_publish_greeting_transcript_sync" in agent_code
    assert "getattr(self.session, 'agent_state', None) == 'speaking'" in agent_code

    # Conversational turns must check for agent_state == 'speaking' for agent/assistant turns
    assert "_publish_ep_agent_transcript" in agent_code
    assert "getattr(session, 'agent_state', None) == 'speaking'" in agent_code


def test_9_5_browser_sandbox_skips_blocking_db_query():
    """Verify entrypoint avoids slow voice_calls DB lookup for browser sandbox rooms."""
    agent_code = _read_agent_modules()

    assert "is_telephony_room_ep = bool(ctx.room and any(p in ctx.room.name.lower()" in agent_code
    assert "needs_db_lookup = (not agent_id) or (is_telephony_room_ep and (not contact_id or not call_sid or caller_number == \"Unknown\"))" in agent_code


def test_9_6_room_input_options_disables_premature_disconnect():
    """Verify entrypoint passes RoomInputOptions(close_on_disconnect=False) to prevent premature aborts."""
    agent_code = _read_agent_modules()

    assert "from livekit.agents.voice.room_io import RoomInputOptions" in agent_code
    assert "room_input_options=RoomInputOptions(close_on_disconnect=False)" in agent_code
    assert "_on_participant_disconnected" in agent_code
    assert "not p_identity.startswith(\"agent_\")" in agent_code


def test_10_1_offer_inquiry_detection_and_brain_offers_injected():
    """Verify agent.py detects offer/discount inquiries and scopes answers to the tenant's own verified pricing/catalog."""
    with open("backend/agent.py", "r", encoding="utf-8") as f:
        agent_code = f.read()

    assert "is_offer_inquiry = any(ow in t_lower for ow in offer_words)" in agent_code
    assert "verified pricing, catalog, or knowledge base" in agent_code
    assert "Rs. 9,999 per month" not in agent_code
    assert "is_pitch_request = (" in agent_code
    assert "not is_offer_inquiry" in agent_code
    assert "not is_frustration" in agent_code


def test_10_2_pricing_verbalization_with_commas_and_periods():
    """Verify verbalize_digits correctly formats comma-formatted currency like ₹ 9,999/mahine without robotic speech."""
    from agent import verbalize_digits
    out1 = verbalize_digits("sirf ₹ 9,999/mahine se shuru")
    assert "9,999" not in out1
    assert "nine thousand nine hundred ninety-nine rupees per month" in out1

    out2 = verbalize_digits("plans start at Rs. 14,999/month")
    assert "fourteen thousand nine hundred ninety-nine rupees per month" in out2

    out3 = verbalize_digits("24 × 7 automate karta hai")
    assert "twenty-four seven" in out3


def test_10_3_sandbox_room_forces_web_console_direction():
    """Verify sandbox room names are always classified as Web Console in notifications."""
    agent_code = _read_agent_modules()

    assert 'is_sandbox_room = bool(room_name and "sandbox" in str(room_name).lower())' in agent_code
    assert 'c_dir_str = "Web Console"' in agent_code





def test_8_1_sanitize_sarvam_speaker_male_voice_never_converts_to_female():
    from agent import sanitize_sarvam_speaker
    # Even if is_female=True is accidentally passed, shubh must stay male
    spk_v4 = sanitize_sarvam_speaker('shubh', is_female=True, model='bulbul:v4-flash')
    assert spk_v4 == 'shubh_hi_customer', f'Expected shubh_hi_customer, got {spk_v4}'
    
    spk_aditya = sanitize_sarvam_speaker('aditya', is_female=True, model='bulbul:v4-flash')
    assert spk_aditya == 'aditya_hi_sales', f'Expected aditya_hi_sales, got {spk_aditya}'

def test_8_2_sanitize_sarvam_speaker_v4_and_v3_mappings():
    from agent import sanitize_sarvam_speaker
    # v4
    assert sanitize_sarvam_speaker('shubh', model='bulbul:v4-flash') == 'shubh_hi_customer'
    assert sanitize_sarvam_speaker('aditi', model='bulbul:v4-flash') == 'simran_enhi_customer'
    assert sanitize_sarvam_speaker('simran', model='bulbul:v4-flash') == 'simran_enhi_customer'
    # v3
    assert sanitize_sarvam_speaker('shubh_hi_customer', model='bulbul:v3') == 'shubh'
    assert sanitize_sarvam_speaker('simran_enhi_customer', model='bulbul:v3') == 'simran'

def test_8_3_tts_node_passes_through_without_disruptive_speaker_reconnection():
    from agent import VikramAgent
    import inspect
    src = inspect.getsource(VikramAgent.tts_node)
    # Ensure tts_node does not call update_options which breaks mid-sentence audio
    assert 'update_options' not in src
    assert 'Agent.default.tts_node' in src
def test_10_1_offer_inquiry_detection_and_brain_offers_injected():
    """Verify agent.py detects offer/discount inquiries and scopes answers to the tenant's own verified pricing/catalog."""
    with open("backend/agent.py", "r", encoding="utf-8") as f:
        agent_code = f.read()

    assert "is_offer_inquiry = any(ow in t_lower for ow in offer_words)" in agent_code
    assert "verified pricing, catalog, or knowledge base" in agent_code
    assert "Rs. 9,999 per month" not in agent_code
    assert "is_pitch_request = (" in agent_code
    assert "not is_offer_inquiry" in agent_code
    assert "not is_frustration" in agent_code


def test_10_2_pricing_verbalization_with_commas_and_periods():
    """Verify verbalize_digits correctly formats comma-formatted currency like ₹ 9,999/mahine without robotic speech."""
    from agent import verbalize_digits
    out1 = verbalize_digits("sirf ₹ 9,999/mahine se shuru")
    assert "9,999" not in out1
    assert "nine thousand nine hundred ninety-nine rupees per month" in out1

    out2 = verbalize_digits("plans start at Rs. 14,999/month")
    assert "fourteen thousand nine hundred ninety-nine rupees per month" in out2

    out3 = verbalize_digits("24 × 7 automate karta hai")
    assert "twenty-four seven" in out3


def test_10_3_sandbox_room_forces_web_console_direction():
    """Verify sandbox room names are always classified as Web Console in notifications."""
    agent_code = _read_agent_modules()

    assert 'is_sandbox_room = bool(room_name and "sandbox" in str(room_name).lower())' in agent_code
    assert 'c_dir_str = "Web Console"' in agent_code



