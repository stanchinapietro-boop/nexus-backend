-- Production only. Run as postgres after the migrations. Safe to repeat. The role comes first:
--   CREATE ROLE nexus_app LOGIN NOINHERIT PASSWORD '<SCRAM-SHA-256 verifier>';
-- Browsers never use this role: anon and authenticated keep no access to any table.
DO $$
DECLARE item record;
BEGIN
    IF (SELECT workspace FROM public.nexus_sync WHERE id=1) = '76ae99a8-04a3-41c3-aa37-6f973b0f9d86'::uuid THEN
        RAISE EXCEPTION 'This is the Preview workspace';
    END IF;
    GRANT USAGE ON SCHEMA public TO nexus_app;
    FOR item IN SELECT relname FROM pg_class WHERE relnamespace='public'::regnamespace AND relkind='r' AND relname <> 'nexus_core_migrations' LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', item.relname);
        EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON public.%I TO nexus_app', item.relname);
        EXECUTE format('DROP POLICY IF EXISTS runtime ON public.%I', item.relname);
        EXECUTE format('CREATE POLICY runtime ON public.%I TO nexus_app USING (true) WITH CHECK (true)', item.relname);
    END LOOP;
    GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO nexus_app;
END $$;
