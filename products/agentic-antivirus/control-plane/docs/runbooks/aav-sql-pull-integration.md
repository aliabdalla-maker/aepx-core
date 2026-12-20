# Runbook: provisioning a SQL pull integration (BANDIT-16)

Audience: whoever configures a `protocol: "sql"` integration in AAV (operator / tenant admin) and
whoever administers the source PostgreSQL database being polled (often a different person). AAV's
own code (`app/sql_security.py`, `app/transports.py::poll_sql`) enforces what it can from the
application side -- it structurally validates `config.query`, pins `search_path` to
`config.allowed_schemas`, and refuses to poll if the connected role carries any superuser-equivalent
attribute or role membership. None of that is a substitute for the database credential itself being
provisioned correctly: a role with broad GRANTs is one query away from exposing more than intended
no matter what the application checks. This runbook is the other half of BANDIT-16 -- the part that
has to happen on the database, by someone with the authority to run `CREATE ROLE` and `GRANT`.

## 1. Create a dedicated role -- never reuse an existing one

Each SQL pull integration should get its own PostgreSQL role, used for nothing else. Do not point a
SQL pull integration at:

- the database's superuser or any application/admin role used elsewhere,
- a role shared across more than one integration or more than one tenant,
- a role that is a member of any other role you have not separately audited (see step 4 --
  `assert_safe_role` checks this, but it is much easier to get right at creation time than to
  discover later).

```sql
CREATE ROLE aav_pull_<integration_name> LOGIN
    NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
    CONNECTION LIMIT 5
    PASSWORD '<generate a long random password; store it only in AAV's integration secret, never in a shell history or a shared doc>';
```

`CONNECTION LIMIT` is optional but recommended: a pull integration polls on a fixed interval and
never needs more than a handful of concurrent connections, so capping it bounds the damage a
misbehaving or compromised integration config can do to the source database's connection pool.

## 2. Grant exactly the schema(s) and table(s) this integration needs

Grant `CONNECT` on the specific database, `USAGE` on each schema this integration's query reads
from, and `SELECT` on each specific table or view -- never on the whole schema, and never on
`ALL TABLES IN SCHEMA` unless every table in that schema is genuinely meant to be readable by this
integration.

```sql
GRANT CONNECT ON DATABASE <source_db> TO aav_pull_<integration_name>;
GRANT USAGE ON SCHEMA <schema> TO aav_pull_<integration_name>;
GRANT SELECT ON <schema>.<table> TO aav_pull_<integration_name>;
-- Repeat the last two lines for each additional schema/table this integration's query reads.
```

Then, in the AAV integration config, set `allowed_schemas` to exactly the schema name(s) you just
granted `USAGE` on:

```json
{"protocol": "sql", "config": {"query": "SELECT ... FROM <table> WHERE ... > %(cursor)s", "allowed_schemas": ["<schema>"]}}
```

`allowed_schemas` does two things, both load-bearing:

1. `app.sql_security.validate_read_only_query` rejects any *qualified* reference in `config.query`
   to a schema not on this list (e.g. `other_schema.events`), independent of what the role's own
   grants allow.
2. `app.sql_security.pin_search_path` additionally `SET LOCAL search_path`s the polling transaction
   to exactly this list, so an *unqualified* reference (`FROM events`, the common case) cannot
   resolve against a same-named table in some other schema the role happens to also have `SELECT`
   on -- this is the layer that protects you even if the role is ever (against the advice in step 1)
   granted broader access than this one integration needs. Do not configure a SQL pull integration
   without `allowed_schemas` unless the query only ever uses fully-qualified table references.

