"""Catalog promotion (`CatalogTransferController`, `/v1/catalog`).

Moves user tables (identity, columns as stored) and pipelines from one
ADAS environment to another as a versioned **bundle**: export on the source,
import on the target. The API is shaped like deployment manager's config
export/import — the export selection in a JSON body, the import as a multipart
upload with `resolution_policy` (and `acknowledge_reused_names`,
`include_access`) as query parameters, and a preview twin for each call — so one admin UI drives both
services alike.

Three of the four tools write nothing and register under `limited`:
`adas_preview_catalog_export`, `adas_export_catalog` and
`adas_preview_catalog_import`. Only `adas_import_catalog` creates or updates
anything, so it alone is `full`-only. The backend authorizes all four on its own: export
needs `REGISTRY_READ` (plus `TABLE_GET` per table, sensitive clearance per
table with a sensitive column, and no column hidden by a column policy; a
pipeline exported with `dependencies: false` checks none of its tables), both import calls need `TABLE_CREATE` (plus
`TABLE_MODIFY`, `REGISTRY_ADMIN` and `TABLE_SENSITIVE` as the bundle requires;
an `OVERWRITE` update needs `TABLE_MODIFY` on each table it updates and
`TABLE_SENSITIVE` on a table where it marks a column sensitive, globally or
granted on that table).
Carrying access (`include_access`) additionally needs global `TABLE_GRANT`, on
export and import alike; an import still needs `TABLE_CREATE` even for a bundle
that carries only access.

An existing object changes only under `resolution_policy=OVERWRITE`, and only
where ADAS's own mutation paths can do it safely: it adds columns, updates
table and column metadata (`sensitive` only from false to true) and
re-declares a pipeline. It keeps each environment's own tuning (every
`advanced` member, `trigger.cron`, table `ttl`, the deployment binding while
the preset is unchanged), and refuses (`FAIL`) any difference it cannot
apply: a column's type, nullability or enum values, a table's write mode or
frozen keys, a pipeline's kind or target. `SKIP_IF_EXISTS` keeps an existing
object as it is and `FAIL_IF_EXISTS` refuses the import.

What a promotion never does, whatever the tool:
  - **drop, rename or retype anything**, or loosen a column's sensitivity.
    A column only the target has stays.
  - **carry access unless asked.** Without `include_access` the bundle holds
    no access entries, row policies or column policies, and every imported
    table starts ungranted: grant each source on the target afterwards, one
    role at a time (`PUT /v1/tables/{name}/access?role={role}`, which this
    server does not wrap); an enrichment follows its source's read access and
    takes only `write`/`modify` of its own. With `include_access` on the export
    the bundle carries an `access` member, each covered table's per-role
    entries (system tables included), and with `include_access` on the import
    those entries are written last, in one transaction. Role names and
    row-policy literals are copied as they are and may mean something else on
    the target, so review the import preview's `access` before importing.
  - **remove an access entry.** Roles the bundle does not name keep theirs;
    remove one with `DELETE /v1/tables/{name}/access?role={role}` (not wrapped).
  - **carry instance settings.** `app-routes` and `sessions-source` belong to
    the instance: an imported `dial_app_route` pipeline previews
    `armable: false` naming `app-routes` until its pair is allowed there
    (`adas_replace_setting`).
  - **write a system table.** `dial_usage_log`, `rate_analytics` and
    `dial_usage_log_payload` travel **by name only**, under
    `required_system_tables`: import checks that each exists on the target as
    an ACTIVE system table, and writes nothing to it but, under
    `include_access`, the bundle's access entries for it.
  - **enable a pipeline.** Every created pipeline lands disabled, and so does
    an enabled aggregate an `OVERWRITE` import re-declares; an `enrich`
    pipeline it re-declares keeps its `enabled` state. Arming is a separate
    `adas_patch_pipeline` with `{"enabled": true}`.
  - **carry runner state or data.** Aggregates rebuild from zero once armed,
    rows an `enrich` pipeline already wrote keep their values after a
    re-declaration, and a data-sync backfill is a separate step.

The full operator sequence is ADAS's `docs/catalog-promotion.md`.
"""

from __future__ import annotations

import inspect
import json
from typing import Any

from mcp.server.fastmcp import Context, FastMCP

from ..client import get_client
from ..errors import MissingAuthError, invalid_argument, structured_error

