#!/usr/bin/env python3
# Copyright (c) 2026 The REvoDesign Developers.
# Distributed under the terms of the GNU General Public License v3.0.
# SPDX-License-Identifier: GPL-3.0-only

"""AlphaFold 3 (cf-af3) as a persistent multi-member Runner plugin.

Upstream ``cf-af3`` loads the AlphaFold 3 checkpoint once into a resident server
(``--serve=<dir>``) and folds each job handed to it by a short-lived client
(``--server=<dir>``). This adapter keeps that resident model for an entire
REvoCompute task: each named ``specification`` JSON is one independent work item,
the shared :mod:`persistent_runner` lifecycle owns atomic per-member commits,
resume, partial outcomes, and bounded failure isolation, and the requested
scientific parameters stay fixed before any adaptation runs.

Every member is normalized into the AlphaFold 3 result layout (best structure at
the member root plus one directory per seed/sample), with a ranking CSV,
provenance record, and terms notice. Weight and CCD assets are verified against
``model-assets.sha256`` before the server starts; the runtime makes no network
requests.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from persistent_runner import (  # noqa: E402
    FAILED_INPUT,
    OUTCOME_OOM,
    OUTCOME_SUCCESS,
    WorkItemError,
    execute_task,
    exit_code_for,
    safe_item_name,
)
from work_items import InputError, build_config, read_task_manifest  # noqa: E402

UPSTREAM_REPOSITORY = "https://github.com/sokrypton/colabfold-cuda"
UPSTREAM_COMMIT = "0f3d236d61c9ad916d27fa5ab3e7cd1f406706ce"
UPSTREAM_SUBMODULE = "https://github.com/sokrypton/colabfold-cpp"
UPSTREAM_SUBMODULE_COMMIT = "cbd0adca428ceefd55e8bfb8e9b69a58295dc79e"
MODEL = "af3"
ASSET_ROOT_DEFAULT = "/mnt/db/weights/colabfold-cuda"
BIN_DEFAULT = "/opt/colabfold-cuda/cf-af3"
MAX_MEMBERS = 32
WEIGHTS_DIR_NAME = "af3am-af3"
WEIGHTS_BLOB = "af3.int8.bin.zst"
CCD_RELATIVE = "ccd/components.cif"
REQUIRED_PARAMS = ("num_recycles", "num_diffusion_samples", "save_embeddings", "save_distogram")
INTEGER_BOUNDS = {"num_recycles": (1, 100), "num_diffusion_samples": (1, 100)}
TERMS_OF_USE = """# AlphaFold 3 Model Parameters Terms of Use

The predicted structure was produced with Google DeepMind's AlphaFold 3 model
parameters, accessed through the pinned sokrypton/colabfold-cuda port. Use of
those model parameters and of the generated output remains subject to the
AlphaFold 3 Model Parameters Terms of Use and Prohibited Use Policy:

- https://github.com/google-deepmind/alphafold3/blob/main/WEIGHTS_TERMS_OF_USE.md
- https://github.com/google-deepmind/alphafold3/blob/main/WEIGHTS_PROHIBITED_USE_POLICY.md

