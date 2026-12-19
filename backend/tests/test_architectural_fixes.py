"""
Verification tests for the architectural, multi-tenant, billing, and appointment fixes.
"""
import os
import sys
import pytest
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))


class _MockResult:
    def __init__(self, data=None):
        self.data = data


class _MockTable:
    def __init__(self, rows_by_table, table_name):
        self.rows_by_table = rows_by_table
        self.table_name = table_name
        self._filters = []
        self._update_payload = None
        self._insert_payload = None
        self._single = False

    def select(self, *args, **kwargs):
        return self

    def insert(self, payload):
        self._insert_payload = payload
        return self

    def update(self, payload):
        self._update_payload = payload
        return self

    def eq(self, col, val):
        self._filters.append(("eq", col, val))
        return self

    def ilike(self, col, val):
        self._filters.append(("ilike", col, val))
        return self

    def or_(self, expr):
        return self

    def order(self, *args, **kwargs):
        return self

    def limit(self, n):
        return self

    def single(self):
        self._single = True
        return self

    def maybe_single(self):
        self._single = True
        return self

    def execute(self):
        rows = self.rows_by_table.setdefault(self.table_name, [])
        if self._insert_payload is not None:
            row = dict(self._insert_payload)
            row.setdefault("id", f"id_{len(rows)+1}")
            rows.append(row)
            return _MockResult([row])

        matched = []
        for r in rows:
            ok = True
            for op, col, val in self._filters:
                if op == "eq" and r.get(col) != val:
                    ok = False
                    break
                if op == "ilike" and str(val).strip("%").lower() not in str(r.get(col, "")).lower():
                    ok = False
                    break
            if ok:
                matched.append(r)

        if self._update_payload is not None:
            for r in matched:
                r.update(self._update_payload)
            return _MockResult(matched)

        if self._single:
            return _MockResult(matched[0] if matched else None)
        return _MockResult(matched)


class _MockSupabase:
    def __init__(self, initial=None):
        self.tables = initial or {}

    def table(self, name):
        return _MockTable(self.tables, name)


@pytest.mark.asyncio
async def test_cancel_appointment_slot_and_disambiguation():
    import agent
    mock_sb = _MockSupabase({
        "appointments": [
            {
                "id": "apt-1",
                "organization_id": "org-a",
                "contact_name": "Aman",
                "contact_phone": "9876543210",
                "scheduled_at": "2026-12-11T10:00:00Z",
                "status": "scheduled",
            },
            {
                "id": "apt-2",
                "organization_id": "org-a",
                "contact_name": "Aman",
                "contact_phone": "9876543210",
                "scheduled_at": "2026-12-12T15:00:00Z",
                "status": "scheduled",
            },
        ]
    })

    with patch.object(agent, "supabase_admin", mock_sb):
        tools = agent.create_appointment_tools(organization_id="org-a", user_id=None, agent_id="ag-1")
        tool_map = {t.info.name: t for t in tools}

        assert "cancel_appointment_slot" in tool_map

        # Without hint, multiple bookings should prompt for disambiguation rather than blindly cancelling
        multi_res = await tool_map["cancel_appointment_slot"](caller_name="Aman", phone_number="9876543210")
        assert "MULTIPLE_APPOINTMENTS_FOUND" in multi_res
        assert mock_sb.tables["appointments"][0]["status"] == "scheduled"
        assert mock_sb.tables["appointments"][1]["status"] == "scheduled"

        # With date hint, only the matching appointment is cancelled
        cancel_res = await tool_map["cancel_appointment_slot"](
            caller_name="Aman",
            phone_number="9876543210",
            scheduled_at_hint="2026-12-12",
            reason="Plan changed",
        )
        assert "APPOINTMENT CANCELLED" in cancel_res
        assert mock_sb.tables["appointments"][0]["status"] == "scheduled"
        assert mock_sb.tables["appointments"][1]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_usage_service_prepaid_wallet_debit_is_idempotent():
    from app.services.usage_service import UsageService

    mock_sb = _MockSupabase({
        "agents": [
            {"id": "ag-prepaid", "organization_id": "org-prepaid", "user_id": "u-1", "minutes_used": 0, "minutes_limit": 0}
        ],
        "wallets": [
            {"organization_id": "org-prepaid", "balance_paisa": 5000, "current_spend_paisa": 0, "spend_limit_paisa": 250000}
        ],
        "wallet_transactions": [],
        "system_configs": [],
        "profiles": [{"id": "u-1", "organization_id": "org-prepaid", "plan_tier": "growth", "paid_minutes_limit": 1000}],
    })

    svc = UsageService(mock_sb)
    await svc.increment_minutes("ag-prepaid", 90, call_id="room-xyz")  # 2 minutes -> 1200 paisa
    assert mock_sb.tables["wallets"][0]["balance_paisa"] == 3800
    assert len(mock_sb.tables["wallet_transactions"]) == 1

    # Calling again with the same call_id must NOT double-debit the wallet
    await svc.increment_minutes("ag-prepaid", 90, call_id="room-xyz")
    assert mock_sb.tables["wallets"][0]["balance_paisa"] == 3800
    assert len(mock_sb.tables["wallet_transactions"]) == 1


def test_agent_has_no_tenant_leak_or_hardcoded_pitch():
    agent_src = (REPO_ROOT / "backend" / "agent.py").read_text(encoding="utf-8")
    assert 'supabase_admin.table("organizations").select("id").limit(1)' not in agent_src
    assert "Raghav ji" not in agent_src
    assert "Rs. 9,999 per month" not in agent_src
    assert "import threading" in agent_src


def test_main_security_cors_and_debug_env():
    from fastapi.testclient import TestClient
    import main

    client = TestClient(main.app)
    resp = client.get("/api/debug-env")
    assert resp.status_code == 403

    main_src = (REPO_ROOT / "backend" / "main.py").read_text(encoding="utf-8")
    assert 'allow_origins=["*"]' not in main_src


def test_redis_state_distributed_room_lock():
    from app.services import redis_state

    room = "test-dist-room-123"
    redis_state.release_room_lock(room)
    assert redis_state.acquire_room_lock(room, ttl_seconds=60) is True
    # Second worker trying to acquire the same room lock must be blocked
    assert redis_state.acquire_room_lock(room, ttl_seconds=60) is False
    redis_state.release_room_lock(room)
    assert redis_state.acquire_room_lock(room, ttl_seconds=60) is True
    redis_state.release_room_lock(room)


@pytest.mark.asyncio
async def test_brain_schedule_includes_unavailable_and_directives():
    import agent
    mock_sb = _MockSupabase({
        "business_operations_catalog": [
            {
                "id": "cat-1",
                "organization_id": "org-b",
                "title": "Dr. Mehta OPD 2PM-4PM",
                "identifier_code": "OPD-1400",
                "category": "schedule",
                "status": "unavailable",
                "available_units": 0,
                "booking_slot_start": "14:00",
            }
        ]
    })

    with patch.object(agent, "supabase_admin", mock_sb):
        tools = agent.create_appointment_tools(organization_id="org-b", user_id=None, agent_id="ag-2")
        tool_map = {t.info.name: t for t in tools}
        res = await tool_map["query_live_inventory"](category="schedule", query="OPD")
        assert "Dr. Mehta OPD 2PM-4PM" in res
        assert "unavailable" in res.lower()

    worker_src = (REPO_ROOT / "backend" / "worker.py").read_text(encoding="utf-8")
    assert '.eq("status", "available")' not in worker_src
    assert "MANDATORY BRAIN CHECK" in worker_src
