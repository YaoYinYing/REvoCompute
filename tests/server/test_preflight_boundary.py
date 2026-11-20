# Copyright (c) 2026 The REvoDesign Developers.
# Distributed under the terms of the GNU General Public License v3.0.
# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations

import io
import json
import ntpath
import random
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import conftest
from conftest import _load_pssm_module, _pin_runtime_image, _test_client_auth
from revocompute.admission import AdmissionEvidence
from revocompute.task_types import InputCapability, InputStep, TaskInputRole



def _submission_evidence() -> AdmissionEvidence:
    """The admission evidence this deployment publishes for a ready Runner."""
    return AdmissionEvidence(
        {
            "runner_family": "demo_runner",
            "status": "READY",
            "ready": True,
            "reason_code": "READY",
            "message": "ready",
            "next_action": "none",
        }
    )


@pytest.mark.parametrize("endpoint", ["/compute/api/post", "/compute/api/preflight/pdb_only"])
def test_security_rejection_has_no_durable_or_queue_side_effects(monkeypatch, tmp_path, endpoint):
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={"RUNNER_UID": "1234", "RUNNER_GID": "5678"},
    )
    base, runner = module.task_runtime._get_task_type("cpu_runner")
    conftest._inject_task_type(module, 
        replace(
            base,
            name="pdb_only",
            inputs=(TaskInputRole("structure", "Structure", "protein_structure", ("pdb",), 1, 2),),
            params=(),
        ),
        runner,
    )
    queued: list[bool] = []
    monkeypatch.setattr(module.run_compute_task, "apply_async", lambda *args, **kwargs: queued.append(True))
    roots = [Path(module.app.config[key]) for key in ("UPLOAD_FOLDER", "WORKSPACE_FOLDER", "RESULTS_FOLDER")]
    before = {root: sorted(path.relative_to(root) for path in root.rglob("*") if path.is_file()) for root in roots}

    response = module.app.test_client().post(
        endpoint,
        headers=_test_client_auth(module),
        data={
            "task_type": "pdb_only",
            "files": [
                (io.BytesIO(b"ATOM      1  CA  ALA A   1\n"), "valid.pdb"),
                (io.BytesIO(b"this is not a pdb\n"), "hostile.pdb"),
            ],
            "input_roles": ["structure", "structure"],
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 400
    if "preflight" in endpoint:
        payload = response.get_json()
        assert payload["valid"] is False
        assert payload["security"] == {"status": "failed"}
        assert payload["contract"] == {"status": "not_checked"}
        assert payload["admission"] == {"allowed": False}
        assert payload["errors"][0] == {
            "blocking": True,
            "code": "input_format_invalid",
            "format": "pdb",
            "message": "PDB file must contain ATOM, HETATM, or END records near the start",
            "path": "hostile.pdb",
            "role": "structure",
        }
    assert module.task_store.list_tasks() == []
    assert queued == []
    assert {
        root: sorted(path.relative_to(root) for path in root.rglob("*") if path.is_file()) for root in roots
    } == before


def test_runner_owned_workspace_code_runs_only_after_core_file_security(monkeypatch, tmp_path):
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={
            "RUNNER_UID": "1234",
            "RUNNER_GID": "5678",
            "ENABLED_TASKRUNNERS": "workspace_runner",
        },
    )
    auth_header = _test_client_auth(module)
    user = module.app.config["user_db"].get_user_by_username("tester")
    module.app.config["user_db"].update_user(user["id"], allow_gpu_use=True)
    calls: list[object] = []

    def runner_normalizer(value):
        calls.append(value)
        return {"params": {}, "state": {}, "summary": "normalized"}

    submission_view = module.app.view_functions["upload_file"]
    while "workspace_backend" not in submission_view.__globals__:
        submission_view = submission_view.__wrapped__
    route_globals = submission_view.__globals__
    real_workspace_backend = route_globals["workspace_backend"]
    monkeypatch.setitem(
        route_globals,
        "workspace_backend",
        lambda identifier: (
            (runner_normalizer, None)
            if identifier == "workspace_task-regions" or identifier.endswith(":workspace_task-regions")
            else real_workspace_backend(identifier)
        ),
    )
    queued: list[bool] = []
    monkeypatch.setattr(module.run_compute_task, "apply_async", lambda *args, **kwargs: queued.append(True))

    response = module.app.test_client().post(
        "/compute/api/post",
        headers=auth_header,
        data={
            "task_type": "workspace_task",
            "workspace": json.dumps(
                {
                    "version": 2,
                    "capabilities": {
                        "design_regions": {
                            "mode": "motif_scaffolding",
                            "segments": [{"kind": "fixed", "chain": "A", "start": 1, "end": 1}],
                            "hotspots": [],
                        }
                    },
                }
            ),
            "files": (io.BytesIO(b"not a structure\n"), "hostile.pdb"),
            "input_roles": "structure",
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 400
    assert response.get_json()["details"][0]["code"] == "input_format_invalid"
    assert calls == []
    assert module.task_store.list_tasks() == []
    assert queued == []


def _rfdiffusion_workspace() -> str:
    return json.dumps(
        {
            "version": 2,
            "capabilities": {
                "design_regions": {
                    "mode": "motif_scaffolding",
                    "segments": [{"kind": "fixed", "chain": "A", "start": 1, "end": 1}],
                    "hotspots": [],
                }
            },
        }
    )


def test_successful_preflight_never_invokes_runner_owned_workspace_code(monkeypatch, tmp_path):
    """The Core preflight boundary must not execute Runner-owned entrypoints.

    This inverts the weaker boundary that only blocked Runner code until file
    security passed: a *successful* preflight must prove zero Runner calls.
    """
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={
            "RUNNER_UID": "1234",
            "RUNNER_GID": "5678",
            "ENABLED_TASKRUNNERS": "workspace_runner",
        },
    )
    auth_header = _test_client_auth(module)
    user = module.app.config["user_db"].get_user_by_username("tester")
    module.app.config["user_db"].update_user(user["id"], allow_gpu_use=True)
    calls: list[object] = []

    def runner_normalizer(value):
        calls.append(("normalize", value))
        return {"params": {}, "state": {}, "summary": "normalized"}

    def runner_validator(normalized, input_paths):
        calls.append(("validate", normalized))

    submission_view = module.app.view_functions["upload_file"]
    while "workspace_backend" not in submission_view.__globals__:
        submission_view = submission_view.__wrapped__
    route_globals = submission_view.__globals__
    real_workspace_backend = route_globals["workspace_backend"]
    monkeypatch.setitem(
        route_globals,
        "workspace_backend",
        lambda identifier: (
            (runner_normalizer, runner_validator)
            if identifier == "workspace_task-regions" or identifier.endswith(":workspace_task-regions")
            else real_workspace_backend(identifier)
        ),
    )
    pdb = Path(__file__).resolve().parents[2] / "tests" / "data" / "3fap_hf3_A_short.pdb"

    response = module.app.test_client().post(
        "/compute/api/preflight/workspace_task",
        headers=auth_header,
        data={
            "workspace": _rfdiffusion_workspace(),
            "files": (io.BytesIO(pdb.read_bytes()), "complex.pdb"),
            "input_roles": "structure",
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json()["contract"] == {"status": "passed"}
    assert calls == []
    assert module.task_store.list_tasks() == []


@pytest.mark.parametrize(
    ("residues", "expected_status"),
    [
        ([{"auth_chain": "A", "auth_seq_id": 7, "residue_name": "ALA", "hetero": False}] * 2, 400),
        ([{"auth_chain": "A", "auth_seq_id": 7, "residue_name": "ALA", "hetero": False}], 302),
        ([], 302),
        ([
            {"auth_chain": "A", "auth_seq_id": 7, "residue_name": "ALA", "hetero": False},
            {"auth_chain": "B", "auth_seq_id": 8, "residue_name": "GLY", "hetero": False},
        ], 302),
    ],
)
def test_submission_validates_authored_selection_shapes_at_workspace_boundary(
    monkeypatch, tmp_path, residues, expected_status
):
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={"RUNNER_UID": "1234", "RUNNER_GID": "5678", "ENABLED_TASKRUNNERS": "workspace_runner"},
    )
    auth_header = _test_client_auth(module)
    user = module.app.config["user_db"].get_user_by_username("tester")
    module.app.config["user_db"].update_user(user["id"], allow_gpu_use=True)
    calls: list[object] = []

    def runner_normalizer(value):
        calls.append(value)
        return {"params": {}, "state": value, "summary": "normalized"}

    submission_view = module.app.view_functions["upload_file"]
    while "workspace_backend" not in submission_view.__globals__:
        submission_view = submission_view.__wrapped__
    route_globals = submission_view.__globals__
    real_workspace_backend = route_globals["workspace_backend"]
    monkeypatch.setitem(
        route_globals,
        "workspace_backend",
        lambda identifier: (
            (runner_normalizer, None)
            if identifier == "workspace_task-regions" or identifier.endswith(":workspace_task-regions")
            else real_workspace_backend(identifier)
        ),
    )
    monkeypatch.setattr(module.run_compute_task, "apply_async", lambda *_args, **_kwargs: SimpleNamespace(id="queued"))
    workspace = json.loads(_rfdiffusion_workspace())
    workspace["capabilities"]["design_regions"]["selected_residues"] = residues
    pdb = Path(__file__).resolve().parents[2] / "tests" / "data" / "3fap_hf3_A_short.pdb"

    response = module.app.test_client().post(
        "/compute/api/post",
        headers=auth_header,
        data={
            "task_type": "workspace_task",
            "workspace": json.dumps(workspace),
            "files": (io.BytesIO(pdb.read_bytes()), "complex.pdb"),
            "input_roles": "structure",
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == expected_status, response.get_data(as_text=True)
    if expected_status == 400:
        assert "ambiguous duplicate residue" in response.get_json()["error"]
        assert calls == []
        assert module.task_store.list_tasks() == []
    else:
        assert response.status_code == 302
        assert len(calls) == 1
        assert calls[0]["selected_residues"] == residues


def test_inspection_only_structure_submission_accepts_empty_selection(monkeypatch, tmp_path):
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={"RUNNER_UID": "1234", "RUNNER_GID": "5678", "ENABLED_TASKRUNNERS": "workspace_runner"},
    )
    base, runner = module.task_runtime._get_task_type("workspace_task")
    workspace = (
        InputStep(
            id="structure",
            title="Inspect structure",
            description="",
            capabilities=(InputCapability("structure", "structure_summary", "Inspect structure"),),
        ),
        InputStep(
            id="review",
            title="Review",
            description="",
            capabilities=(InputCapability("review", "submission_review", "Review"),),
        ),
    )
    conftest._inject_task_type(module, replace(base, name="inspect_only", input_workspace=workspace), runner)
    monkeypatch.setattr(module.run_compute_task, "apply_async", lambda *_args, **_kwargs: SimpleNamespace(id="queued"))
    pdb = Path(__file__).resolve().parents[2] / "tests" / "data" / "3fap_hf3_A_short.pdb"

    response = module.app.test_client().post(
        "/compute/api/post",
        headers=_test_client_auth(module),
        data={
            "task_type": "inspect_only",
            "workspace": json.dumps({"version": 2, "capabilities": {"structure_summary": {"selected_residues": []}}}),
            "files": (io.BytesIO(pdb.read_bytes()), "complex.pdb"),
            "input_roles": "structure",
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 302, response.get_data(as_text=True)
    assert len(module.task_store.list_tasks()) == 1


def test_submission_runs_runner_workspace_code_as_task_preparation(monkeypatch, tmp_path):
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={
            "RUNNER_UID": "1234",
            "RUNNER_GID": "5678",
            "ENABLED_TASKRUNNERS": "workspace_runner",
        },
    )
    auth_header = _test_client_auth(module)
    user = module.app.config["user_db"].get_user_by_username("tester")
    module.app.config["user_db"].update_user(user["id"], allow_gpu_use=True)
    calls: list[object] = []

    def runner_normalizer(value):
        calls.append(("normalize", value))
        return {"params": {}, "state": {}, "summary": "normalized"}

    submission_view = module.app.view_functions["upload_file"]
    while "workspace_backend" not in submission_view.__globals__:
        submission_view = submission_view.__wrapped__
    route_globals = submission_view.__globals__
    real_workspace_backend = route_globals["workspace_backend"]
    monkeypatch.setitem(
        route_globals,
        "workspace_backend",
        lambda identifier: (
            (runner_normalizer, None)
            if identifier == "workspace_task-regions" or identifier.endswith(":workspace_task-regions")
            else real_workspace_backend(identifier)
        ),
    )
    queued: list[bool] = []

    def enqueue(*args, **kwargs):
        queued.append(True)
        return SimpleNamespace(id="celery-preparation")

    monkeypatch.setattr(module.run_compute_task, "apply_async", enqueue)
    pdb = Path(__file__).resolve().parents[2] / "tests" / "data" / "3fap_hf3_A_short.pdb"

    response = module.app.test_client().post(
        "/compute/api/post",
        headers=auth_header,
        data={
            "task_type": "workspace_task",
            "workspace": _rfdiffusion_workspace(),
            "files": (io.BytesIO(pdb.read_bytes()), "complex.pdb"),
            "input_roles": "structure",
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 302, response.get_data(as_text=True)
    assert [call[0] for call in calls] == ["normalize"]
    assert queued == [True]
    assert len(module.task_store.list_tasks()) == 1


_WORKSPACE_ATTACKS = {
    "deeply_nested": '{"version": 2, "x": ' + "[" * 60 + "]" * 60 + "}",
    "recursion": '{"version": 2, "x": ' + "[" * 200_000 + "]" * 200_000 + "}",
    "malformed": '{"version": 2, "x": ',
}


@pytest.mark.parametrize("attack", sorted(_WORKSPACE_ATTACKS))
def test_workspace_document_is_bounded_before_runner_code(monkeypatch, tmp_path, attack):
    """Hostile workspace JSON fails closed in Core before any Runner code."""
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={
            "RUNNER_UID": "1234",
            "RUNNER_GID": "5678",
            "ENABLED_TASKRUNNERS": "workspace_runner",
        },
    )
    auth_header = _test_client_auth(module)
    user = module.app.config["user_db"].get_user_by_username("tester")
    module.app.config["user_db"].update_user(user["id"], allow_gpu_use=True)
    calls: list[object] = []

    submission_view = module.app.view_functions["upload_file"]
    while "workspace_backend" not in submission_view.__globals__:
        submission_view = submission_view.__wrapped__
    route_globals = submission_view.__globals__
    real_workspace_backend = route_globals["workspace_backend"]
    monkeypatch.setitem(
        route_globals,
        "workspace_backend",
        lambda identifier: (
            (lambda value: calls.append(value) or {"params": {}}, None)
            if identifier == "workspace_task-regions" or identifier.endswith(":workspace_task-regions")
            else real_workspace_backend(identifier)
        ),
    )

    response = module.app.test_client().post(
        "/compute/api/preflight/workspace_task",
        headers=auth_header,
        data={
            "workspace": _WORKSPACE_ATTACKS[attack],
            "files": (io.BytesIO(b"HEADER    TEST\n"), "complex.pdb"),
            "input_roles": "structure",
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 400, response.get_data(as_text=True)
    payload = response.get_json()
    assert payload["valid"] is False
    assert payload["errors"][0]["code"] == "workspace_json_invalid"
    assert payload["security"] == {"status": "failed"}
    assert calls == []
    assert module.task_store.list_tasks() == []


def test_bounded_json_decoder_caps_bytes_and_depth():
    """The shared decoder enforces the same caps for every structured input."""
    from revocompute.input_validators.common import MAX_JSON_BYTES, MAX_JSON_DEPTH
    from revocompute.input_validators.json_file import parse_bounded_json

    assert parse_bounded_json('{"ok": true}') == ({"ok": True}, None)
    assert parse_bounded_json("{" + '"x":' + "[" * (MAX_JSON_DEPTH + 5) + "]" * (MAX_JSON_DEPTH + 5) + "}")[1] == "too_deep"
    assert parse_bounded_json("x" * (MAX_JSON_BYTES + 1))[1] == "too_large"
    assert parse_bounded_json("[" * 200_000 + "]" * 200_000)[1] == "invalid"


def test_read_only_preflight_reuses_validation_without_side_effects(monkeypatch, tmp_path):
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={"RUNNER_UID": "1234", "RUNNER_GID": "5678"},
    )
    queued: list[bool] = []
    monkeypatch.setattr(module.run_compute_task, "apply_async", lambda *args, **kwargs: queued.append(True))
    roots = [Path(module.app.config[key]) for key in ("UPLOAD_FOLDER", "WORKSPACE_FOLDER", "RESULTS_FOLDER")]
    before = {root: sorted(path.relative_to(root) for path in root.rglob("*") if path.is_file()) for root in roots}

    response = module.app.test_client().post(
        "/compute/api/preflight/cpu_runner",
        headers=_test_client_auth(module),
        data={
            "files": (io.BytesIO(b">sequence\nACDEFGHIK\n"), "sequence.fasta"),
            "input_roles": "sequence",
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload.pop("normalized_params")["iter"] == 100
    assert payload == {
        "admission": {"allowed": True},
        "contract": {"status": "passed"},
        "errors": [],
        "inputs": [{"format": "fasta", "path": "sequence.fasta", "role": "sequence"}],
        "security": {"status": "passed"},
        "valid": True,
        "warnings": [],
    }
    assert module.task_store.list_tasks() == []
    assert queued == []
    assert {
        root: sorted(path.relative_to(root) for path in root.rglob("*") if path.is_file()) for root in roots
    } == before


def test_preflight_classifies_contract_rejection(monkeypatch, tmp_path):
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={"RUNNER_UID": "1234", "RUNNER_GID": "5678"},
    )
    response = module.app.test_client().post(
        "/compute/api/preflight/cpu_runner",
        headers=_test_client_auth(module),
        data={
            "files": (io.BytesIO(b">sequence\nACDEFGHIK\n"), "sequence.fasta"),
            "input_roles": "unknown",
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 400
    assert response.get_json()["contract"] == {"status": "failed"}
    assert response.get_json()["errors"][0]["code"] == "input_role_unknown"


def test_preflight_classifies_admission_denial(monkeypatch, tmp_path):
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={
            "RUNNER_UID": "1234",
            "RUNNER_GID": "5678",
            "ENABLED_TASKRUNNERS": "typed_runner",
        },
    )
    response = module.app.test_client().post(
        "/compute/api/preflight/typed_runner",
        headers=_test_client_auth(module),
    )

    assert response.status_code == 403
    assert response.get_json()["admission"] == {"allowed": False}
    assert response.get_json()["errors"][0]["code"] == "admission_denied"


@pytest.mark.parametrize("endpoint", ["/compute/api/preflight/cpu_runner", "/compute/api/post"])
def test_infrastructure_rejection_runs_after_security_and_leaves_no_durable_task(monkeypatch, tmp_path, endpoint):
    images = tmp_path / "images"
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={
            "RUNNER_UID": "1234",
            "RUNNER_GID": "5678",
            "REVOCOMPUTE_IMAGE_DIR": str(images),
        },
    )
    module.app.config["manage_db"].resource_set("slurm_enabled", "true")
    # The submission boundary pins a real image and requires the deployment's
    # accepted live-test receipt for exactly its bytes; this test is about
    # ordering after that.
    _pin_runtime_image(module, "cpu_runner")
    route = module.app.view_functions["upload_file"]
    while hasattr(route, "__wrapped__"):
        route = route.__wrapped__
    monkeypatch.setattr(
        "revocompute.admission.resolve_submission_readiness",
        lambda *_args, **_kwargs: _submission_evidence(),
    )
    queued = []
    monkeypatch.setattr(module.run_compute_task, "apply_async", lambda *args, **kwargs: queued.append(True))
    upload_root = Path(module.app.config["UPLOAD_FOLDER"])
    observed_quarantine = []

    class UnavailableInfrastructure:
        def report(self):
            observed_quarantine.extend(upload_root.glob(".tmp_*"))
            return {"status": "UNAVAILABLE", "stale": False, "summary": {}}

        def admission_block(self, *, requires_gpu: bool = False, force: bool = False):
            return {"component": "slurm_controller", "reason_code": "slurm_controller_unreachable", "stale": False}

    module.app.config["infrastructure_readiness"] = UnavailableInfrastructure()

    response = module.app.test_client().post(
        endpoint,
        headers=_test_client_auth(module),
        data={
            "task_type": "cpu_runner",
            "files": (io.BytesIO(b">sequence\nACDEFGHIK\n"), "sequence.fasta"),
            "input_roles": "sequence",
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 503
    if "preflight" in endpoint:
        payload = response.get_json()
        assert payload["admission"] == {"allowed": False}
        assert payload["errors"][0]["code"] == "infrastructure_unavailable"
    assert observed_quarantine
    assert not list(upload_root.glob(".tmp_*"))
    assert module.task_store.list_tasks() == []
    assert queued == []


def test_preflight_projects_degraded_readiness_and_busy_capacity_without_blocking(monkeypatch, tmp_path):
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={"RUNNER_UID": "1234", "RUNNER_GID": "5678"},
    )
    module.app.config["manage_db"].resource_set("slurm_enabled", "true")
    route = module.app.view_functions["upload_file"]
    while hasattr(route, "__wrapped__"):
        route = route.__wrapped__
    monkeypatch.setattr(
        "revocompute.admission.resolve_submission_readiness",
        lambda *_args, **_kwargs: _submission_evidence(),
    )
    module.app.config["infrastructure_readiness"] = SimpleNamespace(
        report=lambda: {
            "status": "DEGRADED",
            "stale": False,
            "summary": {
                "scheduler": {"capacity": "BUSY"},
                "gpu": {"capacity": "BUSY"},
            },
        },
        admission_block=lambda **kwargs: None,
    )

    response = module.app.test_client().post(
        "/compute/api/preflight/cpu_runner",
        headers=_test_client_auth(module),
        data={
            "files": (io.BytesIO(b">sequence\nACDEFGHIK\n"), "sequence.fasta"),
            "input_roles": "sequence",
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 200
    assert response.get_json()["admission"] == {
        "allowed": True,
        "gpu_capacity": "BUSY",
        "infrastructure_ready": True,
        "infrastructure_stale": False,
        "infrastructure_status": "DEGRADED",
        "runner_ready": True,
        "scheduler_capacity": "BUSY",
    }


def test_cpu_preflight_ignores_unavailable_gpu_inventory(monkeypatch, tmp_path):
    """A broken GPU probe must not reject a healthy CPU-only Slurm Task."""
    from revocompute.infrastructure import (
        CapacityStatus,
        InfrastructureComponent,
        InfrastructureReadinessService,
        InfrastructureStatus,
        ProbeResult,
    )

    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={"RUNNER_UID": "1234", "RUNNER_GID": "5678"},
    )
    module.app.config["manage_db"].resource_set("slurm_enabled", "true")
    route = module.app.view_functions["upload_file"]
    while hasattr(route, "__wrapped__"):
        route = route.__wrapped__
    monkeypatch.setattr(
        "revocompute.admission.resolve_submission_readiness",
        lambda *_args, **_kwargs: _submission_evidence(),
    )
    headers = _test_client_auth(module)
    user = module.app.config["user_db"].get_user_by_username("tester")
    module.app.config["user_db"].update_user(user["id"], allow_gpu_use=True)
    _register_gpu_test_type(module)

    ready = lambda: ProbeResult(InfrastructureStatus.READY, "process_healthy", "healthy")
    probes = {component: ready for component in InfrastructureReadinessService.COMMON_SLURM_COMPONENTS}
    probes[InfrastructureComponent.GPU_INVENTORY] = lambda: ProbeResult(
        InfrastructureStatus.UNAVAILABLE,
        "gpu_inventory_unavailable",
        "GPU inventory is unavailable.",
        None,
        CapacityStatus.UNKNOWN,
    )
    service = InfrastructureReadinessService(probes)
    module.app.config["infrastructure_readiness"] = service
    client = module.app.test_client()

    def submit(task_type: str):
        return client.post(
            f"/compute/api/preflight/{task_type}",
            headers=headers,
            data={
                "files": (io.BytesIO(b">sequence\nACDEFGHIK\n"), "sequence.fasta"),
                "input_roles": "sequence",
            },
            content_type="multipart/form-data",
        )

    cpu = submit("cpu_runner")
    gpu = submit("gpu_test")

    # The global aggregate is UNAVAILABLE because of the GPU probe ...
    assert service.report()["status"] == "UNAVAILABLE"
    # ... but only GPU work is blocked by it.
    assert cpu.status_code == 200, cpu.get_data(as_text=True)
    assert gpu.status_code == 503
    assert gpu.get_json()["errors"][0]["code"] == "infrastructure_unavailable"


def _register_gpu_test_type(module):
    base, runner = module.task_runtime._get_task_type("cpu_runner")
    conftest._inject_task_type(module, replace(base, name="gpu_test", gpus=True), runner)


def test_a_gpu_submission_holds_the_final_unit_it_was_admitted_on(monkeypatch, tmp_path):
    """Admission takes the hold and the dispatch carries it; the start consumes it.

    The reservation a GPU submission is admitted on is recorded against its own
    Task and left live until the allocation starts — which is exactly what lets a
    Task holding the final unit reach that transition at all.
    """
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={"RUNNER_UID": "1234", "RUNNER_GID": "5678"},
    )
    _register_gpu_test_type(module)
    route = module.app.view_functions["upload_file"]
    while hasattr(route, "__wrapped__"):
        route = route.__wrapped__
    # Readiness is the runner's availability evidence (#55's boundary), not an
    # accounting claim: this scenario is about the Task's reservation, so the
    # runner is simply available.
    monkeypatch.setattr(
        "revocompute.admission.resolve_submission_readiness",
        lambda *_args, **_kwargs: _submission_evidence(),
    )
    headers = _test_client_auth(module)
    user = module.app.config["user_db"].get_user_by_username("tester")
    module.app.config["user_db"].update_user(user["id"], allow_gpu_use=True)
    module.task_store.project_gpu_authorization(
        user["id"], account_enabled=True, allow_gpu_use=True, entitlements={}
    )
    module.task_store.set_compute_allowance(
        user_id=user["id"],
        monthly_gpu_seconds=3_600,
        actor_user_id=user["id"],
        idempotency_key="one-hold",
    )
    queued: list[bool] = []

    def _enqueue(*args, **kwargs):
        queued.append(True)
        return SimpleNamespace(id="celery-gpu-admission")

    monkeypatch.setattr(module.run_compute_task, "apply_async", _enqueue)

    response = module.app.test_client().post(
        "/compute/api/post",
        headers=headers,
        data={
            "task_type": "gpu_test",
            "files": (io.BytesIO(b">sequence\nACDEFGHIK\n"), "sequence.fasta"),
            "input_roles": "sequence",
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 302, response.get_data(as_text=True)
    assert queued == [True]
    held = module.task_store.list_live_reservations()
    assert len(held) == 1
    assert held[0]["quantity"] == 3_600
    assert held[0]["state"] == "held"


def test_a_dispatch_that_never_reached_the_queue_releases_the_hold(monkeypatch, tmp_path):
    """A submission whose queue enqueue failed keeps no entitlement.

    The Task is failed, so the claim its reservation took must be returned
    immediately and idempotently rather than held until the TTL expires.
    """
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={"RUNNER_UID": "1234", "RUNNER_GID": "5678"},
    )
    _register_gpu_test_type(module)
    route = module.app.view_functions["upload_file"]
    while hasattr(route, "__wrapped__"):
        route = route.__wrapped__
    # Readiness is the runner's availability evidence (#55's boundary), not an
    # accounting claim: this scenario is about the Task's reservation, so the
    # runner is simply available.
    monkeypatch.setattr(
        "revocompute.admission.resolve_submission_readiness",
        lambda *_args, **_kwargs: _submission_evidence(),
    )
    headers = _test_client_auth(module)
    user = module.app.config["user_db"].get_user_by_username("tester")
    module.app.config["user_db"].update_user(user["id"], allow_gpu_use=True)
    module.task_store.project_gpu_authorization(
        user["id"], account_enabled=True, allow_gpu_use=True, entitlements={}
    )
    module.task_store.set_compute_allowance(
        user_id=user["id"],
        monthly_gpu_seconds=3_600,
        actor_user_id=user["id"],
        idempotency_key="one-hold",
    )

    def _unavailable(*args, **kwargs):
        raise RuntimeError("broker is down")

    monkeypatch.setattr(module.run_compute_task, "apply_async", _unavailable)

    response = module.app.test_client().post(
        "/compute/api/post",
        headers=headers,
        data={
            "task_type": "gpu_test",
            "files": (io.BytesIO(b">sequence\nACDEFGHIK\n"), "sequence.fasta"),
            "input_roles": "sequence",
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 503
    assert module.task_store.list_live_reservations() == []
    released = [row for row in module.task_store.list_reservations(user_id=user["id"])]
    assert [row["reason_code"] for row in released] == ["dispatch_failed"]
    assert module.task_store.compute_entitlement(user["id"]).remaining == 3_600


@pytest.mark.parametrize("endpoint", ["/compute/api/preflight/gpu_test", "/compute/api/post"])
def test_exhausted_gpu_credit_fails_after_security_without_durable_side_effects(monkeypatch, tmp_path, endpoint):
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={"RUNNER_UID": "1234", "RUNNER_GID": "5678"},
    )
    _register_gpu_test_type(module)
    headers = _test_client_auth(module)
    user = module.app.config["user_db"].get_user_by_username("tester")
    module.app.config["user_db"].update_user(user["id"], allow_gpu_use=True)
    module.task_store.adjust_compute_account(
        user_id=user["id"],
        gpu_seconds=-60_000,
        actor_user_id=user["id"],
        reason="Test exhaustion",
        idempotency_key="exhaust",
    )
    queued = []
    monkeypatch.setattr(module.run_compute_task, "apply_async", lambda *args, **kwargs: queued.append(True))

    response = module.app.test_client().post(
        endpoint,
        headers=headers,
        data={
            "task_type": "gpu_test",
            "files": (io.BytesIO(b">sequence\nACDEFGHIK\n"), "sequence.fasta"),
            "input_roles": "sequence",
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 403
    if "preflight" in endpoint:
        assert response.get_json()["errors"][0]["code"] == "gpu_credit_exhausted"
    assert module.task_store.list_tasks() == []
    assert queued == []
    assert not list(Path(module.app.config["UPLOAD_FOLDER"]).glob(".tmp_*"))


def test_gpu_preflight_reports_credit_without_consuming_it(monkeypatch, tmp_path):
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={"RUNNER_UID": "1234", "RUNNER_GID": "5678"},
    )
    _register_gpu_test_type(module)
    headers = _test_client_auth(module)
    user = module.app.config["user_db"].get_user_by_username("tester")
    module.app.config["user_db"].update_user(user["id"], allow_gpu_use=True)

    response = module.app.test_client().post(
        "/compute/api/preflight/gpu_test",
        headers=headers,
        data={
            "files": (io.BytesIO(b">sequence\nACDEFGHIK\n"), "sequence.fasta"),
            "input_roles": "sequence",
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 200
    assert response.get_json()["admission"]["gpu_credit_sufficient"] is True
    assert response.get_json()["admission"]["gpu_credit_remaining_seconds"] == 60_000
    assert module.task_store.gpu_credit_summary(user["id"])["remaining_gpu_seconds"] == 60_000
    module.task_store.require_gpu_authorization(user["id"])


def test_cpu_preflight_is_accepted_with_exhausted_gpu_credit(monkeypatch, tmp_path):
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={"RUNNER_UID": "1234", "RUNNER_GID": "5678"},
    )
    headers = _test_client_auth(module)
    user = module.app.config["user_db"].get_user_by_username("tester")
    module.task_store.adjust_compute_account(
        user_id=user["id"],
        gpu_seconds=-60_000,
        actor_user_id=user["id"],
        reason="Test exhaustion",
        idempotency_key="cpu-still-allowed",
    )

    response = module.app.test_client().post(
        "/compute/api/preflight/cpu_runner",
        headers=headers,
        data={
            "files": (io.BytesIO(b">sequence\nACDEFGHIK\n"), "sequence.fasta"),
            "input_roles": "sequence",
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 200
    assert "gpu_credit_sufficient" not in response.get_json()["admission"]


def test_user_concurrency_policy_blocks_preflight_without_side_effects(monkeypatch, tmp_path):
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={"RUNNER_UID": "1234", "RUNNER_GID": "5678"},
    )
    headers = _test_client_auth(module)
    user = module.app.config["user_db"].get_user_by_username("tester")
    now = 1_789_499_000.0
    for index in range(5):
        module.task_store.upsert_task(
            f"{index + 1:032x}",
            filename="existing.fasta",
            file_path="/immutable/existing.fasta",
            uploaded_at=now + index,
            status="queued",
            is_binary=0,
            username=user["username"],
            submitted_by_user_id=user["id"],
            storage_key=user["storage_key"],
            task_type="cpu_runner",
        )
    before = module.task_store.list_tasks()
    queued = []
    monkeypatch.setattr(module.run_compute_task, "apply_async", lambda *args, **kwargs: queued.append(True))

    response = module.app.test_client().post(
        "/compute/api/preflight/cpu_runner",
        headers=headers,
        data={
            "files": (io.BytesIO(b">sequence\nACDEFGHIK\n"), "sequence.fasta"),
            "input_roles": "sequence",
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 429
    assert "Too many pending or running tasks" in response.get_data(as_text=True)
    assert module.task_store.list_tasks() == before
    assert queued == []


@pytest.mark.parametrize(
    "hostile_path",
    [
        "../../etc/passwd.fasta",
        "nested/../../../etc/passwd.fasta",
        "/etc/passwd.fasta",
        "C:\\Windows\\system32\\evil.fasta",
        "\\\\server\\share\\evil.fasta",
        "safe/..\\evil.fasta",
        "safe//evil.fasta",
        "safe/./evil.fasta",
        "safe/%2e%2e/evil.fasta",
        "．．/evil.fasta",
        ".hidden.fasta",
        "safe/.hidden.fasta",
        "evil\x01.fasta",
    ],
)
def test_adversarial_input_paths_fail_before_quarantine_or_queue(monkeypatch, tmp_path, hostile_path):
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={"RUNNER_UID": "1234", "RUNNER_GID": "5678"},
    )
    queued = []
    monkeypatch.setattr(module.run_compute_task, "apply_async", lambda *args, **kwargs: queued.append(True))

    response = module.app.test_client().post(
        "/compute/api/preflight/cpu_runner",
        headers=_test_client_auth(module),
        data={
            "files": (io.BytesIO(b">sequence\nACDEFGHIK\n"), "sequence.fasta"),
            "input_roles": "sequence",
            "input_paths": hostile_path,
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 400
    assert response.get_json()["errors"][0]["code"] == "input_path_invalid"
    assert module.task_store.list_tasks() == []
    assert queued == []
    assert not list(Path(module.app.config["UPLOAD_FOLDER"]).glob(".tmp_*"))


def test_path_policy_rejects_nul_before_multipart_storage(monkeypatch, tmp_path):
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={"RUNNER_UID": "1234", "RUNNER_GID": "5678"},
    )
    route = module.app.view_functions["upload_file"]
    while hasattr(route, "__wrapped__"):
        route = route.__wrapped__

    assert route.__globals__["canonical_relative_path"]("safe\x00evil.fasta")[0] is None


def test_path_normalization_has_safe_properties_for_bounded_generated_inputs(monkeypatch, tmp_path):
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={"RUNNER_UID": "1234", "RUNNER_GID": "5678"},
    )
    route = module.app.view_functions["upload_file"]
    while hasattr(route, "__wrapped__"):
        route = route.__wrapped__
    normalize = lambda value: route.__globals__["canonical_relative_path"](value)[0]
    generator = random.Random(20260916)
    alphabet = "abcXYZ019._-%/\\ \x01\x7f"

    for _ in range(500):
        candidate = "".join(generator.choice(alphabet) for _ in range(generator.randint(0, 80)))
        normalized = normalize(candidate)
        if normalized is None:
            continue
        drive, _tail = ntpath.splitdrive(normalized)
        parts = normalized.split("/")
        assert not drive
        assert not normalized.startswith("/")
        assert "\\" not in normalized
        assert all(part and part not in {".", ".."} and not part.startswith(".") for part in parts)
        assert all(32 <= ord(character) < 127 for character in normalized)


def test_file_count_limit_fails_before_quarantine_or_queue(monkeypatch, tmp_path):
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={"RUNNER_UID": "1234", "RUNNER_GID": "5678"},
    )
    base, runner = module.task_runtime._get_task_type("cpu_runner")
    conftest._inject_task_type(module, 
        replace(
            base,
            name="multi_fasta",
            inputs=(TaskInputRole("sequence", "Sequence", "protein_sequence", ("fasta",), 1, 2),),
            params=(),
        ),
        runner,
    )
    module.app.config["MAX_INPUT_FILES"] = 1
    queued = []
    monkeypatch.setattr(module.run_compute_task, "apply_async", lambda *args, **kwargs: queued.append(True))

    response = module.app.test_client().post(
        "/compute/api/preflight/multi_fasta",
        headers=_test_client_auth(module),
        data={
            "files": [
                (io.BytesIO(b">one\nACDE\n"), "one.fasta"),
                (io.BytesIO(b">two\nFGHI\n"), "two.fasta"),
            ],
            "input_roles": ["sequence", "sequence"],
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 400
    assert response.get_json()["errors"][0]["code"] == "input_file_count_limit"
    assert module.task_store.list_tasks() == []
    assert queued == []
    assert not list(Path(module.app.config["UPLOAD_FOLDER"]).glob(".tmp_*"))


@pytest.mark.parametrize(
    ("per_file_limit", "total_limit", "payloads", "code"),
    [
        (8, 64, [b">one\nACDEFGH\n"], "input_file_size_limit"),
        (64, 19, [b">one\nACDE\n", b">two\nFGHI\n"], "input_total_size_limit"),
    ],
)
def test_upload_byte_limits_remove_quarantine_and_never_queue(
    monkeypatch, tmp_path, per_file_limit, total_limit, payloads, code
):
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={"RUNNER_UID": "1234", "RUNNER_GID": "5678"},
    )
    base, runner = module.task_runtime._get_task_type("cpu_runner")
    conftest._inject_task_type(module, 
        replace(
            base,
            name="bounded_fasta",
            inputs=(TaskInputRole("sequence", "Sequence", "protein_sequence", ("fasta",), 1, 2),),
            params=(),
        ),
        runner,
    )
    module.app.config["MAX_INPUT_FILE_BYTES"] = per_file_limit
    module.app.config["MAX_INPUT_TOTAL_BYTES"] = total_limit
    queued = []
    monkeypatch.setattr(module.run_compute_task, "apply_async", lambda *args, **kwargs: queued.append(True))

    response = module.app.test_client().post(
        "/compute/api/preflight/bounded_fasta",
        headers=_test_client_auth(module),
        data={
            "files": [(io.BytesIO(payload), f"input-{index}.fasta") for index, payload in enumerate(payloads)],
            "input_roles": ["sequence"] * len(payloads),
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 400
    assert response.get_json()["errors"][0]["code"] == code
    assert module.task_store.list_tasks() == []
    assert queued == []
    assert not list(Path(module.app.config["UPLOAD_FOLDER"]).glob(".tmp_*"))


@pytest.mark.parametrize("endpoint", ["/compute/api/preflight/cpu_runner", "/compute/api/post"])
def test_request_body_limit_is_structured_and_has_no_side_effects(monkeypatch, tmp_path, endpoint):
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={"RUNNER_UID": "1234", "RUNNER_GID": "5678"},
    )
    module.app.config["MAX_CONTENT_LENGTH"] = 256
    queued = []
    monkeypatch.setattr(module.run_compute_task, "apply_async", lambda *args, **kwargs: queued.append(True))

    response = module.app.test_client().post(
        endpoint,
        headers=_test_client_auth(module),
        data={
            "task_type": "cpu_runner",
            "files": (io.BytesIO(b">sequence\n" + b"A" * 512 + b"\n"), "sequence.fasta"),
            "input_roles": "sequence",
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 413
    payload = response.get_json()
    findings = payload["errors"] if "preflight" in endpoint else payload["details"]
    assert findings[0]["code"] == "request_size_limit"
    if "preflight" in endpoint:
        assert payload["security"] == {"status": "failed"}
        assert payload["contract"] == {"status": "not_checked"}
    assert module.task_store.list_tasks() == []
    assert queued == []
    assert not list(Path(module.app.config["UPLOAD_FOLDER"]).glob(".tmp_*"))


def test_browser_generated_specification_uses_the_same_core_security_profile(monkeypatch, tmp_path):
    module = _load_pssm_module(
        monkeypatch,
        tmp_path,
        extra_env={"RUNNER_UID": "1234", "RUNNER_GID": "5678"},
    )
    base, runner = module.task_runtime._get_task_type("cpu_runner")
    conftest._inject_task_type(module,
        replace(
            base,
            name="generated_af3",
            inputs=(
                TaskInputRole(
                    "specification",
                    "Specification",
                    "alphafold3_specification",
                    ("json",),
                    1,
                    1,
                ),
            ),
            params=(),
        ),
        runner,
    )
    queued = []
    monkeypatch.setattr(module.run_compute_task, "apply_async", lambda *args, **kwargs: queued.append(True))
    generated = {
        "name": "unsafe",
        "modelSeeds": [1],
        "sequences": [{"protein": {"id": "A", "sequence": "ACDE", "unpairedMsaPath": "/etc/passwd"}}],
        "dialect": "alphafold3",
        "version": 1,
    }

    response = module.app.test_client().post(
        "/compute/api/preflight/generated_af3",
        headers=_test_client_auth(module),
        data={
            "files": (io.BytesIO(json.dumps(generated).encode()), "generated-specification.json"),
            "input_roles": "specification",
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 400
    assert response.get_json()["errors"][0]["code"] == "input_logical_type_invalid"
    assert module.task_store.list_tasks() == []
    assert queued == []


def test_parameter_rejection_names_the_offending_field(monkeypatch, tmp_path):
    """A field-level refusal must carry the server's own detail, not the category.

    The envelope's ``error`` is the category ("Validation failed"); the specific
    reason lives in ``details[0].message``. Projecting the category as the finding
    message leaves the Create Task surface with nothing to fix.
    """
    module = _load_pssm_module(monkeypatch, tmp_path, extra_env={"RUNNER_UID": "1234", "RUNNER_GID": "5678"})
    import revocompute.routes  # noqa: F401  (installs the runner registry snapshot)

    base, runner = module.task_runtime._get_task_type("cpu_runner")
    conftest._inject_task_type(
        module,
        replace(
            base,
            name="numeric_task",
            inputs=(TaskInputRole("structure", "Structure", "protein_structure", ("pdb",), 1, 1),),
            params=(),
            schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {"lag": {"type": "number", "minimum": 0}},
            },
        ),
        runner,
    )

    response = module.app.test_client().post(
        "/compute/api/preflight/numeric_task",
        headers=_test_client_auth(module),
        data={"task_type": "numeric_task", "params[lag]": "not-a-number"},
        content_type="multipart/form-data",
    )

    assert response.status_code == 400
    finding = response.get_json()["errors"][0]
    assert finding["code"] == "contract_invalid"
    assert "lag" in finding["message"]
    assert finding["message"] != "Validation failed"
