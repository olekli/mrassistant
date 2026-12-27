-- Freeze the worker's inclusive UTC classification date alongside the
-- initial remote UID boundary. The first adapter inventory supplies it.
ALTER TABLE pilot.live ADD COLUMN classify_from date;
