-- Runs once when the Postgres volume is first created.
-- coldproof_owner (superuser from POSTGRES_USER) runs migrations.
-- coldproof_app is what the running service uses: it gets no UPDATE/DELETE on
-- append-only tables (audit_log, readings) — see migrations/003_grants.sql (rule 20).
CREATE ROLE coldproof_app LOGIN PASSWORD 'app_dev_pw';
CREATE DATABASE coldproof_test OWNER coldproof_owner;
