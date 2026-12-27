\getenv owner_password MIGRATOR
\getenv runtime_password RUNTIME
BEGIN;
SELECT format('CREATE ROLE pilot_owner LOGIN PASSWORD %L', :'owner_password')
 WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname='pilot_owner') \gexec
SELECT format('CREATE ROLE pilot_runtime LOGIN PASSWORD %L', :'runtime_password')
 WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname='pilot_runtime') \gexec
REVOKE ALL ON DATABASE mrassistant_prototype_live FROM PUBLIC;
GRANT CONNECT ON DATABASE mrassistant_prototype_live TO pilot_owner,pilot_runtime;
GRANT CREATE ON DATABASE mrassistant_prototype_live TO pilot_owner;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
CREATE SCHEMA IF NOT EXISTS pilot AUTHORIZATION pilot_owner;
GRANT USAGE ON SCHEMA pilot TO pilot_runtime;
ALTER DEFAULT PRIVILEGES FOR ROLE pilot_owner IN SCHEMA pilot
 REVOKE SELECT,INSERT,UPDATE,DELETE ON TABLES FROM pilot_runtime;
ALTER DEFAULT PRIVILEGES FOR ROLE pilot_owner IN SCHEMA pilot
 REVOKE USAGE ON SEQUENCES FROM pilot_runtime;
COMMIT;
