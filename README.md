# RCOS IO

RCOS IO is the latest iteration of an admin and member portal for the Rensselaer Center for Open Source. It was created by Coordinators in 2022 and will be maintained by alumnus Frank Matranga until at least 2028, solving the issue of loss of experience as student leadership comes and goes.

## Motivation

RCOS has to handle the data of typically 350+ students each semester. Data includes enrolled students, external organizations and their users, projects, semester enrollments, meetings, mentors, small groups, etc. Most of the operations are straightforward CRUD operations (Create Read Update Destroy) and the data does not often change. As a result, a traditional web application using a relational database is a good choice. Django was chosen because it is batteries-included and opinionated, and Python is a very well-known and accessible language to develop and deploy. Currently the site, database, and cache are hosted at the cost of a few dollars a month on [Railway](https://railway.app).

## Stack

- Python [Django](https://www.djangoproject.com/) backend
- Plain old HTML frontend using
    - [Bulma CSS library](https://bulma.io/documentation/)
- [PostgreSQL](https://www.postgresql.org/) database
- [Redis](https://redis.io/) cache

## Local Development

### Requirements

- \>= Python 3.12
- [uv](https://docs.astral.sh/uv/getting-started/installation/)
- Docker
- make

### Setup

1. Clone repository
2. `docker compose -f dev-docker-compose.yml up -d`
    - Spins up Postgres and Redis locally
2. Run setup script with `make setup`


### Running

1. `make dev` or `uv run ./manage.py runserver`
2. Navigate to http://127.0.0.1:8000/auth/login/ and enter the email of your superuser (admin@example.com) and choose "Login (admin)"

### Read-only database role (SQL Explorer)

The admin SQL panel at `/admin/explorer/` connects as a separate SELECT-only role (`READONLY_PGUSER` / `READONLY_PGPASSWORD`). A fresh local Docker volume creates it automatically (`docker/postgres-init/`). For an existing local database, or for staging/production, run this once as the app's DB owner, replacing `<db>`, `<app_role>` and the password:

```sql
CREATE ROLE rcos_readonly LOGIN PASSWORD '<password>';
REVOKE TEMPORARY ON DATABASE <db> FROM PUBLIC;
GRANT CONNECT ON DATABASE <db> TO rcos_readonly;
GRANT USAGE ON SCHEMA public TO rcos_readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO rcos_readonly;
ALTER DEFAULT PRIVILEGES FOR ROLE <app_role> IN SCHEMA public GRANT SELECT ON TABLES TO rcos_readonly;
```

Then set `READONLY_PGUSER` and `READONLY_PGPASSWORD` on the app (and Celery) service **before deploying**: settings read them at startup and the app won't boot without them.

## Deploying to Production

Railway deploys `main` to production automatically. Every push or merge to `main` goes live, so only merge changes that are ready to ship.

## Updating Dependencies

We use [MEND Renovate](https://www.mend.io/renovate/) to automatically open dependency update PRs.

# Architecture Diagrams

(Best viewed on GitHub)

```mermaid
C4Context
      title System Context diagram for RCOS IO

      Person(userA, "RCOS Student", "RPI students participating in RCOS.")
      Person(userB, "RCOS Coordinator/Faculty Advisor", "Administrators of RCOS.")
      Person(userEx, "External User/Organization", "Non-RPI affiliated persons/organizations who pitch and lead projects externally.")

      System(RCOSIOSystem, "RCOS IO System", "Allows users and administrators to manage their RCOS data.")

      System_Ext(DiscordSystem, "Discord", "Provides communication platform for RCOS users and provides an API for account linking and automation.")
      System_Ext(GitHubSystem, "GitHub", "Stores git repositories of RCOS users' projects and provides an API for account linking and data fetching.")

      BiRel(userA, RCOSIOSystem, "Uses")
      BiRel(userB, RCOSIOSystem, "Uses")
      BiRel(userEx, RCOSIOSystem, "Uses")
      BiRel(RCOSIOSystem, DiscordSystem, "Interacts with")
      BiRel(RCOSIOSystem, GitHubSystem, "Interacts with")
```


```mermaid
C4Container
    title Container diagram for RCOS IO System

    Person(userA, "RCOS Student", "RPI students participating in RCOS.")
    Person(userB, "RCOS Coordinator/Faculty Advisor", "Administrators of RCOS.")
    Person(userEx, "External User/Organization", "Non-RPI affiliated persons/organizations who pitch and lead projects externally.")

    System_Ext(DiscordSystem, "Discord", "Provides communication platform for RCOS users and provides an API for account linking and automation.")
    System_Ext(GitHubSystem, "GitHub", "Stores git repositories of RCOS users' projects and provides an API for account linking and data fetching.")

    Container_Boundary(c1, "RCOS IO") {
        Container(web_app, "Web Application", "Python, Django", "Delivers the static content and the Internet banking SPA")
        ContainerDb(database, "Postgres", "SQL Database", "Stores RCOS-related data including users, projects, meetings, small groups, etc..")
        ContainerDb(cache, "Redis", "Cache", "Caches data to speedup expensive queries.")
        Container_Ext(email, "Mailjet", "Email API", "Delivers the static content and the Internet banking SPA")
        Container_Ext(sentry, "Sentry", "Error Tracking", "Logs and tracks errors.")
    }

    Rel(userA, web_app, "Uses", "HTTPS")
    Rel(userB, web_app, "Uses", "HTTPS")
    Rel(userEx, web_app, "Uses", "HTTPS")
    BiRel(web_app, database, "Reads from/writes to")
    BiRel(web_app, cache, "Reads from/writes to")
    Rel(web_app, sentry, "Logs errors to")
    BiRel(web_app, email, "Sends emails to users via")
    Rel(web_app, DiscordSystem, "Sends messages/links accounts/adds users to server")
    Rel(web_app, GitHubSystem, "Fetches project repository data/links accounts")
```