The colabfold-cuda code itself is distributed under the Beerware licence.
"""

_URL_PATTERN = re.compile(r"[a-z][a-z0-9+.-]*://", re.IGNORECASE)
_CUBLAS_ALLOC_PATTERN = re.compile(r"\bcublas\s+2\s+at\b", re.IGNORECASE)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Asset verification
# ---------------------------------------------------------------------------


def parse_asset_manifest(path: Path) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    for line_number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or len(parts[0]) != 64:
            raise ValueError(f"Malformed model asset manifest line {line_number}")
        entries.append((parts[0], parts[1].strip()))
    if not entries:
        raise ValueError("Model asset manifest is empty")
    return entries


def verify_assets(asset_root: Path, manifest_path: Path | None = None) -> str:
    """Verify the pinned AF3 weight, source identity, and CCD dictionary."""
    manifest_path = manifest_path or Path(__file__).with_name("model-assets.sha256")
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Model asset manifest not found: {manifest_path}")
    for expected, relative in parse_asset_manifest(manifest_path):
        path = asset_root / relative
        if not path.is_file():
            raise FileNotFoundError(f"Pinned AlphaFold 3 asset is missing: {path}")
        actual = sha256_file(path)
        if actual != expected:
            raise ValueError(f"Pinned AlphaFold 3 asset failed SHA-256 verification: {relative}")
    # The read-only mount carries pre-decompressed weight shards; without a
    # complete cache the upstream loader would try to write beside the blob.
    raw_dir = asset_root / WEIGHTS_DIR_NAME / (WEIGHTS_BLOB + ".raw")
    done_path = raw_dir / "done"
    if not done_path.is_file():
        raise FileNotFoundError(
            f"Decompressed AlphaFold 3 weight cache is incomplete ({done_path} missing); provision it on the host"
        )
    sizes_path = raw_dir / "sizes"
    if not sizes_path.is_file():
        raise FileNotFoundError(f"Decompressed AlphaFold 3 weight shard index is missing: {sizes_path}")
    shard_sizes: dict[str, int] = {}
    for line in sizes_path.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
            raise ValueError(f"Malformed decompressed weight shard index line: {line!r}")
        if parts[0] in shard_sizes:
            raise ValueError(f"Duplicate decompressed weight shard index entry: {parts[0]!r}")
        shard_sizes[parts[0]] = int(parts[1])
    if not shard_sizes:
        raise ValueError(f"Decompressed weight shard index is empty: {sizes_path}")
    done_names = [line.strip() for line in done_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not done_names or any(not name.isdigit() for name in done_names) or len(set(done_names)) != len(done_names):
        raise ValueError(f"Malformed or empty decompressed weight cache marker: {done_path}")
    if set(done_names) != set(shard_sizes):
        raise ValueError(f"Decompressed weight cache marker does not match its shard index: {done_path}")
    for name, expected_size in shard_sizes.items():
        shard = raw_dir / name
        if not shard.is_file() or shard.stat().st_size != expected_size:
            raise FileNotFoundError(f"Decompressed weight shard is missing or truncated: {shard}")
    return sha256_file(manifest_path)


# ---------------------------------------------------------------------------
# Input planning (pure, so it is testable without a GPU)
# ---------------------------------------------------------------------------


def validate_params(params: Any) -> dict:
    if not isinstance(params, dict):
        raise InputError("Task manifest declares no cf_af3 parameters")
    missing = [name for name in REQUIRED_PARAMS if name not in params]
    if missing:
        raise InputError(f"Task manifest is missing the required cf_af3 parameter(s): {', '.join(missing)}")
    resolved = dict(params)
    for name, (lower, upper) in INTEGER_BOUNDS.items():
        value = resolved[name]
        if isinstance(value, bool) or not isinstance(value, int) or not lower <= value <= upper:
            raise InputError(f"{name} must be an integer between {lower} and {upper}")
    for name in ("save_embeddings", "save_distogram"):
        if not isinstance(resolved[name], bool):
            raise InputError(f"{name} must be a boolean")
    return resolved


def _walk_json_keys(value: Any):
    stack = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            for key, child in current.items():
                yield str(key)
                stack.append(child)
        elif isinstance(current, list):
            stack.extend(current)


def _walk_json_values(value: Any):
    stack = [value]
    while stack:
        current = stack.pop()
        yield current
        if isinstance(current, dict):
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)


def parse_specification(path: Path, original_name: str) -> dict:
    """Validate one AF3 JSON member and return its normalized planning facts."""
    if path.suffix.lower() != ".json":
        raise InputError(f"AlphaFold 3 specification {original_name!r} must be a .json file")
    try:
        raw = path.read_bytes()
        parsed = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as error:
        raise InputError(f"AlphaFold 3 specification {original_name!r} is not valid JSON: {error}") from error
    jobs = parsed if isinstance(parsed, list) else [parsed]
    if len(jobs) != 1:
        raise InputError(
            f"AlphaFold 3 specification {original_name!r} holds {len(jobs)} jobs; "
            "one JSON file is one member and must hold exactly one job"
        )
    spec = jobs[0]
    if not isinstance(spec, dict) or not spec:
        raise InputError(f"AlphaFold 3 specification {original_name!r} must hold a non-empty JSON object")
    for key in _walk_json_keys(spec):
        if key.casefold().endswith("path"):
            raise InputError(
                f"AlphaFold 3 specification {original_name!r} contains external file field {key!r}; provide content inline"
            )
    if any(isinstance(value, str) and _URL_PATTERN.match(value.strip()) for value in _walk_json_values(spec)):
        raise InputError(f"AlphaFold 3 specification {original_name!r} must not contain an external URL")
    sequences = spec.get("sequences")
    if not isinstance(sequences, list) or not sequences:
        raise InputError(f"AlphaFold 3 specification {original_name!r} must contain a non-empty sequences list")
    seeds_raw = spec.get("modelSeeds")
    if not isinstance(seeds_raw, list) or not seeds_raw:
        raise InputError(f"AlphaFold 3 specification {original_name!r} must contain a non-empty modelSeeds list")
    seeds: list[int] = []
    for seed in seeds_raw:
        if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
            raise InputError(f"AlphaFold 3 specification {original_name!r} has an invalid model seed: {seed!r}")
        seeds.append(seed)
    if len(set(seeds)) != len(seeds):
        raise InputError(f"AlphaFold 3 specification {original_name!r} modelSeeds must be distinct")
    residues = 0
    chains = 0
    for entry in sequences:
        if not isinstance(entry, dict) or len(entry) != 1:
            continue
        kind, body = next(iter(entry.items()))
        if not isinstance(body, dict):
            continue
        identifier = body.get("id")
        copies = len(identifier) if isinstance(identifier, list) and identifier else 1
        if kind in ("protein", "dna", "rna"):
            sequence = body.get("sequence")
            if isinstance(sequence, str) and sequence:
                residues += len(sequence) * copies
                chains += copies
        elif kind in ("ligand", "ion", "glycan"):
            chains += copies
    if residues == 0:
        raise InputError(f"AlphaFold 3 specification {original_name!r} contains no polymer residues")
    return {
        "seeds": seeds,
        "length": residues,
        "sequence_count": max(1, chains),
        "raw": raw,
    }


def member_identifier(entry: dict, index: int) -> tuple[str, str]:
    path = Path(str(entry.get("path") or ""))
    original = str(entry.get("original_name") or path.name)
    stem = path.stem if path.suffix else original
    if original:
        base = Path(original).name
        stem = base[:-5] if base.casefold().endswith(".json") else base
    identifier = safe_item_name(stem)
    if not identifier or identifier == "item":
        identifier = f"member-{index + 1}"
    return identifier, original or path.name


def plan_task(manifest: dict) -> tuple[list[dict], dict]:
    params = validate_params(manifest.get("params"))
    inputs = manifest.get("inputs")
    if not isinstance(inputs, dict):
        raise InputError("Task manifest declares no input roles")
    files = inputs.get("specification")
    if not isinstance(files, list) or not files:
        raise InputError("Task manifest must contain at least one specification input")
    if len(files) > MAX_MEMBERS:
        raise InputError(f"cf_af3 accepts at most {MAX_MEMBERS} specification members per task; got {len(files)}")
    items: list[dict] = []
    seen: set[str] = set()
    membership: list[dict] = []
    for index, entry in enumerate(files):
        if not isinstance(entry, dict) or not entry.get("path"):
            raise InputError(f"Specification input {index + 1} has no path")
        path = Path(str(entry["path"]))
        if not path.is_file():
            raise InputError(f"Specification input not found: {path}")
        identifier, original_name = member_identifier(entry, index)
        if identifier in seen:
            raise InputError(f"Duplicate or ambiguous member identifier after normalization: {identifier!r}")
        seen.add(identifier)
        facts = parse_specification(path, original_name)
        digest = str(entry.get("sha256") or "") or sha256_bytes(facts["raw"])
        sample_count = int(params["num_diffusion_samples"]) * len(facts["seeds"])
        item = {
            "id": identifier,
            "order": index,
            "length": facts["length"],
            "sequence_count": facts["sequence_count"],
            "sample_count": sample_count,
            "path": str(path),
            "original_name": original_name,
            "input_sha256": digest,
            "input_size": len(facts["raw"]),
            "input_seeds": facts["seeds"],
            "requested_parameters": dict(params),
        }
        items.append(item)
        membership.append(
            {
                "id": identifier,
                "original_name": original_name,
                "input_sha256": digest,
                "input_size": len(facts["raw"]),
                "seeds": facts["seeds"],
            }
        )
    membership_digest = sha256_bytes(
        json.dumps([[entry["id"], entry["input_sha256"]] for entry in membership], separators=(",", ":")).encode()
    )
    payload = {
        "params": params,
        "task_id": str(manifest.get("task_id") or ""),
        "task_type": str(manifest.get("task_type") or ""),
        "input_sha256": str(manifest.get("input_sha256") or membership_digest),
        "input_name": membership[0]["original_name"] if len(membership) == 1 else f"{len(membership)} AlphaFold 3 inputs",
        "sequence_count": len(items),
        "membership": membership,
        "membership_digest": membership_digest,
    }
    return items, payload


# ---------------------------------------------------------------------------
# GPU observation (stdlib only, best effort around the resident process)
# ---------------------------------------------------------------------------


def _visible_device() -> str:
    raw = os.environ.get("CUDA_VISIBLE_DEVICES")
    if raw:
        first = raw.split(",")[0].strip()
        if first and first not in {"NoDevFiles", "none", "-1"}:
            return first
    return "0"


def probe_gpu(timeout: float = 10.0) -> dict:
    """Read the allocated GPU's identity and memory from nvidia-smi."""
    smi = os.environ.get("COLABFOLD_CUDA_SMI", "nvidia-smi")
    fields = "name,memory.total,memory.used,memory.free,compute_cap"
    device = _visible_device()
    attempts = [[smi, "-i", device, f"--query-gpu={fields}", "--format=csv,noheader,nounits"]]
    if device != "0":
        attempts.append([smi, "-i", "0", f"--query-gpu={fields}", "--format=csv,noheader,nounits"])
    attempts.append([smi, f"--query-gpu={fields}", "--format=csv,noheader,nounits"])
    last_error = ""
    for command in attempts:
        try:
            completed = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            last_error = str(error)
            continue
        if completed.returncode != 0:
            last_error = (completed.stderr or completed.stdout or "").strip()[:300]
            continue
        rows = [row.strip() for row in completed.stdout.splitlines() if row.strip()]
        if not rows:
            last_error = "nvidia-smi returned no devices"
            continue
        parts = [part.strip() for part in rows[0].split(",")]
        if len(parts) < 5:
            last_error = f"unexpected nvidia-smi row: {rows[0]!r}"
            continue
        try:
            return {
                "name": parts[0],
                "total_mb": int(float(parts[1])),
                "used_mb": int(float(parts[2])),
                "free_mb": int(float(parts[3])),
                "compute_capability": parts[4],
            }
        except ValueError:
            last_error = f"unexpected nvidia-smi values: {rows[0]!r}"
    raise RuntimeError(f"Could not query the allocated GPU with nvidia-smi: {last_error or 'no usable output'}")


