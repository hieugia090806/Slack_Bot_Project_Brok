-- BROK persistent embedding queue and conditional hourly Render wake-up.
-- Run manually in Supabase SQL Editor. This script creates only the new
-- scheduler/queue objects; it does not alter the existing RAG tables.
-- Prerequisite: existing public.knowledge_sources(source_id) schema.

-- SECTION 1: extensions and durable queue state
CREATE EXTENSION IF NOT EXISTS pg_cron WITH SCHEMA pg_catalog;
CREATE EXTENSION IF NOT EXISTS pg_net WITH SCHEMA extensions;
CREATE EXTENSION IF NOT EXISTS supabase_vault WITH SCHEMA vault;

CREATE TABLE IF NOT EXISTS public.embedding_jobs (
    job_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source_id uuid NOT NULL REFERENCES public.knowledge_sources(source_id) ON DELETE CASCADE,
    external_doc_id text NOT NULL,
    payload jsonb NOT NULL,
    status text NOT NULL DEFAULT 'pending_embedding'
        CHECK (status IN ('pending_embedding','embedding','indexed','partial','failed')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    lease_until timestamptz,
    lease_token uuid,
    last_error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_id, external_doc_id)
);
CREATE INDEX IF NOT EXISTS embedding_jobs_eligible_idx
    ON public.embedding_jobs(status, next_attempt_at, created_at);
CREATE INDEX IF NOT EXISTS embedding_jobs_lease_idx
    ON public.embedding_jobs(lease_until) WHERE status='embedding';
ALTER TABLE public.embedding_jobs ADD COLUMN IF NOT EXISTS lease_token uuid;

CREATE TABLE IF NOT EXISTS public.embedding_worker_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    global_next_eligible_at timestamptz NOT NULL DEFAULT '-infinity',
    lease_until timestamptz,
    lease_token uuid,
    last_wake_requested_at timestamptz,
    last_worker_started_at timestamptz,
    last_worker_status text NOT NULL DEFAULT 'idle',
    updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO public.embedding_worker_state(singleton) VALUES (true)
ON CONFLICT (singleton) DO NOTHING;
ALTER TABLE public.embedding_worker_state ADD COLUMN IF NOT EXISTS lease_token uuid;

CREATE TABLE IF NOT EXISTS public.embedding_worker_requests (
    request_id bigint PRIMARY KEY,
    requested_at timestamptz NOT NULL DEFAULT now(),
    http_status integer,
    response_body text,
    error_message text,
    timed_out boolean,
    completed_at timestamptz
);
CREATE INDEX IF NOT EXISTS embedding_worker_requests_recent_idx
    ON public.embedding_worker_requests(requested_at DESC);
ALTER TABLE public.embedding_worker_requests ADD COLUMN IF NOT EXISTS timed_out boolean;

ALTER TABLE public.embedding_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.embedding_worker_state ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.embedding_worker_requests ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.embedding_jobs, public.embedding_worker_state, public.embedding_worker_requests FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.embedding_jobs, public.embedding_worker_state, public.embedding_worker_requests TO service_role;

-- SECTION 2: store placeholders in Vault (replace before executing).
-- Use a Render HTTPS base URL (no trailing slash) and a random, dedicated
-- EMBEDDING_WORKER_SECRET value. Never use a Slack signing or Supabase key.
-- These are intentionally non-secret placeholders; replace both string values.
DO $$
BEGIN
    IF '<RENDER_HTTPS_BASE_URL>' LIKE '<%' OR '<EMBEDDING_WORKER_SECRET>' LIKE '<%' THEN
        RAISE EXCEPTION 'Replace both Vault placeholders before running this section';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM vault.secrets WHERE name='brok_embedding_render_url') THEN
        PERFORM vault.create_secret('<RENDER_HTTPS_BASE_URL>', 'brok_embedding_render_url', 'Brok Render service base URL');
    ELSE
        PERFORM vault.update_secret((SELECT id FROM vault.secrets WHERE name='brok_embedding_render_url' LIMIT 1), '<RENDER_HTTPS_BASE_URL>', 'brok_embedding_render_url', 'Brok Render service base URL');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM vault.secrets WHERE name='brok_embedding_worker_secret') THEN
        PERFORM vault.create_secret('<EMBEDDING_WORKER_SECRET>', 'brok_embedding_worker_secret', 'Brok internal embedding worker secret');
    ELSE
        PERFORM vault.update_secret((SELECT id FROM vault.secrets WHERE name='brok_embedding_worker_secret' LIMIT 1), '<EMBEDDING_WORKER_SECRET>', 'brok_embedding_worker_secret', 'Brok internal embedding worker secret');
    END IF;