_COMPONENT_TYPES = ("table", "pipeline")


def _export_body(
    components: list[dict[str, Any]] | None, include_access: bool
) -> dict[str, Any]:
    """Validate the component selection and build the `ExportRequest` body.

    Only `type` and `name` are checked here. The selectors (`dependencies`,
    `access_only`, `roles`) pass through as given, since ADAS owns their rules.
    `include_access` is sent only when true, since ADAS defaults it to false.
    """

    body: dict[str, Any] = {"include_access": True} if include_access else {}
    if components is None:
        return body
    if not isinstance(components, list):
        return invalid_argument("components must be a list of {type, name} objects")
    for index, component in enumerate(components):
        if not isinstance(component, dict) or not component.get("name"):
            return invalid_argument(
                f"components[{index}] must be an object with a name"
            )
        if component.get("type") not in _COMPONENT_TYPES:
            return invalid_argument(
                f"components[{index}].type must be one of {', '.join(_COMPONENT_TYPES)}"
            )
    return {"components": components, **body}


_EXPORT_ARGS_DOC = """
    Arguments:
      - `components` — the objects to export, each `{"type": "table" |
        "pipeline", "name": "..."}`. Omitted or empty, it means **everything
        exportable**. A component may narrow what it carries with a selector:
          - `"dependencies": false` (pipeline only) — the pipeline alone, without
            its inputs, target or the enrichments it reads. The import then
            needs each of them ACTIVE on the target (or in the bundle), else
            the pipeline entry is `FAIL`; only a missing table that an SQL
            statement's `FROM` reads instead leaves it `CREATE` with
            `armable: false`.
          - `"access_only": true` (table only, needs `include_access`) — only the
            table's access entries, with no definition and nothing connected. The
            import writes them onto the table the target already has.
          - `"roles": ["..."]` (table only, needs `include_access`) — only the
            listed roles' entries. A role with no entry on the table is a 404.
        A component that another component's closure reaches travels as that
        closure decides. A selector on the wrong type, or an empty `roles`, is a
        400; `access_only` or `roles` without `include_access`, or one object
        named twice with different selectors, is a 422 `catalog_export_invalid`.
      - `include_access` — optional, default false; also carry each covered
        table's access entries (privileges, row policies, column policies),
        system tables included. Needs global `TABLE_GRANT`. Only what a `PUT` of
        the entry would accept now travels; anything else stays behind, and the
        export preview's `access[].left_behind` is the **only** report of it. A
        column policy naming an enrichment (`<enrichment>.<column>`) pulls that
        enrichment, and the pipeline that fills it, into the export. With it, a
        system table (e.g. `dial_usage_log`) may be named in `components` to
        export its access; without it, naming one is a 422.
    For the exact member list, call `adas_describe_schema` with
    `type_name="ExportRequest"` (and `"ExportComponent"`).
"""