def _probe_used_mb() -> int | None:
    try:
        return int(probe_gpu(timeout=5.0)["used_mb"])
    except Exception:
        return None


class _PeakMonitor(threading.Thread):
    """Sample the device's memory occupancy while one member folds."""

    def __init__(self, baseline_mb: int, interval: float = 0.1) -> None:
        super().__init__(daemon=True)
        self.baseline_mb = int(baseline_mb)
        self.interval = interval
        self.peak_mb = self.baseline_mb
        self.samples = 0
        self._stop_event = threading.Event()

    def run(self) -> None:
        while not self._stop_event.is_set():
            used = _probe_used_mb()
            if used is not None:
                self.samples += 1
                if used > self.peak_mb:
                    self.peak_mb = used
            self._stop_event.wait(self.interval)

    def stop(self) -> int:
        self._stop_event.set()
        self.join(timeout=6.0)
        return self.peak_mb


# ---------------------------------------------------------------------------
# Resident server and output normalization
# ---------------------------------------------------------------------------


def _tail(path: Path, limit: int = 6000) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[-limit:]


def _stop_server(state: dict) -> None:
    proc = state.get("proc")
    serve_dir = Path(state.get("serve_dir") or "")
    if proc is not None and proc.poll() is None and serve_dir.is_dir():
        try:
            (serve_dir / "zzzzzz.job").write_text("quit\n", encoding="utf-8")
            proc.wait(timeout=15)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=5)
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    pass
    if proc is not None and proc.poll() is None:
        try:
            proc.kill()
        except Exception:
            pass
    log_handle = state.pop("log_handle", None)
    if log_handle is not None:
        try:
            log_handle.close()
        except Exception:
            pass
    root = state.get("root")
    if root:
        shutil.rmtree(root, ignore_errors=True)


