# Copyright (c) 2026 The REvoDesign Developers.
# Distributed under the terms of the GNU General Public License v3.0.
# SPDX-License-Identifier: GPL-3.0-only

"""cf-af3 persistent adapter contract tests (no GPU and no weights needed)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[5]
FAMILY = ROOT / "docker/runners/colabfold_cuda"
COMMON = ROOT / "docker/runners/common/runtime"
DATA = ROOT / "tests/data/colabfold_cuda"
PARAMS = {
    "num_recycles": 1,
    "num_diffusion_samples": 1,
    "save_embeddings": False,
    "save_distogram": False,
}


@pytest.fixture(scope="module")
def adapter():
    for path in (str(COMMON), str(FAMILY)):
        if path not in sys.path:
            sys.path.insert(0, path)
    spec = importlib.util.spec_from_file_location("colabfold_cuda_adapter", FAMILY / "adapter.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _manifest(tmp_path, names, *, params=None, task_id="t1"):
    files = []
    for name in names:
        source = DATA / name if (DATA / name).exists() else tmp_path / name
        files.append({"path": str(source), "original_name": source.name, "sha256": hashlib.sha256(source.read_bytes()).hexdigest()})
    return {
        "task_id": task_id,
        "task_type": "cf_af3",
        "params": {**PARAMS, **(params or {})},
        "inputs": {"specification": files},
        "execution": {"batch_size": 1, "max_item_attempts": 1, "max_runtime_restarts": 1},
        "resource_adaptation": {"stage": "observe"},
    }


def _write_json(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_plan_accepts_multiple_independent_members_and_counts_seed_samples(tmp_path, adapter):
    multi = _write_json(
        tmp_path / "multi.json",
        {
            "name": "multi",
            "dialect": "alphafold3",
            "version": 1,
            "modelSeeds": [1, 2],
            "sequences": [
                {"protein": {"id": "A", "sequence": "ACDE", "unpairedMsa": "", "pairedMsa": "", "templates": []}},
                {"protein": {"id": ["B", "C"], "sequence": "FGHI", "unpairedMsa": "", "pairedMsa": "", "templates": []}},
                {"ligand": {"id": "D", "ccdCodes": ["GOL"]}},
            ],
        },
    )
    manifest = _manifest(tmp_path, ["af3_tiny_a.json", "multi.json"], params={"num_diffusion_samples": 3})
    items, payload = adapter.plan_task(manifest)

    assert [item["id"] for item in items] == ["af3_tiny_a", "multi"]
    assert [item["order"] for item in items] == [0, 1]
    assert items[0]["length"] == 68 and items[0]["sequence_count"] == 1
    assert items[1]["length"] == 12 and items[1]["sequence_count"] == 4
    assert items[1]["sample_count"] == 6
    assert items[0]["input_seeds"] == [1] and items[1]["input_seeds"] == [1, 2]
    assert payload["task_id"] == "t1" and payload["sequence_count"] == 2
    assert len(payload["membership_digest"]) == 64
    assert [entry["id"] for entry in payload["membership"]] == ["af3_tiny_a", "multi"]


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("duplicate_name", "Duplicate or ambiguous"),
        ("list_two_jobs", "must hold exactly one job"),
        ("path_field", "external file field"),
        ("url", "external URL"),
        ("duplicate_seed", "modelSeeds must be distinct"),
        ("negative_seed", "invalid model seed"),
        ("no_residues", "no polymer residues"),
    ],
)
def test_plan_rejects_invalid_member_contracts(tmp_path, adapter, case, message):
    spec = {
        "name": "x",
        "dialect": "alphafold3",
        "version": 1,
        "modelSeeds": [1],
        "sequences": [{"protein": {"id": "A", "sequence": "ACDE", "unpairedMsa": "", "pairedMsa": "", "templates": []}}],
    }
    names = ["x.json"]
    if case == "duplicate_name":
        names = ["x.json", "x.json"]
        _write_json(tmp_path / "x.json", spec)
        _write_json(tmp_path / "a.json", spec)
        _write_json(tmp_path / "b.json", spec)
        manifest = _manifest(tmp_path, names)
        manifest["inputs"]["specification"][0]["path"] = str(tmp_path / "a.json")
        manifest["inputs"]["specification"][0]["original_name"] = "same.json"
        manifest["inputs"]["specification"][1]["path"] = str(tmp_path / "b.json")
        manifest["inputs"]["specification"][1]["original_name"] = "same.json"
    else:
        if case == "list_two_jobs":
            spec = [spec, spec]
        elif case == "path_field":
            spec["sequences"][0]["protein"]["unpairedMsaPath"] = "a.a3m"
        elif case == "url":
            spec["sequences"][0]["protein"]["sequence"] = "https://example.invalid/seq"
        elif case == "duplicate_seed":
            spec["modelSeeds"] = [4, 4]
        elif case == "negative_seed":
            spec["modelSeeds"] = [-1]
        elif case == "no_residues":
            spec["sequences"] = [{"ligand": {"id": "B", "ccdCodes": ["GOL"]}}]
        target = _write_json(tmp_path / "x.json", spec) if isinstance(spec, dict) else tmp_path / "x.json"
        if isinstance(spec, list):
            target.write_text(json.dumps(spec), encoding="utf-8")
        manifest = _manifest(tmp_path, ["x.json"])
        manifest["inputs"]["specification"][0]["path"] = str(target)

    with pytest.raises(adapter.InputError, match=message):
        adapter.plan_task(manifest)


def test_plan_bounds_member_count_and_requires_valid_params(tmp_path, adapter):
    manifest = _manifest(tmp_path, ["af3_tiny_a.json"])
    manifest["inputs"]["specification"] = manifest["inputs"]["specification"] * 33
    with pytest.raises(adapter.InputError, match="at most 32"):
        adapter.plan_task(manifest)
    manifest = _manifest(tmp_path, ["af3_tiny_a.json"], params={"num_recycles": 0})
    with pytest.raises(adapter.InputError, match="num_recycles"):
        adapter.plan_task(manifest)


def test_verify_assets_checks_manifest_and_decompressed_cache(tmp_path, adapter):
    root = tmp_path / "weights"
    raw = root / "af3am-af3/af3.int8.bin.zst.raw"
    raw.mkdir(parents=True)
    (root / "af3am-af3/af3.int8.bin.zst").write_bytes(b"weights")
    (root / "af3am-af3/.source").write_text("identity", encoding="utf-8")
    (root / "ccd").mkdir()
    (root / "ccd/components.cif").write_bytes(b"ccd")
    (raw / "000").write_bytes(b"shard")
    (raw / "sizes").write_text("000 5\n", encoding="utf-8")
    (raw / "done").write_text("000\n", encoding="utf-8")
    manifest = tmp_path / "assets.sha256"
    lines = []
    for relative in ("af3am-af3/af3.int8.bin.zst", "af3am-af3/.source", "ccd/components.cif"):
        digest = hashlib.sha256((root / relative).read_bytes()).hexdigest()
        lines.append(f"{digest}  {relative}")
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")

    assert adapter.verify_assets(root, manifest) == hashlib.sha256(manifest.read_bytes()).hexdigest()

    (raw / "done").write_text("001\n", encoding="utf-8")
    with pytest.raises(ValueError, match="marker"):
        adapter.verify_assets(root, manifest)
    (raw / "done").write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="marker"):
        adapter.verify_assets(root, manifest)
    (raw / "done").write_text("000\n", encoding="utf-8")

    (root / "ccd/components.cif").write_bytes(b"tampered")
    with pytest.raises(ValueError, match="SHA-256"):
        adapter.verify_assets(root, manifest)
    (raw / "000").unlink()
    manifest.write_text("\n".join(lines[:2]) + "\n", encoding="utf-8")
    (root / "ccd/components.cif").write_bytes(b"ccd")
    with pytest.raises(FileNotFoundError, match="shard"):
        adapter.verify_assets(root, manifest)


def _sample_files(target: Path, prefix: str) -> dict[str, str]:
    return {
        f"{prefix}.cif": "data_x\nloop_\n_atom_site.id\n1\n",
        f"{prefix}_confidences.json": json.dumps(
            {"pae": [[0.0]], "token_chain_ids": ["A"], "token_res_ids": [1], "atom_plddts": [0.9]}
        ),
        f"{prefix}_summary_confidences.json": json.dumps(
            {"ptm": 0.5, "iptm": 0.4, "ranking_score": 0.7, "fraction_disordered": 0.1, "has_clash": 0}
        ),
    }


def _write_fold_tree(root: Path, seeds, samples, *, many: bool) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for name, content in _sample_files(root, "fold").items():
        (root / name).write_text(content, encoding="utf-8")
    if not many:
        return
    rows = ["seed,sample,ranking_score"]
    for seed in seeds:
        for sample in range(samples):
            prefix = f"fold_seed{seed}_sample{sample}" if len(seeds) > 1 else f"fold_sample{sample}"
            for suffix, content in _sample_files(root, prefix).items():
                (root / suffix).write_text(content, encoding="utf-8")
            rows.append(f"{seed},{sample},0.{seed}{sample}")
    (root / "fold_ranking_scores.csv").write_text("\r\n".join(rows) + "\r\n", encoding="utf-8")


def test_normalize_single_sample_writes_af3_layout_terms_and_provenance(tmp_path, adapter):
    work = tmp_path / "staging"
    _write_fold_tree(work, [1], 1, many=False)
    payload = {
        "id": "member_a",
        "original_name": "a.json",
        "input_sha256": "a" * 64,
        "input_size": 12,
        "input_seeds": [1],
        "length": 20,
        "sequence_count": 1,
    }
    params = {**PARAMS, "num_diffusion_samples": 1}
    records = adapter.normalize_outputs(work, "member_a", payload, params, {"device": {}, "asset_manifest_sha256": "m"})

    assert records == [{"seed": 1, "sample": 0, "ranking_score": "0.7"}]
    assert (work / "member_a_model.cif").is_file()
    assert (work / "member_a_confidences.json").is_file()
    assert (work / "member_a_summary_confidences.json").is_file()
    assert (work / "seed-1_sample-0/member_a_seed-1_sample-0_model.cif").is_file()
    assert (work / "seed-1_sample-0/member_a_seed-1_sample-0_summary_confidences.json").is_file()
    assert (work / "member_a_ranking_scores.csv").read_text(encoding="utf-8").splitlines() == [
        "seed,sample,ranking_score",
        "1,0,0.7",
    ]
    assert "Use of" in (work / "TERMS_OF_USE.md").read_text(encoding="utf-8")
    provenance = json.loads((work / "provenance.json").read_text(encoding="utf-8"))
    assert provenance["member"]["id"] == "member_a"
    assert provenance["upstream"]["commit"] == adapter.UPSTREAM_COMMIT
    assert "provenance.json" in provenance["artifacts"]
    assert "member_a_model.cif" in provenance["artifacts"]


def test_normalize_multi_seed_samples_uses_seed_sample_directories(tmp_path, adapter):
    work = tmp_path / "staging"
    _write_fold_tree(work, [1, 2], 2, many=True)
    (work / "fold_single_embeddings.npy").write_bytes(b"np")
    (work / "fold_pair_embeddings.npy").write_bytes(b"np")
    payload = {
        "id": "multi",
        "original_name": "multi.json",
        "input_sha256": "b" * 64,
        "input_size": 30,
        "input_seeds": [1, 2],
        "length": 20,
        "sequence_count": 1,
    }
    params = {**PARAMS, "num_diffusion_samples": 2, "save_embeddings": True}
    records = adapter.normalize_outputs(work, "multi", payload, params, {"device": {}})

    assert len(records) == 4
    for seed in (1, 2):
        for sample in (0, 1):
            directory = work / f"seed-{seed}_sample-{sample}"
            prefix = f"multi_seed-{seed}_sample-{sample}"
            assert (directory / f"{prefix}_model.cif").is_file()
            assert (directory / f"{prefix}_confidences.json").is_file()
            assert (directory / f"{prefix}_summary_confidences.json").is_file()
    assert len((work / "multi_ranking_scores.csv").read_text(encoding="utf-8").splitlines()) == 5
    assert (work / "multi_single_embeddings.npy").is_file()
    assert not (work / "fold_ranking_scores.csv").exists()
    provenance = json.loads((work / "provenance.json").read_text(encoding="utf-8"))
    assert "multi_single_embeddings.npy" in provenance["artifacts"]
    assert "provenance.json" in provenance["artifacts"]


def test_normalize_rejects_missing_ranking_for_multi_sample(tmp_path, adapter):
    work = tmp_path / "staging"
    _write_fold_tree(work, [1], 1, many=False)
    payload = {"id": "m", "input_seeds": [1], "length": 10, "sequence_count": 1}
    params = {**PARAMS, "num_diffusion_samples": 2}
    with pytest.raises(RuntimeError, match="ranking_scores"):
        adapter.normalize_outputs(work, "m", payload, params, {})


FAKE_CF_AF3 = r'''#!/usr/bin/env python3
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
def opt(name):
    for a in args:
        if a.startswith(f"--{name}="):
            return a.split("=", 1)[1]
    return None

log_path = os.environ.get("FAKE_CF_AF3_LOG")
def log(event, **fields):
    if log_path:
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"event": event, "args": args, **fields}) + "\n")

serve = opt("serve")
if serve:
    log("server_start")
    serve_dir = Path(serve)
    serve_dir.mkdir(parents=True, exist_ok=True)
    (serve_dir / "model").write_text("af3\n", encoding="utf-8")
    (serve_dir / "port").write_text("af3\n", encoding="utf-8")
    (serve_dir / "pid").write_text(str(os.getpid()) + "\n", encoding="utf-8")
    (serve_dir / "featurise").write_text("--no-weights\n--family=af3\n", encoding="utf-8")
    print(f"af3: serving {serve_dir}", flush=True)
    while True:
        jobs = sorted(path.name[:-4] for path in serve_dir.glob("*.job"))
        if not jobs:
            time.sleep(0.01)
            continue
        job_id = jobs[0]
        base = serve_dir / job_id
        job_path = serve_dir / (job_id + ".job")
        lines = job_path.read_text(encoding="utf-8").splitlines()
        job_path.unlink()
        if lines and lines[0] == "quit":
            print("af3: stopped", flush=True)
            raise SystemExit(0)
        input_path = Path(lines[0])
        flags = lines[1:]
        out = Path(next(f.split("=", 1)[1] for f in flags if f.startswith("--out=")))
        samples = int(next((f.split("=", 1)[1] for f in flags if f.startswith("--samples=")), "1"))
        spec = json.loads(input_path.read_text(encoding="utf-8"))
        seeds = [int(seed) for seed in spec.get("modelSeeds", [42])]
        failure = os.environ.get("FAKE_CF_AF3_FAIL_SUBSTRING", "")
        oom = os.environ.get("FAKE_CF_AF3_OOM_SUBSTRING", "")
        fatal = os.environ.get("FAKE_CF_AF3_FATAL_SUBSTRING", "")
        oom_alive = os.environ.get("FAKE_CF_AF3_OOM_STAY_ALIVE", "") == "1"
        text = ""
        code = 0
        if failure and failure in input_path.name:
            code = 1
            text = "Error: synthetic refusal for " + input_path.name
            log("job_failed", input=str(input_path))
        elif oom and oom in input_path.name:
            code = 1
            text = "out of device memory: a synthetic pool allocation wants 40.00 GB"
            log("job_oom", input=str(input_path))
        elif fatal and fatal in input_path.name:
            code = 1
            text = "CUDA an illegal memory access was encountered at synthetic.cu:1"
            log("job_fatal", input=str(input_path))
        else:
            log("job_ok", input=str(input_path), flags=flags)
            prefix_base = out.with_suffix("")
            ext = out.suffix or ".cif"
            many = len(seeds) > 1 or samples > 1
            def write(prefix, suffix, content):
                Path(str(prefix) + suffix).write_text(content, encoding="utf-8")
            cif = "data_fake\nloop_\n_atom_site.id\n1\n"
            conf = json.dumps({"pae": [[0.0]], "token_chain_ids": ["A"], "token_res_ids": [1]})
            summ = json.dumps({"ptm": 0.5, "iptm": 0.4, "ranking_score": 0.7, "fraction_disordered": 0.1, "has_clash": 0})
            write(prefix_base, ext, cif)
            write(prefix_base, "_confidences.json", conf)
            write(prefix_base, "_summary_confidences.json", summ)
            if many:
                rows = ["seed,sample,ranking_score"]
                for seed in seeds:
                    for sample in range(samples):
                        tag = (f"_seed{seed}" if len(seeds) > 1 else "") + f"_sample{sample}"
                        write(Path(str(prefix_base) + tag), ext, cif)
                        write(Path(str(prefix_base) + tag), "_confidences.json", conf)
                        write(Path(str(prefix_base) + tag), "_summary_confidences.json", summ)
                        rows.append(f"{seed},{sample},0.7")
                write(prefix_base, "_ranking_scores.csv", "\r\n".join(rows) + "\r\n")
            if "--save-embeddings" in flags:
                write(prefix_base, "_single_embeddings.npy", "np")
                write(prefix_base, "_pair_embeddings.npy", "np")
            if "--save-distogram" in flags:
                write(prefix_base, "_distogram.npy", "np")
        base.with_name(base.name + ".log").write_text(text + "\n", encoding="utf-8")
        base.with_name(base.name + ".done.tmp").write_text(f"{code}\n", encoding="utf-8")
        base.with_name(base.name + ".done.tmp").replace(base.with_name(base.name + ".done"))
        if code and (
            (oom and oom in input_path.name and not oom_alive)
            or (fatal and fatal in input_path.name)
        ):
            os._exit(code)
    raise SystemExit(0)

server = opt("server")
if server:
    from time import monotonic
    server_dir = Path(server)
    job_file = opt("job")
    out = opt("out")
    log("client", job=job_file, out=out)
    forward = []
    for a in args:
        if a.startswith("--server=") or a.startswith("--job=") or a.startswith("--model="):
            continue
        if a.startswith("--out="):
            forward.append("--out=" + str(Path(out).resolve()))
        else:
            forward.append(a)
    job_id = str(time.time_ns())
    base = server_dir / job_id
    base.with_suffix(".tmp").write_text("\n".join([str(Path(job_file).resolve())] + forward) + "\n", encoding="utf-8")
    base.with_suffix(".tmp").replace(base.with_suffix(".job"))
    done = base.with_suffix(".done")
    deadline = monotonic() + 30
    while not done.exists():
        if monotonic() > deadline:
            print("client timed out", file=sys.stderr)
            raise SystemExit(1)
        time.sleep(0.01)
    log = base.with_suffix(".log")
    if log.exists():
        print(log.read_text(encoding="utf-8"), end="")
    raise SystemExit(int(done.read_text(encoding="utf-8").strip() or "1"))
print("Error: unsupported fake invocation", file=sys.stderr)
raise SystemExit(2)
'''

FAKE_SMI = r'''#!/usr/bin/env python3
print("Fake A100-PCIE-40GB, 40960, 1234, 39726, 8.0")
'''


def _fake_tools(tmp_path):
    binary = tmp_path / "cf-af3"
    binary.write_text(FAKE_CF_AF3, encoding="utf-8")
    binary.chmod(0o755)
    smi = tmp_path / "nvidia-smi"
    smi.write_text(FAKE_SMI, encoding="utf-8")
    smi.chmod(0o755)
    return binary, smi


def _run_adapter(adapter, tmp_path, monkeypatch, manifest, output, *, fail="", oom="", fatal="", oom_stay_alive=False):
    binary, smi = _fake_tools(tmp_path)
    log = tmp_path / "fake.log"
    log.unlink(missing_ok=True)
    assets = tmp_path / "assets"
    assets.mkdir(exist_ok=True)
    manifest_path = _write_json(tmp_path / "task.json", manifest)
    monkeypatch.setattr(adapter, "verify_assets", lambda asset_root: "manifest-sha")
    monkeypatch.setenv("COLABFOLD_CUDA_BIN", str(binary))
    monkeypatch.setenv("COLABFOLD_CUDA_SMI", str(smi))
    monkeypatch.setenv("FAKE_CF_AF3_LOG", str(log))
    monkeypatch.setenv("FAKE_CF_AF3_FAIL_SUBSTRING", fail)
    monkeypatch.setenv("FAKE_CF_AF3_OOM_SUBSTRING", oom)
    monkeypatch.setenv("FAKE_CF_AF3_FATAL_SUBSTRING", fatal)
    monkeypatch.setenv("FAKE_CF_AF3_OOM_STAY_ALIVE", "1" if oom_stay_alive else "0")
    code = adapter.main(["--task-manifest", str(manifest_path), "--output-dir", str(output), "--asset-root", str(assets)])
    events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
    return code, events


def test_adapter_runs_two_members_through_one_resident_server(tmp_path, monkeypatch, adapter):
    manifest = _manifest(tmp_path, ["af3_tiny_a.json", "af3_tiny_b.json"], params={"save_embeddings": True})
    output = tmp_path / "out"

    code, events = _run_adapter(adapter, tmp_path, monkeypatch, manifest, output)

    assert code == 0
    work_items = json.loads((output / "work_items.json").read_text(encoding="utf-8"))
    assert work_items["outcome"] == "SUCCESS"
    assert [entry["status"] for entry in work_items["items"]] == ["SUCCEEDED", "SUCCEEDED"]
    for name, seed in (("af3_tiny_a", 1), ("af3_tiny_b", 2)):
        assert (output / name / f"{name}_model.cif").is_file()
        assert (output / name / f"{name}_ranking_scores.csv").is_file()
        assert (output / name / f"seed-{seed}_sample-0" / f"{name}_seed-{seed}_sample-0_model.cif").is_file()
        assert (output / name / "provenance.json").is_file()
    summary = json.loads((output / "batch_summary.json").read_text(encoding="utf-8"))
    assert summary["outcome"] == "SUCCESS" and summary["counts"]["total"] == 2
    assert len(summary["membership_digest"]) == 64
    assert len(summary["members"][0]["artifacts"]) >= 6
    assert "af3_tiny_a/af3_tiny_a_single_embeddings.npy" in summary["members"][0]["artifacts"]
    servers = [event for event in events if event["event"] == "server_start"]
    assert len(servers) == 1, "two members must share one resident server"
    server_args = servers[0]["args"]
    assert any(arg.startswith("--serve=") for arg in server_args)
    assert "--model=af3" in server_args and "--accept-model-terms=alphafold3" in server_args
    assert any(arg.startswith("--weights-dir=") for arg in server_args)
    jobs = [event for event in events if event["event"] == "job_ok"]
    assert len(jobs) == 2
    assert all(any(arg == "--recycles=1" for arg in job["flags"]) for job in jobs)
    assert all(any(arg == "--samples=1" for arg in job["flags"]) for job in jobs)
    clients = [event for event in events if event["event"] == "client"]
    assert len(clients) == 2
    assert not any(arg.startswith("--weights-dir=") for event in clients for arg in event["args"])


def test_partial_failure_commits_only_the_successful_member(tmp_path, monkeypatch, adapter):
    manifest = _manifest(tmp_path, ["af3_tiny_a.json", "af3_tiny_b.json"])
    output = tmp_path / "out"

    code, _events = _run_adapter(adapter, tmp_path, monkeypatch, manifest, output, fail="af3_tiny_b.json")

    assert code == 0
    work_items = json.loads((output / "work_items.json").read_text(encoding="utf-8"))
    assert work_items["outcome"] == "PARTIAL_SUCCESS"
    states = {entry["id"]: entry["status"] for entry in work_items["items"]}
    assert states == {"af3_tiny_a": "SUCCEEDED", "af3_tiny_b": "FAILED_INPUT"}
    assert (output / "af3_tiny_a" / "af3_tiny_a_model.cif").is_file()
    assert not (output / "af3_tiny_b").exists()


def _copy_fixture(tmp_path, target, source):
    path = tmp_path / target
    path.write_bytes((DATA / source).read_bytes())
    return path


def test_oom_member_restarts_resident_server_for_the_next_member(tmp_path, monkeypatch, adapter):
    _copy_fixture(tmp_path, "oom_member.json", "af3_tiny_a.json")
    _copy_fixture(tmp_path, "ok_member.json", "af3_tiny_b.json")
    manifest = _manifest(tmp_path, ["oom_member.json", "ok_member.json"])
    output = tmp_path / "out"

    code, events = _run_adapter(adapter, tmp_path, monkeypatch, manifest, output, oom="oom_member.json")

    assert code == 0
    work_items = json.loads((output / "work_items.json").read_text(encoding="utf-8"))
    assert work_items["outcome"] == "PARTIAL_SUCCESS"
    states = {entry["id"]: entry["status"] for entry in work_items["items"]}
    assert states == {"oom_member": "FAILED_RESOURCE", "ok_member": "SUCCEEDED"}
    assert len([event for event in events if event["event"] == "server_start"]) == 2
    assert (output / "ok_member" / "ok_member_model.cif").is_file()
    assert not (output / "oom_member").exists()


def test_fatal_cuda_fault_restarts_server_within_budget(tmp_path, monkeypatch, adapter):
    _copy_fixture(tmp_path, "fatal_member.json", "af3_tiny_a.json")
    _copy_fixture(tmp_path, "ok_member.json", "af3_tiny_b.json")
    manifest = _manifest(tmp_path, ["fatal_member.json", "ok_member.json"])
    output = tmp_path / "out"

    code, events = _run_adapter(adapter, tmp_path, monkeypatch, manifest, output, fatal="fatal_member.json")

    assert code == 0
    work_items = json.loads((output / "work_items.json").read_text(encoding="utf-8"))
    assert work_items["outcome"] == "PARTIAL_SUCCESS"
    states = {entry["id"]: entry["status"] for entry in work_items["items"]}
    assert states == {"fatal_member": "FAILED_RUNTIME", "ok_member": "SUCCEEDED"}
    assert len([event for event in events if event["event"] == "server_start"]) == 2
    assert (output / "ok_member" / "ok_member_model.cif").is_file()


def test_oom_restart_budget_exhausted_fails_remaining_members(tmp_path, monkeypatch, adapter):
    for target, source in (
        ("oom_one.json", "af3_tiny_a.json"),
        ("oom_two.json", "af3_tiny_a.json"),
        ("ok_member.json", "af3_tiny_b.json"),
    ):
        (tmp_path / target).write_bytes((DATA / source).read_bytes())
    manifest = _manifest(tmp_path, ["oom_one.json", "oom_two.json", "ok_member.json"])
    output = tmp_path / "out"

    code, events = _run_adapter(adapter, tmp_path, monkeypatch, manifest, output, oom="oom_")

    assert code == 1
    work_items = json.loads((output / "work_items.json").read_text(encoding="utf-8"))
    assert work_items["outcome"] == "FAILED"
    states = {entry["id"]: entry["status"] for entry in work_items["items"]}
    assert states == {
        "oom_one": "FAILED_RESOURCE",
        "oom_two": "FAILED_RESOURCE",
        "ok_member": "FAILED_RUNTIME",
    }
    assert len([event for event in events if event["event"] == "server_start"]) == 2


def test_oom_message_with_live_server_does_not_restart(tmp_path, monkeypatch, adapter):
    _copy_fixture(tmp_path, "oom_member.json", "af3_tiny_a.json")
    _copy_fixture(tmp_path, "ok_member.json", "af3_tiny_b.json")
    manifest = _manifest(tmp_path, ["oom_member.json", "ok_member.json"])
    output = tmp_path / "out"

    code, events = _run_adapter(
        adapter, tmp_path, monkeypatch, manifest, output, oom="oom_member.json", oom_stay_alive=True
    )

    assert code == 0
    work_items = json.loads((output / "work_items.json").read_text(encoding="utf-8"))
    assert work_items["outcome"] == "PARTIAL_SUCCESS"
    states = {entry["id"]: entry["status"] for entry in work_items["items"]}
    assert states == {"oom_member": "FAILED_RESOURCE", "ok_member": "SUCCEEDED"}
    assert len([event for event in events if event["event"] == "server_start"]) == 1
    assert (output / "ok_member" / "ok_member_model.cif").is_file()


def test_oom_classifier_recognizes_cublas_allocation_failure(adapter):
    assert adapter._oom_in("cuBLAS 2 at /opt/colabfold-cuda/af3/src/common.cuh:2892")
    assert not adapter._oom_in("cuBLAS 13 at /opt/colabfold-cuda/af3/src/common.cuh:2892")


def test_committed_members_resume_without_recomputation(tmp_path, monkeypatch, adapter):
    manifest = _manifest(tmp_path, ["af3_tiny_a.json"])
    output = tmp_path / "out"
    code, first_events = _run_adapter(adapter, tmp_path, monkeypatch, manifest, output)
    assert code == 0
    assert len([event for event in first_events if event["event"] == "job_ok"]) == 1

    code, second_events = _run_adapter(adapter, tmp_path, monkeypatch, manifest, output)

    assert code == 0
    assert not [event for event in second_events if event["event"] == "job_ok"]


def test_cf_af3_result_workspace_resolves_member_and_sample_outputs(tmp_path, monkeypatch):
    monkeypatch.setenv("SERVER_DIR", str(ROOT))
    monkeypatch.setenv("RUNNERS_DIR", str(ROOT / "docker/runners"))
    monkeypatch.setenv("DB_PATH", str(tmp_path / "tasks.sqlite3"))
    monkeypatch.setenv("MANAGE_DB_PATH", str(tmp_path / "manage.sqlite3"))
    from revocompute.task_runtime import _resolve_result_views
    from revocompute.task_types import get, isolated_discovery

    files = {
        "member_a/member_a_model.cif": "data_a\nloop_\n_atom_site.id\n1\n",
        "member_a/member_a_confidences.json": '{"pae": [[0.0]]}',
        "member_a/member_a_summary_confidences.json": (
            '{"ptm":0.9,"iptm":null,"ranking_score":0.9,"fraction_disordered":0.1,"has_clash":0}'
        ),
        "member_a/member_a_ranking_scores.csv": "seed,sample,ranking_score\r\n1,0,0.9\r\n",
        "member_a/TERMS_OF_USE.md": "terms",
        "member_a/provenance.json": '{"member":{"id":"member_a"}}',
        "member_a/seed-1_sample-0/member_a_seed-1_sample-0_model.cif": "data_a\nloop_\n_atom_site.id\n1\n",
        "member_a/seed-1_sample-0/member_a_seed-1_sample-0_confidences.json": '{"pae": [[0.0]]}',
        "member_a/seed-1_sample-0/member_a_seed-1_sample-0_summary_confidences.json": (
            '{"ptm":0.9,"iptm":null,"ranking_score":0.9,"fraction_disordered":0.1,"has_clash":0}'
        ),
        "batch_summary.json": '{"outcome":"SUCCESS"}',
    }
    artifacts = []
    for relative, content in files.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        artifacts.append({"path": relative, "size": path.stat().st_size, "role": "artifact"})

    with isolated_discovery(str(ROOT / "docker/runners"), {"colabfold_cuda"}):
        task_type, _family = get("cf_af3")
        views, checks, problems = _resolve_result_views(task_type, artifacts, str(tmp_path))

    assert problems == []
    assert all(check["status"] == "passed" for check in checks)
    by_id = {view["id"]: view for view in views}
    structures = by_id["predicted_structures"]["sources"]["candidates"]
    assert "member_a/member_a_model.cif" in structures
    assert "member_a/seed-1_sample-0/member_a_seed-1_sample-0_model.cif" in structures
    assert "batch_summary.json" in by_id["prediction_data"]["sources"]["items"]
    assert (ROOT / "docker/runners/colabfold_cuda/storyboard/storyboard.yaml").is_file()


def test_peak_monitor_stops_while_sampling(adapter, monkeypatch):
    monkeypatch.setattr(adapter, "_probe_used_mb", lambda: 2048)
    monitor = adapter._PeakMonitor(1000, interval=0.01)
    monitor.start()
    time.sleep(0.05)

    assert monitor.stop() == 2048


def test_shared_alphafold3_policy_resolves_for_both_families(tmp_path, monkeypatch):
    monkeypatch.setenv("SERVER_DIR", str(ROOT))
    monkeypatch.setenv("RUNNERS_DIR", str(ROOT / "docker/runners"))
    monkeypatch.setenv("DB_PATH", str(tmp_path / "tasks.sqlite3"))
    monkeypatch.setenv("MANAGE_DB_PATH", str(tmp_path / "manage.sqlite3"))
    from revocompute.task_types import discover_plugins, get_family

    discover_plugins(str(ROOT / "docker/runners"), {"alphafold3", "colabfold_cuda"})

    af3_policy = get_family("alphafold3")[0].access_policy
    cf_policy = get_family("colabfold_cuda")[0].access_policy
    assert af3_policy is not None and cf_policy is not None
    assert cf_policy.id == af3_policy.id == "alphafold3_noncommercial"
    assert cf_policy.requires == ("alphafold3_noncommercial",)
    assert cf_policy.license is not None and "AlphaFold 3" in cf_policy.license["name"]
