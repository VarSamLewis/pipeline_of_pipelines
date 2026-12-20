# Agent runner contract (step 2)

Status: implemented as the default backend; see [setup](agent-runner.md). Changes
are not deployed automatically. The initial spike demonstrated file inspection,
code generation, execution, and self-repair, not general business correctness.

## Boundary

The application supplies an immutable input bundle and starts one disposable
container running OpenCode with normal shell/filesystem access. The harness owns
conversation management, file inspection, model calls, and internal code repairs.
The application retains the candidate for human result review; it does not rerun
or automatically verify the generated pipeline. There is one existing worker
service, not separate generation and verification services.
There is no application-managed repair loop around the harness.

Mapping proposal and script generation remain distinct product stages:

- **Production candidate generation:** requires the existing human-approved mapping
  version and schema. The agent implements that intent, not a revised mapping.
- **Fixture interpretation experiment:** may start from schema, sources, and
  supporting rules. Its generated `mapping.json`
  is a proposal, never an approved mapping. This is not permission to bypass the
  production approval gate or replace mapping proposals in this change.

## Launch inputs

The future runner adapter receives these application-owned values:

| Value | Contract |
| --- | --- |
| Attempt ID | Fresh application-generated UUID; also identifies the container/workspace. |
| Mapping identity | Mapping-spec ID, exact approved revision, and retained mapping hash. Required for production. |
| Input bundle | Approved mapping, target schema, selected source snapshots, supporting evidence, runtime filename manifest, and task instructions. Retained originals remain outside the container. |
| Model route | Explicit OpenCode `provider/model` reference, separate from the upstream model ID. No default/free-model fallback. |
| Provider | Explicit runtime package and endpoint; native OpenAI first. Other OpenAI-compatible gateways require their appropriate runtime, not an assumption that every endpoint accepts Responses requests. |
| Credential | Organization-scoped credential injected at runtime, never written into the bundle, provider JSON, task, or result manifest. It is accessible to an unrestricted agent in this design. |
| Limits | Wall-clock deadline, CPU, memory, process count, and bounded artifact collection. A host-side lifecycle timeout must stop abandoned containers. |
| Runtime identity | Pinned runner image digest, OpenCode version, and dependency record. |

Use original filenames for fixture interpretation. Production generation must
consume the existing UUID-prefixed source snapshot names through the runtime
manifest; do not rename production files implicitly.

### Provider preflight

Do this before reserving a production candidate attempt:

1. Validate nonempty credential, endpoint, model route, and upstream model ID.
   Never print the credential; redact it from errors and model-route diagnostics.
2. Generate the OpenCode V2 provider configuration from application-owned values.
   The manual spike mounts it read-only at `/etc/opencode/opencode.json`; the
   HTTP worker generates a fresh config in its disposable workspace. That config
   contains environment references, not the key, and is not an acceptance boundary.
   The repository's [OpenAI example](../examples/agent-harness/openai.json) explicitly
   registers the native OpenAI runtime, credential environment variable, endpoint,
   and model. Adding a model to the catalog does not grant upstream access.
3. Check model resolution with the same image/configuration/environment as the
   real runner. A model catalog entry alone does not verify authentication or
   account entitlement.
4. On first configuration or a configuration change, make a short paid model
   smoke request without tenant inputs. Require successful completion before the
   pipeline launch. This still does not prove tool-call interoperability; test
   that with the fixture. Runtime outages after preflight remain possible.

No model repair should be attempted for a missing provider, invalid credential,
unsupported model, or endpoint mismatch. Report these as setup failures.

## Runner-owned result

The runner adapter, not the agent, constructs the result envelope after process
termination and bounded artifact collection:

| Value | Contract |
| --- | --- |
| Attempt ID | Same ID as the launch request. |
| Runner status | `completed`, `setup_failed`, `failed`, `timed_out`, or `cancelled`. `completed` means the harness finished, not that outputs passed validation. |
| Process diagnostics | Container exit code, termination reason, OOM state, and start/end timestamps where observable. Preserve unknown values rather than inventing them. |
| Session ID | OpenCode session identifier when observed; optional on startup failure. |
| Runtime/model identity | Image digest, OpenCode version, requested model route, and upstream model ID. Never credentials or a full environment dump. |
| Artifacts | Collected script, target CSVs, agent report, events, and runner stderr. Application computes artifact hashes. Treat filenames, symlinks, sizes, and contents as untrusted. |
| Usage | Reported input/output/reasoning/cache tokens and cost when available, with provenance. Unknown cost is not zero. |
| Activity | Observed model steps, tool results, and visible retry events, not a claim to enumerate every underlying HTTP request. |

The agent writes `pipeline.py`, `outputs/<target_table>.csv`, and `report.md`.
Its own success claim, validation report, mapping edits, or suggested row rejections
cannot set application status. Missing required artifacts are failures, even if
the process exits zero. Initial integration should retain the CLI event stream as
diagnostics rather than build a bespoke event-replay or session-recovery system.

## Human acceptance

OpenCode executes and tests its own pipeline in the existing worker. The
application collects bounded artifacts, preserves the approved mapping and source
snapshots, and makes code, outputs and agent diagnostics available for review.
Hashes protect artifact identity; they do not establish correctness.

The API does not rerun code or apply schema/data-quality gates. Completed artifacts
are `ready` for review, with no fabricated application validation results. Retained
execution results remain `pending` until a human accepts or rejects them in the
existing review flow. No agent-written assertion can make that decision.

If the harness fails, retain its failure and diagnostics without an outer repair
loop. A new application attempt starts from
the original bundle after the previous runner is confirmed stopped; it does not
resume sessions or require event replay. Existing product attempt limits remain
an application decision, distinct from the harness's internal repair steps.

## Implementation handoff

Step 3 adds the runner adapter and an opt-in generation path in
`backend/src/adaptive_pipeline.py`. It preserves the existing mapping proposal flow,
approval checks, candidate reservation, artifact persistence, human result review,
and publication code. Do not introduce a second persistent agent-step database or
delete the existing implementation before the adapter passes fixture and failure
tests.

Mechanical checks for that implementation:

- Provider configuration/credential/model missing → adapter unit tests, before
  attempt reservation or container launch.
- Model unavailable, auth failure, or upstream outage → fixture/mock preflight
  tests; no candidate generation after a failed preflight.
- Artifact paths, size limits, and missing outputs → collector unit tests.
- No verifier calls or automatic business acceptance → tests in
  `tests/test_adaptive_pipeline.py`; outputs remain pending human approval even
  when the agent reports success or generates schema-inconsistent data.
- Timeout/cancellation followed by fresh attempt → container lifecycle tests proving
  the previous process stopped before a replacement starts.
