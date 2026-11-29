-- Persist Slack event claims so retries and concurrent Render instances
-- cannot dispatch the same event more than once. Execute manually.
CREATE TABLE IF NOT EXISTS public.slack_event_receipts (
    event_key text PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE public.slack_event_receipts ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.slack_event_receipts FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT ON public.slack_event_receipts TO service_role;
