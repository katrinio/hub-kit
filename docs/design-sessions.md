# Server-side sessions

Design for Roll and Postbox, [roll#64](https://github.com/katrinio/roll/issues/64). The direction was agreed on 2027-01-01; this version is for review. `hub_kit.auth.sessions` implements the shared rules; the applications follow in their own pull requests.

## Problem

Both services keep a session as a signed JWT that lives 365 days. The server knows nothing about it, so signing out only deletes the cookie, one device cannot be signed out, and idle sessions never end.

## Decisions

| Decision | Reason | Rejected |
|---|---|---|
| An opaque random token, and a table of sessions in the database of the service | Every request reads the user from that database anyway, so a signature saves nothing | JWT with a list of revoked tokens: a lost list revives them, and devices cannot be listed |
| Hub Kit holds only the token, its digest and the time limits | They are the same for every service and need no database | A session manager with pluggable storage: blocking and revoking must share a transaction with `users` |
| A revoked session is a deleted row | No row means no access. Nothing can bring the row back | A `revoked_at` column: one more state to check in every query |
| No transition for JWT: everyone signs in once | Few users, no temporary code, no old tokens left | Accepting old JWT for a while |
| One release per application | See [Rollout](#rollout) | Schema and behavior apart |
| The session ID does not rotate during use | Parallel requests would sign out the second tab. A new ID is made at every sign-in | A renewal timeout |

Out of scope: a page with active sessions ([roll#32](https://github.com/katrinio/roll/issues/32)) and names of devices. The table already has what that page needs: `id`, `created_at`, `last_seen_at`.

## Policy

| | Idle | Absolute |
|---|---:|---:|
| Roll | 14 days | 30 days |
| Postbox | 7 days | 30 days |

The applications pass these values to `Policy`. 30 days is the upper limit that NIST SP 800-63B-4 recommends for AAL1; an idle limit is optional there. OWASP gives shorter idle times as examples, not limits. These services hold no payments, and their users come back every few days or weeks.

- A request moves the idle limit, never the absolute one. `last_seen_at` is written at most once an hour, so a session may end up to an hour early.
- Signing out ends this session only. Other devices stay signed in.
- Blocking a user ends all their sessions. Unblocking brings none back: the user signs in again.

## Life of a session

```mermaid
stateDiagram-v2
    [*] --> Active: sign-in, the user is approved and not blocked
    Active --> Active: request
    Active --> Deleted: sign-out, or a new sign-in in this browser
    Active --> Deleted: the user is blocked
    Active --> Deleted: a backup is restored
    Active --> Expired: idle or absolute limit
    Expired --> Deleted: cleanup at the next sign-in of anyone
    Deleted --> [*]
```

## Storage contract

Each application has this table, with its own types:

```sql
CREATE TABLE sessions (
    id INTEGER PRIMARY KEY,       -- for logs and the future list
    digest TEXT NOT NULL UNIQUE,  -- sessions.digest(token); the token is never stored
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);
CREATE INDEX sessions_user ON sessions(user_id);
```

1. **Sign-in** inserts with one statement that also checks the user. No inserted row means no cookie.

   ```sql
   INSERT INTO sessions (digest, user_id, created_at, last_seen_at)
   SELECT :digest, id, :now, :now FROM users
   WHERE id = :user AND approved_at IS NOT NULL AND disabled_at IS NULL
   FOR SHARE  -- PostgreSQL only
   ```

   Then, in the same transaction, it deletes the session this browser had before, by the digest of its cookie. **In this order only:** deleting first ends in a deadlock with blocking on PostgreSQL.
2. **Blocking** updates the user first and deletes their sessions second, in one transaction.
3. **A request** reads the session and the user, and checks `disabled_at` and `Policy.refusal`.
4. **Writing `last_seen_at`** is an `UPDATE` in a short transaction of its own, never an upsert. If it fails, the request goes on.
5. **Signing out** deletes by digest. Deleting nothing is not an error. The cookie goes only after the row: if the database fails, the user sees an error and can try again.
6. **Deleting by `id`** always names the `user_id` too.
7. **Cleanup** of expired sessions runs after a sign-in, in a transaction of its own. Its failure does not matter to the sign-in. On PostgreSQL it takes the rows with `FOR UPDATE SKIP LOCKED`.
8. **If the database fails** while a session is read, the answer is a server error: no access, but no sign-out either.

A request that passed the check before the session was revoked may still finish. The next one is refused.

### Why `FOR SHARE`, and why insert first

At the default level of PostgreSQL, a sign-in and a block can miss each other: the sign-in reads an active user, the block commits without seeing the new row, and the sign-in commits after it. The session works again once the user is unblocked. The foreign key does not help: its lock does not conflict with an update of `disabled_at`.

Measured with the async SQLAlchemy statements Postbox would use. Each round runs four sign-ins against one block:

| | SQLite | PostgreSQL 17 |
|---|---|---|
| Without `FOR SHARE` | 0 of 60 rounds leave a session | **52 of 60** |
| With `FOR SHARE` | 0 of 60 | 0 of 60 |
| `last_seen_at` against signing out | 0 of 60 | 0 of 60 |

One sign-in that replaces a session, against one block and two cleanups:

| | SQLite | PostgreSQL 17 |
|---|---|---|
| Delete the old session, then insert | no errors | **a deadlock in 60 of 60 rounds** |
| Insert, then delete the old session | no errors | no errors, no session left |

SQLite has one writer at a time, and SQLAlchemy leaves `FOR SHARE` out there. So a test on SQLite alone catches neither error: Postbox needs it in CI on PostgreSQL. Roll uses SQLite only.

## Cookies

| | Name | Attributes |
|---|---|---|
| Roll session | `__Host-roll_session` | `HttpOnly; Secure; SameSite=Lax; Path=/`, `Max-Age` of 30 days |
| Postbox session | `__Host-postbox_session` | the same |
| Postbox CSRF | `__Host-postbox_csrf` | the same |

- **`__Host-`** stops another subdomain from setting the cookie for this one. That matters most for the CSRF cookie of Postbox, which is compared with the form.
- **Deleting needs the same attributes.** `delete_cookie(name)` of Starlette sends no `Secure`, and the browser ignores it for a `__Host-` name. Pass `secure=True, httponly=True, samesite="lax"`.
- **Local HTTP** has no `Secure`, so there the name goes without the prefix.
- **`SameSite` stays `Lax`.** With `Strict` the first page after the provider would get no cookie.
- **The short OAuth cookies do not change.** Some are limited to the path of the callback, which `__Host-` does not allow.
- **The old cookies** `roll_session`, `postbox_session` and `postbox_csrf` are never read. `/login`, where everyone arrives once, deletes them, and so does a sign-in.
- **Signing out of Postbox** also deletes the CSRF cookie. Its documentation already says so.

Checked in Chrome 159 over HTTPS, with a provider on another site: the cookie set in the callback reaches the next page, a neighbor subdomain cannot replace it, and deleting works only with `Secure`. Not checked in Safari and Firefox.

The CSRF checks themselves do not change, and neither do the OAuth flows.

## Logs

Through `hub_kit.logs`. No new PostHog events.

| `message` | Level | Fields |
|---|---|---|
| `Session started` | INFO | `session_id` |
| `Session ended` | INFO | `session_id`, `reason`: `logout` or `replaced` |
| `Sessions ended` | INFO | `count`, `reason`: `disabled` |
| `Session refused` | INFO | `session_id`, `reason`: `idle` or `expired` |
| `Session not refreshed` | WARNING | `session_id`, the error |

`session_id` is the number of the row. Never pass the token, the digest or a cookie to a logger: `hub_kit.logs` cannot recognize a bare token.

The SQLAlchemy engine of Postbox needs `hide_parameters=True`: otherwise the text of a database error holds the digest and the user ID. Postbox does not use `hub_kit.logs` yet. Its log output is the subject of other work in the infrastructure repository, and the sessions of Postbox wait for its result.

## Rollout

Two releases were planned so that going back would keep the sessions. Now going back ends every session anyway, so the second release protects nothing. Each application gets one.

### Signing keys

`ROLL_SECRET` and `POSTBOX_JWT_SECRET_KEY` sign only the session JWT; every use in both repositories was checked. The key that encrypts addresses in Postbox is a separate one. Whether anything else reads the two values from Infisical must be checked there before they are deleted.

The new versions do not read them, but the old ones do. So:

1. **Replace the value right before the release**, and again before every further attempt. The running container keeps its old value until it is replaced.
2. Every JWT issued before is then invalid, also for the old version after a rollback.
3. Delete the value when going back is no longer an option.

### Going back

| | Steps | Result |
|---|---|---|
| Roll, the deployment fails | `deploy.sh` restores the snapshot and the old version by itself | Everyone signs in again |
| Roll, later | Replace `ROLL_SECRET`, stop, `scripts/backup.sh`, the SQL below, deploy the old version | The same; no data is lost |
| Postbox | Replace `POSTBOX_JWT_SECRET_KEY`, stop, back up, `alembic downgrade` with the **new** image, run the **Deploy** workflow with the old tag | The same |

```sql
-- Roll, auth.db, version 3 to 2
BEGIN;
DROP TABLE sessions;
PRAGMA user_version = 2;
COMMIT;
```

`git reset` and `scripts/deploy.sh`, as the documentation of Postbox describes going back, do not work: the script resets to `origin/main`.

The old versions do not start on the new schema: Roll refuses a newer `auth.db`, and the deployment of Postbox stops at `alembic upgrade`, which does not know the revision. That is why the schema goes back first.

### Restoring a backup

A backup holds sessions that were ended after it was made. They must not work again, so all sessions are deleted from the restored copy **before the service starts**.

- **Roll:** `scripts/revoke-sessions.sh <auth.db>` deletes the rows and prints their number. A database without the table is left alone, and it can be run twice. `restore.sh` calls it before it starts the container, so the automatic rollback of `deploy.sh` is covered too.
- **Postbox:** `python -m postbox.auth.sessions revoke-all`, in the container, after `alembic upgrade head` and before the start. It becomes a step of `backup/restore.md` in the infrastructure repository.

### Backup before the migrations of Postbox

The automatic deployment applies migrations without a backup. This comes first, as its own pull request: `deploy.yml` runs `scripts/backup_sqlite.sh` right before `alembic upgrade`, and a failed backup stops the deployment while the old container still serves.

The script needs two fixes first, both seen with bash 5 on a synthetic database:

- It ends with an error as soon as it has an old copy to delete (`((DELETED_COUNT++))` under `set -e`). Every such deployment would stop.
- Everyone on the server can read the copy (mode 644). It needs `umask 077`.

The manual `scripts/deploy.sh` makes a backup but applies no migrations, so it would start the new code without the table, and `/api/ready` would not notice. It has to run them too. To check on the server: `sqlite3`, and the rights of the deploy user to the database.

## Tests

Synthetic users and temporary databases. Time is an argument. H: Hub Kit, R: Roll, P: Postbox.

| Case | Expected | |
|---|---|---|
| Token, digest, limits to the second, impossible policy | See `tests/test_sessions.py` | H |
| Sign-in | The cookie has its attributes; the database holds only the digest | R P |
| Sign-in over a session, linking a provider | The earlier session of this browser is refused | R P |
| Sign-in over a session during a block and a cleanup | No deadlock, no session is left | P on SQLite and PostgreSQL |
| Sign-out, then the same token | Refused | R P |
| Sign-out twice, or without a session | No error | R P |
| Sign-out from another origin or without the CSRF token | Refused; the session stays | R P |
| No requests for the idle limit | Refused | R P |
| Requests every few days | Works until day 30, then refused | R P |
| Two devices, one signs out | The other works | R P |
| Block | All sessions of this user are refused, others work | R P |
| Unblock | Old tokens are refused, a new sign-in works | R P |
| Block during a sign-in, both orders and random | No session is left | R, P on SQLite and PostgreSQL |
| `last_seen_at` against sign-out | The row does not come back | R, P on SQLite and PostgreSQL |
| Another user's session `id` | Nothing is deleted | R P |
| Restart | Active sessions work, ended ones do not | R P |
| An old JWT in the old and in the new cookie | Refused; `/login` deletes the old cookie | R P |
| The database fails on a request, sign-in, sign-out | Server error; no cookie is set or deleted | R P |
| `last_seen_at` cannot be written | The request succeeds, one WARNING | R P |
| Migration with users, downgrade, migration again | Users stay, no sessions are left | R P |
| The old version with a new key | Refuses a JWT signed with the old key | R P |
| Restored backup, with and without the table | No session from it works; the service starts | R P |
| Logs of all these cases | No token, digest, cookie or user ID | R P |
| Sign-in through the provider in a browser | The first page is signed in | R P |

## Plan

1. **hub-kit:** `auth.sessions`, this document. Merging releases a minor version; no service changes until it updates.
2. **roll**, into `next`: version 3 of `auth.db`, sessions, cookies, `revoke-sessions.sh`, documentation.
3. **roll:** an independent security review and a smoke test with synthetic data, then the release.
4. **postbox:** small separate fixes of account linking, and of the backup before migrations.
5. **postbox**, after Roll has proved stable: the same as step 2, with PostgreSQL in CI for the race tests, and the restore step in the infrastructure repository.
6. **roll, postbox:** delete the unused signing keys.

Every merge that releases, every change of a secret and every deployment needs separate approval.
