# GitHub CI/CD → Home Assistant: getting releases live

**Status:** Live — the full push-to-main → HA-update path is
implemented; remaining gap rows are hardening options.

## 1. What exists today

| Stage | Workflow | Trigger | Does |
|---|---|---|---|
| Verify | `tests.yml` | every PR | backend tests + lint + mypy, migration round-trip, dependency vulnerability gates, frontend typecheck/test/build, Playwright e2e, add-on image build + healthz smoke, HA-integration job, repo hygiene (forbidden files, secret scan, docs integrity, version consistency) |
| Publish | `release.yml` | `v*` tag | re-verifies version consistency → container smoke test (healthz + SPA + `/api/v1/version` matches tag) → multi-arch (amd64/aarch64) image to `ghcr.io/joshjames04/family-finance-ha` tagged `:X.Y.Z` + `:latest` → GitHub release with generated notes |
| Distribute | `repository.yaml` + `addon/config.yaml` | — | HA add-on repository descriptor; Supervisor reads `addon/config.yaml`, pulls the prebuilt `ghcr.io` image, installs/updates the add-on. `image:` is pinned to the repo's GHCR namespace |
| Version lockstep | `scripts/version.py` | manual + CI gate | `backend/app/__init__.py::__version__` is the single source; `version.py check` fails CI if `pyproject.toml`, `package.json`, `manifest.json` or `addon/config.yaml` drift |

## 2. The end-to-end path

