-- Runs once, on first start of an empty data volume.
-- The application database (nkrag) is created by POSTGRES_DB; OpenFGA gets its own database.
CREATE DATABASE openfga;
\connect nkrag
CREATE EXTENSION IF NOT EXISTS vector;