END $$;

-- SECTION 3: scheduler function. It sends HTTP only when every eligibility
-- condition is true. The database job runs hourly; HTTP is never a keep-alive.
CREATE OR REPLACE FUNCTION public.brok_wake_embedding_worker()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, vault, net
AS $$
DECLARE
    v_url text;
    v_secret text;
    v_request_id bigint;
    v_pg_net_max_timeout integer;
    v_http_timeout integer;
    v_has_timed_out boolean;
BEGIN
    -- Refresh completed pg_net responses for audit visibility.
    SELECT EXISTS (
        SELECT 1 FROM pg_attribute
         WHERE attrelid='net._http_response'::regclass AND attname='timed_out' AND NOT attisdropped
    ) INTO v_has_timed_out;
    IF v_has_timed_out THEN
        EXECUTE $sql$
            UPDATE public.embedding_worker_requests q
               SET http_status=r.status_code,response_body=left(r.content,4000),
                   error_message=r.error_msg,timed_out=r.timed_out,completed_at=COALESCE(r.created,now())
              FROM net._http_response r WHERE r.id=q.request_id AND q.completed_at IS NULL
        $sql$;
    ELSE
        UPDATE public.embedding_worker_requests q
           SET http_status=r.status_code,response_body=left(r.content,4000),
               error_message=r.error_msg,completed_at=COALESCE(r.created,now())
          FROM net._http_response r WHERE r.id=q.request_id AND q.completed_at IS NULL;
    END IF;

    -- Serialize cron invocations and reserve one wake attempt before HTTP.
    PERFORM 1 FROM public.embedding_worker_state WHERE singleton=true FOR UPDATE;
    IF NOT FOUND THEN RETURN; END IF;
    IF EXISTS (
        SELECT 1 FROM public.embedding_worker_state
         WHERE singleton=true
           AND (global_next_eligible_at > now()
             OR (lease_until IS NOT NULL AND lease_until > now())
             OR EXISTS (
                 SELECT 1 FROM public.embedding_worker_requests q
                  WHERE q.completed_at IS NULL AND q.requested_at > now()-interval '15 minutes'
             ))
    ) THEN RETURN; END IF;
    IF NOT EXISTS (
        SELECT 1 FROM public.embedding_jobs
         WHERE status IN ('pending_embedding','partial','failed','embedding')
           AND next_attempt_at <= now()
           AND (lease_until IS NULL OR lease_until <= now())
    ) THEN RETURN; END IF;

    SELECT decrypted_secret INTO v_url FROM vault.decrypted_secrets WHERE name='brok_embedding_render_url';
    SELECT decrypted_secret INTO v_secret FROM vault.decrypted_secrets WHERE name='brok_embedding_worker_secret';
    IF COALESCE(v_url,'')='' OR COALESCE(v_secret,'')='' THEN
        RAISE WARNING 'Brok worker Vault secrets are unavailable; no HTTP request sent';
        RETURN;
    END IF;
    -- pg_net upstream documents pg_net.max_timeout_ms (600000 ms default).
    -- Respect a lower value configured by this Supabase project and cap our
    -- wake request at two minutes; the worker continues after HTTP acceptance.
    v_pg_net_max_timeout := NULLIF(current_setting('pg_net.max_timeout_ms', true), '')::integer;
    v_http_timeout := LEAST(120000, COALESCE(v_pg_net_max_timeout, 600000));
    v_request_id := net.http_post(
        url := rtrim(v_url, '/') || '/internal/embedding-worker/tick',
        body := '{}'::jsonb,
        headers := jsonb_build_object('Content-Type','application/json','X-Embedding-Worker-Secret',v_secret),
        timeout_milliseconds := v_http_timeout
    );
    INSERT INTO public.embedding_worker_requests(request_id) VALUES (v_request_id);
    UPDATE public.embedding_worker_state
       SET last_wake_requested_at=now(), updated_at=now()
     WHERE singleton=true;
