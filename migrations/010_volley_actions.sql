-- Independent of Calendar 009. Existing aggregate samples retain their schema.
SET LOCAL lock_timeout = '2s';
CREATE TABLE public.volley_actions (
    id uuid PRIMARY KEY,
    workout_id integer NOT NULL REFERENCES public.life_workouts(id) ON DELETE CASCADE,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    skill varchar(12) NOT NULL CHECK (skill IN ('serve','receive','attack','block','dig','set')),
    outcome varchar(12) NOT NULL CHECK (outcome IN ('success','point','perfect','neutral','error','blocked')),
    player_role varchar(12) NOT NULL CHECK (player_role IN ('setter','opposite','middle','outside','libero','other')),
    x integer NOT NULL CHECK (x BETWEEN 0 AND 199),
    y integer NOT NULL CHECK (y BETWEEN 0 AND 99),
    set_number integer CHECK (set_number BETWEEN 1 AND 99),
    rotation integer CHECK (rotation BETWEEN 1 AND 6),
    speed_kmh integer CHECK (skill = 'serve' AND speed_kmh BETWEEN 1 AND 300 OR speed_kmh IS NULL),
    rally varchar(12) CHECK (rally IN ('receive_win','receive_loss','serve_win','serve_loss')),
    CHECK (outcome <> 'perfect' OR skill = 'receive'),
    CHECK (outcome <> 'blocked' OR skill = 'attack'),
    CHECK (rally IS NULL OR outcome <> 'point' OR rally IN ('receive_win','serve_win')),
    CHECK (rally IS NULL OR outcome NOT IN ('error','blocked') OR rally IN ('receive_loss','serve_loss')),
    CHECK (rally IS NULL OR skill <> 'serve' OR rally IN ('serve_win','serve_loss')),
    CHECK (rally IS NULL OR skill <> 'receive' OR rally IN ('receive_win','receive_loss'))
);
CREATE INDEX volley_actions_workout_idx ON public.volley_actions(workout_id, recorded_at, id);
CREATE TRIGGER nexus_revision AFTER INSERT OR UPDATE OR DELETE ON public.volley_actions
    FOR EACH ROW EXECUTE FUNCTION public.nexus_mark_changed();
ALTER TABLE public.volley_actions ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.volley_actions FROM PUBLIC;
DO $$
DECLARE client_role text;
BEGIN
    FOR client_role IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated', 'service_role') LOOP
        EXECUTE format('REVOKE ALL ON public.volley_actions FROM %I', client_role);
    END LOOP;

    -- Same isolated workspace and dedicated runtime as 009.
    IF (SELECT workspace FROM public.nexus_sync WHERE id=1) = '76ae99a8-04a3-41c3-aa37-6f973b0f9d86'::uuid THEN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='nexus_preview_app' AND NOT rolsuper AND NOT rolbypassrls) THEN
            RAISE EXCEPTION 'Expected isolated Preview runtime role';
        END IF;
        GRANT SELECT, INSERT ON public.volley_actions TO nexus_preview_app;
        CREATE POLICY actions_read ON public.volley_actions FOR SELECT TO nexus_preview_app USING (true);
        CREATE POLICY actions_insert ON public.volley_actions FOR INSERT TO nexus_preview_app WITH CHECK (true);
    END IF;
END $$;