If you genuinely cannot avoid granting this role access to more than one schema (for example, a
shared lookup table alongside the integration's own event table), list every schema the query
legitimately needs in `allowed_schemas` -- do not leave it unset as a workaround, since that disables
both protections above for every unqualified reference in the query.

## 3. Row-level security (RLS) -- when the source table is itself multi-tenant

If `<schema>.<table>` holds rows for more than one of your own tenants or customers and a single SQL
pull integration should only ever see one tenant's rows, `GRANT SELECT` alone is not enough: it
controls access to the table, not to a subset of its rows. Enable RLS and add a policy scoped to
this role:

```sql
ALTER TABLE <schema>.<table> ENABLE ROW LEVEL SECURITY;
CREATE POLICY aav_pull_<integration_name>_tenant_scope ON <schema>.<table>
    FOR SELECT TO aav_pull_<integration_name>
    USING (tenant_id = '<this integration''s tenant identifier>');
```

Without this, a correctly-scoped `allowed_schemas`/`GRANT` still lets the role read every row in the
table, including other tenants' rows, if `config.query` has no (or an incorrect) `WHERE tenant_id = ...`
clause -- `config.query` is operator-authored and `app.sql_security` only checks its *shape*, not
whether its `WHERE` clause is correct, so RLS is the only layer that holds even if the query itself
has a mistake.

## 4. Verify the role before (and after) using it

Before putting the role's credential into AAV, connect as it and confirm `assert_safe_role` would
accept it -- there is no need to run Python for this; the same checks translated to plain SQL:

```sql
SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls
FROM pg_roles WHERE rolname = current_user;                              -- all must be false

SELECT rolname FROM pg_roles r
WHERE (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls)
  AND r.rolname <> current_user
  AND pg_has_role(current_user, r.oid, 'MEMBER');                        -- must return no rows

SELECT rolname FROM unnest(ARRAY['pg_read_server_files', 'pg_write_server_files',
       'pg_execute_server_program', 'pg_read_all_data', 'pg_write_all_data',
       'pg_signal_backend']) AS t(rolname)
WHERE pg_has_role(current_user, rolname, 'MEMBER');                      -- must return no rows
```

AAV also runs these checks itself on every poll (`app.sql_security.assert_safe_role`) and fails the
poll loudly if they do not hold -- treat a poll failing with "must be least-privilege" as the role's
provisioning having drifted (someone granted it an extra membership, or a shared role was
accidentally reused), not as a bug to suppress.

Re-run this check whenever: the role is granted any new role membership for an unrelated reason,
PostgreSQL is upgraded (a new predefined role may need adding to the list above and to
`app.sql_security._UNSAFE_PREDEFINED_ROLES`), or as part of a periodic (at minimum quarterly) access
review.

## 5. Credential rotation

- Generate a new random password and set it with `ALTER ROLE aav_pull_<integration_name> PASSWORD '<new>'`.
- Update the integration's stored secret in AAV (`PUT /v1/integrations/{id}/secret`) with the new
  value. The old password stops working the moment the `ALTER ROLE` runs, so do this as one change
  window, not as two independent steps that can be left half-done.
- Rotate on a fixed schedule (recommended: every 90 days, in line with the rest of AAV's credential
  rotation policy) and immediately whenever: the person who provisioned or knows the credential
  leaves the team, the credential may have been exposed (committed to a repo, pasted into a ticket,
  logged), or `assert_safe_role` starts failing for a reason that suggests the role's identity was
  confused with another one.
- Never rotate by reusing the same password for a different integration's role -- each role's
  credential is independent.

## 6. Decommissioning / permission revocation

When an integration is deleted or disabled permanently:

```sql
REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA <schema> FROM aav_pull_<integration_name>;
REVOKE USAGE ON SCHEMA <schema> FROM aav_pull_<integration_name>;
REVOKE CONNECT ON DATABASE <source_db> FROM aav_pull_<integration_name>;
DROP ROLE aav_pull_<integration_name>;
```

`DROP ROLE` fails with `DependentObjectsStillExist` if the role still owns objects or has grants on
objects that still exist (this includes the database-level `CONNECT` grant) -- run the `REVOKE`
statements above first, in this order, or `DROP OWNED BY aav_pull_<integration_name>` followed by
`DROP ROLE` if the role owns objects rather than only holding grants.

Do not simply disable the integration in AAV and leave the database role in place "in case it's
needed again" -- an unused role with standing `SELECT` grants is exactly the kind of credential that
becomes a liability precisely because nobody is watching it anymore. If the integration might come
back, prefer re-provisioning a fresh role at that time over keeping a dormant one around.

## 7. What this runbook does not cover

- Network-level access control (firewalling which hosts may reach the source database at all) is
  handled separately by `app.netpolicy.check_endpoint` and the egress allow-list -- this runbook is
  about what the *database* allows once a connection is already permitted to reach it.
- `app.sql_security`'s function denylist (`UNSAFE_FUNCTIONS`) is a text-level backstop, not a
  substitute for the database's own function-execution permissions. If your PostgreSQL version and
  operational posture allow it, an administrator can additionally
  `REVOKE EXECUTE ON FUNCTION pg_sleep(float8) FROM PUBLIC;` (and similarly for the other functions
  in `UNSAFE_FUNCTIONS` that take fixed signatures) so that even a role this runbook's steps failed
  to scope correctly cannot call them -- this is optional hardening on top of, not instead of,
  running least-privilege roles as described above.
