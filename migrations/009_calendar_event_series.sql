SET LOCAL lock_timeout = '2s';

CREATE TABLE public.life_event_series (
    id uuid PRIMARY KEY,
    fingerprint varchar(64) NOT NULL,
    frequency varchar(8) NOT NULL CHECK (frequency IN ('daily', 'weekly', 'monthly')),
    timezone varchar(100) NOT NULL,
    occurrences integer NOT NULL CHECK (occurrences BETWEEN 2 AND 104)
);
CREATE TABLE public.life_event_occurrences (
    event_id integer PRIMARY KEY REFERENCES public.life_events(id) ON DELETE CASCADE,
    series_id uuid NOT NULL REFERENCES public.life_event_series(id),
    position integer NOT NULL CHECK (position BETWEEN 1 AND 104),
    UNIQUE (series_id, position)
);
ALTER TABLE public.life_event_series ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.life_event_occurrences ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.life_event_series, public.life_event_occurrences FROM PUBLIC;
DO $$
DECLARE client_role text;
BEGIN
    FOR client_role IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated', 'service_role') LOOP
        EXECUTE format('REVOKE ALL ON public.life_event_series, public.life_event_occurrences FROM %I', client_role);
    END LOOP;
END $$;

-- Preserve the existing least-privilege runtime on the isolated Preview.
DO $$
BEGIN
    IF (SELECT workspace FROM public.nexus_sync WHERE id=1) = '76ae99a8-04a3-41c3-aa37-6f973b0f9d86'::uuid THEN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='nexus_preview_app' AND NOT rolsuper AND NOT rolbypassrls) THEN
            RAISE EXCEPTION 'Expected isolated Preview runtime role';
        END IF;
        GRANT SELECT, INSERT ON public.life_event_series, public.life_event_occurrences TO nexus_preview_app;
        CREATE POLICY series_read ON public.life_event_series FOR SELECT TO nexus_preview_app USING (true);
        CREATE POLICY series_insert ON public.life_event_series FOR INSERT TO nexus_preview_app WITH CHECK (true);
        CREATE POLICY occurrences_read ON public.life_event_occurrences FOR SELECT TO nexus_preview_app USING (true);
        CREATE POLICY occurrences_insert ON public.life_event_occurrences FOR INSERT TO nexus_preview_app WITH CHECK (true);
    END IF;
END $$;