async def adas_preview_catalog_export(
    ctx: Context,
    components: list[dict[str, Any]] | None = None,
    include_access: bool = False,
) -> dict[str, Any]:
    """List what a catalog export would carry, and why, without the bundle itself.

    **Writes nothing.** Takes the same selection as `adas_export_catalog` and
    resolves the same dependency closure, so call this first: it shows what
    the closure pulled in before you fetch a bundle that can run to hundreds of
    kilobytes.

    Everything exportable means every ACTIVE user table and every pipeline that
    reads no OTLP landing table.
    {args}
    The closure runs in both directions: a table pulls in its `source_table`
    and every pipeline that targets it; a pipeline pulls in its inputs and its
    target; both pull in every enrichment a pipeline reads, including one named
    only as an `"<enrichment>.<column>"` token inside a filter or measure.

    Returns: `{objects: [...], required_system_tables: [...], skipped: [...],
      access: [...]}`.
      `objects` holds the tables and pipelines, in dependency order, each
      `{type, name, description, reason}`; `reason` is `selected` or the dependency
      that pulled the object in (e.g. `source_table of usage_sentiment`, or
      `column policy of <table>` for an enrichment an access entry names). An
      access-only table is not listed here, only under `access`.
      `required_system_tables` are the system tables the bundle would require on
      the target rather than carry, each with the `reason` it is needed (`access`
      when only exporting everything with access covers it). `skipped` lists
      what an export of everything leaves out, with
      `reason` `otlp`, `pending`, `failed`, `unresolvable` or
      `dependency_skipped`.
      `access` is present with `include_access` only: one `{table, roles,
      left_behind}` per table that carries access or leaves some behind, where
      `left_behind` holds each `{role, entry, error}` that will not travel. Read
      it before promoting: neither the bundle nor the import mentions it.

    Errors (ADAS's own code is in `details.error`):
      - `not_found` (404) — a named table that does not exist or that the
        caller may not get (`not_found`), or a named pipeline that does not
        exist (`unknown_pipeline`).
      - `invalid_argument` (422 `catalog_export_invalid`) — a selection that
        names a system table without `include_access`, or that names, or whose
        closure reaches, an OTLP landing table or a pipeline reading one, or a
        PENDING or FAILED table. An access-only table and a pipeline exported
        with `dependencies: false` walk no closure, so they are exempt. A
        closure that reaches a system table is not an error: the table is
        listed under `required_system_tables`.
      - `permission_denied` (403 `column_not_entitled`) — a bundle table has
        a column a column policy hides from the caller (checked first, so it
        wins); (403 `sensitive_column_not_entitled`) — a bundle table has a
        sensitive column the caller may not see. Columns are never silently
        dropped. Exporting everything includes the enrichments of every
        source the caller may get, so either can come from one of those.
      - `permission_denied` (403 `forbidden`) — `include_access` without
        `TABLE_GRANT`.
      - `invalid_argument` (422 `catalog_export_empty`) — an access-only table
        with no entry the export can carry.

    Related: adas_export_catalog, adas_preview_catalog_import.

    Examples:
      (no arguments — preview an export of everything)
      components=[{"type": "table", "name": "usage_sentiment"}]
      components=[{"type": "pipeline", "name": "turns_rollup"}, {"type": "table", "name": "turns"}]
      components=[{"type": "pipeline", "name": "sentiment_enrich", "dependencies": False}]
      include_access=True
      components=[{"type": "table", "name": "usage_base", "access_only": True, "roles": ["analytics-viewers"]}], include_access=True
    """

    body = _export_body(components, include_access)
    if "error" in body:
        return body
    try:
        return await get_client().request(
            "POST", "/v1/catalog/export/preview", json=body, ctx=ctx, require_auth=False
        )
    except MissingAuthError as exc:  # pragma: no cover - require_auth=False
        return structured_error("unauthenticated", str(exc))


async def adas_export_catalog(
    ctx: Context,
    components: list[dict[str, Any]] | None = None,
    include_access: bool = False,
) -> dict[str, Any]:
    """Export a catalog bundle: the selected tables and pipelines with their dependency closure.

    **Writes nothing.** The selection and the closure are exactly those of
    `adas_preview_catalog_export`; preview first when you are not sure what the
    closure will add. Omitted or empty `components` exports everything
    exportable, which can run to hundreds of kilobytes, so select what you mean
    to promote.
    {args}
    The returned bundle is meant to be passed **unchanged** as `bundle` to
    `adas_preview_catalog_import` / `adas_import_catalog` on the target
    environment. ADAS binds it strictly: an unknown or misspelled member at any
    depth is a 400, so do not add, rename or annotate fields. Edit only values
    you mean to change.

    Bundle shape (`format: "adas-catalog"`, `format_version: 4`; version 4
    adds the `access` member, version 3 a transform's `route` and
    `advanced.input_token_budget`. An older ADAS refuses a newer version with
    `catalog_bundle_version_unsupported`, while version 1 to 3 bundles still
    import here):
      - `tables[]` — `{table, schema}` in request shape. Columns travel
        exactly as stored, provenance columns included, and `ttl` as its
        `column`, `interval` and `unit` alone. No grants (those
        travel under `access`). An
        enrichment ADAS laid out aligned travels without `partition_by`, its
        hidden alignment column or `layout`: import's define-schema re-derives
        the layout from the target's source (an adopted, visible alignment
        column travels as an ordinary column and is adopted again).
      - `pipelines[]` — `{pipeline, exported_enabled}`: the `view=source`
        projection without `generation`, `state`, `enabled` and timestamps.
        `exported_enabled` is informational; import always creates the
        pipeline disabled.
      - `required_system_tables[]` — the names of the system tables the closure
        reaches, the selection names, or whose access the bundle carries, e.g.
        `["dial_usage_log"]`. A pipeline exported with `dependencies: false`
        brings none in. Import checks they exist and never changes their
        definition.
      - `access` — with `include_access` only: `{table: {role: {privileges,
        rows, columns}}}`, in the shape `GET /v1/tables/{name}/access` returns
        one role's entry. A table key the bundle does not carry must exist on
        the target. Imported only with `include_access`, ignored otherwise.
        Treat a bundle carrying it as access configuration: it says which roles
        may read what.
      - `skipped[]` and `exported_at`.

    A bundle imports into the same or a newer ADAS; an older one refuses a
    newer `format_version` with 422 `catalog_bundle_version_unsupported`. It
    also imports back into the environment that wrote it: under `OVERWRITE`,
    every table and pipeline of an unchanged bundle is `SKIP`.

    Returns: the bundle object. Errors are those of `adas_preview_catalog_export`.

    Related: adas_preview_catalog_export, adas_preview_catalog_import,
      adas_import_catalog.

    Examples:
      components=[{"type": "table", "name": "usage_sentiment"}]
      components=[{"type": "pipeline", "name": "turns_rollup"}]
      components=[{"type": "pipeline", "name": "sentiment_enrich", "dependencies": False}]
      components=[{"type": "table", "name": "usage_sentiment"}], include_access=True
      components=[{"type": "table", "name": "dial_usage_log"}], include_access=True
    """

    body = _export_body(components, include_access)
    if "error" in body:
        return body
    try:
        return await get_client().request(
            "POST", "/v1/catalog/export", json=body, ctx=ctx, require_auth=False
        )
    except MissingAuthError as exc:  # pragma: no cover - require_auth=False
        return structured_error("unauthenticated", str(exc))


