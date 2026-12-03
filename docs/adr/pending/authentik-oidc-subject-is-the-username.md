# Authentik OIDC providers use `sub_mode: user_username` so identities survive an Authentik rebuild

- **Status**: Pending
- **Date**: 2026-12-03
- **Related**: ADR-015 (providers are declared in the blueprint), ADR-017 (Itsaplan reconstruction
  after the September outage), tracking note `homelab/tracking/2026-12-03-opengist-sso-lost-after-authentik-rebuild.md`,
  PR #354 (OpenGist provider back into the blueprint), PR #356 (OpenWebUI role claim)

## Context

ADR-015 made the blueprint the source of truth for *providers*, so an Authentik database rebuild
recreates them. It did nothing for the *subject* (`sub`) that each provider hands to the apps, and
the apps key their accounts on that `sub`.

Every provider in `authentik-blueprint-homelab-sso` uses `sub_mode: hashed_user_id`. In authentik
2026.5.4 that is (`authentik/core/models.py`, `User.uid`):

```python
sha256(f"{self.id}-{get_unique_identifier()}").hexdigest()
```

That's the database primary key plus an install-specific secret, and **both change when the
Authentik database is rebuilt from scratch**. The September 2026 outage did exactly that: akadmin and
sylwia were recreated on 2026-09-11/12 with new pks, and every `sub` changed. Mattermost's provider
(`user_id` = the bare pk, via the GitLab-compat mapping) is no better.

What that cost us, found on 2026-12-03:

- **OpenGist**: the `wojtek` account (8 gists) still held the pre-outage `sub` `21d4af18…`, which
  matched nobody. Logging in would have created a new empty `akadmin` account. Fixed by a direct SQL
  update of `users.oidc_id`.
- **OpenWebUI**: Sylwia's account still holds a stale `sub`. It only recovers because
  `OAUTH_MERGE_ACCOUNTS_BY_EMAIL=true`.
- Grafana, Karakeep, Itsaplan and Mail-Archiver survived only because the owner logged in again after
  the outage and the apps relinked by email, or because the accounts were rebuilt (ADR-017).
  Nextcloud (keys on `preferred_username`) and LiteLLM (keys on the username) were never at risk.

The pattern: each rebuild silently orphans accounts, and whether an app recovers depends on its
email-merge behaviour. The users themselves are stable, though. `sylwia` is declared in
`authentik-blueprint-users`, and `akadmin` is the built-in admin. The **username** is the one
attribute that GitOps controls and that a rebuild reproduces exactly.

## Decision

1. **Every OAuth2 provider in `authentik-blueprint-homelab-sso` uses `sub_mode: user_username`.**
   The `sub` an app sees is the Authentik username (`akadmin`, `sylwia`). New providers follow the
   same rule; `hashed_user_id` is not used in this homelab.
2. **Usernames are identity, so they are frozen.** Renaming an Authentik user is a migration, not
   a profile edit: it changes the `sub` for every app. It happens only in the users blueprint,
   together with the per-app relink below.
3. **The switch is one migration window, not a drift.** A single PR flips `sub_mode` on all
   providers. Right after Flux applies it, the stored subject in every app that keys on `sub` is
   rewritten from the current hash to the username. The SQL is a one-off script committed under
   `scripts/` (no secrets in it, since subjects aren't credentials), run as documented break-glass:

   | App | Store | Column rewritten |
   |---|---|---|
   | Grafana | SQLite `grafana.db` | `user_auth.auth_id` (`auth_module = oauth_generic_oauth`) |
   | OpenGist | CNPG `opengist-db` | `users.oidc_id` |
   | Karakeep | SQLite `/data/db.db` | `account.accountId` (`providerId = custom`) |
   | Itsaplan | CNPG `itsaplan-db` | `account.account_id` (`provider_id = oidc`) |
   | Mail-Archiver | CNPG `mailarchiver-db` | `mail_archiver."Users"."OAuthRemoteUserId"` |
   | OpenWebUI | CNPG `openwebui-db` | `"user".oauth -> oidc.sub` (would also self-heal through email merge; rewritten anyway so the merge isn't relied on) |

   Nextcloud and LiteLLM don't key on the subject, so no rewrite. The oauth2-proxy apps (Pi-hole,
   OpenChamber, Hindsight) are stateless: a fresh login is all they need.
4. **Mattermost is the documented exception.** Its GitLab-compat mapping must return a numeric `id`,
   so it can't take a username. Nobody has linked a Mattermost account through SSO yet. If that ever
   changes, the mapping should return a stable number declared per user in the users blueprint
   (e.g. `attributes.mattermost_id`), not `request.user.pk`.
5. **Verify every app by an actual login after the window,** checking that each one lands in the
   existing account (gists, bookmarks, dashboards, issues present), not in a fresh one.

## Consequences

**Positive**

- A from-scratch Authentik rebuild becomes a non-event for identities. Blueprints recreate providers
  (ADR-015) and users, and the `sub` is identical, so no per-app SQL repair after the next outage.
- Subjects are readable in app databases and logs (`akadmin` instead of `e2e16c203ca7…`), so
  audits like the 2026-12-03 one take minutes.
- Removes the hidden dependency on each app's email-merge setting.

**Negative**

- One-off migration touching six app databases, with a short window where logins on the switched
  providers create duplicate accounts if someone logs in before the rewrite. Mitigation: do it when
  only the owner is online, and run the rewrite straight after the blueprint applies.
- Usernames become load-bearing. A rename now costs a relink in every app (Decision 2).
- The owner's identity across all apps becomes the literal string `akadmin`. If the owner later
  moves to a personal Authentik user (e.g. `wojtek`) instead of the built-in admin, that's another
  relink. Better to make that call *before* this migration, so subjects only change once.
- `hashed_user_id` exists so that apps can't correlate a user across providers. That protection is
  lost. Irrelevant here: every relying party is our own app on our own cluster.

## Alternatives

- **Keep `hashed_user_id` and rely on CNPG restores of `authentik-db`.** A *restore* keeps pks and
  the install secret, so subjects survive. Kept as the primary recovery path, but the September
  outage proved restores aren't the only way the DB gets rebuilt. Rejected as the *only* safeguard.
- **`user_uuid`.** Same problem as pk: users recreated by a blueprint get fresh UUIDs. Pinning UUIDs
  in the users blueprint is possible for `sylwia` but awkward for the built-in `akadmin`. Rejected.
- **`user_email`.** Stable across rebuilds, but emails are real-world data that change (a
  new address means a relink everywhere) and aren't guaranteed unique in Authentik. Rejected.
- **Turn on email-based account merging in every app.** Not all apps offer it (OpenGist, Grafana
  without `oauth_allow_insecure_email_lookup`). Where they do, it trusts an unverified attribute. It
  treats the symptom app by app. Rejected.
- **Do nothing and re-run the SQL relink after each rebuild.** That's what happened on 2026-12-03:
  it works, but only if someone notices first. Rejected.

## When to revisit

- The homelab gains users that aren't declared in a blueprint (self-registration, social login).
  Then usernames are no longer GitOps-controlled, and `user_uuid` with pinned UUIDs or `user_upn`
  may fit better.
- An app is added that's operated by a third party, or that shouldn't see real usernames. Give that
  provider `hashed_user_id` deliberately, and record the exception here.
- Authentik makes `hashed_user_id` independent of the pk and install secret, e.g. derived from a
  declarable attribute.
