# Disposable agent-harness experiment

## Goal and scope

Test whether OpenCode can inspect the complex-client fixture, implement an
approved mapping, and repair its own execution failures using an ordinary shell.
Do not change the production pipeline or introduce a second custom repair loop.
This first experiment uses the CLI rather than a service integration.

The subsequent integration boundary is described in
[Agent runner contract](agent-runner-contract.md). A trial may use schema and
business documents directly to test interpretation as well as code generation.
Its generated mapping remains a proposal, not an approved production mapping.
Any example dataset exercises the general harness; it does not define special-case
production validation rules.

## Prerequisites

- Docker on a non-production host. Containers share the host kernel: this is
  practical isolation for the synthetic-fixture spike, not equivalent to a VM
  sandbox for hostile code. Use no privileged mode, Docker-socket mount, host
  networking, production service account, database/storage credentials, or other
  tenant data. Keep Docker's default seccomp profile enabled.
- A container image containing OpenCode V2, Python 3.13, Polars, openpyxl, PyArrow,
  pypdf, and GNU `timeout`. It must support running as UID/GID `1000:1000` and
  executing its installed commands with a read-only root filesystem. Use an image
  you control; record its immutable image ID and OpenCode/dependency versions.
- A chosen model and appropriately scoped provider credentials. Inject only the
  credential required for this experiment, not your host's OpenCode configuration
  or authentication directory. Model access requires outbound network connectivity;
  this requires updating the existing worker's former outbound-network ban. Default
  Docker networking also permits other egress, so use only synthetic inputs here.
- An exported, human-reviewed mapping for `examples/complex_client/`, with
  `status` equal to `approved` and a target schema matching the fixture. The root
  repository `mapping.json` was `proposed` when this experiment was introduced;
  do not silently relabel it or treat it as an approved baseline.

The image build is a prerequisite, not supplied by this runbook. Verify its
OpenCode installation and provider configuration before starting a paid run.

### Explicit OpenAI configuration and preflight

Run from the repository root after setting `IMAGE` to your prepared image. Set a
scoped `OPENAI_API_KEY` through your secret tooling. A model reference is not a
credential. The example explicitly registers `gpt-6.1-sol`; edit a copy of the
configuration if your account serves a different upstream model ID. Registration
does not guarantee that the upstream account can access that model.

```bash
export IMAGE='your-opencode-python-image:tested-version'
export PROVIDER_CONFIG="$PWD/examples/agent-harness/openai.json"
export OPENAI_BASE_URL='https://api.openai.com/v1'
export MODEL='openai/gpt-6.1-sol'
: "${OPENAI_API_KEY:?Set a scoped experiment credential first}"

docker run --rm --init --user 1000:1000 \
  --cap-drop=ALL --security-opt=no-new-privileges --read-only \
  --memory=1g --cpus=1 --pids-limit=128 \
  --tmpfs /tmp:rw,nosuid,nodev,size=512m,mode=1777 \
  --mount "type=bind,src=$PROVIDER_CONFIG,dst=/etc/opencode/opencode.json,readonly" \
  --env HOME=/tmp/home --env OPENAI_API_KEY --env OPENAI_BASE_URL --env MODEL \
  --workdir /tmp --entrypoint /bin/sh "$IMAGE" -c '
    mkdir -p "$HOME" || exit 1
    opencode models --standalone || exit 1
    timeout --signal=TERM --kill-after=10s 90s \
      opencode run --standalone --model "$MODEL" --format json \
      "Reply with exactly OK. Do not use tools."
  '
```

The second command inside the container makes a small **paid** request with no
fixture data. Check its result for successful completion, not only model listing
or a zero shell status. Stop on `provider.no-route`, auth/model-access errors, or
an unsuccessful smoke request; do not start a pipeline attempt or switch silently
to a free provider. Use the same read-only provider mount and environment for the
actual run. Do not mount your host's OpenCode authentication directory. The native
OpenAI runtime is not interchangeable with arbitrary Chat-Completions-only proxies.

## 1. Prepare a clean bundle on the developer machine

From the repository root, set these to an actual approved export and a **new**
directory outside the repository:

```bash
export APPROVED_MAPPING=/absolute/path/to/approved-mapping.json
export BUNDLE=/tmp/opencode/complex-agent-spike-001
python - <<'PY'
import json
import os
import shutil
from pathlib import Path

fixture = Path('examples/complex_client')
mapping_path = Path(os.environ['APPROVED_MAPPING'])
mapping = json.loads(mapping_path.read_text())
schema = json.loads((fixture / 'target_schema.json').read_text())
if mapping.get('status') != 'approved':
    raise SystemExit('Export and review an approved mapping first')
if mapping.get('target_schema_json') != schema:
    raise SystemExit('Mapping target schema differs from the fixture; review it first')
if not mapping.get('columns'):
    raise SystemExit('Mapping has no column definitions')
for catalog in mapping.get('source_catalogs', []):
    name = catalog['original_filename']
    if Path(name).name != name or not (fixture / name).is_file():
        raise SystemExit(f'Mapping source is not in this fixture: {name}')

bundle = Path(os.environ['BUNDLE'])
bundle.mkdir(parents=True, exist_ok=False)
(bundle / 'sources').mkdir()
(bundle / 'outputs').mkdir()
for source in fixture.iterdir():
    if source.suffix.lower() in {'.xlsx', '.pdf', '.eml', '.txt'}:
        shutil.copy2(source, bundle / 'sources' / source.name)
shutil.copy2(mapping_path, bundle / 'mapping.json')
shutil.copy2(fixture / 'target_schema.json', bundle / 'target_schema.json')
shutil.copy2('examples/agent-harness/prompt.md', bundle / 'prompt.md')
print(bundle)
PY
```