def _start_server(bin_path: Path, asset_root: Path) -> dict:
    base = os.environ.get("COLABFOLD_CUDA_TMP") or None
    root = Path(tempfile.mkdtemp(prefix="cf-af3-runtime-", dir=base))
    home = root / "home"
    tmp = root / "tmp"
    serve_dir = root / "serve"
    home.mkdir()
    tmp.mkdir()
    serve_dir.mkdir()
    server_log = root / "server.log"
    env = os.environ.copy()
    env["HOME"] = str(home)
    env["TMPDIR"] = str(tmp)
    command = [
        str(bin_path),
        f"--serve={serve_dir}",
        f"--model={MODEL}",
        f"--weights-dir={asset_root}",
        "--accept-model-terms=alphafold3",
    ]
    log_handle = server_log.open("wb")
    try:
        proc = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
    except Exception:
        log_handle.close()
        shutil.rmtree(root, ignore_errors=True)
        raise
    state = {
        "proc": proc,
        "log_handle": log_handle,
        "root": root,
        "home": home,
        "tmp": tmp,
        "serve_dir": serve_dir,
        "server_log": server_log,
        "bin_path": bin_path,
    }
    deadline = time.monotonic() + 600.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            tail = _tail(server_log)
            _stop_server(state)
            raise RuntimeError(f"cf-af3 server exited before readiness (code {proc.returncode}): {tail}")
        if (serve_dir / "pid").is_file() and "af3: serving " in _tail(server_log, 200000):
            return state
        time.sleep(0.1)
    tail = _tail(server_log)
    _stop_server(state)
    raise RuntimeError(f"cf-af3 server did not become ready within 600 seconds: {tail}")


def _oom_in(text: str) -> bool:
    lowered = text.lower()
    needles = ("out of device memory", "out of memory", "cudaerrormemoryallocation", "memoryallocation")
    return any(needle in lowered for needle in needles) or bool(_CUBLAS_ALLOC_PATTERN.search(lowered))


