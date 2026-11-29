-- Project A durable manual Confluence sync jobs.
-- Execute manually in Supabase SQL Editor; this file is not applied by the app.

CREATE TABLE IF NOT EXISTS public.sync_jobs (
    sync_job_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    request_key text NOT NULL,
    requested_spaces text[] NOT NULL,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued','running','paused','completed','partial','failed')),
    stage text NOT NULL DEFAULT 'queued',
    progress jsonb NOT NULL DEFAULT '{}'::jsonb,
    slack_channel_id text,
    slack_thread_ts text,
    slack_progress_ts text,
    lease_token uuid,
    lease_expires_at timestamptz,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    last_error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    finished_at timestamptz
);

CREATE UNIQUE INDEX IF NOT EXISTS sync_jobs_one_active_request_idx
    ON public.sync_jobs(request_key)
    WHERE status IN ('queued','running','paused');
CREATE INDEX IF NOT EXISTS sync_jobs_claimable_idx
    ON public.sync_jobs(status, next_attempt_at, created_at);
CREATE INDEX IF NOT EXISTS sync_jobs_expired_lease_idx
    ON public.sync_jobs(lease_expires_at) WHERE status='running';

CREATE TABLE IF NOT EXISTS public.sync_worker_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    lease_token uuid,
    lease_expires_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO public.sync_worker_state(singleton) VALUES(true)
ON CONFLICT(singleton) DO NOTHING;

ALTER TABLE public.sync_runs
    ADD COLUMN IF NOT EXISTS sync_job_id uuid REFERENCES public.sync_jobs(sync_job_id);
CREATE INDEX IF NOT EXISTS sync_runs_job_idx ON public.sync_runs(sync_job_id)
    WHERE sync_job_id IS NOT NULL;

ALTER TABLE public.knowledge_sources
    ADD COLUMN IF NOT EXISTS last_page_count integer,
    ADD COLUMN IF NOT EXISTS last_complete_listing_at timestamptz,
    ADD COLUMN IF NOT EXISTS latest_listing_complete boolean,
    ADD COLUMN IF NOT EXISTS latest_listing_error text;

ALTER TABLE public.sync_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.sync_worker_state ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.sync_jobs, public.sync_worker_state FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.sync_jobs, public.sync_worker_state TO service_role;