END;
$$;
REVOKE ALL ON FUNCTION public.brok_wake_embedding_worker() FROM PUBLIC, anon, authenticated;

-- Replace any prior job with this exact name, then install one hourly job.
DO $$
DECLARE v_job_id bigint;
BEGIN
    FOR v_job_id IN SELECT jobid FROM cron.job WHERE jobname='brok-embedding-hourly' LOOP
        PERFORM cron.unschedule(v_job_id);
    END LOOP;
    PERFORM cron.schedule('brok-embedding-hourly', '0 * * * *', 'SELECT public.brok_wake_embedding_worker()');
END $$;

-- SECTION 4: verification queries (run after setup and after worker activity).
-- Queue counts and eligible jobs:
SELECT status, count(*) AS jobs, min(next_attempt_at) AS next_eligible
FROM public.embedding_jobs GROUP BY status ORDER BY status;
SELECT job_id, source_id, external_doc_id, status, attempts, next_attempt_at, lease_until, last_error
FROM public.embedding_jobs ORDER BY created_at LIMIT 50;
-- Scheduler installation and latest cron executions:
SELECT jobid, jobname, schedule, command, active FROM cron.job WHERE jobname='brok-embedding-hourly';
SELECT jobid, status, return_message, start_time, end_time
FROM cron.job_run_details
WHERE jobid=(SELECT jobid FROM cron.job WHERE jobname='brok-embedding-hourly' LIMIT 1)
ORDER BY start_time DESC LIMIT 20;
-- Durable worker / quota / lease state:
SELECT * FROM public.embedding_worker_state WHERE singleton=true;
-- Wake attempts and asynchronous pg_net outcomes:
SELECT q.request_id, q.requested_at, q.http_status, q.completed_at, q.error_message,
       left(q.response_body, 500) AS response_body
FROM public.embedding_worker_requests q ORDER BY requested_at DESC LIMIT 50;
SELECT id, status_code, error_msg, created
FROM net._http_response ORDER BY created DESC LIMIT 50;
-- Installed pg_net request timeout ceiling (must be at least 120000 ms for the
-- configured two-minute maximum; otherwise the function automatically uses
-- the lower installed limit and the next hourly invocation provides recovery).
SELECT current_setting('pg_net.max_timeout_ms', true) AS pg_net_max_timeout_ms;
SELECT extversion AS pg_net_version FROM pg_extension WHERE extname='pg_net';

-- SECTION 5: rollback / unschedule (run only when intentionally disabling).
-- This stops future scheduler calls but preserves pending queue data:
-- SELECT cron.unschedule(jobid) FROM cron.job WHERE jobname='brok-embedding-hourly';
-- To remove scheduler objects after disabling (queue rows are deleted only if
-- you explicitly run the optional final line):
-- DROP FUNCTION IF EXISTS public.brok_wake_embedding_worker();
-- DROP TABLE IF EXISTS public.embedding_worker_requests;
-- DROP TABLE IF EXISTS public.embedding_worker_state;
-- DROP TABLE IF EXISTS public.embedding_jobs; -- OPTIONAL: permanently deletes deferred work