def _import_request(
    bundle: dict[str, Any],
    resolution_policy: str,
    acknowledge_reused_names: bool,
    include_access: bool,
) -> tuple[tuple[dict[str, Any], dict[str, Any]] | None, dict[str, Any] | None]:
    """Validate the import arguments and build the multipart part and query.

    Returns `((files, params), None)` on success or `(None, error_envelope)`.
    The bundle is re-serialized as the only part, `file`; both options are
    query parameters. `acknowledge_reused_names` and `include_access` are sent
    only when true, since ADAS defaults both to false.
    """

    if not isinstance(bundle, dict) or not bundle:
        return None, invalid_argument(
            "bundle is required: pass the object adas_export_catalog returned"
        )
    if not resolution_policy:
        return None, invalid_argument(
            "resolution_policy is required: FAIL_IF_EXISTS, SKIP_IF_EXISTS or OVERWRITE"
        )
    files: dict[str, Any] = {
        "file": ("bundle.json", json.dumps(bundle).encode("utf-8"), "application/json")
    }
    params: dict[str, Any] = {"resolution_policy": resolution_policy}
    if acknowledge_reused_names:
        params["acknowledge_reused_names"] = "true"
    if include_access:
        params["include_access"] = "true"
    return (files, params), None


_IMPORT_ARGS_DOC = """
    Arguments:
      - `bundle` — the object `adas_export_catalog` returned, **unchanged**. It
        is bound strictly: an unknown member at any depth is a 400.
      - `resolution_policy` — required; what to do with a bundle object that
        already exists on the target (compared by name):
          - `FAIL_IF_EXISTS` — any existing object refuses the import (409
            `catalog_import_conflict`, nothing written).
          - `SKIP_IF_EXISTS` — existing objects are kept unchanged and the rest
            is imported; later objects are validated against the *existing*
            one, so a mismatch shows up as a pipeline with `armable: false`.
            Each skipped entry still lists what `OVERWRITE` would do, so this
            is also the dry run for one.
          - `OVERWRITE` — an existing object that differs is updated where
            that is safe (`UPDATE`) and the rest imported: columns the bundle
            adds are appended, table and column metadata follow the bundle
            (`sensitive` only from false to true), and a pipeline is
            re-declared through the same patch `adas_patch_pipeline` sends.
            Target-owned fields are kept, nothing is dropped, renamed or
            retyped, and a difference it cannot apply makes the entry `FAIL`.
            An object whose only differences are kept is `SKIP`, so re-running
            the same bundle changes nothing.
        Re-running a bundle after a partial failure under `SKIP_IF_EXISTS` or
        `OVERWRITE` converges. An existing access entry never conflicts: with
        `include_access`, the bundle's entries are written under every policy.
      - `acknowledge_reused_names` — optional, default false; accept creating a
        pipeline whose
        name the target once used for a pipeline that was enabled and then
        deleted. The Enrichment Runner keeps that pipeline's scan cursor, dead
        letters and spend counters by name, so a recreated enrich pipeline
        resumes from the old cursor against an empty target and silently skips
        history. Without it such a bundle is refused; the preview flags the
        entry `reused_name: true`.
      - `include_access` — optional, default false; also write the bundle's
        `access` entries, per role, onto created, existing and system tables
        alike, never removing one. Needs global `TABLE_GRANT` (and still
        `TABLE_CREATE`, even for a bundle that carries only access). Without it
        the bundle's `access` member is ignored. A bundle exported without
        `include_access` has no `access` member, and importing it with
        `include_access` is a `validation_errors` problem (422
        `catalog_import_invalid` on the import itself). To edit an entry, call
        `adas_describe_schema` with `type_name="BundleAccessEntry"`.

    Each entry under `tables` and `pipelines` is
    `{name, import_action, prev, next, differs, metadata_only, changes[],
    not_applied[], effects[], problems[]}`:
      - `import_action` — `CREATE` (new), `UPDATE` (exists and is changed
        under `OVERWRITE`), `SKIP` (exists under `SKIP_IF_EXISTS`, or has
        nothing to change under `OVERWRITE`), or `FAIL` (exists under
        `FAIL_IF_EXISTS`, fails validation, or differs in a way `OVERWRITE`
        cannot apply; read `problems`).
      - `prev` / `next` — the target's current object in bundle shape (null
        when new) and the bundle's object; `differs` and
        `metadata_only` (only descriptions, display names or tags differ)
        compare them. A `SKIP` entry that differs is **not** updated.
        `prev` omits the sensitive columns the caller may not see and the
        columns a column policy hides from it, while `differs` still compares
        the full objects — so it can be `true` over a column you cannot see.
      - `changes` — what `OVERWRITE` does (under `SKIP_IF_EXISTS`, would do),
        each `{op, name, fields}`: `update_table` (description, tag order),
        `add_column`, `update_column`, `disable` (an enabled aggregate,
        before it is re-declared) and `redeclare`, naming the members that
        change.
      - `not_applied` — what `OVERWRITE` keeps although the bundle differs,
        each `{kind, name, reason}`: `extra_column` (a column only the target
        has), `column_order`, `sensitive_loosening` and `target_owned`.
      - `effects` — consequences left to you, each `{kind, pipeline}`:
        `generation_bump` (dependent rollups wait for that pipeline's next
        write), `rebuild_from_zero` (an aggregate rescans its input),
        `rearm_required` (the import disabled the pipeline) and
        `existing_rows_not_rederived` (backfill to recompute old rows).
      All three lists are empty on `CREATE` entries and under
      `FAIL_IF_EXISTS`, and for an object the caller may not read.
      - pipelines also carry `armable`, `arm_problems[]` and `reused_name`.
        A column a pipeline reads that the target's system table lacks shows
        up here, as `armable: false`, not as a system-table failure; so does
        a `dial_app_route` pipeline whose `(model, route)` pair the target's
        `app-routes` setting does not allow, and an `llm` declaration whose
        response schema does not compose.
    Each entry under `required_system_tables` is `{name, import_action,
    problems[]}`: `SKIP` when the target has it as an ACTIVE system table,
    `FAIL` otherwise.
    With `include_access`, each entry under `access` is one table and role:
    `{table, role, import_action, prev, next, problems[], ineffective_grants[]}`,
    where `import_action` is `CREATE` (the target has no entry for the role),
    `REPLACE` (it has a different one), `SKIP` (an equal one) or `FAIL` (read
    `problems`). Review every role name and row-policy literal: they are copied
    as they are and may mean another group, or nobody, here. Review every
    `REPLACE` whose `prev` holds something its `next` drops: replacing it can
    widen reads. While a preview with access runs it locks the tables whose
    access it would change, so a concurrent access write waits and may answer
    409 `table_busy`. An `OVERWRITE` call likewise locks the tables it would
    update, and answers 409 `table_busy` itself when another change holds
    one (safe to retry).
    The top level carries `env_specific[]`: values that usually differ between
    environments (the deployment binding `transform.preset`/`model`/`route`,
    every `advanced` member, `trigger.cron`, table `ttl`, absolute date
    literals in filters and statements), each `{type, name, field, value,
    target_value, kept}`: the bundle's `value`, the target's `target_value`
    on an existing object, and `kept` — whether the target's value stays.
    **Nothing checks `transform.model` against the target** — review this
    list before arming.
"""


