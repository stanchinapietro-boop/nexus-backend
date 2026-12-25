-- Apple Health: distance, floors climbed and heart rate, with a token of their own.
SET LOCAL lock_timeout = '2s';
ALTER TABLE public.life_daily
    ADD COLUMN distance_meters integer CHECK (distance_meters BETWEEN 0 AND 300000),
    ADD COLUMN flights integer CHECK (flights BETWEEN 0 AND 2000),
    ADD COLUMN heart_rate integer CHECK (heart_rate BETWEEN 20 AND 250),
    ADD COLUMN heart_min integer CHECK (heart_min BETWEEN 20 AND 250),
    ADD COLUMN heart_max integer CHECK (heart_max BETWEEN 20 AND 250);
ALTER TABLE public.life_morning
    ADD COLUMN health_hash varchar(64),
    ADD COLUMN health_at timestamptz;