def _write_text(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def _move(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    os.replace(source, destination)


def normalize_outputs(work_dir: Path, member_id: str, payload: dict, params: dict, runtime: dict) -> list[dict]:
    """Normalize the upstream output tree into the AlphaFold 3 result layout."""
    work_dir = work_dir.resolve()
    for required in ("fold.cif", "fold_confidences.json", "fold_summary_confidences.json"):
        path = work_dir / required
        if not path.is_file() or path.is_symlink() or path.stat().st_size == 0:
            raise RuntimeError(f"cf-af3 did not write a usable {required}")
    seeds = [int(seed) for seed in payload["input_seeds"]]
    expected_samples = int(params["num_diffusion_samples"]) * len(seeds)
    ranking_source = work_dir / "fold_ranking_scores.csv"
    ranking_rows: list[list[str]] = []
    sample_records: list[dict] = []
    if ranking_source.is_file():
        with ranking_source.open(encoding="utf-8", newline="") as handle:
            reader = csv.reader(handle)
            header = next(reader, None)
            if header is None or [cell.strip() for cell in header] != ["seed", "sample", "ranking_score"]:
                raise RuntimeError("cf-af3 wrote an unexpected ranking_scores.csv header")
            for row in reader:
                if not row or not any(cell.strip() for cell in row):
                    continue
                if len(row) != 3:
                    raise RuntimeError("cf-af3 wrote a malformed ranking_scores.csv row")
                seed_text, sample_text, score_text = (cell.strip() for cell in row)
                if not seed_text.isdigit() or not sample_text.isdigit():
                    raise RuntimeError("cf-af3 wrote non-integer seed/sample indices")
                float(score_text)
                ranking_rows.append([seed_text, sample_text, score_text])
        if len(ranking_rows) != expected_samples:
            raise RuntimeError(
                f"cf-af3 ranked {len(ranking_rows)} samples; expected {expected_samples}"
            )
        multi_seed = len({row[0] for row in ranking_rows}) > 1
        for seed_text, sample_text, score_text in ranking_rows:
            source_stem = (
                f"fold_seed{seed_text}_sample{sample_text}" if multi_seed else f"fold_sample{sample_text}"
            )
            sample_dir = work_dir / f"seed-{seed_text}_sample-{sample_text}"
            sample_dir.mkdir(parents=True, exist_ok=True)
            prefix = f"{member_id}_seed-{seed_text}_sample-{sample_text}"
            for source_suffix, destination_suffix in (
                (".cif", "_model.cif"),
                ("_confidences.json", "_confidences.json"),
                ("_summary_confidences.json", "_summary_confidences.json"),
            ):
                source = work_dir / f"{source_stem}{source_suffix}"
                destination = sample_dir / f"{prefix}{destination_suffix}"
                if not source.is_file() or source.is_symlink() or source.stat().st_size == 0:
                    raise RuntimeError(f"cf-af3 did not write the per-sample file {source.name}")
                _move(source, destination)
            sample_records.append({"seed": int(seed_text), "sample": int(sample_text), "ranking_score": score_text})
    else:
        if expected_samples != 1:
            raise RuntimeError("cf-af3 wrote no ranking_scores.csv for a multi-sample prediction")
        summary = json.loads((work_dir / "fold_summary_confidences.json").read_text(encoding="utf-8"))
        score = summary.get("ranking_score") if isinstance(summary, dict) else None
        if not isinstance(score, (int, float)) or isinstance(score, bool):
            raise RuntimeError("cf-af3 summary confidences carry no ranking_score")
        seed = seeds[0]
        score_text = repr(float(score))
        ranking_rows.append([str(seed), "0", score_text])
        sample_dir = work_dir / f"seed-{seed}_sample-0"
        sample_dir.mkdir(parents=True, exist_ok=True)
        prefix = f"{member_id}_seed-{seed}_sample-0"
        for source_name, destination_name in (
            ("fold.cif", f"{prefix}_model.cif"),
            ("fold_confidences.json", f"{prefix}_confidences.json"),
            ("fold_summary_confidences.json", f"{prefix}_summary_confidences.json"),
        ):
            shutil.copyfile(work_dir / source_name, sample_dir / destination_name)
        sample_records.append({"seed": seed, "sample": 0, "ranking_score": score_text})

    _write_text(
        work_dir / f"{member_id}_ranking_scores.csv",
        "seed,sample,ranking_score\r\n" + "".join(f"{seed},{sample},{score}\r\n" for seed, sample, score in ranking_rows),
    )
    for source_name, destination_name in (
        ("fold.cif", f"{member_id}_model.cif"),
        ("fold_confidences.json", f"{member_id}_confidences.json"),
        ("fold_summary_confidences.json", f"{member_id}_summary_confidences.json"),
    ):
        _move(work_dir / source_name, work_dir / destination_name)
    if ranking_source.is_file():
        ranking_source.unlink()
    optional = {
        "fold_single_embeddings.npy": f"{member_id}_single_embeddings.npy",
        "fold_pair_embeddings.npy": f"{member_id}_pair_embeddings.npy",
        "fold_distogram.npy": f"{member_id}_distogram.npy",
    }
    for source_name, destination_name in optional.items():
        source = work_dir / source_name
        if source.is_file():
            _move(source, work_dir / destination_name)
    if params["save_embeddings"]:
        for name in (f"{member_id}_single_embeddings.npy", f"{member_id}_pair_embeddings.npy"):
            path = work_dir / name
            if not path.is_file() or path.stat().st_size == 0:
                raise RuntimeError(f"cf-af3 did not write the requested embedding file {name}")
    if params["save_distogram"]:
        name = f"{member_id}_distogram.npy"
        path = work_dir / name
        if not path.is_file() or path.stat().st_size == 0:
            raise RuntimeError(f"cf-af3 did not write the requested distogram file {name}")

    (work_dir / "TERMS_OF_USE.md").write_text(TERMS_OF_USE, encoding="utf-8")
    artifacts = sorted(
        str(path.relative_to(work_dir))
        for path in work_dir.rglob("*")
        if path.is_file() and not path.is_symlink()
    )
    artifacts = sorted([*artifacts, "provenance.json"])
    provenance = {
        "member": {
            "id": member_id,
            "original_name": payload.get("original_name", ""),
            "input_sha256": payload.get("input_sha256", ""),
            "input_size": payload.get("input_size", 0),
            "model_seeds": seeds,
            "polymer_residues": payload.get("length", 0),
            "chains": payload.get("sequence_count", 0),
        },
        "parameters": dict(params),
        "samples": sample_records,
        "upstream": {
            "repository": UPSTREAM_REPOSITORY,
            "commit": UPSTREAM_COMMIT,
            "submodule_repository": UPSTREAM_SUBMODULE,
            "submodule_commit": UPSTREAM_SUBMODULE_COMMIT,
            "model": MODEL,
            "model_terms": "alphafold3",
        },
        "runtime": {
            "runtime_fingerprint": runtime.get("runtime_fingerprint", ""),
            "device": runtime.get("device", {}),
            "asset_manifest_sha256": runtime.get("asset_manifest_sha256", ""),
        },
        "artifacts": artifacts,
    }
    _write_text(work_dir / "provenance.json", json.dumps(provenance, indent=2, sort_keys=True) + "\n")
    return sample_records


# ---------------------------------------------------------------------------
# Persistent plugin
# ---------------------------------------------------------------------------


class ColabfoldCudaAF3Plugin:
    """AlphaFold 3 through a resident cf-af3 server, one JSON member per item."""

    runner = "colabfold_cuda"
    runner_version = "1"
    model_revision = f"{UPSTREAM_COMMIT[:12]}/{MODEL}"
    runtime_fingerprint = f"colabfold-cuda={UPSTREAM_COMMIT[:12]}|cpp={UPSTREAM_SUBMODULE_COMMIT[:12]}|model={MODEL}|arch=sm_80"
    device_profile_name = "nvidia"

    def __init__(self, params: dict, *, asset_root: str, membership: list[dict] | None = None) -> None:
        self.params = dict(params)
        self.asset_root = Path(asset_root)
        self.membership = list(membership or [])
        self._announced_inference = False
        self._announced_validation = False
        self._runtime_restarts_used = 0
        self._execution: dict = {}

    # -- lifecycle ----------------------------------------------------------

    def initialize_runtime(self, execution) -> dict:
        self._execution = dict(execution or {})
        asset_manifest_sha256 = verify_assets(self.asset_root)
        bin_path = Path(os.environ.get("COLABFOLD_CUDA_BIN", BIN_DEFAULT))
        if not bin_path.is_file() or not os.access(bin_path, os.X_OK):
            raise FileNotFoundError(f"cf-af3 binary is not executable: {bin_path}")
        probe = probe_gpu()
        state = _start_server(bin_path, self.asset_root)
        baseline = _probe_used_mb()
        if baseline is None:
            baseline = int(probe["used_mb"])
        device = {
            "vendor": "nvidia",
            "model": probe["name"],
            "compute_capability": str(probe["compute_capability"]),
            "total_vram_mb": int(probe["total_mb"]),
            "mig_profile": probe["name"] if "MIG" in probe["name"].upper() else "",
        }
        state.update(
            {
                "device": device,
                "baseline_mb": baseline,
                "last_peak_mb": baseline,
                "asset_manifest_sha256": asset_manifest_sha256,
                "runtime_fingerprint": self.runtime_fingerprint,
            }
        )
        return state

    def _restart_server(self, runtime: dict) -> None:
        bin_path = runtime["bin_path"]
        old = dict(runtime)
        _stop_server(old)
        fresh = _start_server(bin_path, self.asset_root)
        baseline = _probe_used_mb()
        if baseline is None:
            baseline = int(runtime.get("baseline_mb") or 0)
        runtime.update(fresh)
        runtime["baseline_mb"] = baseline
        runtime["last_peak_mb"] = baseline

    def _try_restart(self, runtime: dict, reason: str) -> bool:
        try:
            limit = max(0, int(self._execution.get("max_runtime_restarts", 1)))
        except (TypeError, ValueError):
            limit = 1
        if self._runtime_restarts_used >= limit:
            print(
                f"cf-af3 runtime restart budget exhausted ({limit}); cannot rebuild server after {reason}",
                file=sys.stderr,
                flush=True,
            )
            return False
        self._runtime_restarts_used += 1
        try:
            self._restart_server(runtime)
        except Exception as error:
            print(f"cf-af3 runtime restart failed after {reason}: {error}", file=sys.stderr, flush=True)
            return False
        return True

    def finalize(self, runtime) -> None:
        _stop_server(runtime)

    def finalize_task(self, output_dir: str, manifest: dict) -> None:
        by_id = {entry["id"]: entry for entry in self.membership}
        members = []
        for entry in manifest.get("items", []):
            member = by_id.get(entry.get("id"), {})
            name = str(entry.get("name") or "")
            seeds = [int(seed) for seed in member.get("seeds", [])]
            artifacts: list[str] = []
            if entry.get("status") == "SUCCEEDED" and name:
                artifacts = [
                    f"{name}/{name}_model.cif",
                    f"{name}/{name}_confidences.json",
                    f"{name}/{name}_summary_confidences.json",
                    f"{name}/{name}_ranking_scores.csv",
                    f"{name}/TERMS_OF_USE.md",
                    f"{name}/provenance.json",
                ]
                for seed in seeds:
                    for index in range(int(self.params["num_diffusion_samples"])):
                        prefix = f"{name}_seed-{seed}_sample-{index}"
                        directory = f"{name}/seed-{seed}_sample-{index}"
                        artifacts.extend(
                            [
                                f"{directory}/{prefix}_model.cif",
                                f"{directory}/{prefix}_confidences.json",
                                f"{directory}/{prefix}_summary_confidences.json",
                            ]
                        )
                if self.params["save_embeddings"]:
                    artifacts.extend(
                        [
                            f"{name}/{name}_single_embeddings.npy",
                            f"{name}/{name}_pair_embeddings.npy",
                        ]
                    )
                if self.params["save_distogram"]:
                    artifacts.append(f"{name}/{name}_distogram.npy")
            members.append(
                {
                    "id": entry.get("id"),
                    "original_name": member.get("original_name", ""),
                    "input_sha256": member.get("input_sha256", ""),
                    "status": entry.get("status"),
                    "attempts": entry.get("attempts"),
                    "error": entry.get("error"),
                    "output_path": entry.get("output_path"),
                    "artifacts": artifacts,
                }
            )
        counts: dict[str, int] = {}
        for member in members:
            status = str(member["status"] or "UNKNOWN")
            counts[status] = counts.get(status, 0) + 1
        membership_digest = sha256_bytes(
            json.dumps(
                [[member["id"], member["input_sha256"]] for member in members], separators=(",", ":")
            ).encode()
        )
        summary = {
            "schema_version": 1,
            "task_id": manifest.get("task_id", ""),
            "runner": self.runner,
            "task_type": "cf_af3",
            "outcome": manifest.get("outcome"),
            "input_snapshot": manifest.get("input_snapshot", ""),
            "membership_digest": membership_digest,
            "counts": {"total": len(members), **counts},
            "parameters": dict(self.params),
            "upstream": {
                "repository": UPSTREAM_REPOSITORY,
                "commit": UPSTREAM_COMMIT,
                "submodule_commit": UPSTREAM_SUBMODULE_COMMIT,
                "model": MODEL,
            },
            "members": members,
        }
        output = Path(output_dir)
        _write_text(output / "batch_summary.json", json.dumps(summary, indent=2, sort_keys=True) + "\n")

    # -- one item -----------------------------------------------------------

    def run_item(self, runtime, payload, adjustments, work_dir, execution):
        work_dir = Path(work_dir).resolve()
        work_dir.mkdir(parents=True, exist_ok=True)
        proc = runtime.get("proc")
        if proc is None or proc.poll() is not None:
            code = proc.returncode if proc is not None else "missing"
            if not self._try_restart(runtime, f"resident server stopped before member {payload['id']!r} (code {code})"):
                raise WorkItemError(
                    FAILED_RUNTIME,
                    f"cf-af3 resident server is not running (code {code}) and no runtime restart is available",
                )
            proc = runtime["proc"]
        if not self._announced_inference:
            self._announced_inference = True
            print("REVODESIGN_STAGE:inference", flush=True)
        input_path = Path(str(payload["path"]))
        if not input_path.is_file():
            raise WorkItemError(FAILED_INPUT, f"AlphaFold 3 input snapshot disappeared: {input_path}")
        command = [
            str(runtime["bin_path"]),
            f"--server={runtime['serve_dir']}",
            f"--job={input_path}",
            f"--out={work_dir / 'fold.cif'}",
            f"--model={MODEL}",
            f"--recycles={self.params['num_recycles']}",
            f"--samples={self.params['num_diffusion_samples']}",
        ]
        if self.params["save_embeddings"]:
            command.append("--save-embeddings")
        if self.params["save_distogram"]:
            command.append("--save-distogram")
        env = os.environ.copy()
        env["HOME"] = str(runtime["home"])
        env["TMPDIR"] = str(runtime["tmp"])
        monitor = _PeakMonitor(int(runtime.get("baseline_mb") or 0))
        monitor.start()
        try:
            completed = subprocess.run(
                command,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        finally:
            peak_mb = monitor.stop()
        runtime["last_peak_mb"] = max(int(runtime.get("last_peak_mb") or 0), peak_mb)
        output_text = "\n".join(part for part in (completed.stdout.strip(), completed.stderr.strip()) if part)
        if completed.returncode != 0:
            alive = proc.poll() is None
            if _oom_in(output_text) or _oom_in(_tail(runtime["server_log"])):
                if not alive:
                    # A fatal device OOM ends the resident fold process; rebuild it
                    # within the bounded runtime-restart budget for later members.
                    self._try_restart(runtime, f"out-of-memory in member {payload['id']!r}")
                return (OUTCOME_OOM, peak_mb, peak_mb, peak_mb, "CUDA_OOM")
            if not alive or "illegal memory access" in output_text.lower():
                detail = output_text[-4000:] or _tail(runtime["server_log"])
                if detail:
                    print(
                        f"cf-af3 runtime fault during member {payload['id']!r}: {detail}",
                        file=sys.stderr,
                        flush=True,
                    )
                restarted = self._try_restart(runtime, f"device fault in member {payload['id']!r}")
                suffix = "" if restarted else " and no runtime restart is available"
                # Raise a plain FAILED_RUNTIME WorkItemError rather than a CUDA-named
                # exception so PersistentTask does not spend a second restart budget.
                raise WorkItemError(
                    FAILED_RUNTIME,
                    f"cf-af3 resident server faulted during member {payload['id']!r} (code {completed.returncode}){suffix}",
                )
            raise WorkItemError(
                FAILED_INPUT,
                f"cf-af3 refused member {payload['id']!r} (code {completed.returncode}): "
                f"{output_text[-4000:] or _tail(runtime['server_log'])}",
            )
        if completed.stdout.strip():
            print(completed.stdout.strip(), flush=True)
        normalize_outputs(work_dir, str(payload["id"]), payload, self.params, runtime)
        return (OUTCOME_SUCCESS, peak_mb, peak_mb, peak_mb, "")

    def validate_item(self, work_dir, payload, adjustments) -> None:
        if not self._announced_validation:
            self._announced_validation = True
            print("REVODESIGN_STAGE:output_validation", flush=True)
        work_dir = Path(work_dir)
        member_id = str(payload["id"])
        required = (
            f"{member_id}_model.cif",
            f"{member_id}_confidences.json",
            f"{member_id}_summary_confidences.json",
            f"{member_id}_ranking_scores.csv",
            "TERMS_OF_USE.md",
            "provenance.json",
        )
        for name in required:
            path = work_dir / name
            if not path.is_file() or path.is_symlink() or path.stat().st_size == 0:
                raise ValueError(f"cf-af3 did not publish a usable {name}")
        for seed in [int(seed) for seed in payload["input_seeds"]]:
            for index in range(int(self.params["num_diffusion_samples"])):
                prefix = f"{member_id}_seed-{seed}_sample-{index}"
                directory = work_dir / f"seed-{seed}_sample-{index}"
                for suffix, kind in (
                    ("_model.cif", "structure"),
                    ("_confidences.json", "confidence"),
                    ("_summary_confidences.json", "summary"),
                ):
                    path = directory / f"{prefix}{suffix}"
                    if not path.is_file() or path.is_symlink() or path.stat().st_size == 0:
                        raise ValueError(f"cf-af3 did not publish a usable {kind} for {prefix}")
                    if kind == "structure" and b"_atom_site." not in path.read_bytes():
                        raise ValueError(f"cf-af3 structure is not an mmCIF atom_site table: {path.name}")
                    if kind in {"confidence", "summary"}:
                        parsed = json.loads(path.read_text(encoding="utf-8"))
                        if not isinstance(parsed, dict):
                            raise ValueError(f"cf-af3 wrote a non-object {kind} JSON: {path.name}")
        summary = json.loads((work_dir / f"{member_id}_summary_confidences.json").read_text(encoding="utf-8"))
        if not isinstance(summary, dict) or "ranking_score" not in summary:
            raise ValueError("cf-af3 summary confidences lack ranking_score")
        confidences = json.loads((work_dir / f"{member_id}_confidences.json").read_text(encoding="utf-8"))
        if not isinstance(confidences, dict) or "pae" not in confidences:
            raise ValueError("cf-af3 confidences lack pae")
        provenance = json.loads((work_dir / "provenance.json").read_text(encoding="utf-8"))
        if provenance.get("member", {}).get("id") != member_id:
            raise ValueError("cf-af3 provenance does not describe this member")

    # -- measurement --------------------------------------------------------

    def runtime_usage(self, runtime) -> tuple[int, int, int]:
        baseline = int(runtime.get("baseline_mb") or 0)
        current = _probe_used_mb()
        if current is None:
            current = baseline
        peak = max(int(runtime.get("last_peak_mb") or baseline), current, baseline)
        return (baseline, current, peak)

    def available_vram_mb(self, runtime) -> int:
        try:
            return int(probe_gpu()["free_mb"])
        except Exception:
            return 0

    def device_profile(self, runtime) -> dict:
        device = runtime.get("device")
        if not isinstance(device, dict) or not device.get("model"):
            return {
                "vendor": "unknown",
                "model": "unknown",
                "compute_capability": "",
                "total_vram_mb": 1,
                "mig_profile": "",
            }
        return dict(device)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run AlphaFold 3 (cf-af3) as a persistent multi-member task")
    parser.add_argument("--task-manifest", "-i", required=True, type=Path)
    parser.add_argument("--output-dir", "-o", required=True, type=Path)
    parser.add_argument("--asset-root", required=True, type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    manifest = read_task_manifest(args.task_manifest)
    try:
        items, payload = plan_task(manifest)
    except InputError as error:
        print(f"Input error: {error}", file=sys.stderr)
        return 2
    plugin = ColabfoldCudaAF3Plugin(
        payload["params"], asset_root=str(args.asset_root), membership=payload["membership"]
    )
    config = build_config(
        manifest,
        "colabfold_cuda",
        items,
        payload,
        execution_defaults={"batch_size": 1, "max_item_attempts": 1, "max_runtime_restarts": 1},
    )
    result = execute_task(config, plugin, output_dir=str(args.output_dir))
    return exit_code_for(result)


if __name__ == "__main__":
    raise SystemExit(main())
