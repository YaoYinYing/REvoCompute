# Runner Configuration and Resource Policy

Machine-local `runner.yaml` owns mounts, environment, and limits; the
owning `task.yaml` owns user-facing parameter semantics. Resource policy
is resolved before upload persistence and snapshotted per task.

Database paths and resource limits no longer live in `.env`. Each runner
family has one deployment YAML at `docker/runners/<runtime-family>/runner.yaml`:

```yaml
# docker/runners/<family>/runner.yaml — deployment-specific mounts and env
mounts:
  - host_path: "/mnt/db/<family>"
    container_path: "/opt/db/<family>"
    mode: "ro"
env:
  <FAMILY>_DB: "/opt/db/<family>/<prefix>"
max_runtime_seconds: 7200
```

A database-backed family documents its required releases, exact filenames,
preparation commands, and validation checks in its own
`docker/runners/<family>/README.md`; for example
[pssm_gremlin/README.md](https://github.com/YaoYinYing/REvoCompute/blob/main/docker/runners/pssm_gremlin/README.md).
Server deployment does not require those databases unless the family is enabled.

Mounts are read-only. If the databases live somewhere other than the checked-in
default host paths, edit `host_path` in the deployed runner YAML; leave the
container paths and database-prefix environment variables unchanged so the
family README stays accurate. Do not put database paths in `.env`. Each family
task manifest declares the portable runtime-to-task mapping, accepted input set,
stage markers, result patterns, and typed parameter contract. The owning
`task.yaml` is the sole authoritative source of user-facing parameter vocabulary
and semantics; `runner.yaml` contains no user-facing defaults. Missing family or
task manifests fail closed.

`CONFIG_DIR` is not the runner tree. Runner-family manifests are materialized
into `SERVER_DIR/docker/runners` during setup, and the server discovers them
from `RUNNERS_DIR`, which Compose sets to `${SERVER_DIR}/docker/runners`.

Runtime identity is family-owned in `docker/runners/<family>/plugin.yaml`:

```yaml
runtime:
  image_artifact: gremlin_v1.sif
  definition: gremlin.def
  build_inputs: [pssm_gremlin/requirements.lock]
  runtime_overlay: [common/runtime/, pssm_gremlin/run.sh]
  entrypoint: [bash, /opt/revocompute/runtime/pssm_gremlin/run.sh]
```

Production uses `job_executor: slurm` with `container_runtime: apptainer`, and
every runtime family must resolve an absolute SIF artifact. Startup fails
before stopping the current deployment when required config or existing SIFs
are missing.

Per-task-type SLURM resource directives (partition, cpus-per-task, mem, time,
gres, etc.) are configured via the admin UI at `/compute/configuration` and
stored in `manage.sqlite` — not in the YAML.  The web process can seed them
on first launch via `sqlite3`.

## Canonical task resource policy

The admin UI stores one portable policy for CPU cores, memory, and maximum
runtime. Per-task values override global defaults. SLURM-only placement fields
(partition, GRES, nodes, tasks, QOS, account, constraint, and exclusivity) are
resolved afterward.

Resolution happens before upload persistence. The accepted policy is stored in
the task's `input_form` record, validated again by the worker, and passed to the
selected launcher. This prevents a queued task from changing because an admin
edits defaults later.

For SLURM, the policy always produces explicit `--cpus-per-task`, `--mem`,
`--time`, `--nodes`, and `--ntasks` arguments. GPU task types receive a
validated GRES (default `gpu:1`) and Apptainer `--nv`; CPU task types cannot
carry a per-task GPU GRES and never inherit a global GPU GRES. Configured
partitions must belong to `slurm_allowed_queues`. The allocated CPU count is
then forwarded into Apptainer's thread-control environment.

### Execution classes

`slurm_allowed_queues` says which partitions exist. `slurm_execution_classes`
says which partition a *kind of work* belongs on, as a semicolon-separated map
from a canonical requirement to a local queue:

```text
cpu=normal;a100=gpu;a100-80gb=gpu-large
```

A class key is either `cpu` or a device class — the same token a GRES names. The
mapping is what keeps this deployment's queue names out of every task manifest: a
*workflow stage* declares a semantic requirement (`requires_gpu`, and optionally a
device class and count via `accelerator_requirement`), and the deployment decides
which local queue that resolves to. A single-stage task declares only `gpus`, so it
lands on this deployment's accelerator class without naming a device class.

Resolution order for the partition is: an explicit per-task `slurm_partition`
(an operator overriding one task), then the execution class for that work, then
the global `slurm_partition`, then the first allowed queue. Nothing is left to
Slurm's implicit default partition. A partition outside the deployment's queues
is refused before the request reaches the scheduler, and a stage that requires an
accelerator is refused outright when the deployment declares execution classes
and none of them holds a device.

`GET /compute/api/auth/admin/placement/explain/<task_type>` answers "where would
this task's stages be placed, and why" without submitting anything, using the
same resolution a submission performs.

For Docker, the same CPU and memory values become `nano_cpus` and `mem_limit`,
thread-control variables are set consistently, GPU jobs request one device,
and a watchdog kills work that exceeds the snapshotted runtime. Invalid fields
fail closed in the admin API and again at submission/launch rather than being
silently discarded.

## Ordered workflows

A task type may declare an ordered `workflow` whose stages reuse the same
runtime family and immutable task snapshot. The worker acts as a lightweight
Composer: it submits one existing `Job` at a time, validates that allocation's
outputs through the runner contract, persists the stage/job state, and releases
the next stage only after success. Each stage has an independently snapshotted
resource policy in the configuration UI.

```text
Submission -> Composer -> [CPU: MSA + features] -> [GPU: model + relax] -> Results
                           | features.pkl/A3M     | ranked structure
                           +---- persisted --------+
```

AlphaFold2 and ColabFold/AlphaFold2 are independent composed tasks. `alphafold`
uses the mounted local databases for feature construction; `colabfold_af2`
uses the public ColabFold MMseqs2 service and mounted
`/mnt/db/weights/alphafold/colabfold` parameters. Each persists its CPU-stage
output before local GPU inference and optional Amber relaxation. A restart
cancels the active allocation and executes every stage again: a completion from
an earlier execution is not evidence for this execution, because the Composer
and the result consumer only trust attempts that settle in this execution. A
`COMPLETED` attempt does record the runtime-image digest the compute-node wrapper
observed immediately before Apptainer, but that observation proves the
pre-execution pin, not the bytes Apptainer actually opened.

AlphaFold 3 is a third, independent runtime family. It accepts the current
upstream AlphaFold 3 JSON contract and runs a CPU-only data pipeline followed
by GPU inference. The immutable handoff is the job-derived `*_data.json` under
the task result tree; prediction outputs remain in a separate modeling tree.
The production image pins upstream revision
`37e3c57fe123fc51f6d96236320b8b657afb11ac`. The site's historical
`/repo/alphafold3` `native-run` branch is only an operator reference for the
local database layout and is not image source code.

AlphaFold 3 databases and model parameters are operator-managed read-only
mounts declared in `docker/runners/alphafold3/runner.yaml`; they are never copied into
images, task workspaces, or results. Submission requires both the requestable
`alphafold3_noncommercial` Runner entitlement and the independent
`allow_gpu_use` permission. The source code is Apache-2.0 licensed, while the
model parameters and generated outputs have separate upstream terms. An
entitlement records operator authorization and is not a determination of legal
eligibility. See the current official [AlphaFold 3 Model Parameters Terms of
Use](https://github.com/google-deepmind/alphafold3/blob/main/WEIGHTS_TERMS_OF_USE.md).


`colabfold_cuda` is a separate runtime family with one `cf_af3` Task. It wraps
the pinned native `sokrypton/colabfold-cuda` `cf-af3` binary with a standard
library adapter and keeps one resident `--serve` process per GPU allocation
rather than loading the model once per input. Each uploaded AlphaFold 3 JSON
document is a persistent work item: completed members commit atomically and
resume from the immutable input snapshot. An out-of-memory member fails as a
resource failure and a fatal CUDA fault fails that member; when either ends the
resident process, the adapter rebuilds it within the Task's bounded
runtime-restart budget so later members continue, and members remaining after
that budget fail without another restart. Model parameters and the local CCD
dictionary are read-only mounts under `/mnt/db/weights/colabfold-cuda`; the Task
shares the `alphafold3_noncommercial` entitlement and AlphaFold 3 model
parameter terms, while the pinned upstream source is Beerware licensed.
