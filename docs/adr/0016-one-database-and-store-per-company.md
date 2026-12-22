# 0016. One Postgres database and one OpenFGA store per demo company

- Status: Accepted by delegation on 2026-12-23, owner review outstanding
- Date: 2026-12-23
- Related: [0002](0002-postgres-pgvector-hnsw.md), [0004](0004-openfga-rebac.md),
  [the companies plan](../plans/companies.md)

## Context
`nkrag demo` now holds several companies, one folder each. No answer, citation, board, check or token of one company may
reach another. The tables, the OpenFGA model and every query were written for one company, and the same user id or file
path can appear in two of them. A company's stored data must also be removable on its own.

## Decision
Each company gets its own Postgres database (`<namespace>_co_<slug>`) and its own OpenFGA store
(`<namespace>-company-<slug>`), and the server picks both from the URL path (`/c/<slug>/`). Each open company is its own
`create_app()` with its own connection pool, and tokens carry the company and its store id in the audience. No company id
is added to a table, tuple or query, so there is no filter to forget. The embedder and the LLM client are shared. This
covers the local demo only: `nkrag serve` still serves one company.

## Alternatives considered
- **A tenant column with Postgres row-level security.** One database and one migration run. It lost because every table,
  unique key and job row would need the tenant, each pooled connection would have to set it, a table owner bypasses the
  policies unless they are forced, and the vector index would mix companies, so each search would also filter by tenant.
  A mistake in any of these can show one company's text to another.
- **One OpenFGA store with an `organisation` type.** OpenFGA's documentation describes one shared store for multi-tenant
  SaaS ([use case](https://openfga.dev/docs/use-cases/multi-tenant-saas)), and it is the way to go when users belong to
  several organisations or share between them. It lost here because `authz/model.fga` and every object and subject id
  would have to carry the organisation, one wrong tuple could cross companies, and deleting a company would mean finding
  and deleting its tuples instead of one store. Demo companies share nothing.

## Consequences
- Isolation does not depend on query code, and deleting a company is one store and one database.
- Every open company holds up to 6 database connections and is not closed until it is deleted, its folder is gone or the
  demo stops. A default Postgres (100 connections) runs out somewhere above a dozen open companies.
- Opening a company creates the database if needed, runs the migrations and uploads the authorization model. The database
  role needs the right to create and drop databases.
- A schema change has to reach every company's database. It does so when the company is next opened.
- The store and database are found by the slug, so a different folder that gets the same name takes over what is stored
  under it until the data is deleted: loading removes stored documents that differ, but tokens and revocations carry over
  ([THREAT_MODEL](../THREAT_MODEL.md)).

Switch to a shared database and store when any of these is true: the product rather than the demo serves more than one
company; one person has to search or share across companies; there are more companies open at once than the server's
connections allow; or the database is hosted where the application may not create databases.
