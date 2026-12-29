# Copyright (c) 2026 The REvoDesign Developers.
# Distributed under the terms of the GNU General Public License v3.0.
# SPDX-License-Identifier: GPL-3.0-only

"""HTTP route handlers for the REvoCompute server.

All ``@app.route`` decorators live here.  The module is imported by
``revocompute.__init__`` *after* ``revocompute.app`` has
created the Flask ``app``, so the decorators register against an
already-initialised application.
"""

from __future__ import annotations

import hashlib
import json
import logging
import ntpath
import os
import re
import shutil
import time
import unicodedata
from collections.abc import Mapping
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from celery.result import AsyncResult
from flask import (
    Response,
    abort,
    current_app,
    g,
    jsonify,
    make_response,
    redirect,
    request,
    send_from_directory,
    url_for,
)
from pydantic import ValidationError
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.http import parse_range_header
from revocompute.account_pages import register_account_pages
from revocompute.admin_pages import register_admin_pages
from revocompute import admin_reports
from revocompute import atomworks
from revocompute import clone_plan
from revocompute import input_builders
from revocompute import task_state
from revocompute.access_control import (
    authorize,
    policy_state,
    project_effective_entitlements,
)
from revocompute.admission import invalidate_submission_attestations, submission_admission
from revocompute import access_guard
from revocompute.app import (
    CONFIG,
    ENABLE_REGISTER,
    TOOL_CONFIG,
    _client_country,
    _client_ip,
    _delete_task_artifacts,
    _is_admin_user,
    _is_binary_file,
    _request_metadata,
    _revoke_celery_task,
    _task_access_allowed,
    _task_artifact_access_allowed,
    _task_artifact_access_allowed_for_user,
    _task_full_results_allowed,
    _task_id_for_upload,
    _task_mutation_allowed,
    _task_not_found,
    _task_zip_download_name,
    app,
    celery,
    tool_calls,
    tool_registry,
    tool_workspace,
)
from revocompute import artifact_links
from revocompute.artifact_links import (
    SCOPE as ARTIFACT_DOWNLOAD_SCOPE,
    issue_download_link,
    token_id_hash,
    validate_download_token,
)
from revocompute.auth import (
    _DUMMY_PASSWORD_HASH,
    UserDatabase,
    _env_str,
    _is_account_blocked,
    generate_captcha,
    generate_token,
    load_current_user,
    login_required,
    optional_user,
    require_bearer_auth,
    require_web_login,
    send_approval_email,
    send_password_reset_email,
    send_rejection_email,
    send_verification_email,
    validate_captcha,
    validate_email_token,
    validate_reset_token,
)
from revocompute.input_validators import validate_input_file, validate_logical_input
from revocompute.input_validators.isolated_validation import VALIDATOR_RESOURCE_LIMIT_ERROR
from revocompute.input_validators.json_file import json_error_message, parse_bounded_json
from revocompute.ingress_security import (
    ValidationReceipt,
    canonical_relative_path,
    event_for_code,
    phase_for_code,
)
from revocompute.db import GPUCreditUnavailableError, TaskIdReservedError
from revocompute.execution_graph import GraphValidationError, execution_graph_payload
from revocompute.operational_events import emit_event
from revocompute.ratelimit import rate_limit
from revocompute import resource_lifecycle
from revocompute import resource_ledger as rloan
from revocompute import task_history
from revocompute.resource_ledger import (
    AdmissionReason,
    LedgerReason,
    ReservationReason,
    SECONDS_PER_CREDIT,
)
from revocompute.resource_observations import observations_for_guidance
from revocompute.placement import (
    AcceleratorRequirement,
    PlacementDecision,
    PlacementError,
    explain_placement,
    place_stage,
    placement_policy,
    resolve_submission_placement,
    stage_requirements,
)
from revocompute.resource_policy import (
    GLOBAL_RESOURCE_KEYS,
    ResolvedResources,
    ResourcePolicyValues,
    ResourceValidationError,
    normalize_resource_value,
    serialize_resource_value,
)
from revocompute.result_projection import (
    ResultPreviewError,
    array_projection_query,
    project_result_manifest,
    read_bounded_array_projection,
    read_table_page,
    table_page_bounds,
)
from revocompute.storage import (
    PUBLICATION_ANCHOR_INVALID,
    PUBLICATION_ANCHOR_MISMATCH,
    PUBLICATION_AVAILABLE,
    PUBLICATION_MANIFEST_MISSING,
    PUBLICATION_MANIFEST_UNREADABLE,
    PUBLICATION_NOT_FINALIZED,
    PUBLICATION_UNANCHORED,
)
from revocompute.result_storyboard import (
    ResultContractError,
    expected_file_tree,
    storyboard_asset_root,
    storyboard_declaration,
)
from revocompute import runtime_bundle, runtime_image
from revocompute.runner_host import build_server_host
from revocompute.schemas import (
    AccessDecisionRequest,
    AccessRequestCreate,
    AdminCreateUserRequest,
    AdminUpdateUserRequest,
    BatchUserRequest,
    EntitlementGrantRequest,
    ForgotPasswordRequest,
    GPUCreditAllowanceRequest,
    GPUCreditAdjustmentRequest,
    GPUCreditResetRequest,
    LoginRequest,
    OperatorJobRequest,
    OperatorPlanRequest,
    PreflightAdmission,
    PreflightFinding,
    PreflightPhase,
    RegisterRequest,
    ResetPasswordRequest,
    StorageQuotaRequest,
    TaskSubmissionRequest,
    TaskPreflightResult,
    UpdateCurrentUserRequest,
    UserResponse,
    VerifyEmailRequest,
)
from revocompute.storage_quota import parse_quota_input
from revocompute.version_info import version_info as build_version_info
from revocompute.task_runtime import (
    _cleanup_task_workspace,
    _finalize_failed_results,
    _get_task_type,
    _local_user_identity,
    _normalize_task_id,
    _path_is_within,
    _progress_summary,
    _safe_join,
    _sanitize_task_error,
    _task_zip_path,
    ReuseReferenceError,
    resolve_reuse_source,
    role_input_digest,
    stage_projection,
    build_results_archive,
    cancel_compute_resources,
    reconcile_slurm_allocations,
    run_compute_task,
    task_store,
)
from revocompute.task_types import default_task_type, get as get_task_type
from revocompute.task_types import (
    RuntimeFamily,
    declared_entitlements,
    get_policy,
    get_runtime_family,
    input_builder_descriptor,
    iter_capabilities,
    list_categories,
    list_policies,
    list_types,
    workspace_plugin_descriptor,
)
from revocompute.task_demos import DemoContractError, demo_root, load_task_demo, load_task_demos, resolve_demo_file
from revocompute.workspace_contracts import (
    WorkspaceValidationError,
    normalize_capability,
    validate_capability,
    validate_selected_residues,
)
from revocompute.task_types import workspace_backend
from revocompute.media_types import media_type_for_path
from revocompute.tool_calls import ToolAdmissionError, new_tool_call_id, normalize_tool_call_id
from revocompute.tool_types import canonical_parameters, input_max_bytes, public_tool
from revocompute.tool_workspace import ToolWorkspaceError
from revocompute.upload_encoding import (
    DECLARATION_FIELD,
    IDENTITY,
    MULTIPART_HEADROOM_BYTES,
    DecodeBudget,
    DecodeLimits,
    DecodedStream,
    UploadEncodingError,
    capability as file_encoding_capability,
    parse_declarations,
)
from jsonschema import ValidationError as JSONSchemaValidationError
from jsonschema import validate as validate_json_schema
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from werkzeug.security import check_password_hash, generate_password_hash

# Read a verified descriptor in bounded chunks; no read is ever sized by the
# artifact, so a large download streams instead of issuing one huge read.
_STREAM_CHUNK_BYTES = 64 * 1024

# ---------------------------------------------------------------------------
# Page routes
# ---------------------------------------------------------------------------


@app.route("/", methods=["GET"])
def index_page():
    return _serve_frontend_entry()


@app.route("/api-docs", methods=["GET"])
def api_docs_page():
    return _serve_frontend_entry()


@app.route("/openapi.json", methods=["GET"])
def openapi_spec():
    return send_from_directory(app.static_folder, "openapi.json", mimetype="application/json")


@app.route("/skills.md", methods=["GET"])
def agent_skills_document():
    """Serve the stable anonymous agent API bootstrap guide."""
    response = send_from_directory(app.static_folder, "skills.md", mimetype="text/markdown")
    response.headers["Cache-Control"] = "public, max-age=300"
    return response


@app.route("/runners", methods=["GET"])
@optional_user
def runners_page():
    return _serve_frontend_entry()


@app.route("/runners/<name>", methods=["GET"])
@optional_user
def runner_detail_page(name: str):
    return _serve_frontend_entry()


@app.route("/compute/health", methods=["GET"])
def health():
    """Liveness probe — unauthenticated, empty 200 when the process answers."""
    return "", 200


def _demo_read_only(refusal: str, *, valid: bool | None = None) -> tuple[Any, int]:
    """Refuse an execution-capable action in a preview-and-replay deployment.

    ``refusal`` completes the shared sentence for the specific action; the
    stable ``code`` is what every client matches, so a demo refuses each
    execution surface the same way. ``valid`` is set only where the documented
    refusal envelope carries it.
    """
    body: dict[str, Any] = {
        "error": f"This demo deployment is preview and replay only; {refusal}",
        "code": "demo_read_only",
    }
    if valid is not None:
        body["valid"] = valid
    return jsonify(body), 403


@app.route("/compute/api/environment", methods=["GET"])
def environment_capability():
    """The deployment profile the browser must state honestly.

    ``demo_mode`` is a deployment fact, not a per-task one: a demo deployment
    serves the canonical catalog and result surfaces but refuses every
    submission. The browser labels that difference once, in the shell, instead
    of inferring readiness from an empty or non-empty catalog. Production
    reports ``execution: "available"`` and changes no other response.
    """
    if CONFIG.demo_mode:
        return jsonify(
            {
                "version": 1,
                "demo_mode": True,
                "execution": "preview_only",
                "notice": "Demo environment: preview and replay only. Tasks are not executed.",
            }
        )
    return jsonify({"version": 1, "demo_mode": False, "execution": "available"})


# ---------------------------------------------------------------------------
# Demo replay scenarios
#
# Registered in every process, but every route requires a session and answers
# only when the deployment loaded a demo replay index. A production deployment
# therefore has no replay content to expose: a signed-in caller gets the same
# 404 a missing route produces, and nothing is read from disk.
# ---------------------------------------------------------------------------


def _demo_replays() -> Mapping[str, Any] | None:
    return current_app.config.get("demo_replays") if CONFIG.demo_mode else None


def _demo_replay_or_404(scenario_id: str):
    scenarios = _demo_replays()
    if not scenarios:
        abort(404)
    scenario = scenarios.get(scenario_id)
    if scenario is None:
        abort(404)
    return scenario


@app.route("/compute/api/demo/replays", methods=["GET"])
@login_required
def demo_replay_catalog():
    scenarios = _demo_replays()
    if not scenarios:
        abort(404)
    return jsonify(
        {
            "version": 1,
            "scenarios": [scenario.summary_payload() for scenario in scenarios.values()],
        }
    )


@app.route("/compute/api/demo/replays/<scenario_id>", methods=["GET"])
@login_required
def demo_replay_manifest(scenario_id: str):
    return jsonify(_demo_replay_or_404(scenario_id).served_manifest())


@app.route("/compute/api/demo/replays/<scenario_id>/artifacts/<path:relative_path>", methods=["GET"])
@login_required
def demo_replay_artifact(scenario_id: str, relative_path: str):
    scenario = _demo_replay_or_404(scenario_id)
    payload = scenario.bundle.payload(relative_path)
    if payload is None:
        excluded = next(
            (item for item in scenario.bundle.bundle.get("excluded", []) if item.get("path") == relative_path),
            None,
        )
        return (
            jsonify(
                {
                    "error": "This replay bundle does not retain this artifact",
                    "path": relative_path,
                    "reason": (excluded or {}).get("reason") or "not captured",
                }
            ),
            404,
        )
    data, media_type = payload
    response = Response(data, mimetype=media_type)
    # Recorded artifacts are untrusted Runner output served same-origin. The
    # demo previews them inline (images, structures), so the sandbox header is
    # what keeps an inline HTML payload from running script in the demo origin.
    response.headers["Content-Security-Policy"] = "sandbox"
    if request.args.get("download") == "1":
        response.headers["Content-Disposition"] = f'attachment; filename="{os.path.basename(relative_path)}"'
    return response


@app.route("/compute/api/demo/replays/<scenario_id>/files/<file_id>", methods=["GET"])
@login_required
def demo_replay_logical_file(scenario_id: str, file_id: str):
    scenario = _demo_replay_or_404(scenario_id)
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", file_id):
        abort(404)
    try:
        index = int(request.args.get("index", "0"))
    except ValueError:
        abort(404)
    path = scenario.bundle.logical_artifact_path(file_id, index)
    payload = scenario.bundle.payload(path) if path is not None else None
    if payload is None:
        abort(404)
    data, media_type = payload
    response = Response(data, mimetype=media_type)
    response.headers["Content-Security-Policy"] = "sandbox"
    return response


@app.route("/compute/api/demo/replays/<scenario_id>/tables/<path:relative_path>", methods=["GET"])
@login_required
def demo_replay_table(scenario_id: str, relative_path: str):
    """Page a recorded table through the same bounded reader the result route uses."""
    scenario = _demo_replay_or_404(scenario_id)
    try:
        offset, limit = table_page_bounds(request.args)
        page = scenario.bundle.table_page(
            relative_path,
            offset=offset,
            limit=limit,
            matrix=request.args.get("matrix") == "1",
            strict=True,
        )
    except ResultPreviewError as error:
        return jsonify({"error": str(error)}), 400
    if page is None:
        return jsonify({"error": "Table artifact not found"}), 404
    return jsonify(page)


@app.route("/compute/api/demo/replays/<scenario_id>/ndarrays/<path:relative_path>", methods=["GET"])
@login_required
def demo_replay_ndarray(scenario_id: str, relative_path: str):
    """Project recorded bytes through the same bounded reader the result route uses."""
    scenario = _demo_replay_or_404(scenario_id)
    try:
        key, kind, max_elements = array_projection_query(request.args)
        projection = scenario.bundle.projection(
            relative_path, kind=kind, key=key, max_elements=max_elements, strict=True
        )
    except ResultPreviewError as error:
        return jsonify({"error": str(error)}), 400
    if projection is None:
        return jsonify({"error": "Array artifact not found"}), 404
    return jsonify(projection)


@app.route("/compute/api/demo/replays/<scenario_id>/archive", methods=["POST"])
@login_required
def demo_replay_archive(scenario_id: str):
    # A replay bundle records a result; it cannot be re-archived. Answering
    # explicitly is better than a blank success the page would report as ready.
    _demo_replay_or_404(scenario_id)
    return jsonify({"error": "A recorded demo result has no archive to build"}), 409


@app.route("/compute/api/mcp", methods=["GET"])
def mcp_capability():
    """Whether an agent host can actually reach this deployment's MCP surface.

    A public read-only projection of what a client can reach, so the browser can
    tell whether ``/k/mcp`` is really operational before offering an "Connect an
    AI agent" entry: GitHub code existing must never be presented as deployed
    support, and neither must a switch that was set without the MCP service
    behind it, nor an answering MCP service behind a gateway that serves nothing.

    The answer reports the deployment facts *separately* rather than reducing them
    to one boolean -- whether the MCP service answered an ``initialize`` at the
    fixed destination this deployment dials for it, whether the gateway route state
    declares the MCP location, and whether this deployment reached its own public
    endpoint through the gateway -- and advertises the endpoint only on that last,
    genuinely observed fact. A
    route *file* is not a route *served*: a stale config, a gateway that never
    reloaded, or an upstream that is down all leave the service answering and the
    file present while nothing external answers, so neither alone advertises an
    endpoint.

    Every fact is read from state the deployment owns, and the only outbound call
    is to this deployment's own public base URL joined with the fixed MCP path —
    never a caller-supplied target, so no SSRF surface is added. It is not an
    authentication surface: what a client may *do* is still decided per request by
    the canonical credential, entitlement, admission, and result rules. ``detail``
    carries a fixed role-based reason, never a credential, host path, internal
    port, or filesystem error string.
    """
    from revocompute import mcp

    return jsonify(mcp.surface()), 200


@app.route("/compute/api/infrastructure", methods=["GET"])
@login_required
def infrastructure_readiness():
    """Return safe current infrastructure evidence, with details for admins."""
    service = current_app.config["infrastructure_readiness"]
    return jsonify(service.report(admin=_is_admin_user())), 200


@app.route("/compute/api/auth/admin/infrastructure/refresh", methods=["POST"])
@login_required
def refresh_infrastructure_readiness():
    """Run every bounded readiness probe and return detailed evidence."""
    if _blocked := require_admin():
        return _blocked
    if _blocked := require_bearer_auth():
        return _blocked
    if CONFIG.demo_mode:
        return _demo_read_only("it does not run infrastructure readiness probes.")
    service = current_app.config["infrastructure_readiness"]
    return jsonify(service.report(force=True, admin=True)), 200


@app.route("/compute/login", methods=["GET"])
def login_page():
    return_to = request.args.get("return_to", "")
    if not _safe_return_target(return_to):
        return_to = url_for("task_dashboard")
    if load_current_user() is not None:
        return redirect(return_to)
    return _serve_frontend_entry()


def _safe_return_target(target: str) -> bool:
    """Accept only a same-origin absolute path, including after URL decoding."""
    decoded = target
    for _ in range(3):
        next_decoded = unquote(decoded)
        if next_decoded == decoded:
            break
        decoded = next_decoded
    try:
        parsed = urlsplit(decoded)
    except ValueError:
        return False
    return bool(
        decoded.startswith("/")
        and not decoded.startswith("//")
        and not parsed.scheme
        and not parsed.netloc
        and "\\" not in decoded
        and all(ord(character) >= 32 and ord(character) != 127 for character in decoded)
    )


@app.route("/compute/terms", methods=["GET"])
def terms_page():
    return _serve_frontend_entry()


@app.route("/compute/register", methods=["GET"])
def register_page():
    if load_current_user() is not None:
        return redirect(url_for("task_dashboard"))
    return _serve_frontend_entry()


@app.route("/compute/create_task", methods=["GET"])
@login_required
def create_task():
    return _serve_frontend_entry(private=True)


# Explicit legacy browser entry points whose canonical destinations are known.
# Temporary redirects (302) during the migration; no wildcard forwarding exists,
# and the set is closed to these two paths.
# These routes need no login guard: the destination enforces its own boundary,
# and the redirect target is a fixed literal, never request-derived.
@app.route("/PSSM_GREMLIN/dashboard", methods=["GET"])
def legacy_pssm_gremlin_dashboard():
    return redirect("/compute/dashboard", code=302)


@app.route("/PSSM_GREMLIN/create_task", methods=["GET"])
def legacy_pssm_gremlin_create_task():
    return redirect("/compute/create_task?task_type=gremlin", code=302)


@app.route("/compute/profile", methods=["GET"])
@login_required
def profile_page():
    return _serve_frontend_entry(private=True)


@app.route("/compute/quota", methods=["GET"])
@login_required
def quota_page():
    """The reader's own resource position, an inert frontend-shell page.

    The shell links to this destination from its Account region and reads the
    position itself from ``/compute/api/resource-entitlement`` and
    ``/compute/api/resource-ledger``, both already scoped to the signed-in user.
    The page route therefore carries no state of its own: it serves the same
    entry document every other page route serves, so a hard refresh or a shared
    deep link lands on a real page instead of a 404.
    """
    return _serve_frontend_entry(private=True)


@app.route("/compute/version", methods=["GET"])
@login_required
def version_page():
    """The signed-in version page, an inert frontend-shell page.

    The page reads the deployment's own build identity and the canonical
    changelog from ``/compute/api/version``, which carries the same
    authentication boundary. The route itself holds no state: a hard refresh or
    a shared deep link lands on a real page instead of a 404.
    """
    return _serve_frontend_entry(private=True)


@app.route("/compute/local_results", methods=["GET"])
@login_required
def local_results_page():
    """The Local Result Workspace, an inert frontend-shell page.

    The page reads a result folder the reader chooses on their own computer, so
    its content comes from local files and never from server state. The route
    therefore carries no state of its own: it serves the same entry document
    every other page route serves, so a hard refresh or a shared deep link lands
    on a real page instead of a 404. It is a signed-in destination because the
    workspace sits beside the reader's Remote results; opening a folder starts no
    Task, Runner, or Tool.
    """
    return _serve_frontend_entry(private=True)


@app.route("/compute/demo", methods=["GET"])
@login_required
def demo_page():
    """The Demo Playground landing, served only by a demo deployment.

    The playground is a client-side route whose cards link to the catalog and to
    recorded results, so without this route a hard refresh or a shared deep link
    returns a 404 before the frontend can render it. The page carries no state of
    its own: it serves the same entry document every other page route serves, and
    the frontend states the deployment's preview/replay-only contract itself. A
    production process answers 404, so it exposes no demo destination.
    """
    if not CONFIG.demo_mode:
        abort(404)
    return _serve_frontend_entry(private=True)


@app.route("/compute/demo/replays/<scenario_id>", methods=["GET"])
@login_required
def demo_replay_page(scenario_id: str):
    """One recorded replay scenario, served as the same inert entry document.

    The scenario is resolved by the demo replay API the frontend reads, so the
    page route neither reads a bundle nor invents a missing scenario: an absent
    id renders the frontend's own "unavailable" state. Like the landing, it is a
    demo-deployment-only destination and answers 404 elsewhere.
    """
    if not CONFIG.demo_mode:
        abort(404)
    return _serve_frontend_entry(private=True)


@app.route("/compute/api/workspace/plugins/<owner>/<plugin_id>", methods=["GET"])
@optional_user
def workspace_plugin_descriptor_api(owner: str, plugin_id: str):
    """Return a descriptor for one installed runner-owned workspace plugin."""
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", owner) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", plugin_id):
        return jsonify({"error": "Workspace plugin not found"}), 404
    descriptor = workspace_plugin_descriptor(plugin_id, owner=owner)
    if descriptor is None:
        return jsonify({"error": "Workspace plugin not found"}), 404
    return jsonify(_workspace_plugin_payload(descriptor))


def _workspace_plugin_payload(descriptor: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": descriptor.id,
        "owner": descriptor.owner,
        "global_id": descriptor.global_id,
        "descriptor_url": url_for(
            "workspace_plugin_descriptor_api", owner=descriptor.owner, plugin_id=descriptor.id
        ),
        "module": {
            "url": url_for(
                "workspace_plugin_asset", owner=descriptor.owner, plugin_id=descriptor.id, asset=descriptor.module
            ),
            "type": "module",
        },
        "stylesheets": [
            {
                "url": url_for(
                    "workspace_plugin_asset", owner=descriptor.owner, plugin_id=descriptor.id, asset=path
                ),
                "media_type": "text/css",
            }
            for path in descriptor.styles
        ],
    }
    if descriptor.configuration_schema:
        payload["configuration_schema_url"] = url_for(
            "workspace_plugin_asset",
            owner=descriptor.owner,
            plugin_id=descriptor.id,
            asset=descriptor.configuration_schema,
        )
    return payload


@app.route("/compute/api/workspace/assets/<owner>/<plugin_id>/<path:asset>", methods=["GET"])
@login_required
def workspace_plugin_asset(owner: str, plugin_id: str, asset: str):
    """Serve only module/style/schema assets explicitly registered by a plugin.

    Login is required: this is runner-authored JavaScript served under the app
    CSP (`script-src 'self'`), so anonymous access would let any caller execute
    it on the app origin.  Its only consumer is the authenticated
    `/compute/create_task` workspace editor, which loads these as same-origin
    scripts with the session cookie.
    """
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", owner) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", plugin_id):
        abort(404)
    descriptor = workspace_plugin_descriptor(plugin_id, owner=owner)
    if descriptor is None:
        abort(404)
    requested = asset.replace("\\", "/").strip("/")
    declared = {descriptor.module, *descriptor.styles}
    if descriptor.configuration_schema:
        declared.add(descriptor.configuration_schema)
    if not requested or requested not in declared or any(part in {"", ".", ".."} for part in requested.split("/")):
        abort(404)
    try:
        target = descriptor.asset_path(requested)
    except ValueError:
        abort(404)
    if not target.is_file():
        abort(404)
    response = send_from_directory(descriptor.root, requested, conditional=True)
    response.headers["Cache-Control"] = "private, no-cache"
    return response


#: The served BioNuTA tree is pinned, same-origin static content.  The editor
#: upstream uses inline handlers and d3 3.x's `Function` constructor, so those
#: two relaxations are part of the audited asset trust; no external origin is
#: allowed to be a script, style, frame or data endpoint.  The frame itself is
#: NOT a security sandbox: the host adapter requires exact same-origin access.
_BIONUTA_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
    "font-src 'self' data:; connect-src 'self'; frame-src 'self'; "
    "frame-ancestors 'self'; base-uri 'self'; form-action 'none'"
)


@app.route("/compute/bionuta/<path:asset>", methods=["GET"])
@login_required
def bionuta_asset(asset: str):
    """Serve the pinned BioNuTA workbench only from its provisioned tree.

    The editor and the host must share an origin, so these assets are served by
    this application rather than from a CDN, a second port, or a dev server.
    Login is required for the same reason the workspace assets require it: this
    is executable JavaScript on the application's origin.
    """
    root = str(getattr(CONFIG, "bionuta_root", "") or "")
    requested = str(asset or "").replace("\\", "/").strip("/")
    if not root or not requested or any(part in {"", ".", ".."} for part in requested.split("/")):
        abort(404)
    try:
        target = (Path(root) / requested).resolve()
        if not target.is_relative_to(Path(root).resolve()) or not target.is_file():
            abort(404)
    except (OSError, ValueError):
        abort(404)
    response = send_from_directory(root, requested, conditional=True)
    response.headers["Content-Security-Policy"] = _BIONUTA_CSP
    # The workbench is iframed by Create Task on this origin; the app-wide
    # DENY default would contradict frame-ancestors for older engines.
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    response.headers["X-Content-Type-Options"] = "nosniff"
    # The tree is content-pinned by commit and digest; a short private cache
    # keeps the editor responsive without making a stale pin permanent.
    response.headers["Cache-Control"] = "private, max-age=300"
    return response


def _atomworks_base() -> str:
    return str(getattr(CONFIG, "atomworks_studio_url", "") or "")


def _atomworks_store() -> atomworks.AtomWorksSessionStore:
    store = current_app.config.get("atomworks_session_store")
    if store is None:
        store = atomworks.AtomWorksSessionStore(
            os.path.join(CONFIG.server_dir, "atomworks_sessions.sqlite3")
        )
        current_app.config["atomworks_session_store"] = store
    return store


def _atomworks_proxy_response(result: tuple[int, str, bytes, dict[str, str]]) -> Response:
    status, content_type, content, headers = result
    response = Response(content, status=status, content_type=content_type)
    for name, value in headers.items():
        if name.lower() != "content-type":
            response.headers[name] = value
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.route("/compute/atomworks/", methods=["GET"])
@app.route("/compute/atomworks/<path:asset>", methods=["GET"])
@login_required
def atomworks_editor(asset: str = ""):
    """Serve the native editor shell and its assets through this origin.

    The shell is same-origin with the host because the editor's absolute
    ``/api/...`` calls must reach the owner-scoped gateway, not an anonymous
    upstream port.  Only files under the Studio application root are forwarded.
    """
    base = _atomworks_base()
    if not base:
        abort(404)
    if blocked := _reject_guest():
        return blocked
    requested = str(asset or "").replace("\\", "/").strip("/")
    if requested and any(part in {"", ".", ".."} for part in requested.split("/")):
        abort(404)
    if requested == "api" or requested.startswith("api/"):
        # The editor's HTTP surface has exactly one entrance, the owner-scoped
        # `/api/<path>` gateway.  Forwarding it here would bypass that gate.
        abort(404)
    if not requested:
        session_id = str(request.args.get("session") or "")
        if not _atomworks_store().owns(session_id, user_id=int(g.current_user["id"])):
            abort(404)
        upstream_path = "/"
    else:
        upstream_path = "/" + requested
    try:
        result = atomworks.forward(
            base,
            "GET",
            upstream_path,
            query=request.query_string.decode("latin-1"),
            accept=request.headers.get("Accept"),
        )
    except atomworks.AtomWorksProxyError as exc:
        return Response(exc.message, status=exc.status, content_type="text/plain")
    response = _atomworks_proxy_response(result)
    # The proxied shell is framed by the Create Task page on this same origin.
    response.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    return response


@app.route("/api/<path:path>", methods=["GET", "POST", "DELETE", "PUT", "PATCH"])
@login_required
@rate_limit(max_requests=120, window_seconds=60)
def atomworks_api(path: str):
    """Owner-scoped gateway for the editor's small, explicit HTTP surface."""
    base = _atomworks_base()
    if not base:
        abort(404)
    if blocked := _reject_guest():
        return blocked
    upstream_path = "/api/" + str(path or "")
    if not atomworks.route_allowed(request.method, upstream_path):
        abort(404)
    # The editor shell posts mutations with the session cookie, so the bearer
    # CSRF gate used by other state-changing routes is unavailable.  Require the
    # browser's own same-origin signal instead; a cross-site form cannot forge
    # `Sec-Fetch-Site`, and a present Origin must be this deployment.
    if request.method != "GET":
        site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
        origin = (request.headers.get("Origin") or "").strip()
        if (site and site not in {"same-origin", "none"}) or (
            origin and origin.rstrip("/") != request.host_url.rstrip("/")
        ):
            return Response("Cross-origin editor request refused.", status=403, content_type="text/plain")
    session_id = atomworks.session_id_from_path(upstream_path)
    if session_id is not None and not _atomworks_store().owns(
        session_id, user_id=int(g.current_user["id"])
    ):
        # A guessed or other-owner session is indistinguishable from a missing
        # one, so the gateway never confirms another user's session exists.
        abort(404)
    body = request.get_data(cache=False)
    if len(body) > atomworks.MAX_PROXY_RESPONSE_BYTES:
        return Response("Request body exceeded the gateway limit.", status=413, content_type="text/plain")
    try:
        result = atomworks.forward(
            base,
            request.method,
            upstream_path,
            query=request.query_string.decode("latin-1"),
            body=body or None,
            content_type=request.headers.get("Content-Type"),
            accept=request.headers.get("Accept"),
        )
    except atomworks.AtomWorksProxyError as exc:
        return Response(exc.message, status=exc.status, content_type="text/plain")
    if request.method == "POST" and upstream_path == "/api/sessions" and 200 <= result[0] < 300:
        try:
            payload = json.loads(result[2]) if result[2] else {}
        except (TypeError, ValueError):
            payload = {}
        created = payload.get("session_id") if isinstance(payload, dict) else None
        if isinstance(created, str):
            _atomworks_store().record(created, user_id=int(g.current_user["id"]))
            if isinstance(payload.get("editor_path"), str):
                # The shell is served under this application, not the upstream
                # root, so the opaque session stays in a same-origin path.
                payload["editor_path"] = f"/compute/atomworks/?session={created}&embed=1"
                body_out = json.dumps(payload).encode("utf-8")
                return _atomworks_proxy_response((200, "application/json", body_out, {}))
    if request.method == "DELETE" and session_id is not None and result[0] in (200, 204):
        _atomworks_store().forget(session_id)
    return _atomworks_proxy_response(result)


# ---------------------------------------------------------------------------
# Tool API routes (authenticated-only, with no collection/history endpoint)
# ---------------------------------------------------------------------------


def _tool_access(tool_call_id: str) -> dict[str, Any] | None:
    normalized = normalize_tool_call_id(tool_call_id)
    return tool_calls.get_owned(normalized, int(g.current_user["id"])) if normalized else None


def _tool_follow_up(call: dict[str, Any]) -> dict[str, Any]:
    call_id = str(call["tool_call_id"])
    return {
        key: call.get(key)
        for key in (
            "tool_call_id", "tool_type", "status", "created_at", "started_at", "finished_at",
            "expires_at", "error_class", "error",
        )
    } | {
        "status_url": f"/compute/api/tool-calls/{call_id}",
        "results_url": f"/compute/api/tool-calls/{call_id}/results",
    }


@app.route("/compute/api/tools", methods=["GET"])
@login_required
def tool_catalog():
    tools = []
    for tool in tool_registry.list():
        payload = public_tool(tool)
        payload["available"] = tool.runtime.image.is_file()
        tools.append(payload)
    return jsonify({"tools": tools})


@app.route("/compute/api/tools/<name>", methods=["GET"])
@login_required
def tool_detail(name):
    try:
        tool = tool_registry.get(name)
    except KeyError:
        return jsonify({"error": "Tool not found"}), 404
    payload = public_tool(tool)
    payload.update(
        available=tool.runtime.image.is_file(),
        parameters_url=f"/compute/api/tool-parameters/{tool.name}",
        call_url=f"/compute/api/tools/{tool.name}/call",
    )
    return jsonify(payload)


@app.route("/compute/api/tool-parameters/<tool_type>", methods=["GET"])
@login_required
def tool_parameter_schema(tool_type):
    try:
        return jsonify(tool_registry.get(tool_type).schema)
    except KeyError:
        return jsonify({"error": "Tool not found"}), 404


