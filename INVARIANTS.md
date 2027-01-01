# Invariants

Cross-cutting rules every route must satisfy. The 2026-07 review showed the
companion's bug class is not "feature misunderstood" but "route #N forgot a
rule routes #1..N-1 follow" — per-feature tests cannot catch that, so each
rule below is enforced by a test that **quantifies over the whole route
table** (`ENDPOINT_META`, proven complete against the registered routes by
`test_openapi.py`), or by a named example test where quantification is not
meaningful.

**Discipline:** a rule without an enforcing test does not get added here.
When behavior changes intentionally, the test and this file change in the
same PR. `tests/test_invariants.py` carries two canaries that force this: the
auth-exemption set is pinned, and every mutating route must be classified
(file-writing probe or service-call reason) before the suite passes.

## C-1 — Auth on every route

Every endpoint except `/v1/health` and `/v1/status` rejects requests with a
missing or wrong bearer token (401). A client-supplied `X-Ingress-Path`
header never bypasses auth on its own — only requests provably originating
from the Supervisor ingress proxy IP (`INGRESS_PROXY_IPS`) may skip the
token.

The source address is the socket peer (`request.remote`) and nothing else.
`X-Forwarded-For`, `Forwarded` and `X-Real-IP` are written by the client like
any other header, and nothing in front of the companion strips them, so a
request claiming to come *through* the proxy is not a request *from* it.

- Enforced by: `tests/test_invariants.py` (missing/wrong/spoofed, all routes;
  `::test_forwarded_address_spoof_rejected` sends the ingress header with each
  forwarding header naming a trusted proxy IP, on every route)
- Edge cases: `tests/test_auth.py` (trusted-proxy bypass, exemption behavior)

## C-2 — Fail closed without a configured token

With `SUPERVISOR_TOKEN` unset there is nothing to authenticate against:
every credential — including an empty bearer — gets 503, never a pass.

- Enforced by: `tests/test_auth.py::test_auth_empty_server_token_fails_closed`

## C-3 — Path containment

Every config file path resolves inside the configured base directory
(`Path.is_relative_to`, not prefix matching); `secrets.yaml` is never
readable or writable regardless of location; nothing under `.storage` is
readable or writable through any config-path route, regardless of the
individual filename.

The `.storage` half was added 2026-08-01: `pathguard.is_denied` checked only
the bare filename, so `secrets.yaml` — the file holding *references* to
secrets — was refused while `.storage/core.config_entries` — the file holding
the secrets themselves, in cleartext, for every configured integration — was
not, and `GET /v1/config/file?path=.storage/core.config_entries&resolve=false`
returned 213 credential-bearing entries on a live instance. `.storage/auth`
and `auth_provider.homeassistant` (the login/session store) and
`core.restore_state` (a full state snapshot) were reachable the same way. The
listing route (`GET /v1/config/files`) already skipped hidden directories, so
`.storage` never appeared in the index while remaining readable by direct
path — the index and the guard disagreeing is what let this pass unnoticed.

Checked before fixing: neither this service's own code nor hactl's Go client
(the only caller of the file/files/block routes) ever requests a `.storage`
path through these routes — the two in-service readers of `.storage`
(`routes/related.py`, `routes/helpers.py`) reach it directly on disk with a
fixed, internally-enumerated key, never a caller-supplied path. So the fix is
a **positive rule on the resolved path** (`pathguard.DENIED_DIRS`,
`is_denied_path`) rather than one more name on the file denylist — the
one-name denylist (`DENIED_FILES = {"secrets.yaml"}`) is precisely the shape
that produced this defect, and every one of the four sites that resolve a
caller-supplied config path (`routes/config.py`, `wiring.py`, `surgical.py`,
`yaml_resolver.py`) now calls `is_denied_path`, not the old filename-only
`is_denied`.

- Enforced by: `tests/test_pathguard.py` (the guard functions directly),
  `tests/test_config.py::test_storage_directory_denied_unresolved`,
  `::test_storage_directory_denied_resolved`,
  `::test_storage_directory_denied_via_block_route`,
  `::test_storage_directory_never_listed`,
  `tests/test_config_write.py::test_write_path_traversal_rejected`,
  `::test_write_secrets_denied`, `::test_write_storage_denied`,
  `tests/test_wiring.py::test_include_of_a_storage_path_is_refused`,
  `tests/test_surgical.py::test_storage_directory_is_refused`,
  `tests/test_resolver.py::test_resolve_include_of_storage_is_denied`,
  `tests/test_refgrep.py::test_storage_is_never_searched`,
  `::test_skipped_files_are_named_and_the_walk_goes_on` (an `!include` of
  `secrets.yaml` is never searched, and is named in `skipped`),
  `tests/test_mentions.py::test_secrets_yaml_is_never_read_to_answer`,
  `::test_the_config_entry_store_is_never_read_to_answer` (`skipped[].mentions`,
  D-16, never reads a denied file to say whether it names an id)