async def adas_preview_catalog_import(
    ctx: Context,
    bundle: dict[str, Any],
    resolution_policy: str,
    acknowledge_reused_names: bool = False,
    include_access: bool = False,
) -> dict[str, Any]:
    """Validate a catalog bundle against this environment and report what an import would do.

    **Writes nothing.** Runs the import's own validation pass — the real create
    services inside a rolled-back transaction, then the checks enabling each
    pipeline would run — so a clean preview means `adas_import_catalog` with
    the same arguments will pass validation. Always run it before importing.

    Unlike the import, it answers **200 whenever the bundle parses**, problems
    included: read `import_action`, `problems` and `validation_errors` (bundle
    level: limits, a name listed twice, and with `include_access` the bundle's
    `access` member) rather than relying on an error.
    {args}
    Returns: `{required_system_tables: [...], tables: [...], pipelines: [...],
      access: [...], env_specific: [...], validation_errors: [...]}` (`access`
      is empty without `include_access`).
      Errors are about the request itself: `invalid_argument` 400 (malformed
      bundle, unknown field, or a missing `resolution_policy`),
      422 `catalog_bundle_version_unsupported` (a bundle from a newer ADAS),
      `permission_denied` 403 (`forbidden` naming `TABLE_GRANT` for
      `include_access` without it, or under `OVERWRITE` the privilege an
      update needs, such as `TABLE_MODIFY` on the table), `conflict` 409
      `table_busy` (retry), and `http_error` 413 `payload_too_large` (over
      `CATALOG_IMPORT_MAX_FILE_SIZE`, 20 MB by default).

    Related: adas_export_catalog, adas_import_catalog.

    Examples:
      bundle={...}, resolution_policy="SKIP_IF_EXISTS"
      bundle={...}, resolution_policy="FAIL_IF_EXISTS"
      bundle={...}, resolution_policy="OVERWRITE"
      bundle={...}, resolution_policy="SKIP_IF_EXISTS", include_access=True
    """

    request, error = _import_request(
        bundle, resolution_policy, acknowledge_reused_names, include_access
    )
    if error:
        return error
    files, params = request
    try:
        return await get_client().request(
            "POST",
            "/v1/catalog/import/preview",
            files=files,
            params=params,
            ctx=ctx,
            require_auth=False,
        )
    except MissingAuthError as exc:  # pragma: no cover - require_auth=False
        return structured_error("unauthenticated", str(exc))


