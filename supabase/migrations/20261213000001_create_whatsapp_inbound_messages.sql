-- ============================================================================
-- Migration: 20261213000001_create_whatsapp_inbound_messages.sql
-- Purpose: Store inbound Meta WhatsApp Cloud API messages so both Vaakriti
--          (payment verification) and Sellbird (outreach replies) share them.
-- ============================================================================

-- Up Migration
CREATE TABLE IF NOT EXISTS public.whatsapp_inbound_messages (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    wamid TEXT UNIQUE,
    sender_phone TEXT NOT NULL,
    msg_type TEXT NOT NULL DEFAULT 'text',
    message_text TEXT NOT NULL DEFAULT '',
    is_payment_receipt BOOLEAN NOT NULL DEFAULT FALSE,
    raw_payload JSONB,
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_wa_inbound_received_at
    ON public.whatsapp_inbound_messages (received_at DESC);

CREATE INDEX IF NOT EXISTS idx_wa_inbound_sender_phone
    ON public.whatsapp_inbound_messages (sender_phone);

ALTER TABLE public.whatsapp_inbound_messages ENABLE ROW LEVEL SECURITY;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_policies
        WHERE schemaname = 'public'
          AND tablename = 'whatsapp_inbound_messages'
          AND policyname = 'service_role_full_access_wa_inbound'
    ) THEN
        CREATE POLICY service_role_full_access_wa_inbound
            ON public.whatsapp_inbound_messages
            FOR ALL
            TO service_role
            USING (true)
            WITH CHECK (true);
    END IF;
END $$;

-- Down Migration
-- DROP TABLE IF EXISTS public.whatsapp_inbound_messages;