Scheduled Dependabot version updates for Python, npm and GitHub Actions target
`develop` and are assigned to `JoshJames04`, following the same review/CI and
release path as other changes. Dependabot reads this configuration from the
default branch, so routing changes become active after the release reaches
`main`. GitHub's automatic security-update PRs still target the default branch;
`target-branch` does not redirect them. Review those explicitly through the
approved integration/release process. See the
[Dependabot options reference](https://docs.github.com/en/code-security/reference/supply-chain-security/dependabot-options-reference#target-branch-).

The production Docker build uses a pinned Node 26 image to compile the web
assets. Only the assets are copied into the Python runtime. Frontend CI
exercises Node 22 and Compose uses Node 24. Keep `@types/node` on the Node
22 API line so common tools support the oldest tested environment. Scheduled
patch and minor typings updates remain enabled.

The app builds with TypeScript 7. Running `npm run gen:api` from frontend
installs the locked generator in scripts/generator with scripts disabled.
Only that tool uses TypeScript 5 to satisfy openapi-typescript 7.13's peer
range. Keep its lockfile separate and check both dependency trees in CI.
No peer override or global executable is needed.

Scheduled npm version updates are grouped into one `npm-dependencies` PR per
weekly run. Python and GitHub Actions retain their existing update policies.
The grouping takes effect when this configuration reaches `main`, where
Dependabot reads it; security-update routing remains as described above. See
the [Dependabot grouping reference](https://docs.github.com/en/code-security/reference/supply-chain-security/dependabot-options-reference#groups--).

```
feature PR ──► develop ──► release PR develop→main ──► tag vX.Y.Z
     │              │              │                    │
  tests.yml    merge commit    owner gate          release.yml
  (all gates)                  (approve+merge)     verify→smoke→publish
                                                          │
                                            ghcr.io image :X.Y.Z :latest
                                                          │
                                    HA Supervisor: add-on store refresh
                                    sees new version in config.yaml
                                                          │
                                    user clicks Update (or auto-update)
                                    add-on restarts on new image
                                                          │
                                    Alembic auto-migrates at startup
                                    (downgrade path tested in CI)
```

### Step-by-step release

1. **Accumulate on `develop`.** PRs merge bottom-up; every PR runs the
   full `tests.yml` matrix. `develop` stays releasable.
2. **Cut the version.** On `develop`:
   `python scripts/version.py set X.Y.Z` → commit "Release X.Y.Z" —
   bumps `__init__.py`, `pyproject.toml`, `package.json`,
   `manifest.json`, `addon/config.yaml` together.
3. **Release PR `develop → main`.** `main` is release-only; this PR is
   the approval gate (organisation rules — owner authorises). Body
   keeps `Closes #N` for issues that close on release.
4. **Tag (automatic).** `tag-on-main.yml` runs on every push to
   `main`: it reads `scripts/version.py get`, verifies consistency,
   and pushes `v{version}` on the merge commit if the tag does not
   already exist → fires `release.yml`.
5. **Publish.** CI builds smoke-tested multi-arch image, pushes to
   GHCR, creates the GitHub release.
6. **HA update.** Supervisor's add-on store refresh sees
   `addon/config.yaml` bumped → "Update" appears on the add-on →
   Supervisor pulls `ghcr.io/...:latest` (which now equals X.Y.Z).
7. **Migrate.** The add-on's startup runs Alembic to head. CI rehearses
   downgrade/re-upgrade on a scratch database. Operational rollback needs
   a verified matching backup; reinstalling an old image alone does not
   undo schema changes.

Revision `0077_bill_occurrence_origin` records the original date of a rescheduled
bill on its movement row. The upgrade recovers unambiguous legacy reschedules.
Events in the same second as a legacy movement's creation cannot prove that
the SQLite row ID still refers to that movement.

Revision `0076_statement_bank_identity` adds reviewed OFX identity links on top of
the merged seasonal and payroll schema. Revision `0082_merge_statement_energy` joins
the statement and energy branches without changing their schema.
Revision `0083_merge_bill_occurrence` then joins the bill occurrence branch
with that combined history.

Revision `0075_merge_seasonal_payroll` joins the seasonal-date (`0071`) and
payroll/bonus (`0074`) branches. Existing revision IDs and parent links are kept,
so startup can upgrade from either branch or a database already at both heads.
The merge itself changes no application rows. CI still requires one script head
and an upgrade/downgrade/upgrade rehearsal. The shared `downgrade_one` helper
selects an applied leaf and its explicit branch-qualified parent because relative
`-1` is ambiguous at a mergepoint. Removing the merge node retains both branch
schemas and their data before upgrading again. Readiness treats an intermediate
two-head database as not current, rather than assuming a single version row.

## 3. What needs deciding / building

| Gap | Decision needed | Recommendation |
|---|---|---|
| Who tags | Owner-only vs CI-on-merge-to-main | **Decided: CI-on-merge-to-main.** `tag-on-main.yml` tags `v{version}` automatically; the owner gate is the release PR merge itself. Tag push fires `release.yml`; re-pushes are no-ops while the tag exists |
| Update channel | Manual Supervisor update vs auto-update | Recommend manual: Supervisor shows Update when `config.yaml` version changes; the user applies it at a chosen moment. HA auto-update is fine to enable later |
| `:latest` tag | Update detection depends on version field, not the tag itself — Supervisor compares `config.yaml` version to installed version | Keep `:latest` for `main` releases only; never push `:latest` from develop builds |
| Dev images | No `develop` tag published today | Optional: tag `v*-dev` builds as `:edge` for pre-release testing in a second add-on install; keep off the release path |
| Notification of release | The user's HA knows there's an update via Supervisor's native update entity | No work needed — `update.family_finance` entity surfaces it; an automation could notify on it if wanted |
| Rollback | Reinstall previous image | Documented in RELEASE.md; migrations tested downgrade→upgrade in CI. Keep `backup_include` defaults so HA backups cover the data dir |

## 4. Guardrails already in place

- **Public repo, private data:** `forbidden-files` and `secret-scan`
  gates run on every PR — no workbook, payslip or credential can ride
  into a release artifact.
- **Image carries no secrets:** the add-on reads config/data from the
  mapped volume; vault refs resolve at runtime, not build time.
- **Version consistency is a hard gate:** tag != `__version__` fails
  release before any image is pushed — HA can't be offered a mislabeled
  update.
- **Smoke before publish:** the exact image HA will pull must pass
  `/healthz`, serve the SPA, and report the tag's version via
  `/api/v1/version`.

### Integration review and manual administrator override

`develop` has a separate review-only ruleset requiring one approval, code-owner
review, dismissal of stale approvals and approval of the latest push. The sole
owner in `.github/CODEOWNERS` is `@JoshJames04`, for every file. GitHub evaluates
ownership using the PR base branch, so this ownership change must reach `develop`
before it can enforce Josh-specific review on other PRs.

Josh can manually bypass this separate review requirement through a pull request,
including on a PR he authored and cannot self-approve. The bypass does not exempt
him from the existing required CI checks, resolved review conversations or
force-push/deletion restrictions. It does not apply to `main` or release merges.
Do not disable administrator enforcement on the existing classic protection rule.

The owner has enabled native GitHub auto-merge for new authorised PRs into
`develop`, using merge commits. Required current-head Josh approval, CI and
resolved conversations continue to gate merging. Orbit Codex Bot enables the
request without administrator bypass or automatic approval. Owner review
requests are sent only after final checks and reviews complete.

This does not activate a custom merge worker or loosen `main` release controls.
Any future worker still needs separate review of its identity, target checks and
downstream workflow behaviour; the built-in `GITHUB_TOKEN` normally suppresses
subsequent push-triggered workflows. No worker may auto-approve or use a manual
administrator override.

## 5. Minimal viable loop (what "live" means tomorrow)

The pipeline is sufficient to ship: the only manual acts are
`version.py set` on `develop` and merging the release PR to `main` —
`tag-on-main` then tags `v{version}`, `release.yml` publishes, and
the Supervisor offers the update. Two deliberate steps between
"code on develop" and "Update available in Home Assistant".

## Docker action runtime and validation

Docker action major versions that use Node 24 require Actions Runner
2.327.1 or later. Image and release jobs use GitHub-hosted
`ubuntu-latest` runners; this action runtime is separate from the
Node versions used to test and build the frontend.

The PR `image` check builds and smoke-tests native and arm64 images
without publishing. It exercises QEMU setup and the build/load path,
but does not exercise GHCR login, registry push or the release-only
multi-architecture publication. Those remain part of the owner-approved
release path; a green PR check does not validate publishing credentials.