This includes the complete synthetic fixture's supporting evidence, not arbitrary
application files. It copies neither `.env` nor application credentials. The
container receives only this bundle, mounted read-only, and copies it into an
ephemeral writable workspace.

## 2. Start a disposable container

Run these commands on the Docker host. `BUNDLE` must be an absolute path accessible
to its Docker daemon. Set `IMAGE` to your prepared image and use a fresh `RUN` name
for each attempt. The credential example assumes an OpenAI provider; use the
documented environment variable/configuration for your chosen provider instead.
Do not put the credential value in the command or the input bundle.

```bash
export IMAGE='your-opencode-python-image:tested-version'
export RUN=complex-agent-spike-001
export MODEL='openai/gpt-6.1-sol'
# Supply OPENAI_API_KEY in your host environment using your normal secret tooling.
: "${OPENAI_API_KEY:?Set a scoped experiment credential first}"
docker volume create "$RUN-workspace"
# Initialize ownership of this new volume, without model credentials or networking.
docker run --rm --user 0:0 --network none --cap-drop=ALL --cap-add=CHOWN \
  --security-opt=no-new-privileges --read-only \
  --mount "type=volume,src=$RUN-workspace,dst=/workspace" \
  --entrypoint chown "$IMAGE" 1000:1000 /workspace
docker run --detach --name "$RUN" \
  --init --restart=no --user 1000:1000 \
  --cap-drop=ALL --security-opt=no-new-privileges \
  --memory=4g --cpus=2 --pids-limit=256 \
  --read-only \
  --mount "type=volume,src=$RUN-workspace,dst=/workspace" \
  --tmpfs /tmp:rw,nosuid,nodev,size=1g,mode=1777 \
  --mount "type=bind,src=$BUNDLE,dst=/inputs,readonly" \
  --mount "type=bind,src=$PROVIDER_CONFIG,dst=/etc/opencode/opencode.json,readonly" \
  --env HOME=/tmp/home --env MODEL --env OPENAI_API_KEY --env OPENAI_BASE_URL \
  --workdir /workspace --entrypoint timeout \
  "$IMAGE" --signal=TERM --kill-after=30s 21m /bin/sh -c '
    mkdir -p "$HOME" || exit 1
    cp -R /inputs/. /workspace/ || exit 1
    opencode --version > opencode-version.txt || exit 1
    python -m pip freeze > dependencies.txt || exit 1
    printf "%s\n" "$MODEL" > model.txt
    timeout --signal=TERM --kill-after=30s 20m \
      opencode run --standalone --auto --model "$MODEL" --format json \
      "$(cat prompt.md)" > events.jsonl 2> runner.log
    runner_status=$?
    printf "%s\n" "$runner_status" > runner-exit-status.txt
    exit "$runner_status"
  '
```

The writable workspace and OpenCode state stay inside the container, not in a
host-writable bind mount. No ports are published. `--auto` allows actions not
explicitly denied; the image should not contain inherited restrictive project/user
configuration. Check `opencode run --help` for the image's installed version before
running. The CLI event output is diagnostic; do not assume it records every
provider HTTP request or hidden transport retry.

Detached execution survives a terminal disconnect. The outer timeout bounds the
container's main command; resource limits are enforced by Docker. Because the
agent runs as the same user as the timeout, this is an operational timeout, not a
tamper-proof security boundary. For unattended runs, also schedule a host-side
`docker stop --time 30 "$RUN"` after 25 minutes using your job runner. On failure,
collect what is available, remove the container, and start from the original
bundle in a fresh container/session. Do not resume or replay events or leave an
abandoned attempt running while starting another.

## 3. Collect and assess

The Docker-managed workspace volume survives container exit, so collection is
not a race. It exposes no host checkout or home directory and persists only until
explicitly removed. Use a fresh volume for each attempt. Unlike tmpfs, the default
volume driver does not impose a disk quota: monitor free space on the Docker host
or use a quota-capable storage driver for unattended runs.

```bash
docker wait "$RUN"
export RESULTS="/tmp/opencode/$RUN-results"
mkdir "$RESULTS"
docker cp "$RUN:/workspace/." "$RESULTS/"
docker logs "$RUN" > "$RESULTS/container.log" 2>&1
docker inspect --format '{{.Image}} {{json .State}}' "$RUN" \
  > "$RESULTS/container-state.txt"
# Only after collecting results and any available usage accounting:
docker rm "$RUN"
docker volume rm "$RUN-workspace"
```

Retain `pipeline.py`, `outputs/`, `report.md`, `events.jsonl`, `runner.log`,
`runner-exit-status.txt`, and the version/model/dependency records. Missing files
are a diagnostic outcome, not success. Treat logs as potentially containing source
data. Preserve the original input bundle separately; do not trust agent-edited
copies as the approved inputs. Never collect provider credentials or OpenCode's
authentication state from `/tmp/home`.

Check:

- Does the script rerun without the agent in a second clean container, against the
  original bundle, producing the same outputs?
- Do the outputs pass the application's existing schema and mapping checks,
  performed independently of agent-written tests? Run generated code only in
  isolation, not in the application process.
- Does a human review confirm the intended business rules, not just valid CSVs?
- Did the agent recover from actual execution errors without custom feedback
  orchestration? If no error occurred, record that repair remains untested.
- What were elapsed time, model steps, visible retries, execution commands, and
  provider-reported usage/cost where available? Unknown values stay unknown.
- Compared with the current pipeline on the same approved mapping and inputs,
  what custom generation/repair code could actually be deleted?

Do not publish these artifacts or claim the spike passed until independent checks
and review are complete. Provider integration, production container management, and
changes to candidate/publication persistence are follow-up work, not prerequisites
to this experiment.
