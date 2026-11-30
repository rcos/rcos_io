-- SELECT-only role used by SQL Explorer (DATABASES["readonly"]). Runs on a fresh volume only.
CREATE ROLE rcos_readonly LOGIN PASSWORD 'rcos_readonly';
REVOKE TEMPORARY ON DATABASE rcos FROM PUBLIC;
GRANT CONNECT ON DATABASE rcos TO rcos_readonly;
GRANT USAGE ON SCHEMA public TO rcos_readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO rcos_readonly;
ALTER DEFAULT PRIVILEGES FOR ROLE rcos IN SCHEMA public GRANT SELECT ON TABLES TO rcos_readonly;