Amended 2026-11-29 (hactl #201): a route that moves a path resolves only its
parent (`pathguard.confine_leaf`), so the guard is applied to the entry the
request names, never to a symlink's target; a parent symlinked out of the base
is still 400, into `.storage` still 403. A directory being moved is walked
whole, and `secrets.yaml` or `.storage` anywhere inside refuses the move (C-18).

- Enforced by: `tests/test_pathguard.py::test_confine_leaf_*`,
  `tests/test_config_rm.py::test_a_parent_symlinked_out_of_the_config_dir_is_400`,
  `::test_a_parent_symlinked_into_storage_is_403`,
  `::test_a_directory_holding_a_refused_path_is_refused_whole`

Amended 2026-11-29 (hactl #199): `companion/refsources.py` is a third fixed-key
in-service reader of `.storage`, of exactly one file, `core.config_entries`, and
of exactly one part of each entry in it: `options` plus the identity fields
`entry_id`, `domain` and `title`. An entry's `data` (the integration's
credentials) and its `subentries` (whose `data` can hold a credential of its own,
e.g. teslemetry's gateway password) are never copied out of the parsed
document, so no term, pattern or target can reach them. Like the other two
readers it stays outside the path guard because no caller supplies the path;
an `!include` of the same file through the config walk is still refused. The
ESPHome source walks `esphome/` with the same exclusions as every directory
include: dot-directories (the `.esphome/` build cache) and `secrets.yaml` are
never opened.

- Enforced by: `tests/test_refsources.py::test_entry_data_and_subentries_are_never_returned`,
  `::test_the_path_guard_still_refuses_storage_to_the_config_walk`,
  `::test_build_cache_and_secrets_are_never_opened`,
  `::test_esphome_symlinked_out_of_the_config_dir_is_refused`

Amended 2026-12-06 (hactl-companion #188): a refused file is not read for any
purpose, a cost shortcut included. The `ref scan` walk skipped parsing a file
whose raw text could not hold the target, and read the text to decide that
*before* the path guard ran; an `!include`d `secrets.yaml` then showed up in
`skipped` when it held the target and not otherwise, which answers "does the
secret contain X" one guess at a time. The guard now runs first, and a refused
file is reported `unreadable` whatever it holds. `GET /v1/config/files` lists
exactly the paths `GET /v1/config/file` would serve: a symlink is followed only
when it resolves inside the config directory and outside the refused paths,
and a directory on the current descent is not entered twice (D-22).

- Enforced by: `tests/test_refscan_skipped.py::test_a_refused_file_is_not_an_oracle_for_the_target`,
  `tests/test_config.py::test_listing_never_follows_a_link_out_of_the_config_dir`,
  `::test_listing_follows_a_link_that_stays_inside`, `::test_listing_survives_a_link_loop`

## C-4 — Dry-run is the default wherever it is offered

Every endpoint that declares a `dry_run` parameter (query or request body)
defaults it to `true` in the spec **and** in the handler: a request that
omits `dry_run` must not modify any file on disk. Scope note: the update
endpoints (`PUT` on file/template/script/automation), `POST /v1/ref/replace`
`DELETE /v1/config/file` (a path removal, C-18), `POST
/v1/config/trash/restore` (its way back, C-20; `dry_run` in the JSON body),
`POST /v1/config/trash/empty` (the one delete, C-18; in the body, and only an
explicit JSON `false` applies) and `DELETE /v1/config/block` (one node out of a
file, C-14) offer dry-run; creates and entry deletes apply immediately and are
covered by C-5. An entry delete may offer an opt-in preview under another
name: `DELETE /v1/config/helper?preview=true` (D-14) makes every check its
delete makes and writes nothing, and its absence deletes, because a client
older than the parameter sends a plain DELETE and means it. `dry_run` keeps
one meaning across the API: where it is offered, omitting it writes nothing.

- Enforced by: `tests/test_invariants.py::test_every_declared_dry_run_defaults_true`
  (spec), `::test_omitted_dry_run_never_touches_disk` (behavior),
  `::test_dry_run_gated_classification_matches_spec` (spec↔behavior agreement)

## C-5 — Backup before mutate

Any applied change to a pre-existing config file first copies the prior
content into `.hactl_backups/` next to the file (bounded retention, see
`companion/backups.py`).

A removed path's backup is the trash (C-18): the same bytes at the same
relative path in `.hactl_backups/trash/<trash_id>/`, outside the rotation, so
no later backup can push it out. A second copy would double the disk a removal
uses, for content that already sits, unchanged, where it can be moved back
from.

A restore (C-20) writes only a path that is absent, so it has no prior content
to back up; what it must keep is the trash's bytes, which land unchanged at
their old place (the same rename, the other way), and the manifest, kept as
the `<trash_id>.restored.json` record.

`DELETE /v1/config/block` (D-11) edits a file that stays, so it is backed up
like any other write, before the file is written; the answer names the backup.

Backups made in the same second get names of their own (`-02`, `-03`, …), so
none replaces another (D-34).

The one write without a backup is `POST /v1/config/trash/empty` (D-12): what it
deletes is the trash itself, the backup of a removal, and a backup of it would
be another trash that nothing can empty. It is the deliberate exception, asked
for with an age and an explicit `dry_run: false`, and it touches nothing outside
the trash (C-18).

- Enforced by: `tests/test_invariants.py::test_applied_write_backs_up_every_modified_file`
  (all file-mutating routes: a modified file has its backup, a removed one its
  trash copy, a restored one the trash's bytes; the trash empty changes nothing
  outside the trash and removes exactly its probe's batch),
  `tests/test_config_write.py::test_apply_creates_backup`,
  `tests/test_config_block_rm.py::test_apply_cuts_exactly_the_node_and_keeps_every_other_byte`
  (the backup holds the file as it was)

## C-6 — Validate or roll back on applied config writes

A write is judged by what it changed in Home Assistant's `check_config`, never
by the verdict alone: the companion runs the check before the write and after
it, and compares every error **and warning** line. A line the write added
undoes it (400), and so does a check that cannot run after the write (503); a
check that cannot run before it means nothing is written (503). Warnings count
because Home Assistant answers `"result": "valid"` for an integration whose
config is broken, with the error under `warnings` (observed on HA 2026.11.2,
pinned live: an `input_number` without `max`). A line that was already there
never blocks, so an already-broken config does not block the write that may
repair it (D-7, the spec's §5.5 rule).

The lines are compared as a count of problems with their positions masked
(`line N`, `column N`; `core_api.problem_key`, D-9): the position is the
entry's line, which moves when lines above it change, so a repair of one of
two problems would otherwise read as adding the other one. The cost is stated
in D-9: removing one problem while adding a textually identical one in the
same file passes. While the config does not load (a missing `!include`
target), Home Assistant reports that error only, and the warnings behind it
are not compared because they are not reported (observed, pinned live). The
verdict-only `core_api.check_config` serves the read route
`POST /v1/ha/check-config` and no write; without a `SUPERVISOR_TOKEN` there is
no check, and the answer says `validated: false`. `validated: true` means "no
new line", not "the config is valid".

An applied `PUT /v1/config/file` is validated so on every apply; the rollback
restores the backup, and removes a brand-new file (there is no backup to
restore).

An applied `DELETE /v1/config/file` of a path Home Assistant loads through an
`!include_dir_*` is validated so around the move: a line the move added moves
the path back. A path the include graph does not load is not validated:
nothing Home Assistant reads changed.

An applied `POST /v1/config/trash/restore` is validated the same way, before
and after the move back, when the removal was (its manifest says `validated`)
or when Home Assistant would load the path now (D-8: the config may have
started including it since). A line the restore added puts the path back into
the trash (400), and so does a check that cannot run after the move (503);
unavailable before the move, nothing is restored. The dry run never runs
`check_config`; it reports `loaded`, whether the apply will.

An applied `DELETE /v1/config/block` (D-11) is validated the same way when Home
Assistant loads the file (`loaded`, from the include graph: configuration.yaml
and everything it includes, packages and `!include_dir_*` members too): a line
the removal added restores the backup (400), and so does a check that cannot
run after the write (503); unavailable before it, nothing is written. A file
Home Assistant does not load is not validated. The dry run reports `loaded` and
never runs the check.

An applied `POST /v1/config/backups/restore` is a whole-file write and validated
like `PUT` (D-34). An applied `POST /v1/config/split` of a file Home Assistant
loads is validated the same way; its undo restores the old file first and then
removes the new one, with the directories made for it (C-25).

- Enforced by: `tests/test_invariants.py::test_no_write_validates_by_the_verdict_alone`
  (every file-mutating route: which ones reach `check_config` is declared, each
  asks before and after, and a warning it added refuses the write with the disk
  unchanged), `tests/test_core_api.py::test_added_since_counts_problems_with_positions_masked`,
  `::test_problem_key_masks_line_and_column`,
  `tests/test_config_write.py::test_apply_validation_failure_restores`,
  `::test_a_warning_the_write_adds_restores_the_backup`,
  `::test_apply_new_file_validation_failure_removes_file`,
  `::test_a_problem_that_was_already_there_does_not_block_the_write`,
  `::test_a_write_that_repairs_part_of_a_broken_config_passes`,
  `::test_a_second_copy_of_a_problem_is_new`,
  `::test_unavailable_validation_before_the_write_writes_nothing`,
  `::test_apply_validation_unavailable_rolls_back`,
  `tests/integration/test_live.py::TestConfigWriteValidation` (a warning-only
  breakage rolled back byte for byte, a repair that moves the remaining line
  passes, a load failure hides the warnings behind it),
  `tests/test_config_rm.py::test_an_include_dir_member_that_breaks_the_config_is_moved_back`
  (a new warning, a new error, unavailable after), `::test_unavailable_validation_before_the_move_moves_nothing`,
  `::test_a_problem_that_was_already_there_does_not_block_a_loaded_removal`,
  `::test_an_unloaded_tree_lands_in_the_trash_with_a_manifest` (no `check_config` call),
  `tests/integration/test_live.py::TestConfigRm::test_check_config_reports_a_broken_integration_as_a_warning_under_valid`,
  `::test_config_rm_of_a_breaking_package_member_is_moved_back`,
  `tests/test_config_trash.py::test_a_restore_that_adds_a_problem_goes_back_into_the_trash`
  (a new warning, a new error, unavailable after), `::test_unavailable_validation_before_the_move_restores_nothing`,
  `::test_a_path_home_assistant_loads_now_is_validated_though_its_removal_was_not`,
  `::test_an_unloaded_removal_is_restored_unvalidated`,
  `tests/integration/test_live.py::TestConfigTrash::test_restoring_a_package_member_is_validated_and_the_config_valid`,
  `tests/test_config_block_rm.py::test_a_removal_that_breaks_the_config_is_rolled_back_byte_identical`
  (a new warning, unavailable after), `::test_a_check_that_cannot_run_before_writes_nothing`,
  `::test_a_problem_already_there_does_not_block`, `::test_a_file_home_assistant_does_not_load_is_not_validated`,
  `tests/integration/test_live.py::TestConfigBlockRm` (a real removal keeps the config valid; a breaking one is
  restored byte for byte)

## C-7 — The spec is generated and complete

`openapi/companion-v1.yaml` is generated from `ENDPOINT_META` (`make spec`)
and never hand-edited. Every registered route has a spec entry and vice
versa; responses carry no undocumented fields; every query parameter a
handler reads is declared.

**The API is additive-only, and unknown query parameters are refused** (D-19).
A released route, query parameter or response field is never removed, renamed
or retyped, and a parameter's default never changes meaning; new behaviour
arrives as something new. A query parameter the route does not declare is a
400 that names it and the route's accepted ones, decided in one middleware
from `ENDPOINT_META`, so a newer client's new flag sent to this companion fails
loudly instead of quietly getting the default action (an older companion
answered `DELETE /v1/config/helper?preview=true` by deleting).

The "every parameter a handler reads is declared" check parses the source of
every module the app registers routes from (the module list is read off the
router, never hand-kept) and sees each way a handler reads a parameter:
`request.query.get("x")`, `request.query["x"]`, `"x" in request.query` and
`parse_bool_param(request, "x", ...)`. With the refusal on, an undeclared read
would be a parameter no caller can send.

- Enforced by: `tests/test_openapi.py` (route↔spec completeness, committed
  YAML matches generator), `tests/test_spec_conformance.py` (field-granular
  responses; `::test_handler_query_params_are_specced` and
  `::test_query_param_gate_sees_every_read_form`, which plants an undeclared
  read of each form and proves the check fails),
  `tests/test_invariants.py::test_undeclared_query_param_refused`,
  `::test_declared_query_params_are_not_refused` (all routes)

## C-8 — Errors are JSON envelopes

All 4xx/5xx responses are `{"error": {"code", "message"}}` with a JSON
content type, so hactl never has to scrape HTML or plain text. That includes
an exception no handler caught: it is a 500 envelope naming the exception's
class, never its text, with the traceback in the log (D-23).

A config file the companion cannot read as config is the server's data, not a
server fault, and answers **422** on every route, not only on
`GET /v1/config/file` (D-13, D-23): not valid YAML, includes that form a cycle,
holds a value its own tag refuses (`!!int abc`, a date like `2026-13-45`), is
not UTF-8 text, or is a fixed-shape file (`automations.yaml`, `scripts.yaml`,
`template.yaml`, a helper file) whose top level is the wrong type. No error
quotes a value from the file or an absolute path of the server (D-32). hactl retries an idempotent
5xx three times, and a file does not parse differently the second time. The
mapping lives in middleware, so a new route inherits it.

- Enforced by: `tests/test_error_envelope.py` — every route in `ENDPOINT_META`
  is driven with its conformance probes against a config whose YAML files are
  all malformed, and again with every file the wrong top-level type, holding a
  value its tag refuses, or not UTF-8: no answer is a 5xx and every error is
  the envelope. Every fixed-file entry
  route, with only its own file broken, answers 422 (a create whose
  `configuration.yaml` cannot be read refuses earlier, with C-10's 400). An
  exception escaping a handler is a 500 envelope naming only its class.
  `tests/test_auth.py::test_error_responses_use_json_envelope` (401, 400)

## C-9 — The related-graph is reconciled against HA's own answer

`/v1/related/entity` computes relationships from the on-disk `.storage`
snapshot and config files — it does **not** ask HA. For any behaviour HA can
answer itself the expected value must be derived from HA at test time (TC-1),
never from a hand-authored fixture (a fixture and the code can be wrong
together — the original `related_fixture` failure class). So for a live
entity, the automation relations the endpoint reports must be a **superset** of
the automations HA's own `search/related` command reports for that entity —
companion may report *more* (e.g. Jinja-template references HA's static search
misses, the reason its boundary-aware matcher exists) but never *fewer* — and
it must invent no automation relation for an entity HA relates to nothing. This
is a named-example invariant (the one route where HA is a reachable oracle);
the hand-authored `related_fixture` remains valid only as a unit-test *input*.

- Enforced by: `tests/integration/test_related.py::TestRelatedEntityHAOracle::test_related_reconciles_with_ha_search_related`
  (computes HA's `search/related` answer live and reconciles the companion's
  against it; the fixture-shape/​auth Docker test `TestRelatedEntity` is not an
  oracle and does not satisfy this)

## C-10 — A create proves Home Assistant reads the file first

A route that creates a **new** definition in a file it chose by naming
convention (`template.yaml`, `scripts.yaml`, `automations.yaml`,
`<helper_domain>.yaml`) must first establish that `configuration.yaml` carries
a top-level key for that domain which `!include`s it, and must write to the
file the include actually names. Without that key HA never reads the file: the
write succeeds, the route answers `201 created`, and the entity never appears
(D46). Such a create is refused with 400 and writes nothing.

The domain key is matched the way HA matches it — `^<domain>(| .+)$`, so
`automation ui:` counts (`homeassistant.config.extract_domain_configs`).
Read/update/delete are deliberately **not** guarded: they act on entries that
already exist, and refusing them would strand a user cleaning up a file HA
ignores. Config layouts this cannot prove (`homeassistant: packages:`,
`!include_dir_*`, several candidate files) are refused with the reason named;
`PUT /v1/config/file` remains the escape hatch (C-6 validates the result).

**Amended after live-fire #105.** This paragraph used to end "they resolve the
target through the same function, so a create and the list that follows it can
never disagree about which file is real". Sharing one function did stop that
disagreement and caused a worse one: the read inherited the create's
*refusals*. For an inline domain, a directory include or a package the create's
question has no answer, so the read fell back to a conventional `<domain>.yaml`
that does not exist, and a domain holding three helpers listed as empty. Three
of HA's four wirings were invisible. What must agree is the ANSWER about a file
both paths touch — not the question each asks. See C-15.

**The same answer is askable before the write.** `GET /v1/config/wiring?domain=`
runs the identical resolution and returns the verdict: `wired`, plus either the
`file` a new entry would land in or the `reason` — byte-identical to the 400 the
create raises. Without it a client cannot keep its own promise that a preview
fails exactly where the confirmed run does (hactl H-2): the check lived inside
the create, so `helper create`'s dry run printed "would create" for all eight
helper domains on an instance whose `input_boolean:` is written inline — eight
confident previews, eight deterministic 400s. The alternative, re-deriving these
six rules in the client, is the four-copy contract drift this project has
already paid for once. Every domain a create route declares must be answerable
here, and the probe's verdict must **equal** that create's verdict on every
layout — asserted as equality over the create table, not as two hand-written
expectations free to drift apart.

- Enforced by: `tests/test_invariants.py::test_create_refuses_when_configuration_does_not_include_the_file`
  (sweeps every create route in the `FILE_WRITES` probe table),
  `::test_wiring_probe_agrees_with_the_create_it_predicts` (the equality, over
  the same table × wired/inline/absent layouts),
  `tests/test_wiring_route.py` (probe shape, refusal branches, and that probing
  writes nothing),
  `tests/integration/test_live.py::TestWiringProbeAgreesWithTheCreate` (the same
  equality against real HA, on the inline layout that produced the defect) and
  `tests/test_invariants.py::test_every_file_write_declares_a_wiring_stance`
  (canary: a new file-writing route must declare `wiring` or a
  `no_wiring_reason`), `tests/test_wiring.py` (resolution and refusal rules),
  `tests/integration/test_live.py::TestIncludeWiring::test_create_refuses_until_the_include_exists`
  (both directions against real HA) and
  `::test_labelled_domain_key_is_live_config` (HA is asked whether a labelled
  domain key really is config, and whether removing only the include really
  unloads the entity — the file on disk unchanged)

## C-11 — An include tag this build does not implement is an error, never a shrug

`yaml_resolver.INCLUDE_TAGS` enumerates every include-family tag the resolver
implements. A tag outside it that still claims to include content (anything
matching `!include*`) raises `UnknownIncludeTagError`, surfaced as 400 by
`server.unsupported_include_middleware` so every current and future route that
touches the config graph inherits it. Degrading is the bug: whatever the tag
names is then simply absent from the resolved tree, and a caller cannot tell an
empty directory from one that was never opened — that is how
`!include_dir_merge_list` made a whole split automation directory invisible to
`ent related`, `ref scan` and `config file` while every test stayed green.

`INCLUDE_TAGS | PRESERVED_TAGS` (`!secret`, `!env_var`, `!input`) is HA's entire
YAML vocabulary, so an unknown tag means an HA newer than this build, not an
exotic config. The other two tracks are deliberate: value-carrying tags keep
their directive text (`!secret home_lat` renders as `!secret home_lat`, never
the bare `home_lat`), and `resolve=false` stays available for any file the
resolver refuses.

**Preserving a tag is a property of the rendering, not only of the resolution.**
The directive was preserved correctly and then quoted on the way out, because a
Python `str` beginning with `!` is, to a YAML emitter, a string that has to be
quoted to stay a string. So resolved mode answered
`entity_id: '!input button_entity'` where the file says
`entity_id: !input button_entity` — a blueprint rewritten into one that triggers
on an entity literally named `!input button_entity`, still valid YAML, nothing
to complain about (live-fire finding #20; the same for
`Authorization: !secret tibber_token`). The file it was found in contains no
`!include` at all, so this was never include resolution going wrong: it was
every unknown tag in every file, and resolved mode's own help promises only to
resolve `!include`. `PreservedTag` carries the tag and its argument beside the
text and is registered on `RoundTripRepresenter` at import, so any dumper that
meets one — this resolver's, `routes/config.py`'s, `surgical.py`'s — emits the
tag. The half that has to keep being true is the *dump*, and a test that reads
the answer back with `yaml.safe_load` cannot see it: safe_load has no
constructor for `!secret`, so it passes only while the corruption is there.

- Enforced by: `tests/test_resolver.py::test_unresolved_tag_keeps_its_directive`
  (asserts the rendered text, and round-trips it back to a tag),
  `::test_input_tag_survives_a_file_with_no_include` (the reported shape: a
  blueprint with `!input` and no `!include`),
  `tests/test_resolver.py::test_unknown_include_tag_is_refused_not_degraded`,
  `::test_known_include_tags_still_resolve` (a guard that rejects everything is
  not a guard), `::test_unknown_include_tag_still_readable_unresolved`,
  `::test_preserved_tags_are_not_include_family` and
  `::test_known_include_tags_are_exactly_has_include_vocabulary` (canaries),
  `tests/test_refscan.py::test_scan_refuses_unknown_include_tag` and
  `::test_scan_still_follows_every_known_include_dir_tag`, and
  `tests/integration/test_live.py::TestIncludeWiring::test_unknown_include_tag_is_refused_by_a_live_route`
  plus `::test_home_assistant_refuses_any_tag_outside_its_vocabulary` (HA's own
  loader is asked to confirm the vocabulary is closed)

## C-12 — The response contract is field-level, on every route, both ways

Path-and-method presence is not a contract (TC-5). `test_openapi.py` proves
every route has a spec entry; that is compatible with a handler quietly adding,
renaming or dropping a response field. D45 is the proof it is not theoretical —
hactl's Go structs silently dropped the `reloaded` field the companion sent and
the spec documented, across four copies of the contract, because every
"contract" test checked paths.

So for **every** entry in `ENDPOINT_META`:

1. the route is driven against a real handler, and its response must validate
   against the spec's `response_schema` and carry **no undocumented field**,
   recursively (producer → spec);
2. every field the spec **documents** must be produced by at least one of that
   route's probes, or carry a written reason in `UNOBSERVED_FIELDS`
   (spec → producer). This is also what makes a probe non-vacuous: an empty
   `{}` response satisfies (1) and fails (2);
3. the covered set is **derived from `ENDPOINT_META`**, never hand-listed. A
   new route must be given a probe or an explicit exemption, and the suite is
   red until it is. A hand-maintained list of *covered* routes would drift
   silently (TC-7); a list of *exemptions* cannot, because the canary computes
   the complement.

Exemptions must be loud and enumerated, never silent. `UNDRIVEN` is currently
**empty** — every route is drivable in the unit tier, WireGuard included
(its `wg`/`wg-quick` calls and monitor registry are substituted; the field
contract on a real WireGuard stack is additionally checked by the `test-wg`
tier). Both exemption tables are kept honest from both sides: an entry naming a
route or field that no longer exists, or a field the probes now produce, fails
as stale.

- Enforced by: `tests/test_spec_conformance.py::test_every_endpoint_is_conformance_classified`
  (the canary), `::test_route_response_conformance` (both directions, one case
  per route), and `::test_unobserved_field_exemptions_are_for_known_routes`

## C-13 — A create never writes into a block it did not create

Home Assistant's unit of rejection in `template.yaml` is the **top-level list
item**. When one entity in a block fails validation HA drops the entire item:
its valid siblings do not go stale, they leave the state machine and come back
as `unavailable` with `restored: true`. Entities in a *different* item are
untouched. Measured against a live HA in both directions — four entities across
four items all registered (so repeating a domain at the top level costs
nothing), then one bad `device_class` added to the first item took that item's
good sensor down while the second item's sensor kept its value; repeated with
`select` options given as a YAML list, same result.

So `POST /v1/config/template` appends every entry as its own new top-level item
and never extends an existing one — not even a state-based block already
declaring the same domain, which is what it used to do. On a real instance that
block is the user's: the first `sensor:` block held two production sensors, the
first `binary_sensor:` block the flat's occupancy sensor, and a single bad
payload filed next to them would have darked all of them. A per-entry block
bounds the damage of a bad entry to that entry. A tool-owned block per domain
was rejected for the same reason — smaller blast radius, still not one.

There is no pre-write validity gate instead: `POST /config/core/check_config`
answered `valid` for both poisoned files above while HA's own setup logged
`Invalid config for 'template' at template.yaml` for them — entity-level
template schema errors surface when the platform sets up, not at config check.
A gate built on it would pass exactly the payloads that cause the harm. The
integration test asserts that `valid`, so the day HA can answer earlier is the
day the suite says so.

Which block an entry lands in is this invariant; how few bytes the write
disturbs is **C-14**, and the create inherits it — the new item is spliced in
rather than re-dumped, so a file whose sequence indent differs from the dumper's
does not come back reformatted around an entry added at its end.

Scope: this is a named example, not a sweep. The other creates append their own
top-level item already (`automations.yaml`) or write a key into a mapping-rooted
file (`scripts.yaml`, the helper files), so no shared item exists for them to
widen.

- Enforced by: `tests/test_templates.py::test_bare_item_gets_its_own_block`,
  `::test_two_bare_items_of_one_domain_do_not_share_a_block`,
  `::test_bare_item_create_only_appends_bytes`,
  `::test_full_block_create_only_appends_bytes`,
  `::test_bare_item_leaves_a_trigger_block_byte_identical`,
  `::test_create_falls_back_to_a_whole_file_write_on_a_layout_the_splice_cannot_cover`,
  and `tests/integration/test_live.py::TestTemplateBlockIsolation::test_a_created_entry_survives_a_poisoned_neighbouring_block`
  (HA restarted in place: the created entry comes up, the good neighbour of the
  bad entry does not)
## C-14 — A single-entry write rewrites only that entry's bytes

`POST`/`PUT`/`DELETE` on `/v1/config/{automation,script,template,helper}` change
one entry, so they change one entry's lines in the file and leave every other
byte exactly as it was. Comments, blank lines, line folding, indentation and
quote style elsewhere in the file survive verbatim; only the touched entry gets
tool-normalized formatting.

`POST /v1/ref/replace` is held to the same rule one level down. It rewrites
scalars at any depth in every file of the `!include` graph, so the unit it may
disturb is the **scalar**, not the entry. Only the matching token inside each
matching scalar's own source text changes. The scalar's quotes, block indicator,
escapes and folding are not re-emitted, and every other byte of every file is
left alone. This is the path `hactl ent rename --confirm` takes for its
reference rewrite. Until #88 it re-dumped every file it touched, the same defect
as P1 #4 on the one write route the first fix did not reach.

The defect this closes was not a misunderstood feature. All four route families
wrote their file back with a whole-document `yaml.dump(data, f)`, so one
confirmed automation write came back having reformatted ~34 unrelated real
automations (live-fire 2026-07-30, P1 #4) — semantically lossless, which is why
every value-level test in the suite stayed green, and still a defect: it
clobbers hand-maintained formatting and makes `git diff` on a config repo
useless. **The check is therefore on bytes, never on parsed values.**

`companion/surgical.py` performs the write as a line splice and *verifies it*:
the spliced text is re-parsed and compared against the tree the route meant to
write, and any disagreement — an unparseable result, an anchor whose definition
lived in the replaced entry, a layout the span arithmetic does not cover — falls
back to the whole-file dump. A fallback is never silent: the response carries
`reformatted: true` (absent otherwise, the same shape `reload_error` uses), so a
caller keeping its config in git is told the difference between "your entry
changed" and "the file was rewritten".

`surgical.splice_leaves` does the same for `ref replace`. It walks each
rewritten leaf's path through the composed node tree to its `ScalarNode`. A
scalar's marks are exact, unlike a collection's. It applies the substitution to
the raw source slice and verifies the whole spliced file the same way. It also
refuses when the raw slice and the parsed value disagree on how many tokens
they hold, as with a token split by an escaped line continuation or an anchor
name that matches. A file it cannot verify is re-serialized whole, and each of
that file's `changes[]` carries `reformatted: true`, in a dry run as well as on
apply.

`DELETE /v1/config/block` (D-11) removes one node, a key with its value or one
list item at any depth, and is held to this rule with **no fallback**
(`surgical.splice_out`). The span is the node's first line through its last
content line, plus the full-line comments directly above it at its own
indentation with no blank line between; the result is proven to parse to the old tree minus exactly that node,
with every byte outside the span the old byte. What cannot be proven so is a
409 `reformatted would be needed` naming why (a flow-style parent, a node that
shares its first line with its parent, an anchor the rest of the file aliases),
and nothing is written: the route exists to remove a key from a hand-maintained
`configuration.yaml`, where a re-serialized file is the defect itself.

A route that rewrites a whole file by nature (`PUT /v1/config/file`, whose
caller supplies the content) declares a `whole_file_reason` instead. The canary
enforces the choice.

- Enforced by: `tests/test_invariants.py::test_single_entry_write_leaves_every_other_byte_alone`
  (sweeps every route declaring `surgical`, and carries an anti-vacuity guard
  that re-runs the old whole-file writer on the same input and requires it to
  have damaged lines outside the edited region — so a fixture that is already in
  ruamel's canonical form cannot make the sweep pass against either writer) and
  `::test_every_file_write_declares_a_formatting_stance` (canary);
  `tests/test_surgical.py` (byte-level behaviour: comments between entries,
  block scalars, unicode, CRLF, indented sequences, and each fallback still
  producing correct content); `tests/test_refscan_splice.py` (the same for
  `ref replace`: a hand-maintained multi-entry file, several files across an
  `!include` graph, quoted/literal/folded/plain-multiline scalars, CRLF + BOM,
  aliases, merge keys, and the split-token and unquotable-replacement
  fallbacks); `tests/test_config_block_rm.py` (top-level, nested and list-item
  removals cut exactly their bytes; attached comments go, comments after a blank
  line stay; a `#` line inside a block scalar is not a comment; CRLF; the
  refusals that would need a reformat); `tests/integration/test_live.py::TestRefReplace::test_apply_changes_only_the_token_lines_and_ha_still_loads_the_file`;
  `tests/integration/test_live.py::TestSurgicalWrites`
  (a real HA loads the spliced file, and the same edit through HA's own
  `/api/config/automation/config/<id>` is shown re-serializing the whole file —
  the boundary of what this service can fix)

## C-15 — A read resolves where entries ARE; a write resolves where one may go

These are different questions and they have different answers. "Which files
hold entries for this domain?" has four answers on a real instance — the
`!include` target, the domain written out inline in `configuration.yaml`, the
members of a merging directory include, and the package files reached through
`homeassistant: packages:`. "Which single file may I append an entry to?" has
at most one, and for three of those layouts it has none.

A read route must answer the first question. It may not be narrowed by the
second: an entry the caller can see in their own config and cannot list is a
service reporting a configured instance as empty. `wiring.readable_domain_files`
is that resolution, and it is faithful to `annotatedyaml.loader` rather than to
an assumption — every `!include_dir_*` walks its directory recursively, skipping
dot-prefixed names and `secrets.yaml`.

A write route must answer the second, and where the two disagree it **refuses**
rather than following the read. The refusal is 409 and names the file, because
the entry does exist and the caller's next move is to open it. Narrowing the
read instead would be the cheaper fix and the wrong one — it is what live-fire
#105 was.

The line between them is the SHAPE of the file, not the wiring that reached it:
C-14 splices an entry into a document whose root IS the domain's collection, so
a member of `!include_dir_merge_named` / `!include_dir_merge_list` is as
writable as an `!include` target, while `configuration.yaml` and a package
file — which keep the collection under a key — and a `!include_dir_list` member
— which is one entry, not the collection — are readable and not writable by the
entry splice (D-25). A helper delete follows the read anyway (D-14):
`DELETE /v1/config/helper` removes an entry kept under a key through
`DELETE /v1/config/block`'s cut (C-14's proof, no fallback, `check_config`
before and after), not through the splice; every other refused write is refused
for PUT and DELETE alike.

**The law holds for every typed family, not for the one that was fixed.** It was
written for helpers, and automations, scripts and templates kept reading one
file through the create path's resolver: with `automation:
!include_dir_merge_list automations/` every automation read answered 404, and
with `script:` written inline the routes listed — and PUT and DELETE edited — a
leftover `scripts.yaml` Home Assistant does not load (#189). So the sweep is
derived from `ENDPOINT_META`'s typed tags, every read and write route × every
wiring layout, and a new typed route fails it until it is classified.

What is not resolved is refused, not guessed and not degraded (D-27, C-11's
rule for the graph): `!include_dir_named`, and `!include_dir_list` for a
mapping-shaped domain, take an entry's identity from the file rather than from
the document. For automations and templates a `!include_dir_list` member carries
its own `id:` / `unique_id:` and is resolved as a one-entry file. A read of a
domain wired through an unresolved tag answers 409 naming the key and the
reason; the conventional file answers only for an unwired domain. An include
the path guard will not follow (outside the config directory, `secrets.yaml`)
is refused the same way, naming the include, never skipped and never a 500.
Unreadable is not unwired either: a `configuration.yaml` or package file that
cannot be read as config is a 422 naming it (D-23), where it used to read as
"nothing here" and let the conventional file answer — and a create's duplicate
check pass. Packages are a mapping of package NAME to config in every form but
`!include_dir_named`, and are read in each of them. The helper routes keep the
older lenient fallback for unresolved includes — recorded as the sweep's one
exemption, with its reason (D-27).

The same reference reaches the same entry through every verb (D-26). The
automation GET matched the config id only while DELETE fell back to the alias
and then to a live entity_id, so a delete could act on a reference the read
answered 404 for — and, with the id removed by another writer in between, on a
different automation whose alias happened to be that string. GET, PUT and
DELETE now share one resolver: config id, entity_id and alias are matched at
once, one match acts, two or more are refused with 409 listing the candidates.

- Enforced by: `tests/test_c15_reads.py` (the sweep: every `ENDPOINT_META` route
  of the automation, script, template and helper families × include, inline
  with a leftover conventional file, merge directory, each of the five package
  forms, `!include_dir_list` and `!include_dir_named` — listed, readable, written
  or refused with the file named and the file byte-identical; the canary that
  classifies every typed route; unfollowable includes refused, broken package
  and configuration files a 422, a create of an id any package holds a 409), `tests/test_helpers_wiring.py` (all four helper wirings listed and
  readable, once per wiring; the update refused and naming the file for the
  two that keep entries under a key; a merge-dir member still writable; the
  unresolved tags carrying a stated reason; a domain wired twice not counted
  twice; and the recursive directory walk with its dotfile and `secrets.yaml`
  exclusions), `tests/test_wiring.py` (`strict` resolution),
  `tests/test_automations.py` (each reference form through each verb, ambiguity
  and unreadable states), `tests/test_helper_nested_delete.py` (the delete of a
  helper kept under a key, inline and in a package, and its refusals),
  `tests/integration/test_c15_wirings.py` (Home Assistant asked what it loads
  from a merge directory, a `!include_dir_list` directory, an inline `script:`
  beside a leftover `scripts.yaml` and a split template directory, and the
  routes answering exactly that), `tests/integration/test_c15_config_oracles.py`
  (HA asked what it loads from each package form and from a duplicate top-level
  key) and `tests/integration/test_helper_inline_delete.py` (the helper delete
  against HA)

## C-16 — The tunnel carries HA, from the tunnel address, and nothing else

The tunnel ends in the add-on's network namespace, so a tunnel peer reaches HA
only through the add-on's forward. That forward is a door into the instance, and
it stays the narrowest one that does the job: it listens on the tunnel's own
address and never on `0.0.0.0`, its target is HA core as the Supervisor reports
it and is not configurable from options, and it closes before the tunnel goes
down. HA's own auth is the only gate — the forward adds no trust and claims none.

- Enforced by: `tests/test_ha_forward.py` (bound sockets are exactly the tunnel
  address; target is `homeassistant:<core port>`; stop cuts open connections and
  the listener; `forward_ha` off starts nothing), `tests/test_wireguard.py`
  (stop closes the forward before `wg-quick down`), and `make test-wg`
  (HTTP + WebSocket through a real tunnel; unreachable after stop and when off)

## C-17 — A pasted config reaches wg-quick only as WireGuard

`vpn.config` is pasted by people into a single-line field. Whatever arrives is
normalized first, and everything downstream — validation, the DNS pre-flight,
the dyndns monitor, the persisted file — reads the normalized text, never the
paste. A line that is still not a section, a known key or a comment is refused
before `wg-quick` runs, and the refusal names the line number but never echoes
key material.

- Enforced by: `tests/test_wireguard.py::TestPasteShapes` (bare config, nested
  and flat setup snippets × intact, stripped, spaces, CRLF, NBSP+BOM),
  `::TestValidateRefusesNonWireGuard`, and
  `tests/test_wg_supervisor.py::TestReconcileReadsThePasteAsWgQuickWill`

## C-18 — A delete moves, never unlinks (except when the trash is emptied)

A route that removes a file or directory from `/config` (`DELETE
/v1/config/file`) moves it, with one `os.rename`, to
`.hactl_backups/trash/<trash_id>/<original relpath>`, and writes
`.hactl_backups/trash/<trash_id>.manifest.json` listing every moved entry with
its size and sha256 (a symlink with its target text). No route calls an
unlink-family function on a path outside `.hactl_backups`, and inside the trash
the only removal is `rmdir`, which cannot take a non-empty directory: it clears
the empty scaffolding of a move that was refused, moved back or restored
(C-20). The one `rmdir` outside the backups is a restore taking back the empty
parent directories that same request created, when it is refused or moved
back; nothing that was there before the request is ever removed.

**The one exception: `POST /v1/config/trash/empty` (D-12).** It is the only
route that deletes, and it deletes only inside the trash:

- every path it touches is joined below the trash's **realpath** and checked
  by its normalized text to lie strictly inside it (`trash._below`); a trash
  that resolves outside the config directory is refused (409);
- it selects only trash-id names (`<id>/`, `<id>.manifest.json`,
  `<id>.restored.json`), and only those at least `older_than_seconds` old by
  the manifest's `created` (a record's `created` likewise); a batch whose
  manifest cannot be read or trusted is aged by its directory's own `lstat`
  mtime (the manifest file's when there is no directory), a record by its own;
- it walks by `lstat` and removes by `unlink`/`rmdir` only, bottom-up: a
  symlink is unlinked as the link and never followed, wherever it points;
- a directory on another device inside a batch (a mount) is refused before
  anything goes (409), and entered nowhere;
- a failure halfway is a 500 naming what was emptied before it; the batch's
  directory goes before its manifest, so a half-emptied batch is still listed.

It needs an explicit `dry_run: false`; the dry run lists the same batches,
records and bytes. No `check_config` runs (Home Assistant never loads the
trash) and nothing is backed up (C-5).

A rename is atomic on one filesystem and impossible across two. There it fails
with `EXDEV`, and the route answers 409 with nothing moved. The same holds for
every other `OSError` (a busy, read-only or unpermitted path). A
copy-then-unlink fallback is absent by design: it is the only way a move could
lose data halfway, and it is what `shutil.move` does silently. A mount inside a
directory being moved is refused before anything moves, for the same reason,
and so is a trash on another device than the path (asked of `st_dev` up front,
so the dry run refuses where the apply would). Observed on the integration rig
(2026-11-29): `/config` and `/config/.hactl_backups` are one device and a
moved file keeps its inode. The real add-on maps `homeassistant_config` as one
bind mount (`config.yaml`), which is read from the source, not observed; the
code does not depend on the answer, since it refuses `EXDEV` either way.

The path is resolved with its PARENT confined and its leaf not followed
(`pathguard.confine_leaf`): `rm link.yaml` moves the link, never
`configuration.yaml`; a symlink inside a moved tree moves as the link. Refused,
in the dry run and the apply alike: everything C-3 denies; any `.hactl_backups`
directory (backups and trash); at the config root, Home Assistant's own files
(`configuration.yaml`, `automations.yaml`, `scripts.yaml`, `scenes.yaml`,
`home-assistant_v2.db*`, `home-assistant.log*`, `.HA_VERSION`) and directories
(`deps/`, `hactl/`, and `custom_components/`, `www/`, `blueprints/` until a
reference check exists); a directory holding any refused path; a plain
`!include` target, or a directory holding one (C-15's write half: Home
Assistant fails to load without it); a directory over 5,000 files or 500 MB
(`trash.MAX_FILES`, `MAX_BYTES`). A member of an `!include_dir_*` tree is
loaded but optional, so its removal is validated (C-6). A path the include
graph does not load moves without validation, so an already-broken config does
not block unrelated cleanup (C-6 says how a loaded one is validated).

- Enforced by: `tests/test_invariants.py::test_every_delete_declares_what_it_removes`
  (the canary: a DELETE declares `removes_path` or is a `surgical` entry
  delete), `::test_an_applied_write_never_unlinks_what_it_did_not_create` (over
  every file writer: nothing pre-existing vanishes except into the trash,
  byte-identical, and no unlink-family call outside the backups; for a removal,
  the manifest lists exactly what moved; for the trash empty, every unlink and
  rmdir lies inside the trash and its probe's batch is gone), `::test_a_refused_rename_moves_nothing_and_copies_nothing`
  (`EXDEV` and `EBUSY`: 409, disk unchanged, no copy call);
  `tests/test_config_rm.py` (traversal, symlinks, the refuse list, the include
  graph, the cap, the failed rename); `tests/test_config_trash.py::test_a_refused_restore_takes_back_the_parents_it_created`,
  `::test_a_refused_rename_restores_nothing_and_takes_back_its_parents` (the
  one `rmdir` outside the backups); `tests/integration/test_live.py::test_config_rm_*`
  (one device and the inode kept, a missing `!include` target invalid per
  `check_config`, a breaking `packages/` member moved back, an unloaded tree in
  the trash with its manifest); `tests/test_config_trash_empty.py` (age
  selection, damaged batches by mtime, records, symlinks unlinked never
  followed, a batch directory that is a link, non-id names untouched, a trash
  outside the config refused, another device refused, strict body types, a
  failure halfway); `tests/integration/test_live.py::TestConfigTrash::test_trash_empty_after_an_rm`

## C-19 — A search widened past the config graph never widens the write

`sources` lets the `ref` routes search two places the `!include` graph does not
reach: ESPHome node configs (`esphome`) and config-entry options (`entries`).
Neither is ever written. An ESPHome edit changes nothing until the node is
recompiled and flashed. HA owns `.storage` in memory and overwrites the file,
so the only write path for an option is the integration's options flow. A write
route that searches them reports each hit there in `unwritable`, with the
rewrite it would have made and the reason, and writes the `config` half only.
A dry run reports exactly what the apply will. A client that promises a
complete rename has to refuse while `unwritable` is non-empty, because the old
id is still live in those places.

The default is part of the rule. A request that does not name `sources` is
answered byte for byte as before the parameter existed, with neither new
fields nor new hits, because hactl's policy enforcement computes verdicts from
that default answer (decided 2026-11-26). An unknown, empty or blank source
name is a 400, never a quiet config-only answer to a search the caller believes
was wider.

Every `ref` route takes `sources`: `grep`, `scan`, `entities` and `replace`.
Which entries a route reads follows from what it sends back. `scan` and
`replace` report only the caller's own target, so they read every entry.
`grep` and `entities` return text they found (`entities` every entity-shaped
token), so over `entries` they read the helper domains only and say so in
`searched` (`scope: helpers`): another integration's options can hold a
credential with an entity-shaped fragment (D-6, D-10). Each answer to a request
naming `sources` carries `searched`, the scope its verdict covers.

This is C-15's split, read resolves where entries are, write where one may
go, extended past the config graph. It is a rule of its own because it governs
a different axis: C-15 decides which config file a write may target, while
this decides whether a source may be written at all.

- Enforced by: `tests/test_invariants.py::test_every_sources_route_is_swept`
  (the canary: every route declaring `sources` defaults to `config` and is in
  the sweeps; a file writer declaring it needs a `widened` probe),
  `::test_omitted_sources_answers_as_before_the_parameter`,
  `::test_an_unknown_source_is_refused`,
  `::test_a_widened_write_writes_only_config_and_reports_the_rest`;
  `tests/test_refsources.py::test_replace_reports_esphome_and_entries_as_unwritable_and_writes_neither`,
  `::test_replace_without_config_writes_nothing`,
  `::test_omitted_sources_is_the_old_response_byte_for_byte`,
  `::test_entities_over_entries_reads_helper_options_with_the_entry_identity`,
  `::test_entities_never_return_an_entity_shaped_credential`,
  `::test_entities_over_esphome_reads_the_node_files_only`,
  `tests/integration/test_refsources.py::test_entities_enumerates_the_esphome_node_and_the_helper_options`

## C-20 — A restore never overwrites, and trusts nothing the trash says

`POST /v1/config/trash/restore` moves a batch back with the same single
`os.rename` C-18 moved it with, and fails the same way: `EXDEV` or any other
`OSError` is a 409 with nothing restored, never a copy. It never writes over
anything: a path that exists again (`lexists`, so a dangling symlink counts) is
a 409, asked in the dry run and again right before the rename. Python has no
`RENAME_NOREPLACE`, so a path created in the instant between that last check
and the rename would be replaced; the window is the same one C-6's move back
has (D-8).

The trash lives in `/config`, where the File editor and a Samba share can
change it, so the manifest and the tree are untrusted input. A restore
refuses, in the dry run and the apply alike: a missing or unparseable
manifest, one naming another id, a field of the wrong type, an entry outside
its path; a tree that disagrees with the manifest (an entry missing, added,
of another kind, resized, a symlink pointing elsewhere) or a file whose sha256
differs; a path or an entry C-18 refuses to remove (everything C-3 denies, the
backups, Home Assistant's own files, `hactl/`); a path whose parent resolves
through a symlink. The listing (`GET /v1/config/trash`) shows a damaged batch
with its `problem`, never hides it, and compares presence, kind and size only;
the sha256 check is the restore's.

Missing parent directories are recreated, since every ancestor of the original
path existed when it was removed. Refused: an ancestor that is a file or a
symlink now, and an ancestor another batch holds (recreating it would make
that batch unrestorable; the 409 names the batch to restore first). A refused
restore takes back the parents it created (C-18's one `rmdir` outside the
backups).

A restore that succeeds clears the batch's empty scaffolding and renames its
manifest to `<trash_id>.restored.json`: the record of what came back, kept,
never listed, never reused as an id; a second restore of the id is a 409.

- Enforced by: `tests/test_invariants.py` (the restore is a gated `FILE_WRITES`
  probe with `restores_path`: C-4's omitted-dry-run sweep, C-5's bytes-kept
  branch, C-18's never-unlink sweep with the record kept and the scaffolding
  gone, the refused rename over `RENAMERS`; `::test_a_restore_is_swept` is its
  canary), `tests/test_config_trash.py` (the round trip byte-identical for a
  file, a dir and a symlink, the inode kept; occupied as a file, a dir and a
  dangling symlink, and created during validation; every manifest and tree
  damage; the sha mismatch the listing cannot see; the refused paths; the
  parents; a restored id), `tests/integration/test_live.py::TestConfigTrash`
  (the inode kept on the rig; a validated `packages/` member restored with the
  config valid)

## C-21 — A tunnel that should be up is never given up on

With `vpn.enabled` on and a usable config, a start that fails on something that
can pass by itself (DNS, `wg-quick up`) is repeated until it works, and whatever
runs after a start at boot (the endpoint monitor, the HA forward) runs after a
late one too. Only "VPN off", "no config", "config refused" and an explicit
`POST /v1/wireguard/stop` end it. The tunnel is often the only way in, so nobody
may be able to restart the add-on. An interface counts as a started tunnel only
when `wg-quick up` finished: a run killed by the timeout has its interface
removed, or the next attempt would take the remains for a success. Startup
attempts and REST starts and stops of one tunnel take turns, whether or not a
retry is running: a stop during a start would otherwise find half a tunnel.

- Enforced by: `tests/test_wg_supervisor.py::TestStartupRetry`,
  `tests/test_wireguard.py::TestRoutesDuringStartupRetry`, `tests/test_main.py`,
  and `make test-wg` (an add-on start with DNS down; the tunnel and HA behind it
  are reachable once DNS is back, with no REST call and no restart)

## C-22 — A write lands whole, one at a time, and its undo never erases another write

**Whole or not at all.** Every byte this service writes to a file goes through
`atomicio.atomic_write`. It writes a temp file in the target's directory
(hidden, not `*.yaml`, so no `!include_dir_*` loads it), fsyncs it, gives it
the target's mode and owner, and renames it over the target with
`os.replace`. A write that fails (ENOSPC, EIO, a killed process) leaves the
target as it was and the temp file gone. The route answers a JSON 5xx naming
the file and the error, never a truncated file and a `text/plain` 500. A
config file is never opened for writing in place. Moves into and out of the
trash were already whole, since they are one `os.rename` (C-18, C-20).

**One at a time.** Every request to a file-writing route holds the app's one
write lock (`writelock`, D-18) for its whole handler: read, plan, backup, write,
`check_config` before and after, rollback, reload. Dry runs hold it too. Which
routes those are is derived: every PUT/POST/DELETE route except
`writelock.SERVICE_ROUTES`. A new mutating route is therefore locked until
someone decides it writes no file. Read routes never wait for it. A request
that cannot get the lock within 20 s answers 503 with `Retry-After`, nothing
written (D-20).

**The undo never erases a write it did not make.** Inside the companion the
lock makes this impossible: no other write runs between a write and its
rollback. A writer outside the companion can still change the file, since
Home Assistant's UI writes `automations.yaml` too (hactl H-26: hactl is never
the only caller). So a write records the sha256 of what it put on disk, and a
rollback restores the backup (or removes the new file) only while the file
still has that hash. Otherwise it refuses with 409. The message keeps the
validation lines and names the backup, and the other writer's bytes stay
(D-21). A trash move back that finds the path again refuses the same way.

- Enforced by: `tests/test_write_safety.py::test_no_file_is_written_outside_atomic_write`
  (an AST scan of `src/companion`: no `open(..., "w")`, `write_text`,
  `write_bytes`, `shutil.copy*`, `os.replace` or raw `os.open` outside
  `atomicio.py`; the one allowance, the build-time spec writer, has its reason),
  `::test_atomic_write_*` (old or new bytes, never a mix; mode kept; temp file
  gone; a symlink refused),
  `tests/test_invariants.py::test_the_write_lock_covers_exactly_the_file_writes`
  (the derived set equals `FILE_WRITES`, the service set `SERVICE_ENDPOINTS`),
  `::test_every_file_write_waits_for_the_write_lock` (every FILE_WRITES route,
  applied and dry run, does nothing while the lock is held, then completes),
  `::test_reads_never_wait_for_the_write_lock` (every GET route),
  `::test_a_rolled_back_write_never_erases_a_write_queued_behind_it` (every
  FILE_WRITES route queued behind a `PUT /v1/config/file` of the file it writes,
  which `check_config` then rolls back: the disk ends exactly as if that write
  had never been made),
  `::test_a_failed_write_leaves_every_file_intact` (every FILE_WRITES route
  with ENOSPC injected into its write: JSON 5xx, every file outside the backups
  byte for byte as before),
  `tests/test_write_safety.py::test_the_reported_race_no_longer_erases_the_queued_create`
  (#187's reproduction), `::test_a_rollback_never_overwrites_a_write_made_outside_the_companion`
  (409, the outside bytes kept, the backup named), `::test_a_new_file_changed_outside_is_not_removed_by_the_rollback`,
  `::test_a_block_removal_rollback_never_overwrites_a_write_made_outside` (the
  guard `DELETE /v1/config/helper` shares), `::test_a_removal_whose_manifest_cannot_be_written_is_moved_back`,
  `::test_a_write_that_cannot_get_the_lock_answers_503_and_writes_nothing`

## C-23 — One include graph, read by Home Assistant's rules

Every reader of the include graph takes its rules from `companion.includes`
(D-28): which tags exist (`TAG_RULES`), which files a directory include loads
(`dir_members`: recursive, `*.yaml`, dot-names and `secrets.yaml` skipped),
where a member's content lands, how a domain key's include holds entries
(`entry_kind`), and the walk itself (`walk`). Those readers are `ref scan`,
the load graph and mounts behind `config rm` / `block rm`, the
`config file?resolve=true` resolver, the C-15 domain read and `ent related`'s
automation attribution and co-occurrence rows (D-31). An include is joined to the directory of the name the
chain used, not the real file's (a symlinked includer), and a directory
include never loads a member listed as `secrets.yaml`; both were observed in
Home Assistant, not assumed. The joined path is never normalized: `..` behind a
directory symlink is the parent of where the link points, as the kernel
resolves it (observed), and confinement checks that same path. A member that
is `secrets.yaml` under another name is loaded by HA but refused by the path
guard (C-3): readers record it as skipped rather than fail the whole read. Where readers differ on purpose, the difference is a parameter of the
one walk: `once` (each file once, or once per mount), `parse` (the plain
loader for the load graph, since HA refuses a tagged merge key; the
merge-tolerant one for search) and the observer (what a skipped or followed
include records).

`ref replace` records every mount for `changes[].include_chains` before it
edits an entry id. The paths to a shared file can differ even when its bytes
are read, counted, backed up and rewritten once. The mount limit applies
before any write, on dry runs and on apply.

- Enforced by: `tests/test_includes.py` (every reader against one fixture with
  every tag, a symlinked includer, a directory symlink with `..` one and two
  levels up, hidden files and directories, a `.yml` member, a target outside
  the config directory, a cycle, a `secrets.yaml` member and a member linked
  to one: same files, same resolved content; `entry_kind` table;
  `::test_no_module_but_includes_spells_a_directory_include_tag`, a
  token scan of `src/companion` — equal to or starting like a directory tag —
  proven red by planted copies),
  `tests/integration/test_include_dir_oracle.py` (the rules asked of a live
  Home Assistant: `sub/secrets.yaml` not loaded;
  `TestIncludeContextMatchesHomeAssistant`,
  `TestDotDotThroughADirectoryLinkMatchesHomeAssistant`,
  `TestSecretsUnderAnotherNameMatchesHomeAssistant`)

## C-24 — Routes depend on the core, never the other way, and never on each other

`companion.routes.*` may import any core module; no core module imports a
route module (only `server` registers them), and nothing but the entry point
imports `server` — its exemption would otherwise also cover a core → `server`
→ routes chain; route modules never import each other; `companion.domains`, which holds every domain name, conventional file
and shape the routes and the core share, imports nothing from the package.
`RouteDef` is defined once, in `companion.routes` (D-29). A name two route
modules need goes to a core module or to `domains`, which is how
`blockrm` → `routes.helpers` (a cycle) and `routes.wiring` → four sibling
route modules were removed.

- Enforced by: `.importlinter`, run by `make lint` and the CI lint job
  (`lint-imports`), and `tests/test_layering.py` (the tree keeps the contract;
  each of the four contracts goes red on a copy with one forbidden import
  planted, two of them the imports D-29 removed)

## C-25 — A split changes no loaded value

`POST /v1/config/split` moves one top-level block into a file of its own. It is
refused unless the new file parses to exactly the value the key had, and the
old file to its old tree with that value replaced by the include, every key in
the same order (D-33). The bytes are the block's own, less their indentation;
nothing is re-emitted and there is no whole-file fallback. A block whose text
would mean something else in another directory (a relative `!include`, a
`!secret` another `secrets.yaml` could answer) keeps its directory. The target
is never a file that exists or that an include would load a second time.

Both files are written or neither: the new one first, which nothing loads until
the old one names it.

- Enforced by: `tests/test_config_split.py` (every refusal with the disk
  unchanged, both texts byte for byte, `::test_a_new_problem_or_a_dead_check_undoes_both_files`,
  `::test_a_failing_second_write_removes_the_first`),
  `tests/integration/test_live.py::TestConfigSplit` (Home Assistant's own check
  before and after)

---

Client-side counterparts (retry idempotency, CLI confirm gate, vendored-spec
drift) live in the hactl repo's `INVARIANTS.md`.