def _reclaim_tool_storage(required_bytes: int, user_id: int) -> bool:
    """Evict terminal workspaces until both storage bounds admit the call.

    Admission has a global budget and an equal per-user share of it.  A call
    that fails only the user share must still reclaim the user's own terminal
    workspaces; reclaiming another tenant's or a running call's bytes cannot
    make the submitting user fit and is not allowed.
    """
    global_limit = TOOL_CONFIG.storage_max_bytes
    user_allowance = max(global_limit // TOOL_CONFIG.max_active_per_user, required_bytes)

    def shortfalls() -> tuple[bool, bool]:
        global_short = tool_calls.total_accounted_bytes() + required_bytes > global_limit
        user_short = tool_calls.accounted_bytes(user_id) + required_bytes > user_allowance
        return global_short, user_short

    global_short, user_short = shortfalls()
    if not global_short and not user_short:
        return True
    for candidate in tool_calls.cleanup_candidates(now=time.time(), storage_pressure=True):
        # cleanup_candidates returns terminal rows only.  When the global
        # budget already fits, only the submitting user's rows can close the
        # remaining per-user shortfall.
        if not global_short and int(candidate["submitted_by_user_id"]) != user_id:
            continue
        call_id = str(candidate["tool_call_id"])
        tool_workspace.delete(call_id)
        tool_calls.delete_terminal(call_id)
        global_short, user_short = shortfalls()
        if not global_short and not user_short:
            return True
    return False


def _tool_task_artifact(
    tool_call_id: str,
    role: Any,
    expression: str,
    *,
    limits: DecodeLimits,
    budget: DecodeBudget,
) -> dict[str, Any]:
    match = _ARTIFACT_REFERENCE_PATTERN.fullmatch(expression)
    if not match:
        raise ToolWorkspaceError("Invalid Task artifact reference")
    source_id, logical_path = match.groups()
    source = task_store.get_task(source_id.lower())
    if (
        source is None
        or source.get("status") != "finished"
        or str(source.get("submitted_by_user_id")) != str(g.current_user["id"])
    ):
        raise PermissionError("Task artifact reference is unavailable")
    resolved = current_app.config["storage_resolver"].resolve_artifact(source, logical_path)
    if resolved is None:
        raise ToolWorkspaceError("Task artifact reference is unavailable")
    stream = resolved.pop("verified_stream")
    try:
        # A verified Task artifact is charged to the same per-role and aggregate
        # decoded budget as an upload, so a multi-input Tool cannot exceed its
        # request tier by mixing the two sources. Materialize from the verified
        # snapshot, not from the resolved name: the bytes copied into the Tool
        # workspace are exactly the bytes whose manifest identity was checked,
        # so a replacement between resolution and materialization cannot enter.
        item = tool_workspace.materialize_stream(
            tool_call_id,
            role=role.name,
            filename=Path(logical_path).name,
            accepted_formats=role.formats,
            max_bytes=limits.decoded_max_bytes,
            stream=DecodedStream(stream, IDENTITY, limits, budget=budget),
        )
    finally:
        stream.close()
    if item["sha256"] != resolved["sha256"] or item["size"] != resolved.get("size", item["size"]):
        raise ToolWorkspaceError("Task artifact identity changed during materialization")
    item["source"] = {
        "kind": "task_artifact",
        "task_id": source_id.lower(),
        "artifact_path": resolved["path"],
        "sha256": resolved["sha256"],
    }
    return item


@app.route("/compute/api/tools/<name>/call", methods=["POST"])
@login_required
@rate_limit(max_requests=60, window_seconds=3600)
def submit_tool_call(name):
    # Tool inputs can opt into a larger tier than an ordinary Task submission.
    # The selected Tool owns its own request budget; the deployment setting is
    # the ceiling that budget cannot exceed. Set Flask's per-request body cap
    # before any form access; the gateway's Tool location carries headroom for
    # the deployment ceiling.
    if blocked := require_bearer_auth():
        return blocked
    if blocked := _reject_guest():
        return blocked
    # A demo deployment inspects canonical Tool contracts and replays recorded
    # results; it never executes. Refusing at this boundary means a crafted
    # client cannot create a workspace, reservation, ToolCall row, or queue
    # entry even when an enabled family ships an installed image.
    if CONFIG.demo_mode:
        return _demo_read_only("it does not execute Tools.")
    if os.path.exists(os.path.join(CONFIG.server_dir, ".maintenance")):
        return jsonify({"error": "Server is in maintenance; submissions are paused"}), 503
    try:
        tool = tool_registry.get(name)
    except KeyError:
        return jsonify({"error": "Tool not found"}), 404
    # The Tool's own budget bounds the encoded body; multipart framing sits
    # above it. The gateway location admits the deployment ceiling, so a
    # smaller Tool call is refused here rather than in the browser.
    request.max_content_length = tool.request_max_bytes + MULTIPART_HEADROOM_BYTES
    if not tool.runtime.image.is_file():
        return jsonify({"error": "Tool runtime is unavailable", "error_class": "runtime_unavailable"}), 503
    idempotency_key = request.headers.get("Idempotency-Key", "").strip() or None
    if idempotency_key is not None and (len(idempotency_key) > 255 or any(ord(char) < 33 for char in idempotency_key)):
        return jsonify({"error": "Idempotency-Key is invalid"}), 400
    try:
        parameters = json.loads(request.form.get("parameters", "{}"))
        if not isinstance(parameters, dict):
            raise ValueError
        validate_json_schema(parameters, tool.schema)
    except (json.JSONDecodeError, ValueError, JSONSchemaValidationError):
        return jsonify({"error": "Tool parameters are invalid", "error_class": "invalid_parameters"}), 400

    uploads, upload_roles = request.files.getlist("files"), request.form.getlist("file_roles")
    artifact_refs, artifact_roles = request.form.getlist("artifact_references"), request.form.getlist("artifact_roles")
    if len(uploads) != len(upload_roles) or len(artifact_refs) != len(artifact_roles):
        return jsonify({"error": "Every Tool input must be bound to a named role"}), 400
    # Tool inputs share the Task upload transport contract: a part may declare
    # ``gzip`` and is decoded through the same bounded admission helper before
    # the workspace hashes and validates it.  A future larger Tool tier raises
    # TOOL_REQUEST_MAX_BYTES (and the gateway's per-location body cap) without
    # adding a second decompression path.
    try:
        encodings = parse_declarations(
            request.form.getlist(DECLARATION_FIELD),
            len(uploads),
            request_content_encoding=request.headers.get("Content-Encoding"),
            part_content_encodings=[uploaded.headers.get("Content-Encoding") for uploaded in uploads],
        )
    except UploadEncodingError as exc:
        return jsonify({"error": str(exc), "error_class": "invalid_input", "code": exc.code}), 400

    def tool_decode_limits(role_name: str) -> DecodeLimits:
        # The encoded body is bounded once for the whole multipart request; the
        # decoded per-file cap can differ by role (a small topology and a large
        # trajectory are separate tiers), and the shared budget bounds their
        # sum before the crossing chunk reaches the workspace.
        return DecodeLimits(
            encoded_max_bytes=int(request.max_content_length),
            decoded_max_bytes=input_max_bytes(tool, role_name),
            decoded_total_max_bytes=tool.request_max_bytes,
        )

    tool_decode_budget = DecodeBudget(tool.request_max_bytes)
    submitted_roles = [*upload_roles, *artifact_roles]
    known_roles = {role.name: role for role in tool.inputs}
    if any(role not in known_roles for role in submitted_roles):
        return jsonify({"error": "Unknown Tool input role"}), 400
    for role in tool.inputs:
        if not role.minimum <= submitted_roles.count(role.name) <= role.maximum:
            return jsonify({"error": f"Tool input role {role.name!r} violates its cardinality"}), 400

    call_id = new_tool_call_id()
    inputs: dict[str, list[dict[str, Any]]] = {role.name: [] for role in tool.inputs}
    try:
        tool_workspace.create(call_id)
        for uploaded, role_name, encoding in zip(uploads, upload_roles, encodings, strict=True):
            if not uploaded.filename:
                raise ToolWorkspaceError("Tool input filename is required")
            role = known_roles[role_name]
            inputs[role_name].append(
                tool_workspace.materialize_stream(
                    call_id, role=role_name, filename=uploaded.filename,
                    accepted_formats=role.formats,
                    max_bytes=input_max_bytes(tool, role_name),
                    stream=DecodedStream(
                        uploaded.stream, encoding, tool_decode_limits(role_name), budget=tool_decode_budget
                    ),
                )
            )
        for expression, role_name in zip(artifact_refs, artifact_roles, strict=True):
            inputs[role_name].append(
                _tool_task_artifact(
                    call_id,
                    known_roles[role_name],
                    expression,
                    limits=tool_decode_limits(role_name),
                    budget=tool_decode_budget,
                )
            )
        for role_name, values in inputs.items():
            role = known_roles[role_name]
            for item in values:
                error = validate_input_file(item["physical_path"], item["original_name"], logical_type=role.type)
                error = error or validate_logical_input(item["physical_path"], item["format"], role.type)
                if error:
                    raise ToolWorkspaceError(error)
        tool_workspace.write_request(call_id, tool, inputs, parameters)
        # The shared decode budget refused an aggregate overage before its
        # crossing chunk reached the workspace, so no post-write size check is
        # relied on here.
        workspace_bytes = tool_workspace.bytes_used(call_id)
        output_headroom = TOOL_CONFIG.output_max_bytes
        required_bytes = workspace_bytes + output_headroom
        input_manifest = {
            "inputs": {
                role: [
                    {
                        key: item[key]
                        for key in ("original_name", "path", "format", "sha256", "size", "source")
                        if key in item
                    }
                    for item in values
                ]
                for role, values in inputs.items()
            }
        }

        def reserve_call():
            return tool_calls.reserve(
                tool_call_id=call_id,
                tool_type=tool.name,
                runtime_family=tool.runtime.name,
                runtime_identity=tool.runtime.identity,
                user_id=int(g.current_user["id"]),
                username=str(g.current_user["username"]),
                parameter_json=canonical_parameters(parameters),
                input_manifest_json=json.dumps(input_manifest, separators=(",", ":"), sort_keys=True),
                idempotency_key=idempotency_key,
                per_user_limit=TOOL_CONFIG.max_active_per_user,
                global_limit=TOOL_CONFIG.max_active_global,
                workspace_bytes=workspace_bytes,
                reserved_bytes=output_headroom,
                storage_max_bytes=TOOL_CONFIG.storage_max_bytes,
            )

        try:
            reservation = reserve_call()
        except ToolAdmissionError as exc:
            # reserve() resolves Idempotency-Key atomically before it checks
            # storage, so repeating an accepted call returns its original row
            # without touching admission.  A storage rejection — global or the
            # caller's own share — may reclaim terminal workspaces, and then
            # only once.
            if exc.reason not in {"storage_limit", "user_storage_limit"} or not _reclaim_tool_storage(
                required_bytes, int(g.current_user["id"])
            ):
                raise
            reservation = reserve_call()
        if not reservation.created:
            tool_workspace.delete(call_id)
            return jsonify(_tool_follow_up(reservation.call)), 202
    except PermissionError as exc:
        tool_workspace.delete(call_id)
        return jsonify({"error": str(exc)}), 403
    except UploadEncodingError as exc:
        tool_workspace.delete(call_id)
        return jsonify({"error": str(exc), "error_class": "invalid_input", "code": exc.code}), 400
    except ToolWorkspaceError as exc:
        tool_workspace.delete(call_id)
        return jsonify({"error": str(exc), "error_class": "invalid_input"}), 400
    except ToolAdmissionError as exc:
        tool_workspace.delete(call_id)
        response = jsonify({"error": "Tool admission limit reached", "reason": exc.reason})
        response.headers["Retry-After"] = "5"
        return response, 507 if exc.reason in {"storage_limit", "user_storage_limit"} else 429

    try:
        async_result = celery.send_task("revocompute.run_tool_call", args=[call_id], queue="tools")
        tool_calls.update(call_id, celery_task_id=async_result.id)
    except Exception:
        logging.exception("Failed to enqueue Tool call %s", call_id)
        now = time.time()
        tool_calls.transition(
            call_id, expected=("queued",), status="failed", finished_at=now,
            expires_at=now + TOOL_CONFIG.call_ttl_seconds, error_class="runtime_unavailable",
            error="Tool queue is unavailable",
        )
        return jsonify({"error": "Tool queue is unavailable", "error_class": "runtime_unavailable"}), 503
    call = tool_calls.get(call_id) or reservation.call
    response = jsonify(_tool_follow_up(call))
    response.headers["Location"] = f"/compute/api/tool-calls/{call_id}"
    return response, 202


@app.route("/compute/api/tool-calls/<tool_call_id>", methods=["GET"])
@login_required
def tool_call_status(tool_call_id):
    call = _tool_access(tool_call_id)
    return jsonify(_tool_follow_up(call)) if call else (jsonify({"error": "Tool call not found"}), 404)


@app.route("/compute/api/tool-calls/<tool_call_id>/results", methods=["GET"])
@login_required
def tool_call_results(tool_call_id):
    call = _tool_access(tool_call_id)
    if call is None:
        return jsonify({"error": "Tool call not found"}), 404
    if call["status"] in {"queued", "preparing", "running"}:
        return jsonify(_tool_follow_up(call)), 202
    if call["status"] == "failed":
        return jsonify(_tool_follow_up(call)), 422
    return jsonify(json.loads(str(call["result_manifest_json"])))


@app.route("/compute/api/tool-calls/<tool_call_id>/outputs/<output_id>", methods=["GET"])
@login_required
def tool_call_output(tool_call_id, output_id):
    call = _tool_access(tool_call_id)
    if call is None or call["status"] != "finished":
        return jsonify({"error": "Tool output not found"}), 404
    values = json.loads(str(call["result_manifest_json"])).get("outputs", {}).get(output_id)
    if not isinstance(values, list):
        return jsonify({"error": "Tool output not found"}), 404
    if len(values) > 1 and request.args.get("index") is None:
        return jsonify({"error": "An output index is required"}), 400
    try:
        item = values[int(request.args.get("index", "0"))]
    except (ValueError, IndexError):
        return jsonify({"error": "Tool output index is invalid"}), 400
    return send_from_directory(
        tool_workspace.call_root(str(call["tool_call_id"])) / "output", item["path"],
        as_attachment=True, download_name=item["path"],
    )


# ---------------------------------------------------------------------------
# Task API routes
# ---------------------------------------------------------------------------


@app.route("/compute/api/types", methods=["GET"])
@optional_user
def task_types_list():
    """Return registered task types (public — needed by the create-task page)."""
    return jsonify(_available_task_types())


@app.route("/compute/api/task-parameters/<task_type>", methods=["GET"])
def task_parameter_schema(task_type: str):
    """Return the canonical task.yaml-owned JSON Schema for one enabled TaskType."""
    tt, refusal = _enabled_task_type_or_404(task_type)
    if refusal is not None:
        return refusal
    return jsonify(tt.schema)


def _task_guidance(tt) -> dict[str, Any]:
    return {
        "summary": tt.summary,
        "use_when": tt.use_when,
        "input_summary": tt.input_summary,
        "output_summary": tt.output_summary,
        "considerations": list(tt.considerations),
    }


def _parameter_payload(parameter, *, include_help: bool = False) -> dict[str, Any]:
    payload = {
        "name": parameter.name,
        "type": parameter.type,
        "default": parameter.default,
        "required": parameter.required,
        "description": parameter.description,
        "label": parameter.label or parameter.name.replace("_", " ").title(),
        "choices": list(parameter.choices),
        "minimum": parameter.minimum,
        "maximum": parameter.maximum,
        "step": parameter.step,
        "unit": parameter.unit,
        "advanced": parameter.advanced,
        "ui_control": parameter.ui_control,
    }
    if include_help:
        payload["help"] = parameter.help
    return payload


def _submission_payload(tt) -> dict[str, Any] | None:
    """The admission decision a new submission for this method would receive.

    ``None`` when this deployment does not gate submission on Runner readiness,
    so a catalog cannot present a restriction the submission boundary does not
    apply.  The public shape is the boolean only; an authenticated reader also
    gets the server's reason and recovery action so the catalog can explain an
    unavailable method.  No artifact path, digest, receipt, or other admin
    evidence leaves this projection.
    """
    evidence = submission_admission(
        CONFIG.server_dir, tt.runtime.name, manage_db=current_app.config.get("manage_db")
    )
    if evidence is None:
        return None
    accepted = evidence.accepts(tt.name)
    if g.get("current_user") is None:
        return {"submittable": accepted}
    if not accepted and evidence.ready:
        return {
            "ready": False,
            "status": evidence.status.value,
            "reason_code": "LIVE_TEST_CASE_OMITTED",
            "message": "The deployment's Runner acceptance did not run this Task's live-test case",
            "next_action": "live-test",
        }
    return {
        "ready": accepted,
        "status": evidence.status.value,
        "reason_code": evidence.reason_code,
        "message": evidence.message,
        "next_action": evidence.next_action,
    }


def _task_summary(tt, *, include_internal_metadata: bool = False) -> dict[str, Any]:
    payload = {
        "name": tt.name,
        "display_name": tt.display_name,
        "category": tt.category,
        "summary": tt.summary,
        "access": _runner_access_payload(tt, compact=not include_internal_metadata),
        "submission": _submission_payload(tt),
        "detail_url": f"/compute/api/types/{tt.name}",
        "parameters_url": f"/compute/api/task-parameters/{tt.name}",
    }
    if include_internal_metadata:
        payload.update(
            _task_guidance(tt),
            gpus=tt.gpus,
            requires_network=tt.requires_network or any(stage.requires_network for stage in tt.workflow),
            inputs=[
                {
                    "id": role.name,
                    "title": role.title,
                    "type": role.type,
                    "formats": list(role.formats),
                    "cardinality": {"min": role.minimum, "max": role.maximum},
                    "description": role.description,
                    **({"presence": role.presence.to_dict()} if role.presence else {}),
                }
                for role in tt.inputs
            ],
            stage_markers=tt.stage_markers,
            runtime_family=tt.runtime.name,
            citations=[citation.projection() for citation in tt.citations],
        )
        payload["params"] = [_parameter_payload(parameter) for parameter in tt.params]
    return payload


def _runner_access_payload(tt, *, compact: bool = False) -> dict[str, Any]:
    policy = tt.runtime.access_policy
    if policy is None:
        return {"restricted": False, "granted": True, "request_status": None} if compact else {"restricted": False}
    user = g.get("current_user")
    state = policy_state(policy, current_app.config["user_db"], int(user["id"]) if user else None)
    if compact:
        return {
            "restricted": True,
            "granted": bool(state.get("granted")),
            "request_status": state.get("request_status"),
        }
    return state


def _available_task_types(*, include_runner_metadata: bool = False) -> dict[str, Any]:
    """Serialize the ordered, enabled scientific method catalog."""
    manage_db = current_app.config.get("manage_db")
    enabled_types = []
    for tt in list_types():
        if tt.deprecated:
            continue
        if manage_db is not None and manage_db.task_type_is_enabled(tt.name) is False:
            continue
        enabled_types.append(_task_summary(tt, include_internal_metadata=include_runner_metadata))
    category_order = {category.name: category.order for category in list_categories()}
    enabled_types.sort(key=lambda item: (category_order[item["category"]], item["display_name"].lower()))
    return {
        "version": 3,
        "categories": [
            {
                "name": category.name,
                "label": category.label,
                **({"description": category.description, "order": category.order} if include_runner_metadata else {}),
            }
            for category in list_categories()
            if any(task["category"] == category.name for task in enabled_types)
        ],
        "task_types": enabled_types,
    }


def _input_builder_available(builder) -> bool:
    """Whether this deployment can actually serve one registered builder.

    Availability is an operational fact, never a manifest claim: a Task still
    offers ordinary upload when the pinned assets or the optional service are
    absent.
    """
    if builder.adapter == "bionuta":
        root = getattr(CONFIG, "bionuta_root", "")
        if not root or not os.path.isdir(root):
            return False
        return bool(builder.editor_path and builder.adapter_path) and all(
            os.path.isfile(os.path.join(root, *path.lstrip("/").split("/")))
            for path in (builder.editor_path.removeprefix("/compute/bionuta/"),
                         builder.adapter_path.removeprefix("/compute/bionuta/"))
        )
    if builder.adapter == "atomworks":
        # Guests share one account, so a per-user session binding cannot keep
        # two anonymous visitors apart.  The builder stays off for them rather
        # than presenting an editor the gateway will refuse.  Anonymous task
        # detail requests set `current_user` to None.
        if (g.get("current_user") or {}).get("role") == "guest":
            return False
        return bool(getattr(CONFIG, "atomworks_studio_url", ""))
    return False


def _input_workspace_payload(tt) -> dict:
    """Serialize the declarative, non-executable input workspace contract."""
    plugin_ids = {capability.plugin for step in tt.input_workspace for capability in step.capabilities}
    descriptors = []
    for plugin_id in sorted(plugin_ids):
        descriptor = workspace_plugin_descriptor(plugin_id, owner=tt.runtime.name)
        if descriptor is None:
            continue
        descriptors.append(_workspace_plugin_payload(descriptor))
    builders = []
    seen_builders: set[str] = set()
    for capability in iter_capabilities(tt):
        if capability.plugin.split(":", 1)[-1] != "input-builder":
            continue
        identifier = str(capability.options.get("builder") or "")
        builder = input_builder_descriptor(identifier, owner=tt.runtime.name)
        if builder is None or builder.global_id in seen_builders:
            continue
        seen_builders.add(builder.global_id)
        builders.append(input_builders.builder_payload(builder, available=_input_builder_available(builder)))
    return {
        "version": 3,
        "plugins": descriptors,
        "builders": builders,
        "steps": _input_workspace_steps(tt),
    }


#: The server-owned capability that projects the canonical parameter schema.
#: Its id and title are part of the workspace contract, so a client never
#: invents the parameter area it renders.
_CANONICAL_PARAMETERS_CAPABILITY = ("parameters", "task_parameters", "Method settings")


#: The workspace option through which a capability owns named canonical fields.
_FIELD_OWNING_OPTION = "fields"


def _unclaimed_parameter_fields(tt) -> set[str]:
    """Canonical parameter fields no declared capability has taken ownership of.

    Ownership is exactly the two ways the frontend's parameter plugins render a
    field: the generic ``parameters`` plugin, which renders every canonical field
    no capability names in ``options.fields``, and a specialized plugin such as
    ``regions``, which renders the fields it names. Subtracting every declared
    ``options.fields`` entry from the task's schema properties therefore leaves the
    fields nothing in the workspace would render.
    """
    claimed: set[str] = set()
    for capability in iter_capabilities(tt):
        fields = capability.options.get(_FIELD_OWNING_OPTION) or []
        if isinstance(fields, (list, tuple)):
            claimed.update(str(field) for field in fields)
    return {str(name) for name in tt.schema.get("properties", {})} - claimed


def _canonical_parameter_area(tt) -> dict | None:
    """The canonical parameter capability to project, or ``None`` when declared.

    Every executable, user-editable parameter the owning ``task.yaml`` declares
    must be user-discoverable. A workspace that declares the generic ``parameters``
    plugin already renders the whole schema, so it keeps its own declaration. A
    workspace whose capabilities own only *some* canonical fields — a runner-owned
    regions capability naming the fields it draws, for instance — would otherwise
    silently drop the remaining schema, whose defaults the server still applies; so
    does a workspace that declares no parameter capability at all. In both cases a
    capability is returned for the leftover fields, which the projection places and
    the submission boundary accepts. ``None`` means nothing is unclaimed: the
    declaration alone leaves no parameter without a renderer, and adding an area
    would render the schema twice.
    """
    if not tt.schema.get("properties"):
        return None
    plugin, capability_id, title = _CANONICAL_PARAMETERS_CAPABILITY
    for capability in iter_capabilities(tt):
        if capability.plugin.split(":", 1)[-1] == plugin or capability.id == capability_id:
            return None
    if not _unclaimed_parameter_fields(tt):
        return None
    return {"plugin": plugin, "id": capability_id, "title": title, "description": "", "options": {}}


def _input_workspace_steps(tt) -> list[dict]:
    """Project the task's declared steps, with the canonical parameter area.

    The canonical capability is placed in the last step ahead of the terminal
    ``review`` anchor, so the workspace grammar (a files/sequence capability first,
    ``review`` last) still holds and the frontend renders the same schema it would
    have rendered had the manifest declared the capability itself.
    """
    steps = [
        {
            "id": step.id,
            "title": step.title,
            "description": step.description,
            "capabilities": [
                {
                    "plugin": capability.plugin,
                    "id": capability.id,
                    "title": capability.title,
                    "description": capability.description,
                    "options": capability.options,
                }
                for capability in step.capabilities
            ],
        }
        for step in tt.input_workspace
    ]
    capability = _canonical_parameter_area(tt)
    if capability is None or not steps:
        # A manifest with no declared workspace has no step to place the
        # capability in and nothing for the workbench to render; its (empty) step
        # list is projected unchanged.
        return steps
    anchor = next(
        (step for step in reversed(steps) if any(item["plugin"] == "review" for item in step["capabilities"])),
        None,
    )
    if anchor is None:
        # ``_load_input_workspace`` requires a terminal review capability, so a
        # step list without one is not a renderable workspace; place the area at
        # the end of the last step rather than dropping it silently.
        steps[-1]["capabilities"].append(capability)
        return steps
    position = next(index for index, item in enumerate(anchor["capabilities"]) if item["plugin"] == "review")
    anchor["capabilities"].insert(position, capability)
    return steps


@app.route("/compute/api/types/<name>", methods=["GET"])
@optional_user
def task_type_form(name: str):
    """Return a single task type's full form definition (public).

    The client fetches this when the user selects a task type, then
    dynamically builds the upload form from the response.
    """
    try:
        tt, runner = _get_task_type(name)
    except KeyError:
        return jsonify({"error": f"Unknown task type: {name!r}"}), 404
    if tt.deprecated:
        return jsonify({"error": f"Unknown task type: {name!r}"}), 404

    manage_db = current_app.config.get("manage_db")
    if manage_db is not None:
        enabled = manage_db.task_type_is_enabled(tt.name)
        if enabled is False:
            return jsonify({"error": f"Task type {name!r} is disabled"}), 404

    if manage_db is not None:
        # Fail the form early on a broken policy, but do not expose the
        # resolved resource usage to users — resource review is not part of
        # the submission flow.  The real enforcement happens at submission.
        try:
            manage_db.resolve_task_resources(
                tt.name,
                requires_gpu=tt.gpus,
                default_timeout_seconds=runner.max_runtime_seconds,
            )
        except ResourceValidationError as exc:
            return jsonify({"error": f"Task resource policy is invalid: {exc}"}), 503

    workspace_payload = _input_workspace_payload(tt)
    try:
        execution_graph = execution_graph_payload(tt)
    except GraphValidationError as exc:
        return jsonify({"error": f"This task type's execution graph is invalid: {exc}"}), 400
    payload = {
        **_task_summary(tt),
        **_task_guidance(tt),
        "access": _runner_access_payload(tt),
        "definition_version": 4,
        "runtime_family": tt.runtime.name,
        "gpus": tt.gpus,
        "requires_network": tt.requires_network or any(stage.requires_network for stage in tt.workflow),
        "inputs": [
            {
                "id": role.name,
                "title": role.title,
                "type": role.type,
                "formats": list(role.formats),
                "extensions": list(role.extensions),
                "accept": ",".join(role.extensions),
                "cardinality": {"min": role.minimum, "max": role.maximum},
                "description": role.description,
                **({"presence": role.presence.to_dict()} if role.presence else {}),
            }
            for role in tt.inputs
        ],
        "citations": [citation.projection() for citation in tt.citations],
        "workflow": [
            {
                "name": stage.name,
                "display_name": stage.display_name,
                "requires_gpu": stage.requires_gpu,
                "requires_network": stage.requires_network,
                "stage_markers": list(stage.stage_markers),
            }
            for stage in tt.workflow
        ],
        "execution_modes": [
            {
                "id": mode.id,
                "label": mode.label,
                "stages": list(mode.stages),
                "output_contract": mode.output_contract,
                "reuse": [
                    {"port": port_ref, **spec} for port_ref, spec in mode.reuse.items()
                ],
            }
            for mode in tt.execution_modes
        ],
        "max_request_bytes": current_app.config["MAX_CONTENT_LENGTH"],
        "max_decoded_input_bytes": current_app.config["MAX_INPUT_TOTAL_BYTES"],
        "file_encodings": file_encoding_capability(),
        "input_workspace": workspace_payload,
    }
    if execution_graph is not None:
        payload["execution_graph"] = execution_graph
    return jsonify(payload)


def _enabled_task_type_or_404(name: str):
    """Resolve one enabled TaskType, or the response that refuses it.

    Demo reads are public like ``/compute/api/task-parameters``, so they make the
    same admission decision with the same code: an unknown name and a disabled
    TaskType are both a 404, and demo loading never discloses a method the
    catalog would not have offered.
    """
    try:
        tt, _runner = _get_task_type(name)
    except KeyError:
        return None, (jsonify({"error": f"Unknown task type: {name!r}"}), 404)
    if tt.deprecated:
        return None, (jsonify({"error": f"Unknown task type: {name!r}"}), 404)
    manage_db = current_app.config.get("manage_db")
    if manage_db is not None and manage_db.task_type_is_enabled(tt.name) is False:
        return None, (jsonify({"error": f"Task type {name!r} is disabled"}), 404)
    return tt, None


def _demo_payload(tt: Any, demo: Any) -> dict[str, Any]:
    """Project one declared demo into the client contract.

    A demo is a preset, not a Task: the payload carries the named-role files to
    bind, the typed parameters to set, and the provenance a scientist needs to
    judge the fixture.  Nothing here reserves, submits, or authorizes.
    """
    inputs: dict[str, list[dict[str, Any]]] = {}
    for item in demo.files:
        inputs.setdefault(item.role, []).append(
            {
                "role": item.role,
                "path": item.path,
                "sha256": item.sha256,
                "size": item.size,
                "media_type": item.media_type,
                "download_url": url_for(
                    "task_demo_file", name=tt.name, demo_id=demo.id, asset=item.path
                ),
            }
        )
    return {
        "id": demo.id,
        "title": demo.title,
        "purpose": demo.purpose,
        "context": demo.context,
        "source": {"name": demo.source, "url": demo.source_url},
        "license": {"id": demo.license_id, "name": demo.license_name, "url": demo.license_url},
        "inputs": inputs,
        "parameters": demo.parameters,
    }


@app.route("/compute/api/types/<name>/demos", methods=["GET"])
@optional_user
def task_demo_catalog(name: str):
    """Return the deployment-owned demo presets declared by one enabled Task.

    Demos are read-only input presets: the response names the fixture files and
    the parameter values a client may load into the preparation form.  No demo
    is created, reserved, or submitted here, and the server resolves nothing
    from a caller-supplied location -- every fixture is one the Task's own
    declaration already validated.
    """
    tt, refusal = _enabled_task_type_or_404(name)
    if refusal is not None:
        return refusal
    try:
        demos = load_task_demos(tt)
    except DemoContractError:
        # A malformed declaration is an operator problem, not a client one: fail
        # closed without echoing the declaration's own paths back to the caller.
        logging.exception("Task %r declares an invalid demo manifest", tt.name)
        return jsonify({"error": "Demo declarations are unavailable for this task"}), 503
    return jsonify(
        {
            "version": 1,
            "task_type": tt.name,
            "demos": [_demo_payload(tt, demo) for demo in demos],
        }
    )


@app.route("/compute/api/types/<name>/demos/<demo_id>/files/<path:asset>", methods=["GET"])
@optional_user
def task_demo_file(name: str, demo_id: str, asset: str):
    """Serve one file an enabled Task's demo declaration already validated.

    The request is resolved by allowlist membership only: the declared fixture
    list is the sole source of paths, so a traversal, an absolute path, or an
    undeclared file simply is not a member and is refused.  Serving re-reads the
    same directory the declaration validated, and the response carries the
    declared media type rather than a type guessed from the request.

    The catalog and this route deliberately read the manifest at different scope,
    and a caller should read the two together.  ``task_demo_catalog`` validates the
    manifest whole and publishes nothing at all if *any* demo in it is invalid, so
    a caller that saw a ``503`` there has no catalog.  This route resolves only the
    demo the request names, so a demo that is itself valid is still served while a
    sibling declared beside it is not.  An asset request is therefore not a claim
    that the Task's catalog is publishable; it is a claim about the one declaration
    the request names.
    """
    tt, refusal = _enabled_task_type_or_404(name)
    if refusal is not None:
        return refusal
    try:
        demo = load_task_demo(tt, demo_id)
    except DemoContractError:
        logging.exception("Task %r declares an invalid demo manifest", tt.name)
        abort(404)
    if demo is None:
        abort(404)
    declared = resolve_demo_file(demo, asset)
    if declared is None:
        abort(404)
    root = demo_root(tt)
    if root is None:
        abort(404)
    response = send_from_directory(root, declared.path, mimetype=declared.media_type, conditional=True)
    # The fixture is a public, digest-declared sample, so it is cacheable; the
    # declaration's own identity is what the client verifies it against.
    response.headers["Cache-Control"] = "public, max-age=300"
    return response


@app.route("/compute/api/types/<name>/workspace/normalize", methods=["POST"])
@login_required
def normalize_workspace(name: str):
    """Normalize one stateful capability through its server-owned adapter.

    This runs the same Runner-owned normalizer the submission path runs, so it
    carries the same CSRF gate as every other state-changing POST: the caller
    must present a Bearer token.  The endpoint has no side effects, but keeping
    "state-changing POST" one rule rather than a per-route judgement call is what
    keeps the next POST from being the one that is missed.
    """
    if blocked := require_bearer_auth():
        return blocked
    try:
        tt, _ = _get_task_type(name)
    except KeyError:
        return jsonify({"error": f"Unknown task type: {name!r}"}), 404
    payload = request.get_json(silent=True) or {}
    capability = next((item for item in iter_capabilities(tt) if item.id == payload.get("capability_id")), None)
    adapter = workspace_backend(capability.plugin) if capability is not None else None
    if adapter is None:
        return jsonify({"error": "Unknown normalizable workspace capability"}), 400
    try:
        result = normalize_capability(adapter[0], payload.get("value"))
    except WorkspaceValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(result)


_WORKSPACE_KEY_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

# Batch delete runs one synchronous artifact removal per supplied id inside
# the request, so the batch is bounded like every other caller-supplied list.
_MAX_BATCH_DELETE_TASKS = 100


class InputPreflightError(ValueError):
    def __init__(self, item: dict[str, Any], code: str, message: str):
        super().__init__(message)
        self.item = item
        self.code = code


def _input_contract_error(code: str, message: str, *, role: str | None = None, format_name: str | None = None):
    detail = {"code": code, "message": message}
    if role is not None:
        detail["role"] = role
    if format_name is not None:
        detail["format"] = format_name
    return jsonify({"error": message, "details": [detail]}), 400


def _role_by_name(task_type: Any, name: str):
    return next((role for role in task_type.inputs if role.name == name), None)


def _validate_role_counts(task_type: Any, role_names: list[str], parameters: dict[str, Any] | None = None):
    known = {role.name for role in task_type.inputs}
    unknown = next((name for name in role_names if name not in known), None)
    if unknown is not None:
        return _input_contract_error("input_role_unknown", f"Unknown input role: {unknown}", role=unknown)
    parameters = parameters or {}
    for role in task_type.inputs:
        count = role_names.count(role.name)
        minimum, maximum = role.cardinality(parameters)
        if minimum <= count <= maximum:
            continue
        presence = getattr(role, "presence", None)
        selected = parameters.get(presence.parameter) if presence is not None else None
        if presence is not None and selected is not None:
            selected = str(selected)
            if selected in presence.required_when and count < minimum:
                message = (
                    f"Input role {role.name!r} is required when "
                    f"{presence.parameter!r} is {selected!r}."
                )
                return _input_contract_error("input_role_presence", message, role=role.name)
            if selected in presence.forbidden_when and count > maximum:
                message = (
                    f"Input role {role.name!r} is not accepted when "
                    f"{presence.parameter!r} is {selected!r}."
                )
                return _input_contract_error("input_role_presence", message, role=role.name)
        message = f"Input role {role.name!r} requires {minimum}..{maximum} file(s); received {count}."
        return _input_contract_error("input_role_cardinality", message, role=role.name)
    return None


_TOOL_OUTPUT_REFERENCE = re.compile(r"@(tool_call_[A-Za-z0-9_-]{32})/([A-Za-z0-9][A-Za-z0-9_.-]{0,199})\Z")


def _resolve_tool_outputs(
    tt: Any, expressions: list[str], role_names: list[str]
) -> tuple[list[dict[str, Any]], tuple[Any, int] | None]:
    """Resolve server-owned Tool outputs into bounded Task input sources.

    A reference names a finished Tool call owned by the caller and one output
    file from its published result manifest.  The bytes are copied from the
    Tool workspace into the same quarantine an upload uses, so the immutable
    role snapshot preserves them with the Tool call's provenance; the browser
    never downloads and re-uploads them.

    Structural checks and the declared-size budget run before any byte is read:
    a repeated or oversized reference is refused from cheap metadata, so a
    request cannot force unbounded reads in the web worker.
    """
    if len(expressions) != len(role_names):
        return [], _input_contract_error(
            "input_role_binding", "Every Tool output reference must be bound to an input role."
        )
    max_references = int(current_app.config["MAX_INPUT_FILES"])
    if len(expressions) > max_references:
        return [], _input_contract_error(
            "input_file_count_limit",
            f"Submission contains more than the {max_references} input file limit.",
        )
    budget = DecodeBudget(int(current_app.config["MAX_TOOL_OUTPUT_INPUT_BYTES"]))
    resolved = []
    seen: set[tuple[str, str]] = set()
    for expression, role_name in zip(expressions, role_names, strict=True):
        match = _TOOL_OUTPUT_REFERENCE.fullmatch(expression.strip())
        if match is None:
            return [], _input_contract_error(
                "tool_output_reference_invalid", "Invalid Tool output reference", role=role_name
            )
        role = _role_by_name(tt, role_name)
        if role is None:
            return [], _input_contract_error("input_role_unknown", f"Unknown input role: {role_name}", role=role_name)
        call_id, name = match.groups()
        key = (role_name, name)
        if key in seen:
            return [], _input_contract_error(
                "input_namespace_collision",
                "Two inputs resolve to the same path within one role.",
                role=role_name,
            )
        seen.add(key)
        format_name = os.path.splitext(name)[1].lower().removeprefix(".")
        if format_name not in role.formats:
            return [], _input_contract_error(
                "input_role_format",
                f"Input role {role_name!r} does not accept {format_name or 'files without a format extension'}.",
                role=role_name,
                format_name=format_name or None,
            )
        call = tool_calls.get_owned(call_id, int(g.current_user["id"]))
        if call is None or call["status"] != "finished":
            return [], _input_contract_error(
                "tool_output_reference_unavailable",
                "Tool output reference is unavailable",
                role=role_name,
            )
        try:
            expires_at = float(call.get("expires_at"))
        except (TypeError, ValueError):
            expires_at = 0.0
        if expires_at <= time.time():
            return [], _input_contract_error(
                "tool_output_reference_unavailable",
                "Tool output reference has expired",
                role=role_name,
            )
        try:
            outputs = json.loads(str(call["result_manifest_json"])).get("outputs", {})
        except (TypeError, json.JSONDecodeError):
            outputs = {}
        declared = next(
            (
                item
                for values in outputs.values() if isinstance(values, list)
                for item in values if isinstance(item, dict) and item.get("path") == name
            ),
            None,
        )
        if declared is None:
            return [], _input_contract_error(
                "tool_output_reference_invalid", "Tool output is not declared by its result manifest", role=role_name
            )
        declared_sha256 = declared.get("sha256")
        declared_size = declared.get("size")
        if (
            not isinstance(declared_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", declared_sha256) is None
            or not isinstance(declared_size, int)
            or isinstance(declared_size, bool)
            or declared_size < 0
        ):
            return [], _input_contract_error(
                "tool_output_reference_invalid", "Tool output manifest identity is invalid", role=role_name
            )
        try:
            budget.consume(declared_size)
        except UploadEncodingError as exc:
            return [], _input_contract_error(exc.code, str(exc), role=role_name)
        physical = tool_workspace.call_root(call_id) / "output" / name
        if physical.is_symlink() or not physical.is_file():
            return [], _input_contract_error(
                "tool_output_reference_unavailable", "Tool output is no longer available", role=role_name
            )
        if physical.stat().st_size != declared_size:
            return [], _input_contract_error(
                "tool_output_reference_mismatch",
                "Tool output no longer matches its result manifest",
                role=role_name,
            )
        digest = hashlib.sha256()
        size = 0
        with physical.open("rb") as stream:
            # Read no more than the declared size: a grown file is a mismatch,
            # not another full read of attacker-chosen bytes.
            remaining = declared_size
            while remaining:
                chunk = stream.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                size += len(chunk)
                remaining -= len(chunk)
                digest.update(chunk)
        if digest.hexdigest() != declared_sha256 or size != declared_size:
            return [], _input_contract_error(
                "tool_output_reference_mismatch",
                "Tool output no longer matches its result manifest",
                role=role_name,
            )
        resolved.append(
            {
                "filename": name,
                "source_path": str(physical),
                "format": format_name,
                "sha256": digest.hexdigest(),
                "size": size,
                "source": {
                    "kind": "tool_output",
                    "tool_call_id": call_id,
                    "tool_type": str(call["tool_type"]),
                    "artifact_path": name,
                    "sha256": digest.hexdigest(),
                    "size": size,
                },
                "role": role_name,
            }
        )
    return resolved, None


def _validate_input_uploads(task_type: str | None = None, parameters: dict[str, Any] | None = None):
    """Apply transport and task-role checks without assigning meaning by upload order."""
    task_type = task_type or default_task_type()
    try:
        tt, _ = _get_task_type(task_type)
    except KeyError:
        return None, (jsonify({"error": f"Unknown task type: {task_type}"}), 400)
    uploads = request.files.getlist("files") or request.files.getlist("file")
    uploads = [uploaded for uploaded in uploads if uploaded.filename]
    try:
        encodings = parse_declarations(
            request.form.getlist(DECLARATION_FIELD),
            len(uploads),
            request_content_encoding=request.headers.get("Content-Encoding"),
            part_content_encodings=[uploaded.headers.get("Content-Encoding") for uploaded in uploads],
        )
    except UploadEncodingError as exc:
        return None, _input_contract_error(exc.code, str(exc))
    max_input_files = int(current_app.config["MAX_INPUT_FILES"])
    if len(uploads) > max_input_files:
        return None, _input_contract_error(
            "input_file_count_limit",
            f"Submission contains more than the {max_input_files} input file limit.",
        )
    submitted_roles = request.form.getlist("input_roles")
    if len(submitted_roles) != len(uploads):
        return None, _input_contract_error(
            "input_role_binding", "Every uploaded file must be bound to an input role."
        )
    tool_references = request.form.getlist("tool_output_references")
    tool_roles = request.form.getlist("tool_output_roles")
    if len(tool_references) != len(tool_roles):
        return None, _input_contract_error(
            "input_role_binding", "Every Tool output reference must be bound to an input role."
        )
    # Every structural refusal runs before the resolver reads any referenced
    # output: unknown roles, cardinality, and the file-count cap are cheap
    # metadata checks, so a repeated or oversized request cannot force the web
    # worker to hash the same server-owned bytes many times.
    declared_roles = [*submitted_roles, *tool_roles]
    if len(uploads) + len(tool_references) > max_input_files:
        return None, _input_contract_error(
            "input_file_count_limit",
            f"Submission contains more than the {max_input_files} input file limit.",
        )
    if error := _validate_role_counts(tt, declared_roles, parameters):
        return None, error
    tool_inputs, tool_error = _resolve_tool_outputs(tt, tool_references, tool_roles)
    if tool_error is not None:
        return None, tool_error
    if len(tool_inputs) != len(tool_references):
        return None, _input_contract_error(
            "input_role_binding", "Every Tool output reference must resolve to one input."
        )
    submitted_paths = request.form.getlist("input_paths")
    validated: list[tuple[Any, str, str, str, str]] = []
    seen_paths: set[tuple[str, str]] = set()
    for index, (uploaded, role_name, encoding) in enumerate(
        zip(uploads, submitted_roles, encodings, strict=True)
    ):
        raw_path = submitted_paths[index] if index < len(submitted_paths) else uploaded.filename
        safe_path, reason = canonical_relative_path(raw_path)
        role = _role_by_name(tt, role_name)
        if safe_path is None:
            return None, _input_contract_error(reason or "input_path_invalid", "Invalid input path")
        key = (role_name, safe_path)
        if key in seen_paths:
            # The canonical path is the namespace identity, so a repeat is either
            # an outright duplicate claim or a collision the sanitizer created
            # (two distinct submissions folding onto one path).  Both are
            # failures: the snapshot is a filesystem, and one submission must
            # never silently overwrite another's bytes.
            return None, _input_contract_error(
                "input_namespace_collision",
                "Two inputs resolve to the same path within one role.",
                role=role_name,
            )
        format_name = os.path.splitext(safe_path)[1].lower().removeprefix(".")
        if role is None or format_name not in role.formats:
            return None, _input_contract_error(
                "input_role_format",
                f"Input role {role_name!r} does not accept {format_name or 'files without a format extension'}.",
                role=role_name,
                format_name=format_name or None,
            )
        seen_paths.add(key)
        validated.append((uploaded, safe_path, role_name, format_name, encoding))
    for item in tool_inputs:
        safe_path, reason = canonical_relative_path(item["filename"])
        if safe_path is None:
            return None, _input_contract_error(reason or "input_path_invalid", "Invalid input path")
        key = (item["role"], safe_path)
        if key in seen_paths:
            return None, _input_contract_error(
                "input_namespace_collision",
                "Two inputs resolve to the same path within one role.",
                role=item["role"],
            )
        seen_paths.add(key)
        validated.append(
            (
                SimpleNamespace(filename=item["filename"], source_path=item["source_path"], source=item["source"]),
                safe_path,
                item["role"],
                item["format"],
                IDENTITY,
            )
        )
    # A path may not also be a directory prefix of another path in the same role:
    # ``x.pdb`` cannot be both a file and the directory ``x.pdb/`` the other path
    # needs.  The collision set above only catches exact repeats, so a prefix
    # pair would otherwise reach materialization, where ``copyfile`` fails and the
    # request dies as a 500 with a durable failed row and orphan state.
    for _uploaded, safe_path, role_name, _format, _encoding in validated:
        prefix = safe_path + "/"
        if any(
            other_role == role_name and other_path.startswith(prefix)
            for _other_uploaded, other_path, other_role, _other_format, _other_encoding in validated
        ):
            return None, _input_contract_error(
                "input_namespace_collision",
                f"Input path {safe_path!r} is also used as a directory by another input.",
                role=role_name,
            )
    return validated, None


def _quarantine_uploaded_inputs(
    uploads: list[tuple[Any, str, str, str, str]],
    task_type: str,
) -> tuple[list[dict[str, Any]], dict[str, str], list[str]]:
    """Quarantine and validate every input before extension code can inspect it."""
    metadata = _request_metadata()
    saved: list[dict[str, Any]] = []
    quarantined: list[str] = []
    upload_limits = DecodeLimits(
        encoded_max_bytes=int(current_app.config["MAX_CONTENT_LENGTH"]),
        decoded_max_bytes=int(current_app.config["MAX_INPUT_FILE_BYTES"]),
        decoded_total_max_bytes=int(current_app.config["MAX_INPUT_TOTAL_BYTES"]),
    )
    upload_budget = DecodeBudget(upload_limits.decoded_total_max_bytes)
    tool_output_limits = DecodeLimits(
        encoded_max_bytes=int(current_app.config["MAX_TOOL_OUTPUT_INPUT_BYTES"]),
        decoded_max_bytes=int(current_app.config["MAX_TOOL_OUTPUT_INPUT_BYTES"]),
        decoded_total_max_bytes=int(current_app.config["MAX_TOOL_OUTPUT_INPUT_BYTES"]),
    )
    tool_output_budget = DecodeBudget(tool_output_limits.decoded_total_max_bytes)
    try:
        for uploaded, relative_path, role, format_name, encoding in uploads:
            temp_name = f".tmp_{os.urandom(8).hex()}_{os.path.basename(relative_path)}"
            temp_path = _safe_join(app.config["UPLOAD_FOLDER"], temp_name)
            quarantined.append(temp_path)
            hasher = hashlib.sha256()
            item = {
                "original_name": uploaded.filename,
                "relative_path": relative_path,
                "blob_path": temp_path,
                "role": role,
                "format": format_name,
            }
            file_bytes = 0
            # An uploaded part owns its Flask stream; a server-owned Tool output
            # is opened here and closed once its bytes are quarantined. The two
            # sources have separate quotas: a Tool output was already bounded by
            # the Tool's own output ceiling, while an upload stays under the
            # browser-facing Task cap.
            source_path = getattr(uploaded, "source_path", None)
            if source_path is None:
                stream = uploaded.stream
                limits, budget = upload_limits, upload_budget
            else:
                stream, limits, budget = None, tool_output_limits, tool_output_budget
                try:
                    # Do not follow a link swapped in after reference
                    # verification; the digest check below is the second guard.
                    descriptor = os.open(source_path, os.O_RDONLY | os.O_NOFOLLOW)
                    stream = os.fdopen(descriptor, "rb")
                except OSError as exc:
                    raise InputPreflightError(
                        item, "tool_output_reference_unavailable", "Tool output is no longer available"
                    ) from exc
            with open(temp_path, "wb") as handle:
                try:
                    decoded = DecodedStream(stream, encoding, limits, budget=budget)
                    while chunk := decoded.read(65536):
                        file_bytes += len(chunk)
                        handle.write(chunk)
                        hasher.update(chunk)
                except UploadEncodingError as exc:
                    raise InputPreflightError(item, exc.code, str(exc)) from exc
                finally:
                    if source_path is not None:
                        stream.close()
            item["hash"] = hasher.hexdigest()
            item["size"] = file_bytes
            if source := getattr(uploaded, "source", None):
                if item["hash"] != source.get("sha256") or item["size"] != source.get("size"):
                    raise InputPreflightError(
                        item, "tool_output_reference_mismatch", "Tool output changed during materialization"
                    )
                item["source"] = source
            saved.append(item)
        tt = _get_task_type(task_type)[0]
        for item in saved:
            role = _role_by_name(tt, item["role"])
            logical_type = role.type if role else "file"
            error = validate_input_file(item["blob_path"], item["relative_path"], logical_type=logical_type)
            code = "input_format_invalid"
            if error is None:
                error = validate_logical_input(item["blob_path"], item["format"], logical_type)
                code = "input_logical_type_invalid"
            if error is not None:
                # A resource-limit outcome carries the bounded code itself, so a
                # hostile input that exhausted the isolated parser is reported as
                # a resource limit rather than as an indistinguishable malformed
                # file whose only distinguishing detail is prose.
                if error == VALIDATOR_RESOURCE_LIMIT_ERROR:
                    code = VALIDATOR_RESOURCE_LIMIT_ERROR
                raise InputPreflightError(item, code, error)
            # Bind the admission decision to the exact bytes just validated.  The
            # digest is computed from the quarantine file that validation read,
            # so the receipt names the byte stream execution will later consume,
            # not a path that could be re-resolved to something else.
            item["validation_receipt"] = ValidationReceipt(
                sha256=item["hash"],
                size=item["size"],
                format=item["format"],
                logical_type=logical_type,
                relative_path=item["relative_path"],
                role=item["role"],
            ).as_record()
    except Exception:
        for path in quarantined:
            if os.path.exists(path):
                os.remove(path)
        raise
    return saved, metadata, quarantined


def _reuse_input_refusal(
    declared_reuse: dict[str, dict[str, Any]],
    reuse_identity: dict[str, dict[str, Any]],
    saved: list[dict[str, Any]],
) -> tuple[str, str] | None:
    """Refuse a reuse reference the submission's own inputs do not reproduce.

    A reused artifact is only meaningful for the input it was prepared from, so
    each manifest-declared input role must carry the same per-role content
    digest as the source Task's immutable snapshot.
    """
    consumer: dict[str, list[dict[str, Any]]] = {}
    for item in saved:
        consumer.setdefault(item["role"], []).append({"sha256": item["hash"], "size": item["size"]})
    for spec in declared_reuse.values():
        source_inputs = (reuse_identity.get(spec["role"]) or {}).get("source_inputs") or {}
        for input_role in spec.get("inputs", []):
            files = consumer.get(input_role)
            if not files:
                return (
                    "reuse_input_missing",
                    f"The reused artifact was prepared from input role {input_role!r}; "
                    f"provide that input to reuse it.",
                )
            if source_inputs.get(input_role) != role_input_digest(files):
                return (
                    "reuse_input_mismatch",
                    f"The provided {input_role!r} input does not match the input the source Task "
                    f"was prepared from.",
                )
    return None


def _derive_task_id(
    saved: list[dict[str, Any]],
    task_type: str,
    params: dict[str, Any],
    user_storage_key: str,
    execution_mode: str = "full",
    reuse: dict[str, Any] | None = None,
    cloned_from: str | None = None,
) -> str:
    """Derive the prospective Task ID after security and contract normalization.

    The execution mode is part of the identity: the same bytes submitted as
    ``prepare_only`` and as ``full`` are different scientific requests and must
    not deduplicate onto one Task.
    """
    identity_inputs: dict[str, list[dict[str, str]]] = {}
    for item in saved:
        identity_inputs.setdefault(item["role"], []).append(
            {
                "path": item["relative_path"],
                "sha256": item["hash"],
                "validation_receipt": item.get("validation_receipt"),
            }
        )
    identity = {
        "task_type": task_type,
        "execution_mode": execution_mode,
        "params": params,
        "inputs": identity_inputs,
    }
    # Only a reference-carrying submission adds the key, so the full/prepare
    # identities of this branch keep the exact value they had before reuse.
    if reuse:
        identity["reuse"] = reuse
    # Only a clone adds this key, so ordinary submissions keep the exact identity
    # they had before cloning existed. A clone of unchanged content is still a
    # distinct draft lineage rather than a silent dedupe onto its source.
    if cloned_from:
        identity["cloned_from"] = cloned_from
    content_id = hashlib.sha256(
        json.dumps(identity, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).hexdigest()
    return _task_id_for_upload(content_id, user_storage_key)


def _promote_preflight_inputs(saved: list[dict[str, Any]]) -> None:
    """Promote security-approved inputs into the content-addressed blob store."""
    for item in saved:
        source = item["blob_path"]
        destination = _safe_join(app.config["UPLOAD_FOLDER"], f"{item['hash']}.upload")
        if not os.path.exists(destination):
            os.replace(source, destination)
        item["blob_path"] = destination


def _cleanup_quarantine(paths: list[str]) -> None:
    for path in paths:
        if os.path.exists(path):
            os.remove(path)


_ARTIFACT_REFERENCE_PATTERN = re.compile(r"@([a-fA-F0-9]{32})/(.+)")


def _resolve_task_owner() -> dict[str, Any]:
    user = g.current_user
    storage_key = user.get("storage_key")
    if not storage_key:
        raise RuntimeError("User storage identity is unavailable")
    return {"submitted_by_user_id": int(user["id"]), "storage_key": storage_key}


def _result_publication_state(task: dict[str, Any]) -> str:
    """Return the bounded publication state of a task's result.

    One reader answers for every surface: the status payload, the results route,
    the archive, and the readiness probes all report the same state, so a
    consumer never has to guess why a result it can see is not readable.
    """
    return current_app.config["storage_resolver"].publication_state(task)


#: Operator- and client-facing reason for each non-available publication state.
#: The state is the machine-readable fact; this is its human-readable projection,
#: and it is the difference between "quarantined, and here is why" and a bare
#: not-found.
_PUBLICATION_REASON_TEXT = {
    PUBLICATION_MANIFEST_MISSING: "The published result manifest is missing from storage.",
    PUBLICATION_MANIFEST_UNREADABLE: "The published result manifest is unavailable.",
    PUBLICATION_UNANCHORED: "This result predates server-owned publication identity and is quarantined; run the task again to publish it.",
    PUBLICATION_ANCHOR_MISMATCH: "The result manifest no longer matches the publication Core recorded for this task.",
    PUBLICATION_ANCHOR_INVALID: "The recorded publication identity for this task is invalid.",
    PUBLICATION_NOT_FINALIZED: "The task published no result manifest.",
}


def _publication_report(task: dict[str, Any]) -> dict[str, Any]:
    """Return ``{"state", "reason"}`` for a task's result publication."""
    state = _result_publication_state(task)
    return {"state": state, "reason": None if state == PUBLICATION_AVAILABLE else _PUBLICATION_REASON_TEXT.get(state)}


def _publication_refusal_response(md5sum: str, publication: str):
    """The one 409 body for a result the publication reader will not serve.

    Requesting a new archive and downloading a cached one are the same
    publication decision, so both answer with this: the bounded state and its
    reason, never bytes assembled from a result Core's reader refuses.
    """
    return (
        jsonify(
            {
                "status": "error",
                "md5sum": md5sum,
                "message": _PUBLICATION_REASON_TEXT.get(publication) or "result manifest not found",
                "result_publication": publication,
            }
        ),
        409,
    )


def _task_display_name(task: dict[str, Any], task_id: str) -> str:
    raw = ntpath.basename(os.path.basename(str(task.get("filename") or "")))
    display = "".join(character for character in unicodedata.normalize("NFC", raw) if not unicodedata.category(character).startswith("C"))
    return display[:255] or task_id


def _task_follow_up_payload(md5sum: str, status: str) -> dict[str, Any]:
    task = task_store.get_task(md5sum)
    # A task's result publication is reported as its bounded state, not just a
    # boolean: "finished, results not readable" is answered with *why*, and the
    # legacy corpus -- results finalized before publication identity was recorded
    # -- reports ``unanchored`` here rather than silently disappearing.
    publication = _result_publication_state(task) if task is not None else None
    payload = {
        "task_id": md5sum,
        "md5sum": md5sum,
        "task_type": (task.get("task_type") or default_task_type()) if task is not None else default_task_type(),
        "display_name": _task_display_name(task, md5sum) if task is not None else md5sum,
        "status": status,
        # The server owns which statuses are terminal; clients polling this
        # endpoint stop on this flag rather than mirroring the vocabulary.
        "terminal": task_state.normalize(status) in task_state.POLLING_COMPLETE,
        "status_url": f"/compute/api/running/{md5sum}",
        "results_url": f"/compute/api/results/{md5sum}",
        "result_available": publication == PUBLICATION_AVAILABLE,
        "result_publication": publication,
    }
    # Per-item progress and the standardized task outcome.  Absent until the
    # runner reports them, so a single-input task's payload is unchanged.
    if task is not None:
        summary = _progress_summary(task) or {}
        payload.update({key: value for key, value in summary.items() if value is not None})
        stages = stage_projection(task)
        if stages is not None:
            payload["stages"] = stages
    return payload


def _task_submission_response(md5sum: str, status: str, code: int):
    response = jsonify(_task_follow_up_payload(md5sum, status))
    response.headers["Location"] = f"/compute/api/running/{md5sum}"
    return response, code


def _existing_upload_response(existing_task: dict[str, Any] | None, md5sum: str):
    if not existing_task:
        return None
    if not _task_access_allowed(existing_task):
        return _task_not_found(md5sum)
    status = task_state.normalize(existing_task["status"])
    if status == task_state.FINISHED:
        return _task_submission_response(md5sum, task_state.FINISHED, 302)
    if status in task_state.ACTIVE | task_state.DISPOSAL_CLAIMS:
        payload = _task_follow_up_payload(md5sum, "Task already queued or running")
        payload["task_status"] = status
        response = jsonify(payload)
        response.headers["Location"] = payload["status_url"]
        return response, 202
    # The Task ID is derived from the submitted content, so a row that still
    # owns artifacts, a possibly-live allocation, or a resumable cleanup
    # reserves that ID.  Ownership of an allocation is what matters, not status
    # alone: orphan recovery records `failed` without confirming cancellation
    # and leaves `slurm_job_id` set.  Reusing such an ID cannot be distinguished
    # from a retry of the original submission, and the original may still be
    # winding down asynchronously, so the resubmission is answered with the
    # existing task rather than re-prepared and re-dispatched.  A `finished`
    # row keeps its 302 above; a `failed` row whose handle was cleared falls
    # through and may be re-prepared normally.
    if status in task_state.LOCKED or existing_task.get("slurm_job_id") or existing_task.get("container_id"):
        return _task_submission_response(md5sum, status, 409)
    return None


def _submission_in_progress_response(md5sum: str, claim) -> tuple:
    """Answer a submission that lost, or could not take, the preparation claim.

    The claim distinguishes the cases the old code could not: another request is
    preparing the ID right now, the row is settled, or it was dispatched.  Only
    the first has no row yet — the winner has not written it — so answering from
    the row when there is one keeps every already-visible outcome identical.
    """
    if claim.row is not None:
        return _existing_upload_response(claim.row, md5sum) or _task_submission_response(
            md5sum, str(claim.row.get("status") or "pending"), 409
        )
    payload = _task_follow_up_payload(md5sum, "Task preparation already in progress")
    payload["task_status"] = "pending"
    response = jsonify(payload)
    response.headers["Location"] = payload["status_url"]
    return response, 202


def _prepare_task_record(
    md5sum: str,
    saved_inputs: list[dict[str, Any]],
    metadata: dict[str, str],
    task_type: str | None = None,
    input_form: dict[str, Any] | None = None,
    task_owner: dict[str, Any] | None = None,
) -> dict[str, Any]:
    task_type = task_type or default_task_type()
    if not task_owner:
        raise ValueError("Task owner is required")
    representative = min(saved_inputs, key=lambda item: (item["role"], item["relative_path"])) if saved_inputs else None
    return {
        "filename": representative["relative_path"] if representative else "Generated structure",
        "file_path": representative["blob_path"] if representative else "",
        "uploaded_at": time.time(),
        "started_at": None,
        "finished_at": None,
        "walltime": None,
        "is_binary": int(_is_binary_file(representative["blob_path"])) if representative else 0,
        "source_ip": metadata["ip"],
        "user_agent": metadata["user_agent"],
        "username": metadata["username"],
        "submitted_by_user_id": task_owner["submitted_by_user_id"],
        "request_headers": metadata["headers_json"],
        "local_user": _local_user_identity(),
        "celery_task_id": None,
        "run_stage": None,
        "task_type": task_type,
        "input_form": json.dumps(input_form) if input_form else None,
        "storage_key": task_owner["storage_key"],
        "artifact_provenance": json.dumps([], sort_keys=True),
    }


def _materialize_task_tree(
    md5sum: str,
    saved_inputs: list[dict[str, Any]],
    task_manifest: dict[str, Any],
    task_owner: dict[str, Any],
) -> None:
    """Write one Task's input snapshot and empty output root.

    Called only by the request that *won* the Task-ID preparation claim, so the
    content-derived directory tree it deletes and recreates is one nobody else
    owns.  Splitting this out of ``_prepare_task_record`` matters because the
    deletion is destructive: it must never run before ownership is settled, or
    two concurrent first submissions of identical content would each destroy
    and rebuild the same tree while racing for the ID.
    """
    task_identity = {
        "md5sum": md5sum,
        "storage_key": task_owner["storage_key"],
    }
    resolver = app.config["storage_resolver"]
    workspace_dir = resolver.get_input_root(task_identity)
    if os.path.exists(workspace_dir):
        shutil.rmtree(workspace_dir)
    snapshot_root = _safe_join(workspace_dir, "inputs")
    os.makedirs(snapshot_root, exist_ok=True)
    for item in saved_inputs:
        destination = _safe_join(snapshot_root, item["role"], *item["relative_path"].split("/"))
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        shutil.copyfile(item["blob_path"], destination)
        os.chmod(destination, 0o440)

    result_dir = resolver.get_output_root(task_identity)
    if os.path.exists(result_dir):
        shutil.rmtree(result_dir)
    os.makedirs(result_dir, exist_ok=True)
    zip_path = resolver.get_archive_path(task_identity)
    if os.path.exists(zip_path):
        os.remove(zip_path)

    # The manifest lands inside the snapshot the copy above created.
    manifest_path = _safe_join(snapshot_root, "task.json")
    with open(manifest_path, "w", encoding="utf-8") as handle:
        json.dump(task_manifest, handle, indent=2, sort_keys=True)


def _input_preflight_error_response(error: InputPreflightError):
    item = error.item
    message = str(error)
    return jsonify(
        {
            "error": message,
            "details": [
                {
                    "code": error.code,
                    "role": item["role"],
                    "format": item["format"],
                    "path": item["relative_path"],
                    "message": message,
                }
            ],
        }
    ), 400


@app.errorhandler(RequestEntityTooLarge)
def _request_entity_too_large(_error):
    limit = request.max_content_length or current_app.config["MAX_CONTENT_LENGTH"]
    message = f"Request body exceeds the {limit} byte limit."
    finding = PreflightFinding(code="request_size_limit", message=message)
    emit_event(
        "preflight.security_rejected",
        level="WARNING",
        request_id=g.request_id,
        reason_code="request_size_limit",
    )
    if request.path.startswith("/compute/api/preflight/"):
        result = TaskPreflightResult(
            valid=False,
            security=PreflightPhase(status="failed"),
            contract=PreflightPhase(status="not_checked"),
            admission=PreflightAdmission(allowed=False),
            errors=[finding],
        )
        return jsonify(result.model_dump(exclude_none=True)), 413
    return jsonify({"error": message, "details": [finding.model_dump(exclude_none=True)]}), 413


@app.errorhandler(RecursionError)
def _request_nesting_too_deep(_error):
    """A deeply nested JSON body is malformed input, not a server fault.

    ``json.loads`` signals excessive nesting with ``RecursionError``, which
    ``get_json(silent=True)`` does not suppress (it only swallows
    ``ValueError``), so without this the body reaches the client as a 500.
    """
    logging.warning("Rejected a request body that exceeded the JSON nesting limit")
    message = "Request body is nested too deeply."
    return jsonify({"error": message, "details": [{"code": "request_size_limit", "message": message}]}), 400


@app.route("/compute/api/post", methods=["POST"])
@login_required
@rate_limit(max_requests=30, window_seconds=3600)
def upload_file():
    emit_event("task.submission.started", request_id=g.request_id)
    return _handle_submission()


@app.route("/compute/api/preflight/<task_type>", methods=["POST"])
@login_required
def preflight_task(task_type: str):
    emit_event("preflight.started", request_id=g.request_id)
    response = make_response(_rate_limited_preflight(task_type))
    if response.status_code < 400:
        return response
    payload = response.get_json(silent=True) or {}
    details = payload.get("details") if isinstance(payload.get("details"), list) else []
    detail = details[0] if details and isinstance(details[0], dict) else {}
    code = str(
        detail.get("code")
        # A refusal that names its own stable code at the envelope's top level
        # keeps it through the preflight projection instead of degrading to the
        # HTTP-status default: the demo's ``demo_read_only`` is what the client
        # matches on, and both submission endpoints must name it the same way.
        or payload.get("code")
        or {
            400: "contract_invalid",
            401: "authentication_required",
            403: "admission_denied",
            429: "admission_limited",
        }.get(response.status_code, "admission_unavailable")
    )
    # The phase and the emitted event come from the one Core-owned vocabulary,
    # so a new admission reason code is classified once rather than re-listed at
    # every ingress that reports it.
    phase = phase_for_code(code, http_status=response.status_code)
    emit_event(
        event_for_code(code, http_status=response.status_code),
        level="WARNING",
        request_id=g.request_id,
        reason_code=code,
    )
    finding = PreflightFinding(
        code=code,
        # The detail carries the actionable text for a field-level rejection;
        # the envelope's ``error`` is the category ("Validation failed") and
        # would otherwise be the only thing the client can show.
        message=str(
            detail.get("message") or payload.get("error") or payload.get("message") or "Preflight failed"
        ),
        **{key: detail[key] for key in ("field", "role", "format", "path") if isinstance(detail.get(key), str)},
    )
    # A Runner admission refusal already names its verdict, reason and recovery
    # in the POST body.  Carry them through rather than flattening the decision
    # to a bare "unavailable" the Create Task surface cannot explain.
    admission = PreflightAdmission(
        allowed=False,
        status=payload.get("status") if isinstance(payload.get("status"), str) else None,
        reason_code=payload.get("reason") if isinstance(payload.get("reason"), str) else None,
        next_action=payload.get("next_action") if isinstance(payload.get("next_action"), str) else None,
    )
    result = TaskPreflightResult(
        valid=False,
        security=PreflightPhase(status="failed" if phase == "security" else "not_checked"),
        contract=PreflightPhase(status="failed" if phase == "contract" else "not_checked"),
        admission=admission,
        errors=[finding],
    )
    failed = jsonify(result.model_dump(exclude_none=True))
    if retry_after := response.headers.get("Retry-After"):
        failed.headers["Retry-After"] = retry_after
    return failed, response.status_code


@rate_limit(max_requests=30, window_seconds=3600)
def _rate_limited_preflight(task_type: str):
    return _handle_submission(task_type_override=task_type, preflight_only=True)


def _handle_submission(  # skipcq: PY-R1000 -- validation branches form one transactional request boundary.
    *, task_type_override: str | None = None, preflight_only: bool = False
):
    if _blocked := require_bearer_auth():
        return _blocked
    # Guests hold no compute authority, so the role rule applies once at this
    # shared boundary for both /compute/api/post and /compute/api/preflight/.
    if _blocked := _reject_guest():
        return _blocked

    # A demo deployment inspects and replays; it never executes. Refusing at the
    # one shared submission boundary means a crafted client that calls the
    # ordinary API directly cannot create a row, reservation, scheduler request,
    # or charge, whether or not the manifest is present in the registry.
    if CONFIG.demo_mode:
        return _demo_read_only("it does not execute Tasks.", valid=False)

    # Deployment maintenance sentinel (restart.sh --drain): SERVER_DIR is
    # bind-mounted into the web container, so the host-side file is visible.
    if os.path.exists(os.path.join(CONFIG.server_dir, ".maintenance")):
        return jsonify({"error": "Server is in maintenance; submissions are paused"}), 503

    # Parse flat form data ("params[key]=value") into nested dict
    raw_form = request.form.to_dict(flat=True)
    raw_form.pop("input_paths", None)
    raw_form.pop("input_roles", None)
    # Server-owned Tool output references are an input-source binding consumed
    # by the quarantine boundary, not typed Task parameters.
    raw_form.pop("tool_output_references", None)
    raw_form.pop("tool_output_roles", None)
    # The per-part encoding declaration is transport metadata consumed by the
    # quarantine boundary, not part of the typed Task submission contract.
    raw_form.pop(DECLARATION_FIELD, None)
    form_data: dict[str, Any] = {}
    nested_params: dict[str, Any] = {}
    for key, value in raw_form.items():
        if key.startswith("params[") and key.endswith("]"):
            nested_params[key[len("params[") : -1]] = value
        else:
            if key == "reuse":
                decoded_reuse, reuse_error = parse_bounded_json(value)
                if reuse_error is not None or not isinstance(decoded_reuse, dict):
                    return jsonify({"error": "Reuse must be a JSON object"}), 400
                form_data[key] = decoded_reuse
            else:
                form_data[key] = value
    if nested_params:
        form_data["params"] = nested_params
    if task_type_override is not None:
        submitted_task_type = str(form_data.get("task_type") or "").strip().lower()
        if submitted_task_type and submitted_task_type != task_type_override.strip().lower():
            return jsonify({"error": "Path and form task types do not match"}), 400
        form_data["task_type"] = task_type_override

    workspace_payload: dict[str, Any] = {}
    raw_workspace = form_data.pop("workspace", None)
    if raw_workspace is not None:
        # The workspace document is untrusted user input and is later handed to
        # Runner-owned normalization, so it passes the same bounded Core JSON
        # policy as an uploaded JSON file before it is decoded.
        decoded_workspace, workspace_error = parse_bounded_json(raw_workspace)
        if workspace_error is not None:
            message = json_error_message(workspace_error, subject="Workspace JSON")
            return (
                jsonify(
                    {
                        "error": message,
                        "details": [{"code": "workspace_json_invalid", "message": message}],
                    }
                ),
                400,
            )
        workspace_payload = decoded_workspace
        if not isinstance(workspace_payload, dict) or workspace_payload.get("version") != 2:
            return jsonify({"error": "Unsupported workspace document"}), 400

    try:
        submission = TaskSubmissionRequest.model_validate(form_data)
    except ValidationError as exc:
        errors = [{"field": ".".join(str(p) for p in e["loc"]), "message": e["msg"]} for e in exc.errors()]
        return jsonify({"error": "Validation failed", "details": errors}), 400

    task_type = submission.task_type
    try:
        tt, runner = _get_task_type(task_type)
    except KeyError:
        return jsonify({"error": f"Unknown task type: {task_type}"}), 400
    if tt.deprecated:
        # A legacy descriptor stays registered so historical results still
        # resolve, but it is never a selectable new submission.
        return jsonify({"error": f"Unknown task type: {task_type}"}), 400
    # Clone provenance is an assertion about the caller's own history, so it is
    # verified against the same visibility rule as every Task read. An
    # unavailable source is refused rather than silently dropped: a draft that
    # names provenance must not become one that quietly has none.
    cloned_source: dict[str, Any] | None = None
    if submission.cloned_from is not None:
        candidate = task_store.get_task(submission.cloned_from)
        if (
            candidate is None
            or task_state.artifacts_removed(candidate.get("status"))
            or not _task_access_allowed(candidate)
        ):
            return (
                jsonify(
                    {
                        "error": "The source Task is not available for clone provenance",
                        "details": [
                            {
                                "code": "clone_source_unavailable",
                                "message": "Open Clone & Reuse again from a Task you can see.",
                            }
                        ],
                    }
                ),
                404,
            )
        cloned_source = candidate
    # A mode selects a declared subset of this Task's own graph; a Task with no
    # modes accepts only `full`. Refuse anything else before reuse resolution or
    # task-id derivation, which folds the mode in: an ignored string must not
    # mint a second identity from the same inputs.
    allowed_modes = {item.id for item in tt.execution_modes} or {"full"}
    if submission.execution_mode not in allowed_modes:
        message = f"Task type {task_type!r} does not declare execution mode {submission.execution_mode!r}"
        return jsonify({
            "error": message,
            "reason_code": "execution_mode_unknown",
            "details": [{"code": "execution_mode_unknown", "message": message}],
        }), 400
    # A model-only submission names typed artifacts from a prior authorized
    # Task.  Verify ownership, completion, port identity and artifact digest
    # here, before any upload or allocation side effect, and freeze the result
    # into the graph this Task will execute.
    mode = next((item for item in tt.execution_modes if item.id == submission.execution_mode), None)
    declared_reuse = mode.reuse if mode is not None else {}
    provided_reuse = {str(role): ref for role, ref in submission.reuse.items()}
    expected_roles = {spec["role"]: spec for spec in declared_reuse.values()}
    if set(provided_reuse) != set(expected_roles):
        missing = set(expected_roles) - set(provided_reuse)
        reason = "reuse_reference_missing" if missing else "reuse_reference_unexpected"
        message = "This execution mode requires exactly the declared reuse references"
        return jsonify({"error": message, "reason_code": reason,
                        "details": [{"code": reason, "message": message}]}), 400
    reuse_identity: dict[str, dict[str, Any]] = {}
    for role, spec in expected_roles.items():
        try:
            resolved = resolve_reuse_source(
                provided_reuse[role],
                user_id=int(g.current_user["id"]),
                expected_type=spec["type"],
                expected_task_type=tt.name,
            )
        except ReuseReferenceError as exc:
            status = 403 if exc.reason == "reuse_source_not_owned" else 400
            return jsonify({
                "error": str(exc),
                "reason_code": exc.reason,
                "details": [{"code": exc.reason, "message": str(exc)}],
            }), status
        reuse_identity[role] = {
            "source_task": resolved["source_task"],
            "stage": resolved["stage"],
            "port": resolved["port"],
            "artifact_digest": resolved["artifact_digest"],
            "type": resolved["type"],
            "source_inputs": resolved["source_inputs"],
        }
    capability_values = workspace_payload.get("capabilities", {})
    if not isinstance(capability_values, dict):
        return jsonify({"error": "Workspace capabilities must be an object"}), 400
    try:
        for value in capability_values.values():
            validate_selected_residues(value)
    except WorkspaceValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    known_capability_ids = {item.id for item in iter_capabilities(tt)}
    # The workspace projection exposes the canonical parameter area for a Task
    # whose declaration owns none, and the frontend echoes it back with the rest
    # of the workspace state. It is a server-owned capability, so the boundary
    # accepts the id the same projection published.
    canonical_parameters = _canonical_parameter_area(tt)
    if canonical_parameters is not None:
        known_capability_ids.add(canonical_parameters["id"])
    if set(capability_values) - known_capability_ids:
        return jsonify({"error": "Workspace contains an unknown capability"}), 400
    pending_capabilities: dict[str, tuple[Any, Any, Any]] = {}
    for capability in iter_capabilities(tt):
        adapter = workspace_backend(capability.plugin)
        if adapter is None:
            continue
        if capability.id not in capability_values:
            return jsonify({"error": "Workspace is missing region state"}), 400
        owned_fields = set(capability.options.get("fields", []))
        if owned_fields & set(submission.params):
            return jsonify({"error": "Region-owned parameters must be submitted through workspace state"}), 400
        # Declarative Core checks above never execute Runner code.  The
        # Runner-owned normalizer/validator entrypoints are only scheduled for
        # real Task preparation, never for the read-only preflight endpoint.
        if not preflight_only:
            pending_capabilities[capability.id] = (capability_values[capability.id], adapter[0], adapter[1])
    coerced_params = submission.coerce_params()
    try:
        task_owner = _resolve_task_owner()
    except RuntimeError:
        logging.exception("Authenticated user has no immutable storage identity")
        return jsonify({"error": "Account storage is not initialized; contact an administrator."}), 503
    workspace_key = task_owner["storage_key"]
    if not _WORKSPACE_KEY_PATTERN.fullmatch(workspace_key):
        return jsonify({"error": "User storage identity is invalid"}), 400

    managedb = current_app.config.get("manage_db")
    infrastructure: dict[str, Any] | None = None
    if managedb is not None:
        enabled = managedb.task_type_is_enabled(task_type)
        if enabled is False:
            return jsonify({"error": f"Task type {task_type!r} is currently disabled"}), 400

    # The submission intent selects a manifest-declared subset of the same
    # graph. Admission, GPU entitlement and placement follow the selected
    # stages, so a preparation-only run neither needs GPU entitlement nor
    # requires a family that only an omitted stage would execute.
    try:
        execution_graph = execution_graph_payload(tt, submission.execution_mode, reuse_identity)
    except GraphValidationError as exc:
        return jsonify({"error": f"This task type's execution graph is invalid: {exc}"}), 400
    selected_stage_ids = (
        {node["id"] for node in execution_graph["document"]["nodes"]} if execution_graph is not None else set()
    )
    selected_stages = tuple(stage for stage in tt.workflow if stage.name in selected_stage_ids)
    graph_requires_gpu = (
        bool(tt.gpus)
        if execution_graph is None
        else any(node["requires_gpu"] for node in execution_graph["document"]["nodes"])
    )
    # A composed Task executes every family its graph names, so the submission
    # is admitted against each referenced family, never only the composing one.
    referenced_families: dict[str, RuntimeFamily] = {}
    if execution_graph is None or any(
        (stage.family or tt.runtime.name) == tt.runtime.name for stage in selected_stages
    ):
        referenced_families[tt.runtime.name] = tt.runtime
    for stage in selected_stages:
        family_id = stage.family or tt.runtime.name
        if family_id not in referenced_families:
            referenced_families[family_id] = get_runtime_family(family_id)

    abuse_scope = getattr(_get_user_db(), "path", "")
    checked_policies: set[str] = set()
    for family in referenced_families.values():
        family_policy = family.access_policy
        if family_policy is None or family_policy.id in checked_policies:
            continue
        checked_policies.add(family_policy.id)
        suspension = access_guard.active_suspension(int(g.current_user["id"]), family_policy.id, abuse_scope)
        if suspension.active:
            already_granted, _ = authorize(
                family_policy, current_app.config["user_db"], int(g.current_user["id"])
            )
            if already_granted:
                access_guard.clear_policy_state(int(g.current_user["id"]), family_policy.id, abuse_scope)
                suspension = access_guard.SuspensionState(active=False)
        if suspension.active:
            if access_guard.mark_blocked_event(int(g.current_user["id"]), family_policy.id, abuse_scope):
                _audit_runner_access(
                    _get_user_db(),
                    int(g.current_user["id"]),
                    family_policy.id,
                    "blocked",
                    "temporary_suspension",
                    tt,
                    runtime_family=family.name,
                )
            response = jsonify(
                {
                    "error": "Runner access temporarily suspended",
                    "policy_id": family_policy.id,
                    "retry_after_seconds": max(suspension.retry_after_seconds, 1),
                }
            )
            response.headers["Retry-After"] = str(max(suspension.retry_after_seconds, 1))
            return response, 429
        allowed, access_error = authorize(
            family_policy, current_app.config["user_db"], int(g.current_user["id"])
        )
        if not allowed:
            state = access_guard.record_denial(int(g.current_user["id"]), family_policy.id, abuse_scope)
            outcome = "suspended" if state.active else "denied"
            if not state.active or state.newly_suspended:
                _audit_runner_access(
                    _get_user_db(),
                    int(g.current_user["id"]),
                    family_policy.id,
                    outcome,
                    "temporary_suspension" if state.active else "missing_entitlement",
                    tt,
                    runtime_family=family.name,
                )
            elif access_guard.mark_blocked_event(int(g.current_user["id"]), family_policy.id, abuse_scope):
                _audit_runner_access(
                    _get_user_db(),
                    int(g.current_user["id"]),
                    family_policy.id,
                    "blocked",
                    "temporary_suspension",
                    tt,
                    runtime_family=family.name,
                )
            if state.active and not state.newly_suspended:
                response = jsonify(
                    {
                        "error": "Runner access temporarily suspended",
                        "policy_id": family_policy.id,
                        "retry_after_seconds": max(state.retry_after_seconds, 1),
                    }
                )
                response.headers["Retry-After"] = str(max(state.retry_after_seconds, 1))
                return response, 429
            return jsonify(access_error), 403
    # Admission is based on the same immutable build/live-test evidence shown
    # by runner-status.  Evaluate it before validating or saving uploads so a
    # non-ready Runner cannot create task or scheduler side effects.
    #
    # The same boundary pins each referenced family's runtime image: the exact
    # bytes the Slurm wrapper will open, resolved once and recorded in the
    # immutable snapshot.  A family without a resolvable digest, or without a
    # live-test receipt for exactly that digest, refuses the submission.
    runtime_images: dict[str, str] = {}
    admissions = {
        family.name: submission_admission(CONFIG.server_dir, family.name, manage_db=managedb)
        for family in referenced_families.values()
    }

    def _runner_refusal(
        family_name: str,
        status: str,
        message: str,
        next_action: str,
        reason: str = "RUNTIME_IMAGE_UNPINNED",
    ):
        return (
            jsonify(
                {
                    "error": "Runner is currently unavailable for new submissions",
                    "runner": family_name,
                    "status": status,
                    "reason": reason,
                    "message": message,
                    "next_action": next_action,
                }
            ),
            503,
        )

    # A Slurm deployment that applies no managed admission decision would pin
    # no image and create a Task that can only fail when the scheduler refuses
    # it.  Refuse at the shared submission boundary instead.  A non-Slurm
    # (preview/demo) deployment keeps its existing behavior.
    if CONFIG.job_executor == "slurm" and all(item is None for item in admissions.values()):
        return _runner_refusal(
            tt.runtime.name,
            "NOT_CONFIGURED",
            "This deployment executes on Slurm but applies no managed Runner admission decision, "
            "so submissions are refused instead of creating an unpinned Task.",
            "doctor",
            reason="RUNNER_ADMISSION_UNMANAGED",
        )
    for family in referenced_families.values():
        admission = admissions[family.name]
        if admission is None:
            # A deployment that does not run managed Slurm applies no Runner
            # admission decision and opens no SIF, so it pins no image.
            continue
        if not admission.accepts(task_type):
            if admission.ready:
                # The family is validated, but its acceptance never ran this
                # Task's own case (a narrower live-test scope).  Submitting it
                # would execute a composed path no receipt has covered.
                return (
                    jsonify(
                        {
                            "error": "Runner is currently unavailable for new submissions",
                            "runner": family.name,
                            "status": admission.status.value,
                            "reason": "LIVE_TEST_CASE_OMITTED",
                            "message": (
                                "The deployment's Runner acceptance did not run this Task's live-test case; "
                                "re-run the live test with every family it references enabled"
                            ),
                            "next_action": "live-test",
                        }
                    ),
                    503,
                )
            return (
                jsonify(
                    {
                        "error": "Runner is currently unavailable for new submissions",
                        "runner": family.name,
                        "status": admission.status.value,
                        "reason": admission.reason_code,
                        "message": admission.message,
                        "next_action": admission.next_action,
                    }
                ),
                503,
            )
    # Preflight is advice, not the submission decision: it neither creates the
    # snapshot that carries a pin nor starts an allocation.
    if not preflight_only:
        from revocompute.runner_live_test import receipt_valid_for_artifact
        from revocompute.runner_readiness import bundle_digest, load_instance_families
        from revocompute.runner_registry import RegistryError

        host_state = build_server_host(CONFIG)
        # Acceptance is recorded against the deployment's family view; the
        # artifact checked is the exact path this submission pins.  A
        # deployment that applies no admission decision never resolves it.
        deployment_families: dict[str, Any] | None = None
        accepted_bundles: dict[str, str] = {}

        def _same_path(left: Any, right: Any) -> bool:
            left, right = str(left or ""), str(right or "")
            if not left or not right:
                return left == right
            try:
                return os.path.samefile(left, right)
            except OSError:
                return Path(left).resolve() == Path(right).resolve()

        def _family_disagrees(left: Any, right: Any) -> bool:
            """Whether the active and deployment views describe different contracts.

            The SIF path itself is not compared: acceptance is bound to the
            bytes at the pinned path by ``sif_sha256``, so two paths holding the
            same artifact are the same execution.  The source root, definition,
            entrypoint, build inputs and runtime overlay determine the contract
            and the Runtime Bundle binding submission will pin.
            """
            for field_name in ("name", "version", "definition", "image_artifact"):
                if getattr(left, field_name, "") != getattr(right, field_name, ""):
                    return True
            for field_name in ("entrypoint", "build_inputs", "runtime_overlay"):
                if tuple(getattr(left, field_name, ())) != tuple(getattr(right, field_name, ())):
                    return True
            return not _same_path(getattr(left, "root", ""), getattr(right, "root", ""))

        for family in referenced_families.values():
            admission = admissions[family.name]
            if admission is None:
                continue
            if deployment_families is None:
                try:
                    deployment_families = {
                        item.name: item for item in load_instance_families(host_state)
                    }
                except (OSError, ValueError, runtime_bundle.RuntimeBundleError, RegistryError):
                    return _runner_refusal(
                        family.name,
                        admission.status.value,
                        "The deployment's Runner inventory cannot be resolved",
                        "doctor",
                    )
            try:
                image = runtime_image.runtime_image_for_submission(family)
            except runtime_image.RuntimeImageError as exc:
                return _runner_refusal(family.name, admission.status.value, str(exc), "build-sif")
            # Resolving the pin is not acceptance: only the deployment's
            # live-test authority can prove these exact bytes carry a current,
            # passed validation with the identity submission would pin.  A
            # READY attestation for another SIF is not evidence for this one.
            # The acceptance identity must describe the same family contract the
            # Task will execute, so a disagreement refuses rather than silently
            # preferring either view.
            validated_family = deployment_families.get(family.name)
            if validated_family is None or _family_disagrees(family, validated_family):
                return _runner_refusal(
                    family.name,
                    admission.status.value,
                    "The active Runner family contract disagrees with the deployment's family view",
                    "doctor",
                )
            # Resolve the binding the Task will pin *before* validation and
            # validate the receipt against that exact digest.  Reading it after
            # a boolean answer would let an activation in between rebind the
            # admission to code no receipt covered.
            try:
                pinned_bundle = bundle_digest(host_state, validated_family)
            except runtime_bundle.RuntimeBundleError:
                return _runner_refusal(
                    family.name,
                    admission.status.value,
                    f"Runner family {family.name!r} has no published Runtime Bundle binding",
                    "live-test",
                    reason="RUNTIME_BUNDLE_CHANGED",
                )
            if not receipt_valid_for_artifact(
                host_state,
                validated_family,
                image.path,
                sif_sha256=image.digest,
                discover=False,
                expected_runtime_bundle=pinned_bundle,
            ):
                return _runner_refusal(
                    family.name,
                    admission.status.value,
                    f"Runner family {family.name!r} has no current accepted live-test receipt "
                    f"for runtime image {image.digest}",
                    "live-test",
                )
            # The manifest resolves its own binding later from the activation
            # index; a later read that names anything else refuses.
            accepted_bundles[family.name] = pinned_bundle or ""
            runtime_images[family.name] = image.digest
    # Reject GPU-ineligible users and invalid scheduler configuration before
    # writing uploads or creating a task record.
    policy = tt.runtime.access_policy
    if graph_requires_gpu and not g.current_user.get("allow_gpu_use"):
        if policy is not None:
            _audit_runner_access(
                _get_user_db(), int(g.current_user["id"]), policy.id, "denied", "gpu_access_denied", tt
            )
        return jsonify({"error": "GPU access required for this task type. Contact an administrator."}), 403
    if graph_requires_gpu:
        _project_gpu_authorization(int(g.current_user["id"]))
    try:
        placement = resolve_submission_placement(
            managedb, replace(tt, workflow=selected_stages), runner
        )
    except PlacementError as exc:
        logging.warning("Placement rejected submission for %s: %s", task_type, exc.reason_code)
        return jsonify({"error": "This task type cannot be placed on this deployment", "reason_code": exc.reason_code, "message": str(exc)}), 503
    except ResourceValidationError as exc:
        logging.error("Resource policy rejected submission for %s: %s", task_type, exc)
        return jsonify({"error": "This task type has an invalid resource policy; contact an administrator."}), 503
    resource_policy = placement.primary
    resource_policies = placement.stage_resources

    required_reuse_inputs = {
        input_role
        for spec in expected_roles.values()
        for input_role in spec.get("inputs", [])
    }
    supplied_input_roles = set(request.form.getlist("input_roles")) | set(request.form.getlist("tool_output_roles"))
    missing_reuse_inputs = required_reuse_inputs - supplied_input_roles
    if missing_reuse_inputs:
        input_role = sorted(missing_reuse_inputs)[0]
        code = "reuse_input_missing"
        message = f"The reused artifact was prepared from input role {input_role!r}; provide that input to reuse it."
        return jsonify({"error": message, "reason_code": code,
                        "details": [{"code": code, "message": message}]}), 400
    uploaded_inputs, upload_error = _validate_input_uploads(task_type, submission.coerce_params())
    if upload_error is not None:
        return upload_error
    quarantined: list[str] = []
    try:
        saved_inputs, metadata, quarantined = _quarantine_uploaded_inputs(
            uploaded_inputs,
            task_type,
        )
        # A builder envelope is an assertion about these exact accepted bytes.
        # Verify it after Core has hashed and quarantined the uploads, before a
        # Task ID is derived or anything is committed, so a stale or edited
        # output can never be submitted as the authoring state that produced it.
        builder_capabilities = {
            capability.id: capability
            for capability in iter_capabilities(tt)
            if capability.plugin.split(":", 1)[-1] == "input-builder"
        }
        for capability_id, builder_value in capability_values.items():
            capability = builder_capabilities.get(str(capability_id))
            if capability is None:
                continue
            try:
                builder = input_builder_descriptor(
                    str(capability.options.get("builder") or ""), owner=tt.runtime.name
                )
                if builder is None:
                    raise input_builders.BuilderValidationError(
                        "builder_binding_invalid",
                        "This capability's input builder is not registered in this deployment.",
                    )
                input_builders.validate_envelope(capability, builder_value, saved_inputs, builder=builder)
            except input_builders.BuilderValidationError as exc:
                return (
                    jsonify(
                        {
                            "error": exc.message,
                            "details": [{"code": exc.code, "message": exc.message}],
                        }
                    ),
                    400,
                )
        if reuse_identity:
            refusal = _reuse_input_refusal(declared_reuse, reuse_identity, saved_inputs)
            if refusal is not None:
                code, message = refusal
                return jsonify({
                    "error": message,
                    "reason_code": code,
                    "details": [{"code": code, "message": message}],
                }), 400
        if not preflight_only:
            # Task preparation only: Runner-owned workspace semantics run after
            # Core file security and contract validation, and are never part of
            # the Core-owned preflight boundary.
            normalized_capabilities: dict[str, tuple[dict[str, Any], Any]] = {}
            for capability_id, (raw_value, normalizer, validator) in pending_capabilities.items():
                normalized = normalize_capability(normalizer, raw_value)
                normalized_capabilities[capability_id] = (normalized, validator)
                submission.params.update(normalized.get("params", {}))
            coerced_params = submission.coerce_params()
            for normalized, validator in normalized_capabilities.values():
                if validator is not None:
                    input_paths: dict[str, list[str]] = {}
                    for item in saved_inputs:
                        input_paths.setdefault(item["role"], []).append(item["blob_path"])
                    validate_capability(
                        validator,
                        normalized,
                        {role: tuple(paths) for role, paths in input_paths.items()},
                    )
        md5sum = _derive_task_id(
            saved_inputs,
            task_type,
            coerced_params,
            workspace_key,
            submission.execution_mode,
            reuse_identity,
            submission.cloned_from,
        )
        if managedb is not None and managedb.slurm_enabled():
            readiness_service = current_app.config["infrastructure_readiness"]
            infrastructure = readiness_service.report()
            # Admission is resource-specific: a CPU-only Slurm Task depends on
            # the scheduler/worker/storage path, and only GPU work additionally
            # depends on GPU inventory.  The global aggregate still drives the
            # operator/user overview.
            block = readiness_service.admission_block(requires_gpu=graph_requires_gpu)
            if block is not None:
                # The refusal is an admission decision like any other, so it is
                # reported in the same bounded vocabulary instead of only as
                # response text a client has to parse.
                emit_event(
                    "resource.admission.denied",
                    level="WARNING",
                    request_id=g.request_id,
                    task_type=task_type,
                    runner_family=tt.runtime.name,
                    reason_code=AdmissionReason.INFRASTRUCTURE_UNAVAILABLE.value,
                )
                return (
                    jsonify(
                        {
                            "error": "Compute infrastructure is currently unavailable for new submissions",
                            "details": [
                                {
                                    "code": "infrastructure_unavailable",
                                    "message": (
                                        f"Required infrastructure component {block['component']!r} "
                                        "is unavailable or stale for this Task resource class."
                                    ),
                                }
                            ],
                        }
                    ),
                    503,
                )
        existing_task = task_store.get_task(md5sum)
        existing_response = _existing_upload_response(existing_task, md5sum)
        if existing_response is not None and not preflight_only:
            return existing_response

        gpu_credit = None
        user_id = int(g.current_user["id"])
        try:
            envelope = task_store.resource_envelope(user_id)
        except ResourceValidationError as exc:
            # A stored storage policy the reader refuses to interpret is a broken
            # deployment, not a bad submission, so it is answered with a bounded
            # refusal here rather than surfacing as a traceback on every upload.
            logging.error("Resource policy rejected submission for %s: %s", task_type, exc)
            return (
                jsonify(
                    {
                        "error": "This deployment's stored resource policy is not interpretable; "
                        "contact an administrator."
                    }
                ),
                503,
            )
        # Durable storage is a submission-wide admission concern, not a GPU one:
        # it is the same envelope for every Task, and a user over their soft
        # ceiling is refused a new submission of any kind.  The overrun is
        # reported with its own reason code so the client can explain it.  A
        # result that already crossed the ceiling keeps its scientific value —
        # this restricts *later* admission only.
        if envelope.storage.over_soft_limit:
            emit_event(
                "resource.admission.denied",
                level="WARNING",
                request_id=g.request_id,
                task_type=task_type,
                runner_family=tt.runtime.name,
                user_id=user_id,
                reason_code=AdmissionReason.STORAGE_SOFT_LIMIT.value,
            )
            return (
                jsonify(
                    {
                        "error": "Durable storage quota exceeded",
                        "details": [
                            {
                                "code": "storage_soft_limit_exceeded",
                                "message": (
                                    "Delete or archive retained results before submitting "
                                    "new compute."
                                ),
                            }
                        ],
                    }
                ),
                403,
            )
        if graph_requires_gpu:
            try:
                gpu_credit = task_store.require_compute_entitlement(user_id)
            except GPUCreditUnavailableError:
                emit_event(
                    "resource.admission.denied",
                    level="WARNING",
                    request_id=g.request_id,
                    task_type=task_type,
                    runner_family=tt.runtime.name,
                    user_id=user_id,
                    gpu_seconds=0,
                    reason_code=AdmissionReason.COMPUTE_EXHAUSTED.value,
                )
                return (
                    jsonify(
                        {
                            "error": "GPU credit balance is exhausted for the current UTC month",
                            "details": [
                                {
                                    "code": "gpu_credit_exhausted",
                                    "message": "A positive GPU credit balance is required for a new allocation.",
                                }
                            ],
                        }
                    ),
                    403,
                )
            emit_event(
                "resource.admission.checked",
                request_id=g.request_id,
                task_type=task_type,
                runner_family=tt.runtime.name,
                user_id=user_id,
                gpu_seconds=max(0, int(gpu_credit["remaining_gpu_seconds"])),
                reason_code=AdmissionReason.ADMITTED.value,
            )

        # ponytail: per-user cap on active tasks — the expensive resource is the
        # Celery/Docker queue, not the HTTP layer. Raise this if legitimate batch
        # work routinely reaches it.
        max_active_tasks_per_user = 5
        if (
            existing_response is None
            and task_store.count_user_active_tasks(int(g.current_user["id"])) >= max_active_tasks_per_user
        ):
            return (
                jsonify(
                    {
                        "error": "Too many pending or running tasks. "
                        "Please wait for existing tasks to complete before submitting new ones."
                    }
                ),
                429,
            )
        emit_event(
            "preflight.passed",
            request_id=g.request_id,
            task_type=task_type,
            runner_family=tt.runtime.name,
        )
        if preflight_only:
            return jsonify(
                TaskPreflightResult(
                    valid=True,
                    security=PreflightPhase(status="passed"),
                    contract=PreflightPhase(status="passed"),
                    admission=PreflightAdmission(
                        allowed=True,
                        runner_ready=True if infrastructure else None,
                        infrastructure_ready=True if infrastructure else None,
                        infrastructure_status=infrastructure["status"] if infrastructure else None,
                        infrastructure_stale=infrastructure["stale"] if infrastructure else None,
                        scheduler_capacity=(
                            infrastructure["summary"]["scheduler"].get("capacity", "UNKNOWN")
                            if infrastructure
                            else None
                        ),
                        gpu_capacity=(
                            infrastructure["summary"]["gpu"].get("capacity", "UNKNOWN")
                            if infrastructure
                            else None
                        ),
                        gpu_credit_sufficient=True if gpu_credit else None,
                        gpu_credit_remaining_seconds=(gpu_credit["remaining_gpu_seconds"] if gpu_credit else None),
                    ),
                    normalized_params=coerced_params,
                    inputs=[
                        {
                            "role": item["role"],
                            "format": item["format"],
                            "path": item["relative_path"],
                            **({"source": item["source"]} if item.get("source") else {}),
                        }
                        for item in saved_inputs
                    ],
                ).model_dump(exclude_none=True)
            )
        _promote_preflight_inputs(saved_inputs)
    except InputPreflightError as exc:
        return _input_preflight_error_response(exc)
    except WorkspaceValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    finally:
        _cleanup_quarantine(quarantined)

    # Build entities — one list for files and params together.
    entities: list[dict[str, Any]] = []

    owned_task = {"md5sum": md5sum, **task_owner}
    snapshot_root = _safe_join(app.config["storage_resolver"].get_input_root(owned_task), "inputs")
    virtual_root = "/workspace"
    role_indexes: dict[str, int] = {}
    for item in saved_inputs:
        role_indexes[item["role"]] = role_indexes.get(item["role"], 0) + 1
        role = _role_by_name(tt, item["role"])
        entities.append(
            {
                "name": item["role"] if role and role.maximum == 1 else f"{item['role']}_{role_indexes[item['role']]}",
                "type": "file",
                "role": item["role"],
                "value": item["original_name"],
                "verified_value": item["relative_path"],
                "relative_path": item["relative_path"],
                "mounted": f"{virtual_root}/inputs/{item['role']}/{item['relative_path']}",
                "hash": item["hash"],
                "size": item["size"],
                "format": item["format"],
                "logical_type": role.type if role else "file",
                # The receipt is the validation decision bound to this item's
                # exact immutable bytes.  This is the key the worker reads to
                # prove the snapshot it will execute is this byte stream; a
                # status projection would be a second, weaker assertion.
                "validation_receipt": item["validation_receipt"],
                **({"source": item["source"]} if item.get("source") else {}),
                "snapshot_path": _safe_join(snapshot_root, item["role"], *item["relative_path"].split("/")),
                "snapshot_root": snapshot_root,
                "workspace_key": workspace_key,
            }
        )

    # Param entities — raw form value vs pydantic-coerced verified_value
    known_params = {p.name: p for p in tt.params}
    for key, verified in coerced_params.items():
        param = known_params.get(key)
        if param is None:
            schema_type = (tt.schema.get("properties", {}).get(key, {}) or {}).get("type", "string")
            param = type(
                "SchemaParam",
                (),
                {
                    "name": key,
                    "type": {"string": "str", "integer": "int", "number": "float", "boolean": "bool"}.get(
                        schema_type, "str"
                    ),
                },
            )()
        raw = submission.params.get(key, verified)
        entities.append(
            {
                "name": key,
                "type": param.type,
                "value": raw,
                "verified_value": verified,
            }
        )

    input_form = {
        "user": metadata["username"],
        "workspace_key": workspace_key,
        "virtual_root": virtual_root,
        "snapshot_root": snapshot_root,
        "submitted_at": datetime.now(tz=timezone.utc).isoformat(),
        "entities": entities,
        # The frozen snapshot and the decision that produced it travel together:
        # a later reader answers "which resources" and "why that class" from one
        # record, and never re-derives either from the policy of the day.
        **placement.public_input_fields(),
        "workspace": workspace_payload,
        "request_id": g.request_id,
    }
    if cloned_source is not None:
        # Provenance only: the source Task ID the caller could already see and
        # its Task type. No path, snapshot, digest, or other source fact travels.
        input_form["cloned_from"] = {
            "task_id": str(cloned_source["md5sum"]),
            "task_type": str(cloned_source.get("task_type") or ""),
        }
    if execution_graph is not None:
        input_form["execution_graph"] = execution_graph

    # Runner protocol v3: the immutable snapshot carries task.json — the
    # single manifest every runner reads (params + file paths).  No
    # user-shaped data travels through environment variables anymore.
    manifest_inputs: dict[str, list[dict[str, Any]]] = {role.name: [] for role in tt.inputs}
    for entity in entities:
        if entity["type"] != "file":
            continue
        manifest_inputs[entity["role"]].append(
            {
                "original_name": entity["value"],
                "path": entity["mounted"],
                "relative_path": entity["relative_path"],
                "format": entity["format"],
                "logical_type": entity["logical_type"],
                "sha256": entity["hash"],
                "size": entity["size"],
                "validation_receipt": entity["validation_receipt"],
                **({"source": entity["source"]} if entity.get("source") else {}),
            }
        )
    # Runner protocol v4: additive.  ``params`` and ``inputs`` are byte-for-byte
    # what they were, so a runner that ignores the new keys behaves identically;
    # the new keys project what the owning manifest declared (execution shape,
    # rollout stage, fallback vocabulary) and what the server has learned for
    # this runner family.
    #
    # ``runtime_bundle`` pins the exact immutable snapshot of REvoCompute-owned
    # executable code this task will execute.  It is resolved from the
    # deployment's activation index here, at submission, and never re-resolved
    # at launch: a task queued under bundle A keeps executing A even if bundle B
    # is activated before Slurm starts it.  ``resolve_for_submission`` raises
    # when the family declares an overlay but its bound snapshot is missing, so
    # a submission never silently becomes one that cannot launch.
    runtime_bundles: dict[str, str] = {}
    try:
        bundle_index = runtime_bundle.load_index(CONFIG.runtime_bundle_root)
        for family in referenced_families.values():
            runtime_bundles[family.name] = runtime_bundle.resolve_for_submission(
                CONFIG.runtime_bundle_root,
                bundle_index,
                family.name,
                declares_overlay=bool(family.runtime_overlay),
            )
    except runtime_bundle.RuntimeBundleError as exc:
        return jsonify({"error": f"This Runner is not ready to accept submissions: {exc}"}), 503
    # The acceptance above covered one Runtime Bundle per family.  An
    # activation between that check and this resolution would pin code the
    # receipt never validated, so the two reads must agree.
    for name, accepted in accepted_bundles.items():
        # A family with no runtime overlay resolves to ``None`` and acceptance
        # stores ``""``; both mean "no bundle", so compare normalized.
        if (runtime_bundles.get(name) or "") != (accepted or ""):
            admission = admissions.get(name)
            return _runner_refusal(
                name,
                admission.status.value if admission is not None else "READY",
                "The Runner code binding changed while this submission was being admitted; "
                "resubmit after the activation settles.",
                "retry",
                reason="RUNTIME_BUNDLE_CHANGED",
            )
    # The map is also recorded on the task row, because the task store is the
    # only durable index of "a Task that can still be launched references this
    # bundle" — retention reads it so a queued Task's runtime code is never
    # pruned before the Task runs.
    input_form["runtime_bundles"] = runtime_bundles
    # The image pin travels in the immutable snapshot and on the Task row.  The
    # snapshot is the authority the wrapper re-checks at launch; the mirror is a
    # query/recovery projection and a disagreement refuses rather than repairs.
    input_form["runtime_images"] = runtime_images
    task_manifest = {
        "version": 4,
        "task_id": md5sum,
        "task_type": task_type,
        "params": {e["name"]: e["verified_value"] for e in entities if e["type"] != "file"},
        "inputs": manifest_inputs,
        "execution": asdict(tt.execution),
        "execution_queue": tt.execution_queue.to_dict(),
        "resource_adaptation": tt.resource_adaptation.to_dict(),
        "resource_guidance": observations_for_guidance(
            tt.runtime.name, tt.resource_adaptation, store=task_store
        ),
        "runtime_bundles": runtime_bundles,
        "runtime_images": runtime_images,
    }
    # Claim the Task ID BEFORE destroying or rebuilding any content-derived
    # directory.  The input/output roots are keyed by the ID, so preparation is
    # only safe once this request owns the ID: two concurrent first submissions
    # of identical content would otherwise both find no row, both rmtree-and-
    # rebuild the same tree, and only then have one lose the race — leaving the
    # winner's snapshot destroyed by the loser.  Ownership comes from the claim
    # below alone; the ``get_task`` above only answered a row that already
    # existed, and a row can appear between it and the claim.
    claim = task_store.claim_task_preparation(md5sum)
    if not claim.owned():
        # The winner owns the ID, the row is settled, or it was dispatched.
        return _existing_upload_response(claim.row, md5sum) or _submission_in_progress_response(md5sum, claim)
    # The row is written first, so the claim covers the whole mutate-then-
    # dispatch window: a request that dies mid-materialization leaves a
    # ``pending`` row no dispatch is en route for, which is the state the next
    # request's claim recovers.
    base_record = _prepare_task_record(
        md5sum,
        saved_inputs,
        metadata,
        task_type=task_type,
        input_form=input_form,
        task_owner=task_owner,
    )
    try:
        task_store.upsert_task(md5sum, refuse_reserved=True, **base_record, status="pending", error=None)
    except TaskIdReservedError:
        # A named task took the ID between the claim and here.  Answer it; do
        # not prepare, do not dispatch, and do not disturb its tree.
        task_store.release_task_preparation(md5sum, token=claim.token)
        racer = task_store.get_task(md5sum)
        return _existing_upload_response(racer, md5sum) or _task_submission_response(md5sum, "pending", 202)
    try:
        _materialize_task_tree(md5sum, saved_inputs, task_manifest, task_owner)
    except BaseException as exc:
        # The row is left ``failed`` with no dispatch state and the claim is
        # released, so the identical resubmission re-claims the ID and re-enters
        # this path rather than waiting out the abandoned window.
        logging.exception("Task preparation failed for %s", md5sum)
        task_store.update_task(md5sum, status="failed", finished_at=time.time(), error=f"Task preparation failed: {exc}")
        task_store.release_task_preparation(md5sum, token=claim.token)
        return jsonify({"error": "Task preparation failed; please retry."}), 500

    # Reserve this submission's entitlement before dispatch.  The hold is taken
    # after the preparation claim and the row write, and it is recorded in the
    # ledger as what *this Task* owes, so a concurrent submission competing for
    # the same final entitlement loses here instead of both being dispatched.
    # The hold is taken on the class-agnostic scope: the allowance is one
    # deployment budget, and the requested GRES class is preserved on the hold
    # rather than opening a per-class balance.  A graph with no GPU stage holds
    # nothing; a CPU-composed Task whose graph contains one still holds.
    gpu_resource_policy = resource_policy
    if not tt.gpus and graph_requires_gpu:
        gpu_resource_policy = next(
            (
                placement.stage_resources[stage.name]
                for stage in tt.workflow
                if stage.requires_gpu and stage.name in placement.stage_resources
            ),
            None,
        )
    if graph_requires_gpu:
        reservation = task_store.reserve_compute_admission(
            user_id=int(g.current_user["id"]),
            task_id=md5sum,
            gres=(gpu_resource_policy.gres if gpu_resource_policy is not None else None) or "",
        )
        if not reservation["allowed"]:
            task_store.release_task_preparation(md5sum, token=claim.token)
            task_store.update_task(
                md5sum,
                status="failed",
                finished_at=time.time(),
                error="Task not admitted: the remaining entitlement is already reserved",
            )
            emit_event(
                "resource.admission.denied",
                level="WARNING",
                request_id=g.request_id,
                task_id=md5sum,
                task_type=task_type,
                runner_family=tt.runtime.name,
                user_id=int(g.current_user["id"]),
                reason_code=reservation["reason_code"],
            )
            return (
                jsonify(
                    {
                        "error": "GPU credit balance is exhausted for the current UTC month",
                        "details": [
                            {
                                "code": "gpu_credit_exhausted",
                                "message": "A positive GPU credit balance is required for a new allocation.",
                            }
                        ],
                    }
                ),
                403,
            )
        emit_event(
            "resource.admission.reserved",
            request_id=g.request_id,
            task_id=md5sum,
            task_type=task_type,
            runner_family=tt.runtime.name,
            user_id=int(g.current_user["id"]),
            gpu_seconds=int(reservation["quantity"]),
            reason_code=reservation["reason_code"],
        )

    try:
        async_result = run_compute_task.apply_async(
            args=[md5sum],
            kwargs={"task_type": task_type, "request_id": g.request_id},
        )
    except Exception:
        logging.exception("Failed to submit compute task %s to Celery", md5sum)
        error_message = "Task queue unavailable — please try again later"
        finished_at = time.time()
        # A dispatch that never reached the queue still releases its hold: the
        # Task is failed, so its reservation must not keep entitlement the user
        # cannot use.  The release is idempotent, so the worker's own release
        # after a successful allocation is unaffected.
        task_store.release_reservation(
            task_id=md5sum, reason_code=ReservationReason.DISPATCH_FAILED.value, at=finished_at
        )
        failed_task = task_store.get_task(md5sum) or dict(md5sum=md5sum, **base_record)
        _finalize_failed_results(failed_task, error_message, finished_at=finished_at)
        _cleanup_task_workspace(failed_task)
        task_store.update_task(
            md5sum,
            status="failed",
            finished_at=finished_at,
            error=error_message,
        )
        emit_event(
            "task.failed",
            level="ERROR",
            request_id=g.request_id,
            task_id=md5sum,
            task_type=task_type,
            runner_family=tt.runtime.name,
            reason_code="task_queue_unavailable",
        )
        return jsonify({"error": error_message}), 503
    task_store.update_task(md5sum, celery_task_id=async_result.id)
    # The claim's work is done: the row now carries dispatch state, so every
    # later request reads it as dispatched whether or not the claim survives.
    task_store.release_task_preparation(md5sum, token=claim.token)
    emit_event(
        "task.submitted",
        request_id=g.request_id,
        task_id=md5sum,
        task_type=task_type,
        runner_family=tt.runtime.name,
        celery_task_id=str(async_result.id),
    )
    if policy is not None:
        _audit_runner_access(_get_user_db(), int(g.current_user["id"]), policy.id, "allowed", "task_accepted", tt)

    return _task_submission_response(md5sum, "pending", 302)


@app.route("/compute/api/running/<md5sum>", methods=["GET"])
@optional_user
def run_gremlin(md5sum):
    md5sum = _normalize_task_id(md5sum)
    if md5sum is None:
        return jsonify({"status": "bad_request", "message": "Invalid task id"}), 400
    task = task_store.get_task(md5sum)
    if not task:
        return jsonify({"status": "not_found", "md5sum": md5sum}), 404
    if not _task_access_allowed(task):
        return _task_not_found(md5sum)

    status = task_state.normalize(task["status"])
    if status not in task_state.STATUSES:
        return (
            jsonify({"status": "unknown", "md5sum": md5sum, "error": "Invalid task status"}),
            500,
        )
    payload = _task_follow_up_payload(md5sum, status)
    if status == task_state.FAILED:
        error = _sanitize_task_error(task, task.get("error")) if _task_full_results_allowed(task) else "Task failed"
        return jsonify({**payload, "error": error}), 200
    # A poller keeps waiting while the Task is live or a retire is still
    # running; every settled state answers 200.
    return jsonify(payload), 200 if status in task_state.POLLING_COMPLETE else 202


def _diagnostics_for_task(task: dict[str, Any]) -> dict[str, Any]:
    from revocompute.execution_diagnostics import diagnostic_payload

    lifecycle = task_store.get_data_lifecycle(task["md5sum"])
    data_owned = lifecycle is None or lifecycle["state"] in {"ACTIVE", "ARCHIVED"}
    return diagnostic_payload(
        current_app.config["storage_resolver"], task, data_owned=data_owned,
        evidence=task_store.get_task_diagnostics(task["md5sum"]),
    )


@app.route("/compute/api/tasks/<md5sum>/diagnostics", methods=["GET"])
@app.route("/compute/api/tasks/<md5sum>/diagnostics/<stream_name>", methods=["GET"])
@optional_user
def task_diagnostics(md5sum: str, stream_name: str | None = None):
    """Task-owned, bounded diagnostic context with no filesystem path parameter."""
    md5sum = _normalize_task_id(md5sum)
    if md5sum is None:
        return jsonify({"error": "Invalid task id"}), 400
    task = task_store.get_task(md5sum)
    if task is None or not _task_full_results_allowed(task):
        return _task_not_found(md5sum)
    if stream_name is not None and stream_name not in {"stdout", "stderr"}:
        return jsonify({"error": "Diagnostic stream not found"}), 404
    payload = _diagnostics_for_task(task)
    if stream_name:
        log = next((item for item in payload["logs"] if item["stream"] == stream_name), None)
        if log is None:
            return jsonify({"error": "Diagnostic stream not available"}), 404
        response = current_app.response_class(log["text"], mimetype="text/plain")
        response.headers.set("Content-Disposition", "attachment", filename=f"{md5sum}.{stream_name}.excerpt.log")
        response.headers["Content-Security-Policy"] = "sandbox"
    else:
        for log in payload["logs"]:
            log.pop("text", None)
        response = jsonify(payload)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/compute/api/results/<md5sum>", methods=["GET"])
@optional_user
def get_results(md5sum):
    md5sum = _normalize_task_id(md5sum)
    if md5sum is None:
        return jsonify({"status": "bad_request", "message": "Invalid task id"}), 400
    task = task_store.get_task(md5sum)
    if not task:
        return jsonify({"status": "not_found", "md5sum": md5sum}), 404
    if not _task_access_allowed(task):
        return _task_not_found(md5sum)

    if task_state.normalize(task["status"]) not in task_state.PUBLISHED_RESULTS:
        return redirect(f"/compute/api/running/{md5sum}", code=302)

    # The manifest is the publication root of trust, so it is read through the
    # canonical bounded verified authority -- never a plain pathname open, which
    # would let a linked or replaced manifest serve a different publication.
    manifest = current_app.config["storage_resolver"].load_manifest(task)
    if manifest is None:
        # A result that exists but is not readable says why: an unanchored
        # (pre-anchor) result and a replaced one are different operator problems,
        # and neither is answered with a bare not-found.
        report = _publication_report(task)
        return (
            jsonify(
                {
                    "status": "error",
                    "md5sum": md5sum,
                    "message": report["reason"] or "result manifest not found",
                    "result_publication": report["state"],
                }
            ),
            404,
        )

    archive_ready = _published_archive(task) is not None
    payload = dict(manifest)
    full_results = _task_full_results_allowed(task)
    if not full_results:
        payload["artifacts"] = [
            artifact for artifact in payload.get("artifacts", []) if _task_artifact_access_allowed(task, artifact)
        ]
        visible_paths = {artifact["path"] for artifact in payload["artifacts"]}
        visible_views = []
        for view in payload.get("views", []):
            sources = {
                name: [path for path in paths if path in visible_paths]
                for name, paths in view.get("sources", {}).items()
            }
            if any(sources.values()):
                visible_views.append({**view, "sources": sources})
        payload["views"] = visible_views
        result = payload.get("result")
        if isinstance(result, dict) and isinstance(result.get("files"), dict):
            payload["result"] = {
                **result,
                "files": {
                    file_id: [item for item in files if _task_artifact_access_allowed(task, item)]
                    for file_id, files in result["files"].items()
                },
            }
    return jsonify(
        project_result_manifest(
            payload,
            task_id=md5sum,
            status=task["status"],
            terminal=task_state.normalize(task["status"]) in task_state.POLLING_COMPLETE,
            error=_sanitize_task_error(task, task.get("error"))
            if task_state.normalize(task["status"]) == task_state.FAILED and full_results
            else None,
            archive={
                "ready": archive_ready and full_results,
                "request_url": f"/compute/api/results/{md5sum}/archive" if full_results else None,
                "download_url": f"/compute/api/download/{md5sum}" if archive_ready and full_results else None,
            },
        )
    )


@app.route("/compute/api/results/<md5sum>/files/<file_id>", methods=["GET"])
@optional_user
def get_result_logical_file(md5sum: str, file_id: str):
    """Serve a single Expected File Tree identity, never a guessed path."""
    normalized = _normalize_task_id(md5sum)
    if normalized is None or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", file_id):
        return jsonify({"error": "Result file not found"}), 404
    task = task_store.get_task(normalized)
    if task is None or not _task_access_allowed(task):
        return jsonify({"error": "Result file not found"}), 404
    # The manifest authorizes which identities exist, so it is read through the
    # canonical bounded verified manifest reader — never a plain pathname open,
    # which would let a replaced or linked manifest name a different identity.
    manifest = current_app.config["storage_resolver"].load_manifest(task)
    if manifest is None:
        return jsonify({"error": "Result file not found"}), 404
    files = manifest.get("result", {}).get("files", {}).get(file_id, [])
    try:
        index = int(request.args.get("index", "0"))
    except ValueError:
        index = -1
    if index < 0 or index >= len(files):
        return jsonify({"error": "Result file not found"}), 404
    return get_result_artifact(md5sum, files[index]["path"])


def _published_archive(task: dict[str, Any]) -> str | None:
    """Return the cached archive's name when there is one to offer for this task.

    The cheap half of the archive decision, for the surfaces that only *advertise*
    an archive: the publication must be available (the anchored manifest is
    readable) and the canonical name must be the private regular file a build
    installs, not a symlink or a second link.  Nothing here reads the archive, so
    a Task list can ask the question for every row.

    It is deliberately not the authority on the archive's *contents*: the bytes a
    caller receives are decided by :func:`_deliver_published_archive`, which
    verifies the descriptor it is about to stream against the anchored manifest.
    An advertisement can therefore be optimistic, and the delivery is what refuses.
    """

    from revocompute import storage as storage_module

    if current_app.config["storage_resolver"].read_manifest_bytes(task) is None:
        return None
    try:
        archive = _task_zip_path(task)
    except (OSError, ValueError):
        return None
    descriptor = storage_module.open_published_regular_file(archive)
    if descriptor is None:
        return None
    os.close(descriptor)
    return archive


def _archive_unavailable() -> tuple[Response, int]:
    """The one refusal for an archive that is not the publication it claims."""
    return jsonify({"error": "Results archive is not available"}), 409


def _declared_artifacts(resolver: Any, task: dict[str, Any]) -> list[dict[str, Any]]:
    """The artifacts a resolver's verified manifest declares, or none.

    Reads through the resolver rather than a second parse of local bytes, so the
    member identities an archive is checked against are the same ones every other
    consumer enforces.
    """
    manifest = resolver.load_manifest(task)
    artifacts = (manifest or {}).get("artifacts")
    return [item for item in artifacts if isinstance(item, dict)] if isinstance(artifacts, list) else []


@app.route("/compute/api/results/<md5sum>/storyboard/<path:asset>", methods=["GET"])
@optional_user
def get_result_storyboard_asset(md5sum: str, asset: str):
    """Serve an explicitly declared, deployment-controlled runner asset."""
    normalized = _normalize_task_id(md5sum)
    task = task_store.get_task(normalized) if normalized else None
    if task is None or not _task_access_allowed(task):
        return jsonify({"error": "Storyboard not found"}), 404
    try:
        task_type, _ = get_task_type(task.get("task_type") or default_task_type())
        declaration = storyboard_declaration(
            task_type, CONFIG.server_dir, set(expected_file_tree(task_type, CONFIG.server_dir))
        )
        root = storyboard_asset_root(task_type, CONFIG.server_dir)
        requested = asset.replace("\\", "/").strip("/")
        if (
            not declaration
            or requested != declaration["entrypoint"]
            or not requested
            or any(part in {"", ".", ".."} for part in requested.split("/"))
        ):
            abort(404)
        target = (root / requested).resolve()
        if not target.is_file() or not target.is_relative_to(root.resolve()) or target.suffix != ".js":
            abort(404)
    except (KeyError, ResultContractError):
        abort(404)
    response = send_from_directory(root, requested, mimetype="text/javascript")
    response.headers["Cache-Control"] = "private, no-cache"
    return response


def _result_artifact(task: dict[str, Any], relative_path: str) -> dict[str, Any] | None:
    """Resolve only regular files published by the task's finalized manifest.

    Returns the manifest entry plus the verified private snapshot
    (``verified_stream``).  The snapshot's bytes and identity were just checked
    against the manifest, so a consumer must consume *it* rather than resolve the
    name again: after publication identity has been verified, a second resolution
    -- of the same name, in the same request -- could serve bytes that never
    satisfied the manifest identity, and a rewrite of the runner's own inode in
    place could not be refused by any check the file itself can answer.  The
    caller owns the snapshot and must close it.
    """
    return current_app.config["storage_resolver"].resolve_artifact(task, relative_path)


def _with_verified_artifact(resolved: dict[str, Any] | None, task: dict[str, Any]) -> dict[str, Any] | None:
    """Apply authorization to one resolved published artifact, or refuse it.

    Every artifact surface -- the artifact download, the logical-file route, the
    ndarray and table previews -- makes the same ownership/visibility decision
    about the *same* verified snapshot, so the decision lives here instead of
    being restated (and possibly restated differently) at each route.  ``None``
    means "not visible"; the snapshot is closed before the refusal.
    """
    if resolved is None:
        return None
    if not _task_artifact_access_allowed(task, resolved):
        resolved["verified_stream"].close()
        return None
    return resolved


def _verified_payload(stream: Any, size: int, *, etag: str | None = None) -> Response:
    """Serve one verified artifact from the private snapshot its digest describes.

    Everything — full body, HEAD, and a single bounded ``Range`` — reads from the
    one verified snapshot the resolver produced while it was verifying that
    artifact, so what a caller receives is a version of the file rather than a
    window onto a mutable inode: no later pathname open, and no in-place rewrite
    of the runner's file, can substitute different bytes.  The length is the one
    the manifest authorized and the digest was computed over, never a fresh
    ``fstat`` of a file that may have changed since.  Range support lives here
    rather than in ``send_from_directory`` because that helper would reopen the
    pathname that was just verified.

    ``etag`` is the verified content digest.  It is a strong validator: a client
    that sends it back in ``If-Range`` and still matches gets the requested
    range; a stale validator gets the complete current representation instead,
    because the bytes it stored are not this publication.  Only single byte
    ranges are implemented; a multi-range request gets the full representation
    rather than an unclaimed ``multipart/byteranges`` response.
    """
    headers: dict[str, str] = {"Accept-Ranges": "bytes"}
    entity_tag = f'"{etag}"' if etag else None
    if entity_tag:
        headers["ETag"] = entity_tag

    def finish(response: Response) -> Response:
        for name, value in headers.items():
            response.headers.setdefault(name, value)
        return response

    raw_range = request.headers.get("Range", "")
    if_range = request.headers.get("If-Range", "").strip()
    consider_range = bool(raw_range) and request.method in {"GET", "HEAD"}
    if consider_range and if_range and if_range != entity_tag:
        # A weak validator or a date cannot prove the stored bytes are this
        # publication, so the range request becomes a normal full request.
        consider_range = False
    if consider_range:
        unit, _, spec = raw_range.partition("=")
        parsed = parse_range_header(raw_range) if unit.strip().lower() == "bytes" else None
        if unit.strip().lower() == "bytes" and (parsed is None or re.fullmatch(r"-\s*0+\s*", spec)):
            # A byte range that names no satisfiable interval is the one
            # malformed/unusable case answered explicitly.
            stream.close()
            response = Response(status=416)
            response.headers["Content-Range"] = f"bytes */{size}"
            response.headers["Content-Length"] = "0"
            return finish(response)
        if parsed is not None and len(parsed.ranges) == 1:
            resolved_range = parsed.range_for_length(size)
            if resolved_range is None:
                stream.close()
                response = Response(status=416)
                response.headers["Content-Range"] = f"bytes */{size}"
                response.headers["Content-Length"] = "0"
                return finish(response)
            start, end = resolved_range
            if request.method == "HEAD":
                stream.close()
                response = Response(status=206)
            else:
                stream.seek(start)
                response = Response(_BoundedStream(stream, end - start), status=206, direct_passthrough=True)
            response.headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
            response.headers["Content-Length"] = str(end - start)
            return finish(response)
    if request.method == "HEAD":
        stream.close()
        response = Response(status=200)
        response.headers["Content-Length"] = str(size)
        return finish(response)
    # The whole body is streamed through the same bounded reader: the read size
    # is a chunk constant, never the artifact size, so a large artifact is never
    # read with one artifact-sized request.
    response = Response(_BoundedStream(stream, size), direct_passthrough=True)
    response.headers["Content-Length"] = str(size)
    return finish(response)


class _BoundedStream:
    """Yield at most *length* bytes from a verified snapshot, then close it.

    Each read is bounded by the chunk constant rather than the total length, so
    the bytes of a large artifact move in bounded chunks, and the snapshot the
    bytes came from is what the reader is closed on.
    """

    def __init__(self, stream: Any, length: int):
        self._stream = stream
        self._remaining = length

    def __iter__(self):
        while self._remaining > 0:
            chunk = self._stream.read(min(_STREAM_CHUNK_BYTES, self._remaining))
            if not chunk:
                break
            self._remaining -= len(chunk)
            yield chunk

    def close(self):
        self._stream.close()


@app.route("/compute/api/results/<md5sum>/artifacts/<path:relative_path>", methods=["GET"])
@optional_user
def get_result_artifact(md5sum: str, relative_path: str):
    md5sum = _normalize_task_id(md5sum)
    if md5sum is None:
        return jsonify({"error": "Invalid task id"}), 400
    task = task_store.get_task(md5sum)
    if task is None:
        return jsonify({"status": "not_found", "md5sum": md5sum}), 404
    if not _task_access_allowed(task):
        return _task_not_found(md5sum)
    resolved = _with_verified_artifact(_result_artifact(task, relative_path), task)
    if resolved is None:
        return jsonify({"error": "Artifact not found"}), 404
    stream, artifact = resolved["verified_stream"], resolved
    # Artifacts are untrusted runner output — default to attachment so they
    # are never rendered same-origin.  `?download=1` still forces a download
    # and `?download=0` explicitly opts back into inline rendering.
    as_attachment = request.args.get("download", "1") in {"1", "true", "yes"}
    # Delivery always consumes the verified snapshot: an X-Accel-Redirect
    # offload would have the gateway reopen the mutable pathname, which could
    # serve bytes that never satisfied the manifest identity.  Snapshot-bound
    # delivery therefore replaces the offload on the artifact and archive
    # endpoints.
    response = _verified_payload(stream, int(resolved["size"]), etag=str(resolved["sha256"]))
    # A manifest written before the server-owned projection carries the old
    # octet-stream fallback; re-project from the path rather than preserving a
    # type that made live structures ineligible for gateway compression.
    declared_media_type = str(artifact.get("media_type") or "")
    response.mimetype = (
        declared_media_type
        if declared_media_type and declared_media_type != "application/octet-stream"
        else media_type_for_path(str(resolved["path"]))
    )
    response.headers.set(
        "Content-Disposition",
        "attachment" if as_attachment else "inline",
        filename=os.path.basename(str(resolved["path"])),
    )
    response.headers["Cache-Control"] = "private, no-store"
    # Defense in depth: even an explicitly-inline artifact runs no scripts.
    response.headers["Content-Security-Policy"] = "sandbox"
    return response


_LINK_ID = re.compile(r"[A-Za-z0-9_-]{16,64}\Z")
_MAX_LINK_PATH_CHARS = 1024


def _download_link_unavailable() -> tuple[Response, int]:
    """The one refusal every invalid, expired, revoked or stale link receives.

    A distinct answer per cause would confirm which Task, artifact or grant a
    caller guessed, so an expired link, a revoked link and a link that never
    existed are the same response.
    """
    response = jsonify({"error": "Download link is unavailable"})
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response, 404


def _link_response(payload: dict[str, Any]) -> Response:
    response = jsonify(payload)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _redact_token_errors(view):
    """Never let an unhandled error log the token-bearing request path.

    Flask's default 500 log names ``request.path``, which for this route is the
    bearer token.  The failure is logged without the request line and answered
    generically instead.
    """

    @wraps(view)
    def wrapper(*args: Any, **kwargs: Any):
        try:
            return view(*args, **kwargs)
        except Exception:  # pylint: disable=broad-except
            logging.exception("Artifact download request failed")
            return jsonify({"error": "Download link is unavailable"}), 500

    return wrapper


@app.route("/compute/api/results/<md5sum>/download-links", methods=["POST"])
@login_required
@rate_limit(max_requests=30, window_seconds=60)
def create_result_download_link(md5sum: str):
    """Issue one revocable, expiring bearer link for one published artifact."""
    if _blocked := require_bearer_auth():
        return _blocked
    if _blocked := _reject_guest():
        return _blocked
    md5sum = _normalize_task_id(md5sum)
    if md5sum is None:
        return jsonify({"error": "Invalid task id"}), 400
    task = task_store.get_task(md5sum)
    if (
        task is None
        or task_state.artifacts_unavailable(task.get("status"))
    ):
        return jsonify({"status": "not_found", "md5sum": md5sum}), 404
    if not _task_access_allowed(task):
        return _task_not_found(md5sum)

    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    if set(payload) - {"path", "ttl_seconds"}:
        return jsonify({"error": "Request body may contain only path and ttl_seconds"}), 400
    path = payload.get("path")
    if not isinstance(path, str) or not path or len(path) > _MAX_LINK_PATH_CHARS:
        return jsonify({"error": "path must name one published artifact"}), 400
    ttl = payload.get("ttl_seconds")
    if ttl is not None and (isinstance(ttl, bool) or not isinstance(ttl, int)):
        return jsonify({"error": "ttl_seconds must be an integer"}), 400

    # Resolving here is what proves the artifact is published and visible to
    # this requester before a capability is minted for it.  The verified
    # snapshot, not a second manifest read, supplies the bound digest and size.
    resolved = _with_verified_artifact(_result_artifact(task, path), task)
    if resolved is None:
        return jsonify({"error": "Artifact not found"}), 404
    try:
        try:
            link = issue_download_link(
                task_id=md5sum,
                artifact=resolved,
                owner_user_id=int(g.current_user["id"]),
                ttl_seconds=ttl,
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        task_store.purge_expired_artifact_download_links(
            time.time() - artifact_links.retention_seconds()
        )
        task_store.create_artifact_download_link(
            token_id_hash=link["token_id_hash"],
            task_id=md5sum,
            artifact_path=str(resolved["path"]),
            artifact_sha256=str(resolved["sha256"]),
            artifact_size=int(resolved["size"]),
            owner_user_id=int(g.current_user["id"]),
            scope=ARTIFACT_DOWNLOAD_SCOPE,
            issued_at=float(link["issued_at_epoch"]),
            expires_at=float(link["expires_at_epoch"]),
        )
    finally:
        resolved["verified_stream"].close()

    # The token appears in exactly one place: the URL this response returns.
    return _link_response(
        {
            "id": link["id"],
            "download_url": url_for("get_artifact_download", token=link["token"]),
            "expires_at": link["expires_at"],
            "scope": ARTIFACT_DOWNLOAD_SCOPE,
            "path": resolved["path"],
            "sha256": resolved["sha256"],
            "size": resolved["size"],
        }
    ), 201


@app.route("/compute/api/results/<md5sum>/download-links/<link_id>", methods=["DELETE"])
@login_required
def revoke_result_download_link(md5sum: str, link_id: str):
    """Revoke one link the requester is authorized to manage for this Task."""
    if _blocked := require_bearer_auth():
        return _blocked
    if _blocked := _reject_guest():
        return _blocked
    md5sum = _normalize_task_id(md5sum)
    if md5sum is None or not _LINK_ID.fullmatch(link_id):
        return jsonify({"error": "Download link not found"}), 404
    task = task_store.get_task(md5sum)
    if task is None or task_state.artifacts_removed(task.get("status")) or not _task_access_allowed(task):
        return _task_not_found(md5sum)
    if not task_store.revoke_artifact_download_link(
        md5sum, token_id_hash(link_id), revoked_by_user_id=int(g.current_user["id"]), at=time.time()
    ):
        return jsonify({"error": "Download link not found"}), 404
    return _link_response({"status": "revoked", "md5sum": md5sum})


@app.route("/compute/api/results/<md5sum>/download-links", methods=["DELETE"])
@login_required
def revoke_result_download_links(md5sum: str):
    """Revoke every active link for one Task."""
    if _blocked := require_bearer_auth():
        return _blocked
    if _blocked := _reject_guest():
        return _blocked
    md5sum = _normalize_task_id(md5sum)
    if md5sum is None:
        return jsonify({"error": "Invalid task id"}), 400
    task = task_store.get_task(md5sum)
    if task is None or task_state.artifacts_removed(task.get("status")) or not _task_access_allowed(task):
        return _task_not_found(md5sum)
    revoked = task_store.revoke_task_artifact_download_links(
        md5sum, revoked_by_user_id=int(g.current_user["id"]), at=time.time()
    )
    return _link_response({"status": "revoked", "md5sum": md5sum, "revoked": revoked})


@app.route("/compute/api/artifact-downloads/<token>", methods=["GET", "HEAD"])
@_redact_token_errors
# A download manager opens many independent single-range requests, so the
# bearer budget is per-transfer-shaped rather than per-page-view.  A signature
# cannot be guessed; this limit bounds resource use, not token discovery.
@rate_limit(max_requests=3600, window_seconds=60)
def get_artifact_download(token: str):
    """Serve one artifact to a bearer link while the grant and publication hold.

    This route accepts no session credential and authorizes no other surface: it
    rechecks the stored grant, the canonical Task, the current publication and
    the issuing owner's access on every request.  An in-flight response keeps
    its already-open verified snapshot; every later request must present a link
    that is still active.
    """
    payload = validate_download_token(token)
    if payload is None:
        return _download_link_unavailable()
    grant = task_store.get_artifact_download_link(token_id_hash(payload["jti"]))
    now = time.time()
    grant_size = grant.get("artifact_size") if grant is not None else None
    if (
        grant is None
        or grant.get("revoked_at") is not None
        or float(grant.get("expires_at") or 0) <= now
        or str(grant.get("scope")) != ARTIFACT_DOWNLOAD_SCOPE
        or str(grant.get("task_id")) != payload["task"]
        or str(grant.get("artifact_path")) != payload["path"]
        or str(grant.get("artifact_sha256")) != payload["sha256"]
        or not isinstance(grant_size, int)
        or grant_size != payload["size"]
        or int(grant.get("owner_user_id") or -1) != payload["uid"]
    ):
        return _download_link_unavailable()

    task = task_store.get_task(str(grant["task_id"]))
    if (
        task is None
        or task_state.artifacts_unavailable(task.get("status"))
    ):
        return _download_link_unavailable()

    # The publication, not the token, decides whether these bytes may be read:
    # a republished artifact must match the digest the grant bound, and a
    # withdrawn or renamed one resolves to nothing.
    resolved = _result_artifact(task, str(grant["artifact_path"]))
    if resolved is None:
        return _download_link_unavailable()
    if str(resolved["sha256"]) != str(grant["artifact_sha256"]) or int(resolved["size"]) != int(grant["artifact_size"]):
        resolved["verified_stream"].close()
        return _download_link_unavailable()

    owner = current_app.config["user_db"].get_user(int(grant["owner_user_id"]))
    if (
        owner is None
        or _is_account_blocked(owner) is not None
        or not _task_artifact_access_allowed_for_user(task, resolved, owner)
    ):
        resolved["verified_stream"].close()
        return _download_link_unavailable()

    response = _verified_payload(
        resolved["verified_stream"], int(resolved["size"]), etag=str(resolved["sha256"])
    )
    # A link's validator must stay strong across HEAD, full GET and Range GET
    # even when #150's response compression is active.  A full representation is
    # therefore declared already-encoded and untransformable, so a compressor
    # has no transformed variant to give a weak ETag to.  A 206 is never
    # compressed and keeps the same strong validator as the bytes it serves.
    if response.status_code == 200:
        response.headers["Content-Encoding"] = "identity"
    # A manifest written before #150 has no projected type; re-project from the
    # path instead of serving a bearer response as application/octet-stream.
    declared_media_type = str(resolved.get("media_type") or "")
    response.mimetype = (
        declared_media_type
        if declared_media_type and declared_media_type != "application/octet-stream"
        else media_type_for_path(str(resolved["path"]))
    )
    response.headers.set(
        "Content-Disposition",
        "attachment",
        filename=os.path.basename(str(resolved["path"])),
    )
    response.headers["Cache-Control"] = "private, no-store, no-transform"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = "sandbox"
    return response


@app.route("/compute/api/results/<md5sum>/ndarrays/<path:relative_path>", methods=["GET"])
@optional_user
def get_result_ndarray(md5sum: str, relative_path: str):
    """Return one complete bounded projection from a manifest-approved artifact."""
    md5sum = _normalize_task_id(md5sum)
    if md5sum is None:
        return jsonify({"error": "Invalid task id"}), 400
    task = task_store.get_task(md5sum)
    if task is None:
        return jsonify({"status": "not_found", "md5sum": md5sum}), 404
    if not _task_access_allowed(task):
        return _task_not_found(md5sum)
    resolved = _with_verified_artifact(_result_artifact(task, relative_path), task)
    if resolved is None:
        return jsonify({"error": "Array artifact not found"}), 404
    stream = resolved["verified_stream"]
    try:
        key, kind, max_elements = array_projection_query(request.args)
        # The projection parses from the verified snapshot itself, so a file
        # replaced after publication identity was checked can never be projected:
        # after publication identity has been verified, a consumer must consume
        # the verified object, not reopen its pathname.
        return jsonify(
            read_bounded_array_projection(
                stream, name=relative_path, key=key, kind=kind, max_elements=max_elements
            )
        )
    except ResultPreviewError as error:
        return jsonify({"error": str(error)}), 400
    finally:
        stream.close()


@app.route("/compute/api/results/<md5sum>/tables/<path:relative_path>", methods=["GET"])
@optional_user
def get_result_table(md5sum: str, relative_path: str):
    """Return a bounded, correctly parsed page from a manifest table artifact."""
    md5sum = _normalize_task_id(md5sum)
    if md5sum is None:
        return jsonify({"error": "Invalid task id"}), 400
    task = task_store.get_task(md5sum)
    if task is None:
        return jsonify({"status": "not_found", "md5sum": md5sum}), 404
    if not _task_access_allowed(task):
        return _task_not_found(md5sum)
    resolved = _with_verified_artifact(_result_artifact(task, relative_path), task)
    if resolved is None:
        return jsonify({"error": "Table artifact not found"}), 404
    stream, artifact = resolved["verified_stream"], resolved
    declared_table = artifact.get("preview") == "table"
    if not declared_table:
        manifest = current_app.config["storage_resolver"].load_manifest(task) or {}
        logical_files = manifest.get("result", {}).get("files", {})
        declared_table = any(
            item.get("path") == artifact.get("path") and item.get("logical_type") == "table"
            for files in logical_files.values()
            for item in files
        )
    if not declared_table:
        stream.close()
        return jsonify({"error": "Artifact is not a table"}), 400
    try:
        # The verified snapshot is read for the whole parse, so the page comes
        # from the bytes whose identity the manifest approved.
        offset, limit = table_page_bounds(request.args)
        page = read_table_page(
            stream,
            name=relative_path,
            offset=offset,
            limit=limit,
            matrix=request.args.get("matrix") == "1",
            declared_table=declared_table,
        )
    except ResultPreviewError as error:
        if error.__cause__ is not None:
            logging.exception("Table preview failed for task %s artifact %s", md5sum, relative_path)
        return jsonify({"error": str(error)}), 400
    finally:
        stream.close()
    return jsonify(page)


@app.route("/compute/api/results/<md5sum>/archive", methods=["POST"])
@login_required
def request_results_archive(md5sum: str):
    if _blocked := require_bearer_auth():
        return _blocked
    if CONFIG.demo_mode:
        return _demo_read_only("it does not build result archives.")
    md5sum = _normalize_task_id(md5sum)
    if md5sum is None:
        return jsonify({"error": "Invalid task id"}), 400
    task = task_store.get_task(md5sum)
    if task is None:
        return jsonify({"status": "not_found", "md5sum": md5sum}), 404
    if not _task_full_results_allowed(task):
        return _task_not_found(md5sum)
    if task_state.normalize(task["status"]) not in task_state.PUBLISHED_RESULTS:
        return jsonify({"error": "Results are not ready"}), 409
    # Building a ZIP is a publication from the same authority, so a result the
    # reader refuses cannot be packed: the caller gets the bounded state and the
    # reason instead of an archive assembled from a quarantine.
    publication = _result_publication_state(task)
    if publication != PUBLICATION_AVAILABLE:
        return _publication_refusal_response(md5sum, publication)
    if _published_archive(task) is not None:
        return jsonify({"status": "ready", "download_url": f"/compute/api/download/{md5sum}"}), 200
    async_result = build_results_archive.apply_async(args=[md5sum])
    return jsonify({"status": "building", "job_id": async_result.id, "md5sum": md5sum}), 202


@app.route("/compute/api/download/<md5sum>", methods=["GET"])
@login_required
def download_results(md5sum):
    md5sum = _normalize_task_id(md5sum)
    if md5sum is None:
        return jsonify({"status": "bad_request", "message": "Invalid task id"}), 400
    task = task_store.get_task(md5sum)
    if not task:
        return jsonify({"status": "not_found", "md5sum": md5sum}), 404
    if not _task_full_results_allowed(task):
        return _task_not_found(md5sum)

    if task_state.normalize(task["status"]) not in task_state.PUBLISHED_RESULTS:
        return (
            jsonify(
                {
                    "status": "error",
                    "md5sum": md5sum,
                    "message": "results are not ready",
                }
            ),
            400,
        )

    # Serving a cached ZIP is the same publication decision as building one: a
    # result Core's reader refuses is refused here too.  The cached archive may
    # predate the publication anchor, so "the bytes are on disk" never decides
    # this -- the canonical state does, and a quarantined ZIP is not served.
    publication = _result_publication_state(task)
    if publication != PUBLICATION_AVAILABLE:
        return _publication_refusal_response(md5sum, publication)

    zip_filename = _published_archive(task)
    if zip_filename is None:
        return (
            jsonify(
                {
                    "status": "not_requested",
                    "md5sum": md5sum,
                    "message": "Request the optional archive first",
                    "request_url": f"/compute/api/results/{md5sum}/archive",
                }
            ),
            409,
        )

    return _deliver_published_archive(task, zip_filename)


def _deliver_published_archive(task: dict[str, Any], archive: str) -> Response:
    """Serve the cached archive from the private snapshot its verification read.

    The check and the delivery are one act about one set of bytes, not a check
    followed by a reopen: the archive is opened here read-only and without
    following a final symlink, it is copied once into a private unlinked snapshot
    whose members are then verified against the anchored manifest, and the
    *snapshot those members were verified in* is what streams.  A replacement
    between an earlier readiness answer and this delivery, and an in-place
    rewrite of the same length, therefore both reach nothing -- what a caller
    receives is the version of the archive the member digests describe.
    """
    from revocompute import storage as storage_module

    resolver = current_app.config["storage_resolver"]
    manifest_bytes = resolver.read_manifest_bytes(task)
    descriptor = storage_module.open_published_regular_file(archive)
    if manifest_bytes is None or descriptor is None:
        return _archive_unavailable()
    declared = _declared_artifacts(resolver, task)
    try:
        # ``verify_regular_file`` owns the descriptor from here: it *consumes*
        # it, so every failure path below has already closed it and this route
        # must not close the number a second time.  The bound is the one the
        # download advertises, so an archive is never copied past the capacity
        # the server is willing to serve.
        snapshot, _digest = storage_module.verify_regular_file(descriptor, CONFIG.max_published_bytes)
    except OSError:
        return _archive_unavailable()
    try:
        if not storage_module.verified_publication_archive(snapshot, manifest_bytes, declared):
            snapshot.close()
            return _archive_unavailable()
    except BaseException:
        snapshot.close()
        raise
    # The bytes served are the ones just verified: the private snapshot, not the
    # still-writable inode the archive lives on.  Streaming it closes it, so the
    # snapshot is removed when the response body is finished (or dropped).
    size = snapshot.seek(0, os.SEEK_END)
    snapshot.seek(0)
    response = Response(_BoundedStream(snapshot, size), mimetype="application/zip", direct_passthrough=True)
    response.headers["Content-Length"] = str(size)
    # The download name is the sanitized one, derived from the task's own
    # filename: a raw runner-controlled name would reach the header.
    response.headers["Content-Disposition"] = "attachment; filename=\"{}\"".format(
        _task_zip_download_name(task)
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/compute/api/cancel/<md5sum>", methods=["POST"])
@login_required
def cancel_task(md5sum):
    if _blocked := require_bearer_auth():
        return _blocked
    if CONFIG.demo_mode:
        return _demo_read_only("it does not cancel Tasks.")
    md5sum = _normalize_task_id(md5sum)
    if md5sum is None:
        return jsonify({"status": "bad_request", "message": "Invalid task id"}), 400
    task = task_store.get_task(md5sum)
    if not task:
        return jsonify({"status": "not_found", "md5sum": md5sum}), 404
    if not _task_mutation_allowed(task):
        return _task_not_found(md5sum)

    if not task_state.is_active(task["status"]):
        return (
            jsonify({"error": "Task cannot be cancelled as it is not pending or running"}),
            400,
        )

    now = time.time()
    started_at = task.get("started_at")
    walltime = (now - started_at) if started_at else None
    if not task_store.claim_task_cancellation(
        md5sum,
        finished_at=now,
        walltime=walltime,
        error="Task cancelled by user",
    ):
        return jsonify({"error": "Task state changed before cancellation"}), 409
    task = task_store.get_task(md5sum) or task

    # Claim cancellation in the database before asking the worker to stop
    # resources, so a workflow cannot launch its next stage in between.
    cancel_compute_resources.delay(
        slurm_job_id=str(task["slurm_job_id"]) if task.get("slurm_job_id") else None,
        container_id=str(task["container_id"]) if task.get("container_id") else None,
    )

    celery_id = task.get("celery_task_id")
    if celery_id:
        try:
            result = AsyncResult(celery_id)
            result.revoke(terminate=True)
        except Exception as exc:  # pylint: disable=broad-except
            logging.warning("Failed to revoke Celery task %s: %s", celery_id, exc)

    # The row is already claimed cancelled, so the Task is cancelled whatever
    # the removal does.  A removal that cannot finish (a refused unsafe path, a
    # permission or I/O failure) raises so the interruption is visible and a
    # later sweep retries it, rather than reporting a delete that did not
    # happen -- but it must not overwrite the successful cancellation.
    try:
        _delete_task_artifacts(task)
    except Exception:  # pylint: disable=broad-except
        logging.exception("Could not remove artifacts for cancelled task %s", md5sum)
    return jsonify({"status": "cancelled", "md5sum": md5sum}), 200


def _task_structure_input(task: dict[str, Any]) -> dict[str, Any] | None:
    """Return server-owned metadata for a structure input without reading it."""
    raw_form = task.get("input_form")
    try:
        form = json.loads(raw_form) if isinstance(raw_form, str) else raw_form
    except (json.JSONDecodeError, TypeError):
        form = {}
    entities = form.get("entities", []) if isinstance(form, dict) else []
    if not isinstance(entities, list):
        return None
    structure = next(
        (
            entity
            for entity in entities
            if isinstance(entity, dict)
            and entity.get("type") == "file"
            and entity.get("logical_type") == "protein_structure"
        ),
        None,
    )
    file_path = str(structure.get("snapshot_path") or "") if structure else ""
    if not file_path or not os.path.isfile(file_path):
        return None
    if not any(
        _path_is_within(current_app.config[root], file_path)
        for root in ("UPLOAD_FOLDER", "WORKSPACE_FOLDER", "RESULTS_FOLDER")
    ):
        return None
    return {
        **structure,
        "format": structure.get("format") if isinstance(structure.get("format"), str) else "",
    }


def _iso_timestamp(value: Any) -> str | None:
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
    except (OSError, OverflowError, TypeError, ValueError):
        return None


def _task_execution_state_payload(task: dict[str, Any]) -> dict[str, Any]:
    try:
        summary = _progress_summary(task) or {}
    except Exception:
        logging.warning("Could not read execution progress for task %s", task.get("md5sum"))
        summary = {}
    return {"progress": summary.get("progress"), "outcome": summary.get("outcome")}


def _recorded_execution_class(task: dict[str, Any]) -> dict[str, Any] | None:
    """The execution class a Task was actually placed into, or ``None``.

    Read from the decision recorded beside the Task's frozen resource snapshot at
    submission, never recomputed: an operator asking "why is this Task on that
    queue?" is asking about the decision that was made, and today's policy is
    free to have moved on.  A Task that predates recorded decisions, or whose
    record does not describe its own snapshot, reports nothing rather than a
    class derived from a policy that never ran.
    """
    raw_form = task.get("input_form")
    if not raw_form:
        return None
    try:
        recorded = json.loads(raw_form) if isinstance(raw_form, str) else raw_form
        record = recorded.get("placement_decision")
        snapshot = recorded.get("resource_policy")
        if not record or not snapshot:
            return None
        decision = PlacementDecision.from_record(record, ResolvedResources.from_snapshot(snapshot))
    except (json.JSONDecodeError, TypeError, AttributeError, ResourceValidationError):
        logging.warning("Task %s has an unreadable recorded placement", task.get("md5sum"))
        return None
    return decision.execution_class.to_dict()


def _task_list_summary(task: dict[str, Any], *, include_owner: bool) -> dict[str, Any]:
    task_id = str(task["md5sum"])
    status = str(task["status"]).strip().lower()
    structure = _task_structure_input(task)
    # One classification serves every affordance on this card, so the dashboard
    # never reads a boolean from one authority and a state from another.
    publication = _result_publication_state(task)
    result_available = publication == PUBLICATION_AVAILABLE
    try:
        archive_ready = _published_archive(task) is not None and result_available
    except (OSError, ValueError):
        archive_ready = False
    can_cancel = _task_mutation_allowed(task) and task_state.is_active(status)
    can_delete = (
        g.current_user.get("role") != "guest"
        and _task_mutation_allowed(task)
        and not task_state.artifacts_removed(status)
    )
    return {
        "task_id": task_id,
        "task_type": task.get("task_type") or default_task_type(),
        "display_name": _task_display_name(task, task_id),
        "status": status,
        "terminal": status in task_state.POLLING_COMPLETE,
        "submitted_at": _iso_timestamp(task.get("uploaded_at")),
        "finished_at": _iso_timestamp(task.get("finished_at")),
        "walltime_seconds": task.get("walltime"),
        "owner": (task.get("username") or None) if include_owner else None,
        "placement": _recorded_execution_class(task),
        **_task_execution_state_payload(task),
        "error": _sanitize_task_error(task, task.get("error")),
        "result": {
            "available": result_available,
            # "Available" is the only state a client can open; every other state
            # names itself so a quarantined (legacy) result is distinguishable
            # from a task that never published at all.
            "publication": publication,
            "page_url": f"/compute/results/{task_id}",
            "manifest_url": f"/compute/api/results/{task_id}",
            # Both archive affordances answer for the same publication the
            # download route serves: an unreadable result offers neither a link
            # that would 409 nor a request that would be refused.
            "archive_ready": archive_ready,
            "archive_request_allowed": (
                status in task_state.PUBLISHED_RESULTS and result_available and not archive_ready
            ),
            "archive_request_url": f"/compute/api/results/{task_id}/archive",
            "download_url": f"/compute/api/download/{task_id}" if archive_ready else None,
        },
        "actions": {
            "cancel": {"allowed": can_cancel, "url": f"/compute/api/cancel/{task_id}"},
            "delete": {"allowed": can_delete, "url": f"/compute/api/delete/{task_id}"},
        },
        "input_preview": (
            {
                "capability": "molecular_structure",
                "format": "mmcif" if structure and structure.get("format") in {"cif", "mmcif"} else "pdb",
                "url": f"/compute/api/tasks/{task_id}/input",
            }
            if structure is not None
            else None
        ),
    }


@app.route("/compute/api/tasks", methods=["GET"])
@login_required
def task_list():
    """Return one authorized page of Task history, newest first.

    The visibility scope is resolved from the authenticated user before search
    and pagination, so an ordinary caller only queries their own Tasks and an
    administrator queries the whole non-deleted history.  Search is a literal,
    case-insensitive substring of the Task's stored input filename (the source
    of its display name) and its Task ID.  A cursor is bound to the effective
    filters, sort, user and traversal anchor; a cursor that no longer matches is
    answered by restarting at page one with ``cursor_reset`` set.
    """
    is_admin = _is_admin_user()
    user_id = int(g.current_user["id"])
    try:
        query = task_history.parse_history_query(request.args, is_admin=is_admin)
    except task_history.HistoryQueryError as exc:
        return jsonify({"error": str(exc)}), exc.status

    scope = "admin" if is_admin else f"user:{user_id}"
    fingerprint = task_history.filter_fingerprint(query)
    after: tuple[float | None, str] | None = None
    anchor = time.time()
    cursor_reset = False
    if query.cursor:
        state = task_history.decode_cursor(query.cursor, fingerprint=fingerprint, scope=scope, sort=query.sort)
        if state is None:
            cursor_reset = True
        else:
            after = (state.timestamp, state.task_id)
            anchor = state.anchor

    rows, has_more = task_store.query_tasks(
        visible_user_id=user_id,
        is_admin=is_admin,
        limit=query.limit,
        sort=query.sort,
        q=query.q,
        task_type=query.task_type,
        status=query.status,
        owner=query.owner,
        submitted_from=query.submitted_from,
        submitted_to=query.submitted_to,
        finished_from=query.finished_from,
        finished_to=query.finished_to,
        after=after,
        anchor=anchor if after is not None else None,
    )
    summaries = [_task_list_summary(task, include_owner=is_admin) for task in rows]
    next_cursor = None
    if has_more and rows:
        last = rows[-1]
        last_timestamp = last.get("finished_at") if query.sort == "finished" else last.get("uploaded_at")
        next_cursor = task_history.encode_cursor(
            timestamp=None if last_timestamp is None else float(last_timestamp),
            task_id=str(last["md5sum"]),
            fingerprint=fingerprint,
            scope=scope,
            sort=query.sort,
            anchor=anchor,
        )
    response = jsonify(
        {
            "tasks": summaries,
            "next_cursor": next_cursor,
            "has_more": has_more,
            "returned": len(summaries),
            "cursor_reset": cursor_reset,
            "query": query.projection(),
        }
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _clone_plan_store() -> clone_plan.ClonePlanStore:
    """The bounded, expiring reference store for this application instance."""
    store = current_app.config.get("clone_plan_store")
    if store is None:
        store = clone_plan.ClonePlanStore(os.path.join(CONFIG.server_dir, "clone_plans.sqlite3"))
        current_app.config["clone_plan_store"] = store
    return store


def _clone_plan_payload(source: dict[str, Any]) -> dict[str, Any]:
    """Resolve the current contract and the source's recorded values into a plan.

    The source is re-read here, at read time, so a schema refresh, catalog
    removal, or access-policy change between the click and the draft is observed
    rather than answered from a stale snapshot.
    """
    task_type = str(source.get("task_type") or default_task_type())
    try:
        current_type, _runner = _get_task_type(task_type)
    except KeyError:
        current_type = None
    # A deprecated Task is absent from the catalog and its detail endpoint, so a
    # draft must not present it as an available target either.
    if current_type is not None and getattr(current_type, "deprecated", False):
        current_type = None
    manage_db = current_app.config.get("manage_db")
    target_enabled = manage_db.task_type_is_enabled(task_type) if manage_db is not None else None
    access_granted: bool | None = None
    submission_available: bool | None = None
    if current_type is not None:
        access = _runner_access_payload(current_type)
        if "granted" in access:
            access_granted = bool(access["granted"])
        state = _submission_payload(current_type)
        if state is not None:
            submission_available = (
                bool(state.get("submittable")) if "submittable" in state else bool(state.get("ready"))
            )
    files_owned = str(source.get("submitted_by_user_id")) == str(g.current_user["id"])
    snapshot_root = None
    try:
        snapshot_root = current_app.config["storage_resolver"].get_input_root(source)
    except (KeyError, RuntimeError, ValueError):
        snapshot_root = None
    builder_bindings: dict[str, tuple[Any, dict[str, Any]]] = {}
    if current_type is not None:
        for capability in iter_capabilities(current_type):
            if capability.plugin.split(":", 1)[-1] != "input-builder":
                continue
            descriptor = input_builder_descriptor(
                str(capability.options.get("builder") or ""), owner=current_type.runtime.name
            )
            if descriptor is not None:
                builder_bindings[capability.id] = (descriptor, dict(capability.options))
    return clone_plan.build_plan(
        source,
        current_type=current_type,
        target_enabled=target_enabled,
        files_owned=files_owned,
        snapshot_root=snapshot_root,
        access_granted=access_granted,
        submission_available=submission_available,
        builder_bindings=builder_bindings,
    )


def _cloneable_source(md5sum: str) -> dict[str, Any] | None:
    """Resolve a source Task the caller may see, or answer as a missing Task."""
    task_id = str(md5sum or "").strip().lower()
    if not clone_plan.task_id_is_valid(task_id):
        return None
    source = task_store.get_task(task_id)
    if source is None or task_state.artifacts_removed(source.get("status")) or not _task_access_allowed(source):
        return None
    return source


@app.route("/compute/api/tasks/<md5sum>/clone-plan", methods=["POST"])
@login_required
@rate_limit(max_requests=60, window_seconds=3600)
def create_clone_plan(md5sum: str):
    """Create a short-lived reference to one authorized source Task's plan.

    Read-only against the source: this creates no Task ID, reserves no resource,
    and stores only the source ID and caller. The typed plan is returned for the
    caller's immediate use and rebuilt on every later read.
    """
    if blocked := _reject_guest():
        return blocked
    if blocked := require_bearer_auth():
        return blocked
    source = _cloneable_source(md5sum)
    if source is None:
        return _task_not_found(str(md5sum or "").strip().lower())
    ttl = current_app.config.get("CLONE_PLAN_TTL_SECONDS", clone_plan.DEFAULT_TTL_SECONDS)
    try:
        ttl_seconds = int(ttl)
    except (TypeError, ValueError):
        ttl_seconds = clone_plan.DEFAULT_TTL_SECONDS
    reference = _clone_plan_store().create(
        source_task_id=str(source["md5sum"]),
        user_id=int(g.current_user["id"]),
        ttl_seconds=ttl_seconds,
    )
    return (
        jsonify(
            {
                "plan_id": reference.plan_id,
                "expires_at": clone_plan.iso_timestamp(reference.expires_at),
                **_clone_plan_payload(source),
            }
        ),
        201,
    )


@app.route("/compute/api/clone-plans/<plan_id>", methods=["GET"])
@login_required
def get_clone_plan(plan_id: str):
    """Resolve one owner-scoped clone plan against the current Task contract."""
    if blocked := _reject_guest():
        return blocked
    reference = _clone_plan_store().get(plan_id, user_id=int(g.current_user["id"]))
    if reference is None:
        return (
            jsonify(
                {
                    "error": "This clone plan has expired or is unavailable",
                    "details": [{"code": "clone_plan_unavailable", "message": "Open Clone & Reuse again."}],
                }
            ),
            404,
        )
    source = _cloneable_source(reference.source_task_id)
    if source is None:
        return (
            jsonify(
                {
                    "error": "The source Task is no longer available",
                    "details": [{"code": "clone_source_unavailable", "message": "Open Clone & Reuse again."}],
                }
            ),
            404,
        )
    return (
        jsonify(
            {
                "plan_id": reference.plan_id,
                "expires_at": clone_plan.iso_timestamp(reference.expires_at),
                **_clone_plan_payload(source),
            }
        ),
        200,
    )


@app.route("/compute/api/clone-plans/<plan_id>/authoring/<capability_id>", methods=["GET"])
@login_required
def get_clone_authoring(plan_id: str, capability_id: str):
    """Resolve one plan's recorded builder state for its owner.

    The plan reference is the entitlement: it is owner-scoped and expires, and
    the source Task is re-read here so deletion or a visibility change between
    the plan and this read is observed.  Only the bounded native state and
    dependency metadata travel; acceptance and execution still use the
    re-materialized bytes.
    """
    if blocked := _reject_guest():
        return blocked
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", capability_id or ""):
        abort(404)
    reference = _clone_plan_store().get(plan_id, user_id=int(g.current_user["id"]))
    if reference is None:
        return (
            jsonify(
                {
                    "error": "This clone plan has expired or is unavailable",
                    "details": [{"code": "clone_plan_unavailable", "message": "Open Clone & Reuse again."}],
                }
            ),
            404,
        )
    source = _cloneable_source(reference.source_task_id)
    if source is None:
        return (
            jsonify(
                {
                    "error": "The source Task is no longer available",
                    "details": [{"code": "clone_source_unavailable", "message": "Open Clone & Reuse again."}],
                }
            ),
            404,
        )
    plan = _clone_plan_payload(source)
    entry = next((item for item in plan["authoring"] if item["capability_id"] == capability_id), None)
    if entry is None:
        return (
            jsonify(
                {
                    "error": "This Task recorded no authoring state for that builder",
                    "details": [{"code": "authoring_state_missing", "message": "Use ordinary upload instead."}],
                }
            ),
            404,
        )
    if not entry["compatible"] or not entry["state_available"]:
        return (
            jsonify(
                {
                    "error": "The recorded builder state is not compatible with the current Task",
                    "details": [
                        {
                            "code": entry["reason"] or "authoring_incompatible",
                            "message": "Re-author the input or upload a prepared file.",
                        }
                    ],
                }
            ),
            409,
        )
    recorded = clone_plan.recorded_authoring(source, capability_id)
    if recorded is None:
        return (
            jsonify(
                {
                    "error": "The recorded builder state is unavailable",
                    "details": [{"code": "authoring_state_missing", "message": "Use ordinary upload instead."}],
                }
            ),
            404,
        )
    response = jsonify(
        {
            "capability_id": capability_id,
            "builder": entry["builder"],
            "target": entry["target"],
            "builder_version": entry["builder_version"],
            "state_schema_version": entry["state_schema_version"],
            "revision": entry["revision"],
            "state": recorded["state"],
            "dependencies": entry["dependencies"],
            "outputs": entry["outputs"],
        }
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/compute/api/auth/admin/placement/explain/<task_type>", methods=["GET"])
@login_required
def admin_explain_placement(task_type: str):
    """Where every stage of a task would be placed, and why, without submitting.

    Read-only and bounded: the projection reuses the canonical planning path, so
    it can never describe a different request than the one a submission would
    make, and an impossible placement is reported as its bounded reason.
    """
    if _blocked := require_admin():
        return _blocked
    try:
        tt, runner = _get_task_type(task_type)
    except KeyError:
        return jsonify({"error": f"Unknown task type: {task_type!r}"}), 404
    manage_db = current_app.config.get("manage_db")
    if manage_db is None:
        return jsonify({"error": "Configuration database not available"}), 500
    return jsonify(explain_placement(manage_db, tt, runner)), 200


@app.route("/compute/dashboard", methods=["GET"])
@login_required
def task_dashboard():
    return _serve_frontend_entry(private=True)


def _serve_frontend_entry(*, private: bool = False, status: int = 200):
    """Serve the built frontend shell without injecting request or domain state."""
    app_root = os.path.join(current_app.static_folder or "", "app")
    if not os.path.isfile(os.path.join(app_root, "index.html")):
        logging.error("Frontend build entry is unavailable")
        abort(503)
    response = send_from_directory(app_root, "index.html", conditional=True)
    response.status_code = status
    response.headers["Cache-Control"] = "private, no-store" if private else "no-cache"
    return response


# Every Administration destination the frontend shell navigates to is served
# from the one declaration the page-route parity contract reads, immediately
# beside the frontend-shell server it renders.
register_admin_pages(app, _serve_frontend_entry)

# Likewise the user's own Account sections: each direct destination the shell
# links to is a page the server serves at the Account's own auth boundary.
register_account_pages(app, _serve_frontend_entry)


@app.route("/compute/api/version", methods=["GET"])
@login_required
def version_api():
    """Return this deployment's immutable build identity and bounded changelog.

    Ordinary signed-in users and administrators read the same non-sensitive
    projection. The response is private to the reader and never cached, and it
    carries no host path, credential or environment value.
    """
    response = jsonify(build_version_info())
    response.headers["Cache-Control"] = "private, no-store"
    return response, 200


_MAX_LEGAL_DOCUMENT_BYTES = 64 * 1024
# Operator-editable, repository-owned notice source. Deployments edit the file in
# their checkout; it is never frontend source and never a database row.
_SYSTEM_NOTICES_SOURCE = Path(__file__).with_name("legal") / "SYSTEM_NOTICES.md"


@app.route("/compute/api/legal/terms", methods=["GET"])
def legal_terms():
    """Return the canonical bounded Terms of Service Markdown resource."""
    source = Path(__file__).with_name("legal") / "TERMS_OF_SERVICE.md"
    content = source.read_bytes()
    if len(content) > _MAX_LEGAL_DOCUMENT_BYTES:
        logging.error("Terms of Service exceeds the %d-byte API limit", _MAX_LEGAL_DOCUMENT_BYTES)
        return jsonify({"error": "Terms of Service is unavailable"}), 503
    response = jsonify(
        {
            "document": "terms",
            "version": f"sha256:{hashlib.sha256(content).hexdigest()}",
            "markdown": content.decode("utf-8"),
        }
    )
    response.headers["Cache-Control"] = "public, max-age=300"
    return response, 200


@app.route("/compute/api/system/notices", methods=["GET"])
def system_notices():
    """Return the operator-configured long-form system notice resource.

    The notice text is repository-owned and content-addressed, never frontend
    source. Clients render the Markdown as text and decide locally whether to
    hide it by notice identity.
    """
    source = _SYSTEM_NOTICES_SOURCE
    content = source.read_bytes()
    if len(content) > _MAX_LEGAL_DOCUMENT_BYTES:
        logging.error("System notices exceed the %d-byte API limit", _MAX_LEGAL_DOCUMENT_BYTES)
        return jsonify({"error": "System notices are unavailable"}), 503
    markdown = content.decode("utf-8")
    if not _has_notice_content(markdown):
        return jsonify({"notices": []}), 200
    response = jsonify(
        {
            "notices": [
                {
                    "id": f"operator-notice-{hashlib.sha256(content).hexdigest()[:12]}",
                    "level": "info",
                    "title": "Operator notice",
                    "body": markdown,
                }
            ]
        }
    )
    response.headers["Cache-Control"] = "public, max-age=300"
    return response, 200


def _has_notice_content(markdown):
    """A notice source with no prose (blank and/or HTML-comment only) publishes nothing."""
    without_comments = re.sub(r"<!--.*?-->", "", markdown, flags=re.DOTALL)
    return bool(without_comments.strip())


@app.route("/compute/results/<md5sum>", methods=["GET"])
@optional_user
def task_results_page(md5sum):
    """Serve the inert frontend shell after preserving task concealment."""
    normalized = _normalize_task_id(md5sum)
    if normalized is None:
        abort(404)
    task = task_store.get_task(normalized)
    if task is None:
        abort(404)
    if not _task_access_allowed(task):
        return _task_not_found(normalized, as_page=True)
    return _serve_frontend_entry()


@app.route("/compute/api/tasks/<md5sum>/input", methods=["GET"])
@login_required
def task_input_file(md5sum):
    """Stream a task's typed structure input for dashboard previews.

    The path comes from the immutable server-owned input snapshot; access is
    restricted to full-result readers.
    """
    normalized = _normalize_task_id(md5sum)
    if normalized is None:
        abort(404)
    task = task_store.get_task(normalized)
    if task is None:
        abort(404)
    if not _task_full_results_allowed(task):
        return _task_not_found(normalized)
    structure = _task_structure_input(task)
    file_path = str(structure.get("snapshot_path") or "") if structure else ""
    if not file_path or not os.path.isfile(file_path):
        return jsonify({"error": "Input file not found"}), 404
    # The row is server-written, but containment is cheap insurance: serve
    # only files that live inside one of the server-owned folders.
    if not (
        _path_is_within(app.config["UPLOAD_FOLDER"], file_path)
        or _path_is_within(app.config["WORKSPACE_FOLDER"], file_path)
        or _path_is_within(app.config["RESULTS_FOLDER"], file_path)
    ):
        return jsonify({"error": "Input file not found"}), 404
    return send_from_directory(
        os.path.dirname(file_path) or ".",
        os.path.basename(file_path),
        mimetype=media_type_for_path(str(structure.get("relative_path") or "")),
        conditional=True,
    )


def _soft_delete_task(md5sum: str, task: dict[str, Any]) -> bool:
    """Claim, delete, complete — or resume a claim a previous request left.

    The status write is the claim and it happens first, so a crash (or a
    failed write) leaves a ``deleting:*`` row instead of an intact artifact
    tree whose row still reads ``finished``.  That claim is therefore durable
    and retryable: a repeated request resumes it rather than refusing forever,
    and a Task whose artifacts are already gone succeeds without a write.
    """
    status = task_state.normalize(task["status"])
    if status in task_state.DISPOSED:
        return True
    if status in task_state.DISPOSAL_CLAIMS:
        claim_status = status
    else:
        disposal = task_state.disposal(status)
        if disposal is None:
            return False
        claim_status = disposal.claim
        if not task_store.claim_task_cleanup(
            md5sum,
            expected_status=status,
            expected_finished_at=task.get("finished_at"),
            claim_status=claim_status,
        ):
            return False
        if task_state.is_active(status):
            _revoke_celery_task(task)

    # A Task that never started holds entitlement it will never consume, so its
    # admission hold is released with the deletion.  Idempotent: a Task whose
    # allocation already started consumed its hold at allocation time.
    task_store.release_reservation(
        task_id=md5sum, reason_code=ReservationReason.TASK_DELETED.value, at=time.time()
    )

    # Durable data is deleted as a transaction, not by ``rm -rf, then mark``:
    # the request is persisted first, then the removal is claimed, and only a
    # completed removal releases the quota that was charged for these bytes.  A
    # crash mid-way leaves a resumable row, so a partial purge never creates
    # phantom free quota.
    resource_lifecycle.request_data_deletion(
        task_store,
        task,
        actor_user_id=int(g.current_user["id"]),
    )
    # A failure here propagates: the row is still in its ``deleting:*`` claim,
    # which is exactly what maintenance resumes, so the request keeps its 500
    # contract and leaves a resumable cleanup rather than an intact tree whose
    # row still reads ``finished``.
    if not resource_lifecycle.ensure_task_purged(
        task_store,
        task,
        remove_artifacts=_delete_task_artifacts,
    ):
        logging.warning("Data purge for task %s did not complete; it will be retried", md5sum)
        return False
    if not task_store.settle_disposal_claim(
        md5sum,
        claim_status=claim_status,
        at=time.time(),
    ):
        # Another finisher (a concurrent request or the maintenance pass) may
        # have settled the same claim first; that is the outcome this request
        # asked for, not a failure of it.
        current = task_store.get_task(md5sum) or {}
        if task_state.normalize(current.get("status")) in task_state.DISPOSED:
            return True
        logging.warning("Delete claim changed before completion for task %s", md5sum)
        return False
    return True


@app.route("/compute/api/delete/<md5sum>", methods=["DELETE"])
@login_required
def delete_task(md5sum):
    if _blocked := require_bearer_auth():
        return _blocked
    if _blocked := _reject_guest():
        return _blocked
    if CONFIG.demo_mode:
        return _demo_read_only("it does not delete Tasks.")
    md5sum = _normalize_task_id(md5sum)
    if md5sum is None:
        return jsonify({"status": "bad_request", "message": "Invalid task id"}), 400
    task = task_store.get_task(md5sum)
    if not task:
        return jsonify({"status": "not_found", "md5sum": md5sum}), 404
    if not _task_mutation_allowed(task):
        return _task_not_found(md5sum)

    if not _soft_delete_task(md5sum, task):
        return jsonify({"error": "Task cleanup is already in progress", "md5sum": md5sum}), 409
    return jsonify({"status": "deleted", "md5sum": md5sum}), 200


@app.route("/compute/api/delete", methods=["POST"])
@login_required
def delete_tasks_batch():  # skipcq: PY-R1000 -- per-task authorization and outcome accounting are intentionally atomic.
    if _blocked := require_bearer_auth():
        return _blocked
    if _blocked := _reject_guest():
        return _blocked
    if CONFIG.demo_mode:
        return _demo_read_only("it does not delete Tasks.")
    payload = request.get_json(silent=True) or {}
    md5sums = payload.get("md5sums")
    if not isinstance(md5sums, list):
        return jsonify({"error": "md5sums must be a JSON list"}), 400
    # Each element runs a synchronous artifact rmtree in this request, so the
    # batch is bounded like every other caller-supplied collection.
    if len(md5sums) > _MAX_BATCH_DELETE_TASKS:
        return jsonify({"error": f"md5sums must contain at most {_MAX_BATCH_DELETE_TASKS} task ids"}), 400

    deleted: list[str] = []
    not_found: list[str] = []
    ignored: list[str] = []
    seen: set[str] = set()

    for raw_md5 in md5sums:
        raw_md5_text = str(raw_md5).strip()
        md5sum = _normalize_task_id(raw_md5_text)
        if md5sum is None:
            if raw_md5_text:
                ignored.append(raw_md5_text)
            continue
        if md5sum in seen:
            continue
        seen.add(md5sum)

        task = task_store.get_task(md5sum)
        if not task:
            not_found.append(md5sum)
            continue
        if not _task_mutation_allowed(task):
            # A foreign id is reported as missing, not denied, or the outcome
            # list would confirm which task ids exist for another tenant.
            logging.warning("Batch delete denied for task %s by user %s", md5sum, g.current_user["id"])
            not_found.append(md5sum)
            continue

        if _soft_delete_task(md5sum, task):
            deleted.append(md5sum)
        else:
            ignored.append(md5sum)

    return (
        jsonify(
            {
                "status": "ok",
                "deleted": deleted,
                "not_found": not_found,
                "ignored": ignored,
            }
        ),
        200,
    )


# ---------------------------------------------------------------------------
# Auth API routes
# ---------------------------------------------------------------------------


def _email_configured() -> bool:
    """Return True if email sending is configured (Resend or SMTP)."""
    return bool(_env_str("RESEND_API_KEY", "") or _env_str("SMTP_HOST", ""))


def _allowed_email_domains() -> set[str]:
    """Return the set of allowed email domains from ``ALLOWED_EMAIL_DOMAINS``.

    Empty set means all domains are allowed.
    """
    raw = _env_str("ALLOWED_EMAIL_DOMAINS", "")
    if not raw.strip():
        return set()
    return {d.strip().lower() for d in raw.split(",") if d.strip()}


def _get_user_db() -> UserDatabase:
    return current_app.config["user_db"]  # type: ignore[no-any-return]


def _get_operator_service():
    service = current_app.config.get("operator_service")
    if service is None:
        abort(503, description="Operator control plane is unavailable")
    return service


def _runner_family_or_404(runner_family: str):
    """Reject a path family that cannot name a canonical Runner before any lookup.

    The registry is the single source of family identity, but a value that is not
    even the *shape* of an identifier (a path, a shell fragment, an oversized
    string) is a not-found resource rather than something to resolve.
    """
    from revocompute.operator_actions import runner_family_is_resolvable

    if not runner_family_is_resolvable(runner_family):
        return None
    return runner_family


def _operator_error(exc: Exception) -> tuple[Any, int]:
    """Map a typed control-plane rejection to a stable, non-leaking HTTP response.

    The messages are the operator-facing ones the control core already produces;
    an internal failure yields a generic 500 rather than a stack detail.
    """
    from revocompute.operator_executor import ExecutorUnavailable, UnsupportedOperation
    from revocompute.operator_jobs import OperatorConflictError
    from revocompute.operator_plan import StalePlanError
    from revocompute.operator_service import OperatorNotFound
    from revocompute.operator_actions import OperatorActionError

    if isinstance(exc, (OperatorNotFound, KeyError)):
        return jsonify({"error": str(exc) or "Not found"}), 404
    if isinstance(exc, StalePlanError):
        # 409, not 400: the client's request was well-formed but the world moved.
        return jsonify({"error": "State changed; review the new plan", "code": "stale_plan"}), 409
    if isinstance(exc, OperatorConflictError):
        return jsonify({"error": str(exc), "code": "operation_in_progress"}), 409
    if isinstance(exc, ExecutorUnavailable):
        # A bare "unavailable" is not actionable: the message names the missing
        # artifact by role so an operator can correct it without the server
        # leaking absolute host paths.
        return jsonify({"error": str(exc) or "Operator executor unavailable", "code": "executor_unavailable"}), 503
    if isinstance(exc, (UnsupportedOperation, OperatorActionError)):
        return jsonify({"error": str(exc)}), 400
    from revocompute.operator_jobs import OperatorJobError
    from revocompute.operator_service import OperatorServiceError

    if isinstance(exc, (OperatorJobError, OperatorServiceError, ValueError)):
        return jsonify({"error": str(exc)}), 409
    return jsonify({"error": "Operator operation failed"}), 500


@app.route("/compute/api/auth/admin/runners", methods=["GET"])
@login_required
def admin_runner_fleet():
    """The fleet readiness list: readiness, capacity, access, and in-flight jobs."""
    if _blocked := require_admin():
        return _blocked
    service = _get_operator_service()
    return jsonify(service.fleet(int(g.current_user["id"]))), 200


@app.route("/compute/api/auth/admin/runners/<runner_family>", methods=["GET"])
@login_required
def admin_runner_detail(runner_family: str):
    """One family's evidence lanes and the actions its current state permits."""
    if _blocked := require_admin():
        return _blocked
    if _runner_family_or_404(runner_family) is None:
        return jsonify({"error": "Unknown or disabled Runner family"}), 404
    service = _get_operator_service()
    try:
        return jsonify(service.detail(runner_family, int(g.current_user["id"]))), 200
    except Exception as exc:  # noqa: BLE001 - mapped to a typed status
        return _operator_error(exc)


@app.route("/compute/api/auth/admin/runners/<runner_family>/plan", methods=["POST"])
@login_required
def admin_runner_plan(runner_family: str):
    """Produce the content-addressed plan for one typed action; changes nothing."""
    if _blocked := require_admin():
        return _blocked
    if _blocked := require_bearer_auth():
        return _blocked
    if _runner_family_or_404(runner_family) is None:
        return jsonify({"error": "Unknown or disabled Runner family"}), 404
    request_model = _parse_body(OperatorPlanRequest)
    if isinstance(request_model, tuple):
        return request_model
    service = _get_operator_service()
    try:
        plan = service.plan(request_model.action, runner_family)
    except Exception as exc:  # noqa: BLE001 - mapped to a typed status
        return _operator_error(exc)
    return jsonify(plan.as_dict()), 200


@app.route("/compute/api/auth/admin/runners/<runner_family>/actions", methods=["POST"])
@login_required
@rate_limit(max_requests=30, window_seconds=300)
def admin_runner_action(runner_family: str):
    """Execute a planned typed action; the plan digest binds it to its evidence."""
    if _blocked := require_admin():
        return _blocked
    if _blocked := require_bearer_auth():
        return _blocked
    if _runner_family_or_404(runner_family) is None:
        return jsonify({"error": "Unknown or disabled Runner family"}), 404
    request_model = _parse_body(OperatorJobRequest)
    if isinstance(request_model, tuple):
        return request_model
    user = g.current_user
    service = _get_operator_service()
    try:
        outcome = service.submit(
            request_model.action,
            runner_family,
            plan_digest=request_model.plan_digest,
            actor_user_id=int(user["id"]),
            actor_username=str(user.get("username") or user["id"]),
            idempotency_key=request_model.idempotency_key,
        )
    except Exception as exc:  # noqa: BLE001 - mapped to a typed status
        return _operator_error(exc)
    status = 200 if not outcome.created else 202
    return jsonify({"job": outcome.job, "plan": outcome.plan.as_dict(), "accepted": outcome.created}), status


@app.route("/compute/api/auth/admin/runners/<runner_family>/history", methods=["GET"])
@login_required
def admin_runner_history(runner_family: str):
    """Bounded append-only operator history for one family, newest first."""
    if _blocked := require_admin():
        return _blocked
    if _runner_family_or_404(runner_family) is None:
        return jsonify({"error": "Unknown or disabled Runner family"}), 404
    service = _get_operator_service()
    limit = min(max(int(request.args.get("limit", 50)), 1), 200)
    return jsonify({"history": service.history(runner_family, limit=limit)}), 200


@app.route("/compute/api/auth/admin/operator/jobs", methods=["GET"])
@login_required
def admin_operator_jobs():
    """Recent Operator Jobs, filterable by family and status."""
    if _blocked := require_admin():
        return _blocked
    service = _get_operator_service()
    limit = min(max(int(request.args.get("limit", 50)), 1), 200)
    family = request.args.get("runner_family") or None
    return jsonify({"jobs": service.jobs(runner_family=family, limit=limit)}), 200


@app.route("/compute/api/auth/admin/operator/jobs/<job_id>", methods=["GET"])
@login_required
def admin_operator_job(job_id: str):
    """One Operator Job's status, stage, bounded log, and structured effect."""
    if _blocked := require_admin():
        return _blocked
    service = _get_operator_service()
    try:
        return jsonify(service.job(job_id)), 200
    except Exception as exc:  # noqa: BLE001 - mapped to a typed status
        return _operator_error(exc)


@app.route("/compute/api/auth/admin/operator/jobs/<job_id>/cancel", methods=["POST"])
@login_required
@rate_limit(max_requests=30, window_seconds=300)
def admin_operator_job_cancel(job_id: str):
    """Request cancellation of a job the calling operator owns."""
    if _blocked := require_admin():
        return _blocked
    if _blocked := require_bearer_auth():
        return _blocked
    service = _get_operator_service()
    try:
        return jsonify(service.cancel(job_id, actor_user_id=int(g.current_user["id"]))), 200
    except Exception as exc:  # noqa: BLE001 - mapped to a typed status
        return _operator_error(exc)


def _project_gpu_authorization(user_id: int) -> None:
    """Publish current auth truth to the worker-readable compute database."""
    db = _get_user_db()
    user = db.get_user(user_id)
    now = time.time()
    entitlements: dict[str, float | None] = {}
    if user is not None:
        # The projection is the union of active grants: any indefinite grant
        # wins, otherwise the longest still-valid expiry.  Grants arrive
        # newest-first, so a plain overwrite could keep an older, shorter
        # expiry and deny access while a later grant is still valid.
        entitlements = project_effective_entitlements(
            db.list_entitlement_grants(user_id), now=now
        )
    account_enabled = bool(
        user
        and not user.get("deleted")
        and user.get("email_verified")
        and user.get("registration_status") == "approved"
        and user.get("user_status") == "active"
    )
    task_store.project_gpu_authorization(
        user_id,
        account_enabled=account_enabled,
        allow_gpu_use=bool(user and user.get("allow_gpu_use")),
        entitlements=entitlements,
        updated_at=now,
    )


def require_admin():
    """Return 403 unless the current user has the canonical admin role."""
    if _blocked := require_web_login():
        return _blocked
    if g.current_user.get("role") != "admin":
        return jsonify({"error": "Admin access required"}), 403
    return None


# ---------------------------------------------------------------------------
# Administration read model
# ---------------------------------------------------------------------------
#
# Four bounded reads over facts the system already owns: Tasks and their recorded
# placement, per-subject resource position, platform integrity, and Admin
# activity.  They add no state and derive no second answer — every field comes
# from the canonical store that owns it, and a fact nobody measured is reported
# unknown rather than as zero.  ``admin_reports`` owns the projection; these
# handlers own only the authorization boundary and the bounded request parsing.


def _admin_reports_context() -> dict[str, Any]:
    """The canonical reads the report facade composes, resolved from the app.

    Operator history and the deployment host view are optional by design: a
    deployment that has no control plane supplies neither, and the report then
    says the source was "not evaluated" instead of reporting an empty fleet or an
    empty history as fact.
    """
    service = current_app.config.get("operator_service")
    context: dict[str, Any] = {"task_store": task_store}
    if service is not None:
        context["operator_jobs"] = service.store
        context["host"] = service.host
        context["database"] = service.database
    return context


def _bounded_query_limit() -> int:
    """The requested page size, clamped to the ceiling; a malformed size is refused."""
    return admin_reports.parse_limit(request.args.get("limit"))


@app.route("/compute/api/auth/admin/reports/tasks", methods=["GET"])
@login_required
def admin_report_tasks():
    """Active, queued, running, and recently finished Tasks, with placement."""
    if _blocked := require_admin():
        return _blocked
    context = _admin_reports_context()
    try:
        limit = _bounded_query_limit()
    except admin_reports.AdminReportError as exc:
        return jsonify({"error": str(exc)}), 400
    statuses = [value for value in request.args.get("status", "").split(",") if value.strip()]
    task_types = [value for value in request.args.get("task_type", "").split(",") if value.strip()]
    return jsonify(
        admin_reports.task_operations(
            context["task_store"],
            limit=limit,
            statuses=statuses or None,
            task_types=task_types or None,
        )
    )


@app.route("/compute/api/auth/admin/reports/resources", methods=["GET"])
@login_required
def admin_report_resources():
    """Per-subject CPU/GPU facts, quota pressure, and durable storage ownership."""
    if _blocked := require_admin():
        return _blocked
    context = _admin_reports_context()
    try:
        limit = _bounded_query_limit()
    except admin_reports.AdminReportError as exc:
        return jsonify({"error": str(exc)}), 400
    subject = request.args.get("subject")
    if subject is not None and not str(subject).isdigit():
        return jsonify({"error": "subject must be a numeric user id"}), 400
    try:
        report = admin_reports.resource_operations(
            context["task_store"],
            int(subject) if subject is not None else None,
            limit=limit,
        )
    except ResourceValidationError as exc:
        # The report is a projection of canonical reads, so a stored policy none of
        # them can interpret makes it unanswerable: the same bounded refusal the
        # other read surfaces give, rather than a traceback.
        return _typed_resource_refusal(exc)
    except (rloan.AccountingOverflow, SQLAlchemyError) as exc:
        # The drill-in reads the same ledger window the account does; a ledger
        # that cannot publish a truthful number is refused the same way here.
        return _ledger_read_refusal(exc)
    return jsonify(report)


@app.route("/compute/api/auth/admin/reports/integrity", methods=["GET"])
@login_required
def admin_report_integrity():
    """Platform integrity: detected drift, unresolved evidence, readiness, jobs.

    Detection and navigation only.  There is deliberately no aggregate health
    score, because a single number would turn an unknown source, an unrepairable
    drift, and a stale readiness verdict into one figure that is no longer an
    operator's next step.
    """
    if _blocked := require_admin():
        return _blocked
    context = _admin_reports_context()
    try:
        limit = _bounded_query_limit()
    except admin_reports.AdminReportError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(
        admin_reports.platform_integrity(
            context["task_store"],
            host=context.get("host"),
            database=context.get("database"),
            operator_jobs=context.get("operator_jobs"),
            limit=limit,
        )
    )


@app.route("/compute/api/auth/admin/reports/activity", methods=["GET"])
@login_required
def admin_report_activity():
    """Bounded Admin/operator audit activity: policy mutations and Operator Jobs."""
    if _blocked := require_admin():
        return _blocked
    context = _admin_reports_context()
    try:
        limit = _bounded_query_limit()
        since = admin_reports.parse_since(request.args.get("since"))
    except admin_reports.AdminReportError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(
        admin_reports.admin_activity(
            context["task_store"],
            limit=limit,
            since=since,
            operator_jobs=context.get("operator_jobs"),
        )
    )


def _audit_runner_access(
    db, user_id: int, policy_id: str, outcome: str, reason_code: str, tt=None, *, runtime_family: str | None = None
) -> None:
    """Persist bounded access evidence without changing the admission decision."""
    try:
        metadata = _request_metadata()
        db.record_runner_access_event(
            user_id,
            policy_id,
            outcome,
            reason_code,
            task_type=getattr(tt, "name", ""),
            runtime_family=runtime_family or getattr(getattr(tt, "runtime", None), "name", ""),
            ip_address=metadata.get("ip"),
            user_agent=metadata.get("user_agent"),
            auth_method=g.get("auth_method"),
        )
    except Exception:
        logging.exception("Failed to persist Runner access audit event %s for policy %s", outcome, policy_id)


_ADMIN_LOG_FILES = {
    "gunicorn-access": "gunicorn-access.log",
    "gunicorn-error": "gunicorn-error.log",
    "celery-worker": "celery-worker.log",
    "operational-events": "operational-events.log",
    "maintenance": "maintenance.log",
}
_ADMIN_LOG_TAIL_DEFAULT_BYTES = 1_000_000
_ADMIN_LOG_TAIL_MAX_BYTES = 4_000_000
_ADMIN_LOG_ARCHIVE_PATTERN = re.compile(
    rf"(?:{'|'.join(re.escape(name) for name in _ADMIN_LOG_FILES.values())})" r"\.\d{8}T\d{12}Z\.zip"
)


def _admin_log_archive_path(archive_name: str) -> Path | None:
    """Resolve one managed rotated-log ZIP without allowing arbitrary paths."""
    if _ADMIN_LOG_ARCHIVE_PATTERN.fullmatch(archive_name) is None:
        return None
    log_dir = os.environ.get("LOG_DIR", "").strip()
    if not log_dir:
        return None
    archive_path = Path(log_dir).resolve() / archive_name
    if archive_path.is_symlink() or not archive_path.is_file():
        return None
    return archive_path


@app.route("/compute/api/auth/admin/logs/archives", methods=["GET"])
@login_required
def admin_log_archives():
    """List managed rotated-log ZIPs grouped by active log."""
    if _blocked := require_admin():
        return _blocked
    log_dir = os.environ.get("LOG_DIR", "").strip()
    if not log_dir:
        return jsonify({"error": "LOG_DIR is not configured"}), 503

    directory = Path(log_dir).resolve()
    groups = []
    for log_name, filename in _ADMIN_LOG_FILES.items():
        archives = []
        for archive in directory.glob(f"{filename}.*.zip"):
            if (
                _ADMIN_LOG_ARCHIVE_PATTERN.fullmatch(archive.name) is None
                or archive.is_symlink()
                or not archive.is_file()
            ):
                continue
            try:
                stat = archive.stat()
            except OSError:
                continue
            archives.append(
                {
                    "filename": archive.name,
                    "size": stat.st_size,
                    "modified_at": stat.st_mtime,
                }
            )
        archives.sort(key=lambda item: (item["modified_at"], item["filename"]), reverse=True)
        groups.append(
            {
                "id": log_name,
                "filename": filename,
                "archives": archives,
            }
        )
    return jsonify({"logs": groups})


@app.route(
    "/compute/api/auth/admin/logs/archives/<archive_name>",
    methods=["GET"],
)
@login_required
def admin_download_log_archive(archive_name: str):
    """Download one managed rotated-log ZIP."""
    if _blocked := require_admin():
        return _blocked
    archive_path = _admin_log_archive_path(archive_name)
    if archive_path is None:
        return jsonify({"error": "Log archive is not available"}), 404
    response = send_from_directory(
        archive_path.parent,
        archive_path.name,
        as_attachment=True,
        download_name=archive_path.name,
        mimetype="application/zip",
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/compute/api/auth/admin/logs/<log_name>", methods=["GET"])
@login_required
def admin_stream_log(log_name: str):
    """Stream a bounded tail of one fixed, unrotated server log to an administrator."""
    if _blocked := require_admin():
        return _blocked
    filename = _ADMIN_LOG_FILES.get(log_name)
    if filename is None:
        return jsonify({"error": "Unknown log"}), 404

    log_dir = os.environ.get("LOG_DIR", "").strip()
    if not log_dir:
        return jsonify({"error": "LOG_DIR is not configured"}), 503
    log_path = Path(log_dir).resolve() / filename
    if log_path.is_symlink() or not log_path.is_file():
        return jsonify({"error": "Log is not available"}), 404
    try:
        tail_bytes = int(request.args.get("tail_bytes", _ADMIN_LOG_TAIL_DEFAULT_BYTES))
    except (TypeError, ValueError):
        return jsonify({"error": "tail_bytes must be an integer"}), 400
    if tail_bytes < 1 or tail_bytes > _ADMIN_LOG_TAIL_MAX_BYTES:
        return jsonify({"error": f"tail_bytes must be between 1 and {_ADMIN_LOG_TAIL_MAX_BYTES}"}), 400
    handle = None
    try:
        handle = log_path.open("rb")
        size = os.fstat(handle.fileno()).st_size
        offset = max(0, size - tail_bytes)
        handle.seek(offset)
    except OSError:
        if handle is not None:
            handle.close()
        return jsonify({"error": "Log is not available"}), 404

    def stream():
        remaining = min(size, tail_bytes)
        with handle:
            while remaining and (chunk := handle.read(min(64 * 1024, remaining))):
                remaining -= len(chunk)
                yield chunk

    return Response(
        stream(),
        mimetype="text/plain",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'inline; filename="{filename}"',
            "X-Accel-Buffering": "no",
            "X-Log-Truncated": "true" if offset else "false",
        },
    )


def _reject_guest():
    """Return 403 if the current user is the publicly shared guest account."""
    if g.get("current_user") and g.current_user.get("role") == "guest":
        return jsonify({"error": "Guest accounts cannot perform this action"}), 403
    return None


def _parse_body(model_cls: type):
    """Validate request JSON against *model_cls*.  Returns the model instance
    or a ``(json_response, status_code)`` error tuple."""
    try:
        return model_cls.model_validate(request.get_json(silent=True) or {})
    except ValidationError as e:
        return jsonify({"error": e.errors()[0]["msg"]}), 400


@app.route("/compute/api/auth/login", methods=["POST"])
@rate_limit(max_requests=5, window_seconds=60)
def auth_login():
    """Exchange username+password for a Bearer token.

    Accepts a ``username`` field that may be either a username or an email
    address — admin-created users may only know their email.
    """
    req = _parse_body(LoginRequest)
    if isinstance(req, tuple):
        return req

    db = _get_user_db()
    if "@" in req.login_id:
        user = db.get_user_by_email(req.login_id)  # already normalised by schema
    else:
        user = db.get_user_by_username(req.login_id)
    # Constant-time: always run check_password_hash so response latency does
    # not reveal whether the username exists (timing side-channel defence).
    pwd_ok = check_password_hash(
        user["password_hash"] if user is not None else _DUMMY_PASSWORD_HASH,
        req.password,
    )
    if user is None or not pwd_ok:
        return jsonify({"error": "Invalid username or password"}), 401

    if blocked := _is_account_blocked(user):
        return jsonify({"error": blocked}), 403

    token = generate_token(user["id"], user.get("token_version", 0))
    response = jsonify({"token": token, "username": user["username"]})
    response.set_cookie(
        "auth_token",
        token,
        path="/",
        httponly=True,
        samesite="Lax",
        secure=request.is_secure or current_app.config.get("AUTH_COOKIE_SECURE", False),
    )
    return response


@app.route("/compute/api/auth/forgot-password", methods=["POST"])
@rate_limit(max_requests=3, window_seconds=3600)
def auth_forgot_password():
    """Send a password-reset link to the given email address."""
    if not _email_configured():
        return jsonify({"error": "Password reset requires email service to be configured"}), 503

    req = _parse_body(ForgotPasswordRequest)
    if isinstance(req, tuple):
        return req
    email = req.email

    if not email or "@" not in email:
        # Don't leak whether the email is registered
        return jsonify({"message": "If that email is registered, a reset link has been sent."}), 200

    db = _get_user_db()
    send_password_reset_email(email, db)
    return jsonify({"message": "If that email is registered, a reset link has been sent."}), 200


@app.route("/compute/reset_password", methods=["GET"])
def auth_reset_password_page():
    """Serve the inert frontend entry; the reset API owns token authority."""
    return _serve_frontend_entry()


@app.route("/compute/api/auth/reset-password", methods=["POST"])
@rate_limit(max_requests=10, window_seconds=3600)
def auth_reset_password():
    """Set a new password using a password-reset token."""
    req = _parse_body(ResetPasswordRequest)
    if isinstance(req, tuple):
        return req

    db = _get_user_db()
    user_id = validate_reset_token(req.token, db)
    if user_id is None:
        return jsonify({"error": "Invalid or expired reset token"}), 400

    db.update_user(user_id, password_hash=generate_password_hash(req.password))
    logging.info("User %d reset their password", user_id)
    return jsonify({"message": "Password updated - you can now log in."}), 200


@app.route("/compute/api/auth/logout", methods=["POST"])
@optional_user
def auth_logout():
    """Clear the auth cookie for the caller.

    The credential contract for this operation is the ``logout`` description in
    ``revocompute/static/openapi.json``; this handler must not restate it.
    """
    user = g.get("current_user")
    blocked = None
    if user is not None:
        # The session bump belongs to a web login: a long-lived API key must
        # not invalidate sessions, and cookie-only requests keep the CSRF refusal.
        blocked = require_web_login() or require_bearer_auth()
    # Expire the cookie on every path: a cookie-only request is refused the
    # token-version bump, but the browser session must still end.
    response, status = blocked if blocked else (jsonify({"status": "logged_out"}), 200)
    response.set_cookie(
        "auth_token",
        "",
        max_age=0,
        path="/",
        httponly=True,
        samesite="Lax",
        secure=request.is_secure or current_app.config.get("AUTH_COOKIE_SECURE", False),
    )
    if blocked:
        return response, status
    if user is not None:
        db = _get_user_db()
        db.increment_token_version(user["id"])
    return response


@app.route("/compute/api/auth/captcha", methods=["GET"])
def auth_captcha():
    """Return a math CAPTCHA challenge with a signed token (5-min expiry)."""
    question, token = generate_captcha()
    return jsonify({"question": question, "token": token}), 200


@app.route("/compute/api/auth/registration", methods=["GET"])
def auth_registration_capability():
    """Return the bounded server-owned self-registration capability."""
    return jsonify({"enabled": ENABLE_REGISTER, "email_available": _email_configured()}), 200


@app.route("/compute/api/auth/register", methods=["POST"])
@rate_limit(max_requests=3, window_seconds=3600)
def auth_register():
    """Register a new user account.

    Requires ``ENABLE_REGISTER=true`` AND a configured email service (Resend).
    """
    if not ENABLE_REGISTER:
        return jsonify({"error": "Registration is disabled on this server"}), 403
    if not _email_configured():
        return jsonify({"error": "Registration requires email service to be configured"}), 403

    req = _parse_body(RegisterRequest)
    if isinstance(req, tuple):
        return req

    # CAPTCHA — block bot / programmatic registration
    if not validate_captcha(req.captcha_token, req.captcha_answer):
        return jsonify({"error": "CAPTCHA validation failed. Please try again."}), 400

    # Domain allowlist
    allowed = _allowed_email_domains()
    if allowed:
        domain = req.email.partition("@")[2]
        if domain not in allowed:
            return jsonify({"error": f"Email domain @{domain} is not allowed"}), 400

    db = _get_user_db()
    if db.get_user_by_username(req.username):
        return jsonify({"error": "Username already taken"}), 409
    if db.get_user_by_email(req.email):
        return jsonify({"error": "Email address already registered"}), 409

    try:
        user = db.create_user(
            username=req.username,
            email=req.email,
            password=req.password,
            full_name=req.full_name,
            affiliation=req.affiliation,
            position=req.position,
            pi_name=req.pi_name,
            terms_agreed=req.terms_agreed,
            registration_ip=_client_ip(),
            registration_country=_client_country(),
        )
    except IntegrityError:
        return jsonify({"error": "Username or email already registered"}), 409

    sent = send_verification_email(user)
    if not sent:
        logging.warning("Email verification failed for %r; account created but not verified", req.username)

    if sent:
        message = "Registration successful — check your email to verify your account."
    else:
        message = (
            "Account created, but the verification email could not be sent. "
            + "Contact an administrator to verify your account."
        )

    return jsonify({"message": message, "username": req.username, "email_sent": sent}), 201


@app.route("/compute/api/auth/resend-verification", methods=["POST"])
@rate_limit(max_requests=10, window_seconds=3600)
def auth_resend_verification():
    """Resend the verification email for an unverified account.

    Per-email backoff: first resend is immediate, then 10×n minutes where
    *n* is the number of previous resends.
    """
    req = _parse_body(ForgotPasswordRequest)
    if isinstance(req, tuple):
        return req

    email = req.email
    if not email or "@" not in email:
        return (
            jsonify({"message": "If that email is registered and unverified, a new verification email has been sent."}),
            200,
        )

    db = _get_user_db()
    user = db.get_user_by_email(email)

    # Return a generic response for all non-actionable cases to prevent
    # account enumeration (unknown, deleted, banned, already verified).
    _generic = (
        jsonify({"message": "If that email is registered and unverified, a new verification email has been sent."}),
        200,
    )
    if user is None:
        return _generic
    if user.get("deleted") or user.get("user_status") == "banned":
        return _generic
    if user.get("email_verified"):
        return _generic

    # Per-email backoff: 10×n minutes since last resend
    count = user.get("verification_resend_count") or 0
    last_at = user.get("verification_resend_at")
    if last_at and count > 0:
        cooldown = 10 * 60 * count  # seconds
        elapsed = time.time() - last_at
        if elapsed < cooldown:
            remaining = int((cooldown - elapsed) / 60) + 1
            return jsonify({"error": f"Please wait {remaining} min before requesting another verification email"}), 429

    sent = send_verification_email(user)
    if not sent:
        return jsonify({"error": "Failed to send verification email. Contact an administrator."}), 500

    db.update_user(user["id"], verification_resend_count=count + 1, verification_resend_at=time.time())
    return jsonify({"message": "Verification email sent. Check your inbox."}), 200


@app.route("/compute/user_verify", methods=["GET"])
def auth_user_verify_page():
    """Serve the inert frontend entry; the verification API owns token authority."""
    return _serve_frontend_entry()


@app.route("/compute/api/auth/verify-email", methods=["POST"])
@rate_limit(max_requests=10, window_seconds=3600)
def auth_verify_email():
    """Verify an email address using the signed, expiring link token."""
    req = _parse_body(VerifyEmailRequest)
    if isinstance(req, tuple):
        return req

    user_id = validate_email_token(req.token)
    if user_id is None:
        return jsonify({"error": "Invalid or expired verification token"}), 400

    db = _get_user_db()
    user = db.get_user(user_id)
    if user is None:
        return jsonify({"error": "User not found"}), 404

    db.verify_email(user_id)
    if user.get("registration_status") not in {"approved", "rejected"}:
        db.update_user(user_id, registration_status="verified")
    # user_status stays "pending" — admin must approve
    return jsonify(
        {
            "message": "Email address verified.",
            "email": user["email"],
            "registration_pending": user.get("user_status") != "active",
        }
    ), 200


@app.route("/compute/api/auth/me", methods=["GET"])
@login_required
def auth_me():
    """Return the current authenticated user's profile."""
    user = g.current_user
    return (
        jsonify(
            {
                "username": user["username"],
                "email": user["email"],
                "email_verified": user["email_verified"],
                "role": user.get("role", "user"),
                "full_name": user.get("full_name"),
                "affiliation": user.get("affiliation"),
                "position": user.get("position"),
                "pi_name": user.get("pi_name"),
            }
        ),
        200,
    )


def _gpu_credit_payload(user_id: int, *, admin: bool = False) -> dict[str, Any]:
    """The one canonical projection of a subject's GPU accounting.

    Every surface that shows a balance - the account's own ``/gpu-credit``, an
    operator's per-user drill-in, and the Admin user listing's ``gpu_credit``
    field - serves this shape, because the published ``GPUCreditSummary`` names
    one unit (``credit_unit_gpu_seconds``) and these fields exactly.  A second
    builder is a second answer: the listing once stored the bare
    ``gpu_credit_summary`` dict, which carries only the ``gpu_second`` totals, so
    every reader of the published component found ``remaining_credits`` absent
    and rendered a balance of zero for accounts that held real allowances.
    """
    summary = task_store.gpu_credit_summary(user_id)
    entries = task_store.list_compute_ledger(user_id, period=summary["period"])
    history = []
    for entry in entries:
        # Zero-value admin_reset rows are durable idempotency markers, not
        # balance-affecting history.  Hide them from the user's own view while
        # keeping them in the administrative audit projection.
        if not admin and entry["kind"] == "admin_reset" and entry["quantity"] == 0:
            continue
        item = {
            "id": entry["id"],
            "period": entry["period"],
            "kind": entry["kind"],
            "gpu_seconds": entry["quantity"],
            "task_id": entry["task_id"],
            "stage_id": entry["stage_id"],
            "slurm_job_id": entry["slurm_job_id"],
            "reason": entry["reason"],
            "created_at": entry["created_at"],
        }
        if admin:
            item["actor_user_id"] = entry["actor_user_id"]
            item["reason_code"] = entry["reason_code"]
            item["evidence_source"] = entry["evidence_source"]
        history.append(item)
    return {
        **summary,
        "credit_unit_gpu_seconds": SECONDS_PER_CREDIT,
        "monthly_grant_credits": summary["monthly_grant_gpu_seconds"] / SECONDS_PER_CREDIT,
        "usage_credits": summary["usage_gpu_seconds"] / SECONDS_PER_CREDIT,
        "adjustment_credits": summary["adjustment_gpu_seconds"] / SECONDS_PER_CREDIT,
        "remaining_credits": summary["remaining_gpu_seconds"] / SECONDS_PER_CREDIT,
        "history": history,
    }


def _exact_gpu_credit_payload(user_id: int, *, admin: bool = False) -> dict[str, Any]:
    """A GPU credit payload whose every published quantity is JSON-exact.

    The summary and history are exact Python integers on the server; one outside
    ±(2^53-1) would be rounded by a JSON client, so a balance read refuses
    instead of publishing a number the ledger does not contain. Mutation
    responses still return the recorded fact: the write path already admitted it,
    and reporting a committed change as a failed read would be untrue.
    """
    payload = _gpu_credit_payload(user_id, admin=admin)
    for field in (
        "monthly_grant_gpu_seconds",
        "usage_gpu_seconds",
        "adjustment_gpu_seconds",
        "remaining_gpu_seconds",
    ):
        rloan.require_exact_units(int(payload[field]), what=field)
    for entry in payload["history"]:
        rloan.require_exact_units(int(entry["gpu_seconds"]), what="ledger quantity")
    return payload


def _typed_resource_refusal(exc: ResourceValidationError):
    """The bounded refusal for a stored resource policy no reader can interpret.

    ``storage_quota.policy_from_stored_allowance`` fails closed when a stored
    allowance is outside the encodable set, because reading it as a limit would let
    external state decide admission.  That refusal is a fact about *stored* state,
    not about the request, so every read that meets it reports the same bounded
    message the write path already reports instead of an HTML 500 an operator would
    have to debug from a traceback.  The status is 503 because the deployment
    cannot serve the read until an administrator replaces the row, and the message
    is the reader's own fixed wording rather than a rendering of stored bytes.
    """
    logging.error("A stored resource policy could not be interpreted: %s", exc)
    return jsonify({"error": str(exc)}), 503


def _entitlement_payload(user_id: int) -> dict[str, Any]:
    """The canonical resource envelope, as the typed projection #60 consumes.

    One shape for compute entitlement, admission state, and durable-storage
    ownership: a later placement or reporting consumer reads this rather than
    re-deriving a balance, and ``enforceable`` distinguishes a unit this
    deployment actually gates from one it only accounts.

    A stored storage policy the reader refuses to interpret raises
    :class:`ResourceValidationError`; callers that answer a client translate it
    with :func:`_typed_resource_refusal` rather than letting it become a 500.
    The GPU balance it publishes is guarded here, in the route projection, for
    the same reason as :func:`_exact_gpu_credit_payload`: a client that rounds
    the number would show a balance the ledger does not contain.
    """
    payload = task_store.resource_envelope(user_id).to_dict()
    for unit in payload["compute"]:
        if unit["unit"] != rloan.UNIT_GPU_SECOND:
            continue
        for field in ("allowance", "remaining", "used", "reserved", "unsettled_quantity"):
            value = unit.get(field)
            if value is not None:
                rloan.require_exact_units(int(value), what=field)
    return payload


@app.route("/compute/api/resource-entitlement", methods=["GET"])
@login_required
def current_resource_entitlement():
    """Return only the authenticated user's canonical resource envelope."""
    try:
        payload = _entitlement_payload(int(g.current_user["id"]))
    except ResourceValidationError as exc:
        return _typed_resource_refusal(exc)
    except rloan.AccountingOverflow as exc:
        return _ledger_read_refusal(exc)
    return jsonify(payload), 200


@app.route("/compute/api/gpu-credit", methods=["GET"])
@login_required
def current_gpu_credit():
    """Return only the authenticated user's current UTC-period accounting."""
    try:
        payload = _exact_gpu_credit_payload(int(g.current_user["id"]))
    except (rloan.AccountingOverflow, SQLAlchemyError) as exc:
        return _ledger_read_refusal(exc)
    payload["allow_gpu_use"] = bool(g.current_user.get("allow_gpu_use"))
    return jsonify(payload), 200


def _ledger_read_refusal(exc: Exception):
    """The bounded 503 a ledger-derived balance read gives instead of a number.

    A quantity no JSON client can represent exactly and an unavailable store are
    different failures, but both make the read unable to publish a truthful
    balance.  Returning an empty window or a zero balance would be worse than an
    error: it would state a spend or a history nobody measured.  One mapping
    serves the account and Admin balance reads and the shared ledger window, so
    those scopes cannot disagree about how the same failure is reported.  The
    Admin user listing is an aggregate listing rather than a ledger window and
    keeps its existing failure behavior.
    """
    if isinstance(exc, rloan.AccountingOverflow):
        logging.error("Resource ledger refused an unrepresentable value: %s", exc)
        return jsonify({
            "error": "The resource ledger contains a value this API cannot represent exactly.",
            "unavailable_reason": "ledger_value_out_of_range",
        }), 503
    logging.exception("Resource ledger could not be read", exc_info=exc)
    return jsonify({
        "error": "The resource ledger is temporarily unavailable.",
        "unavailable_reason": "ledger_unavailable",
    }), 503


@app.route("/compute/api/resource-ledger", methods=["GET"])
@login_required
def current_resource_ledger():
    """The authenticated user's own append-only resource ledger, bounded.

    This is the canonical per-subject read - the same rows the resource envelope
    sums, and the same reader an operator's drill-in uses through the Admin report
    - projected by the canonical :func:`normalize_ledger_rows` so a consumer can
    attribute consumption to the Task, stage, Slurm job, and resource class each
    row recorded, and to the unit it was charged in.

    Rows that carry no Task or stage stay in the page as *unattributed*.  They are
    never dropped to make the page read as fully explained: a window that omitted
    them would attribute a subject's whole balance to the rows that happened to
    have an owner, which is a stronger claim than the ledger supports.  Durable
    ownership rows are period-independent and are therefore always included.
    """
    try:
        limit = _bounded_query_limit()
    except admin_reports.AdminReportError as exc:
        return jsonify({"error": str(exc)}), 400
    try:
        payload = admin_reports.resource_ledger_window(task_store, int(g.current_user["id"]), limit=limit)
    except (rloan.AccountingOverflow, SQLAlchemyError) as exc:
        return _ledger_read_refusal(exc)
    return jsonify(payload), 200


_USER_METRICS_WINDOWS: dict[str, tuple[str, int | None]] = {
    "daily": ("day", 30),
    "weekly": ("week", 30),
    "quarterly": ("quarter", 8),
    "yearly": ("year", None),
}


def _metrics_window(window: str) -> tuple[str, int | None]:
    """Resolve one window to its bucket granularity and fixed bucket count.

    A ``None`` count marks the unbounded ``yearly`` window, which spans every
    calendar year the user has Tasks in through the current year.
    """
    try:
        return _USER_METRICS_WINDOWS[window]
    except KeyError:
        raise ValueError(window) from None


def _bucket_start(granularity: str, day: date) -> date:
    """The ISO start date of the day/week/quarter/year bucket containing ``day``."""
    if granularity == "week":
        return day - timedelta(days=day.weekday())
    if granularity == "quarter":
        return date(day.year, ((day.month - 1) // 3) * 3 + 1, 1)
    if granularity == "year":
        return date(day.year, 1, 1)
    return day


def _advance_bucket(granularity: str, start: date, steps: int) -> date:
    """Move a bucket start ``steps`` whole buckets forward; negative steps go back."""
    if granularity == "week":
        return start + timedelta(days=7 * steps)
    if granularity == "quarter":
        month = start.month - 1 + 3 * steps
        return date(start.year + month // 12, month % 12 + 1, 1)
    if granularity == "year":
        return date(start.year + steps, 1, 1)
    return start + timedelta(days=steps)


def _bucket_steps(granularity: str, first: date, day: date) -> int:
    """Whole buckets from the ``first`` bucket to the bucket containing ``day``.

    The inverse of :func:`_advance_bucket`; negative when ``day`` precedes ``first``.
    """
    if granularity == "week":
        return (day - first).days // 7
    if granularity == "quarter":
        return (day.year - first.year) * 4 + (day.month - 1) // 3 - (first.month - 1) // 3
    if granularity == "year":
        return day.year - first.year
    return (day - first).days


def _project_user_metrics(tasks: list[dict[str, Any]], *, window: str, now: float) -> dict[str, Any]:
    """Aggregate one user's persisted Task rows over one window.

    Pure projection: no Task is written, and the caller passes only rows that
    already belong to the authenticated user. The activity series buckets by the
    window's period (day/week/quarter/year); the ``yearly`` window spans every
    calendar year the user has Tasks in through the current year.
    """
    granularity, count = _metrics_window(window)
    today_start = datetime.fromtimestamp(now, tz=timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    end = _bucket_start(granularity, today_start.date())
    if count is None:
        earliest = min(
            (datetime.fromtimestamp(float(task["uploaded_at"]), tz=timezone.utc).date() for task in tasks),
            default=today_start.date(),
        )
        first_day = _bucket_start(granularity, min(earliest, today_start.date()))
        spans = end.year - first_day.year + 1
    else:
        first_day = _advance_bucket(granularity, end, -(count - 1))
        spans = count
    buckets: dict[int, int] = {}
    in_window = [
        task
        for task in tasks
        if datetime.fromtimestamp(float(task.get("uploaded_at") or 0), tz=timezone.utc).date() >= first_day
    ]

    submitted = completed = failed = 0
    cpu_tasks = gpu_tasks = 0
    gpu_seconds = 0.0
    runtimes: list[float] = []
    distribution: dict[str, dict[str, Any]] = {}
    for task in in_window:
        status = str(task.get("status") or "")
        submitted += 1
        if status == "finished":
            completed += 1
        elif status == "failed":
            failed += 1
        index = _bucket_steps(
            granularity,
            first_day,
            datetime.fromtimestamp(float(task["uploaded_at"]), tz=timezone.utc).date(),
        )
        if 0 <= index < spans:
            buckets[index] = buckets.get(index, 0) + 1
        walltime = task.get("walltime")
        if walltime is not None and status in task_state.OUTCOMES:
            runtimes.append(float(walltime))
        task_type_name = str(task.get("task_type") or default_task_type())
        try:
            task_type, _runner = get_task_type(task_type_name)
            label, gpu = task_type.display_name, task_type.gpus
        except KeyError:
            label, gpu = task_type_name, False
        if status == "finished":
            if gpu:
                gpu_tasks += 1
            else:
                cpu_tasks += 1
        entry = distribution.setdefault(
            task_type_name, {"task_type": task_type_name, "label": label, "gpu": gpu, "tasks": 0}
        )
        entry["tasks"] += 1
        if gpu:
            # ponytail: per-Task allocation read; batch into one query if a user
            # ever accumulates enough GPU Tasks for this to show up in latency.
            # Only the ``gpu_second`` fact is GPU time: every Slurm allocation
            # also records the CPU core-seconds it held, and summing both units
            # into one figure would report 10 GPU-minutes as 15.
            for allocation in task_store.list_task_allocations(str(task["md5sum"])):
                if str(allocation.get("unit")) != rloan.UNIT_GPU_SECOND:
                    continue
                gpu_seconds += float(allocation.get("quantity") or 0)

    runtimes.sort()
    if not runtimes:
        median_runtime = None
    elif len(runtimes) % 2:
        median_runtime = runtimes[len(runtimes) // 2]
    else:
        median_runtime = (runtimes[len(runtimes) // 2 - 1] + runtimes[len(runtimes) // 2]) / 2
    decided = completed + failed
    activity = [
        {"period": _advance_bucket(granularity, first_day, index).isoformat(), "count": buckets.get(index, 0)}
        for index in range(spans)
    ]
    return {
        "window": window,
        "period": today_start.date().isoformat(),
        "tasks_submitted": submitted,
        "tasks_completed": completed,
        "tasks_failed": failed,
        "success_rate": (completed / decided) if decided else None,
        "cpu_tasks": cpu_tasks,
        "gpu_tasks": gpu_tasks,
        # One credit is one GPU-minute, so a single field carries both readings.
        "gpu_minutes": gpu_seconds / 60,
        "total_runtime_seconds": sum(runtimes),
        "median_runtime_seconds": median_runtime,
        "distribution": sorted(distribution.values(), key=lambda item: (-item["tasks"], item["label"])),
        "activity": activity,
    }


@app.route("/compute/api/user-metrics", methods=["GET"])
@login_required
def current_user_metrics():
    """Aggregate the authenticated user's own persisted Tasks over one window.

    Read-only projection over the Task store: no aggregate table, no Task write.
    """
    window = (request.args.get("window") or "daily").strip()
    try:
        _metrics_window(window)
    except ValueError:
        return jsonify({"error": f"Unknown metrics window {window!r}"}), 400
    user_id = str(g.current_user["id"])
    tasks = [task for task in task_store.list_tasks() if str(task.get("submitted_by_user_id")) == user_id]
    return jsonify(_project_user_metrics(tasks, window=window, now=time.time())), 200


@app.route("/compute/api/auth/me", methods=["PUT"])
@login_required
def auth_update_me():
    """Update the current user's research identity or password."""
    if _blocked := require_web_login():
        return _blocked
    if _blocked := _reject_guest():
        return _blocked
    if _blocked := require_bearer_auth():
        return _blocked
    user = g.current_user
    req = _parse_body(UpdateCurrentUserRequest)
    if isinstance(req, tuple):
        return req

    db = _get_user_db()
    profile_fields = {"full_name", "affiliation", "position", "pi_name"}
    updates = {field: getattr(req, field) for field in profile_fields if field in req.model_fields_set}
    password_changed = req.current_password is not None

    if password_changed:
        if not check_password_hash(user["password_hash"], req.current_password):
            return jsonify({"error": "Current password is incorrect"}), 400
        updates["password_hash"] = generate_password_hash(req.new_password)

    db.update_user(user["id"], **updates)
    message = "Profile and password updated" if len(updates) > 1 and password_changed else (
        "Password updated" if password_changed else "Profile updated"
    )
    return jsonify({"message": message}), 200


# ---------------------------------------------------------------------------
# Token refresh — cookie-authenticated endpoint that returns a fresh Bearer
# token so pages loaded via cookie navigation can perform state-changing
# operations that require Bearer auth (CSRF protection).
# ---------------------------------------------------------------------------


@app.route("/compute/api/auth/token", methods=["GET"])
@login_required
@rate_limit(max_requests=30, window_seconds=60)
def auth_get_token():
    """Return a fresh session Bearer token (cookie or Bearer auth accepted).

    API keys are refused: a session token carries full web-login privileges
    (password change, API-key management, admin actions), so minting one from
    an API key would launder a deliberately restricted credential into the
    stronger tier.  API-key callers use ``X-API-Key`` directly.
    """
    if _blocked := require_web_login():
        return _blocked
    user = g.current_user
    token = generate_token(user["id"], user.get("token_version", 0))
    return jsonify({"token": token}), 200


# ---------------------------------------------------------------------------
# API key management (long-lived, user-revokable)
# ---------------------------------------------------------------------------


@app.route("/compute/api/auth/me/api-key", methods=["GET"])
@login_required
def auth_api_key_status():
    """Return whether the current user has an active API key."""
    if _blocked := require_web_login():
        return _blocked
    db = _get_user_db()
    user = db.get_user(g.current_user["id"])
    has_key = bool(user and user.get("api_key_digest"))
    return jsonify({"has_api_key": has_key}), 200


@app.route("/compute/api/auth/me/api-key", methods=["POST"])
@login_required
def auth_generate_api_key():
    """Generate a new API key — returns the plaintext key once."""
    if _blocked := require_web_login():
        return _blocked
    if _blocked := _reject_guest():
        return _blocked
    if _blocked := require_bearer_auth():
        return _blocked
    db = _get_user_db()
    plaintext = db.generate_api_key(g.current_user["id"], g.current_user["token_version"])
    if plaintext is None:
        return jsonify({"error": "Session expired — log in again"}), 401
    return jsonify({"api_key": plaintext, "message": "Store this key securely — it will not be shown again."}), 201


@app.route("/compute/api/auth/me/api-key", methods=["DELETE"])
@login_required
def auth_revoke_api_key():
    """Revoke the current user's API key."""
    if _blocked := require_web_login():
        return _blocked
    if _blocked := _reject_guest():
        return _blocked
    if _blocked := require_bearer_auth():
        return _blocked
    db = _get_user_db()
    db.revoke_api_key(g.current_user["id"])
    return jsonify({"message": "API key revoked"}), 200


@app.route("/compute/api/access", methods=["GET"])
@login_required
def current_access():
    """Return the current user's policy-level Runner access state."""
    db = _get_user_db()
    user_id = int(g.current_user["id"])
    return jsonify({"policies": [policy_state(policy, db, user_id, include_history=True) for policy in list_policies()]})


@app.route("/compute/api/access/requests", methods=["POST"])
@login_required
@rate_limit(max_requests=10, window_seconds=3600)
def create_access_request():
    if _blocked := require_bearer_auth():
        return _blocked
    req = _parse_body(AccessRequestCreate)
    if isinstance(req, tuple):
        return req
    try:
        policy = get_policy(req.policy_id)
    except (KeyError, ValueError):
        return jsonify({"error": "Unknown Runner access policy"}), 400
    if not policy.requestable:
        return jsonify({"error": "Runner access policy is not requestable"}), 403
    try:
        access_requests = _get_user_db().create_access_requests(int(g.current_user["id"]), policy.requires, req.reason)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    logging.info("User %s requested Runner access policy %s", g.current_user["id"], policy.id)
    return jsonify({"policy_id": policy.id, "requests": access_requests}), 201


@app.route("/compute/api/auth/admin/access/requests", methods=["GET"])
@login_required
def admin_access_requests():
    if _blocked := require_admin():
        return _blocked
    status = request.args.get("status", "pending")
    if status not in {"pending", "approved", "rejected", "cancelled", "all"}:
        return jsonify({"error": "Invalid access request status"}), 400
    return jsonify({"requests": _get_user_db().list_access_requests(status=None if status == "all" else status)})


@app.route("/compute/api/auth/admin/access/policies", methods=["GET"])
@login_required
def admin_access_policies():
    if _blocked := require_admin():
        return _blocked
    db = _get_user_db()
    users = db.list_users()
    output = []
    for policy in list_policies():
        granted = pending = suspended = 0
        for user in users:
            state = policy_state(policy, db, int(user["id"]))
            if state["granted"]:
                granted += 1
            elif state.get("request_status") == "pending":
                pending += 1
            if access_guard.active_suspension(int(user["id"]), policy.id, getattr(db, "path", "")).active:
                suspended += 1
        output.append(
            {
                "policy_id": policy.id,
                "label": policy.label,
                "description": policy.description,
                "requires": list(policy.requires),
                "notice": policy.notice,
                "license": policy.license,
                "authorized_users": granted,
                "pending_requests": pending,
                "suspended_users": suspended,
            }
        )
    return jsonify({"policies": output})


@app.route("/compute/api/auth/admin/access/policies/<policy_id>", methods=["GET"])
@login_required
def admin_access_policy_detail(policy_id: str):
    if _blocked := require_admin():
        return _blocked
    try:
        policy = get_policy(policy_id)
    except (KeyError, ValueError):
        return jsonify({"error": "Unknown Runner access policy"}), 404
    db = _get_user_db()
    users = db.list_users()
    authorized, suspended = [], []
    for user in users:
        user_id = int(user["id"])
        state = policy_state(policy, db, user_id)
        identity = {
            "user_id": user_id,
            "username": user["username"],
            "full_name": user.get("full_name"),
            "email": user.get("email"),
            "affiliation": user.get("affiliation"),
            "position": user.get("position"),
            "pi_name": user.get("pi_name"),
        }
        if state["granted"]:
            grants = [
                grant
                for grant in db.list_entitlement_grants(user_id)
                if grant["entitlement"] in policy.requires
                and not grant["revoked_at"]
                and (not grant["expires_at"] or grant["expires_at"] > time.time())
            ]
            authorized.append(
                {
                    **identity,
                    "basis": grants[0]["basis"] if grants else None,
                    "grant_id": grants[0]["id"] if grants else None,
                }
            )
        cooldown = access_guard.active_suspension(user_id, policy.id, getattr(db, "path", ""))
        if cooldown.active:
            suspended.append({**identity, "retry_after_seconds": cooldown.retry_after_seconds})
    pending = [
        {**item, "request_id": item["id"]}
        for item in db.list_access_requests(status="pending")
        if item["entitlement"] in policy.requires
    ]
    return jsonify(
        {
            "policy": {
                "policy_id": policy.id,
                "label": policy.label,
                "description": policy.description,
                "requires": list(policy.requires),
                "notice": policy.notice,
                "license": policy.license,
            },
            "authorized_users": authorized,
            "pending_requests": pending,
            "suspended_users": suspended,
            "events": db.list_runner_access_events(policy_id=policy.id, limit=50),
        }
    )


@app.route("/compute/api/auth/admin/access/events", methods=["GET"])
@login_required
def admin_access_events():
    if _blocked := require_admin():
        return _blocked
    policy_id = request.args.get("policy_id")
    if policy_id and policy_id not in {policy.id for policy in list_policies()}:
        return jsonify({"error": "Unknown Runner access policy"}), 400
    limit = request.args.get("limit", "100")
    try:
        limit_value = int(limit)
    except ValueError:
        return jsonify({"error": "Invalid event limit"}), 400
    return jsonify({"events": _get_user_db().list_runner_access_events(policy_id=policy_id, limit=limit_value)})


@app.route("/compute/api/auth/admin/access/requests/<int:request_id>/decision", methods=["POST"])
@login_required
def admin_access_decision(request_id: int):
    if _blocked := require_admin():
        return _blocked
    if _blocked := require_bearer_auth():
        return _blocked
    req = _parse_body(AccessDecisionRequest)
    if isinstance(req, tuple):
        return req
    db = _get_user_db()
    access_request = db.get_access_request(request_id)
    if access_request is None:
        return jsonify({"error": "Access request not found"}), 404
    if access_request["entitlement"] not in declared_entitlements():
        return jsonify({"error": "Entitlement is no longer declared"}), 409
    try:
        if req.decision == "approved":
            grant = db.approve_access_request(
                request_id,
                reviewed_by=int(g.current_user["id"]),
                basis=req.basis,
                expires_at=req.expires_at,
                review_note=req.note,
            )
            _project_gpu_authorization(int(access_request["user_id"]))
            for policy in list_policies():
                if (
                    access_request["entitlement"] in policy.requires
                    and policy_state(policy, db, access_request["user_id"])["granted"]
                ):
                    access_guard.clear_policy_state(access_request["user_id"], policy.id, getattr(db, "path", ""))
            logging.info(
                "Admin %s approved Runner entitlement %s for user %s",
                g.current_user["id"],
                access_request["entitlement"],
                access_request["user_id"],
            )
            return jsonify({"grant": grant})
        if not db.reject_access_request(request_id, reviewed_by=int(g.current_user["id"]), review_note=req.note):
            raise ValueError("Access request is not pending")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    logging.info(
        "Admin %s rejected Runner entitlement %s for user %s",
        g.current_user["id"],
        access_request["entitlement"],
        access_request["user_id"],
    )
    return jsonify({"message": "Access request rejected"})


@app.route("/compute/api/auth/admin/users/<int:user_id>/entitlements", methods=["GET", "POST"])
@login_required
def admin_user_entitlements(user_id: int):
    if _blocked := require_admin():
        return _blocked
    db = _get_user_db()
    user = db.get_user(user_id)
    if user is None:
        return jsonify({"error": "User not found"}), 404
    if request.method == "GET":
        policies = []
        for policy in list_policies():
            state = policy_state(policy, db, user_id, include_entitlements=True)
            suspension = access_guard.active_suspension(user_id, policy.id, getattr(db, "path", ""))
            state.update(suspended=suspension.active, retry_after_seconds=suspension.retry_after_seconds)
            policies.append(state)
        return jsonify(
            {
                "grants": db.list_entitlement_grants(user_id),
                "policies": policies,
            }
        )
    if _blocked := require_bearer_auth():
        return _blocked
    req = _parse_body(EntitlementGrantRequest)
    if isinstance(req, tuple):
        return req
    if req.entitlement not in declared_entitlements():
        return jsonify({"error": "Unknown entitlement"}), 400
    try:
        grant = db.grant_entitlement(
            user_id,
            req.entitlement,
            granted_by=int(g.current_user["id"]),
            basis=req.basis,
            expires_at=req.expires_at,
            note=req.note,
        )
        _project_gpu_authorization(user_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    logging.info("Admin %s granted Runner entitlement %s to user %s", g.current_user["id"], req.entitlement, user_id)
    for policy in list_policies():
        if req.entitlement in policy.requires and policy_state(policy, db, user_id)["granted"]:
            access_guard.clear_policy_state(user_id, policy.id, getattr(db, "path", ""))
    return jsonify({"grant": grant}), 201


@app.route(
    "/compute/api/auth/admin/users/<int:user_id>/entitlements/<int:grant_id>/revoke",
    methods=["POST"],
)
@login_required
def admin_revoke_entitlement(user_id: int, grant_id: int):
    if _blocked := require_admin():
        return _blocked
    if _blocked := require_bearer_auth():
        return _blocked
    db = _get_user_db()
    grant = db.get_entitlement_grant(grant_id)
    if grant is None or grant["user_id"] != user_id:
        return jsonify({"error": "Entitlement grant not found"}), 404
    task_store.deny_gpu_authorization(user_id)
    if not db.revoke_entitlement(grant_id, revoked_by=int(g.current_user["id"])):
        _project_gpu_authorization(user_id)
        return jsonify({"error": "Entitlement grant is not active"}), 409
    _project_gpu_authorization(user_id)
    logging.info(
        "Admin %s revoked Runner entitlement %s from user %s",
        g.current_user["id"],
        grant["entitlement"],
        user_id,
    )
    return jsonify({"message": "Entitlement revoked"})


@app.route("/compute/api/auth/admin/users/<int:user_id>/access/<policy_id>/clear-suspension", methods=["POST"])
@login_required
def admin_clear_runner_suspension(user_id: int, policy_id: str):
    if _blocked := require_admin():
        return _blocked
    if _blocked := require_bearer_auth():
        return _blocked
    try:
        get_policy(policy_id)
    except (KeyError, ValueError):
        return jsonify({"error": "Unknown Runner access policy"}), 404
    db = _get_user_db()
    if db.get_user(user_id) is None:
        return jsonify({"error": "User not found"}), 404
    access_guard.clear_policy_state(user_id, policy_id, getattr(db, "path", ""))
    _audit_runner_access(db, user_id, policy_id, "cleared", "admin_cleared_suspension")
    return jsonify({"message": "Runner access suspension cleared", "policy_id": policy_id})


@app.route("/compute/api/auth/admin/users", methods=["GET"])
@login_required
def admin_users():
    """Admin-only user listing with safe fields only."""
    if _blocked := require_admin():
        return _blocked

    db = _get_user_db()
    users = db.list_users()
    safe = []
    for user in users:
        item = UserResponse.model_validate(user).model_dump()
        # The published GPUCreditSummary, projected once so the listing cannot
        # disagree with the per-user route about the same account's balance.
        item["gpu_credit"] = _gpu_credit_payload(int(user["id"]))
        safe.append(item)
    return jsonify({"users": safe}), 200


@app.route("/compute/api/auth/admin/users/<int:user_id>/resource-entitlement", methods=["GET"])
@login_required
def admin_user_resource_entitlement(user_id: int):
    """Return one existing user's canonical resource envelope for operators."""
    if _blocked := require_admin():
        return _blocked
    user = _get_user_db().get_user(user_id)
    if user is None or user.get("deleted"):
        return jsonify({"error": "User not found"}), 404
    try:
        payload = _entitlement_payload(user_id)
    except ResourceValidationError as exc:
        return _typed_resource_refusal(exc)
    except rloan.AccountingOverflow as exc:
        return _ledger_read_refusal(exc)
    return jsonify(payload), 200


@app.route("/compute/api/auth/admin/users/<int:user_id>/gpu-credit", methods=["GET"])
@login_required
def admin_user_gpu_credit(user_id: int):
    """Return current GPU accounting for one existing user."""
    if _blocked := require_admin():
        return _blocked
    user = _get_user_db().get_user(user_id)
    if user is None or user.get("deleted"):
        return jsonify({"error": "User not found"}), 404
    try:
        payload = _exact_gpu_credit_payload(user_id, admin=True)
    except (rloan.AccountingOverflow, SQLAlchemyError) as exc:
        return _ledger_read_refusal(exc)
    return jsonify(payload), 200


@app.route("/compute/api/auth/admin/users/<int:user_id>/gpu-credit/adjustments", methods=["POST"])
@login_required
def admin_adjust_user_gpu_credit(user_id: int):
    """Append one reasoned, idempotent GPU-credit adjustment."""
    if _blocked := require_admin():
        return _blocked
    if _blocked := require_bearer_auth():
        return _blocked
    if CONFIG.demo_mode:
        return _demo_read_only("it does not adjust GPU credit.")
    user = _get_user_db().get_user(user_id)
    if user is None or user.get("deleted"):
        return jsonify({"error": "User not found"}), 404
    req = _parse_body(GPUCreditAdjustmentRequest)
    if isinstance(req, tuple):
        return req
    try:
        entry = task_store.adjust_compute_account(
            user_id=user_id,
            gpu_seconds=req.gpu_seconds,
            actor_user_id=int(g.current_user["id"]),
            reason=req.reason,
            idempotency_key=req.idempotency_key,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    emit_event(
        "resource.policy.adjusted",
        user_id=user_id,
        gpu_seconds=abs(req.gpu_seconds),
        reason_code=LedgerReason.ADMIN_ADJUSTMENT.value,
    )
    return jsonify({"entry_id": entry["id"], "gpu_credit": _gpu_credit_payload(user_id, admin=True)}), 201


# ---------------------------------------------------------------------------
# Durable-storage quota policy
# ---------------------------------------------------------------------------
#
# Setting a storage quota is a *policy* act, not an accounting one: it changes
# what a subject may retain and never what they already hold.  The handler
# therefore owns only authorization, bounded request parsing, and the audit
# event; ``TaskDatabase.set_storage_quota`` owns the policy write, and durable
# ownership (``logical_owned_bytes``) is not read or written here at all.  The
# three decisions are distinct requests — an explicit ceiling, an explicit
# unlimited grant, and the removal of the override so the deployment default
# applies again — and the response reports all three the same way: the effective
# ceiling admission will apply, and the state that produced it.


def _storage_quota_payload(user_id: int) -> dict[str, Any]:
    """The effective durable-storage entitlement of one subject, as admission reads it.

    ``soft_limit_bytes`` is the effective ceiling — ``None`` when there is no
    ceiling — and ``state`` names which of the three decisions is in force, so an
    operator can tell "no per-user override, the deployment default applies" from
    "an explicit grant of no ceiling".  A ceiling of ``0`` is reported as ``0``:
    it is a real ceiling of zero bytes, not a spelling of unlimited.

    A stored policy the reader refuses to interpret raises
    :class:`ResourceValidationError`; callers that answer a client translate it
    with :func:`_typed_resource_refusal` rather than letting it become a 500.
    """
    policy = task_store.storage_quota_policy(user_id)
    entitlement = task_store.storage_entitlement(user_id)
    return {
        "subject_type": "user",
        "subject_id": user_id,
        "state": policy.state.value,
        "soft_limit_bytes": entitlement.soft_limit_bytes,
        "logical_owned_bytes": entitlement.logical_owned_bytes,
        "remaining_bytes": entitlement.remaining_bytes,
        "over_soft_limit": entitlement.over_soft_limit,
    }


@app.route("/compute/api/auth/admin/users/<int:user_id>/storage-quota", methods=["GET"])
@login_required
def admin_user_storage_quota(user_id: int):
    """Return one existing user's effective durable-storage entitlement."""
    if _blocked := require_admin():
        return _blocked
    user = _get_user_db().get_user(user_id)
    if user is None or user.get("deleted"):
        return jsonify({"error": "User not found"}), 404
    try:
        payload = _storage_quota_payload(user_id)
    except ResourceValidationError as exc:
        return _typed_resource_refusal(exc)
    return jsonify(payload), 200


@app.route("/compute/api/auth/admin/users/<int:user_id>/storage-quota", methods=["PUT"])
@login_required
def admin_set_user_storage_quota(user_id: int):
    """Set one existing user's durable-storage quota policy.

    ``state`` is one of ``limited`` (with a non-negative ``limit_bytes``),
    ``unlimited``, or ``inherit`` (remove the override and let the deployment
    default apply).  A request that does not name exactly one of those decisions
    is refused with a bounded message; an unknown ``state`` is a 400 rather than
    a 409 because the request names no decision the server could have made.
    """
    if _blocked := require_admin():
        return _blocked
    if _blocked := require_bearer_auth():
        return _blocked
    if CONFIG.demo_mode:
        return _demo_read_only("it does not change storage quotas.")
    user = _get_user_db().get_user(user_id)
    if user is None or user.get("deleted"):
        return jsonify({"error": "User not found"}), 404
    req = _parse_body(StorageQuotaRequest)
    if isinstance(req, tuple):
        return req
    try:
        policy = parse_quota_input(req.state, req.limit_bytes)
    except ResourceValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    try:
        entry = task_store.set_storage_quota(
            user_id=user_id,
            state=policy.state.value,
            limit_bytes=policy.limit_bytes,
            actor_user_id=int(g.current_user["id"]),
            reason=req.reason,
            idempotency_key=req.idempotency_key,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    try:
        payload = _storage_quota_payload(user_id)
    except ResourceValidationError as exc:
        # The write landed but the row cannot be read back the same way: report
        # the unreadable policy rather than a traceback after a successful write.
        return _typed_resource_refusal(exc)
    emit_event(
        "resource.policy.adjusted",
        user_id=user_id,
        reason_code=LedgerReason.ALLOWANCE_SET.value,
        state=policy.state.value,
    )
    return jsonify({"entry_id": entry["id"], "storage_quota": payload}), 200


@app.route("/compute/api/auth/admin/users/<int:user_id>/gpu-credit/allowance", methods=["PUT"])
@login_required
def admin_set_user_gpu_allowance(user_id: int):
    """Set one user's monthly GPU allowance without rewriting ledger history."""
    if _blocked := require_admin():
        return _blocked
    if _blocked := require_bearer_auth():
        return _blocked
    if CONFIG.demo_mode:
        return _demo_read_only("it does not change GPU allowances.")
    user = _get_user_db().get_user(user_id)
    if user is None or user.get("deleted"):
        return jsonify({"error": "User not found"}), 404
    req = _parse_body(GPUCreditAllowanceRequest)
    if isinstance(req, tuple):
        return req
    try:
        entry = task_store.set_compute_allowance(
            user_id=user_id,
            monthly_gpu_seconds=req.monthly_gpu_seconds,
            actor_user_id=int(g.current_user["id"]),
            idempotency_key=req.idempotency_key,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    emit_event(
        "resource.policy.adjusted",
        user_id=user_id,
        gpu_seconds=abs(int(entry["quantity"])),
        reason_code=LedgerReason.ALLOWANCE_SET.value,
    )
    return jsonify({"entry_id": entry["id"], "gpu_credit": _gpu_credit_payload(user_id, admin=True)}), 200


@app.route("/compute/api/auth/admin/users/<int:user_id>/gpu-credit/reset", methods=["POST"])
@login_required
def admin_reset_user_gpu_credit(user_id: int):
    """Restore one user's current-period balance to their effective allowance.

    Appends one compensating ``admin_reset`` ledger entry; usage history and
    prior adjustments are never modified or removed.
    """
    if _blocked := require_admin():
        return _blocked
    if _blocked := require_bearer_auth():
        return _blocked
    if CONFIG.demo_mode:
        return _demo_read_only("it does not reset GPU credit.")
    user = _get_user_db().get_user(user_id)
    if user is None or user.get("deleted"):
        return jsonify({"error": "User not found"}), 404
    req = _parse_body(GPUCreditResetRequest)
    if isinstance(req, tuple):
        return req
    try:
        result = task_store.reset_compute_account(
            user_id=user_id,
            actor_user_id=int(g.current_user["id"]),
            reason=req.reason,
            idempotency_key=req.idempotency_key,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    emit_event(
        "resource.policy.adjusted",
        user_id=user_id,
        gpu_seconds=abs(int(result["reset_delta_gpu_seconds"])),
        reason_code=LedgerReason.ADMIN_RESET.value,
    )
    return jsonify({**result, "gpu_credit": _gpu_credit_payload(user_id, admin=True)}), 200


@app.route("/compute/api/auth/admin/gpu-credit/reset", methods=["POST"])
@login_required
def admin_reset_all_gpu_credits():
    """Reset every current non-deleted user to their own effective allowance.

    GPU permission is deliberately independent: a user with ``allow_gpu_use``
    disabled is still reset.  Deleted accounts are excluded by the canonical
    user listing.
    """
    if _blocked := require_admin():
        return _blocked
    if _blocked := require_bearer_auth():
        return _blocked
    if CONFIG.demo_mode:
        return _demo_read_only("it does not reset GPU credit.")
    req = _parse_body(GPUCreditResetRequest)
    if isinstance(req, tuple):
        return req
    user_ids = [int(user["id"]) for user in _get_user_db().list_users()]
    try:
        result = task_store.reset_all_compute_accounts(
            user_ids=user_ids,
            actor_user_id=int(g.current_user["id"]),
            reason=req.reason,
            idempotency_key=req.idempotency_key,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    emit_event(
        "resource.policy.adjusted",
        reason_code=LedgerReason.ADMIN_RESET_ALL.value,
        gpu_seconds=abs(int(result["total_delta_gpu_seconds"])),
        batch_id=result["batch_id"],
    )
    return jsonify(result), 200


@app.route("/compute/api/auth/admin/gpu-credit/reconciliation", methods=["GET", "POST"])
@login_required
def admin_gpu_credit_reconciliation():
    """Expose unsettled usage and optionally ask the worker to reconcile it."""
    if _blocked := require_admin():
        return _blocked
    if request.method == "POST":
        if _blocked := require_bearer_auth():
            return _blocked
        if CONFIG.demo_mode:
            return _demo_read_only("it does not run resource reconciliation.")
        try:
            result = reconcile_slurm_allocations.apply_async().get(timeout=20)
        except Exception:
            logging.exception("Allocation reconciliation request failed")
            return jsonify({"error": "Resource reconciliation worker is unavailable"}), 503
    else:
        result = None
    return jsonify({"result": result, "allocations": task_store.list_unsettled_allocations()}), 200


@app.route("/compute/api/auth/admin/users", methods=["POST"])
@login_required
def admin_create_user():
    """Admin-only user creation for pre-approved accounts."""
    if _blocked := require_admin():
        return _blocked
    if _blocked := require_bearer_auth():
        return _blocked

    db = _get_user_db()
    req = _parse_body(AdminCreateUserRequest)
    if isinstance(req, tuple):
        return req

    if db.get_user_by_username(req.username):
        return jsonify({"error": "Username already taken"}), 409
    if db.get_user_by_email(req.email):
        return jsonify({"error": "Email address already registered"}), 409

    new_user = db.create_user(
        username=req.username,
        email=req.email,
        password=req.password,
        role=req.role,
        full_name=req.full_name,
        affiliation=req.affiliation,
        position=req.position,
        pi_name=req.pi_name,
        registration_status="approved",
        user_status="active",
    )
    db.verify_email(new_user["id"])  # admin-created accounts are pre-verified

    logging.info("Admin %r created user %r", g.current_user["username"], req.username)
    return jsonify({"message": "User created", "username": req.username}), 201


def _admin_email_update(db: UserDatabase, user_id: int, email: str | None):
    if email is None:
        return {}, None
    existing = db.get_user_by_email(email)
    if existing and existing["id"] != user_id:
        return None, (jsonify({"error": "Email address already in use"}), 409)
    return {"email": email}, None


def _admin_profile_update_fields(req: AdminUpdateUserRequest) -> dict[str, Any]:
    update_fields = {
        field: value
        for field in ("affiliation", "full_name", "pi_name", "user_status")
        if (value := getattr(req, field)) is not None
    }
    if "position" in req.model_fields_set:
        update_fields["position"] = req.position
    if req.password is not None:
        update_fields["password_hash"] = generate_password_hash(req.password)
    return update_fields


def _admin_registration_update_fields(
    db: UserDatabase,
    user_id: int,
    user: dict[str, Any],
    registration_status: str | None,
) -> dict[str, Any]:
    update_fields: dict[str, Any] = {}
    if registration_status is None:
        return update_fields
    update_fields["registration_status"] = registration_status
    # Admin approval implies email verification — avoid the gap where
    # an unverified self-registered account becomes active without
    # proving email ownership.
    if registration_status == "approved":
        if not user.get("email_verified"):
            db.verify_email(user_id)
        update_fields["approved_by"] = g.current_user["id"]
        update_fields["approved_at"] = time.time()
    return update_fields


def _admin_user_update_fields(
    db: UserDatabase,
    user_id: int,
    user: dict[str, Any],
    is_self: bool,
    req: AdminUpdateUserRequest,
):
    """Build validated fields for an admin user update."""
    update_fields, update_error = _admin_email_update(db, user_id, req.email)
    if update_error is not None:
        return None, update_error
    if is_self and req.user_status == "banned":
        return None, (jsonify({"error": "Administrators cannot ban their own account"}), 400)
    update_fields.update(_admin_profile_update_fields(req))
    update_fields.update(_admin_registration_update_fields(db, user_id, user, req.registration_status))
    if req.role is not None:
        if is_self and req.role != user.get("role"):
            return None, (jsonify({"error": "Administrators cannot change their own role"}), 400)
        if not is_self:
            update_fields["role"] = req.role
    if req.allow_gpu_use is not None:
        update_fields["allow_gpu_use"] = req.allow_gpu_use
    return update_fields, None


def _notify_admin_user_update(
    db: UserDatabase,
    user_id: int,
    user: dict[str, Any],
    registration_status: str | None,
) -> None:
    if registration_status == "approved":
        approved_user = db.get_user(user_id) or user
        if not send_approval_email(approved_user):
            logging.warning("Approval email failed for %r", user_id)
    elif registration_status == "rejected" and not send_rejection_email(user):
        logging.warning("Rejection email failed for %r", user_id)


@app.route("/compute/api/auth/admin/users/<int:user_id>", methods=["PUT", "DELETE"])
@login_required
def admin_manage_user(user_id):  # skipcq: PY-R1000 -- admin state transitions are kept in one audited transaction.
    """Admin-only: update or soft-delete a user."""
    if _blocked := require_admin():
        return _blocked
    if _blocked := require_bearer_auth():
        return _blocked

    db = _get_user_db()
    user = db.get_user(user_id)
    if not user:
        return jsonify({"error": "User not found"}), 404
    is_self = user_id == g.current_user["id"]

    if request.method == "DELETE":
        if is_self:
            return jsonify({"error": "Administrators cannot delete their own account"}), 400
        # ponytail: soft-delete — hides from user table, recoverable.
        task_store.deny_gpu_authorization(user_id)
        db.update_user(user_id, deleted=True)
        logging.info("Admin %r soft-deleted user %r", g.current_user["username"], user.get("username"))
        return jsonify({"message": "User deleted"}), 200

    req = _parse_body(AdminUpdateUserRequest)
    if isinstance(req, tuple):
        return req
    update_fields, update_error = _admin_user_update_fields(db, user_id, user, is_self, req)
    if update_error is not None:
        return update_error

    if update_fields:
        disables_gpu = (
            update_fields.get("allow_gpu_use") is False
            or ("email_verified" in update_fields and not update_fields["email_verified"])
            or ("registration_status" in update_fields and update_fields["registration_status"] != "approved")
            or ("user_status" in update_fields and update_fields["user_status"] != "active")
            or bool(update_fields.get("deleted"))
        )
        if disables_gpu:
            task_store.deny_gpu_authorization(user_id)
        db.update_user(user_id, **update_fields)
        _project_gpu_authorization(user_id)
        _notify_admin_user_update(db, user_id, user, update_fields.get("registration_status"))

    return jsonify({"message": "User updated"}), 200


@app.route("/compute/api/auth/admin/users/batch", methods=["POST"])
@login_required
def admin_batch_users():
    """Admin-only batch operations on users.

    Accepts ``{"action": "enable"|"disable"|"delete", "user_ids": [...]}``.
    """
    if _blocked := require_admin():
        return _blocked
    if _blocked := require_bearer_auth():
        return _blocked

    req = _parse_body(BatchUserRequest)
    if isinstance(req, tuple):
        return req

    db = _get_user_db()
    now = time.time()
    admin_id = g.current_user["id"]

    if req.action == "enable":
        updates = {
            "user_status": "active",
            "registration_status": "approved",
            "email_verified": True,
            "deleted": False,
            "approved_by": admin_id,
            "approved_at": now,
        }
    elif req.action == "disable":
        updates = {"user_status": "banned", "approved_by": admin_id, "approved_at": now}
    else:  # delete
        updates = {"deleted": True}

    count = 0
    for uid in req.user_ids:
        user = db.get_user(uid)
        if user is None:
            continue
        if uid == admin_id and req.action in {"disable", "delete"}:
            continue  # don't let an admin lock themselves out
        if user.get("role") == "admin" and req.action == "disable":
            continue  # don't disable other admins
        if req.action in {"disable", "delete"}:
            task_store.deny_gpu_authorization(uid)
        db.update_user(uid, **updates)
        _project_gpu_authorization(uid)
        count += 1

    return jsonify({"message": f"{req.action} action applied to {count} user(s)", "count": count}), 200


# ---------------------------------------------------------------------------
# Admin runtime configuration API
# ---------------------------------------------------------------------------


@app.route("/compute/api/auth/admin/config", methods=["GET"])
@login_required
def admin_get_config():
    """Return structured runtime configuration (admin only).

    Response::

        {
          "task_types": [{"tool": "<task>", "enabled": true, "cpus": null,
            "memory": null, "slurm_partition": null, ...}, ...],
          "resources": {"cpus": "4", "memory": "8G", ...},
          "slurm": {
            "enabled": false,
            "allowed_queues": []
          }
        }
    """
    if _blocked := require_admin():
        return _blocked
    if _blocked := require_bearer_auth():
        return _blocked
    manage_db = current_app.config.get("manage_db")
    if manage_db is None:
        return jsonify({"error": "Configuration database not available"}), 500
    task_configs = manage_db.task_type_all()
    type_map = {task_type.name: task_type for task_type in list_types()}
    stage_map = {stage.name: (task_type, stage) for task_type in type_map.values() for stage in task_type.workflow}
    known_tools = set(type_map) | set(stage_map)
    task_configs = [config for config in task_configs if config["tool"] in known_tools]
    for config in task_configs:
        task_type = type_map.get(config["tool"])
        workflow_stage = stage_map.get(config["tool"])
        if task_type is None and workflow_stage is None:
            continue
        stage = workflow_stage[1] if workflow_stage else None
        task_type = task_type or workflow_stage[0]
        config["display_name"] = f"{task_type.display_name} / {stage.display_name}" if stage else task_type.display_name
        config["requires_gpu"] = stage.requires_gpu if stage else task_type.gpus
        config["runtime_family"] = task_type.runtime.name
        config["is_workflow_stage"] = stage is not None
        config["category"] = task_type.category
        config["inputs"] = [
            {"id": role.name, "title": role.title, "formats": list(role.formats)} for role in task_type.inputs
        ] if stage is None else []
        config["parameter_count"] = len(task_type.params) if stage is None else 0
        config["stage_count"] = len(task_type.workflow) if stage is None else 0
        _, runner = _get_task_type(task_type.name)
        try:
            resolved = manage_db.resolve_task_resources(
                config["tool"],
                requires_gpu=config["requires_gpu"],
                default_timeout_seconds=runner.max_runtime_seconds,
            )
            config["effective_resources"] = resolved.public_dict()
            config["resource_sources"] = resolved.sources
            config["resource_error"] = None
        except ResourceValidationError as exc:
            config["effective_resources"] = None
            config["resource_sources"] = {}
            config["resource_error"] = str(exc)
    stored_resources = manage_db.resource_all()
    return jsonify(
        {
            "task_types": task_configs,
            "resources": {key: value for key, value in stored_resources.items() if key in GLOBAL_RESOURCE_KEYS},
            "ignored_resource_keys": sorted(set(stored_resources) - GLOBAL_RESOURCE_KEYS),
            "slurm": {
                "enabled": manage_db.slurm_enabled(),
                "allowed_queues": manage_db.slurm_allowed_queues(),
            },
        }
    )


@app.route("/compute/api/auth/admin/config", methods=["PUT"])
@login_required
def admin_set_config():
    """Update runtime configuration (admin only).

    Accepts the same shape as GET::

        {
          "task_types": [{"tool": "pythia_ddg", "enabled": false,
            "cpus": 4, "memory": "16G", "slurm_partition": "gpu"}],
          "resources": {"cpus": "8", "memory": "16G", "slurm_enabled": "true"},
          "slurm": {"enabled": true, "allowed_queues": ["gpu", "cpu"]}
        }

    Each key is optional — only provided fields are updated.
    """
    if _blocked := require_admin():
        return _blocked
    if _blocked := require_bearer_auth():
        return _blocked
    manage_db = current_app.config.get("manage_db")
    if manage_db is None:
        return jsonify({"error": "Configuration database not available"}), 500

    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"error": "Expected a JSON object"}), 400

    _tt_fields = (
        "enabled",
        "cpus",
        "memory",
        "max_runtime_seconds",
        "slurm_partition",
        "slurm_gres",
        "slurm_time",
        "slurm_nodes",
        "slurm_ntasks",
        "slurm_qos",
        "slurm_account",
        "slurm_constraint",
        "slurm_exclusive",
    )

    unknown_sections = set(body) - {"task_types", "resources", "slurm"}
    if unknown_sections:
        return jsonify({"error": f"Unknown configuration sections: {sorted(unknown_sections)}"}), 400

    type_map = {task_type.name: task_type for task_type in list_types()}
    runtime_map = {
        name: task_type.runtime.name
        for task_type in type_map.values()
        for name in (task_type.name, *(stage.name for stage in task_type.workflow))
    }
    known_tools = set(runtime_map)
    profile_gpu = {name: task_type.gpus for name, task_type in type_map.items()}
    profile_gpu.update(
        {stage.name: stage.requires_gpu for task_type in type_map.values() for stage in task_type.workflow}
    )
    pending_task_updates: list[tuple[str, dict[str, Any]]] = []
    pending_resources: list[tuple[str, Any]] = []
    seen_tools: set[str] = set()

    try:
        for entry in body.get("task_types") or []:
            if not isinstance(entry, dict):
                raise ResourceValidationError("Each task_types update must be an object")
            tool = entry.get("tool")
            if tool not in known_tools:
                raise ResourceValidationError(f"Unknown task type: {tool!r}")
            if tool in seen_tools:
                raise ResourceValidationError(f"Duplicate task type update: {tool!r}")
            seen_tools.add(tool)
            unknown_fields = set(entry) - {"tool", *_tt_fields}
            if unknown_fields:
                raise ResourceValidationError(f"Unknown resource fields for {tool}: {sorted(unknown_fields)}")
            current = manage_db.task_type_get(tool) or {}
            fields = {
                field: normalize_resource_value(field, entry[field])
                for field in _tt_fields
                if field in entry and normalize_resource_value(field, entry[field]) != current.get(field)
            }
            if "enabled" in fields and fields["enabled"] is None:
                raise ResourceValidationError("enabled cannot be empty")
            if not profile_gpu.get(tool, False) and fields.get("slurm_gres"):
                raise ResourceValidationError(f"CPU-only task {tool!r} cannot request GPU GRES")
            if fields:
                pending_task_updates.append((tool, fields))

        resources = body.get("resources")
        if resources is not None and not isinstance(resources, dict):
            raise ResourceValidationError("resources must be an object")
        for key, value in (resources or {}).items():
            if key not in GLOBAL_RESOURCE_KEYS:
                raise ResourceValidationError(f"Unknown global resource key: {key}")
            normalized = normalize_resource_value(key, value)
            current = normalize_resource_value(key, manage_db.resource_get(key))
            if normalized != current:
                pending_resources.append((key, normalized))

        slurm = body.get("slurm")
        if slurm is not None and not isinstance(slurm, dict):
            raise ResourceValidationError("slurm must be an object")
        if isinstance(slurm, dict):
            unknown_slurm = set(slurm) - {"enabled", "allowed_queues"}
            if unknown_slurm:
                raise ResourceValidationError(f"Unknown SLURM fields: {sorted(unknown_slurm)}")
            if "enabled" in slurm:
                value = normalize_resource_value("slurm_enabled", slurm["enabled"])
                current = normalize_resource_value("slurm_enabled", manage_db.resource_get("slurm_enabled"))
                if value != current:
                    pending_resources.append(("slurm_enabled", value))
            if "allowed_queues" in slurm:
                value = normalize_resource_value("slurm_allowed_queues", slurm["allowed_queues"])
                current = normalize_resource_value(
                    "slurm_allowed_queues", manage_db.resource_get("slurm_allowed_queues")
                )
                if value != current:
                    pending_resources.append(("slurm_allowed_queues", value))

        proposed_globals = {key: value for key, value in pending_resources}
        if len(proposed_globals) != len(pending_resources):
            raise ResourceValidationError("A global resource key was provided more than once")
        allowed_queues = proposed_globals.get("slurm_allowed_queues", tuple(manage_db.slurm_allowed_queues()))
        global_partition = proposed_globals.get("slurm_partition", manage_db.resource_get("slurm_partition"))
        if allowed_queues and global_partition and global_partition not in allowed_queues:
            raise ResourceValidationError(f"Global partition {global_partition!r} is not in allowed_queues")
        proposed_tasks = {tool: fields for tool, fields in pending_task_updates}
        for config in manage_db.task_type_all():
            partition = proposed_tasks.get(config["tool"], {}).get("slurm_partition", config.get("slurm_partition"))
            if allowed_queues and partition and partition not in allowed_queues:
                raise ResourceValidationError(
                    f"Partition {partition!r} for {config['tool']!r} is not in allowed_queues"
                )
        _validate_proposed_placement(manage_db, proposed_globals, proposed_tasks)
    except ResourceValidationError as exc:
        return jsonify({"error": str(exc)}), 400

    if pending_task_updates or pending_resources:
        try:
            affected_runners = None if pending_resources else {runtime_map[tool] for tool, _ in pending_task_updates}
            invalidate_submission_attestations(CONFIG.server_dir, affected_runners)
        except OSError as exc:
            logging.error("Unable to invalidate Runner readiness evidence: %s", exc)
            return (
                jsonify({"error": "Runner readiness evidence could not be invalidated; no settings were changed."}),
                503,
            )

    count = manage_db.apply_resource_updates(pending_task_updates, pending_resources)

    return jsonify({"message": f"{count} setting(s) updated"}), 200


def _validate_proposed_placement(
    manage_db: Any,
    proposed_globals: dict[str, Any],
    proposed_tasks: dict[str, dict[str, Any]],
) -> None:
    """Refuse a configuration that would leave a task type impossible to place.

    A resource policy that blocks every submission of a task type is a broken
    deployment, and the operator's own configuration change is the cheapest place
    to say so: the alternative is discovering it as a 503 at the next submission —
    or worse, as work running on a queue nobody chose.  The proposed values are
    resolved through the same resolver and placement verifier a submission uses,
    so this check cannot approve a policy the submission path would then reject,
    and it cannot disagree with the decision a Task will record.

    The refusal is about what the *edit* does, not about the state it lands in.
    Each candidate profile is resolved twice — under the values in force now and
    under the proposed ones — and it is refused only when it was placeable before
    and is not after.  A global edit and a per-Task edit both resolve through the
    same global values, so a global key most able to strand a type (above all
    ``slurm_execution_classes``) is checked against every enabled profile rather
    than only the ones the request named.  But a profile that was *already*
    impossible to place before the edit is not this operator's doing: failing an
    unrelated save — changing ``cpus`` while some legacy profile's GRES names a
    device class the deployment never declared — would report a breakage the edit
    did not cause and could not have avoided, so it is left to the edit that fixes
    it.  The comparison is per profile rather than per field because whether a
    value strands a type is exactly what the resolver decides.

    The candidate profiles are exactly the ones a submission resolves —
    :func:`revocompute.placement.stage_requirements` over each registered task
    type, so a workflow contributes its stages and a single-stage task contributes
    itself, each with the accelerator requirement it declares.  They are read from
    the registry rather than from the configuration rows because a configuration
    row is not always a profile: a workflow's parent row is never resolved by a
    submission, and resolving the stages the way a submission does is what keeps
    this check from approving a stage edit the submission path would then refuse.
    The key is the name the resolver reads its per-Task layer under, which is the
    same name the configuration rows use, so a per-Task edit and its row address
    one profile.

    A profile that only becomes submittable through this edit — a toggle turned
    back on — is the exception to the two-resolve rule: it has no "before" state to
    compare against, so it is refused outright when it cannot be placed under the
    proposed policy.  Otherwise a disable → edit-classes → re-enable sequence
    removes the class map while the guard is blind to the disabled profile and
    restores a listable-but-unplaceable type on the re-enable.
    """
    current_globals = dict(manage_db.resource_all())
    proposed_effective = dict(current_globals)
    proposed_effective.update({key: serialize_resource_value(key, value) for key, value in proposed_globals.items()})

    # Every profile a submission resolves, keyed by the resolver's per-Task layer
    # name, with the registered task type each belongs to (whose enable toggle is
    # the one that governs whether the profile is ever submitted).
    profiles: dict[str, tuple[str, bool, AcceleratorRequirement | None, Any]] = {}
    for registered in list_types():
        task_type, runner = get_task_type(registered.name)
        for owner, _stage, requires_accelerator, requirement in stage_requirements(task_type):
            profiles[owner] = (registered.name, requires_accelerator, requirement, runner)

    def placement_failure(
        owner: str, global_values: Mapping[str, Any], task_row: Mapping[str, Any]
    ) -> Exception | None:
        """The resolver's own refusal for one profile under one set of values, or ``None``."""
        _task_type, requires_accelerator, requirement, runner = profiles[owner]
        policy = ResourcePolicyValues(global_values, {owner: dict(task_row)})
        try:
            place_stage(
                policy.resolve_task_resources,
                owner=owner,
                stage=None,
                requires_accelerator=requires_accelerator,
                requirement=requirement,
                policy=placement_policy(policy, owner),
                default_timeout_seconds=runner.max_runtime_seconds,
            )
        except (PlacementError, ResourceValidationError) as exc:
            return exc
        return None

    # A global edit touches every enabled profile, so every enabled profile is
    # re-checked; a per-Task edit touches only the named ones — plus the profiles
    # governed by a task type this edit re-enables, because promotion to
    # submittable is itself a placement claim and has no "before" state.
    def is_enabling(name: str) -> bool:
        return (
            manage_db.task_type_is_enabled(name) is False
            and proposed_tasks.get(name, {}).get("enabled") not in (None, False)
        )

    tools = set(proposed_tasks) if proposed_tasks else set()
    if proposed_globals:
        tools.update(
            owner
            for owner, (task_type_name, *_rest) in profiles.items()
            if manage_db.task_type_is_enabled(task_type_name) is not False
        )
    # A workflow's stages are governed by their parent's toggle, so re-enabling the
    # parent re-enables every stage it owns.  Without this the parent edit is the
    # only name in the request and it is not a profile, so the loop below would skip
    # exactly the profiles the edit makes submittable again.
    tools.update(owner for owner, (task_type_name, *_rest) in profiles.items() if is_enabling(task_type_name))
    for owner in sorted(tools):
        # A named profile the resolver never addresses (a workflow's parent row) has
        # no placement to check; the edits that matter are the ones a Task resolves.
        if owner not in profiles:
            continue
        task_type_name = profiles[owner][0]
        # ``task_type_get`` is the persisted per-Task layer the resolver reads;
        # a per-Task edit overrides it for this check only.
        current_row = dict(manage_db.task_type_get(owner) or {})
        proposed_row = dict(current_row)
        proposed_row.update(proposed_tasks.get(owner, {}))
        failure = placement_failure(owner, proposed_effective, proposed_row)
        if failure is None:
            continue
        if is_enabling(task_type_name):
            # Becoming submittable is a claim that the profile can be placed.  A
            # re-enable is the one edit whose "before" state cannot vouch for it —
            # the profile was not submittable — so an unplaceable promotion is
            # refused here rather than left to surface as a 503 on every
            # submission.  This is also what closes the disable → edit-classes →
            # re-enable sequence, where the class map is removed while the guard is
            # blind to the disabled profile and the re-enable would restore a
            # listable-but-unplaceable type.
            reason = failure.reason_code if isinstance(failure, PlacementError) else None
            raise ResourceValidationError(
                f"Task type {owner!r} cannot be enabled: it would be impossible to place"
                + (f" ({reason}): {failure}" if reason else f": {failure}")
            ) from failure
        # Otherwise the refusal is about what the *edit* does: a profile already
        # impossible to place before this edit is not this operator's doing.
        if placement_failure(owner, current_globals, current_row) is not None:
            continue
        if isinstance(failure, PlacementError):
            raise ResourceValidationError(
                f"Task type {owner!r} would be impossible to place ({failure.reason_code}): {failure}"
            ) from failure
        raise ResourceValidationError(f"Task type {owner!r} would be impossible to place: {failure}") from failure