async def adas_import_catalog(
    ctx: Context,
    bundle: dict[str, Any],
    resolution_policy: str,
    acknowledge_reused_names: bool = False,
    include_access: bool = False,
) -> dict[str, Any]:
    """Import a catalog bundle: create (or, under OVERWRITE, update) its tables and pipelines on this environment, and optionally its access.

    **Writes.** Runs the same validation pass as `adas_preview_catalog_import`
    and, only if it finds no problem, creates or updates each object in
    dependency order as its own step: source tables, then enrichment tables,
    then `enrich` pipelines, then `aggregate` ones. **Every pipeline is
    created disabled**, whatever `exported_enabled` says, and an enabled
    aggregate an `OVERWRITE` import re-declares is left disabled. **Without `include_access` every table is
    created with no grants**; with it, the bundle's access entries are written
    last, in one transaction, so they land whole or not at all. Preview first,
    with the same arguments.

    If an object fails part-way, the import deletes again what it created and
    reverts what it updated, in reverse order. That is best effort: `outcome`
    says whether it worked, and re-running the bundle with `SKIP_IF_EXISTS`
    (or `OVERWRITE`) once the cause is fixed converges; a table left behind
    PENDING or FAILED must be published or deleted first. Look at it with
    `adas_get_table` before deleting: it may be someone's saved draft.
    {args}
    After a successful import (ADAS's `docs/catalog-promotion.md`):
      1. review `env_specific` — a model must exist on the target;
      2. without `include_access`, grant access on each imported source table
         with this environment's role names (`PUT /v1/tables/{name}/access?role={role}`, not wrapped
         here) — until then only callers holding the global privileges can see
         the tables. An enrichment follows its source's read access; grant it
         only `write`/`modify`. Allow each `dial_app_route` pipeline's pair
         with `adas_replace_setting` (`name="app-routes"`) before arming it;
      3. arm enrichment-producing pipelines before the aggregates that read
         them: `adas_preview_pipeline`, then `adas_patch_pipeline` with
         `{"enabled": true}`;
      4. expect aggregates to rebuild from zero (about one minute per 100k
         filter-matching rows), and run any data-sync backfill separately —
         runner state does not travel.
    After an `OVERWRITE` import, act on each entry's `effects`: re-arm every
    aggregate marked `rearm_required` (in the order of step 3), and backfill
    an `enrich` pipeline marked `existing_rows_not_rederived` over the period
    whose rows should be recomputed; an `enrich` pipeline keeps its state.

    Returns: the entries above plus `import_id`, `outcome` (`completed`;
      `rolled_back` when an object or the access step failed and what this
      import created was deleted again and what it updated reverted;
      `rollback_failed` when some of it could not be) and per entry a
      `status` (`created`, `updated`, `skipped`, `rolled_back`,
      `rollback_failed`, `failed`; an `access` entry reports `created`,
      `replaced`, `skipped` or `rolled_back`). A mid-apply failure is still a
      200 — read `outcome`.
      Errors (nothing written): `conflict` 409 `catalog_import_conflict` (an
      object exists under `FAIL_IF_EXISTS`) or 409 `table_busy` (another
      change holds a table an `OVERWRITE` update needs; retry);
      `invalid_argument` 422 `catalog_import_invalid` (the validation pass
      found a problem — the message is a summary, call
      `adas_preview_catalog_import` for the details), 422
      `catalog_bundle_version_unsupported`, or 400 for a malformed request;
      `permission_denied` 403 (`forbidden` naming `TABLE_GRANT` for
      `include_access` without it, or the privilege an `OVERWRITE` update
      needs); `http_error` 413 `payload_too_large`.

    Related: adas_preview_catalog_import, adas_export_catalog,
      adas_patch_pipeline, adas_preview_pipeline.

    Examples:
      bundle={...}, resolution_policy="SKIP_IF_EXISTS"
      bundle={...}, resolution_policy="FAIL_IF_EXISTS"
      bundle={...}, resolution_policy="OVERWRITE"
      bundle={...}, resolution_policy="SKIP_IF_EXISTS", acknowledge_reused_names=True
      bundle={...}, resolution_policy="SKIP_IF_EXISTS", include_access=True
    """

    request, error = _import_request(
        bundle, resolution_policy, acknowledge_reused_names, include_access
    )
    if error:
        return error
    files, params = request
    try:
        return await get_client().request(
            "POST",
            "/v1/catalog/import",
            files=files,
            params=params,
            ctx=ctx,
            require_auth=False,
        )
    except MissingAuthError as exc:  # pragma: no cover - require_auth=False
        return structured_error("unauthenticated", str(exc))


# Each export/import pair shares its argument description.
# Docstrings are dedented at compile time from Python 3.13 on and not before, so
# both sides are normalized with cleandoc before the section is spliced in.
for _tools, _args in (
    ((adas_preview_catalog_export, adas_export_catalog), _EXPORT_ARGS_DOC),
    ((adas_preview_catalog_import, adas_import_catalog), _IMPORT_ARGS_DOC),
):
    for _tool in _tools:
        _tool.__doc__ = inspect.cleandoc(_tool.__doc__).replace(
            "{args}", "\n" + inspect.cleandoc(_args) + "\n"
        )


def register(mcp: FastMCP) -> None:
    mcp.tool(name="adas_preview_catalog_export")(adas_preview_catalog_export)
    mcp.tool(name="adas_export_catalog")(adas_export_catalog)
    mcp.tool(name="adas_preview_catalog_import")(adas_preview_catalog_import)


def register_full(mcp: FastMCP) -> None:
    mcp.tool(name="adas_import_catalog")(adas_import_catalog)
