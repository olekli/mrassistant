\getenv app_password HYDRA
BEGIN;
SELECT format('CREATE ROLE mra_issuer LOGIN PASSWORD %L', :'app_password')
 WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname='mra_issuer') \gexec
REVOKE ALL ON DATABASE hydra FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT CONNECT, CREATE ON DATABASE hydra TO mra_issuer;
GRANT CREATE, USAGE ON SCHEMA public TO mra_issuer;
COMMIT;
