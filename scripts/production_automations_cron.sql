-- Production only. Every five minutes the database asks the API to run what is due.
-- The token is generated here, kept in Supabase Vault, and the API only knows its hash.
CREATE EXTENSION IF NOT EXISTS pg_cron;
CREATE EXTENSION IF NOT EXISTS pg_net;
DO $$
DECLARE token text := encode(extensions.gen_random_bytes(32), 'hex');
BEGIN
    IF (SELECT workspace FROM public.nexus_sync WHERE id=1) = '76ae99a8-04a3-41c3-aa37-6f973b0f9d86'::uuid THEN
        RAISE EXCEPTION 'This is the Preview workspace';
    END IF;
    INSERT INTO public.life_morning(id) VALUES (1) ON CONFLICT (id) DO NOTHING;
    DELETE FROM vault.secrets WHERE name='nexus_cron_token';
    PERFORM vault.create_secret(token, 'nexus_cron_token', 'NEXUS scheduled automations');
    UPDATE public.life_morning SET cron_hash = encode(extensions.digest(token, 'sha256'), 'hex') WHERE id=1;
END $$;
SELECT cron.schedule('nexus-automations', '*/5 * * * *', $job$
    SELECT net.http_post(
        url := 'https://nexus-backend-l5cg.vercel.app/api/jobs/tick',
        headers := jsonb_build_object('Content-Type','application/json','Authorization','Bearer ' ||
            (SELECT decrypted_secret FROM vault.decrypted_secrets WHERE name='nexus_cron_token')),
        body := '{}'::jsonb, timeout_milliseconds := 60000)
$job$);
